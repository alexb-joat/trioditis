# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""HTTP layer: an OpenAI-compatible API in front of many models, and an Anthropic Messages passthrough (gate.py)."""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import functools
import itertools
import json
import logging
import math
import re
import sqlite3
import sys
import time
import zlib
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException

from trioditis_metrics import BudgetGuard, MetricsDB, Prices
from trioditis_metrics import billed as billing
from trioditis_metrics.guard import Reservation, ways_out
from trioditis_metrics.home import data_home
from trioditis_metrics.prices import undated
from trioditis_metrics.ratelimits import parse as parse_ratelimits

from . import billedfields, claudecache, gate, routedeffort, showwork
from .accounts import ACCOUNTS_EVERY_S, adapter_for
from .accounts import report as account_report
from .adopted import Layer
from .aftersend import JSONThenRun, StreamThenRun
from .badkey import BadKey, naming
from .config import Config
from .envvars import env, env_flag
from .fees import extras, search_fee, searches_once, with_extras
from .foresee import estimated_cost, look_ahead, max_output, tokens_held
from .gate import NEVER_SENT
from .hardware import ReportCache
from .httpcycle import close as close_response
from .localcheck import attempts_text, connection_hint, key_hint, missing_model_hint
from .oversee import UNREADABLE
from .plan import _count
from .privatefile import NotALog, append_log, beside, private_dir, refusal, write_private
from .router import (
    Cooldowns,
    Decision,
    Embedder,
    RoutePickerClient,
    RoutingError,
    SessionPins,
    Signals,
    _eligible,
    all_text,
    billed_reason,
    conversation,
    decide,
    estimate_tokens,
    free_reason,
    has_images,
    only_the_model,
    prompt_tokens,
    runs_elsewhere,
    stand_in,
    token_weight,
    tokens_of,
)
from .security import (
    FORWARDING_HEADERS,
    check_bearer,
    fingerprint,
    host_header_is_local,
    is_loopback,
    origin_is_local,
    router_api_key,
)
from .sentsize import sent_size, sent_weight, writes_cache
from .shadow import Shadow
from .trust import HELD_SHORT

_CLIENT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")


def client_of(headers) -> str | None:
    """The calling tool's name, for usage per tool: X-Trioditis-Client if set, else the first
    User-Agent product ("ninshubur/0.1 (+https://…)" -> "ninshubur"). A name, never more of the header."""
    raw = headers.get("x-trioditis-client") or (headers.get("user-agent") or "").split(" ")[0].split("/")[0]
    name = raw.strip().lower()
    return name if _CLIENT_NAME.fullmatch(name) else None


# A 429 without Retry-After still moves that provider to the back of the line for this long.
DEFAULT_COOLDOWN_S = 15

# A provider that refuses its key (401, 403) or wants payment (402) can't answer this request,
# but the next model can: a wrong cloud key must not stop the local fallback.
KEY_REFUSED = {401, 402, 403}
# Upstream failures worth trying the next model for.
# 520 to 524: Cloudflare in front of a provider that is down or too slow. 529: Anthropic's "overloaded".
RETRYABLE = {404, 408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529} | KEY_REFUSED

# An answer that is read whole before it is passed on is held in memory several times over, so it has a limit,
# counted unpacked. A live stream is passed on as it comes and has none.
MAX_ANSWER_BYTES = 64 * 1024 * 1024
# What providers are asked for. httpx unpacks one piece read from the network at a time: with gzip or deflate that is
# about 70 MB at the very worst, with two packings on top of each other or with br and zstd it has no useful bound.
ACCEPT_ENCODING = "gzip, deflate"


class AnswerTooLarge(httpx.HTTPError):
    """Handled like a body that broke off: the next model is tried."""


class AnswerPacking(httpx.HTTPError):
    """An answer packed in a way that was not asked for, which is not unpacked."""


def _packed_too_deep(headers) -> bool:
    packed = [e for e in (e.strip() for e in headers.get("content-encoding", "").lower().split(","))
              if e not in ("", "identity")]
    return len(packed) > 1 or any(e in ("br", "zstd") for e in packed)


async def _read_answer(resp: httpx.Response) -> bytes:
    """`resp.aread()` with a limit."""
    if _packed_too_deep(resp.headers):
        raise AnswerPacking("content-encoding that was not asked for")
    if not hasattr(resp, "_content"):
        parts, size = [], 0
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > MAX_ANSWER_BYTES:
                raise AnswerTooLarge(f"answer over {MAX_ANSWER_BYTES} bytes")
            parts.append(chunk)
        resp._content = b"".join(parts)  # as aread() does, so that resp.content works
    if len(resp.content) > MAX_ANSWER_BYTES:
        raise AnswerTooLarge(f"answer over {MAX_ANSWER_BYTES} bytes")
    return resp.content


# The status a call is logged with when its client left before any model answered (nginx's number for it).
CLIENT_LEFT = 499

DEFAULT_HARDWARE_FILE = data_home() / "hardware.json"
DEFAULT_ACCOUNTS_FILE = data_home() / "accounts.json"
# /v1/accounts serves a reading younger than this instead of asking the providers' account APIs again.
ACCOUNTS_FRESH_S = 60
HARDWARE_EVERY_S = 600


class _NotJSONNumber(ValueError):
    pass


# Python's json reads NaN and Infinity, and a literal such as 1e400 as inf. Standard JSON has none of them, and httpx
# refuses to send them on, so a body carrying one would end in a 500 at the upstream call. Refused when read instead.
def _not_json_number(name: str):
    raise _NotJSONNumber(name)


def _finite_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise _NotJSONNumber(text[:40])
    return value


# Python's json gives up with a RecursionError on deeply nested arrays and objects: about 1,000 levels on 3.11 (where a
# body a few levels under that still parses, then fails when it is encoded again for the provider), far more on 3.14.
TOO_DEEP = "body is JSON nested too deeply to read"


def _error(status: int, message: str, etype: str = "router_error") -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": etype}}, status_code=status)


DECISION_LOG_MAX = 50 * 1024 * 1024   # rotated once at this size: decisions.jsonl.1 keeps the previous file
SECURITY_LOG_MAX = 5 * 1024 * 1024    # refusals can be spammed by anything that reaches the port: a smaller cap


def _own_address(request: Request) -> str:
    """This router's address as the client reached it (its Host header, so a port Docker maps is right too), or the
    socket's own when that header is not a plain host and port."""
    host = request.headers.get("host", "")
    if not re.fullmatch(r"(?:[A-Za-z0-9.-]{1,253}|\[[0-9a-fA-F:]{2,45}\])(?::[0-9]{1,5})?", host):
        name, port = request.scope.get("server") or ("127.0.0.1", 8787)
        if port is None:  # a Unix socket has no port
            name, port = "127.0.0.1", 8787
        host = f"[{name}]:{port}" if ":" in name else f"{name}:{port}"
    return f"{request.url.scheme}://{host}"


def _append_private(path: Path, line: str, max_bytes: int) -> None:
    """Append a line to a JSONL log (owner-only), moving the file to <name>.1 once it passes max_bytes.
    One backup only: the disk use is bounded at about twice the cap. Lunete's tail copes with the rename."""
    append_log(path, line, max_bytes)


def _what_to_do(err: Exception) -> str:
    """The advice after a failed log write; NotALog carries its own."""
    return "" if isinstance(err, NotALog) else ". Free disk space or fix the folder's permissions"


class _Guard:
    """Checks every HTTP request before the app sees it and marks every response nosniff and no-store.

    Plain ASGI rather than @app.middleware("http"): Starlette's BaseHTTPMiddleware cancels a task per request
    that waits for the client to disconnect, and its CancelledError left a reference cycle of about 60 objects
    per request that only the garbage collector frees (the 29 Nov load test: +3.2 KB per request, linear)."""

    def __init__(self, app, refusal):
        self.app, self.refusal = app, refusal

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def marked(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Cache-Control"] = "no-store"
            await send(message)

        refused = self.refusal(Request(scope))
        await (refused or self.app)(scope, receive, marked)


class _ClientLeft:
    """Whether the client of a request has closed its connection. The server says so only to a receive() that waits for
    it, so one waits from the end of the body until the answer is ready (a response listens for itself)."""

    def __init__(self, request: Request):
        self._receive, self._wait = request.receive, None

    def watch(self) -> None:
        self._wait = asyncio.create_task(_disconnected(self._receive))

    def __call__(self) -> bool:
        w = self._wait
        return w is not None and w.done() and not w.cancelled() and w.exception() is None

    def stop(self) -> None:
        if self._wait is not None:
            self._wait.cancel()
            self._wait = None  # else the cancelled task and its traceback hold each other until a garbage collection


async def _disconnected(receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class DecisionLog:
    """Append-only JSONL of routing decisions. Metadata only unless opted in."""

    def __init__(self, path: str | None, log_prompts: bool, max_bytes: int = DECISION_LOG_MAX, echo=None):
        self.path = Path(path) if path else None
        self.log_prompts = log_prompts
        self.max_bytes = max_bytes
        self.echo = echo  # called with each record: `serve` prints it as one line (showwork.py), log file or not
        self.failing = False  # the last write failed: warned once, quiet until it works again
        if self.path and not refusal(self.path, content=False):  # no folder either where no log may go
            private_dir(self.path.parent)
            if not self.path.exists():
                self.path.touch(mode=0o600)

    def write(self, record: dict) -> bool:
        """False when the line could not be written. Never raises: the answer, often a paid one, still goes
        out (metrics.db, written separately, warns on its own if it fails too)."""
        if self.echo:
            try:
                self.echo(record)
            except Exception:  # noqa: BLE001, S110 (a line on the console is never worth a failed answer)
                pass
        if not self.path:
            return True
        try:
            _append_private(self.path, json.dumps(record, ensure_ascii=False), self.max_bytes)
        except (OSError, TypeError, ValueError) as err:
            if not self.failing:
                with contextlib.suppress(OSError, ValueError):  # stderr can be on the same full disk
                    print(f"warning: could not write the decision log {self.path} ({type(err).__name__}: {err}); "
                          f"answers still go out, but these calls are missing from it{_what_to_do(err)}",
                          file=sys.stderr)
            self.failing = True
            return False
        if self.failing:
            print(f"the decision log {self.path} is written again", file=sys.stderr)
        self.failing = False
        return True


class SecurityLog:
    """Refused requests, next to the decision log (logs/security.jsonl). Lunete turns
    these into alerts. Method, path, client address and reason only: never keys or bodies."""

    def __init__(self, decisions_path: str | None, max_bytes: int = SECURITY_LOG_MAX):
        self.path = beside(decisions_path, "security.jsonl") if decisions_path else None
        self.max_bytes = max_bytes
        self.failing = False  # warned once, quiet until a write works again

    def write(self, request: Request, reason: str) -> None:
        if not self.path:
            return
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "method": request.method,
               "path": request.url.path[:200], "client": request.client.host if request.client else None,
               "reason": reason}
        try:
            _append_private(self.path, json.dumps(rec), self.max_bytes)
        except OSError as err:
            if not self.failing:
                print(f"warning: could not write the security log {self.path} ({type(err).__name__}: {err}); "
                      f"requests are still refused, but Lunete gets no alert for them{_what_to_do(err)}",
                      file=sys.stderr)
            self.failing = True
            return
        if self.failing:
            print(f"the security log {self.path} is written again", file=sys.stderr)
        self.failing = False


def create_app(cfg: Config, transport: httpx.AsyncBaseTransport | None = None,
               metrics: MetricsDB | None = None, budget: BudgetGuard | None = None,
               prices: Prices | None = None, hardware_file: Path | None = None,
               accounts_file: Path | None = None, show_work: bool = False) -> FastAPI:
    """`show_work`: print one line per chat request to stdout (route, model, where it ran; `trioditis serve` turns
    it on unless --quiet)."""
    def new_client(trust_env: bool) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(cfg.limits.upstream_timeout_s, connect=10.0),
            follow_redirects=False,  # never let an upstream bounce us elsewhere
            trust_env=trust_env,
            headers={"Accept-Encoding": ACCEPT_ENCODING},
            # One client serves every caller, so a provider's cookies are not kept and sent on with the next request.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        )

    # Two clients. Cloud calls obey HTTP_PROXY and friends: on a network that needs a proxy they
    # have no other way out. Calls to `local: true` providers never do: a proxy variable would
    # hand the proxy the very prompts the privacy check kept on this machine.
    client = new_client(trust_env=True)
    local_client = new_client(trust_env=False)
    embedder = Embedder(cfg, local_client) if cfg.embeddings else None  # local only (config checks)
    picker = RoutePickerClient(cfg, local_client) if cfg.route_picker else None  # local only (config checks)
    adopted = Layer(cfg)  # cfg itself unless `reinforce:` is on and the loop has adopted a routing value
    pins = SessionPins(cfg.limits.session_ttl_s)
    # Which effort levels each model accepts (facts file), read once
    effort_levels = routedeffort.load_levels(cfg.facts)
    # Levels asked for while serving: a local Ollama's own answer, and OpenRouter's model list when turned on
    effort_lookups = routedeffort.Lookups(local_client, client, openrouter=cfg.effort.openrouter_levels)
    cooldowns = Cooldowns()
    log = DecisionLog(cfg.logging.path, cfg.logging.log_prompts,
                      echo=(lambda rec: showwork.say(showwork.line(rec))) if show_work else None)
    one_line = showwork.OneLinePerRequest() if show_work else None
    access = logging.getLogger("uvicorn.access")
    for old in [f for f in access.filters if isinstance(f, showwork.OneLinePerRequest)]:
        access.removeFilter(old)  # one per process: an app built again (tests, a reload) replaces the last one's
    if one_line:
        access.addFilter(one_line)
    security = SecurityLog(cfg.logging.path)
    metrics = metrics or MetricsDB()  # one per process; metrics.db in the data folder by default
    budget = budget or BudgetGuard(metrics)
    budget.providers = (*cfg.providers, "anthropic")  # "anthropic": the passthrough's calls
    budget.hold = cfg.money_hold  # cloud calls wait while the user has not said which data to go on with
    prices = prices or Prices()
    prices.table()  # read now, so that a mistake saved before the first call finds good prices to go on with
    signals = Signals(prices=prices, latency=_latency_cache(metrics), cooldowns=cooldowns)

    hw_cache = ReportCache()  # hardware once per process; installed models every 60 s
    hardware_file = hardware_file or DEFAULT_HARDWARE_FILE

    async def publish_hardware():
        """Keep hardware.json in the data folder current so Lunete can show local-model
        suggestions without needing this router's API key."""
        while True:
            try:
                rep = await hw_cache.get(cfg, local_client)
                write_private(hardware_file, json.dumps({**rep, "generated_at": time.time()}))
            except Exception:  # noqa: S110 -- best-effort: a report must never take the router down; the next round retries
                pass
            await asyncio.sleep(HARDWARE_EVERY_S)

    accounts_file = accounts_file or DEFAULT_ACCOUNTS_FILE
    accounts: dict = {"providers": {}, "generated_at": 0.0}

    async def refresh_accounts() -> dict:
        accounts["providers"] = await account_report(cfg, client)
        accounts["generated_at"] = time.time()
        write_private(accounts_file, json.dumps(accounts))
        return accounts

    async def publish_accounts():
        """Balances and spend from each provider's own account API, for Lunete. Only runs
        when a cloud provider with an adapter and a key is configured; never affects routing."""
        if not any(not p.local and p.available() and adapter_for(p) for p in cfg.providers.values()):
            return
        while True:
            try:
                await refresh_accounts()
            except Exception:  # noqa: S110 -- best-effort, as above: the provider may be down; the next round retries
                pass
            await asyncio.sleep(ACCOUNTS_EVERY_S)

    @asynccontextmanager
    async def lifespan(_app):
        tasks = [asyncio.create_task(publish_hardware()), asyncio.create_task(publish_accounts())]
        yield
        for t in tasks:
            t.cancel()
        await client.aclose()
        await local_client.aclose()

    # No interactive docs / schema endpoints: less surface, nothing to fingerprint.
    app = FastAPI(title="trioditis", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.cfg = cfg

    def refusal(request: Request) -> JSONResponse | None:
        """Why the router won't answer this request (a response to send instead), or None to answer it."""
        key = router_api_key()
        if not key:
            # Without a key the router answers anyone who can reach 127.0.0.1, and a web page
            # open in the browser can: by DNS rebinding (a Host that isn't ours) or a plain
            # cross-site POST (a foreign Origin). Refuse both. With a key set, a page cannot
            # send it, so the key is the defence and remote UIs keep working.
            # The Host header alone proves nothing outside a browser, so the caller's address is checked too:
            # without a key only this computer is answered, however the server was started (uvicorn --factory
            # skips the bind check) and whatever Host a proxy in front writes.
            peer = request.client.host if request.client else None
            if peer is not None and not is_loopback(peer):
                security.write(request, f"caller {peer[:60]} is not this computer")
                return _error(403, "forbidden: without TRIODITIS_API_KEY the router answers only this computer",
                              "auth_error")
            via = next((h for h in FORWARDING_HEADERS if h in request.headers), None)
            if via:
                security.write(request, f"forwarded by a proxy ({via})")
                return _error(403, f"forbidden: a proxy forwarded this request ({via}); set TRIODITIS_API_KEY "
                                   "before putting the router behind one", "auth_error")
            host = request.headers.get("host")
            if not host_header_is_local(host):
                security.write(request, f"foreign host {str(host)[:100]!r}")
                return _error(403, "forbidden host", "auth_error")
            origin = request.headers.get("origin")
            if origin is not None and not origin_is_local(origin):
                security.write(request, f"foreign origin {origin[:100]!r}")
                return _error(403, "forbidden origin", "auth_error")
            # A GET from <img> or <script> on another site carries no Origin, but the browser marks it cross-site.
            if request.headers.get("sec-fetch-site") == "cross-site":
                security.write(request, "cross-site request (Sec-Fetch-Site)")
                return _error(403, "forbidden: a page on another site sent this request", "auth_error")
        elif request.url.path in gate.PATHS:
            if not gate.key_ok(request.headers, key):  # Authorization there is Anthropic's credential, not ours
                if request.headers.get(gate.ROUTER_KEY_HEADER):
                    security.write(request, f"wrong router key ({gate.ROUTER_KEY_HEADER})")
                    return gate.router_key_refusal(
                        f"wrong router key in {gate.ROUTER_KEY_HEADER}: if TRIODITIS_API_KEY was changed, "
                        "restart Claude Code so it sends the new one (ANTHROPIC_CUSTOM_HEADERS)")
                security.write(request, f"missing router key ({gate.ROUTER_KEY_HEADER})")
                return gate.router_key_refusal(
                    f"missing router key: send it in {gate.ROUTER_KEY_HEADER} "
                    "(ANTHROPIC_CUSTOM_HEADERS=\"X-Trioditis-Key: <key>\")")
        elif request.url.path != "/health" and not check_bearer(request.headers.get("authorization"), key):
            security.write(request, "invalid or missing API key")
            return _error(401, "invalid or missing API key: send the router's own key, TRIODITIS_API_KEY in its .env, "
                               "as the client's API key", "auth_error")
        if request.method == "POST":
            # On the Messages gate the client reads Anthropic's error shape (and x-should-retry), not ours.
            on_gate = request.url.path in gate.PATHS
            ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                security.write(request, f"content type {ctype[:60]!r}")
                if on_gate:
                    return gate.anthropic_error(415, "Content-Type must be application/json", "invalid_request_error")
                return _error(415, "Content-Type must be application/json")
            length = request.headers.get("content-length")
            if length and (not length.isdigit() or int(length) > cfg.limits.max_body_bytes):
                security.write(request, f"body too large (declared {length[:20]} bytes)")
                if on_gate:
                    return gate.anthropic_error(413, "request body too large", "request_too_large")
                return _error(413, "request body too large")
        return None

    app.add_middleware(_Guard, refusal=refusal)

    @app.exception_handler(HTTPException)
    async def wrong_address(request: Request, e: HTTPException) -> JSONResponse:
        """A path or method the router doesn't have, most often a client whose base URL lacks /v1."""
        if e.status_code not in (404, 405):
            return _error(e.status_code, str(e.detail))
        base = f"{_own_address(request)}/v1"
        chats = "Chats go to POST /v1/chat/completions; GET /v1/models lists the models"
        if request.method in ("GET", "HEAD") and request.url.path in ("/", "/v1", "/v1/"):  # opened in a browser
            answer = _error(e.status_code, f"Trioditis is running. This address is for programs, not for a browser: give it "
                                           f"to your chat app or editor as the base URL, {base}. {chats}")
        else:
            answer = _error(e.status_code, f"nothing answers {request.method} {request.url.path[:100]} here. To fix: give "
                                           f"the client this router's base URL with /v1 at the end, {base}. {chats}")
        answer.headers.update(e.headers or {})  # a 405 names the methods that work (Allow)
        return answer

    async def read_json(request: Request) -> dict:
        # Streamed with a cap: a chunked upload has no Content-Length to check up front, and
        # request.body() would hold the whole thing in memory before looking at its size.
        parts, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > cfg.limits.max_body_bytes:
                security.write(request, "body too large (streamed past the limit)")
                raise RoutingError(413, "request body too large")
            parts.append(chunk)
        raw = b"".join(parts)
        try:
            body = json.loads(raw, parse_constant=_not_json_number, parse_float=_finite_float)
            if _MAYBE_HALF.search(raw):
                text = json.dumps(body, ensure_ascii=False)
                if _HALF.search(text):
                    body = json.loads(_HALF.sub("\ufffd", text))
        except _NotJSONNumber as e:
            raise RoutingError(400, f"body must be JSON: {e} is not a JSON number") from None
        except RecursionError:
            raise RoutingError(400, TOO_DEEP) from None
        except ValueError:
            raise RoutingError(400, "body must be JSON") from None
        if not isinstance(body, dict):
            raise RoutingError(400, "body must be a JSON object")
        return body

    def session_of(request: Request, body: dict) -> str | None:
        sid = request.headers.get("x-session-id") or body.get("user")
        return str(sid)[:200] if sid else None

    @app.get("/health")
    async def health():
        out = {"status": "ok", "anthropic_gate": True}  # claude-t routes only to a router that has the gate
        if adopted.current().effort.claude_code == "apply" or shadow.pins.rewrites:
            # effort.claude_code: apply: sessions pinned and requests rewritten since the router started
            out["effort_apply"] = {"pins": shadow.pins.pinned, "rewrites": shadow.pins.rewrites}
        return out

    @app.get("/v1/models")
    async def list_models():
        now = int(time.time())
        data = [{"id": "auto", "object": "model", "created": now, "owned_by": "trioditis"}]
        data += [
            {"id": f"route/{r}", "object": "model", "created": now, "owned_by": "trioditis"}
            for r in cfg.routes
        ]
        data += [
            {"id": m, "object": "model", "created": now, "owned_by": cfg.models[m].provider}
            for m in cfg.models
            if cfg.provider_of(m).available()
        ]
        return {"object": "list", "data": data}

    accounts_lock = asyncio.Lock()

    @app.get("/v1/accounts")
    async def accounts_view():
        """Each cloud provider's own view of your account (balance, spend), read within the last minute."""
        async with accounts_lock:  # callers at the same moment share one reading
            if time.time() - accounts["generated_at"] < ACCOUNTS_FRESH_S:
                return accounts
            try:
                return await refresh_accounts()
            except Exception:
                return accounts

    @app.get("/v1/hardware")
    async def hardware():
        """Hardware + local-model suggestions. Only local providers are queried."""
        return await hw_cache.get(cfg, local_client)

    @app.post("/v1/route")
    async def explain(request: Request):
        """Dry run: show which model would answer now and why, spending caps included. Calls no answering model (a
        configured route picker, always local, is asked, so the dry run shows the route a real request gets)."""
        try:
            body = await read_json(request)
            d = await decide(adopted.current(), body, embedder=embedder, pins=None, signals=signals,
                             session_id=None, picker=picker, client=local_client)
            await look_ahead(cfg, d, body, budget, prices)
        except RoutingError as e:
            return _error(e.status, e.message)
        except RecursionError:  # read, but too deep to write back, which the size estimate does with the tools
            return _error(400, TOO_DEEP)
        return d.as_dict()

    shadow = Shadow(cfg.logging.path, adopted.current, embedder, picker, _append_private, effort_levels)
    app.state.shadow = shadow
    def passthrough_cost(model: str | None, usage: dict) -> float | None:
        # Anthropic answers with its own model id; prices.json is keyed by the names in config.yaml.
        ids = {model, undated(model or "")}
        names = [n for n, m in cfg.models.items() if m.upstream_id in ids and not cfg.providers[m.provider].local]
        return prices.cost_by_any_name(model, names, usage, budget.caps.assume_unpriced_usd)

    def passthrough_estimate(raw: bytes) -> tuple[str, dict]:
        """The model and the tokens of a Messages call, for one whose answer broke off before it said them."""
        try:
            body = raw
            if raw[:2] == b"\x1f\x8b":  # packed with gzip: unpacked no further than a body may be long
                body = zlib.decompressobj(wbits=31).decompress(raw, cfg.limits.max_body_bytes)
            sent = json.loads(body)
        except (*UNREADABLE, ValueError, zlib.error):  # packed some other way, say: its size is all there is to go by
            sent = {}
        if not isinstance(sent, dict):
            sent = {}
        size = sent_weight([sent.get("system"), sent.get("messages"), sent.get("tools")])
        tokens_in = size.tokens("claude") if sent else len(raw)  # a packed byte holds a few characters
        return str(sent.get("model")), _at_speed({
            "prompt_tokens": tokens_in, "completion_tokens": max_output(sent) or budget.caps.assume_output_tokens,
            "searches": extras(sent, "")["searches"]}, sent)  # it may have searched all it was allowed to

    gate.mount(app, client=client, metrics=metrics, price=passthrough_cost, router_key=router_api_key, caller=client_of,
               estimate=passthrough_estimate, say_state=_say_metrics_state,
               new_tail=_Tail, on_message=shadow.offer, rewrite=shadow.rewrite,
               read_raw=gate.RawReader(cfg.limits.max_body_bytes,
                                       lambda r: security.write(r, "body too large (streamed past the limit)")))

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        left = _ClientLeft(request)
        try:
            return await answer_chat(request, left)
        finally:
            left.stop()

    async def answer_chat(request: Request, left: _ClientLeft):
        started = time.monotonic()
        body, sid = None, None
        caller = client_of(request.headers)  # the calling tool, for usage per tool
        if one_line:
            one_line.mark(request.scope.get("client"))
        deadline = started + cfg.limits.total_timeout_s  # the whole wait: routing and fallbacks included
        try:
            body = await read_json(request)
            left.watch()
            sid = session_of(request, body)
            d = await decide(adopted.current(), body, embedder=embedder, pins=pins, session_id=sid,
                             signals=signals, picker=picker, client=local_client, deadline=deadline,
                             left=left)
        except RoutingError as e:
            _log_refusal(log, e, body, started, sid, caller)  # "one line per chat request", refusals too
            return _error(e.status, e.message)
        except RecursionError:  # read, but too deep to write back, which the size estimate does with the tools
            _log_refusal(log, RoutingError(400, TOO_DEEP), body, started, sid, caller)
            return _error(400, TOO_DEEP)

        stream = bool(body.get("stream"))
        attempts: list[dict] = []
        blocked: str | None = None  # the first budget refusal: decides the answer if nothing else can serve
        caps = budget.caps  # read once per request: the same caps for every candidate
        size = sent_size(body)
        tokens_out = tokens_held(body, caps)
        marked, hour = bool(claudecache.client_marks(body)), claudecache.kept_an_hour(body)  # they write to the cache
        # Set when a wait times out. The clock alone can't say so: asyncio fires a timer up to one clock tick early
        # (about 15.6 ms on Windows), so just after a timeout the deadline can still look a few ms away. That goes for
        # a wait that timed out while routing too: less than a tick left is nothing left.
        used_up = deadline - time.monotonic() < CLOCK_TICK_S

        def client_left() -> JSONResponse:
            _log(log, metrics, prices, d, body, None, CLIENT_LEFT, attempts, started, sid, caller, error="client_left",
                 cancelled=True)
            return _error(CLIENT_LEFT, "the client left before a model answered", "client_left")

        billed: set[str] = set()  # models a local server runs elsewhere: cloud calls for the caps and the records
        queue, standing_in = list(d.candidates), None
        for model in queue:  # it grows by one when a stand-in is found (below)
            m = cfg.models[model]
            prov = cfg.providers[m.provider]
            if used_up or deadline - time.monotonic() <= 0:  # the rest are not tried: the client has waited long enough
                attempts.append({"model": model, "error": "total_timeout"})
                continue
            held = None  # this call's reservation against the caps, released once its cost is recorded
            estimate = None  # this call's estimated cost: charged if the provider reports no usage
            why = await d.where.billed(model)
            if deadline - time.monotonic() < CLOCK_TICK_S:  # that question can use the wait up as well
                used_up = True
                attempts.append({"model": model, "error": "total_timeout"})
                continue
            if why:
                billed.add(model)
                counted = billed_reason(model, why, prices)
                if counted not in d.reasons:  # else the cost order has said it already
                    d.reasons.append(counted)
            local = prov.local and not why
            cache_mark = claudecache.mark_for(body, prov, m)
            tokens_in, writes = size.tokens(m.upstream_id, m.held_window), bool(cache_mark) or marked or writes_cache(m.upstream_id)
            tier = None if local else billedfields.asked_tier(body, prov.base_url)
            if not local:
                if (free := free_reason(model, m.upstream_id, prices)) and free not in d.reasons:
                    d.reasons.append(free)
                estimate = estimated_cost(prices, model, tokens_in, tokens_out, writes,
                                          body.get("speed") == "fast", hour, **extras(body, m.upstream_id))
                refused, unsure = billedfields.unpriced(prices, caps, model, tier, body, tokens_in)
                if unsure and unsure not in d.reasons:
                    d.reasons.append(unsure)
                if tier:  # the dearer tier's price is held, and without one the call is not made under a cap
                    if refused:
                        blocked = blocked or refused
                        attempts.append({"model": model, "error": "budget_blocked", "reason": refused})
                        continue
                    tiered = billing.estimate(prices, model, tier, tokens_in, tokens_out,
                                              write=tokens_in if writes else 0, write_1h=tokens_in if hour else 0)
                    tiered = with_extras(tiered, extras(body, m.upstream_id))
                    if estimate is not None and tiered is not None:  # fast mode and a tier: the dearer is held
                        estimate = max(estimate, tiered)
                held, reason = (None, prices.problem) if prices.problem else budget.reserve(
                    m.provider, caps.assume_unpriced_usd if estimate is None else estimate, caps)
                if reason:
                    blocked = blocked or reason
                    attempts.append({"model": model, "error": "budget_blocked", "reason": reason})
                    continue
                held.unpriced = estimate is None or bool(unsure)
            handed_off = False  # a routed answer releases its reservation itself, once it is sent
            try:
                route_effort = _route_effort(adopted.current(), d.route)
                asked = None
                if not m.efforts:  # the model's own list in config.yaml comes first: nothing to ask
                    try:  # inside the request's whole wait, like the call to the model itself
                        asked = await _within(effort_lookups.ask(
                            body, explicit=d.route == "explicit", route_effort=route_effort, mode=cfg.effort.routed,
                            local=prov.local, base_url=prov.base_url, api_key=prov.api_key(),
                            model_id=m.upstream_id), deadline)
                    except TotalTimeout:
                        used_up = True
                        attempts.append({"model": model, "error": "total_timeout"})
                        continue
                upstream_body, effort_note = routedeffort.for_candidate(
                    body, explicit=d.route == "explicit", route_effort=route_effort,
                    mode=cfg.effort.routed, ceiling=cfg.effort.ceiling, upstream_id=m.upstream_id,
                    base_url=prov.base_url, levels=effort_levels, asked=asked, stated=m.efforts)
                if effort_note:
                    d.efforts[model] = effort_note
                upstream_body, dropped = only_the_model(upstream_body)
                upstream_body["model"] = m.upstream_id
                upstream_body.pop("user", None)  # don't forward session ids upstream
                if cache_mark:
                    upstream_body["cache_control"] = cache_mark
                if stream and prov.stream_usage:  # usage comes in the last event; without it a priced call counts $0
                    upstream_body["stream_options"] = {**(upstream_body.get("stream_options") or {}), "include_usage": True}
                # Only our own headers go upstream: the client's Authorization (our
                # router key) must never be forwarded to a provider.
                headers = {"Content-Type": "application/json"}
                if prov.api_key():
                    headers["Authorization"] = f"Bearer {prov.api_key()}"
                url = f"{prov.base_url}/chat/completions"
                upstream = local_client if prov.local else client
                try:
                    with naming(prov.api_key_env):
                        req = upstream.build_request("POST", url, json=upstream_body, headers=headers)
                except BadKey:
                    attempts.append({"model": model, "error": "bad_key"})  # key_hint names its variable
                    continue
                except RecursionError:  # read, but too deep to write back (TOO_DEEP); the same for every model
                    refusal = RoutingError(400, TOO_DEEP, route=d.route, reasons=d.reasons, sensitive=d.sensitive)
                    _log_refusal(log, refusal, body, started, sid, caller)  # its one line, as the handler promised
                    return _error(400, TOO_DEEP)
                if left():  # nobody waits for the answer: no model is asked for it, a paid one least of all
                    return client_left()
                if standing_in and model == queue[-1]:
                    d.reasons.append(standing_in)
                if held is not None:  # on disk before it leaves: a call cut off from here on is still counted
                    failing_before = metrics.write_error
                    try:
                        held.row = metrics.open_call(
                            {"route": d.route, "model": model, "provider": m.provider, "local": False,
                             "cost": estimate, "estimated": estimate is not None, "unpriced": held.unpriced,
                             "sensitive": d.sensitive, "client": caller,
                             "session_fp": fingerprint(sid, kind="session") if sid else None})
                    except sqlite3.Error:
                        reason = budget.uncounted()
                        blocked = blocked or reason
                        attempts.append({"model": model, "error": "budget_blocked", "reason": reason})
                        continue
                    finally:
                        _say_metrics_state(metrics, failing_before)

                def lost_after_sending(error, _model=model, _prov=m.provider, _held=held, _estimate=estimate):
                    """Sent, and no telling what became of it: the estimate stays, in a row of its own."""
                    attempt = {"model": _model, "error": error}
                    attempts.append(attempt)
                    if _held is not None:
                        _count_lost(metrics, prices, d, attempt, _prov, None, _estimate, started, sid, caller, _held)

                try:
                    with naming(prov.api_key_env):
                        resp = await _within(upstream.send(req, stream=True), deadline)
                except BadKey:
                    _no_work(metrics, held)
                    attempts.append({"model": model, "error": "bad_key"})
                    continue
                except TotalTimeout:
                    used_up = True
                    lost_after_sending("total_timeout")
                    continue
                except NEVER_SENT as e:
                    _no_work(metrics, held)
                    attempts.append({"model": model, "error": type(e).__name__})
                    continue
                except httpx.HTTPError as e:
                    lost_after_sending(type(e).__name__)
                    continue
                if resp.status_code in (400, 422) and stream and "stream_options" in upstream_body:
                    try:
                        detail = await _within(_read_answer(resp), deadline)
                    except (TotalTimeout, httpx.HTTPError) as e:  # broke off or stalled: on to the next model
                        _no_work(metrics, held)  # the status already said it was refused
                        used_up = used_up or isinstance(e, TotalTimeout)
                        attempts.append({"model": model, "error": "total_timeout" if used_up else type(e).__name__})
                        continue
                    finally:
                        await close_response(resp)
                    if b"stream_options" in detail:  # a provider that doesn't know the option: once more without it
                        upstream_body.pop("stream_options", None)
                        if left():
                            _no_work(metrics, held)
                            attempts.append({"model": model, "status": resp.status_code})
                            return client_left()
                        try:
                            req = upstream.build_request("POST", url, json=upstream_body, headers=headers)
                            resp = await _within(upstream.send(req, stream=True), deadline)
                        except TotalTimeout:
                            used_up = True
                            lost_after_sending("total_timeout")
                            continue
                        except NEVER_SENT as e:
                            _no_work(metrics, held)
                            attempts.append({"model": model, "error": type(e).__name__})
                            continue
                        except httpx.HTTPError as e:
                            lost_after_sending(type(e).__name__)
                            continue
                    else:  # refused for another reason: the client's problem, passed through as for a non-stream call
                        _remember_limits(metrics, m.provider, resp.headers, cooldowns)
                        _log(log, metrics, prices, d, body, model, resp.status_code, attempts, started, sid, caller, local=local,
                             usage=_usage_from_json(detail), provider=m.provider, held=held,
                             upstream=m.upstream_id)
                        detail = _without_keys(detail, _configured_keys(cfg))
                        return _passthrough(resp, detail, {"X-Trioditis-Route": d.route, "X-Trioditis-Model": model,
                                                           "X-Trioditis-Upstream-Model": _header_text(m.upstream_id),
                                                           **({"X-Trioditis-Dropped": ", ".join(dropped)}
                                                              if dropped else {})})
                _remember_limits(metrics, m.provider, resp.headers, cooldowns)

                if 300 <= resp.status_code < 400:  # never followed: it could take the key and the prompt anywhere
                    _no_work(metrics, held)
                    attempts.append({"model": model, "status": resp.status_code, "error": "redirect"})
                    await close_response(resp)
                    continue

                if resp.status_code in RETRYABLE:
                    attempt = {"model": model, "status": resp.status_code}
                    if resp.status_code in (429, 503) and (wait := _retry_after(resp.headers)) is not None:
                        attempt["retry_after"] = wait
                    if resp.status_code == 429:  # tried last by the next requests until the wait is over
                        cooldowns.wait(m.provider, seconds=attempt.get("retry_after") or DEFAULT_COOLDOWN_S)
                    elif "retry_after" in attempt:
                        cooldowns.wait(m.provider, seconds=attempt["retry_after"])
                    attempts.append(attempt)
                    _no_work(metrics, held)  # an error status, 504 and 524 too: the provider says it did not serve the call
                    await close_response(resp)
                    if resp.status_code == 404 and local and len(queue) == len(d.candidates) and (
                            found := await stand_in(d, model)):
                        queue.append(found[0])  # after the route's own models, so one of those may still answer
                        standing_in = f"{found[0]} stands in {found[1]}"
                    continue

                if not stream and resp.status_code != 200:  # a body that breaks off goes on to the next model
                    try:
                        await _within(_read_answer(resp), deadline)
                    except (TotalTimeout, httpx.HTTPError) as e:
                        used_up = used_up or isinstance(e, TotalTimeout)
                        lost = "total_timeout" if isinstance(e, TotalTimeout) else type(e).__name__
                        if resp.status_code < 400:
                            lost_after_sending(lost)
                        else:
                            _no_work(metrics, held)
                            attempts.append({"model": model, "error": lost})
                        await close_response(resp)
                        continue

                together = None  # a stream sent to a request without `stream`, as the one answer it asked for
                # Nothing is sent yet, so a 200 that holds no answer can still go to the next model. A live stream has no
                # Content-Length and is not waited for; an error or a page sent in place of one has.
                if resp.status_code == 200 and (not stream or "content-length" in resp.headers
                                                or _packed_too_deep(resp.headers)):
                    whole, lost, events = b"", None, False
                    try:
                        whole = await _within(_read_answer(resp), deadline)
                    except TotalTimeout:
                        used_up = True
                        lost = "total_timeout"
                    except httpx.HTTPError as e:
                        lost = type(e).__name__
                    if lost is None:
                        events = _is_event_stream(resp.headers, whole)
                        if not _holds_answer(whole, events):
                            lost = "no_answer"
                        elif events and not stream:  # some providers stream whatever is asked
                            together = _completion_from_sse(whole)
                            if together is None:
                                lost = "no_answer"
                    if lost:
                        attempt = {"model": model, "error": lost}
                        attempts.append(attempt)
                        # A 200 says the provider did the work, so it may have been paid for. Recorded before the next
                        # model is checked against the caps.
                        if not local and not _is_web_page(resp.headers, whole):
                            used = _usage_from_sse(whole) if events else _usage_from_json(whole)
                            used = billedfields.settle(used, tier, prov.base_url)
                            _count_lost(metrics, prices, d, attempt, m.provider, _at_speed(used, body, m.upstream_id), estimate, started,
                                        sid, caller, held)
                        else:
                            _no_work(metrics, held)
                        await close_response(resp)
                        continue

                route_headers = {
                    "X-Trioditis-Route": d.route,
                    "X-Trioditis-Model": model,
                    "X-Trioditis-Upstream-Model": _header_text(m.upstream_id),  # the exact version the provider was asked for
                }
                if dropped:
                    route_headers["X-Trioditis-Dropped"] = ", ".join(dropped)
                note = (showwork.reply_note(d.route, model, m.provider, local, d.sensitive)
                        if cfg.logging.show_work_in_reply and resp.status_code < 400 else None)
                if not stream:
                    content = together or resp.content
                    await close_response(resp)
                    if note:
                        content = _note_in_json(content, note)
                    if resp.status_code >= 400:
                        content = _without_keys(content, _configured_keys(cfg))
                    answer = _passthrough(resp, content, route_headers, cls=JSONThenRun)

                    async def logged(_model=model, _status=resp.status_code, _local=local, _prov=m.provider,
                                     _held=held, _estimate=estimate, _content=content,
                                     _tier=tier,
                                     _upstream=m.upstream_id):
                        try:  # once the client has the answer (see aftersend.py)
                            _log(log, metrics, prices, d, body, _model, _status, attempts, started, sid, caller,
                                 local=_local, usage=billedfields.settle(_usage_from_json(_content), _tier,
                                                                         cfg.providers[_prov].base_url),
                                 provider=_prov,
                                 finish=_finish_from_json(_content), estimate=_estimate, held=_held,
                                 upstream=_upstream)
                        finally:
                            budget.release(_held)  # after the record: the cost moves from pending to spent, no gap

                    answer.before, answer.after = functools.partial(budget.begin, held), logged
                    budget.hand_over(held)
                    handed_off = True
                    return answer

                def done(usage, finish, broken=None, streamed=None, cancelled=False, _model=model,
                         _status=resp.status_code, _local=local, _prov=m.provider, _held=held, _estimate=estimate,
                         _marked=writes, _hour=hour, _sent=tokens_in, _tier=tier, _upstream=m.upstream_id):
                    if streamed is not None and _estimate is not None:
                        # Closed by the client or broken off by the provider: charge what was streamed, not the whole
                        # max_tokens. Without a limit in the request, `tokens_out` is only a guess at the answer's length.
                        out = streamed if max_output(body) is None else min(tokens_out, streamed)
                        write = _sent if _marked else 0
                        sent = prices.estimate(_model, _sent, out, write=write, write_1h=_sent if _hour else 0,
                                               fast=body.get("speed") == "fast", **extras(body, _upstream))
                        if sent is not None:  # else its price is gone since it began, and its estimate stands
                            _estimate = sent
                        if _tier and sent is not None:
                            tiered = billing.estimate(prices, _model, _tier, _sent, out, write=write,
                                                      write_1h=_sent if _hour else 0)
                            tiered = with_extras(tiered, extras(body, _upstream))
                            _estimate = max(_estimate, tiered or 0)
                    try:
                        # A stream that broke halfway is a failed call, whatever status it started with.
                        _log(log, metrics, prices, d, body, _model, 502 if broken else _status, attempts, started, sid,
                             caller, local=_local, usage=billedfields.settle(usage, _tier, cfg.providers[_prov].base_url),
                             provider=_prov, finish=finish, estimate=_estimate,
                             partial=streamed is not None and not finish,
                             error="stream_broken" if broken else None, cancelled=cancelled,
                             broke_off=bool(broken) and _status < 400, held=_held, upstream=_upstream)
                    finally:
                        budget.release(_held)  # after the record: the cost moves from pending to spent, no gap

                outcome: dict = {}
                relayed = _relay(resp, outcome, _configured_keys(cfg))
                answer = StreamThenRun(
                    _note_in_stream(relayed, note) if note else relayed,
                    status_code=resp.status_code,
                    media_type=_header_text(resp.headers.get("content-type", "text/event-stream")),
                    headers=route_headers,
                )

                async def ended(_resp=resp, _outcome=outcome):
                    try:
                        await close_response(_resp)  # already closed by the relay, unless the client left before it ran
                    finally:
                        done(**(_outcome or {"usage": None, "finish": None, "streamed": 0, "cancelled": True}))

                answer.before, answer.after = functools.partial(budget.begin, held), ended
                budget.hand_over(held)
                handed_off = True
                return answer
            finally:
                if not handed_off:
                    budget.release(held)

        # Every model that was tried said "too many requests": tell the client when to come back,
        # instead of a 502 it would retry at once. A batch client waits; a person sees why.
        reached = [a for a in attempts if a.get("error") != "budget_blocked"]
        if reached and all(a.get("status") == 429 for a in reached):
            # A provider that named no wait still has one: the cooldown set above (DEFAULT_COOLDOWN_S, or longer
            # when it reported a rate limit at zero). docs/compatibility.md promises Retry-After on every one.
            waits = [a["retry_after"] if "retry_after" in a
                     else _cooldown_left(cooldowns, cfg.models[a["model"]].provider) for a in reached]
            _log(log, metrics, prices, d, body, None, 429, attempts, started, sid, caller, error="rate_limited")
            resp = _error(429, f"rate-limited by every candidate model: {attempts_text(attempts)}", "rate_limited")
            if waits:
                resp.headers["Retry-After"] = str(min(waits))
            return resp
        if blocked and not any(cfg.providers[cfg.models[mn].provider].local and mn not in billed
                               for mn in d.candidates):
            _log(log, metrics, prices, d, body, None, 429, attempts, started, sid, caller, error="budget_exceeded")
            if blocked == HELD_SHORT:  # says where its ways out are shown, and no cap is what stopped it
                return _error(429, blocked, "budget_exceeded")
            if blocked.startswith("no price for service_tier"):  # says its own way out: `auto` sends the field too
                return _error(429, f"cloud call refused: {blocked}", "budget_exceeded")
            lead = "cloud calls are held" if "spend can't be counted" in blocked else "cloud budget exceeded"
            if d.route == "explicit":
                tried = f"you asked for {d.candidates[0]} by name, so no other model was tried"
                # Not `auto`: its route can have cloud models only, and is then refused for the same reason.
                # And only a model that can take this request. Whether Ollama runs it elsewhere is told by its name
                # and by what was asked for this call: a refusal asks no server first.
                here = (n for n, m in cfg.models.items() if (p := cfg.providers[m.provider]).local
                        and n not in billed and not runs_elsewhere(p, m.upstream_id, {})
                        and _eligible(cfg, n, vision=has_images(body["messages"]), tools=bool(body.get("tools")),
                                      tokens=estimate_tokens(body), local_only=False, away={}) is None)
                fix = [f"ask for {n}, a local model" for n in itertools.islice(here, 1)]
            else:
                tried, fix = f"route {d.route} has no local model that can answer", ["add one to the route"]
            fix += ways_out(blocked)  # none for a held prices file, which says itself what to correct
            return _error(429, f"{lead}: {blocked}; {tried}." + (f" To fix: {', or '.join(fix)}" if fix else ""),
                          "budget_exceeded")
        _log(log, metrics, prices, d, body, None, 502, attempts, started, sid, caller, error="upstream_error")
        hint = " ".join(h for h in (connection_hint(cfg, attempts), missing_model_hint(cfg, attempts),
                                    key_hint(cfg, attempts)) if h)
        return _error(502, f"all candidate models failed: {attempts_text(attempts)}." + (f" {hint}" if hint else ""),
                      "upstream_error")

    return app


# Half an emoji (a lone surrogate): a client cut the text in the middle of one. It can't be written as UTF-8, so no
# provider could be asked. It means nothing on its own, so it becomes the replacement character and the request goes on:
# a refusal would come back every turn while the text is in the chat's history. The first pattern is a quick look at the
# raw body (the escape, the same as bytes, or UTF-16, which has zero bytes), so few bodies are read twice.
_MAYBE_HALF = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]|\x00")
_HALF = re.compile("[\ud800-\udfff]")


# A body that starts as an event stream does: blank lines, comments and other fields, then `data:`.
_EVENTS_START = re.compile(rb"(?:\xef\xbb\xbf)?(?>(?:(?::|event:|id:|retry:)[^\r\n]*)?[\r\n])*+data:")


def _is_event_stream(headers, content: bytes) -> bool:
    """Whether a 200's body is server-sent events. A line that starts `data:` further down is not enough without the
    type: a sign-in page has one in its script."""
    if not re.search(rb"(?m)^data:", content) or _is_web_page(headers, content):
        return False
    return "event-stream" in headers.get("content-type", "") or _EVENTS_START.match(content) is not None


def _call_place(calls: dict[int, dict], part: dict) -> int:
    """Which tool call a streamed part belongs to: its `index`. Without one, a new `id` starts a new call, and a part
    without an `id` goes on with the call added to last (the last key of `calls`). An `id` can also come after its call
    began: it belongs to the last call when that one has none yet, unless both have a name."""
    if part.get("index") not in (None, ""):
        return int(part["index"])
    last = next(reversed(calls), 0)
    if not part.get("id"):
        return last
    known = next((at for at, call in calls.items() if call.get("id") == part["id"]), None)
    if known is not None:
        return known
    begun = calls.get(last)
    if begun and not begun.get("id") and not (begun["function"].get("name") and (part.get("function") or {}).get("name")):
        return last
    return max(calls, default=-1) + 1


def _completion_from_sse(content: bytes) -> bytes | None:
    """A whole stream as the one `chat.completion` that a request without `stream` asked for. None when it holds no
    whole answer: an error in it, no choices, or neither a finish_reason nor `data: [DONE]`."""
    answer: dict = {}
    choices: dict[int, dict] = {}
    done = False
    for line in _sse_lines(content):
        if not line.startswith("data:"):
            continue
        if line[5:].strip() == "[DONE]":
            done = True
            continue
        try:
            sent = json.loads(line[5:].strip())
            if sent.get("error"):
                return None  # what came before it is part of an answer, not the answer
            answer |= {k: v for k, v in sent.items() if k != "choices" and v is not None}
            for c in sent.get("choices") or []:
                choice = choices.setdefault(int(c.get("index") or 0), {"message": {"role": "assistant", "content": None},
                                                                       "finish_reason": None})
                choice["finish_reason"] = c.get("finish_reason") or choice["finish_reason"]
                message = choice["message"]
                for key, value in (c.get("delta") or {}).items():
                    if key == "tool_calls":
                        calls = message.setdefault(key, {})
                        for part in value or []:
                            at = _call_place(calls, part)
                            call = calls[at] = calls.pop(at, {"type": "function", "function": {}})  # now the last one
                            call |= {k: v for k, v in part.items() if k in ("id", "type") and v}
                            for k, v in (part.get("function") or {}).items():
                                if isinstance(v, str):
                                    call["function"][k] = call["function"].get(k, "") + v
                    elif key != "role" and isinstance(value, str):
                        message[key] = (message.get(key) or "") + value
        except (*UNREADABLE, AttributeError, OverflowError, TypeError, ValueError):
            continue
    if (not choices or any(c["finish_reason"] == "error" for c in choices.values())
            or not (done or all(c["finish_reason"] for c in choices.values()))):
        return None
    for c in choices.values():
        if "tool_calls" in c["message"]:
            c["message"]["tool_calls"] = [v for _, v in sorted(c["message"]["tool_calls"].items())]
    answer |= {"object": "chat.completion", "choices": [{"index": i, **c} for i, c in sorted(choices.items())]}
    answer.pop("error", None)  # an empty one, which some providers put in every event
    return json.dumps(answer).encode()


def _holds_answer(content: bytes, events: bool) -> bool:
    """Whether a 200's body is a chat answer, not an empty body, a web page (a wrong base_url, a sign-in page) or an
    `error` object. One that reports usage was paid for, so it goes out and is recorded whatever else it holds."""
    if events:
        return True
    try:
        payload = json.loads(content)
    except RecursionError:  # too deep to read here, which says nothing about what it is
        return True
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    choices = payload.get("choices")
    if isinstance(choices, list) and (choices or not payload.get("error")):
        return True
    return any((_clean_usage(payload.get("usage")) or {}).values())


_PAGE_TYPES = {"text/html", "application/xhtml+xml"}
_PAGE_START = re.compile(rb"(?:\xef\xbb\xbf)?(?>\s+|<!--.*?-->|<\?xml.*?\?>)*<(?:!doctype\s+html|html|head|body)\b", re.I | re.S)


def _is_web_page(headers, content: bytes) -> bool:
    """Whether a 200 without an answer is a page from a web server (a wrong base_url, a sign-in page): no model ran, so
    it cost nothing. It takes both signs, the type and a body that starts as a page. One alone can come with work that
    was paid for: a proxy's default type on a cut answer, or a page that a model wrote."""
    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
    return ctype in _PAGE_TYPES and _PAGE_START.match(content) is not None


def _header_text(text: str) -> str:
    """`text` as a header can carry it: other letters percent-encoded, because one in a model's id would end a paid call
    in a 500 after the provider has answered."""
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return quote(text, safe=" !#$&'()*+,/:;=?@[]")
    return text


def _configured_keys(cfg: Config) -> list[bytes]:
    """Every key this router holds, longest first. Under 8 characters it is a local server's stand-in ("ollama",
    "none"): cutting that word out of an error would hide what it says."""
    keys = [router_api_key(), *(k for p in cfg.providers.values() for k in (p.api_key(), p.admin_key()))]
    return sorted({k.strip().encode() for k in keys if k and len(k.strip()) >= 8}, key=len, reverse=True)


def _without_keys(data: bytes, keys: list[bytes]) -> bytes:
    """A provider's error text may repeat the key it was sent; it goes on without it."""
    for key in keys:
        data = data.replace(key, b"[key removed]")
    return data


def _passthrough(resp: httpx.Response, content: bytes, extra: dict, cls=JSONResponse) -> JSONResponse:
    try:
        return cls(json.loads(content), status_code=resp.status_code, headers=extra)
    except UNREADABLE:  # not JSON, or nested too deep to read or to write back (JSONResponse writes it here)
        text = content[:500].decode("utf-8", "replace").strip()
        payload = {"error": {"message": text or f"the upstream answered {resp.status_code} with an empty body",
                             "type": "upstream_error"}}
    return cls(payload, status_code=resp.status_code, headers=extra)


def _note_in_json(content: bytes, note: str) -> bytes:
    """`logging.show_work_in_reply`: the note added to each text answer of a chat completion. An answer that calls a
    tool, or that can't be read as JSON, goes out untouched, so an agent's tool loop never sees it."""
    try:
        payload = json.loads(content)
        choices = payload.get("choices")
    except (*UNREADABLE, AttributeError):
        return content
    changed = False
    for c in choices if isinstance(choices, list) else []:
        msg = c.get("message") if isinstance(c, dict) else None
        if (isinstance(msg, dict) and isinstance(msg.get("content"), str) and msg["content"]
                and not msg.get("tool_calls") and c.get("finish_reason") != "tool_calls"):
            msg["content"] += note
            changed = True
    try:
        return json.dumps(payload, ensure_ascii=False).encode() if changed else content
    except RecursionError:  # read, but too deep to write back
        return content


async def _note_in_stream(events, note: str):
    """The same for a stream: one more content chunk just before the chunk that ends a text answer (its
    finish_reason), so clients that stop reading at the finish still show it; text that comes in that last chunk goes
    out first. Nothing for a tool call. Complete events go on as they come; a stream that doesn't split events with a
    blank line (CRLF, or none within 64 KiB) is passed on untouched. Closes `events` when it ends early (the client
    left), so its own cleanup (usage, cost, the open upstream answer) runs then, not at garbage collection."""
    try:
        buf, done, tools = b"", False, False
        async for chunk in events:
            if done:
                yield chunk
                continue
            buf += chunk
            if b"\r\n" in buf or (b"\n\n" not in buf and len(buf) > 65536):
                done = True
                yield buf
                buf = b""
                continue
            head, sep, buf = buf.rpartition(b"\n\n")
            if not sep:
                buf = head + buf  # no complete event yet
                continue
            out = b""
            for ev in (head + sep).split(b"\n\n")[:-1]:
                if not done:
                    data = _sse_data(ev)
                    choices = data.get("choices") if isinstance(data, dict) else None
                    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                    tools = tools or bool(delta.get("tool_calls"))
                    finish = choice.get("finish_reason")
                    if ev.strip() == b"data: [DONE]" or tools or finish == "tool_calls":
                        done = True  # a tool call, or no finish_reason before the end: nothing added
                    elif finish:
                        base = {k: data[k] for k in ("id", "object", "created", "model") if k in data}
                        idx = choice.get("index", 0)
                        added, end = [], ev
                        if isinstance(delta.get("content"), str) and delta["content"]:
                            added.append({**base, "choices": [{"index": idx, "delta": delta, "finish_reason": None}]})
                            end = {**data, "choices": [{**choice, "delta": {}}, *choices[1:]]}
                        added.append({**base, "choices": [{"index": idx, "delta": {"content": note}, "finish_reason": None}]})
                        try:
                            before = b"".join(b"data: " + json.dumps(e, ensure_ascii=False).encode() + b"\n\n" for e in added)
                            if end is not ev:
                                end = b"data: " + json.dumps(end, ensure_ascii=False).encode()
                            out, ev = out + before, end
                        except RecursionError:  # read, but too deep to write back: the event goes on without the note
                            pass
                        done = True
                out += ev + b"\n\n"
            if done:  # from here on chunks pass straight through: the held half event goes first
                out, buf = out + buf, b""
            yield out
        if buf:
            yield buf
    finally:
        await events.aclose()


def _sse_data(event: bytes):
    for raw in event.split(b"\n"):
        if raw.startswith(b"data:"):
            try:
                return json.loads(raw[5:].strip())
            except UNREADABLE:
                return None
    return None


def _usage_from_json(content: bytes) -> dict | None:
    try:
        o = json.loads(content)
        u = o.get("usage")
    except (*UNREADABLE, AttributeError):
        return None
    return billedfields.read(_clean_usage(u), o)


def _clean_usage(u) -> dict | None:
    """Keep only the token counters (numbers), nothing else from the upstream. Prompt tokens read from
    a cache and written to one come in the OpenAI field, which OpenRouter fills too; Anthropic's
    OpenAI-compatible endpoint leaves it empty (it has no prompt caching), so there the count stays unknown."""
    if not isinstance(u, dict):
        return None
    out = {k: u[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
           if _count(u.get(k)) is not None}  # a negative or endless count would lower the spend or stop the write
    billedfields.thought(out)
    details = u.get("prompt_tokens_details")
    if isinstance(details, dict):
        out |= {k: details[k] for k in ("cached_tokens", "cache_write_tokens") if _count(details.get(k)) is not None}
    if out and u.get("speed") in ("fast", "standard"):  # Anthropic's word for how the call ran
        out["speed"] = u["speed"]
    if out and u.get("inference_geo") in ("us", "global"):
        out["inference_geo"] = u["inference_geo"]
    for key in ("server_tool_use", "server_tool_use_details"):  # Anthropic's name, OpenRouter's name
        if out and isinstance(u.get(key), dict) and _count(u[key].get("web_search_requests")) is not None:
            out["searches"] = u[key]["web_search_requests"]
    return out or None


def _at_speed(usage: dict | None, body: dict, upstream: str = "") -> dict | None:
    """The usage to price: at the speed and in the place the answer gives, or those asked for when it gives none,
    with its web searches at the fee of the provider of `upstream`."""
    if not usage:
        return usage
    out = dict(usage)
    if "speed" not in out and body.get("speed") == "fast":
        out["speed"] = "fast"
    if "inference_geo" not in out and body.get("inference_geo") == "us":
        out["inference_geo"] = "us"
    if "searches" not in out and (once := searches_once(body, upstream)):
        out["searches"] = once
    if out.get("searches"):
        out["search_fee"] = search_fee(upstream)
    return out


def _no_tokens(usage: dict | None) -> bool:
    return bool(usage) and usage.get("prompt_tokens") == 0 and usage.get("completion_tokens") == 0


def _clean_finish(reason) -> str | None:
    # Half an emoji can't be written as UTF-8: the call would be in no log and not in the caps.
    return reason.encode("utf-8", "replace").decode()[:20] if isinstance(reason, str) and reason else None


def _finish_from_json(content: bytes) -> str | None:
    """Why the answer ended: stop, length (cut at max_tokens), tool_calls, content_filter, ..."""
    try:
        return _clean_finish(json.loads(content)["choices"][0].get("finish_reason"))
    except (*UNREADABLE, KeyError, IndexError, TypeError, AttributeError):
        return None


TAIL_BYTES = 16384
TAIL_EVENT_MAX = 16 * 1024 * 1024


class _Tail:
    """The end of a stream, for its finish reason and usage: the last TAIL_BYTES, and the whole of the line they start
    in, so a long last event can still be read. Only a line over TAIL_EVENT_MAX is kept in part.

    It also adds up the answer text of the whole stream, line by line as the lines end, so that one that is closed or
    breaks off counts all of its text whatever it ended with."""

    def __init__(self):
        self.data = bytearray()
        self._searched = 0  # no line ends before this place, so a long line is searched once
        self._size = 0  # bytes of the whole stream
        self._weight = 0  # of the text in the lines that ended (router.token_weight)
        self._weighed = 0  # where in `data` the first line starts that is not in `_weight` yet
        self._events = False  # an event could be read
        self._long = False  # the start of the line at `_weighed` is gone, and counted

    def add(self, chunk: bytes) -> None:
        self._size += len(chunk)
        ended = len(self.data) + max(chunk.rfind(b"\n"), chunk.rfind(b"\r")) + 1
        whole = ended > len(self.data)
        self.data += chunk
        if whole:
            weight, events = self._weigh(self.data[self._weighed:ended])
            self._weight, self._events = self._weight + weight, self._events or events
            self._weighed, self._long = ended, False
        end = len(self.data) - TAIL_BYTES
        if end <= 0:
            return
        cut = max(self.data.rfind(b"\n", self._searched, end), self.data.rfind(b"\r", self._searched, end)) + 1
        if not cut and end > TAIL_EVENT_MAX:
            cut = end
        if cut > self._weighed:  # part of a line goes, which can't be read as an event any more: all of it counts
            self._weight += _raw_weight(self.data[self._weighed:cut])
            self._weighed, self._long = cut, True
        del self.data[:cut]
        self._weighed -= cut
        self._searched = end - cut

    def _weigh(self, lines: bytes) -> tuple[int, bool]:
        """The text in `lines`, which start at `_weighed`, and whether an event in them could be read."""
        weight, events = 0, False
        if self._long:
            rest = lines.splitlines()[:1]
            weight, lines = sum(map(_raw_weight, rest)), lines[sum(map(len, rest)):]
        for raw in lines.splitlines():
            line = raw.decode("utf-8", "replace").lstrip()  # its end stays: spaces there are text when it was cut
            if line.startswith("data:"):
                found = _event_weight(line[5:].lstrip())
                events = events or found is not None
                weight += _cut_weight(line) if found is None else found
        return weight, events

    def streamed_tokens(self) -> int:
        """Rough output tokens so far, on the high side, for a stream that was closed or broke off early."""
        weight, events = self._weigh(self.data[self._weighed:])  # the line that was cut
        weight += self._weight
        if not (events or self._events):  # nothing readable: every byte counts as a letter
            weight = max(weight, 5 * self._size)
        return max(1, tokens_of(weight))


def _sse_lines(tail: bytes) -> list[str]:
    """Split as bytes: str.splitlines also splits at U+2028 and others, which JSON text may hold as they are."""
    return [line.decode("utf-8", "replace").strip() for line in tail.splitlines()]


def _finish_from_sse(tail: bytes) -> str | None:
    """Streaming: the finish reason rides on the last content event, before the usage one."""
    for line in reversed(_sse_lines(tail)):
        if not line.startswith("data:") or '"finish_reason"' not in line:
            continue
        try:
            reason = _clean_finish(json.loads(line[5:].strip())["choices"][0].get("finish_reason"))
        except (*UNREADABLE, KeyError, IndexError, TypeError, AttributeError):
            continue
        if reason:
            return reason
    return None


def _ended_early(resp: httpx.Response, tail: bytes) -> bool:
    """An SSE stream whose body ended with neither a finish_reason nor `data: [DONE]`. Either one is a proper
    end: Ollama's OpenAI endpoint and OpenRouter send both, and a provider that sends only one still finished."""
    lines = _sse_lines(tail)
    if "event-stream" not in resp.headers.get("content-type", "") and not any(ln.startswith("data:") for ln in lines):
        return False  # not SSE (a server that ignored stream: true and sent one JSON answer): nothing to judge
    if any(ln.startswith("data:") and ln[5:].strip() == "[DONE]" for ln in lines):
        return False
    return _finish_from_sse(tail) is None


def _usage_from_sse(tail: bytes) -> dict | None:
    """Streaming: the usage block, when the provider sends one, is in the last events."""
    for line in reversed(_sse_lines(tail)):
        if not line.startswith("data:") or '"usage"' not in line:
            continue
        try:
            o = json.loads(line[5:].strip())
            u = billedfields.read(_clean_usage(o.get("usage")), o)
        except (*UNREADABLE, AttributeError):
            continue
        if u:
            return u
    return None


def _thinking_weight(delta: dict) -> int:
    """The thinking in one streamed part. Providers name its field differently, and some send the same text in two or
    three of them at once, so the longest counts, not the sum. Signatures and encrypted thinking are not text."""
    parts = delta.get("reasoning_details")
    details = [p.get(key) for p in (parts if isinstance(parts, list) else []) if isinstance(p, dict)
               for key in ("text", "summary")]
    fields = [[delta.get(key)] for key in ("reasoning_content", "reasoning", "thinking")] + [details]
    return max(sum(token_weight(t) for t in texts if isinstance(t, str)) for texts in fields)


def _event_weight(event: str) -> int | None:
    """The size of the answer text in one event, each text sized on the high side (router.token_weight). None when it
    is no event that can be read."""
    try:
        sent = json.loads(event)
        choices = sent.get("choices") or [sent]  # an Anthropic event has its delta at the top
    except (*UNREADABLE, AttributeError):
        return None
    text = 0
    for c in choices if isinstance(choices, list) else []:
        delta = c.get("delta") if isinstance(c, dict) else None
        if not isinstance(delta, dict):
            continue
        for key in ("content", "refusal", "text", "partial_json"):
            if isinstance(delta.get(key), str):
                text += token_weight(delta[key])
        text += _thinking_weight(delta)
        for call in delta.get("tool_calls") or [] if isinstance(delta.get("tool_calls"), list) else []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                text += token_weight(fn["arguments"])
    return text


# Where the first text of an event starts, in the fields that _event_weight counts.
_TEXT_START = re.compile(r'"(?:content|refusal|text|partial_json|reasoning_content|reasoning|thinking|summary|arguments)"'
                         r'\s*:\s*"(?!")')


def _cut_weight(line: str) -> int:
    """The text in an event that can't be read, because the stream was cut inside it: all that follows the start of its
    first text, written as JSON, which is never less than the text. [DONE] and an event without text count nothing."""
    start = _TEXT_START.search(line)
    return token_weight(line[start.end():]) if start else 0


def _raw_weight(piece: bytes) -> int:
    return token_weight(piece.decode("utf-8", "replace"))


def _readable(line: bytes) -> bytes:
    """The unfinished last line of a stream that was cut: kept when only its line end is missing, dropped when it is half
    an event, which a client would fail to read before it reaches our error event."""
    try:
        json.loads(line.removeprefix(b"data:"))
    except UNREADABLE:
        return b""
    return line


async def _relay(resp: httpx.Response, outcome: dict | None = None, keys: tuple | list = ()):
    """Relay the upstream stream; when it ends, `outcome` gets the arguments for the call's record. Whole lines go on
    as they come and an unfinished one waits for its end, so a cut never leaves half an event with the client."""
    tail, held = _Tail(), b""
    broken = None
    cancelled = False

    def clean(piece: bytes) -> bytes:  # an error's lines, which go on whole, so a key is not split between two
        return _without_keys(piece, keys) if resp.status_code >= 400 or b'"error"' in piece else piece

    try:
        # Decoded bytes: a provider may gzip its stream (Anthropic does), and we send only our own
        # headers back, with no Content-Encoding, so the client must get plain SSE.
        async for chunk in resp.aiter_bytes():
            tail.add(chunk)
            end = max(chunk.rfind(b"\n"), chunk.rfind(b"\r")) + 1
            if end or len(held) + len(chunk) > gate.METER_LINE_MAX:  # too long to hold: pass it on without its end
                end = end or len(chunk)
                yield clean(held + chunk[:end])
                held = chunk[end:]
            else:
                held += chunk
        early = _ended_early(resp, tail.data)
        if last := _readable(held) if early else held:
            yield clean(last)
        if early:
            # A clean end of the body, but neither a finish_reason nor [DONE] came: as incomplete as a dropped one.
            broken = "ended early"
            err = {"error": {"message": "the upstream stream ended before the answer finished (no finish_reason, "
                                        "no [DONE]); the answer is incomplete",
                             "type": "upstream_error", "code": "stream_broken"}}
            yield b"\n\ndata: " + json.dumps(err).encode() + b"\n\ndata: [DONE]\n\n"
    except (GeneratorExit, asyncio.CancelledError):
        cancelled = True  # the client went away: the provider stops, and never sends its usage event
        raise
    except httpx.HTTPError as e:
        # The answer has started, so no other model can take over (see Known limits). Tell the client
        # in the stream's own format instead of cutting the connection without a word.
        broken = type(e).__name__
        err = {"error": {"message": f"the upstream stream broke halfway ({broken}); the answer is incomplete",
                         "type": "upstream_error", "code": "stream_broken"}}
        yield clean(_readable(held)) + b"\n\ndata: " + json.dumps(err).encode() + b"\n\ndata: [DONE]\n\n"
    finally:
        try:
            await close_response(resp)
        finally:
            if outcome is not None:  # written by StreamThenRun's `after`, once the last byte is sent
                outcome.update(usage=_usage_from_sse(tail.data), finish=_finish_from_sse(tail.data), broken=broken,
                               streamed=tail.streamed_tokens() if cancelled or broken else None, cancelled=cancelled)


def _remember_limits(metrics: MetricsDB, provider: str, headers, cooldowns: Cooldowns | None = None) -> None:
    """Rate-limit headers from an upstream response -> the metrics DB (Lunete shows them); a limit
    at zero with a refill time ahead makes the router try that provider last until then."""
    try:
        limits = parse_ratelimits(headers)
        if limits:
            metrics.record_limits(provider, limits)
            if cooldowns is not None:
                for v in limits.values():
                    if v.get("remaining") == 0 and isinstance(v.get("reset_at"), (int, float)):
                        cooldowns.wait(provider, until=float(v["reset_at"]))
    except (sqlite3.Error, OverflowError, ValueError, TypeError):
        pass  # a header about limits must never cost the client its answer, or the caps its record


def _latency_cache(metrics: MetricsDB, ttl_s: float = 60.0, window_s: float = 7 * 86400):
    """Median latency per model from the metrics DB, cached for a minute (one query per model, not per request)."""
    cache: dict[str, tuple[float, int | None]] = {}

    def p50(model: str) -> int | None:
        hit = cache.get(model)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        try:
            value = metrics.latency_p50(model, time.time() - window_s)
        except sqlite3.Error:
            value = None
        cache[model] = (time.monotonic() + ttl_s, value)
        return value
    return p50


def _route_effort(cfg: Config, route: str) -> str | None:
    r = cfg.routes.get(route)
    return r.effort if r else None


def _log(log: DecisionLog, metrics: MetricsDB, prices: Prices, d: Decision, body: dict, model,
         status, attempts, started, sid, caller: str | None = None, local: bool | None = None,
         usage: dict | None = None, provider: str | None = None, error: str | None = None,
         finish: str | None = None, estimate: float | None = None, cancelled: bool = False,
         broke_off: bool = False, partial: bool = False, held: Reservation | None = None,
         upstream: str = "") -> None:
    text = all_text(body.get("messages") or [])
    if usage and usage.get("cache_write_tokens") and claudecache.kept_an_hour(body):
        usage = usage | {"cache_write_1h_tokens": usage["cache_write_tokens"]}
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "route": d.route,
        "model": model,
        "status": status,
        "failed_attempts": attempts,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "reasons": d.reasons,
        "sensitive": d.sensitive,
        "prompt_fp": fingerprint(conversation(body.get("messages") or []), kind="prompt"),
        "prompt_chars": len(text),
        "session_fp": fingerprint(sid, kind="session") if sid else None,
        "client": caller,
        "local": local,
        "provider": provider,
        "usage": usage,
    }
    if d.efforts:  # per model tried: the effort field set, dropped or skipped (trioditis/routedeffort.py)
        rec["effort"] = d.efforts
    if d.router_route is not None:  # route_picker on: what the router alone chose, and what the picker did
        rec["router_route"] = d.router_route
        rec["route_picker"] = d.picker
    if error is None and isinstance(status, int) and status >= 400:
        # A model answered with an error status and the gate passed it through as sent (a 400 for a bad parameter,
        # a 501, ...). Not `upstream_error`, which means no model answered at all.
        error = "upstream_rejected"
    if error:
        # why no model answered: rate_limited | budget_exceeded | upstream_error | upstream_rejected | stream_broken
        rec["error"] = error
    if finish:
        rec["finish_reason"] = finish
    if cancelled:
        rec["cancelled"] = True  # the client closed the stream before it ended
    cost = prices.cost(model, local, _at_speed(usage, body, upstream))
    # A cloud answer without a usage block, or without both counts in it, would count $0 against the caps: charge its
    # estimate instead. So would a stream the provider broke off: logged as failed (502), but its start was an answer.
    answered = broke_off or (isinstance(status, int) and status < 400)
    # A figure that can't be the whole call (no tokens at all, or `partial`: sent before a stream was cut short) counts
    # only if it is above the estimate.
    short = cost is None or ((partial or _no_tokens(usage)) and estimate is not None and estimate > cost)
    charge_estimate = local is False and short and estimate is not None and answered
    if charge_estimate:
        rec["usage_missing"] = True
    cut = _prompt_cut(text, body, usage)
    if cut:
        rec["prompt_truncated"] = True
        rec["reasons"] = [*d.reasons, cut]  # Lunete shows reasons, so the user learns why the model "forgot"
    if log.log_prompts:
        rec["prompt"] = text
    failing_before = getattr(metrics, "write_error", None)
    try:  # before the decision log, so that nothing the log does can keep a cost out of the caps
        # Cost goes to the metrics DB only; decisions.jsonl keeps its format
        # (Lunete prices it itself from the same prices.json).
        cost = estimate if charge_estimate else cost
        metrics.record({**rec, "cost": cost, "provider": provider, "estimated": charge_estimate,
                        "unpriced": local is False and answered
                        and (cost is None or billing.guessed(prices, model, usage)
                             or (charge_estimate and held is not None and held.unpriced))},
                       row=held.row if held else None)
    except sqlite3.Error:
        pass  # never fail (or break a stream) over metrics; while they fail, BudgetGuard holds cloud calls
    if held is not None:
        held.row = None  # settled
    _say_metrics_state(metrics, failing_before)
    log.write(rec)


def _count_lost(metrics: MetricsDB, prices: Prices, d: Decision, attempt: dict, provider: str, usage: dict | None,
                estimate: float | None, started, sid, caller: str | None, held: Reservation | None = None) -> None:
    """A cloud model's 200 without an answer in it: what it cost counts toward the caps, in a row of its own, because
    the request's row belongs to the model that answers. It is priced from the tokens it reported (a stream that was
    cut can still report them), else its estimate counts and `attempt`, its entry in the decision log, says so."""
    cost = None
    if usage and "prompt_tokens" in usage and "completion_tokens" in usage:
        if _no_tokens(usage):
            _no_work(metrics, held)
            return  # its whole reply says that it used nothing
        cost = prices.cost(attempt["model"], False, usage)
    else:
        usage = None
    guessed = cost is None and estimate is not None
    if cost is None:
        cost = estimate
        if estimate is not None:
            attempt["usage_missing"] = True
    # The column holds one of the values docs/compatibility.md lists; `attempt` keeps the connection's own error.
    error = "no_answer" if attempt.get("error") == "no_answer" else "upstream_error"
    failing_before = getattr(metrics, "write_error", None)
    try:
        # Without prompt_fp and failed_attempts, which the request's own row has: they would count twice.
        metrics.record({"route": d.route, "model": attempt["model"], "provider": provider, "local": False, "status": 502,
                        "latency_ms": int((time.monotonic() - started) * 1000), "error": error,
                        "usage": usage, "cost": cost,
                        "unpriced": (cost is None or billing.guessed(prices, attempt["model"], usage)
                                     or (guessed and held is not None and held.unpriced)),
                        "sensitive": d.sensitive, "client": caller,
                        "estimated": guessed, "session_fp": fingerprint(sid, kind="session") if sid else None},
                       row=held.row if held else None)
    except sqlite3.Error:
        pass  # as in _log: BudgetGuard holds cloud calls while writes fail
    if held is not None:
        held.row = None  # settled
    _say_metrics_state(metrics, failing_before)


def _no_work(metrics: MetricsDB, held: Reservation | None) -> None:
    """The call surely did no work at the provider (never reached it, or was refused): its estimate goes."""
    if held is None or held.row is None:
        return
    failing_before = metrics.write_error
    try:
        metrics.drop(held.row)
    except sqlite3.Error:
        pass  # kept in memory and removed with the next write that works; meanwhile cloud calls are held
    held.row = None
    _say_metrics_state(metrics, failing_before)


def _say_metrics_state(metrics: MetricsDB, failing_before: str | None) -> None:
    """One warning when metrics.db writes start failing, one line when they work again."""
    failing = getattr(metrics, "write_error", None)
    with contextlib.suppress(OSError, ValueError):  # stderr can be on the same full disk
        _tell_metrics_state(metrics, failing, failing_before)


def _tell_metrics_state(metrics: MetricsDB, failing: str | None, failing_before: str | None) -> None:
    if failing and not failing_before:
        print(f"warning: could not write {metrics.place} ({failing}); calls are not counted for "
              f"`trioditis usage`, Lunete or the spending caps, so cloud calls are held (refused, or answered by a "
              f"local model) until it can be written. Local calls still answer. To fix it, {metrics.remedy}; "
              f"nothing needs a restart", file=sys.stderr)
    elif failing_before and not failing:
        print(f"{metrics.place} is written again; cloud calls go out again", file=sys.stderr)


def _log_refusal(log: DecisionLog, e: RoutingError, body: dict | None, started, sid, caller) -> None:
    """The router's own refusal (400, 404, 413, 422, 503) in the decision log, with the reason and never the
    prompt, even with log_prompts on: no model was asked, so there is nothing to compare it with. Not in
    metrics.db, which counts calls to models."""
    try:
        text = all_text(body["messages"]) if isinstance(body, dict) and isinstance(body.get("messages"), list) else None
    except (AttributeError, TypeError, ValueError):  # the malformed messages this refusal is about
        text = None
    log.write({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "route": e.route,
        "model": None,
        "status": e.status,
        "failed_attempts": [],
        "latency_ms": int((time.monotonic() - started) * 1000),
        "reasons": [*e.reasons, e.message],
        "sensitive": e.sensitive,
        "prompt_fp": fingerprint(conversation(body["messages"]), kind="prompt") if text is not None else None,
        "prompt_chars": len(text) if text is not None else None,
        "session_fp": fingerprint(sid, kind="session") if sid else None,
        "client": caller,
        "local": None,
        "usage": None,
        "error": "client_left" if e.status == CLIENT_LEFT else "refused",
    })


def _cooldown_left(cooldowns: Cooldowns, provider: str) -> int:
    """Whole seconds until that provider's models are tried first again (at least 1)."""
    until = cooldowns.until(provider)
    return max(1, math.ceil(until - time.time())) if until else DEFAULT_COOLDOWN_S


def _retry_after(headers) -> int | None:
    """Seconds to wait, from Retry-After as seconds or an HTTP date; clamped to an hour."""
    raw = (headers.get("retry-after") or "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit():  # isdigit alone takes a superscript 2, which int() refuses
        wait = int(raw[:10])  # clamped below; int() refuses thousands of digits
    else:
        try:
            when = email.utils.parsedate_to_datetime(raw)
        except (OverflowError, TypeError, ValueError):
            return None
        if when is None or when.tzinfo is None:
            return None
        wait = int(when.timestamp() - time.time() + 0.999)
    return max(0, min(wait, 3600))


CLOCK_TICK_S = 0.016  # the coarsest asyncio timer we run on (Windows, about 15.6 ms)


class TotalTimeout(Exception):
    """The request's whole wait (limits.total_timeout_s) ran out while a provider was being asked."""


async def _within(call, deadline: float):
    """Await a provider call until the request's deadline. For a stream that is the wait for its headers:
    once it has started, only the per-read upstream_timeout_s applies, so a started answer is never cut."""
    try:
        return await asyncio.wait_for(call, timeout=max(deadline - time.monotonic(), 0.001))
    except TimeoutError as e:
        raise TotalTimeout from e


def _prompt_cut(text: str, body: dict, usage: dict | None) -> str | None:
    """A provider that reports far fewer prompt tokens than were sent has cut the prompt
    (Ollama does so silently past its context window, 4,096 tokens by default)."""
    reported = (usage or {}).get("prompt_tokens")
    if not isinstance(reported, int):
        return None
    sent = prompt_tokens(body, text)
    if sent >= 1000 and reported < sent * 0.5:
        return (f"provider reported {reported} prompt tokens for about {sent} sent: the prompt was probably cut "
                f"at the model's context window (Ollama: raise OLLAMA_CONTEXT_LENGTH)")
    return None


def app_from_env() -> FastAPI:
    from .config import load_config
    cfg = load_config(env("CONFIG", "config.yaml"))
    for line in cfg.warnings:  # `uvicorn --factory trioditis.app:app_from_env` skips `trioditis serve`
        print(f"warning: {line}", file=sys.stderr)
    return create_app(cfg, show_work=not env_flag("QUIET"))
