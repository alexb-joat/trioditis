# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The caps count what a provider bills beside tokens: each web search, and the higher price of US-only inference.
Every request here is invented."""
# ruff: noqa: F811 -- the fixtures are imported and then named as arguments
import json

import httpx
import pytest

from tests.test_claude_cache import answer, raw, run  # noqa: F401 -- run is a fixture
from tests.test_gate import Chunks, client_for, home, make_app  # noqa: F401 -- home is a fixture
from tests.test_trioditis import _env  # noqa: F401 -- a fixture
from trioditis.billedfields import claude_bill
from trioditis.fees import with_extras
from trioditis_metrics import BudgetCaps, billed

ASK = [{"role": "user", "content": "hi"}]
USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "total_tokens": 1_000_000}
INPUT = 4.0  # what tests.test_claude_cache.PRICE asks for a million input tokens


def searching(uses=None, **more):
    tool = {"type": "web_search_20250305", "name": "web_search", **({"max_uses": uses} if uses else {}), **more}
    return {"messages": ASK, "tools": [tool]}


def cost(run, body, usage=USAGE, **kw):
    r, _, costs = run(body, reply=lambda req: answer(usage), **kw)
    assert r.status_code == 200
    return costs[0]


def test_an_answer_without_extras_costs_its_tokens(run):
    assert cost(run, {"messages": ASK}) == pytest.approx(INPUT)


def test_us_only_inference_costs_a_tenth_more(run):
    assert cost(run, {"messages": ASK, "inference_geo": "us"}) == pytest.approx(INPUT * 1.1)
    assert cost(run, {"messages": ASK}, USAGE | {"inference_geo": "us"}) == pytest.approx(INPUT * 1.1)
    assert cost(run, {"messages": ASK, "inference_geo": "us"}, USAGE | {"inference_geo": "global"}) == pytest.approx(INPUT)


@pytest.mark.parametrize("field", ["server_tool_use", "server_tool_use_details"])
def test_the_searches_an_answer_reports_are_paid_for(run, field):
    assert cost(run, searching(5), USAGE | {field: {"web_search_requests": 3}}) == pytest.approx(INPUT + 0.03)


@pytest.mark.parametrize("extra", [{"web_search_options": {}}, {"plugins": [{"id": "web"}]}])
def test_a_request_that_always_searches_pays_for_one_when_the_answer_counts_none(run, extra):
    assert cost(run, {"messages": ASK, **extra}) == pytest.approx(INPUT + 0.01)


@pytest.mark.parametrize("model, fee", [("google/gemini-3-pro", 0.014), ("google/gemini-2.5-flash", 0.035),
                                        ("openai/gpt-4o-search-preview", 0.025), ("openai/gpt-6.1", 0.01)])
def test_the_fee_is_the_providers(run, model, fee):
    assert cost(run, {"messages": ASK, "web_search_options": {}}, config=raw(model)) == pytest.approx(INPUT + fee)


@pytest.mark.parametrize("body, held", [(searching(50), 0.50), (searching(), 0.10)])
def test_a_cap_holds_the_searches_before_the_call(run, body, held):
    # A search can bring anything, so the whole window of 200,000 tokens is held ($0.80), and the searches on top.
    low = BudgetCaps(daily_usd=0.8 + held - 0.01, monthly_usd=100)
    _, sent, _ = run({**body, "max_tokens": 10}, caps=low)
    assert [u for u, _ in sent if "openrouter" in u] == []
    _, sent, _ = run({**body, "max_tokens": 10}, caps=BudgetCaps(daily_usd=0.8 + held + 0.05, monthly_usd=100))
    assert [u for u, _ in sent if "openrouter" in u]


def test_a_function_named_web_search_is_free(run):
    tools = [{"type": "function", "function": {"name": "web_search", "parameters": {}}}]
    assert cost(run, {"messages": ASK, "tools": tools}) == pytest.approx(INPUT)


def passthrough_cost(home, request: dict, usage: dict, stream: bool):
    (home / "prices.json").write_text(json.dumps({"m": {"input": 4, "output": 20}}), encoding="utf-8")
    start = {"type": "message_start", "message": {"model": "m", "usage": {**usage, "server_tool_use": None,
                                                                          "output_tokens": 0}}}
    end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage}
    events = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in (start, end, {"type": "message_stop"}))

    def upstream(req):
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks([events.encode()]))
        whole = json.dumps({"type": "message", "model": "m", "usage": usage, "content": []}).encode()
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Chunks([whole]))

    app, metrics = make_app(home, upstream)
    with client_for(app) as client:
        r = client.post("/v1/messages", headers={"x-api-key": "sk-ant-test"},
                        json={"model": "m", "max_tokens": 10, "messages": ASK, "stream": stream, **request})
    assert r.status_code == 200
    return metrics.conn.execute("SELECT cost FROM calls").fetchone()[0]


@pytest.mark.parametrize("stream", [False, True])
def test_claude_code_calls_count_searches_and_us_only(home, stream):
    usage = {"input_tokens": 1_000_000, "output_tokens": 0, "server_tool_use": {"web_search_requests": 2},
             "inference_geo": "us"}
    assert passthrough_cost(home, {}, usage, stream) == pytest.approx(4 * 1.1 + 0.02)


def test_an_answer_that_names_both_counts_each_search_once_and_the_us_tenth_on_tokens_only(run):
    usage = USAGE | {"inference_geo": "us", "server_tool_use": {"web_search_requests": 3}}
    assert cost(run, searching(5), usage) == pytest.approx(INPUT * 1.1 + 0.03)


def test_a_tier_price_keeps_the_searches_and_the_us_tenth():
    assert with_extras(5.0, {"us": True, "searches": 2, "fee": 0.01}) == pytest.approx(5.52)


def test_claude_parts_and_searches_are_each_counted_once():
    priced = []

    def price(name, usage):
        priced.append(usage)
        return billed.searches(usage) * 0.01 + 1.0

    usage = {"prompt_tokens": 10, "completion_tokens": 1, "searches": 2, "web_search_requests": 2}
    _, total, unknown = claude_bill(price, [{"type": "compaction", "input_tokens": 5, "output_tokens": 1}], "m",
                                    usage, 1.02)
    assert total == pytest.approx(2.02) and not unknown  # two parts, two searches
    assert all("searches" not in u and "web_search_requests" not in u for u in priced)

