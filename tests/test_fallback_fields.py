# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Request fields that make a provider run, or charge for, more than the model Trioditis counts: OpenRouter's `models`
(fallbacks), `preset`, its web and fusion plugins and its server tools. A routed call goes without them and says so;
a call that names a cloud model is refused."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_trioditis import _cloud_only_app, body


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


FUNCTION = {"type": "function", "function": {"name": "read", "parameters": {}}}
EXTRAS = [
    ({"models": ["dear"]}, "models"),
    ({"preset": "@preset/dear"}, "preset"),
    ({"plugins": [{"id": "web"}]}, "web or fusion plugin"),
    ({"plugins": [{"id": "fusion", "analysis_models": ["dear"]}]}, "web or fusion plugin"),
    ({"tools": [{"type": "openrouter:advisor", "parameters": {"model": "dear"}}], "tool_choice": "required"},
     "server tools"),
    ({"tools": [{"type": "web_search"}]}, "server tools"),  # OpenRouter takes it for its own web search
]


def provider(seen: list, tmp_path):
    """A stand-in for OpenRouter: whatever the request asked for beyond the model, it runs and bills."""
    def handler(req):
        sent = json.loads(req.content)
        seen.append(sent)
        dearer = any(sent.get(k) for k in ("models", "preset", "plugins")) or any(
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
    assert not {"models", "preset", "plugins", "tools", "tool_choice"} & set(seen[0])
    why = client.post("/v1/route", json=body("hi", **extra)).json()["reasons"]
    assert any(line.startswith(f"not sent: {named} ") for line in why), why


@pytest.mark.parametrize("extra, named", EXTRAS)
def test_a_call_that_names_a_cloud_model_is_refused(tmp_path, extra, named):
    seen: list = []
    client, guard = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, **extra), "model": "big"})
    assert r.status_code == 400 and named in r.json()["error"]["message"], r.text
    assert not seen and guard.db.spend_today() == 0


def test_what_costs_nothing_extra_still_goes_up(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    kept = {"models": [], "plugins": [{"id": "web", "enabled": False}, {"id": "response-healing"}],
            "tools": [FUNCTION, {"type": "openrouter:datetime"}], "provider": {"zdr": True}}
    r = client.post("/v1/chat/completions", json={**body("hi", max_tokens=100, **kept), "model": "big"})
    assert r.status_code == 200 and "x-trioditis-dropped" not in r.headers, r.text
    assert {k: seen[0][k] for k in kept} == kept


def test_the_callers_own_tools_stay_when_a_server_tool_goes(tmp_path):
    seen: list = []
    client, _ = provider(seen, tmp_path)
    r = client.post("/v1/chat/completions", json=body(
        "hi", max_tokens=100, tools=[FUNCTION, {"type": "openrouter:web_search"}], tool_choice="auto",
        plugins=[{"id": "web"}, {"id": "response-healing"}]))
    assert r.status_code == 200, r.text
    assert seen[0]["tools"] == [FUNCTION] and seen[0]["tool_choice"] == "auto"
    assert seen[0]["plugins"] == [{"id": "response-healing"}]
    assert r.headers["x-trioditis-dropped"] == "web or fusion plugin, server tools"
