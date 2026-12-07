"""Effort on routed calls (OpenAI format, experimental): the route's effort in the provider's own parameter.

With `effort.routed: apply`, a request the router routes (`auto` or `route/<name>`, never a model asked for by
name) asks the model it is sent to for the route's effort (`routes.<name>.effort`, capped by `effort.ceiling`),
in that provider's own request field. It is sent only when both hold:

- the provider's parameter is checked in its own docs and listed in PARAMS below, and the configured provider
  is that provider's own API host (a model id served through another host may take other values);
- the model's entry in the facts file (`facts:`, provider-facts.v1) lists the effort levels it accepts. A level
  the entry doesn't list is never sent: OpenAI answers some unsupported levels with HTTP 400 (reasoning guide,
  checked 2026-12-05). When the route's effort isn't listed, the nearest listed level below it is sent
  (route `max`, model takes up to `high`: `high`), never one above it, and the log line names both. When no
  listed level is at or below the route's, nothing is sent.

Every candidate is decided on its own, so a fallback to another provider gets its own field or none.

Separately, on every routed call (any `effort.routed` mode): when the client sent `reasoning_effort` itself and
the OpenAI model the router picked doesn't list that level, the field is removed for that model. Without this,
the first candidate's 400 for a level it rejects ends the request and no fallback is tried, though the client
never chose that model. Only where the provider's docs say an unlisted level is rejected (`rejects_unlisted`):
Google's page doesn't say what its endpoint does, and it takes `minimal` on every model, so a client's level
goes to Gemini as sent. A model asked for by name always gets the client's body as sent.

Google Gemini (its OpenAI-compatible endpoint): the facts file lists a model's levels in the native upper-case
names (`LOW`, `HIGH`); the endpoint's `reasoning_effort` takes the same names in lower case, so levels are
compared in lower case. `reasoning_effort` and Gemini's own `extra_body.google.thinking_config` "can't be used
at the same time" (Google's page), so a request that carries the second gets no effort from here.

Not sent anywhere else. Anthropic's OpenAI-compatible endpoint lists `reasoning_effort` as ignored and documents
no other effort field (OpenAI SDK compatibility page, checked 2026-12-05), so Claude models routed in OpenAI
format get no effort from here. Local models (Ollama) and other providers aren't checked yet.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import EFFORTS
from .effort import capped, rank


@dataclass(frozen=True)
class Param:
    host: str     # the provider's own API host
    field: str    # the Chat Completions request field
    source: str   # where the name and values were checked
    rejects_unlisted: bool = False     # its docs say a level the model doesn't take is an error (HTTP 400)
    own_setting: tuple[str, ...] = ()  # path in the body of the provider's own setting that can't go with `field`


# Facts-file provider name -> its effort parameter. Add one only after reading that provider's own docs.
PARAMS = {
    "openai": Param("api.openai.com", "reasoning_effort",
                    "https://developers.openai.com/docs/guides/reasoning (checked 2026-12-05)",
                    rejects_unlisted=True),
    "google": Param("generativelanguage.googleapis.com", "reasoning_effort",
                    "https://aistudio.google.com/docs/openai (checked 2026-12-07)",
                    own_setting=("extra_body", "google", "thinking_config")),
}


def levels_by_api_id(facts: dict) -> dict[str, tuple[str, tuple[str, ...]]]:
    """{api id: (facts provider name, effort levels the model accepts, lower case)} for models whose entry
    lists them.
    Odd entries are skipped; a file of the wrong shape gives an empty table."""
    out: dict[str, tuple[str, tuple[str, ...]]] = {}
    providers = facts.get("providers") if isinstance(facts, dict) else None
    if not isinstance(providers, dict):
        return out
    for pname, prov in providers.items():
        models = prov.get("models") if isinstance(prov, dict) else None
        for m in (models.values() if isinstance(models, dict) else ()):
            if not isinstance(m, dict):
                continue
            api_id, levels = m.get("apiId"), m.get("efforts")
            if isinstance(api_id, str) and isinstance(levels, list) and levels \
                    and all(isinstance(v, str) for v in levels):
                out[api_id] = (pname, tuple(v.lower() for v in levels))  # Google's are written upper-case
    return out


def load_levels(path: str | None) -> dict:
    """The table from the facts file at `path`; empty when there is none or it can't be read (startup already
    warns about an unreadable facts file: `model facts: cannot use ...`), so no effort is sent then."""
    if not path:
        return {}
    try:
        return levels_by_api_id(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def at_or_below(want: str | None, accepted: tuple[str, ...]) -> str | None:
    """The level to send for a route that asks for `want`: `want` itself when the model lists it, else the
    highest listed level below it. Only the route levels (EFFORTS) count, so a route never turns reasoning off
    by falling to a model's `none` or `minimal`. None when nothing fits."""
    if want is None:
        return None
    for level in reversed(EFFORTS[:rank(want) + 1]):
        if level in accepted:
            return level
    return None


def _has(body: dict, path: tuple[str, ...]) -> bool:
    """Whether the body carries a value at this path of keys (an empty path is never there)."""
    at = body
    for key in path:
        if not isinstance(at, dict) or key not in at:
            return False
        at = at[key]
    return bool(path)


def for_candidate(body: dict, *, explicit: bool, route_effort: str | None, mode: str, ceiling: str,
                  upstream_id: str, base_url: str, levels: dict) -> tuple[dict, dict | None]:
    """(the body to send this candidate, a log entry or None when nothing was decided). Never changes `body`."""
    if explicit:
        return body, None
    entry = levels.get(upstream_id)
    param = PARAMS.get(entry[0]) if entry else None
    if param is None or (urlsplit(base_url).hostname or "").lower() != param.host:
        return body, None
    accepted = entry[1]
    client = body.get(param.field)
    want = capped(route_effort, ceiling) if mode == "apply" else None
    if want is not None and _has(body, param.own_setting):
        return body, {"field": param.field, "route": want, "client": client,
                      "skipped": f"the client set {'.'.join(param.own_setting)}"}
    send = at_or_below(want, accepted)
    if send is not None:
        log = {"field": param.field, "set": send, "client": client}
        if send != want:
            log["route"] = want  # stepped down: the route asked for more than this model lists
        return {**body, param.field: send}, log
    if param.rejects_unlisted and client is not None and client not in accepted:
        out = {k: v for k, v in body.items() if k != param.field}
        log = {"field": param.field, "dropped": client, "why": "not listed for this model"}
        if want is not None:
            log["route"] = want
        return out, log
    if want is not None:
        return body, {"field": param.field, "route": want, "skipped": "no level at or below it is listed for this model",
                      "client": client}
    return body, None
