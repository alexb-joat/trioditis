# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The estimate is on disk before a cloud call leaves: a call whose outcome is unknown keeps it, one that surely did
no work books nothing, and no call is counted twice."""
from __future__ import annotations

import asyncio
import builtins
import json
import sqlite3
import time

import httpx
import pytest

from tests.test_caps_with_retries import Setup, _env, usd  # noqa: F401 (_env sets the provider's key)
from trioditis.app import DecisionLog
from trioditis_metrics.db import MetricsDB

PRICE = {"input": 0, "output": 100}  # max_tokens 1000 -> an estimate of $0.10


def good(req=None) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"},
                                                  "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 1, "completion_tokens": 300}})  # $0.03


def raises(kind):
    def answer(req):
        raise kind("boom", request=req) if issubclass(kind, httpx.HTTPError) else kind()
    return answer


def rows(setup) -> list[dict]:
    return [r for r in reversed(setup.db.recent(100)) if not r["local"]]


def booked(setup) -> float:
    return sum(r["cost"] or 0 for r in rows(setup))


def setup(tmp_path, first, second=good, **kw) -> Setup:
    return Setup(tmp_path, {"first": first, "second": second}, price=PRICE, **kw)


@pytest.mark.parametrize("stream", [False, True])
def test_the_estimate_is_on_disk_while_the_provider_works(tmp_path, stream):
    seen = []

    def look(req):
        with sqlite3.connect(tmp_path / "metrics.db") as other:  # another process, as after a kill
            seen.extend(other.execute("SELECT cost, estimated FROM calls").fetchall())
        return good()
    s = setup(tmp_path, look)
    assert s.ask(stream=stream).status_code == 200
    assert seen == [(pytest.approx(0.1), 1)]
    assert len(rows(s)) == 1 and rows(s)[0]["estimated"] == (1 if stream else 0)  # settled on the same row


@pytest.mark.parametrize("kind", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError])
def test_a_sent_call_with_no_answer_keeps_its_estimate_beside_the_fallback(tmp_path, kind):
    s = setup(tmp_path, raises(kind))
    assert s.ask().status_code == 200
    assert [(r["model"], r["estimated"], r["status"]) for r in rows(s)] == [("first", 1, 502), ("second", 0, 200)]
    assert s.spent() == usd(0.13)
    assert s.last_line()["failed_attempts"][0]["usage_missing"] is True


def test_the_total_timeout_keeps_the_estimate_and_the_cap_trips(tmp_path):
    async def slow(req):
        await asyncio.sleep(2)
        return good()

    s = setup(tmp_path, good, daily=0.25, limits={"total_timeout_s": 0.3})
    s.serve(httpx.MockTransport(slow))
    codes = [s.ask().status_code for _ in range(4)]
    assert codes == [502, 502, 429, 429]
    assert booked(s) == usd(0.2)


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_a_call_that_never_reached_the_provider_books_nothing(tmp_path, kind):
    s = setup(tmp_path, raises(kind))
    assert s.ask().status_code == 200
    assert [r["model"] for r in rows(s)] == ["second"]
    assert s.spent() == usd(0.03)


@pytest.mark.parametrize("status", [401, 403, 404, 408, 429, 500, 502, 503, 529, 302])
def test_a_call_the_provider_refused_books_nothing(tmp_path, status):
    s = setup(tmp_path, httpx.Response(status, json={"error": "no"}))
    s.ask()
    assert [r["model"] for r in rows(s)] == ["second"]
    assert s.spent() == usd(0.03)


@pytest.mark.parametrize("status", [504, 524])
def test_a_gateway_that_gave_up_waiting_keeps_the_estimate(tmp_path, status):
    s = setup(tmp_path, httpx.Response(status, text="gateway timeout"))
    assert s.ask().status_code == 200
    assert s.spent() == usd(0.13)


def test_a_400_passed_to_the_client_leaves_one_row_without_a_cost(tmp_path):
    s = setup(tmp_path, httpx.Response(400, json={"error": "bad"}))
    assert s.ask().status_code == 400
    assert [(r["status"], r["cost"], r["estimated"]) for r in rows(s)] == [(400, None, 0)]


def test_a_call_cut_off_by_a_stop_stays_booked_after_a_restart(tmp_path):
    s = setup(tmp_path, raises(asyncio.CancelledError))  # what the end of the stop grace does to a call
    with pytest.raises(BaseException):  # noqa: B017, PT011
        s.ask()
    s.db.close()
    again = MetricsDB(tmp_path / "metrics.db")
    assert again.spend_today() == pytest.approx(0.1)
    assert again.recent(1)[0]["estimated"] == 1
    assert s.guard.pending() == 0  # held by the row now, not twice


def test_holds_of_dead_calls_end_with_their_day(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    db.open_call({"model": "m", "cost": 5.0, "estimated": True}, ts=time.time() - 40 * 86400)
    assert db.spend_today() == 0 and db.spend_this_month() == 0


def test_no_call_is_sent_when_its_estimate_cannot_be_saved(tmp_path):
    s = setup(tmp_path, good)
    with sqlite3.connect(tmp_path / "metrics.db") as c:
        c.execute("CREATE TRIGGER t BEFORE INSERT ON calls BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    assert s.ask().status_code == 429
    assert s.asked == []


def test_a_cost_that_cannot_be_written_leaves_the_estimate_and_replaces_it_later(tmp_path):
    def break_updates(req):
        with sqlite3.connect(tmp_path / "metrics.db") as c:
            c.execute("CREATE TRIGGER t BEFORE UPDATE ON calls BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        return good()
    s = setup(tmp_path, break_updates)
    assert s.ask().status_code == 200
    assert booked(s) == usd(0.1) and s.db.write_error
    with sqlite3.connect(tmp_path / "metrics.db") as c:
        c.execute("DROP TRIGGER t")
    s.db.record({"model": "x", "local": True})
    assert booked(s) == usd(0.03) and len(rows(s)) == 1 and not s.db.write_error


def test_a_decision_log_that_fails_loudly_does_not_stop_the_booking(tmp_path, monkeypatch):
    s = setup(tmp_path, good)

    def full(*args, **kw):
        raise OSError(28, "No space left on device")
    real = builtins.print
    monkeypatch.setattr("trioditis.app._append_private", full)
    monkeypatch.setattr(builtins, "print", full)  # stderr is on the same full disk
    try:
        status = s.ask().status_code
    finally:
        monkeypatch.setattr(builtins, "print", real)
    assert status == 200 and booked(s) == usd(0.03)


def test_the_log_is_tried_after_the_database(tmp_path, monkeypatch):
    s = setup(tmp_path, good)
    monkeypatch.setattr(DecisionLog, "write", lambda self, rec: (_ for _ in ()).throw(RuntimeError("log")))
    with pytest.raises(RuntimeError):
        s.ask()
    assert booked(s) == usd(0.03)


def test_an_older_record_keeps_its_figures(tmp_path):
    with sqlite3.connect(tmp_path / "metrics.db") as c:
        c.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, route TEXT NOT NULL, "
                  "model TEXT NOT NULL, local INTEGER NOT NULL, status INTEGER, latency_ms INTEGER, tokens_in INTEGER, "
                  "tokens_out INTEGER, cost REAL, fallbacks INTEGER NOT NULL DEFAULT 0, "
                  "sensitive TEXT NOT NULL DEFAULT '[]')")
        c.execute("INSERT INTO calls (ts, route, model, local, status, cost) VALUES (?, 'r', 'm', 0, 200, 0.5)",
                  (time.time(),))
    db = MetricsDB(tmp_path / "metrics.db")
    assert db.spend_today() == 0.5
    assert [r["estimated"] for r in db.recent()] == [0]
    assert db.usage(0)[0]["estimated_cost"] == 0


def test_usage_says_which_part_is_an_estimate(tmp_path):
    s = setup(tmp_path, raises(httpx.ReadTimeout))
    s.ask()
    by_model = {r["key"]: r for r in s.db.usage(0)}
    assert by_model["first"]["estimated_cost"] == pytest.approx(0.1)
    assert by_model["second"]["estimated_cost"] == 0
    assert json.dumps(by_model)


class Whole(httpx.AsyncByteStream):
    """A body the gate can relay as raw bytes, as from a network connection."""

    async def __aiter__(self):
        yield b'{"type": "error", "error": {"message": "no"}}'


def passthrough(s):
    return s.client.post("/v1/messages", headers={"x-api-key": "sk-test"},
                         json={"model": "first", "max_tokens": 1000, "messages": [{"role": "user", "content": "hi"}]})


@pytest.mark.parametrize("kind, cost", [(httpx.ReadTimeout, 0.1), (httpx.ConnectError, 0)])
def test_a_claude_code_call_on_a_key_keeps_its_estimate_only_if_it_was_sent(tmp_path, kind, cost):
    s = setup(tmp_path, raises(kind))
    assert passthrough(s).status_code == 502
    assert booked(s) == usd(cost)


@pytest.mark.parametrize("status, cost", [(401, 0), (429, 0), (504, 0.1)])
def test_a_claude_code_call_on_a_key_that_is_refused_books_nothing(tmp_path, status, cost):
    s = setup(tmp_path, httpx.Response(status, stream=Whole()))
    assert passthrough(s).status_code == status
    assert booked(s) == usd(cost) and len(rows(s)) == 1
