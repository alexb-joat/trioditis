# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Routing decisions: which model should answer this request, and why."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import httpx

from . import billedfields, envvars
from .config import PICKER_TEXT_CHARS, Config, Privacy, Provider, Route, privacy_note
from .httpcycle import drop_cycle
from .scanapart import detect_apart
from .security import detect_sensitive, split_key
from .showwork import FIRST_MATCH

ROLES = {"system", "developer", "user", "assistant", "tool", "function"}  # any other text a client sends isn't repeated


class RoutingError(Exception):
    """The router's own refusal. route, reasons and sensitive are what was decided before it, for the log."""

    def __init__(self, status: int, message: str, *, route: str | None = None, reasons: list[str] | None = None,
                 sensitive: list[str] | None = None):
        for r in reasons or []:  # a private prompt no model may answer: where to look for what was found
            if r.startswith(FIRST_MATCH):
                message = f"{message.rstrip('.')}. {r[0].upper()}{r[1:]}."
        super().__init__(message)
        self.status = status
        self.message = message
        self.route = route
        self.reasons = list(reasons or [])
        self.sensitive = list(sensitive or [])


@dataclass
class Decision:
    route: str
    candidates: list[str]  # first = primary, rest = fallbacks
    reasons: list[str] = field(default_factory=list)
    sensitive: list[str] = field(default_factory=list)  # detector names only
    local_only: bool = False
    estimates: dict[str, dict] = field(default_factory=dict)  # model -> {"usd": ..., "p50_ms": ...} when ordered by them
    # Set only when `route_picker:` is configured and this request was classified: what the router
    # alone chose, and what the picker did ({model, instruction, outcome, route, ms}).
    router_route: str | None = None
    picker: dict | None = None
    efforts: dict[str, dict] = field(default_factory=dict)  # model -> its effort field, set by the chat handler
    where: Where | None = None  # what the local servers said while deciding, so the chat handler asks no second time
    spare: list[str] = field(default_factory=list)  # local models outside the route that could take this request

    def as_dict(self) -> dict:
        out = {
            "route": self.route,
            "model": self.candidates[0] if self.candidates else None,
            "fallbacks": self.candidates[1:],
            "reasons": self.reasons,
            "sensitive": self.sensitive,
            "local_only": self.local_only,
        }
        if self.estimates:
            out["estimates"] = self.estimates
        if self.router_route is not None:
            out["router_route"] = self.router_route
            out["route_picker"] = self.picker
        return out


# ---------------------------------------------------------------- request facts

def _parts(content) -> list:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [p for p in content if isinstance(p, dict)]
    return []


def _text_of(part: dict) -> str:
    """A text part's text; a part whose text is null has none, it is not the word "None"."""
    text = part.get("text")
    return "" if text is None else str(text)


def all_text(messages: list) -> str:
    out = []
    for m in messages:
        for p in _parts(m.get("content")):
            if p.get("type") in ("text", "input_text"):
                out.append(_text_of(p))
    return "\n".join(out)


def conversation(messages: list) -> str:
    """What tells one request from another, for its fingerprint: the text, then the pictures and files. A conversation
    of text only is its text, so its fingerprint equals the one in older records."""
    text = all_text(messages)
    other = [p for m in messages for p in _parts(m.get("content")) if p.get("type") not in ("text", "input_text")]
    try:
        return f"{text}\0{json.dumps(other, sort_keys=True)}" if other else text
    except (RecursionError, TypeError, ValueError):
        return text


# A JSON key whose value may be a secret or a US social security number, and the keys a JSON Schema puts a sample value under.
_SECRET_LABEL = re.compile(r"(?i)pass|pwd|secret|token|key|credential|auth|(?<![a-z])ssn|social[ _-]?security")
_SAMPLE_KEYS = ("default", "example", "examples", "const", "enum", "value")
# A browser or form tool that types into a password field: the field is named in one value (`"selector":
# "input[name=password]"`, `"field": "password"`, `"#login-pass"`), the typed text sits under another key.
_PASSWORD_FIELD = re.compile(
    r"(?i)^(?:password|passwd|pwd|pass|passphrase)$|\[[ \t]*(?:name|id|type|autocomplete|aria-label|placeholder|data-[\w-]+)"
    r"[ \t]*[*^$|~]?=[ \t]*[\"']?[\w-]*(?:password|passwd|pwd|pass)[\"']?[ \t]*\]"
    r"|(?<![\w-])#[\w-]*(?:password|passwd|pwd|pass)(?![\w-])")
_TYPED_KEYS = ("text", "value", "keys", "input", "content", "string", "data", "fill")


# A file sent inline: "data:<type>;base64,<bytes>" and nothing else. Any other text that starts with "data:" is read, and so is
# one with a space or a line break after the bytes, because words or a card number can follow there.
_INLINE_DATA = re.compile(r"data:[\w.+/-]{0,100}(?:;[\w.+-]{1,50}=[\w.+-]{0,100}){0,4};base64,[A-Za-z0-9+/=_-]*\Z")


def scan_text(body: dict) -> str:
    """Every string and number the provider would receive, for the privacy detectors. The whole body is
    forwarded, so the whole body is read: message text, tool call arguments (text or objects), refusals,
    tool definitions, `prediction` and any field a client adds. Left out: `model` (the router's own field),
    and images, audio and files sent inline (data: URLs, `input_audio.data`, `file_data`), which are not text:
    the detectors cannot read them, and random base64 would match a keyword by chance.

    Keys and values come out on lines of their own, so a value under a secret-sounding key also comes out as
    `key: value` on one line, the way the detectors read a labelled secret: `{"password": "x"}`, and the
    default or example of a tool parameter, `{"admin_password": {"type": "string", "default": "x"}}`. Text typed into
    a password field by a tool call comes out as `password: value`: `{"selector": "input[name=password]", "text": "x"}`.
    Tool call arguments sent as a JSON string are read as the object or list they hold, too, and so is a JSON string inside them."""
    out: list[str] = []
    stack: list = [(None, body, False)]  # key, value, inside tool call arguments
    while stack:
        key, o, in_args = stack.pop()
        in_args = in_args or key == "arguments"
        if isinstance(o, dict):
            for k, v in o.items():
                if (o is body and k == "model") or k == "file_data" or (key == "input_audio" and k == "data"):
                    continue
                out.append(str(k))
                label = k if _SECRET_LABEL.search(str(k)) else key if k in _SAMPLE_KEYS and key else None
                if label and _SECRET_LABEL.search(str(label)):
                    for one in (v if isinstance(v, list) else [v]):
                        if isinstance(one, (str, int, float)) and not isinstance(one, bool):
                            out.append(f"{label}: {one}")
                stack.append((k, v, in_args))
            # A field named under a key of its own (`selector`, `field`), never in a message's own text or a typed value.
            if "role" not in o and any(isinstance(v, str) and len(v) < 300 and k not in _TYPED_KEYS
                                       and _PASSWORD_FIELD.search(v) for k, v in o.items()):
                for k in _TYPED_KEYS:
                    if isinstance(o.get(k), (str, int, float)) and not isinstance(o.get(k), bool):
                        out.append(f"password: {o[k]}")
        elif isinstance(o, list):
            stack.extend((key, v, in_args) for v in o)
        elif isinstance(o, str):
            if not _INLINE_DATA.match(o):
                out.append(o)
                if in_args and o.lstrip()[:1] in ("{", "["):
                    try:
                        stack.append((None, json.loads(o), True))
                    except (ValueError, RecursionError):
                        pass
        elif isinstance(o, (int, float)) and not isinstance(o, bool):
            out.append(str(o))  # a card number sent as a JSON number is still a card number
    out += _split_keys(body.get("messages"))
    return "\n".join(out)


def _split_keys(messages) -> list[str]:
    """Keys cut in two: across two text parts that follow each other, or with one in between from the same sender
    (the model's "go on" between the two halves)."""
    if not isinstance(messages, list):
        return []
    said = [(m.get("role"), _text_of(p)) for m in messages if isinstance(m, dict)
            for p in _parts(m.get("content")) if p.get("type") in ("text", "input_text")]
    pairs = [(a, b) for (_, a), (_, b) in zip(said, said[1:], strict=False)]
    pairs += [(a, b) for (who, a), (again, b) in zip(said, said[2:], strict=False) if who == again]
    return [joined for a, b in pairs if (joined := split_key(a, b))]


FIND_CHARS = 64 * 1024  # how much of a request is read a second time to say where a match is


def _lines_with(text: str, fires) -> str:
    """", line 12" for the first line of `text` that `fires` finds something in, by halving, so the whole search
    reads the text about twice. A match over several lines gives ", lines 10-17"; "" when that is no help."""
    lines = text.split("\n")
    lo, hi = 0, len(lines)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if fires("\n".join(lines[lo:mid])):
            hi = mid
        elif fires("\n".join(lines[mid:hi])):
            lo = mid
        else:
            break  # the match lies across the middle
    if len(lines) == 1 or hi - lo > 40:
        return ""
    return f", line {hi}" if hi - lo == 1 else f", lines {lo + 1}-{hi}"


def first_matches(body: dict, names: list[str], privacy: Privacy) -> str | None:
    """Where each detector in `names` first matched: "email in message 3 of 41 (tool), line 12". Never the text.
    A client sends the whole conversation every turn, so one early match keeps a chat local until it is gone.
    None when there is only one place to look, or when no single part holds a match (it lies across two).
    It reads up to FIND_CHARS from the start: an early match, the one that keeps a chat local, is found at once, and
    a long chat doesn't wait for a second full scan; past that it says "after message 12 of 41"."""
    messages = body["messages"]
    if len(messages) == 1 and set(body) <= {"model", "messages", "stream"} \
            and "\n" not in str(messages[0].get("content") or "") and isinstance(messages[0].get("content"), str):
        return None
    left, places = list(names), []
    parts = [({"messages": [m]}, i, m) for i, m in enumerate(messages, 1)]
    parts += [({k: v}, None, k) for k, v in body.items() if k not in ("messages", "model")]
    read = 0
    for part, i, what in parts:
        if not left:
            break
        text = scan_text(part)
        read += len(text)
        if read > FIND_CHARS:
            if i and i > 1:
                places += [f"{name} after message {i - 1} of {len(messages)}" for name in left]
            break
        for name in detect_sensitive(text, privacy):
            if name not in left:
                continue
            left.remove(name)
            if i is None:
                places.append(f"{name} in " + (what if re.fullmatch("[a-z_]{1,30}", what) else "another field"))
                continue
            role = what.get("role")
            place = f"{name} in message {i} of {len(messages)}" + (f" ({role})" if isinstance(role, str) and role in ROLES else "")
            texts = [_text_of(p) for p in _parts(what.get("content")) if p.get("type") in ("text", "input_text")]
            if len(texts) == 1 and len(texts[0]) <= FIND_CHARS // 2:
                place += _lines_with(texts[0], lambda t, n=name: n in detect_sensitive(t, privacy))
            places.append(place)
    return FIRST_MATCH + "; ".join(places) if places else None


def last_user_text(messages: list) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return "\n".join(
                _text_of(p) for p in _parts(m.get("content"))
                if p.get("type") in ("text", "input_text")
            )
    return ""


_ADDRESS_KEYS = {"url", "uri", "image_url", "audio_url", "video_url", "file_url", "document_url"}
_CONTENT_KEYS = {"data", "file_data", "images", "image", "input_image", "audio", "input_audio", "video", "file",
                 "input_video", "input_file", "image_data", "source"}  # these may also hold bare base64
_BASE64 = re.compile(r"(?!//)[A-Za-z0-9+/\r\n]*={0,2}")
LINK_REFUSED = ("This call must stay local, and it gives a picture or file as a link, which the local model server "
                "could fetch from the web. Send the content itself instead, as data: "
                "(for example data:image/png;base64,...), or take the attachment out")


def has_link(body: dict) -> bool:
    """A picture, sound, video or file given as anything but its own content, anywhere in the messages (tool results
    included) or beside them. Earlier tool calls, cited pages and reasoning sent back are not attachments: a model
    server fetches none of them."""
    stack: list = [(k.lower(), v) for k, v in body.items() if k == "messages" or k.lower() in _CONTENT_KEYS]
    while stack:
        key, o = stack.pop()
        if isinstance(o, dict):
            if key == "source" and o.get("type") == "text":  # a document written out in full
                continue
            skip = {"tool_calls", "function_call", "annotations", "citations", "reasoning_details"}
            if o.get("type") == "tool_use":
                skip.add("input")
            stack += [(k.lower(), v) for k, v in o.items() if k not in skip]
        elif isinstance(o, list):
            stack += [(key, v) for v in o]
        elif isinstance(o, str) and o and not o[:5].lower() == "data:":
            if key in _ADDRESS_KEYS or (key in _CONTENT_KEYS and not _BASE64.fullmatch(o)):
                return True
            if key == "file_id" and (":" in o or o.startswith("//")):
                return True
    return False


def has_images(messages: list) -> bool:
    return any(
        p.get("type") in ("image_url", "input_image")
        for m in messages for p in _parts(m.get("content"))
    )


def _call_texts(messages: list) -> Iterator[str]:
    """The arguments of earlier tool calls: a coding agent sends every file it wrote back here. Not part of all_text,
    which also gives the prompt its fingerprint."""
    for m in messages:
        calls = m.get("tool_calls")
        made = [c.get("function") for c in calls if isinstance(c, dict)] if isinstance(calls, list) else []
        for fn in (*made, m.get("function_call")):  # function_call: the older form of the same thing
            args = fn.get("arguments") if isinstance(fn, dict) else None
            if args:
                yield args if isinstance(args, str) else json.dumps(args)


def prompt_tokens(body: dict, text: str | None = None) -> int:
    """Rough prompt size: about four characters per token, messages, tool call arguments and tool definitions.
    For the room a model needs and the order of prices; the caps use sentsize.sent_size.
    `text`: all_text of the messages, when the caller has it already."""
    messages = body.get("messages") or []
    chars = len(all_text(messages) if text is None else text) + sum(map(len, _call_texts(messages)))
    return (chars + len(json.dumps(body.get("tools") or []))) // 4


_LETTERS = b" abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ASCII = bytes(range(128))


def token_weight(text: str) -> int:
    """The size of a text in tenths of a token, on the high side: a token for every two Latin letters or spaces, for
    every digit or sign, and for every 2.5 bytes of anything else. Set on 25 December 2026 to stay above Claude Opus
    5.6's own count for English, code, Russian, Serbian, number tables and Chinese (docs/spending-and-limits.md)."""
    raw = text.encode("utf-8", "surrogatepass")
    other = len(raw.translate(None, _ASCII))
    signs = len(raw.translate(None, _LETTERS)) - other
    return 5 * (len(raw) - signs - other) + 10 * signs + 4 * other


def tokens_of(weight: int) -> int:
    return -(-weight // 10)


def estimate_tokens(body: dict) -> int:
    """The room a request needs: its prompt and the longest answer it asks for."""
    return prompt_tokens(body) + int(body.get("max_tokens") or body.get("max_completion_tokens") or 1024)


def tool_names(body: dict) -> list[str]:
    """Names of the tools a request offers (OpenAI function tools), lower-cased."""
    names = []
    for t in body.get("tools") or []:
        if isinstance(t, dict):
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            if isinstance(fn.get("name"), str):
                names.append(fn["name"].lower()[:80])
    return names[:128]


def agent_key(messages: list) -> str | None:
    """A conversation key for an agent that sends no session id: the same system prompt and
    first request means the same task. Kept in memory only, never logged."""
    system = "\n".join(_text_of(p) for m in messages if m.get("role") == "system"
                       for p in _parts(m.get("content")) if p.get("type") in ("text", "input_text"))
    first = next((m for m in messages if m.get("role") == "user"), None)
    if first is None:
        return None
    first_text = "\n".join(_text_of(p) for p in _parts(first.get("content"))
                           if p.get("type") in ("text", "input_text"))
    return "agent:" + hashlib.sha256((system + "\x00" + first_text).encode("utf-8", "ignore")).hexdigest()[:24]


# ---------------------------------------------------------------- signals

def keyword_score(text: str, route: Route) -> int:
    low = text.lower()
    score = 0
    for kw in route.keywords:
        if re.search(r"(?<![\w])" + re.escape(kw) + r"(?![\w])", low):
            score += 1
    for rx in route.patterns:
        if rx.search(text):
            score += 2
    return score


def tool_score(names: list[str], route: Route) -> tuple[int, list[str]]:
    """+2 for each tool whose name contains one of the route's tool keywords."""
    hits = [n for n in names if any(k in n for k in route.tool_keywords)]
    return 2 * len(hits), hits


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):  # vectors from two different embedding models: not comparable
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class EmbeddingsCountMismatch(ValueError):
    """The embeddings server sent back a different number of vectors than texts it was given."""


# ---------------------------------------------------------------- models a local server runs elsewhere

# `local: true` describes the server, not every model on it: Ollama lists models it runs on its own servers
# with `remote_host`, and passes any name ending `:cloud` or `-cloud` there on /v1, listed or not
# (server/cloud_proxy.go and internal/modelref on github.com/ollama/ollama, main, read 23 Dec 2026).
TAGS_TIMEOUT_S = 2.0
NOTHING_PULLED: dict = {}  # the listing of an Ollama without any model; compared with `is`, as a server without a listing gives {} too


def ollama_root(base_url: str) -> str | None:
    """Ollama's own API sits beside its OpenAI-style `/v1`; None when the server isn't shaped like that."""
    base = base_url.rstrip("/")
    return base[:-3] if base.endswith("/v1") else None


def _tag_key(name: str) -> str:
    """One spelling per model: Ollama ignores case, the default registry, `library/`, `:latest` and `:local`."""
    t = name.strip().lower().removeprefix("registry.ollama.ai/").removeprefix("library/").removesuffix(":local")
    return t if ":" in t.rsplit("/", 1)[-1] else t + ":latest"


def read_tags(r: httpx.Response) -> dict | None:
    """{name: entry} from an answer to `GET /api/tags`; {} from a server that has no such listing;
    None when the answer doesn't settle it (an error, or refused access)."""
    if r.status_code >= 500 or r.status_code in (401, 403, 408, 429):
        return None
    if r.status_code != 200:
        return {}
    try:
        models = r.json()["models"] or []
        if not models:
            return NOTHING_PULLED
        return {_tag_key(str(m[k])): m for m in models for k in ("name", "model") if m.get(k)}
    except (ValueError, AttributeError, TypeError, KeyError, RecursionError):
        return {}


def runs_elsewhere(prov: Provider, model_id: str, tags: dict | None) -> str | None:
    """Why `model_id` on this local provider can't be taken to run on it, or None. `tags` is read_tags()."""
    entry = (tags or {}).get(_tag_key(model_id)) or {}
    if entry.get("remote_host"):
        host = "".join(c for c in str(entry["remote_host"])[:100] if c.isprintable())
        return f"runs on another server, {host}"
    last = model_id.strip().lower().rsplit(":", 1)
    cloud_name = len(last) == 2 and "/" not in last[1] and (last[1] == "cloud" or last[1].endswith("-cloud"))
    if cloud_name and (tags or "ollama" in prov.name.lower() or ":11434" in prov.base_url):
        return "runs on another server (a cloud model name, which Ollama passes on)"
    if tags is None:
        return "may run on another server (its /api/tags could not be read)"
    return None


def tags_request(prov: Provider) -> tuple[str, dict] | None:
    root = ollama_root(prov.base_url)
    if root is None:
        return None
    return f"{root}/api/tags", {"Authorization": f"Bearer {prov.api_key()}"} if prov.api_key() else {}


async def fetch_tags(client, prov: Provider) -> dict | None:
    """Asked afresh each time, so a model swapped under the same name is seen at once."""
    req = tags_request(prov)
    if req is None:
        return {}
    try:
        r = await client.get(req[0], headers=req[1], timeout=TAGS_TIMEOUT_S)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return {}  # nothing is listening, so nothing can receive the prompt: the call fails and says why
    except Exception:  # anything else (an address httpx can't parse, a timeout): not settled, never a 500
        return None
    drop_cycle(r)
    return read_tags(r)


async def _by(call, deadline: float | None):
    """Await a question to a model server no longer than the request has left to wait (`deadline`, as
    time.monotonic(); None outside a request). TimeoutError when that runs out, which every caller takes as it
    takes the question's own timeout."""
    if deadline is None:
        return await call
    return await asyncio.wait_for(call, max(deadline - time.monotonic(), 0.001))


class Where:
    """Which models of local providers run elsewhere, for one request: each server is asked at most once."""

    def __init__(self, cfg: Config, client, deadline: float | None = None):
        self.cfg, self.client, self.deadline = cfg, client, deadline
        self._listings: dict[str, dict | None] = {}

    async def listing(self, prov: Provider) -> dict | None:
        if prov.name not in self._listings:
            try:
                self._listings[prov.name] = await _by(fetch_tags(self.client, prov), self.deadline)
            except TimeoutError:  # not read in time is not read
                self._listings[prov.name] = None
        return self._listings[prov.name]

    async def billed(self, model: str) -> str | None:
        """Why a call to this model of a local provider counts as a cloud call (its price, the spending caps, the
        records), or None. Only what is known counts: a listing that can't be read keeps a local-only prompt away
        from the model, but is no sign of a bill, and any local server that refuses /api/tags would be capped."""
        m = self.cfg.models[model]
        prov = self.cfg.providers[m.provider]
        if not prov.local:
            return None
        if why := runs_elsewhere(prov, m.upstream_id, {}):  # the name says so: nothing to ask
            return why
        if self.client is None:
            return None
        return runs_elsewhere(prov, m.upstream_id, await self.listing(prov) or {})


async def not_pulled(where: Where, model: str) -> str | None:
    """Why a local model can't answer: its server's list (Ollama's /api/tags) doesn't have it. None when it does, or when
    there is no list to go by."""
    m = where.cfg.models[model]
    tags = await where.listing(where.cfg.providers[m.provider])
    if (not tags and tags is not NOTHING_PULLED) or _tag_key(m.upstream_id) in tags:
        return None
    return f"not on its server (ollama pull {m.upstream_id})"


async def stand_in(d: Decision, missing: str) -> tuple[str, str] | None:
    """The first spare model that is there on the same server, for a route's local model that isn't pulled, and why. The
    caller puts that in the reasons once it is this model's turn: another may answer first. None without one. Never a
    cloud model, nor one the server runs elsewhere, whatever the prompt: that could cost money, or show it to someone.
    Nor one of another provider, which may be another computer the route never named."""
    if not d.spare or not (why := await not_pulled(d.where, missing)):
        return None
    for model in d.spare:
        m = d.where.cfg.models[model]
        if m.provider != d.where.cfg.models[missing].provider:
            continue
        tags = await d.where.listing(d.where.cfg.providers[m.provider])
        if tags and _tag_key(m.upstream_id) in tags and not await d.where.billed(model):
            return model, f"for {missing}, which is {why}"
    return None


def billed_reason(model: str, why: str, prices) -> str:
    """The line in a decision's reasons for a model Where.billed() names. `prices` is trioditis_metrics.Prices."""
    unknown = prices is not None and prices.estimate(model, 0, 0) is None and not prices.problem
    return f"{model} {why}: counted as cloud" + ("; no price in prices.json, so its cost is not known" if unknown else "")


def free_reason(model: str, upstream_id: str, prices) -> str | None:
    """The line in a decision's reasons for a cloud model priced at $0. An id ending in `:free` is OpenRouter's own name
    for a model that costs nothing."""
    if prices is None or upstream_id.endswith(":free") or not prices.free(model):
        return None
    return f"{model} has a price of $0 in prices.json: its calls count nothing toward the spending caps"


class RemoteModel(ValueError):
    """A prompt would have gone to a model its local server runs elsewhere."""


async def _require_here(client, prov: Provider, model_id: str) -> None:
    """For the picker and the embedder, which read every prompt, local-only ones included."""
    if why := runs_elsewhere(prov, model_id, await fetch_tags(client, prov)):
        raise RemoteModel(f"{model_id} {why}; no prompt was sent to it")


class Embedder:
    """Semantic signal via any OpenAI-compatible /embeddings endpoint (local only)."""

    def __init__(self, cfg: Config, client: httpx.AsyncClient, *, check_where: bool = True):
        self.cfg = cfg
        self.client = client
        self.check_where = check_where  # False only where the caller has already asked where the model runs
        self._route_vecs: dict[str, list[list[float]]] | None = None

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        e = self.cfg.embeddings
        prov = self.cfg.providers[e.provider]
        headers = {}
        if prov.api_key():
            headers["Authorization"] = f"Bearer {prov.api_key()}"
        if self.check_where:
            await _require_here(self.client, prov, e.model)
        r = await self.client.post(
            f"{prov.base_url}/embeddings",
            json={"model": e.model, "input": texts},
            headers=headers,
            timeout=15.0,
        )
        drop_cycle(r)  # read and closed already (not streamed); freed now, not at the next full collection
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        if len(data) != len(texts):  # fewer vectors would compare a route on fewer examples than it has
            raise EmbeddingsCountMismatch(
                f"{prov.base_url}/embeddings returned {len(data)} vectors for {len(texts)} texts (model {e.model})")
        return [d["embedding"] for d in data]

    async def similarities(self, text: str) -> dict[str, float]:
        if self._route_vecs is None:
            vecs: dict[str, list[list[float]]] = {}
            for name, route in self.cfg.routes.items():
                if route.examples:
                    vecs[name] = await self._embed(list(route.examples))
            self._route_vecs = vecs
        if not self._route_vecs or not text.strip():
            return {}
        [q] = await self._embed([text[:4000]])
        return {
            name: max(_cosine(q, v) for v in vs)
            for name, vs in self._route_vecs.items()
        }


SCAN_INLINE_CHARS = 64 * 1024  # longer prompts are scanned for secrets in another process
ROUTE_PICKER_INSTRUCTION = 1  # bump when the text below changes: a measurement names the instruction it used
PICKER_LOAD_S = 120.0          # a call that outlives timeout_ms may run this long: it may be loading the model


class PickerNoRoute(ValueError):
    """The picker answered, but its reply named no configured route."""


class RoutePickerClient:
    """Asks a local model which route fits (config `route_picker:`).

    The request is the one the held-out test sent (docs/route-accuracy.md, "A local model picks the
    route"): the route names and descriptions as the instruction, the prompt fenced, temperature 0,
    seed 0, eight tokens. The first word of the reply that names a route wins."""

    def __init__(self, cfg: Config, client: httpx.AsyncClient, *, check_where: bool = True):
        self.check_where = check_where
        self.cfg = cfg
        self.client = client
        self.routes = {n.lower(): n for n in cfg.routes}
        self._calls: set[asyncio.Task] = set()  # running calls: at most one (see start)
        self._keeping: set[asyncio.Task] = set()  # keep-alive requests still in flight (see keep_alive_body)

    def busy(self) -> bool:
        """A call is running: another request's, or one that outlived timeout_ms and was left to
        finish (often: the model is loading)."""
        return any(not t.done() for t in self._calls)

    def start(self, text: str) -> asyncio.Task:
        """Start the call. The caller checks busy() first and calls this with no await in between,
        so one call runs at a time: requests that arrive together don't each load a cold model.
        A call that outlives timeout_ms is not cancelled, because cancelling stops a cold model's
        load and every later call would time out too. Its answer is then dropped, its error swallowed."""
        async def capped() -> str:  # httpx's timeout is per read, so a server that trickles would never end
            async with asyncio.timeout(PICKER_LOAD_S):
                return await self.pick(text)

        task = asyncio.ensure_future(capped())
        self._calls.add(task)
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task) -> None:
        self._calls.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved here, so a late failure nobody waits for is not logged as lost

    def system(self) -> str:
        return ("You sort messages for a router. Routes:\n"
                + "".join(f"- {n}: {r.description}\n" for n, r in self.cfg.routes.items())
                + "Reply with one word: the name of the route that fits the message best.")

    def body(self, text: str) -> dict:
        return {"model": self.cfg.route_picker.model, "temperature": 0, "seed": 0, "max_tokens": 8,
                "messages": [{"role": "system", "content": self.system()},
                             {"role": "user", "content": f"Message:\n<<<\n{text[:PICKER_TEXT_CHARS]}\n>>>\nRoute:"}]}

    def keep_alive_body(self) -> dict | None:
        """With route_picker.keep_alive_minutes: the request sent after each answered call, so the model is
        still loaded for the next first turn. Ollama's /v1/chat/completions documents no keep_alive field;
        its FAQ documents keep_alive on /api/generate and that an empty request (no prompt) only loads the
        model (docs.ollama.com/faq, read 25 November 2026). The minutes are 1 or more (config.py), so this
        never asks Ollama to unload a model. None when the setting is absent: no request is sent."""
        minutes = self.cfg.route_picker.keep_alive_minutes
        return None if minutes is None else {"model": self.cfg.route_picker.model, "keep_alive": f"{minutes}m"}

    def _keep_loaded(self, headers: dict) -> None:
        body = self.keep_alive_body()
        if body is None:
            return
        base = self.cfg.providers[self.cfg.route_picker.provider].base_url.rstrip("/")
        if not base.endswith("/v1"):  # cutting three characters off any other address would name another host
            return

        async def send() -> None:
            try:
                await self.client.post(f"{base[:-3]}/api/generate", json=body, headers=headers, timeout=PICKER_LOAD_S)
            except Exception:  # noqa: S110 -- only keeps a model warm; a miss means the next call may be cold
                pass

        task = asyncio.ensure_future(send())
        self._keeping.add(task)  # held, so the task is not collected half-way
        task.add_done_callback(self._keeping.discard)

    def parse(self, reply: str) -> str | None:
        words = [w.strip(".,:;`'\"*") for w in reply.strip().lower().split()]
        return next((self.routes[w] for w in words if w in self.routes), None)

    async def loaded(self) -> bool | None:
        """Whether the provider has the picker's model in memory: Ollama's `GET /api/ps`, beside the
        `/v1` base URL, lists a model only once it has finished loading. None when the provider isn't
        Ollama-shaped or doesn't answer within a quarter second; a local call, like the picker's own."""
        p = self.cfg.route_picker
        base = self.cfg.providers[p.provider].base_url.rstrip("/")
        if not base.endswith("/v1"):
            return None
        try:
            r = await asyncio.wait_for(self.client.get(f"{base[:-3]}/api/ps", timeout=0.25), 0.25)
            r.raise_for_status()
            models = r.json()["models"]
            names = {_tag_key(str(m[k])) for m in models for k in ("name", "model") if m.get(k)}
        except Exception:  # not Ollama's answer, or none: this only labels an outcome, never fails a request
            return None
        return _tag_key(p.model) in names

    async def pick(self, text: str) -> str:
        """The route the model names. Raises on timeout, an HTTP error or a reply with no route."""
        p = self.cfg.route_picker
        prov = self.cfg.providers[p.provider]
        headers = {"Authorization": f"Bearer {prov.api_key()}"} if prov.api_key() else {}
        # timeout_ms is enforced by the caller; this cap only ends a call that was left to finish.
        if self.check_where:
            await _require_here(self.client, prov, p.model)
        r = await self.client.post(f"{prov.base_url}/chat/completions", json=self.body(text), headers=headers,
                                   timeout=PICKER_LOAD_S)
        drop_cycle(r)
        r.raise_for_status()
        self._keep_loaded(headers)  # after the chat ended, so its time is the one that counts; never awaited
        try:
            reply = r.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise PickerNoRoute("reply was not a chat completion") from e
        route = self.parse(reply if isinstance(reply, str) else "")
        if route is None:
            raise PickerNoRoute("reply named no route")
        return route


class Cooldowns:
    """Providers that asked us to wait (429/503 with Retry-After, or a rate limit at zero):
    tried last until then, never dropped. In memory: a restart forgets them."""

    MAX_S = 3600

    def __init__(self):
        self._until: dict[str, float] = {}

    def wait(self, provider: str, seconds: float | None = None, until: float | None = None) -> None:
        now = time.time()
        t = until if until is not None else now + float(seconds or 0)
        t = min(t, now + self.MAX_S)
        if t > now and t > self._until.get(provider, 0.0):
            self._until[provider] = t

    def until(self, provider: str) -> float | None:
        t = self._until.get(provider)
        if t is None:
            return None
        if t <= time.time():
            del self._until[provider]
            return None
        return t


@dataclass
class Signals:
    """What the router may use to order a route's models beyond the configured order."""
    prices: object | None = None  # trioditis_metrics.Prices: .estimate(model, tokens_in, tokens_out)
    latency: Callable[[str], int | None] | None = None  # model -> median latency in ms, recent successful calls
    cooldowns: Cooldowns | None = None


class SessionPins:
    """Keep one route per conversation so agents don't switch models mid-task."""

    def __init__(self, ttl_s: int, max_items: int = 10_000):
        self.ttl = ttl_s
        self.max = max_items
        self._d: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def get(self, sid: str) -> str | None:
        item = self._d.get(sid)
        if not item:
            return None
        route, exp = item
        if exp < time.monotonic():
            self._d.pop(sid, None)
            return None
        return route

    def set(self, sid: str, route: str) -> None:
        now = time.monotonic()
        self._d[sid] = (route, now + self.ttl)
        self._d.move_to_end(sid)
        # One TTL for every entry and each set moves to the end, so the oldest expiry is always first: drop expired
        # pins from the front, or a busy server keeps every conversation of the last hours up to max_items.
        while self._d and next(iter(self._d.values()))[1] < now:
            self._d.popitem(last=False)
        while len(self._d) > self.max:
            self._d.popitem(last=False)


# ---------------------------------------------------------------- decision

HELD = "its address is not allowed"


def _eligible(cfg: Config, model: str, *, vision: bool, tools: bool, tokens: int, local_only: bool,
              away: dict[str, str]) -> str | None:
    """Return None if eligible, else a short reason it was skipped."""
    m = cfg.models[model]
    prov = cfg.providers[m.provider]
    if not prov.available() and not prov.held_url:
        # The file has it under a name it may not set: "set it in .env" would send the user in a circle.
        return NOT_READ if envvars.unread([prov.api_key_env or ""]) else "no API key"
    if local_only and not prov.local:
        return "cloud model blocked (local-only)"
    if local_only and model in away:
        return f"{away[model]}: blocked (local-only)"
    if vision and "vision" not in m.capabilities:
        return "no vision"
    if tools and "tools" not in m.capabilities:
        return "no tool calling"
    if tokens > m.context_tokens:
        return f"context too small (context_tokens {m.context_tokens}; this request needs about {tokens})"
    if prov.held_url:  # last, so this reason means the model would have served the request otherwise
        return HELD
    return None


NOT_READ = "its key's name is not read from .env"

# What to change, per kind of skip reason, for the 503 when no model is left.
_UNSERVABLE_FIX = (
    ("its address is not allowed", "run `trioditis check` on the computer that runs Trioditis"),
    ("context too small", "raise context_tokens in config.yaml if that model's server serves a longer window "
                          "(Ollama: OLLAMA_CONTEXT_LENGTH), add a model with a longer one, or start a new conversation"),
    ("no tool calling", "add tools to the capabilities of a model in config.yaml that supports tool calls"),
    ("no vision", "add vision to the capabilities of a model in config.yaml that reads images"),
    ("no API key", "set the provider's key in .env (`trioditis check` names the variable)"),
    (NOT_READ, "give the key a name of its own that ends in _KEY, in .env and config.yaml (`trioditis check` shows the "
               "name that is not read), or set it in the shell or service that starts Trioditis"),
    ("cloud model blocked", "add a local model to the route"),
    ("another server", "add a model your local server runs itself to the route"),
)


def _too_private(cfg: Config, explicit_model: str | None, away: dict[str, str], reasons: list[str],
                 sensitive: list[str]) -> str:
    """The 422 message: what was found (detector names, never the text), why no model may answer, what to change."""
    found = f"Sensitive content detected ({', '.join(sensitive)})"
    if explicit_model and not cfg.providers[cfg.models[explicit_model].provider].local:
        return (f"{found}, and {explicit_model} is a cloud model. To fix: send model auto or a local model by name, "
                "or remove the sensitive data")
    if explicit_model in away:
        return (f"{found}, and {explicit_model} {away[explicit_model]}. To fix: send model auto or a model that runs "
                "on this computer, or remove the sensitive data")
    skips = [r.removeprefix("skip ") for r in reasons if r.startswith("skip ")]
    # A cloud model's key would not help here: no cloud model gets this prompt.
    local_fixes = [fix for key, fix in _UNSERVABLE_FIX
                   if key not in ("no API key", NOT_READ, "cloud model blocked") and any(key in s for s in skips)]
    return (f"{found}, so only a local model may answer, and none can"
            + (f": {'; '.join(skips)}" if skips else "")
            + f". To fix: {'; or '.join(local_fixes or ['add a local model that can answer this'])}; "
              "or remove the sensitive data")


def _unservable(reasons: list[str]) -> str:
    """The 503 message: each model ruled out and why, then what to change."""
    skips = [r.removeprefix("skip ") for r in reasons if r.startswith("skip ")]
    fixes = [fix for key, fix in _UNSERVABLE_FIX if any(key in s for s in skips)]
    out = "no configured model can serve this request"
    if skips:
        out += ": " + "; ".join(skips)
    if fixes:
        out += ". To fix: " + "; or ".join(fixes)
    return out


MAX_ANSWERS = 1000  # the most answers (`n`) one request may ask for: far more than a chat needs
MAX_LIMIT = 10**12  # tokens; past it a price times the number can be too big for Python


def answer_counts(body: dict) -> dict:
    """The fields that ask for more than one answer, as sent. Whether a provider reads the last two is its own choice."""
    extra = body.get("extra_body")
    return {"n": body.get("n"), "best_of": body.get("best_of"),
            "extra_body.n": extra.get("n") if isinstance(extra, dict) else None}


def _quoted(name: str) -> str:
    """A name the client sent, for a refusal, which goes to the answer, the decision log and the console: a long
    one is cut, or one call with a 15 MB model name writes many times that to disk."""
    return repr(name) if len(name) <= 100 else f"{name[:100]!r}... ({len(name):,} characters)"


def check_shape(body: dict) -> None:
    """The fields the router reads, checked before it reads them: a malformed request gets a 400
    that says what to fix, never a 500 from deep inside routing."""
    for i, m in enumerate(body["messages"]):
        if not isinstance(m, dict):
            raise RoutingError(400, f"messages[{i}] must be an object with role and content, "
                                    f"got {type(m).__name__}")
        if not isinstance(m.get("content"), (str, list, type(None))):
            raise RoutingError(400, f"messages[{i}].content must be a string, a list of parts or null")
    for key in ("max_tokens", "max_completion_tokens"):
        v = body.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 1 or v == math.inf):
            raise RoutingError(400, f"{key} must be a number of 1 or more, got {v!r}")
    # The caps hold the cost of n answers, so a provider must not read more in it than the router does.
    for key, n in answer_counts(body).items():
        if n is not None and (isinstance(n, bool) or not isinstance(n, (int, float)) or not 1 <= n <= MAX_ANSWERS
                              or n != int(n)):
            raise RoutingError(400, f"{key} must be a whole number from 1 to {MAX_ANSWERS}, got {repr(n)[:40]}")
    # Other names for a limit, which the caps read too. Anything else odd in them stays the provider's to judge.
    reasoning, thinking = (o if isinstance(o, dict) else {} for o in (body.get("reasoning"), body.get("thinking")))
    for key, v in (("max_output_tokens", body.get("max_output_tokens")), ("reasoning.max_tokens", reasoning.get("max_tokens")),
                   ("thinking.budget_tokens", thinking.get("budget_tokens"))):
        if isinstance(v, (int, float)) and v > MAX_LIMIT:
            raise RoutingError(400, f"{key} is too large, got {repr(v)[:40]}")
    if body.get("tools") is not None and not isinstance(body["tools"], list):
        raise RoutingError(400, "tools must be a list")
    if body.get("stream_options") is not None and not isinstance(body["stream_options"], dict):
        raise RoutingError(400, "stream_options must be an object, such as {\"include_usage\": true}")


# Plugins and tool types that go up: the ones that add no charge of their own. Allowed, not forbidden, ones are listed,
# so an extra that OpenRouter adds later stays off until someone has read its price. armor is not billed during its beta
# (OpenRouter, 25 December 2026); no charge of its own is written for moderation.
_PLUGINS_KEPT = ("armor", "context-compression", "file-parser", "moderation", "response-healing")
# The caller runs function and custom tools itself; OpenRouter says the other two cost no more than their tokens.
_TOOLS_KEPT = (None, "function", "custom", "openrouter:apply_patch", "openrouter:datetime")
# Gemini's own tools, written as a key: a `name` beside one doesn't make it the caller's.
_UNTYPED_SERVER_TOOLS = ("google_search", "googleSearch", "code_execution", "codeExecution")
# A `tool_choice` may force a server tool by its type alone, with none listed; these types force none.
_CHOICES_KEPT = (*_TOOLS_KEPT, "allowed_tools", "auto", "any", "none", "required", "tool")
# Fields that name other models or settings, or make one request run several turns. OpenRouter reads `models`, `preset`,
# `deferred_tools` and `web_search_options`; a LiteLLM proxy used as a provider reads the others from the body.
_FIELDS_DROPPED = ("models", "preset", "web_search_options", "deferred_tools", "fallbacks", "context_window_fallbacks",
                   "content_policy_fallbacks", "router_settings_override", "user_config",
                   "context_window_fallback_dict", "deployment_id")
# Inside `extra_body` these go too: unpacked at a gateway, they would replace the model, the limit or the tier that was counted.
_EXTRA_BODY_DROPPED = (*_FIELDS_DROPPED, "plugins", "tools", "extra_body", "model", "max_tokens",
                       "max_completion_tokens")


def only_the_model(body: dict) -> tuple[dict, list[str]]:
    """`body` without the fields that may run, or charge for, more than the chosen model's tokens, and what was left
    out, in words. The caps can't count those: `models` and `fallbacks` name models that may answer at their own price,
    a `preset` kept at the account can hold the same, `deferred_tools` bills each turn the provider runs, and plugins,
    server tools and web search are billed on top."""
    sent, out = dict(body), []
    for key in _FIELDS_DROPPED:
        # An empty web_search_options still turns the search on; an empty `models` names no fallback.
        if sent.get(key) or (key == "web_search_options" and sent.get(key) is not None):
            del sent[key]
            out.append(key)
    # A gateway may unpack `extra_body` into the request it sends on, so it goes if it holds any of these.
    inner = sent.get("extra_body")
    if isinstance(inner, dict) and (not set(_EXTRA_BODY_DROPPED).isdisjoint(inner) or billedfields.asked_tier(inner, "")
                                    or _takes_a_server_tool(inner.get("tool_choice"))):
        del sent["extra_body"]
        out.append("extra_body")
    plugins = sent.get("plugins")
    if plugins:
        listed = plugins if isinstance(plugins, list) else []
        kept = [p for p in listed if _free_plugin(p)]
        if not isinstance(plugins, list) or len(kept) < len(plugins):
            sent["plugins"] = kept
            out.append("plugins that may cost extra")
            if not kept:
                del sent["plugins"]
    tools = sent.get("tools")
    if isinstance(tools, list):
        kept = [t for t in tools if not _server_tool(t)]
        if len(kept) < len(tools):
            sent["tools"] = kept
            out.append("server tools")
            # A choice of a tool that is not there is an error upstream, and so are these two with no tools at all.
            if not kept:
                for key in ("tools", "tool_choice", "parallel_tool_calls"):
                    sent.pop(key, None)
    choice = sent.get("tool_choice")
    if isinstance(choice, dict):
        kept = _own_choice(choice)
        if kept is not choice:
            if kept is None:
                del sent["tool_choice"]
            else:
                sent["tool_choice"] = kept
            if "server tools" not in out:
                out.append("server tools")
    # With the provider's tool search gone, nothing would load a withheld tool: send those whole.
    searched = "deferred_tools" in out or any(
        isinstance(t, dict) and str(t.get("type")).endswith("tool_search") for t in body.get("tools") or [])
    if searched and isinstance(sent.get("tools"), list):
        sent["tools"] = [_loaded(t) for t in sent["tools"]]
    return sent, out


def _own_choice(choice: dict) -> dict | None:
    """A `tool_choice` without the server tools it forces or lists, or None when nothing of it is left. `allowed_tools`
    lists its tools beside the type (Responses) or one level down (Chat Completions)."""
    if choice.get("type") not in _CHOICES_KEPT:
        return None
    if choice.get("type") != "allowed_tools":
        return choice
    nested = choice.get("allowed_tools")
    if isinstance(nested, dict):
        own = _own_listed(nested)
        if own is None:
            return None
        if own is not nested:
            choice = {**choice, "allowed_tools": own}
    return _own_listed(choice)


def _takes_a_server_tool(choice) -> bool:
    return isinstance(choice, dict) and _own_choice(choice) is not choice


def _own_listed(holder: dict) -> dict | None:
    """`holder` with only the caller's own tools in its `tools` list, or None when none of the listed ones is."""
    listed = holder.get("tools")
    if listed is None:
        return holder
    own = [t for t in listed if not _server_tool(t)] if isinstance(listed, list) else []
    if isinstance(listed, list) and len(own) == len(listed):
        return holder
    return {**holder, "tools": own} if own else None


def _free_plugin(plugin) -> bool:
    if not isinstance(plugin, dict):
        return False
    if plugin.get("enabled") is False:  # switches off one the account turns on by itself
        return True
    pdf = plugin.get("pdf")
    paid_engine = isinstance(pdf, dict) and pdf.get("engine") == "mistral-ocr"  # billed by the page
    return plugin.get("id") in _PLUGINS_KEPT and not paid_engine


def _loaded(tool):
    """A tool without `defer_loading`, which Chat Completions has on the function and other APIs on the tool."""
    if not isinstance(tool, dict):
        return tool
    whole = {k: v for k, v in tool.items() if k != "defer_loading"}
    if isinstance(whole.get("function"), dict):
        whole["function"] = {k: v for k, v in whole["function"].items() if k != "defer_loading"}
    return whole


def _server_tool(tool) -> bool:
    """A tool the provider may run itself and bill. OpenRouter also takes short names, such as `web_search`, for its
    own tools. Without a `type`, the caller's own tool has a `function` or a `name`; an object with neither, such as
    `{"google_search": {}}`, is the provider's. What is not an object is left for the provider to judge."""
    if not isinstance(tool, dict):
        return False
    if tool.get("type") is not None:
        return tool["type"] not in _TOOLS_KEPT
    own = isinstance(tool.get("function"), dict) or isinstance(tool.get("name"), str)
    return not own or any(k in tool for k in _UNTYPED_SERVER_TOOLS)


async def decide(
    cfg: Config,
    body: dict,
    *,
    embedder: Embedder | None = None,
    pins: SessionPins | None = None,
    session_id: str | None = None,
    signals: Signals | None = None,
    picker: RoutePickerClient | None = None,
    client: httpx.AsyncClient | None = None,
    deadline: float | None = None,
    left: Callable[[], bool] | None = None,
) -> Decision:
    """`client` asks local servers which of their models run elsewhere, for a local-only prompt and for the cost
    order. `deadline`: when the request's whole wait ends; no question asked here (that one, embeddings, the route
    picker) outlasts it. `left` says whether the client has gone: then no picker or embeddings model is asked either."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RoutingError(400, "messages must be a non-empty list")
    check_shape(body)

    requested = str(body.get("model") or "auto")
    vision = has_images(messages)
    tools = bool(body.get("tools"))
    tokens = estimate_tokens(body)
    off = privacy_note(cfg.privacy, cfg.file)
    reasons: list[str] = [off] if off else []

    text = scan_text(body)
    # A long prompt is scanned in another process (scanapart.py): in this one, even in a worker thread, the scan of a
    # 20 MB body (limits.max_body_bytes) holds every other request, and /health, for seconds.
    sensitive = (detect_sensitive(text, cfg.privacy) if len(text) < SCAN_INLINE_CHARS
                 else await asyncio.to_thread(detect_apart, text, cfg.privacy))
    local_only = bool(sensitive)
    if sensitive:
        reasons.append(f"sensitive content ({', '.join(sensitive)}) -> local models only")
        where_found = (first_matches(body, sensitive, cfg.privacy) if len(text) < SCAN_INLINE_CHARS
                       else await asyncio.to_thread(first_matches, body, sensitive, cfg.privacy))
        if where_found:
            reasons.append(where_found)

    if left and left():  # a long scan can outlast the client's patience
        raise RoutingError(499, "the client left before a model was asked", sensitive=sensitive)

    # 1. Which route (or explicit model)?
    explicit_model = None
    router_route, picked = None, None
    # An agent that sends no session id is still one conversation: pin it by its task.
    # Within a session, requests with tools and without keep separate pins: an agent's side requests (OpenCode
    # asks for a title beside a task's first turn, under the same id) must not move the task to their route.
    pin_key = (f"{session_id}\0tools" if tools else session_id) if session_id else (
        agent_key(messages) if tools else None)
    if requested in cfg.models:
        explicit_model = requested
        route_name = "explicit"
        reasons.append(f"client asked for {requested}")
    elif requested.startswith("route/"):
        route_name = requested[6:]
        if route_name not in cfg.routes:
            raise RoutingError(404, f"unknown route {_quoted(route_name)}. To fix: use one of this config's routes: "
                                    f"{', '.join(cfg.routes)}")
        reasons.append(f"client forced route {route_name}")
    elif requested == "auto":
        pinned = pins.get(pin_key) if (pins and pin_key) else None
        private = None
        if pinned in cfg.routes and not cfg.routes[pinned].local_only:
            private = await _local_only_match(cfg, last_user_text(messages), embedder, tool_names(body), deadline)
        if private:
            route_name = private
            reasons.append(f"prompt matches local-only route {private} -> it replaces the pin to {pinned}")
        elif pinned and pinned in cfg.routes:
            route_name = pinned
            reasons.append(f"session pinned to {pinned}" if session_id else f"agent conversation pinned to {pinned}")
        elif picker is not None:
            route_name, router_route, picked = await _classify_with_picker(
                cfg, last_user_text(messages), embedder, picker, reasons, tool_names(body),
                deadline=deadline)
            if pins and pin_key:
                pins.set(pin_key, route_name)
        else:
            route_name = await _classify(cfg, last_user_text(messages), embedder, reasons, tool_names(body),
                                        deadline)
            if pins and pin_key:
                pins.set(pin_key, route_name)
    elif named := [n for n, m in cfg.models.items() if m.upstream_id == requested]:
        # The provider's own id ("claude-haiku-5-5") pins an exact version, where a config
        # name ("claude-haiku") may move to a newer one; useful for evaluations.
        if len(named) > 1:
            raise RoutingError(400, f"model id {requested!r} is configured more than once ({', '.join(named)}); "
                                    "ask for one of those names")
        explicit_model = named[0]
        route_name = "explicit"
        reasons.append(f"client asked for {requested} (model {explicit_model})")
    else:
        raise RoutingError(404, f"unknown model {_quoted(requested)}. To fix: send auto (Trioditis picks), route/<name> or a "
                                "model named in config.yaml; GET /v1/models lists them all")

    # The history now holds what a local_only route was to keep local, so the conversation stays on it, also when the
    # client forced the route: both pins of a session move (with tools and without), and each such turn renews them.
    if explicit_model is None and pins and pin_key and cfg.routes[route_name].local_only:
        for key in (session_id, f"{session_id}\0tools") if session_id else (pin_key,):
            pins.set(key, route_name)

    if extra := only_the_model(body)[1]:
        if explicit_model and not cfg.providers[cfg.models[explicit_model].provider].local:
            # Refused, not dropped: the caller chose the model and asked for this with it, and there is no honest count
            # to pass it with, as Trioditis has a price only for the models in its own config.
            raise RoutingError(400, f"{', '.join(extra)} can cost more than {explicit_model}, and the spending caps "
                                    "can't count that. To fix: turn that option off in the calling program (its web search "
                               "switch, for example), or ask for auto, which sends the request without it",
                               route=route_name, reasons=reasons,
                               sensitive=sensitive)
        reasons.append(f"not sent: {', '.join(extra)} (the spending caps can't count what it adds)")

    # 2. Candidate models, filtered by what this request needs.
    if explicit_model:
        preferred = [explicit_model]
    else:
        route = cfg.routes[route_name]
        preferred = list(route.models)
        if route.local_only:
            local_only = True
            reasons.append(f"route {route_name} is local-only")
    if vision:
        reasons.append("image attached -> needs vision")
    if tools:
        reasons.append("tools present -> needs tool calling")

    if local_only and has_link(body):
        raise RoutingError(400, LINK_REFUSED, route=route_name, reasons=reasons, sensitive=sensitive)
    where = Where(cfg, client, deadline)
    away: dict[str, str] = {}
    if local_only and client is not None:
        for mn, m in cfg.models.items():
            prov = cfg.providers[m.provider]
            if prov.local and prov.available() and (
                    why := runs_elsewhere(prov, m.upstream_id, await where.listing(prov))):
                away[mn] = why

    def filt(models):
        keep = []
        for mn in models:
            why = _eligible(cfg, mn, vision=vision, tools=tools, tokens=tokens, local_only=local_only, away=away)
            if why is None:
                keep.append(mn)
            else:
                reasons.append(f"skip {mn}: {why}")
        return keep

    candidates = filt(preferred)
    # A local server that is off only because nobody allowed its address yet: its prompt goes nowhere else.
    looked = preferred if candidates or explicit_model else [*preferred, *(m for m in cfg.models if m not in preferred)]
    configured = explicit_model or cfg.routes[route_name].prefer == "configured"
    for mn in looked:
        if configured and mn in candidates:
            break
        prov = cfg.providers[cfg.models[mn].provider]
        if prov.local and prov.held_url and _eligible(
                cfg, mn, vision=vision, tools=tools, tokens=tokens, local_only=local_only, away=away) == HELD:
            raise RoutingError(503, f"{mn} runs at provider {prov.name}, which is off because its address is not allowed, "
                                    "so this request is not sent anywhere else. Run `trioditis check` on the computer "
                                    "that runs Trioditis: it shows the address and the line that allows it",
                               route=route_name, reasons=reasons, sensitive=sensitive)
    if not candidates and not explicit_model:
        # Only models some route lists, or local ones: a model configured for calling by name
        # (an expensive one, say, or one Ollama runs on its own servers) is never reached by surprise.
        in_routes = {mn for r in cfg.routes.values() for mn in r.models}
        others = [m for m in cfg.models if m not in preferred
                  and (m in in_routes or cfg.providers[cfg.models[m].provider].local)
                  and _eligible(cfg, m, vision=vision, tools=tools, tokens=tokens, local_only=local_only,
                                away=away) is None]
        candidates = [m for m in others if m in in_routes or not await where.billed(m)]
        if candidates:
            reasons.append("no route model fits; using another route's capable model")

    estimates: dict[str, dict] = {}
    if signals and not explicit_model and len(candidates) > 1:
        prefer = cfg.routes[route_name].prefer
        if prefer == "cheapest":
            billed = {m: why for m in candidates if (why := await where.billed(m))}
            reasons += [billed_reason(m, why, signals.prices) for m, why in billed.items()]
            candidates, estimates = _by_cost(cfg, body, candidates, signals, reasons, billed)
        elif prefer == "fastest":
            candidates, estimates = _by_speed(candidates, signals, reasons)
    if signals and signals.cooldowns and len(candidates) > 1:
        candidates = _cooled_last(cfg, candidates, signals.cooldowns, reasons)

    if not candidates:
        if sensitive:
            raise RoutingError(422, _too_private(cfg, explicit_model, away, reasons, sensitive),
                               route=route_name, reasons=reasons, sensitive=sensitive)
        raise RoutingError(503, _unservable(reasons), route=route_name, reasons=reasons, sensitive=sensitive)

    spare = []
    if not explicit_model and len(candidates) <= cfg.limits.max_fallbacks:  # a stand-in is one more model to try
        spare = [m for m in cfg.models if m not in preferred and m not in candidates
                 and cfg.providers[cfg.models[m].provider].local
                 and _eligible(cfg, m, vision=vision, tools=tools, tokens=tokens, local_only=local_only, away=away) is None]

    return Decision(
        route=route_name,
        spare=spare,
        candidates=candidates[: 1 + cfg.limits.max_fallbacks],
        reasons=reasons,
        sensitive=sensitive,
        local_only=local_only,
        estimates=estimates,
        router_route=router_route,
        picker=picked,
        where=where,
    )


def _by_cost(cfg: Config, body: dict, candidates: list[str], signals: Signals, reasons: list[str],
             billed: dict[str, str]):
    """Local models first ($0), then cloud models (and those in `billed`, see Where.billed) by this request's
    estimated cost; unpriced last."""
    tin = prompt_tokens(body)
    tout = int(body.get("max_completion_tokens") or body.get("max_tokens") or 1024)
    est: dict[str, dict] = {}

    def key(m: str):
        if cfg.providers[cfg.models[m].provider].local and m not in billed:
            est[m] = {"usd": 0.0}
            return (0, 0.0)
        usd = signals.prices.estimate(m, tin, tout) if signals.prices is not None else None
        est[m] = {"usd": usd}
        return (1, usd) if usd is not None else (2, 0.0)

    ordered = sorted(candidates, key=key)  # stable: ties keep the configured order
    unpriced = [m for m in ordered if est[m]["usd"] is None]
    reasons.append("prefer cheapest: local first, then by estimated cost"
                   + (f"; no price for {', '.join(unpriced)} (last)" if unpriced else ""))
    return ordered, est


def _by_speed(candidates: list[str], signals: Signals, reasons: list[str]):
    """By median latency of recent successful calls; models with no data yet keep their order, last."""
    est = {m: {"p50_ms": signals.latency(m) if signals.latency else None} for m in candidates}
    ordered = sorted(candidates, key=lambda m: (0, est[m]["p50_ms"]) if est[m]["p50_ms"] is not None else (1, 0))
    unknown = [m for m in ordered if est[m]["p50_ms"] is None]
    reasons.append("prefer fastest: by median latency of recent calls"
                   + (f"; no data yet for {', '.join(unknown)} (last)" if unknown else ""))
    return ordered, est


def _cooled_last(cfg: Config, candidates: list[str], cooldowns: Cooldowns, reasons: list[str]) -> list[str]:
    ready, waiting = [], []
    for m in candidates:
        until = cooldowns.until(cfg.models[m].provider)
        if until is None:
            ready.append(m)
        else:
            waiting.append(m)
            reasons.append(f"{m}: rate-limited until {time.strftime('%H:%M:%S', time.localtime(until))}, tried last")
    return ready + waiting


async def _local_only_match(cfg: Config, text: str, embedder: Embedder | None, tools: list[str],
                            deadline: float | None) -> str | None:
    """The local_only route a pinned turn matches, or None. Any match counts, whatever other routes score:
    a keyword, pattern or tool name, else an example at the embeddings threshold. The route picker is not asked."""
    local = {name: r for name, r in cfg.routes.items() if r.local_only}
    scores = {name: keyword_score(text, r) + tool_score(tools, r)[0] for name, r in local.items()}
    if not any(scores.values()) and local and embedder is not None:
        try:
            sims = await _by(embedder.similarities(text), deadline)
        except Exception:  # as in _classify: the semantic signal is optional
            return None
        scores = {name: sim for name in local if (sim := sims.get(name, 0.0)) >= cfg.embeddings.threshold}
    best = max(scores, key=lambda n: scores[n], default=None)
    return best if best and scores[best] > 0 else None


async def _classify(cfg: Config, text: str, embedder: Embedder | None, reasons: list[str],
                    tools: list[str] | None = None, deadline: float | None = None) -> str:
    kw, tool_hits = {}, {}
    for name, r in cfg.routes.items():
        ts, hits = tool_score(tools or [], r)
        kw[name], tool_hits[name] = keyword_score(text, r) + ts, hits
    best_kw = max(kw.values()) if kw else 0

    sims: dict[str, float] = {}
    if embedder is not None:
        try:
            sims = await _by(embedder.similarities(text), deadline)
        except Exception as e:  # semantic signal is optional; never fail a request on it
            reasons.append(f"embeddings unavailable ({type(e).__name__}); keywords only")

    if best_kw > 0:
        top = [n for n, s in kw.items() if s == best_kw]
        name = max(top, key=lambda n: sims.get(n, 0.0))
        hits = tool_hits.get(name) or []
        via = f"; tools: {', '.join(hits[:6])}" if hits else ""
        reasons.append(f"keywords matched route {name} (score {best_kw}{via})")
        return name

    if sims:
        name, sim = max(sims.items(), key=lambda kv: kv[1])
        if sim >= cfg.embeddings.threshold:
            reasons.append(f"semantic match route {name} (similarity {sim:.2f})")
            return name
        reasons.append(f"best semantic match {name} {sim:.2f} below threshold")

    reasons.append(f"no strong signal -> default route {cfg.default_route}")
    return cfg.default_route


async def _late_answer(task: asyncio.Task, t0: float) -> dict:
    """What a picker call that missed timeout_ms answered once it ended: {outcome, route, ms}, ms counted
    from the call's start. Waits at most PICKER_LOAD_S, the call's own cap, and never cancels the call."""
    route, outcome = None, "timeout"
    done, _ = await asyncio.wait({task}, timeout=PICKER_LOAD_S)
    if done and task.cancelled():
        outcome = "error"
    elif done:
        try:
            route, outcome = task.result(), "chose"
        except (TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
        except PickerNoRoute:
            outcome = "no_route"
        except Exception:  # only counted; the call is over either way
            outcome = "error"
    return {"outcome": outcome, "route": route, "ms": int((time.monotonic() - t0) * 1000)}


async def _classify_with_picker(cfg: Config, text: str, embedder: Embedder | None, picker: RoutePickerClient,
                                reasons: list[str], tools: list[str] | None = None, *, late: bool = False,
                                deadline: float | None = None) -> tuple[str, str, dict]:
    """(route served, route the router alone chose, what the picker did). The router always runs and
    catches every picker failure; both run at once, so a fallback adds no wait beyond the picker's.
    With `late` (shadow counts only: nobody waits on them), a call that missed timeout_ms is also waited
    for, and its answer goes in `info["late"]`; the outcome and the returned routes stay as they were."""
    p = cfg.route_picker
    info: dict = {"model": p.model, "instruction": ROUTE_PICKER_INSTRUCTION, "outcome": "", "route": None, "ms": None}
    # A coding agent's tool list is a structural fact, and the held-out test had no tools: when the
    # tool names match a route's tool keywords, the router decides and the picker is not asked.
    tool_hit = next((n for n, r in cfg.routes.items() if tool_score(tools or [], r)[0] > 0), None)
    over = len(text) > p.max_chars
    cut = over and p.long_prompts == "cut"  # the picker reads the start; the router below reads it all
    skip = (f"the request's tools match route {tool_hit}'s tool keywords" if tool_hit
            else "no text to classify" if not text.strip()
            else f"the prompt is {len(text):,} characters, over max_chars {p.max_chars:,}" if over and not cut
            else "another picker call is still running (one at a time; the model may be loading)" if picker.busy()
            else None)
    if skip:
        router = await _classify(cfg, text, embedder, reasons, tools, deadline)
        info["outcome"] = "busy" if skip.startswith("another picker call") else "skipped"
        reasons.append(f"route picker not asked: {skip}")
        return router, router, info

    if cut:
        info["cut"] = {"from": len(text), "to": p.max_chars}
        reasons.append(f"route picker reads the first {p.max_chars:,} of {len(text):,} characters (long_prompts: cut)")
    t0 = time.monotonic()
    task = picker.start(text[:p.max_chars] if cut else text)  # no await since busy(): one call at a time

    async def ask() -> tuple[str | None, str, str]:
        """(route or None, outcome, why)"""
        try:
            wait = p.timeout_ms / 1000
            if deadline is not None:  # the request's whole wait can end first
                wait = min(wait, max(deadline - time.monotonic(), 0))
            done, _ = await asyncio.wait({task}, timeout=wait)
            if not done:
                left = "left to finish; requests with no pinned route that start after it ends get the picker"
                if await picker.loaded() is False:
                    return None, "cold", f"no answer in {round(wait, 3):g} s: the model was still loading ({left})"
                return None, "timeout", f"no answer in {round(wait, 3):g} s ({left})"
            return task.result(), "chose", ""
        except asyncio.CancelledError:
            task.cancel()
            raise
        except (TimeoutError, httpx.TimeoutException):
            return None, "timeout", f"no answer in {PICKER_LOAD_S:g} s"
        except PickerNoRoute as e:
            return None, "no_route", str(e)
        except Exception as e:  # the picker is optional; never fail a request on it
            return None, "error", type(e).__name__
        finally:
            info["ms"] = int((time.monotonic() - t0) * 1000)

    asking = asyncio.ensure_future(ask())  # runs alongside the router
    try:
        router = await _classify(cfg, text, embedder, reasons, tools, deadline)
    except BaseException:  # the request ends here: nobody is left to use the answer
        asking.cancel()
        task.cancel()  # directly too: ask() may not have started yet, and then cancels nothing
        raise
    route, outcome, why = await asking
    info["outcome"] = outcome
    if late and outcome in ("cold", "timeout"):
        info["late"] = await _late_answer(task, t0)
    if route is None:
        reasons.append(f"route picker: {why} -> router chose {router}")
        return router, router, info
    info["route"] = route
    same = "the router alone agrees" if route == router else f"the router alone would pick {router}"
    reasons.append(f"route picker ({p.model}) chose {route} in {info['ms'] / 1000:.2f} s; {same}")
    if not p.serves:
        # Asked as before the adoption, so the loop's watch still sees how often the two agree; only
        # the served route changes (docs/staying-current.md).
        info["served"] = "router"
        reasons.append(f"an adopted setting has the router serve (trioditis reinforce): the router's route is served, {router}")
        return router, router, info
    return route, router, info
