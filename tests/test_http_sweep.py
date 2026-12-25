# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Odd provider answers that ended a call in a 500 with no record of it, and requests that ask for more output than
their hold against the caps covered."""
from __future__ import annotations

import json
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_caps_with_retries import ANSWER, Dropped, Setup, event, usd
from tests.test_trioditis import body, cfg
from trioditis.app import create_app
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices
from trioditis_metrics.ratelimits import parse


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def test_a_stream_refused_with_a_body_that_breaks_off_goes_on_to_the_next_model(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(400, stream=Dropped(b'{"error": ')), "second": httpx.Response(200, json=ANSWER)})
    r = s.ask(stream=True)
    assert r.status_code == 200 and s.asked == ["first", "second"]


@pytest.mark.parametrize("wait", ["\u00b2", "9" * 5000, "Mon, 01 Jan 99999999999 00:00:00 GMT"])
def test_a_retry_after_that_says_no_time_does_not_stop_the_next_model(tmp_path, wait):
    busy = httpx.Response(429, headers=[(b"retry-after", wait.encode("latin-1"))], json={})
    s = Setup(tmp_path, {"first": busy, "second": httpx.Response(200, json=ANSWER)})
    assert s.ask().status_code == 200 and s.asked == ["first", "second"]


@pytest.mark.parametrize("limit", ["inf", "18446744073709551615", "1e400"])
def test_a_rate_limit_too_big_to_store_does_not_lose_a_paid_answer(tmp_path, limit):
    paid = {**ANSWER, "usage": {"prompt_tokens": 0, "completion_tokens": 100}}
    s = Setup(tmp_path, {"first": httpx.Response(200, headers={"x-ratelimit-limit-tokens": limit,
                                                                "x-ratelimit-remaining-tokens": "7"}, json=paid)})
    assert s.ask().status_code == 200
    assert s.spent() == usd(0.06)  # 100 tokens at $600 per million: counted toward the caps
    assert parse({"x-ratelimit-limit-tokens": limit, "x-ratelimit-remaining-tokens": "7"})["tokens"] == {
        "limit": None, "remaining": 7, "reset_at": None}


@pytest.mark.parametrize("asked, held", [
    ({"max_tokens": 100, "n": 5}, 0.3),
    ({"max_tokens": 100, "n": 5.0}, 0.3),
    ({"max_tokens": 1500.0}, 0.9),
    ({"max_completion_tokens": 100, "max_tokens": 1500}, 0.9),  # which of the two a provider reads is its own choice
    ({"max_tokens": 100, "n": None}, 0.06),
])
def test_the_hold_covers_all_the_output_a_request_asks_for(tmp_path, asked, held):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    s.ask(**asked)
    assert s.held == [usd(held)]


@pytest.mark.parametrize("n", ["10", "", 0, -5, 2.5, True, [10], 1001, 1e300, 10**400])
@pytest.mark.parametrize("stream", [False, True])
def test_an_n_that_is_no_count_is_refused_before_a_provider_sees_it(tmp_path, n, stream):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    r = s.ask(n=n, stream=stream)
    assert r.status_code == 400 and "n must be a whole number from 1 to 1000" in r.json()["error"]["message"]
    assert len(r.text) < 300 and not s.asked and s.spent() == 0


def test_many_answers_in_one_call_cannot_slip_under_the_cap(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER), "second": httpx.Response(200, json=ANSWER)})
    r = s.ask(max_tokens=1000, n=10)  # $6.00
    assert r.status_code == 429 and r.json()["error"]["type"] == "budget_exceeded" and not s.asked


@pytest.mark.parametrize("stream", [False, True])
def test_a_model_id_no_header_can_carry_still_answers_and_is_counted(tmp_path, stream):
    # Reported percent-encoded in the answer's header; the provider gets the id as it is.
    prices, db = tmp_path / "prices.json", MetricsDB(tmp_path / "metrics.db")
    prices.write_text(json.dumps({"big": {"input": 0, "output": 600}}), encoding="utf-8")
    asked = []

    def provider(req):
        asked.append(json.loads(req.content)["model"])
        if stream:
            return httpx.Response(200, content=event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}],
                                                     usage={"prompt_tokens": 0, "completion_tokens": 100}),
                                  headers=[(b"content-type", "text/event-stream; x=Ж".encode())])
        return httpx.Response(200, json={**ANSWER, "usage": {"prompt_tokens": 0, "completion_tokens": 100}})

    config = cfg(models={"big": {"provider": "cloud", "id": "org/модель:7b"}}, routes={"one": {"models": ["big"]}},
                 default_route="one", logging={})
    client = TestClient(create_app(config, transport=httpx.MockTransport(provider), metrics=db, prices=Prices(prices),
                                   budget=BudgetGuard(db, BudgetCaps()), hardware_file=tmp_path / "h.json",
                                   accounts_file=tmp_path / "a.json"), base_url="http://127.0.0.1:8787")
    r = client.post("/v1/chat/completions", json=body("hi", stream=stream))
    assert r.status_code == 200 and asked == ["org/модель:7b"] and db.spend_today() == usd(0.06)
    assert unquote(r.headers["x-trioditis-upstream-model"]) == "org/модель:7b"
    assert r.headers["content-type"].startswith("text/event-stream" if stream else "application/json")


def test_a_hold_lasts_as_long_as_its_stream_runs(tmp_path):
    held = []

    class Long(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(2):  # 15 minutes and more between the first event and the third, an event now and then
                yield event(choices=[{"index": 0, "delta": {"content": "hi"}}])
                held.append(s.guard.pending())
                for r in s.guard._pending.values():
                    r.at -= BudgetGuard.RESERVATION_TTL_S * 0.6
            yield event(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        usage={"prompt_tokens": 0, "completion_tokens": 100})
            held.append(s.guard.pending())

    s = Setup(tmp_path, {"first": httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Long())})
    assert s.ask(stream=True).status_code == 200
    assert held == [usd(0.6)] * 3 and s.spent() == usd(0.06)
