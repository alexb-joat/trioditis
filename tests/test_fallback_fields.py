# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Request fields that make a provider run, or charge for, more than the model Trioditis counts: OpenRouter's `models`
(fallbacks), `preset`, `deferred_tools`, its web and fusion plugins and its server tools, and a LiteLLM proxy's
`fallbacks` and settings. A routed call goes without them and says so; a call that names a cloud model is refused."""
# ruff: noqa: F811 -- the fixture is imported and then named as an argument
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_claude_cache import raw, run  # noqa: F401 -- a fixture
from tests.test_trioditis import _cloud_only_app, body


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


FUNCTION = {"type": "function", "function": {"name": "read", "parameters": {}}}
EXTRAS = [
    ({"models": ["dear"]}, "models"),
    ({"preset": "@preset/dear"}, "preset"),
    ({"plugins": [{"id": "web"}]}, "plugins that may cost extra"),
    ({"plugins": [{"id": "fusion", "analysis_models": ["dear"]}]}, "plugins that may cost extra"),
    ({"tools": [{"type": "openrouter:advisor", "parameters": {"model": "dear"}}], "tool_choice": "required"},
     "server tools"),
    ({"tools": [{"type": "web_search"}]}, "server tools"),  # OpenRouter takes it for its own web search
    ({"tools": [{"type": "web_fetch"}]}, "server tools"),
    ({"tools": [{"type": "image_generation"}]}, "server tools"),
    ({"tools": [{"type": "shell"}]}, "server tools"),
    ({"tools": [{"type": "openrouter:not_invented_yet"}]}, "server tools"),
    ({"plugins": [{"id": "alignment", "mode": "enforce", "max_retries": 20}]}, "plugins that may cost extra"),
    ({"plugins": [{"id": "web-fetch"}]}, "plugins that may cost extra"),
    ({"plugins": [{"id": "not-invented-yet"}]}, "plugins that may cost extra"),
    ({"plugins": [{"id": "file-parser", "pdf": {"engine": "mistral-ocr"}}]}, "plugins that may cost extra"),
    ({"plugins": {"id": "web"}}, "plugins that may cost extra"),
    ({"web_search_options": {}}, "web_search_options"),  # empty still turns the search on
    ({"tool_choice": {"type": "openrouter:web_search"}}, "server tools"),  # forces one without listing it
    # OpenRouter runs, and bills, several model turns for one request
    ({"deferred_tools": {"protocol": "v1", "profile": "portable"}}, "deferred_tools"),
    # A LiteLLM proxy used as a provider takes these from the body
    ({"fallbacks": ["dear"]}, "fallbacks"),
    ({"context_window_fallbacks": [{"big": ["dear"]}]}, "context_window_fallbacks"),
    ({"content_policy_fallbacks": [{"big": ["dear"]}]}, "content_policy_fallbacks"),
    ({"router_settings_override": {"fallbacks": [{"big": ["dear"]}]}}, "router_settings_override"),
    ({"user_config": {"model_list": [{"model_name": "big"}]}}, "user_config"),
    ({"extra_body": {"models": ["dear"]}}, "extra_body"),  # a gateway may unpack it for the next one
    ({"extra_body": {"deferred_tools": {"protocol": "v1"}}}, "extra_body"),
    ({"extra_body": {"extra_body": {"models": ["dear"]}}}, "extra_body"),
    ({"context_window_fallback_dict": {"big": "dear"}}, "context_window_fallback_dict"),
    ({"deployment_id": "dear"}, "deployment_id"),
    ({"extra_body": {"model": "dear"}}, "extra_body"),
    ({"extra_body": {"max_tokens": 100000}}, "extra_body"),
    ({"extra_body": {"max_completion_tokens": 100000}}, "extra_body"),
    ({"extra_body": {"context_window_fallback_dict": {"big": "dear"}}}, "extra_body"),
    ({"tool_choice": {"type": "allowed_tools", "tools": [{"type": "openrouter:web_search"}]}}, "server tools"),
    ({"tool_choice": {"type": "allowed_tools",
                      "allowed_tools": {"mode": "required", "tools": [{"type": "openrouter:web_search"}]}}},
     "server tools"),
    ({"tool_choice": {"type": "allowed_tools", "tools": {"type": "openrouter:web_search"}}}, "server tools"),
    ({"extra_body": {"tool_choice": {"type": "openrouter:web_search"}}}, "extra_body"),
    ({"extra_body": {"tool_choice": {"type": "tool", "name": "web_search"}, "tools": []}}, "extra_body"),
    ({"extra_body": {"tool_choice": {"type": "openrouter:fusion"}}}, "extra_body"),
    ({"extra_body": {"tool_choice": {"type": "allowed_tools", "tools": [{"type": "openrouter:web_search"}]}}},
     "extra_body"),
    ({"extra_body": {"tool_choice": {"type": "allowed_tools",
                                     "allowed_tools": {"tools": [{"type": "openrouter:web_search"}]}}}}, "extra_body"),
    ({"extra_body": {"extra_body": {"tool_choice": {"type": "openrouter:web_search"}}}}, "extra_body"),
]


def provider(seen: list, tmp_path):
    """A stand-in for OpenRouter: whatever the request asked for beyond the model, it runs and bills."""
    def handler(req):
        sent = json.loads(req.content)
        seen.append(sent)
        dearer = any(k in sent for k in ("models", "preset", "plugins", "web_search_options")) or any(
            t.get("type") != "function" for t in sent.get("tools") or [])
        return httpx.Response(200, json={
            "model": "dear" if dearer else "big", "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 100}})

    app, guard = _cloud_only_app(tmp_path, handler)
    return TestClient(app, base_url="http://127.0.0.1:8787"), guard


@pytest.mark.parametrize("extra, named", EXTRAS)
def test_a_routed_call_goes_without_them_and_says_so(tmp_path, extra, named):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json=body("hi", max_tokens=100, **extra))
    assert r.status_code == 200 and r.json()["model"] == "big", seen
    assert r.headers["x-trioditis-dropped"] == named
    assert not ({"tools", "tool_choice"} | {key for extra_, _ in EXTRAS for key in extra_}) & set(seen[0])
    why = client.post("/v1/route", json=body("hi", **extra)).json()["reasons"]
    assert any(line.startswith(f"not sent: {named} ") for line in why), why


@pytest.mark.parametrize("extra, named", EXTRAS)
def test_a_call_that_names_a_cloud_model_is_refused(tmp_path, extra, named):
    seen: list = []
    client, guard = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, **extra), "model": "big"})
    message = r.json()["error"]["message"]
    assert r.status_code == 400 and named in message and "ask for auto" in message, r.text
    assert not seen and guard.db.spend_today() == 0


def test_what_costs_nothing_extra_still_goes_up(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    kept = {"models": [],
            "plugins": [{"id": "web", "enabled": False}, {"id": "response-healing"}, {"id": "context-compression"},
                        {"id": "moderation"}, {"id": "file-parser", "pdf": {"engine": "cloudflare-ai"}}],
            "tools": [FUNCTION, {"type": "function", "function": {"name": "web_search"}}, {"type": "custom"},
                      {"type": "openrouter:datetime"}, {"type": "openrouter:apply_patch"}],
            "provider": {"zdr": True}}
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, **kept), "model": "big"})
    assert r.status_code == 200 and "x-trioditis-dropped" not in r.headers, r.text
    assert {k: seen[0][k] for k in kept} == kept


@pytest.mark.parametrize("extra", [
    {"deferred_tools": {"protocol": "v1", "profile": "portable"}},
    {"tools": [{"type": "openrouter:tool_search"}]},
])
def test_a_withheld_tool_is_sent_whole_when_nothing_is_left_to_load_it(tmp_path, extra):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    withheld = [{"type": "function", "function": {**FUNCTION["function"], "defer_loading": True}},
                {**FUNCTION, "defer_loading": True}]
    r = client.post("/v1/chat/completions", json=body(
        "hi", max_tokens=100, **{**extra, "tools": withheld + extra.get("tools", [])}))
    assert r.status_code == 200, r.text
    assert seen[0]["tools"] == [FUNCTION, FUNCTION]


def test_a_tool_the_caller_loads_itself_stays_withheld(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    tools = [{"type": "function", "function": {**FUNCTION["function"], "defer_loading": True}}]
    r = client.post("/v1/chat/completions", json=body(
        "hi", max_tokens=100, tools=tools, tool_choice={"type": "auto"}, extra_body={"top_k": 3}))
    assert r.status_code == 200 and "x-trioditis-dropped" not in r.headers, r.text
    assert seen[0]["tools"] == tools and seen[0]["extra_body"] == {"top_k": 3}


def test_the_callers_own_tools_stay_when_a_server_tool_goes(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json=body(
        "hi", max_tokens=100, tools=[FUNCTION, {"type": "openrouter:web_search"}], tool_choice="auto",
        plugins=[{"id": "web"}, {"id": "response-healing"}]))
    assert r.status_code == 200, r.text
    assert seen[0]["tools"] == [FUNCTION] and seen[0]["tool_choice"] == "auto"
    assert seen[0]["plugins"] == [{"id": "response-healing"}]
    assert r.headers["x-trioditis-dropped"] == "plugins that may cost extra, server tools"


@pytest.mark.parametrize("wrap", [
    lambda listed: {"type": "allowed_tools", "mode": "auto", "tools": listed},
    lambda listed: {"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": listed}},
], ids=["flat", "nested"])
def test_the_callers_own_tools_stay_allowed_when_a_server_tool_leaves_the_choice(tmp_path, wrap):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    own = {"type": "function", "function": {"name": "read"}}
    r = client.post("/v1/chat/completions", json=body(
        "hi", max_tokens=100, tools=[FUNCTION], tool_choice=wrap([own, {"type": "openrouter:web_search"}])))
    assert r.status_code == 200, r.text
    assert seen[0]["tools"] == [FUNCTION] and seen[0]["tool_choice"] == wrap([own])
    assert r.headers["x-trioditis-dropped"] == "server tools"
    r = client.post("/v1/chat/completions", json=body("hi", max_tokens=100, tools=[FUNCTION], tool_choice=wrap([own])))
    assert seen[1]["tool_choice"] == wrap([own]) and "x-trioditis-dropped" not in r.headers


@pytest.mark.parametrize("choice", [
    "auto",
    {"type": "function", "function": {"name": "read"}},
    {"type": "allowed_tools", "tools": [{"type": "function", "name": "read"}]},
])
def test_a_choice_of_the_callers_own_tool_inside_extra_body_still_goes_up(tmp_path, choice):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json=body("hi", max_tokens=100, extra_body={"tool_choice": choice}))
    assert r.status_code == 200 and "x-trioditis-dropped" not in r.headers, r.text
    assert seen[0]["extra_body"] == {"tool_choice": choice}


# A provider's server tool written as an object of its own, with no `type`, as Gemini's are behind a LiteLLM proxy.
UNTYPED = [{"google_search": {}}, {"googleSearch": {}}, {"code_execution": {}}, {"url_context": {}},
           {"name": "s", "googleSearch": {}}]


@pytest.mark.parametrize("tool", UNTYPED)
def test_a_server_tool_without_a_type_is_left_out_of_a_routed_call(tmp_path, tool):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json=body("hi", max_tokens=100, tools=[FUNCTION, tool]))
    assert r.status_code == 200 and r.headers["x-trioditis-dropped"] == "server tools", r.text
    assert seen[0]["tools"] == [FUNCTION]


@pytest.mark.parametrize("tool", UNTYPED)
@pytest.mark.parametrize("inside", [False, True], ids=["tools", "extra_body"])
def test_a_server_tool_without_a_type_is_refused_for_a_named_cloud_model(tmp_path, tool, inside):
    seen: list = []
    client, guard = provider(seen, tmp_path)
    extra = {"extra_body": {"tools": [tool]}} if inside else {"tools": [tool]}
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, **extra), "model": "big"})
    named = "extra_body" if inside else "server tools"
    assert r.status_code == 400 and named in r.json()["error"]["message"], r.text
    assert not seen and guard.db.spend_today() == 0


def test_the_callers_tools_without_a_type_still_go_up(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    tools = [{"name": "read", "input_schema": {"type": "object"}}, {"function": {"name": "read", "parameters": {}}}]
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, tools=tools), "model": "big"})
    assert r.status_code == 200 and "x-trioditis-dropped" not in r.headers, r.text
    assert seen[0]["tools"] == tools


@pytest.mark.parametrize("tool", UNTYPED[:3])
def test_a_local_model_named_with_a_server_tool_is_not_refused(run, tool):
    config = raw()
    config["models"]["near"]["capabilities"] = ["tools"]
    r, sent, costs = run({"model": "near", "messages": [{"role": "user", "content": "hi"}], "tools": [FUNCTION, tool]},
                         config=config)
    assert r.status_code == 200 and sent[0][0].startswith("http://localhost:11434"), r.text
    assert FUNCTION in sent[0][1]["tools"] and costs == [0]
