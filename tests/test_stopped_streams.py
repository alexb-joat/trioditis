# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a routed cloud stream that ends unfinished counts toward the spending caps. Prices and texts are invented."""
from __future__ import annotations

import json
import os

import httpx
import pytest

from tests.test_trioditis import body, cfg, make_client
from trioditis_metrics import MetricsDB, Prices


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")


def event(**delta) -> bytes:
    return b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n"


def broken_off(tmp_path, events: list[bytes], while_running=lambda: None, **fields) -> dict:
    """The row of a stream that sends `events` and then loses its connection."""
    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            for e in events:
                yield e
            while_running()
            raise httpx.ReadError("connection lost")

    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"big": {"input": 0, "output": 10}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    client = make_client(lambda req: httpx.Response(200, stream=Cut(), headers={"content-type": "text/event-stream"}),
                         cfg(), metrics=metrics, prices=Prices(prices))
    r = client.post("/v1/chat/completions", json=body("hi", stream=True, **fields) | {"model": "big"})
    assert r.status_code == 200, r.text
    return metrics.recent(1)[0]


@pytest.mark.parametrize("fields, tokens", [
    ({}, 20_000), ({"reasoning": {"max_tokens": 2000}}, 20_000),
    ({"max_tokens": 100_000}, 20_000), ({"max_tokens": 3000}, 3000), ({"max_completion_tokens": 3000, "n": 2}, 6000),
], ids=["no limit", "only a thinking budget", "a high limit", "a low limit", "two answers"])
def test_without_an_output_limit_all_that_was_streamed_counts(tmp_path, fields, tokens):
    row = broken_off(tmp_path, [event(content="x" * 4000)] * 10, **fields)
    assert row["cost"] == pytest.approx(tokens * 10 / 1e6) and row["estimated"]


SECRET_THINKING = event(reasoning_details=[{"type": "reasoning.encrypted", "data": "A" * 24_000}])


@pytest.mark.parametrize("after", [[SECRET_THINKING], [b": KEEP-ALIVE\n\n"] * 1500 + [event(content="")]],
                         ids=["encrypted thinking", "keep-alive comments"])
def test_text_counts_however_much_that_is_no_text_follows_it(tmp_path, after):
    row = broken_off(tmp_path, [event(content="x" * 4000)] * 10 + after, max_tokens=100_000)
    assert row["cost"] == pytest.approx(20_000 * 10 / 1e6)


def test_text_counts_once_however_much_that_is_no_text_comes_before_it(tmp_path):
    row = broken_off(tmp_path, [SECRET_THINKING] * 4 + [event(content="x" * 4000)] * 5, max_tokens=100_000)
    assert row["cost"] == pytest.approx(10_000 * 10 / 1e6)


def tokens(stream: bytes, size: int | None = None) -> int:
    """What `stream` counts when it comes in chunks of `size` bytes."""
    from trioditis.app import _Tail
    tail = _Tail()
    for at in range(0, len(stream), size or len(stream) or 1):
        tail.add(stream[at:at + (size or len(stream))])
    assert tail.streamed_tokens() == tail.streamed_tokens()  # asking changes nothing
    return tail.streamed_tokens()


MIXED = (event(role="assistant", content="") + b": ping\n\n"
         + b"data: " + json.dumps({"choices": [{"delta": {"content": "Привет, мир \u2028 1234 "}}]},
                                  ensure_ascii=False).encode() + b"\r\n\r\n"
         + event(reasoning="think", reasoning_content="think")
         + event(tool_calls=[{"index": 0, "function": {"arguments": '{"a": "\u4f60\u597d"}'}}])
         + b"data: [DONE]\n\n") * 200


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 1000, 16_384, 50_000])
def test_where_the_chunks_are_cut_changes_nothing(size):
    from trioditis.router import token_weight
    weight = sum(map(token_weight, ("Привет, мир \u2028 1234 ", "think", '{"a": "\u4f60\u597d"}'))) * 200
    assert tokens(MIXED, size) == tokens(MIXED) == -(-weight // 10)


@pytest.mark.parametrize("text", ["x" * 4000, "Привет " * 500, 'a "quoted" line\n' * 200, "7" * 3000],
                         ids=["letters", "Russian", "escapes", "digits"])
@pytest.mark.parametrize("ascii_only", [True, False])
def test_an_event_cut_in_two_counts_the_text_that_came(text, ascii_only):
    from trioditis.router import token_weight
    whole = event(content="hi")
    last = b"data: " + json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=ascii_only).encode()
    for cut in range(len(last) // 2, len(last) // 2 + 13):  # also inside an escape and inside a character
        came = text[:len(json.loads(last[6:cut].decode("utf-8", "ignore").rsplit("\\", 1)[0] + '"}}]}')
                        ["choices"][0]["delta"]["content"])]
        assert tokens(whole + last[:cut]) >= token_weight(came) // 10
    assert tokens(whole + last) >= token_weight(text) // 10  # only its line end is missing


@pytest.mark.parametrize("space", [" " * 400, "\u00a0" * 400], ids=["spaces", "no-break spaces"])
def test_spaces_at_the_end_of_a_cut_event_count(space):
    from trioditis.router import token_weight
    last = b"data: " + json.dumps({"choices": [{"delta": {"content": "word" + space}}]}, ensure_ascii=False).encode()
    came = last[:last.index(b'"}}]}')]
    assert tokens(event(content="abcd") + came) == 2 + token_weight("word" + space) // 10
    assert tokens(event(content="abcd") + came + b"\r\n\r\n") == 2 + token_weight("word" + space) // 10


def test_a_cut_event_without_text_counts_none():
    assert tokens(event(content="abcd") + SECRET_THINKING[:20_000]) == 2
    assert tokens(event(content="abcd") + b'data: {"choices": [{"delta": {"con') == 2


def test_a_line_too_long_to_keep_counts_whole_and_is_not_held(monkeypatch):
    import trioditis.app as app
    monkeypatch.setattr(app, "TAIL_EVENT_MAX", 100_000)
    tail = app._Tail()
    tail.add(event(content="abcd"))
    line = event(content="x" * 500_000)
    for at in range(0, len(line), 5000):
        tail.add(line[at:at + 5000])
        assert len(tail.data) < 100_000 + app.TAIL_BYTES + 5000 + 100
    tail.add(event(content="abcd"))
    assert 250_004 <= tail.streamed_tokens() <= 250_300


@pytest.mark.parametrize("text, cost", [('{"big": {"input": 0, "output": 10},}', 0.2), ('{}', 1.0)],
                         ids=["a mistake: the last good price", "no price any more: the estimate stands"])
def test_a_price_lost_while_the_stream_runs_never_leaves_it_without_a_cost(tmp_path, text, cost):
    def save():
        (tmp_path / "prices.json").write_text(text)
        os.utime(tmp_path / "prices.json", (1, 1))
    row = broken_off(tmp_path, [event(content="x" * 4000)] * 10, while_running=save, max_tokens=100_000)
    assert row["cost"] == pytest.approx(cost) and row["estimated"] and not row["unpriced"]
