# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The fields that the OpenAI-style door drops, sent to /v1/messages. That door is metered, not capped: the body goes up
as sent, so what has to hold is the count. A request with several billed attempts lists them in `usage.iterations`, and
its top-level usage is one of them only. Every key, id and number here is invented."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_gate import KEYED, client_for, home, make_app  # noqa: F401 -- home is a fixture

PRICES = {"cheap": {"input": 1, "output": 1}, "dear": {"input": 10, "output": 10}}
MILLION = {"input_tokens": 1_000_000, "output_tokens": 0}
ATTEMPTS = [{"type": "message", "model": "cheap", **MILLION}, {"type": "fallback_message", "model": "dear", **MILLION}]
WS = {"type": "web_search_20250305", "name": "web_search"}


class Raw(httpx.AsyncByteStream):  # not read ahead, as an answer from the network is not
    def __init__(self, content: bytes):
        self.content = content

    async def __aiter__(self):
        yield self.content


def answer(stream: bool, usage: dict) -> httpx.Response:
    """A stream that fell back partway: its start names the requested model, its end lists both attempts."""
    message = {"id": "msg_01invented", "type": "message", "role": "assistant", "content": []}
    if not stream:
        content = json.dumps({**message, "model": "dear", "usage": usage}).encode()
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Raw(content))
    events = [("message_start", {"message": {**message, "model": "cheap", "usage": {**MILLION, "output_tokens": 0}}}),
              ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": usage}), ("message_stop", {})]
    text = "".join(f"event: {k}\ndata: {json.dumps({'type': k, **v})}\n\n" for k, v in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Raw(text.encode()))


def send(home, extra: dict, stream: bool, usage: dict):  # noqa: F811
    (home / "prices.json").write_text(json.dumps(PRICES))
    seen: list = []

    def upstream(req):
        seen.append(req.content)
        return answer(stream, usage)

    app, metrics = make_app(home, upstream)
    sent = json.dumps({"model": "cheap", "max_tokens": 16, "stream": stream,
                       "messages": [{"role": "user", "content": "hi"}], **extra}).encode()
    assert client_for(app).post("/v1/messages", content=sent, headers=KEYED).status_code == 200
    assert seen == [sent]
    return metrics


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("extra", [
    {"models": ["dear"]},
    {"fallbacks": [{"model": "dear"}]},
    {"deferred_tools": {"protocol": "v1", "profile": "portable"}},
    {"extra_body": {"models": ["dear"], "fallbacks": ["dear"]}},
    {"tools": [WS], "tool_choice": {"type": "tool", "name": "web_search"}},
    {"tools": [{"type": "openrouter:web_search"}], "tool_choice": {"type": "openrouter:web_search"}},
], ids=["models", "fallbacks", "deferred_tools", "extra_body", "forced server tool", "openrouter tool"])
def test_the_body_goes_up_as_sent_and_every_attempt_is_counted(home, extra, stream):  # noqa: F811
    metrics = send(home, extra, stream, {**MILLION, "iterations": ATTEMPTS})
    assert metrics.spend_today() == pytest.approx(11.0)  # 1 for the attempt on cheap, 10 for the one on dear


@pytest.mark.parametrize("stream", [False, True])
def test_an_attempt_without_a_model_is_the_answers_and_junk_is_ignored(home, stream):  # noqa: F811
    attempts = [{"type": "compaction", **MILLION}, {"type": "message", **MILLION}, "junk", {"input_tokens": "9"}]
    metrics = send(home, {}, stream, {**MILLION, "iterations": attempts})
    assert metrics.spend_today() == pytest.approx(2.0 if stream else 20.0)


@pytest.mark.parametrize("stream", [False, True])
def test_the_top_level_count_is_the_floor(home, stream):  # noqa: F811
    metrics = send(home, {}, stream, {**MILLION, "iterations": []})
    assert metrics.spend_today() == pytest.approx(1.0 if stream else 10.0)
