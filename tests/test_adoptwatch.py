# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The watch on an adopted routing value: agreement between the route picker and the router alone, per
day, on an EWMA chart whose baseline comes from before the adoption. Synthetic log lines only."""
import dataclasses
import json

import pytest

from trioditis import adoptwatch
from trioditis.adoptwatch import Day, baseline, days_of, watch

ADOPTION = {"at": "2026-12-11T10:00:00+0100", "kind": "adopt", "setting": "route_picker.serves",
            "before": True, "after": False}


def rec(day: str, picker: str, router: str, outcome: str = "chose", **kw) -> dict:
    return {"ts": f"{day}T12:00:00+0100", "router_route": router,
            "route_picker": {"outcome": outcome, "route": picker if outcome == "chose" else None}, **kw}


def span(first: int, last: int, month: str = "2026-12") -> list[str]:
    return [f"{month}-{d:02d}" for d in range(first, last + 1)]


def even(days: list[str], answered: int, agreed: int) -> list[Day]:
    return [Day(d, answered, agreed) for d in days]


def test_days_count_only_answered_records_and_split_by_the_lines_own_date():
    recs = [rec("2026-12-01", "code", "code"), rec("2026-12-01", "quick", "code"),
            rec("2026-12-01", "code", "code", outcome="timeout"), rec("2026-12-02", "code", "code"),
            {"ts": "2026-12-02T09:00:00+0100", "route": "code"},                       # no picker: a plain decision
            rec("2026-12-02", "code", "code", outcome="not_serving")]                  # an older log's line
    assert days_of(recs) == [Day("2026-12-01", 2, 1), Day("2026-12-02", 1, 1)]


def test_baseline_takes_the_last_ten_full_days_before_the_adoption_day():
    days = even(span(1, 9), 12, 6) + [Day("2026-12-10", 3, 1)] + even(span(11, 13), 12, 6)
    base = baseline(even(["2026-11-20", "2026-11-21"], 12, 6) + days, "2026-12-11")
    # 11 full days before 12-11: the oldest drops out; 12-10 has too few answers; 12-11 on are the adoption's
    assert [d.day for d in base] == ["2026-11-21"] + span(1, 9)


def test_not_armed_says_how_many_days_are_missing():
    w = watch(ADOPTION, even(span(1, 7), 12, 6))
    assert w["status"] == "not armed" and w["missing"] == 3 and w["proposal"] is None
    assert "only 7 day(s)" in adoptwatch.line(w) and "trioditis reinforce revert" in adoptwatch.line(w)


def test_armed_with_no_full_day_since_is_watching():
    w = watch(ADOPTION, even(span(1, 10), 20, 10) + [Day("2026-12-11", 40, 2), Day("2026-12-12", 4, 0)])
    assert w["status"] == "watching" and w["days_since"] == 0       # the adoption day and a thin day don't count
    assert w["baseline"]["agreement"] == pytest.approx(0.5) and "armed" in adoptwatch.line(w)


def test_steady_agreement_stays_in_control():
    w = watch(ADOPTION, even(span(1, 10), 20, 10) + even(span(12, 20), 20, 10))
    assert w["status"] == "in control" and w["proposal"] is None and w["days_since"] == 9
    assert w["last"]["lower"] < 0.5 < w["last"]["upper"]


def test_falling_agreement_alarms_and_proposes_the_undo_from_its_first_day():
    w = watch(ADOPTION, even(span(1, 10), 20, 10) + even(span(12, 13), 20, 10) + even(span(14, 18), 20, 1))
    assert w["status"] == "alarm"
    assert w["proposal"] == {"kind": "routing_undo", "setting": "route_picker.serves", "value": False,
                             "adopted_at": ADOPTION["at"], "alarm_day": w["alarm_day"],
                             "apply": "trioditis reinforce revert"}
    assert "2026-12-14" <= w["alarm_day"] <= "2026-12-16"
    text = adoptwatch.line(w)
    assert "ALARM since" in text and "nothing is taken back until you do" in text


def test_the_proposal_lapses_when_agreement_comes_back():
    falls = even(span(14, 16), 20, 1)
    back = even(span(17, 31), 20, 10)
    w = watch(ADOPTION, even(span(1, 10), 20, 10) + falls + back)
    assert w["status"] == "in control" and w["proposal"] is None


def test_rising_agreement_is_reported_and_proposes_nothing():
    w = watch(ADOPTION, even(span(1, 10), 20, 10) + even(span(12, 18), 20, 20))
    assert w["status"] == "agreement up" and w["proposal"] is None
    assert "nothing is proposed" in adoptwatch.line(w)


def test_read_days_joins_the_decision_log_and_the_shadow_log(tmp_path):
    from tests.test_reinforce import rcfg
    cfg = rcfg(tmp_path)
    log = tmp_path / "decisions.jsonl"
    cfg = dataclasses.replace(cfg, logging=dataclasses.replace(cfg.logging, path=str(log)))
    assert adoptwatch.read_days(cfg) == []                       # no files yet: no days, no error
    (tmp_path / "shadow.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in [rec("2026-12-01", "code", "code", shadow=True),
                                              rec("2026-12-01", "quick", "code", shadow=True, turn="later")]))
    assert adoptwatch.read_days(cfg) == [Day("2026-12-01", 1, 1)]   # later turns are not counted, as in eval-routes
    log.write_text(json.dumps(rec("2026-12-01", "quick", "code")) + "\n")
    assert adoptwatch.read_days(cfg) == [Day("2026-12-01", 2, 1)]


def test_check_shows_the_watch_on_the_newest_adoption(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    from tests.test_reinforce import labels_file, rcfg
    from trioditis import adopted, reinforce
    labels_file(tmp_path, [("fix this function", "code")])
    log = tmp_path / "decisions.jsonl"
    cfg = rcfg(tmp_path)
    cfg = dataclasses.replace(cfg, logging=dataclasses.replace(cfg.logging, path=str(log)))
    adopted.write(adopted.adopt(cfg, adopted.empty(), "route_picker.serves", False, at=ADOPTION["at"],
                                gate=None, reason="a"))
    lines = [rec(d, "code", "code" if i % 2 else "quick") for d in span(1, 10) for i in range(20)]
    lines += [rec(d, "code", "quick" if i else "code") for d in span(12, 18) for i in range(20)]
    log.write_text("".join(json.dumps(r) + "\n" for r in lines))
    out = reinforce.check_lines(cfg)
    assert any("watch on route picker serves no (adopted 2026-12-11): ALARM since" in x for x in out), out
    log.write_text("{broken\n")
    assert not any("ALARM" in x for x in reinforce.check_lines(cfg))
    off = dataclasses.replace(cfg, logging=dataclasses.replace(cfg.logging, path=None))
    assert any("logging is off" in x for x in reinforce.check_lines(off))


SAVED = {"from": "2026-12-01", "to": "2026-12-10", "days": 10, "answered": 200, "agreement": 0.9}


def test_the_alarm_stands_when_the_log_has_rotated_the_baseline_days_away():
    """The baseline was recounted from the logs at each look, so once the older log file was replaced the watch
    said it had never been armed and its undo proposal vanished."""
    adoption = {**ADOPTION, "gate": {"watch_baseline": SAVED}}
    after = even(span(12, 18), 20, 4)
    whole = watch(adoption, even(span(1, 10), 20, 18) + after)
    for left in (even(span(8, 10), 20, 18), []):
        w = watch(adoption, left + after)
        assert w["status"] == "alarm" and w["proposal"] == whole["proposal"]
        assert w["baseline"] == SAVED and w["last"] == pytest.approx(whole["last"])
    assert "over 10 days to 2026-12-10" in adoptwatch.line(w)


def test_the_logs_own_days_count_while_they_are_all_there():
    w = watch({**ADOPTION, "gate": {"watch_baseline": {**SAVED, "agreement": 0.1}}}, even(span(1, 10), 20, 18))
    assert w["status"] == "watching" and w["baseline"]["agreement"] == pytest.approx(0.9)


@pytest.mark.parametrize("gate", [None, {}, "passed", ["passed"], {"watch_baseline": None}, {"watch_baseline": {**SAVED, "days": 4}},
                                  {"watch_baseline": {"days": 10}}, {"watch_baseline": {**SAVED, "answered": 0}},
                                  {"watch_baseline": {**SAVED, "agreement": "90%"}},
                                  {"watch_baseline": {**SAVED, "agreement": 1.5}}])
def test_without_a_usable_saved_baseline_the_watch_says_what_the_logs_hold(gate):
    w = watch({**ADOPTION, "gate": gate}, even(span(8, 10), 20, 18) + even(span(12, 18), 20, 4))
    assert w["status"] == "not armed" and w["missing"] == 7
