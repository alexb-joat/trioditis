# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What counts against the spending caps when an answer is empty, breaks off, is retried on the next model or has
cached tokens: each test joins two of these, which were built and tested apart."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_trioditis import body, cfg
from trioditis.app import create_app
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices

# With max_tokens=1000 a call to either model is held at $0.60, plus $1 per million prompt tokens.
PRICE = {"input": 1.0, "output": 600.0, "cache_read": 0.1}
CACHED = {"prompt_tokens": 100_000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 90_000}}
CACHED_USD = 0.01 + 0.009 + 0.06  # 10,000 tokens at $1, 90,000 at $0.10 and 100 at $600 per million
ANSWER = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]}
EMPTY = [("nothing", b""), ("a web page", b"<html>sign in</html>"), ("an error", b'{"error": {"message": "busy"}}')]
SSE = {"content-type": "text/event-stream"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def usd(amount: float):
    return pytest.approx(amount, abs=1e-5)  # the few tokens of "hi" cost a millionth


def event(**fields) -> bytes:
    return b"data: " + json.dumps(fields).encode() + b"\n\n"


class Dropped(httpx.AsyncByteStream):
    """A live stream (no Content-Length) whose connection is lost after these bytes."""

    def __init__(self, *chunks: bytes):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        raise httpx.ReadError("connection lost")


class Setup:
    """The cloud models "first" and "second" on one route, in this order, under a cap of $1 a day."""

    def __init__(self, folder, answers: dict, price=PRICE, daily=1.0):
        self.asked, self.held = [], []
        (folder / "prices.json").write_text(json.dumps({"first": price, "second": price}), encoding="utf-8")
        self.db = MetricsDB(folder / "metrics.db")
        self.guard = BudgetGuard(self.db, BudgetCaps(daily_usd=daily, monthly_usd=100))
        self.log = folder / "decisions.jsonl"

        def provider(req):
            model = json.loads(req.content)["model"]
            self.asked.append(model)
            self.held.append(round(self.guard.pending(), 4))
            answer = answers[model]
            return answer(req) if callable(answer) else answer

        self.serve(httpx.MockTransport(provider))

    def serve(self, transport) -> None:
        config = cfg(models={m: {"provider": "cloud", "id": m, "context_tokens": 200_000} for m in ("first", "second")},
                     routes={"pair": {"models": ["first", "second"]}}, default_route="pair",
                     logging={"path": str(self.log)})
        folder = self.log.parent
        self.client = TestClient(create_app(
            config, transport=transport, metrics=self.db, budget=self.guard,
            prices=Prices(folder / "prices.json"), hardware_file=folder / "hardware.json",
            accounts_file=folder / "accounts.json"), base_url="http://127.0.0.1:8787")

    def ask(self, text="hi", **fields):
        return self.client.post("/v1/chat/completions", json={**body(text, max_tokens=1000), **fields})

    def spent(self) -> float:
        assert self.guard.pending() == 0  # nothing stays held once the request is over
        return self.db.spend_today()

    def last_line(self) -> dict:
        return json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])


# ------------------------------------------------------------------ no answer, then the next model

@pytest.mark.parametrize("name, content", EMPTY, ids=[n for n, _ in EMPTY])
def test_an_empty_answer_gives_its_hold_back_before_the_next_model_is_checked(tmp_path, name, content):
    """Two holds of $0.60 don't fit under $1: the second model is asked only because the first hold is gone. The
    first try itself counts nothing, though a provider could have charged for it."""
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content), "second": httpx.Response(200, json=ANSWER | {"usage": CACHED})})
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.held == [0.6, 0.6]
    assert s.spent() == usd(CACHED_USD)  # the second one's cached tokens at their own price


@pytest.mark.parametrize("status", [504, 524])
def test_a_provider_that_was_too_slow_counts_nothing_and_the_next_one_its_estimate(tmp_path, status):
    s = Setup(tmp_path, {"first": httpx.Response(status), "second": httpx.Response(200, json=ANSWER)})
    assert s.ask().status_code == 200
    assert s.held == [0.6, 0.6] and s.spent() == usd(0.6)


def test_the_cap_is_read_again_for_the_model_after_an_empty_answer(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200), "second": httpx.Response(200, json=ANSWER)})
    s.db.record({"route": "pair", "model": "second", "provider": "cloud", "local": False, "status": 200, "cost": 0.3})
    assert s.ask().status_code == 200  # $0.30 spent and $0.60 for this call fit
    r = s.ask()                        # $0.90 spent: neither model fits any more
    assert r.status_code == 429 and "would be crossed" in r.json()["error"]["message"]
    assert s.asked == ["first", "second"] and s.spent() == usd(0.9)


def test_an_error_that_reports_cached_tokens_was_paid_for_and_counts_at_their_price(tmp_path):
    paid = {"error": {"message": "cut off"}, "usage": CACHED}
    s = Setup(tmp_path, {"first": httpx.Response(200, json=paid), "second": httpx.Response(200, json=ANSWER)})
    assert s.ask().json()["error"]["message"] == "cut off"
    assert s.asked == ["first"] and s.spent() == usd(CACHED_USD)


# ------------------------------------------------------------------ usage that is there but can't be priced

@pytest.mark.parametrize("usage", [{"total_tokens": 700}, {"prompt_tokens": 100_000},
                                   {"prompt_tokens_details": {"cached_tokens": 90_000}}],
                         ids=["only a total", "no completion", "only the cached part"])
@pytest.mark.parametrize("stream", [False, True])
def test_half_a_usage_block_is_charged_as_none(tmp_path, usage, stream):
    """The docs say a priced answer never counts $0. A block without both counts has no price, like no block."""
    sse = event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]) + event(choices=[], usage=usage)
    s = Setup(tmp_path, {"first": httpx.Response(200, content=sse, headers=SSE) if stream
                         else httpx.Response(200, json=ANSWER | {"usage": usage})})
    assert s.ask(stream=stream).status_code == 200
    assert s.spent() == usd(0.6) and s.db.unpriced_today() == 0
    assert s.last_line()["usage_missing"] is True


# ------------------------------------------------------------------ a stream that breaks off

def test_a_broken_stream_that_reported_its_usage_counts_cached_tokens_at_their_price(tmp_path):
    """The last block has no line end when the connection is lost: it still counts, and the client still gets it."""
    last = event(choices=[{"index": 0, "delta": {"content": "hi"}}], usage=CACHED).rstrip()
    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=Dropped(last), headers=SSE)})
    r = s.ask(stream=True)
    assert "stream_broken" in r.text and last.decode() in r.text
    assert s.asked == ["first"] and s.spent() == usd(CACHED_USD)


def test_a_broken_stream_without_usage_counts_nothing_as_the_docs_say(tmp_path):
    part = event(choices=[{"index": 0, "delta": {"content": "word " * 400}}])
    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=Dropped(part, b'data: {"usa'), headers=SSE)})
    assert "stream_broken" in s.ask(stream=True).text
    assert s.spent() == 0 and s.db.unpriced_today() == 0


def test_a_stream_sent_whole_that_breaks_before_its_end_goes_to_the_next_model(tmp_path):
    """With a Content-Length the answer is read before anything is sent, so another model can still take over."""
    s = Setup(tmp_path, {
        "first": lambda req: httpx.Response(200, stream=Dropped(event(choices=[])), headers=SSE | {"content-length": "900"}),
        "second": httpx.Response(200, content=event(choices=[], usage=CACHED) + b"data: [DONE]\n\n", headers=SSE)})
    r = s.ask(stream=True)
    assert "stream_broken" not in r.text and s.asked == ["first", "second"] and s.held == [0.6, 0.6]
    assert s.spent() == usd(CACHED_USD)


def test_a_stream_asked_again_without_stream_options_is_held_and_charged_once(tmp_path):
    def provider(req):
        if "stream_options" in json.loads(req.content):
            return httpx.Response(422, json={"detail": "stream_options: extra fields not permitted"})
        return httpx.Response(200, content=event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]),
                              headers=SSE)

    s = Setup(tmp_path, {"first": provider})
    assert s.ask(stream=True).status_code == 200
    assert s.asked == ["first", "first"] and s.held == [0.6, 0.6] and s.spent() == usd(0.6)


# ------------------------------------------------------------------ the text inside tool calls

def test_tool_call_arguments_can_push_a_call_into_the_dearer_tier_and_over_the_cap(tmp_path):
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"text": "word " * 20_000})}}
    messages = [{"role": "user", "content": "go on"}, {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    tier = {"input": 1.0, "output": 1.0, "long_context": {"threshold": 20_000, "input": 50.0, "output": 1.0}}
    s = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER), "second": httpx.Response(200, json=ANSWER)}, price=tier)
    r = s.ask(messages=messages)  # about 25,000 tokens: $0.03 below the threshold, $1.25 above it
    assert r.status_code == 429 and "would be crossed" in r.json()["error"]["message"] and not s.asked
