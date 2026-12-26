# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, requests and streams: a client that leaves while models are asked, a provider that redirects, a prompt so
long that its privacy scan takes seconds, and a stream whose last event is long."""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests.test_caps_with_retries import SSE, Setup, _env, event, usd  # noqa: F401 (_env: the keys, for every test here)
from tests.test_trioditis import body, cfg
from trioditis import scanapart
from trioditis.config import Privacy
from trioditis.router import SCAN_INLINE_CHARS, RoutingError, decide
from trioditis.security import detect_sensitive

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
            "a web page": lambda: httpx.Response(200, content=b"<html>sign in</html>",
                                                 headers={"content-type": "text/html"})}


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("failure", FAILURES)
def test_no_further_model_is_asked_once_the_client_has_left(leaving, failure, stream):
    leaving.guard.caps.daily_usd = 2  # room for both, so that only the client's leaving keeps the second one unasked
    ask_and_leave(leaving, {"first": FAILURES[failure](), "second": httpx.Response(200, json=ANSWER)}, stream=stream)
    assert leaving.asked == ["first"]
    # A call that timed out was sent and may be billed, so its estimate stays; the others said they did no work.
    assert leaving.spent() == (usd(0.6) if failure == "a timeout" else 0)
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


# ------------------------------------------------------------------ a long prompt's privacy scan

async def longest_pause_while(work) -> float:
    """The longest time the event loop stood still while `work` ran: what every other caller waits."""
    worst, last = 0.0, time.monotonic()
    task = asyncio.ensure_future(work)
    while not task.done():
        await asyncio.sleep(0.005)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    await task
    return worst


@pytest.mark.anyio
async def test_other_requests_go_on_while_a_long_prompt_is_scanned():
    # Python's `re` holds the interpreter lock for a whole search, so a worker thread alone held everybody: about 0.8 s
    # at this size, 5 s at 5 MB. The best of three, as a busy machine can pause any process.
    long = body("the quick brown fox. " * 60_000, model="route/quick")  # 1.3 MB
    pauses = []
    for _ in range(3):
        async def ask():
            with pytest.raises(RoutingError):  # too long for the models of this config
                await decide(cfg(), long)
        pauses.append(await longest_pause_while(ask()))
        if pauses[-1] < 0.2:
            return
    pytest.fail(f"the event loop stood still for {min(pauses):.2f} s")


LONG = "x " * SCAN_INLINE_CHARS
OWN = Privacy(keywords=("Projekt Lüfter", "\ud83d"), patterns=(re.compile(r"(?a)case-\w+"), re.compile("^ticket", re.I | re.M)))


@pytest.mark.parametrize("text", [
    "", "nothing here", "ana.k@example.org", "card 4111 1111 1111 1111\r\nand more", "password: Hunter2x!\u2028next",
    "пароль от роутера Zr7!mKq2vP", "half an emoji \ud83d here", "projekt lu\u0308fter", "case-é case-12", "a\nTicket 5",
    "AKIA QZTT WRMM PLKD XNVB\x00", "-----BEGIN PRIVATE KEY-----"])
def test_a_scan_apart_finds_what_the_scan_here_finds(text):
    for privacy in (Privacy(), OWN, Privacy(builtin_detectors=False, keywords=("here",)), Privacy(enabled=False)):
        assert scanapart.detect_apart(text, privacy) == detect_sensitive(text, privacy)


@pytest.mark.parametrize("child", ["raise SystemExit(1)", "import sys; sys.stdin.buffer.readline(); print('[')",
                                   "import sys; sys.stdin.buffer.readline(); print('null')"])
def test_a_scan_apart_that_fails_is_done_here_before_anything_is_sent(tmp_path, monkeypatch, capsys, child):
    scanapart.close()
    monkeypatch.setattr(scanapart, "_CHILD", child)
    monkeypatch.setattr(scanapart, "_warned", False)
    setup = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    for _ in range(2):
        assert setup.ask(LONG + " password: Hunter2x!").status_code == 422  # no local model here may have it
    assert setup.asked == []
    assert capsys.readouterr().err.count("scanned inside the server") == 1


def test_a_scan_process_that_was_killed_is_replaced(monkeypatch):
    assert scanapart.detect_apart("ana.k@example.org", Privacy()) == ["email"]
    killed = scanapart._idle
    killed.proc.kill()
    killed.proc.wait()
    monkeypatch.setattr(scanapart, "detect_sensitive", None)  # not here: in a new process
    assert scanapart.detect_apart("ana.k@example.org", Privacy()) == ["email"]
    assert scanapart._idle is not killed


SLEEPS = "import time; time.sleep(60)"


def test_a_scan_process_that_never_answers_is_stopped_and_the_scan_done_here(tmp_path, monkeypatch, capsys):
    scanapart.close()
    monkeypatch.setattr(scanapart, "_CHILD", SLEEPS)
    monkeypatch.setattr(scanapart, "_warned", False)
    monkeypatch.setattr(scanapart, "LIMIT_S", 0.5, raising=False)
    monkeypatch.setattr(scanapart, "LIMIT_S_PER_MILLION", 0, raising=False)
    setup = Setup(tmp_path, {"first": httpx.Response(200, json=ANSWER)})
    started = time.monotonic()
    assert setup.ask(LONG + " password: Hunter2x!").status_code == 422  # found: the scan was not left out
    assert time.monotonic() - started < 30 and setup.asked == []
    assert "scanned inside the server" in capsys.readouterr().err


SERVER = f"""
import sys, uvicorn
from trioditis import scanapart
from trioditis.app import create_app
from tests.test_trioditis import cfg
scanapart._CHILD, scanapart.LIMIT_S, scanapart.LIMIT_S_PER_MILLION = {SLEEPS!r}, 3, 0
real = scanapart._Scanner.ask
def ask(self, text, privacy):
    print("scanning", flush=True)
    return real(self, text, privacy)
scanapart._Scanner.ask = ask
uvicorn.run(create_app(cfg()), port=int(sys.argv[1]), log_level="error", timeout_graceful_shutdown=1)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="stops the server with SIGINT")
def test_the_server_stops_while_a_scan_process_never_answers(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "HOME": str(tmp_path), "TRIODITIS_HOME": str(tmp_path / "hl")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    server = subprocess.Popen([sys.executable, "-c", SERVER, str(port)], env=env, cwd=tmp_path, stdout=subprocess.PIPE)
    try:
        for _ in range(300):
            try:
                client = socket.create_connection(("127.0.0.1", port), 1)
                break
            except OSError:
                time.sleep(0.1)
        data = json.dumps(body(LONG)).encode()
        client.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
                       b"Content-Length: %d\r\n\r\n" % (port, len(data)) + data)
        assert server.stdout.readline() == b"scanning\n"
        server.send_signal(signal.SIGINT)  # Ctrl-C; a SIGTERM ends it without waiting for its threads
        server.wait(25)
        client.close()
    finally:
        server.kill()
        server.wait()
        server.stdout.close()


def test_the_limit_leaves_room_for_a_slow_machine():
    # Measured on a busy laptop: 6 s for 2 million characters, 36 s for 15 million.
    assert scanapart.limit_s(2_000_000) >= 60 and scanapart.limit_s(15_000_000) >= 300


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to a group there")
def test_a_stop_signal_to_the_whole_group_does_not_end_a_scan(monkeypatch):
    scanapart.close()
    assert scanapart.detect_apart("ana.k@example.org", Privacy()) == ["email"]
    kept = scanapart._idle
    kept.proc.send_signal(signal.SIGTERM)
    time.sleep(0.3)
    monkeypatch.setattr(scanapart, "detect_sensitive", None)  # not here
    assert scanapart.detect_apart("ana.k@example.org", Privacy()) == ["email"] and scanapart._idle is kept


def test_scans_at_the_same_time_each_get_their_own_answer():
    asked = [LONG + end for end in ("ana.k@example.org", "nothing", "card 4111 1111 1111 1111")] * 3
    with ThreadPoolExecutor(9) as pool:
        found = list(pool.map(lambda t: scanapart.detect_apart(t, Privacy()), asked))
    assert found == [["email"], [], ["card_number"]] * 3
