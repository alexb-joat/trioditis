# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A /v1/messages stream paid with an API key that ends without its final usage counts the input reported at its start
plus the streamed output, two letters to a token. Every key, id and number here is invented."""
from __future__ import annotations

import asyncio
import gzip
import json

import httpx
import pytest

from tests.test_gate import BODY, CLAUDE_HEADERS, KEYED, client_for, home, make_app  # noqa: F401 -- home is a fixture

START = {"input_tokens": 1000, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 4000, "output_tokens": 1}


def ev(kind: str, **fields) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


def start(**usage) -> bytes:
    return ev("message_start", message={"id": "msg_01invented", "type": "message", "role": "assistant", "content": [],
                                        "model": "claude-haiku-4-5-20251001", "usage": {**START, **usage}})


def deltas(kind: str, field: str, chars: int = 40_000) -> list[bytes]:
    return [ev("content_block_delta", index=0, delta={"type": kind, field: "word " * 8}) for _ in range(chars // 40)]


TEXT = deltas("text_delta", "text")
END = [ev("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 77}), ev("message_stop")]


class Stream(httpx.AsyncByteStream):
    def __init__(self, events, then):
        self.events, self.then = events, then

    async def __aiter__(self):
        for e in self.events:
            yield e
        if self.then == "drop":
            raise httpx.ReadError("connection lost")
        if self.then == "hang":
            await asyncio.Event().wait()


def run(home, events, then="end", headers=KEYED):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-haiku-4-5": {"input": 1, "output": 600}}))
    app, metrics = make_app(home, lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Stream(events, then)))
    if then != "hang":
        client_for(app).post("/v1/messages", content=BODY, headers=headers)
    else:
        asyncio.run(leave_after(app, sum(map(len, events)), headers))
    return metrics.conn


async def leave_after(app, size: int, headers: dict) -> None:
    """One request, driven as uvicorn does it, whose client leaves once it has `size` bytes of the answer."""
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/v1/messages", "raw_path": b"/v1/messages", "query_string": b"", "root_path": "",
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8787),
             "headers": [(b"host", b"127.0.0.1:8787"), *((k.encode(), v.encode()) for k, v in headers.items())]}
    got, asked, enough = 0, [], asyncio.Event()

    async def receive():
        if not asked:
            asked.append(1)
            return {"type": "http.request", "body": BODY, "more_body": False}
        await enough.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal got
        got += len(message.get("body", b""))
        if got >= size:
            enough.set()

    await asyncio.wait_for(app(scope, receive, send), 20)


def call(conn) -> dict:
    [row] = [dict(r) for r in conn.execute("SELECT * FROM calls")]
    return row


HOW = pytest.mark.parametrize("then", ["hang", "drop", "end"], ids=["client left", "connection lost", "ended early"])


@HOW
@pytest.mark.parametrize("kind,field", [("text_delta", "text"), ("thinking_delta", "thinking"),
                                        ("input_json_delta", "partial_json")])
def test_an_unfinished_stream_counts_what_was_streamed(home, then, kind, field):  # noqa: F811
    row = call(run(home, [start(), *deltas(kind, field)], then))
    assert row["tokens_in"] == 5300 and row["cached_tokens"] == 4000
    assert row["tokens_out"] == pytest.approx(20_000, rel=0.03)
    assert row["cost"] == pytest.approx((5300 + 600 * row["tokens_out"]) / 1e6) and not row["unpriced"]
    # As on the OpenAI endpoint: a stream the provider broke off is a failed call, one the client left is not.
    assert (row["status"], row["error"]) == ((200, None) if then == "hang" else (502, "stream_broken"))


def test_an_error_event_in_the_stream_breaks_it_off(home):  # noqa: F811
    row = call(run(home, [start(), *TEXT, ev("error", error={"type": "overloaded_error", "message": "Overloaded"})]))
    assert row["tokens_out"] == pytest.approx(20_000, rel=0.03) and row["error"] == "stream_broken"


@HOW
def test_an_unfinished_stream_never_counts_less_than_was_reported(home, then):  # noqa: F811
    assert call(run(home, [start(output_tokens=50), *TEXT[:1]], then))["tokens_out"] == 50


@HOW
@pytest.mark.parametrize("after", [
    [ev("content_block_start", index=1, content_block={"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
        {"type": "web_search_result", "url": "https://example.com", "encrypted_content": "A" * 24_000}]})],
    [ev("ping")] * 600], ids=["a web search result", "pings"])
def test_an_unfinished_stream_counts_its_text_whatever_came_last(home, then, after):  # noqa: F811
    assert call(run(home, [start(), *TEXT, *after], then))["tokens_out"] == pytest.approx(20_000, rel=0.03)


def test_an_unfinished_stream_without_a_price_is_still_unpriced(home):  # noqa: F811
    (home / "none").mkdir()
    app, metrics = make_app(home / "none", lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Stream([start(), *TEXT], "drop")))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    assert call(metrics.conn)["unpriced"] == 1


@pytest.mark.parametrize("then", ["end", "drop", "hang"])
def test_a_stream_with_its_final_usage_counts_as_reported(home, then):  # noqa: F811
    row = call(run(home, [start(), *TEXT, *END], then))
    assert (row["tokens_in"], row["tokens_out"], row["status"], row["error"]) == (5300, 77, 200, None)


@HOW
def test_a_subscription_stream_counts_as_reported(home, then):  # noqa: F811
    conn = run(home, [start(), *TEXT], then, CLAUDE_HEADERS)
    [row] = [dict(r) for r in conn.execute("SELECT * FROM plan_usage")]
    assert (row["tokens_in"], row["tokens_out"]) == (1000, 1)
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0


def test_a_whole_answer_counts_as_reported(home):  # noqa: F811
    message = {"id": "msg_01invented", "type": "message", "role": "assistant", "model": "claude-haiku-4-5-20251001",
               "content": [{"type": "text", "text": "word " * 8000}], "usage": {**START, "output_tokens": 77}}
    app, metrics = make_app(home, lambda req: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Stream([json.dumps(message).encode()], "end")))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    row = call(metrics.conn)
    assert (row["tokens_in"], row["tokens_out"], row["status"], row["error"]) == (5300, 77, 200, None)


def test_an_answer_without_stream_that_breaks_off_counts_its_estimate(home):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-haiku-4-5": {"input": 1, "output": 600}}))
    app, metrics = make_app(home, lambda req: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Stream([b'{"id": "msg_01inv'], "drop")))
    sent = {"model": "claude-haiku-4-5-20251001", "max_tokens": 1000, "system": "s" * 4000,
            "messages": [{"role": "user", "content": "word " * 800}]}
    with pytest.raises(httpx.ReadError):
        client_for(app).post("/v1/messages", json=sent, headers=KEYED)
    ((status, error, tokens_in, tokens_out, cost),) = metrics.conn.execute(
        "SELECT status, error, tokens_in, tokens_out, cost FROM calls").fetchall()
    assert (status, error, tokens_out) == (502, "upstream_error", 1000) and 4_000 <= tokens_in <= 4_020
    assert cost == pytest.approx(tokens_in * 1e-6 + 0.6)


def _broken_row(home, chunks, sent, raw: bytes | None = None, headers: dict | None = None):  # noqa: F811
    """The one row of a keyed call without `stream` whose connection drops after `chunks`."""
    (home / "prices.json").write_text(json.dumps({"claude-haiku-4-5": {"input": 1, "output": 600}}))
    app, metrics = make_app(home, lambda req: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Stream(chunks, "drop")))
    with pytest.raises(httpx.ReadError):
        client_for(app).post("/v1/messages", content=raw or json.dumps(sent), headers=KEYED | (headers or {}))
    (row,) = metrics.conn.execute("SELECT status, tokens_in, tokens_out, cost FROM calls").fetchall()
    return row


@pytest.mark.parametrize("block", [
    {"type": "tool_result", "tool_use_id": "t1", "content": "line " * 8000},
    {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "line " * 8000}]},
    {"type": "tool_use", "id": "t1", "name": "write", "input": {"content": "line " * 8000}}])
def test_the_estimate_of_a_broken_off_call_reads_what_tools_sent(home, block):  # noqa: F811
    """In an agent session most of the prompt is in these blocks; they counted as nothing."""
    sent = {"model": "claude-haiku-4-5-20251001", "max_tokens": 10, "messages": [{"role": "user", "content": [block]}]}
    status, tokens_in, _, _ = _broken_row(home, [b'{"id": "msg_01inv'], sent)
    assert status == 502 and 20_000 <= tokens_in <= 20_080


def test_the_estimate_does_not_read_a_picture_s_bytes_as_text(home):  # noqa: F811
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 400_000}}
    sent = {"model": "claude-haiku-4-5-20251001", "max_tokens": 10,
            "messages": [{"role": "user", "content": [picture, {"type": "text", "text": "word " * 800}]}]}
    # 800 words and the most a picture counts at Anthropic (tests/test_cap_sees_pictures.py)
    assert 4_784 + 2_000 <= _broken_row(home, [b'{"id": "msg_01inv'], sent)[1] <= 4_784 + 2_080


def test_a_whole_answer_keeps_its_own_usage_when_the_connection_then_drops(home):  # noqa: F811
    answer = json.dumps({"id": "msg_01inv", "type": "message", "model": "claude-haiku-4-5-20251001",
                         "content": [], "usage": {"input_tokens": 1000, "output_tokens": 7}}).encode()
    sent = {"model": "claude-haiku-4-5-20251001", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    status, tokens_in, tokens_out, cost = _broken_row(home, [answer], sent)
    assert (status, tokens_in, tokens_out) == (502, 1000, 7) and cost == pytest.approx(1000e-6 + 7 * 600e-6)


def test_a_broken_off_call_with_a_packed_request_still_leaves_a_row(home):  # noqa: F811
    sent = {"model": "claude-haiku-4-5-20251001", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    raw = gzip.compress(json.dumps(sent).encode())
    status, tokens_in, tokens_out, cost = _broken_row(home, [b'{"id'], sent, raw, {"content-encoding": "gzip"})
    assert status == 502 and tokens_in > 0 and tokens_out == 16
    assert cost == pytest.approx(tokens_in * 1e-6 + 16 * 600e-6)  # without a model name it had no price


def test_a_mistake_saved_in_the_price_file_during_a_call_leaves_its_cost(home):  # noqa: F811
    class Saved(Stream):
        async def __aiter__(self):
            (home / "prices.json").write_text('{"claude-haiku-4-5": {"input": 1, "output": 600},}')
            async for e in super().__aiter__():
                yield e

    (home / "prices.json").write_text(json.dumps({"claude-haiku-4-5": {"input": 1, "output": 600}}))
    app, metrics = make_app(home, lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Saved([start(), *TEXT, *END], "end")))
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    row = call(metrics.conn)
    assert row["cost"] == pytest.approx((5300 + 600 * 77) / 1e6) and not row["unpriced"]
