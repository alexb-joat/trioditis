# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Showing the work: the line per request (serve, watch) and the optional note in the answer."""

import io
import json
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import create_app
from trioditis.config import parse_config
from trioditis.showwork import line, reply_note, say, watch
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices

BASE = {
    "providers": {
        "ollama": {"base_url": "http://localhost:11434/v1", "local": True},
        "cloudco": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"},
    },
    "models": {
        "small": {"provider": "ollama", "id": "llama3.2:3b"},
        "big": {"provider": "cloudco", "id": "big-1"},
    },
    "routes": {"quick": {"models": ["big", "small"]}},
    "default_route": "quick",
    "logging": {"path": None},
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")


def client(handler, show_work=False, **logging):
    raw = json.loads(json.dumps(BASE))
    raw["logging"].update(logging)
    tmp = Path(tempfile.mkdtemp())
    metrics = MetricsDB(tmp / "metrics.db")
    app = create_app(parse_config(raw), transport=httpx.MockTransport(handler), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp / "prices.json"),
                     hardware_file=tmp / "hardware.json", accounts_file=tmp / "accounts.json", show_work=show_work)
    return TestClient(app, base_url="http://127.0.0.1:8787")


def answer(text="hello", **message):
    return {"id": "c1", "object": "chat.completion", "model": "x",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text, **message},
                         "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 40}}


def ask(text, **kw):
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **kw}


# ------------------------------------------------------------------ the line

def test_a_local_answer_names_model_provider_and_why_it_stayed_local():
    rec = {"ts": "2026-12-02T14:02:11+0100", "route": "code", "model": "local-coder", "status": 200,
           "latency_ms": 1400, "sensitive": ["email"], "local": True, "provider": "ollama",
           "usage": {"prompt_tokens": 830, "completion_tokens": 212}, "failed_attempts": [], "client": "cline"}
    out = line(rec)
    assert out.startswith("14:02:11  code       → local-coder ")
    for part in ("ollama · local", "1.4 s", "830→212 tok", "email found, kept local", "from cline"):
        assert part in out


def test_a_cloud_answer_after_a_failed_model_says_so():
    rec = {"ts": "2026-12-02T14:02:30+0100", "route": "writing", "model": "claude-sonnet", "status": 200,
           "latency_ms": 3200, "sensitive": [], "local": False, "provider": "anthropic",
           "failed_attempts": [{"model": "gpt", "status": 429}]}
    out = line(rec)
    assert "→ claude-sonnet" in out and "anthropic · cloud" in out and "after gpt 429" in out
    assert "kept local" not in out


def test_a_refusal_shows_the_detector_and_the_router_message():
    rec = {"ts": "2026-12-02T14:03:02+0100", "route": "reasoning", "model": None, "status": 422,
           "reasons": ["privacy: password_text", "no local model can serve this request"],
           "sensitive": ["password_text"], "error": "refused", "failed_attempts": []}
    out = line(rec)
    assert "✗ refused 422" in out and "password_text found" in out and "no local model can serve" in out


def test_a_record_from_before_the_provider_field_still_reads():
    out = line({"ts": "2026-11-30T09:00:00+0100", "route": "quick", "model": "small", "status": 200, "local": True})
    assert "→ small" in out and " local" in out


def test_the_line_never_holds_the_prompt():
    rec = {"ts": "2026-12-02T14:02:11+0100", "route": "quick", "model": "small", "status": 200, "local": True,
           "prompt": "my secret plan"}
    assert "secret plan" not in line(rec)


def test_a_console_that_cannot_show_arrows_gets_ascii():
    class Narrow(io.StringIO):
        def write(self, s):
            s.encode("ascii")  # raises like a cp1252 console would on "→"
            return super().write(s)
    out = Narrow()
    say("14:00:00  quick      → small  ollama · local", out)
    assert "-> small" in out.getvalue() and "ollama | local" in out.getvalue()


# ------------------------------------------------------------------ serve prints it

def test_serve_prints_one_line_per_request_and_the_log_names_the_provider(tmp_path, capsys):
    log = tmp_path / "decisions.jsonl"
    c = client(lambda req: httpx.Response(200, json=answer()), show_work=True, path=str(log))
    assert c.post("/v1/chat/completions", json=ask("hi")).status_code == 200
    printed = capsys.readouterr().out.strip().splitlines()
    assert len(printed) == 1 and "quick" in printed[0] and "→ big" in printed[0] and "cloudco · cloud" in printed[0]
    assert json.loads(log.read_text().splitlines()[-1])["provider"] == "cloudco"


def test_a_prompt_kept_local_says_which_detector_and_where(capsys):
    c = client(lambda req: httpx.Response(200, json=answer()), show_work=True)
    c.post("/v1/chat/completions", json=ask("mail me at ana@corp.example"))
    out = capsys.readouterr().out
    assert "→ small" in out and "ollama · local" in out and "email found, kept local" in out


def test_quiet_prints_nothing(capsys):
    c = client(lambda req: httpx.Response(200, json=answer()))
    c.post("/v1/chat/completions", json=ask("hi"))
    assert capsys.readouterr().out == ""


# ------------------------------------------------------------------ the note in the answer

def test_the_note_is_off_by_default():
    c = client(lambda req: httpx.Response(200, json=answer("hello")))
    assert c.post("/v1/chat/completions", json=ask("hi")).json()["choices"][0]["message"]["content"] == "hello"


def test_the_note_ends_a_text_answer_when_turned_on():
    c = client(lambda req: httpx.Response(200, json=answer("hello")), show_work_in_reply=True)
    text = c.post("/v1/chat/completions", json=ask("hi")).json()["choices"][0]["message"]["content"]
    assert text == "hello" + reply_note("quick", "big", "cloudco", False, [])
    assert text.endswith("— Trioditis: quick → big (cloudco · cloud)")


def test_the_note_leaves_a_tool_call_alone():
    call = [{"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    c = client(lambda req: httpx.Response(200, json=answer("", tool_calls=call)), show_work_in_reply=True)
    msg = c.post("/v1/chat/completions", json=ask("hi")).json()["choices"][0]["message"]
    assert msg["content"] == "" and msg["tool_calls"] == call


def sse(*events):
    return b"".join(b"data: " + (e if isinstance(e, bytes) else json.dumps(e).encode()) + b"\n\n" for e in events)


def chunk(delta, finish=None):
    return {"id": "c1", "object": "chat.completion.chunk", "model": "x",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def streamed(raw, pieces=7):
    """The upstream sends the stream in small pieces that cut events in half."""
    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(raw), pieces):
                yield raw[i:i + pieces]
    return lambda req: httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})


def contents(raw: bytes) -> list[str]:
    out = []
    for ev in raw.split(b"\n\n"):
        if ev.startswith(b"data: {"):
            d = json.loads(ev[6:])
            out.append((d["choices"][0]["delta"].get("content"), d["choices"][0]["finish_reason"]))
    return out


def test_the_note_comes_just_before_the_end_of_a_streamed_answer():
    raw = sse(chunk({"content": "hel"}), chunk({"content": "lo"}), chunk({}, "stop"), b"[DONE]")
    c = client(streamed(raw), show_work_in_reply=True)
    got = c.post("/v1/chat/completions", json=ask("hi", stream=True)).content
    note = reply_note("quick", "big", "cloudco", False, [])
    assert contents(got) == [("hel", None), ("lo", None), (note, None), (None, "stop")]
    assert got.endswith(b"data: [DONE]\n\n")


def test_text_in_the_finishing_chunk_goes_out_before_the_note():
    raw = sse(chunk({"content": "hel"}), chunk({"content": "lo"}, "stop"), b"[DONE]")
    c = client(streamed(raw), show_work_in_reply=True)
    got = c.post("/v1/chat/completions", json=ask("hi", stream=True)).content
    note = reply_note("quick", "big", "cloudco", False, [])
    assert contents(got) == [("hel", None), ("lo", None), (note, None), (None, "stop")]


def test_a_streamed_tool_call_gets_no_note():
    call = {"tool_calls": [{"index": 0, "id": "t1", "type": "function", "function": {"name": "f", "arguments": ""}}]}
    raw = sse(chunk(call), chunk({}, "tool_calls"), b"[DONE]")
    c = client(streamed(raw), show_work_in_reply=True)
    assert c.post("/v1/chat/completions", json=ask("hi", stream=True)).content == raw


# ------------------------------------------------------------------ trioditis watch

def rec(i):
    return json.dumps({"ts": f"2026-12-02T14:00:{i:02d}+0100", "route": "quick", "model": f"m{i}", "status": 200,
                       "local": True, "provider": "ollama"}) + "\n"


def test_watch_shows_the_last_requests_and_stops_with_no_follow(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text("".join(rec(i) for i in range(15)) + "not json\n")
    out = io.StringIO()
    assert watch(log, lines=3, follow=False, out=out) == 0
    shown = out.getvalue().splitlines()
    assert [s.split("→ ")[1].split()[0] for s in shown] == ["m12", "m13", "m14"]


def test_watch_follows_new_lines_and_the_move_at_the_size_cap(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text(rec(0))
    out = io.StringIO()
    steps = iter([
        lambda: log.open("a").write(rec(1)),
        lambda: log.open("a").write(rec(2)[:20]),  # half a line: waits
        lambda: log.open("a").write(rec(2)[20:]),
        lambda: (log.rename(tmp_path / "decisions.jsonl.1"), log.write_text(rec(3))),
    ])

    def stop():
        step = next(steps, None)
        if step is None:
            return True
        step()
        return False

    watch(log, lines=10, follow=True, poll_s=0, out=out, stop=stop)  # each step is followed by one look
    models = [s.split("→ ")[1].split()[0] for s in out.getvalue().splitlines()]
    assert models == ["m0", "m1", "m2", "m3"]


def test_watch_survives_the_log_moving_between_two_looks(tmp_path, monkeypatch):
    import trioditis.showwork as sw
    log = tmp_path / "decisions.jsonl"
    log.write_text(rec(0))
    real, calls = sw._ident, []

    def moved_once(path):
        calls.append(path)
        if len(calls) == 2:  # the first look after the start: the file is gone between the check and the read
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(sw, "_ident", moved_once)
    out = io.StringIO()
    steps = iter([lambda: None, lambda: log.open("a").write(rec(1))])

    def stop():
        step = next(steps, None)
        if step is None:
            return True
        step()
        return False

    assert watch(log, lines=10, follow=True, poll_s=0, out=out, stop=stop) == 0
    assert [s.split("→ ")[1].split()[0] for s in out.getvalue().splitlines()] == ["m0", "m1"]


def test_watch_without_a_log_says_where_it_looked(tmp_path, capsys):
    assert watch(tmp_path / "none.jsonl", follow=False) == 1
    assert "no decision log at" in capsys.readouterr().err


# ------------------------------------------------------------------ polish

def test_a_fast_answer_shows_milliseconds_not_zero_seconds():
    base = {"ts": "2026-12-02T14:02:11+0100", "route": "quick", "model": "small", "status": 200, "local": True}
    assert "  45 ms" in line({**base, "latency_ms": 45}) and "0.0 s" not in line({**base, "latency_ms": 45})
    assert "1.0 s" in line({**base, "latency_ms": 999.6}) and "2.3 s" in line({**base, "latency_ms": 2300})


def access(addr, path, status):
    import logging
    return logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d',
                             (addr, "POST", path, "1.1", status), None)


def test_uvicorn_repeats_no_chat_request_but_keeps_the_ones_serve_did_not_print():
    from trioditis.showwork import OneLinePerRequest
    f = OneLinePerRequest()
    f.mark(("127.0.0.1", 5001))
    assert not f.filter(access("127.0.0.1:5001", "/v1/chat/completions", 200))   # serve printed its own line
    assert f.filter(access("127.0.0.1:5001", "/v1/chat/completions", 401))       # the next one never reached it
    assert f.filter(access("127.0.0.1:5002", "/v1/models", 200))                 # other paths keep theirs
    f.mark(None)                                                                  # no client address: nothing to match
    assert f.shown == set()


def test_serve_marks_each_chat_request_for_the_access_filter(capsys):
    import logging
    c = client(lambda req: httpx.Response(200, json=answer()), show_work=True)
    filters = [f for f in logging.getLogger("uvicorn.access").filters if hasattr(f, "shown")]
    c.post("/v1/chat/completions", json=ask("hi"))
    assert any(f.shown for f in filters)
    for f in filters:
        logging.getLogger("uvicorn.access").removeFilter(f)


def test_watch_help_says_what_it_does():
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-m", "trioditis", "watch", "--help"], capture_output=True, text=True).stdout
    out = " ".join(out.split())  # argparse wraps to the terminal width
    assert "Never prompt text" in out and "Ctrl+C" in out


# ------------------------------------------------------------------ review fixes

def test_quiet_reads_yes_and_no(monkeypatch):
    from trioditis.envvars import env_flag
    for value, quiet in (("1", True), ("true", True), ("Yes", True), ("0", False), ("false", False), ("", False)):
        monkeypatch.setenv("TRIODITIS_QUIET", value)
        assert env_flag("QUIET") is quiet, value


def test_building_the_app_again_keeps_one_access_filter():
    import logging
    for _ in range(3):
        client(lambda req: httpx.Response(200, json=answer()), show_work=True)
    access = logging.getLogger("uvicorn.access")
    mine = [f for f in access.filters if hasattr(f, "shown")]
    assert len(mine) == 1
    client(lambda req: httpx.Response(200, json=answer()))  # quiet: none
    assert not [f for f in access.filters if hasattr(f, "shown")]


@pytest.mark.anyio
async def test_a_client_leaving_mid_stream_closes_the_relay_under_the_note():
    from trioditis.app import _note_in_stream
    closed = []

    async def relay():
        try:
            yield sse(chunk({"content": "hel"}))
            yield sse(chunk({"content": "lo"}))
        finally:
            closed.append(True)  # where usage and cost are recorded

    outer = _note_in_stream(relay(), "note")
    await outer.__anext__()
    await outer.aclose()  # the client left
    assert closed == [True]


def test_watch_started_mid_write_shows_that_request_once_it_is_complete(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text(rec(0) + rec(1)[:15])
    out = io.StringIO()
    steps = iter([lambda: log.open("a").write(rec(1)[15:])])
    watch(log, lines=10, poll_s=0, out=out, stop=lambda: next(steps, lambda: True)() is True)
    assert [s.split("→ ")[1].split()[0] for s in out.getvalue().splitlines()] == ["m0", "m1"]


def test_watch_shows_what_was_written_just_before_the_move(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text(rec(0))
    out = io.StringIO()

    def move():
        log.open("a").write(rec(1))  # written after the last look ...
        log.rename(tmp_path / "decisions.jsonl.1")  # ... then the size cap moved the file
        log.write_text(rec(2))

    steps = iter([move])
    watch(log, lines=10, poll_s=0, out=out, stop=lambda: next(steps, lambda: True)() is True)
    assert [s.split("→ ")[1].split()[0] for s in out.getvalue().splitlines()] == ["m0", "m1", "m2"]


def test_a_name_the_console_cannot_show_never_stops_watch():
    class Narrow(io.StringIO):
        encoding = "ascii"

        def write(self, s):
            s.encode("ascii")
            return super().write(s)
    out = Narrow()
    say("14:00:00  quick      → small  from klient-łódź", out)
    assert "from klient-?" in out.getvalue()
