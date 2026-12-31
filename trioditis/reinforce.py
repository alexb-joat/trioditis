# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis reinforce`: the labelled gate a routing change has to pass, and the undo (docs/staying-current.md).

    trioditis reinforce run               gate each candidate; adopt the first that passes, and watch it
    trioditis reinforce run --dry-run     the gate's verdict on each candidate; writes nothing
    trioditis reinforce revert [--all]    take back the last adoption, or all of them

An adoption is watched (adoptwatch.py): when the picker and the router stop agreeing as often as before
it, `trioditis refit` and `trioditis check` propose the undo. Nothing here takes a change back by itself.

The gate scores a candidate setting against the setting in force on every row of the labelled gate set
(config `reinforce.labels`), the same rows for both. Network calls: the config's local embeddings
provider and its local route picker, once per row each. The gate set's prompts go nowhere else and are
never written anywhere.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx

from trioditis_metrics.stats import paired_difference, wilson

from . import adopted, adoptwatch, asyncrun
from .adopted import PICKER_SERVES, THRESHOLD, AdoptedChanged, AdoptedError
from .badkey import BadKey, naming
from .config import Config
from .evallog import LogError
from .evalroutes import LabelsError, Memo, Row, classify, read_labels, request_text
from .privatefile import append_private
from .refit import MIN_DAY_CALLS, WARMUP_DAYS, notebook_path
from .router import ROUTE_PICKER_INSTRUCTION, Embedder, PickerNoRoute, RoutePickerClient

MARGIN = 0.05           # the interval of candidate minus in-force must stay above minus this (5 points)
BATCH_CANDIDATES = 5    # a label batch decides this many candidates, then it is spent
OFF = ("the loop is off: this config has no `reinforce:` block. Add one with `labels:` (the labelled gate "
       "set, a CSV with prompt and expected_route) to turn it on; see docs/staying-current.md")


@dataclass(frozen=True)
class Verdict:
    """A candidate setting against another on the same rows."""
    n: int
    other_right: int
    candidate_right: int
    only_candidate: int
    only_other: int
    diff: float
    low: float
    high: float
    passed: bool
    why: str


def gate(other: list[bool], candidate: list[bool], margin: float = MARGIN) -> Verdict:
    """The gate's rule: the candidate passes only when it is right on more rows AND the 95% interval of
    the paired difference (candidate minus other, over every row) stays above minus `margin`."""
    if len(other) != len(candidate) or not other:
        raise ValueError("the gate needs the same rows, at least one, under both settings")
    n = len(other)
    b = sum(c and not o for o, c in zip(other, candidate, strict=True))
    c = sum(o and not c for o, c in zip(other, candidate, strict=True))
    diff, low, high = paired_difference(b, c, n)
    more = sum(candidate) > sum(other)
    if not more:
        passed, why = False, ("it is right on the same number of rows" if b == c else "it is right on fewer rows")
    elif low <= -margin:
        passed, why = False, (f"it is ahead, but the interval reaches {low * 100:+.1f} points, "
                              f"below the {-margin * 100:g}-point margin")
    else:
        passed, why = True, f"right on more rows and the interval stays above {-margin * 100:g} points"
    return Verdict(n, sum(other), sum(candidate), b, c, diff, low, high, passed, why)


# ---------------------------------------------------------------- what each row would be routed to

@dataclass
class Facts:
    """Per row: the router's own route at each threshold asked for, and the picker's route (None when
    the picker would not be asked or named no route). Routes only, no prompt text."""
    expected: list[str]
    router: dict[float, list[str]]
    picker: list[str | None]
    picker_asked: int = 0
    picker_no_route: int = 0

    def right(self, threshold: float | None, serves: bool) -> list[bool]:
        routes = self.router[threshold]
        return [(p if serves and p is not None else r) == e
                for r, p, e in zip(routes, self.picker, self.expected, strict=True)]


class EmbedderDown(Exception):
    """The embeddings provider failed while the gate asked it first; the message says why."""


async def collect(cfg: Config, rows: list[Row], thresholds: list[float | None], embedder, picker) -> Facts:
    memo = Memo(embedder) if embedder is not None else None
    if memo is not None:
        try:
            with naming(cfg.providers[cfg.embeddings.provider].api_key_env):
                for r in rows:  # ask first: on an embedder error the router answers from keywords alone, without saying so
                    await memo.similarities(request_text(r.prompt))
        except BadKey:
            raise
        except Exception as err:  # unreachable, not pulled, an odd reply: the rows can't be graded with embeddings
            raise EmbedderDown(f"{type(err).__name__}: {err}") from err
    router: dict[float | None, list[str]] = {}
    for t in thresholds:
        c = cfg if t is None else dataclasses.replace(cfg, embeddings=dataclasses.replace(cfg.embeddings, threshold=t))
        router[t] = [await classify(c, r.prompt, memo) for r in rows]
    facts = Facts([r.expected for r in rows], router, [None] * len(rows))
    if picker is None:
        return facts
    p = cfg.route_picker
    for i, r in enumerate(rows):
        text = request_text(r.prompt)
        if not text.strip() or (len(text) > p.max_chars and p.long_prompts != "cut"):
            continue  # the running router would not ask the picker either
        facts.picker_asked += 1
        try:
            # With long_prompts: cut the running router gives it the first max_chars characters; so does this.
            with naming(cfg.providers[p.provider].api_key_env):
                facts.picker[i] = await picker.pick(text[:p.max_chars])  # waited for: the gate is about routes, not time
        except PickerNoRoute:
            facts.picker_no_route += 1
    return facts


# ---------------------------------------------------------------- one run

def gate_rows(cfg: Config) -> list[Row]:
    """The gate set's rows. A missing file gets this command's own advice, not eval-routes's."""
    if not Path(cfg.reinforce.labels).is_file():
        raise LabelsError(f"no gate set at {cfg.reinforce.labels} (config reinforce.labels); it is a CSV with the "
                          "columns prompt and expected_route, see docs/staying-current.md")
    return read_labels(cfg.reinforce.labels, cfg.routes)


def labels_sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def asked_of(cfg: Config) -> str:
    """What the picker question is about, beside the labels: the picker, what it is told, and what the router
    alone decides from. An answer about one picker says nothing about the next."""
    p, emb = cfg.route_picker, cfg.embeddings
    basis = {
        "picker": [p.provider, p.model, p.max_chars, p.long_prompts, ROUTE_PICKER_INSTRUCTION] if p else None,
        "embeddings": [emb.provider, emb.model, emb.threshold] if emb else None,
        "routes": [[n, r.description, list(r.keywords), [x.pattern for x in r.patterns], list(r.examples)]
                   for n, r in cfg.routes.items()],
        "default": cfg.default_route,
    }
    return hashlib.sha256(json.dumps(basis).encode()).hexdigest()[:16]


def _answers(entry: dict, flip: bool) -> bool:
    """Whether a decision about the picker chose the setting now in force over `flip`, its opposite. After another
    picker's answer changed the setting, the one in force may be the one this decision turned down."""
    return (entry.get("value") == flip) != bool(entry.get("passed"))


def candidates(cfg: Config, doc: dict, sha: str) -> tuple[list[tuple[str, object]], list[str]]:
    """(candidates to gate, notes). This version puts one question to the labels, once per batch
    and picker setup: should the picker's route be served? Threshold steps are proposed from traffic, which waits."""
    notes = []
    batch = doc.get("batch") if (doc.get("batch") or {}).get("sha256") == sha else None
    decided = (batch or {}).get("decided") or []
    out: list[tuple[str, object]] = []
    if cfg.route_picker is None:
        notes.append("route picker: no candidate (the config has no `route_picker:` block, so there is nothing "
                     "to compare the router with)")
    else:
        flip = not adopted.effective(cfg, doc["values"], PICKER_SERVES)
        now = asked_of(cfg)
        # An entry from before `asked_of` was recorded doesn't say which picker it was about. A value taken back by hand
        # stays out all the same; a gate decision is asked once more, which costs one of the batch's five.
        taken_back = any(r.get("setting") == PICKER_SERVES and r.get("value") == flip and r.get("batch") == sha
                         and r.get("asked_of") in (None, now) for r in doc.get("reverted") or [])
        if len(decided) >= BATCH_CANDIDATES:
            notes.append(f"this label batch has decided {len(decided)} candidates and is spent: nothing is gated "
                         "until the gate set changes")
        elif any(d.get("setting") == PICKER_SERVES and d.get("asked_of") == now and _answers(d, flip)
                 for d in decided):
            notes.append("route picker: no candidate (this label batch has already answered whether the picker serves)")
        elif taken_back:
            notes.append(f"route picker: no candidate (serves {adopted.show(flip)} was taken back; it is not "
                         "proposed again until the gate set changes)")
        else:
            out.append((PICKER_SERVES, flip))
    if cfg.embeddings is not None:
        notes.append("embeddings.threshold: no candidate (a step is proposed from traffic, which this version "
                     "does not read yet)")
    return out, notes


def _score(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k} of {n} ({k / n * 100:.1f}%, 95% interval {lo * 100:.1f} to {hi * 100:.1f}%)"


def _verdict_lines(v: Verdict, against: str) -> list[str]:
    return [f"  against {against}: candidate right on {_score(v.candidate_right, v.n)}; "
            f"{against} on {_score(v.other_right, v.n)}",
            f"    only the candidate right on {v.only_candidate} row(s), only {against} on {v.only_other}; "
            f"difference {v.diff * 100:+.1f} points, 95% interval {v.low * 100:+.1f} to {v.high * 100:+.1f}",
            f"    {'passes' if v.passed else 'does not pass'}: {v.why}"]


def _ready_to_adopt(cfg: Config, doc: dict, today: str) -> dict:
    """The watch baseline an adoption today would be judged against; exits with the reason when the loop
    must not adopt today (each refusal names its cause and what to do)."""
    later = "`trioditis reinforce run --dry-run` shows the gate's verdict now and writes nothing"
    if adopted.last_change_day(doc) == today:
        sys.exit(f"reinforce: one change a day, and one was made today ({today}); nothing is adopted. Run this "
                 f"again tomorrow; {later}")
    if not cfg.logging.path:
        sys.exit("reinforce: logging is off (no `logging.path`), so an adoption could not be watched; nothing is "
                 f"adopted. Set `logging.path` and let it collect picker answers; {later}")
    try:
        days = adoptwatch.read_days(cfg)
    except LogError as err:
        sys.exit(f"reinforce: can't read the logs the watch charts ({err}); nothing is adopted")
    newest = adoptwatch.newest(doc)
    if newest is not None:
        w = adoptwatch.watch(newest, days)
        if w["status"] == "alarm":
            sys.exit(f"reinforce: the watch proposes taking back the last adoption ({adoptwatch.line(w)}); nothing "
                     "new is adopted while that stands. Run `trioditis reinforce revert`, or run this again once "
                     "agreement is back inside its limits")
    base = adoptwatch.baseline(days, today)
    if len(base) < WARMUP_DAYS:
        sys.exit(f"reinforce: an adoption can't be watched yet: the logs hold {len(base)} day(s) with at least "
                 f"{MIN_DAY_CALLS} picker answers before today, and the watch needs {WARMUP_DAYS} for its baseline; "
                 "nothing is adopted. Picker answers come from routed requests and, with "
                 f"`route_picker.shadow_claude_code: true`, from Claude Code's first turns; {later}")
    return adoptwatch._summary(base)


def run(cfg: Config, args, *, embedder=None, picker=None, path: Path | None = None,
        notebook: Path | None = None) -> int:
    """`trioditis reinforce run`. `embedder`, `picker`, `path` and `notebook` are for tests."""
    if cfg.reinforce is None:
        sys.exit(f"reinforce: {OFF}")
    try:
        rows = gate_rows(cfg)
        sha = labels_sha(cfg.reinforce.labels)
        doc = adopted.read(path)
    except (LabelsError, AdoptedError) as err:
        sys.exit(f"reinforce: {err}")
    at = adopted.now_iso()
    today = at[:10]
    watch_base = None if args.dry_run else _ready_to_adopt(cfg, doc, today)
    batch = doc.get("batch") if (doc.get("batch") or {}).get("sha256") == sha else None
    force = {s: adopted.effective(cfg, doc["values"], s) for s in adopted.SETTINGS}
    start = (batch or {}).get("baseline") or force  # the setting in force when this batch was first seen
    cands, notes = candidates(cfg, doc, sha)

    def setting(base: dict, change: tuple[str, object] | None = None) -> tuple[float | None, bool]:
        s = {**base, **({change[0]: change[1]} if change else {})}
        return s[THRESHOLD], bool(s[PICKER_SERVES])

    wanted = [setting(force), setting(start)] + [setting(force, c) for c in cands]
    thresholds = list(dict.fromkeys(t for t, _ in wanted))

    async def go() -> Facts:
        if embedder is not None or picker is not None:
            return await collect(cfg, rows, thresholds, embedder, picker)
        # Only the config's LOCAL embeddings provider and route picker are contacted: no redirects, no proxy.
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            return await collect(cfg, rows, thresholds, Embedder(cfg, client) if cfg.embeddings else None,
                                 RoutePickerClient(cfg, client) if cfg.route_picker and cands else None)

    try:
        facts = asyncrun.run(go())
    except BadKey as err:
        sys.exit(f"reinforce: {err}; nothing was gated")
    except EmbedderDown as err:
        sys.exit(f"reinforce: the embeddings provider {cfg.embeddings.provider!r} did not answer ({err}), so the gate "
                 "would grade a keywords-only router; nothing was gated. Start it (for Ollama: `ollama serve` and "
                 f"`ollama pull {cfg.embeddings.model}`) and run again")
    except (httpx.HTTPError, OSError, ValueError, RecursionError, KeyError) as err:
        sys.exit(f"reinforce: a local model call failed ({type(err).__name__}: {err}); the gate needs the "
                 "embeddings provider and the route picker to answer. `trioditis check` shows which does not")

    print(f"gate set {cfg.reinforce.labels}: {len(rows)} rows, sha256 {sha[:16]}"
          + ("" if batch else " (a batch this loop has not gated yet)"))
    print("in force: " + "; ".join(adopted.layer_lines(cfg, doc)))
    now_right = facts.right(*setting(force))
    print(f"  right on {_score(sum(now_right), len(rows))}")
    gated = []   # (candidate, verdict against the setting in force, verdict against the batch's start or None, passed)
    for c in cands:
        name = _name(c[0])
        print(f"candidate: {name} {adopted.show(c[1])}")
        if c[0] == PICKER_SERVES:
            p = cfg.route_picker
            others = ("empty; long_prompts: cut gave it the first max_chars characters of longer rows"
                      if p.long_prompts == "cut" else f"over max_chars {p.max_chars:,} or empty")
            print(f"  the picker was asked on {facts.picker_asked} of {len(rows)} rows (the others are {others}) "
                  f"and named no route on {facts.picker_no_route}")
        cand_right = facts.right(*setting(force, c))
        v = gate(now_right, cand_right)
        for line in _verdict_lines(v, "the setting in force"):
            print(line)
        v0 = None
        # Going back to where the batch started is no drift from it, and can never be "ahead" of itself.
        if setting(start) not in (setting(force), setting(force, c)):
            v0 = gate(facts.right(*setting(start)), cand_right)
            for line in _verdict_lines(v0, "the setting this batch started from"):
                print(line)
        gated.append((c, v, v0, v.passed and (v0 is None or v0.passed)))
    for note in notes:
        print(note)
    would = next((g for g in gated if g[3]), None)
    if args.dry_run:
        if would and adopted.last_change_day(doc) == today:
            print(f"would not adopt today: one change a day, and one was made on {today}")
        elif would:
            print(f"would adopt: {_name(would[0][0])} {adopted.show(would[0][1])}")
        else:
            print("would adopt: nothing")
        print("dry run: nothing written")
        return 0
    return _adopt(cfg, doc, sha, start, batch, gated, would, watch_base, at, path, notebook)


def _name(setting: str) -> str:
    return "route picker serves" if setting == PICKER_SERVES else setting


def _verdict(v: Verdict) -> dict:
    return {"n": v.n, "other_right": v.other_right, "candidate_right": v.candidate_right,
            "only_candidate": v.only_candidate, "only_other": v.only_other,
            "diff": v.diff, "low": v.low, "high": v.high}


def _adopt(cfg, doc, sha, start, batch, gated, would, watch_base, at, path, notebook) -> int:
    """Write what this run decided: every gated candidate goes into the batch (a batch decides at most
    BATCH_CANDIDATES), and the first that passed is adopted and logged."""
    if not gated:
        print("adopted: nothing (no candidate to gate); nothing written")
        return 0
    new = json.loads(json.dumps(doc))
    new["batch"] = {"sha256": sha, "baseline": start,
                    "decided": list((batch or {}).get("decided") or [])
                    + [{"setting": c[0], "value": c[1], "passed": ok, "at": at,
                        "asked_of": asked_of(cfg)} for c, _, _, ok in gated]}
    target = path or adopted.adopted_path()
    if would is None:
        _write_run(new, path, doc)
        print(f"adopted: nothing; the batch's decisions are in {target}")
        return 0
    (setting, value), v, v0, _ = would
    info = {"labels_sha256": sha, "margin": MARGIN, "in_force": _verdict(v),
            "batch_start": None if v0 is None else _verdict(v0), "watch_baseline": watch_base,
            "asked_of": asked_of(cfg)}
    try:
        new = adopted.adopt(cfg, new, setting, value, at=at, gate=info, reason="passed the labelled gate")
    except AdoptedError as err:  # the limits in adopted.py have the last word
        sys.exit(f"reinforce: {err}; nothing is adopted")
    before = new["history"][-1]["before"]
    _write_run(new, path, doc)
    book = notebook or notebook_path()
    base = (f"agreement {watch_base['agreement'] * 100:.0f}% over {watch_base['days']} days to {watch_base['to']}"
            if watch_base and watch_base.get("agreement") is not None else "no baseline")
    finding = (f"routing: {_name(setting)} {adopted.show(before)} -> {adopted.show(value)} adopted: right on "
               f"{v.candidate_right} of {v.n} gate rows against {v.other_right} (difference {v.diff * 100:+.1f} "
               f"points, 95% interval {v.low * 100:+.1f} to {v.high * 100:+.1f}); watched against {base}")
    logged = _log(book, json.dumps({
        "ts": at, "system": "trioditis", "kind": "routing_adopt", "decision": "adopted", "setting": setting,
        "before": before, "after": value, "gate": info, "finding": finding,
        "key": f"routing_adopt:{setting}:{at}"}) + "\n")
    print(f"adopted: {_name(setting)} {adopted.show(value)}; written to {target}; the running router picks it up "
          f"within a second or two." + (f" Logged in {book}" if logged else ""))
    print(f"watch: armed against {base}; `trioditis check` shows it, `trioditis refit` charts it daily, and when "
          "agreement falls below its limit it proposes the undo (`trioditis reinforce revert`); it never takes "
          "anything back itself")
    return 0 if logged else 1


def _log(book: Path, lines: str) -> bool:
    """Notebook lines for a change already written to the adopted file. When they can't be written, say that the
    change is in force all the same: a bare error would read as if nothing had happened."""
    try:
        append_private(book, lines, new_line=True)
    except OSError as err:
        print(f"reinforce: the change is in force, but its line could not be written to {book} "
              f"({err.strerror or err}); the adopted values file keeps its history", file=sys.stderr)
        return False
    return True


def _write_run(new: dict, path: Path | None, was: dict) -> None:
    """What a run decided, unless the file changed since the run read it: the verdict was against those values."""
    try:
        adopted.write(new, path, was=was)
    except AdoptedChanged:
        sys.exit("reinforce: the adopted values changed while this run was grading (a `trioditis reinforce revert`, "
                 "another run, or an edit), so its verdict is out of date: nothing is adopted and nothing written. "
                 "The next run grades against the values now in force")
    except AdoptedError as err:
        sys.exit(f"reinforce: {err}; nothing is adopted")
    except OSError as err:
        sys.exit(f"reinforce: {_cannot_write(path, err)}, so nothing is adopted. Then run it again")


def _cannot_write(path: Path | None, err: OSError) -> str:
    path = path or adopted.adopted_path()
    return f"cannot write {path} ({err.strerror or err}): free disk space or make {path.parent} writable"


def revert(cfg: Config, args, *, path: Path | None = None, notebook: Path | None = None) -> int:
    """`trioditis reinforce revert`: works with the loop on or off, since it only takes back."""
    try:
        doc = adopted.read(path)
    except AdoptedError as err:
        sys.exit(f"reinforce: {err}")
    at = adopted.now_iso()
    w, _ = adoptwatch.current(cfg, doc)
    new, entries = adopted.revert(cfg, doc, at=at, everything=args.all, reason="taken back by hand")
    for e in entries:  # the same dicts as the new history's entries
        if w and w["status"] == "alarm" and e["undoes"] == w["adopted_at"]:
            e["reason"] = f"taken back by hand on the watch's undo proposal (alarm since {w['alarm_day']})"
    if not entries:
        print("nothing to take back: no adopted value is in force (the config.yaml values serve)")
        return 0
    if not args.dry_run:
        try:
            adopted.write(new, path, was=doc)
        except AdoptedChanged:
            sys.exit("reinforce: the adopted values changed while this was working out what to take back, so nothing is "
                     "taken back yet. Run `trioditis reinforce revert` again")
        except AdoptedError as err:
            sys.exit(f"reinforce: {err}")
        except OSError as err:
            sys.exit(f"reinforce: {_cannot_write(path, err)}; nothing is taken back yet. Then run "
                     f"`trioditis reinforce revert` again")
    for e in entries:
        print(f"{e['setting']}: {adopted.show(e['before'])} back to {adopted.show(e['after'])} "
              f"(adopted {str(e['undoes'])[:10]})")
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    book = notebook or notebook_path()
    logged = _log(book, "".join(json.dumps({
        "ts": at, "system": "trioditis", "kind": "routing_revert", "setting": e["setting"], "before": e["before"],
        "after": e["after"], "undoes": e["undoes"], "reason": e["reason"],
        "finding": f"routing: {e['setting']} {adopted.show(e['before'])} taken back to {adopted.show(e['after'])} by hand",
        "key": f"routing_revert:{e['setting']}:{at}"}) + "\n" for e in entries))
    print(f"written to {path or adopted.adopted_path()}; the running router picks it up within a second or two."
          + (f" Logged in {book}" if logged else ""))
    return 0 if logged else 1


def check_lines(cfg: Config, path: Path | None = None) -> list[str]:
    """What `trioditis check` says about the loop ([] when it is off and nothing is adopted)."""
    try:
        doc = adopted.read(path)
    except AdoptedError as err:
        return [f"reinforce: {err}"] if cfg.reinforce is not None else []
    if cfg.reinforce is None:
        held = ", ".join(doc["values"])
        return [f"reinforce: off (no `reinforce:` block), so the adopted value(s) for {held} are ignored and the "
                "config.yaml values serve"] if held else []
    labels = Path(cfg.reinforce.labels)
    try:
        found = f"{len(gate_rows(cfg))} rows"
    except LabelsError as err:
        found = f"NOT usable ({err})"
    lines = [f"reinforce: on; gate set {labels}: {found}"]
    lines += [f"  {line}" for line in adopted.layer_lines(cfg, doc)]
    lines += [f"  {line}" for line in watch_lines(cfg, doc)]
    if cfg.route_picker is None:
        lines.append("  no `route_picker:` block: the loop has nothing to compare the router with, so it proposes nothing")
    return lines


def watch_lines(cfg: Config, doc: dict) -> list[str]:
    """The watch on the adoption `revert` would take back ([] when nothing is adopted)."""
    w, error = adoptwatch.current(cfg, doc)
    return [adoptwatch.line(w)] if w else [f"watch: {error}"] if error else []
