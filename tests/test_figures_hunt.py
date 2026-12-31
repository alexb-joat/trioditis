# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Figures that were wrong (hunt of 25 December 2026): what the reports say, against what the record holds."""

import json
import os
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.test_metrics import old_db
from tests.test_refit import config
from tests.test_trioditis import body, make_client, ok
from trioditis import refit
from trioditis.__main__ import main
from trioditis.security import fingerprint
from trioditis_metrics import MetricsDB
from trioditis_metrics import db as metrics_db
from trioditis_metrics.plan import merge_meter, meter_rise


def record(path, n=20, **more):
    db = MetricsDB(path)
    for _ in range(n):
        db.record({"route": "r", "model": "m", "status": 200, "cost": 1.0,
                   "usage": {"prompt_tokens": 10, "completion_tokens": 1}, **more})
    db.close()
    return path


def cli(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main([str(a) for a in args])
    seen = capsys.readouterr()
    return e.value.code, seen.out, seen.err


def damaged(tmp_path):
    p = record(tmp_path / "metrics.db", 300)
    p.write_bytes(p.read_bytes()[:p.stat().st_size // 2])
    return p


def foreign(tmp_path):
    p = tmp_path / "metrics.db"
    p.write_bytes(b"not a database" * 500)
    return p


def no_permission(tmp_path):
    p = record(tmp_path / "metrics.db")
    os.chmod(p, 0)
    return p


def closed_folder(tmp_path):
    (tmp_path / "shut").mkdir()
    p = record(tmp_path / "shut" / "metrics.db")
    os.chmod(tmp_path / "shut", 0)
    return p


def readonly_folder(tmp_path):
    (tmp_path / "ro").mkdir()
    p = record(tmp_path / "ro" / "metrics.db")
    os.chmod(tmp_path / "ro", 0o500)
    return p


UNREADABLE = [(damaged, "back-up"), (foreign, "back-up")]
if os.name == "posix" and os.geteuid() != 0:  # root reads everything
    UNREADABLE += [(no_permission, "permission"), (closed_folder, "permission"), (readonly_folder, "copy")]


@pytest.mark.sqlite
@pytest.mark.parametrize("command", [["usage"], ["usage", "--json"], ["usage", "--outcomes"], ["usage", "--plan"], ["refit"]],
                         ids=" ".join)
@pytest.mark.parametrize("make, do", UNREADABLE, ids=lambda v: getattr(v, "__name__", v))
def test_a_record_that_cannot_be_read_is_never_no_calls(tmp_path, capsys, make, do, command):
    p = make(tmp_path)
    try:
        if command == ["refit"]:
            args = SimpleNamespace(db=str(p), out=str(tmp_path / "f.json"), notebook=str(tmp_path / "n.jsonl"),
                                   prices=None, days=28, json=False, dry_run=False)
            code = refit.run(config(), args)
            seen = capsys.readouterr()
            out, err = seen.out, seen.err
        else:
            code, out, err = cli(capsys, *command, "--db", p)
    finally:
        if p.parent != tmp_path:
            os.chmod(p.parent, 0o700)
    assert code == 1 and out == ""
    assert "cannot read the metrics database" in err and str(p) in err and do in err and "Traceback" not in err


@pytest.mark.sqlite
def test_a_locked_record_says_so(tmp_path, capsys):
    p = record(tmp_path / "metrics.db")
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("BEGIN EXCLUSIVE")
    try:
        code, out, err = cli(capsys, "usage", "--db", p)
    finally:
        c.rollback()
        c.close()
    assert code == 1 and out == "" and "locked" in err and "again" in err


@pytest.mark.sqlite
def test_a_record_nothing_was_written_to_is_still_no_calls(tmp_path, capsys):
    (tmp_path / "metrics.db").write_bytes(b"")
    code, out, _ = cli(capsys, "usage", "--db", tmp_path / "metrics.db")
    assert code == 0 and "no calls recorded yet" in out and "no metrics database" not in out
    assert cli(capsys, "usage", "--plan", "--db", tmp_path / "missing.db")[0] == 0


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "made-up")


def broken_cloud(tmp_path, n=11):
    """`big`, tried first, answers 503 every time; the next model answers. The record of n requests."""
    def handler(req):
        model = json.loads(req.content)["model"]
        return httpx.Response(503, json={"error": "overloaded"}) if model == "big-1" else ok(model)
    p = tmp_path / "metrics.db"
    db = MetricsDB(p)
    c = make_client(handler, metrics=db)
    seen = [c.post("/v1/chat/completions", json=body(f"python bug number {i}")).json()["model"] for i in range(n)]
    db.close()
    return p, seen


@pytest.mark.sqlite
def test_a_model_that_fails_every_time_is_named_with_its_failures(tmp_path, capsys):
    p, seen = broken_cloud(tmp_path)
    assert len(seen) == 11
    for more in ([], ["--outcomes"], ["--by", "day"]):
        code, out, _ = cli(capsys, "usage", "--db", p, *more)
        assert code == 0 and "failed tries" in out and "big 11 (503)" in out, out
    got = json.loads(cli(capsys, "usage", "--db", p, "--json")[1])
    assert got["failed_tries"] == {"big": {"tries": 11, "why": {"503": 11}}}
    assert got["total"]["calls"] == 11 and got["total"]["errors"] == 0  # as documented: a model did answer


def test_a_model_that_was_not_asked_has_no_failed_try(tmp_path):
    from trioditis_metrics.db import failed_tries
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        db.record({"route": "r", "model": "none", "status": 502, "session_fp": "s", "failed_attempts": [
            {"model": "capped", "error": "budget_blocked", "reason": "daily cap reached"}, {"model": "down", "error": "ConnectError"},
            {"model": "slow", "error": "total_timeout"}, {"model": "after", "error": "total_timeout"}]}, ts=1000)
        assert failed_tries(db.conn, 0) == {"down": {"tries": 1, "why": {"ConnectError": 1}},
                                            "slow": {"tries": 1, "why": {"total_timeout": 1}}}
        assert failed_tries(db.conn, 0, session_fp=["s"]) and not failed_tries(db.conn, 0, session_fp=["other"])
        assert not failed_tries(db.conn, 1001) and not failed_tries(db.conn, 0, until=1000)
    finally:
        db.close()


@pytest.mark.sqlite
def test_refit_names_the_failing_model_too(tmp_path, capsys):
    p, _ = broken_cloud(tmp_path)
    args = SimpleNamespace(db=str(p), out=str(tmp_path / "f.json"), notebook=str(tmp_path / "n.jsonl"),
                           prices=None, days=28, json=False, dry_run=False)
    assert refit.run(config(), args) == 0
    assert "big 11 (503)" in capsys.readouterr().out
    assert json.loads((tmp_path / "f.json").read_text())["failed_tries"]["big"]["tries"] == 11


@pytest.mark.parametrize("readings, rise, resets", [
    ([(50, 9000), (49, 9000), (50, 9000), (51, 9000)], 1, 0),       # one reading came late: the same window goes on
    ([(50, 9000), (49, 9200), (51, 9000)], 1, 0),                   # reset times a few minutes apart are the same window
    ([(50, 9000), (49, 27000), (50, 27000)], 50, 1),                # the reset time moved: a new window
    ([(50, None), (49, None), (51, None)], 1, 0),                   # no reset times in the file: a small dip came late
    ([(50, None), (44, None), (45, None)], 45, 1),                  # ... and a bigger drop is a reset
    ([(50, 9000), (2, 9000), (3, 9000)], 3, 1),                     # no late reading is that far off
])
def test_a_meter_reading_a_point_low_is_not_a_new_window(tmp_path, readings, rise, resets):
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        merge_meter(db.conn, [{"meter": "session", "at": 100.0 * i, "percent": p, "resets_at": r} for i, (p, r) in enumerate(readings)])
        [m] = meter_rise(db.conn, 0)
        assert (m["rise"], m["resets"], m["first"], m["last"]) == (rise, resets, readings[0][0], readings[-1][0])
    finally:
        db.close()


def test_a_slow_second_answer_is_still_asked_again(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        call = {"route": "r", "model": "m", "status": 200, "prompt_fp": "a", "client": "x"}
        db.record({**call, "latency_ms": 5000}, ts=1000)
        db.record({**call, "latency_ms": 150_000}, ts=1160)   # asked 10 s after the first answer
        db.record({**call, "prompt_fp": "b", "latency_ms": 5000}, ts=5000)
        db.record({**call, "prompt_fp": "b", "latency_ms": 5000}, ts=5130)  # asked 125 s after it: too late
        db.record({**call, "prompt_fp": "c"}, ts=9000)
        db.record({**call, "prompt_fp": "c"}, ts=9110)        # no latency recorded: judged by its end, as before
        [row] = db.usage(0)
        assert (row["retried"], row["fingerprinted"]) == (2, 6)
    finally:
        db.close()


def test_the_same_words_with_another_picture_are_another_request(tmp_path):
    def ask(c, picture):
        parts = [{"type": "text", "text": "describe this image"}]
        if picture:
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{picture}"}})
        assert c.post("/v1/chat/completions", json={"model": "big", "messages": [{"role": "user", "content": parts}]}).status_code == 200
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        c = make_client(lambda req: ok("big-1"), metrics=db)
        for picture in ("Y2F0", "aW52b2ljZQ==", "Y2F0", None):
            ask(c, picture)
            time.sleep(0.05)  # Windows' clock moves in steps of 16 ms before Python 3.13
        cat, invoice, cat_again, words = (r["prompt_fp"] for r in reversed(db.recent()))
        assert cat == cat_again and len({cat, invoice, words}) == 3
        assert words == fingerprint("describe this image", kind="prompt")  # text alone keeps the hash older records hold
        assert db.usage(0)[0]["retried"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("ms, median", [((100, 1000), 550), ((100, 200, 900), 200), ((5,), 5), ((100, 200, 400, 1000), 300)])
def test_the_routers_median_latency_is_the_median(tmp_path, ms, median):
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        for n in ms:
            db.record({"route": "r", "model": "m", "status": 200, "latency_ms": n})
        assert db.latency_p50("m", 0) == median
    finally:
        db.close()


@pytest.mark.sqlite
def test_two_processes_can_open_an_older_database_at_once(monkeypatch):
    path = old_db()
    real, others = metrics_db.columns, []

    def columns(conn, table):
        have = real(conn, table)
        if not others and not conn.in_transaction:  # between this look and the change, another process does the same
            others.append(True)
            MetricsDB(path).close()
        return have
    monkeypatch.setattr(metrics_db, "columns", columns)
    db = MetricsDB(path)
    try:
        assert others and "failed_tries" in real(db.conn, "calls") and not db.conn.in_transaction
        db.record({"route": "r", "model": "m", "status": 200})
        assert len(db.recent()) == 2
    finally:
        db.close()


def test_a_request_sent_before_this_one_is_not_asked_again(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        call = {"route": "r", "model": "m", "status": 200, "prompt_fp": "a", "client": "x"}
        db.record({**call, "latency_ms": 600_000}, ts=1100)  # asked at 500, ends last
        db.record({**call, "latency_ms": 5000}, ts=1005)     # asked at 1000, long after the first was
        [row] = db.usage(0)
        assert (row["retried"], row["fingerprinted"]) == (0, 2)
    finally:
        db.close()
