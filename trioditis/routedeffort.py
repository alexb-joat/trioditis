"""Effort on routed calls (OpenAI format, experimental): the route's effort in the provider's own parameter.

With `effort.routed: apply`, a request the router routes (`auto` or `route/<name>`, never a model asked for by
name) asks the model it is sent to for the route's effort (`routes.<name>.effort`, capped by `effort.ceiling`),
in that provider's own request field. It is sent only when both hold:

- the provider's parameter is checked in its own docs and listed in PARAMS below, and the configured provider
  is that provider's own API host (a model id served through another host may take other values);
- the model's entry in the facts file (`facts:`, provider-facts.v1) lists the effort levels it accepts, and
  the route's effort is one of them. A level the entry doesn't list is not sent: OpenAI answers some
  unsupported levels with HTTP 400 (reasoning guide, checked 2026-12-05).

Every candidate is decided on its own, so a fallback to another provider gets its own field or none.

Separately, on every routed call (any `effort.routed` mode): when the client sent `reasoning_effort` itself and
the model the router picked doesn't list that level, the field is removed for that model. Without this, the
first candidate's 400 for a level it rejects ends the request and no fallback is tried, though the client
never chose that model. A model asked for by name always gets the client's body as sent.

Not sent anywhere else. Anthropic's OpenAI-compatible endpoint lists `reasoning_effort` as ignored and documents
no other effort field (OpenAI SDK compatibility page, checked 2026-12-05), so Claude models routed in OpenAI
format get no effort from here. Local models (Ollama) and other providers aren't checked yet.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .effort import capped


@dataclass(frozen=True)
class Param:
    host: str     # the provider's own API host
    field: str    # the Chat Completions request field
    source: str   # where the name and values were checked


# Facts-file provider name -> its effort parameter. Add one only after reading that provider's own docs.
PARAMS = {
    "openai": Param("api.openai.com", "reasoning_effort",
                    "https://developers.openai.com/docs/guides/reasoning (checked 2026-12-05)"),
}


def levels_by_api_id(facts: dict) -> dict[str, tuple[str, tuple[str, ...]]]:
    """{api id: (facts provider name, effort levels the model accepts)} for models whose entry lists them.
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
                out[api_id] = (pname, tuple(levels))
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
    if want is not None and want in accepted:
        return {**body, param.field: want}, {"field": param.field, "set": want, "client": client}
    if client is not None and client not in accepted:
        out = {k: v for k, v in body.items() if k != param.field}
        log = {"field": param.field, "dropped": client, "why": "not listed for this model"}
        if want is not None:
            log["route"] = want
        return out, log
    if want is not None:
        return body, {"field": param.field, "route": want, "skipped": "not listed for this model", "client": client}
    return body, None
