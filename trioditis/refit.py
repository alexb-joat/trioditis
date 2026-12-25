# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Daily refit: Trioditis's own numbers, each with how sure it is, and what's new about its models.

Reads the metrics database (read-only), the config, prices.json and, when the config's `facts:`
names one, a provider-facts file. Writes:

- trioditis-fitted.json (data folder): per model, its error, cut-off, asked-again and cache-hit
  rates with 95% intervals, p50/p95 latency and a daily error chart; what the facts say about the
  configured models; price changes waiting to be applied; with a plan-usage ledger, meter points
  per token for each model and effort (planfit.py); with the reinforcement loop on, the watch on
  the newest adopted routing value and, when it alarms, the undo it proposes (adoptwatch.py).
  Every number carries its n, its window and the method behind it.
- trioditis-notebook.jsonl (data folder): one line per finding that wasn't there at the last refit
  (a drift alarm, a lifecycle warning, a price change, a model to try, an undo to run).

It changes nothing the router uses: prices change when you run `prices import`, models and
routes when you edit the config, adopted routing values when you run `reinforce revert` (the
adopted file is only read here).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import shlex
import sqlite3
import sys
import time
from pathlib import Path

from trioditis_metrics.db import (
    daily_outcomes,
    default_store,
    failed_tries,
    failed_tries_line,
    latencies,
    open_readonly,
    outcome_rates,
    unreadable,
    usage,
)
from trioditis_metrics.home import data_home
from trioditis_metrics.postgres import StoreError
from trioditis_metrics.prices import DEFAULT_PRICES_PATH
from trioditis_metrics.stats import ewma_rate_chart, quantile

from . import adopted
from .config import Config
from .planfit import METHOD as PLAN_METHOD
from .planfit import fit_plan, summary_lines
from .pricefacts import facts_by_api_id, keep_own_tier, lifecycle_lines, lifecycle_report, same_price, stale_warning
from .privatefile import append_private, write_private

SCHEMA = "trioditis-fitted.v1"
MIN_DAY_CALLS = 10  # a day with fewer calls says too little about its error rate to chart
WARMUP_DAYS = 10    # days that set the chart's baseline before it can raise an alarm
METHODS = {
    "rates": "errors: share of calls; cut off: share of answers with a finish reason; asked again: share of "
             "fingerprinted answers repeated within 2 minutes. 95% Wilson score interval",
    "cache_hit": "cached prompt tokens / prompt tokens of calls whose provider reports caching; no interval",
    "latency_ms": "p50 and p95 of successful calls, linear interpolation",
    "daily_errors": f"EWMA control chart (alpha 0.2, L 3) of the daily error rate over days with at least "
                    f"{MIN_DAY_CALLS} calls; target and binomial spread from the first {WARMUP_DAYS} such days",
    "plan_weights": PLAN_METHOD,
    "plan_signals": "share of sends with each result signal recorded (suggestion followed, answer regenerated, asked "
                    "again, up vote among votes), per model and effort; 95% Wilson score interval",
    "routing_watch": f"EWMA control chart (alpha 0.2, L 3) of the daily share of picker answers where the router "
                     f"alone named another route, over days with at least {MIN_DAY_CALLS} answers; target and "
                     f"binomial spread from the last {WARMUP_DAYS} such days before the adoption day (as counted at the adoption "
                     f"once the logs no longer hold them all)",
}


def fitted_path() -> Path:
    return data_home() / "trioditis-fitted.json"


def notebook_path() -> Path:
    return data_home() / "trioditis-notebook.jsonl"


def fit(conn: sqlite3.Connection, cfg: Config, facts: dict | None, prices: dict | None, now: float,
        days: int = 28, today: dt.date | None = None, routing: dict | None = None) -> dict:
    """The fitted document. `prices` None means the price file can't be read, so no price change is proposed."""
    since = now - days * 86400
    lat = latencies(conn, since, now)
    series: dict[str, list[dict]] = {}
    for r in daily_outcomes(conn, since, now):
        series.setdefault(r["model"], []).append(r)
    models = {}
    for r in usage(conn, since, now, "model"):
        ms = lat.get(r["key"], [])
        models[r["key"]] = {
            "calls": r["calls"],
            "rates": outcome_rates(r),
            "latency_ms": {"p50": quantile(ms, 0.5), "p95": quantile(ms, 0.95), "n": len(ms)},
            "daily_errors": _chart(series.get(r["key"], [])),
        }
    doc = {"$schema": SCHEMA, "fitted_at": _iso(now),
           "window": {"since": _iso(since), "until": _iso(now), "days": days},
           "methods": METHODS, "models": models, "failed_tries": failed_tries(conn, since, now), "plan": fit_plan(conn, since, now),
           "facts": None, "lifecycle": None, "routing": routing, "proposals": []}
    if routing and routing["watch"] and routing["watch"]["proposal"]:
        doc["proposals"].append(routing["watch"]["proposal"])
    if facts is not None:
        cloud = {n: m.upstream_id for n, m in cfg.models.items() if not cfg.providers[m.provider].local}
        doc["facts"] = {"path": cfg.facts, "generated": facts.get("generatedAt"),
                        "stale": stale_warning(facts, today, cloud)}
        doc["lifecycle"] = lifecycle_report(facts, cloud, today)
        known = facts_by_api_id(facts)
        for name, upstream_id in sorted(cloud.items()) if prices is not None else ():
            new, old = known.get(upstream_id), prices.get(name)
            old = old if isinstance(old, dict) else None
            if new and not same_price(old, keep_own_tier(old, new)):
                doc["proposals"].append({
                    "kind": "price", "model": name, "api_id": upstream_id,
                    "from": {k: old.get(k) for k in ("input", "output")} if isinstance(old, dict) else None,
                    "to": {k: new[k] for k in ("input", "output")}, "source": new["_source"],
                    "fetched": new["_fetched"], "apply": f"trioditis prices import {_quoted(cfg.facts)}"})
    return doc


def _quoted(path: str, windows: bool = os.name == "nt") -> str:
    """`path` as one argument of a command to paste. cmd and PowerShell both take double quotes."""
    if not windows:
        return shlex.quote(path)
    return path if re.fullmatch(r"[\w.:\\/~-]+", path) else f'"{path}"'


def routing(cfg: Config, path: Path | None = None) -> dict | None:
    """The `routing` block: the watch on the adoption `trioditis reinforce revert` would take back, or why it
    can't be watched (None with the loop off). Reads the adopted file and the logs; writes neither."""
    if cfg.reinforce is None:
        return None
    from . import adoptwatch  # imported here: adoptwatch takes its chart settings from this module
    try:
        w, error = adoptwatch.current(cfg, adopted.read(path))
    except adopted.AdoptedError as err:
        w, error = None, f"can't read the adopted values ({err})"
    return {"watch": w, "error": error,
            "line": adoptwatch.line(w) if w else f"watch: {error}" if error else None}


def _chart(days: list[dict]) -> dict:
    usable = [d for d in days if d["calls"] >= MIN_DAY_CALLS]
    if len(usable) <= WARMUP_DAYS:
        return {"status": "not enough data", "days_with_data": len(usable),
                "needs": f"more than {WARMUP_DAYS} days with at least {MIN_DAY_CALLS} calls"}
    base, rest = usable[:WARMUP_DAYS], usable[WARMUP_DAYS:]
    calls = sum(d["calls"] for d in base)
    # Target with half an error added, so a clean baseline still has a spread to judge against. Each day's
    # spread comes from its own size (weekend days are small), plus the baseline's own error.
    mu0 = (sum(d["errors"] for d in base) + 0.5) / (calls + 1)
    sigma = math.sqrt(mu0 * (1 - mu0) / (calls / len(base)))  # one day at the baseline's mean size, for reading
    chart = ewma_rate_chart([d["errors"] for d in rest], [d["calls"] for d in rest], mu0=mu0, base_calls=calls)
    points = chart["points"]
    last = points[-1]
    # From below the lower limit straight to above the upper one is a new excursion too: with an old outage in the
    # baseline, ordinary days lie below, and a second outage jumps from there.
    jumps = [i for i in range(1, len(points))
             if points[i]["ewma"] > points[i]["hi"] and points[i - 1]["ewma"] < points[i - 1]["lo"]]
    return {"status": "out of limits" if last["out"] else "in control", "days_with_data": len(usable),
            "baseline": mu0, "sigma": sigma, "alarms": [rest[i]["day"] for i in sorted({*chart["alarms"], *jumps})],
            "last": {"day": rest[-1]["day"], "ewma": last["ewma"], "lo": last["lo"], "hi": last["hi"]}}


def findings(doc: dict) -> list[dict]:
    """Everything in a fitted document worth a line in the notebook, each with a stable key."""
    out = []
    for name, m in doc["models"].items():
        for day in m["daily_errors"].get("alarms", []):
            out.append({"key": f"drift:{name}:{day}", "kind": "drift", "subject": name, "decision": "alert",
                        "finding": f"{name}: the daily error rate left its control limits on {day}"})
    for meter, m in ((doc.get("plan") or {}).get("meters") or {}).items():
        for g, e in m["groups"].items():
            if e["status"] == "measured":
                w = e["per_mtok"]
                ci = "" if w["lo"] is None else f" (95% {w['lo']:.3g}-{w['hi']:.3g})"
                out.append({"key": f"plan-weight:{meter}:{g}:{e['basis']}", "kind": "plan-weight", "subject": g,
                            "decision": "proposal",
                            "finding": f"{g} on the {meter} meter: {w['value']:.3g} points per 1M {e['basis']} "
                                       f"tokens{ci}, from {e['stretches']} quiet stretches; review it before it "
                                       f"goes into the team rules file"})
    if doc.get("facts") and doc["facts"].get("stale"):
        out.append({"key": f"stale:{doc['facts']['generated']}", "kind": "facts", "subject": doc["facts"]["path"],
                    "decision": "alert", "finding": f"model facts: {doc['facts']['stale']}"})
    lc = doc.get("lifecycle") or {"warnings": [], "unknown": [], "challengers": []}
    for w, line in zip(lc["warnings"], lifecycle_lines({**lc, "unknown": []}), strict=True):
        out.append({"key": f"lifecycle:{w['model']}:{w['why']}", "kind": "lifecycle", "subject": w["model"],
                    "decision": "alert", "finding": line})
    for u in lc["unknown"]:
        out.append({"key": f"unknown:{u['model']}:{u['api_id']}", "kind": "lifecycle", "subject": u["model"],
                    "decision": "info",
                    "finding": f"{u['model']} ({u['api_id']}): not in the facts file, so its status is unknown"})
    for c in lc["challengers"]:
        price = f" at ${c['price']['input']}/${c['price']['output']} per 1M tokens" if c["price"] else ""
        out.append({"key": f"challenger:{c['api_id']}", "kind": "challenger", "subject": c["api_id"],
                    "decision": "info",
                    "finding": f"{c['api_id']} ({c['provider']}) is active{price} and not in your config: "
                               f"a candidate to test before adding"})
    for p in doc["proposals"]:
        if p.get("kind") == "routing_undo":
            out.append({"key": f"routing_undo:{p['setting']}:{p['adopted_at']}:{p['alarm_day']}",
                        "kind": "routing_undo", "subject": p["setting"], "decision": "proposal",
                        "finding": doc["routing"]["line"]})
            continue
        to = p["to"]
        out.append({"key": f"price:{p['model']}:{to['input']}/{to['output']}", "kind": "price", "subject": p["model"],
                    "decision": "proposal",
                    "finding": f"{p['model']} ({p['api_id']}): the facts say ${to['input']}/${to['output']} per 1M "
                               f"tokens, prices.json says "
                               + (f"${p['from']['input']}/${p['from']['output']}" if p["from"] else "nothing")
                               + f"; apply with: {p['apply']}"})
    return out


def new_findings(previous: dict | None, doc: dict) -> list[dict]:
    """The findings that weren't there at the last refit. A drift alarm is written once per excursion, so one the
    sliding window only moved or made up afterwards is left out (_new_drift); an undo that still stands is not
    written again when a rotated log makes its alarm begin on a later day."""
    if not previous:
        return findings(doc)
    seen = {_same(f) for f in findings(previous)}
    before = previous.get("models") or {}
    return [f for f in findings(doc) if _same(f) not in seen and (f["kind"] != "drift" or _new_drift(
        (before.get(f["subject"]) or {}).get("daily_errors") or {},
        doc["models"][f["subject"]]["daily_errors"], f["key"].rsplit(":", 1)[1]))]


def _same(f: dict) -> str:
    return f["key"].rsplit(":", 1)[0] if f["kind"] == "routing_undo" else f["key"]  # without the alarm's day


def _new_drift(before: dict, chart: dict, day: str) -> bool:
    """Whether a drift alarm dated `day` says something the last refit's chart (`before`) could not.

    The baseline is the first days of a window that slides, so it moves a little at every refit. Once a bad day is
    part of it, ordinary days look wrong and the start of an old excursion shifts. A day the last refit had already
    judged is therefore not news. The exceptions: its own last day, which may have had only half its calls then, and
    a rise that stands today and that the last refit did not see yet."""
    last = before.get("last")
    if not last or day >= last["day"]:
        return True
    return day == chart["alarms"][-1] and _risen(chart) and not _risen(before)


def _risen(chart: dict) -> bool:
    return chart["status"] == "out of limits" and chart["last"]["ewma"] > chart["last"]["hi"]


def run(cfg: Config, args) -> int:
    out = Path(args.out).expanduser() if args.out else fitted_path()
    book = Path(args.notebook).expanduser() if args.notebook else notebook_path()
    facts = None
    if cfg.facts:
        try:
            facts = json.loads(Path(cfg.facts).read_text(encoding="utf-8"))
            facts_by_api_id(facts)  # the schema check, before anything relies on it
        except (OSError, ValueError, RecursionError) as err:
            print(f"refit: cannot use the facts file {cfg.facts}: {err}; fitting outcomes only", file=sys.stderr)
            facts = None
    price_file = Path(args.prices).expanduser() if args.prices else DEFAULT_PRICES_PATH
    prices = _read_json(price_file) if os.path.lexists(price_file) else {}
    if prices is None and facts is not None:
        print(f"refit: cannot read {price_file} as a JSON table of prices, so price changes are not checked; fix or "
              "move it", file=sys.stderr)
    try:
        db = Path(args.db).expanduser() if args.db else default_store()
        conn = open_readonly(db)
    except StoreError as err:
        print(f"refit: {err}", file=sys.stderr)
        return 1
    except sqlite3.Error as err:
        if why := unreadable(db, err):
            print(f"refit: {why}", file=sys.stderr)
            return 1
        print(f"refit: no metrics database at {db} yet; nothing to fit")
        return 0
    try:
        doc = fit(conn, cfg, facts, prices, time.time(), args.days, routing=routing(cfg))
    except sqlite3.OperationalError as err:
        if "no such table: calls" not in str(err):
            print(f"refit: {unreadable(db, err) or err}", file=sys.stderr)
            return 1
        print(f"refit: no calls recorded yet in {db}; nothing to fit")  # a database Trioditis has not written to
        return 0
    except sqlite3.Error as err:  # not an SQLite file, or a damaged one
        print(f"refit: {unreadable(db, err) or err}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    new = new_findings(_read_json(out), doc)
    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        _print_summary(doc, new)
    if args.dry_run:
        print(f"dry run: {out} and {book} not changed")
        return 0
    # The notebook first: the next refit compares with the fitted file, so a stop between the two writes repeats a
    # finding instead of losing it.
    target = book
    try:
        if new:
            append_private(book, "".join(json.dumps({"ts": doc["fitted_at"], "system": "trioditis",
                                                     **{k: v for k, v in f.items() if k != "key"},
                                                     "key": f["key"]}) + "\n" for f in new), new_line=True)
        target = out
        write_private(out, json.dumps(doc, indent=2) + "\n")
    except OSError as err:
        then = (f"the {len(new)} new finding(s) are in {book} and will be written there again" if new and target == out
                else "the next refit finds the same again and writes it then")
        print(f"refit: cannot write {target}: {err.strerror or err}; {then}", file=sys.stderr)
        return 1
    if not args.json:
        print(f"wrote {out}" + (f"; {len(new)} new finding(s) in {book}" if new else "; nothing new for the notebook"))
    return 0


def _print_summary(doc: dict, new: list[dict]) -> None:
    w = doc["window"]
    total = sum(m["calls"] for m in doc["models"].values())
    print(f"refit over {w['days']} days to {w['until']}: {total} calls")
    for name, m in doc["models"].items():
        err = m["rates"]["error"]
        lat = m["latency_ms"]
        chart = m["daily_errors"]
        line = f"  {name}: {m['calls']} calls, errors {err['value']:.0%} ({err['lo']:.0%}-{err['hi']:.0%})"
        if lat["p50"] is not None:
            line += f", latency p50 {lat['p50']:,.0f} ms, p95 {lat['p95']:,.0f} ms"
        line += f"; daily chart: {chart['status']}"
        if chart["status"] == "not enough data":
            line += f" ({chart['days_with_data']} so far; needs {chart['needs']})"
        print(line)
    if doc["failed_tries"]:
        print(f"  failed tries (not in the error rates above): {failed_tries_line(doc['failed_tries'])}")
    for line in summary_lines(doc.get("plan")):
        print(line)
    r = doc.get("routing")
    if r and r["line"] and not (r["watch"] and r["watch"]["status"] == "alarm"):  # an alarm prints as a finding
        print(f"  {r['line']}")
    for f in findings(doc):
        if f["kind"] not in ("drift", "plan-weight"):
            print(f"  {'new: ' if f in new else ''}{f['finding']}")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


