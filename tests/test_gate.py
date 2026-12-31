# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The Anthropic Messages passthrough (trioditis/gate.py): what goes up, what comes back, what is kept."""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_trioditis import cfg
from trioditis.app import create_app
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices

TOKEN = "sk-ant-oat01-" + "T0KEN" * 12          # a login token's shape; must never land in any file
ROUTER_KEY = "r" * 40
MSG_ID = "msg_01ABCdefGHIjkl"
CLAUDE_HEADERS = {
    "authorization": f"Bearer {TOKEN}",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20,interleaved-thinking-2025-05-14",
    "anthropic-future-thing": "kept as sent",       # an anthropic-* header nobody has seen yet
    "x-claude-code-session-id": "5f0c6c1e-session",
    "user-agent": "claude-cli/2.1.300 (external, cli)",
    "content-type": "application/json",
}
BODY = b'{"model": "claude-haiku-4-5",  "max_tokens": 16, "stream": true,\n "messages": [{"role": "user", "content": "hi"}]}'

SSE = [
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"' + MSG_ID.encode() + b'","type":"message",'
    b'"role":"assistant","model":"claude-haiku-4-5-20251001","content":[],"usage":{"input_tokens":12,'
    b'"cache_creation_input_tokens":300,"cache_read_input_tokens":4000,"output_tokens":1}}}\n\n',
    b'event: ping\ndata: {"type": "ping"}\n\n',
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n',
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}\n\n',
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
]


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, gate: asyncio.Event | None = None):
        self.chunks, self.gate = chunks, gate

    async def __aiter__(self):
        for i, c in enumerate(self.chunks):
            if i == 1 and self.gate is not None:
                await asyncio.wait_for(self.gate.wait(), 5)  # the rest only once the client has the first chunk
            yield c


def wire(status: int, content: bytes, **headers) -> httpx.Response:
    """A response as the network delivers it: an unread stream (httpx pre-reads one built with content=)."""
    return httpx.Response(status, headers=headers, stream=Chunks([content]))


def sse_response(gate=None, **headers):
    return httpx.Response(200, headers={"content-type": "text/event-stream", "request-id": "req_1",
                                        "anthropic-ratelimit-unified-5h-utilization": "0.12", **headers},
                          stream=Chunks(SSE, gate))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


def make_app(home: Path, handler, **over):
    metrics = MetricsDB(home / "metrics.db")
    app = create_app(cfg(logging={"path": str(home / "logs" / "decisions.jsonl")}, **over),
                     transport=httpx.MockTransport(handler), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(home / "prices.json"),
                     hardware_file=home / "hardware.json", accounts_file=home / "accounts.json")
    return app, metrics


def client_for(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8787")


def test_the_request_reaches_anthropic_as_it_was_sent(home):
    seen = {}

    def upstream(request: httpx.Request):
        seen.update(url=str(request.url), body=request.content, headers=dict(request.headers))
        return sse_response()
    app, _ = make_app(home, upstream)
    r = client_for(app).post("/v1/messages?beta=true", content=BODY,
                             headers={**CLAUDE_HEADERS, "x-trioditis-client": "mine"})
    assert r.status_code == 200
    assert seen["url"] == "https://api.anthropic.com/v1/messages?beta=true" and seen["body"] == BODY
    h = seen["headers"]
    for k, v in CLAUDE_HEADERS.items():
        assert h[k] == v, k  # Authorization, every anthropic-* and x-claude-code-* header, byte for byte
    assert h["host"] == "api.anthropic.com" and h["accept-encoding"] == "identity"
    assert not any(k.startswith("x-trioditis-") for k in h)  # our own headers stay here


def test_the_stream_comes_back_byte_for_byte_with_the_headers_claude_code_reads(home):
    app, _ = make_app(home, lambda req: sse_response(**{"retry-after": "3", "x-should-retry": "false"}))
    r = client_for(app).post("/v1/messages?beta=true", content=BODY, headers=CLAUDE_HEADERS)
    assert r.content == b"".join(SSE)  # ping events included: Claude Code's idle watchdog counts on them
    assert r.headers["content-type"] == "text/event-stream" and r.headers["request-id"] == "req_1"
    assert r.headers["anthropic-ratelimit-unified-5h-utilization"] == "0.12"
    assert r.headers["retry-after"] == "3" and r.headers["x-should-retry"] == "false"


def test_the_stream_is_not_buffered(home):
    """The upstream holds its second chunk until the client has the first: a gate that buffered would wait for
    the end and the upstream would time out. Driven through the ASGI interface, so nothing in between buffers."""
    async def go():
        gate = asyncio.Event()
        app, _ = make_app(home, lambda req: sse_response(gate))
        bodies: list[bytes] = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": BODY, "more_body": False}
            await asyncio.sleep(3600)

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                bodies.append(message["body"])
                if len(bodies) == 1:
                    gate.set()
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "http", "path": "/v1/messages", "raw_path": b"/v1/messages", "query_string": b"beta=true",
                 "root_path": "", "server": ("127.0.0.1", 8787), "client": ("127.0.0.1", 50000),
                 "headers": [(k.encode(), v.encode()) for k, v in {**CLAUDE_HEADERS, "host": "127.0.0.1:8787"}.items()]}
        await asyncio.wait_for(app(scope, receive, send), 10)
        return bodies
    bodies = asyncio.run(go())
    assert bodies[0] == SSE[0] and b"".join(bodies) == b"".join(SSE)


def test_the_answer_is_sent_before_its_usage_is_recorded(home, monkeypatch):
    """L4, 29 Nov load test: the usage row was written while the stream's last bytes waited, so a write the
    kernel held for 30-40 ms went into Claude Code's answer time."""
    import trioditis.gate as gate_module
    sent: list = []
    real_merge = gate_module.merge_events
    monkeypatch.setattr(gate_module, "merge_events", lambda *a, **k: (sent.append("usage row"), real_merge(*a, **k))[1])

    async def go():
        app, metrics = make_app(home, lambda req: sse_response())
        done, asked = asyncio.Event(), []

        async def receive():
            if not asked:
                asked.append(1)
                return {"type": "http.request", "body": BODY, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                done.set()
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                 "scheme": "http", "path": "/v1/messages", "raw_path": b"/v1/messages", "query_string": b"beta=true",
                 "root_path": "", "server": ("127.0.0.1", 8787), "client": ("127.0.0.1", 50000),
                 "headers": [(k.encode(), v.encode()) for k, v in {**CLAUDE_HEADERS, "host": "127.0.0.1:8787"}.items()]}
        await asyncio.wait_for(app(scope, receive, send), 10)
        return metrics
    metrics = asyncio.run(go())
    marks = ["last byte" if isinstance(m, dict) else m for m in sent
             if not isinstance(m, dict) or (m["type"] == "http.response.body" and not m.get("more_body"))]
    assert marks == ["last byte", "usage row"]
    assert metrics.conn.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0] == 1


def test_an_error_passes_through_untouched(home):
    """Claude Code recovers from rejected capabilities by the upstream's exact wording, so error bodies are
    never wrapped, and the status and headers stay as they were."""
    err = b'{"type":"error","error":{"type":"authentication_error","message":"OAuth token has expired."}}'
    app, metrics = make_app(home, lambda req: wire(
        401, err, **{"content-type": "application/json", "request-id": "req_2", "x-should-retry": "false"}))
    r = client_for(app).post("/v1/messages?beta=true", content=BODY, headers=CLAUDE_HEADERS)
    assert (r.status_code, r.content, r.headers["request-id"], r.headers["x-should-retry"]) == \
        (401, err, "req_2", "false")
    assert metrics.conn.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0] == 0


def test_plan_usage_is_metered_and_merges_with_the_transcript_import(home):
    from trioditis.plan import load_salt, transcript_events
    from trioditis_metrics.plan import merge_events
    app, metrics = make_app(home, lambda req: sse_response())
    client_for(app).post("/v1/messages?beta=true", content=BODY,
                         headers={**CLAUDE_HEADERS, "x-claude-code-agent-id": "agent-7"})
    rows = [dict(r) for r in metrics.conn.execute("SELECT * FROM plan_usage")]
    assert len(rows) == 1
    row = rows[0]
    assert (row["source"], row["model"], row["tokens_in"], row["cache_read"], row["cache_write"], row["tokens_out"],
            row["agent"], row["tokens_measured"]) == ("claude-code", "claude-haiku-4-5-20251001", 12, 4000, 300, 7, 1, 1)
    assert metrics.conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0  # the plan's use is not spend
    # The same message, later imported from Claude Code's transcript, is the same row.
    transcript = home / "t.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": "2026-11-18T18:00:00Z", "isSidechain": True,
                                      "sessionId": "5f0c6c1e-session", "message": {
                                          "id": MSG_ID, "model": "claude-haiku-4-5-20251001",
                                          "usage": {"input_tokens": 12, "output_tokens": 7}}}) + "\n")
    events = transcript_events(transcript, load_salt(create=False))
    assert events[0]["id"] == row["id"] and events[0]["thread_fp"] == row["thread_fp"]
    with metrics.conn:
        assert merge_events(metrics.conn, events)["added"] == 0


def test_api_key_calls_are_spend_not_plan_usage(home):
    (home / "prices.json").write_text(json.dumps({"claude-haiku-4-5-20251001": {"input": 1.0, "output": 5.0}}))
    app, metrics = make_app(home, lambda req: sse_response())
    headers = {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": "sk-ant-api03-" + "K" * 40}
    client_for(app).post("/v1/messages", content=BODY, headers=headers)
    [row] = [dict(r) for r in metrics.conn.execute("SELECT * FROM calls")]
    assert (row["route"], row["provider"], row["tokens_in"], row["tokens_out"], row["cached_tokens"], row["local"]) == \
        ("passthrough", "anthropic", 4312, 7, 4000, 0)
    assert row["cost"] == pytest.approx((4312 * 1.0 + 7 * 5.0) / 1e6)
    assert metrics.conn.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0] == 0


@pytest.mark.sqlite
def test_the_token_never_lands_in_a_file(home):
    """Logs, metrics and the salt, after a good call, an error, a refusal and an unreachable upstream."""
    answers = iter([sse_response(), wire(529, b'{"type":"error"}')])

    def upstream(req):
        try:
            return next(answers)
        except StopIteration:
            raise httpx.ConnectError("down", request=req) from None
    app, metrics = make_app(home, upstream)
    c = client_for(app)
    c.post("/v1/messages?beta=true", content=BODY, headers=CLAUDE_HEADERS)
    c.post("/v1/messages?beta=true", content=BODY, headers=CLAUDE_HEADERS)
    assert c.post("/v1/messages", content=BODY, headers=CLAUDE_HEADERS).status_code == 502
    c.post("/v1/messages", content=BODY, headers={**CLAUDE_HEADERS, "host": "evil.example"})  # refused, logged
    metrics.conn.commit()
    files = [p for p in home.rglob("*") if p.is_file()]
    assert any(p.name == "security.jsonl" for p in files)
    for p in files:
        assert TOKEN.encode() not in p.read_bytes() and b"T0KEN" not in p.read_bytes(), p


def test_an_unreachable_upstream_says_how_to_detach(home):
    def down(req):
        raise httpx.ConnectError("[Errno 101] Network is unreachable", request=req)
    app, _ = make_app(home, down)
    r = client_for(app).post("/v1/messages", content=BODY, headers=CLAUDE_HEADERS)
    assert r.status_code == 502 and r.json()["type"] == "error"
    assert r.json()["error"]["message"] == ("trioditis could not reach https://api.anthropic.com: ConnectError. "
                                            "Detach with `unset ANTHROPIC_BASE_URL` to go direct.")


def test_a_large_body_goes_up_in_pieces_so_a_slow_line_does_not_time_out(home):
    # 1 Dec 2026: a Claude Code conversation holding 33 screenshots (~13 MB) got 502 WriteTimeout on
    # every retry. httpx gives one write the whole write timeout and sent the body as one write, so the
    # whole upload had to finish in 60 s. Each piece is its own write, so only a stalled upload times out.
    seen = {"pieces": []}

    class Recorder(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            seen["headers"] = dict(request.headers)
            async for piece in request.stream:
                seen["pieces"].append(len(piece))
                seen.setdefault("body", bytearray()).extend(piece)
            return wire(200, b'{"type": "message", "usage": {"input_tokens": 1, "output_tokens": 1}}',
                        **{"content-type": "application/json"})

    metrics = MetricsDB(home / "metrics.db")
    app = create_app(cfg(logging={"path": str(home / "logs" / "decisions.jsonl")}), transport=Recorder(),
                     metrics=metrics, budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(home / "prices.json"),
                     hardware_file=home / "hardware.json", accounts_file=home / "accounts.json")
    big = json.dumps({"model": "claude-haiku-5-5", "max_tokens": 8,
                      "messages": [{"role": "user", "content": "x" * (3 << 20)}]}).encode()
    r = client_for(app).post("/v1/messages", content=big, headers=CLAUDE_HEADERS)
    assert r.status_code == 200
    assert bytes(seen["body"]) == big
    assert len(seen["pieces"]) > 1 and max(seen["pieces"]) <= 64 << 10
    assert seen["headers"]["content-length"] == str(len(big)) and "transfer-encoding" not in seen["headers"]


def test_a_body_over_the_limit_is_refused_before_anthropic_sees_it(home):
    calls = []
    app, _ = make_app(home, lambda req: calls.append(req) or sse_response(), limits={"max_body_bytes": 100})
    chunks = iter([BODY[:60], BODY[60:] + b" " * 100])  # streamed, so no Content-Length to check first
    r = client_for(app).post("/v1/messages", content=chunks, headers=CLAUDE_HEADERS)
    assert r.status_code == 413 and r.headers["x-should-retry"] == "false"
    assert r.json() == {"type": "error", "error": {"type": "request_too_large",
                                                   "message": "request body over 100 bytes (limits.max_body_bytes)"}}
    assert calls == []


def test_count_tokens_passes_through_and_is_not_metered(home):
    seen = []
    app, metrics = make_app(home, lambda req: seen.append(req.url.path) or wire(
        200, b'{"input_tokens": 42}', **{"content-type": "application/json"}))
    r = client_for(app).post("/v1/messages/count_tokens?beta=true", content=b'{"model":"m","messages":[]}',
                             headers=CLAUDE_HEADERS)
    assert r.json() == {"input_tokens": 42} and seen == ["/v1/messages/count_tokens"]
    assert metrics.conn.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0] == 0


def test_with_a_router_key_the_gate_takes_it_in_its_own_header(home, monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = []
    app, _ = make_app(home, lambda req: seen.append(dict(req.headers)) or sse_response())
    c = client_for(app)
    r = c.post("/v1/messages", content=BODY, headers=CLAUDE_HEADERS)
    assert r.status_code == 407 and seen == [] and r.headers["x-should-retry"] == "false"
    assert r.json()["error"]["message"].startswith("missing router key")
    r = c.post("/v1/messages", content=BODY, headers={**CLAUDE_HEADERS, "x-trioditis-key": "an-old-key"})
    assert r.status_code == 407 and seen == [] and r.json()["error"]["message"].startswith("wrong router key")
    r = c.post("/v1/messages", content=BODY, headers={**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY})
    assert r.status_code == 200 and seen[0]["authorization"] == f"Bearer {TOKEN}" and "x-trioditis-key" not in seen[0]
    # The router key sent as Authorization would travel to Anthropic: refused before anything goes out.
    r = c.post("/v1/messages", content=BODY, headers={**CLAUDE_HEADERS, "authorization": f"Bearer {ROUTER_KEY}",
                                                      "x-trioditis-key": ROUTER_KEY})
    assert r.status_code == 407 and len(seen) == 1 and "X-Trioditis-Key" in r.json()["error"]["message"]


def test_a_router_key_refusal_is_never_a_401(home, monkeypatch):
    # Claude Code reads a 401 (and a 403) as its own claude.ai login failing: it refreshes the login, tries
    # again, and the VS Code chat opens its sign-in picker. After a key change that looped until VS Code was
    # closed (23 Nov 2026). A 407 is shown once as written. The header is the one HTTP requires with a 407.
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    app, _ = make_app(home, lambda req: sse_response())
    c = client_for(app)
    for headers in (CLAUDE_HEADERS, {**CLAUDE_HEADERS, "x-trioditis-key": "an-old-key"},
                    {**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY, "x-api-key": ROUTER_KEY}):
        r = c.post("/v1/messages", content=BODY, headers=headers)
        assert r.status_code == 407 and r.headers["proxy-authenticate"].startswith("x-trioditis-key")
        assert r.json()["error"]["type"] == "authentication_error" and ROUTER_KEY not in r.text
        assert "an-old-key" not in r.text


@pytest.mark.parametrize("carrier", [
    {"authorization": f"bearer {ROUTER_KEY}"},
    {"authorization": f"Bearer  {ROUTER_KEY} "},
    {"authorization": ROUTER_KEY},
    {"x-api-key": ROUTER_KEY},
    {"x-api-key": f" {ROUTER_KEY}"},
])
def test_the_router_key_never_travels_in_a_credential_header(home, monkeypatch, carrier):
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = []
    app, _ = make_app(home, lambda req: seen.append(1) or sse_response())
    r = client_for(app).post("/v1/messages", content=BODY,
                             headers={**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY, **carrier})
    assert r.status_code == 407 and seen == []
    assert f"it arrived in {next(iter(carrier))}" in r.json()["error"]["message"]
    assert ROUTER_KEY not in r.text


def test_the_router_key_is_caught_in_a_second_header_and_with_a_space_in_it(home, monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = []
    app, _ = make_app(home, lambda req: seen.append(1) or sse_response())
    twice = [(k, v) for k, v in {**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY}.items()]
    twice += [("x-api-key", "sk-ant-other"), ("x-api-key", ROUTER_KEY)]
    r = client_for(app).post("/v1/messages", content=BODY, headers=twice)
    assert r.status_code == 407 and seen == []
    spaced = "a router key with spaces, long enough to bind"
    monkeypatch.setenv("TRIODITIS_API_KEY", spaced)
    app, _ = make_app(home, lambda req: seen.append(1) or sse_response())
    r = client_for(app).post("/v1/messages", content=BODY,
                             headers={**CLAUDE_HEADERS, "x-trioditis-key": spaced, "authorization": f"Bearer {spaced}"})
    assert r.status_code == 407 and seen == []


def test_a_compressed_answer_keeps_its_content_encoding(home):
    # accept-encoding: identity is a request, not a guarantee. The bytes are relayed as they came,
    # so the header that says how to read them has to come along.
    packed = gzip.compress(b'{"type":"error","error":{"type":"overloaded_error","message":"x"}}')
    app, _ = make_app(home, lambda req: wire(529, packed, **{"content-type": "application/json",
                                                             "content-encoding": "gzip"}))
    r = client_for(app).post("/v1/messages", content=BODY, headers=CLAUDE_HEADERS)
    assert r.status_code == 529 and r.headers["content-encoding"] == "gzip"
    assert r.json()["error"]["type"] == "overloaded_error"


def test_the_upstream_must_be_https(home, monkeypatch):
    monkeypatch.setenv("TRIODITIS_GATE_UPSTREAM", "http://api.anthropic.com")
    with pytest.raises(ValueError, match="https://"):
        make_app(home, lambda req: sse_response())


def test_the_upstream_carries_no_user_or_password(home, monkeypatch):
    monkeypatch.setenv("TRIODITIS_GATE_UPSTREAM", "https://api.anthropic.com:secret@other.example")
    with pytest.raises(ValueError, match="no user or password") as e:
        make_app(home, lambda req: sse_response())
    assert "secret" not in str(e.value)


def test_health_says_the_gate_is_there(home):
    """claude-t reads this before routing: a router older than the gate answers /health but not /v1/messages."""
    app, _ = make_app(home, lambda req: sse_response())
    assert client_for(app).get("/health").json()["anthropic_gate"] is True


KEYED = {"content-type": "application/json", "anthropic-version": "2023-06-01", "x-api-key": "sk-invented"}


def answered(model: str) -> bytes:
    return json.dumps({"id": "msg_x", "type": "message", "role": "assistant", "model": model, "content": [],
                       "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}).encode()


@pytest.mark.parametrize("prices, returned, cost", [
    ({"big": {"input": 3, "output": 15}}, "claude-x-1", 3.0),                       # under the config's name
    ({"big": {"input": 3, "output": 15}}, "claude-x-1-20260101", 3.0),              # the answer's id carries a date
    ({"claude-x-1": {"input": 4, "output": 15}}, "claude-x-1-20260101", 4.0),       # under the undated id
    ({"big": {"input": 3, "output": 15}, "big-too": {"input": 9, "output": 9}}, "claude-x-1", 9.0),  # the dearer one
    ({"claude-x-1": {"input": 1, "output": 1}, "big": {"input": 9, "output": 9}}, "claude-x-1", 1.0),  # exact id, as before
    ({"small": {"input": 9, "output": 9}}, "claude-x-1", None),                     # a local model's price is not it
    ({"big": {"input": 3, "output": 15}}, "claude-y-1", None),
])
def test_a_key_call_is_priced_by_the_name_in_the_config_too(home, prices, returned, cost):
    (home / "prices.json").write_text(json.dumps(prices))
    handler = lambda request: wire(200, answered(returned), **{"content-type": "application/json"})  # noqa: E731
    models = {"big": {"provider": "cloud", "id": "claude-x-1"}, "big-too": {"provider": "cloud", "id": "claude-x-1"},
              "small": {"provider": "local", "id": "claude-x-1"}}
    app, metrics = make_app(home, handler, models=models, routes={"code": {"models": ["big"]}}, default_route="code")
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    row = metrics.conn.execute("SELECT cost, unpriced FROM calls").fetchone()
    assert (row[0], row[1]) == (cost, int(cost is None))


def test_a_key_call_priced_by_name_counts_no_less_than_an_unpriced_one_did(home, monkeypatch):
    (home / "prices.json").write_text('{"big": {"input": 0.001, "output": 0}}')
    monkeypatch.setattr(BudgetGuard, "caps", property(lambda self: BudgetCaps(assume_unpriced_usd=0.5)))
    handler = lambda request: wire(200, answered("claude-x-1"), **{"content-type": "application/json"})  # noqa: E731
    app, metrics = make_app(home, handler, models={"big": {"provider": "cloud", "id": "claude-x-1"}},
                            routes={"code": {"models": ["big"]}}, default_route="code")
    client_for(app).post("/v1/messages", content=BODY, headers=KEYED)
    assert metrics.conn.execute("SELECT cost FROM calls").fetchone()[0] == 0.5


def test_a_paid_call_whose_connection_fails_to_close_is_still_counted(home, monkeypatch):
    async def fails(resp):
        raise RuntimeError("closing failed")

    monkeypatch.setattr("trioditis.gate.close_response", fails)
    app, metrics = make_app(home, lambda r: sse_response())
    headers = {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": "sk-ant-api03-" + "K" * 40}
    with contextlib.suppress(RuntimeError):
        client_for(app).post("/v1/messages", content=BODY, headers=headers)
    assert [tuple(r) for r in metrics.conn.execute("SELECT route, tokens_in FROM calls")] == [("passthrough", 4312)]


def test_an_outage_that_starts_with_a_claude_code_call_is_named_in_the_servers_log(home, capsys):
    headers = {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": "sk-ant-api03-" + "K" * 40}
    app, metrics = make_app(home, lambda r: sse_response())
    with client_for(app) as client:
        metrics.conn.execute("ALTER TABLE calls RENAME TO calls_away")  # every write fails, on SQLite and on Postgres
        for _ in range(2):
            assert client.post("/v1/messages", content=BODY, headers=headers).status_code == 200
        assert capsys.readouterr().err.count("warning: could not write") == 1
        metrics.conn.execute("ALTER TABLE calls_away RENAME TO calls")
        assert client.post("/v1/messages", content=BODY, headers=headers).status_code == 200
        assert "is written again" in capsys.readouterr().err
