"""Effort on routed calls (OpenAI format): trioditis/routedeffort.py and its use in the chat handler."""

import json
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import create_app
from trioditis.config import ConfigError, parse_config
from trioditis.routedeffort import PARAMS, at_or_below, for_candidate, levels_by_api_id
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
        },
        "models": {
            "astra": {"provider": "openai", "id": "gpt-astra"},
            "sol": {"provider": "openai", "id": "gpt-sol"},
            "old": {"provider": "openai", "id": "gpt-old"},
            "claude": {"provider": "anthropic", "id": "claude-x"},
            "mirrored": {"provider": "mirror", "id": "gpt-astra"},
            "argon": {"provider": "google", "id": "gemini-argon"},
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


# ------------------------------------------------------------------ config

def test_config_reads_routed_and_warns_without_facts(tmp):
    assert parse_config(raw(tmp)).effort.routed == "apply"
    assert parse_config({**raw(tmp), "effort": {"routed": False}}).effort.routed == "off"  # YAML's bare off
    assert parse_config({**raw(tmp), "effort": {"claude_code": "off"}}).effort.routed == "off"
    with pytest.raises(ConfigError, match="effort.routed must be one of off, apply"):
        parse_config({**raw(tmp), "effort": {"routed": "shadow"}})
    warnings = parse_config(raw(tmp, facts=False)).warnings
    assert any("effort.routed is apply, but no facts file" in w for w in warnings)
