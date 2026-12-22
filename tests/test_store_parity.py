# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The same history in a metrics.db and in Postgres gives the same reports, row for row and in the same order."""
from __future__ import annotations

import os
import random
import time

import pytest

from trioditis_metrics import db, plan
from trioditis_metrics.db import MetricsDB, daily_outcomes, latencies, latency_p50, usage

SERVER = os.environ.get("TRIODITIS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not SERVER, reason="needs TRIODITIS_TEST_DATABASE_URL (TESTING.md)")
# Names that sort differently by language rules and by bytes, and a missing one.
NAMES = ["claude-sonnet", "Claude-Haiku", "gpt_4", "gpt-4", "Ärger", "zeta", "a b", "a-b", "ab"]


class Cost(float):
    """Each database rounds an exact half in the seventh decimal its own way: costs may be a millionth of a dollar apart."""

    def __eq__(self, other):
        return abs(self - other) < 1.5e-6

    __hash__ = None


def rounded(report):
    return [r | {"cost": Cost(r["cost"])} if isinstance(r, dict) and "cost" in r else r for r in report] if isinstance(report, list) else report


@pytest.fixture(params=range(6))
def stores(request, tmp_path, url, monkeypatch):
    monkeypatch.setattr(db, "_locate", lambda target: target)  # the file stays a file (conftest.py)
    monkeypatch.setenv("TZ", ["UTC", "Europe/Belgrade", "America/St_Johns", "Asia/Kathmandu", "Australia/Lord_Howe",
                              "Pacific/Apia"][request.param])
    time.tzset()
    r, now = random.Random(request.param), 1_793_000_000.0  # late October 2026: clocks change in the window
    both = MetricsDB(tmp_path / "metrics.db"), MetricsDB(url)
    for _ in range(250):
        ts = now - r.choice([r.uniform(0, 300), r.uniform(0, 40 * 86400)])
        tokens = None if r.random() < .1 else {"prompt_tokens": r.choice([None, 0, r.randrange(5000)]), "completion_tokens": r.randrange(900),
                                               "cached_tokens": r.choice([None, 0, 512, True])}
        call = {"route": r.choice(NAMES), "model": r.choice(NAMES), "provider": r.choice([None, *NAMES[:4]]), "local": r.random() < .4,
                "status": r.choice([200, 200, 200, 400, 429, 502, None]), "latency_ms": r.choice([None, r.randrange(1, 9000)]), "usage": tokens,
                "cost": r.choice([None, 0, 0.0, 0.01, round(r.random() / 50, 7), r.random() / 1e6]), "unpriced": r.random() < .1,
                "failed_attempts": ["x"] * r.randrange(3), "sensitive": r.choice([[], ["email"], ["é", "'"]]),
                "session_fp": r.choice([None, "s1", "s2"]), "client": r.choice([None, "cline", "Aider"]),
                "finish_reason": r.choice([None, "stop", "length"]), "error": r.choice([None, "timeout"]), "prompt_fp": r.choice([None, "p1", "p2", "p3"])}
        for store in both:
            store.record(call, ts=ts)
    for who in ("cline", None):  # a tie between a name and none, alone in its window
        for store in both:
            store.record({"route": "r", "model": "m", "client": who, "provider": who, "session_fp": who, "status": 200}, ts=now + 10)
    events = [{"id": f"e{i}", "at": now - r.uniform(0, 30 * 86400), "source": r.choice(["claude-code", "Other"]), "model": r.choice(NAMES),
               "effort": r.choice([None, "high", "low"]), "task": r.choice([None, *NAMES[:3]]), "person": r.choice([None, "Ann", "bob"]),
               "tokens_in": r.choice([None, r.randrange(100)]), "tokens_out": r.choice([None, 5, 5]), "cache_read": r.choice([None, r.randrange(9000)]),
               "tokens_measured": 1, "suggested": r.choice([None, "gpt-4"]), "followed": r.choice([None, 0, 1]),
               "regenerated": r.choice([None, 0, 1]), "asked_again": r.choice([None, 0, 1]), "vote": r.choice([None, -1, 0, 1])} for i in range(200)]
    for store in both:
        with store.conn as c:
            for e in events:
                c.execute(f"INSERT INTO plan_usage ({', '.join(e)}) VALUES ({', '.join('?' * len(e))})", list(e.values()))  # noqa: S608
            for i in range(80):
                c.execute("INSERT INTO plan_meter (meter, model, at, percent, resets_at) VALUES (?,?,?,?,?)",
                          (["session", "Weekly", "weekly_all"][i % 3], ["", "Opus", "opus"][i % 7 % 3], now - i * 5000.5, i * 7 % 100, now + i // 9 * 9000))
    yield *both, now
    monkeypatch.undo()
    time.tzset()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="this system can't change its time zone while running")
def test_every_report_is_the_same_on_both_stores(stores):
    lite, pg, now = stores
    reports = {}
    for since, until in ((0, None), (now - 7 * 86400, None), (now - 20 * 86400, now - 86400), (now - 250, None), (now + 5, None)):
        window = f"{since}..{until}"
        for by in db.GROUPS:
            reports[f"usage by {by} {window}"] = lambda c, a=(since, until, by): usage(c, *a)
        for by in plan.GROUPS:
            reports[f"plan by {by} {window}"] = lambda c, a=(since, until, by): plan.plan_usage(c, *a)
        reports[f"one session {window}"] = lambda c, a=(since, until, "model", ["s1", "s2"]): usage(c, *a)
        for f in (daily_outcomes, plan.meter_rise, plan.meter_readings, plan.plan_messages, plan.signal_counts):
            reports[f"{f.__name__} {window}"] = lambda c, f=f, a=(since, until): f(c, *a)
        reports[f"latencies {window}"] = lambda c, a=(since, until): {m: sorted(v) for m, v in latencies(c, *a).items()}
        reports[f"p50 {window}"] = lambda c, s=since: [latency_p50(c, m, s) for m in NAMES]
    for name, report in reports.items():
        assert rounded(report(pg.conn)) == rounded(report(lite.conn)), name
    for f in ("spend_today", "spend_this_month", "unpriced_today", "unpriced_this_month"):
        assert getattr(lite, f)(now) == pytest.approx(getattr(pg, f)(now), abs=1e-12), f
    assert [{**r, "id": 0} for r in lite.recent(300)] == [{**r, "id": 0} for r in pg.recent(300)]
