# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import pytest

from trioditis_metrics.db import MetricsDB, open_readonly, usage
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices


def mk_db() -> MetricsDB:
    return MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")


LOCAL_CALL = {"route": "code", "model": "qwen2.5-coder:7b", "local": True, "status": 200,
              "latency_ms": 3100, "usage": {"prompt_tokens": 1980, "completion_tokens": 410},
              "cost": 0.0, "sensitive": [], "failed_attempts": []}

CLOUD_CALL = {"route": "code", "model": "claude-sonnet", "local": False, "status": 200,
              "latency_ms": 6200, "usage": {"prompt_tokens": 3120, "completion_tokens": 840},
              "cost": 0.0219, "sensitive": [], "failed_attempts": ["local-coder"]}


def test_a_cloud_call_answered_while_the_store_cannot_be_written_counts_once_it_can():
    db = mk_db()
    guard = BudgetGuard(db, BudgetCaps(daily_usd=0.05, monthly_usd=15))
    db.record(CLOUD_CALL)
    with pytest.MonkeyPatch.context() as m:
        def fail(*_):
            raise sqlite3.OperationalError("disk I/O error")
        m.setattr(db, "_insert", fail)
        for call in (CLOUD_CALL, CLOUD_CALL | {"cost": None, "unpriced": True}, LOCAL_CALL):  # under way when the disk filled
            with pytest.raises(sqlite3.Error):
                db.record(call)
        assert "can't be written" in guard.check()
    db.record(LOCAL_CALL)  # writes work again
    assert db.write_error is None
    assert db.spend_today() == pytest.approx(2 * 0.0219) and db.unpriced_today() == 1
    assert "would be crossed" in guard.check(estimate=0.0219)
    db.record(LOCAL_CALL)
    assert db.spend_today() == pytest.approx(2 * 0.0219)  # added once


def test_many_kept_calls_are_stored_a_second_at_a_time_and_cloud_calls_are_held_until_the_last():
    db = mk_db()
    guard = BudgetGuard(db, BudgetCaps())
    db._missed = [(CLOUD_CALL, time.time() + i) for i in range(3)]
    with pytest.MonkeyPatch.context() as m:
        m.setattr("trioditis_metrics.db.MISSED_S", 0)  # the time is up after each one: a database far away
        for left in (2, 1):
            db.record(LOCAL_CALL)
            assert len(db._missed) == left and "can't be written" in guard.check()
        db.record(LOCAL_CALL)
    assert guard.check() is None and db.usage(0)[0]["calls"] == 3 and db.usage(0)[1]["calls"] == 3


def test_a_kept_call_with_text_no_database_takes_is_stored_and_blocks_no_later_record():
    db = mk_db()
    with pytest.MonkeyPatch.context() as m:
        def fail(*_):
            raise sqlite3.OperationalError("disk I/O error")
        m.setattr(db, "_insert", fail)
        with pytest.raises(sqlite3.Error):
            db.record(CLOUD_CALL | {"model": "m\ud83d", "finish_reason": "\ud83d", "prompt": "private"})  # half an emoji
        assert "private" not in repr(db._missed)  # with log_prompts on the record has the conversation, which no column takes
    db.record(LOCAL_CALL)
    assert db.write_error is None and db.spend_today() == pytest.approx(0.0219)
    assert ("m?", "?") in [(r["model"], r["finish_reason"]) for r in db.recent()]


def test_calls_in_one_step_of_the_clock_are_told_apart(monkeypatch):
    """Windows' clock moves in steps of 16 ms before Python 3.13: a kept call with the time of a stored one passed for it."""
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    db = mk_db()
    db.record(CLOUD_CALL)
    with pytest.MonkeyPatch.context() as m:
        def fail(*_):
            raise sqlite3.OperationalError("disk I/O error")
        m.setattr(db, "_insert", fail)
        for _ in range(2):
            with pytest.raises(sqlite3.Error):
                db.record(CLOUD_CALL)
    db.record(LOCAL_CALL)
    assert db.spend_today() == pytest.approx(3 * 0.0219)


def test_a_call_dropped_because_too_many_wait_is_said_once_per_outage(capsys):
    db = mk_db()
    with pytest.MonkeyPatch.context() as m:
        m.setattr("trioditis_metrics.db.MISSED_MAX", 2)
        for _ in range(2):
            with pytest.MonkeyPatch.context() as down:
                def fail(*_):
                    raise sqlite3.OperationalError("disk I/O error")
                down.setattr(db, "_insert", fail)
                for n in range(4):
                    with pytest.raises(sqlite3.Error):
                        db.record(CLOUD_CALL)
                    with pytest.raises(sqlite3.Error):
                        db.record(LOCAL_CALL)  # costs nothing, so it is never kept and never missed
                    assert capsys.readouterr().err.count("spending caps") == (n == 2)
            db.record(LOCAL_CALL)


def test_a_write_that_arrived_although_it_failed_is_not_added_again():
    db = mk_db()
    insert = db._insert

    def arrives_then_fails(*args):  # the connection drops after COMMIT was sent
        insert(*args)
        raise sqlite3.OperationalError("connection lost")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(db, "_insert", arrives_then_fails)
        with pytest.raises(sqlite3.Error):
            db.record(CLOUD_CALL)
    db.record(LOCAL_CALL)
    assert db.spend_today() == pytest.approx(0.0219)


class FastCommitTest(unittest.TestCase):
    """record() runs on the router's event loop: commits must not wait for a full disk sync (L1, 29 Nov load test)."""

    @pytest.mark.sqlite
    def test_write_ahead_log_without_a_sync_per_commit(self):
        db = mk_db()
        self.assertEqual(db.journal, "wal")
        self.assertEqual(db.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(db.conn.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL, not FULL (2)

    @pytest.mark.sqlite
    def test_read_only_readers_see_calls_while_open_and_after_close(self):
        """Lunete and `trioditis usage` open metrics.db with mode=ro, also through a link at the old folder."""
        db = mk_db()
        link = Path(tempfile.mkdtemp()) / "metrics.db"
        link.symlink_to(db.path)
        db.record(LOCAL_CALL)
        for path in (db.path, link):
            with open_readonly(path) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)
        db.record(CLOUD_CALL)
        db.close()
        for path in (db.path, link):
            with open_readonly(path) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 2)

    def test_a_file_system_without_wal_keeps_a_synced_journal(self):
        con = sqlite3.connect(":memory:")  # no write-ahead log possible: SQLite answers "memory"
        from trioditis_metrics.db import _fast_commits
        self.assertEqual(_fast_commits(con), "memory")
        self.assertEqual(con.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL left alone


class MetricsDBTest(unittest.TestCase):
    def test_record_and_recent(self):
        db = mk_db()
        db.record(LOCAL_CALL)
        db.record(CLOUD_CALL)
        rows = db.recent()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["model"], "claude-sonnet")  # most recent first
        self.assertEqual(rows[0]["fallbacks"], 1)
        self.assertEqual(json.loads(rows[0]["sensitive"]), [])
        self.assertEqual(rows[1]["tokens_in"], 1980)

    def test_local_calls_never_count_as_spend(self):
        db = mk_db()
        for _ in range(5):
            db.record(LOCAL_CALL)
        self.assertEqual(db.spend_today(), 0.0)

    def test_spend_today_sums_only_todays_cloud_calls(self):
        db = mk_db()
        now = time.time()
        yesterday = now - 36 * 3600
        db.record(CLOUD_CALL, ts=yesterday)
        db.record(CLOUD_CALL, ts=now)
        db.record(CLOUD_CALL, ts=now)
        self.assertAlmostEqual(db.spend_today(now), 0.0438, places=4)

    def test_spend_this_month_includes_whole_month(self):
        db = mk_db()
        now = time.mktime((2026, 10, 20, 12, 0, 0, 0, 0, -1))  # mid-month: "5 days ago" is the same month
        earlier_this_month = now - 5 * 24 * 3600
        db.record(CLOUD_CALL, ts=earlier_this_month)
        db.record(CLOUD_CALL, ts=now)
        self.assertAlmostEqual(db.spend_this_month(now), 0.0438, places=4)

    def test_sensitive_tags_round_trip(self):
        db = mk_db()
        db.record({**LOCAL_CALL, "sensitive": ["email", "api_key"]})
        self.assertEqual(json.loads(db.recent()[0]["sensitive"]), ["email", "api_key"])


class BudgetCapsTest(unittest.TestCase):
    def test_defaults_when_no_file(self):
        caps = BudgetCaps.load(Path(tempfile.mkdtemp()) / "missing.json")
        self.assertEqual(caps.daily_usd, 1.0)
        self.assertEqual(caps.monthly_usd, 15.0)

    def test_loads_overrides(self):
        p = Path(tempfile.mkdtemp()) / "budget.json"
        p.write_text(json.dumps({"daily_usd": 0.5, "monthly_usd": 8}))
        caps = BudgetCaps.load(p)
        self.assertEqual(caps.daily_usd, 0.5)
        self.assertEqual(caps.monthly_usd, 8.0)

    def test_a_malformed_file_is_a_problem_not_the_defaults(self):  # tests/test_caps_files.py has the rest
        p = Path(tempfile.mkdtemp()) / "budget.json"
        p.write_text("not json")
        self.assertIn("line 1", BudgetCaps.load(p).problem)


class BudgetGuardTest(unittest.TestCase):
    def test_allows_under_cap(self):
        db = mk_db()
        db.record(CLOUD_CALL)
        guard = BudgetGuard(db, BudgetCaps(daily_usd=1.0, monthly_usd=15.0))
        self.assertIsNone(guard.check())

    def test_blocks_once_daily_cap_hit(self):
        db = mk_db()
        for _ in range(10):
            db.record(CLOUD_CALL)  # 10 * 0.0219 = 0.219
        guard = BudgetGuard(db, BudgetCaps(daily_usd=0.2, monthly_usd=15.0))
        reason = guard.check()
        self.assertIsNotNone(reason)
        self.assertIn("daily cap", reason)

    def test_blocks_once_monthly_cap_hit_even_under_daily(self):
        # A cap so low that even today's single call exceeds it -- independent
        # of which day of the month the test happens to run on.
        db = mk_db()
        db.record(CLOUD_CALL)
        guard = BudgetGuard(db, BudgetCaps(daily_usd=5.0, monthly_usd=0.001))
        reason = guard.check()
        self.assertIsNotNone(reason)
        self.assertIn("monthly cap", reason)

    def test_local_only_usage_never_blocks(self):
        db = mk_db()
        for _ in range(50):
            db.record(LOCAL_CALL)
        guard = BudgetGuard(db, BudgetCaps(daily_usd=0.01, monthly_usd=0.01))
        self.assertIsNone(guard.check())


OLD_SCHEMA_03 = """CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, route TEXT NOT NULL,
model TEXT NOT NULL, local INTEGER NOT NULL, status INTEGER, latency_ms INTEGER, tokens_in INTEGER,
tokens_out INTEGER, cost REAL, fallbacks INTEGER NOT NULL DEFAULT 0, sensitive TEXT NOT NULL DEFAULT '[]',
provider TEXT, unpriced INTEGER NOT NULL DEFAULT 0)"""


def old_db() -> Path:
    """A metrics.db as Trioditis 0.3 left it: no session or client column."""
    path = Path(tempfile.mkdtemp()) / "metrics.db"
    con = sqlite3.connect(path)
    con.execute(OLD_SCHEMA_03)
    con.execute("INSERT INTO calls (ts, route, model, local, status, tokens_in, tokens_out, cost, provider) "
                "VALUES (?, 'code', 'claude-sonnet', 0, 200, 100, 50, 0.01, 'anthropic')", (time.time(),))
    con.commit()
    con.close()
    return path


class UsageTest(unittest.TestCase):
    @pytest.mark.sqlite
    def test_old_database_reads_and_then_migrates(self):
        path = old_db()
        con = open_readonly(path)  # a report on a 0.3 database: no new columns, no error
        self.assertEqual(usage(con, 0, by="client")[0]["key"], None)
        self.assertEqual(usage(con, 0, session_fp="abc"), [])
        con.close()
        db = MetricsDB(path)  # Trioditis 0.4 opening it adds the columns
        db.record({**CLOUD_CALL, "session_fp": "f" * 16, "client": "ninshubur"})
        self.assertEqual({r["key"] for r in db.usage(0, by="client")}, {None, "ninshubur"})

    def test_groups_errors_and_session_filter(self):
        db = mk_db()
        now = time.time()
        db.record({**CLOUD_CALL, "client": "ninshubur", "session_fp": "a" * 16}, ts=now)
        db.record({**CLOUD_CALL, "client": "ninshubur", "session_fp": "a" * 16, "status": 429, "usage": None,
                   "cost": None}, ts=now)
        db.record({**LOCAL_CALL, "client": "curl", "session_fp": "b" * 16}, ts=now)
        db.record({**CLOUD_CALL, "client": "ninshubur"}, ts=now - 3 * 86400)  # outside the window
        rows = {r["key"]: r for r in db.usage(now - 3600, by="client")}
        self.assertEqual(rows["ninshubur"]["calls"], 2)
        self.assertEqual(rows["ninshubur"]["errors"], 1)
        self.assertAlmostEqual(rows["ninshubur"]["cost"], 0.0219)
        self.assertEqual(rows["curl"]["local_calls"], 1)
        self.assertEqual(list(rows), ["ninshubur", "curl"])  # most expensive first
        only = db.usage(now - 3600, by="model", session_fp="a" * 16)
        self.assertEqual([(r["key"], r["calls"]) for r in only], [("claude-sonnet", 2)])
        self.assertEqual(db.usage(now - 3600, until=now - 1), [])
        with self.assertRaises(ValueError):
            db.usage(0, by="prompt")

    def test_outcomes_are_stored_and_counted(self):
        db = mk_db()
        now = time.time()
        db.record({**CLOUD_CALL, "finish_reason": "stop", "prompt_fp": "p1",
                   "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cached_tokens": 800}}, ts=now)
        db.record({**CLOUD_CALL, "finish_reason": "length", "prompt_fp": "p2"}, ts=now)
        db.record({**CLOUD_CALL, "status": 429, "usage": None, "error": "rate_limited", "prompt_fp": "p3"}, ts=now)
        db.record(LOCAL_CALL, ts=now)  # no finish reason, no cache report: unknown, not zero
        stored = db.recent(10)[-1]
        self.assertEqual((stored["finish_reason"], stored["prompt_fp"], stored["cached_tokens"]), ("stop", "p1", 800))
        self.assertEqual(db.recent(10)[1]["error"], "rate_limited")
        rows = {r["key"]: r for r in db.usage(now - 60)}
        sonnet = rows["claude-sonnet"]
        self.assertEqual((sonnet["finished"], sonnet["truncated"]), (2, 1))
        self.assertEqual((sonnet["cached_tokens"], sonnet["cache_base_tokens"]), (800, 1000))
        self.assertEqual((rows["qwen2.5-coder:7b"]["finished"], rows["qwen2.5-coder:7b"]["cache_base_tokens"]), (0, 0))

    def test_an_answer_asked_again_soon_counts_as_retried(self):
        db = mk_db()
        now = time.time()
        same = {**CLOUD_CALL, "prompt_fp": "p", "session_fp": "s", "client": "cline"}
        db.record(same, ts=now - 100)
        db.record(same, ts=now - 70)              # asked again 30 s later: the first one is "retried"
        db.record({**same, "client": "curl"}, ts=now - 60)  # another tool: not a retry of the cline call
        db.record(same, ts=now - 70 + 600)        # 10 minutes on: too late to count
        db.record({**same, "prompt_fp": "q", "status": 500, "usage": None}, ts=now - 50)
        db.record({**same, "prompt_fp": "q"}, ts=now - 40)  # a retry after an error is not a vote on an answer
        db.record(CLOUD_CALL, ts=now - 30)  # recorded before 0.6: no fingerprint, so not judged either way
        rows = db.usage(now - 3600, until=now + 3600)
        self.assertEqual((rows[0]["retried"], rows[0]["fingerprinted"]), (1, 5))

    @pytest.mark.sqlite
    def test_old_database_reads_outcomes_as_unknown(self):
        con = open_readonly(old_db())
        row = usage(con, 0)[0]
        con.close()
        self.assertEqual((row["finished"], row["truncated"], row["fingerprinted"], row["retried"],
                          row["cache_base_tokens"]), (0, 0, 0, 0, 0))

    @pytest.mark.sqlite
    def test_readonly_never_creates_a_database(self):
        missing = Path(tempfile.mkdtemp()) / "metrics.db"
        with self.assertRaises(sqlite3.OperationalError):
            open_readonly(missing)
        self.assertFalse(missing.exists())


class PricesTest(unittest.TestCase):
    def prices(self, table) -> Prices:
        path = Path(tempfile.mkdtemp()) / "prices.json"
        path.write_text(json.dumps(table))
        return Prices(path)

    def test_long_context_tier_applies_to_the_whole_call(self):
        p = self.prices({"haiku": {"input": 0.1, "output": 0.5,
                                   "long_context": {"threshold": 100000, "input": 0.5, "output": 2.5}}})
        self.assertAlmostEqual(p.estimate("haiku", 100000, 1000), (100000 * 0.1 + 1000 * 0.5) / 1e6)
        self.assertAlmostEqual(p.estimate("haiku", 100001, 1000), (100001 * 0.5 + 1000 * 2.5) / 1e6, delta=1e-6)
        self.assertAlmostEqual(p.cost("haiku", False, {"prompt_tokens": 150000, "completion_tokens": 10}),
                               (150000 * 0.5 + 10 * 2.5) / 1e6)
        self.assertIsNone(p.estimate("unknown", 10, 10))
        self.assertEqual(p.cost("anything", True, None), 0.0)

    def test_a_malformed_tier_is_ignored(self):
        p = self.prices({"m": {"input": 1, "output": 2, "long_context": {"threshold": "big", "input": 9}}})
        self.assertAlmostEqual(p.estimate("m", 10**6, 0), 1.0)


class ReservationTest(unittest.TestCase):
    def test_a_hold_counts_until_released(self):
        guard = BudgetGuard(mk_db(), BudgetCaps(daily_usd=1.0, monthly_usd=15.0))
        first, why = guard.reserve("cloud", 0.6)
        self.assertIsNotNone(first)
        self.assertIsNone(why)
        second, why = guard.reserve("cloud", 0.6)  # 0 spent + 0.6 pending + 0.6 > 1.0
        self.assertIsNone(second)
        self.assertIn("daily cap would be crossed", why)
        self.assertIn("$0.6000 pending", why)
        guard.release(first)
        self.assertEqual(guard.pending(), 0)
        again, why = guard.reserve("cloud", 0.6)
        self.assertIsNotNone(again)

    def test_spend_plus_estimate_over_the_cap_is_refused(self):
        db = mk_db()
        db.record({**CLOUD_CALL, "cost": 0.95})
        guard = BudgetGuard(db, BudgetCaps(daily_usd=1.0, monthly_usd=15.0))
        self.assertIsNone(guard.check("cloud", 0.04))
        self.assertIn("would be crossed", guard.check("cloud", 0.06))

    def test_provider_caps_count_only_that_providers_holds(self):
        guard = BudgetGuard(mk_db(), BudgetCaps(daily_usd=10, monthly_usd=10, providers={"a": {"daily_usd": 1.0}}))
        held, _ = guard.reserve("b", 0.9)
        self.assertIsNotNone(held)
        self.assertIsNotNone(guard.reserve("a", 0.9)[0])  # b's hold is not a's spend
        self.assertIn("a daily cap would be crossed", guard.reserve("a", 0.2)[1])

    def test_stale_holds_expire(self):
        guard = BudgetGuard(mk_db(), BudgetCaps(daily_usd=1.0, monthly_usd=15.0))
        held, _ = guard.reserve("cloud", 0.9)
        guard.hand_over(held)
        held.at -= BudgetGuard.RESERVATION_TTL_S + 1  # a stream that never reported back
        self.assertEqual(guard.pending(), 0)
        self.assertIsNotNone(guard.reserve("cloud", 0.9)[0])

    def test_caps_load_the_output_assumption(self):
        path = Path(tempfile.mkdtemp()) / "budget.json"
        path.write_text(json.dumps({"assume_output_tokens": 4000}))
        self.assertEqual(BudgetCaps.load(path).assume_output_tokens, 4000)
        self.assertEqual(BudgetCaps().assume_output_tokens, 1024)


if __name__ == "__main__":
    unittest.main()
