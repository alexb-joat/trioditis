# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis oversee`: an overseer that reviews the effort decisions in shadow.jsonl, one verdict per turn.

Effort routing (trioditis/effort.py) logs, for every typed Claude Code turn, the effort the client sent and the
effort Trioditis would pick, as numbers. This command reads the turns not yet reviewed, finds each one in Claude
Code's own transcript, builds a small case (the prompt cut to 2,000 characters; what followed until the next typed
message: tool calls, tool errors, output tokens, minutes; the first 300 characters of that next message, which
shows whether the person corrected it; the effort sent; the pick and its steps) and asks a judge which effort the
turn needed. The verdicts go to `oversight.jsonl` beside the decision log, owner-only, with the judge's reason of
at most 20 words (the judge is told never to quote the prompt, and a reason that does is dropped).

The join: a transcript's file name is the session id, and `fingerprint(session id, kind="session")` is the line's
`session_fp`. Inside it the turn is the typed message whose `prompt_fp` equals the line's; failing that, the
latest typed message before the line's time (at most 10 minutes earlier). The summary says how many lines joined
each way and how many did not.

A turn is reviewed once its outcome is known: the next typed message has arrived, or the session has been quiet for
10 minutes. A cursor file (`oversight.cursor.json`) records what was judged, so no case is judged twice.

The only network call is the judge. The default is `claude -p --model sonnet --setting-sources "" --tools ""` on
your own Claude subscription (never `--bare`, which bills per token): the prompt text goes to Anthropic, which is
where the session already sent it. `--judge ollama:<model>` asks a local model through a `local: true` provider
instead and sends nothing off the machine. `--dry-run` calls nothing and writes nothing. At most `--max-calls` calls,
10 cases each, per run. Nothing runs unless you run the command.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .config import EFFORTS, Config
from .envvars import child_env
from .plan import _epoch, claude_home
from .privatefile import append_log, refusal, write_private
from .router import TAGS_TIMEOUT_S, _parts, read_tags, runs_elsewhere, tags_request
from .security import fingerprint
from .shadow import is_typed, prompt_of

CASES_PER_CALL = 10
UNREADABLE = (ValueError, RecursionError)   # what json raises on text that is not JSON or is nested too deep
PROMPT_CHARS = 2000          # how much of a prompt the judge reads
NEXT_CHARS = 300             # how much of the next typed message
SETTLE_S = 600               # a session quiet this long has finished: its last turn can be judged
TIME_JOIN_MAX_S = 600        # a time join takes a typed message at most this long before the line
GIVE_UP_S = 7 * 86400        # a line that joined to nothing for this long is dropped from the cursor
CURSOR_MAX = 50_000
OVERSIGHT_MAX = 10 * 1024 * 1024
REASON_WORDS = 20

JUDGE_SYSTEM = (
    "You review decisions of a router that picks the reasoning effort (low, medium, high, xhigh, max) Claude Code "
    "should use for a typed prompt. For each case, say which effort level the prompt needed, judging from the "
    "prompt, what followed it (tool calls, tool errors, output tokens, minutes) and whether the next message "
    "corrects or repeats the request. low: a short factual question or a trivial edit. medium: routine writing or a "
    "small, clear change. high: ordinary coding work, debugging, changes across files. xhigh: hard reasoning, "
    "design, long chains of dependent steps. max: only when nothing less would have done. Answer with JSON only: an "
    f"array with one object per case, in order: {{\"id\": <the case's id>, \"effort\": \"<one of the five>\", "
    f"\"reason\": \"<at most {REASON_WORDS} words, in your own words, never quoting the prompt>\"}}. No other text.")


class JudgeError(Exception):
    """The judge could not answer; the message says why."""


Judge = Callable[[list[dict]], list[dict]]


# --- transcripts -----------------------------------------------------------------------------------

@dataclass
class Turn:
    """One typed message in a transcript, and what followed it until the next typed message."""
    at: float
    text: str
    fp: str
    calls: set = field(default_factory=set)
    errors: int = 0
    out: dict = field(default_factory=dict)   # message id -> output tokens (a message streams over several lines)
    last: float = 0.0

    def followed(self) -> dict:
        return {"tool_calls": len(self.calls), "tool_errors": self.errors, "output_tokens": sum(self.out.values()),
                "minutes": round(max(self.last - self.at, 0.0) / 60, 1)}


def index_sessions(home: Path) -> dict[str, Path]:
    """session_fp -> the newest transcript of that session (file name = session id)."""
    found: dict[str, Path] = {}
    for p in sorted((home / "projects").glob("*/*.jsonl"), key=lambda q: q.stat().st_mtime):
        found[fingerprint(p.stem, kind="session")] = p
    return found


_IMAGE_ONLY = re.compile(r"(?:\[Image: source: [^\]\n]*\]\n?)+")


def read_transcript(path: Path) -> list[Turn]:
    turns: list[Turn] = []
    pasted: float | None = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"user"' not in line and '"assistant"' not in line:
                continue
            try:
                o = json.loads(line)
            except UNREADABLE:
                continue
            if not isinstance(o, dict) or o.get("isSidechain") or o.get("isCompactSummary"):
                continue
            at, m = _epoch(o.get("timestamp")), o.get("message")
            if at is None or not isinstance(m, dict):
                continue
            if o.get("type") == "user":
                said = {"role": "user", "content": m.get("content")}
                parts = _parts(m.get("content"))
                if not o.get("isMeta") and any(p.get("type") == "image" for p in parts) and not is_typed(said):
                    pasted = at  # an image pasted with no text: Claude Code writes its marker as the next, meta, line
                elif o.get("isMeta") and pasted is not None and abs(at - pasted) <= 2 and is_typed(said) \
                        and _IMAGE_ONLY.fullmatch(prompt_of({"messages": [said]})[0]):
                    text = prompt_of({"messages": [said]})[0]  # seen 4 Dec: the request carries the marker as its text
                    turns.append(Turn(at, text, fingerprint(text, kind="prompt"), last=at))
                    pasted = None
                    continue
                if not o.get("isMeta") and is_typed(said):
                    text = prompt_of({"messages": [said]})[0]
                    if text.strip():
                        turns.append(Turn(at, text, fingerprint(text, kind="prompt"), last=at))
                        continue
                if turns:
                    turns[-1].errors += sum(1 for p in _parts(m.get("content"))
                                            if p.get("type") == "tool_result" and p.get("is_error") is True)
                    turns[-1].last = max(turns[-1].last, at)
            elif o.get("type") == "assistant" and turns:
                t = turns[-1]
                for p in _parts(m.get("content")):
                    if p.get("type") == "tool_use" and isinstance(p.get("id"), str):
                        t.calls.add(p["id"])
                usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
                n, mid = usage.get("output_tokens"), m.get("id")
                if isinstance(mid, str) and isinstance(n, int) and not isinstance(n, bool):
                    t.out[mid] = max(t.out.get(mid, 0), n)
                t.last = max(t.last, at)
    return turns


# --- the shadow lines, the join, the cases -----------------------------------------------------------

def key_of(rec: dict) -> str:
    return f"{rec.get('session_fp')}:{rec.get('prompt_fp')}:{rec.get('messages')}"


def read_turn_lines(shadow: Path) -> list[dict]:
    """Effort turn lines of shadow.jsonl (and `.1` first), oldest first."""
    out = []
    for q in (shadow.with_name(shadow.name + ".1"), shadow):
        if not q.is_file():
            continue
        for line in q.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except UNREADABLE:
                continue
            if isinstance(rec, dict) and rec.get("shadow") is True and isinstance(rec.get("effort_pick"), dict) \
                    and isinstance(rec.get("session_fp"), str) and rec["session_fp"] \
                    and isinstance(rec.get("prompt_fp"), str) and rec["prompt_fp"]:
                out.append(rec)
    return out


@dataclass
class Case:
    rec: dict
    how: str            # "fp" or "time"
    turn: Turn
    nxt: str | None     # the next typed message's text
    closed: bool        # the outcome is known

    @property
    def key(self) -> str:
        return key_of(self.rec)


def join(rec: dict, turns: list[Turn], claimed: frozenset[str] | set[str] = frozenset()) -> tuple[str, int] | None:
    """(how, index into turns) of the typed message behind a shadow line, or None. `claimed`: the prompt hashes
    of the session's other lines; the time join never takes their messages (seen 4 Dec: a request Claude Code sent
    right after a turn ended matched no typed message and would have judged that turn twice)."""
    ts = _epoch(rec.get("ts"))
    same = [i for i, t in enumerate(turns) if t.fp == rec.get("prompt_fp")]
    if same:
        if ts is None:
            return "fp", same[-1]
        before = [i for i in same if turns[i].at <= ts + 5]  # the line is written after the request left
        return "fp", (before[-1] if before else min(same, key=lambda i: abs(turns[i].at - ts)))
    if ts is None:
        return None
    near = [i for i, t in enumerate(turns) if t.at <= ts + 5 and ts - t.at <= TIME_JOIN_MAX_S and t.fp not in claimed]
    return ("time", near[-1]) if near else None


def case_json(c: Case, n: int, *, lengths_only: bool = False) -> dict:
    """The case as the judge sees it. With `lengths_only` (the dry run) each text is replaced by its length."""
    def text(s: str | None, cut: int):
        if s is None:
            return None
        return f"<{len(s):,} characters>" if lengths_only else s[:cut]
    r = c.rec
    steps = r.get("effort_steps") if isinstance(r.get("effort_steps"), list) else []
    chosen = next((s.get("route") for s in steps if isinstance(s, dict) and s.get("step") == "chosen"), None)
    return {"id": n, "prompt": text(c.turn.text, PROMPT_CHARS), "prompt_chars": len(c.turn.text),
            "followed_by": c.turn.followed(), "next_message": text(c.nxt, NEXT_CHARS),
            "effort_sent": r.get("effort_sent"), "trioditis": {"route": chosen, "pick": r["effort_pick"].get("final"),
                                                               "steps": steps}}


def clean_reason(reason, *sources: str) -> str:
    """At most 20 words and 200 characters; empty when 5 words in a row come from the prompt or the next message
    (the judge was told not to quote them)."""
    text = " ".join(str(reason or "").split()[:REASON_WORDS])[:200]
    grams = set()
    for s in sources:
        w = re.findall(r"\w+", (s or "").lower())
        grams |= {tuple(w[i:i + 5]) for i in range(len(w) - 4)}
    rw = re.findall(r"\w+", text.lower())
    return "" if any(tuple(rw[i:i + 5]) in grams for i in range(len(rw) - 4)) else text


# --- judges ------------------------------------------------------------------------------------------

def _array(text: str) -> list[dict]:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    a, b = t.find("["), t.rfind("]")
    if a < 0 or b < a:
        raise JudgeError("the judge's answer holds no JSON array")
    try:
        out = json.loads(t[a:b + 1])
    except UNREADABLE as e:
        raise JudgeError(f"the judge's answer is not valid JSON ({type(e).__name__})") from None
    return [o for o in out if isinstance(o, dict)]


def _case_number(answer: object) -> int | None:
    """The case a verdict is for: its `id` as a number, also when the judge wrote it in quotes. Anything else
    (a list, a mapping, no id) is no verdict; the answer is model output, so its shape is never trusted."""
    v = answer.get("id") if isinstance(answer, dict) else None
    if isinstance(v, str) and v.strip().isascii() and v.strip().isdigit() and len(v.strip()) <= 9:
        return int(v.strip())
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def claude_judge(timeout: float, runner=subprocess.run, which=shutil.which) -> Judge:
    """`claude -p` on the subscription, no tools, no settings; the cases go in on stdin (the effort trial's pattern)."""
    def judge(cases: list[dict]) -> list[dict]:
        exe = which("claude")
        if not exe:
            raise JudgeError("`claude` is not on PATH; install Claude Code, or use --judge ollama:<model>")
        # Windows looks in the current folder first, and that folder may be someone else's (hardware._find_tool).
        if os.path.isfile(exe) and os.path.realpath(os.path.dirname(os.path.abspath(exe))) == os.path.realpath(os.getcwd()):
            raise JudgeError("the `claude` found is a file in the current folder, so it was not run; start oversee from "
                             "another folder")
        argv = [exe, "-p", "--model", "sonnet", "--setting-sources", "", "--tools", "", "--output-format", "json",
                "--system-prompt", JUDGE_SYSTEM]
        try:
            with tempfile.TemporaryDirectory() as work:
                p = runner(argv, input=json.dumps({"cases": cases}), capture_output=True, text=True, cwd=work,
                           timeout=timeout, env=child_env())  # no key from .env: this is your subscription
        except subprocess.TimeoutExpired:
            raise JudgeError(f"`claude -p` did not answer in {timeout:g} s") from None
        except OSError as e:
            raise JudgeError(f"`claude -p` could not start: {e.strerror or e}") from None
        try:
            doc = json.loads(p.stdout) if p.stdout.strip() else {}
        except UNREADABLE:
            doc = {}
        if p.returncode != 0 or not isinstance(doc, dict) or doc.get("is_error"):
            raise JudgeError(f"`claude -p` failed: {(p.stderr or str(doc.get('result') or ''))[-300:].strip() or p.returncode}")
        return _array(str(doc.get("result") or ""))
    return judge


def _judge_post(c: httpx.Client, prov, model: str, body: dict, headers: dict, timeout: float) -> httpx.Response:
    """The cases hold prompt text: ask the local server where `model` runs before sending them."""
    if req := tags_request(prov):
        try:
            tags = read_tags(c.get(req[0], headers=req[1], timeout=TAGS_TIMEOUT_S))
        except (httpx.ConnectError, httpx.ConnectTimeout):
            tags = {}  # nothing is listening: the call itself fails
        except httpx.HTTPError:
            tags = None
        if why := runs_elsewhere(prov, model, tags):
            raise JudgeError(f"the local judge ({prov.name}, {model}) {why}; no case was sent")
    return c.post(f"{prov.base_url}/chat/completions", json=body, headers=headers, timeout=timeout)


def ollama_judge(cfg: Config, model: str, timeout: float, client: httpx.Client | None = None) -> Judge:
    """A local model through a `local: true` provider (the route picker's, else the first local one)."""
    name = cfg.route_picker.provider if cfg.route_picker else next((n for n, p in cfg.providers.items() if p.local), None)
    prov = cfg.providers.get(name) if name else None
    if prov is None or not prov.local:
        sys.exit("oversee: --judge ollama:<model> needs a provider with `local: true` in the config "
                 "(the cases hold prompt text, which must stay on this machine)")

    def judge(cases: list[dict]) -> list[dict]:
        headers = {"Authorization": f"Bearer {prov.api_key()}"} if prov.api_key() else {}
        body = {"model": model, "temperature": 0, "stream": False,
                "messages": [{"role": "system", "content": JUDGE_SYSTEM},
                             {"role": "user", "content": json.dumps({"cases": cases})}]}
        try:
            if client is not None:
                r = _judge_post(client, prov, model, body, headers, timeout)
            else:
                # trust_env=False: a proxy named in the environment (HTTPS_PROXY, ALL_PROXY) would otherwise get the
                # cases, and they hold prompt text. The same rule as every other local call (app.py, localcheck.py).
                with httpx.Client(trust_env=False, follow_redirects=False) as c:
                    r = _judge_post(c, prov, model, body, headers, timeout)
            r.raise_for_status()
            return _array(r.json()["choices"][0]["message"]["content"])
        except httpx.HTTPError as e:
            raise JudgeError(f"the local judge ({prov.name}, {model}) failed: {type(e).__name__}") from None
        except (KeyError, IndexError, TypeError, *UNREADABLE):
            raise JudgeError(f"the local judge ({prov.name}, {model}) answered in a shape that is not "
                             f"chat/completions") from None
    return judge


# --- the cursor --------------------------------------------------------------------------------------

def check_targets(out_path: Path, cursor_path: Path) -> None:
    """Both files sit beside the shadow log, in a folder that may be someone else's: a link there leads anywhere.
    The cursor is replaced whole (which would follow a link), the verdicts are appended to."""
    why, path = refusal(out_path), out_path
    if not why and cursor_path.is_symlink():
        why, path = f"it is a link to {cursor_path.resolve()}", cursor_path
    if why:
        sys.exit(f"oversee: nothing was judged or written, because of {path}: {why}. Move it away")


def read_cursor(path: Path) -> dict[str, float]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        done = doc.get("done") if isinstance(doc, dict) else None
        return {str(k): float(v) for k, v in done.items()} if isinstance(done, dict) else {}
    except (OSError, TypeError, *UNREADABLE):
        return {}


def write_cursor(path: Path, done: dict[str, float]) -> None:
    keep = dict(sorted(done.items(), key=lambda kv: kv[1])[-CURSOR_MAX:])
    write_private(path, json.dumps({"version": 1, "done": keep}))


def judged_keys(path: Path) -> set[str]:
    out = set()
    for q in (path.with_name(path.name + ".1"), path):
        if q.is_file():
            for line in q.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                except UNREADABLE:
                    continue
                if isinstance(rec, dict):
                    out.add(key_of(rec))
    return out


# --- the command -------------------------------------------------------------------------------------

def build_cases(pending: list[dict], sessions: dict[str, Path], now: float,
                every: list[dict] | None = None) -> tuple[list[Case], dict]:
    """The pending lines joined to transcripts. Counts: fp, time, none (no transcript, or no matching message),
    open (joined, outcome not known yet). `every`: all effort lines, reviewed ones too, whose prompt hashes the
    time join leaves alone (default: the pending ones)."""
    claimed: dict[str, set[str]] = {}
    for r in every if every is not None else pending:
        claimed.setdefault(r.get("session_fp"), set()).add(r.get("prompt_fp"))
    n = {"fp": 0, "time": 0, "none": 0, "open": 0, "no_transcript": 0}
    cache: dict[Path, list[Turn]] = {}
    cases, lost = [], []
    for rec in pending:
        path = sessions.get(rec["session_fp"])
        if path is None:
            n["none"] += 1
            n["no_transcript"] += 1
            lost.append(rec)
            continue
        if path not in cache:
            cache[path] = read_transcript(path)
        turns = cache[path]
        hit = join(rec, turns, claimed.get(rec["session_fp"], set()) - {rec.get("prompt_fp")})
        if hit is None:
            n["none"] += 1
            lost.append(rec)
            continue
        how, i = hit
        n[how] += 1
        nxt = turns[i + 1].text if i + 1 < len(turns) else None
        closed = nxt is not None or now - turns[i].last >= SETTLE_S
        if not closed:
            n["open"] += 1
            continue
        cases.append(Case(rec, how, turns[i], nxt, True))
    return cases, {**n, "lost": lost}


def run(cfg: Config, args, *, judge: Judge | None = None, now: float | None = None, runner=subprocess.run) -> int:
    now = time.time() if now is None else now
    path = args.log or cfg.logging.path
    if not path:
        sys.exit("oversee: the config sets `logging.path` to nothing, so there is no shadow log; name one with --log")
    shadow = Path(path).expanduser()
    if shadow.name != "shadow.jsonl":
        shadow = shadow.with_name("shadow.jsonl")
    if not shadow.is_file() and not shadow.with_name("shadow.jsonl.1").is_file():
        sys.exit(f"oversee: no shadow log at {shadow}; effort routing writes it (`effort: {{claude_code: shadow}}` and "
                 f"`route_picker: {{shadow_claude_code: true}}`, then restart the router)")
    out_path, cursor_path = shadow.with_name("oversight.jsonl"), shadow.with_name("oversight.cursor.json")
    if args.max_calls < 1:
        sys.exit("oversee: --max-calls must be at least 1")
    lines = read_turn_lines(shadow)
    check_targets(out_path, cursor_path)  # before a judge call is paid for
    done = read_cursor(cursor_path)
    seen = set(done) | judged_keys(out_path)
    pending = [r for r in lines if key_of(r) not in seen]
    print(f"Overseer: {len(lines):,} effort turns in {shadow.name}, {len(lines) - len(pending):,} reviewed already, "
          f"{len(pending):,} pending")
    if not pending:
        return 0
    home = Path(args.claude_home).expanduser() if getattr(args, "claude_home", None) else claude_home()
    cases, n = build_cases(pending, index_sessions(home), now, every=lines)
    print(f"  joined to Claude Code's transcripts: by prompt hash {n['fp']:,}, by time {n['time']:,}, "
          f"not at all {n['none']:,}" + (f" ({n['no_transcript']:,} with no transcript for the session)" if n["none"] else ""))
    if n["open"]:
        print(f"  {n['open']:,} turns are still open (no next message yet, session active in the last "
              f"{SETTLE_S // 60} minutes): left for a later run")
    limit = args.max_calls * CASES_PER_CALL
    chosen = cases[:limit]
    calls = -(-len(chosen) // CASES_PER_CALL)
    if args.dry_run:
        print(f"  dry run: would send {len(chosen):,} cases in {calls:,} call(s) to {args.judge} "
              f"({len(cases):,} are ready; --max-calls {args.max_calls} allows {limit:,}). Nothing was called or written.")
        if chosen:
            print("  one case, with each text replaced by its length:")
            print("  " + json.dumps(case_json(chosen[0], 1, lengths_only=True), indent=1).replace("\n", "\n  "))
        return 0
    if not chosen:
        _forget_lost(cursor_path, done, n["lost"], now)
        print("  nothing ready to judge")
        return 0
    if judge is None:
        judge = _make_judge(cfg, args, runner)
    verdicts, failures, used = 0, [], 0
    agree_pick = agree_sent = with_sent = with_pick = 0
    for start in range(0, len(chosen), CASES_PER_CALL):
        batch = chosen[start:start + CASES_PER_CALL]
        used += 1
        try:
            answers = judge([case_json(c, i + 1) for i, c in enumerate(batch)])
        except JudgeError as e:
            failures.append(str(e))
            continue
        by_id = {k: a for a in answers if (k := _case_number(a)) is not None}
        for i, c in enumerate(batch):
            a = by_id.get(i + 1)
            if not a or a.get("effort") not in EFFORTS:
                failures.append(f"no usable verdict for case {i + 1} of call {used}")
                continue
            r, pick = c.rec, c.rec["effort_pick"].get("final")
            sent = r.get("effort_sent")
            rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "session_fp": r["session_fp"],
                   "prompt_fp": r["prompt_fp"], "messages": r.get("messages"), "turn": r.get("turn"), "joined": c.how,
                   "judge": args.judge, "effort_sent": sent, "effort_pick": pick, "effort_judge": a["effort"],
                   "agree_sent": (a["effort"] == sent) if sent else None,
                   "agree_pick": (a["effort"] == pick) if pick else None,
                   "reason": clean_reason(a.get("reason"), c.turn.text, c.nxt or ""), "followed": c.turn.followed()}
            append_log(out_path, json.dumps(rec), OVERSIGHT_MAX)
            done[c.key] = now
            verdicts += 1
            with_sent += sent is not None
            with_pick += pick is not None
            agree_sent += rec["agree_sent"] is True
            agree_pick += rec["agree_pick"] is True
    _forget_lost(cursor_path, done, n["lost"], now, write=False)
    write_cursor(cursor_path, done)
    from .evalroutes import _pct
    print(f"  judged {verdicts:,} of {len(chosen):,} cases in {used:,} call(s) ({args.judge}); verdicts in {out_path}")
    if verdicts:
        if with_pick:
            print(f"  the judge's effort equals the pick: {_pct(agree_pick, with_pick)}")
        if with_sent:
            print(f"  the judge's effort equals what was sent: {_pct(agree_sent, with_sent)}")
        print("  One judge's reading of each turn is not ground truth: read these as a second opinion.")
    for f in failures[:3]:
        print(f"  failed: {f}")
    if len(failures) > 3:
        print(f"  ... and {len(failures) - 3:,} more failures; those turns stay pending")
    return 1 if failures and not verdicts else 0


def _forget_lost(cursor_path: Path, done: dict[str, float], lost: list[dict], now: float, write: bool = True) -> None:
    """Lines that joined to nothing for a week are not worth another look: mark them so they stop counting as pending."""
    changed = False
    for rec in lost:
        ts = _epoch(rec.get("ts"))
        if ts is not None and now - ts > GIVE_UP_S:
            done[key_of(rec)] = now
            changed = True
    if changed and write:
        write_cursor(cursor_path, done)


def _make_judge(cfg: Config, args, runner) -> Judge:
    if args.judge == "claude":
        return claude_judge(args.timeout, runner)
    if args.judge.startswith("ollama:") and args.judge[7:].strip():
        return ollama_judge(cfg, args.judge[7:].strip(), args.timeout)
    sys.exit(f"oversee: --judge must be claude or ollama:<model> (got {args.judge!r})")
