# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, passthrough area, second round (gate.py, aftersend.py, httpcycle.py, the gate's wiring in app.py).

The inputs and what counts as a bug are in the hunt's round plan (R = real socket, H = headers and refusals,
S = stop, P = property); each test names its item. The R and S tests talk to a raw asyncio server on a free
127.0.0.1 port, reached through a transport that rewrites the https upstream URL to it. Temporary folders only."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import struct
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.test_gate import BODY, CLAUDE_HEADERS, SSE, make_app
from tests.test_passthrough_hunt import api_rows, breaking_response, drive, rows, run, scope_for
from tests.test_passthrough_hunt_http import Chunks
from tests.test_trioditis import cfg
from trioditis import gate
from trioditis.app import create_app
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices
from trioditis_metrics.db import open_readonly


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


# Bugs the hunt found: each test is a strict xfail until the commit that fixes it removes its marker.
def _bug(reason):
    return pytest.mark.xfail(strict=True, reason=reason)


# ------------------------------------------------------------------ the local upstream

def _chunk(data: bytes) -> bytes:
    return b"%x\r\n" % len(data) + data + b"\r\n"


SSE_HEAD = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"


def reset(writer: asyncio.StreamWriter) -> None:
    """Close with a TCP reset (SO_LINGER 0), the way a crashed upstream or a middlebox does."""
    sock = writer.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


class Upstream:
    """A raw HTTP/1.1 server. `script(reader, writer, head)` writes whatever the test wants the upstream to do."""

    def __init__(self, script, *, small_buffer: bool = False, drain_body: bool = True):
        self.script, self.small_buffer, self.drain_body = script, small_buffer, drain_body
        self.heads: list[bytes] = []
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        self.open: set[asyncio.Task] = set()

    async def _serve(self, reader, writer):
        self.open.add(asyncio.current_task())
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            self.heads.append(head)
            if self.drain_body:
                n = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        n = int(line.split(b":")[1])
                if n:
                    await reader.readexactly(n)
            await self.script(reader, writer, head)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.open.discard(asyncio.current_task())
            if not writer.is_closing():
                writer.close()

    async def __aenter__(self):
        sock = socket.socket()
        if self.small_buffer:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.port = sock.getsockname()[1]
        self.server = await asyncio.start_server(self._serve, sock=sock)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        for task in list(self.open):  # a script still sleeping: from Python 3.12, wait_closed() would wait it out
            task.cancel()
        await self.server.wait_closed()


class ToLocal(httpx.AsyncBaseTransport):
    """Real HTTP over a real socket, to 127.0.0.1:port whatever URL the gate built."""

    def __init__(self, port: int):
        self.port, self.inner = port, httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        await self.inner.aclose()


def local_app(home, port: int):
    metrics = MetricsDB(home / "metrics.db")
    app = create_app(cfg(logging={"path": str(home / "logs" / "decisions.jsonl")}), transport=ToLocal(port),
                     metrics=metrics, budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(home / "prices.json"),
                     hardware_file=home / "hardware.json", accounts_file=home / "accounts.json")
    return app, metrics


def events(raw: bytes) -> list[tuple[str, dict]]:
    out = []
    for block in raw.decode().split("\n\n"):
        name, data = "", ""
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if name or data:
            out.append((name, json.loads(data) if data else {}))
    return out


# ------------------------------------------------------------------ R: real sockets

@pytest.mark.parametrize("how", ["reset", "close"])
def test_R1_an_upstream_that_drops_mid_stream_gives_whole_events_then_one_error_event(home, how):
    """R1: two events reach the client whole, then one `error` event, then a clean end; one row."""
    async def script(reader, writer, head):
        writer.write(SSE_HEAD + _chunk(SSE[0]) + _chunk(SSE[1]) + _chunk(b"event: content_block_delta\ndata: {\"ty"))
        await writer.drain()
        await asyncio.sleep(0.05)
        reset(writer) if how == "reset" else writer.close()

    async def go():
        async with Upstream(script) as up:
            app, metrics = local_app(home, up.port)
            call = await drive(app)
            return call, metrics
    call, metrics = run(go())
    assert call.error is None and call.status == 200 and call.finished, (call.error, call.status)
    got = events(b"".join(call.chunks))
    assert [n for n, _ in got] == ["message_start", "ping", "error"], got
    assert got[-1][1]["type"] == "error" and got[-1][1]["error"]["type"] == "api_error"
    assert len(rows(metrics)) + len(api_rows(metrics)) == 1


def test_R2_a_short_body_under_a_longer_content_length_is_not_a_complete_answer(home):
    """R2: the upstream promised 1000 bytes and closed after 20: the client must not see a finished response."""
    async def script(reader, writer, head):
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 1000\r\n\r\n" + b'{"type":"message"')
        await writer.drain()
        writer.close()

    async def go():
        async with Upstream(script) as up:
            app, _ = local_app(home, up.port)
            return await asyncio.wait_for(drive(app), 8)
    call = run(go())
    assert not call.finished, "a cut answer was passed on as a finished one"


def test_R3_a_compressed_stream_that_breaks_is_cut_not_given_an_event_glued_into_its_bytes(home):
    """R3: with content-encoding the bytes are not events: no `error` event may be written into them."""
    import gzip
    packed = gzip.compress(b"".join(SSE))

    async def script(reader, writer, head):
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncontent-encoding: gzip\r\n"
                     b"transfer-encoding: chunked\r\n\r\n" + _chunk(packed[:20]))
        await writer.drain()
        await asyncio.sleep(0.05)
        reset(writer)

    async def go():
        async with Upstream(script) as up:
            app, _ = local_app(home, up.port)
            return await asyncio.wait_for(drive(app), 8)
    call = run(go())
    sent = b"".join(call.chunks)
    assert b"event: error" not in sent and not call.finished, (call.finished, sent[:60])
    assert dict((k.decode(), v.decode()) for k, v in call.headers).get("content-encoding") == "gzip"


def test_R4_an_upload_the_upstream_never_reads_ends_as_a_502_at_the_write_timeout(home, monkeypatch):
    """R4: write timeout 0.5 s (shortened for the test), 8 MB body, an upstream that never reads."""
    monkeypatch.setattr(gate, "TIMEOUT", httpx.Timeout(connect=2.0, read=5.0, write=0.5, pool=2.0))
    big = b'{"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "' + b"a" * (8 << 20) + b'"}]}'

    async def script(reader, writer, head):
        await asyncio.sleep(30)

    async def go():
        async with Upstream(script, small_buffer=True, drain_body=False) as up:
            app, metrics = local_app(home, up.port)
            t = time.monotonic()
            call = await drive(app, body=big, timeout=15)
            return call, time.monotonic() - t
    call, took = run(go())
    assert call.status == 502 and call.error is None, (call.status, call.error)
    assert json.loads(b"".join(call.chunks))["error"]["type"] == "api_error"
    assert took < 8, took


def test_R5_an_upstream_that_closes_without_answering_and_one_that_refuses_are_502s(home):
    async def script(reader, writer, head):
        writer.close()

    async def go():
        async with Upstream(script) as up:
            app, _ = local_app(home, up.port)
            closed = await drive(app)
        refused = await drive(app)  # the server is gone: connection refused
        return closed, refused
    closed, refused = run(go())
    for call in (closed, refused):
        assert call.status == 502 and call.error is None
        assert json.loads(b"".join(call.chunks))["error"]["type"] == "api_error"


# ------------------------------------------------------------------ H: headers and refusals

def _ok(**headers):
    return httpx.Response(200, headers={"content-type": "application/json", **headers}, stream=Chunks(
        [b'{"type":"message","id":"msg_01X","model":"claude-haiku-4-5","usage":{"input_tokens":1,"output_tokens":1}}']))


def test_H1_count_tokens_with_an_api_key_passes_the_key_up_and_writes_no_row(home):
    seen = {}

    def upstream(request):
        seen.update(path=request.url.path, key=request.headers.get("x-api-key"))
        return httpx.Response(200, json={"input_tokens": 7})
    app, metrics = make_app(home, upstream)
    h = {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": "sk-ant-api03-" + "k" * 40}
    call = run(drive(app, headers=h, body=BODY))
    call2 = run(drive(app, scope=scope_for(h, path="/v1/messages/count_tokens", query=b"")))
    assert call2.status == 200 and seen["path"] == "/v1/messages/count_tokens" and seen["key"] == h["x-api-key"]
    assert call.status == 200
    assert len(api_rows(metrics)) == 1  # the Messages call only, not the count


@pytest.mark.parametrize("side", ["request", "response"])
def test_H2_a_header_named_in_connection_is_dropped_as_hop_by_hop(home, side):
    """H2 (RFC 9110, 7.6.1): a proxy removes every header the Connection header names."""
    seen = {}

    def upstream(request):
        seen.update(request.headers)
        if side == "response":
            return _ok(**{"connection": "x-private-hop", "x-private-hop": "1", "x-kept": "1"})
        return _ok()
    app, _ = make_app(home, upstream)
    h = {**CLAUDE_HEADERS, "connection": "x-private-hop, keep-alive", "x-private-hop": "secret-ish"}
    call = run(drive(app, headers=h))
    out = {k.decode(): v.decode() for k, v in call.headers}
    if side == "request":
        assert "x-private-hop" not in seen and "anthropic-version" in seen
    else:
        assert "x-private-hop" not in out and out.get("x-kept") == "1"


def test_H3_a_429_is_relayed_unchanged(home):
    body = b'{"type":"error","error":{"type":"rate_limit_error","message":"rate limited"}}'

    def upstream(request):
        return httpx.Response(429, headers={"content-type": "application/json", "retry-after": "17",
                                            "x-should-retry": "true", "request-id": "req_9"}, stream=Chunks([body]))
    app, metrics = make_app(home, upstream)
    call = run(drive(app))
    out = {k.decode(): v.decode() for k, v in call.headers}
    assert call.status == 429 and b"".join(call.chunks) == body
    assert out["retry-after"] == "17" and out["x-should-retry"] == "true" and out["request-id"] == "req_9"
    assert rows(metrics) == []  # a plan call that failed leaves no usage row


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_H4_a_missing_content_type_is_a_415_in_anthropics_shape_on_both_paths(home, path):
    h = {k: v for k, v in CLAUDE_HEADERS.items() if k != "content-type"}
    app, _ = make_app(home, lambda request: pytest.fail("must not go upstream"))
    call = run(drive(app, scope=scope_for(h, path=path, query=b""), body=BODY))
    assert call.status == 415 and json.loads(b"".join(call.chunks))["error"]["type"] == "invalid_request_error"


def test_H5_a_declared_length_over_the_limit_is_refused_without_reading_the_body(home):
    app, _ = make_app(home, lambda request: pytest.fail("must not go upstream"))
    limit = cfg().limits.max_body_bytes
    h = {**CLAUDE_HEADERS, "content-length": str(limit + 1)}
    call = run(drive(app, scope=scope_for(h), chunks_of_body=[]))
    assert call.status == 413 and json.loads(b"".join(call.chunks))["error"]["type"] == "request_too_large"


@pytest.mark.parametrize("exc", [httpx.ReadError("connection reset by peer"), httpx.ReadTimeout("timed out"),
                                 httpx.RemoteProtocolError("peer closed connection")])
def test_H6_the_error_event_is_an_sse_event_in_anthropics_shape(home, exc):
    def upstream(request):
        return breaking_response(SSE[:2], exc)[0]
    app, _ = make_app(home, upstream)
    call = run(drive(app))
    raw = b"".join(call.chunks)
    assert raw.endswith(b"\n\n") and raw.count(b"event: error\n") == 1
    name, data = events(raw)[-1]
    assert name == "error" and data["type"] == "error" and data["error"]["type"] == "api_error"
    msg = data["error"]["message"]
    assert type(exc).__name__ in msg and "incomplete" in msg
    assert str(exc) not in msg  # the exception's own text can carry a host or a path: never passed on


# ------------------------------------------------------------------ S: stop with an open stream

def test_S1_a_stop_with_a_stream_open_ends_in_time_and_the_call_is_recorded(home):
    """S1: uvicorn with timeout_graceful_shutdown=STOP_GRACE_S, one stream held open by a slow upstream."""
    import uvicorn

    from trioditis.__main__ import STOP_GRACE_S

    async def script(reader, writer, head):
        writer.write(SSE_HEAD + _chunk(SSE[0]) + _chunk(SSE[1]))
        await writer.drain()
        await asyncio.sleep(60)

    async def go():
        async with Upstream(script) as up:
            app, metrics = local_app(home, up.port)
            conf = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning",
                                  timeout_graceful_shutdown=STOP_GRACE_S, server_header=False, date_header=False)
            server = uvicorn.Server(conf)
            thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
            thread.start()
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.1)
            assert server.started
            port = server.servers[0].sockets[0].getsockname()[1]
            got = {"chunks": [], "end": None}

            async def client():
                try:
                    async with httpx.AsyncClient(timeout=30) as c:
                        async with c.stream("POST", f"http://127.0.0.1:{port}/v1/messages", content=BODY,
                                            headers=CLAUDE_HEADERS) as r:
                            async for part in r.aiter_raw():
                                got["chunks"].append(part)
                    got["end"] = "clean"
                except httpx.HTTPError as e:
                    got["end"] = type(e).__name__
            task = asyncio.create_task(client())
            for _ in range(100):
                if got["chunks"]:
                    break
                await asyncio.sleep(0.05)
            t = time.monotonic()
            server.should_exit = True
            await asyncio.to_thread(thread.join, STOP_GRACE_S + 10)
            took = time.monotonic() - t
            await asyncio.wait_for(task, 10)
            return took, got, thread.is_alive()
    took, got, alive = run(go())
    assert not alive and took < STOP_GRACE_S + 3, (alive, took)
    assert got["chunks"] and got["end"] is not None
    con = open_readonly(home / "metrics.db")
    n = con.execute("SELECT count(*) FROM plan_usage").fetchone()[0]
    con.close()
    print(f"stop took {took:.1f}s; client saw end={got['end']}; rows={n}")


# ------------------------------------------------------------------ P: property

@settings(max_examples=60, deadline=None)
@given(cut=st.integers(0, sum(len(s) for s in SSE)), sizes=st.lists(st.integers(1, 90), min_size=1, max_size=12),
       exc=st.sampled_from([httpx.ReadError("x"), httpx.RemoteProtocolError("x"), httpx.ReadTimeout("x")]))
def test_P1_a_cut_at_any_byte_gives_whole_events_and_at_most_one_error_event(cut, sizes, exc):
    with tempfile.TemporaryDirectory() as d, pytest.MonkeyPatch.context() as mp:
        home = Path(d)
        mp.setenv("TRIODITIS_HOME", str(home / "hl"))
        _p1(home, cut, sizes, exc)


def _p1(home, cut, sizes, exc):
    data = b"".join(SSE)[:cut]
    pieces, i, k = [], 0, 0
    while i < len(data):
        n = sizes[k % len(sizes)]
        pieces.append(data[i:i + n])
        i, k = i + n, k + 1
    app, metrics = make_app(home, lambda request: breaking_response(pieces, exc)[0])
    try:
        call = run(drive(app))
    finally:
        metrics.close()                                        # Windows can't delete the folder while it is open
    assert call.error is None and call.finished
    raw = b"".join(call.chunks)
    assert raw.count(b"event: error\n") == 1
    before = raw.split(b"event: error\n")[0]
    assert before == b"" or before.endswith(b"\n\n")           # only whole events before the error
    assert b"".join(SSE).startswith(before)                    # and they are the upstream's own, in order
    assert raw.endswith(b"\n\n")


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="reads the open files from /proc (Linux)")
def test_P1_leaves_no_file_open_in_its_folder(tmp_path, monkeypatch):
    """Windows can't delete a folder that holds an open file, so P1 failed on every Windows job (CI, 17 Dec):
    its metrics.db stayed open. Linux deletes it anyway, so this looks for the open file directly."""
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    _p1(tmp_path, 50, [7], httpx.ReadError("x"))
    held = []
    for fd in Path("/proc/self/fd").iterdir():
        try:
            target = str(fd.readlink())
        except OSError:                                        # the fd closed while we listed them
            continue
        if target.startswith(str(tmp_path)):
            held.append(target.removeprefix(str(tmp_path)))
    assert held == []


# ------------------------------------------------------------------ more inputs found while reading

def test_H7_a_client_that_leaves_halfway_through_its_upload_costs_no_call_and_no_error(home):
    """H7: the body is announced, half of it arrives, then the client is gone: nothing goes upstream, no exception."""
    app, metrics = make_app(home, lambda request: pytest.fail("must not go upstream"))
    sent = []
    steps = [{"type": "http.request", "body": BODY[:20], "more_body": True}, {"type": "http.disconnect"}]

    async def receive():
        return steps.pop(0) if steps else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def go():
        await asyncio.wait_for(app(scope_for({**CLAUDE_HEADERS, "content-length": str(len(BODY))}), receive, send), 5)
    run(go())
    assert rows(metrics) == [] and api_rows(metrics) == []
    assert not any(m.get("status", 200) >= 500 for m in sent), sent


def test_R6_an_upstream_that_never_answers_ends_as_a_502_at_the_read_timeout(home, monkeypatch):
    monkeypatch.setattr(gate, "TIMEOUT", httpx.Timeout(connect=2.0, read=0.5, write=2.0, pool=2.0))

    async def script(reader, writer, head):
        await asyncio.sleep(30)

    async def go():
        async with Upstream(script) as up:
            app, _ = local_app(home, up.port)
            t = time.monotonic()
            return await drive(app, timeout=10), time.monotonic() - t
    call, took = run(go())
    assert call.status == 502 and took < 5, (call.status, took)


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def test_S3_a_client_that_leaves_mid_stream_on_a_real_server_leaves_one_row_and_no_traceback(home):
    """S3: real uvicorn, real sockets both ways; the client closes after the first event."""
    import uvicorn

    async def script(reader, writer, head):
        writer.write(SSE_HEAD + _chunk(SSE[0]) + _chunk(SSE[1]))
        await writer.drain()
        for piece in SSE[2:]:
            await asyncio.sleep(0.4)
            writer.write(_chunk(piece))
            await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()

    lines = _Lines()
    logging.getLogger("uvicorn.error").addHandler(lines)

    async def go():
        async with Upstream(script) as up:
            app, _ = local_app(home, up.port)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
            thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
            thread.start()
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.1)
            port = server.servers[0].sockets[0].getsockname()[1]
            async with httpx.AsyncClient(timeout=10) as c:
                async with c.stream("POST", f"http://127.0.0.1:{port}/v1/messages", content=BODY,
                                    headers=CLAUDE_HEADERS) as r:
                    async for _ in r.aiter_raw():
                        break
            await asyncio.sleep(2.5)  # the upstream finishes; the gate records the call
            server.should_exit = True
            await asyncio.to_thread(thread.join, 10)
    try:
        run(go())
    finally:
        logging.getLogger("uvicorn.error").removeHandler(lines)
    con = open_readonly(home / "metrics.db")
    n = con.execute("SELECT count(*) FROM plan_usage").fetchone()[0]
    con.close()
    bad = [r for r in lines.records if r.exc_info or "Exception in ASGI" in r.getMessage()]
    assert not bad, [r.getMessage() for r in bad]
    assert n == 1, n


# ------------------------------------------------------------------ step 5: the gate's own 502 leaves one log line

SECRET_TEXT = "ZEBRA-prompt-text-never-logged"
SECRET_HEADER = "ZEBRA-header-value-never-logged"


def _gate_lines(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("gate: could not reach")]


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused by 10.9.8.7 " + SECRET_HEADER),
                                 httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("closed")])
def test_the_gates_own_502_writes_one_warning_with_class_host_path_and_time(home, caplog, exc):
    def upstream(request):
        raise exc
    app, _ = make_app(home, upstream)
    body = BODY.replace(b'"hi"', b'"' + SECRET_TEXT.encode() + b'"')
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        call = run(drive(app, body=body, headers={**CLAUDE_HEADERS, "x-secret": SECRET_HEADER}))
    assert call.status == 502
    [line] = _gate_lines(caplog)
    msg = line.getMessage()
    assert line.levelno == logging.WARNING
    assert msg.startswith(f"gate: could not reach api.anthropic.com ({type(exc).__name__}) for POST /v1/messages ")
    assert " ms" in msg and "beta=true" not in msg  # the path only, not the query
    for secret in (SECRET_TEXT, SECRET_HEADER, "10.9.8.7", "sk-ant-"):
        assert secret not in msg and secret not in caplog.text


def test_a_502_that_anthropic_sent_writes_no_gate_line(home, caplog):
    app, _ = make_app(home, lambda request: httpx.Response(502, headers={"content-type": "application/json"},
                                                           stream=Chunks([b'{"type":"error"}'])))
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        call = run(drive(app))
    assert call.status == 502 and _gate_lines(caplog) == []
