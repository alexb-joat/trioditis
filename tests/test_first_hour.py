# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a person meets in their first hour with the README: each test is a place where the published 1.4.0 misled
(23 December 2026, with stand-in servers for Ollama and Anthropic)."""
import argparse
import asyncio
import dataclasses
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

import httpx
import pytest

from trioditis.__main__ import build_parser, main
from trioditis.app import create_app
from trioditis.config import load_config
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
    return [{"name": n, "model": n, "size": 1000 * (i + 1), "digest": f"{i + 1:064x}", **extra.get(n, {})}
            for i, n in enumerate(names)]


class Stranger:
    """A stand-in Ollama on 127.0.0.1 with its own models. No model runs; every POST is noted."""

    def __init__(self, tags, capabilities=None, native=None):
        """`native`: {path: answer} for a server's own listing, beside the OpenAI-style one."""
        self.tags, self.asked, stand_in = tags, [], self
        native = native or {}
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
                if self.path in native:
                    self.send(200, native[self.path])
                elif self.path == "/api/tags":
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


def lm_studio(*names, version="v1"):
    """LM Studio's own listing beside /v1/models: 0.4.0 and later, or (`v0`) 0.3.6 and later."""
    if version == "v1":
        return {"/api/v1/models": {"models": [{"type": "llm", "key": n} for n in names]}}
    return {"/api/v0/models": {"object": "list", "data": [{"id": n, "type": "llm", "state": "not-loaded"}
                                                          for n in names]}}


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


# ------------------------------------------------------------------ init writes the models that are there

def init_of(monkeypatch, capsys, folder, *argv) -> str:
    monkeypatch.setattr("sys.argv", ["trioditis", "init", "--dir", str(folder), *argv])
    with pytest.raises(SystemExit) as done:
        main()
    assert not done.value.code
    return capsys.readouterr().out


def servers(monkeypatch, **roots):
    """Where `init` looks: the stand-ins, and a closed port for the rest."""
    from trioditis import discover
    monkeypatch.setattr(discover, "SERVERS", {p: f"{roots.get(p, 'http://127.0.0.1:9')}/v1" for p in discover.SERVERS})


def template_text() -> str:
    return (resources.files("trioditis") / "templates" / "config.example.yaml").read_text(encoding="utf-8")


async def asked_of(app, *texts) -> list[int]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
        return [(await c.post("/v1/chat/completions",
                              json={"model": "auto", "messages": [{"role": "user", "content": t}]})).status_code
                for t in texts]


def test_the_stranger_gets_two_models_that_answer_and_a_private_prompt_stays(stranger, data_folder, monkeypatch,
                                                                                   capsys):
    server = stranger(served(*THEIRS, "big:120b-cloud", "far:1b", **{"far:1b": {"remote_host": "https://x.example"}}),
                      {"qwen3:8b": ["completion", "tools", "thinking"], "gemma3:4b": ["completion", "vision"],
                       "nomic-embed-text:latest": ["embedding"]})
    servers(monkeypatch, ollama=server.root)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    assert "found 2 local model(s)" in said and "skill unknown, so general questions only" in said
    assert "left out: big:120b-cloud" in said and "left out: far:1b on ollama runs on another server" in said
    path = data_folder / "new" / "config.yaml"
    loaded = load_config(str(path))
    local = {m.upstream_id: (m.capabilities, name) for name, m in loaded.models.items()
             if loaded.providers[m.provider].local}
    assert {k: set(v[0]) for k, v in local.items()} == {"qwen3:8b": {"tools"}, "gemma3:4b": {"vision"}}
    assert [r for r, route in loaded.routes.items() if any(v[1] in route.models for v in local.values())] == ["quick"]
    assert loaded.embeddings.model == "nomic-embed-text:latest"

    checked = flat(check_of(monkeypatch, capsys, path))
    assert "2 of 5 models confirmed ready" in checked and "no model is" not in checked

    app = create_app(dataclasses.replace(loaded, logging=dataclasses.replace(loaded.logging, path=None)))
    assert asyncio.run(asked_of(app, "What is the capital of Portugal?", "Charge card 4111 1111 1111 1111 again",
                                "Why does my python function raise KeyError? jane@corp.com")) == [200, 200, 200]
    assert {name for path_, name in server.asked if path_ == "/v1/chat/completions"} <= {"qwen3:8b", "gemma3:4b"}


def test_init_leaves_an_existing_config_byte_for_byte_and_asks_no_server(stranger, data_folder, monkeypatch, capsys):
    from trioditis import discover
    monkeypatch.setattr(discover, "find", lambda: pytest.fail("asked a server"))
    mine = b"# mine\r\nproviders: {}\n\xd0\x9f"
    (data_folder / "config.yaml").write_bytes(mine)
    out = init_of(monkeypatch, capsys, data_folder)
    assert (data_folder / "config.yaml").read_bytes() == mine and "kept" in out


@pytest.mark.parametrize("argv", [(), ("--no-detect",)])
def test_init_with_no_server_writes_the_example_config_and_says_what_to_do(data_folder, monkeypatch, capsys, argv):
    monkeypatch.setattr("trioditis.localcheck._client", lambda **kw: httpx.Client(**kw))
    servers(monkeypatch)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new", *argv))
    assert (data_folder / "new" / "config.yaml").read_text(encoding="utf-8") == template_text()
    assert ("ollama pull llama3.2:3b" in said) is not bool(argv)


def test_init_asks_lm_studio_when_ollama_has_nothing_and_says_what_lm_link_does(stranger, data_folder, monkeypatch,
                                                                               capsys):
    names = ("some-model-7b", "text-embedding-nomic-embed-text-v1.5")
    server = stranger(served(*names), native=lm_studio(*names))
    servers(monkeypatch, lmstudio=server.root)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    loaded = load_config(str(data_folder / "new" / "config.yaml"))
    assert loaded.providers["lmstudio"].local and "ollama" not in loaded.providers
    assert loaded.models["local-general"].upstream_id == "some-model-7b"
    assert loaded.embeddings.model == "text-embedding-nomic-embed-text-v1.5"
    assert "lmstudio.ai/docs/developer/core/lmlink" in said


def test_init_does_not_call_an_unnamed_server_on_8080_local(stranger, data_folder, monkeypatch, capsys):
    server = stranger(served("gpt-4o"))  # a gateway's listing: nothing says llama-server
    servers(monkeypatch, llamacpp=server.root)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    assert "does not say it is llama-server" in said
    assert (data_folder / "new" / "config.yaml").read_text(encoding="utf-8") == template_text()


def local_providers(folder) -> list[str]:
    loaded = load_config(str(folder / "config.yaml"))
    return [name for name, p in loaded.providers.items() if p.local]


@pytest.mark.parametrize("native", [
    None,  # a gateway: only the OpenAI-style listing
    {"/api/v1/models": {"data": [{"id": "gpt-4o"}]}},  # a gateway that has a path of that name
    {"/api/v1/models": {"error": "Unexpected endpoint"}, "/api/v0/models": {"data": [{"id": "gpt-4o"}]}},
])
def test_init_does_not_call_a_server_on_1234_local_unless_it_lists_models_as_lm_studio_does(stranger, data_folder,
                                                                                         monkeypatch, capsys, native):
    server = stranger(served("gpt-4o"), native=native)
    servers(monkeypatch, lmstudio=server.root)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    assert "can't tell that it is LM Studio" in said and "not written as local" in said
    assert (data_folder / "new" / "config.yaml").read_text(encoding="utf-8") == template_text()


@pytest.mark.parametrize("missing", ["digest", "size"])
def test_init_does_not_call_a_server_on_11434_local_unless_it_lists_models_as_ollama_does(stranger, data_folder,
                                                                                        monkeypatch, capsys, missing):
    tags = served("llama3.2:3b", "nomic-embed-text:latest")
    for tag in tags:
        del tag[missing]  # a proxy that answers in Ollama's place and names its models, no more
    server = stranger(tags)
    servers(monkeypatch, ollama=server.root)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    assert "can't tell that it is Ollama" in said and "local: false" in said
    # The example config names Ollama's address, so it must not call that local either.
    assert local_providers(data_folder / "new") == []
    assert load_config(str(data_folder / "new" / "config.yaml")).embeddings is None
    assert server.asked == []


def on_11434(monkeypatch, answer):
    """Something on Ollama's port that `answer` speaks for; nothing on the others. No network is touched."""
    from trioditis import localcheck
    real = httpx.Client

    def handler(r):
        if r.url.port != 11434:
            raise httpx.ConnectError("refused", request=r)
        return answer(r)

    monkeypatch.setattr(localcheck, "_client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def silent(r):
    raise httpx.ReadTimeout("no answer", request=r)


@pytest.mark.parametrize("answer", [
    lambda r: httpx.Response(404, text="404 page not found"), lambda r: httpx.Response(401, json={"error": "no key"}),
    lambda r: httpx.Response(200, text="<html></html>"), lambda r: httpx.Response(200, json={}),
    lambda r: httpx.Response(302), lambda r: httpx.Response(200, text="9" * 5000), silent,
], ids=["404", "401", "html", "empty-object", "302", "huge-number", "no-answer"])
def test_init_does_not_call_11434_local_when_it_answers_without_a_model_list(data_folder, monkeypatch, capsys, answer):
    on_11434(monkeypatch, answer)
    said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    assert "can't tell that it is Ollama" in said and "local: false" in said
    assert not load_config(str(data_folder / "new" / "config.yaml")).providers["ollama"].local


def test_init_gives_up_on_a_server_that_never_finishes_and_calls_nothing_local(data_folder, monkeypatch, capsys):
    from trioditis import discover
    release = threading.Event()
    monkeypatch.setattr(discover, "LIMIT_S", 0.3)

    def stalls(r):
        release.wait(30)
        return httpx.Response(200, json={"models": []})

    on_11434(monkeypatch, stalls)
    started = time.monotonic()
    try:
        said = flat(init_of(monkeypatch, capsys, data_folder / "new"))
    finally:
        release.set()
    assert time.monotonic() - started < 10
    assert "gave up" in said and "local: false" in said
    assert local_providers(data_folder / "new") == []


def test_init_takes_lm_studio_when_the_server_on_11434_is_not_ollama(stranger, data_folder, monkeypatch, capsys):
    other = stranger([{"name": "gpt-4o"}])
    studio = stranger(served("some-model-7b"), native=lm_studio("some-model-7b"))
    servers(monkeypatch, ollama=other.root, lmstudio=studio.root)
    init_of(monkeypatch, capsys, data_folder / "new")
    assert local_providers(data_folder / "new") == ["lmstudio"]
    assert "ollama" not in load_config(str(data_folder / "new" / "config.yaml")).providers


def test_init_gives_a_catalog_model_its_own_route(stranger, data_folder, monkeypatch, capsys):
    server = stranger(served("llama3.2:3b", "qwen2.5-coder:7b", "deepseek-r1:8b", "odd\x1b[2Jname"))
    servers(monkeypatch, ollama=server.root)
    said = init_of(monkeypatch, capsys, data_folder / "new")
    assert "\x1b" not in said and "can't be written" in said
    assert "7 GB" not in said  # the download size belongs to the example config, not to the models that are there
    loaded = load_config(str(data_folder / "new" / "config.yaml"))
    assert loaded.routes["code"].models == ("claude-sonnet", "local-coder")
    assert loaded.routes["reasoning"].models == ("claude-sonnet", "local-reasoner")
    assert loaded.routes["quick"].models == ("local-general", "claude-haiku")
    assert loaded.routes["writing"].models == ("claude-sonnet", "local-general")
    assert loaded.embeddings is None


def test_init_writes_a_model_named_by_its_file_path(stranger, data_folder, monkeypatch, capsys):
    path = '/home/you/My Models/a "b" \u0436.gguf'
    server = stranger(served(path), native=lm_studio(path, version="v0"))  # an LM Studio before 0.4.0
    servers(monkeypatch, lmstudio=server.root)
    init_of(monkeypatch, capsys, data_folder / "new")
    assert load_config(str(data_folder / "new" / "config.yaml")).models["local-general"].upstream_id == path
