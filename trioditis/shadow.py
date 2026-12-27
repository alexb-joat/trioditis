# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Shadow counts: which route the router and the route picker would name for Claude Code's prompts.

Claude Code's requests pass through the gate (trioditis/gate.py) to Anthropic as sent; nothing routes
them. With `route_picker: {shadow_claude_code: true}`, the first main request of each Claude Code
session is also classified in the background, the same way a routed `auto` request is (router and
picker side by side, the picker's limits and timeout included), and one line of numbers is written to
`shadow.jsonl` beside the decision log. `trioditis eval-routes --log` counts those lines with the rest.

With `effort: {claude_code: shadow}` (or `apply`), every *typed* turn is counted, not only the first, and each
line adds the effort the client sent, the effort the picks map to and the steps between (trioditis/effort.py).
With `apply`, the gate also pins one effort per session (Shadow.rewrite). Lines of later turns say
`turn: "later"`; `eval-routes --log` keeps its route counts on first turns only, so those figures don't move.

When the picker misses its timeout (`cold` or `timeout`, usually a model still loading), the line also
waits for the call to end and records its late answer under `route_picker.late` ({outcome, route, ms}).
The outcome stays what a served request would have had; `late` adds which route the picker would have
named, so its choices can be judged before anyone pays (memory, a smaller model) to make it faster.

What it never does: change, hold or delay the request (the body is parsed in a thread after the
upstream call has started; apply mode edits only requests after the one that triggered the pick); send
anything off this machine (the picker and the embeddings provider must be local, config.py checks both);
write prompt text. The line holds counts, routes, the picker's limits in force (route_picker.limits), a
session fingerprint and `prompt_fp`, a 16-hex-character hash of the whole prompt as classified, before any
long_prompts cut (security.fingerprint, the decision log's salted formula). The hash cannot be read back
into text, and without the install's salt it can't confirm a guess either; a local script that holds the
prompt and reads the salt gets the same value, which is how it can join a shadow line to a prompt it
already holds (`trioditis oversee` does).

Which request counts as the first turn: the first one in a session that carries `x-claude-code-session-id`,
no `x-claude-code-agent-id` (a subagent), a non-empty `tools` list (Claude Code's side calls, such
as titles, send none) and no assistant message yet (so after a restart, a chat that is mid-task is
not counted again; its session is remembered without a line). With the effort setting on, a later *typed*
turn (the last message is the person's and holds text; a tool-result continuation holds none) also counts,
once per (session, prompt, message count), so Claude Code's retries are one turn. Text blocks that are a whole
`<system-reminder>` are left out of the prompt, and so are Claude Code's own wrappers wherever they
sit (the notice and command lines after /clear or another local command, IDE selections, task
notifications): they are Claude Code's context, not what the person typed. Both are this module's
reading of what Claude Code sends, to be checked against real sessions (docs/claude-code.md,
"Shadow counts").
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .effort import Pin, Pins, apply_pin, decide, is_short_continuation, is_side_request, sent_effort, thinking_type
from .privatefile import beside
from .router import Embedder, RoutePickerClient, _classify_with_picker, _parts, _text_of
from .security import fingerprint

SHADOW_LOG_MAX = 10 * 1024 * 1024   # one line per typed turn: years of use before the first rotation
SEEN_MAX = 10_000                    # sessions and turns remembered, oldest forgotten first
# A block of whole reminders, one or several. Each stops at its own closing tag: a greedy `.*` let
# reminder + typed text + reminder count as one reminder, and the typed text was dropped with it.
_REMINDER = re.compile(r"\s*(?:<system-reminder>(?:(?!</system-reminder>).)*</system-reminder>\s*)+", re.S)
# Claude Code's wrappers: what a local command (/clear, /model, ...) printed, the IDE's selection and
# open file, a background task's notice, a background subagent's report (seen 4 Dec as 'Another Claude session
# sent a message: <agent-message from="...">...</agent-message>', a user message of its own). Removed by tag, as
# separate blocks or inside typed text.
_OPENER = re.compile(r"(?:Another Claude session sent a message:\s*)?"
                     r"<(local-command-caveat|local-command-stdout|local-command-stderr|command-name|"
                     r"command-message|command-args|ide_selection|ide_opened_file|task-notification|agent-message)"
                     r"(?=[\s>])")


def _unwrapped(text: str) -> str:
    """The text without Claude Code's wrappers; typed text without any stays exactly as sent.
    One pass, not one `<tag>.*?</tag>` regex: that searched to the end of the text again for every opening tag
    left unclosed, seconds of the event loop for a long paste of them."""
    kept: list[str] = []
    done = at = 0          # text before `done` is dealt with; the next opener is looked for from `at`
    gt = -1                # the last ">" found: openers before it share it
    unclosed: set[str] = set()  # no closing tag further on, so none for a later opener either
    while m := _OPENER.search(text, at):
        at, tag = m.end(), m[1]
        if tag in unclosed:
            continue
        if gt < at:
            gt = text.find(">", at)
            if gt < 0:
                break
        closing = f"</{tag}>"
        end = text.find(closing, gt + 1)
        if end < 0:
            unclosed.add(tag)
            continue
        kept.append(text[done:m.start()])
        done = at = end + len(closing)
    if not done:
        return text
    kept.append(text[done:])
    return "".join(kept).strip()


def prompt_of(body: dict) -> tuple[str, int, int]:
    """(the prompt to classify, characters of the whole last user message, reminder blocks left out).
    The prompt is the last user message's text blocks, minus blocks that are one whole system reminder
    and minus Claude Code's wrappers (_unwrapped)."""
    for m in reversed(body.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "user":
            texts = [_text_of(p) for p in _parts(m.get("content"))
                     if isinstance(p, dict) and p.get("type") in ("text", "input_text")]
            kept = [t for t in texts if not _REMINDER.fullmatch(t)]
            reminders = len(texts) - len(kept)
            kept = [t for t in (_unwrapped(t) for t in kept) if t]
            return "\n".join(kept), len("\n".join(texts)), reminders
    return "", 0, 0


def is_typed(m) -> bool:
    """A message the person typed: the user's, holding text once reminders and wrappers are removed, and no tool
    result. Claude Code puts its own notes beside a tool result as text blocks ("Tool loaded." after ToolSearch,
    seen 4 Dec), so a message with a tool result is a continuation whatever text it carries. Claude Code's own
    side requests (is_side_request) are not typed either."""
    if not isinstance(m, dict) or m.get("role") != "user" or is_side_request(m):
        return False
    if any(isinstance(p, dict) and p.get("type") == "tool_result" for p in _parts(m.get("content"))):
        return False
    return bool(prompt_of({"messages": [m]})[0].strip())


def _last_turn(messages: list):
    """The last message that is not a `system` one. A session's first request ends with a message of role system
    (the "# Environment" block; seen 5 Dec with `claude -p`, Claude Code 2.1.337), so `messages[-1]` was never the
    typed turn there and no session's first turn was logged."""
    for m in reversed(messages):
        if not (isinstance(m, dict) and m.get("role") == "system"):
            return m
    return None


def _since_last_typed(messages: list) -> dict:
    """Counts from the history since the previous typed message: tool calls the assistant made and tool results
    that were errors. Numbers only."""
    calls = errors = 0
    last = _last_turn(messages)
    for m in reversed([x for x in messages if x is not last]):
        if not isinstance(m, dict):
            continue
        parts = [p for p in _parts(m.get("content")) if isinstance(p, dict)]
        if m.get("role") == "user":
            if is_typed(m):
                break
            errors += sum(1 for p in parts if p.get("type") == "tool_result" and p.get("is_error") is True)
        elif m.get("role") == "assistant":
            calls += sum(1 for p in parts if p.get("type") == "tool_use")
    return {"tool_calls": calls, "tool_errors": errors}


class Shadow:
    """Owns the shadow log, the sessions already counted and the effort pins. `offer` is called by the gate for
    every Messages request; it returns at once and never raises. `rewrite` (apply mode) is called after it."""

    def __init__(self, decisions_path: str | None, current: Callable[[], Config], embedder: Embedder | None,
                 picker: RoutePickerClient | None, append: Callable[[Path, str, int], None],
                 levels: dict | None = None):
        self.levels = levels or {}  # the facts file's effort levels per model: a pin never goes above them
        self.path = beside(decisions_path, "shadow.jsonl") if decisions_path else None
        self.current, self.embedder, self.picker, self.append = current, embedder, picker, append
        self.seen: OrderedDict[str, None] = OrderedDict()     # sessions whose first turn was counted or passed
        self.turns: OrderedDict[tuple, None] = OrderedDict()  # (session, prompt_fp, messages): a retry is one turn
        self.tasks: set[asyncio.Task] = set()
        self.pins = Pins()

    def on(self, cfg: Config) -> bool:
        p = cfg.route_picker
        return bool(self.path and self.picker and p is not None and p.shadow_claude_code)

    def offer(self, headers, raw: bytes) -> None:
        try:
            cfg = self.current()
            sid = (headers.get("x-claude-code-session-id") or "")[:200]
            if not sid or headers.get("x-claude-code-agent-id") or not self.on(cfg):
                return
            if cfg.effort.claude_code == "off" and sid in self.seen:
                return  # effort off: first turns only, as before
            task = asyncio.get_running_loop().create_task(self._run(cfg, sid, raw))
            self.tasks.add(task)  # held, so the task is not collected half-way
            task.add_done_callback(self.tasks.discard)
        except Exception:  # noqa: S110 -- a shadow count is optional; it must never touch the request
            pass

    async def rewrite(self, headers, raw: bytes) -> bytes:
        """Apply mode: the request body with the session's pinned effort, or `raw` itself. Nothing is parsed
        unless the session has a pin and the body names an effort; any error returns the original bytes."""
        try:
            cfg = self.current()
            sid = (headers.get("x-claude-code-session-id") or "")[:200]
            if cfg.effort.claude_code != "apply" or not sid or headers.get("x-claude-code-agent-id") \
                    or not self.pins.pins or b'"effort"' not in raw:
                return raw
            pin = self.pins.get(sid, cfg.limits.session_ttl_s)
            if pin is None:
                return raw
            out, why = await asyncio.to_thread(apply_pin, raw, pin, cfg.effort.ceiling, self.levels)
            if why == "released":
                self.pins.release(sid)
            if out is None:
                return raw
            self.pins.rewrites += 1
            return out
        except Exception:
            return raw

    async def _run(self, cfg: Config, sid: str, raw: bytes) -> None:
        try:
            body = await asyncio.to_thread(json.loads, raw)
            if not isinstance(body, dict) or not body.get("tools"):
                return  # a side call (no tools): the session's first turn is still to come
            messages = body.get("messages") if isinstance(body.get("messages"), list) else []
            midtask = any(isinstance(m, dict) and m.get("role") == "assistant" for m in messages)
            effort_on = cfg.effort.claude_code != "off"
            text, message_chars, reminders = prompt_of(body)
            prompt_fp = fingerprint(text, kind="prompt")
            first = True
            if effort_on:
                # A typed turn: the last message is the person's and holds text once reminders and Claude Code's
                # wrappers are removed. A tool-result continuation has none, and is skipped.
                if not text.strip() or not is_typed(_last_turn(messages)):
                    return
                key = (sid, prompt_fp, len(messages))
                if key in self.turns:
                    return  # Claude Code retried the same request
                self.turns[key] = None
                self._trim(self.turns)
                first = sid not in self.seen and not midtask
                self.seen[sid] = None
                self._trim(self.seen)
            else:
                if sid in self.seen:
                    return
                self.seen[sid] = None  # no await since the check above: two requests can't both count
                self._trim(self.seen)
                if midtask:
                    return  # the router restarted since this session began: not a first turn
            # Tools are left out on purpose: Claude Code always sends its own (Bash, Edit, ...), which
            # would match route code's tool keywords on every turn and skip the picker.
            _, router_route, info = await _classify_with_picker(cfg, text, self.embedder, self.picker, [], tools=None,
                                                                late=True)
            model = body.get("model")
            p = cfg.route_picker
            info["limits"] = {"timeout_ms": p.timeout_ms, "max_chars": p.max_chars,  # so counts can be split by setting
                              "keep_alive_minutes": p.keep_alive_minutes, "long_prompts": p.long_prompts}
            rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "shadow": True, "source": "claude-code",
                   "router_route": router_route, "route_picker": info, "prompt_fp": prompt_fp,
                   "prompt_chars": len(text), "message_chars": message_chars, "reminder_blocks": reminders,
                   "messages": len(messages),
                   "tools": len(body["tools"]) if isinstance(body["tools"], list) else None,
                   "model": model[:100] if isinstance(model, str) else None, "session_fp": fingerprint(sid, kind="session")}
            if effort_on:
                pick, steps, chosen = decide(cfg, router_route, info)
                sent = sent_effort(body)
                rec.update({"turn": "first" if first else "later", "effort_sent": sent,
                            "thinking_type": thinking_type(body), "body_bytes": len(raw),
                            **_since_last_typed(messages), "effort_pick": pick, "effort_steps": steps,
                            "short_continuation": is_short_continuation(text)})
                if cfg.effort.claude_code == "apply" and pick["final"] and sid not in self.pins.released \
                        and self.pins.get(sid, cfg.limits.session_ttl_s) is None:
                    if rec["short_continuation"]:
                        # "go", "proceed": the pick reads the words, not the task. The session keeps the effort Claude
                        # Code sends until a typed turn that says what the work is.
                        rec["effort_pin_skipped"] = "short_continuation"
                    else:
                        # One pin per session, from the first typed turn that has an effort to give. The request
                        # that triggered it is already on its way as sent; the next ones carry the pin.
                        self.pins.set(sid, Pin(pick["final"], sent, chosen, time.time()))
                        rec["effort_pin"] = {"from": sent, "to": pick["final"], "route": chosen}
            self.append(self.path, json.dumps(rec), SHADOW_LOG_MAX)
        except Exception:  # noqa: S110 -- best-effort, like the gate's metering
            pass

    @staticmethod
    def _trim(d: OrderedDict) -> None:
        while len(d) > SEEN_MAX:
            d.popitem(last=False)
