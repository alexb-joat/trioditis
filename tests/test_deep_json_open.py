# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""JSON nested too deeply to read, in the answers app.py and gate.py relay (fixed), and where it is still open:
hardware.py, measure.py and __main__.py. Each open one is a strict xfail that says what the caller sees; the commit that
fixes one removes its marker. `raises=` pins the failure to that reason.

DEEP is past every Python's limit (see test_deep_json.py). The app looks at only the last 16 KB of a stream, which
holds too few levels to stop Python 3.12 and later; `like_311` makes the app read as Python 3.11 does, which gives
up near 1,000 levels."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from tests.test_gate import BODY, CLAUDE_HEADERS, make_app
from tests.test_passthrough_hunt import api_rows, drive, rows, scope_for
from tests.test_passthrough_hunt_http import Chunks
from tests.test_trioditis import body, cfg, make_client
from trioditis import app as app_module
from trioditis import gate, hardware, measure
from trioditis.__main__ import main
from trioditis.router import RoutePickerClient
from trioditis_metrics import MetricsDB

DEPTH = 200_000
DEEP = "[" * DEPTH + "]" * DEPTH
DEEP_DICT = '{"a":' * 40_000 + "1" + "}" * 40_000  # Python 3.14 reads this one and can't write it back
DEEP_EVENT = b'data: {"choices": [{"delta": {"content": "a"}}], "finish_reason": null, "usage": ' + DEEP.encode() + b"}"


def _open(reason, raises=RecursionError):
    return pytest.mark.xfail(strict=True, raises=raises, reason=reason)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


@pytest.fixture
def like_311(monkeypatch):
    def loads(s, **kw):
        if (b"[" if isinstance(s, bytes) else "[") * 1000 in s:
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")
        return json.loads(s, **kw)

    monkeypatch.setattr(app_module, "json", SimpleNamespace(loads=loads, dumps=json.dumps))


def upstream(content: bytes, content_type: str):
    return lambda request: httpx.Response(200, headers={"content-type": content_type}, stream=Chunks([content]))


# ------------------------------------------------------------------ /v1/chat/completions (app.py)

CHAT = '{"choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}], "x": %s}'


def test_a_deep_chat_answer_reaches_the_client_and_is_recorded(home):
    metrics = MetricsDB(home / "metrics.db")
    client = make_client(upstream((CHAT % DEEP).encode(), "application/json"), metrics=metrics)
    client = type(client)(client.app, raise_server_exceptions=False, base_url=str(client.base_url))
    r = client.post("/v1/chat/completions", json=body("hello"))
    assert (r.status_code, len(api_rows(metrics))) == (200, 1)


def test_a_deep_last_event_still_ends_the_stream_and_keeps_the_usage(home, like_311):
    metrics = MetricsDB(home / "metrics.db")
    event = b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}], "x": ' + b"[" * 2000 + b"]" * 2000 + b"}"
    usage = b'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 9}}'
    client = make_client(upstream(event + b"\n\n" + usage + b"\n\ndata: [DONE]\n\n", "text/event-stream"),
                         metrics=metrics)
    scope = scope_for({"content-type": "application/json"}, path="/v1/chat/completions", query=b"")
    call = asyncio.run(drive(client.app, json.dumps(body("hello", stream=True)).encode(), scope=scope))
    assert call.error is None and call.finished
    assert api_rows(metrics)[0]["tokens_out"] == 9


def test_a_streamed_deep_answer_is_relayed_and_recorded(home):
    """The same on every Python: the deep event is far longer than the tail the app reads its counts from."""
    metrics = MetricsDB(home / "metrics.db")
    usage = b'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 9}}'
    content = DEEP_EVENT + b"\n\n" + usage + b"\n\ndata: [DONE]\n\n"
    client = make_client(upstream(content, "text/event-stream"), cfg(logging={"show_work_in_reply": True}), metrics=metrics)
    scope = scope_for({"content-type": "application/json"}, path="/v1/chat/completions", query=b"")
    call = asyncio.run(drive(client.app, json.dumps(body("hello", stream=True)).encode(), scope=scope))
    assert call.error is None and call.finished and b"".join(call.chunks) == content
    assert api_rows(metrics)[0]["tokens_out"] == 9


def test_an_answer_that_can_be_read_but_not_written_back_is_not_a_500(home):
    metrics = MetricsDB(home / "metrics.db")
    client = make_client(upstream((CHAT % DEEP_DICT).encode(), "application/json"),
                         cfg(logging={"show_work_in_reply": True}), metrics=metrics)
    client = type(client)(client.app, raise_server_exceptions=False, base_url=str(client.base_url))
    r = client.post("/v1/chat/completions", json=body("hello"))
    assert (r.status_code, len(api_rows(metrics))) == (200, 1)


def test_the_note_passes_on_a_last_event_it_cannot_write_back(monkeypatch):
    # How deep Python can write depends on the machine's stack (GitHub's 3.14 writes DEEP_DICT back), so it is told to fail.
    def dumps(*args, **kw):
        raise RecursionError("maximum recursion depth exceeded while encoding a JSON object")

    monkeypatch.setattr(app_module.json, "dumps", dumps)
    event = b'data: {"choices": [{"delta": {"content": "a"}, "finish_reason": "stop", "x": {"a": 1}}]}\n\n'

    async def events():
        yield event + b"data: [DONE]\n\n"

    async def go():
        return b"".join([chunk async for chunk in app_module._note_in_stream(events(), "note")])

    assert asyncio.run(go()) == event + b"data: [DONE]\n\n"


@pytest.mark.parametrize("deep", [DEEP, DEEP_DICT], ids=["unreadable", "unwritable"])
@pytest.mark.parametrize("field", ["tools", "messages", "metadata", "response_format"])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/route"])
def test_a_deep_request_is_answered_with_a_400_or_served(home, path, field, deep):
    client = make_client(upstream((CHAT % "1").encode(), "application/json"))
    client = type(client)(client.app, raise_server_exceptions=False, base_url=str(client.base_url))
    fields = {"model": '"auto"', "messages": '[{"role": "user", "content": "hello"}]'}
    fields[field] = {"tools": f"[{deep}]", "messages": f'[{{"role": "user", "content": "hello", "x": {deep}}}]'}.get(field, deep)
    raw = "{" + ", ".join(f'"{k}": {v}' for k, v in fields.items()) + "}"
    r = client.post(path, content=raw.encode(), headers={"content-type": "application/json"})
    assert r.status_code in (200, 400)


@pytest.mark.parametrize("read", [app_module._usage_from_json, app_module._finish_from_json])
def test_a_deep_answer_has_no_usage_or_finish_reason(read):
    assert read(DEEP.encode()) is None


def test_the_note_leaves_a_deep_answer_untouched():
    assert app_module._note_in_json(DEEP.encode(), "note") == DEEP.encode()


def test_a_deep_answer_is_passed_through_as_an_upstream_error():
    out = app_module._passthrough(httpx.Response(502), DEEP.encode(), {})
    assert out.status_code == 502 and b"upstream_error" in out.body


def test_the_note_in_a_stream_passes_a_deep_event_on():
    async def events():
        yield DEEP_EVENT + b"\n\n"

    async def go():
        return b"".join([chunk async for chunk in app_module._note_in_stream(events(), "note")])

    assert DEEP_EVENT in asyncio.run(go())


def streamed_tokens(stream: bytes) -> int:
    tail = app_module._Tail()
    tail.add(stream)
    return tail.streamed_tokens()


@pytest.mark.parametrize("read", [app_module._usage_from_sse, app_module._finish_from_sse,
                                  streamed_tokens],
                         ids=["usage", "finish", "streamed_tokens"])
def test_a_deep_event_in_the_tail_is_skipped(read):
    read(DEEP_EVENT.replace(b"null", b'"stop"'))


# ------------------------------------------------------------------ /v1/messages (gate.py)

def test_a_deep_messages_stream_reaches_the_client_whole(home):
    content = b'data: {"type": "message_delta", "usage": ' + DEEP.encode() + b"}\n\n"
    application, _ = make_app(home, upstream(content, "text/event-stream"))
    call = asyncio.run(drive(application, BODY, CLAUDE_HEADERS))
    assert call.error is None and call.finished and b"".join(call.chunks) == content


def test_a_deep_whole_messages_answer_is_still_recorded(home):
    content = (b'{"type": "message", "id": "msg_1", "model": "claude-haiku-4-5", "content": ' + DEEP.encode()
               + b', "usage": {"input_tokens": 3, "output_tokens": 1}}')
    application, metrics = make_app(home, upstream(content, "application/json"))
    call = asyncio.run(drive(application, BODY, CLAUDE_HEADERS))
    assert b"".join(call.chunks) == content and call.finished
    assert call.error is None and len(rows(metrics)) == 1


def test_a_deep_event_keeps_the_usage_metered_before_it(home):
    """Not broken: the gate records in its `finally`, so the counts from before the deep event stay."""
    start = (b'event: message_start\ndata: {"type": "message_start", "message": {"id": "msg_1", '
             b'"model": "claude-haiku-4-5", "usage": {"input_tokens": 3, "output_tokens": 1}}}\n\n')
    deep = b'data: {"type": "message_delta", "usage": ' + DEEP.encode() + b"}\n\n"
    application, metrics = make_app(home, lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=Chunks([start, deep])))
    asyncio.run(drive(application, BODY, CLAUDE_HEADERS))
    assert len(rows(metrics)) == 1


def test_the_counts_beside_a_deep_field_are_read_and_text_is_not_taken_for_them():
    meter = gate.Meter("application/json")
    text = json.dumps('}, "usage": {"output_tokens": 999}, "id": "msg_fake", \\')
    meter.feed(f'{{"type": "message", "text": {text}, "content": {DEEP}, "id": "msg_1", "model": "m", '
               f'"usage": {{"input_tokens": 3, "output_tokens": 1}}}} '.encode())
    meter.finish()
    assert (meter.message_id, meter.model, meter.usage) == ("msg_1", "m", {"input_tokens": 3, "output_tokens": 1})


@pytest.mark.parametrize("raw", [DEEP, DEEP[:DEPTH], '{"x": ' + DEEP[:DEPTH], '{"x": ' + DEEP + ', "usage": "un'],
                         ids=["array", "cut array", "cut object", "cut string"])
def test_a_deep_answer_that_is_no_message_gives_no_counts(raw):
    meter = gate.Meter("application/json")
    meter.feed(raw.encode())
    meter.finish()
    assert (meter.message_id, meter.usage) == (None, {})


def test_the_meter_skips_a_deep_line():
    meter = gate.Meter("text/event-stream")
    meter.feed(b'data: {"usage": ' + DEEP.encode() + b"}\n")


# ------------------------------------------------------------------ model listings (hardware.py)

def local_server(answers: dict):
    """A local provider that answers each path in `answers` with that body, anything else with 404."""
    def handler(request):
        content = answers.get(request.url.path)
        return httpx.Response(404) if content is None else httpx.Response(200, content=content.encode())
    return httpx.MockTransport(handler)


def installed(answers: dict):
    async def go():
        async with httpx.AsyncClient(transport=local_server(answers)) as client:
            return await hardware.installed_models(cfg(), client)

    return asyncio.run(go())


@_open("hardware.py: a deep /api/tags ends `trioditis hardware` in a traceback")
def test_a_deep_ollama_listing_falls_back_to_the_openai_one():
    models, errors = installed({"/api/tags": DEEP, "/v1/models": '{"data": [{"id": "m"}]}'})
    assert [m.name for m in models] == ["m"] and not errors


@_open("hardware.py: a deep /v1/models ends `trioditis hardware` in a traceback")
def test_a_deep_openai_listing_is_that_providers_error():
    models, errors = installed({"/v1/models": DEEP})
    assert not models and "local" in errors


@_open("hardware.py: deep LM Studio details end `trioditis hardware` in a traceback")
def test_deep_lm_studio_details_are_left_out():
    models, errors = installed({"/v1/models": '{"data": [{"id": "m"}]}', "/api/v1/models": DEEP})
    assert [m.name for m in models] == ["m"]


@_open("app.py and hardware.py: GET /v1/hardware is a 500 while a local server's listing is deep", AssertionError)
def test_the_hardware_endpoint_answers_while_a_listing_is_deep(home):
    client = make_client(lambda request: httpx.Response(200, content=DEEP.encode()))
    client = type(client)(client.app, raise_server_exceptions=False, base_url=str(client.base_url))
    assert client.get("/v1/hardware").status_code == 200


# ------------------------------------------------------------------ trioditis results (measure.py)

def asked(read, content: str = DEEP):
    async def go():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=content.encode()))
        async with httpx.AsyncClient(transport=transport) as client:
            return await read(client)

    return asyncio.run(go())


@_open("measure.py: a deep /props or /api/tags ends `trioditis results` in a traceback")
def test_a_deep_server_fact_is_left_out_of_the_results():
    assert asked(lambda c: measure._llamacpp_build(c, "http://x")) is None
    assert asked(lambda c: measure._ollama_digests(c, "http://x")) == {}


@_open("measure.py: a deep /api/version ends `trioditis results` in a traceback")
def test_a_deep_server_version_is_left_out():
    config = cfg(providers={"ollama": {"base_url": "http://localhost:11434/v1", "local": True}},
                 models={"small": {"provider": "ollama", "id": "llama3.2:3b"}},
                 routes={"quick": {"models": ["small"], "description": "Short"}},
                 route_picker={"provider": "ollama", "model": "llama3.2:3b"})
    asked(lambda c: measure.server_facts(c, config))


@pytest.mark.parametrize("check", [measure._is_error_object, measure._is_chat_completion])
@_open("measure.py: a deep reply to the first picker call ends `trioditis results` in a traceback")
def test_a_deep_picker_reply_is_no_completion(check):
    assert check(httpx.Response(200, content=DEEP.encode())) is False


@_open("router.py and measure.py: a deep picker reply after the first call ends `trioditis results` in a traceback")
def test_a_deep_picker_reply_in_the_results_run_is_a_failed_call():
    config = cfg(providers={"ollama": {"base_url": "http://localhost:11434/v1", "local": True}},
                 models={"small": {"provider": "ollama", "id": "llama3.2:3b"}},
                 routes={"quick": {"models": ["small"], "description": "Short"}},
                 route_picker={"provider": "ollama", "model": "llama3.2:3b"})

    async def go(client):
        picker = RoutePickerClient(config, client)
        return await measure.pick_all(picker, ["hello"], lambda: 0.0, lambda *_: None, "x")

    asked(go)


# ------------------------------------------------------------------ trioditis prices import (__main__.py)

@pytest.mark.parametrize("deep", ["facts", "prices"])
@_open("__main__.py: a deep facts or prices file ends `trioditis prices import` in a traceback")
def test_prices_import_says_it_cannot_read_a_deep_file(home, deep):
    facts, prices = home / "facts.json", home / "prices.json"
    facts.write_text(DEEP if deep == "facts" else "{}", encoding="utf-8")
    prices.write_text(DEEP if deep == "prices" else "{}", encoding="utf-8")
    config = home / "config.yaml"
    config.write_text(json.dumps({"providers": {"local": {"base_url": "http://localhost:11434/v1", "local": True}},
                                  "models": {"small": {"provider": "local", "id": "s"}},
                                  "routes": {"quick": {"models": ["small"]}}, "default_route": "quick"}),
                      encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(config), "prices", "import", str(facts), "--prices", str(prices)])
    assert e.value.code == 2
