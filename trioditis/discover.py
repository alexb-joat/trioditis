# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`init`: which models does this machine have, and the config that names only those.

Only the loopback addresses in `SERVERS` are asked, with no proxy, no redirects and a short timeout. No prompt is
sent: listings, and Ollama's `POST /api/show` with a model's name for what that model can do. A port is anyone's, so a
server is written as local only when its listing is the one the program it is named for gives (a program that copies
that listing passes: this is no proof of who answers). A skill is written only
when the server or the project's catalog (hardware.py) states it; a model with none known answers general questions.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx

from . import localcheck
from .hardware import CATALOG
from .router import read_tags, runs_elsewhere

OLLAMA, LMSTUDIO, LLAMACPP = "ollama", "lmstudio", "llamacpp"
SERVERS = {OLLAMA: "http://localhost:11434/v1", LMSTUDIO: "http://127.0.0.1:1234/v1",
           LLAMACPP: "http://127.0.0.1:8080/v1"}
MOST = 12                # models written; a longer listing is named as left out
LIMIT_S = 20.0           # for all the questions together: the client's timeout is for one read, so a drip passes it
CONTEXT_TOKENS = 4096    # the server's real window isn't read; too high and Ollama cuts a prompt without an error
_EMBEDDER = re.compile(r"embed|rerank|bert|minilm|(^|[/_-])(bge|e5)([_:-]|$)", re.I)
_LMLINK = ("LM Studio's LM Link can serve another machine's model at this address "
           "(lmstudio.ai/docs/developer/core/lmlink). Trioditis can't tell, and sends private prompts there. "
           "If you use LM Link, delete those models from config.yaml or set local: false.")


@dataclass
class Model:
    provider: str
    id: str
    size: int = 0
    says: frozenset[str] | None = None  # what the server says the model can do; None: it doesn't say
    name: str = ""
    kinds: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()


@dataclass
class Found:
    chat: list[Model] = field(default_factory=list)
    embedder: Model | None = None
    notes: list[str] = field(default_factory=list)
    unknown: set[str] = field(default_factory=set)  # providers whose address answered, but not as that program does


def _json(client: httpx.Client, method: str, url: str, **kw):
    """(response, parsed body); (None, None) when nothing usable came back."""
    try:
        r = client.request(method, url, **kw)
        return r, r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        return None, None


def _unknown(found: Found, provider: str, program: str) -> list[Model]:
    found.unknown.add(provider)
    found.notes.append(f"left out: {SERVERS[provider]} is in use, but Trioditis can't tell that it is {program}, so it "
                       "is not written as local: another program there could send prompts elsewhere. If it runs its "
                       "models on this computer, say so in config.yaml yourself")
    return []


def _lists_as_ollama(entry: object) -> bool:
    """Ollama gives each model its size and the hash of its manifest; a stand-in often names the model and no more."""
    if not isinstance(entry, dict):
        return False
    size, digest = entry.get("size"), entry.get("digest")
    return (isinstance(size, int) and size > 0 and isinstance(digest, str)
            and re.fullmatch(r"(sha256:)?[0-9a-f]{32,}", digest) is not None)


def _lists_as_lm_studio(client: httpx.Client, root: str) -> bool:
    """LM Studio's own listing: /api/v1/models from 0.4.0, /api/v0/models from 0.3.6."""
    for path, listing, fields in (("/api/v1/models", "models", ("type", "key")),
                                  ("/api/v0/models", "data", ("type", "id", "state"))):
        _, doc = _json(client, "GET", f"{root}{path}")
        rows = doc.get(listing) if isinstance(doc, dict) else None
        if isinstance(rows, list) and rows and all(
                isinstance(m, dict) and all(isinstance(m.get(k), str) for k in fields) for m in rows):
            return True
    return False


def _ollama(client: httpx.Client, found: Found) -> list[Model]:
    base = SERVERS[OLLAMA]
    root = base.removesuffix("/v1")
    try:
        r = client.get(f"{root}/api/tags")
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return []  # nothing listens there: the example config is for Ollama once it runs
    except (httpx.HTTPError, httpx.InvalidURL):
        return _unknown(found, OLLAMA, "Ollama")
    try:
        doc = r.json() if r.status_code == 200 else None
    except (ValueError, RecursionError):
        doc = None
    entries = doc.get("models", ()) if isinstance(doc, dict) else ()
    if entries is None:  # an old Ollama with nothing pulled lists null
        return []
    if not isinstance(entries, list) or not all(map(_lists_as_ollama, entries)):
        return _unknown(found, OLLAMA, "Ollama")
    tags = read_tags(r)
    server = SimpleNamespace(name=OLLAMA, base_url=base)
    models, asking = [], True
    for e in entries[:200]:
        name = (e.get("name") or e.get("model")) if isinstance(e, dict) else None
        if not isinstance(name, str) or not _writable(name):
            found.notes.append("left out: a model whose name can't be written to config.yaml")
            continue
        if why := runs_elsewhere(server, name, tags):
            found.notes.append(f"left out: {name} on ollama {why}")
            continue
        says = None
        if asking and len(models) <= MOST:
            answer, shown = _json(client, "POST", f"{root}/api/show", json={"model": name})
            asking = answer is not None  # a server that hangs is not waited for twelve times
            if isinstance(shown, dict) and isinstance(shown.get("capabilities"), list):
                says = frozenset(c for c in shown["capabilities"] if isinstance(c, str))
        size = e.get("size")
        models.append(Model(OLLAMA, name, size if isinstance(size, int) else 0, says))
    return models


def _openai(client: httpx.Client, provider: str, found: Found) -> list[Model]:
    base = SERVERS[provider]
    _, doc = _json(client, "GET", f"{base}/models")
    entries = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    entries = [e for e in entries[:200] if isinstance(e, dict) and isinstance(e.get("id"), str)]
    if provider == LMSTUDIO and entries and not _lists_as_lm_studio(client, base.removesuffix("/v1")):
        return _unknown(found, provider, "LM Studio (0.3.6 or newer)")
    # Port 8080 is anyone's: a gateway there could pass a private prompt on. llama-server names itself.
    if provider == LLAMACPP and any(e.get("owned_by") != "llamacpp" for e in entries):
        found.notes.append(f"left out: {base} answers but does not say it is llama-server, and a gateway there could "
                           "send prompts elsewhere. Add it to config.yaml yourself if it runs its models here")
        return []
    return [Model(provider, e["id"]) for e in entries if _writable(e["id"])]


def _writable(model_id: str) -> bool:
    """llama-server without --alias names a model by its file's path, so most text is an id; control characters aren't."""
    return 0 < len(model_id) <= 300 and model_id.isprintable() and model_id == model_id.strip()


def _is_chat(m: Model) -> bool:
    if m.says is not None:
        return "completion" in m.says
    return not _EMBEDDER.search(m.id)


def _describe(m: Model) -> None:
    """Skills from what is stated, never from a guess."""
    family = m.id.strip().lower().rsplit(":", 1)[0]
    known = [c for c in CATALOG if c.tag.split(":")[0] == family]
    m.kinds = known[0].kinds if known else ()
    stated = m.says if m.says is not None else frozenset(c for k in known[:1] for c in k.capabilities)
    m.capabilities = tuple(c for c in ("tools", "vision") if c in stated)


def _name(models: list[Model]) -> None:
    """The template's names for the first model of each role, so the documentation's names stay true."""
    taken: set[str] = set()
    for m in models:
        role = ("coder" if "code" in m.kinds else "reasoner" if "reasoning" in m.kinds
                else "vision" if "vision" in m.kinds else "general")
        name = f"local-{role}"
        if name in taken:
            slug = re.sub(r"[^a-z0-9._-]+", "-", m.id.lower()).strip("-")[:60]
            name, n = f"local-{slug}", 2
            while name in taken:
                name, n = f"local-{slug}-{n}", n + 1
        taken.add(name)
        m.name = name


def find() -> Found:
    """What `_find` finds, or nothing when it takes longer than LIMIT_S; Ollama's address is then not known either."""
    done: list[Found] = []
    asking = threading.Thread(target=lambda: done.append(_find()), daemon=True)
    asking.start()
    asking.join(LIMIT_S)
    if done:
        return done[0]
    return Found(unknown={OLLAMA}, notes=[
        f"gave up after {LIMIT_S:g} s of asking the local model servers, so none is written as local. To ask again, "
        "delete the new config.yaml and run `trioditis init`"])


def _find() -> Found:
    found = Found()
    with localcheck._client(trust_env=False, follow_redirects=False, timeout=localcheck.TIMEOUT_S) as client:
        models = _ollama(client, found)
        if not any(map(_is_chat, models)):
            models += [m for p in (LMSTUDIO, LLAMACPP) for m in _openai(client, p, found)]
    chat = [m for m in models if _is_chat(m)]
    for m in chat:
        _describe(m)
    chat.sort(key=lambda m: (not m.kinds, m.size, m.id))  # models with a stated skill first, then the smaller
    if len(chat) > MOST:
        found.notes.append(f"left out: {len(chat) - MOST} more models; add the ones you want under models:")
    found.chat = chat[:MOST]
    _name(found.chat)
    # The template's threshold was set for nomic-embed-text; another embedder needs its own.
    used = {m.provider for m in found.chat}
    found.embedder = next((m for m in models if not _is_chat(m) and m.provider in used
                           and "nomic-embed-text" in m.id), None)
    return found


def _routes_of(m: Model) -> list[str]:
    if not m.kinds:
        return ["quick"]
    wanted = {"quick": ("quick", "general"), "writing": ("general",), "code": ("code",), "reasoning": ("reasoning",)}
    return [route for route, kinds in wanted.items() if set(kinds) & set(m.kinds)]


def _swap(text: str, start: str, end: str, new: str) -> str:
    """Replace the template from `start` up to `end` (tests/test_first_hour.py fails if the template loses either)."""
    a = text.index(start)
    b = text.index(end, a)
    return text[:a] + new + text[b:]


def write_config(template: str, found: Found) -> str:
    """The packaged template with its local providers, models, routes and embeddings replaced by what was found."""
    used = sorted({m.provider for m in found.chat}, key=list(SERVERS).index)
    providers = "".join(f"  {p}:\n    base_url: {SERVERS[p]}\n    local: true\n" for p in used)
    text = _swap(template, "  ollama:\n", "  anthropic:\n", providers)
    block = ("  # Written by `trioditis init` from what your machine listed. context_tokens: init does not read the\n"
             "  # window your server uses, so this is a low one; raise it to match (OLLAMA_CONTEXT_LENGTH, `ollama ps`).\n")
    for m in found.chat:
        block += f"  {m.name}:\n    provider: {m.provider}\n    id: {json.dumps(m.id, ensure_ascii=False)}\n"
        if m.capabilities:
            block += f"    capabilities: [{', '.join(m.capabilities)}]\n"
        block += f"    context_tokens: {CONTEXT_TOKENS}\n"
    text = _swap(text, "  # context_tokens is the window", "  claude-sonnet:\n", block)
    local = {route: [m.name for m in found.chat if route in _routes_of(m)]
             for route in ("code", "reasoning", "writing", "quick")}
    for route, old in (("code", "[claude-sonnet, local-coder]"), ("reasoning", "[claude-sonnet, local-reasoner]"),
                       ("writing", "[claude-sonnet, local-general]"), ("quick", "[local-general, claude-haiku]")):
        names = [*local[route], "claude-haiku"] if route == "quick" else ["claude-sonnet", *local[route]]
        text = _swap(text, f"models: {old}", "\n", f"models: [{', '.join(names)}]")
    e = found.embedder
    embeddings = (f"embeddings:\n  provider: {e.provider}\n  model: {json.dumps(e.id)}\n  threshold: 0.45\n\n" if e
                  else "# embeddings:\n#   provider: ollama\n#   model: nomic-embed-text\n#   threshold: 0.45\n\n")
    return _swap(text, "embeddings:\n  provider:", "# Route picker", embeddings)


def not_local(template: str) -> str:
    """The packaged template for when what answers on Ollama's address can't be told to be Ollama: it must not be
    called local, so no private prompt goes there and no embedding is asked of it."""
    text = _swap(template, "    local: true", "\n", "    local: false   # `init` could not tell that this is Ollama")
    return _swap(text, "embeddings:\n  provider:", "# Route picker",
                 "# embeddings:\n#   provider: ollama\n#   model: nomic-embed-text\n#   threshold: 0.45\n\n")


def report(found: Found) -> list[str]:
    """Which model gets which route, and why."""
    lines = [f"found {len(found.chat)} local model(s); wrote only these:"]
    for m in found.chat:
        routes = ", ".join(_routes_of(m))
        if "code" in m.kinds or "reasoning" in m.kinds or "general" in m.kinds or "quick" in m.kinds:
            why = "a model the catalog knows"
        elif "vision" in m.kinds:
            routes, why = "no route of its own", "for images: used when a request has one"
        else:
            why = "skill unknown, so general questions only"
        can = ", ".join(m.capabilities) or "none stated"
        lines.append(f"  {m.name}: {m.id} on {m.provider} -> {routes} ({why}; tools/images: {can})")
    if found.embedder:
        lines.append(f"  embeddings: {found.embedder.id} on {found.embedder.provider} (helps pick the route)")
    lines.append("When a route has no model that can answer, another of your local models does.")
    lines.append(f"context_tokens is {CONTEXT_TOKENS} for each: longer prompts skip them until you raise it "
                 "to the window your server uses.")
    if any(m.provider == LMSTUDIO for m in found.chat):
        lines.append(_LMLINK)
    return lines
