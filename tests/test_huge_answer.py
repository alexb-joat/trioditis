# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A provider's answer that is read whole before it is passed on has a limit, so one answer cannot use up the memory."""
from __future__ import annotations

import gzip
import json

import httpx
import pytest

from tests.test_caps_with_retries import ANSWER, JSON, SSE, Setup, event
from trioditis import app as router_app

LIMIT = 100_000
BIG = json.dumps({"choices": [{"index": 0, "finish_reason": "stop",
                               "message": {"role": "assistant", "content": "a" * (3 * LIMIT)}}]}).encode()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)
    monkeypatch.setattr(router_app, "MAX_ANSWER_BYTES", LIMIT, raising=False)


class Pieces(httpx.AsyncByteStream):
    """A body that arrives piece by piece and is not read before the router asks for it."""

    def __init__(self, data: bytes, size: int = 4096):
        self.data, self.size, self.given = data, size, 0

    async def __aiter__(self):
        for start in range(0, len(self.data), self.size):
            self.given = start + self.size
            yield self.data[start:start + self.size]


def unread(data: bytes, headers: dict, status: int = 200):
    return lambda req: httpx.Response(status, stream=Pieces(data), headers=headers)


@pytest.mark.parametrize("headers", [JSON, JSON | {"content-encoding": "gzip"}])
def test_an_answer_over_the_limit_goes_to_the_next_model_and_is_counted(tmp_path, headers):
    data = gzip.compress(BIG) if "content-encoding" in headers else BIG
    s = Setup(tmp_path, {"first": unread(data, headers), "second": httpx.Response(200, json=ANSWER)}, daily=5.0)
    r = s.ask()
    assert r.status_code == 200 and s.asked == ["first", "second"]
    assert r.headers["X-Trioditis-Model"] == "second"
    assert s.spent() > 0.5  # the provider did the work: its estimate counts


def test_the_rest_of_an_oversized_answer_is_not_read(tmp_path):
    body = Pieces(BIG)
    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=body, headers=JSON),
                         "second": httpx.Response(200, json=ANSWER)}, daily=5.0)
    assert s.ask().status_code == 200
    assert body.given <= LIMIT + body.size


@pytest.mark.parametrize("status", [200, 404, 400])
def test_the_client_is_told_why_when_no_model_answers_within_the_limit(tmp_path, status):
    big = unread(BIG, JSON, status)
    s = Setup(tmp_path, {"first": big, "second": big}, daily=5.0)
    r = s.ask(stream=status == 400)  # a refused stream is read whole to look for `stream_options`
    if status == 404:  # retried without reading the body
        assert r.status_code == 502
    else:
        assert r.status_code == 502 and "over the 64 MiB limit" in r.json()["error"]["message"]


@pytest.mark.parametrize("encoding", ["gzip, gzip", "br", "zstd"])
@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_packed_in_a_way_that_was_not_asked_for_is_refused_unread(tmp_path, encoding, stream):
    body = Pieces(b"never read")
    headers = (SSE if stream else JSON) | {"content-encoding": encoding}
    s = Setup(tmp_path, {"first": lambda req: httpx.Response(200, stream=body, headers=headers),
                         "second": httpx.Response(200, content=event(**ANSWER) + b"data: [DONE]\n\n", headers=SSE)
                         if stream else httpx.Response(200, json=ANSWER)}, daily=5.0)
    r = s.ask(stream=stream)
    assert r.status_code == 200 and s.asked == ["first", "second"] and body.given == 0


def test_providers_are_asked_only_for_the_packings_that_can_be_unpacked_in_pieces(tmp_path):
    asked = []

    def answer(req):
        asked.append(req.headers["accept-encoding"])
        return httpx.Response(200, json=ANSWER)

    Setup(tmp_path, {"first": answer}).ask()
    assert asked == ["gzip, deflate"]
