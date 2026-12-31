# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Edges of the spending caps that could break with every other test still passing: a cap that is exactly used up and a
call that exactly fits; unpriced calls against monthly and per-provider caps; a provider's monthly cap in budget.json
and one under "anthropic" in other capitals; where today and this month begin; how long and until when a running call
stays held; the prompt's share of that hold; a model asked for by name that answers without usage; and cache writes
larger than the prompt."""
from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_trioditis import _cloud_only_app, body
from trioditis_metrics import guard as guard_mod
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices

CALL = {"route": "code", "model": "big", "provider": "cloud", "local": False, "status": 200}


@pytest.fixture
def db(tmp_path):
    return MetricsDB(tmp_path / "metrics.db")


def test_a_cap_that_is_used_up_stops_a_call_expected_to_cost_nothing(db):
    """A model without a price is held at $0, so only "spent has reached the cap" stops it."""
    assert "daily cap reached" in BudgetGuard(db, BudgetCaps(daily_usd=0)).check("cloud")
    db.record({**CALL, "cost": 1.0})
    assert "daily cap reached" in BudgetGuard(db, BudgetCaps(daily_usd=1.0)).check("cloud")


def test_a_call_that_exactly_fits_under_the_cap_goes(db):
    held, reason = BudgetGuard(db, BudgetCaps(daily_usd=1.0, monthly_usd=1.0)).reserve("cloud", 1.0)
    assert held is not None and reason is None


@pytest.mark.parametrize("caps, says", [
    ({"daily_usd": 100, "monthly_usd": 1}, "monthly cap reached"),
    ({"daily_usd": 100, "providers": {"cloud": {"daily_usd": 1}}}, "cloud daily cap reached"),
    ({"daily_usd": 100, "providers": {"cloud": {"monthly_usd": 1}}}, "cloud monthly cap reached")])
def test_an_assumed_price_counts_against_monthly_and_provider_caps_too(db, caps, says):
    db.record({**CALL, "cost": None, "unpriced": True})
    assert says in BudgetGuard(db, BudgetCaps(assume_unpriced_usd=2.0, **caps)).check("cloud")


def test_a_providers_monthly_cap_in_budget_json_holds(db, tmp_path):
    path = tmp_path / "budget.json"
    path.write_text('{"daily_usd": 100, "providers": {"cloud": {"monthly_usd": 1}}}', encoding="utf-8")
    db.record({**CALL, "cost": 1.0})
    assert "cloud monthly cap reached" in BudgetGuard(db).check("cloud", caps=BudgetCaps.load(path))


def test_a_call_still_running_after_ten_minutes_is_still_held(db, monkeypatch):
    """A long streamed answer records its cost only at the end: until then its hold is all the caps see of it."""
    now = [1000.0]
    monkeypatch.setattr(guard_mod.time, "monotonic", lambda: now[0])
    guard = BudgetGuard(db, BudgetCaps(daily_usd=1.0))
    guard.reserve("cloud", 0.8)
    now[0] += 600
    assert "would be crossed" in guard.reserve("cloud", 0.8)[1]


def test_last_months_spend_does_not_count_this_month(db):
    noon = time.mktime((2026, 10, 20, 12, 0, 0, 0, 0, -1))
    db.record({**CALL, "cost": 4.0}, ts=time.mktime((2026, 9, 30, 23, 59, 59, 0, 0, -1)))
    db.record({**CALL, "cost": 0.5}, ts=time.mktime((2026, 10, 1, 0, 0, 1, 0, 0, -1)))
    assert db.spend_this_month(noon) == 0.5


def test_a_call_just_after_midnight_counts_today(db):
    noon = time.mktime((2026, 10, 20, 12, 0, 0, 0, 0, -1))
    db.record({**CALL, "cost": 0.5}, ts=time.mktime((2026, 10, 20, 0, 0, 1, 0, 0, -1)))
    db.record({**CALL, "cost": 4.0}, ts=time.mktime((2026, 10, 19, 23, 59, 59, 0, 0, -1)))
    assert db.spend_today(noon) == 0.5


def test_an_unpriced_call_from_earlier_in_the_month_counts_this_month(db):
    noon = time.mktime((2026, 10, 20, 12, 0, 0, 0, 0, -1))
    db.record({**CALL, "cost": None, "unpriced": True}, ts=noon - 5 * 24 * 3600)
    assert (db.unpriced_today(noon), db.unpriced_this_month(noon)) == (0, 1)


@pytest.mark.parametrize("stream", [False, True])
def test_the_hold_stays_until_the_real_cost_is_recorded(tmp_path, monkeypatch, stream):
    """Released any earlier, a call that arrives while the answer is still on its way out sees neither."""
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 500}}
    sse = b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":500}}\n\ndata: [DONE]\n\n'

    def provider(req):
        if stream:
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=answer)

    app, guard = _cloud_only_app(tmp_path, provider)
    record, held = guard.db.record, []
    monkeypatch.setattr(guard.db, "record", lambda rec, ts=None, **kw: (held.append(guard.pending()), record(rec, ts, **kw))[1])
    r = TestClient(app, base_url="http://127.0.0.1:8787").post(
        "/v1/chat/completions", json=body("hi", max_tokens=1000, stream=stream))
    assert r.status_code == 200
    assert held == [pytest.approx(0.6)] and guard.pending() == 0


@pytest.mark.parametrize("read, write, hour, usd", [
    (600_000, 900_000, 0, 0.6 * 1 + 0.4 * 4),        # no more written than the prompt has left after what was read
    (0, 500_000, 900_000, 0.5 * 8 + 0.5 * 2)])       # no more kept for an hour than was written at all
def test_written_tokens_past_the_prompt_are_not_charged(tmp_path, read, write, hour, usd):
    path = tmp_path / "prices.json"
    path.write_text('{"m": {"input": 2, "output": 0, "cache_read": 1, "cache_write": 4, "cache_write_1h": 8}}', encoding="utf-8")
    assert Prices(path).estimate("m", 1_000_000, 0, read, write, hour) == pytest.approx(usd)


def test_a_cap_written_anthropic_in_other_capitals_holds_cloud_calls(tmp_path, monkeypatch):
    """The gate records its calls under "anthropic", which is no name in config.yaml: the guard is told it too."""
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    _, guard = _cloud_only_app(tmp_path, lambda req: httpx.Response(500))
    reason = guard.check("cloud", caps=BudgetCaps(providers={"Anthropic": {"daily_usd": 1.0}}))
    assert "providers.Anthropic caps nothing" in reason
    assert "calls are recorded under \"anthropic\"" in reason and "config.yaml writes" not in reason


def test_a_model_asked_by_name_that_answers_without_usage_is_charged_its_estimate(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}]}
    app, guard = _cloud_only_app(tmp_path, lambda req: httpx.Response(200, json=answer))
    r = TestClient(app, base_url="http://127.0.0.1:8787").post(
        "/v1/chat/completions", json=body("hi", model="big", max_tokens=1000))
    assert r.status_code == 200
    assert guard.db.spend_today() == pytest.approx(0.6)


def test_the_size_of_the_prompt_is_part_of_what_is_held(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    sent = []
    app, _ = _cloud_only_app(tmp_path, lambda req: (sent.append(req), httpx.Response(500))[1])
    (tmp_path / "prices.json").write_text('{"big": {"input": 600, "output": 0}}', encoding="utf-8")
    r = TestClient(app, base_url="http://127.0.0.1:8787").post(
        "/v1/chat/completions", json=body("word " * 2000, max_tokens=10))  # about 2500 tokens: $1.50 of a $1.00 cap
    assert r.status_code == 429 and "would be crossed" in r.json()["error"]["message"] and not sent


def test_an_event_stream_sent_to_a_request_without_stream_is_an_answer(tmp_path, monkeypatch):
    """Some providers stream whatever is asked: it is put together into one answer and no second model is paid for."""
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    sse = (b'data: {"choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]}\n\n'
           b'data: [DONE]\n\n')
    asked = []
    app, _ = _cloud_only_app(tmp_path, lambda req: asked.append(1) or httpx.Response(
        200, content=sse, headers={"content-type": "text/event-stream"}))
    r = TestClient(app, base_url="http://127.0.0.1:8787").post(
        "/v1/chat/completions", json=body("hi", model="big", max_tokens=1000))
    assert (r.status_code, len(asked)) == (200, 1) and r.json()["choices"][0]["message"]["content"] == "hi"
