# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The Postgres metrics store (TRIODITIS_DATABASE_URL).

The first half needs no server. The second half runs only with TRIODITIS_TEST_DATABASE_URL set to a throwaway
database (TESTING.md); with it set, conftest.py also moves the store of every other metrics test to that server."""
from __future__ import annotations

import contextlib
import os
import socket
import sqlite3
import sys
import threading
import time

import pytest

from trioditis.__main__ import main
from trioditis_metrics import postgres
from trioditis_metrics.db import DEFAULT_PATH, MetricsDB, default_store, open_readonly, usage
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.plan import merge_events, merge_meter
from trioditis_metrics.postgres import DatabaseUrl, StoreError, translate

SECRET = "s3cr3t-Pa55"  # noqa: S105 (made up)
CLOUD = {"route": "code", "model": "claude-sonnet", "local": False, "status": 200, "latency_ms": 6200,
         "usage": {"prompt_tokens": 3120, "completion_tokens": 840}, "cost": 0.0219}
SERVER = os.environ.get("TRIODITIS_TEST_DATABASE_URL")
needs_server = pytest.mark.skipif(not SERVER, reason="needs TRIODITIS_TEST_DATABASE_URL (TESTING.md)")
needs_driver = pytest.mark.skipif(not SERVER and __import__("importlib.util").util.find_spec("psycopg") is None,
                                  reason="needs the postgres extra")


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---- which store -------------------------------------------------------------------------------------------------

def test_without_the_variable_the_store_is_the_file(monkeypatch):
    monkeypatch.delenv("TRIODITIS_DATABASE_URL", raising=False)
    assert default_store() == DEFAULT_PATH
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", "  ")  # a blank line in .env
    assert default_store() == DEFAULT_PATH


def test_the_variable_chooses_postgres_and_no_text_of_it_shows_the_password(monkeypatch):
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", f"postgresql://router:{SECRET}@db.example:5433/metrics?sslmode=require")
    store = default_store()
    assert isinstance(store, DatabaseUrl)
    assert str(store) == "Postgres at db.example:5433/metrics"
    assert SECRET not in f"{store} {store!r} {vars(store) if hasattr(store, '__dict__') else ''}"


@pytest.mark.parametrize("bad", [f"mysql://u:{SECRET}@h/db", f"host=h password={SECRET}", f"postgresql://u:{SECRET}#x@h/db",
                                 f"postgresql://u:{SECRET}/x@h:5432/db", f"postgresql://u:p@h:{SECRET}/db",
                                 f"postgresql://u:x@{SECRET}@h/db", f"postgresql://u:12?{SECRET}@h/db"])
def test_a_wrong_address_names_the_variable_and_the_fix_and_never_repeats_the_value(monkeypatch, bad):
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", bad)
    with pytest.raises(StoreError) as e:
        default_store()
    assert "TRIODITIS_DATABASE_URL" in str(e.value) and "postgresql://" in str(e.value)
    assert SECRET not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


@needs_driver
@pytest.mark.parametrize("bad", [f"postgresql://h/db?user=u&password={p}" for p in
                                 (f"{SECRET}%zz", f"zz%{SECRET}", f"x&{SECRET}", f"x {SECRET}", f"{SECRET}%00", f"{SECRET}%ff")]
                         + [f"postgresql://u:x@q?{SECRET}@h/db", f"postgresql://u:{SECRET}%ff@h/db", f"postgresql://u:{SECRET}\udcff@h/db"])
def test_an_address_the_driver_cannot_read_is_refused_without_repeating_any_of_it(bad):
    with pytest.raises(postgres.Unavailable) as e:
        open_readonly(DatabaseUrl(bad))
    assert "TRIODITIS_DATABASE_URL" in str(e.value) and "%26" in str(e.value)
    assert SECRET not in f"{e.value!r}" and e.value.__cause__ is None and e.value.__suppress_context__


def test_without_the_driver_the_error_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(StoreError, match=r"pip install 'trioditis\[postgres\]'"):
        open_readonly(DatabaseUrl("postgresql://u:p@127.0.0.1:1/db"))


def test_placeholders_become_the_drivers_and_a_percent_sign_survives():
    assert translate("SELECT 5 % 2 WHERE a = ? AND b = ?") == "SELECT 5 %% 2 WHERE a = %s AND b = %s"


@needs_driver
@pytest.mark.parametrize("command", [["usage"], ["usage", "--plan"], ["usage", "--json"]])
def test_a_report_on_an_unreachable_database_fails_in_one_plain_message(monkeypatch, capsys, command):
    port = closed_port()
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", f"postgresql://u:{SECRET}@127.0.0.1:{port}/db")
    with pytest.raises(SystemExit) as e:
        main(command)
    out = capsys.readouterr()
    assert e.value.code == 1 and out.out == ""  # never "no calls recorded yet": that would be a wrong answer
    assert f"127.0.0.1:{port}/db" in out.err and "TRIODITIS_DATABASE_URL" in out.err
    assert SECRET not in out.err and "Traceback" not in out.err


@needs_driver
def test_serve_stops_with_a_plain_message_when_the_database_is_unreachable(monkeypatch, capsys, tmp_path):
    port = closed_port()
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", f"postgresql://u:{SECRET}@127.0.0.1:{port}/db")
    config = tmp_path / "config.yaml"
    config.write_text("providers: {l: {base_url: 'http://127.0.0.1:11434/v1', local: true}}\nmodels: {m: {provider: l}}\n"
                      "routes: {quick: {models: [m]}}\ndefault_route: quick\nlogging: {path: null}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(config), "serve", "--port", str(closed_port())])
    assert "TRIODITIS_DATABASE_URL" in str(e.value) and f"127.0.0.1:{port}/db" in str(e.value)
    assert SECRET not in str(e.value)


# ---- on a server -------------------------------------------------------------------------------------------------

def kill_sessions(url) -> None:
    """End the store's connections from outside, as a server restart or an idle timeout does."""
    import psycopg
    name = url.secret.rsplit("=", 1)[1]
    with psycopg.connect(url.secret, autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s "
                  "AND pid <> pg_backend_pid()", (name,))


@needs_server
def test_a_call_is_stored_and_read_back_with_the_same_types(url):
    db = MetricsDB(url)
    assert db.record(CLOUD) == 1 and db.record(CLOUD) == 2
    row = db.recent()[0]
    assert (row["model"], row["tokens_in"], row["cost"]) == ("claude-sonnet", 3120, 0.0219)
    [r] = db.usage(0)
    assert r["calls"] == 2 and type(r["tokens_in"]) is int and type(r["cost"]) is float and r["cost"] == 0.0438
    assert abs(row["ts"] - time.time()) < 60  # a double, not a 4-byte real (which is off by up to 64 s)


@needs_server
def test_two_routers_share_one_spend(url):
    a, b = MetricsDB(url), MetricsDB(url)
    a.record({**CLOUD, "cost": 0.6})
    b.record({**CLOUD, "cost": 0.6})
    reason = BudgetGuard(a, BudgetCaps(daily_usd=1.0, monthly_usd=10.0)).check()
    assert reason and "daily cap reached ($1.2000" in reason


@needs_server
def test_routers_that_start_together_all_come_up(url):
    errors = []

    def start():
        try:
            MetricsDB(url).record(CLOUD)
        except Exception as err:  # noqa: BLE001 (reported below)
            errors.append(err)
    threads = [threading.Thread(target=start) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert open_readonly(url).execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 6


@needs_server
def test_a_dropped_connection_is_replaced_without_losing_or_doubling_a_call(url):
    db = MetricsDB(url)
    db.record(CLOUD)
    kill_sessions(url)
    db.record(CLOUD)
    kill_sessions(url)
    assert db.spend_since(0) == pytest.approx(0.0438)
    assert db.write_error is None


@needs_server
def test_days_follow_this_computers_clock_not_the_servers(url, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    time.tzset()
    try:
        db = MetricsDB(url)
        for ts in (time.mktime((2026, 9, 26, 23, 59, 0, 0, 0, -1)), time.mktime((2026, 9, 27, 0, 1, 0, 0, 0, -1)),
                   time.mktime((2026, 9, 27, 23, 59, 0, 0, 0, -1)), time.mktime((2026, 9, 28, 0, 1, 0, 0, 0, -1))):
            db.record(CLOUD, ts=ts)  # around the start of summer time there, 27 Sep 2026
        assert {r["key"]: r["calls"] for r in db.usage(0, by="day")} == {"2026-09-26": 1, "2026-09-27": 2, "2026-09-28": 1}
    finally:
        monkeypatch.undo()
        time.tzset()


@needs_server
def test_values_sqlite_accepts_do_not_stop_the_store(url):
    db = MetricsDB(url)
    db.record({**CLOUD, "model": "a\x00b", "status": True})  # a NUL from a JSON body; Postgres text can't hold one
    assert db.recent()[0]["model"] == "ab" and db.write_error is None


@needs_server
def test_a_failed_write_is_an_error_the_callers_already_handle_and_the_next_one_works(url):
    db = MetricsDB(url)
    with pytest.raises(sqlite3.Error):
        db.record({**CLOUD, "latency_ms": 2**80})
    assert db.write_error
    db.record(CLOUD)  # and stores the failed one, without the number that didn't fit: it cost money
    assert db.write_error is None and db.usage(0)[0]["calls"] == 2


@needs_server
def test_while_the_database_is_gone_cloud_calls_are_held_and_the_wait_is_not_paid_each_time(url, monkeypatch):
    db = MetricsDB(url)
    guard = BudgetGuard(db, BudgetCaps())
    assert guard.check() is None
    real, tries = db.conn._url, []
    db.conn._url = DatabaseUrl(f"postgresql://u:{SECRET}@127.0.0.1:{closed_port()}/gone")
    connect = postgres._connection_class().connect
    monkeypatch.setattr(postgres._connection_class(), "connect", lambda *a, **k: (tries.append(1), connect(*a, **k))[1])
    kill_sessions(url)
    tries.clear()
    for _ in range(5):
        reason = guard.check()
        assert reason and "can't be counted" in reason and SECRET not in reason
    with pytest.raises(sqlite3.Error):
        db.record(CLOUD)
    assert len(tries) == 1  # the event loop waits for one connection attempt, then fails fast for a while
    db.conn._url, db.conn._retry_at = real, 0.0
    db.record(CLOUD)
    assert guard.check() is None  # back by itself, no restart


@needs_server
def test_a_report_never_writes(url):
    MetricsDB(url)
    with pytest.raises(sqlite3.Error, match="read-only"):
        open_readonly(url).execute("DELETE FROM calls")


@needs_server
def test_a_report_on_a_database_no_router_has_used_says_so(url, monkeypatch, capsys):
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", url.secret)
    with pytest.raises(SystemExit) as e:
        main(["usage"])
    assert e.value.code == 0 and "no calls recorded yet" in capsys.readouterr().out


@needs_server
def test_usage_reads_the_store_the_variable_names(url, monkeypatch, capsys):
    MetricsDB(url).record(CLOUD)
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", url.secret)
    with pytest.raises(SystemExit):
        main(["usage"])
    assert "claude-sonnet" in capsys.readouterr().out


@needs_server
def test_an_index_serves_the_spend_queries(url):
    db = MetricsDB(url)
    names = {r[0] for r in db.conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")}
    assert {"idx_calls_ts", "idx_calls_session", "idx_calls_prompt"} <= names
    assert usage(db.conn, 0) == []


class Line:
    """A TCP line to the test server that can go silent: still connected, nothing passed on. A frozen server or a
    network that drops packets looks like this; a closed port doesn't."""

    def __init__(self, host: str, port: int):
        self.target, self.silent = (host, port), threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                a, _ = self.listener.accept()
            except OSError:
                return
            b = socket.create_connection(self.target)
            for src, dst in ((a, b), (b, a)):
                threading.Thread(target=self._pass, args=(src, dst), daemon=True).start()

    def _pass(self, src, dst):
        try:
            while data := src.recv(65536):
                while self.silent.is_set():
                    time.sleep(0.02)
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            s.close()


@needs_server
def test_a_database_that_goes_silent_holds_the_router_a_few_seconds_not_forever(url, monkeypatch):
    from urllib.parse import urlsplit
    server = urlsplit(url.secret)
    line = Line(server.hostname, server.port or 5432)
    monkeypatch.setattr("trioditis_metrics.postgres.STATEMENT_TIMEOUT_MS", 500)
    monkeypatch.setattr("trioditis_metrics.postgres.CONNECT_TIMEOUT_S", 2)   # libpq's lowest
    db = MetricsDB(DatabaseUrl(url.secret.replace(f"{server.hostname}:{server.port}", f"127.0.0.1:{line.port}")))
    try:
        guard = BudgetGuard(db, BudgetCaps())
        db.record(CLOUD)
        line.silent.set()
        started = time.monotonic()
        assert "can't be counted" in guard.check()
        first = time.monotonic() - started
        for _ in range(20):
            assert guard.check()
            with pytest.raises(sqlite3.Error):
                db.record(CLOUD)
        assert first < 10 and time.monotonic() - started < first + 1  # one wait, then it fails at once for a while
        line.silent.clear()
        db.conn._retry_at = 0.0
        db.record(CLOUD)
        assert guard.check() is None and db.usage(0)[0]["calls"] == 22  # the 20 cloud calls answered meanwhile too
    finally:
        line.silent.clear()
        line.listener.close()


# ---- faults ------------------------------------------------------------------------------------------------------

def kill_after(db, monkeypatch, start: str) -> list:
    """End the session from outside right after the first statement that begins with `start` has run."""
    send, killed = db.conn._send, []

    def and_kill(sql, args):
        done = send(sql, args)
        if sql.startswith(start) and not killed:
            killed.append(sql)
            kill_sessions(db.conn._url)
        return done
    monkeypatch.setattr(db.conn, "_send", and_kill)
    return killed


@needs_server
@pytest.mark.parametrize("after", ["BEGIN", "INSERT"])
def test_a_session_killed_in_the_middle_of_a_write_keeps_nothing_and_the_next_call_counts_both(url, monkeypatch, after):
    db = MetricsDB(url)
    db.record(CLOUD)
    killed = kill_after(db, monkeypatch, after)
    with pytest.raises(sqlite3.Error):
        db.record(CLOUD)
    assert killed and db.write_error and "can't be counted" not in db.write_error
    assert db.spend_since(0) == pytest.approx(0.0219)  # not half a write, and not sent a second time
    db.record(CLOUD)
    assert db.write_error is None and db.usage(0)[0]["calls"] == 3


@needs_server
def test_a_session_killed_between_two_limits_keeps_neither(url, monkeypatch):
    db = MetricsDB(url)
    killed = kill_after(db, monkeypatch, "INSERT INTO provider_limits")
    two = {n: {"limit": 10, "remaining": 5, "reset_at": None} for n in ("requests", "tokens")}
    with pytest.raises(sqlite3.Error):
        db.record_limits("anthropic", two)
    assert killed and db.conn.execute("SELECT COUNT(*) FROM provider_limits").fetchone()[0] == 0
    db.record_limits("anthropic", two)
    assert db.conn.execute("SELECT COUNT(*) FROM provider_limits").fetchone()[0] == 2


def at_once(*jobs) -> list:
    errors = []

    def run(job):
        try:
            job()
        except Exception as err:  # noqa: BLE001 (returned)
            errors.append(err)
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    return errors


@needs_server
def test_two_routers_writing_at_once_lose_and_double_nothing(url):
    a, b = MetricsDB(url), MetricsDB(url)

    def many(db):
        for _ in range(100):
            db.record(CLOUD)
    assert at_once(lambda: many(a), lambda: many(b)) == []
    [r] = a.usage(0)
    assert r["calls"] == 200 and r["cost"] == pytest.approx(200 * 0.0219)


@needs_server
def test_limits_listed_in_another_order_by_another_router_do_not_deadlock(url, monkeypatch):
    a, b = MetricsDB(url), MetricsDB(url)
    meet = threading.Barrier(2)
    for db in (a, b):
        def waiting(sql, args, send=db.conn._send, met=[]):  # noqa: B006 (one list per router)
            done = send(sql, args)
            if sql.startswith("INSERT INTO provider_limits") and not met:
                met.append(True)
                with contextlib.suppress(threading.BrokenBarrierError):
                    meet.wait(1)  # both hold their first row, if nothing made one wait for the other
            return done
        monkeypatch.setattr(db.conn, "_send", waiting)
    one = {"limit": 10, "remaining": 5, "reset_at": None}
    assert at_once(lambda: a.record_limits("p", {"requests": one, "tokens": one}),
                   lambda: b.record_limits("p", {"tokens": one, "requests": one})) == []


def message(i: int) -> dict:
    return {"id": f"m{i}", "at": 1_700_000_000.0 + i, "source": "claude-code", "model": "claude-sonnet", "tokens_in": 10, "tokens_measured": 1}


@needs_server
def test_two_imports_of_the_same_messages_at_once_both_succeed(url):
    a, b = MetricsDB(url), MetricsDB(url)
    events = [message(i) for i in range(50)]
    reading = {"meter": "session", "at": 1_700_000_000.0, "percent": 10.0}

    def load(db):
        with db.conn:
            merge_events(db.conn, events)
            merge_meter(db.conn, [reading])
    for _ in range(5):
        a.conn.execute("DELETE FROM plan_usage")
        a.conn.execute("DELETE FROM plan_meter")
        assert at_once(lambda: load(a), lambda: load(b)) == []
    assert a.conn.execute("SELECT COUNT(*) FROM plan_usage").fetchone()[0] == 50
