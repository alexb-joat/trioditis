# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, routing and streaming, second round: what a request holds, and which provider answers mean "try the next model"."""
from __future__ import annotations

import copy
import json

import httpx
import pytest

from tests.test_trioditis import BASE, body, make_client, not_ollama, ok
from trioditis.config import parse_config
from trioditis.router import estimate_tokens, prompt_tokens


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def two_models(log=None, **small):
    """A route that asks `first`, then `second`; `small` goes to the first one's settings."""
    raw = copy.deepcopy(BASE)
    raw["models"] = {"first": {"provider": "local", "id": "first", **small},
                     "second": {"provider": "local", "id": "second", "context_tokens": 200_000}}
    raw["routes"] = {"general": {"models": ["first", "second"]}}
    raw["default_route"] = "general"
    raw["logging"] = {"path": str(log) if log else None}
    return parse_config(raw)


def called(arguments, **message):
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": arguments}}
    return {"model": "auto", "messages": [{"role": "user", "content": "go on"},
                                          {"role": "assistant", "content": None, "tool_calls": [call], **message},
                                          {"role": "tool", "tool_call_id": "c1", "content": "ok"}]}


# ------------------------------------------------------------------ the size of a prompt

def test_tool_call_arguments_count_in_the_prompt_size():
    # A coding agent sends each file it wrote back here, every turn: the model must have room for them.
    text = json.dumps({"path": "a.txt", "text": "word " * 72_000})
    r = make_client(lambda req: ok("x"), two_models(context_tokens=8192)).post("/v1/route", json=called(text))
    assert r.json()["model"] == "second"
    assert any("skip first: context too small" in why for why in r.json()["reasons"])


def test_every_form_of_tool_call_arguments_is_counted_and_a_malformed_one_is_not_a_crash():
    base = prompt_tokens(called(""))
    assert prompt_tokens(called("x" * 4000)) == base + 1000
    assert estimate_tokens(called("x" * 4000)) == estimate_tokens(called("")) + 1000
    assert prompt_tokens(called({"text": "x" * 4000})) > base + 1000  # sent as an object, not as text
    old = {"messages": [{"role": "assistant", "content": None, "function_call": {"name": "f", "arguments": "x" * 4000}}]}
    assert prompt_tokens(old) >= 1000
    for bad in ("text", 7, [None], [{"function": None}], [{"function": {"arguments": None}}]):
        assert prompt_tokens(called("", tool_calls=bad)) == base


def test_a_prompt_cut_inside_tool_call_arguments_is_noticed(tmp_path):
    def handler(req):
        return httpx.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
                                         "usage": {"prompt_tokens": 4096, "completion_tokens": 1}})
    log = tmp_path / "decisions.jsonl"
    make_client(not_ollama(handler), two_models(log)).post("/v1/chat/completions", json=called("word " * 20_000))
    assert json.loads(log.read_text().splitlines()[-1])["prompt_truncated"] is True


# ------------------------------------------------------------------ half an emoji

@pytest.mark.parametrize("raw", [
    rb'{"model":"auto","messages":[{"role":"user","content":"cut \ud83d"}]}',
    rb'{"model":"auto","messages":[{"role":"user","content":"cut \uDE00"}]}',
    b'{"model":"auto","messages":[{"role":"user","content":"cut \xed\xa0\xbd"}]}',
    '{"model":"auto","messages":[{"role":"user","content":"cut \\ud83d"}]}'.encode("utf-16"),
])
def test_half_an_emoji_is_replaced_and_the_request_goes_on(raw):
    # A JavaScript client that cuts text inside an emoji sends this, and again every turn while it is in the history.
    seen = []

    def handler(req):
        seen.append(json.loads(req.content)["messages"][0]["content"])
        return ok("x")
    client = make_client(not_ollama(handler), two_models())
    headers = {"content-type": "application/json"}
    assert client.post("/v1/route", content=raw, headers=headers).status_code == 200
    r = client.post("/v1/chat/completions", content=raw, headers=headers)
    assert r.status_code == 200 and set("".join(seen)[4:]) == {"\ufffd"}


def test_whole_emoji_and_a_written_out_escape_stay_as_they_are():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content)["messages"][0]["content"])
        return ok("x")
    client = make_client(not_ollama(handler), two_models())
    for text in ("whole \U0001f600", "the text \\ud83d in a code sample", "가 힣"):
        assert client.post("/v1/chat/completions", content=json.dumps(body(text)),
                           headers={"content-type": "application/json"}).status_code == 200
        assert seen[-1] == text


# ------------------------------------------------------------------ answers that mean "try again" or "try the next one"

EVENT = b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
STREAM = {"content-type": "text/event-stream"}


@pytest.mark.parametrize("status", [400, 422])
def test_a_provider_that_refuses_stream_options_is_asked_once_more_without_it(status):
    seen = []

    def handler(req):
        seen.append(json.loads(req.content).get("stream_options"))
        if seen[-1]:  # FastAPI's words for a field it doesn't know, with its default status
            return httpx.Response(status, json={"detail": [{"type": "extra_forbidden", "loc": ["body", "stream_options"]}]})
        return httpx.Response(200, content=EVENT + b"data: [DONE]\n\n", headers=STREAM)
    r = make_client(not_ollama(handler), two_models()).post("/v1/chat/completions", json=body("hi", stream=True))
    assert r.status_code == 200 and r.content.startswith(EVENT)
    assert seen == [{"include_usage": True}, None]


def test_a_422_for_another_reason_reaches_the_client_and_the_log_as_sent(tmp_path):
    log = tmp_path / "decisions.jsonl"
    r = make_client(not_ollama(lambda req: httpx.Response(422, json={"detail": "bad temperature"})), two_models(log)).post(
        "/v1/chat/completions", json=body("hi", stream=True))
    assert r.status_code == 422 and r.json() == {"detail": "bad temperature"}
    line = json.loads(log.read_text().splitlines()[-1])
    assert line["status"] == 422 and line["error"] == "upstream_rejected"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [520, 521, 522, 523, 524])
def test_a_provider_that_cloudflare_reports_down_or_too_slow_is_passed_over(status, stream):
    asked = []

    def handler(req):
        asked.append(json.loads(req.content)["model"])
        if asked[-1] == "first":
            return httpx.Response(status, text=f"error code: {status}")
        return httpx.Response(200, content=EVENT + b"data: [DONE]\n\n", headers=STREAM) if stream else ok("second")
    r = make_client(not_ollama(handler), two_models()).post("/v1/chat/completions", json=body("hi", stream=stream))
    assert r.status_code == 200 and asked == ["first", "second"]


# ------------------------------------------------------------------ a stream that is cut

FIRST = b'data: {"id":"x","choices":[{"index":0,"delta":{"content":"one"}}]}\n\n'


class Cut(httpx.AsyncByteStream):
    def __init__(self, *parts, drop=True):
        self.parts, self.drop = parts, drop

    async def __aiter__(self):
        for part in self.parts:
            yield part
        if self.drop:
            raise httpx.ReadError("connection reset")


def streamed(*parts, drop=True, headers=STREAM):
    def handler(req):
        return httpx.Response(200, stream=Cut(*parts, drop=drop), headers=headers)
    return make_client(not_ollama(handler), two_models()).post("/v1/chat/completions", json=body("hi", stream=True)).content


@pytest.mark.parametrize("drop", [True, False])
def test_the_half_event_a_stream_was_cut_in_is_not_passed_on(drop):
    got = streamed(FIRST, FIRST[:40], drop=drop)
    assert got.startswith(FIRST)
    events = [e for e in got.decode().split("\n\n") if e.strip()]
    assert len(events) == 3 and events[-1] == "data: [DONE]"
    assert json.loads(events[1].removeprefix("data: "))["error"]["code"] == "stream_broken"


def test_a_last_event_that_lacks_only_its_line_end_is_kept():
    # Nothing is lost that could be read: the text of a whole event goes out before the error event.
    got = streamed(FIRST, FIRST.rstrip().replace(b"one", b"two"))
    assert b'"two"' in got and all(json.loads(e[6:]) for e in got.decode().split("\n\n")[:3])


@pytest.mark.parametrize("cut", [1, 7, 40, len(FIRST) - 1])
def test_a_whole_stream_reaches_the_client_byte_for_byte_wherever_its_chunks_split(cut):
    for whole in (FIRST + EVENT + b"data: [DONE]\n\n", (FIRST + EVENT).replace(b"\n", b"\r\n"), FIRST + EVENT.rstrip(),
                  FIRST + b"data: [DONE]"):
        assert streamed(whole[:cut], whole[cut:], drop=False) == whole
    whole = b'{"choices": [{"message": {"content": "a server that ignored stream: true"}}]}'
    assert streamed(whole[:cut], whole[cut:], drop=False, headers={"content-type": "application/json"}) == whole


# ------------------------------------------------------------------ a 200 that holds no answer

NO_ANSWER = {
    "an empty body": {"content": b"", "headers": {"content-length": "0"}},
    "a web page": {"content": b"<!doctype html><title>Sign in</title>", "headers": {"content-type": "text/html"}},
    "an error": {"json": {"error": {"message": "model is loading", "code": 503}}},
    "an error beside empty choices": {"json": {"choices": [], "error": {"message": "no capacity"},
                                               "usage": {"prompt_tokens": 0, "completion_tokens": 0}}},
    "null": {"content": b"null", "headers": {"content-type": "application/json"}},
}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", list(NO_ANSWER))
def test_a_200_without_an_answer_goes_on_to_the_next_model_and_is_logged_as_a_failed_try(name, stream, tmp_path):
    def handler(req):
        if json.loads(req.content)["model"] == "first":
            return httpx.Response(200, **NO_ANSWER[name])
        return httpx.Response(200, content=EVENT + b"data: [DONE]\n\n", headers=STREAM) if stream else ok("second")
    log = tmp_path / "decisions.jsonl"
    r = make_client(not_ollama(handler), two_models(log)).post("/v1/chat/completions", json=body("hi", stream=stream))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "second" and "hi" in r.text
    line = json.loads(log.read_text().splitlines()[-1])
    assert line["model"] == "second" and line["failed_attempts"] == [{"model": "first", "error": "no_answer"}]


@pytest.mark.parametrize("stream", [False, True])
def test_when_no_model_gives_an_answer_the_502_says_what_came_instead(stream, tmp_path):
    log = tmp_path / "decisions.jsonl"
    r = make_client(not_ollama(lambda req: httpx.Response(200, **NO_ANSWER["an empty body"])), two_models(log)).post(
        "/v1/chat/completions", json=body("hi", stream=stream))
    assert r.status_code == 502 and "first: answered 200 without a chat answer" in r.json()["error"]["message"]
    assert json.loads(log.read_text().splitlines()[-1])["error"] == "upstream_error"


@pytest.mark.parametrize("payload", [
    {"choices": []}, {"choices": [{"message": {"content": "hi"}}], "error": None},
    {"object": "x", "usage": {"prompt_tokens": 9, "completion_tokens": 1}},  # it was paid for: recorded, not dropped
])
@pytest.mark.parametrize("stream", [False, True])
def test_an_odd_answer_that_is_one_or_was_paid_for_goes_to_the_client(payload, stream):
    r = make_client(not_ollama(lambda req: httpx.Response(200, json=payload)), two_models()).post(
        "/v1/chat/completions", json=body("hi", stream=stream))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "first"
