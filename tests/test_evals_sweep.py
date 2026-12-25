# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The measuring commands on small invented data, against figures worked out by hand."""

import pytest

from trioditis.planfit import fit_meter
from trioditis_metrics import MetricsDB
from trioditis_metrics.plan import merge_meter, meter_rise

STEP = 300.0
RESET = 900_000.0


def plan_days(pattern, repeat=5, points=2.0):
    """Readings five minutes apart and one message per active step. `pattern` holds (active, how many points low
    the reading is). Every message costs `points` points and 0.2M tokens."""
    readings, messages, at, level = [(0.0, 10.0, RESET)], [], 0.0, 10.0
    for active, low in pattern * repeat:
        at += STEP
        if active:
            level += points
            messages.append({"at": at - 50, "model": "m", "effort": "high", "tokens_in": 0, "tokens_out": 200_000,
                             "cache_write": 0, "cache_read": 0})
        readings.append((at, level - low, RESET))
    return readings, messages


def test_a_late_meter_reading_does_not_make_a_model_look_heavier():
    quiet = [(False, 0), (False, 0)]
    readings, messages = plan_days([*quiet, (True, 0), (True, 0), (True, 3), (True, 0), (True, 0), *quiet])
    m = fit_meter(readings, messages, "2026-12-25")
    e = m["groups"]["m high"]
    assert e["rise"] == 50 == readings[-1][1] - readings[0][1]  # what the meter really rose
    assert e["per_mtok"]["value"] == pytest.approx(10)          # 2 points for 0.2M tokens
    assert "reset" not in m["steps"]


def test_a_late_meter_reading_is_not_use_by_someone_else():
    readings = [(i * STEP, p, RESET) for i, p in enumerate([50.0, 50.0, 49.0, 50.0, 50.0, 49.0, 50.0])]
    assert fit_meter(readings, [], "2026-12-25")["untracked"]["points"] == 0


# The first window ends at 1,000; another session still shows it, at 90%, in a reading taken at 1,200.
OLD_WINDOW = [(600.0, 88.0, 1000.0), (900.0, 90.0, 1000.0), (1100.0, 2.0, 19_000.0), (1200.0, 90.0, 1000.0),
              (1300.0, 3.0, 19_000.0)]


@pytest.mark.sqlite
def test_a_reading_of_a_window_that_has_ended_adds_nothing(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        merge_meter(db.conn, [{"meter": "session", "at": a, "percent": p, "resets_at": r} for a, p, r in OLD_WINDOW])
        [m] = meter_rise(db.conn, 0)
        assert (m["rise"], m["resets"], m["readings"]) == (5, 1, 5)  # 88 to 90, then 0 to 3
    finally:
        db.close()


def test_the_plan_fit_leaves_out_a_reading_of_a_window_that_has_ended():
    assert fit_meter(OLD_WINDOW, [], "2026-12-25")["steps"] == {"idle": 2, "reset": 1}


def test_a_reset_time_moved_earlier_by_the_provider_is_still_a_new_window():
    moved = [(600.0, 50.0, 90_000.0), (900.0, 1.0, 50_000.0), (1200.0, 4.0, 50_000.0)]
    assert fit_meter(moved, [], "2026-12-25")["steps"] == {"reset": 1, "idle": 1}


def test_a_message_without_token_counts_does_not_hide_the_other_weights():
    readings, messages = plan_days([(False, 0), (False, 0), (True, 0), (True, 0), (False, 0), (False, 0)], repeat=6)
    at, level = readings[-1][0], readings[-1][1]
    for i, up in enumerate((0, 0, 1, 1, 1), start=1):
        readings.append((at + i * STEP, level + up, RESET))
    messages.append({"at": at + 3 * STEP - 50, "model": "uncounted", "effort": None, "tokens_in": 0, "tokens_out": 0,
                     "cache_write": 0, "cache_read": 0})
    m = fit_meter(readings, messages, "2026-12-25")
    assert m["groups"]["m high"]["per_mtok"]["value"] == pytest.approx(10)
    assert "uncounted -" not in m["groups"]
