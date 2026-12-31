# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, passthrough area, third round: count_tokens with an API key (K), headers a Connection header names (C),
a compressed upstream stream (Z) and an upload that never finishes (U).

The K tests use a mock upstream; C, Z and U run a real uvicorn server with a raw client, and C, Z and most U tests a
raw upstream behind it, so both sides are parsed by real HTTP code. Loopback and temporary folders only."""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import time
import zlib

import httpx
import pytest

from tests.test_gate import BODY, CLAUDE_HEADERS, ROUTER_KEY, SSE, Chunks, make_app
from tests.test_passthrough_hunt import api_rows, drive, rows, run, scope_for
from tests.test_passthrough_hunt2 import SSE_HEAD, Upstream, _chunk, local_app
from trioditis import gate
from trioditis.__main__ import STOP_GRACE_S, QuietStopCut

API_KEY = "sk-ant-api03-" + "k" * 40
COUNT = "/v1/messages/count_tokens"
JSON_ANSWER = b'{"type":"message","id":"msg_01X","model":"claude-haiku-4-5","usage":{"input_tokens":1,"output_tokens":1}}'


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)
    return tmp_path


def keyed(extra: dict | None = None) -> dict:
    """Claude Code's headers with an API key in place of the plan's token."""
    return {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": API_KEY} | (extra or {})


def count(app, headers: dict):
    return run(drive(app, scope=scope_for(headers, path=COUNT, query=b""), body=BODY))


# ------------------------------------------------------------------ K: count_tokens with x-api-key

@pytest.mark.parametrize("status", [400, 401, 429, 529])
def test_K1_a_failed_count_with_an_api_key_is_relayed_as_sent_and_leaves_no_row(home, status):
    """A failed Messages call with a key is a row (it is billed per token); a count is not a model call."""
    body = b'{"type":"error","error":{"type":"x","message":"y"}}'
    app, metrics = make_app(home, lambda request: httpx.Response(
        status, headers={"content-type": "application/json", "retry-after": "3"}, stream=Chunks([body])))
    call = count(app, keyed())
    assert call.status == status and b"".join(call.chunks) == body
    assert dict(call.headers)[b"retry-after"] == b"3"
    assert rows(metrics) == [] and api_rows(metrics) == []


def test_K2_a_count_that_cannot_reach_anthropic_is_a_502_with_no_row(home):
    def down(request):
        raise httpx.ConnectError("down")
    app, metrics = make_app(home, down)
    call = count(app, keyed())
    assert call.status == 502 and json.loads(b"".join(call.chunks))["type"] == "error"
    assert rows(metrics) == [] and api_rows(metrics) == []


def test_K3_with_a_router_key_a_count_sends_the_api_key_up_and_keeps_the_router_key_here(home, monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = []
    app, _ = make_app(home, lambda request: seen.append(dict(request.headers)) or httpx.Response(
        200, json={"input_tokens": 7}))
    assert count(app, keyed({"x-trioditis-key": ROUTER_KEY})).status == 200
    assert seen[0]["x-api-key"] == API_KEY and "x-trioditis-key" not in seen[0]
    for bad, status in (({"x-trioditis-key": ROUTER_KEY, "x-api-key": ROUTER_KEY}, 407),  # router key as API key
                        ({}, 407)):                                                        # no router key at all
        assert count(app, keyed(bad)).status == status
    assert len(seen) == 1


# ------------------------------------------------------------------ a real server in front, a raw client

class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def tracebacks(self) -> list[str]:
        return [f"{r.getMessage()} {r.exc_info[1]!r}" if r.exc_info else r.getMessage()
                for r in self.records if r.exc_info or "Exception in ASGI" in r.getMessage()]


class Served:
    """The app on uvicorn, set up as `trioditis serve` sets it up, on a free loopback port."""

    def __init__(self, app):
        self.app, self.lines = app, _Lines()

    async def __aenter__(self):
        import uvicorn
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning",
                                                    timeout_graceful_shutdown=STOP_GRACE_S, server_header=False,
                                                    date_header=False, proxy_headers=False))
        # After Config: it configures logging, which drops handlers and filters already on the logger.
        self.log, self.quiet = logging.getLogger("uvicorn.error"), QuietStopCut()
        self.log.addHandler(self.lines)
        self.log.addFilter(self.quiet)
        self.thread = threading.Thread(target=lambda: asyncio.run(self.server.serve()), daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            await asyncio.sleep(0.1)
        assert self.server.started
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    async def stop(self) -> float:
        t = time.monotonic()
        self.server.should_exit = True
        await asyncio.to_thread(self.thread.join, STOP_GRACE_S + 10)
        assert not self.thread.is_alive()
        return time.monotonic() - t

    async def __aexit__(self, *exc):
        try:
            if self.thread.is_alive():
                await self.stop()
        finally:
            self.log.removeHandler(self.lines)
            self.log.removeFilter(self.quiet)


def request_head(port: int, headers: list[tuple[str, str]], path: str = "/v1/messages") -> bytes:
    lines = [f"POST {path} HTTP/1.1", f"host: 127.0.0.1:{port}", *(f"{k}: {v}" for k, v in headers)]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def whole_request(port: int, extra: list[tuple[str, str]] = (), body: bytes = BODY) -> bytes:
    headers = [*CLAUDE_HEADERS.items(), ("content-length", str(len(body))), *extra]
    return request_head(port, headers) + body


async def read_answer(reader) -> tuple[int, list[tuple[str, str]], bytes]:
    """One HTTP/1.1 answer: status, headers as (lowercase name, value), the body with its chunk framing removed."""
    head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 8)).decode("latin-1").split("\r\n")
    status = int(head[0].split()[1])
    headers = [(k.lower(), v.strip()) for k, _, v in (line.partition(":") for line in head[1:] if line)]
    named = dict(headers)
    if named.get("transfer-encoding") == "chunked":
        body = b""
        while n := int(await asyncio.wait_for(reader.readline(), 8), 16):
            body += (await asyncio.wait_for(reader.readexactly(n + 2), 8))[:-2]
    else:
        body = await asyncio.wait_for(reader.readexactly(int(named["content-length"])), 8)
    return status, headers, body


def plain_answer(extra: bytes = b"", body: bytes = JSON_ANSWER, ctype: bytes = b"application/json") -> bytes:
    return (b"HTTP/1.1 200 OK\r\ncontent-type: " + ctype + b"\r\ncontent-length: " + str(len(body)).encode()
            + b"\r\n" + extra + b"\r\n" + body)


def posts(up: Upstream) -> list[bytes]:
    """The heads of the gate's calls, lowercased (the app's own look for local models reaches the upstream too)."""
    return [h.lower() for h in up.heads if h.startswith(b"POST ")]


def answers(raw: bytes):
    async def script(reader, writer, head):
        writer.write(raw)
        await writer.drain()
    return script


# ------------------------------------------------------------------ C: headers named by Connection

def test_C1_request_headers_named_by_connection_in_any_spelling_stay_on_this_hop(home):
    """Two Connection lines, mixed case, stray commas and blanks, a named header sent twice: none goes up."""
    extra = [("Connection", "X-Hop-One ,, x-HOP-two"), ("connection", "\tx-hop-three,close"), ("x-hop-one", "1"),
             ("X-Hop-Two", "2"), ("x-hop-three", "3"), ("x-hop-three", "3b"), ("x-kept", "yes")]

    async def go():
        async with Upstream(answers(plain_answer())) as up:
            app, _ = local_app(home, up.port)
            async with Served(app) as served:
                reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
                writer.write(whole_request(served.port, extra))
                status, _, _ = await read_answer(reader)
                writer.close()
            return status, posts(up)[0]
    status, head = run(go())
    assert status == 200
    assert b"x-hop" not in head, head
    assert b"\r\nx-kept: yes\r\n" in head and b"\r\nanthropic-version: 2023-06-01\r\n" in head


def test_C2_naming_the_headers_the_gate_writes_itself_changes_neither(home):
    """Connection names content-length and accept-encoding: the gate still sends its own, so the body arrives whole."""
    async def go():
        async with Upstream(answers(plain_answer())) as up:
            app, _ = local_app(home, up.port)
            async with Served(app) as served:
                reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
                writer.write(whole_request(served.port, [("connection", "content-length, accept-encoding, close"),
                                                         ("accept-encoding", "gzip")]))
                status, _, _ = await read_answer(reader)
                writer.close()
            return status, posts(up)[0]
    status, head = run(go())
    assert status == 200
    assert head.count(b"\r\ncontent-length: %d\r\n" % len(BODY)) == 1 and b"transfer-encoding" not in head
    assert head.count(b"\r\naccept-encoding:") == 1 and b"\r\naccept-encoding: identity\r\n" in head


def test_C3_response_headers_named_by_connection_in_any_spelling_do_not_reach_the_client(home):
    extra = (b"Connection: X-Hop-One ,, x-HOP-two\r\nconnection: x-hop-three, close\r\nX-Hop-One: 1\r\n"
             b"x-hop-two: 2\r\nx-hop-three: 3\r\nx-hop-three: 3b\r\nx-kept: yes\r\n")

    async def go():
        async with Upstream(answers(plain_answer(extra))) as up:
            app, _ = local_app(home, up.port)
            async with Served(app) as served:
                reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
                writer.write(whole_request(served.port))
                answer = await read_answer(reader)
                writer.close()
                return answer
    status, headers, body = run(go())
    assert status == 200 and body == JSON_ANSWER
    names = [k for k, _ in headers]
    assert not [n for n in names if n.startswith("x-hop")] and ("x-kept", "yes") in headers, headers
    assert "connection" not in names, headers  # the upstream's `close` is about the upstream's connection


# ------------------------------------------------------------------ Z: a compressed upstream stream

@pytest.mark.parametrize("credential", ["plan", "api_key"])
def test_Z1_a_gzip_stream_is_passed_on_as_it_arrives_byte_for_byte_and_is_not_metered(home, credential):
    """The upstream sends its second half only once the client has read the first: a gate that waited for the end,
    or for a blank line in the compressed bytes, would never deliver it."""
    packer = zlib.compressobj(wbits=31)
    first = packer.compress(b"".join(SSE[:2])) + packer.flush(zlib.Z_SYNC_FLUSH)
    rest = packer.compress(b"".join(SSE[2:])) + packer.flush()

    async def go():
        got_first = asyncio.Event()

        async def script(reader, writer, head):
            writer.write(SSE_HEAD.replace(b"\r\n\r\n", b"\r\ncontent-encoding: gzip\r\n\r\n") + _chunk(first))
            await writer.drain()
            await got_first.wait()
            writer.write(_chunk(rest) + b"0\r\n\r\n")
            await writer.drain()

        async with Upstream(script) as up:
            app, metrics = local_app(home, up.port)
            async with Served(app) as served:
                headers = keyed() if credential == "api_key" else CLAUDE_HEADERS
                url = f"http://127.0.0.1:{served.port}/v1/messages"
                async with httpx.AsyncClient(timeout=8, trust_env=False) as c, \
                        c.stream("POST", url, content=BODY, headers=headers) as r:
                    got = b""
                    async for piece in r.aiter_raw():
                        got += piece
                        if len(got) >= len(first):
                            got_first.set()
                    encoding = r.headers.get("content-encoding")
            assert served.lines.tracebacks() == []
            return got, encoding, rows(metrics), api_rows(metrics)
    got, encoding, plan, api = run(go())
    assert got == first + rest and encoding == "gzip" and gzip.decompress(got) == b"".join(SSE)
    assert plan == []
    if credential == "plan":
        assert api == []
    else:  # billed per token and its usage can't be read, so the estimate counts and says it is one
        [row] = api
        assert (row["status"], row["cost"], row["unpriced"]) == (200, None, 1)  # no price here for the model asked


@pytest.mark.parametrize("encoding", ["br", "zstd", "deflate", "gzip"])
@pytest.mark.parametrize("ctype", ["application/json", "text/event-stream"])
def test_Z2_any_encoded_answer_is_relayed_as_bytes_with_its_header(home, encoding, ctype):
    """The meter is given bytes it can't read (a gzip magic number, then every byte value): no error, no row."""
    packed = b"\x1f\x8b" + bytes(range(256)) + b"\n\ndata: \"usage\"\n\n\x00"
    app, metrics = make_app(home, lambda request: httpx.Response(
        200, headers={"content-type": ctype, "content-encoding": encoding}, stream=Chunks([packed[:7], packed[7:]])))
    call = run(drive(app))
    assert call.error is None and call.finished and b"".join(call.chunks) == packed
    assert dict(call.headers)[b"content-encoding"] == encoding.encode()
    assert rows(metrics) == []


# ------------------------------------------------------------------ U: an upload that never finishes

def half_upload(port: int) -> bytes:
    return request_head(port, [*CLAUDE_HEADERS.items(), ("content-length", str(len(BODY)))]) + BODY[:20]


def test_U1_a_stalled_upload_holds_nothing_else_up_and_costs_nothing_when_the_client_gives_up(home):
    async def go():
        async with Upstream(answers(plain_answer())) as up:
            app, metrics = local_app(home, up.port)
            async with Served(app) as served:
                reader, stalled = await asyncio.open_connection("127.0.0.1", served.port)
                stalled.write(half_upload(served.port))
                await stalled.drain()
                await asyncio.sleep(0.5)
                assert posts(up) == []                                 # nothing goes up before the body is whole
                r2, other = await asyncio.open_connection("127.0.0.1", served.port)
                other.write(whole_request(served.port))
                status, _, _ = await read_answer(r2)                   # served while the first one still hangs
                other.close()
                stalled.close()
                await asyncio.sleep(0.5)
            return status, len(posts(up)), len(rows(metrics)), served.lines.tracebacks()
    status, upstream_calls, n, tracebacks = run(go())
    assert (status, upstream_calls, n, tracebacks) == (200, 1, 1, [])


def test_U2_a_stop_with_an_upload_still_open_ends_in_time_with_no_traceback(home):
    app, metrics = make_app(home, lambda request: pytest.fail("must not go upstream"))

    async def go():
        async with Served(app) as served:
            reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
            writer.write(half_upload(served.port))
            await writer.drain()
            await asyncio.sleep(0.5)
            took = await served.stop()
            writer.close()
        return took, served.lines.tracebacks()
    took, tracebacks = run(go())
    assert took < STOP_GRACE_S + 3 and tracebacks == [], (took, tracebacks)
    assert rows(metrics) == [] and api_rows(metrics) == []


def test_U3_an_endless_chunked_upload_is_refused_at_the_limit_while_it_is_still_open(home):
    app, _ = make_app(home, lambda request: pytest.fail("must not go upstream"), limits={"max_body_bytes": 1000})

    async def go():
        async with Served(app) as served:
            reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
            writer.write(request_head(served.port, [*CLAUDE_HEADERS.items(), ("transfer-encoding", "chunked")])
                         + _chunk(b"a" * 600) + _chunk(b"a" * 600))     # and no last chunk, ever
            status, headers, body = await read_answer(reader)
            writer.close()
        return status, body, served.lines.tracebacks()
    status, body, tracebacks = run(go())
    assert status == 413 and json.loads(body)["error"]["type"] == "request_too_large" and tracebacks == []


def test_U4_an_answer_that_comes_before_the_upload_is_read_is_the_answer_relayed(home, monkeypatch):
    """Anthropic (or a proxy before it) refuses from the headers and closes: the client gets that refusal."""
    monkeypatch.setattr(gate, "TIMEOUT", httpx.Timeout(connect=2.0, read=5.0, write=2.0, pool=2.0))
    refusal = b'{"type":"error","error":{"type":"request_too_large","message":"too big"}}'
    big = BODY[:-1] + b"," + b'"pad":"' + b"a" * (4 << 20) + b'"}'

    async def script(reader, writer, head):
        writer.write(b"HTTP/1.1 413 Payload Too Large\r\ncontent-type: application/json\r\nconnection: close\r\n"
                     b"content-length: %d\r\n\r\n" % len(refusal) + refusal)
        await writer.drain()
        writer.write_eof()
        while await reader.read(1 << 16):                          # read the rest away: closing at once would reset
            pass

    async def go():
        async with Upstream(script, drain_body=False) as up:
            app, _ = local_app(home, up.port)
            return await drive(app, body=big)
    call = run(go())
    assert call.status == 413 and b"".join(call.chunks) == refusal, (call.status, call.chunks)


# ------------------------------------------------------------------ found while reading: the shared client's cookies

def test_H1_a_cookie_an_upstream_set_is_not_added_to_later_requests(home):
    """The gate sends what the client sent. httpx keeps cookies on a client, and one client serves every caller, so
    a Set-Cookie on one answer went up again with the next caller's credential."""
    seen = []

    def upstream(request):
        seen.append(request.headers.get_list("cookie"))
        return httpx.Response(200, headers=[("content-type", "application/json"),
                                            ("set-cookie", "upstream=abc; Path=/; Secure")],
                              stream=Chunks([JSON_ANSWER]))
    app, _ = make_app(home, upstream)
    first = run(drive(app))
    run(drive(app, headers=keyed()))                                  # another caller, no cookie of its own
    run(drive(app, headers={**CLAUDE_HEADERS, "cookie": "own=1"}))    # a client's own cookie still goes up
    assert dict(first.headers)[b"set-cookie"] == b"upstream=abc; Path=/; Secure"  # the client still gets it
    assert seen == [[], [], ["own=1"]]
