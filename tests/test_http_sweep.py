# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Odd provider answers that ended a call in a 500 with no record of it, and requests that ask for more output than
their hold against the caps covered."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from tests.test_caps_with_retries import ANSWER, Dropped, Setup, event, usd
from tests.test_trioditis import body, cfg
from trioditis.aftersend import StreamThenRun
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
    ({"max_tokens": 100, "best_of": 5}, 0.3), ({"max_tokens": 100, "n": 2, "best_of": 5}, 0.3),
    ({"max_tokens": 100, "extra_body": {"n": 5}}, 0.3), ({"max_tokens": 100, "extra_body": "odd"}, 0.06),
    ({"max_tokens": None, "max_output_tokens": 500}, 0.3),
    ({"max_tokens": None, "thinking": {"type": "enabled", "budget_tokens": 200}}, 0.7344),  # and 1,024 for the answer
    ({"max_tokens": None, "reasoning": {"max_tokens": 200}}, 0.7344), ({"max_tokens": None, "reasoning": "high"}, 0.6144),
    ({"max_tokens": None, "thinking": {"type": "disabled", "budget_tokens": 32000}}, 0.6144),  # switched off
    ({"max_tokens": None, "reasoning": {"enabled": False, "max_tokens": 32000}}, 0.6144),
    ({"max_tokens": None, "thinking": {"enabled": False, "budget_tokens": 200}}, 0.7344),  # not how it is switched off
    ({"max_tokens": 500, "reasoning": {"max_tokens": 200}}, 0.3),  # the limit covers the thinking
])
def test_the_hold_covers_all_the_output_a_request_asks_for(tmp_path, asked, held):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    s.ask(**asked)
    assert s.held == [usd(held)]


@pytest.mark.parametrize("asked, name", [
    ({"max_output_tokens": 10**400}, "max_output_tokens"), ({"max_output_tokens": 1e308, "n": 1000}, "max_output_tokens"),
    ({"reasoning": {"max_tokens": 10**400}}, "reasoning.max_tokens"),
    ({"thinking": {"type": "enabled", "budget_tokens": 10**400}}, "thinking.budget_tokens")])
def test_an_absurdly_large_limit_is_refused_and_is_no_server_error(tmp_path, asked, name):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    r = s.client.post("/v1/chat/completions", content=json.dumps({**body("hi"), **asked}),
                      headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["message"].startswith(f"{name} is too large"), r.text
    assert len(r.text) < 300 and not s.asked and s.spent() == 0


@pytest.mark.parametrize("odd", ["500", 0, -1, None, [1]])
def test_a_limit_under_another_name_that_is_no_count_is_left_to_the_provider(tmp_path, odd):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    assert s.ask(max_output_tokens=odd, thinking={"budget_tokens": odd}, reasoning={"max_tokens": odd}).status_code == 200


@pytest.mark.parametrize("n", ["10", "", 0, -5, 2.5, True, [10], 1001, 1e300, 10**400])
@pytest.mark.parametrize("stream", [False, True])
def test_an_n_that_is_no_count_is_refused_before_a_provider_sees_it(tmp_path, n, stream):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    r = s.ask(n=n, stream=stream)
    assert r.status_code == 400 and "n must be a whole number from 1 to 1000" in r.json()["error"]["message"]
    assert len(r.text) < 300 and not s.asked and s.spent() == 0


@pytest.mark.parametrize("asked, name", [({"best_of": "10"}, "best_of"), ({"extra_body": {"n": "10"}}, "extra_body.n")])
def test_a_count_under_another_name_is_checked_as_n_is(tmp_path, asked, name):
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    r = s.ask(**asked)
    assert r.status_code == 400 and r.json()["error"]["message"].startswith(f"{name} must be a whole") and not s.asked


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


@pytest.fixture
def clock(monkeypatch):
    """The guard's clock, moved by hand: `clock(960)` lets 16 minutes pass."""
    now = [1000.0]
    monkeypatch.setattr("trioditis_metrics.guard.time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    return lambda seconds: now.__setitem__(0, now[0] + seconds)


class Slow(httpx.AsyncByteStream):
    """An answer during which 16 minutes pass before each piece and before its end; `held` gets the hold each time."""

    def __init__(self, clock, held, guard, *pieces, lost=False):
        self.clock, self.held, self.guard, self.pieces, self.lost = clock, held, guard, pieces, lost

    async def __aiter__(self):
        for piece in (*self.pieces, None):
            self.clock(960)
            self.held.append(self.guard().pending())
            if piece is not None:
                yield piece
        if self.lost:
            raise httpx.ReadError("connection lost")


STOP = event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}],
             usage={"prompt_tokens": 0, "completion_tokens": 100})


@pytest.mark.parametrize("stream, lost", [(True, False), (True, True), (False, False)])
def test_a_hold_lasts_as_long_as_its_answer_is_coming(tmp_path, clock, stream, lost):
    held = []
    pieces = [STOP, b"data: [DONE]\n\n"] if stream else [json.dumps(ANSWER).encode()]
    answer = httpx.Response(200, headers={"content-type": "text/event-stream" if stream else "application/json"},
                            stream=Slow(clock, held, lambda: s.guard, *pieces, lost=lost))
    s = Setup(tmp_path, {"first": answer})
    assert s.ask(stream=stream).status_code == 200
    assert held == [usd(0.6)] * (len(pieces) + 1) and s.guard.pending() == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("leaves", [False, True])
def test_a_hold_lasts_while_the_client_does_not_read_and_ends_with_the_call(tmp_path, clock, stream, leaves):
    sse = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=STOP)
    s = Setup(tmp_path, {"first": sse if stream else httpx.Response(200, json=ANSWER)})
    sent = json.dumps(body("hi", max_tokens=1000, stream=stream)).encode()
    held, asked = [], [{"type": "http.request", "body": sent, "more_body": False}]

    async def receive():
        return asked.pop() if asked else await asyncio.Event().wait()

    async def send(message):
        if message.get("body"):
            clock(960)  # the send buffer is full: 16 minutes until the client reads on, or is gone
            held.append(s.guard.pending())
            if leaves:
                raise OSError("client gone")

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions", "query_string": b"",
             "root_path": "", "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8787),
             "headers": [(b"host", b"127.0.0.1:8787"), (b"content-type", b"application/json")]}
    with contextlib.suppress(OSError, ClientDisconnect):
        asyncio.run(s.client.app(scope, receive, send))
    assert held == [usd(0.6)] * len(held) and held and s.guard.pending() == 0


def test_a_provider_connection_that_fails_to_close_still_frees_the_hold(clock, tmp_path):
    """The client left, and closing the provider's stream raised: without its record the hold would stay until a restart."""
    guard = BudgetGuard(MetricsDB(tmp_path / "metrics.db"), BudgetCaps(daily_usd=1, monthly_usd=9))
    held, _ = guard.reserve("cloud", 0.6)

    async def pieces():
        try:
            yield b"x"
        finally:
            raise RuntimeError("closing failed")

    async def after():
        guard.release(held)

    async def send(message):
        if message.get("body"):
            raise OSError("client gone")

    answer = StreamThenRun(pieces())
    answer.before, answer.after = lambda: guard.begin(held), after
    guard.hand_over(held)
    with pytest.raises(BaseException):  # noqa: B017 -- which of the two errors comes out doesn't matter here
        asyncio.run(answer({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send))
    assert guard.pending() == 0


def test_a_stream_whose_connection_fails_to_close_is_still_counted(tmp_path, monkeypatch):
    async def fails(resp):
        raise RuntimeError("closing failed")

    s = Setup(tmp_path, {"first": lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=STOP)})
    monkeypatch.setattr("trioditis.app.close_response", fails)
    with contextlib.suppress(RuntimeError):
        s.ask(stream=True)
    assert s.guard.pending() == 0 and s.spent() == usd(0.06)


def test_an_answer_handed_over_but_never_begun_frees_its_hold_after_15_minutes(clock, tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    guard = BudgetGuard(db, BudgetCaps(daily_usd=1.0, monthly_usd=100))
    held, _ = guard.reserve("cloud", 0.6)
    clock(5000)
    assert guard.pending() == 0.6  # its call is open
    guard.hand_over(held)
    clock(800)
    assert guard.pending() == 0.6
    clock(200)
    assert guard.pending() == 0
    guard.begin(held)  # begun after all
    clock(5000)
    assert guard.pending() == 0.6
    guard.release(held)
    assert guard.pending() == 0
