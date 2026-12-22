# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis migrate --to-postgres`: the calls already in metrics.db go into the Postgres database, so moving to it
in the middle of a month doesn't start the spending caps from zero. The file itself is only read."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time

import pytest

from trioditis.__main__ import main
from trioditis_metrics import copycalls, db
from trioditis_metrics.db import MetricsDB, open_readonly, usage
from trioditis_metrics.guard import BudgetCaps, BudgetGuard

SERVER = os.environ.get("TRIODITIS_TEST_DATABASE_URL")
needs_server = pytest.mark.skipif(not SERVER, reason="needs TRIODITIS_TEST_DATABASE_URL (TESTING.md)")
CLOUD = {"route": "code", "model": "claude-sonnet", "provider": "anthropic", "local": False, "status": 200, "latency_ms": 6200,
         "usage": {"prompt_tokens": 3120, "completion_tokens": 840, "cached_tokens": 1024}, "cost": 0.0219,
         "session_fp": "a1b2c3", "client": "cline", "finish_reason": "stop", "prompt_fp": "d4e5f6"}


@pytest.fixture(autouse=True)
def _files_stay_files(monkeypatch):
    """conftest.py sends every metrics.db to the test server; here the file is the point."""
    monkeypatch.setattr(db, "_locate", lambda target: db.default_store() if target is None else target)


@pytest.fixture
def old(tmp_path):
    """A metrics.db with a history: calls, a rate limit and plan usage."""
    path = tmp_path / "old" / "metrics.db"
    store = MetricsDB(path)
    now = time.time()
    for i in range(1203):  # more than one batch
        store.record(CLOUD | {"cost": 0.01}, ts=now - i * 0.25)
    store.record({"route": "quick", "model": "qwen", "local": True, "status": None, "error": "timeout"}, ts=now - 90 * 86400)
    store.record_limits("anthropic", {"requests": {"limit": 50, "remaining": 49, "reset_at": now + 60}}, seen=now)
    with store.conn as c:
        c.execute("INSERT INTO plan_usage (id, at, source, model, tokens_in) VALUES ('e1', ?, 'claude-code', 'claude-opus', 12)", (now,))
        c.execute("INSERT INTO plan_meter (meter, model, at, percent) VALUES ('session', '', ?, 41.5)", (now,))
        c.execute("INSERT INTO plan_files (path_fp, size, mtime) VALUES ('f1', 900, ?)", (now,))
    store.close()
    return path


def command(monkeypatch, url, *args) -> int:
    if url is not None:
        monkeypatch.setenv("TRIODITIS_DATABASE_URL", url.secret)
    with pytest.raises(SystemExit) as e:
        main(["migrate", "--to-postgres", *map(str, args)])
    return e.value.code


def test_without_the_variable_it_says_what_to_set(monkeypatch, capsys, old):
    monkeypatch.delenv("TRIODITIS_DATABASE_URL", raising=False)
    assert command(monkeypatch, None, "--db", old) == 1
    err = capsys.readouterr().err
    assert "TRIODITIS_DATABASE_URL" in err and "nothing copied" in err


def test_a_flag_that_only_fits_the_copy_is_refused_without_it(capsys, tmp_path):
    with pytest.raises(SystemExit) as e:
        main(["migrate", "--db", str(tmp_path / "metrics.db")])
    assert e.value.code == 2 and "--to-postgres" in capsys.readouterr().err


@needs_server
def test_the_spend_and_every_row_arrive(monkeypatch, capsys, old, url):
    before = hashlib.sha256(old.read_bytes()).hexdigest()
    assert command(monkeypatch, url, "--db", old) == 0
    out = capsys.readouterr().out
    assert "1,204 calls" in out and "$12.03" in out
    new, src = MetricsDB(url), open_readonly(old)
    for table in copycalls.TABLES:
        columns = ", ".join(sorted(db.columns(src, table) - {"id"} if table == "calls" else db.columns(src, table)))
        query = f"SELECT {columns} FROM {table} ORDER BY {columns}"  # noqa: S608
        key = [tuple(map(str, r)) for r in src.execute(query)]
        assert sorted(tuple(map(str, r)) for r in new.conn.execute(query)) == sorted(key) != []
    assert new.spend_this_month() == pytest.approx(MetricsDB(old).spend_this_month())
    assert hashlib.sha256(old.read_bytes()).hexdigest() == before


@needs_server
def test_a_cap_the_month_has_reached_still_holds_after_the_move(monkeypatch, old, url):
    caps = BudgetCaps(daily_usd=1000.0, monthly_usd=5.0)
    assert BudgetGuard(MetricsDB(url), caps).check() is None  # what an empty record lets through
    command(monkeypatch, url, "--db", old)
    assert "monthly" in BudgetGuard(MetricsDB(url), caps).check()


@needs_server
def test_running_it_again_adds_only_what_is_new(monkeypatch, capsys, old, url):
    """The new router may have answered calls already, and the old one may have gone on after the first copy."""
    MetricsDB(url).record(CLOUD | {"model": "claude-haiku", "cost": 1.0})
    command(monkeypatch, url, "--db", old)
    late = MetricsDB(old)
    late.record(CLOUD | {"cost": 2.0})
    late.close()
    capsys.readouterr()
    assert command(monkeypatch, url, "--db", old) == 0
    assert "1 call " in capsys.readouterr().out
    assert command(monkeypatch, url, "--db", old) == 0
    assert "nothing to copy" in capsys.readouterr().out
    rows = usage(MetricsDB(url).conn, 0)
    assert sum(r["calls"] for r in rows) == 1206
    assert sum(r["cost"] for r in rows) == pytest.approx(12.03 + 3.0)


@needs_server
def test_two_calls_with_the_same_time_and_model_both_arrive(monkeypatch, tmp_path, url):
    path, now = tmp_path / "two" / "metrics.db", time.time()
    store = MetricsDB(path)
    for _ in range(2):
        store.record(CLOUD | {"route": "co\0de"}, ts=now)  # Postgres keeps it without the NUL: still the same call
    store.close()
    command(monkeypatch, url, "--db", path)
    command(monkeypatch, url, "--db", path)
    assert len(MetricsDB(url).recent()) == 2


@needs_server
def test_the_dry_run_says_what_would_be_copied_and_writes_nothing(monkeypatch, capsys, old, url):
    assert command(monkeypatch, url, "--db", old, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "would copy 1,204 calls" in out and "nothing written (dry run)" in out
    assert not db.columns(open_readonly(url), "calls")  # not even the tables


@needs_server
def test_a_newer_rate_limit_in_postgres_is_kept(monkeypatch, old, url):
    MetricsDB(url).record_limits("anthropic", {"requests": {"limit": 50, "remaining": 3}}, seen=time.time() + 60)
    command(monkeypatch, url, "--db", old)
    assert [r["remaining"] for r in MetricsDB(url).limits()] == [3]


@needs_server
def test_a_file_from_before_0_4_is_copied_with_the_columns_it_has(monkeypatch, tmp_path, url):
    path = tmp_path / "metrics.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, route TEXT NOT NULL, model TEXT NOT NULL, "
              "local INTEGER NOT NULL, status INTEGER, latency_ms INTEGER, tokens_in INTEGER, tokens_out INTEGER, cost REAL, "
              "fallbacks INTEGER NOT NULL DEFAULT 0, sensitive TEXT NOT NULL DEFAULT '[]')")
    c.execute("INSERT INTO calls (ts, route, model, local, cost) VALUES (?, 'code', 'gpt', 0, 0.5)", (time.time(),))
    c.commit()
    c.close()
    assert command(monkeypatch, url, "--db", path) == 0
    assert [(r["model"], r["cost"], r["client"], r["unpriced"]) for r in MetricsDB(url).recent()] == [("gpt", 0.5, None, 0)]


@needs_server
def test_a_failure_partway_leaves_nothing_behind(monkeypatch, capsys, old, url):
    MetricsDB(url)
    real = copycalls._insert

    def fails_late(conn, table, *rest):
        if table == copycalls.TABLES[-1]:
            raise sqlite3.OperationalError("the server went away")
        return real(conn, table, *rest)
    monkeypatch.setattr(copycalls, "_insert", fails_late)
    assert command(monkeypatch, url, "--db", old) == 1
    assert "nothing copied" in capsys.readouterr().err
    assert MetricsDB(url).recent() == []


@needs_server
@pytest.mark.parametrize("what", ["missing", "not a database", "empty"])
def test_a_file_that_holds_no_record_is_a_plain_message(monkeypatch, capsys, tmp_path, url, what):
    path = tmp_path / "metrics.db"
    if what != "missing":
        path.write_bytes(b"x" * 5000 if what == "not a database" else b"")
    code = command(monkeypatch, url, "--db", path)
    out = capsys.readouterr()
    assert code == 1 and str(path) in out.err and "Traceback" not in out.err


@needs_server
def test_check_points_to_the_copy_while_postgres_is_empty(monkeypatch, old, url):
    from trioditis import __main__ as cli
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", url.secret)
    monkeypatch.setattr(db, "DEFAULT_PATH", old)
    assert any("trioditis migrate --to-postgres" in line for line in cli._store_lines())
    command(monkeypatch, url, "--db", old)
    assert not any("--to-postgres" in line for line in cli._store_lines())
