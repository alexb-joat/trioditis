# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The watch on the newest adopted routing value (docs/staying-current.md, "The reinforcement loop").

The signal: on each day, the share of picker-answered requests where the route picker and the router
alone named the same route. The labels can't be asked every day, but this can: when it falls after an
adoption, the traffic is no longer what the gate set judged, and the adoption's evidence is stale.

The chart: the last 10 days with at least 10 picker answers before the adoption day set the baseline (the
counts saved at the adoption do, once the logs no longer hold those days); each such day after it goes on an
EWMA chart of the disagreement rate (alpha 0.2, L 3, the helper and settings refit's daily error chart uses).
The adoption day itself mixes both settings and is left out.
When the chart's last point is above its upper limit (agreement fell), the watch proposes the undo; it
never takes anything back itself. A rise in agreement is reported and proposes nothing.

Reads the decision log and `shadow.jsonl` beside it (the records `trioditis eval-routes --log` counts:
routed requests and Claude Code's first turns). Pure otherwise: no network call, nothing written.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from trioditis_metrics.stats import ewma_rate_chart

from .adopted import _open_adoptions, show
from .config import Config
from .evallog import LogData, LogError, read_log, read_shadow
from .refit import MIN_DAY_CALLS, WARMUP_DAYS

ALPHA, L = 0.2, 3.0
UNDO = "trioditis reinforce revert"


@dataclass(frozen=True)
class Day:
    day: str        # local date, YYYY-MM-DD, as the log line's own timestamp has it
    answered: int   # requests the picker answered with a route
    agreed: int     # of those, where the router alone named the same route


def days_of(records: list[dict]) -> list[Day]:
    """Per day, picker answers and agreements, oldest first. Records the picker did not answer are left out."""
    answered: dict[str, int] = {}
    agreed: dict[str, int] = {}
    for rec in records:
        info, ts, router = rec.get("route_picker"), rec.get("ts"), rec.get("router_route")
        if not (isinstance(info, dict) and info.get("outcome") == "chose" and isinstance(info.get("route"), str)
                and isinstance(router, str) and isinstance(ts, str) and len(ts) >= 10):
            continue
        day = ts[:10]
        answered[day] = answered.get(day, 0) + 1
        agreed[day] = agreed.get(day, 0) + (info["route"] == router)
    return [Day(d, answered[d], agreed[d]) for d in sorted(answered)]


def read_days(cfg: Config) -> list[Day]:
    """The days from the config's decision log and the shadow log beside it. Raises evallog.LogError when
    a file is there but can't be read; no files at all, or logging off (`logging.path` empty), is no days."""
    if not cfg.logging.path:
        return []
    path = Path(cfg.logging.path).expanduser()
    data = read_log(path) if path.is_file() else LogData(files=[])
    read_shadow(data, path)
    return days_of(data.records)


def baseline(days: list[Day], before: str) -> list[Day]:
    """The last WARMUP_DAYS days with at least MIN_DAY_CALLS answers before the day `before` (fewer when the
    logs don't have them)."""
    return [d for d in days if d.day < before and d.answered >= MIN_DAY_CALLS][-WARMUP_DAYS:]


def _summary(base: list[Day]) -> dict:
    n = sum(d.answered for d in base)
    return {"from": base[0].day if base else None, "to": base[-1].day if base else None, "days": len(base),
            "answered": n, "agreement": (sum(d.agreed for d in base) / n) if n else None}


def _saved(adoption: dict) -> dict | None:
    """The baseline written down at the adoption (`gate.watch_baseline`), or None when there is none to use."""
    gate = adoption.get("gate")
    base = gate.get("watch_baseline") if isinstance(gate, dict) else None
    if not isinstance(base, dict):
        return None
    days, n, share = base.get("days"), base.get("answered"), base.get("agreement")
    if not (isinstance(days, int) and days >= WARMUP_DAYS and isinstance(n, int) and n > 0
            and isinstance(share, int | float) and 0 <= share <= 1):
        return None
    return {k: base.get(k) for k in ("from", "to", "days", "answered", "agreement")}


def watch(adoption: dict, days: list[Day]) -> dict:
    """The watch on one adoption (a history entry of kind adopt). `status` is one of: not armed, watching
    (armed, no full day since), in control, alarm, agreement up. On an alarm, `proposal` is the undo."""
    at_day = str(adoption.get("at") or "")[:10]
    base = _summary(baseline(days, at_day))
    if base["days"] < WARMUP_DAYS:  # the log rotated or was deleted since; the adoption counted those days
        base = _saved(adoption) or base
    out = {"setting": adoption.get("setting"), "value": adoption.get("after"), "adopted_at": adoption.get("at"),
           "baseline": base, "days_since": 0, "last": None, "alarm_day": None, "proposal": None}
    if base["days"] < WARMUP_DAYS:
        return {**out, "status": "not armed", "missing": WARMUP_DAYS - base["days"]}
    after = [d for d in days if d.day > at_day and d.answered >= MIN_DAY_CALLS]
    out["days_since"] = len(after)
    if not after:
        return {**out, "status": "watching"}
    n = base["answered"]
    # Target with half a disagreement added, as refit's error chart does, so the spread is never zero.
    mu0 = (round(n * (1 - base["agreement"])) + 0.5) / (n + 1)
    chart = ewma_rate_chart([d.answered - d.agreed for d in after], [d.answered for d in after],
                            mu0=mu0, base_calls=n, alpha=ALPHA, L=L)
    pts = chart["points"]
    last = pts[-1]
    # In agreement terms for people: agreement = 1 - disagreement, so the limits swap sides.
    out["last"] = {"day": after[-1].day, "agreement": 1 - last["ewma"], "lower": 1 - last["hi"],
                   "upper": 1 - last["lo"]}
    if last["ewma"] > last["hi"]:
        i = len(pts) - 1
        while i > 0 and pts[i - 1]["ewma"] > pts[i - 1]["hi"]:
            i -= 1  # back to the first day of this run above the limit
        out["alarm_day"] = after[i].day
        out["proposal"] = {"kind": "routing_undo", "setting": out["setting"], "value": out["value"],
                           "adopted_at": out["adopted_at"], "alarm_day": out["alarm_day"], "apply": UNDO}
        return {**out, "status": "alarm"}
    if last["ewma"] < last["lo"]:
        return {**out, "status": "agreement up"}
    return {**out, "status": "in control"}


def newest(doc: dict) -> dict | None:
    """The adoption `trioditis reinforce revert` would take back, or None."""
    opened = _open_adoptions(doc.get("history") or [])
    return opened[-1] if opened else None


def current(cfg: Config, doc: dict) -> tuple[dict | None, str | None]:
    """(the watch on the adoption `trioditis reinforce revert` would take back, None), or (None, why it can't
    be watched); (None, None) when nothing is adopted. Reads the logs; writes nothing."""
    adoption = newest(doc)
    if adoption is None:
        return None, None
    if not cfg.logging.path:
        return None, "logging is off (no `logging.path`), so there is no decision log to watch the adoption with"
    try:
        return watch(adoption, read_days(cfg)), None
    except LogError as err:
        return None, f"can't read the logs it charts ({err})"


def _pct(x: float | None) -> str:
    return "?" if x is None else f"{x * 100:.0f}%"


def line(w: dict) -> str:
    """One line for `trioditis check`, `refit` and `reinforce run`."""
    name = "route picker serves" if w["setting"] == "route_picker.serves" else str(w["setting"])
    head = f"watch on {name} {show(w['value'])} (adopted {str(w['adopted_at'])[:10]}): "
    b = w["baseline"]
    if w["status"] == "not armed":
        return head + (f"not armed: only {b['days']} day(s) with at least {MIN_DAY_CALLS} picker answers before "
                       f"the adoption, {WARMUP_DAYS} needed, so it can't be watched; `{UNDO}` takes it back")
    base = f"baseline agreement {_pct(b['agreement'])} over {b['days']} days to {b['to']}"
    if w["status"] == "watching":
        return head + f"armed ({base}); no full day with at least {MIN_DAY_CALLS} picker answers since"
    last = w["last"]
    now = (f"agreement {_pct(last['agreement'])} (EWMA over {w['days_since']} day(s) to {last['day']}; "
           f"limits {_pct(last['lower'])} to {_pct(last['upper'])}; {base})")
    if w["status"] == "alarm":
        return head + (f"ALARM since {w['alarm_day']}: {now}. The traffic has moved since the gate judged this "
                       f"change, so its evidence may not hold. Undo proposed: run `{UNDO}`; nothing is taken "
                       "back until you do")
    if w["status"] == "agreement up":
        return head + f"agreement rose above its upper limit: {now}; the traffic changed, nothing is proposed"
    return head + f"in control: {now}"
