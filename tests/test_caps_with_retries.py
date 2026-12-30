# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What counts against the spending caps when an answer is empty, breaks off, is retried on the next model or has
cached tokens: each test joins two of these, which were built and tested apart."""
from __future__ import annotations

import asyncio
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
JSON, PAGE = {"content-type": "application/json"}, {"content-type": "text/html; charset=utf-8"}
# A 200 without an answer that may have been paid for, because nothing proves that no model ran.
MAYBE_PAID = {
    "nothing": (b"", {}),
    "nothing, as html": (b"", PAGE),
    "an error": (b'{"error": {"message": "busy"}}', JSON),
    "an error, as html": (b'{"error": {"message": "busy"}}', PAGE),
    "null": (b"null", JSON),
    "a line of text": (b"upstream closed the connection", {"content-type": "text/plain"}),
    "an answer cut short": (b'{"choices": [{"message": {"content": "<!doctype html><html>', JSON),
    "an answer cut short, as html": (b'{"choices": [{"message": {"content": "<!doctype html><html>', PAGE),
    "a page a model wrote, sent bare": (b"<!doctype html><html><body>Your page</body></html>", {"content-type": "text/plain"}),
    "a page without a type": (b"<html>sign in</html>", {}),
    "a model's thoughts, as html": (b"<think>The user wants <html>", PAGE),
    "a line starting data: further down": (b"upstream said:\ndata: nothing", {"content-type": "text/plain"}),
}
# A page a web server sent: its type says so and the body starts as one.
WEB_PAGES = {
    "a sign-in page": (b"<!DOCTYPE html>\n<title>Sign in</title>", PAGE),
    "no doctype": (b"<html>sign in</html>", PAGE),
    "a mark, a comment and capitals": (b"\xef\xbb\xbf\n<!-- v2 --> <HTML lang=en><p>Welcome", {"content-type": "TEXT/HTML"}),
    "a script with a data: line": (b"<!doctype html><script>\n$.ajax({\n  data: {next: 1}})</script>", PAGE),
    "xhtml": (b'<?xml version="1.0"?><!DOCTYPE html PUBLIC "x"><html/>', {"content-type": "application/xhtml+xml"}),
}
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

    def __init__(self, folder, answers: dict, price=PRICE, daily=1.0, assume=0.0, first_on="cloud", **settings):
        self.asked, self.held = [], []
        (folder / "prices.json").write_text(json.dumps({"first": price, "second": price}), encoding="utf-8")
        self.db = MetricsDB(folder / "metrics.db")
        self.guard = BudgetGuard(self.db, BudgetCaps(daily_usd=daily, monthly_usd=100, assume_unpriced_usd=assume))
        self.log = folder / "decisions.jsonl"

        def provider(req):
            model = json.loads(req.content)["model"]
            self.asked.append(model)
            self.held.append(round(self.guard.pending(), 4))
            answer = answers[model]
            return answer(req) if callable(answer) else answer

        self.settings, self.first_on = settings, first_on
        self.serve(httpx.MockTransport(provider))

    def serve(self, transport) -> None:
        config = cfg(models={m: {"provider": on, "id": m, "context_tokens": 200_000}
                             for m, on in (("first", self.first_on), ("second", "cloud"))},
                     routes={"pair": {"models": ["first", "second"]}}, default_route="pair",
                     logging={"path": str(self.log)}, **self.settings)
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


@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_that_ends_for_a_reason_utf8_cannot_write_is_given_and_counted(tmp_path, stream):
    choice = {"index": 0, "finish_reason": "\ud83d", "delta" if stream else "message": {"role": "assistant", "content": "hi"}}
    sent = {"choices": [choice], "usage": {"prompt_tokens": 0, "completion_tokens": 100}}
    answer = (httpx.Response(200, content=event(**sent) + b"data: [DONE]\n\n", headers=SSE) if stream
              else httpx.Response(200, content=json.dumps(sent).encode(), headers=JSON))
    s = Setup(tmp_path, {"first": answer})
    assert s.ask(stream=stream).status_code == 200
    assert s.spent() == usd(0.06) and s.last_line()["finish_reason"] == "?"


# ------------------------------------------------------------------ no answer, then the next model

def cached_answer(stream=False) -> httpx.Response:
    if stream:
        return httpx.Response(200, content=event(choices=[], usage=CACHED) + b"data: [DONE]\n\n", headers=SSE)
    return httpx.Response(200, json=ANSWER | {"usage": CACHED})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", MAYBE_PAID)
def test_an_empty_answer_counts_its_estimate_and_the_next_model_is_still_asked(tmp_path, name, stream):
    content, headers = MAYBE_PAID[name]
    headers = headers | {"content-length": str(len(content))}  # without one a stream is passed on as it comes
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=headers), "second": cached_answer(stream)}, daily=2)
    assert s.ask(stream=stream).status_code == 200
    assert s.asked == ["first", "second"] and s.held == [0.6, 0.6]  # the first hold is gone, its cost is recorded
    assert s.spent() == usd(0.6 + CACHED_USD)
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "no_answer", "usage_missing": True}]
    second, first = s.db.recent()  # one row each: the first try's own, so its provider's cap sees it too
    assert (first["model"], first["provider"], first["status"], first["error"]) == ("first", "cloud", 502, "no_answer")
    assert first["cost"] == usd(0.6) and second["cost"] == usd(CACHED_USD)
    assert (first["fallbacks"], second["fallbacks"]) == (0, 1)  # the failed try is not reported twice


@pytest.mark.parametrize("name", WEB_PAGES)
def test_a_web_page_counts_nothing_and_gives_its_hold_back(tmp_path, name):
    """Two holds of $0.60 don't fit under $1: the second model is asked only because the first counts nothing."""
    content, headers = WEB_PAGES[name]
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=headers), "second": cached_answer()})
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.held == [0.6, 0.6]
    assert s.spent() == usd(CACHED_USD) and len(s.db.recent()) == 1
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "no_answer"}]


@pytest.mark.parametrize("name", ["a script with a data: line", "a sign-in page"])
def test_a_web_page_sent_whole_to_a_stream_request_counts_nothing(tmp_path, name):
    content, headers = WEB_PAGES[name]
    headers = headers | {"content-length": str(len(content))}
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=headers), "second": cached_answer(True)})
    assert s.ask(stream=True).status_code == 200
    assert s.asked == ["first", "second"] and s.spent() == usd(CACHED_USD)


@pytest.mark.parametrize("length", [{"content-length": "900"}, {}])
def test_an_answer_without_stream_that_breaks_off_counts_its_estimate(tmp_path, length):
    """The 200 had arrived, so the provider did the work, whether or not the request asked for a stream."""
    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=Dropped(b'{"choi'), headers=JSON | length),
                         "second": cached_answer()}, daily=2)
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.held == [0.6, 0.6]
    assert s.spent() == usd(0.6 + CACHED_USD)
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "ReadError", "usage_missing": True}]


def test_an_error_status_without_stream_that_breaks_off_still_goes_on_and_counts_nothing(tmp_path):
    s = Setup(tmp_path, {"first": broken(b'{"error"', status=401), "second": cached_answer()})
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.spent() == usd(CACHED_USD)


def part(delta: dict, finish=None, **more) -> bytes:
    return event(id="c1", model="m", choices=[{"index": 0, "delta": delta, "finish_reason": finish}], **more)


CALLS = [{"index": 0, "id": "t1", "type": "function", "function": {"name": "look", "arguments": '{"a"'}}]
STREAMED = (b": keep-alive\n\n" + part({"role": "assistant", "content": "hel"}) + part({"content": "lo"})
            + part({"tool_calls": CALLS}) + part({"tool_calls": [{"index": 0, "function": {"arguments": ": 1}"}}]})
            + part({}, "tool_calls") + event(choices=[], usage=CACHED) + b"data: [DONE]\n\n")


@pytest.mark.parametrize("headers", [SSE, {"content-type": "text/plain"}, {}])
def test_a_stream_sent_to_a_request_without_stream_is_put_together_and_counted(tmp_path, headers):
    s = Setup(tmp_path, {"first": httpx.Response(200, content=STREAMED, headers=headers)})
    answer = s.ask().json()
    assert answer["object"] == "chat.completion" and (answer["id"], answer["model"]) == ("c1", "m")
    choice = answer["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] == "hello"
    assert choice["message"]["tool_calls"] == [{"id": "t1", "type": "function",
                                                "function": {"name": "look", "arguments": '{"a": 1}'}}]
    assert answer["usage"]["completion_tokens"] == CACHED["completion_tokens"]
    assert s.asked == ["first"] and s.spent() == usd(CACHED_USD)


def _call(id=None, name=None, arguments=None, **more) -> dict:
    function = {k: v for k, v in (("name", name), ("arguments", arguments)) if v is not None}
    return ({"id": id, "type": "function"} if id else {}) | {"function": function} | more


ZERO, ONE = _call("t0", "look", '{"a": 0}'), _call("t1", "read", '{"a": 1}')


@pytest.mark.parametrize("deltas", [
    [[ZERO], [ONE]],
    [[ZERO, ONE]],
    [[_call("t0", "look", "")], [_call(arguments='{"a"')], [_call(arguments=": 0}")],
     [_call("t1", "read", "")], [_call(arguments='{"a"')], [_call(arguments=": 1}")]],
    [[_call("t0", "look", '{"a"')], [_call("t0", arguments=": 0}")], [ONE]],
    [[_call("t0", "look", '{"a"', index=None)], [_call(arguments=": 0}", index=None)], [ONE | {"index": None}]],
    [[ZERO | {"index": ""}], [ONE | {"index": ""}]],
    [[ZERO | {"index": 0}], [_call("t1", "read", '{"a"', index=1)], [_call(arguments=": 1}")]],
    [[_call("t0", "look", '{"a"', index=0), _call("t1", "read", '{"a"', index=1)],
     [_call(arguments=": 1}", index=1)], [_call(arguments=": 0}", index=0)]],
    [[_call(arguments='{"a"')], [_call("t0", "look", ": 0}")], [ONE]],
    [[_call(name="look")], [_call("t0", arguments='{"a": 0}')], [ONE]],
], ids=["two parts", "one part", "in pieces", "id repeated", "index null", "index empty", "index left out later", "with index",
        "id after the arguments began", "id after the name"])
def test_streamed_tool_calls_stay_apart_without_an_index(tmp_path, deltas):
    """A part with a new id is a new call, unless the call before it still waits for its id; one with neither id nor
    index belongs to the call before it."""
    content = b"".join(part({"tool_calls": d}) for d in deltas) + part({}, "tool_calls") + b"data: [DONE]\n\n"
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=SSE)})
    assert s.ask().json()["choices"][0]["message"]["tool_calls"] == [ZERO, ONE]


@pytest.mark.parametrize("content", [event(error={"message": "busy"}) + b"data: [DONE]\n\n",
                                     part({"content": "half an ans"}), b"data: [DONE]\n\n",
                                     part({"content": "half"}) + event(error={"message": "busy"}) + b"data: [DONE]\n\n",
                                     part({"content": "half"}) + event(error={"message": "busy"}),
                                     part({"content": "half"}, "error") + b"data: [DONE]\n\n"])
def test_a_stream_without_a_whole_answer_to_a_request_without_stream_goes_on(tmp_path, content):
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=SSE), "second": cached_answer()}, daily=2)
    assert s.ask().json()["choices"][0]["message"]["content"] == "hi"
    assert s.asked == ["first", "second"] and s.spent() == usd(0.6 + CACHED_USD)


@pytest.mark.parametrize("content", [part({"content": "half an ans"}) + event(choices=[], usage=CACHED),
                                     event(error={"message": "busy"}, usage=CACHED) + b"data: [DONE]\n\n",
                                     event(choices=[], usage=CACHED) + b"data: [DONE]\n\n"])
def test_a_lost_stream_that_reports_its_tokens_counts_them(tmp_path, content):
    """Sent to a request without `stream` it is no answer, but the provider said what it used."""
    s = Setup(tmp_path, {"first": httpx.Response(200, content=content, headers=SSE), "second": cached_answer()}, daily=2)
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.spent() == usd(2 * CACHED_USD)
    assert "usage_missing" not in s.last_line()["failed_attempts"][0]


def test_a_stream_with_a_number_too_large_for_an_index_is_still_read(tmp_path):
    odd = b'data: {"choices": [{"index": 1e999, "delta": {}}]}\n\n'
    s = Setup(tmp_path, {"first": httpx.Response(200, content=odd + STREAMED, headers=SSE)})
    assert s.ask().json()["choices"][0]["message"]["content"] == "hello"


def test_an_empty_error_field_in_every_event_is_no_error(tmp_path):
    sent = (part({"content": "hi"}, error=None) + part({}, "stop", error={}) + b"data: [DONE]\n\n")
    s = Setup(tmp_path, {"first": httpx.Response(200, content=sent, headers=SSE)})
    assert s.ask().json()["choices"][0]["message"]["content"] == "hi"


@pytest.mark.parametrize("status", [504, 520, 521, 522, 523, 524])
def test_a_provider_that_could_not_be_reached_counts_nothing_and_the_next_one_its_estimate(tmp_path, status):
    """An error status says that the provider failed; only a 200 says that it did the work."""
    s = Setup(tmp_path, {"first": httpx.Response(status), "second": httpx.Response(200, json=ANSWER)})
    assert s.ask().status_code == 200
    assert s.held == [0.6, 0.6] and s.spent() == usd(0.6)


def test_an_empty_answer_can_use_up_the_cap_before_the_next_model(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200), "second": httpx.Response(200, json=ANSWER)})
    r = s.ask()  # $0.60 counted for the first: the second one's $0.60 no longer fits under $1
    assert r.status_code == 429 and "would be crossed" in r.json()["error"]["message"]
    assert s.asked == ["first"] and s.spent() == usd(0.6)


def test_two_empty_answers_count_once_each(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200), "second": httpx.Response(200)}, daily=2)
    assert s.ask().status_code == 502
    assert s.asked == ["first", "second"] and s.spent() == usd(1.2)


def test_an_empty_answer_that_reports_no_tokens_used_counts_nothing(tmp_path):
    none = {"error": {"message": "no capacity"}, "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
    s = Setup(tmp_path, {"first": httpx.Response(200, json=none), "second": cached_answer()})
    assert s.ask().status_code == 200 and s.spent() == usd(CACHED_USD)
    (tmp_path / "prices.json").write_text("{}", encoding="utf-8")
    assert s.ask().status_code == 200 and s.db.unpriced_today() == 1  # the second one's answer; the first reported nothing


def test_an_empty_answer_from_a_local_model_costs_nothing(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200), "second": cached_answer()}, first_on="local")
    assert s.ask().status_code == 200
    assert s.asked == ["first", "second"] and s.spent() == usd(CACHED_USD)
    assert s.db.unpriced_today() == 0 and len(s.db.recent()) == 1
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "no_answer"}]


def test_an_empty_answer_without_a_price_counts_as_such_a_call(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200), "second": httpx.Response(200)}, assume=0.05)
    (tmp_path / "prices.json").write_text("{}", encoding="utf-8")
    assert s.ask().status_code == 502
    assert s.spent() == 0 and s.db.unpriced_today() == 2  # $0.05 each for the caps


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


class Ended(Dropped):
    """A live stream whose body ends cleanly after these bytes, without a finish_reason or [DONE]."""

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


WORDS = event(choices=[{"index": 0, "delta": {"content": "word " * 400}}])  # 1,000 tokens at two letters each, $0.60


def broken(*chunks, kind=Dropped, status=200):
    return lambda req: httpx.Response(status, stream=kind(*chunks), headers=SSE)


@pytest.mark.parametrize("kind", [Dropped, Ended])
@pytest.mark.parametrize("note", [False, True])
def test_a_broken_stream_without_usage_counts_what_was_streamed(tmp_path, monkeypatch, kind, note):
    monkeypatch.setitem(globals(), "cfg", lambda real=cfg, **kw: real(**kw | {"logging": kw["logging"] | {"show_work_in_reply": note}}))
    s = Setup(tmp_path, {"first": broken(WORDS, b'data: {"usa', kind=kind)})
    assert "stream_broken" in s.ask(stream=True).text
    assert s.asked == ["first"] and s.spent() == usd(0.6) and len(s.db.recent()) == 1
    line = s.last_line()
    assert (line["status"], line["error"], line["usage_missing"]) == (502, "stream_broken", True)
    assert "cancelled" not in line  # the provider ended it, not the client


def test_a_broken_stream_never_counts_more_than_its_estimate(tmp_path):
    s = Setup(tmp_path, {"first": broken(WORDS, WORDS, WORDS)})  # 1,500 tokens, with max_tokens at 1,000
    assert s.ask(stream=True).status_code == 200 and s.spent() == usd(0.6)


def test_a_broken_stream_with_half_a_usage_block_counts_what_was_streamed(tmp_path):
    s = Setup(tmp_path, {"first": broken(WORDS, event(choices=[], usage={"total_tokens": 700}))})
    s.ask(stream=True)
    assert s.spent() == pytest.approx(0.6, abs=0.001)


@pytest.mark.parametrize("kind", [Dropped, Ended])
def test_a_stream_that_breaks_before_its_first_word_counts_the_prompt(tmp_path, kind):
    s = Setup(tmp_path, {"first": broken(kind=kind)})
    s.ask("word " * 40_000, stream=True)  # 100,000 tokens, $0.10, and one token of an answer
    assert s.spent() == pytest.approx(0.1006, abs=0.001)


def test_a_broken_stream_from_a_local_model_costs_nothing(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "cfg", lambda real=cfg, **kw: real(**kw | {
        "models": {m: v | {"provider": "local"} for m, v in kw["models"].items()}}))
    s = Setup(tmp_path, {"first": broken(WORDS)})
    s.ask(stream=True)
    assert s.spent() == 0 and s.db.unpriced_today() == 0 and "usage_missing" not in s.last_line()


def test_a_broken_stream_without_a_price_counts_as_such_a_call(tmp_path):
    s = Setup(tmp_path, {"first": broken(WORDS)})
    (tmp_path / "prices.json").write_text("{}", encoding="utf-8")
    s.ask(stream=True)
    assert s.spent() == 0 and s.db.unpriced_today() == 1  # the caps add assume_unpriced_usd for it


def test_an_error_status_whose_body_breaks_off_counts_nothing(tmp_path):
    s = Setup(tmp_path, {"first": broken(WORDS, status=501)})
    s.ask(stream=True)
    assert s.asked == ["first"] and s.spent() == 0 and s.db.unpriced_today() == 0


def test_a_stream_sent_whole_that_breaks_before_its_end_goes_to_the_next_model(tmp_path):
    """With a Content-Length the answer is read before anything is sent, so another model can still take over. The
    provider had written all of it, so the first one counts its whole estimate."""
    s = Setup(tmp_path, {
        "first": lambda req: httpx.Response(200, stream=Dropped(event(choices=[])), headers=SSE | {"content-length": "900"}),
        "second": httpx.Response(200, content=event(choices=[], usage=CACHED) + b"data: [DONE]\n\n", headers=SSE)}, daily=2)
    r = s.ask(stream=True)
    assert "stream_broken" not in r.text and s.asked == ["first", "second"] and s.held == [0.6, 0.6]
    assert s.spent() == usd(0.6 + CACHED_USD)
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "ReadError", "usage_missing": True}]


@pytest.mark.parametrize("stream", [False, True])
def test_a_try_that_broke_off_has_a_row_with_an_error_the_docs_list(tmp_path, stream):
    """calls.error is a stable column with a closed list; the exact name is in the decision log."""
    s = Setup(tmp_path, {"first": lambda r: httpx.Response(200, stream=Dropped(b'{"choices": ['), headers={"content-length": "900"}),
                         "second": cached_answer(stream)}, daily=2)
    assert s.ask(stream=stream).status_code == 200
    second, first = s.db.recent()
    assert (first["model"], first["status"], first["error"]) == ("first", 502, "upstream_error")
    assert (second["model"], second["status"], second["error"]) == ("second", 200, None)
    assert s.last_line()["failed_attempts"] == [{"model": "first", "error": "ReadError", "usage_missing": True}]


def test_an_answer_that_takes_longer_than_the_whole_wait_to_arrive_counts_its_estimate(tmp_path):
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield event(choices=[])
            await asyncio.sleep(30)

    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=Slow(), headers=SSE | {"content-length": "900"})},
              limits={"total_timeout_s": 0.3, "upstream_timeout_s": 0.3})
    assert s.ask(stream=True).status_code == 502
    assert s.asked == ["first"] and s.spent() == usd(0.6)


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


@pytest.mark.parametrize("prompt_tokens", [-10_000_000, 10**30, True])
@pytest.mark.parametrize("whole", [False, True])
def test_a_token_count_no_model_could_report_is_not_believed(tmp_path, prompt_tokens, whole):
    """A negative count made room under the cap, and a huge one crashed the request on the way into the database."""
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": 100}
    body = json.dumps({"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": usage}).encode()
    content = event(choices=[], usage=usage) + b"data: [DONE]\n\n"
    answer = (httpx.Response(200, content=body, headers={"content-type": "application/json"}) if whole else
              httpx.Response(200, content=content, headers=SSE | {"content-length": str(len(content))}))
    setup = Setup(tmp_path, {"first": lambda req: answer, "second": lambda req: httpx.Response(500)}, daily=5)
    assert setup.ask().status_code in (200, 502)
    assert 0 <= setup.db.spend_today() < 5
