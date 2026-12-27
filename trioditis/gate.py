# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Anthropic Messages passthrough: Claude Code, or any Anthropic-format client, through Trioditis.

Point a client at the router with ``ANTHROPIC_BASE_URL=http://127.0.0.1:8787``. Each request goes to
Anthropic as it was sent: the body bytes, the ``anthropic-*`` headers as an open list, and the client's
own credential (``Authorization`` or ``x-api-key``). The answer comes back as it was sent: status, headers,
error bodies, and the event stream chunk by chunk, ``ping`` events included. Claude Code's gateway guide
asks for all of that: it stalls on a buffered stream and recovers from errors by their exact wording.

What Trioditis adds is metering, from the response and never from the prompt: token counts, model,
message id. The credential is passed on and never stored or logged; two things are checked: whether an
``x-api-key`` is present, which says the call is billed per token rather than on a plan, and that
neither credential header carries the router key.
Model choice stays with the client: a base URL changes where requests go, not which model answers.
The one exception is opt-in: with ``effort.claude_code: apply`` the ``rewrite`` hook may set the effort field of a
pinned session's later requests (trioditis/effort.py); every other field stays as read, but the body is re-written as compact JSON.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import sqlite3
import time
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.requests import ClientDisconnect

from trioditis_metrics import MetricsDB, billed
from trioditis_metrics.plan import merge_events

from . import billedfields
from .aftersend import StreamThenRun
from .envvars import env
from .httpcycle import close as close_response
from .oversee import UNREADABLE
from .plan import _count, _hash, _word, load_salt
from .security import fingerprint

log = logging.getLogger("uvicorn.error")  # the server log, with its level prefix

UPSTREAM = "https://api.anthropic.com"
MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"
ROUTER_KEY_HEADER = "x-trioditis-key"
PATHS = frozenset({MESSAGES, COUNT_TOKENS})

# Request headers that belong to this hop, not to the request: everything else goes upstream as sent.
# accept-encoding is replaced by "identity" so the stream arrives as plain events and leaves as it came.
# content-encoding is passed down: the body is relayed as raw bytes, so if the upstream compresses
# anyway, the client still learns how to read it (the call is then not metered).
_HOP_REQUEST = frozenset({"host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te",
                          "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding"})
_HOP_RESPONSE = frozenset({"connection", "keep-alive", "transfer-encoding", "content-length",
                           "trailer", "upgrade", "proxy-authenticate"})
# The two headers that carry a credential to Anthropic: the router key must not arrive in either.
_CREDENTIAL_HEADERS = ("authorization", "x-api-key")

# Read timeout between two bytes: a long thinking pause still gets the upstream's ping events.
# The write timeout covers one write, and httpx sends a bytes body as a single write, so the body
# goes up in UPLOAD_PIECE slices (pieces()): 60 s then means "the upload stalled", not "a 13 MB
# conversation with screenshots must upload within a minute" (it failed every retry on a slow line).
TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
UPLOAD_PIECE = 64 << 10
METER_LINE_MAX = 1 << 20      # one event line kept for metering; a longer one passes through unparsed
METER_JSON_MAX = 4 << 20      # a non-streamed answer parsed for its usage up to this size


async def pieces(raw: bytes):
    """The request body in UPLOAD_PIECE slices, each its own write under TIMEOUT.write."""
    for i in range(0, len(raw), UPLOAD_PIECE):
        yield raw[i:i + UPLOAD_PIECE]


def _named_in_connection(raw_headers) -> set[str]:
    """The header names a Connection header lists: they belong to this hop too (RFC 9110, 7.6.1), whatever they are."""
    return {tok.strip().lower() for k, v in raw_headers if k.lower() == b"connection"
            for tok in v.decode("latin-1").split(",") if tok.strip()}


def _carries(value: str, key: str) -> bool:
    """The header value is the key, has it as one of its words, or is a scheme word followed by it
    (the last form catches a key with a space in it)."""
    whole = value.strip()
    after_scheme = whole.split(None, 1)[1:]  # what follows the first word, if anything
    return any(hmac.compare_digest(part.encode(), key.encode()) for part in [whole, *whole.split(), *after_scheme])


def upstream_base() -> str:
    url = (env("GATE_UPSTREAM") or UPSTREAM).rstrip("/")
    try:
        parts = urlsplit(url)
        ok = parts.scheme == "https" and bool(parts.hostname) and parts.username is None and parts.password is None
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("TRIODITIS_GATE_UPSTREAM must be an https:// URL with no user or password in it "
                         "(the credential travels with every request), got "
                         f"{url.split('@')[-1][:80]!r}")
    return url


# Errors that mean the request never left: no connection, so no work and no bill.
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError, httpx.UnsupportedProtocol)


def key_ok(headers, expected: str) -> bool:
    """With a router key set, a gate request carries it in X-Trioditis-Key: Authorization is Anthropic's.
    Claude Code sends it with ANTHROPIC_CUSTOM_HEADERS="X-Trioditis-Key: <key>"."""
    got = headers.get(ROUTER_KEY_HEADER) or ""
    return bool(got) and hmac.compare_digest(got.encode(), expected.encode())


def anthropic_error(status: int, message: str, etype: str = "api_error", headers: dict | None = None) -> JSONResponse:
    """Errors Trioditis itself raises, in Anthropic's shape so Claude Code shows the message. A refusal says
    x-should-retry: false, which Claude Code's gateway guide says it reads."""
    extra = {"x-should-retry": "false"} if 400 <= status < 500 else {}
    return JSONResponse({"type": "error", "error": {"type": etype, "message": message}}, status_code=status,
                        headers={**extra, **(headers or {})} or None)


def router_key_refusal(message: str) -> JSONResponse:
    """A missing, wrong or misplaced router key, answered 407 (Proxy Authentication Required: the router is the
    proxy and it wants its own key), never 401. Claude Code reads any 401 as its own login failing: it refreshes
    the claude.ai login, tries again, and the VS Code chat then opens its sign-in picker, which after a key
    change looped until VS Code was closed (23 Nov 2026). It files 403 as a failed login too. A 407 is shown
    once as written, with no retry and no sign-in (checked with Claude Code 2.1.330, 24 Nov 2026), unless
    CLAUDE_CODE_ENABLE_PROXY_AUTH_HELPER is set, which hands the 407 to the user's proxy helper."""
    return anthropic_error(407, message, "authentication_error",
                           {"proxy-authenticate": f'{ROUTER_KEY_HEADER} realm="trioditis"'})


_EVENT_ENDS = (b"\n\n", b"\r\r", b"\r\n\r\n")  # a blank line in each of the event-stream format's line ends


def _whole_events(buf: bytes, start: int = 0) -> int:
    """How much of `buf` is whole events: the length up to and including its last blank line (searched from
    `start`), or 0."""
    return max((i + len(end) for end in _EVENT_ENDS if (i := buf.rfind(end, start)) >= 0), default=0)


# A string (to the end when it is never closed, so one scan is enough), a run of opening or closing brackets, or a comma.
_JSON_TOKEN = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"?|[\[{]+|[\]}]+|,', re.DOTALL)


def _shallow_members(raw: bytes) -> dict:
    """The members of a JSON object that can be read, when another one is nested too deep for `json`: a deep `content`
    must not lose the message id and the token counts beside it."""
    out: dict = {}
    depth = start = 0
    for m in _JSON_TOKEN.finditer(raw):
        c = m[0]
        if c[:1] in b"[{":
            if depth == 0:
                start = m.start() + 1
            depth += len(c)
            continue
        if c[:1] in b"]}":
            depth -= len(c)
            end = m.end() - 1 + depth  # where the object closes, when this run closes it (depth is 0 or below then)
        elif c == b"," and depth == 1:
            end = m.start()
        else:
            continue  # a string, or a comma further in
        if depth > 1 or (depth == 1 and c != b","):
            continue
        try:
            out.update(json.loads(b"{" + raw[start:end] + b"}"))
        except UNREADABLE:  # the deep one
            pass
        if depth <= 0:
            break
        start = m.end()
    return out


def _api_usage(counts: dict) -> dict | None:
    """A Messages `usage` object, or one of its `iterations`, as the counts that are priced."""
    split = counts.get("cache_creation")  # the tokens written to the cache, by how long they stay
    counts = {**(split if isinstance(split, dict) else {}), **counts}
    tin, cr, cw, tout = (_count(counts.get(k)) for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
    if tin is None or tout is None:
        return None
    usage = {"prompt_tokens": tin + (cr or 0) + (cw or 0), "completion_tokens": tout}
    if cr is not None:
        usage["cached_tokens"] = cr
    if cw:
        # Tokens the answer doesn't give a time for count as an hour's, the dearer kind.
        hour = max(cw - (_count(counts.get("ephemeral_5m_input_tokens")) or 0), 0)
        usage |= {"cache_write_tokens": cw, "cache_write_1h_tokens": hour}
    return usage


class Meter:
    """Token counts from the answer as it streams past. Holds one event line at a time, never the body."""

    def __init__(self, content_type: str, tail=None):
        """`tail`, when given, keeps the end of a stream, to estimate the output of one that ends unfinished."""
        self.tail, self.relayed = tail, 0
        self.ended = False  # the final usage or the end event came
        self.left = False  # the client closed the stream
        self.broken = False  # the upstream's connection was lost before the answer's end
        self.sse = content_type.startswith("text/event-stream")
        self.json = content_type.startswith("application/json")
        self._buf = b""
        self.message_id: str | None = None
        self.model: str | None = None
        self.usage: dict[str, int | str] = {}  # the counts, and where it ran
        self.speed: str | None = None  # "fast" or "standard", as the answer says
        self.attempts: list[tuple[str | None, dict]] = []  # model (None: the answer's) and counts of each
        self.iterations: list | None = None
        self.fees: dict = {}  # charges beside the tokens (billed.py)

    def feed(self, chunk: bytes) -> None:
        if self.sse:
            if self.tail is not None:
                self.tail.add(chunk)
                self.relayed += len(chunk)
            self._buf += chunk
            *lines, self._buf = self._buf.split(b"\n")
            if len(self._buf) > METER_LINE_MAX:
                self._buf = b""  # an outsized line (a big tool input) carries no usage; drop it, keep streaming
            for line in lines:
                if line.startswith(b"data:") and any(
                        word in line for word in (b'"usage"', b'"message_start"', b'"message_stop"')):
                    self._event(line[5:])
        elif self.json and len(self._buf) <= METER_JSON_MAX:
            self._buf += chunk

    def finish(self) -> None:
        if self.json and len(self._buf) <= METER_JSON_MAX:
            self._event(self._buf)
        self._buf = b""

    def _event(self, raw: bytes) -> None:
        try:
            o = json.loads(raw)
        except RecursionError:
            o = _shallow_members(raw)
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        if o.get("type") == "message_stop":
            self.ended = True
        # message_start carries the message (id, model, first usage); message_delta only usage; a non-streamed
        # answer is the message itself.
        msg = o.get("message") if o.get("type") == "message_start" else (o if o.get("type") == "message" else {})
        if not isinstance(msg, dict):
            return
        if isinstance(msg.get("id"), str) and msg["id"].startswith("msg_"):
            self.message_id = msg["id"][:100]
        if isinstance(msg.get("model"), str):
            self.model = _word(msg["model"])
        usage = msg.get("usage") if msg else o.get("usage")
        if not isinstance(usage, dict):
            return
        if usage.get("speed") in ("fast", "standard") and self.speed != "fast":  # once fast, it stays: it costs more
            self.speed = usage["speed"]
        # A request that fell back, compacted or asked an advisor lists every billed attempt here; the top-level
        # counts are those of one of them only.
        if isinstance(listed := usage.get("iterations"), list):
            self.iterations = listed
            self.attempts = [(_word(a["model"]) if isinstance(a.get("model"), str) else None, counted)
                             for a in listed if isinstance(a, dict) and (counted := _api_usage(a))]
        billedfields.claude_fees(usage, self.fees)
        if usage.get("inference_geo") in ("us", "global"):  # where it ran: "us" costs more
            self.usage["inference_geo"] = usage["inference_geo"]
        tools = usage.get("server_tool_use")
        searches = _count(tools.get("web_search_requests")) if isinstance(tools, dict) else None
        if searches is not None and searches >= self.usage.get("searches", -1):
            self.usage["searches"] = searches
        split = usage.get("cache_creation")  # the tokens written to the cache, by how long they stay
        counts = {**(split if isinstance(split, dict) else {}), **usage}
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                  "ephemeral_5m_input_tokens"):
            v = _count(counts.get(k))
            if v is not None and v >= self.usage.get(k, -1):
                self.usage[k] = v  # counts only grow over a stream; the last report is the total
        if o.get("type") == "message_delta" and _count(usage.get("output_tokens")) is not None:
            self.ended = True


def mount(app: FastAPI, *, client: httpx.AsyncClient, metrics: MetricsDB, price, read_raw: RawReader,
          router_key, caller, new_tail, streamed_tokens, estimate, say_state=None, on_message=None, rewrite=None) -> None:
    """`price(model, usage)` is the USD for a call billed to the caller's own API key, or None without a price.
    `say_state(metrics, failing_before)` tells the server's log when the call record stops or starts working.
    `new_tail()` and `streamed_tokens(tail, relayed)` estimate the output of such a call's stream when it ends without
    its final usage, as the OpenAI endpoint does. `estimate(raw)` gives the model and the tokens of a call without
    `stream` whose answer broke off.
    `on_message(headers, raw)`, when given, sees every Messages request's headers and body after the
    body is read and before it goes upstream (the shadow counts, trioditis/shadow.py). It must return
    at once; what it does can't change the request, and an error in it is ignored.
    `rewrite(headers, raw)`, when given, is awaited next and returns the body to send: `raw` itself unless
    it changes something (the effort pin, `effort.claude_code: apply`, Shadow.rewrite). Without it, and when it
    raises, the body goes upstream byte for byte as it was read."""
    base = upstream_base()
    salt: dict[str, str] = {}

    def _salt() -> str:
        if "v" not in salt:
            salt["v"] = load_salt(create=True)
        return salt["v"]

    def open_call(request: Request, raw: bytes) -> int | None:
        """The estimate of a call billed to the caller's own key, on disk before it leaves: one cut off by a stop or a
        timeout still counts. None when it can't be written; the gate never holds a call."""
        failing_before = metrics.write_error
        try:
            model, usage = estimate(raw)
            cost = price(model, usage)
            sid = (request.headers.get("x-claude-code-session-id") or "")[:200] or None
            return metrics.open_call({"route": "passthrough", "model": model, "local": False, "provider": "anthropic",
                                      "cost": cost, "estimated": cost is not None, "unpriced": cost is None,
                                      "session_fp": fingerprint(sid, kind="session") if sid else None,
                                      "client": caller(request.headers)})
        except sqlite3.Error:
            return None
        finally:
            if say_state:
                say_state(metrics, failing_before)

    def record(request: Request, path: str, status: int, meter: Meter, started: float, at: float,
               raw: bytes, row: int | None = None) -> None:
        if path != MESSAGES:
            return  # count_tokens answers without a model call
        sid = (request.headers.get("x-claude-code-session-id") or "")[:200] or None
        agent = request.headers.get("x-claude-code-agent-id")
        u = meter.usage
        tin, cr, cw, tout = (u.get("input_tokens"), u.get("cache_read_input_tokens"),
                             u.get("cache_creation_input_tokens"), u.get("output_tokens"))
        try:
            if "x-api-key" in request.headers:
                # Billed per token to the key's owner: real spend, so it goes with the API calls and counts
                # toward the caps. The gate never blocks it; Claude Code would only stall.
                usage = None
                unfinished = meter.sse and meter.tail is not None and tin is not None and not meter.ended
                if unfinished:
                    # The start reports one output token or so; Anthropic charges for what it wrote until the end.
                    tout = max(tout or 0, streamed_tokens(meter.tail.data, meter.relayed))
                broken = unfinished and not meter.left
                model, lost = meter.model, meter.broken and not meter.sse and status == 200
                if tin is not None and tout is not None:
                    usage = _api_usage({**u, "output_tokens": tout})
                if lost and not usage:  # an answer without `stream` says its usage at its end, so it can be missing
                    model, usage = estimate(raw)
                elif usage and (meter.speed == "fast" or meter.speed is None and (
                        b'"speed"' in raw or raw[:2] == b"\x1f\x8b") and estimate(raw)[1].get("speed") == "fast"):
                    usage["speed"] = "fast"  # as the answer says, or as the request asked when it says nothing
                guessed = bool(broken or lost) and usage is not None
                if usage is None and row is not None and status < 400:
                    model, usage = estimate(raw)  # no figure from the provider: the estimate stands
                    guessed = True
                if usage:
                    usage |= meter.fees
                if usage:  # US-only inference and web searches, as the answer reports them
                    usage |= {k: u[k] for k in ("inference_geo", "searches") if k in u}
                    if "inference_geo" not in usage and (b'"inference_geo"' in raw or raw[:2] == b"\x1f\x8b") and (
                            estimate(raw)[1].get("inference_geo") == "us"):
                        usage["inference_geo"] = "us"
                if usage and unfinished and not usage.get("searches"):
                    # Cut before Anthropic counted any search: those held for the request were perhaps made.
                    if searches := estimate(raw)[1].get("searches"):
                        usage["searches"] = searches
                cost = price(model, usage) if usage else None
                usage, cost, unsure = billedfields.claude_bill(price, meter.iterations, model, usage, cost)
                unpriced = unsure or bool(usage and cost is None)
                if usage and meter.attempts:  # never less than the listed attempts say, each at the answer's speed
                    extra = {k: usage[k] for k in ("speed", "inference_geo") if k in usage}
                    costs = [price(name or model, counted | extra) for name, counted in meter.attempts]
                    known = [c for c in costs if c is not None]
                    unpriced = unpriced or len(known) < len(costs)
                    fees = billed.searches(usage) * usage.get("search_fee", billed.SEARCH_USD)  # no attempt lists them
                    cost = max(round(sum(known) + fees, 6), cost or 0) if known else cost
                    usage = usage | {k: max(usage.get(k, 0), sum(c.get(k, 0) for _, c in meter.attempts))
                                     for k in {k for _, c in meter.attempts for k in c}}
                if (usage and row is not None and status < 400
                        and not usage["prompt_tokens"] and not usage["completion_tokens"]):
                    # No tokens at all can't be a call that was answered: its estimate stands, if it has a price.
                    held_model, held_usage = estimate(raw)
                    if (held_cost := price(held_model, held_usage)) is not None and held_cost > (cost or 0):
                        model, usage, cost, guessed = held_model, held_usage, held_cost, True
                failing_before = metrics.write_error
                try:
                    metrics.record({"route": "passthrough", "model": model or "none", "local": False,
                                    "status": 502 if broken or lost else status,
                                    "latency_ms": int((time.monotonic() - started) * 1000),
                                    "usage": usage, "cost": cost, "provider": "anthropic",
                                    "unpriced": unpriced and status < 400,
                                    "error": "stream_broken" if broken else "upstream_error" if lost else None,
                                    "session_fp": fingerprint(sid, kind="session") if sid else None,
                                    "estimated": guessed and cost is not None,
                                    "client": caller(request.headers)}, row=row)
                finally:
                    if say_state:
                        say_state(metrics, failing_before)
                return
            if status != 200 or not meter.message_id or not meter.model:
                return  # a plan call that failed used nothing worth a row; Claude Code shows the error itself
            s = _salt()
            ev = {"id": "cc-" + _hash(s, meter.message_id), "at": at,
                  "source": "claude-code" if sid else (caller(request.headers) or "anthropic"),
                  "service": "claude", "model": meter.model, "tokens_in": tin, "tokens_out": tout,
                  "cache_read": cr, "cache_write": cw, "tokens_measured": 1, "agent": 1 if agent else 0,
                  "thread_tokens": sum(v or 0 for v in (tin, cr, cw))}
            if sid:
                ev["thread_fp"] = _hash(s, "session\0" + sid, 16)  # the transcript importer's formula
            with metrics.conn:
                merge_events(metrics.conn, [ev])
        except Exception:  # noqa: S110 -- metering is best-effort; it must never break the client's answer
            pass

    async def relay(resp: httpx.Response, meter: Meter):
        # Only a plain event stream has room for our own event; an encoded one's bytes are not the events.
        events = meter.sse and resp.headers.get("content-encoding", "").strip().lower() in ("", "identity")
        # A plain stream goes on in whole events, so a cut drops the half event it lands in and our error event
        # is read on its own, not glued to that half. No event waits longer: a reader dispatches one only at its
        # blank line. `torn`: an event too long to hold was passed on before its end.
        held, torn = b"", False
        try:
            async for chunk in resp.aiter_raw():  # identity encoding: raw bytes are the events as sent
                meter.feed(chunk)
                if not events:
                    yield chunk
                    continue
                start, held = max(0, len(held) - 3), held + chunk
                end = _whole_events(held, start)
                if end:
                    yield held[:end]
                    held, torn = held[end:], False
                if len(held) > METER_LINE_MAX:  # no end in sight: pass it on rather than hold the answer back
                    yield held
                    held, torn = b"", True
            if held:
                yield held  # a stream that ended without a closing blank line, relayed as sent
        except (GeneratorExit, asyncio.CancelledError):
            meter.left = True
            raise
        except httpx.HTTPError as e:
            # The upstream dropped the connection after the answer began. Raising would end the response
            # with a traceback in the server log and no word to the client; an event stream carries its
            # errors as an `error` event (Anthropic's streaming guide, "Error events"), which the client reads.
            meter.broken = True
            if not events:
                raise  # a non-stream or encoded body has no place for an event: the cut connection is the signal
            error = {"type": "error", "error": {"type": "api_error", "message":
                     f"trioditis: the upstream stream broke halfway ({type(e).__name__}); the answer is incomplete"}}
            yield (b"\n\n" if torn else b"") + b"event: error\ndata: " + json.dumps(error).encode() + b"\n\n"
        finally:
            await close_response(resp)

    async def passthrough(request: Request, path: str):
        started, at = time.monotonic(), time.time()
        key = router_key()
        # The router key in Authorization or x-api-key would go to Anthropic with the request. Refuse
        # it here when it is the value or one word of it: "Bearer <key>", "bearer  <key> ", the bare key.
        # (Not caught: the key inside a longer word, or encoded, as in Basic.)
        carrier = next((name for name in _CREDENTIAL_HEADERS for value in request.headers.getlist(name)
                        if key and _carries(value, key)), None)
        if carrier:
            return router_key_refusal(f"the router key goes in {ROUTER_KEY_HEADER} only "
                                      f"(ANTHROPIC_CUSTOM_HEADERS=\"X-Trioditis-Key: ...\"); it arrived in "
                                      f"{carrier}, which is passed to Anthropic")
        try:
            raw = await read_raw(request)
        except ClientDisconnect:
            return Response(status_code=499)  # the client left mid-upload: nothing to answer, nothing worth a traceback
        if raw is None:
            return anthropic_error(413, read_raw.refusal(), "request_too_large")
        if on_message is not None and path == MESSAGES:
            try:
                on_message(request.headers, raw)
            except Exception:  # noqa: S110 -- never let an observer break the client's request
                pass
        if rewrite is not None and path == MESSAGES:
            try:
                raw = await rewrite(request.headers, raw)
            except Exception:  # noqa: S110 -- any error: the original bytes go up (raw is still the original here)
                pass
        named = _named_in_connection(request.headers.raw)
        headers = [(k, v) for k, v in request.headers.raw
                   if k.lower().decode("latin-1") not in _HOP_REQUEST | named and not k.lower().startswith(b"x-trioditis-")]
        headers.append((b"accept-encoding", b"identity"))
        headers.append((b"content-length", str(len(raw)).encode()))  # sent as is, not chunked
        url = base + path + (f"?{request.url.query}" if request.url.query else "")
        row = open_call(request, raw) if "x-api-key" in request.headers and path == MESSAGES else None
        try:
            req = client.build_request("POST", url, content=pieces(raw), headers=headers, timeout=TIMEOUT)
            if not any(k.lower() == b"cookie" for k, _ in headers):
                # httpx adds the cookies earlier answers set, and one client serves every caller: only the
                # client's own go up.
                req.headers.pop("cookie", None)
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            if row is not None and isinstance(e, NEVER_SENT):
                with contextlib.suppress(sqlite3.Error):
                    metrics.drop(row)
            # One line, so this 502 can be told from an Anthropic 502 passed through. Never the body, a header or the
            # exception's own text (it can carry an address or a header value).
            log.warning("gate: could not reach %s (%s) for POST %s after %d ms, answered 502", urlsplit(base).hostname,
                        type(e).__name__, path, int((time.monotonic() - started) * 1000))
            return anthropic_error(502, f"trioditis could not reach {base}: {type(e).__name__}. Detach with "
                                        f"`unset ANTHROPIC_BASE_URL` to go direct.")
        if row is not None and resp.status_code >= 400:
            with contextlib.suppress(sqlite3.Error):
                metrics.drop(row)  # refused: no work, so no bill
        billed = "x-api-key" in request.headers and path == MESSAGES and resp.status_code < 400
        meter = Meter(resp.headers.get("content-type", ""), new_tail() if billed else None)
        out = StreamThenRun(relay(resp, meter), status_code=resp.status_code)

        async def recorded():  # once Claude Code has the whole answer (see aftersend.py)
            try:
                await close_response(resp)  # already closed by the relay, unless the client left before it ran
            finally:
                meter.finish()
                refused = resp.status_code >= 400
                record(request, path, resp.status_code, meter, started, at, raw, None if refused else row)

        out.after = recorded
        named = _named_in_connection(resp.headers.raw)
        out.raw_headers = [(k, v) for k, v in resp.headers.raw if k.lower().decode("latin-1") not in _HOP_RESPONSE | named]
        return out

    @app.post(MESSAGES)
    async def messages(request: Request):
        return await passthrough(request, MESSAGES)

    @app.post(COUNT_TOKENS)
    async def count_tokens(request: Request):
        return await passthrough(request, COUNT_TOKENS)


class RawReader:
    """The request body as bytes, read with a cap (a chunked upload has no Content-Length to check first).
    Over the cap it returns None; the refusal text comes from the limit, never from an exception."""

    def __init__(self, max_bytes: int, on_refuse):
        self.max_bytes, self.on_refuse = max_bytes, on_refuse

    async def __call__(self, request: Request) -> bytes | None:
        parts, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > self.max_bytes:
                self.on_refuse(request)
                return None
            parts.append(chunk)
        return b"".join(parts)

    def refusal(self) -> str:
        return f"request body over {self.max_bytes} bytes (limits.max_body_bytes)"
