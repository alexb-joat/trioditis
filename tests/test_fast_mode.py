# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Fast mode: the answer's `usage.speed` says "fast", and the call costs more than the standard price.

The numbers are Anthropic's for Claude Opus 5.6 on 25 December 2026, USD per 1M tokens: 4 in and 20 out, 8 and 40 in
fast mode. Every model with a fast mode cost exactly twice its standard price that day, caches included."""
import gzip
import json

import httpx
import pytest

from tests.test_cache_prices import BASE, CACHE, priced, streamed, whole
from tests.test_gate import BODY, KEYED, client_for, home, make_app, wire  # noqa: F401 -- home is a fixture
from tests.test_trioditis import _env, body, cfg, make_client, not_ollama  # noqa: F401 -- _env is a fixture
from trioditis.app import _clean_usage
from trioditis.pricefacts import SCHEMA, facts_by_api_id, keep_own_tier, plan_import, same_price
from trioditis_metrics import BudgetCaps, MetricsDB

FAST = {"input": 10, "output": 50}
USED = {"input_tokens": 100_000, "output_tokens": 10_000}  # $0.60 at the standard price
TOLD = {"prompt_tokens": 100_000, "completion_tokens": 10_000}


@pytest.mark.parametrize("answer", [whole, streamed])
@pytest.mark.parametrize("entry, speed, cost", [
    (BASE, "standard", 0.6), (BASE, None, 0.6), (BASE | {"fast": FAST}, "standard", 0.6),
    (BASE | {"fast": FAST}, "fast", 1.5), (BASE, "fast", 1.2)])
def test_a_claude_code_call_in_fast_mode_counts_what_fast_mode_costs(home, answer, entry, speed, cost):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": entry}))
    app, metrics = make_app(home, lambda req: answer(USED | {"speed": speed}))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    assert metrics.conn.execute("SELECT cost FROM calls").fetchone()[0] == pytest.approx(cost)


def test_a_stream_that_says_fast_only_at_its_end_counts_as_fast(home):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": BASE}))
    events = [{"type": "message_start", "message": {"id": "msg_x", "type": "message", "model": "claude-x",
                                                    "usage": USED | {"output_tokens": 1, "speed": "standard"}}},
              {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 10_000, "speed": "fast"}},
              {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 10_000, "speed": None}}]
    sent = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    app, metrics = make_app(home, lambda req: wire(200, sent, **{"content-type": "text/event-stream"}))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    assert metrics.conn.execute("SELECT cost FROM calls").fetchone()[0] == pytest.approx(1.2)


@pytest.mark.parametrize("pack", [bytes, gzip.compress])
@pytest.mark.parametrize("said, cost", [({}, 1.2), ({"speed": "standard"}, 0.6)])
def test_an_answer_that_does_not_say_its_speed_counts_at_the_speed_asked_for(home, pack, said, cost):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": BASE}))
    app, metrics = make_app(home, lambda req: whole(USED | said))
    asked = json.dumps({"model": "claude-x", "max_tokens": 16, "speed": "fast", "messages": [{"role": "user", "content": "hi"}]})
    client_for(app).post("/v1/messages", content=pack(asked.encode()), headers=KEYED)
    assert metrics.conn.execute("SELECT cost FROM calls").fetchone()[0] == pytest.approx(cost)


def test_the_cache_in_fast_mode_costs_more_by_the_same_factor(tmp_path):
    usage = {"prompt_tokens": 3_000_000, "completion_tokens": 0, "cached_tokens": 1_000_000,
             "cache_write_tokens": 2_000_000, "cache_write_1h_tokens": 1_000_000}
    wanted = [(BASE | CACHE, 2 * 13.2), (BASE | CACHE | {"fast": {"input": 8, "output": 40}}, 2 * 13.2),
              (BASE | CACHE | {"fast": {"input": 8, "output": 40, "cache_read": 1}}, 1 + 26)]
    for i, (entry, cost) in enumerate(wanted):
        (tmp_path / str(i)).mkdir()
        prices = priced(tmp_path / str(i), entry)
        assert prices.cost("big", False, usage) == pytest.approx(13.2) and prices.problem is None
        assert prices.cost("big", False, usage | {"speed": "fast"}) == pytest.approx(cost)


def test_fast_mode_without_a_price_of_its_own_doubles_the_tier_too_and_is_said_once(tmp_path, capsys):
    prices = priced(tmp_path, BASE | {"long_context": {"threshold": 50_000, "input": 6, "output": 30}})
    assert prices.cost("big", False, TOLD) == pytest.approx(0.9) and not capsys.readouterr().err
    assert prices.cost("big", False, TOLD | {"speed": "fast"}) == pytest.approx(1.8)
    prices.cost("big", False, TOLD | {"speed": "fast"})
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "big" in said and "twice" in said and '"fast"' in said and "prices.json" in said


@pytest.mark.parametrize("fast, named", [(3, "big.fast is 3"), ({}, "big.fast has neither"), ({"in": 8}, "big.fast.in"),
                                         ({"input": "$8", "output": 40}, "big.fast.input is"),
                                         ({"input": 8, "output": 40, "threshold": 5}, "big.fast.threshold")])
def test_a_mistake_in_the_fast_price_holds_cloud_calls_and_never_counts_less_than_twice(tmp_path, fast, named):
    prices = priced(tmp_path, BASE | {"fast": fast})
    assert prices.cost("big", False, TOLD | {"speed": "fast"}) == pytest.approx(1.2)  # the passthrough is never held
    assert named in prices.problem


def test_an_import_keeps_your_fast_price_and_says_so():
    facts = {"$schema": SCHEMA, "providers": {"p": {"models": {"x": {"apiId": "x-1", "price": BASE}}}}}
    table, [line], _ = plan_import(facts, {"big": "x-1"}, {"big": {"input": 5, "output": 25, "fast": FAST}})
    assert table["big"]["fast"] == FAST and "your fast-mode price stays" in line
    assert same_price(table["big"], keep_own_tier(table["big"], facts_by_api_id(facts)["x-1"]))


def routed(tmp_path, usage: dict | None, caps=None, **asked):
    metrics = MetricsDB(tmp_path / "metrics.db")
    answer = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]} | ({"usage": usage} if usage else {})
    client = make_client(not_ollama(lambda r: httpx.Response(200, json=answer)), cfg(routes={"c": {"models": ["big"]}},
                         default_route="c"), metrics=metrics, prices=priced(tmp_path, BASE), caps=caps)
    got = client.post("/v1/chat/completions", json=body("hello", max_tokens=10_000, **asked))
    return got, metrics.conn.execute("SELECT cost FROM calls").fetchone()[0]


def test_a_routed_call_in_fast_mode_counts_twice(tmp_path):
    assert _clean_usage(TOLD | {"speed": "fast"}) == TOLD | {"speed": "fast"}
    assert _clean_usage(TOLD | {"speed": "a private word"}) == TOLD
    for i, (said, asked, cost) in enumerate([({"speed": "fast"}, {}, 1.2), ({}, {}, 0.6), ({}, {"speed": "fast"}, 1.2),
                                             ({"speed": "standard"}, {"speed": "fast"}, 0.6)]):
        (tmp_path / str(i)).mkdir()
        assert routed(tmp_path / str(i), TOLD | said, BudgetCaps(daily_usd=9), **asked)[1] == pytest.approx(cost)


def test_the_hold_for_a_request_that_asks_for_fast_mode_is_the_fast_price(tmp_path):
    caps = BudgetCaps(daily_usd=0.3)  # 10,000 tokens out are $0.20, and $0.40 in fast mode
    assert routed(tmp_path, TOLD, caps)[0].status_code == 200
    (tmp_path / "fast").mkdir()
    got, _ = routed(tmp_path / "fast", TOLD, caps, speed="fast")
    assert got.status_code == 429 and "daily cap would be crossed" in got.text
