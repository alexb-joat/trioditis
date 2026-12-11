# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Bug hunt, passthrough area (gate.py, app.py, aftersend.py, httpcycle.py).

The inputs and what counts as a bug are in the hunt's round plan; each test says which item it belongs to.
Everything runs at the ASGI interface with a mock upstream: no network, temporary folders only."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.test_gate import BODY, CLAUDE_HEADERS, SSE, make_app


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


# Bugs the hunt found: each test is a strict xfail until the commit that fixes it removes its marker.
def _bug(reason):
    return pytest.mark.xfail(strict=True, reason=reason)


def scope_for(headers: dict, *, path="/v1/messages", query=b"beta=true", method="POST") -> dict:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query,
            "root_path": "", "server": ("127.0.0.1", 8787), "client": ("127.0.0.1", 50000),
            "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in
                        {**headers, "host": "127.0.0.1:8787"}.items()]}


class Call:
    """One request driven through the app the way a server does it, so a disconnect or an exception shows."""

    def __init__(self):
        self.status = None
        self.headers: list[tuple[bytes, bytes]] = []
        self.chunks: list[bytes] = []
        self.finished = False      # the last body message (more_body false) was sent
        self.error: BaseException | None = None


async def drive(app, body: bytes = BODY, headers: dict | None = None, *, scope=None, leave_after: int | None = None,
                chunks_of_body: list[bytes] | None = None, timeout: float = 10) -> Call:
    """Run one request. `leave_after=n`: the client disconnects once it has n body chunks."""
    call = Call()
    parts = list(chunks_of_body) if chunks_of_body is not None else [body]
    sent_all = asyncio.Event()
    left = asyncio.Event()

    async def receive():
        if parts:
            part = parts.pop(0)
            if not parts:
                sent_all.set()
            return {"type": "http.request", "body": part, "more_body": bool(parts)}
        sent_all.set()
        if leave_after is not None:
            await left.wait()
            return {"type": "http.disconnect"}
        await asyncio.sleep(3600)

    async def send(message):
        if message["type"] == "http.response.start":
            call.status, call.headers = message["status"], list(message["headers"])
        elif message["type"] == "http.response.body":
            if message.get("body"):
                call.chunks.append(message["body"])
                if leave_after is not None and len(call.chunks) >= leave_after:
                    left.set()
            if not message.get("more_body"):
                call.finished = True

    try:
        await asyncio.wait_for(app(scope or scope_for(headers or CLAUDE_HEADERS), receive, send), timeout)
    except BaseException as e:  # noqa: BLE001 -- the test reports it
        if isinstance(e, asyncio.CancelledError):
            raise
        call.error = e
    return call


def run(coro):
    return asyncio.run(coro)


def rows(metrics) -> list[dict]:
    return [dict(r) for r in metrics.conn.execute("SELECT * FROM plan_usage")]


def api_rows(metrics) -> list[dict]:
    return [dict(r) for r in metrics.conn.execute("SELECT * FROM calls")]


class Breaks(httpx.AsyncByteStream):
    """A stream that delivers `chunks`, then fails the way a dropped upstream connection does."""

    def __init__(self, chunks, exc):
        self.chunks, self.exc, self.closed = chunks, exc, False

    async def __aiter__(self):
        for c in self.chunks:
            yield c
        raise self.exc

    async def aclose(self):
        self.closed = True


def breaking_response(chunks, exc, **headers):
    stream = Breaks(chunks, exc)
    return httpx.Response(200, headers={"content-type": "text/event-stream", **headers}, stream=stream), stream


# ---------------------------------------------------------------- 1. upstream breaks mid-stream

@pytest.mark.parametrize("exc", [httpx.ReadError("connection reset by peer"),
                                 httpx.RemoteProtocolError("peer closed connection without sending complete message body"),
                                 httpx.ReadTimeout("timed out")])
def test_an_upstream_that_breaks_mid_stream_is_closed_and_recorded_once(home, exc):
    """Item 1: the first chunks reach the client, the response is closed, and the call leaves exactly one row."""
    streams = []

    def upstream(request):
        resp, stream = breaking_response(SSE[:2], exc)
        streams.append(stream)
        return resp
    app, metrics = make_app(home, upstream)
    call = run(drive(app))
    assert b"".join(call.chunks).startswith(b"".join(SSE[:2]))      # what arrived before the break was relayed as sent
    assert streams[0].closed
    assert len(rows(metrics)) == 1


def test_a_broken_stream_is_not_metered_as_a_complete_answer(home):
    """Item 1: a call cut off halfway is not a row of the full answer. Its row, if kept, is partial: output tokens
    from message_start (1), not a final count."""
    def upstream(request):
        return breaking_response(SSE[:2], httpx.ReadError("connection reset by peer"))[0]
    app, metrics = make_app(home, upstream)
    run(drive(app))
    r = rows(metrics)
    assert len(r) == 1 and r[0]["tokens_out"] == 1


# ---------------------------------------------------------------- 2. client leaves mid-stream

def test_a_client_that_leaves_mid_stream_closes_the_upstream_and_records_once(home):
    """Item 2."""
    streams = []

    def upstream(request):
        class Slow(Breaks):
            async def __aiter__(self):
                yield SSE[0]
                await asyncio.sleep(30)    # the client is gone long before this ends
                yield SSE[1]
        s = Slow(SSE, None)
        streams.append(s)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=s)
    app, metrics = make_app(home, upstream)
    call = run(drive(app, leave_after=1))
    assert call.error is None, call.error
    assert call.chunks == [SSE[0]]
    assert streams[0].closed
    assert len(rows(metrics)) == 1


@pytest.mark.parametrize("exc", [httpx.ReadError("connection reset by peer"),
                                 httpx.RemoteProtocolError("peer closed connection without sending complete message body")])
def test_a_stream_that_breaks_halfway_ends_with_an_error_event_not_a_traceback(home, exc):
    """Item 1, the open live bug `httpx.ReadError @ gate.py:relay`: the exception left the app (a traceback in the
    server log, a cut connection with no word), where the chat path already tells the client. Anthropic's streaming
    guide says errors inside a stream are an `error` event."""
    app, _ = make_app(home, lambda request: breaking_response(SSE[:2], exc)[0])
    call = run(drive(app))
    assert call.error is None and call.finished
    body = b"".join(call.chunks)
    assert body.startswith(b"".join(SSE[:2]))
    event = body[len(b"".join(SSE[:2])):]
    assert event.startswith(b"event: error\ndata: ") and event.endswith(b"\n\n")
    data = json.loads(event.split(b"data: ", 1)[1])
    assert data["type"] == "error" and data["error"]["type"] == "api_error"
    assert type(exc).__name__ in data["error"]["message"] and "incomplete" in data["error"]["message"]


def sse_events(body: bytes) -> list[tuple[str, str]]:
    """(event, data) pairs as an event-stream reader dispatches them: fields collect until a blank line."""
    out, event, data = [], "message", []
    for line in body.decode().replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line:
            if data:
                out.append((event, "\n".join(data)))
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].lstrip(" ")
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    return out


_NEXT = SSE[2]  # two whole events: content_block_start, content_block_delta
_FIRST_END = _NEXT.index(b"\n\n") + 2


@pytest.mark.parametrize("cut", [20,                                       # inside the first event's `event:` line
                                 _NEXT.index(b"\n") + 1,                   # between its `event:` and `data:` lines
                                 _NEXT.index(b"\n", _NEXT.index(b"data:")) + 1,  # after its data, before the blank line
                                 _FIRST_END + 40])                         # one whole event, then half of the next
def test_a_stream_cut_inside_an_event_still_ends_with_an_error_event_the_client_reads(home, cut):
    """Review of item 1: the upstream drops the connection wherever TCP lands, not only between events. The error
    event was appended to the half event, so a reader saw one event whose data was half a JSON object glued to the
    error, and never the error. Every event the client reads must be whole JSON, and the last one the error."""
    sent = [*SSE[:2], _NEXT[:cut]]
    app, _ = make_app(home, lambda request: breaking_response(sent, httpx.ReadError("connection reset by peer"))[0])
    call = run(drive(app))
    assert call.error is None and call.finished
    events = sse_events(b"".join(call.chunks))
    for _, data in events:
        json.loads(data)
    assert [e for e, _ in events[:-1]] == ["message_start", "ping"] + (["content_block_start"] if cut > _FIRST_END else [])
    assert events[-1][0] == "error" and json.loads(events[-1][1])["error"]["type"] == "api_error"


def test_an_event_too_long_to_hold_is_passed_on_and_a_cut_after_it_still_ends_with_an_error_event(home):
    """Review of item 1: the half event held back is capped (a meter line), so an outsized event is not held until
    its end; a cut inside it then starts the error event on a fresh blank line."""
    from trioditis.gate import METER_LINE_MAX
    big = b"event: content_block_delta\ndata: " + b"a" * (METER_LINE_MAX + 1)
    app, _ = make_app(home, lambda request: breaking_response([SSE[0], big], httpx.ReadError("reset"))[0])
    call = run(drive(app))
    body = b"".join(call.chunks)
    assert call.error is None and body.startswith(SSE[0] + big)
    event, data = sse_events(body)[-1]
    assert event == "error" and json.loads(data)["type"] == "error"


def test_a_stream_in_odd_pieces_still_comes_back_byte_for_byte(home):
    """Review of item 1: holding back a half event never drops, reorders or keeps bytes when the stream ends well."""
    whole = b"".join(SSE)
    pieces = [whole[i:i + 7] for i in range(0, len(whole), 7)] + [b"event: ping\ndata: {}\n"]  # no closing blank line
    class Ends(Breaks):
        async def __aiter__(self):
            for c in self.chunks:
                yield c
    app, _ = make_app(home, lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                           stream=Ends(pieces, None)))
    call = run(drive(app))
    assert call.error is None and b"".join(call.chunks) == whole + b"event: ping\ndata: {}\n"


def test_an_encoded_stream_that_breaks_halfway_gets_no_plain_text_appended(home):
    """Review of item 1: `accept-encoding: identity` is a request, not a guarantee (test_gate keeps a gzip answer's
    content-encoding). Plain `event: error` bytes after half a gzip stream are not an event the client can read, only
    more bytes its decompressor fails on; like a JSON body, the cut connection is the signal."""
    import gzip
    packed = gzip.compress(b"".join(SSE))
    app, _ = make_app(home, lambda request: breaking_response([packed[:len(packed) // 2]],
                                                              httpx.ReadError("connection reset by peer"),
                                                              **{"content-encoding": "gzip"})[0])
    call = run(drive(app))
    assert isinstance(call.error, httpx.ReadError)
    assert b"event: error" not in b"".join(call.chunks)


def test_a_json_answer_that_breaks_halfway_still_raises(home):
    """Item 1: a non-stream body has no place for an error event; cutting the connection is the only honest signal."""
    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"type": "mess'
            raise httpx.ReadError("connection reset by peer")
    app, _ = make_app(home, lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=Cut()))
    call = run(drive(app))
    assert isinstance(call.error, httpx.ReadError)
