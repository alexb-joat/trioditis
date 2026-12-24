# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Edge cases of the route picker, the shadow counts and the log report."""

import asyncio
import json
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.test_evallog import cfg_of, rec, write_log
from tests.test_route_picker import asker, never, pcfg, reply, settled
from tests.test_shadow import cc_body, drained, home, lines, make_app, post  # noqa: F401  (home: a fixture)
from tests.test_trioditis import BASE, _env, body  # noqa: F401  (_env: the autouse fixture)
from trioditis import evallog, router
from trioditis.router import PickerNoRoute, RoutePickerClient, decide
from trioditis.shadow import _unwrapped, prompt_of
from trioditis_metrics import Prices

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ------------------------------------------------------------------ the picker's reply

@settings(max_examples=300, deadline=None)
@given(st.text(max_size=80))
def test_parse_names_a_configured_route_or_nothing(text):
    c, p = asker(never)
    assert p.parse(text) in (None, *c.routes)


@pytest.mark.parametrize("answer", [
    httpx.Response(200, content=b""),
    httpx.Response(200, content=b"[" * 200_000),
    httpx.Response(200, json=[]),
    httpx.Response(200, json={"choices": []}),
    httpx.Response(200, json={"choices": [{"message": None}]}),
    httpx.Response(200, json={"choices": [{"message": {"content": [{"type": "text", "text": "code"}]}}]}),
    httpx.Response(200, json={"choices": [{"message": {"content": "x " * 200_000}}]}),
    httpx.Response(302, headers={"location": "http://example.com/"}),
    httpx.Response(503),
])
async def test_a_strange_reply_falls_back_to_the_router(answer):
    c, p = asker(lambda req: answer)
    d = await decide(c, body("hello there", model="auto"), picker=p)
    assert d.route == c.default_route and d.picker["outcome"] in ("no_route", "error")
    await settled(p)


# ------------------------------------------------------------------ one call at a time

async def test_requests_that_arrive_together_make_one_call():
    calls = []

    async def chat(req):
        calls.append(req)
        await asyncio.sleep(0.05)
        return reply("code")

    c, p = asker(chat)
    ds = await asyncio.gather(*(decide(c, body(f"hello {i}", model="auto"), picker=p) for i in range(5)))
    assert len(calls) == 1
    assert sorted(d.picker["outcome"] for d in ds) == ["busy"] * 4 + ["chose"]
    await settled(p)


async def test_a_cancelled_request_frees_the_picker():
    async def chat(req):
        await asyncio.sleep(30)

    c, p = asker(chat, pcfg(picker={"timeout_ms": 60_000}))
    t = asyncio.ensure_future(decide(c, body("hello", model="auto"), picker=p))
    await asyncio.sleep(0.05)
    assert p.busy()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    for _ in range(100):
        if not p.busy():
            break
        await asyncio.sleep(0.01)
    assert not p.busy()


async def test_a_deadline_that_has_passed_does_not_wait():
    async def chat(req):
        await asyncio.sleep(0.2)
        return reply("code")

    c, p = asker(chat)
    d = await decide(c, body("hello", model="auto"), picker=p, deadline=time.monotonic() - 1)
    assert d.picker["outcome"] == "timeout" and d.picker["ms"] < 150
    await settled(p)


async def test_pick_raises_no_route_for_a_reply_without_one():
    c, p = asker(lambda req: reply("banana"))
    with pytest.raises(PickerNoRoute):
        await p.pick("hello")


# ------------------------------------------------------------------ shadow bodies

@pytest.mark.parametrize("raw", [
    b"[]", b"null", b'"x"', b'{"tools": [1], "messages": 5}', b'{"tools": 3, "messages": [null, 1, "x"]}',
    b'{"tools": [1], "messages": [{"role": "user", "content": [null, 5, {"type": "text", "text": null}]}]}',
    b'{"tools": [1], "messages": [{"role": "user", "content": "\\ud800 lone surrogate"}]}',
])
def test_a_strange_body_is_passed_on_and_no_prompt_is_logged(home, raw):  # noqa: F811
    app, calls = make_app(home)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert post(client, raw, **{"x-claude-code-session-id": "s1"}).status_code == 200
        drained(app, client)
    assert calls["upstream"] == [raw]
    assert "surrogate" not in json.dumps(lines(home))


def test_a_session_counts_once_when_its_requests_arrive_together(home):  # noqa: F811
    app, calls = make_app(home, picker_delay=0.1)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for _ in range(4):
            post(client, cc_body(), **{"x-claude-code-session-id": "s1"})
        drained(app, client)
    assert len(lines(home)) == 1 and calls["picker"] == 1


# ------------------------------------------------------------------ the log report

def test_torn_and_foreign_lines_are_counted_and_the_report_still_prints(tmp_path, capsys):
    log = write_log(tmp_path / "decisions.jsonl", [rec("code", "code")], junk='{"ts": "2026\n\n[1]\n7\n' + "[" * 100_000 + "\n")
    assert evallog.run(cfg_of(), SimpleNamespace(log=str(log), config="c"), prices=Prices(tmp_path / "p.json")) == 0
    assert "4 lines were not valid JSON" in capsys.readouterr().out


def test_prompt_of_keeps_text_typed_between_two_reminders():
    r = "<system-reminder>x</system-reminder>"
    assert prompt_of({"messages": [{"role": "user", "content": [
        {"type": "text", "text": r}, {"type": "text", "text": "typed"}, {"type": "text", "text": r}]}]})[0] == "typed"


# ------------------------------------------------------------------ bugs found by this round

@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_a_logged_prompt_with_a_unicode_line_separator_is_one_record(tmp_path, sep):
    """The router writes the decision log with ensure_ascii=False, so these arrive raw inside a string."""
    log = tmp_path / "decisions.jsonl"
    log.write_text(json.dumps(rec("code", "code", prompt=f"a{sep}b"), ensure_ascii=False) + "\n", encoding="utf-8")
    data = evallog.read_log(log)
    assert (data.lines, data.unreadable, len(data.records)) == (1, 0, 1)


# the wrappers as the regex this module replaced read them: the new scan must give the same text
_OLD_WRAPPERS = re.compile(r"(?:Another Claude session sent a message:\s*)?"
                           r"<(local-command-caveat|local-command-stdout|local-command-stderr|command-name|"
                           r"command-message|command-args|ide_selection|ide_opened_file|task-notification|agent-message)"
                           r"(?:\s[^>]*)?>.*?</\1>", re.S)
_PIECES = ["<command-name>", "</command-name>", "<ide_selection", "</ide_selection>", "<agent-message from='a'>",
           "</agent-message>", "Another Claude session sent a message:", "<command-names>", ">", "<", " ", "\n", "hi",
           "\u2003"]


@settings(max_examples=600, deadline=None)
@given(st.lists(st.sampled_from(_PIECES), max_size=14).map("".join))
def test_wrappers_are_removed_as_the_regex_removed_them(text):
    old = _OLD_WRAPPERS.sub("", text)
    assert _unwrapped(text) == (old.strip() if old != text else text)


@pytest.mark.parametrize("piece", ["<command-name>", "<ide_selection>x\n", "<agent-message ", "<task-notification a"])
def test_a_long_prompt_of_unclosed_wrappers_is_read_quickly(piece):
    """Shadow counts call prompt_of on the event loop: seconds here are seconds with every request waiting."""
    text = piece * 20_000
    t0 = time.perf_counter()
    assert prompt_of({"messages": [{"role": "user", "content": text}]})[0] == text
    assert time.perf_counter() - t0 < 2


@pytest.mark.parametrize("configured, listed", [
    ("Qwen2.5-Coder:7B", "qwen2.5-coder:7b"),
    ("library/qwen2.5-coder:7b", "qwen2.5-coder:7b"),
    ("registry.ollama.ai/library/qwen2.5-coder", "qwen2.5-coder:latest"),
])
async def test_a_loaded_model_is_found_under_ollamas_spelling(configured, listed):
    async def handler(req):
        return httpx.Response(200, json={"models": [{"name": listed, "model": listed}]})

    handler.ollama = True
    _, p = asker(handler, pcfg(picker={"model": configured}))
    assert await p.loaded() is True


async def test_a_server_that_trickles_does_not_hold_the_picker(monkeypatch):
    """httpx's timeout is per read: a byte now and then would keep a call, and busy(), alive for ever."""
    monkeypatch.setattr(router, "PICKER_LOAD_S", 0.5)

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        if b"/chat/completions" not in head:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            try:
                for _ in range(60):
                    writer.write(b" ")
                    await writer.drain()
                    await asyncio.sleep(0.05)
            except ConnectionError:
                pass
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    c = pcfg(providers={"local": {"base_url": f"http://127.0.0.1:{port}/v1", "local": True},
                        "cloud": BASE["providers"]["cloud"]})
    async with httpx.AsyncClient(trust_env=False) as client:
        p = RoutePickerClient(c, client)
        task = p.start("hello")
        done, _ = await asyncio.wait({task}, timeout=2)
        ended = bool(done)
        task.cancel()
        server.close()
    assert ended and isinstance(task.exception(), TimeoutError)
