# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Tokens read from a provider's cache, or written to it, at their own prices when prices.json gives them.

The numbers are Anthropic's for Claude Opus 5.6 on 24 December 2026, USD per 1M tokens: input 4, output 20,
cache read 0.20, cache write 5 for 5 minutes and 8 for an hour."""
import json

import httpx
import pytest

from tests.test_gate import BODY, KEYED, client_for, home, make_app, wire  # noqa: F401 -- home is a fixture
from trioditis import __main__ as cli
from trioditis.app import _clean_usage
from trioditis.pricefacts import SCHEMA, facts_by_api_id, keep_own_tier, plan_import, same_price
from trioditis_metrics.prices import Prices

BASE = {"input": 4, "output": 20}
CACHE = {"cache_read": 0.2, "cache_write": 5, "cache_write_1h": 8}


def priced(tmp_path, entry) -> Prices:
    (tmp_path / "prices.json").write_text(json.dumps({"big": entry}), encoding="utf-8")
    return Prices(tmp_path / "prices.json")


def turn(read: int, w5: int, w1: int, split: bool = True) -> dict:
    u = {"input_tokens": 2000, "cache_read_input_tokens": read, "cache_creation_input_tokens": w5 + w1, "output_tokens": 800}
    return u | ({"cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}} if split else {})


def whole(usage: dict) -> httpx.Response:
    return wire(200, json.dumps({"id": "msg_x", "type": "message", "model": "claude-x", "content": [], "usage": usage}).encode(),
                **{"content-type": "application/json"})


def streamed(usage: dict) -> httpx.Response:
    start = {"type": "message_start", "message": {"id": "msg_x", "type": "message", "model": "claude-x",
                                                  "usage": usage | {"output_tokens": 1}}}
    end = {"type": "message_delta", "delta": {}, "usage": {"output_tokens": usage["output_tokens"]}}
    return wire(200, b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in (start, end)),
                **{"content-type": "text/event-stream"})


@pytest.mark.parametrize("answer", [whole, streamed])
@pytest.mark.parametrize("keys, usage, cost", [
    (CACHE, turn(180_000, 1_000, 0), 0.065), (CACHE, turn(0, 60_000, 0), 0.324), (CACHE, turn(0, 0, 60_000), 0.504),
    ({}, turn(180_000, 1_000, 0), 0.748), ({}, turn(0, 60_000, 0), 0.264), ({}, turn(0, 0, 60_000), 0.264),  # as before
    (CACHE, turn(0, 40_000, 20_000), 0.384),
    (CACHE, turn(0, 60_000, 0, split=False), 0.504),  # no word on how long: the dearer of the two
])
def test_a_key_call_counts_what_the_cache_costs(home, answer, keys, usage, cost):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": BASE | keys}))
    app, metrics = make_app(home, lambda req: answer(usage))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    [row] = [dict(r) for r in metrics.conn.execute("SELECT * FROM calls")]
    assert row["cost"] == pytest.approx(cost)
    assert (row["tokens_in"], row["cached_tokens"]) == (2000 + 60_000 if usage["cache_read_input_tokens"] == 0 else 183_000,
                                                        usage["cache_read_input_tokens"])


@pytest.mark.parametrize("split, total, cost", [
    ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1_000}, 101_000, 0.808),
    ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}, 100_000, 0.8),
    ({"ephemeral_5m_input_tokens": 40_000, "ephemeral_1h_input_tokens": 10_000}, 100_000, 0.68),
    ({"ephemeral_5m_input_tokens": 200_000, "ephemeral_1h_input_tokens": 0}, 100_000, 0.5),  # a split above the total
])
def test_written_tokens_the_split_leaves_out_count_as_an_hours(home, split, total, cost):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": BASE | CACHE}))
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": total, "cache_creation": split}
    app, metrics = make_app(home, lambda req: whole(usage))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    assert metrics.conn.execute("SELECT cost FROM calls").fetchone()[0] == pytest.approx(cost)


def test_without_cache_prices_the_count_is_the_same_to_the_last_digit(tmp_path):
    prices = priced(tmp_path, {"input": 1.1, "output": 4.4})
    # Priced in parts and added up, this one came to 0.183067.
    assert prices.estimate("big", 165_065, 340, 106_692, 47_270, 41_239) == prices.estimate("big", 165_065, 340) == 0.183068


@pytest.mark.parametrize("keys, cost", [
    ({"cache_read": 0.4}, 0.4 + 4 + 4), ({"cache_write": 5}, 4 + 5 + 5),  # an hour's write is never cheaper than a short one
    ({"cache_write_1h": 8}, 4 + 4 + 8), ({}, 12.0)])
def test_a_cache_price_left_out_counts_at_the_input_price(tmp_path, keys, cost):
    usage = {"prompt_tokens": 3_000_000, "completion_tokens": 0, "cached_tokens": 1_000_000,
             "cache_write_tokens": 2_000_000, "cache_write_1h_tokens": 1_000_000}
    prices = priced(tmp_path, BASE | keys)
    assert prices.cost("big", False, usage) == pytest.approx(cost) and prices.problem is None


def test_a_routed_call_reads_the_cache_at_its_price(tmp_path):
    usage = _clean_usage({"prompt_tokens": 1_000_000, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 900_000}})
    assert priced(tmp_path, BASE).cost("big", False, usage) == 4.0
    (tmp_path / "two").mkdir()
    assert priced(tmp_path / "two", BASE | {"cache_read": 0.2}).cost("big", False, usage) == pytest.approx(0.58)


@pytest.mark.parametrize("cached, cost", [(5_000_000, 0.2), (-5, 4.0)])
def test_a_cached_count_that_cannot_be_never_gives_a_price_below_the_cache_price(tmp_path, cached, cost):
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "cached_tokens": cached}
    assert priced(tmp_path, BASE | CACHE).cost("big", False, usage) == pytest.approx(cost)


def test_a_long_context_tier_has_its_own_cache_prices(tmp_path):
    tier = {"threshold": 100_000, "input": 8, "output": 40}
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "cached_tokens": 1_000_000}
    prices = priced(tmp_path, BASE | CACHE | {"long_context": tier | {"cache_read": 0.4}})
    assert prices.cost("big", False, usage) == pytest.approx(0.4) and prices.problem is None
    (tmp_path / "two").mkdir()
    prices = priced(tmp_path / "two", BASE | CACHE | {"long_context": tier})
    assert prices.cost("big", False, usage) == 8.0 and prices.problem is None  # the tier's input price, not the entry's 0.20


@pytest.mark.parametrize("key", CACHE)
@pytest.mark.parametrize("value", ["$1", -1, None, True, [1]])
def test_a_malformed_cache_price_is_named_and_the_input_price_counts(tmp_path, key, value):
    usage = {"prompt_tokens": 3_000_000, "completion_tokens": 0, "cached_tokens": 1_000_000,
             "cache_write_tokens": 2_000_000, "cache_write_1h_tokens": 1_000_000}
    prices = priced(tmp_path, BASE | {key: value})
    assert prices.cost("big", False, usage) == 12.0 and f"big.{key} is " in prices.problem  # the passthrough is never held
    (tmp_path / "two").mkdir()
    prices = priced(tmp_path / "two", BASE | {"long_context": BASE | {"threshold": 5, key: value}})
    assert prices.cost("big", False, usage) == 12.0 and f"big.long_context.{key} is " in prices.problem


def test_an_import_keeps_your_cache_prices_and_says_so():
    facts = {"$schema": SCHEMA, "providers": {"p": {"models": {"x": {"apiId": "x-1", "price": BASE | {
        "longContext": {"threshold": 100, "input": 8, "output": 40}}}}}}}
    mine = {"big": BASE | CACHE | {"input": 5, "long_context": {"threshold": 100, "input": 9, "output": 40, "cache_read": 0.4}}}
    table, [line], _ = plan_import(facts, {"big": "x-1"}, mine)
    new = table["big"]
    assert {k: new[k] for k in CACHE} == CACHE and new["input"] == 4
    assert new["long_context"] == {"threshold": 100, "input": 8, "output": 40, "cache_read": 0.4}
    assert "your cache prices stay" in line and "long-context tier (" not in line
    assert same_price(new, keep_own_tier(new, facts_by_api_id(facts)["x-1"]))  # or refit would propose it for ever


def test_check_names_the_models_whose_cached_tokens_count_as_input(tmp_path, monkeypatch):
    from trioditis_metrics import guard, prices
    monkeypatch.setattr(guard, "DEFAULT_CONFIG_PATH", tmp_path / "budget.json")
    monkeypatch.setattr(prices, "DEFAULT_PRICES_PATH", tmp_path / "prices.json")
    (tmp_path / "prices.json").write_text(json.dumps({"big": BASE, "mid": BASE | CACHE}))
    lines = [line for line in cli._caps_lines(cloud=("big", "mid", "unpriced")) if "cache_read" in line]
    assert len(lines) == 1 and lines[0].startswith("note: ") and "for big in" in lines[0]
    assert "cache_write and cache_write_1h" in lines[0]  # cache_read alone would leave Claude's writes under their price
    (tmp_path / "prices.json").write_text(json.dumps({"big": BASE | CACHE}))
    assert not [line for line in cli._caps_lines(cloud=("big",)) if "cache_read" in line]
