# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Bug hunt, passthrough area, part three: the Meter, the router-key check, concurrency, session headers.

Items 6, 8, 10 and 11 of the round plan; the helpers are in test_passthrough_hunt.py."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.test_gate import BODY, CLAUDE_HEADERS, ROUTER_KEY, SSE, make_app
from tests.test_passthrough_hunt import Breaks, drive, rows, run, scope_for
from trioditis import gate
from trioditis.gate import METER_JSON_MAX, METER_LINE_MAX, Meter, _carries

STREAM = b"".join(SSE)
WHOLE = {"input_tokens": 12, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 4000, "output_tokens": 7}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


def metered(chunks, ctype="text/event-stream") -> Meter:
    m = Meter(ctype)
    for c in chunks:
        m.feed(c)
    m.finish()
    return m


def split_at(data: bytes, cuts) -> list[bytes]:
    points = sorted({0, len(data), *[c % (len(data) + 1) for c in cuts]})
    return [data[a:b] for a, b in zip(points, points[1:], strict=False)]


# ---------------------------------------------------------------- 8. the Meter

@settings(max_examples=200, deadline=None)
@given(cuts=st.lists(st.integers(0, 10_000), max_size=15), crlf=st.booleans())
def test_the_usage_does_not_depend_on_where_the_stream_is_cut(cuts, crlf):
    """Item 8: the answer arrives in whatever pieces the network makes; the counts are the same."""
    data = STREAM.replace(b"\n", b"\r\n") if crlf else STREAM
    m = metered(split_at(data, cuts))
    assert m.usage == WHOLE and m.message_id == "msg_01ABCdefGHIjkl" and m.model == "claude-haiku-4-5-20251001"


@settings(max_examples=200, deadline=None)
@given(cuts=st.lists(st.integers(0, 1000), max_size=8))
def test_a_non_streamed_answer_is_metered_whatever_its_pieces(cuts):
    """Item 8."""
    answer = json.dumps({"id": "msg_01XYZ", "type": "message", "model": "claude-haiku-4-5",
                         "usage": {"input_tokens": 3, "output_tokens": 9}}).encode()
    m = metered(split_at(answer, cuts), "application/json; charset=utf-8")
    assert m.usage == {"input_tokens": 3, "output_tokens": 9} and m.message_id == "msg_01XYZ"


@settings(max_examples=200, deadline=None)
@given(chunks=st.lists(st.binary(max_size=300), max_size=10), ctype=st.sampled_from(
    ["text/event-stream", "application/json", "text/html", ""]))
def test_whatever_arrives_the_meter_never_raises_and_counts_stay_plain_numbers(chunks, ctype):
    """Item 8."""
    m = metered(chunks, ctype)
    assert all(type(v) is int and 0 <= v < 10**10 for v in m.usage.values())


@pytest.mark.parametrize("bad", [True, False, -1, 1.5, 1e30, "7", None, [7], {"n": 7}, 10**10, 2**70])
def test_a_count_that_is_not_a_plain_number_is_ignored(bad):
    """Item 8: bool is an int in Python, and a JSON float or a huge number is not a token count."""
    event = {"type": "message_start", "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": bad, "output_tokens": 5}}}
    m = metered([b"data: " + json.dumps(event).encode() + b"\n"])
    assert m.usage == {"output_tokens": 5}


def test_a_count_never_goes_down_within_a_stream():
    """Item 8."""
    lines = [{"type": "message_start", "message": {"id": "msg_1", "model": "m", "usage": {"output_tokens": 9}}},
             {"type": "message_delta", "usage": {"output_tokens": 4}}]
    m = metered([b"data: " + json.dumps(e).encode() + b"\n" for e in lines])
    assert m.usage == {"output_tokens": 9}


def test_an_outsized_line_is_dropped_and_the_meter_keeps_its_memory_bounded():
    """Item 8: a 3 MB event (a big tool input) passes through unparsed; the lines after it are still counted."""
    big = b"data: " + b"x" * (3 << 20) + b"\n"
    tail = b'data: {"type":"message_delta","usage":{"output_tokens":42}}\n'
    m = Meter("text/event-stream")
    held = 0
    for data in (big, tail):
        for i in range(0, len(data), 64 << 10):
            m.feed(data[i:i + (64 << 10)])
            held = max(held, len(m._buf))
    m.finish()
    assert m.usage == {"output_tokens": 42}
    assert held <= METER_LINE_MAX + (64 << 10)


def test_a_json_answer_over_the_cap_is_passed_unmetered_and_unheld():
    """Item 8: a non-streamed answer past METER_JSON_MAX is not kept in memory beyond the cap plus one piece."""
    m = Meter("application/json")
    held = 0
    for _ in range((METER_JSON_MAX >> 16) * 3):
        m.feed(b" " * (64 << 10))
        held = max(held, len(m._buf))
    m.finish()
    assert held <= METER_JSON_MAX + (64 << 10) and m.usage == {}


def test_a_stream_split_between_a_data_line_and_its_newline_is_still_counted():
    """Item 8."""
    line = b'data: {"type":"message_delta","usage":{"output_tokens":5}}'
    m = metered([line[:20], line[20:], b"\n"])
    assert m.usage == {"output_tokens": 5}


@pytest.mark.parametrize("line", [
    b'data:{"type":"message_delta","usage":{"output_tokens":5}}\n',                 # no space after the colon
    b'data:   {"type":"message_delta","usage":{"output_tokens":5}}  \r\n',          # padding and CRLF
])
def test_data_lines_in_the_spellings_of_the_event_stream_format_are_counted(line):
    """Item 8."""
    assert metered([line]).usage == {"output_tokens": 5}


# ---------------------------------------------------------------- 6. the router key

KEYS = st.text(alphabet=st.characters(min_codepoint=0x21, max_codepoint=0x7e), min_size=8, max_size=40)
SPACES = st.sampled_from([" ", "  ", "\t", " \t ", "\xa0", "\x1f", "\x85"])
SCHEMES = st.sampled_from(["Bearer", "bearer", "BEARER", "Basic", "Token", "x"])


@settings(max_examples=300, deadline=None)
@given(key=KEYS, scheme=SCHEMES, before=SPACES, between=SPACES, after=SPACES, use_scheme=st.booleans())
def test_a_credential_that_carries_the_key_as_a_word_is_caught(key, scheme, before, between, after, use_scheme):
    """Item 6: whatever the spacing, a value that holds the key as a word is caught before it goes upstream."""
    value = (before + (scheme + between if use_scheme else "") + key + after)
    assert _carries(value, key), repr(value)


@settings(max_examples=300, deadline=None)
@given(key=KEYS, other=KEYS, scheme=SCHEMES)
def test_a_credential_that_is_not_the_key_is_never_refused(key, other, scheme):
    """Item 6: no false alarm for another token, even one that shares a prefix or suffix with the key."""
    if key in other.split() or other == key:
        return
    for token in (other, other + key[:3], key[3:] + other):
        if token == key:
            continue
        assert not _carries(f"{scheme} {token}", key), repr(token)


@pytest.mark.parametrize("sep", ["\t", "\xa0", "\x1f"])
def test_the_key_after_an_odd_separator_never_reaches_anthropic(home, monkeypatch, sep):
    """Item 6, through the app."""
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = []
    app, _ = make_app(home, lambda req: seen.append(1) or httpx.Response(200, headers={"content-type": "application/json"}))
    headers = {**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY, "authorization": f"Bearer{sep}{ROUTER_KEY}"}
    call = run(drive(app, headers=headers))
    assert call.status == 407 and seen == []


def test_the_router_key_header_is_stripped_in_any_case_and_any_repeat(home, monkeypatch):
    """Item 6."""
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    seen = {}

    def upstream(request):
        seen["names"] = [k.decode().lower() for k, _ in request.headers.raw]
        seen["values"] = [v.decode() for _, v in request.headers.raw]
        return httpx.Response(200, headers={"content-type": "application/json"})
    app, _ = make_app(home, upstream)
    scope = scope_for({**CLAUDE_HEADERS, "x-trioditis-key": ROUTER_KEY})
    scope["headers"] += [(b"x-trioditis-key", ROUTER_KEY.encode()), (b"x-trioditis-future", b"1")]
    call = run(drive(app, scope=scope))
    assert call.status == 200
    assert not [n for n in seen["names"] if n.startswith("x-trioditis")] and ROUTER_KEY not in seen["values"]


# ---------------------------------------------------------------- 10. concurrency

def test_fifty_calls_at_once_each_get_their_own_answer_and_row(home):
    """Item 10: no cross-talk between calls, one row each, every upstream response closed."""
    streams = []

    def upstream(request):
        n = json.loads(request.content)["n"]
        event = (b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_' + f"{n:04d}".encode()
                 + b'","model":"claude-haiku-4-5","usage":{"input_tokens":' + str(n + 1).encode()
                 + b',"output_tokens":1}}}\n\n')
        delta = (b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":'
                 + str(n + 2).encode() + b'}}\n\n')

        class Pieces(Breaks):
            async def __aiter__(self):
                for c in self.chunks:
                    await asyncio.sleep(0)   # let the other calls run between pieces
                    yield c
        stream = Pieces([event, delta], None)
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream", "x-n": str(n)}, stream=stream)

    async def go():
        app, metrics = make_app(home, upstream)
        calls = await asyncio.gather(*[drive(app, body=json.dumps({"n": n, "stream": True}).encode()) for n in range(50)])
        return calls, metrics
    calls, metrics = asyncio.run(go())
    for n, call in enumerate(calls):
        assert call.error is None and call.status == 200
        assert {k.decode(): v.decode() for k, v in call.headers}["x-n"] == str(n)
        assert f"msg_{n:04d}".encode() in b"".join(call.chunks)
    r = rows(metrics)
    assert len(r) == 50 and sorted(x["tokens_in"] for x in r) == list(range(1, 51))
    assert {x["tokens_out"] for x in r} == set(range(2, 52))
    assert all(s.closed for s in streams)


# ---------------------------------------------------------------- 11. session and caller headers

@pytest.mark.parametrize("sid", ["", " ", "x" * 1000, "caf\xe9", "a\tb", "\x7f", "\x01\x02", "../../etc/passwd", "' OR 1=1 --"])
@pytest.mark.parametrize("client", ["", "UPPER", "a b", "x" * 300, "caf\xe9", "ok-name"])
def test_odd_session_and_client_headers_never_break_the_call_or_get_stored_raw(home, sid, client):
    """Item 11."""
    from tests.test_gate import sse_response
    app, metrics = make_app(home, lambda req: sse_response())
    call = run(drive(app, headers={**CLAUDE_HEADERS, "x-claude-code-session-id": sid, "x-trioditis-client": client}))
    assert call.error is None and call.status == 200 and b"".join(call.chunks) == STREAM
    r = rows(metrics)
    assert len(r) == 1
    stored = json.dumps(r[0])
    assert (sid.strip() == "" or sid not in stored) and gate.ROUTER_KEY_HEADER not in stored
    assert len(r[0]["source"] or "") <= 200
    assert BODY  # (the body is never stored; see test_the_token_never_lands_in_a_file)
