# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, requests and streams: a client that leaves while models are asked, a provider that redirects, a prompt so
long that its privacy scan takes seconds, and a stream whose last event is long."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.test_caps_with_retries import SSE, Setup, _env, event, usd  # noqa: F401 (_env: the keys, for every test here)
from tests.test_trioditis import body, cfg
from trioditis.router import RoutingError, decide

ANSWER = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}
ANSWER_USD = 0.001 + 0.06  # 1,000 tokens at $1 and 100 at $600 per million


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ------------------------------------------------------------------ the client leaves

def ask_and_leave(setup: Setup, answers: dict, **fields) -> list[dict]:
    """One chat request, driven as uvicorn does it, whose client leaves when a model whose answer is in `answers` is
    asked. Each answer is a response, or an exception to raise."""
    data = json.dumps({**body("hi", max_tokens=1000), **fields}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions", "query_string": b"",
             "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8787),
             "headers": [(b"host", b"127.0.0.1:8787"), (b"content-type", b"application/json")]}
    sent: list[dict] = []

    async def drive():
        left, asked = asyncio.Event(), []

        async def provider(req):
            setup.asked.append(json.loads(req.content)["model"])
            left.set()
            await asyncio.sleep(0.05)  # the model is still working when the client goes
            answer = answers[setup.asked[-1]]
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def receive():
            if not asked:
                asked.append(1)
                return {"type": "http.request", "body": data, "more_body": False}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        setup.provider = provider
        await setup.client.app(scope, receive, send)

    asyncio.run(drive())
    return sent


@pytest.fixture
def leaving(tmp_path):
    setup = Setup(tmp_path, {})
    setup.provider = None

    async def handler(req):
        return await setup.provider(req)

    setup.serve(httpx.MockTransport(handler))
    return setup


FAILURES = {"a 500": lambda: httpx.Response(500, json={"error": "out of memory"}),
            "a timeout": lambda: httpx.ReadTimeout("too slow"),
            "a web page": lambda: httpx.Response(200, content=b"<html>sign in</html>")}


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("failure", FAILURES)
def test_no_further_model_is_asked_once_the_client_has_left(leaving, failure, stream):
    ask_and_leave(leaving, {"first": FAILURES[failure](), "second": httpx.Response(200, json=ANSWER)}, stream=stream)
    assert leaving.asked == ["first"]
    assert leaving.spent() == 0
    line = leaving.last_line()
    assert (line["model"], line["status"], line["error"], line["cancelled"]) == (None, 499, "client_left", True)
    assert [a["model"] for a in line["failed_attempts"]] == ["first"]


def test_a_model_asked_before_the_client_left_is_counted(leaving):
    ask_and_leave(leaving, {"first": httpx.Response(200, json=ANSWER)})
    assert leaving.asked == ["first"]
    assert leaving.spent() == usd(ANSWER_USD)
    assert leaving.last_line()["model"] == "first"


def test_the_same_model_is_not_asked_again_without_stream_options_once_the_client_has_left(leaving):
    refusal = httpx.Response(400, json={"error": "unknown field stream_options"})
    ask_and_leave(leaving, {"first": refusal, "second": httpx.Response(200, json=ANSWER)}, stream=True)
    assert leaving.asked == ["first"]
    assert leaving.last_line()["error"] == "client_left"


@pytest.mark.anyio
async def test_no_picker_is_asked_when_the_client_left_during_a_long_scan():
    picked = []

    class Picker:
        async def pick(self, *a, **k):
            picked.append(a)

    with pytest.raises(RoutingError) as stopped:
        await decide(cfg(), body("hi"), picker=Picker(), left=lambda: True)
    assert (stopped.value.status, picked) == (499, [])


# ------------------------------------------------------------------ a provider that redirects

@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_and_the_next_model_is_asked(tmp_path, status, stream):
    moved = httpx.Response(status, headers={"location": "https://elsewhere.example/v1/chat/completions?s=abc"},
                           content=b"<html>Moved</html>")
    whole = event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}], usage=ANSWER["usage"])
    second = httpx.Response(200, content=whole, headers=SSE) if stream else httpx.Response(200, json=ANSWER)
    setup = Setup(tmp_path, {"first": moved, "second": second})
    answer = setup.ask(stream=stream)
    assert answer.status_code == 200 and answer.headers["x-trioditis-model"] == "second"
    assert setup.asked == ["first", "second"]  # one call each: nothing went to elsewhere.example
    assert setup.spent() == usd(ANSWER_USD)  # the second model's; the redirect counts nothing
    assert setup.last_line()["failed_attempts"] == [{"model": "first", "status": status, "error": "redirect"}]


def test_a_redirect_from_the_only_model_is_named_in_the_error(tmp_path):
    moved = httpx.Response(302, headers={"location": "https://elsewhere.example/?s=abc"})
    setup = Setup(tmp_path, {"first": moved})
    answer = setup.ask(model="first")
    assert answer.status_code == 502 and "first: HTTP 302, a redirect" in answer.json()["error"]["message"]
    assert setup.spent() == 0
    assert "s=abc" not in answer.text + setup.log.read_text(encoding="utf-8")  # a sign-in address can hold a secret


# ------------------------------------------------------------------ a stream whose last event is long

class Pieces(httpx.AsyncByteStream):
    """A live stream (no Content-Length) in pieces as a network gives them, cut anywhere."""

    def __init__(self, data: bytes, size: int = 4096):
        self.pieces = [data[i:i + size] for i in range(0, len(data), size)]

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece


def long_event(chars: int, **more) -> bytes:
    text = ("long answer\u2028" * (chars // 12 + 1))[:chars]  # U+2028: a line break to str.splitlines, not to SSE
    choice = {"index": 0, "delta": {"content": text}, "finish_reason": "stop"}
    return b"data: " + json.dumps({"choices": [choice], **more}, ensure_ascii=False).encode() + b"\n\n"


FIRST_EVENT = event(choices=[{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}])


@pytest.mark.parametrize("chars", [15_000, 20_000, 300_000, 3_000_000])
@pytest.mark.parametrize("usage", ["in the event", "after it"])
def test_a_stream_whose_long_last_event_has_the_finish_reason_is_complete(tmp_path, chars, usage):
    block = ANSWER["usage"]
    end = long_event(chars, usage=block) if usage == "in the event" else long_event(chars) + event(choices=[], usage=block)
    setup = Setup(tmp_path, {"first": httpx.Response(200, stream=Pieces(FIRST_EVENT + end), headers=SSE)})
    answer = setup.ask(model="first", stream=True)
    assert answer.content == FIRST_EVENT + end  # nothing added, nothing lost
    line = setup.last_line()
    assert (line["status"], line["finish_reason"], line["usage"]["completion_tokens"]) == (200, "stop", 100)
    assert setup.spent() == usd(ANSWER_USD)


@pytest.mark.parametrize("chars", [20_000, 3_000_000])
def test_a_stream_cut_inside_a_long_last_event_is_still_broken(tmp_path, chars):
    cut = long_event(chars)[:-60]  # before the finish_reason
    setup = Setup(tmp_path, {"first": httpx.Response(200, stream=Pieces(FIRST_EVENT + cut), headers=SSE)})
    assert '"code": "stream_broken"' in setup.ask(model="first", stream=True).text
    assert setup.last_line()["error"] == "stream_broken"
