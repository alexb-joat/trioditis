# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Is a local model server there, and does it have the model? Used by `check` and by the 502 text.

Only providers the config marks ``local: true`` are ever contacted, once each, with a short
timeout, by listing their models (``GET {base_url}/models``, the OpenAI-compatible listing that
Ollama, llama.cpp, LM Studio and vLLM all serve). `check` also asks Ollama which context window its
loaded models got (``GET /api/ps``). Cloud providers are never contacted here.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .badkey import BadKey, naming, unsendable
from .config import LOCAL_HOSTS, Config, Provider
from .router import _tag_key

TIMEOUT_S = 2.0
CONNECT_ERRORS = ("ConnectError", "ConnectTimeout")  # httpx exception names: "nothing is listening"


def looks_like_ollama(p: Provider) -> bool:
    """The config does not name a server type: go by the provider's name or Ollama's default port."""
    return "ollama" in p.name.lower() or ":11434" in p.base_url


DOCKER_DOC = "docs/deployment.md#docker-optional"


def in_container() -> bool:
    """Docker leaves /.dockerenv in every container, Podman /run/.containerenv."""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def start_hint(p: Provider) -> str:
    """What to do when a local server doesn't answer. From a container, "start it" is often wrong: the
    server runs, but on an address the container can't reach."""
    host = urlparse(p.base_url).hostname
    if host == "host.docker.internal":
        if looks_like_ollama(p):
            return ("if Ollama runs on the host, it may listen on 127.0.0.1 only, which a container can't reach: "
                    f"on Linux, make it listen on the Docker bridge (the OLLAMA_HOST step in {DOCKER_DOC}); "
                    "with Docker Desktop, start it on the host (ollama serve)")
        return f"start the server on the host, listening on an address the container can reach ({DOCKER_DOC})"
    if host in ("localhost", "127.0.0.1", "::1") and in_container():
        return (f"inside a container, {host} is the container itself, not your computer: set the provider's "
                f"base_url to http://host.docker.internal:<port>/v1 ({DOCKER_DOC})")
    return "start it (ollama serve)" if looks_like_ollama(p) else "start the server"


def _short_start_hint(p: Provider) -> str:
    """start_hint for one row of `check`: the long container hints go in the note under the table."""
    hint = start_hint(p)
    return hint if len(hint) < 40 else "see the note below"


@dataclass
class Listing:
    answered: bool = False
    ids: set[str] | None = None  # None: it answered, but not with a usable list of models
    error: str = ""              # exception name when it did not answer
    status: int | None = None    # HTTP status when it answered with something other than 200
    bad_key: str = ""            # not asked: why its key can't be sent (badkey.py)


def _client(**kw) -> httpx.Client:
    """The one place a probe opens a connection (tests replace it, so no test touches the network)."""
    return httpx.Client(**kw)


def probe(p: Provider, timeout: float = TIMEOUT_S, transport: httpx.BaseTransport | None = None) -> Listing:
    """One read-only request to one local provider. No proxy, no redirects."""
    headers = {"Authorization": f"Bearer {p.api_key()}"} if p.api_key() else {}
    try:
        with naming(p.api_key_env), _client(follow_redirects=False, trust_env=False, timeout=timeout,
                                            transport=transport) as c:
            r = c.get(f"{p.base_url}/models", headers=headers)
    except BadKey as e:
        return Listing(bad_key=str(e))
    except httpx.HTTPError as e:
        return Listing(error=type(e).__name__)
    if r.status_code != 200:
        return Listing(answered=True, status=r.status_code)
    try:
        items = r.json().get("data")
    except (ValueError, RecursionError, AttributeError):
        return Listing(answered=True)
    if not isinstance(items, list):
        return Listing(answered=True)
    return Listing(answered=True, ids={m["id"] for m in items if isinstance(m, dict) and isinstance(m.get("id"), str)})


def has_model(p: Provider, listing: Listing, model_id: str) -> bool:
    ids = listing.ids or set()
    if model_id in ids:
        return True
    # Ollama treats "name" as "name:latest"
    return looks_like_ollama(p) and ":" not in model_id and f"{model_id}:latest" in ids


def local_states(cfg: Config, transport: httpx.BaseTransport | None = None,
                 listings: dict[str, Listing] | None = None) -> tuple[dict[str, str], list[str]]:
    """({model name: state text}, [footer lines]) for every configured model on a local provider.
    `listings`: filled with each asked provider's answer."""
    listings = {} if listings is None else listings
    states: dict[str, str] = {}
    notes: list[str] = []
    for name, m in cfg.models.items():
        p = cfg.providers[m.provider]
        if not p.local or not p.available():  # a local server whose key is missing is not asked
            continue
        if p.name not in listings:  # once per provider
            listings[p.name] = probe(p, transport=transport)
            if listings[p.name].bad_key:
                notes.append(f"{p.name} was not asked: {listings[p.name].bad_key}")
            elif not listings[p.name].answered:
                notes.append(f"{p.name} did not answer at {p.base_url} ({listings[p.name].error}): "
                             f"{start_hint(p)}, then run `trioditis check` again.")
        li = listings[p.name]
        if li.bad_key:
            states[name] = "not asked: its key can't be sent"
        elif not li.answered:
            states[name] = f"server not answering: {_short_start_hint(p)}"
        elif li.ids is None:
            states[name] = (f"server answers (HTTP {li.status}); model not checked" if li.status
                            else "server answers; model not checked")
        elif has_model(p, li, m.upstream_id):
            states[name] = "ready"
        elif looks_like_ollama(p):
            states[name] = f"not on this server: ollama pull {m.upstream_id}"
        else:
            states[name] = "server answers; model not checked"
    return states, notes


def unlisted(cfg: Config, listings: dict[str, Listing]) -> dict[str, list[str]]:
    """{provider: models its listing has and the config names nowhere on that address}."""
    helpers = [(h.provider, h.model) for h in (cfg.embeddings, cfg.route_picker) if h]
    named = [(m.provider, m.upstream_id) for m in cfg.models.values()] + helpers
    found: dict[str, list[str]] = {}
    for name, listing in listings.items():
        p = cfg.providers[name]
        key = _tag_key if looks_like_ollama(p) else str
        known = {key(model) for prov, model in named if cfg.providers[prov].base_url == p.base_url}
        if extra := sorted(i for i in listing.ids or () if key(i) not in known):
            found[name] = extra
    return found


SMALLEST_WINDOW = 4096  # Ollama's default with under 24 GB of GPU memory (docs.ollama.com/context-length)


def _loaded_windows(p: Provider, transport: httpx.BaseTransport | None = None) -> dict[str, int | None] | None:
    """{model name: the context window it was loaded with} from Ollama's `GET /api/ps`, which lists loaded
    models only; the window is None where an older Ollama leaves it out. None: no usable answer."""
    root = p.base_url.rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {p.api_key()}"} if p.api_key() else {}
    try:
        with _client(follow_redirects=False, trust_env=False, timeout=TIMEOUT_S, transport=transport) as c:
            r = c.get(f"{root}/api/ps", headers=headers)
        models = r.json()["models"] if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError, RecursionError, KeyError, TypeError):
        return None
    if not isinstance(models, list):
        return None
    found: dict[str, int | None] = {}
    for m in models:
        if isinstance(m, dict) and isinstance(m.get("name"), str):
            n = m.get("context_length")
            found[m["name"]] = n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None
    return found


def window_lines(cfg: Config, ready: list[str],
                 transport: httpx.BaseTransport | None = None) -> tuple[dict[str, str], list[str]]:
    """({model name: text after "ready"}, [notes]) where Ollama serves the model with a smaller context window
    than its `context_tokens`. Ollama cuts a longer prompt and still answers 200, so nothing else says it."""
    asked: dict[str, dict[str, int | None] | None] = {}
    short: dict[str, str] = {}
    notes: list[str] = []
    unknown: list[str] = []
    for name in ready:
        m = cfg.models[name]
        p = cfg.providers[m.provider]
        if not looks_like_ollama(p) or m.context_tokens <= SMALLEST_WINDOW:
            continue
        if p.name not in asked:  # once per provider
            asked[p.name] = _loaded_windows(p, transport)
        loaded = asked[p.name]
        if loaded is None:
            continue
        key = m.upstream_id if m.upstream_id in loaded else f"{m.upstream_id}:latest"
        if key not in loaded:
            unknown.append(name)
            continue
        window = loaded[key]
        if window is not None and window < m.context_tokens:
            short[name] = f", but with a window of {window} tokens, not {m.context_tokens}"
            notes.append(f"{name}: Ollama cuts a prompt longer than {window} tokens and answers without an error, "
                         f"while config.yaml lets prompts of up to {m.context_tokens} tokens go there. Start Ollama "
                         f"with OLLAMA_CONTEXT_LENGTH={m.context_tokens} (it needs more memory), or set "
                         f"context_tokens: {window} for {name}, so that longer prompts go to another model.")
    if unknown:
        first = cfg.models[unknown[0]].upstream_id
        notes.append(f"context window not checked for {', '.join(unknown)}: Ollama picks it when it loads a model, "
                     f"often {SMALLEST_WINDOW} tokens, and cuts longer prompts without an error. To compare it with "
                     f"context_tokens in config.yaml, load the model (ollama run {first} hi) and run "
                     f"`trioditis check` again.")
    return short, notes


def _public_addresses(host: str, resolve) -> list[str]:
    """The public (globally routable) addresses a host name or IP literal stands for; [] when it doesn't resolve."""
    try:
        addrs = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addrs = sorted({info[4][0] for info in resolve(host, None)})
        except (OSError, UnicodeError):
            return []  # nothing can reach it, and the probe line already says it did not answer
    return [a for a in addrs if ipaddress.ip_address(a.split("%")[0]).is_global]


# Docker answers this name inside a container. Anywhere else it goes to DNS like any other name, yet
# the config still allows plain http to it, so `check` looks it up for every provider that uses it.
DOCKER_HOST = "host.docker.internal"


def local_scope_lines(cfg: Config, resolve=socket.getaddrinfo) -> list[str]:
    """A warning for each `local: true` provider whose address is public. Sensitive prompts may go to a
    local provider, so the flag must be true; private ranges (10/8, 192.168/16, Tailscale's 100.64/10) count
    as your network. Also for any provider at host.docker.internal that resolves to a public address.
    Only the name is resolved: nothing is sent to the provider here."""
    out = []
    for p in cfg.providers.values():
        url = urlparse(p.base_url)
        host = url.hostname or ""
        if host == DOCKER_HOST:
            public = _public_addresses(host, resolve)
            if public:
                how = " unencrypted (plain http)" if url.scheme == "http" else ""
                out.append(f"{p.name} uses {host}, a name Docker answers only inside a container; here it "
                           f"resolves to a public address ({', '.join(public[:3])}), so prompts would go "
                           f"there{how}. Outside Docker use localhost.")
            continue
        if not p.local or host in LOCAL_HOSTS:
            continue
        public = _public_addresses(host, resolve)
        if public:
            out.append(f"{p.name} is marked local: true, but {host} is a public address ({', '.join(public[:3])}): "
                       f"sensitive prompts may go there. Keep local: true only if that machine is yours; "
                       f"otherwise remove it.")
    return out


KEYWORDS_ONLY = ("routes use keywords and patterns alone, which chose the labelled route for 116 of 315 "
                 "held-out prompts instead of 205 (docs/route-accuracy.md)")


def embeddings_lines(cfg: Config, transport: httpx.BaseTransport | None = None) -> list[str]:
    """`check`'s line for `embeddings:`. Without the model the router still answers, but picks routes
    far less well, and nothing else says so: a missing model showed only in each decision's reasons."""
    e = cfg.embeddings
    if e is None:
        return [f"embeddings: off; {KEYWORDS_ONLY}"]
    p = cfg.providers[e.provider]
    head = f"embeddings: {e.model} on {p.name}"
    listing = probe(p, transport=transport)
    if listing.bad_key:
        return [f"{head}: not asked: {listing.bad_key}; {KEYWORDS_ONLY}"]
    if not listing.answered:
        return [f"{head}: not answering at {p.base_url} ({listing.error}); {KEYWORDS_ONLY}"]
    if listing.ids is None:
        return [f"{head}: server answers; model not checked"]
    if has_model(p, listing, e.model):
        return [f"{head}: ready"]
    fix = f"ollama pull {e.model}" if looks_like_ollama(p) else "load the model on that server"
    return [f"{head}: not on this server: {fix}; until then, {KEYWORDS_ONLY}"]


def connection_hint(cfg: Config, attempts: list[dict]) -> str:
    """One sentence for the 502 when a local provider could not be reached; '' otherwise."""
    seen: dict[str, Provider] = {}
    for a in attempts:
        m = cfg.models.get(a.get("model"))
        if m and a.get("error") in CONNECT_ERRORS and cfg.providers[m.provider].local:
            seen.setdefault(m.provider, cfg.providers[m.provider])
    if not seen:
        return ""
    where = ", ".join(f"{p.name} at {p.base_url}" for p in seen.values())
    return f"No answer from the local server ({where}): {start_hint(next(iter(seen.values())))}, then run `trioditis check`."


def missing_model_hint(cfg: Config, attempts: list[dict]) -> str:
    """One sentence for the 502 when an Ollama server answered 404 for a model it hasn't pulled; '' otherwise."""
    out = []
    for a in attempts:
        m = cfg.models.get(a.get("model"))
        if not m or a.get("status") != 404:
            continue
        p = cfg.providers[m.provider]
        if p.local and looks_like_ollama(p):  # the same fix `trioditis check` prints for it
            out.append(f"{m.name} is not on the local server ({p.name} at {p.base_url}): ollama pull {m.upstream_id}.")
    return " ".join(dict.fromkeys(out))


def key_hint(cfg: Config, attempts: list[dict]) -> str:
    """One sentence for the 502 when a key can't be sent, or a cloud provider refused it or wanted payment;
    '' otherwise."""
    out = []
    for a in attempts:
        m = cfg.models.get(a.get("model"))
        status = a.get("status")
        if m and a.get("error") == "bad_key":  # a local server's key too
            line = f"{unsendable(cfg.providers[m.provider].api_key_env)}.".replace("the key", "The key", 1)
            if line not in out:
                out.append(line)
            continue
        if not m or status not in (401, 402, 403) or cfg.providers[m.provider].local:
            continue
        prov = cfg.providers[m.provider]
        if not prov.api_key_env:  # a keyless gateway: there is no variable to point at
            line = (f"{prov.name} answered {status} and no key is configured for it: set api_key_env on the "
                    f"provider in config.yaml and the key in .env.")
        elif status == 402:
            line = f"{prov.name} answered 402: the account behind ${prov.api_key_env} needs credit."
        else:
            line = (f"{prov.name} refused the key in ${prov.api_key_env} (HTTP {status}): check it in .env; "
                    f"`trioditis check` shows only that it is set.")
        if line not in out:
            out.append(line)
    return " ".join(out)


def attempts_text(attempts: list[dict]) -> str:
    """The attempts as 'model: reason, model: reason' instead of a Python list."""
    out = []
    for a in attempts:
        if a.get("status") is not None:
            why = f"HTTP {a['status']}"
            if a.get("error") == "redirect":
                why += ", a redirect, which is not followed (is its base_url right? http instead of https?)"
        elif a.get("error") == "budget_blocked":
            why = f"budget_blocked ({a['reason']})" if a.get("reason") else "budget_blocked"
        elif a.get("error") == "total_timeout":
            why = "limits.total_timeout_s used up"
        elif a.get("error") == "AnswerTooLarge":
            why = "the answer is over the 64 MiB limit"
        elif a.get("error") == "AnswerPacking":
            why = "the answer is compressed in a way that was not asked for (gzip and deflate are)"
        elif a.get("error") == "no_answer":
            why = "answered 200 without a chat answer (an empty body, a web page or an error; is its base_url right?)"
        else:
            why = str(a.get("error") or "failed")
        out.append(f"{a.get('model')}: {why}")
    return ", ".join(out)


PICKER_CHECK_TEXT = "Hello, how are you today?"  # made up: `check` never sends anything of yours
PICKER_FIRST_CALL_S = 120.0  # the first call may load the model into memory


def picker_lines(cfg: Config, clock=None) -> list[str]:
    """`check`'s lines for `route_picker:`. Asks only the picker's provider (always local): one model
    listing, then, when the model is there, two picker calls on a made-up message. [] when it is off."""
    import time

    from .router import PickerNoRoute, RoutePickerClient

    rp = cfg.route_picker
    if rp is None:
        return []
    clock = clock or time.monotonic
    p = cfg.providers[rp.provider]
    head = f"route picker: {rp.model} on {p.name}, timeout {rp.timeout_ms / 1000:g} s"
    fallback = "until then every request uses the router's route"
    listing = probe(p)
    if listing.bad_key:
        return [head, f"  not asked: {listing.bad_key}; {fallback}"]
    if not listing.answered:
        return [head, f"  not answering at {p.base_url} ({listing.error}): {start_hint(p)}; {fallback}"]
    if listing.ids is not None and not has_model(p, listing, rp.model):
        fix = f"ollama pull {rp.model}" if looks_like_ollama(p) else "load the model on that server"
        return [head, f"  model not on this server: {fix}; {fallback}"]
    asker = RoutePickerClient(cfg, None)  # only for the request body and the reply parsing
    headers = {"Authorization": f"Bearer {p.api_key()}"} if p.api_key() else {}
    times: list[float] = []
    try:
        with _client(follow_redirects=False, trust_env=False) as c:
            for timeout in (PICKER_FIRST_CALL_S, rp.timeout_ms / 1000 * 4):
                t0 = clock()
                r = c.post(f"{p.base_url}/chat/completions", json=asker.body(PICKER_CHECK_TEXT), headers=headers,
                           timeout=timeout)
                r.raise_for_status()
                times.append(clock() - t0)
                content = r.json()["choices"][0]["message"]["content"]
                if asker.parse(content if isinstance(content, str) else "") is None:
                    raise PickerNoRoute("its reply named no route")
    except PickerNoRoute as e:
        return [head, f"  answered, but {e}: try another model; {fallback}"]
    except httpx.TimeoutException:
        # Slow, not broken: say what a request would see, as the two timeout_ms lines below do.
        return [head, f"  no answer in {timeout:g} s: at this speed a first turn waits "
                      f"{rp.timeout_ms / 1000:g} s and then uses the router's route; try a smaller model"]
    except (httpx.HTTPError, ValueError, RecursionError, KeyError, IndexError, TypeError) as e:
        why = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        return [head, f"  a picker call failed ({why}); {fallback}"]
    first, warm = times
    lines = [head, f"  ready: first call {first:.2f} s (may include loading the model), next call {warm:.2f} s "
                   f"(the same {len(PICKER_CHECK_TEXT)}-character message again; longer prompts take longer, see max_chars)"]
    if first * 1000 > rp.timeout_ms:
        keep = ("; to unload it less often, raise OLLAMA_KEEP_ALIVE on the Ollama server (default 5m)"
                if looks_like_ollama(p) else "")
        lines.append("  the first call took longer than timeout_ms: after the model is unloaded, the first turn uses "
                     "the router's route while the model loads in the background; requests get the picker again once that call ends"
                     + keep)
    if warm * 1000 > rp.timeout_ms:
        lines.append("  the next call took longer than timeout_ms, so first turns will often use the router's "
                     "route: raise route_picker.timeout_ms or pick a smaller model")
    return lines
