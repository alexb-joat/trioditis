"""Effort routing for Claude Code (experimental): which `output_config.effort` a turn would get, and the pin.

Claude Code's requests pass through the gate unrouted, and the model and the effort stay with the client.
With `effort.claude_code: shadow`, every typed turn the Claude Code shadow counts classify (trioditis/shadow.py)
also gets an effort pick, logged as numbers and names: the route each side named, the effort configured for that
route (`routes.<name>.effort`), the ceiling, and the final pick. Nothing is changed in any request.
"""

from __future__ import annotations

import re

from .config import EFFORTS, Config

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
    request would have had: the picker's when it answered in time, else the router's."""
    ceiling = cfg.effort.ceiling

    def of(route) -> str | None:
        r = cfg.routes.get(route) if isinstance(route, str) else None
        return capped(r.effort, ceiling) if r else None

    picker_route = info.get("route") if info.get("outcome") == "chose" else None
    chosen = picker_route or router_route
    by = "picker" if picker_route else "router"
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
