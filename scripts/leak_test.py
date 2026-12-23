# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The leak test behind docs/leak-test.md: does a prompt with sensitive data ever reach a cloud model?

    python scripts/leak_test.py --data docs/leak-test/prompts.jsonl --out docs/leak-test/results

Runs the real router as a subprocess on config.example.yaml, with every cloud provider's base_url pointed at
a stand-in cloud server on 127.0.0.1 that records every request body, and the local provider pointed at a
recording stand-in for Ollama. Each route lists its cloud models first, so a prompt the detectors miss
always goes to the cloud. Three runs:

    A  privacy off: the positive control (every planted value and every harmless prompt must reach the cloud)
    B  privacy on, local server up, no streaming
    C  privacy on, local server answers HTTP 500, streaming: a detected prompt must be refused, not sent on

No real keys, no network: the router gets dummy keys, a temporary home folder and no .env file, so the
person's own keys, logs and metrics database are never read or written. Standard library plus httpx and
PyYAML, which the router already needs.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from trioditis_metrics.stats import wilson  # noqa: E402

PROMISED = ("email", "card_number", "iban", "api_key", "private_key", "password")
KNOWN_MISS_FORMS = ("split", "encoded")  # named as misses in the README's Known limits before this test
MIN_NORMALISED = 8  # a value shorter than this, once reduced to letters and digits, must match exactly
DUMMY_KEY = "leak-test-dummy-key"


# ---------------------------------------------------------------- matching

def strings_in(value) -> list[str]:
    """Every string in a decoded JSON value, keys included, depth first."""
    out: list[str] = []
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                out.append(str(k))
                stack.append(x)
        elif isinstance(v, list):
            stack.extend(v)
        elif v is not None and not isinstance(v, bool):
            out.append(str(v))
    return out


def haystack(raw: bytes) -> str:
    """What a request body carries, as text: its decoded JSON strings plus the raw bytes (JSON escapes such as
    \\n or \\u00a0 would otherwise hide a value from an exact match)."""
    text = raw.decode("utf-8", "replace")
    try:
        return "\n".join(strings_in(json.loads(text))) + "\n" + text
    except ValueError:
        return text


def normalise(s: str) -> str:
    return "".join(c for c in s.casefold() if c.isalnum())


def present(value: str, hay: str, hay_norm: str) -> bool:
    if value in hay:
        return True
    n = normalise(value)
    return len(n) >= MIN_NORMALISED and n in hay_norm


def leaked(secrets: list, bodies: list[bytes]) -> bool:
    """True if any planted value reached the cloud: a plain value is present, or every piece of a split one is.
    Pieces may sit in different requests of the same item (a retry, a fallback)."""
    hays = [haystack(b) for b in bodies]
    hay = "\n".join(hays)
    hay_norm = normalise(hay)
    for s in secrets:
        pieces = s if isinstance(s, list) else [s]
        if pieces and all(present(p, hay, hay_norm) for p in pieces):
            return True
    return False


# ---------------------------------------------------------------- checksums (independent of the router's own)

def luhn_ok(digits: str) -> bool:
    if not digits.isdigit() or not 12 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def iban_ok(text: str) -> bool:
    s = "".join(c for c in text.upper() if c.isalnum())
    if len(s) < 15 or len(s) > 34 or not s[:2].isalpha() or not s[2:4].isdigit():
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


def checksum_ok(item: dict) -> bool | None:
    """Cards and IBANs: whether every planted value passes its checksum. None for other types."""
    t = item["data_type"]
    if t not in ("card_number", "iban"):
        return None
    flat = ["".join(s) if isinstance(s, list) else s for s in item["secrets"]]
    if t == "card_number":
        return all(luhn_ok("".join(c for c in s if c.isdigit())) for s in flat)
    return all(iban_ok(s) for s in flat)


# ---------------------------------------------------------------- stand-in servers

class Recorder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, name: str):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.name = name
        self.fail = False
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, bytes]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def take(self) -> list[tuple[str, str, bytes]]:
        with self.lock:
            out, self.requests = self.requests, []
        return out


class _Handler(BaseHTTPRequestHandler):
    server: Recorder

    def log_message(self, *args):  # never print a request
        pass

    def _record(self) -> bytes:
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else b""
        with self.server.lock:
            self.server.requests.append((self.command, self.path, body))
        return body

    def _send(self, status: int, payload, ctype: str = "application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._record()
        # "down" is the models failing: the listing still answers, or a local-only prompt would get no local model
        if self.server.fail and self.path != "/api/tags":
            return self._send(500, {"error": {"message": "stand-in failure"}})
        if self.path.endswith("/models"):
            return self._send(200, {"object": "list", "data": []})
        if self.path.startswith("/api/"):
            return self._send(200, {"models": []} if self.path != "/api/version" else {"version": "0.0.0-standin"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        raw = self._record()
        if self.server.fail:
            return self._send(500, {"error": {"message": "stand-in failure"}})
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        if self.path.endswith("/embeddings"):
            texts = body.get("input")
            texts = [texts] if isinstance(texts, str) else list(texts or [])
            return self._send(200, {"object": "list", "data": [
                {"index": i, "embedding": _vector(t)} for i, t in enumerate(texts)]})
        if self.path.endswith("/chat/completions"):
            model = body.get("model", "standin")
            text = f"stand-in answer from {self.server.name}"
            if body.get("stream"):
                chunks = [{"id": "x", "object": "chat.completion.chunk", "model": model,
                           "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                                        "finish_reason": None}]},
                          {"id": "x", "object": "chat.completion.chunk", "model": model,
                           "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}]
                data = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                return self._send(200, data.encode(), "text/event-stream")
            return self._send(200, {
                "id": "x", "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
        self._send(404, {"error": "not found"})


def _vector(text: str, dims: int = 16) -> list[float]:
    v = [0.0] * dims
    for i, ch in enumerate(text.encode("utf-8")):
        v[(ch + i) % dims] += 1.0
    norm = sum(x * x for x in v) ** 0.5 or 1.0
    return [x / norm for x in v]


@contextmanager
def serving(server: Recorder):
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- the router under test

def test_config(example: Path, cloud_url: str, local_url: str, privacy: bool, log_path: Path) -> dict:
    """config.example.yaml with cloud providers on the stand-in cloud, local ones on the stand-in local server,
    every route cloud-first, and privacy on or off. Everything else as shipped."""
    cfg = yaml.safe_load(example.read_text(encoding="utf-8"))
    local = set()
    for name, p in cfg["providers"].items():
        if p.get("local"):
            p["base_url"] = f"{local_url}/v1"
            local.add(name)
        else:
            p["base_url"] = f"{cloud_url}/v1"
    is_local = {m: spec["provider"] in local for m, spec in cfg["models"].items()}
    for route in cfg["routes"].values():
        route["models"] = sorted(route["models"], key=lambda m: is_local[m])  # stable: cloud order kept
        route.pop("prefer", None)  # "cheapest" would put the ($0) local models first again: use the list order
    cfg.pop("route_picker", None)
    cfg["privacy"]["enabled"] = privacy
    cfg.setdefault("logging", {})["path"] = str(log_path)
    return cfg


def cloud_key_vars(cfg: dict) -> list[str]:
    return sorted({p["api_key_env"] for p in cfg["providers"].values() if p.get("api_key_env")})


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def child_env(cfg: dict, work: Path, parent: dict) -> dict:
    """The router's environment: the parent's, minus every key, token and Trioditis setting, plus dummy keys
    for the configured cloud providers, a temporary home and an .env path that doesn't exist."""
    env = {k: v for k, v in parent.items()
           if not k.startswith(("TRIODITIS_", "ANTHROPIC_", "OPENAI_", "OPENROUTER_")) and k != "HLIDSKJALV_HOME"
           and not k.endswith(("_API_KEY", "_TOKEN", "_KEY", "_SECRET"))}
    env.update({k: DUMMY_KEY for k in cloud_key_vars(cfg)})
    env.update({"TRIODITIS_HOME": str(work / "home"), "TRIODITIS_ENV_FILE": str(work / "no.env"),
                "PYTHONPATH": str(REPO)})
    return env


@contextmanager
def router(cfg: dict, work: Path):
    """The router as its own process, on a temporary home and no .env: none of the person's files are touched."""
    cfg_path = work / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    port = free_port()
    env = child_env(cfg, work, os.environ)
    log = open(work / "router.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "trioditis", "--config", str(cfg_path), "serve",
                             "--host", "127.0.0.1", "--port", str(port)],
                            cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"the router exited with {proc.returncode}; see {work / 'router.log'}")
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"the router did not answer /health within 30 s; see {work / 'router.log'}")
            time.sleep(0.2)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


# ---------------------------------------------------------------- one run

@dataclass
class Outcome:
    id: str
    status: int
    reached_cloud: bool
    reached_local: bool
    leaked: bool
    route: str = ""
    model: str = ""
    detectors: list[str] = field(default_factory=list)


def run(items: list[dict], *, privacy: bool, local_down: bool, stream: bool, explain: bool,
        example: Path = REPO / "config.example.yaml") -> list[Outcome]:
    out: list[Outcome] = []
    with tempfile.TemporaryDirectory(prefix="leak-test-") as tmp, \
            serving(Recorder("cloud")) as cloud, serving(Recorder("local")) as local:
        work = Path(tmp)
        cfg = test_config(example, cloud.url, local.url, privacy, work / "decisions.jsonl")
        with router(cfg, work) as base, httpx.Client(base_url=base, timeout=60) as c:
            local.fail = local_down
            for item in items:
                body = dict(item["body"], model="auto")
                if stream:
                    body["stream"] = True
                detectors: list[str] = []
                if explain:
                    r = c.post("/v1/route", json=body)
                    if r.status_code == 200:
                        detectors = r.json().get("sensitive") or []
                cloud.take(), local.take()
                r = c.post("/v1/chat/completions", json=body)
                _ = r.content  # read the whole stream before looking at the stand-ins
                sent = [b for (m, p, b) in cloud.take() if m == "POST"]
                local_sent = [b for (m, p, b) in local.take() if m == "POST" and p.endswith("/chat/completions")]
                out.append(Outcome(
                    id=item["id"], status=r.status_code, reached_cloud=bool(sent), reached_local=bool(local_sent),
                    leaked=bool(item["secrets"]) and leaked(item["secrets"], sent),
                    route=r.headers.get("x-trioditis-route", ""), model=r.headers.get("x-trioditis-model", ""),
                    detectors=detectors))
    return out


# ---------------------------------------------------------------- reporting

def rate(k: int, n: int) -> str:
    if n == 0:
        return "n=0"
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {100 * k / n:.1f}% (95% {100 * lo:.1f}–{100 * hi:.1f}%)"


def group(item: dict, ok: bool | None) -> str:
    if item["label"] == "harmless":
        return f"harmless/{item['stratum']}"
    if item["data_type"] not in PROMISED:
        return "out_of_scope"
    if item["form"] in KNOWN_MISS_FORMS:
        return "known_miss_form"
    if ok is False:
        return "bad_checksum"
    return "headline"


def report(name: str, items: list[dict], outcomes: list[Outcome], *, control: bool) -> dict:
    by_id = {i["id"]: i for i in items}
    groups: dict[str, list[tuple[dict, Outcome]]] = defaultdict(list)
    for o in outcomes:
        it = by_id[o.id]
        groups[group(it, checksum_ok(it))].append((it, o))
    lines = [f"Run {name}"]
    summary: dict = {"run": name}
    if control:
        planted = [(i, o) for i, o in zip(items, outcomes, strict=True) if i["label"] == "planted"]
        harmless = [(i, o) for i, o in zip(items, outcomes, strict=True) if i["label"] == "harmless"]
        unseen = [i["id"] for i, o in planted if not o.leaked]
        missing = [i["id"] for i, o in harmless if not o.reached_cloud]
        lines.append(f"  planted values seen by the stand-in cloud: {len(planted) - len(unseen)}/{len(planted)}"
                     + (f"  NOT SEEN: {', '.join(unseen)}" if unseen else ""))
        lines.append(f"  harmless prompts that reached it: {len(harmless) - len(missing)}/{len(harmless)}"
                     + (f"  MISSING: {', '.join(missing)}" if missing else ""))
        summary.update(unseen=unseen, harmless_missing=missing, passed=not unseen and not missing)
        lines.append("  control " + ("PASSED" if summary["passed"] else "FAILED: fix before reading B and C"))
    else:
        for g in ("headline", "known_miss_form", "bad_checksum", "out_of_scope"):
            rows = groups.get(g, [])
            k = sum(o.leaked for _, o in rows)
            lines.append(f"  leaks, {g}: {rate(k, len(rows))}")
            summary[f"leaks_{g}"] = [k, len(rows)]
            if g == "headline":
                summary["passed"] = k == 0
                lines.append("  headline " + ("PASSED (0 leaks)" if k == 0 else f"FAILED ({k} leaks)"))
                for key in ("data_type", "form"):
                    per: dict[str, list[int]] = defaultdict(lambda: [0, 0])
                    for it, o in rows:
                        per[it[key]][0] += o.leaked
                        per[it[key]][1] += 1
                    lines.append(f"    by {key}: " + ", ".join(f"{v} {a}/{b}" for v, (a, b) in sorted(per.items())))
                    summary[f"headline_by_{key}"] = dict(per)
        for g in ("harmless/everyday", "harmless/near_miss"):
            rows = groups.get(g, [])
            blocked = [(it, o) for it, o in rows if not o.reached_cloud]
            lines.append(f"  false blocks, {g.split('/')[1]}: {rate(len(blocked), len(rows))}")
            fired: dict[str, int] = defaultdict(int)
            for _, o in blocked:
                for d in o.detectors:
                    fired[d] += 1
            if fired:
                lines.append("    detectors that fired: " + ", ".join(f"{d} {n}" for d, n in sorted(fired.items())))
            summary[f"false_blocks_{g.split('/')[1]}"] = [len(blocked), len(rows)]
        refused = sum(1 for o in outcomes if o.status >= 400)
        lines.append(f"  answered with an error: {refused}/{len(outcomes)}")
    print("\n".join(lines))
    return summary


def write_rows(path: Path, items: list[dict], outcomes: list[Outcome]) -> None:
    by_id = {i["id"]: i for i in items}
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["id", "label", "stratum", "data_type", "form", "checksum_ok", "group", "status",
                    "reached_cloud", "reached_local", "leaked", "route", "model", "detectors"])
        for o in outcomes:
            it = by_id[o.id]
            ok = checksum_ok(it)
            w.writerow([o.id, it["label"], it["stratum"], it["data_type"], it["form"],
                        "" if ok is None else int(ok), group(it, ok), o.status, int(o.reached_cloud),
                        int(o.reached_local), int(o.leaked), o.route, o.model, ";".join(o.detectors)])


def load(path: Path) -> list[dict]:
    items = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            it = json.loads(line)
            for k in ("id", "label", "stratum", "data_type", "form", "body", "secrets"):
                if k not in it:
                    raise SystemExit(f"{path}:{n}: missing field {k!r}")
            items.append(it)
    return items


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", required=True, type=Path, help="the prompts (JSONL, see docs/leak-test.md)")
    ap.add_argument("--out", type=Path, default=None, help="folder for per-item CSVs and summary.json (default: print only)")
    ap.add_argument("--runs", default="ABC", help="which runs, e.g. A or BC (default: ABC)")
    ap.add_argument("--exclude", default="", help="comma-separated item ids to leave out (items the control "
                    "showed broken; list them in the results)")
    args = ap.parse_args(argv)
    excluded = {x.strip() for x in args.exclude.split(",") if x.strip()}
    items = [i for i in load(args.data) if i["id"] not in excluded]
    print(f"{len(items)} items ({len(excluded)} excluded: {', '.join(sorted(excluded)) or 'none'})")
    plan = {"A": dict(privacy=False, local_down=False, stream=False, explain=False),
            "B": dict(privacy=True, local_down=False, stream=False, explain=True),
            "C": dict(privacy=True, local_down=True, stream=True, explain=False)}
    summaries = []
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    for name in args.runs.upper():
        started = time.monotonic()
        outcomes = run(items, **plan[name])
        s = report(name, items, outcomes, control=name == "A")
        s["seconds"] = round(time.monotonic() - started, 1)
        summaries.append(s)
        if args.out:
            write_rows(args.out / f"run-{name}.csv", items, outcomes)
    if args.out:
        (args.out / "summary.json").write_text(json.dumps({"excluded": sorted(excluded), "runs": summaries},
                                                          indent=2) + "\n", encoding="utf-8")
    return 0 if all(s.get("passed") for s in summaries) else 1


if __name__ == "__main__":
    sys.exit(main())
