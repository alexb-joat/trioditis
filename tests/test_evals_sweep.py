# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The measuring commands on small invented data, against figures worked out by hand."""

import json
from types import SimpleNamespace

import pytest

from trioditis import evallog, plan
from trioditis.config import parse_config
from trioditis.planfit import fit_meter, fit_plan, summary_lines
from trioditis_metrics import MetricsDB, Prices
from trioditis_metrics.plan import merge_events, merge_meter, meter_rise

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


PRICES = {"cheap": {"input": 1.0, "output": 2.0}, "big": {"input": 10.0, "output": 20.0}}
CONFIG = {
    "providers": {"cloud": {"base_url": "https://cloud.example/v1", "api_key_env": "CLOUD_KEY"}},
    "models": {"cheap": {"provider": "cloud", "id": "cheap-1"}, "big": {"provider": "cloud", "id": "big-1"}},
    "routes": {"code": {"description": "programming", "models": ["big"]},
               "quick": {"description": "short questions", "models": ["cheap"]}},
    "default_route": "quick",
    "logging": {"path": None},
}


def disagreement(served_by_router: bool) -> dict:
    """The picker said code (the dear model), the router quick (the cheap one); 1,000 tokens in and 500 out."""
    picker = {"model": "p", "instruction": "v1", "outcome": "chose", "route": "code", "ms": 100}
    if served_by_router:
        picker["served"] = "router"
    return {"ts": "2026-12-31T23:59:00+0100", "status": 200, "local": False, "router_route": "quick",
            "route": "quick" if served_by_router else "code", "model": "cheap" if served_by_router else "big",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500}, "route_picker": picker}


def log_report(tmp_path, capsys, records) -> str:
    log, table = tmp_path / "decisions.jsonl", tmp_path / "prices.json"
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    table.write_text(json.dumps(PRICES), encoding="utf-8")
    evallog.run(parse_config(CONFIG), SimpleNamespace(log=str(log), config="c.yaml"), prices=Prices(table), today="T")
    return " ".join(capsys.readouterr().out.split())


def test_a_disagreement_the_router_served_is_not_called_free(tmp_path, capsys):
    """With an adopted `serves: false` the picker's route was never paid for, so there is no cost to compare."""
    out = log_report(tmp_path, capsys, [disagreement(False), *[disagreement(True)] * 3])
    assert "quick -> code 4" in out
    assert "What the 1 disagreement cost" in out and "Difference: +$0.0180" in out  # big $0.0200, cheap $0.0020
    assert "3 more were served on the router's route" in out
    out = log_report(tmp_path, capsys, [disagreement(True)] * 3)
    assert "Difference" not in out and "3 disagreements were served on the router's route" in out


def test_the_cost_says_that_later_turns_of_the_same_chats_are_not_in_it(tmp_path, capsys):
    later = {"ts": "2027-01-01T00:01:00+0100", "status": 200, "local": False, "route": "code", "model": "big",
             "usage": {"prompt_tokens": 100_000, "completion_tokens": 500}}
    out = log_report(tmp_path, capsys, [disagreement(False), *[later] * 9])
    assert "Difference: +$0.0180" in out and "Later turns pinned to the same route are not counted" in out


@pytest.mark.sqlite
@pytest.mark.parametrize("odd", [{"source": None}, {"source": "a whole sentence that must not be stored"},
                                 {"tokens_measured": None}, {"at": 10**400}, {"at": "0001-01-01T00:00:00"}])
def test_one_odd_event_does_not_stop_the_whole_import(tmp_path, capsys, odd):
    good = {"id": "e-1", "at": 1_798_000_000, "model": "Opus 5.5"}
    events = tmp_path / "events.json"
    events.write_text(json.dumps({"format": "plan-usage.v1", "events": [good, {**good, "id": "e-2", **odd}]}), encoding="utf-8")
    args = SimpleNamespace(file=str(events), claude_code=False, meter=None, claude_home=None, db=str(tmp_path / "m.db"), dry_run=False)
    assert plan.run(args, SimpleNamespace(claude_code=False, meter_file=None, person=None)) == 0
    out = capsys.readouterr().out
    assert ("1 added" in out and "1 rejected" in out) if "at" in odd else "2 added" in out


@pytest.mark.sqlite
def test_a_weight_from_estimated_token_counts_says_so(tmp_path):
    readings, messages = plan_days([(False, 0), (False, 0), (True, 0), (True, 0), (False, 0), (False, 0)], repeat=6)
    db = MetricsDB(tmp_path / "metrics.db")
    try:
        merge_meter(db.conn, [{"meter": "weekly_all", "at": a, "percent": p, "resets_at": r} for a, p, r in readings])
        merge_events(db.conn, [{**m, "id": f"e-{i}", "source": "file", "tokens_measured": 1 if i < 2 else 0}
                               for i, m in enumerate(messages)])
        fitted = fit_plan(db.conn, 0, RESET)
    finally:
        db.close()
    assert fitted["meters"]["weekly_all"]["groups"]["m high"]["estimated"] == 10
    assert "12 messages (10 with estimated token counts)" in "\n".join(summary_lines(fitted))


def test_someone_elses_use_while_only_a_lagging_session_reports_is_not_put_in_a_weight():
    """Each time: 2 points of ours twice, 2 of someone else's beside the second and 2 after it, and three readings in
    a row 3 points low. Without the late readings that leaves a hole of 20 minutes, with a rise nobody here sent."""
    readings, messages, at, level = [(0.0, 10.0, RESET)], [], 0.0, 10.0
    for ours, others, low in [(0, 0, 0), (0, 0, 0), (2, 0, 0), (2, 2, 0), (0, 2, 3), (0, 0, 3), (0, 0, 3), (0, 0, 0), (0, 0, 0)] * 5:
        at += STEP
        level += ours + others
        if ours:
            messages.append({"at": at - 50, "model": "m", "effort": "high", "tokens_in": 0, "tokens_out": 200_000,
                             "cache_write": 0, "cache_read": 0})
        readings.append((at, level - low, RESET))
    m = fit_meter(readings, messages, "2026-12-25")
    assert m["stretches"]["quiet"] == 0 and m["groups"] == {}
    assert m["untracked"]["points"] == 10  # the 2 after each stretch; those beside our own can't be told apart


def test_a_message_without_counts_beside_counted_ones_is_not_charged_to_them():
    readings, messages, at, level = [(0.0, 10.0, RESET)], [], 0.0, 10.0
    for ours, uncounted in [(0, 0), (0, 0), (2, 0), (2, 0), (0, 0), (0, 0), (2, 2), (0, 0), (0, 0)] * 5:
        at += STEP
        level += ours + uncounted
        sent = [("m", 200_000)] * bool(ours) + [("uncounted", 0)] * bool(uncounted)
        messages += [{"at": at - 50, "model": model, "effort": "high", "tokens_in": 0, "tokens_out": out,
                      "cache_write": 0, "cache_read": 0} for model, out in sent]
        readings.append((at, level, RESET))
    e = fit_meter(readings, messages, "2026-12-25")["groups"]["m high"]
    assert (e["stretches"], e["per_mtok"]["value"]) == (5, pytest.approx(10))


@pytest.mark.sqlite
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity"])
def test_a_time_that_is_no_number_rejects_only_its_own_row(tmp_path, capsys, number):
    """Python's JSON reader takes these three words as numbers."""
    events, meter = tmp_path / "events.json", tmp_path / "meter.json"
    events.write_text('{"format": "plan-usage.v1", "events": [{"id": "e-1", "at": 1798000000, "model": "M"},'
                      f'{{"id": "e-2", "at": {number}, "model": "M"}}]}}', encoding="utf-8")
    meter.write_text('{"format": "plan-meter.v1", "readings": [{"at": 1798000000, "meter": "weekly_all", "percent": 5},'
                     f'{{"at": {number}, "meter": "weekly_all", "percent": 6}}]}}', encoding="utf-8")
    args = SimpleNamespace(file=str(events), claude_code=False, meter=str(meter), claude_home=None, db=str(tmp_path / "m.db"), dry_run=False)
    assert plan.run(args, SimpleNamespace(claude_code=False, meter_file=None, person=None)) == 0
    out = capsys.readouterr().out
    assert out.count("1 added") == 2 and out.count("1 rejected") == 2


def test_a_late_reading_in_a_meter_file_without_reset_times_does_not_make_a_model_look_heavier():
    quiet = [(False, 0), (False, 0)]
    readings, messages = plan_days([*quiet, (True, 0), (True, 0), (True, 3), (True, 0), (True, 0), *quiet])
    m = fit_meter([(at, pct, None) for at, pct, _ in readings], messages, "2026-12-25")
    assert m["groups"]["m high"]["per_mtok"]["value"] == pytest.approx(10) and "reset" not in m["steps"]
