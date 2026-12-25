# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a person meets in their first hour with the README: each test is a place where the published 1.4.0 misled
(23 December 2026, with stand-in servers for Ollama and Anthropic)."""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

import httpx
import pytest

from trioditis.__main__ import build_parser, main
from trioditis_metrics.db import MetricsDB

from .test_remote_models import run_cli
from .test_trioditis import BASE, body, cfg, make_client, not_ollama


@pytest.fixture
def data_folder(tmp_path, monkeypatch):
    """Caps, prices and calls in a folder of the test's own."""
    monkeypatch.delenv("TRIODITIS_DATABASE_URL", raising=False)
    monkeypatch.setattr("trioditis_metrics.prices.DEFAULT_PRICES_PATH", tmp_path / "prices.json")
    monkeypatch.setattr("trioditis_metrics.guard.DEFAULT_CONFIG_PATH", tmp_path / "budget.json")
    return tmp_path


def flat(text: str) -> str:
    return " ".join(text.split())


def usage_of(folder, monkeypatch, capsys, *argv) -> str:
    monkeypatch.setattr("sys.argv", ["trioditis", "usage", "--db", str(folder / "metrics.db"), *argv])
    with pytest.raises(SystemExit) as done:
        main()
    assert not done.value.code
    return flat(capsys.readouterr().out)


# ------------------------------------------------------------------ a key, but no price: the caps can't hold

def test_check_says_the_caps_cannot_hold_a_cloud_model_without_a_price(data_folder, monkeypatch, capsys):
    monkeypatch.setenv("CLOUD_KEY", "made-up")
    out = flat(run_cli(monkeypatch, capsys, cfg(), "check"))
    assert "spending caps for cloud: $1 a day" in out
    assert "warning: no price for big in" in out and "count $0 toward the caps" in out


def test_check_is_quiet_about_prices_when_they_are_there_or_the_key_is_not(data_folder, monkeypatch, capsys):
    monkeypatch.delenv("CLOUD_KEY", raising=False)
    assert "no price" not in run_cli(monkeypatch, capsys, cfg(), "check")  # a model without a key is never called
    monkeypatch.setenv("CLOUD_KEY", "made-up")
    (data_folder / "prices.json").write_text('{"big": {"input": 1, "output": 2}}', encoding="utf-8")
    assert "no price" not in run_cli(monkeypatch, capsys, cfg(), "check")


@pytest.mark.parametrize("budget, counts", [(None, "$0"), ('{"assume_unpriced_usd": 0.05}', "$0.05")])
def test_usage_says_what_a_call_without_a_price_counts_toward_the_caps(data_folder, monkeypatch, capsys, budget, counts):
    if budget:
        (data_folder / "budget.json").write_text(budget, encoding="utf-8")
    db = MetricsDB(data_folder / "metrics.db")
    db.record({"route": "code", "model": "big", "provider": "cloud", "local": False, "status": 200, "unpriced": True,
               "usage": {"prompt_tokens": 20, "completion_tokens": 9}}, ts=time.time())
    db.close()
    out = usage_of(data_folder, monkeypatch, capsys)
    assert "1 cloud call(s) had no price" in out and f"counts {counts} toward the spending caps" in out


# ------------------------------------------------------------------ refusals that name the way out

def refused(request):
    raise AssertionError("nothing goes upstream")


def message(answer, status: int) -> str:
    assert answer.status_code == status, answer.text
    return answer.json()["error"]["message"]


def test_a_private_prompt_sent_to_a_cloud_model_by_name_is_told_to_use_auto():
    # It said "no local model can serve this request ... add a local model", to someone who had two.
    said = message(make_client(refused).post("/v1/chat/completions", json=body("mail jane@corp.com", model="big")), 422)
    assert "email" in said and "big is a cloud model" in said and "auto" in said
    assert "add a local model" not in said and "jane" not in said


def test_a_private_prompt_no_local_model_fits_says_why_each_one_was_left_out():
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    small = {**BASE["models"]["small"], "capabilities": []}
    c = make_client(not_ollama(refused), cfg(models={**BASE["models"], "small": small}))
    said = message(c.post("/v1/chat/completions", json=body("python bug: jane@corp.com", tools=tools)), 422)
    assert "email" in said and "coder: no tool calling" in said and "remove the sensitive data" in said
    assert "provider's key" not in said and "jane" not in said  # big has no key either; one would not help


@pytest.mark.parametrize("asked, words", [
    ("gpt-9", ["unknown model 'gpt-9'", "auto", "route/<name>", "/v1/models"]),
    ("route/coed", ["unknown route 'coed'", "code, quick"]),
])
def test_an_unknown_name_is_answered_with_the_names_that_work(asked, words):
    said = message(make_client(refused).post("/v1/chat/completions", json=body("hello", model=asked)), 404)
    assert all(w in said for w in words), said


@pytest.mark.parametrize("method, path, status", [
    ("POST", "/chat/completions", 404),      # a base URL without /v1, the usual slip
    ("POST", "/v1/completions", 404), ("GET", "/", 404), ("GET", "/v1/chat/completions", 405),
])
def test_a_wrong_address_is_answered_with_the_right_one(method, path, status):
    said = message(make_client(refused).request(method, path, json={} if method == "POST" else None), status)
    assert "/v1/chat/completions" in said and "base URL" in said


def test_a_missing_router_key_names_the_setting(monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", "k" * 40)
    said = message(make_client(refused).post("/v1/chat/completions", json=body("hello")), 401)
    assert said.startswith("invalid or missing API key") and "TRIODITIS_API_KEY" in said and "kkk" not in said


# ------------------------------------------------------------------ reports and help a newcomer can read

@pytest.mark.parametrize("by, row", [("model", "none"), ("provider", "-")])
def test_usage_explains_the_row_of_calls_no_model_answered(data_folder, monkeypatch, capsys, by, row):
    metrics = MetricsDB(data_folder / "metrics.db")
    c = make_client(not_ollama(lambda req: httpx.Response(500)), metrics=metrics)
    assert c.post("/v1/chat/completions", json=body("hello")).status_code == 502
    assert c.post("/v1/chat/completions", json=body("mail jane@corp.com", model="big")).status_code == 422
    metrics.close()
    out = usage_of(data_folder, monkeypatch, capsys, "--by", by)
    assert f"{row} 1 1 " in out                    # the 502; the refused one is only in the decision log
    assert f"'{row}': no model answered" in out and "Refused requests are not counted here" in out


def test_usage_explains_no_row_when_every_call_was_answered(data_folder, monkeypatch, capsys):
    db = MetricsDB(data_folder / "metrics.db")
    db.record({"route": "quick", "model": "small", "provider": "local", "local": True, "status": 200}, ts=time.time())
    db.close()
    assert "no model answered" not in usage_of(data_folder, monkeypatch, capsys)


def test_every_option_and_argument_has_a_help_text():
    bare, todo = [], [("trioditis", build_parser())]
    while todo:
        name, parser = todo.pop()
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                todo += [(f"{name} {n}", p) for n, p in a.choices.items()]
            elif not a.help:
                bare.append(f"{name} {'/'.join(a.option_strings) or a.dest}")
    assert not bare, f"--help shows these with no explanation: {bare}"


@pytest.mark.parametrize("path", ["/", "/v1", "/v1/"])
def test_the_base_url_opened_in_a_browser_says_it_runs_and_names_its_own_port(path):
    # It said to add /v1 to an address that had it, and named port 8787 whatever the port was.
    client = make_client(refused)
    client.base_url = "http://127.0.0.1:18987"
    said = message(client.get(path), 404)
    assert said.startswith("Trioditis is running") and "http://127.0.0.1:18987/v1" in said and "8787/" not in said
    assert "/v1/chat/completions" in said and "base URL" in said


def test_any_wrong_address_names_the_port_in_use():
    client = make_client(refused)
    client.base_url = "http://localhost:18987"
    said = message(client.post("/chat/completions", json={}), 404)
    assert "http://localhost:18987/v1" in said and "8787/" not in said


# ------------------------------------------------------------------ a stranger whose models are not the template's

def served(*names, **extra):
    """/api/tags entries as Ollama writes them."""
    return [{"name": n, "model": n, "size": 1000 * (i + 1), **extra.get(n, {})} for i, n in enumerate(names)]


class Stranger:
    """A stand-in Ollama on 127.0.0.1 with its own models. No model runs; every POST is noted."""

    def __init__(self, tags, capabilities=None):
        self.tags, self.asked, stand_in = tags, [], self
        capabilities = capabilities or {}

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
                    self.send(200, {"models": stand_in.tags})
                elif self.path == "/v1/models":
                    self.send(200, {"data": [{"id": m["name"]} for m in stand_in.tags]})
                elif self.path == "/api/ps":
                    self.send(200, {"models": []})
                else:
                    self.send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = body.get("model")
                if self.path == "/api/show":
                    self.send(200, {"capabilities": capabilities.get(name, ["completion"])})
                    return
                stand_in.asked.append((self.path, name))
                if name not in [m["name"] for m in stand_in.tags]:
                    self.send(404, {"error": "model not found"})
                elif self.path == "/v1/embeddings":
                    self.send(200, {"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(body["input"]))]})
                else:
                    self.send(200, {"choices": [{"index": 0, "finish_reason": "stop",
                                                 "message": {"role": "assistant", "content": "ok"}}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.root = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


THEIRS = ("qwen3:8b", "gemma3:4b", "nomic-embed-text:latest")


@pytest.fixture
def stranger(data_folder, monkeypatch):
    monkeypatch.setattr("trioditis.localcheck._client", lambda **kw: httpx.Client(**kw))
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "TRIODITIS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    started = []

    def start(*args, **kwargs):
        started.append(Stranger(*args, **kwargs))
        return started[-1]

    yield start
    for s in started:
        s.close()


def template_at(folder, root):
    """The packaged config, pointed at the stand-in."""
    text = (resources.files("trioditis") / "templates" / "config.example.yaml").read_text(encoding="utf-8")
    path = folder / "config.yaml"
    path.write_text(text.replace("http://localhost:11434", root), encoding="utf-8")
    return path


def check_of(monkeypatch, capsys, path) -> str:
    monkeypatch.setattr("sys.argv", ["trioditis", "--config", str(path), "check"])
    main()
    return capsys.readouterr().out


def test_check_names_the_models_the_config_leaves_out_and_says_first_that_none_is_ready(stranger, data_folder,
                                                                                       monkeypatch, capsys):
    server = stranger(served(*THEIRS, "big:120b-cloud"))
    out = check_of(monkeypatch, capsys, template_at(data_folder, server.root))
    lines = out.splitlines()
    assert lines[1].startswith("no model is ready")  # above the rows, not under them
    said = flat(out)
    assert "on ollama but not in config.yaml: gemma3:4b, qwen3:8b" in said and "big:120b-cloud" not in said
    assert server.asked == []


def test_check_keeps_quiet_when_every_model_on_the_server_is_configured(stranger, data_folder, monkeypatch, capsys):
    server = stranger(served("llama3.2:3b", "nomic-embed-text:latest"))
    out = check_of(monkeypatch, capsys, template_at(data_folder, server.root))
    assert "not in config.yaml" not in out and "no model is" not in out
