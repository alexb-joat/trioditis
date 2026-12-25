# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A route whose local model isn't pulled: another local model that is there answers, never a cloud one, and says so."""
import dataclasses
import json

import httpx
import pytest

from .test_trioditis import cfg, make_client, ok, overspent_db

MATHS = "prove that the square root of 2 is irrational"
CARD = " my card is 4111 1111 1111 1111"


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


class Ollama:
    """The stand-in server: 404 for a model it doesn't list, as Ollama answers."""

    def __init__(self, *pulled, remote=(), tags=True):
        self.pulled, self.remote, self.tags, self.asked = pulled, remote, tags, []

    def __call__(self, r: httpx.Request):
        if r.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": n, **({"remote_host": "https://ollama.example"} if n in self.remote else {})}
                for n in self.pulled]}) if self.tags else httpx.Response(404)
        model = json.loads(r.content)["model"]
        self.asked.append(model)
        return ok(model) if model in (*self.pulled, "big-1") else httpx.Response(404, json={"error": "not found"})


def settings(tmp_path, models=("thinker",), **over):
    config = cfg(logging={"path": str(tmp_path / "decisions.jsonl")}, models={
        "thinker": {"provider": "local", "id": "deepseek-r1:8b", "context_tokens": 100000},
        "small": {"provider": "local", "id": "llama3.2:3b", "capabilities": ["tools"]},
        "coder": {"provider": "local", "id": "qwen-coder:7b"},
        "big": {"provider": "cloud", "id": "big-1"},
    }, routes={
        "reasoning": {"models": list(models), "keywords": ["prove"]},
        "quick": {"models": ["big", "small"]},
    }, default_route="quick", **over)
    return config


def ask(client, text=MATHS, path="/v1/chat/completions", **kw):
    return client.post(path, json={"model": "auto", "messages": [{"role": "user", "content": text}], **kw})


def test_a_ready_local_model_answers_for_one_that_is_not_pulled(tmp_path):
    server = Ollama("llama3.2:3b", "qwen-coder:7b")
    r = ask(make_client(server, settings(tmp_path)))
    assert r.status_code == 200, r.text
    assert r.headers["x-trioditis-model"] == "small" and r.headers["x-trioditis-route"] == "reasoning"
    assert server.asked == ["deepseek-r1:8b", "llama3.2:3b"]
    rec = json.loads((tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["model"] == "small" and rec["failed_attempts"] == [{"model": "thinker", "status": 404}]
    assert any("small stands in for thinker" in x and "ollama pull deepseek-r1:8b" in x for x in rec["reasons"])


def test_a_private_prompt_gets_a_local_stand_in_and_never_a_remote_or_cloud_one(tmp_path):
    here = Ollama("llama3.2:3b", "qwen-coder:7b", remote=("llama3.2:3b",))
    r = ask(make_client(here, settings(tmp_path)), MATHS + CARD)
    assert r.headers["x-trioditis-model"] == "coder" and here.asked == ["deepseek-r1:8b", "qwen-coder:7b"]
    none_here = Ollama("llama3.2:3b", remote=("llama3.2:3b",))
    r = ask(make_client(none_here, settings(tmp_path)), MATHS + CARD)
    assert r.status_code == 502 and none_here.asked == ["deepseek-r1:8b"]


def test_a_stand_in_is_never_a_model_that_costs_money(tmp_path):
    server = Ollama("llama3.2:3b", remote=("llama3.2:3b",))
    r = ask(make_client(server, settings(tmp_path)))
    assert r.status_code == 502 and server.asked == ["deepseek-r1:8b"]
    assert "ollama pull deepseek-r1:8b" in r.json()["error"]["message"]


def test_it_stands_in_when_the_cap_holds_the_cloud_model_too(tmp_path):
    server = Ollama("llama3.2:3b")
    r = ask(make_client(server, settings(tmp_path, ("big", "thinker")), metrics=overspent_db()))
    assert r.headers.get("x-trioditis-model") == "small" and "big-1" not in server.asked


def test_no_stand_in_where_none_was_asked_for(tmp_path):
    """By name, without what the request needs, with fallbacks turned off, or from a server that lists nothing."""
    pulled = ("llama3.2:3b", "qwen-coder:7b")
    assert ask(make_client(Ollama(*pulled), settings(tmp_path)), model="thinker").status_code == 502
    off = settings(tmp_path, limits={"max_fallbacks": 0})
    assert ask(make_client(Ollama(*pulled), off)).status_code == 502
    assert ask(make_client(Ollama(*pulled, tags=False), settings(tmp_path))).status_code == 502
    long = settings(tmp_path)
    assert ask(make_client(Ollama(*pulled), long), max_tokens=20000).status_code == 502


@pytest.mark.parametrize("models, held", [(("thinker",), False), (("big", "thinker"), True)])
def test_the_dry_run_names_the_stand_in(tmp_path, models, held):
    server = Ollama("llama3.2:3b")
    client = make_client(server, settings(tmp_path, models), metrics=overspent_db() if held else None)
    said = ask(client, path="/v1/route").json()
    assert said["model"] == "small" and said["fallbacks"] == [] and server.asked == []
    assert any(x.startswith("skip thinker: not on its server (ollama pull deepseek-r1:8b)") for x in said["reasons"])
    assert ask(client).headers["x-trioditis-model"] == "small"


def test_the_dry_run_says_when_nothing_can_answer(tmp_path):
    client = make_client(Ollama("other:1b"), settings(tmp_path))
    said = ask(client, path="/v1/route").json()
    assert said["model"] is None and "502" in said["reasons"][-1] and ask(client).status_code == 502


@pytest.mark.parametrize("private", ["", CARD])
def test_a_stand_in_stays_on_the_server_of_the_missing_model(tmp_path, private):
    """Another provider marked local may be another computer, and the route never named it."""
    asked = []

    def servers(r: httpx.Request):
        if r.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "other:7b" if r.url.port == 11435 else "unlisted:1b"}]})
        asked.append((r.url.port, json.loads(r.content)["model"]))
        return ok("other") if r.url.port == 11435 else httpx.Response(404, json={"error": "not found"})

    config = settings(tmp_path)
    config.providers["second"] = dataclasses.replace(config.providers["local"], name="second",
                                                     base_url="http://second:11435/v1")
    config.models["other"] = dataclasses.replace(config.models["small"], name="other", provider="second",
                                                 upstream_id="other:7b")
    client = make_client(servers, config)
    assert ask(client, MATHS + private, path="/v1/route").json()["model"] is None
    r = ask(client, MATHS + private)
    assert r.status_code == 502 and [p for p, _ in asked] == [11434], (r.text, asked)


def test_the_reasons_name_a_stand_in_only_when_it_is_asked(tmp_path):
    """The cloud model after the missing one answers first, so no local model stood in."""
    client = make_client(Ollama("llama3.2:3b"), settings(tmp_path, ("thinker", "big")))
    said = ask(client, path="/v1/route").json()
    assert said["model"] == "big" and said["fallbacks"] == ["small"]
    assert not any("stands in" in x for x in said["reasons"]), said["reasons"]
    assert any(x.startswith("small would stand in for thinker") for x in said["reasons"])
    assert ask(client).headers["x-trioditis-model"] == "big"
    rec = json.loads((tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["model"] == "big" and not any("stand" in x for x in rec["reasons"]), rec["reasons"]


def test_the_dry_run_knows_an_ollama_with_nothing_pulled(tmp_path):
    client = make_client(Ollama(), settings(tmp_path))
    said = ask(client, path="/v1/route").json()
    assert said["model"] is None and "502" in said["reasons"][-1], said
    assert "skip thinker: not on its server (ollama pull deepseek-r1:8b)" in said["reasons"]
    assert ask(client).status_code == 502


def test_the_dry_run_keeps_a_model_whose_server_gives_no_list(tmp_path):
    client = make_client(Ollama("deepseek-r1:8b", tags=False), settings(tmp_path))
    assert ask(client, path="/v1/route").json()["model"] == "thinker"
    assert ask(client).headers["x-trioditis-model"] == "thinker"
