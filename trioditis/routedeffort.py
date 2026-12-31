# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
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
no Gemini model is marked so here, so a client's level goes to Gemini as sent, though Google's page says since that
`minimal` gets a 400 on the Gemini 4 models other than `gemini-helium` (read 2026-12-25). A model asked for by name always gets the client's body as sent.

Google Gemini (its OpenAI-compatible endpoint): the facts file lists a model's levels in the native upper-case
names (`LOW`, `HIGH`); the endpoint's `reasoning_effort` takes the same names in lower case, so levels are
compared in lower case. `reasoning_effort` and Gemini's own `extra_body.google.thinking_config` "can't be used
at the same time" (Google's page), so a request that carries the second gets no effort from here.

Ollama (a `local: true` provider): no facts entry. The server itself says what each model takes: `POST
/api/show` beside the `/v1` base URL (OllamaThinking below), asked only when there is something to decide (the
route has an effort and the mode is `apply`, or the client sent `reasoning_effort`), and kept for ten minutes.
A model whose `capabilities` lack `thinking` gets no effort, and a client's `reasoning_effort` is removed for
it: Ollama 0.40.0 answers that field with HTTP 400 `"<model>" does not support thinking` (tried 2026-12-07),
which would end the request before any fallback. A thinking model with named levels (`thinking.values`) gets
the nearest one at or below the route's; one that is on/off only, or has no such list, gets the route's level
as it is (Ollama reads every route level as "think"). A request that carries the nested `reasoning` object
gets nothing from here.

OpenRouter, only with `effort.openrouter_levels: true`: each model's levels come from OpenRouter's own public
model list (`GET /models` on the provider's base URL, no key sent; OpenRouterLevels below), read when the first
routed OpenRouter call has a route effort to send and kept for six hours. A model's `reasoning.supported_efforts`
there is its list; a model without one gets nothing. The effort goes in the top-level `reasoning_effort`, whose
values stop at `xhigh` (parameters reference), so a route's `max` is sent as the nearest listed level below it.
A request that carries OpenRouter's nested `reasoning` object gets nothing from here, and a client's own level
is never removed: OpenRouter says it translates it to one the model supports.

Any other provider: `models.<name>.efforts` in config.yaml, the person's own list of the levels that model
accepts where they run it. With it, the route's effort (the nearest listed level at or below it) goes in
`reasoning_effort`, the Chat Completions name most providers use, to whatever host the model is on. It comes
before the facts entry and before asking Ollama or OpenRouter, and it never removes a client's own level: whether that
provider rejects an unlisted one isn't known here.

Never sent to Anthropic's OpenAI-compatible endpoint, which lists `reasoning_effort` as ignored and documents no
other effort field (OpenAI SDK compatibility page, checked 2026-12-05): Claude models routed in OpenAI format
get no effort from here, with or without a list. Other local servers get one only through such a list.
"""

from __future__ import annotations

import asyncio
import json
import time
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


# Ollama has no facts entry and no fixed host: a `local: true` provider that answers /api/show like Ollama.
OLLAMA = Param("", "reasoning_effort",
               "https://docs.ollama.com/api/openai-compatibility (checked 2026-12-07, tried on Ollama 0.40.0)",
               own_setting=("reasoning",))
# models.<name>.efforts: the person's own statement, on any host but the one known to ignore the field.
STATED = Param("", "reasoning_effort", "models.<name>.efforts in config.yaml")
IGNORED_BY = frozenset({"api.anthropic.com"})  # platform.claude.com OpenAI SDK compatibility (checked 2026-12-05)
NO_THINKING = "this model does not support thinking"  # Ollama's own words in its 400

SHOW_TTL_S = 600.0     # an answer is kept this long: what a model takes changes only when it is pulled again
SHOW_RETRY_S = 30.0    # no answer at all (server down or slow): asked again after this
SHOW_TIMEOUT_S = 2.0


def thinking_levels(show: object) -> tuple[str, ...] | None:
    """What an `/api/show` answer says the model's `reasoning_effort` takes: () when the model doesn't think,
    its named levels when it lists some, every route level when it is on/off only or lists nothing (Ollama maps
    each of those names to "think"). None when the answer isn't Ollama's (no `capabilities` list)."""
    caps = show.get("capabilities") if isinstance(show, dict) else None
    if not isinstance(caps, list):
        return None
    if "thinking" not in caps:
        return ()
    thinking = show.get("thinking")
    values = thinking.get("values") if isinstance(thinking, dict) else None
    if isinstance(values, list):
        named = tuple(v for v in values if isinstance(v, str))
        if named:
            return named
        if values and not any(v is True for v in values):  # `[false]`: "identifies a model without thinking support"
            return ()
    return EFFORTS


# OpenRouter: levels per model from its Models API, only when the person turned that call on.
OPENROUTER = Param("openrouter.ai", "reasoning_effort",
                   "https://openrouter.ai/docs/guides/best-practices/reasoning-tokens.md and "
                   "https://openrouter.ai/docs/api_reference/parameters.md (checked 2026-12-07)",
                   own_setting=("reasoning",))
OPENROUTER_FIELD_VALUES = ("low", "medium", "high", "xhigh")  # the route levels the top-level field's enum has

LIST_TTL_S = 6 * 3600.0  # the model list is kept this long
LIST_RETRY_S = 300.0     # no usable answer: asked again after this
LIST_TIMEOUT_S = 5.0


def openrouter_levels(listing: object) -> dict[str, tuple[str, ...]]:
    """{model id: the levels `reasoning_effort` can carry for it} from OpenRouter's Models API answer. Per its
    docs: `supported_efforts` null means every gateway value, a missing one means the model has no effort
    setting (left out here, like a model with no `reasoning` object)."""
    out: dict[str, tuple[str, ...]] = {}
    data = listing.get("data") if isinstance(listing, dict) else None
    for m in (data if isinstance(data, list) else ()):
        reasoning = m.get("reasoning") if isinstance(m, dict) else None
        if not isinstance(reasoning, dict) or "supported_efforts" not in reasoning or not isinstance(m.get("id"), str):
            continue
        listed = reasoning["supported_efforts"]
        if listed is None:
            out[m["id"]] = OPENROUTER_FIELD_VALUES
        elif isinstance(listed, list):
            out[m["id"]] = tuple(v for v in listed if v in OPENROUTER_FIELD_VALUES)
    return out


class OpenRouterLevels:
    """OpenRouter's model list, fetched when first needed and kept (see the module text). No key is sent: the
    list is public. Never raises and never fails a request: no list means nothing is decided for that call."""

    def __init__(self, client, clock=time.monotonic):
        self.client, self.clock = client, clock
        self._until, self._levels = 0.0, {}

    async def levels(self, base_url: str, model_id: str) -> tuple[str, ...] | None:
        if self._until <= self.clock():
            found, keep = None, LIST_RETRY_S
            # Set before the wait: calls that arrive while the list is fetched use what there is (nothing, the
            # first time) and don't fetch it again. Twenty first calls at once were twenty fetches.
            self._until = self.clock() + keep
            try:
                r = await self.client.get(f"{base_url.rstrip('/')}/models", timeout=LIST_TIMEOUT_S)
                found = openrouter_levels(r.json()) if r.status_code == 200 else None
            except Exception:  # no connection, too slow, not JSON
                found = None
            if found:
                self._levels, keep = found, LIST_TTL_S  # a failed refresh keeps the last list it had
            self._until = self.clock() + keep
        return self._levels.get(model_id)


class Lookups:
    """The levels that are asked for while a request is served: a local Ollama's own answer, OpenRouter's list."""

    def __init__(self, local_client, cloud_client, *, openrouter: bool):
        self.ollama = OllamaThinking(local_client)
        self.openrouter = OpenRouterLevels(cloud_client) if openrouter else None

    async def ask(self, body: dict, *, explicit: bool, route_effort: str | None, mode: str, local: bool,
                  base_url: str, api_key: str | None, model_id: str) -> tuple[Param, tuple[str, ...]] | None:
        """(the parameter, the model's levels) for this candidate, None when there is nothing to ask or no answer."""
        found, param = None, OLLAMA
        if local:
            if asks_local(body, explicit=explicit, route_effort=route_effort, mode=mode):
                found = await self.ollama.levels(base_url, api_key, model_id)
        elif self.openrouter and not explicit and mode == "apply" and route_effort is not None \
                and (urlsplit(base_url).hostname or "").lower() == OPENROUTER.host:
            found, param = await self.openrouter.levels(base_url, model_id), OPENROUTER
        return None if found is None else (param, found)


def asks_local(body: dict, *, explicit: bool, route_effort: str | None, mode: str) -> bool:
    """Whether a routed call to a local provider has an effort to decide, so /api/show is worth asking."""
    return not explicit and ((mode == "apply" and route_effort is not None) or OLLAMA.field in body)


class OllamaThinking:
    """What each local Ollama server says its models' thinking takes, asked once per model and kept (see the
    module text). Never raises and never fails a request: no answer means nothing is decided for that call."""

    def __init__(self, client, clock=time.monotonic):
        self.client, self.clock = client, clock
        self._known: dict[tuple[str, str], tuple[float, tuple[str, ...] | None]] = {}  # one per configured model
        self._asking: dict[tuple[str, str], asyncio.Future] = {}  # questions on their way: one per model at a time

    async def _ask(self, url: str, api_key: str | None, model_id: str) -> tuple[tuple[str, ...] | None, float]:
        """(the model's levels or None, how long to keep that)."""
        try:
            r = await self.client.post(url, json={"model": model_id}, timeout=SHOW_TIMEOUT_S,
                                       headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
        except Exception:  # no connection, or too slow: nothing learned, ask again soon
            return None, SHOW_RETRY_S
        try:
            show = r.json() if r.status_code == 200 else None
        except (ValueError, RecursionError):  # not JSON (or nested too deep to read): not Ollama
            show = None
        return thinking_levels(show), SHOW_TTL_S  # it answered: Ollama's facts, or a server that isn't Ollama

    async def levels(self, base_url: str, api_key: str | None, model_id: str) -> tuple[str, ...] | None:
        base = base_url.rstrip("/")
        if not base.endswith("/v1"):
            return None
        key = (base, model_id)
        hit = self._known.get(key)
        if hit and hit[0] > self.clock():
            return hit[1]
        # Calls that arrive together share one question and all get its answer. Shielded: a caller that gives up
        # (its request ran out of time) doesn't take the answer away from the others.
        asking = self._asking.get(key)
        if asking is None:
            asking = self._asking[key] = asyncio.ensure_future(self._ask(f"{base[:-3]}/api/show", api_key, model_id))
            asking.add_done_callback(lambda _: self._asking.pop(key, None))
        found, keep = await asyncio.shield(asking)
        self._known[key] = (self.clock() + keep, found)
        return found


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
    except (OSError, ValueError, RecursionError):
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


def _shown(value: object) -> object:
    """A client's own effort value as the decision log may hold it: a short word as it is, anything else by its
    kind and size only. The field is the client's and can hold anything, and the log holds no request text."""
    if value is None or (isinstance(value, str) and len(value) <= 20 and value.isprintable()):
        return value
    return f"(text, {len(value)} characters)" if isinstance(value, str) else f"({type(value).__name__})"


def for_candidate(body: dict, *, explicit: bool, route_effort: str | None, mode: str, ceiling: str,
                  upstream_id: str, base_url: str, levels: dict,
                  asked: tuple[Param, tuple[str, ...]] | None = None,
                  stated: tuple[str, ...] = ()) -> tuple[dict, dict | None]:
    """(the body to send this candidate, a log entry or None when nothing was decided). Never changes `body`.
    `asked`: what a local Ollama or OpenRouter's list said this model takes (Lookups.ask), None for other calls.
    `stated`: the model's own list in config.yaml (`models.<name>.efforts`), which comes first."""
    host = (urlsplit(base_url).hostname or "").lower()
    if explicit or host in IGNORED_BY:
        return body, None
    if stated:
        param, accepted = STATED, stated
    elif asked is not None:
        param, accepted = asked
    else:
        entry = levels.get(upstream_id)
        param = PARAMS.get(entry[0]) if entry else None
        if param is None or host != param.host:
            return body, None
        accepted = entry[1]
    no_thinking = param is OLLAMA and not accepted  # a thinking model reads a name it doesn't list as its default
    rejects = param.rejects_unlisted or no_thinking
    unlisted = NO_THINKING if no_thinking else "not listed for this model"
    client = body.get(param.field)
    shown = _shown(client)
    want = capped(route_effort, ceiling) if mode == "apply" else None
    if want is not None and accepted and _has(body, param.own_setting):
        return body, {"field": param.field, "route": want, "client": shown,
                      "skipped": f"the client set {'.'.join(param.own_setting)}"}
    send = at_or_below(want, accepted)
    if send is not None:
        log = {"field": param.field, "set": send, "client": shown}
        if send != want:
            log["route"] = want  # stepped down: the route asked for more than this model lists
        return {**body, param.field: send}, log
    if rejects and client is not None and client not in accepted:
        out = {k: v for k, v in body.items() if k != param.field}
        log = {"field": param.field, "dropped": shown, "why": unlisted}
        if want is not None:
            log["route"] = want
        return out, log
    if want is not None:
        why = "no level at or below it is listed for this model" if accepted else unlisted
        return body, {"field": param.field, "route": want, "skipped": why, "client": shown}
    return body, None
