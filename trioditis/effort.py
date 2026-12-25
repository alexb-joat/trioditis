# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Effort routing for Claude Code (experimental): which `output_config.effort` a turn would get, and the pin.

Claude Code's requests pass through the gate unrouted, and the model and the effort stay with the client.
With `effort.claude_code: shadow`, every typed turn the Claude Code shadow counts classify (trioditis/shadow.py)
also gets an effort pick, logged as numbers and names: the route each side named, the effort configured for that
route (`routes.<name>.effort`), the ceiling, and the final pick. With `apply`, the first pick a session gets is
*pinned* and the gate sets `output_config.effort` to it on the session's later main requests.

Why one pin per session: Anthropic's prompt cache covers the messages, and changing the top-level effort in the
middle of a conversation invalidates it (Anthropic's docs, via the claude-api reference of 3 Dec 2026). So the
effort is chosen once, while the context is small, and never changed again. `thinking: {type: "between_tools"}`
is rejected at xhigh and max, so a request with it is never moved above high.

What the rewrite never does: add an effort the client did not send, touch a subagent's or a side call's request
(no tools), change anything else in the body, or hold a request while the pick is made (the request that
triggers a pick goes as sent). Any error forwards the original bytes.
"""

from __future__ import annotations

import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from .config import EFFORTS, Config

PINS_MAX = 10_000   # sessions pinned at once, oldest forgotten first
_SHAPE = re.compile(r"^[a-z]{1,12}$")


def rank(effort: str | None) -> int:
    return EFFORTS.index(effort) if effort in EFFORTS else -1


def sent_effort(body: dict) -> str | None:
    """The effort the client sent (`output_config.effort`), None when it sent none (the model's default applies).
    A value outside the known names is kept if it is a short lowercase word, so a new level shows in the logs."""
    oc = body.get("output_config")
    value = oc.get("effort") if isinstance(oc, dict) else None
    return value if isinstance(value, str) and _SHAPE.match(value) else None


def thinking_type(body: dict) -> str | None:
    t = body.get("thinking")
    value = t.get("type") if isinstance(t, dict) else None
    return value if isinstance(value, str) and _SHAPE.match(value.replace("_", "")) else None


def capped(effort: str | None, ceiling: str) -> str | None:
    return effort if effort is None or rank(effort) <= rank(ceiling) else ceiling


def decide(cfg: Config, router_route: str, info: dict) -> tuple[dict, list[dict], str]:
    """(effort_pick, effort_steps, route chosen) for a classified turn. The chosen route is the one a served
    request would have had: the picker's when it answered in time and its route is served (an adoption by
    `trioditis reinforce` can have the router serve), else the router's."""
    ceiling = cfg.effort.ceiling

    def of(route) -> str | None:
        r = cfg.routes.get(route) if isinstance(route, str) else None
        return capped(r.effort, ceiling) if r else None

    picker_route = info.get("route") if info.get("outcome") == "chose" else None
    by = "picker" if picker_route and info.get("served") != "router" else "router"
    chosen = picker_route if by == "picker" else router_route
    route_effort = cfg.routes[chosen].effort if chosen in cfg.routes else None
    final = of(chosen)
    pick = {"router": of(router_route), "picker": of(picker_route), "final": final}
    steps = [{"step": "router", "route": router_route},
             {"step": "picker", "outcome": info.get("outcome"), "route": picker_route, "ms": info.get("ms")},
             {"step": "chosen", "route": chosen, "by": by},
             {"step": "route_effort", "effort": route_effort},
             {"step": "ceiling", "ceiling": ceiling, "capped": rank(route_effort) > rank(ceiling)},
             {"step": "final", "effort": final}]
    return pick, steps, chosen


@dataclass
class Pin:
    to: str
    from_: str | None   # the client's effort on the turn that triggered the pin
    route: str
    at: float           # last use, for the session TTL


class Pins:
    """Pinned sessions, bounded, each expiring `ttl` seconds after its last use. Sessions whose pin was
    released (the person changed the effort themselves) are remembered so they are not pinned again."""

    def __init__(self) -> None:
        self.pins: OrderedDict[str, Pin] = OrderedDict()
        self.released: OrderedDict[str, None] = OrderedDict()
        self.rewrites = 0
        self.pinned = 0

    def get(self, sid: str, ttl: float, now: float | None = None) -> Pin | None:
        pin = self.pins.get(sid)
        now = time.time() if now is None else now
        if pin is not None and now - pin.at > ttl:
            del self.pins[sid]
            return None
        if pin is not None:
            pin.at = now
            self.pins.move_to_end(sid)
        return pin

    def set(self, sid: str, pin: Pin) -> None:
        self.pins[sid] = pin
        self.pins.move_to_end(sid)
        self.pinned += 1
        while len(self.pins) > PINS_MAX:
            self.pins.popitem(last=False)

    def release(self, sid: str) -> None:
        self.pins.pop(sid, None)
        self.released[sid] = None
        while len(self.released) > PINS_MAX:
            self.released.popitem(last=False)


# Claude Code's own requests whose last user message is a fixed instruction, not something the person typed. They
# carry no agent header and often a lower effort than the session's. Checked against Claude Code 2.1.337 on 5 Dec:
# the prompt suggestion, sent a few seconds after each turn ("[SUGGESTION MODE: Suggest what the user might
# naturally type next ...]", 24 of 41 live lines); the recap shown after time away ("The user stepped away and is
# coming back. Recap ..."); WebSearch's own request, one message and one server tool ("Perform a web search for the
# query: ...").
_SIDE_REQUEST = re.compile(r"\s*(?:<system-reminder>(?:(?!</system-reminder>).)*</system-reminder>\s*)*"
                           r"(?:\[SUGGESTION MODE:|The user stepped away and is coming back\. Recap"
                           r"|Perform a web search for the query: )", re.S)


def is_side_request(m) -> bool:
    """True when message `m` (the last user message of a request) is one of Claude Code's side requests, which the
    person did not type: not a turn to pick an effort for, and not a request whose effort is the person's choice."""
    if not isinstance(m, dict) or m.get("role") != "user":
        return False
    content = m.get("content")
    parts = [content] if isinstance(content, str) else content if isinstance(content, list) else []
    for p in parts:
        text = p if isinstance(p, str) else p.get("text") if isinstance(p, dict) and p.get("type") == "text" else None
        if isinstance(text, str) and _SIDE_REQUEST.match(text):
            return True
    return False


# A short continuation says "go on" and nothing about the work: "go", "proceed", "yes, do it", "ок, давай". Its pick
# reads the few words, not the task (first oversight run, 5 Dec: picks of low and medium on such turns were followed
# by 26 and 36 minutes of work), and after /clear it is often a session's first typed turn. So it never sets a pin.
_CONTINUATION_WORDS = frozenset("""
    go ahead on proceed continue carry keep going resume next yes yep yeah yup y ok okay k kk sure fine do it that this
    please pls plz lgtm sounds good great right start run again then and so now just alright all
    да давай го ок окей продолжай продолжи дальше делай сделай вперед вперёд ага угу хорошо норм
    ajde može moze nastavi dalje važi vazi dobro idemo""".split())
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def is_short_continuation(text: str) -> bool:
    """True for a typed prompt of at most six words that are all continuation words ("go", "proceed", "yes, go ahead",
    "давай дальше"). Anything naming the work ("yes, build the rule") is not one."""
    words = _WORD.findall(text.lower())
    if not words or len(words) > 6 or any(c.isdigit() for c in text):
        return False
    return all(w in _CONTINUATION_WORDS for w in words)


_DATED = re.compile(r"-\d{8}$")  # a dated model id: claude-opus-4-5-20251101 is the facts entry claude-opus-4-5


def listed_levels(model: object, levels: dict | None) -> tuple[str, ...] | None:
    """The effort levels the facts file lists for a request's Claude model (routedeffort.levels_by_api_id), None
    when there is no facts file or it doesn't list this model: then nothing is known and the pin goes as it is."""
    if not levels or not isinstance(model, str):
        return None
    entry = levels.get(model) or levels.get(_DATED.sub("", model))
    return entry[1] if entry and entry[0] == "anthropic" else None


def apply_pin(raw: bytes, pin: Pin, ceiling: str, levels: dict | None = None) -> tuple[bytes | None, str]:
    """(new body bytes or None, why) for one request. Synchronous and CPU-bound: the gate runs it in a thread.
    None means "forward the original"; the reason is one of `rewritten` (not None), `same`, `no_effort`, `not_main`,
    `side_request`, `between_tools`, `not_listed`, `released` or `error`. `levels`: the facts file's table; a pin
    above what the request's model lists there is stepped down to the nearest level it lists (a pin is per session
    and outlives `/model`), and a pin that would then no longer move the effort its own way leaves the request."""
    try:
        body = json.loads(raw)
        if not isinstance(body, dict) or not body.get("tools"):
            return None, "not_main"
        messages = body.get("messages")
        if isinstance(messages, list) and messages and is_side_request(messages[-1]):
            return None, "side_request"  # its effort is Claude Code's, not the person's: as sent, and the pin stays
        oc = body.get("output_config")
        current = oc.get("effort") if isinstance(oc, dict) else None
        if not isinstance(current, str):
            return None, "no_effort"  # never add an effort the client did not send
        if pin.from_ is not None and current != pin.from_:
            return None, "released"   # the person changed it themselves since the pin: theirs wins
        target = capped(pin.to, ceiling) or pin.to
        if target == current:
            return None, "same"
        listed = listed_levels(body.get("model"), levels)
        if listed and target not in listed:
            lower = next((e for e in reversed(EFFORTS[:rank(target)]) if e in listed), None)
            if lower is None or (rank(lower) > rank(current)) != (rank(target) > rank(current)) or lower == current:
                return None, "not_listed"  # nothing listed on the pin's side of what the client sent
            target = lower
        if thinking_type(body) == "between_tools" and rank(target) > rank("high"):
            return None, "between_tools"
        oc["effort"] = target
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"), "rewritten"
    except (ValueError, TypeError, RecursionError):
        return None, "error"
