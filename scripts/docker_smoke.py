# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Docker smoke test: build the image and run it the way docker-compose.yml does.

Read-only filesystem, every capability dropped, no new privileges, the memory and process limits. Then it checks
what the README and docs/deployment.md promise about the container:

- `python -m trioditis --version` in the image prints the version in trioditis/__init__.py;
- without TRIODITIS_API_KEY the server refuses to start on 0.0.0.0;
- as the image's own user (10001) with a logs/ folder the host user owns, the start stops with a message that says
  what to fix, not a traceback;
- run as the host user (TRIODITIS_UID/TRIODITIS_GID in docker-compose.yml), /health answers, /v1/models needs
  the key, and the process runs as that user and can't write outside /app/logs;
- a volume from an image before 0.9.1 (files in logs/hlidskjalv/) is moved into logs/trioditis/ on the first start,
  with a relative link at each old path that also resolves from the host.

Then the same image with deploy/postgres/compose.yml: one routed chat (a made-up model server in a container of its
own) is answered, `trioditis usage` lists it, psql shows its row, and the router works on after Postgres restarts.

Calls no real model. Needs Docker on Linux (CI runs it there). Run by hand: python scripts/docker_smoke.py
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "trioditis:smoke"
NAME = "trioditis-smoke"
PORT = 18787
# As in docker-compose.yml; /tmp is a tmpfs inside the container, not a host path.
HARDENING = ["--read-only", "--tmpfs", "/tmp",  # noqa: S108
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--memory", "512m", "--pids-limit", "128"]


def docker(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def get(path: str, key: str | None = None, body: dict | None = None) -> tuple[int, str]:
    """GET, or POST when there is a body."""
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def check(ok: bool, what: str, detail: str = "") -> None:
    print(("ok    " if ok else "FAIL  ") + what + (f": {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(1)


# A model server that answers every chat with one word and its token counts.
FAKE_MODEL = """
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        out = json.dumps({"id": "x", "object": "chat.completion", "model": "fake", "choices": [{"index": 0,
            "finish_reason": "stop", "message": {"role": "assistant", "content": "hello"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)
HTTPServer(("0.0.0.0", 9000), H).serve_forever()
"""
PG_CONFIG = """
providers: {fake: {base_url: "http://host.docker.internal:9000/v1", local: true}}
models: {fake: {provider: fake}}
routes: {quick: {models: [fake]}}
default_route: quick
"""


def postgres_run() -> None:
    """docker-compose.yml with deploy/postgres/compose.yml, on the image main() built."""
    work = Path(tempfile.mkdtemp(prefix="trioditis-docker-pg-"))
    project = ["compose", "-p", "trioditis-smoke-pg", "--project-directory", str(work), "-f", str(ROOT / "docker-compose.yml"),
               "-f", str(ROOT / "deploy/postgres/compose.yml"), "-f", str(work / "smoke.yml")]
    key = secrets.token_hex(16)
    try:
        (work / "logs").mkdir()
        (work / "config.yaml").write_text(PG_CONFIG, encoding="utf-8")
        (work / ".env").write_text(f"TRIODITIS_API_KEY={key}\nPOSTGRES_PASSWORD={secrets.token_hex(24)}\n"
                                   f"TRIODITIS_UID={os.getuid()}\nTRIODITIS_GID={os.getgid()}\n", encoding="utf-8")
        (work / "smoke.yml").write_text(
            f'services:\n  trioditis:\n    image: {IMAGE}\n    build: !reset null\n'
            f'    ports: !override ["127.0.0.1:{PORT}:8787"]\n    extra_hosts: !reset []\n'
            f"  fakemodel:\n    image: {IMAGE}\n    command: {json.dumps(['python', '-c', FAKE_MODEL])}\n"
            # The one name besides localhost that may be plain http; here it is the made-up model server.
            "    networks: {default: {aliases: [host.docker.internal]}}\n", encoding="utf-8")
        up = docker(*project, "up", "-d", check=False)
        check(up.returncode == 0, "the Postgres compose file starts", up.stderr[-1500:])

        def chat() -> tuple[int, str]:
            for _ in range(60):
                try:
                    return get("/v1/chat/completions", key, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
                except OSError:  # not listening yet
                    time.sleep(0.5)
            return 0, "no answer in 30 s\n" + docker(*project, "logs", "trioditis", check=False).stdout[-2000:]

        def recorded() -> int:
            return int(docker(*project, "exec", "-T", "postgres", "psql", "-U", "trioditis", "-Atc",
                              "SELECT count(*) FROM calls WHERE model = 'fake' AND tokens_in = 7").stdout)

        status, body = chat()
        check(status == 200 and "hello" in body, "a routed chat is answered with the record in Postgres", f"{status} {body[:2000]}")
        report = docker(*project, "exec", "-T", "trioditis", "python", "-m", "trioditis", "usage", "--json").stdout
        check(json.loads(report)["total"]["calls"] == 1, "`trioditis usage` lists that call", report[:500])
        check(recorded() == 1, "psql shows its row in the calls table")
        check(not (work / "logs/trioditis/metrics.db").exists(), "no metrics.db is made next to it")
        docker(*project, "restart", "postgres")
        docker(*project, "up", "-d", "--wait", "postgres")
        time.sleep(6)  # longer than the pause between connection attempts (postgres.py RETRY_AFTER_S)
        check(chat()[0] == 200 and recorded() == 2, "after a Postgres restart the next call is recorded, no restart of Trioditis")
    finally:
        docker(*project, "down", "-v", "--timeout", "2", check=False)
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    want = re.search(r'__version__ = "([^"]+)"', (ROOT / "trioditis" / "__init__.py").read_text(encoding="utf-8"))[1]
    print(f"building {IMAGE} ...", flush=True)
    docker("build", "-q", "-t", IMAGE, str(ROOT))

    version = docker("run", "--rm", *HARDENING, IMAGE, "python", "-m", "trioditis", "--version").stdout.strip()
    check(version == f"trioditis {want}", f"the image prints trioditis {want}", version)

    work = Path(tempfile.mkdtemp(prefix="trioditis-docker-"))
    try:
        shutil.copy(ROOT / "config.example.yaml", work / "config.yaml")
        old = work / "logs/hlidskjalv"
        old.mkdir(parents=True)
        (old / "budget.json").write_text(json.dumps({"daily_usd": 1.0}), encoding="utf-8")
        # As docs/deployment.md says for Linux: the container runs as the host user, so it can write logs/.
        as_host = ["--user", f"{os.getuid()}:{os.getgid()}"]
        mounts = ["-v", f"{work / 'config.yaml'}:/config/config.yaml:ro", "-v", f"{work / 'logs'}:/app/logs"]

        refused = docker("run", "--rm", *as_host, *HARDENING, *mounts, IMAGE, check=False, timeout=60)
        check(refused.returncode != 0, "without TRIODITIS_API_KEY it refuses to listen on 0.0.0.0",
              f"exit {refused.returncode}")

        key = secrets.token_hex(16)
        denied = docker("run", "--rm", "-e", f"TRIODITIS_API_KEY={key}", *HARDENING, *mounts, IMAGE,
                        check=False, timeout=60)
        check(denied.returncode != 0 and "can't write /app/logs/decisions.jsonl" in denied.stderr
              and "Traceback" not in denied.stderr, "as uid 10001 on a host-owned logs/, it says what to fix",
              denied.stderr[-1500:])

        docker("run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:8787", "-e", f"TRIODITIS_API_KEY={key}",
               *as_host, *HARDENING, *mounts, IMAGE)
        status, body = 0, ""
        for _ in range(60):
            try:
                status, body = get("/health")
                break
            except OSError:  # not listening yet (URLError is an OSError)
                time.sleep(0.5)
        check(status == 200, "/health answers", f"{status} {body[:200]}\n{docker('logs', NAME, check=False).stderr[-2000:]}")
        check(get("/v1/models")[0] == 401, "/v1/models without the key is 401")
        status, body = get("/v1/models", key)
        check(status == 200 and '"auto"' in body, "/v1/models with the key lists auto", f"{status} {body[:200]}")
        check(docker("exec", NAME, "id", "-u").stdout.strip() == str(os.getuid()), "the server runs as the host user")
        check(docker("exec", NAME, "touch", "/app/x", check=False).returncode != 0, "/app is read-only")

        moved, link = work / "logs" / "trioditis" / "budget.json", old / "budget.json"
        check(moved.is_file() and not moved.is_symlink(), "the pre-0.9.1 file moved into logs/trioditis/")
        check(link.is_symlink() and not os.path.isabs(os.readlink(link)) and link.resolve() == moved.resolve(),
              "a relative link at the old path resolves from the host", str(os.readlink(link)) if link.is_symlink() else "")
    finally:
        docker("rm", "-f", NAME, check=False)
        shutil.rmtree(work, ignore_errors=True)
    postgres_run()
    print("docker smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
