# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis eval-routes --log`: the route picker against the router, on your own traffic.

With a `route_picker:` block in the config, every classified request logs the route that was
served, the route the router alone would have picked, and what the picker did. This reads
that decision log, and the shadow counts beside it (`shadow.jsonl`: Claude Code's first turns, classified
but never served, trioditis/shadow.py), and counts how often the picker answered, how often the two disagreed and
where, and estimates what the disagreements cost. It reads files only: no network call, nothing written.

The log carries no labels, so this measures disagreement, never which of the two was right.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from trioditis_metrics import Prices
from trioditis_metrics.stats import quantile

from .config import EFFORTS, Config
from .evalroutes import _fit, _pct

ASKED = ("chose", "timeout", "cold", "no_route", "error")   # the picker was called
WHY = {"cold": "no answer in time while the model was still loading"}
NOT_ASKED = {"skipped": "tools matched a route, no text, or the prompt was over max_chars",
             "busy": "another picker call was still running",
             "not_serving": "an adopted setting had the router serve (trioditis reinforce; logs before 1.2.0)"}


class LogError(Exception):
    """The decision log can't be read; the message says what to do."""


@dataclass
class LogData:
    files: list[str]
    lines: int = 0            # log lines that parsed as a decision
    unreadable: int = 0       # lines that are not a JSON object
    records: list[dict] = field(default_factory=list)   # decisions classified with the picker on
    served: dict[str, Counter] = field(default_factory=dict)   # route -> (model, local) of every answered request
    shadow: int = 0           # of the records, shadow counts (classified, never served)
    beside: int = 0           # of the shadow counts, those read_shadow added: their lines are not in `lines`
    rest: int = 0             # of `lines`, decisions with no picker record (pinned turns, forced routes, picker off)
    later: int = 0            # shadow lines of later typed turns (effort routing): not in records, so the route
    #                           counts and the published accuracy figures stay first turns only
    effort_rows: list[dict] = field(default_factory=list)   # shadow lines with an effort pick, every typed turn


def read_log(path: str | Path) -> LogData:
    """Decisions from `path`, and from `<path>.1` first when the log has rotated."""
    p = Path(path).expanduser()
    if p.is_dir():
        raise LogError(f"{p} is a directory; name the decision log itself (a .jsonl file)")
    older = p.with_name(p.name + ".1")
    paths = [q for q in (older, p) if q.is_file()]
    if p not in paths:
        raise LogError(f"no decision log at {p}; the router writes it at `logging.path` once it has served a "
                       "request, or name the file after --log")
    data = LogData(files=[str(q) for q in paths])
    for q in paths:
        try:
            text = q.read_text(encoding="utf-8", errors="replace")
        except OSError as err:
            raise LogError(f"can't read {q}: {err.strerror or err}") from err
        for line in text.split("\n"):  # not splitlines(): a logged prompt may hold U+2028 as itself
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                rec = None
            if not isinstance(rec, dict):
                data.unreadable += 1
                continue
            data.lines += 1
            status = rec.get("status")
            if isinstance(rec.get("route"), str) and isinstance(rec.get("model"), str) and isinstance(status, int) \
                    and status < 400:
                data.served.setdefault(rec["route"], Counter())[(rec["model"], bool(rec.get("local")))] += 1
            picker = rec.get("route_picker")
            if isinstance(picker, dict) and isinstance(rec.get("router_route"), str):
                if rec.get("shadow") is True and _later_turn(data, rec):  # `--log shadow.jsonl` names the shadow log
                    continue
                data.records.append(rec)
                if rec.get("shadow") is True:
                    data.shadow += 1
            else:
                data.rest += 1
    return data


def _later_turn(data: LogData, rec: dict) -> bool:
    """Take a shadow line's effort pick for the effort table; True when the line is a later typed turn, which
    the route counts leave out (they count first turns only)."""
    if isinstance(rec.get("effort_pick"), dict):
        data.effort_rows.append(rec)
    if rec.get("turn") == "later":
        data.later += 1
        return True
    return False


def read_shadow(data: LogData, decisions_path: str | Path) -> None:
    """Add the shadow counts beside the decision log (`shadow.jsonl`, and `.1` first), when there are any
    and `read_log` has not read them already."""
    p = Path(decisions_path).expanduser().with_name("shadow.jsonl")
    done = {Path(f).resolve() for f in data.files}
    for q in (p.with_name(p.name + ".1"), p):
        if not q.is_file() or q.resolve() in done:
            continue
        try:
            text = q.read_text(encoding="utf-8", errors="replace")
        except OSError as err:
            raise LogError(f"can't read {q}: {err.strerror or err}") from err
        data.files.append(str(q))
        for line in text.split("\n"):  # not splitlines(): a logged prompt may hold U+2028 as itself
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                rec = None
            if not isinstance(rec, dict):
                data.unreadable += 1
            elif rec.get("shadow") is True and isinstance(rec.get("route_picker"), dict) \
                    and isinstance(rec.get("router_route"), str) and not _later_turn(data, rec):
                data.records.append(rec)
                data.shadow += 1
                data.beside += 1


@dataclass
class Cost:
    n: int = 0                # disagreements the picker's route was served on
    by_router: int = 0        # disagreements served on the router's route (an adopted `serves: false`): nothing to compare
    priced: int = 0           # of them, with a price for both sides
    served: float = 0.0       # USD, as served (the picker's route)
    router: float = 0.0       # USD, the same token counts on the model the router's route usually serves


@dataclass
class Summary:
    n: int
    outcomes: Counter
    pickers: Counter          # (model, instruction version) -> records
    ms: list[int]             # time to answer, where the picker chose
    agreed: int
    pairs: Counter            # (router's route, picker's route) -> count, disagreements only
    cost: Cost
    first: str
    last: str
    late: Counter = field(default_factory=Counter)        # shadow lines that waited past the timeout: outcome -> n
    late_ms: list[int] = field(default_factory=list)      # their time to answer, where they named a route
    late_agreed: int = 0
    late_pairs: Counter = field(default_factory=Counter)  # (router's route, picker's late route), disagreements
    by_limits: dict[str, Counter] = field(default_factory=dict)  # shadow lines' limits in force -> outcome -> n

    @property
    def chose(self) -> int:
        return self.outcomes["chose"]

    @property
    def asked(self) -> int:
        return sum(self.outcomes[o] for o in ASKED)


def _router_side(cfg: Config, route: str, served: dict[str, Counter]) -> tuple[str, bool] | None:
    """(model, whether it is local) the router's route would have used: the model that route most often
    answered with in this log (so `prefer: cheapest` and fallbacks count as they happened), else its first
    configured model. None when today's config no longer has the route."""
    r = cfg.routes.get(route)
    if r is None or not r.models:
        return None
    if served.get(route):
        return served[route].most_common(1)[0][0]
    m = cfg.models.get(r.models[0])
    prov = cfg.providers.get(m.provider) if m else None
    return (m.name, bool(prov.local)) if m and prov else None


def summarise(cfg: Config, records: list[dict], prices: Prices,
              answered: dict[str, Counter] | None = None) -> Summary:
    outcomes: Counter = Counter()
    pickers: Counter = Counter()
    pairs: Counter = Counter()
    ms: list[int] = []
    agreed = 0
    cost = Cost()
    late_outcomes: Counter = Counter()
    late_pairs: Counter = Counter()
    late_ms: list[int] = []
    late_agreed = 0
    by_limits: dict[str, Counter] = {}
    days = sorted(str(r.get("ts", ""))[:10] for r in records if r.get("ts"))
    for rec in records:
        info = rec["route_picker"]
        outcome = str(info.get("outcome") or "unknown")
        outcomes[outcome] += 1
        pickers[(str(info.get("model")), str(info.get("instruction")))] += 1
        by_limits.setdefault(_limits(info.get("limits")), Counter())[outcome] += 1
        late = info.get("late")
        if rec.get("shadow") is True and isinstance(late, dict):
            late_outcomes[str(late.get("outcome") or "unknown")] += 1
            if late.get("outcome") == "chose":
                if isinstance(late.get("ms"), int):
                    late_ms.append(late["ms"])
                if late.get("route") == rec.get("router_route"):
                    late_agreed += 1
                else:
                    late_pairs[(rec.get("router_route"), str(late.get("route")))] += 1
        if outcome != "chose":
            continue
        if isinstance(info.get("ms"), int):
            ms.append(info["ms"])
        router, picked = rec["router_route"], info.get("route")
        if picked == router:
            agreed += 1
            continue
        pairs[(router, str(picked))] += 1
        if rec.get("shadow") is True:
            continue  # nothing was served, so there is no cost to compare
        if info.get("served") == "router":
            cost.by_router += 1
            continue
        cost.n += 1
        side = _router_side(cfg, router, answered or {})
        status, usage = rec.get("status"), rec.get("usage")
        if side is None or not isinstance(status, int) or status >= 400:
            continue
        served = prices.cost(rec.get("model"), rec.get("local"), usage)
        other = prices.cost(side[0], side[1], usage)
        if served is None or other is None:
            continue
        cost.priced += 1
        cost.served += served
        cost.router += other
    return Summary(n=len(records), outcomes=outcomes, pickers=pickers, ms=ms, agreed=agreed, pairs=pairs,
                   cost=cost, first=days[0] if days else "", last=days[-1] if days else "",
                   late=late_outcomes, late_ms=late_ms, late_agreed=late_agreed, late_pairs=late_pairs,
                   by_limits=by_limits)


def _limits(lim) -> str:
    """A shadow line's limits in force, as one label; lines written before they were logged share one."""
    if not isinstance(lim, dict):
        return ""
    keep = lim.get("keep_alive_minutes")
    cut = ", long prompts cut" if lim.get("long_prompts") == "cut" else ""  # absent or skip: the old label
    return (f"timeout_ms {lim.get('timeout_ms')}, max_chars {lim.get('max_chars')}, "
            f"keep-alive {f'{keep} min' if keep else 'off'}{cut}")


def _usd(x: float) -> str:
    return f"${x:,.4f}"


def _disagreements(n: int) -> str:
    return f"{n:,} disagreement{'' if n == 1 else 's'}"


def _late_lines(s: Summary) -> list[str]:
    """Shadow counts that waited for a picker call past its timeout: what it named once it ended."""
    n = sum(s.late.values())
    if not n:
        return []
    named = s.late["chose"]
    out = ["", f"Late answers: shadow counts that missed the timeout and waited for the picker (n = {n:,})",
           f"  named a route: {_pct(named, n)}"]
    other = ", ".join(f"{o} {k:,}" for o, k in s.late.most_common() if o != "chose")
    if other:
        out.append(f"  the rest: {other}")
    if named:
        out.append(f"  same route as the router: {_pct(s.late_agreed, named)}")
        out += [f"  {a} -> {b}  {k:,}" for (a, b), k in s.late_pairs.most_common()]
    if s.late_ms:
        out.append(f"  Time to answer, from the call's start: median {quantile(s.late_ms, 0.5) / 1000:.2f} s, "
                   f"95th percentile {quantile(s.late_ms, 0.95) / 1000:.2f} s (n = {len(s.late_ms):,})")
    out.append("  None of these was in time for a served request; they show what the picker would choose, "
               "not what it served.")
    return out


def effort_table(rows: list[dict]) -> tuple[Counter, int]:
    """(turns by (effort sent, effort picked), distinct sessions). `None` stands for "none": no effort was sent
    (the model's default applies) or no pick (the chosen route has no `effort`)."""
    pairs: Counter = Counter()
    sessions = set()
    for rec in rows:
        pick = rec["effort_pick"]
        sent = rec.get("effort_sent")
        pairs[(sent if isinstance(sent, str) else None, pick.get("final") if isinstance(pick.get("final"), str) else None)] += 1
        sessions.add(rec.get("session_fp"))
    return pairs, len(sessions)


def _effort_lines(data: LogData) -> list[str]:
    rows = data.effort_rows
    if not rows:
        return []
    pairs, sessions = effort_table(rows)
    n = len(rows)
    out = ["", f"Effort: what Claude Code sent against what Trioditis would pick (n = {n:,} typed turns in {sessions:,} sessions)",
           "  sent -> pick = the effort in the request's output_config -> the effort of the route the picker (else the "
           "router) named, under the ceiling"]
    rank = {e: i for i, e in enumerate(EFFORTS)}
    ordered = sorted(pairs.items(), key=lambda kv: (-1 if kv[0][0] is None else rank.get(kv[0][0], 9),
                                                   -1 if kv[0][1] is None else rank.get(kv[0][1], 9)))
    rows_out = [(f"{a or 'default'} -> {b or 'none'}", k) for (a, b), k in ordered]
    width = max(len("sent -> pick"), *(len(r[0]) for r in rows_out))
    out.append(f"  {'sent -> pick':<{width}}  {'n':>6}")
    out += [f"  {name:<{width}}  {k:>6,}" for name, k in rows_out]
    both = [(a, b, k) for (a, b), k in pairs.items() if a is not None and b is not None]
    total = sum(k for _, _, k in both)
    if total:
        differ = sum(k for a, b, k in both if a != b)
        higher = sum(k for a, b, k in both if rank.get(b, 0) > rank.get(a, 0))
        out.append(f"  Pick differs from what was sent: {_pct(differ, total)}, of turns with both; "
                   f"higher in {higher:,}, lower in {differ - higher:,}.")
    out.append("  default = the client sent no effort (the model's own default applies); none = the chosen route has no "
               "`effort` in the config.")
    out.append("  The route behind each pick was wrong for 27% (picker) to 35% (router) of the 315 held-out prompts "
               "(docs/route-accuracy.md), so this shows how often the pick would differ from your own setting, "
               "not whether it was good enough.")
    if data.later:
        out.append(f"  {data.later:,} of these lines are later turns of a session; the route counts above leave them out.")
    return out


def format_report(data: LogData, s: Summary, config_path: str, today: str, picker_on: bool) -> list[str]:
    return _route_report(data, s, config_path, today, picker_on) + _effort_lines(data)


def _route_report(data: LogData, s: Summary, config_path: str, today: str, picker_on: bool) -> list[str]:
    span = f"{s.first} to {s.last}" if s.first else "no dates"
    logged = s.n - data.beside
    out = ["Route picker against the router, from the decision log",
           f"  date     {today}",
           f"  log      {' + '.join(data.files)}",
           f"  config   {config_path}",
           f"  {data.lines:,} logged requests; {logged:,} were classified with the picker on"
           f"{'' if data.beside else f' ({span})'}." if logged
           else f"  {data.lines:,} logged requests; none was classified with the picker on."]
    if data.beside:
        out.append(f"  {data.beside:,} shadow counts beside them: Claude Code first turns through the gate, classified by "
                   f"both but never served, so they carry no cost. The counts below take in both ({span}).")
    elif data.shadow:
        out.append(f"  {data.shadow:,} of the {s.n:,} are shadow counts: Claude Code first turns through the gate, "
                   "classified by both but never served, so they carry no cost.")
    if data.unreadable:
        out.append(f"  {data.unreadable:,} lines were not valid JSON and were skipped.")
    if not s.n:
        out += ["", "Nothing to count yet." + (
            " The config has a `route_picker:` block, so first turns of `auto` conversations will be logged "
            "with both routes from the next router start." if picker_on else
            " Add a `route_picker:` block to the config (config.example.yaml shows one), restart the router "
            "and run this again after some `auto` requests.")]
        return out
    if data.rest:
        out.append("  The rest were pinned follow-up turns, forced routes, explicit models, or logged with the picker off.")
    for (model, instruction), k in s.pickers.most_common():
        out.append(f"  picker   {model}, instruction {instruction} ({k:,} requests)")
    if len(s.pickers) > 1:
        out.append("  More than one picker model or instruction: the counts below pool them.")

    out += ["", f"What the picker did (n = {s.n:,})"]
    width = max(len(o) for o in s.outcomes)
    for outcome, k in s.outcomes.most_common():
        why = NOT_ASKED.get(outcome) or WHY.get(outcome)
        why = f"   ({why})" if why else ""
        out.append(f"  {outcome:<{width}}  {k:>6,}{why}")
    out.append(f"  Asked {s.asked:,} times, named a route: {_pct(s.chose, s.asked)}")
    if s.outcomes["cold"]:
        warm = s.asked - s.outcomes["cold"]
        out.append(f"  Not counting cold starts: {_pct(s.chose, warm)}" if warm else "  Every call was a cold start.")
    if s.ms:
        out.append(f"  Time to answer: median {quantile(s.ms, 0.5) / 1000:.2f} s, 95th percentile "
                   f"{quantile(s.ms, 0.95) / 1000:.2f} s (n = {len(s.ms):,})")
    labelled = {k: c for k, c in s.by_limits.items() if k}
    if labelled:
        out += ["", "By the limits in force (shadow lines log them from this version on)"]
        for label, c in sorted(labelled.items(), key=lambda kv: -sum(kv[1].values())):
            out.append(f"  {label}: n = {sum(c.values()):,}; " + ", ".join(f"{o} {k:,}" for o, k in c.most_common()))
        if "" in s.by_limits:
            out.append(f"  no limits logged (older lines and served requests): n = {sum(s.by_limits[''].values()):,}")
    out += _late_lines(s)
    if not s.chose:
        out += ["", "The picker never named a route, so there is no disagreement to count. "
                    "`trioditis check` says whether it answers."]
        return out

    out += ["", f"Where the picker chose (n = {s.chose:,})",
            f"  same route as the router: {_pct(s.agreed, s.chose)}"]
    if s.pairs:
        rows = [(f"{a} -> {b}", k) for (a, b), k in s.pairs.most_common()]
        width = max(len("router -> picker"), *(len(r[0]) for r in rows))
        out.append(f"  {'router -> picker':<{width}}  {'n':>6}")
        out += [f"  {name:<{width}}  {k:>6,}" for name, k in rows]
    out.append("  The log has no labels: this counts disagreement, not which of the two was right.")

    c = s.cost
    kept = "served on the router's route (an adopted setting, trioditis reinforce)"
    if c.by_router and not c.n:
        out += ["", f"{_disagreements(c.by_router)} {'was' if c.by_router == 1 else 'were'} {kept}, so there is no cost to compare."]
    if c.n:
        out += ["", f"What the {_disagreements(c.n)} cost (an estimate)"]
        if c.priced:
            diff = c.served - c.router
            out.append(f"  {c.priced:,} of {c.n:,} could be priced. As served: {_usd(c.served)}. The same token counts on the "
                       f"model the router's route usually answered with: {_usd(c.router)}. Difference: {'+' if diff >= 0 else '-'}{_usd(abs(diff))}.")
            out.append("  \"Usually\" is the model that route most often answered with in this log, or its first "
                       "configured model when the log has none. Another model would have written a different number "
                       "of tokens, so read the difference as a direction and a rough size.")
            out.append("  Only the classified requests are in it. Later turns pinned to the same route are not counted, "
                       "and in a long conversation they can hold most of the tokens.")
        else:
            out.append("  None could be priced.")
        if c.priced < c.n:
            out.append(f"  {c.n - c.priced:,} had no price: the call failed, logged no token counts, used a model "
                       "missing from prices.json, or the router's route is no longer in this config.")
        if c.by_router:
            out.append(f"  {c.by_router:,} more {'was' if c.by_router == 1 else 'were'} {kept}: left out.")
    return out


def run(cfg: Config, args, *, prices: Prices | None = None, today: str = "") -> int:
    path = args.log or cfg.logging.path
    if not path:
        sys.exit("eval-routes: the config sets `logging.path` to nothing, so no decision log exists; "
                 "name a file after --log, or set logging.path and restart the router")
    try:
        data = read_log(path)
        read_shadow(data, path)
    except LogError as err:
        sys.exit(f"eval-routes: {err}")
    s = summarise(cfg, data.records, prices or Prices(), data.served)
    lines = format_report(data, s, str(getattr(args, "config", "")), today or dt.date.today().isoformat(),
                          cfg.route_picker is not None)
    print("\n".join(w for line in lines for w in _fit(line)).rstrip())
    return 0
