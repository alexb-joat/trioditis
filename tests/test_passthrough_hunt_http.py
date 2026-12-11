# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Bug hunt, passthrough area, part two: statuses, connection errors, headers, framing, queries.

Items 3, 4, 5, 7 and 9 of the round plan; the helpers are in test_passthrough_hunt.py."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_gate import BODY, CLAUDE_HEADERS, Chunks, make_app
from tests.test_passthrough_hunt import api_rows, drive, rows, run, scope_for


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


def _answer(status=200, body=b"{}", ctype="application/json", **extra):
    return httpx.Response(status, headers={"content-type": ctype, **extra}, stream=Chunks([body]))


ERR_JSON = b'{"type":"error","error":{"type":"rate_limit_error","message":"Number of request tokens has exceeded"}}'
HTML = b"<html><body><h1>502 Bad Gateway</h1></body></html>"


# ---------------------------------------------------------------- 3. upstream statuses

@pytest.mark.parametrize("status,body,ctype,extra", [
    (400, ERR_JSON, "application/json", {}),
    (401, ERR_JSON, "application/json", {"x-should-retry": "false"}),
    (403, b"", "application/json", {}),
    (404, ERR_JSON, "application/json", {}),
    (413, ERR_JSON, "application/json", {}),
    (429, ERR_JSON, "application/json", {"retry-after": "17", "anthropic-ratelimit-requests-remaining": "0"}),
    (500, ERR_JSON, "application/json", {}),
    (502, HTML, "text/html", {}),
    (503, b"", "text/plain", {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}),
    (529, ERR_JSON, "application/json", {"x-should-retry": "true"}),
])
@pytest.mark.parametrize("credential", ["plan", "api_key"])
def test_an_upstream_failure_reaches_the_client_as_it_was_and_is_metered_by_who_pays(home, status, body, ctype,
                                                                                     extra, credential):
    """Item 3."""
    app, metrics = make_app(home, lambda request: _answer(status, body, ctype, **{"request-id": "req_9", **extra}))
    headers = CLAUDE_HEADERS
    if credential == "api_key":
        headers = {k: v for k, v in CLAUDE_HEADERS.items() if k != "authorization"} | {"x-api-key": "sk-ant-api03-" + "k" * 20}
    call = run(drive(app, headers=headers))
    assert call.error is None
    assert call.status == status and b"".join(call.chunks) == body
    got = {k.decode(): v.decode() for k, v in call.headers}
    for k, v in {"request-id": "req_9", "content-type": ctype, **extra}.items():
        assert got[k] == v, k
    assert rows(metrics) == []                              # no plan row for a failure
    if credential == "api_key":
        r = api_rows(metrics)
        assert len(r) == 1 and r[0]["status"] == status and r[0]["route"] == "passthrough"
    else:
        assert api_rows(metrics) == []


# ---------------------------------------------------------------- 4. connection errors before any byte

@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"),
                                 httpx.PoolTimeout("t"), httpx.WriteError("w"), httpx.WriteTimeout("t"),
                                 httpx.RemoteProtocolError("server disconnected without sending a response"),
                                 httpx.UnsupportedProtocol("x"), httpx.TooManyRedirects("x"),
                                 httpx.ProxyError("p"), httpx.LocalProtocolError("bad header")])
def test_an_upstream_that_cannot_be_reached_is_a_502_in_anthropics_shape(home, exc):
    """Item 4."""
    def down(request):
        raise exc
    app, _ = make_app(home, down)
    call = run(drive(app))
    assert call.error is None and call.status == 502
    data = json.loads(b"".join(call.chunks))
    assert data["type"] == "error" and type(exc).__name__ in data["error"]["message"]


@pytest.mark.parametrize("query", [b"", b"beta=true", b"a=%C3%A9", b"a=b&a=c", b"%", b"a=%zz", b"a=" + b"x" * 10_000,
                                   b"?", b"&&&", b"=", b"a=b%20c", b"a=%00", b"a=%2F%2e%2e"])
def test_the_query_goes_up_as_sent(home, query):
    """Item 9: the query string is relayed byte for byte, escapes included, and never a 5xx.
    (Raw high bytes, NUL or a space in the query reach the app only when a test drives it directly:
    uvicorn answers those 400 itself, checked on a real server on 8 Dec 2026, so they are not tried here.)"""
    seen = []

    def upstream(request):
        seen.append(request.url.raw_path)
        return _answer()
    app, _ = make_app(home, upstream)
    call = run(drive(app, scope=scope_for(CLAUDE_HEADERS, query=query)))
    assert call.error is None and call.status == 200, (call.status, call.error)
    assert seen[0].partition(b"?")[2] == query


# ---------------------------------------------------------------- 5. headers

def test_repeated_headers_go_up_and_come_back_as_repeated_headers(home):
    """Item 5."""
    seen = {}

    def upstream(request):
        seen["beta"] = request.headers.get_list("anthropic-beta")
        seen["cookie"] = request.headers.get_list("cookie")
        seen["all"] = [k.lower().decode() for k, _ in request.headers.raw]
        return httpx.Response(200, headers=[("content-type", "application/json"), ("set-cookie", "a=1; Path=/"),
                                            ("set-cookie", "b=2"), ("x-two", "1"), ("x-two", "2"),
                                            ("connection", "close"), ("keep-alive", "timeout=5"),
                                            ("proxy-authenticate", "x")], stream=Chunks([b"{}"]))
    app, _ = make_app(home, upstream)
    sent = [(k, v) for k, v in CLAUDE_HEADERS.items() if k != "anthropic-beta"]
    sent += [("anthropic-beta", "a-2025"), ("anthropic-beta", "b-2025"), ("cookie", "s=1"),
             ("expect", "100-continue"), ("connection", "keep-alive"), ("te", "trailers"), ("host", "127.0.0.1:8787")]
    scope = scope_for({})
    scope["headers"] = [(k.encode(), v.encode()) for k, v in sent]
    call = run(drive(app, scope=scope))
    assert call.error is None and call.status == 200
    assert seen["beta"] == ["a-2025", "b-2025"] and seen["cookie"] == ["s=1"]
    assert "te" not in seen["all"] and "expect" in seen["all"]  # (httpx writes its own Connection: keep-alive)
    back = [(k.decode(), v.decode()) for k, v in call.headers]
    assert [v for k, v in back if k == "set-cookie"] == ["a=1; Path=/", "b=2"]
    assert [v for k, v in back if k == "x-two"] == ["1", "2"]
    assert not [k for k, _ in back if k in ("connection", "keep-alive", "proxy-authenticate")]


@pytest.mark.parametrize("value", ["", " ", "x" * 70_000, "caf\xe9", "\xff\xfe", "a\tb"])
def test_odd_header_values_do_not_break_the_call(home, value):
    """Item 5: an empty, huge, latin-1 or tab-carrying header value goes up as sent or the call fails cleanly."""
    seen = []
    app, _ = make_app(home, lambda request: seen.append(request.headers.get("x-odd")) or _answer())
    call = run(drive(app, headers={**CLAUDE_HEADERS, "x-odd": value}))
    assert call.error is None and call.status in (200, 502), (call.status, call.error)
    if call.status == 200:
        assert seen[0] in (value, value.strip())


# ---------------------------------------------------------------- 7. large bodies and framing

def test_a_body_at_the_limit_goes_up_and_one_byte_over_is_refused(home):
    """Item 7."""
    seen = []
    app, _ = make_app(home, lambda request: seen.append(request.content) or _answer(), limits={"max_body_bytes": len(BODY)})
    assert run(drive(app)).status == 200 and seen == [BODY]
    assert run(drive(app, body=BODY + b" ")).status == 413 and len(seen) == 1
    # the same, streamed with no Content-Length
    assert run(drive(app, chunks_of_body=[BODY[:10], BODY[10:] + b" "])).status == 413 and len(seen) == 1


def test_a_refusal_for_size_on_the_gate_is_in_anthropics_shape(home):
    """Item 7: Claude Code reads `{"type":"error","error":{...}}` and x-should-retry; the router's own OpenAI-shaped
    error has neither. The 413 after reading (RawReader) already uses Anthropic's shape."""
    app, _ = make_app(home, lambda request: pytest.fail("must not go upstream"), limits={"max_body_bytes": 100})
    call = run(drive(app, headers={**CLAUDE_HEADERS, "content-length": "5000"}))
    assert call.status == 413
    data = json.loads(b"".join(call.chunks))
    assert data["type"] == "error" and data["error"]["type"] == "request_too_large", data
    assert {k.decode(): v.decode() for k, v in call.headers}.get("x-should-retry") == "false"


def test_a_wrong_content_type_on_the_gate_is_in_anthropics_shape(home):
    """Item 7."""
    app, _ = make_app(home, lambda request: pytest.fail("must not go upstream"))
    call = run(drive(app, headers={**CLAUDE_HEADERS, "content-type": "text/plain"}))
    assert call.status == 415
    data = json.loads(b"".join(call.chunks))
    assert data["type"] == "error" and data["error"]["type"] == "invalid_request_error", data  # docs/compatibility.md
    assert {k.decode(): v.decode() for k, v in call.headers}.get("x-should-retry") == "false"


@pytest.mark.parametrize("length", ["-1", "+5", " 5", "1e3", "0x10", "99999999999999999999999"])
def test_a_malformed_content_length_is_a_4xx_not_a_500(home, length):
    """Item 7. (`str.isdigit()` accepts a superscript two that `int()` rejects, but uvicorn answers that
    400 itself and never passes it on: checked on a real server on 8 Dec 2026.)"""
    app, _ = make_app(home, lambda request: _answer())
    call = run(drive(app, headers={**CLAUDE_HEADERS, "content-length": length}))
    assert call.error is None and call.status < 500, (call.status, call.error)


def test_an_empty_body_goes_up_as_an_empty_body(home):
    """Item 7."""
    seen = []
    app, _ = make_app(home, lambda request: seen.append((request.content, request.headers["content-length"])) or
                      _answer(400, ERR_JSON))
    call = run(drive(app, body=b""))
    assert call.status == 400 and seen == [(b"", "0")]


@pytest.mark.parametrize("ctype", ["application/json", "Application/JSON", "application/json; charset=utf-8",
                                   "application/json;charset=", "application/json ;x"])
def test_content_types_that_are_json_are_accepted(home, ctype):
    """Item 7."""
    app, _ = make_app(home, lambda request: _answer())
    assert run(drive(app, headers={**CLAUDE_HEADERS, "content-type": ctype})).status == 200
