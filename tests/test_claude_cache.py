# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Caching for a Claude model at OpenRouter: which requests get the mark, and what cached tokens count.

The mark and the usage block have the shapes OpenRouter documents (read on 25 December 2026):
https://openrouter.ai/docs/guides/best-practices/prompt-caching.md and
https://openrouter.ai/docs/cookbook/administration/usage-accounting.md. No live call was made."""
import copy
import json
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis import __main__ as cli
from trioditis import router
from trioditis.app import _clean_usage, create_app
from trioditis.config import ConfigError, parse_config
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices

MARK = {"type": "ephemeral"}
PRICE = {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5, "cache_write_1h": 8}
FIRST = [{"role": "system", "content": "You are a careful coding agent."}, {"role": "user", "content": "Fix the bug"}]
LATER = [*FIRST, {"role": "assistant", "content": "Which file?"}, {"role": "user", "content": "The parser"}]
TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}}}]
OPENROUTER = "https://openrouter.ai/api/v1"


def raw(model="anthropic/claude-opus-5.6", url=OPENROUTER, second=None, **provider):
    models = {"big": {"provider": "cloud", "id": model, "capabilities": ["tools"], "context_tokens": 200_000},
              "near": {"provider": "home", "id": "small:1b", "context_tokens": 200_000}}
    providers = {"cloud": {"base_url": url, "api_key_env": "CLOUD_KEY", **provider},
                 "home": {"base_url": "http://localhost:11434/v1", "local": True}}
    if second:
        providers["other"] = {"base_url": second, "api_key_env": "CLOUD_KEY"}
        models["spare"] = {"provider": "other", "id": "anthropic/claude-opus-5.6", "capabilities": ["tools"],
                           "context_tokens": 200_000}
    return {"providers": providers, "models": models, "default_route": "chat",
            "routes": {"chat": {"models": ["big", *(["spare"] if second else []), "near"]}}}


def answer(usage=None):
    return httpx.Response(200, json={"id": "x", "object": "chat.completion", "usage": usage or {},
                                     "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": "ok"}}]})


def documented(prompt, out, read, write):
    """OpenRouter's documented Chat Completions usage block, with these counts."""
    return {"completion_tokens": out, "completion_tokens_details": {"reasoning_tokens": 0}, "cost": 0.000001,
            "cost_details": {"upstream_inference_cost": 19}, "prompt_tokens": prompt,
            "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write, "audio_tokens": 0},
            "total_tokens": prompt + out}


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(body, config, reply=..., caps=...) -> (answer, the bodies sent to a model, the recorded costs)."""
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLOUD_KEY", "sk-test-cloud")
    (tmp_path / "prices.json").write_text(json.dumps({"big": PRICE, "spare": PRICE}), encoding="utf-8")
    opened = []

    def go(*bodies, config=None, reply=lambda req: answer(), caps=None, path="/v1/chat/completions"):
        sent = []

        def upstream(req):
            if not req.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={"models": [], "data": []})
            sent.append((str(req.url), json.loads(req.content)))
            return reply(req)
        metrics = MetricsDB(tmp_path / f"m{len(opened)}.db")
        opened.append(metrics)
        config = {**(config or raw()), "logging": {"path": str(tmp_path / "decisions.jsonl")}}
        app = create_app(parse_config(config), transport=httpx.MockTransport(upstream), metrics=metrics,
                         budget=BudgetGuard(metrics, caps or BudgetCaps(daily_usd=100, monthly_usd=100)),
                         prices=Prices(tmp_path / "prices.json"), hardware_file=tmp_path / "hardware.json",
                         accounts_file=tmp_path / "accounts.json")
        with closing(TestClient(app, base_url="http://127.0.0.1:8787")) as client:
            for b in bodies:
                r = client.post(path, json={"model": "auto", **b})
        return r, sent, [row[0] for row in metrics.conn.execute("SELECT cost FROM calls")]
    yield go
    for m in opened:
        m.close()


@pytest.mark.parametrize("model", ["anthropic/claude-opus-5.6", "~anthropic/claude-sonnet-latest",
                                   "Anthropic/Claude-Haiku-4.5:beta"])
@pytest.mark.parametrize("stream", [False, True])
def test_a_later_turn_of_a_claude_chat_at_openrouter_asks_for_caching(run, model, stream):
    r, sent, _ = run({"messages": LATER, "stream": stream}, config=raw(model))
    assert r.status_code == 200
    assert sent[0][1]["cache_control"] == MARK
    assert sent[0][1]["messages"] == LATER  # the text itself goes out as it came


@pytest.mark.parametrize("body", [
    {"messages": FIRST},
    {"messages": FIRST, "tools": TOOLS},                                          # one forced tool call, say
    {"messages": [*FIRST, {"role": "assistant", "content": "The answer is"}]},    # the start of the first answer
])
def test_a_first_turn_is_not_marked_so_a_one_turn_chat_never_costs_more(run, body):
    _, sent, _ = run(body)
    assert sent[0][1] == {**body, "model": "anthropic/claude-opus-5.6"}


@pytest.mark.parametrize("config", [
    raw(url="https://api.anthropic.com/v1", model="claude-opus-5-6"),
    raw(url="https://api.openai.com/v1", model="gpt-x"),
    raw(url="https://gateway.example/v1"),                    # a Claude model behind another address
    raw(url="https://openrouter.ai.example/api/v1"),          # an address that only starts like OpenRouter's
    raw(model="openai/gpt-x"),                                # another model at OpenRouter
    raw(model="lab/claude-like"),
    raw(model="openrouter/auto"),
    raw(cache_claude=False),
])
@pytest.mark.parametrize("extra", [{}, {"tools": TOOLS, "temperature": 0.5}])
def test_every_other_provider_and_model_gets_the_request_it_got_before(run, config, extra):
    body = {"messages": LATER, **extra}
    _, sent, _ = run(body, config=config)
    assert sent[0][1] == {**body, "model": config["models"]["big"]["id"]}


def test_a_local_model_gets_no_mark(run):
    config = raw()
    config["routes"]["chat"]["models"] = ["near"]
    _, sent, _ = run({"messages": LATER}, config=config)
    assert sent[0][1] == {"messages": LATER, "model": "small:1b"}


def test_the_mark_does_not_follow_the_request_to_the_next_provider(run):
    def reply(req):
        return httpx.Response(503) if req.url.host == "openrouter.ai" else answer()
    _, sent, _ = run({"messages": LATER}, config=raw(second="https://gateway.example/v1"), reply=reply)
    assert ["cache_control" in b for _, b in sent] == [True, False]


def with_mark(where):
    body = {"messages": copy.deepcopy(LATER), "tools": copy.deepcopy(TOOLS)}
    block = {"type": "text", "text": "long text"}
    if where == "top":
        body["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    elif where == "top, empty":
        body["cache_control"] = None
    elif where == "block":
        body["messages"][0]["content"] = [{**block, "cache_control": MARK}]
    elif where == "openai block":
        body["messages"][0]["content"] = [{**block, "prompt_cache_breakpoint": {}}]
    elif where == "message":
        body["messages"][1]["cache_control"] = MARK
    elif where == "tool":
        body["tools"][0]["cache_control"] = MARK
    elif where == "function":
        body["tools"][0]["function"]["cache_control"] = MARK
    return body


@pytest.mark.parametrize("where", ["top", "top, empty", "block", "openai block", "message", "tool", "function"])
def test_a_client_that_sends_its_own_marks_keeps_exactly_those(run, where):
    body = with_mark(where)
    _, sent, _ = run(body)
    assert sent[0][1] == {**body, "model": "anthropic/claude-opus-5.6"}


def test_text_about_cache_control_is_not_a_mark(run):
    messages = [*LATER[:-1], {"role": "user", "content": 'What does "cache_control" do?'}]
    _, sent, _ = run({"messages": messages})
    assert sent[0][1]["cache_control"] == MARK


# --- what it counts ---------------------------------------------------------------------------------------------

def test_the_documented_usage_block_is_read_with_its_cached_reads_and_writes():
    assert _clean_usage(documented(194, 2, 0, 100)) == {
        "prompt_tokens": 194, "completion_tokens": 2, "total_tokens": 196, "cached_tokens": 0, "cache_write_tokens": 100}


@pytest.mark.parametrize("stream", [False, True])
def test_reads_and_writes_count_at_their_own_prices(run, stream):
    usage = documented(20_000, 100, 15_000, 4_000)

    def reply(req):
        if not stream:
            return answer(usage)
        chunk = {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
        last = {"object": "chat.completion.chunk", "choices": [], "usage": usage}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in (chunk, last))
                              + b"data: [DONE]\n\n")
    _, _, costs = run({"messages": LATER, "stream": stream}, reply=reply)
    # 1,000 plain at $4, 15,000 read at $0.20, 4,000 written at $5, 100 out at $20 (USD per 1M tokens)
    assert costs == [pytest.approx(0.004 + 0.003 + 0.02 + 0.002)]


def test_a_write_the_client_asked_to_keep_an_hour_counts_at_the_hours_price(run):
    # OpenRouter's block has one count for all written tokens; the client's own marks say how long.
    _, _, costs = run(with_mark("top"), reply=lambda req: answer(documented(10_000, 0, 0, 10_000)))
    assert costs == [pytest.approx(0.08)]


def long_chat(tokens=100_000):
    return [*LATER[:-1], {"role": "user", "content": "word " * (tokens * 4 // 5)}]


@pytest.mark.parametrize("cache, held", [(True, True), (False, False)])
def test_the_estimate_held_before_a_marked_call_takes_the_write_price(run, cache, held):
    # Held as about 200,000 tokens: $0.80 as plain input, $1.00 written to the cache. The cap lies between.
    caps = BudgetCaps(daily_usd=0.9, monthly_usd=100)
    _, sent, _ = run({"messages": long_chat(), "max_tokens": 1}, config=raw(cache_claude=cache), caps=caps)
    assert (sent[0][0].startswith("http://localhost")) is held


def test_an_answer_without_usage_is_charged_the_write_price(run):
    _, _, plain = run({"messages": long_chat(), "max_tokens": 1}, config=raw(cache_claude=False))
    _, _, marked = run({"messages": long_chat(), "max_tokens": 1})
    assert marked[0] / plain[0] == pytest.approx(1.25, rel=0.001)


def marked_chat(**mark):
    messages = long_chat()
    messages[0] = {**messages[0], "content": [{"type": "text", "text": "Be brief.", "cache_control": MARK | mark}]}
    return {"messages": messages, "max_tokens": 1}


class BreaksOff(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'data: {"choices": [{"index": 0, "delta": {"content": "ok"}}]}\n\n'
        raise httpx.ReadError("cut")


# A client's own marks write to the cache like Trioditis's: about 200,000 tokens at $4 plain, $5 kept 5 minutes, $8 an hour.
@pytest.mark.parametrize("mark, times", [({}, 1.25), ({"ttl": "1h"}, 2)])
@pytest.mark.parametrize("broken", [False, True])
def test_the_clients_own_marks_are_held_at_the_write_price(run, mark, times, broken):
    reply = (lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BreaksOff())) if broken \
        else (lambda req: answer())
    stream = {"stream": True} if broken else {}
    _, _, plain = run({"messages": long_chat(), "max_tokens": 1, **stream}, config=raw(cache_claude=False), reply=reply)
    _, _, marked = run(marked_chat(**mark) | stream, reply=reply)
    assert marked[0] / plain[0] == pytest.approx(times, rel=0.001)


@pytest.mark.parametrize("mark, cap", [({}, 0.9), ({"ttl": "1h"}, 1.3)])
def test_a_cap_between_the_two_prices_stops_a_client_marked_call(run, mark, cap):
    body = marked_chat(**mark)
    _, sent, _ = run(body, caps=BudgetCaps(daily_usd=cap, monthly_usd=100))
    assert sent[0][0].startswith("http://localhost")
    decision, _, _ = run(body, caps=BudgetCaps(daily_usd=cap, monthly_usd=100), path="/v1/route")
    assert any(r.startswith("skip big: the spending caps hold it") for r in decision.json()["reasons"])


# --- the route and the privacy check ------------------------------------------------------------------------------

def test_a_marked_conversation_keeps_its_opening_and_its_model(run):
    longer = [*LATER, {"role": "assistant", "content": "Done"}, {"role": "user", "content": "Write a poem about it"}]
    _, sent, _ = run({"messages": FIRST, "tools": TOOLS}, {"messages": LATER, "tools": TOOLS},
                     {"messages": longer, "tools": TOOLS})
    assert [u for u, _ in sent] == [f"{OPENROUTER}/chat/completions"] * 3
    assert {b["model"] for _, b in sent} == {"anthropic/claude-opus-5.6"}
    assert ["cache_control" in b for _, b in sent] == [False, True, True]
    for earlier, later in zip(sent[:-1], sent[1:], strict=True):  # each prompt starts with the one before, or nothing is read back
        assert later[1]["messages"][:len(earlier[1]["messages"])] == earlier[1]["messages"]
        assert later[1]["tools"] == earlier[1]["tools"]


def test_the_privacy_check_reads_the_request_as_the_client_sent_it(run, monkeypatch):
    from trioditis import app as app_module
    seen, real = [], router.decide

    async def decide(cfg, body, **kw):
        seen.append(copy.deepcopy(body))
        return await real(cfg, body, **kw)
    monkeypatch.setattr(app_module, "decide", decide)
    run({"messages": LATER})
    assert seen == [{"model": "auto", "messages": LATER}]


def test_a_sensitive_chat_still_stays_on_this_computer(run):
    messages = [*LATER, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "mail ann@example.com"}]
    r, sent, _ = run({"messages": messages})
    assert r.headers["x-trioditis-model"] == "near"
    assert [u for u, _ in sent] == ["http://localhost:11434/v1/chat/completions"] and "cache_control" not in sent[0][1]


# --- the switch ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["false", "auto", 1, []])
def test_a_wrong_value_is_named(value):
    with pytest.raises(ConfigError, match="providers.cloud.cache_claude must be true or false"):
        parse_config(raw(cache_claude=value))


def test_check_names_a_wrong_value_and_says_when_the_switch_does_nothing(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(raw(cache_claude="sometimes")))
    with pytest.raises(SystemExit, match="config error in .*providers.cloud.cache_claude must be true or false"):
        cli.main(["--config", str(path), "check"])
    assert parse_config(raw()).warnings == () == parse_config(raw(cache_claude=True)).warnings
    warned = parse_config(raw(url="https://gateway.example/v1", cache_claude=True)).warnings
    assert len(warned) == 1 and "providers.cloud.cache_claude has no effect" in warned[0]


@pytest.mark.parametrize("entry, named", [
    (PRICE, False),
    ({"input": 4, "output": 20, "cache_read": 0.2}, True),
])
def test_check_names_a_cached_model_without_a_write_price(tmp_path, monkeypatch, entry, named):
    monkeypatch.setenv("CLOUD_KEY", "sk-test-cloud")
    table = tmp_path / "prices.json"
    table.write_text(json.dumps({"big": entry}))
    monkeypatch.setattr("trioditis_metrics.prices.DEFAULT_PRICES_PATH", table)
    assert any("no cache_write price for big" in line for line in cli.cache_write_lines(parse_config(raw()))) is named
    assert cli.cache_write_lines(parse_config(raw(cache_claude=False))) == []
