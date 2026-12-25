# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
import datetime as dt
import json
import os
import shlex
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from trioditis.config import ConfigError, parse_config
from trioditis.pricefacts import FactsError, check_lines, lifecycle_report, retirement
from trioditis.refit import MIN_DAY_CALLS, WARMUP_DAYS, findings, fit, new_findings, run
from trioditis_metrics import MetricsDB
from trioditis_metrics.db import open_readonly

TODAY = dt.date(2026, 11, 2)

FACTS = {
    "$schema": "provider-facts.v1", "generatedAt": "2026-10-30",
    "providers": {
        "acme": {
            "sources": {"lifecycle": {"url": "https://acme.example/deprecations", "fetched": "2026-10-30"},
                        "pricing": {"url": "https://acme.example/pricing", "fetched": "2026-10-30"}},
            "models": {
                "acme/old": {"apiId": "old-1", "status": "deprecated", "retiresAt": "2026-11-19",
                             "sources": {"status": "lifecycle", "price": "pricing"},
                             "price": {"input": 1.0, "output": 4.0}},
                "acme/legacy": {"apiId": "legacy-2", "status": "legacy", "retiresAt": "not before 2026-11-24",
                                "sources": {"status": "lifecycle", "price": "pricing"},
                                "price": {"input": 2.0, "output": 8.0}},
                "acme/fine": {"apiId": "fine-3", "status": "active", "retiresAt": "not before 2027-09-01",
                              "sources": {"status": "lifecycle", "price": "pricing"},
                              "price": {"input": 3.0, "output": 15.0}},
                "acme/new": {"apiId": "new-4", "status": "active", "sources": {"price": "pricing"},
                             "price": {"input": 0.5, "output": 2.0}},
            },
        },
        "other": {"sources": {}, "models": {
            "other/x": {"apiId": "x-9", "status": "active", "note": "a provider the config doesn't use"}}},
        "chat": {"sources": {"app": {"url": "https://chat.example/models", "fetched": "2026-10-14"}}, "models": {
            "chat/gone": {"apiId": "gone-5", "status": "retired", "retiresAt": "2026-10-14",
                          "sources": {"status": "app"}, "note": "retired from the chat app; still on the API"}}},
    },
}


def test_retirement_tells_a_set_date_from_an_earliest_one():
    assert retirement("2026-11-19") == (dt.date(2026, 11, 19), True)
    assert retirement("not before 2027-06-09") == (dt.date(2027, 6, 9), False)
    assert retirement(None) is None and retirement("soon") is None


def test_lifecycle_report_quotes_the_fact_and_its_source():
    report = lifecycle_report(FACTS, {"a": "old-1", "b": "legacy-2", "c": "fine-3", "d": "gone-5", "e": "missing-0"},
                              TODAY)
    why = {w["model"]: w["why"] for w in report["warnings"]}
    assert why == {"a": "listed as deprecated; retires on 2026-11-19",
                   "b": "may retire from 2026-11-24 (the provider says not before)",
                   "d": "listed as retired; retired on 2026-10-14"}
    gone = next(w for w in report["warnings"] if w["model"] == "d")
    assert gone["note"].endswith("still on the API") and gone["source"] == "https://chat.example/models"
    assert report["unknown"] == [{"model": "e", "api_id": "missing-0"}]
    # only active models of providers already in use, never the configured ones
    assert [c["api_id"] for c in report["challengers"]] == ["new-4"]


def test_check_lines_never_raise(tmp_path):
    assert "cannot use" in check_lines(str(tmp_path / "missing.json"), {"a": "old-1"})[0]
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(FACTS))
    lines = check_lines(str(path), {"a": "old-1"}, TODAY)
    assert lines == ["model facts: a (old-1): listed as deprecated; retires on 2026-11-19 "
                     "[https://acme.example/deprecations, 2026-10-30]"]


@pytest.mark.parametrize("breakage", [
    lambda f: f.__setitem__("providers", [f["providers"]]),                        # providers as a list
    lambda f: f["providers"]["acme"].__setitem__("models", ["old-1"]),            # models as a list
    lambda f: next(iter(f["providers"]["acme"]["models"].values())).__setitem__("price", "free"),
    lambda f: next(iter(f["providers"]["acme"]["models"].values())).__setitem__("sources", {"status": ["x"]}),
    lambda f: f["providers"]["acme"].__setitem__("sources", "lifecycle"),
    lambda f: f["providers"].__setitem__("acme", "gone"),
])
def test_a_facts_file_of_an_odd_shape_is_a_warning_not_a_crash(tmp_path, capsys, breakage):
    """Valid JSON with the right $schema but an unexpected shape: `serve` died at start, `check` showed a
    traceback and `refit` crashed. Now each says it can't use the file, or skips the odd entry."""
    import copy
    facts = copy.deepcopy(FACTS)
    breakage(facts)
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts))
    assert isinstance(check_lines(str(path), {"a": "old-1"}, TODAY), list)
    from trioditis.pricefacts import facts_by_api_id, plan_import
    try:
        facts_by_api_id(facts)
        plan_import(facts, {"a": "old-1"}, {})
    except FactsError as err:
        assert "providers" in str(err)
    calls_db(tmp_path, days=1)
    args = SimpleNamespace(db=str(tmp_path / "metrics.db"), out=str(tmp_path / "fitted.json"),
                           notebook=str(tmp_path / "notebook.jsonl"), prices=str(tmp_path / "prices.json"),
                           days=400, json=False, dry_run=True)
    assert run(config(str(path)), args) == 0


def test_price_import_keeps_a_long_context_tier_the_facts_lack(tmp_path):
    """Your own tier stays, the change line says so, and refit proposes no change with the same numbers."""
    from trioditis.pricefacts import plan_import
    mine = {"cheap": {"input": 3.0, "output": 15.0, "long_context": {"threshold": 200000, "input": 6, "output": 22.5}}}
    table, changes, _ = plan_import(FACTS, {"cheap": "fine-3"}, mine)
    assert table["cheap"]["long_context"] == mine["cheap"]["long_context"]
    assert table["cheap"]["_source"]  # the facts' own source is still recorded
    assert len(changes) == 1 and "unchanged" in changes[0] and "your long-context tier ($6/$22.5 above 200000" in changes[0]
    calls_db(tmp_path, days=1)
    doc = fit(open_readonly(tmp_path / "metrics.db"), config(str(tmp_path / "f.json")), FACTS, mine, time.time(), 400)
    assert not [p for p in doc["proposals"] if p["kind"] == "price" and p["model"] == "cheap"]


def test_small_weekend_days_raise_no_drift_alarm_when_the_rate_holds():
    """500 calls on weekdays, 15 at weekends, 2% errors throughout: one error in 15 calls is not drift.
    With one spread for every day, almost every such window raised an alarm."""
    from trioditis.refit import _chart
    week = [(500, 10)] * 5 + [(15, 1), (15, 0)]
    days = [{"day": f"d{i}", "calls": n, "errors": k} for i, (n, k) in enumerate(week * 4)]
    chart = _chart(days)
    assert chart["status"] == "in control" and chart["alarms"] == []
    rise = days[:18] + [{**d, "errors": d["errors"] * 3} for d in days[18:]]  # 2% -> 6% from day 18
    assert _chart(rise)["alarms"]


def test_the_rate_chart_limits_by_hand():
    from trioditis_metrics.stats import ewma_rate_chart
    c = ewma_rate_chart([1, 0], [100, 25], mu0=0.02, base_calls=1000, alpha=0.2, L=3.0)
    v = 0.02 * 0.98
    first = 3 * (v * (0.04 / 100 + 0.04 / 1000)) ** 0.5
    second = 3 * (v * (0.64 * 0.04 / 100 + 0.04 / 25 + 0.36 ** 2 / 1000)) ** 0.5
    assert c["points"][0]["hi"] - 0.02 == pytest.approx(first)
    assert c["points"][1]["hi"] - 0.02 == pytest.approx(second)
    assert c["points"][1]["ewma"] == pytest.approx(0.8 * (0.2 * 0.01 + 0.8 * 0.02))


def config(facts=None):
    raw = {"providers": {"local": {"base_url": "http://localhost:11434/v1", "local": True},
                         "acme": {"base_url": "https://api.acme.example/v1", "api_key_env": "ACME_KEY"}},
           "models": {"small": {"provider": "local", "id": "llama3.2:3b"},
                      "cheap": {"provider": "acme", "id": "fine-3"},
                      "dated": {"provider": "acme", "id": "old-1"}},
           "routes": {"quick": {"models": ["small", "cheap", "dated"]}}, "default_route": "quick",
           "logging": {"path": None}}
    if facts:
        raw["facts"] = facts
    return parse_config(raw)


def test_config_takes_a_facts_path():
    facts = config("~/facts.json").facts
    assert Path(facts).name == "facts.json" and "~" not in facts  # the separator differs on Windows
    assert config().facts is None
    with pytest.raises(ConfigError, match="facts"):
        config(["not", "a", "path"])


def calls_db(tmp_path, days: int, spike_from: int | None = None):
    db = MetricsDB(tmp_path / "metrics.db")
    start = time.mktime((2026, 10, 1, 12, 0, 0, 0, 0, -1))
    for day in range(days):
        for n in range(20):
            failed = n < (10 if spike_from is not None and day >= spike_from else 1)  # 5% errors, then 50%
            db.record({"route": "quick", "model": "cheap", "local": False, "status": 500 if failed else 200,
                       "latency_ms": 1000 + n * 10, "usage": None if failed else {"prompt_tokens": 10}},
                      ts=start + day * 86400 + n)
    db.close()
    return start + days * 86400


def test_fit_reports_rates_latency_and_a_clean_chart(tmp_path):
    now = calls_db(tmp_path, days=WARMUP_DAYS + 5)
    conn = open_readonly(tmp_path / "metrics.db")
    doc = fit(conn, config(), None, {}, now, days=28)
    m = doc["models"]["cheap"]
    assert m["calls"] == 20 * (WARMUP_DAYS + 5)
    err = m["rates"]["error"]
    assert err["value"] == pytest.approx(0.05) and err["lo"] < 0.05 < err["hi"]
    assert m["latency_ms"]["n"] == 19 * (WARMUP_DAYS + 5) and m["latency_ms"]["p50"] is not None
    assert m["daily_errors"]["status"] == "in control" and m["daily_errors"]["alarms"] == []
    assert doc["lifecycle"] is None and doc["proposals"] == []
    assert set(doc["methods"]) >= {"rates", "daily_errors"}


def test_fit_flags_a_lasting_rise_in_errors_once(tmp_path):
    now = calls_db(tmp_path, days=WARMUP_DAYS + 6, spike_from=WARMUP_DAYS + 2)
    doc = fit(open_readonly(tmp_path / "metrics.db"), config(), None, {}, now)
    chart = doc["models"]["cheap"]["daily_errors"]
    assert chart["status"] == "out of limits" and chart["alarms"] == ["2026-10-13"]
    assert [f["kind"] for f in findings(doc)] == ["drift"]


def test_fit_says_when_there_is_too_little_data_to_chart(tmp_path):
    now = calls_db(tmp_path, days=3)
    chart = fit(open_readonly(tmp_path / "metrics.db"), config(), None, {}, now)["models"]["cheap"]["daily_errors"]
    assert chart["status"] == "not enough data" and str(MIN_DAY_CALLS) in chart["needs"]


def test_fit_lists_lifecycle_and_price_proposals_without_applying_them(tmp_path):
    now = calls_db(tmp_path, days=1)
    prices = {"cheap": {"input": 3.0, "output": 15.0}, "dated": {"input": 0.9, "output": 4.0}}
    cfg = config("/facts.json")  # the path is printed as the system writes it
    doc = fit(open_readonly(tmp_path / "metrics.db"), cfg, FACTS, prices, now, today=TODAY)
    assert [w["model"] for w in doc["lifecycle"]["warnings"]] == ["dated"]
    assert doc["proposals"] == [{"kind": "price", "model": "dated", "api_id": "old-1",
                                 "from": {"input": 0.9, "output": 4.0}, "to": {"input": 1.0, "output": 4.0},
                                 "source": "https://acme.example/pricing", "fetched": "2026-10-30",
                                 "apply": f"trioditis prices import {cfg.facts}"}]
    assert {f["kind"] for f in findings(doc)} == {"lifecycle", "challenger", "price"}
    assert new_findings(doc, doc) == []  # the next refit with nothing changed adds nothing


def test_run_writes_the_fitted_file_and_only_new_findings(tmp_path, capsys):
    calls_db(tmp_path, days=1)
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    args = SimpleNamespace(db=str(tmp_path / "metrics.db"), out=str(tmp_path / "fitted.json"),
                           notebook=str(tmp_path / "notebook.jsonl"), prices=str(tmp_path / "prices.json"),
                           days=400, json=False, dry_run=True)
    assert run(config(str(facts)), args) == 0
    assert not (tmp_path / "fitted.json").exists() and "dry run" in capsys.readouterr().out
    args.dry_run = False
    run(config(str(facts)), args)
    doc = json.loads((tmp_path / "fitted.json").read_text())
    assert doc["$schema"] == "trioditis-fitted.v1" and doc["models"]["cheap"]["calls"] == 20
    first = (tmp_path / "notebook.jsonl").read_text().splitlines()
    assert first and all(json.loads(line)["system"] == "trioditis" for line in first)
    run(config(str(facts)), args)
    assert (tmp_path / "notebook.jsonl").read_text().splitlines() == first  # nothing new, nothing added
    assert "nothing new" in capsys.readouterr().out


@pytest.mark.sqlite
def test_run_without_a_database_says_so(tmp_path, capsys):
    args = SimpleNamespace(db=str(tmp_path / "none.db"), out=str(tmp_path / "f.json"),
                           notebook=str(tmp_path / "n.jsonl"), prices=None, days=28, json=False, dry_run=False)
    assert run(config(), args) == 0
    assert "no metrics database" in capsys.readouterr().out and not (tmp_path / "f.json").exists()


@pytest.mark.parametrize("content, code, line", [
    (b"", 0, "no calls recorded yet"),  # an empty file opens as a database with no tables
    (b"not a database, just text" * 100, 1, "cannot read the metrics database"),
])
@pytest.mark.sqlite
def test_run_on_an_empty_or_foreign_database_file_says_so_without_a_traceback(tmp_path, capsys, content, code, line):
    (tmp_path / "metrics.db").write_bytes(content)
    args = SimpleNamespace(db=str(tmp_path / "metrics.db"), out=str(tmp_path / "f.json"),
                           notebook=str(tmp_path / "n.jsonl"), prices=None, days=28, json=False, dry_run=False)
    assert run(config(), args) == code
    seen = capsys.readouterr()
    assert line in seen.out + seen.err and not (tmp_path / "f.json").exists()


def test_check_names_retiring_models_from_the_facts(tmp_path, capsys):
    import yaml

    from trioditis.__main__ import main
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({**FACTS, "generatedAt": dt.date.today().isoformat()}))
    raw = {"providers": {"acme": {"base_url": "https://api.acme.example/v1", "api_key_env": "ACME_KEY"}},
           "models": {"dated": {"provider": "acme", "id": "gone-5"}},
           "routes": {"quick": {"models": ["dated"]}}, "default_route": "quick",
           "logging": {"path": None}, "facts": str(facts)}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw))
    main(["--config", str(tmp_path / "config.yaml"), "check"])
    out = capsys.readouterr().out
    assert "model facts: dated (gone-5): listed as retired" in out and "still on the API" in out


def daily_drift_lines(bad: set[int], days: int = 60, worse: frozenset[int] | set[int] = frozenset()) -> list[tuple[str, str]]:
    """The drift lines of one refit a day over a sliding window of 28 days: (day of the refit, day the line names). 200 calls
    a day at about 2% errors, 30% on the `bad` days, 50% on the `worse` ones."""
    from trioditis.refit import _chart
    day = [(dt.date(2026, 6, 1) + dt.timedelta(days=i)).isoformat() for i in range(days)]
    data = [{"day": day[i], "calls": 200, "errors": 100 if i in worse else 60 if i in bad else (3, 4, 5, 4, 2, 6, 4)[i % 7]} for i in range(days)]
    previous, out = None, []
    for i in range(27, days):
        doc = {"models": {"m": {"daily_errors": _chart(data[i - 27:i + 1])}}, "proposals": []}
        out += [(day[i], f["key"].rsplit(":", 1)[1]) for f in new_findings(previous, doc)]
        previous = doc
    return out


def test_one_outage_gives_one_notebook_line_while_it_slides_through_the_window():
    """Once the bad days slid into the baseline, ordinary days looked wrong and the start of the excursion moved
    from one refit to the next: the notebook got a line for each, about days that were fine."""
    assert daily_drift_lines({35, 36}) == [("2026-07-06", "2026-07-06")]


def test_a_second_outage_gets_its_own_line():
    assert daily_drift_lines({35, 36, 48}) == [("2026-07-06", "2026-07-06"), ("2026-07-19", "2026-07-19")]


def chart(last: str, *alarms: str, ewma: float = 0.02, status: str = "in control") -> dict:
    return {"models": {"m": {"daily_errors": {"status": status, "alarms": list(alarms), "last": {
        "day": last, "ewma": ewma, "lo": 0.01, "hi": 0.03}}}}, "proposals": []}


def test_a_rise_that_shows_only_a_day_late_is_still_written_once():
    """The baseline moves a little each day, so a slow rise can come out as begun before the last refit's last
    day, when that refit still had it inside the limits. It has no line yet, so it gets one, once."""
    calm, risen = chart("2026-07-10"), chart("2026-07-11", "2026-07-09", ewma=0.04, status="out of limits")
    moved = chart("2026-07-12", "2026-07-08", ewma=0.05, status="out of limits")
    assert [f["key"] for f in new_findings(calm, risen)] == ["drift:m:2026-07-09"]
    assert new_findings(risen, moved) == []


def test_drift_on_the_last_refits_own_last_day_or_on_a_newly_charted_model_is_new():
    """A refit at noon charts half a day; the outage can come in the other half. A model that had too few days, or
    wasn't there, has no last day to compare with."""
    over = chart("2026-07-11", "2026-07-10")
    assert [f["key"] for f in new_findings(chart("2026-07-10"), over)] == ["drift:m:2026-07-10"]
    few = {"models": {"m": {"daily_errors": {"status": "not enough data", "days_with_data": 9}}}, "proposals": []}
    for previous in (None, few, {"models": {}, "proposals": []}):
        assert len(new_findings(previous, over)) == 1


def undo(alarm_day: str, at: str = "2026-12-11T10:00:00+0100") -> dict:
    return {"models": {}, "routing": {"line": "watch on route picker serves no: ALARM"}, "proposals": [
        {"kind": "routing_undo", "setting": "route_picker.serves", "value": False, "adopted_at": at,
         "alarm_day": alarm_day, "apply": "trioditis reinforce revert"}]}


def test_an_undo_that_still_stands_is_not_written_again_when_its_first_day_moves():
    """When the log rotates, the days after the adoption go too, and the alarm seems to begin later."""
    assert new_findings(undo("2026-12-12"), undo("2026-12-15")) == []
    calm = {"models": {}, "routing": None, "proposals": []}
    assert len(new_findings(calm, undo("2026-12-15"))) == 1                       # lapsed, then back: news
    assert len(new_findings(undo("2026-12-12"), undo("2026-12-15", at="2026-12-14T10:00:00+0100"))) == 1


def refit_args(tmp_path, **over):
    return SimpleNamespace(**{"db": str(tmp_path / "metrics.db"), "out": str(tmp_path / "fitted.json"),
                              "notebook": str(tmp_path / "notebook.jsonl"), "prices": str(tmp_path / "prices.json"),
                              "days": 400, "json": False, "dry_run": False, **over})


def test_a_finding_survives_a_notebook_that_cannot_be_written(tmp_path, capsys):
    """The fitted file was written first, so the next refit took the finding for an old one and never wrote it."""
    calls_db(tmp_path, days=1)
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    book = tmp_path / "notebook.jsonl"
    book.mkdir()  # refuses the write on every system, also for root
    assert run(config(str(facts)), refit_args(tmp_path)) == 1
    assert "cannot write" in capsys.readouterr().err and not (tmp_path / "fitted.json").exists()
    book.rmdir()
    assert run(config(str(facts)), refit_args(tmp_path)) == 0
    assert len(book.read_text().splitlines()) >= 2


def test_a_fitted_file_that_cannot_be_written_repeats_a_finding_rather_than_losing_it(tmp_path, capsys):
    calls_db(tmp_path, days=1)
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    (tmp_path / "fitted.json").mkdir()
    assert run(config(str(facts)), refit_args(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "cannot write" in err and "again" in err
    assert len((tmp_path / "notebook.jsonl").read_text().splitlines()) >= 2


@pytest.mark.parametrize("folder, windows, shown", [
    ("/data/facts.json", False, "/data/facts.json"),
    ("/my data/facts.json", False, "'/my data/facts.json'"),
    ("/it's/facts.json", False, "'/it'\"'\"'s/facts.json'"),
    (r"C:\data\facts.json", True, r"C:\data\facts.json"),
    (r"C:\my data\facts.json", True, r'"C:\my data\facts.json"'),
    (r"C:\R&D\facts.json", True, r'"C:\R&D\facts.json"'),
])
def test_a_path_in_a_printed_command_can_be_pasted(folder, windows, shown):
    from trioditis.refit import _quoted
    assert _quoted(folder, windows) == shown


@pytest.mark.skipif(os.name == "nt", reason="splits the command as a POSIX shell does")
def test_the_price_command_works_when_the_facts_path_has_a_space(tmp_path):
    calls_db(tmp_path, days=1)
    path = str(tmp_path / "my facts" / "facts.json")
    doc = fit(open_readonly(tmp_path / "metrics.db"), config(path), FACTS, {}, time.time(), 400)
    commands = [p["apply"] for p in doc["proposals"]]
    assert commands and all(shlex.split(c) == ["trioditis", "prices", "import", path] for c in commands)
    assert commands[0] in next(f["finding"] for f in findings(doc) if f["kind"] == "price")


@pytest.mark.parametrize("content", ['{"cheap": {"input": 1, "output": 2},}', "[]", ""])
def test_a_price_file_that_cannot_be_read_is_named_and_no_price_change_is_proposed(tmp_path, capsys, content):
    """A trailing comma read as "prices.json says nothing", with a command that then refused the file."""
    calls_db(tmp_path, days=1)
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    (tmp_path / "prices.json").write_text(content)
    assert run(config(str(facts)), refit_args(tmp_path)) == 0
    seen = capsys.readouterr()
    assert str(tmp_path / "prices.json") in seen.err and "price changes are not checked" in seen.err
    assert "says nothing" not in seen.out
    doc = json.loads((tmp_path / "fitted.json").read_text())
    assert doc["proposals"] == [] and doc["lifecycle"]["warnings"]     # the rest of the facts still count
    (tmp_path / "prices.json").unlink()                                # no file at all: every price is new
    assert run(config(str(facts)), refit_args(tmp_path)) == 0
    seen = capsys.readouterr()
    assert "says nothing" in seen.out and seen.err == ""


def test_a_broken_price_file_without_facts_is_not_refits_business(tmp_path, capsys):
    calls_db(tmp_path, days=1)
    (tmp_path / "prices.json").write_text("{")
    assert run(config(), refit_args(tmp_path)) == 0
    assert capsys.readouterr().err == ""


def test_a_second_outage_that_jumps_from_below_the_limits_to_above_them_gets_a_line():
    """With the first outage in the baseline, ordinary days fall below the lower limit. A second outage then goes
    straight from below to above, which the chart took for one long excursion: it was never written."""
    from trioditis.refit import _chart
    days = [{"day": f"d{i:02d}", "calls": 200, "errors": 60 if i in (8, 9) else 100 if i >= 25 else 4} for i in range(27)]
    before, after = _chart(days[:25]), _chart(days[:26])
    assert before["last"]["ewma"] < before["last"]["lo"] and after["last"]["ewma"] > after["last"]["hi"]
    assert after["alarms"] == before["alarms"] + ["d25"] and _chart(days)["alarms"] == after["alarms"]
    lines = daily_drift_lines({35, 36}, worse={56, 57, 58}, days=70)
    assert ("2026-07-27", "2026-07-27") in lines and len(lines) <= 3


def test_a_half_written_line_does_not_swallow_the_next_finding(tmp_path, capsys):
    """A full disk can leave half a line; the next refit wrote straight after it, and that finding was unreadable."""
    calls_db(tmp_path, days=1)
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    book = tmp_path / "notebook.jsonl"
    book.write_text('{"key": "whole"}\n{"key": "ha')
    assert run(config(str(facts)), refit_args(tmp_path)) == 0
    lines = book.read_text().splitlines()
    assert lines[:2] == ['{"key": "whole"}', '{"key": "ha']
    keys = [json.loads(line)["key"] for line in lines[2:]]
    doc = json.loads((tmp_path / "fitted.json").read_text())
    assert keys == [f["key"] for f in findings(doc)] and len(keys) >= 2


def test_appending_on_a_new_line_adds_no_blank_ones(tmp_path):
    from trioditis.privatefile import append_private
    path = tmp_path / "n.jsonl"
    for _ in range(2):
        append_private(path, "x\n", new_line=True)
    assert path.read_text() == "x\nx\n"
