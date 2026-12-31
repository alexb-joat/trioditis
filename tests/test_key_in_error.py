# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A provider's error text that repeats a configured key: the key reaches neither the client nor a file."""

from __future__ import annotations

import logging

import httpx
import pytest

from tests.test_caps_with_retries import SSE, Setup, _env, event  # noqa: F401 (_env: the keys, for every test here)
from tests.test_trioditis import body

SENT, OTHER = "sk-invented-sent-0123456789", "sk-invented-admin-9876543210"


@pytest.fixture(autouse=True)
def keys(monkeypatch, _env):  # noqa: F811
    monkeypatch.setenv("CLOUD_KEY", SENT)


def ask(tmp_path, answer: httpx.Response, stream: bool, caplog, **settings):
    setup = Setup(tmp_path, {"first": answer, "second": answer}, **settings)
    with caplog.at_level(logging.DEBUG), setup.client as client:
        r = client.post("/v1/chat/completions", json=body("hi", model="first", stream=stream, max_tokens=1000))
    written = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    for secret in (SENT, OTHER):
        assert secret.encode() not in written and secret not in caplog.text
    return r


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("content, kind", [
    (b'{"error": {"message": "bad request for key ' + SENT.encode() + b'"}}', "application/json"),
    (b"bad request for key " + SENT.encode(), "text/plain"),
    (b"x" * 490 + SENT.encode(), "text/plain"),  # over the 500-byte cut: half a key must not be left
])
def test_a_refusal_that_repeats_the_key(tmp_path, caplog, stream, content, kind):
    r = ask(tmp_path, httpx.Response(400, content=content, headers={"content-type": kind}), stream, caplog)
    assert r.status_code == 400
    assert SENT[:8] not in r.text
    if content.startswith((b"{", b"bad")):
        assert "bad request for key [key removed]" in r.text


def test_an_error_event_in_a_stream_that_repeats_the_key(tmp_path, caplog):
    answer = httpx.Response(200, content=event(error={"message": f"key {SENT} expired"}), headers=SSE)
    r = ask(tmp_path, answer, True, caplog)
    assert SENT not in r.text
    assert "key [key removed] expired" in r.text
