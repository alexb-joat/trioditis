# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Ollama can list a model it runs on its own servers (`remote_host` in /api/tags), and sends any name ending
`:cloud` or `-cloud` there whether listed or not. A `local: true` provider must not make such a model local:
no local-only prompt may reach it. The stand-in server is on 127.0.0.1; no model runs and nothing goes out."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from trioditis.app import create_app
from trioditis.config import parse_config

CARD = "Charge card 4111 1111 1111 1111 again"  # the card detector fires
AWAY = "away:1b"
UNLISTED = "big:120b-cloud"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Ollama:
    def __init__(self):
        self.asked: list[tuple[str, str]] = []  # (path, model) of every POST: each one carries prompt text
        self.tags_status = 200
        self.here_status = 200
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, status, doc):
                out = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                if self.path == "/api/tags":
                    self.send(stand_in.tags_status, {"models": [
                        {"name": "here:1b", "model": "here:1b"},
                        {"name": AWAY, "model": AWAY, "remote_host": "https://ollama.example:443",
                         "remote_model": "away"}]})
                elif self.path == "/v1/models":
                    self.send(200, {"data": [{"id": "here:1b"}, {"id": AWAY}]})
                else:
                    self.send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stand_in.asked.append((self.path, body["model"]))
                if self.path == "/v1/embeddings":
                    self.send(200, {"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(body["input"]))]})
                elif body["model"] == "here:1b" and stand_in.here_status != 200:
                    self.send(stand_in.here_status, {"error": "busy"})
                else:
                    self.send(200, {"choices": [{"index": 0, "finish_reason": "stop",
                                                 "message": {"role": "assistant", "content": "code"}}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def models_asked(self):
        return [m for _, m in self.asked]


@pytest.fixture
def ollama():
    s = Ollama()
    yield s
    s.server.shutdown()
    s.server.server_close()


def config(ollama, tmp_path, models, *, local_only=False, **over):
    return parse_config({
        "providers": {"ollama": {"base_url": ollama.url, "local": True}},
        "models": {name: {"provider": "ollama", "id": tag} for name, tag in models.items()},
        "routes": {"code": {"models": list(models), "local_only": local_only, "description": "code",
                            "examples": ["fix this bug"]}},
        "default_route": "code",
        "logging": {"path": str(tmp_path / "decisions.jsonl")},
        **over,
    })


async def ask(cfg, text, model="auto"):
    app = create_app(cfg)  # the real transport, to the stand-in on 127.0.0.1
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
        return await c.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": text}]})


BOTH = {"away": AWAY, "here": "here:1b"}


@pytest.mark.anyio
@pytest.mark.parametrize("tag", [AWAY, UNLISTED, "Away:1B", "library/away:1b"])
async def test_a_sensitive_prompt_skips_a_model_that_runs_elsewhere(ollama, tmp_path, tag):
    r = await ask(config(ollama, tmp_path, {"away": tag, "here": "here:1b"}), CARD)
    assert r.status_code == 200
    assert ollama.models_asked() == ["here:1b"]


@pytest.mark.anyio
async def test_a_local_only_route_skips_it_too(ollama, tmp_path):
    r = await ask(config(ollama, tmp_path, BOTH, local_only=True), "hello")
    assert r.status_code == 200 and ollama.models_asked() == ["here:1b"]


@pytest.mark.anyio
@pytest.mark.parametrize("model", ["auto", "away"])
async def test_with_no_other_model_the_prompt_is_refused(ollama, tmp_path, model):
    r = await ask(config(ollama, tmp_path, {"away": AWAY}), CARD, model)
    assert r.status_code == 422 and ollama.asked == []


@pytest.mark.anyio
async def test_a_failing_local_model_does_not_fall_back_to_it(ollama, tmp_path):
    ollama.here_status = 500
    r = await ask(config(ollama, tmp_path, {"here": "here:1b", "away": AWAY}), CARD)
    assert r.status_code >= 500 and ollama.models_asked() == ["here:1b"]


@pytest.mark.anyio
async def test_a_listing_that_fails_counts_as_not_local(ollama, tmp_path):
    ollama.tags_status = 500
    r = await ask(config(ollama, tmp_path, BOTH), CARD)
    assert r.status_code == 422 and ollama.asked == []


@pytest.mark.anyio
async def test_a_server_with_no_ollama_listing_stays_local(ollama, tmp_path):
    ollama.tags_status = 404
    r = await ask(config(ollama, tmp_path, {"here": "here:1b"}), CARD)
    assert r.status_code == 200 and ollama.models_asked() == ["here:1b"]


@pytest.mark.anyio
async def test_an_ordinary_prompt_still_uses_it(ollama, tmp_path):
    r = await ask(config(ollama, tmp_path, BOTH), "hello")
    assert r.status_code == 200 and ollama.models_asked() == [AWAY]


@pytest.mark.anyio
async def test_a_remote_picker_and_embedder_get_no_prompt(ollama, tmp_path):
    cfg = config(ollama, tmp_path, {"here": "here:1b"},
                 embeddings={"provider": "ollama", "model": AWAY},
                 route_picker={"provider": "ollama", "model": UNLISTED, "timeout_ms": 2000})
    r = await ask(cfg, CARD)
    assert r.status_code == 200
    assert ollama.asked == [("/v1/chat/completions", "here:1b")]


def real_probe(monkeypatch):
    monkeypatch.setattr("trioditis.localcheck._client", lambda **kw: httpx.Client(**kw))


def run_cli(monkeypatch, capsys, cfg, *argv):
    from trioditis import __main__
    monkeypatch.setattr(__main__, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr("sys.argv", ["trioditis", *argv])
    __main__.main()
    return capsys.readouterr().out


def test_check_names_the_remote_models(ollama, tmp_path, monkeypatch, capsys):
    real_probe(monkeypatch)
    cfg = config(ollama, tmp_path, {**BOTH, "big": UNLISTED}, embeddings={"provider": "ollama", "model": AWAY})
    out = run_cli(monkeypatch, capsys, cfg, "check")
    rows = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ") and line.split()}
    assert "remote" in rows["away"] and "ollama.example" in rows["away"]
    assert "remote" in rows["big"] and "cloud" in rows["big"]
    assert "local" in rows["here"] and "ready" in rows["here"]
    assert f"embeddings: {AWAY} is not used" in " ".join(out.split())


def test_route_dry_run_leaves_it_out(ollama, tmp_path, monkeypatch, capsys):
    real_probe(monkeypatch)
    out = run_cli(monkeypatch, capsys, config(ollama, tmp_path, BOTH), "explain", CARD)
    assert "skip away: runs on another server" in out and ollama.asked == []


def test_the_local_judge_refuses_it(ollama, tmp_path):
    from trioditis.oversee import JudgeError, ollama_judge
    with pytest.raises(JudgeError, match="runs on another server"):
        ollama_judge(config(ollama, tmp_path, BOTH), AWAY, 5)([{"id": 1}])
    assert ollama.asked == []


@pytest.mark.anyio
async def test_an_address_httpx_cannot_parse_is_not_settled(ollama):
    from trioditis.router import fetch_tags

    class Broken:
        async def get(self, *a, **kw):
            raise httpx.InvalidURL("bad")

    cfg = parse_config({"providers": {"ollama": {"base_url": ollama.url, "local": True}},
                        "models": {"m": {"provider": "ollama", "id": "m"}},
                        "routes": {"code": {"models": ["m"]}}, "default_route": "code"})
    assert await fetch_tags(Broken(), cfg.providers["ollama"]) is None
