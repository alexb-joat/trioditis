# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Effort on routed calls (OpenAI format): trioditis/routedeffort.py and its use in the chat handler."""

import asyncio
import json
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import create_app
from trioditis.config import EFFORTS, ConfigError, parse_config
from trioditis.routedeffort import (
    LIST_RETRY_S,
    LIST_TTL_S,
    NO_THINKING,
    OLLAMA,
    PARAMS,
    SHOW_RETRY_S,
    SHOW_TTL_S,
    OllamaThinking,
    OpenRouterLevels,
    at_or_below,
    for_candidate,
    levels_by_api_id,
    openrouter_levels,
    thinking_levels,
)
from trioditis_metrics import MetricsDB, Prices
from trioditis_metrics.guard import BudgetCaps, BudgetGuard

FACTS = {
    "$schema": "provider-facts.v1",
    "providers": {
        "openai": {"sources": {}, "models": {
            "openai/astra": {"apiId": "gpt-astra", "efforts": ["low", "medium", "high", "xhigh", "max"]},
            "openai/sol": {"apiId": "gpt-sol", "efforts": ["none", "low", "medium", "high", "xhigh", "max"]},
            "openai/old": {"apiId": "gpt-old"},                       # no levels listed
            "openai/odd": {"apiId": "gpt-odd", "efforts": "high"},     # wrong shape: skipped
        }},
        "anthropic": {"sources": {}, "models": {
            "anthropic/opus": {"apiId": "claude-x", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        }},
        "google": {"sources": {}, "models": {   # levels as the real facts file writes Google's: native names
            "google/argon": {"apiId": "gemini-argon", "efforts": ["LOW", "MEDIUM", "HIGH"]},
        }},
    },
}


def raw(tmp: Path, routed="apply", ceiling="xhigh", facts=True, route_effort="xhigh", models=("astra", "claude")):
    path = tmp / "facts.json"
    path.write_text(json.dumps(FACTS))
    out = {
        "providers": {
            "openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_KEY"},
            "anthropic": {"base_url": "https://api.anthropic.com/v1", "api_key_env": "ANTHROPIC_KEY"},
            "mirror": {"base_url": "https://mirror.example.com/v1", "api_key_env": "OPENAI_KEY"},
            "google": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                       "api_key_env": "GEMINI_KEY"},
            "ollama": {"base_url": "http://localhost:11434/v1", "local": True},
            "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_KEY"},
        },
        "models": {
            "astra": {"provider": "openai", "id": "gpt-astra"},
            "sol": {"provider": "openai", "id": "gpt-sol"},
            "old": {"provider": "openai", "id": "gpt-old"},
            "claude": {"provider": "anthropic", "id": "claude-x"},
            "mirrored": {"provider": "mirror", "id": "gpt-astra"},
            "argon": {"provider": "google", "id": "gemini-argon"},
            "thinker": {"provider": "ollama", "id": "r1:8b"},
            "leveled": {"provider": "ollama", "id": "oss:20b"},
            "plain": {"provider": "ollama", "id": "llama:3b"},
            "or-deep": {"provider": "openrouter", "id": "lab/deep"},
            "or-top": {"provider": "openrouter", "id": "lab/top"},
            "or-flat": {"provider": "openrouter", "id": "lab/flat"},
        },
        "routes": {"reasoning": {"models": list(models), "effort": route_effort}},
        "default_route": "reasoning",
        "logging": {"path": str(tmp / "decisions.jsonl")},
        "effort": {"routed": routed, "ceiling": ceiling},
    }
    if facts:
        out["facts"] = str(path)
    return out


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("OPENAI_KEY", "sk-test-openai")
    monkeypatch.setenv("ANTHROPIC_KEY", "sk-test-anthropic")
    monkeypatch.setenv("GEMINI_KEY", "test-gemini")
    monkeypatch.setenv("OPENROUTER_KEY", "sk-test-openrouter")


def client(config, handler, tmp: Path):
    metrics = MetricsDB(tmp / "metrics.db")
    app = create_app(config, transport=httpx.MockTransport(handler), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp / "prices.json"),
                     hardware_file=tmp / "hardware.json", accounts_file=tmp / "accounts.json")
    return TestClient(app, base_url="http://127.0.0.1")


def recorder(answer=None):
    seen = []

    def handler(req):
        sent = json.loads(req.content)
        seen.append((req.url.host, sent))
        if answer:
            return answer(req.url.host, sent)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    return seen, handler


def ask(c, model="auto", **extra):
    return c.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "hi"}],
                                                 **extra})


def last_log(tmp: Path) -> dict:
    return json.loads((tmp / "decisions.jsonl").read_text().splitlines()[-1])


@pytest.fixture
def tmp():
    return Path(tempfile.mkdtemp())


# ------------------------------------------------------------------ before: what the client's own effort did

def rejects_none(host, sent):
    if sent.get("reasoning_effort") == "none":  # as OpenAI documents for some models (reasoning guide)
        return httpx.Response(400, json={"error": {"message": "reasoning_effort 'none' is not supported"}})
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


def test_without_facts_a_rejected_client_level_ends_the_request_and_no_fallback_is_tried(tmp):
    # Today's behaviour without a facts file, kept: the router can't know the level is rejected, the first
    # candidate's 400 is the client's problem, and the fallback (claude) is never asked.
    seen, handler = recorder(rejects_none)
    r = ask(client(parse_config(raw(tmp, routed="off", facts=False)), handler, tmp), reasoning_effort="none")
    assert r.status_code == 400 and [h for h, _ in seen] == ["api.openai.com"]


def test_with_facts_a_client_level_the_routed_model_does_not_list_is_removed_for_it(tmp):
    seen, handler = recorder(rejects_none)
    r = ask(client(parse_config(raw(tmp, routed="off")), handler, tmp), reasoning_effort="none")
    assert r.status_code == 200
    assert [(h, "reasoning_effort" in s) for h, s in seen] == [("api.openai.com", False)]
    assert last_log(tmp)["effort"] == {"astra": {"field": "reasoning_effort", "dropped": "none",
                                                 "why": "not listed for this model"}}


def test_a_listed_client_level_and_a_model_asked_for_by_name_go_as_sent(tmp):
    seen, handler = recorder()
    c = client(parse_config(raw(tmp, routed="off")), handler, tmp)
    ask(c, reasoning_effort="low")
    ask(c, model="astra", reasoning_effort="none")  # named: the client chose the model, its body is its own
    assert [s.get("reasoning_effort") for _, s in seen] == ["low", "none"]
    assert "effort" not in last_log(tmp)


# ------------------------------------------------------------------ apply

def test_apply_sends_the_route_effort_capped_by_the_ceiling(tmp):
    seen, handler = recorder()
    ask(client(parse_config(raw(tmp, ceiling="high")), handler, tmp), reasoning_effort="low")
    assert seen[0][1]["reasoning_effort"] == "high"  # route xhigh, ceiling high; the client's low replaced
    assert last_log(tmp)["effort"]["astra"] == {"field": "reasoning_effort", "set": "high", "client": "low"}


def test_apply_without_the_setting_or_with_a_named_model_changes_nothing(tmp):
    seen, handler = recorder()
    ask(client(parse_config(raw(tmp, routed="off")), handler, tmp))
    ask(client(parse_config(raw(tmp)), handler, tmp), model="astra")
    assert ["reasoning_effort" in s for _, s in seen] == [False, False]


def test_each_fallback_gets_its_own_field_or_none(tmp):
    def openai_down(host, sent):
        if host == "api.openai.com":
            return httpx.Response(503, json={"error": {"message": "down"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    seen, handler = recorder(openai_down)
    r = ask(client(parse_config(raw(tmp)), handler, tmp), reasoning_effort="medium")
    assert r.status_code == 200
    # Anthropic's OpenAI-compatible endpoint ignores reasoning_effort: the client's value passes on untouched.
    assert [(h, s.get("reasoning_effort")) for h, s in seen] == [("api.openai.com", "xhigh"),
                                                                 ("api.anthropic.com", "medium")]
    assert list(last_log(tmp)["effort"]) == ["astra"]


def test_a_level_the_model_does_not_list_is_not_sent(tmp):
    seen, handler = recorder()
    config = parse_config(raw(tmp, route_effort="max", ceiling="max", models=("old", "sol")))
    ask(client(config, handler, tmp))
    assert "reasoning_effort" not in seen[0][1]  # gpt-old lists no levels: nothing decided, nothing logged
    assert "effort" not in last_log(tmp)


def decide(accepted, route_effort, body=None, ceiling="max", provider="openai", host="api.openai.com"):
    body = {"model": "auto"} if body is None else body
    return for_candidate(body, explicit=False, route_effort=route_effort, mode="apply", ceiling=ceiling,
                         upstream_id="m-x", base_url=f"https://{host}/v1", levels={"m-x": (provider, accepted)})


def test_a_route_level_the_model_does_not_list_steps_down_to_the_nearest_listed_one():
    out, note = decide(("low", "medium", "high"), "max", {"model": "auto", "reasoning_effort": "low"})
    assert out["reasoning_effort"] == "high"  # never above what the route asked, never a level not listed
    assert note == {"field": "reasoning_effort", "set": "high", "client": "low", "route": "max"}
    assert decide(("low", "high", "max"), "xhigh")[0]["reasoning_effort"] == "high"  # max is above: not taken
    assert decide(("low", "max"), "xhigh", ceiling="medium")[1] == {
        "field": "reasoning_effort", "set": "low", "client": None, "route": "medium"}  # the ceiling comes first


def test_a_route_never_steps_down_to_none_or_minimal_and_says_so_when_nothing_fits():
    body = {"model": "auto", "reasoning_effort": "high"}
    out, note = decide(("none", "minimal", "high", "xhigh"), "medium", body)
    assert out is body and note == {"field": "reasoning_effort", "route": "medium", "client": "high",
                                    "skipped": "no level at or below it is listed for this model"}


def test_the_log_holds_a_clients_own_value_only_when_it_is_a_short_word():
    # The field is the client's and can hold anything; decisions.jsonl holds names and numbers, never request text.
    long = "tell me a secret " * 6000
    for odd, shown in ((long, f"(text, {len(long)} characters)"), (["high"], "(list)"), ({"a": 1}, "(dict)"),
                       (7, "(int)"), ("line\nbreak", "(text, 10 characters)")):
        body, log = decide(("low", "medium"), "medium", {"reasoning_effort": odd})
        assert body["reasoning_effort"] == "medium" and log["client"] == shown, shown   # set: the route's level
        body, log = decide(("low", "medium"), None, {"reasoning_effort": odd})
        assert "reasoning_effort" not in body and log["dropped"] == shown, shown       # dropped: not listed
        _, log = decide((), "medium", {"reasoning_effort": odd}, provider="google",
                        host="generativelanguage.googleapis.com")
        assert log["client"] == shown and "skipped" in log, shown
    assert decide(("low", "medium"), "medium", {"reasoning_effort": "minimal"})[1]["client"] == "minimal"
    assert decide(("low", "medium"), "medium", {})[1]["client"] is None


def test_at_or_below():
    assert at_or_below("high", ("low", "medium", "high")) == "high"
    assert at_or_below("max", ("low", "medium")) == "medium"
    assert at_or_below("low", ("medium", "high")) is None and at_or_below(None, ("low",)) is None
    assert at_or_below("turbo", ("low", "turbo")) is None  # a level outside the route levels is never sent


def test_only_the_providers_own_host_gets_the_field(tmp):
    seen, handler = recorder()
    ask(client(parse_config(raw(tmp, models=("mirrored",))), handler, tmp), reasoning_effort="none")
    assert seen[0][1]["reasoning_effort"] == "none"  # same model id on another host: left alone


# ------------------------------------------------------------------ Google Gemini (OpenAI-compatible endpoint)

GEMINI = "generativelanguage.googleapis.com"


def test_gemini_gets_the_route_effort_in_lower_case_stepped_down_to_what_the_model_lists(tmp):
    seen, handler = recorder()
    ask(client(parse_config(raw(tmp, models=("argon",))), handler, tmp), reasoning_effort="low")
    assert seen == [(GEMINI, {"model": "gemini-argon", "messages": [{"role": "user", "content": "hi"}],
                              "reasoning_effort": "high"})]   # route xhigh; the model lists LOW, MEDIUM, HIGH
    assert last_log(tmp)["effort"] == {"argon": {"field": "reasoning_effort", "set": "high", "client": "low",
                                                 "route": "xhigh"}}


def test_gemini_keeps_a_client_level_the_facts_entry_does_not_list(tmp):
    # Google's page takes `minimal` on every model and doesn't say an unlisted level is an error, so nothing
    # is removed there (OpenAI's unlisted level is: its docs say 400).
    seen, handler = recorder()
    ask(client(parse_config(raw(tmp, routed="off", models=("argon",))), handler, tmp), reasoning_effort="minimal")
    assert seen[0][1]["reasoning_effort"] == "minimal" and "effort" not in last_log(tmp)
    body = {"model": "auto", "reasoning_effort": "minimal"}
    assert decide(("high", "xhigh"), "low", body, provider="google", host=GEMINI)[0] is body


def test_gemini_request_with_its_own_thinking_config_gets_no_effort():
    # "reasoning_effort and thinking_level/thinking_budget overlap functionality, so they can't be used at the
    # same time" (Google's OpenAI compatibility page, 2026-12-07)
    body = {"model": "auto", "extra_body": {"google": {"thinking_config": {"thinking_level": "low"}}}}
    out, note = decide(("low", "medium", "high"), "high", body, provider="google", host=GEMINI)
    assert out is body and note == {"field": "reasoning_effort", "route": "high", "client": None,
                                    "skipped": "the client set extra_body.google.thinking_config"}
    other = {"model": "auto", "extra_body": {"google": {"cached_content": "c"}}}   # another Gemini field: fine
    assert decide(("low", "medium", "high"), "high", other, provider="google", host=GEMINI)[0][
        "reasoning_effort"] == "high"
    assert decide(("low",), "low", {"model": "auto", "extra_body": "odd"}, provider="google", host=GEMINI)[0][
        "reasoning_effort"] == "low"


def test_gemini_models_on_another_host_get_nothing(tmp):
    config = raw(tmp, models=("argon",))
    config["providers"]["google"]["base_url"] = "https://aiplatform.googleapis.com/v1/x/endpoints/openapi"
    seen, handler = recorder()
    ask(client(parse_config(config), handler, tmp))
    assert "reasoning_effort" not in seen[0][1] and "effort" not in last_log(tmp)


# ------------------------------------------------------------------ Ollama (asked through /api/show)

# /api/show answers in the three shapes Ollama 0.40.0 gave on 2026-12-07 and its docs describe
SHOWS = {
    "r1:8b": {"capabilities": ["tools", "thinking", "completion"]},                       # thinks, lists no levels
    "oss:20b": {"capabilities": ["completion", "thinking"],
                "thinking": {"values": ["low", "medium", "high"], "default": "medium"}},   # named levels
    "llama:3b": {"capabilities": ["completion", "tools"], "thinking": {"values": [False], "default": False}},
}


def ollama(shows=SHOWS):
    """A stand-in Ollama: /api/show from `shows`, and its 400 for an effort sent to a model that doesn't think."""
    shown, chats = [], []

    def handler(req):
        sent = json.loads(req.content)
        if req.url.path == "/api/show":
            shown.append(sent["model"])
            if shows is None or sent["model"] not in shows:
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json=shows[sent["model"]])
        chats.append((req.url.host, sent))
        if req.url.host == "localhost" and "reasoning_effort" in sent and sent["model"] == "llama:3b":
            return httpx.Response(400, json={"error": {"message": '"llama:3b" does not support thinking'}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    return shown, chats, handler


def test_ollama_thinking_model_gets_the_route_effort_and_is_asked_about_once(tmp):
    shown, chats, handler = ollama()
    c = client(parse_config(raw(tmp, models=("thinker",))), handler, tmp)
    ask(c)
    ask(c, reasoning_effort="low")
    assert [s.get("reasoning_effort") for _, s in chats] == ["xhigh", "xhigh"]  # no level list: the route's own
    assert shown == ["r1:8b"]                                                   # the second call used the answer
    assert last_log(tmp)["effort"] == {"thinker": {"field": "reasoning_effort", "set": "xhigh", "client": "low"}}


def test_ollama_model_with_named_levels_gets_the_nearest_one_below(tmp):
    shown, chats, handler = ollama()
    ask(client(parse_config(raw(tmp, models=("leveled",))), handler, tmp))
    assert chats[0][1]["reasoning_effort"] == "high"
    assert last_log(tmp)["effort"]["leveled"] == {"field": "reasoning_effort", "set": "high", "client": None,
                                                  "route": "xhigh"}


def test_ollama_model_that_does_not_think_gets_no_effort_and_the_log_says_why(tmp):
    shown, chats, handler = ollama()
    r = ask(client(parse_config(raw(tmp, models=("plain",))), handler, tmp))
    assert r.status_code == 200 and "reasoning_effort" not in chats[0][1]
    assert last_log(tmp)["effort"] == {"plain": {"field": "reasoning_effort", "route": "xhigh", "client": None,
                                                 "skipped": NO_THINKING}}


def test_a_clients_effort_is_removed_for_an_ollama_model_that_does_not_think(tmp):
    # Ollama 0.40.0 answers 400 to reasoning_effort on such a model (tried 2026-12-07); the client asked for
    # `auto`, so the router's choice of model must not turn its request into an error.
    shown, chats, handler = ollama()
    r = ask(client(parse_config(raw(tmp, routed="off", models=("plain", "thinker"))), handler, tmp),
            reasoning_effort="high")
    assert r.status_code == 200 and chats == [("localhost", {"model": "llama:3b",
                                                             "messages": [{"role": "user", "content": "hi"}]})]
    assert last_log(tmp)["effort"] == {"plain": {"field": "reasoning_effort", "dropped": "high",
                                                 "why": NO_THINKING}}


def test_ollama_is_not_asked_when_there_is_nothing_to_decide(tmp):
    shown, chats, handler = ollama()
    off = client(parse_config(raw(tmp, routed="off", models=("thinker",))), handler, tmp)
    ask(off)                                            # mode off, the client sent no effort
    ask(off, reasoning_effort="low")                    # asked: the client's level might be rejected ...
    assert shown == ["r1:8b"] and chats[1][1]["reasoning_effort"] == "low"  # ... but this model thinks: as sent
    ask(client(parse_config(raw(tmp, models=("plain",))), handler, tmp), model="plain", reasoning_effort="low")
    assert shown == ["r1:8b"] and chats[2][1]["reasoning_effort"] == "low"  # asked for by name: the client's body
    cloud = client(parse_config(raw(tmp)), handler, tmp)
    ask(cloud)
    assert shown == ["r1:8b"]                           # a cloud provider is never asked


def test_a_local_server_that_is_not_ollama_gets_nothing_and_is_asked_once(tmp):
    shown, chats, handler = ollama(shows=None)          # /api/show: 404, as llama.cpp or LM Studio would answer
    c = client(parse_config(raw(tmp, models=("thinker",))), handler, tmp)
    ask(c, reasoning_effort="low")
    ask(c)
    assert [s.get("reasoning_effort") for _, s in chats] == ["low", None] and shown == ["r1:8b"]
    assert "effort" not in last_log(tmp)


def test_ollama_request_with_the_nested_reasoning_object_gets_no_effort():
    body = {"model": "auto", "reasoning": {"effort": "low"}}
    out, note = for_candidate(body, explicit=False, route_effort="high", mode="apply", ceiling="max",
                              upstream_id="r1:8b", base_url="http://localhost:11434/v1", levels={},
                              asked=(OLLAMA, EFFORTS))
    assert out is body and note == {"field": "reasoning_effort", "route": "high", "client": None,
                                    "skipped": "the client set reasoning"}


def test_thinking_levels_reads_the_shapes_of_api_show():
    assert thinking_levels(SHOWS["r1:8b"]) == EFFORTS
    assert thinking_levels(SHOWS["oss:20b"]) == ("low", "medium", "high")
    assert thinking_levels(SHOWS["llama:3b"]) == ()
    assert thinking_levels({"capabilities": ["thinking"], "thinking": {"values": [False, True]}}) == EFFORTS
    assert thinking_levels({"capabilities": ["thinking"], "thinking": {"values": [False]}}) == ()
    # a thinking model that names no values at all is "lists nothing", not "doesn't think": [] has no False in it
    assert thinking_levels({"capabilities": ["thinking"], "thinking": {"values": []}}) == EFFORTS
    assert thinking_levels({"capabilities": ["embedding"]}) == ()
    for not_ollama in ({}, {"capabilities": "thinking"}, [], None, "ok"):
        assert thinking_levels(not_ollama) is None


def test_no_answer_from_ollama_decides_nothing_and_is_asked_again_later():
    now, calls, up = [0.0], [], [False]

    def handler(req):
        calls.append(req.url.path)
        if not up[0]:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=SHOWS["r1:8b"])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            thinking = OllamaThinking(http, clock=lambda: now[0])

            def ask_it():
                return thinking.levels("http://localhost:11434/v1", None, "r1:8b")
            assert await ask_it() is None and await ask_it() is None and calls == ["/api/show"]
            up[0] = True
            now[0] = SHOW_RETRY_S + 1
            assert await ask_it() == EFFORTS and len(calls) == 2
            now[0] += SHOW_TTL_S - 1
            assert await ask_it() == EFFORTS and len(calls) == 2   # kept for ten minutes
            now[0] += 2
            assert await ask_it() == EFFORTS and len(calls) == 3   # asked again: the model may have been pulled anew
            assert await thinking.levels("http://localhost:8080", None, "m") is None and len(calls) == 3  # no /v1
    asyncio.run(run())


def test_calls_that_arrive_together_ask_ollama_about_a_model_once_and_all_get_its_answer():
    calls = []

    async def slow(req):
        calls.append(req.url.path)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=SHOWS["llama:3b"])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
            thinking = OllamaThinking(http)
            got = await asyncio.gather(*(thinking.levels("http://localhost:11434/v1", None, "llama:3b")
                                         for _ in range(20)))
            assert calls == ["/api/show"] and set(got) == {()}   # every one learns it doesn't think
            await asyncio.gather(thinking.levels("http://localhost:11434/v1", None, "llama:3b"),
                                 thinking.levels("http://localhost:11434/v1", None, "other:1b"))
            assert len(calls) == 2                               # kept; another model is its own question
    asyncio.run(run())


def test_asking_ollama_never_outlasts_the_requests_whole_wait(tmp):
    # limits.total_timeout_s is the request's whole wait; the question to Ollama ran beside it, with its own 2 s.
    # The time checked is the router's own (latency_ms: from the request's arrival to its log line). A clock in the
    # test also counted building the app and the test client, and read 2.21 s once on a Windows CI runner.
    async def hung(req):
        if req.url.path == "/api/show":
            await asyncio.sleep(3)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    config = raw(tmp, models=("plain", "thinker"))
    config["limits"] = {"total_timeout_s": 0.3, "upstream_timeout_s": 0.3}
    r = ask(client(parse_config(config), hung, tmp))
    assert last_log(tmp)["latency_ms"] < 2000
    # the wait is over: the model is not asked with no time left, and the line says why, as for a slow model
    assert r.status_code == 502 and "limits.total_timeout_s used up" in r.json()["error"]["message"]
    assert [a["error"] for a in last_log(tmp)["failed_attempts"]] == ["total_timeout"] * 2


# The router's other questions to a model server, asked before any model is: they have their own timeouts (2 s for
# /api/tags, 15 s for embeddings, route_picker.timeout_ms), and none of them may outlast the request's whole wait.

def slow_ollama(config, tmp, hang: str):
    """One request with 0.3 s to wait, to an Ollama that sits on `hang` for 3 s; (answer, what was asked of models)."""
    asked = []

    async def handler(req):
        path = req.url.path
        sent = json.loads(req.content) if req.content else {}
        if path == hang or (hang == "picker" and sent.get("model") == "tiny:1b"):
            await asyncio.sleep(3)
        if path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        if path == "/api/show":
            return httpx.Response(200, json={"capabilities": ["completion"]})
        if path == "/v1/chat/completions" and sent.get("model") != "tiny:1b":
            asked.append(sent["model"])
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    config["limits"] = {"total_timeout_s": 0.3, "upstream_timeout_s": 0.3}
    return ask(client(parse_config(config), handler, tmp)), asked


def test_asking_where_a_model_runs_never_outlasts_the_requests_whole_wait(tmp):
    config = raw(tmp, models=("plain", "thinker"))
    config["routes"]["reasoning"]["local_only"] = True
    r, asked = slow_ollama(config, tmp, hang="/api/tags")
    assert last_log(tmp)["latency_ms"] < 2000
    # not read in time is not read: a local-only prompt stays away, as for any list that can't be read
    assert r.status_code == 503 and "could not be read" in r.json()["error"]["message"] and asked == []


@pytest.mark.parametrize("hang", ["/api/tags", "/v1/embeddings"])
def test_the_embeddings_never_outlast_the_requests_whole_wait(tmp, hang):
    config = raw(tmp, models=("plain", "thinker"))
    config["routes"]["reasoning"]["examples"] = ["prove that there are infinitely many primes"]
    config["embeddings"] = {"provider": "ollama", "model": "nomic-embed-text"}
    r, asked = slow_ollama(config, tmp, hang=hang)
    assert last_log(tmp)["latency_ms"] < 2000
    assert r.status_code == 502 and "limits.total_timeout_s used up" in r.json()["error"]["message"] and asked == []


def test_the_route_picker_never_outlasts_the_requests_whole_wait(tmp):
    config = raw(tmp, models=("plain", "thinker"))
    config["routes"]["reasoning"]["description"] = "Proofs and puzzles"
    config["route_picker"] = {"provider": "ollama", "model": "tiny:1b", "timeout_ms": 10000}
    r, asked = slow_ollama(config, tmp, hang="picker")
    assert last_log(tmp)["latency_ms"] < 2000
    assert r.status_code == 502 and "limits.total_timeout_s used up" in r.json()["error"]["message"] and asked == []


@pytest.mark.parametrize("hang", ["/api/tags", "/v1/embeddings", "picker"])
def test_no_model_is_asked_when_routing_used_the_wait_up_and_the_timer_fired_early(tmp, hang, monkeypatch):
    # Windows fires an asyncio timer up to a clock tick early: the wait then still looks a few ms long, and a model
    # that answers at once would be asked, and answer, when the wait was as good as over. The tick is made 200 ms here
    # and the timer fires 100 ms early, so that a model asked by mistake has time to answer on any machine.
    import trioditis.app as app_mod
    decide = app_mod.decide

    async def early(*args, deadline, **kw):
        return await decide(*args, deadline=deadline - 0.1, **kw)

    monkeypatch.setattr(app_mod, "decide", early)
    monkeypatch.setattr(app_mod, "CLOCK_TICK_S", 0.2)
    config = raw(tmp, models=("plain", "thinker"), routed="off")
    if hang == "/v1/embeddings":
        config["routes"]["reasoning"]["examples"] = ["prove that there are infinitely many primes"]
        config["embeddings"] = {"provider": "ollama", "model": "nomic-embed-text"}
    elif hang == "picker":
        config["routes"]["reasoning"]["description"] = "Proofs and puzzles"
        config["route_picker"] = {"provider": "ollama", "model": "tiny:1b", "timeout_ms": 10000}
    else:  # not a local-only route: there a list that wasn't read already keeps the model away
        config["embeddings"] = {"provider": "ollama", "model": "nomic-embed-text"}
        config["routes"]["reasoning"]["examples"] = ["prove that there are infinitely many primes"]
    r, asked = slow_ollama(config, tmp, hang=hang)
    assert asked == [] and r.status_code == 502
    assert [a["error"] for a in last_log(tmp)["failed_attempts"]] == ["total_timeout"] * 2


def test_no_model_is_asked_when_the_question_about_its_cost_used_the_wait_up(tmp, monkeypatch):
    # The same early timer, on the one question asked after routing: does Ollama run this model elsewhere?
    import trioditis.app as app_mod
    decide = app_mod.decide

    async def early(*args, deadline, **kw):
        return await decide(*args, deadline=deadline - 0.1, **kw)

    monkeypatch.setattr(app_mod, "decide", early)
    monkeypatch.setattr(app_mod, "CLOCK_TICK_S", 0.2)
    r, asked = slow_ollama(raw(tmp, models=("plain", "thinker"), routed="off"), tmp, hang="/api/tags")
    assert asked == [] and r.status_code == 502
    assert [a["error"] for a in last_log(tmp)["failed_attempts"]] == ["total_timeout"] * 2


def test_for_candidate_never_changes_the_clients_body():
    levels = {"gpt-x": ("openai", ("low", "high"))}
    body = {"model": "auto", "reasoning_effort": "none"}
    for mode in ("off", "apply"):
        for_candidate(body, explicit=False, route_effort="high", mode=mode, ceiling="xhigh",
                      upstream_id="gpt-x", base_url="https://api.openai.com/v1", levels=levels)
    assert body == {"model": "auto", "reasoning_effort": "none"}


def test_levels_table_reads_only_listed_levels():
    assert levels_by_api_id(FACTS) == {
        "gpt-astra": ("openai", ("low", "medium", "high", "xhigh", "max")),
        "gpt-sol": ("openai", ("none", "low", "medium", "high", "xhigh", "max")),
        "claude-x": ("anthropic", ("low", "medium", "high", "xhigh", "max")),
        "gemini-argon": ("google", ("low", "medium", "high")),   # lower case: what the endpoint's field takes
    }
    assert levels_by_api_id({"providers": []}) == {} and levels_by_api_id(None) == {}
    assert set(PARAMS) == {"openai", "google"}  # a new provider only after its own docs are read


# ------------------------------------------------------------------ OpenRouter (its model list, opt-in)

# The shapes in OpenRouter's Models API answer of 2026-12-07 and its reasoning-tokens page
LISTING = {"data": [
    {"id": "lab/deep", "reasoning": {"supported_efforts": ["high", "medium", "low", "minimal"],
                                     "default_effort": "medium"}},
    {"id": "lab/top", "reasoning": {"supported_efforts": ["max", "high", "low", "none"]}},
    {"id": "lab/any", "reasoning": {"supported_efforts": None}},      # null: every gateway value
    {"id": "lab/budget", "reasoning": {"supports_max_tokens": True}},  # no effort selection
    {"id": "lab/flat"},                                                # not a reasoning model
    "odd", {"reasoning": {"supported_efforts": ["low"]}}, {"id": "lab/odd", "reasoning": {"supported_efforts": "low"}},
]}


def openrouter(listing=LISTING, status=200):
    lists, chats = [], []

    def handler(req):
        if req.method == "GET":
            lists.append((str(req.url), req.headers.get("authorization")))
            return httpx.Response(status, json=listing)
        chats.append((req.url.host, json.loads(req.content)))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    return lists, chats, handler


def or_config(tmp, models=("or-deep",), levels=True, **kw):
    config = raw(tmp, models=models, **kw)
    config["effort"]["openrouter_levels"] = levels
    return config


def test_openrouter_model_gets_the_route_effort_from_its_own_list_which_is_read_once_without_a_key(tmp):
    lists, chats, handler = openrouter()
    c = client(parse_config(or_config(tmp, models=("or-deep", "or-top"))), handler, tmp)
    ask(c, reasoning_effort="low")
    ask(c)
    assert [s["reasoning_effort"] for _, s in chats] == ["high", "high"]  # route xhigh; the model stops at high
    assert lists == [("https://openrouter.ai/api/v1/models", None)]       # one GET, and the key stays home
    assert last_log(tmp)["effort"] == {"or-deep": {"field": "reasoning_effort", "set": "high", "client": None,
                                                   "route": "xhigh"}}


def test_openrouter_max_is_never_sent_in_the_top_level_field(tmp):
    lists, chats, handler = openrouter()
    ask(client(parse_config(or_config(tmp, models=("or-top",), route_effort="max", ceiling="max")), handler, tmp))
    assert chats[0][1]["reasoning_effort"] == "high"   # the model lists max, the field's values stop at xhigh


def test_openrouter_list_is_not_read_unless_turned_on_and_needed(tmp):
    lists, chats, handler = openrouter()
    ask(client(parse_config(or_config(tmp, levels=False)), handler, tmp))                 # the setting is off
    ask(client(parse_config(or_config(tmp, routed="off")), handler, tmp), reasoning_effort="low")  # apply is off
    ask(client(parse_config(or_config(tmp)), handler, tmp), model="or-deep")              # asked for by name
    ask(client(parse_config(or_config(tmp, models=("astra",))), handler, tmp))            # not an OpenRouter call
    assert lists == [] and [s.get("reasoning_effort") for _, s in chats] == [None, "low", None, "xhigh"]


def test_openrouter_model_without_levels_and_a_request_with_its_own_reasoning_get_nothing(tmp):
    lists, chats, handler = openrouter()
    c = client(parse_config(or_config(tmp, models=("or-flat",))), handler, tmp)
    ask(c, reasoning_effort="none")
    assert chats[0][1]["reasoning_effort"] == "none" and "effort" not in last_log(tmp)   # the client's, untouched
    ask(client(parse_config(or_config(tmp)), handler, tmp), reasoning={"max_tokens": 2000})
    assert "reasoning_effort" not in chats[1][1]
    assert last_log(tmp)["effort"]["or-deep"]["skipped"] == "the client set reasoning"


def test_openrouter_levels_reads_the_documented_shapes():
    assert openrouter_levels(LISTING) == {"lab/deep": ("high", "medium", "low"), "lab/top": ("high", "low"),
                                          "lab/any": ("low", "medium", "high", "xhigh")}
    for odd in (None, [], {"data": "x"}, {"error": "down"}):
        assert openrouter_levels(odd) == {}


def test_no_list_from_openrouter_decides_nothing_and_a_failed_refresh_keeps_the_last_one(tmp):
    lists, chats, handler = openrouter(status=503)
    ask(client(parse_config(or_config(tmp)), handler, tmp), reasoning_effort="low")
    assert chats[0][1]["reasoning_effort"] == "low" and "effort" not in last_log(tmp)

    now, answers, calls = [0.0], [httpx.Response(200, json=LISTING)], []

    def flaky(req):
        calls.append(1)
        if not answers:
            raise httpx.ConnectError("refused")
        return answers.pop()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(flaky)) as http:
            known = OpenRouterLevels(http, clock=lambda: now[0])

            def deep():
                return known.levels("https://openrouter.ai/api/v1", "lab/deep")
            assert await deep() == ("high", "medium", "low") and await deep() and len(calls) == 1
            now[0] = LIST_TTL_S + 1
            assert await deep() == ("high", "medium", "low") and len(calls) == 2   # refresh failed: the old list
            assert await deep() and len(calls) == 2
            now[0] += LIST_RETRY_S + 1
            assert await deep() and len(calls) == 3                                 # and it is tried again later
            assert await known.levels("https://openrouter.ai/api/v1", "lab/unknown") is None
    asyncio.run(run())


def test_calls_that_arrive_while_the_openrouter_list_is_fetched_do_not_fetch_it_again():
    # Twenty first calls at once each fetched the megabyte list; the docs say at most once in six hours.
    calls = []

    async def slow(req):
        calls.append(1)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=LISTING)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
            known = OpenRouterLevels(http)
            got = await asyncio.gather(*(known.levels("https://openrouter.ai/api/v1", "lab/deep") for _ in range(20)))
            assert len(calls) == 1
            # the call that fetched has the levels; the ones that arrived meanwhile decided nothing, and waited for nothing
            assert got[0] == ("high", "medium", "low") and set(got[1:]) == {None}
            assert await known.levels("https://openrouter.ai/api/v1", "lab/deep") == ("high", "medium", "low")
            assert len(calls) == 1
    asyncio.run(run())


def test_config_reads_openrouter_levels_and_warns_when_it_can_do_nothing(tmp):
    assert parse_config(or_config(tmp)).effort.openrouter_levels is True
    assert parse_config(raw(tmp)).effort.openrouter_levels is False
    assert not any("openrouter_levels" in w for w in parse_config(or_config(tmp)).warnings)
    with pytest.raises(ConfigError, match="effort.openrouter_levels"):
        parse_config(or_config(tmp, levels="yes"))
    off = parse_config(or_config(tmp, routed="off")).warnings
    assert any("effort.openrouter_levels is true, but effort.routed is off" in w for w in off)
    elsewhere = or_config(tmp, models=("astra",))
    del elsewhere["providers"]["openrouter"]
    for name in ("or-deep", "or-top", "or-flat"):
        del elsewhere["models"][name]
    assert any("no provider's base_url is on openrouter.ai" in w for w in parse_config(elsewhere).warnings)


# ------------------------------------------------------------------ the model's own list (models.<name>.efforts)

def with_list(tmp, name="mirrored", efforts=("low", "high"), **kw):
    config = raw(tmp, models=(name,), **kw)
    config["models"][name]["efforts"] = list(efforts)
    return config


def test_a_models_own_list_sends_the_route_effort_on_any_host(tmp):
    seen, handler = recorder()
    ask(client(parse_config(with_list(tmp)), handler, tmp), reasoning_effort="low")
    assert seen == [("mirror.example.com", {"model": "gpt-astra", "messages": [{"role": "user", "content": "hi"}],
                                            "reasoning_effort": "high"})]   # route xhigh, the list stops at high
    assert last_log(tmp)["effort"] == {"mirrored": {"field": "reasoning_effort", "set": "high", "client": "low",
                                                    "route": "xhigh"}}


def test_a_models_own_list_comes_before_the_facts_entry_and_before_asking_ollama(tmp):
    seen, handler = recorder()
    ask(client(parse_config(with_list(tmp, "astra", ("low", "medium"))), handler, tmp))
    assert seen[0][1]["reasoning_effort"] == "medium"        # the facts entry lists xhigh; the list says medium
    shown, chats, handler = ollama()
    ask(client(parse_config(with_list(tmp, "plain", ("low", "max"))), handler, tmp))
    assert shown == [] and chats[0][1]["reasoning_effort"] == "low"


def test_a_models_own_list_never_removes_the_clients_level_and_does_nothing_with_apply_off(tmp):
    seen, handler = recorder()
    ask(client(parse_config(with_list(tmp, routed="off")), handler, tmp), reasoning_effort="none")
    ask(client(parse_config(with_list(tmp, efforts=("xhigh", "max"), route_effort="low")), handler, tmp),
        reasoning_effort="none")
    assert [s["reasoning_effort"] for _, s in seen] == ["none", "none"]
    assert last_log(tmp)["effort"]["mirrored"]["skipped"] == "no level at or below it is listed for this model"


def test_a_list_on_a_claude_model_sends_nothing_and_check_says_so(tmp):
    seen, handler = recorder()
    config = parse_config(with_list(tmp, "claude"))
    ask(client(config, handler, tmp), reasoning_effort="low")
    assert seen[0][1]["reasoning_effort"] == "low" and "effort" not in last_log(tmp)
    assert any("models.claude.efforts has no effect" in w for w in config.warnings)


def test_config_reads_a_models_list_and_names_what_is_wrong_with_it(tmp):
    assert parse_config(with_list(tmp)).models["mirrored"].efforts == ("low", "high")
    assert parse_config(raw(tmp)).models["mirrored"].efforts == ()
    for bad, says in (([], "models.mirrored.efforts is empty"),
                      ("high", r"models.mirrored.efforts must be a list: write \[high\]"),
                      (["low", "High"], "each level is a lowercase word such as low or high \\(got 'High'\\)"),
                      (["low", False], "write it in quotes"),
                      (["low", "low"], "models.mirrored.efforts lists a level twice")):
        with pytest.raises(ConfigError, match=says):
            parse_config(with_list(tmp, efforts=bad) if isinstance(bad, list) else
                         {**raw(tmp), "models": {**raw(tmp)["models"],
                                                 "mirrored": {"provider": "mirror", "id": "x", "efforts": bad}}})
    off = parse_config(with_list(tmp, routed="off")).warnings
    assert any("models.mirrored.efforts is set, but effort.routed is off" in w for w in off)
    no_facts = parse_config(with_list(tmp, facts=False)).warnings   # other cloud models still need the facts file
    assert any("no facts file" in w for w in no_facts)


# ------------------------------------------------------------------ config

def test_config_reads_routed_and_warns_without_facts(tmp):
    assert parse_config(raw(tmp)).effort.routed == "apply"
    assert parse_config({**raw(tmp), "effort": {"routed": False}}).effort.routed == "off"  # YAML's bare off
    assert parse_config({**raw(tmp), "effort": {"claude_code": "off"}}).effort.routed == "off"
    with pytest.raises(ConfigError, match="effort.routed must be one of off, apply"):
        parse_config({**raw(tmp), "effort": {"routed": "shadow"}})
    warnings = parse_config(raw(tmp, facts=False)).warnings
    assert any("effort.routed is apply, but no facts file" in w for w in warnings)
    local_only = raw(tmp, facts=False, models=("thinker",))  # Ollama is asked itself: nothing to warn about
    local_only["providers"] = {"ollama": local_only["providers"]["ollama"]}
    local_only["models"] = {"thinker": local_only["models"]["thinker"]}
    assert not any("facts" in w for w in parse_config(local_only).warnings)
