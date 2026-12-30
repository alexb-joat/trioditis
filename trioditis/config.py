# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Configuration loading and validation.

Design rules (security):
- YAML is parsed with yaml.safe_load only (no arbitrary object construction).
- Secrets never live in the config file: providers name an *environment
  variable* that holds the key (``api_key_env``), and the loader refuses a
  literal ``api_key`` field.
- Upstream URLs come only from this file. Clients can never supply a URL,
  so the router cannot be turned into an open proxy (SSRF).
"""

from __future__ import annotations

import difflib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml

from . import envvars
from .claudecache import at_openrouter
from .privatefile import plain, refusal

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}


class ConfigError(ValueError):
    pass


def unsendable(key: str) -> bool:
    """A request header is plain ASCII on one line and can't end in a space: what makes a
    request end as badkey.BadKey, known here before anything is sent."""
    return not key.isascii() or bool(re.search(r"[\0\r\n]|\s\Z", key))


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key_env: str | None = None
    local: bool = False  # True = the config says this server is yours; prompts kept local go there
    # Optional: an env var holding an *admin* key, only for reading this
    # provider's account spend (see accounts.py). Never used for requests.
    admin_key_env: str | None = None
    # Streaming: ask for the usage block at the end (OpenAI's stream_options). Off for a provider
    # that rejects the option (Trioditis also retries once without it when a 400 or 422 names it).
    stream_usage: bool = True
    # A Claude model at openrouter.ai: ask for prompt caching from a chat's second turn on (claudecache.py).
    cache_claude: bool = True
    # Set by trust.py when the user has not allowed this address: base_url then reaches nobody.
    held_url: str | None = None

    def api_key(self) -> str | None:
        if not self.api_key_env or self.held_url:
            return None
        return os.environ.get(self.api_key_env) or None

    def admin_key(self) -> str | None:
        if not self.admin_key_env or self.held_url:
            return None
        return os.environ.get(self.admin_key_env) or None

    def key_unsendable(self) -> bool:
        """A key is set, but no request can carry it: each one ends as badkey.BadKey."""
        return unsendable(self.api_key() or "")

    def available(self) -> bool:
        """A cloud provider without its key is treated as not configured."""
        return not self.held_url and (self.api_key_env is None or self.api_key() is not None)


UNSET_WINDOW = 1_000_000  # the largest window of the vendors' models in the sample config: a cap must not guess low


@dataclass(frozen=True)
class Model:
    name: str  # name clients see
    provider: str
    upstream_id: str  # model id sent to the provider
    capabilities: frozenset[str] = frozenset()  # e.g. vision, tools
    context_tokens: int = 8192
    efforts: tuple[str, ...] = ()  # the reasoning_effort levels you say it accepts here (trioditis/routedeffort.py)
    window_set: bool = True  # False: config.yaml names no context_tokens, so 8192 says nothing about the model

    @property
    def held_window(self) -> int:
        """What the caps count for a call with no published most (sentsize.SentSize.tokens)."""
        return self.context_tokens if self.window_set else UNSET_WINDOW


@dataclass(frozen=True)
class Route:
    name: str
    description: str = ""
    models: tuple[str, ...] = ()  # preference order; later ones are fallbacks
    keywords: tuple[str, ...] = ()
    patterns: tuple[re.Pattern, ...] = ()
    examples: tuple[str, ...] = ()  # for embedding similarity
    local_only: bool = False
    tool_keywords: tuple[str, ...] = ()  # matched inside the request's tool names: a coding agent's tools say "code"
    prefer: str = "configured"  # configured (list order) | cheapest (local first, then estimated cost) | fastest
    effort: str | None = None  # the effort this route's requests ask for (EFFORTS); None = the client's own setting


# Used when the embeddings block has no `threshold`. 0.45 won the held-out test
# in docs/route-accuracy.md (example config, nomic-embed-text); other embedding
# models score on other scales, so measure with `trioditis eval-routes`.
DEFAULT_EMBEDDINGS_THRESHOLD = 0.45


@dataclass(frozen=True)
class Embeddings:
    provider: str
    model: str
    threshold: float = DEFAULT_EMBEDDINGS_THRESHOLD
    threshold_given: bool = False  # the config names a threshold (else it is the built-in default)


@dataclass(frozen=True)
class RoutePicker:
    """A local model that picks the route for the first turn of an `auto` conversation (opt-in).
    A client that sends no session id and no tools has no conversation to pin: it is asked every turn."""
    provider: str
    model: str
    timeout_ms: int = 2500  # no answer in time: the router's route is used
    max_chars: int = 200    # longer prompts skip the picker: the accuracy test's prompts were at most 206
    #                         characters, and on a laptop CPU 2 of 20 calls passed timeout_ms at 200
    #                         characters, 7 of 20 at 250 (docs/route-accuracy.md, "Time by prompt length")
    shadow_claude_code: bool = False  # also name a route for each Claude Code session's first turn through
    #                         the gate, logged to shadow.jsonl only: nothing is served from it (trioditis/shadow.py)
    keep_alive_minutes: int | None = None  # after each picker call, ask Ollama to keep the model loaded this long
    #                         (an empty /api/generate request with keep_alive); None: no such request, the
    #                         server's own keep-alive applies (Ollama's default is 5 minutes)
    long_prompts: str = "skip"  # "skip": a prompt over max_chars skips the picker. "cut": the picker reads its
    #                         first max_chars characters (the router still reads the whole prompt). The wait is
    #                         that of a max_chars prompt; how often a cut prompt gets the right route is not measured
    serves: bool = True    # not a config key: False only when the reinforcement loop adopted "the router
    #                         serves" (trioditis/adopted.py); the request then gets the router's own route


PICKER_TEXT_CHARS = 4000  # how much of a prompt the picker reads: the same cut the embeddings signal makes
ROUTE_PICKER_KEYS = {"provider", "model", "timeout_ms", "max_chars", "shadow_claude_code", "keep_alive_minutes",
                     "long_prompts"}
LONG_PROMPTS = ("skip", "cut")
KEEP_ALIVE_MAX_MINUTES = 1440  # a day: longer is not "for a set time" any more


@dataclass(frozen=True)
class Reinforce:
    """The reinforcement loop (opt-in, docs/staying-current.md): with this block present, routing
    values the loop adopted override the config's. Absent = off, and the adopted file is ignored."""
    labels: str  # the labelled gate set: a CSV with prompt and expected_route, read on this machine only


REINFORCE_KEYS = {"labels"}

# Anthropic's output_config.effort values, lowest first: the order is what `ceiling` and "above high" compare.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_MODES = ("off", "shadow", "apply")


@dataclass(frozen=True)
class EffortSettings:
    """Effort routing for Claude Code (experimental, trioditis/effort.py). `claude_code`: off, shadow (every
    typed turn's pick is logged to shadow.jsonl, nothing changes) or apply (also pins one effort per session)."""
    claude_code: str = "off"
    ceiling: str = "xhigh"   # no pick goes above this: Max cost 4-5x the tokens of xhigh in the 9 Nov trial
    routed: str = "off"      # off | apply: routed OpenAI-format calls ask for the route's effort (trioditis/routedeffort.py)
    openrouter_levels: bool = False  # read each OpenRouter model's effort levels from its public model list


EFFORT_KEYS = {"claude_code", "ceiling", "routed", "openrouter_levels"}
ROUTED_EFFORT_MODES = ("off", "apply")


@dataclass(frozen=True)
class Privacy:
    enabled: bool = True
    builtin_detectors: bool = True
    keywords: tuple[str, ...] = ()
    patterns: tuple[re.Pattern, ...] = ()


@dataclass(frozen=True)
class Limits:
    max_body_bytes: int = 20 * 1024 * 1024
    upstream_timeout_s: float = 120.0
    max_fallbacks: int = 3
    total_timeout_s: float = 240.0  # one request's whole wait across its fallbacks; later models get what is left
    session_ttl_s: int = 1800


@dataclass(frozen=True)
class Logging:
    path: str | None = "logs/decisions.jsonl"
    log_prompts: bool = False  # off by default: logs carry metadata, not content
    show_work_in_reply: bool = False  # add "— Trioditis: route → model (where)" to the end of each text answer


@dataclass(frozen=True)
class PlanSettings:
    """What `trioditis plan import` reads when run without arguments (the daily timer does that)."""
    claude_code: bool = False      # import token counts from Claude Code's transcripts
    meter_file: str | None = None  # a file of plan meter readings
    person: str | None = None      # a label put on imported events, e.g. a first name


PLAN_KEYS = {"claude_code", "meter_file", "person"}

# Every key the loader reads, by section ("<name>" = one entry of a named map). docs/configuration.md
# documents each one with its default and label; tests/test_contract.py keeps the three in step.
CONFIG_KEYS: dict[str, frozenset[str]] = {
    "": frozenset({"providers", "models", "routes", "default_route", "embeddings", "route_picker", "reinforce",
                   "privacy", "limits", "logging", "facts", "plan", "effort"}),
    "providers.<name>": frozenset({"base_url", "api_key_env", "admin_key_env", "local", "stream_usage",
                                   "cache_claude"}),
    "models.<name>": frozenset({"provider", "id", "capabilities", "context_tokens", "efforts"}),
    "routes.<name>": frozenset({"description", "models", "keywords", "patterns", "examples", "local_only",
                                "tool_keywords", "prefer", "effort"}),
    "embeddings": frozenset({"provider", "model", "threshold"}),
    "route_picker": frozenset(ROUTE_PICKER_KEYS),
    "reinforce": frozenset(REINFORCE_KEYS),
    "privacy": frozenset({"enabled", "builtin_detectors", "keywords", "patterns"}),
    "limits": frozenset({"max_body_bytes", "upstream_timeout_s", "max_fallbacks", "session_ttl_s",
                         "total_timeout_s"}),
    "logging": frozenset({"path", "log_prompts", "show_work_in_reply"}),
    "plan": frozenset(PLAN_KEYS),
    "effort": frozenset(EFFORT_KEYS),
}


@dataclass(frozen=True)
class Config:
    providers: dict[str, Provider]
    models: dict[str, Model]
    routes: dict[str, Route]
    default_route: str
    embeddings: Embeddings | None = None
    route_picker: RoutePicker | None = None
    reinforce: Reinforce | None = None
    privacy: Privacy = field(default_factory=Privacy)
    limits: Limits = field(default_factory=Limits)
    logging: Logging = field(default_factory=Logging)
    facts: str | None = None  # a provider-facts.v1 file: model status and retirement dates, prices
    plan: PlanSettings = field(default_factory=PlanSettings)
    effort: EffortSettings = field(default_factory=EffortSettings)
    file: str = "config.yaml"  # the name without its folder: messages with it also go to callers
    warnings: tuple[str, ...] = ()  # keys the loader doesn't know: ignored, and reported by `check` and at start
    # trust.MoneyHold: why cloud calls wait until the user says which data to go on with, when `.env` names other data
    money_hold: Callable[[], str | None] | None = None

    def provider_of(self, model: str) -> Provider:
        return self.providers[self.models[model].provider]


def _kind(value: object) -> str:
    if value is None:
        return "empty"
    return {str: "a string", list: "a list", bool: "true or false", int: "a number", float: "a number"}.get(
        type(value), type(value).__name__)


def _mapping(value: object, where: str, *, empty_ok: bool = True) -> dict:
    """A section or entry that must hold `key: value` lines; `None` (written empty) is {} where allowed."""
    if value is None and empty_ok:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a mapping (key: value lines indented under it), not {_kind(value)}")
    return value


def _list(value: object, where: str) -> tuple:
    """A list in config; a lone string is an error, not a list of its letters."""
    if value is None:
        return ()
    if isinstance(value, str):
        shown = " ".join(value.split())[:60]  # a block scalar has newlines: the error stays one line
        raise ConfigError(f"{where} must be a list: write [{shown}], or each item on its own '- ' line")
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"{where} must be a list (got {_kind(value)})")
    return tuple(value)


_LEVEL = re.compile(r"[a-z]{1,12}")


def _effort_levels(value: object, where: str) -> tuple[str, ...]:
    """A model's own list of the `reasoning_effort` levels its provider accepts for it; () when the key is absent.
    Each is a short lowercase word as the provider writes it (`none`, `minimal`, `low`, ...)."""
    if value is None:
        return ()
    levels = _list(value, where)
    if not levels:
        raise ConfigError(f"{where} is empty: list the levels the model accepts, such as [low, medium, high], "
                          f"or leave the key out")
    for v in levels:
        if not isinstance(v, str) or not _LEVEL.fullmatch(v):
            hint = " (YAML reads a bare off or no as a yes/no: write it in quotes)" \
                if isinstance(v, bool) else ""
            raise ConfigError(f"{where}: each level is a lowercase word such as low or high (got {v!r}){hint}")
    if len(set(levels)) != len(levels):
        raise ConfigError(f"{where} lists a level twice")
    return levels


def _words(value: object, where: str) -> tuple[str, ...]:
    """A list of words, lower-cased. Each is a non-empty string: an empty one would match every prompt (or every
    tool name), and a number or `yes` read from YAML must be written in quotes to mean the word."""
    out = []
    for item in _list(value, where):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{where}: each item must be a non-empty word in quotes, not {item!r}")
        out.append(item.lower())
    return tuple(out)


def _strings(value: object, where: str) -> tuple[str, ...]:
    """A list of non-empty strings, as written. YAML reads an unquoted `on` as true and `Fix this: the bug` as a
    mapping: neither is the text the file meant."""
    items = _list(value, where)
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{where}: each item must be a non-empty text, in quotes if it holds a colon or is a word "
                              f"such as on or no (got {item!r})")
    return items


def _log_path(value: object) -> str | None:
    """None switches the log off: `null`, `off` (YAML reads it as false) or an empty string."""
    if value is None or value is False or value == "":
        return None
    if not isinstance(value, str):
        raise ConfigError(f"logging.path must be the path of the log file, or off (got {value!r})")
    path = _user_path("logging.path", value)
    why = refusal(path, content=False)  # what the file holds is for the writer to see: serve still starts
    if why:
        shown = repr(value if len(value) <= 300 else value[:60] + "...")
        raise ConfigError(f"logging.path {shown}: {why}. Name a file that ends in .jsonl, such as "
                          "logs/decisions.jsonl (rename the old log to keep its history), or /dev/stdout, or write "
                          "off. Other names are refused so that a config from someone else's folder can't write to "
                          "your shell's start file or your spending record")
    return path


def _number(value: object, where: str, kind: type = float, *, minimum: float | None = None, above: float | None = None):
    """int() or float() of a config value, as a ConfigError that names the key instead of a traceback.
    Not `true`, nor nan or infinity (int(inf) is an OverflowError), and not below `minimum` (or at or below `above`)."""
    what = "a whole number" if kind is int else "a number"
    try:
        if isinstance(value, bool) or (kind is int and isinstance(value, float) and not value.is_integer()):
            raise TypeError  # int(0.9) is 0: a fraction is a mistake, not a smaller whole number
        number = kind(value)
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{where} must be {what} (got {value!r})") from None
    if minimum is not None and number < minimum:
        raise ConfigError(f"{where} must be {what} of {minimum:g} or more (got {value!r})")
    if above is not None and number <= above:
        raise ConfigError(f"{where} must be {what} above {above:g} (got {value!r})")
    return number


def _flag(value: object, where: str, default: bool) -> bool:
    """true or false. bool("false") is True, so a quoted "false" must be an error, not a switch turned on."""
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false, without quotes (got {value!r})")
    return value


# A provider key pasted where its variable's name belongs: a known prefix and a digit after it, or 20 or more letters,
# digits and hyphens with a digit and no underscore (a bare hex key, a UUID).
_KEY_NOT_NAME = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-|(?:sk|rk|pk)_(?:live|test)_|gsk_|xai-|hf_|r8_|AIza)(?=\S*\d)\S{12,}"
    r"|^(?=.*\d)[A-Za-z0-9-]{20,}$")


def _env_name(value: object, where: str) -> str | None:
    """None when absent; else the name of an environment variable. A number or a list would fail on every request.

    The errors never repeat the value: it may be the key itself, and `check` output gets pasted into issues."""
    if value is None:
        return None
    rule = f"{where} must be the name of an environment variable, such as OPENAI_API_KEY"
    if not isinstance(value, str):
        raise ConfigError(f"{rule} (got a value of type {type(value).__name__})")
    if not value.strip():
        raise ConfigError(f"{rule} (it is empty)")
    if _KEY_NOT_NAME.search(value.strip()):
        raise ConfigError(f"{rule}, and this looks like the key itself: put the key in .env and only its variable's name here")
    if "=" in value or "\0" in value:
        raise ConfigError(f"{rule}, without = or a value: the key goes in .env")
    if any(c.isspace() or not c.isprintable() for c in value):
        raise ConfigError(f"{rule}, without spaces, line breaks or control characters")
    return value


def _model_id(value: object, name: str) -> str:
    """The id sent to the provider: the model's own name when `id:` is absent or left empty, never the text "None"."""
    if value is None:
        return name
    if isinstance(value, bool) or not isinstance(value, (str, int, float)) or not str(value).strip():
        raise ConfigError(f"models.{name}.id must be the model's id on its provider, such as gpt-4o-mini (got {value!r})")
    return str(value)


def _prefer(value, route: str) -> str:
    if value not in ("configured", "cheapest", "fastest"):
        raise ConfigError(f"route {route}: prefer must be configured, cheapest or fastest")
    return value


def _effort_value(value, where: str) -> str | None:
    """None when absent; else one of EFFORTS. The error names the key, the value and the allowed values."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in EFFORTS:
        raise ConfigError(f"{where} must be one of {', '.join(EFFORTS)} (got {value!r})")
    return value


def _user_path(where: str, path: str) -> str:
    """`path` with a leading ~ or ~user expanded. A ~user with no home on this machine is a ConfigError: on Linux
    and macOS Python raises RuntimeError for it, which would end the program with a traceback, and on Windows it
    guesses a folder beside your own home, so that folder must exist."""
    p = Path(path)
    head = p.parts[0] if p.parts else ""
    try:
        expanded = p.expanduser()
        missing = len(head) > 1 and head[0] == "~" and not os.path.isdir(Path(head).expanduser())
    except RuntimeError:
        missing = True
    if missing:
        raise ConfigError(f"{where}: {path!r} starts with a home folder this machine doesn't have; write the full "
                          "path, or ~/ for your own home")
    return str(expanded)


def _check_name(kind: str, name: object) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(f"invalid {kind} name: {name!r}")
    return name


def _check_url(name: str, url: object) -> str:
    if not isinstance(url, str):
        raise ConfigError(f"provider {name}: base_url must be a string")
    if any(c.isspace() or not c.isprintable() for c in url):
        raise ConfigError(f"provider {name}: base_url is not a valid URL: it holds a space, a line break or another "
                          "character that can't be part of an address")
    try:
        parsed = urlparse(url)  # a bad [IPv6] host raises ValueError here
    except ValueError as e:
        raise ConfigError(f"provider {name}: base_url is not a valid URL: {e}") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError(f"provider {name}: base_url must be http(s)://host/...")
    if parsed.username or parsed.password:
        raise ConfigError(f"provider {name}: credentials in base_url are not allowed")
    try:
        port_ok = parsed.port != 0  # reading .port raises ValueError for one that isn't a number up to 65535
    except ValueError:
        port_ok = False
    if not port_ok:
        raise ConfigError(f"provider {name}: base_url has a wrong port: after the host comes : and a number from 1 to "
                          "65535, then / (http://localhost:11434/v1)")
    try:
        httpx.Request("GET", url)  # what every call does with it: an address it refuses would end each one in a 500
    except (httpx.InvalidURL, ValueError):
        raise ConfigError(f"provider {name}: base_url is not a valid URL: look for a curly quote, a line break or "
                          "another odd character in it") from None
    if parsed.scheme == "http" and parsed.hostname not in LOCAL_HOSTS:
        raise ConfigError(
            f"provider {name}: plain http is only allowed for local hosts; use https"
        )
    return url.rstrip("/")


# The built-in vendors, each with every name under it (eu.api.openai.com). Read with the trust module's own list in
# tests/test_config_paths.py, so a vendor added there is refused here too.
_VENDOR_DOMAINS = ("openai.com", "anthropic.com", "openrouter.ai", "generativelanguage.googleapis.com")


def _vendor(url: str) -> str | None:
    """The vendor's host `url` goes to, else None. Read as the sender reads it: lower case, without a port."""
    host = httpx.URL(url).raw_host.decode("ascii", "replace").rstrip(".")
    return host if any(host == d or host.endswith("." + d) for d in _VENDOR_DOMAINS) else None


def _compile(patterns: list, where: str) -> tuple[re.Pattern, ...]:
    out = []
    for p in patterns or []:
        if not isinstance(p, str) or len(p) > 500:
            raise ConfigError(f"{where}: pattern must be a string under 500 chars")
        try:
            out.append(re.compile(p, re.IGNORECASE))
        except (re.error, OverflowError) as e:  # OverflowError: a{99999999999}
            raise ConfigError(f"{where}: bad regex {p!r}: {e}") from e
    return tuple(out)


# Sections where an unknown key is a warning. route_picker, reinforce and plan refuse one (they came later).
_WARN_SECTIONS = ("", "providers.<name>", "models.<name>", "routes.<name>", "embeddings", "privacy", "limits",
                  "logging")

# Typos that would fail open if ignored are read as the key they are closest to, so the config still loads and the
# prompts stay local: in a route, a key closest to local_only; under privacy, one closest to keywords or patterns.
# A typo of privacy.enabled or builtin_detectors is ignored: their default, on, is already the safe side.
_READ_AS_MEANT = {"routes.<name>": frozenset({"local_only"}), "privacy": frozenset({"keywords", "patterns"})}


def _nearest(key: str, section: str) -> str | None:
    near = difflib.get_close_matches(key, sorted(CONFIG_KEYS[section]), n=1, cutoff=0.6)
    return near[0] if near else None


def _typos_of(block: dict, section: str, key: str) -> list:
    """The unknown keys in `block` whose nearest known key is `key`, in file order."""
    return [k for k in block if str(k) not in CONFIG_KEYS[section] and _nearest(str(k), section) == key]


def _unknown_keys(raw: dict) -> tuple[str, ...]:
    """One line per key the loader would ignore, with the nearest known key when one is close (a typo)."""
    out = []

    def check(where: str, block, sec: str) -> None:
        if not isinstance(block, dict):
            return
        known = CONFIG_KEYS[sec]
        for key in block:
            if str(key) in known:
                continue
            near = _nearest(str(key), sec)
            if near in _READ_AS_MEANT.get(sec, ()):
                out.append(f"unknown key {where}{plain(str(key))} is read as {near}, so the prompts it covers stay local; "
                           f"rename it to {near}")
                continue
            hint = f"; did you mean {near}?" if near else f"; known keys here: {', '.join(sorted(known))}"
            out.append(f"unknown key {where}{plain(str(key))} is ignored{hint}")

    for sec in _WARN_SECTIONS:
        if sec == "":
            check("", raw, sec)
        elif sec.endswith(".<name>"):
            group = sec.removesuffix(".<name>")
            entries = raw.get(group)
            for name, block in (entries.items() if isinstance(entries, dict) else ()):
                check(f"{group}.{name}.", block, sec)
        else:
            check(f"{sec}.", raw.get(sec), sec)
    return tuple(out)


def parse_config(raw: dict) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    providers: dict[str, Provider] = {}
    for name, p in _mapping(raw.get("providers"), "providers").items():
        _check_name("provider", name)
        p = _mapping(p, f"providers.{name}", empty_ok=False)
        if "admin_key" in p:
            raise ConfigError(f"provider {name}: put the admin key in an env var and use admin_key_env")
        if "api_key" in p:
            raise ConfigError(
                f"provider {name}: put the key in an env var and use api_key_env"
            )
        providers[name] = Provider(
            name=name,
            base_url=_check_url(name, p.get("base_url")),
            api_key_env=_env_name(p.get("api_key_env"), f"providers.{name}.api_key_env"),
            admin_key_env=_env_name(p.get("admin_key_env"), f"providers.{name}.admin_key_env"),
            local=_flag(p.get("local"), f"providers.{name}.local", False),
            stream_usage=_flag(p.get("stream_usage"), f"providers.{name}.stream_usage", True),
            cache_claude=_flag(p.get("cache_claude"), f"providers.{name}.cache_claude", True),
        )
        if providers[name].local and (vendor := _vendor(providers[name].base_url)):
            raise ConfigError(f"providers.{name}.local: true, but base_url is at {vendor}, a cloud vendor: a local "
                              "provider has no spending cap and gets the prompts that must stay on your machine. "
                              "Remove `local: true`, or point base_url at your own server")
    if not providers:
        raise ConfigError("at least one provider is required")
    envvars.admit(n for p in providers.values() for n in (p.api_key_env, p.admin_key_env))

    models: dict[str, Model] = {}
    for name, m in _mapping(raw.get("models"), "models").items():
        _check_name("model", name)
        m = _mapping(m, f"models.{name}", empty_ok=False)
        if name == "auto" or name.startswith("route/"):
            raise ConfigError(f"model name {name!r} is reserved")
        if not isinstance(m.get("provider"), str) or m.get("provider") not in providers:
            raise ConfigError(f"model {name}: unknown provider {m.get('provider')!r}")
        models[name] = Model(
            name=name,
            provider=m["provider"],
            upstream_id=_model_id(m.get("id"), name),
            capabilities=frozenset(_strings(m.get("capabilities"), f"models.{name}.capabilities")),
            context_tokens=_number(m.get("context_tokens", 8192), f"models.{name}.context_tokens", int, minimum=1),
            efforts=_effort_levels(m.get("efforts"), f"models.{name}.efforts"),
            window_set="context_tokens" in m,
        )
    if not models:
        raise ConfigError("at least one model is required")

    routes: dict[str, Route] = {}
    for name, r in _mapping(raw.get("routes"), "routes").items():
        _check_name("route", name)
        r = _mapping(r, f"routes.{name}", empty_ok=False)
        rmodels = _list(r.get("models"), f"routes.{name}.models")
        for mn in rmodels:
            if not isinstance(mn, str) or mn not in models:
                raise ConfigError(f"route {name}: unknown model {mn!r}")
        rmodels = tuple(dict.fromkeys(rmodels))  # a model listed twice is tried once, in its first place
        if not rmodels:
            raise ConfigError(f"route {name}: needs at least one model")
        routes[name] = Route(
            name=name,
            description=str(r.get("description") or ""),  # `description:` left empty is None, not "None"
            models=rmodels,
            keywords=_words(r.get("keywords"), f"routes.{name}.keywords"),
            patterns=_compile(_list(r.get("patterns"), f"routes.{name}.patterns"), f"route {name}"),
            examples=_strings(r.get("examples"), f"routes.{name}.examples"),
            local_only=_flag(r.get("local_only"), f"routes.{name}.local_only", False)
            or any(_flag(r[k], f"routes.{name}.{k}", False) for k in _typos_of(r, "routes.<name>", "local_only")),
            tool_keywords=_words(r.get("tool_keywords"), f"routes.{name}.tool_keywords"),
            prefer=_prefer(r.get("prefer", "configured"), name),
            effort=_effort_value(r.get("effort"), f"routes.{name}.effort"),
        )
    default_route = raw.get("default_route")
    if not isinstance(default_route, str) or default_route not in routes:
        raise ConfigError("default_route must name one of the routes")

    emb = None
    if raw.get("embeddings"):
        e = _mapping(raw["embeddings"], "embeddings")
        if not isinstance(e.get("provider"), str) or e.get("provider") not in providers:
            raise ConfigError("embeddings.provider must name a provider")
        if not providers[e["provider"]].local:
            # Embedding the prompt sends it somewhere; keep that local.
            raise ConfigError("embeddings.provider must be a local provider")
        if not isinstance(e.get("model"), str) or not e["model"]:
            raise ConfigError("embeddings.model must be the embedding model's id on that provider, e.g. nomic-embed-text")
        emb = Embeddings(e["provider"], e["model"],
                         _number(e.get("threshold", DEFAULT_EMBEDDINGS_THRESHOLD), "embeddings.threshold"),
                         threshold_given="threshold" in e)

    pv = _mapping(raw.get("privacy"), "privacy")
    pv_keywords = list(_list(pv.get("keywords"), "privacy.keywords"))
    pv_patterns = list(_list(pv.get("patterns"), "privacy.patterns"))
    for k in _typos_of(pv, "privacy", "keywords"):
        pv_keywords += _list(pv[k], f"privacy.{k}")
    for k in _typos_of(pv, "privacy", "patterns"):
        pv_patterns += _list(pv[k], f"privacy.{k}")
    privacy = Privacy(
        enabled=_flag(pv.get("enabled"), "privacy.enabled", True),
        builtin_detectors=_flag(pv.get("builtin_detectors"), "privacy.builtin_detectors", True),
        keywords=_words(pv_keywords, "privacy.keywords"),
        patterns=_compile(pv_patterns, "privacy"),
    )

    lm = _mapping(raw.get("limits"), "limits")
    upstream = _number(lm.get("upstream_timeout_s", Limits.upstream_timeout_s), "limits.upstream_timeout_s", above=0)
    limits = Limits(
        max_body_bytes=_number(lm.get("max_body_bytes", Limits.max_body_bytes), "limits.max_body_bytes", int, minimum=1),
        upstream_timeout_s=upstream,
        max_fallbacks=_number(lm.get("max_fallbacks", Limits.max_fallbacks), "limits.max_fallbacks", int, minimum=0),
        session_ttl_s=_number(lm.get("session_ttl_s", Limits.session_ttl_s), "limits.session_ttl_s", int, minimum=0),
        # Unset, it never cuts a wait that upstream_timeout_s allows: a slow local model raised to 600 s keeps them.
        total_timeout_s=_number(lm.get("total_timeout_s", max(Limits.total_timeout_s, upstream)),
                                "limits.total_timeout_s"),
    )
    if not limits.total_timeout_s > 0:
        raise ConfigError(f"limits.total_timeout_s must be a number of seconds above 0 (got {limits.total_timeout_s})")
    limit_warnings = ()
    if "total_timeout_s" in lm and limits.total_timeout_s < limits.upstream_timeout_s:
        t, u = f"{limits.total_timeout_s:g}", f"{limits.upstream_timeout_s:g}"
        limit_warnings = (f"limits.total_timeout_s ({t}) is below limits.upstream_timeout_s ({u}): no request waits "
                          f"more than {t} s for an answer to start, so no model gets its {u} s. Raise total_timeout_s, "
                          f"or remove it and it follows upstream_timeout_s",)
    lg = _mapping(raw.get("logging"), "logging")
    logging = Logging(path=_log_path(lg.get("path", Logging.path)), log_prompts=_flag(lg.get("log_prompts"), "logging.log_prompts", False),
                      show_work_in_reply=_flag(lg.get("show_work_in_reply"), "logging.show_work_in_reply", False))

    facts = raw.get("facts")
    if facts is not None and not isinstance(facts, str):
        raise ConfigError("facts must be the path of a provider-facts file")
    facts = _user_path("facts", facts) if facts else None

    picker = _parse_route_picker(raw.get("route_picker"), providers, routes)
    effort = _parse_effort(raw.get("effort"))
    effort_warnings = ()
    if effort.claude_code != "off" and not (picker and picker.shadow_claude_code):
        effort_warnings = (f"effort.claude_code is {effort.claude_code}, but the effort picks run with the Claude Code "
                           f"shadow counts: set route_picker.shadow_claude_code: true too, or nothing is picked",)
    if effort.routed == "apply" and not facts and any(not providers[m.provider].local and not m.efforts
                                                        for m in models.values()):
        effort_warnings += ("effort.routed is apply, but no facts file is set (facts:): which effort levels a cloud "
                            "model accepts comes from it, so no effort is sent to cloud models (a local Ollama "
                            "server is asked itself)",)
    if effort.openrouter_levels:
        on_openrouter = any((urlparse(p.base_url).hostname or "").lower() == "openrouter.ai"
                            for p in providers.values())
        if effort.routed != "apply" or not on_openrouter:
            why = "effort.routed is off" if effort.routed != "apply" else "no provider's base_url is on openrouter.ai"
            effort_warnings += (f"effort.openrouter_levels is true, but {why}, so the model list is never read",)
    for m in models.values():
        host = (urlparse(providers[m.provider].base_url).hostname or "").lower()
        if m.efforts and host == "api.anthropic.com":
            effort_warnings += (f"models.{m.name}.efforts has no effect: Anthropic's OpenAI-compatible endpoint "
                                f"ignores reasoning_effort, so none is sent there",)
        elif m.efforts and effort.routed != "apply":
            effort_warnings += (f"models.{m.name}.efforts is set, but effort.routed is off, so no effort is sent",)
    cache_warnings = tuple(f"providers.{p.name}.cache_claude has no effect: Trioditis asks for caching only at openrouter.ai"
                           for p in providers.values()
                           if raw["providers"][p.name].get("cache_claude") and not at_openrouter(p.base_url))
    return Config(providers, models, routes, default_route, embeddings=emb, route_picker=picker,
                  reinforce=_parse_reinforce(raw.get("reinforce")),
                  privacy=privacy, limits=limits, logging=logging, facts=facts, plan=parse_plan(raw.get("plan")),
                  effort=effort, warnings=_unknown_keys(raw) + envvars.refused_warnings() + limit_warnings + effort_warnings + cache_warnings)


def _parse_route_picker(raw, providers: dict[str, Provider], routes: dict[str, Route]) -> RoutePicker | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("route_picker must be a mapping with provider and model, or absent (off)")
    unknown = set(raw) - ROUTE_PICKER_KEYS
    if unknown:
        raise ConfigError(f"route_picker: unknown key(s) {', '.join(sorted(plain(str(k)) for k in unknown))}; use provider, model, timeout_ms, "
                          "max_chars, shadow_claude_code, keep_alive_minutes, long_prompts")
    prov = raw.get("provider")
    if not isinstance(prov, str) or prov not in providers:
        raise ConfigError(f"route_picker.provider must name a provider (got {prov!r})")
    if not providers[prov].local:
        # The picker reads every first `auto` prompt, sensitive ones included; keep that local.
        raise ConfigError(f"route_picker.provider {prov} is not local: the picker reads every first prompt, "
                          f"sensitive ones too, so it must be a provider with local: true")
    model = raw.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError("route_picker.model must be the model id on that provider, e.g. qwen2.5-coder:7b")
    timeout = raw.get("timeout_ms", RoutePicker.timeout_ms)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 100 <= timeout <= 60_000:
        raise ConfigError(f"route_picker.timeout_ms must be a whole number from 100 to 60000 (got {timeout!r})")
    max_chars = raw.get("max_chars", RoutePicker.max_chars)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 1 <= max_chars <= PICKER_TEXT_CHARS:
        raise ConfigError(f"route_picker.max_chars must be a whole number from 1 to {PICKER_TEXT_CHARS} "
                          f"(the picker reads that much of a prompt; got {max_chars!r})")
    without = [n for n, r in routes.items() if not r.description.strip()]
    if without:
        raise ConfigError(f"route {without[0]}: needs a description, because route_picker chooses from the "
                          f"route descriptions")
    shadow = raw.get("shadow_claude_code", False)
    if not isinstance(shadow, bool):
        raise ConfigError(f"route_picker.shadow_claude_code must be true or false (got {shadow!r})")
    keep = raw.get("keep_alive_minutes")
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or not 1 <= keep <= KEEP_ALIVE_MAX_MINUTES):
        raise ConfigError(f"route_picker.keep_alive_minutes must be a whole number from 1 to {KEEP_ALIVE_MAX_MINUTES} "
                          f"(minutes the picker's model stays loaded after each call), or absent; got {keep!r}")
    if keep is not None and not providers[prov].base_url.rstrip("/").endswith("/v1"):
        raise ConfigError(f"route_picker.keep_alive_minutes asks Ollama's /api/generate, beside a base_url that "
                          f"ends in /v1; provider {prov}'s base_url does not, so remove the setting")
    long_prompts = raw.get("long_prompts", RoutePicker.long_prompts)
    if long_prompts not in LONG_PROMPTS:
        raise ConfigError(f"route_picker.long_prompts must be skip (prompts over max_chars skip the picker) or cut "
                          f"(the picker reads their first max_chars characters); got {long_prompts!r}")
    return RoutePicker(prov, model.strip(), timeout, max_chars, shadow, keep_alive_minutes=keep,
                       long_prompts=long_prompts)


def _parse_effort(raw) -> EffortSettings:
    if raw is None:
        return EffortSettings()
    if not isinstance(raw, dict):
        raise ConfigError("effort must be a mapping with claude_code, ceiling, routed and openrouter_levels, or "
                          "absent (off)")
    unknown = set(raw) - EFFORT_KEYS
    if unknown:
        raise ConfigError(f"effort: unknown key(s) {', '.join(sorted(plain(str(k)) for k in unknown))}; "
                          "use claude_code, ceiling, routed, openrouter_levels")
    mode = raw.get("claude_code", EffortSettings.claude_code)
    if mode is False:  # YAML 1.1 reads an unquoted `off` as false
        mode = "off"
    if not isinstance(mode, str) or mode not in EFFORT_MODES:
        raise ConfigError(f"effort.claude_code must be one of {', '.join(EFFORT_MODES)} (got {mode!r})")
    ceiling = _effort_value(raw.get("ceiling", EffortSettings.ceiling), "effort.ceiling")
    routed = raw.get("routed", EffortSettings.routed)
    if routed is False:
        routed = "off"
    if not isinstance(routed, str) or routed not in ROUTED_EFFORT_MODES:
        raise ConfigError(f"effort.routed must be one of {', '.join(ROUTED_EFFORT_MODES)} (got {routed!r})")
    return EffortSettings(mode, ceiling or EffortSettings.ceiling, routed,
                          _flag(raw.get("openrouter_levels"), "effort.openrouter_levels", False))


def _parse_reinforce(raw) -> Reinforce | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("reinforce must be a mapping with labels, or absent (off)")
    unknown = set(raw) - REINFORCE_KEYS
    if unknown:
        raise ConfigError(f"reinforce: unknown key(s) {', '.join(sorted(plain(str(k)) for k in unknown))}; use labels")
    labels = raw.get("labels")
    if not isinstance(labels, str) or not labels.strip():
        raise ConfigError("reinforce.labels must be the path of the labelled gate set, a CSV with the columns "
                          "prompt and expected_route (e.g. ~/routing/labels.csv)")
    return Reinforce(_user_path("reinforce.labels", labels.strip()))


_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def parse_plan(raw) -> PlanSettings:
    if raw is None:
        return PlanSettings()
    if not isinstance(raw, dict):
        raise ConfigError("plan must be a mapping with claude_code, meter_file and person")
    unknown = set(raw) - PLAN_KEYS
    if unknown:
        raise ConfigError(f"plan: unknown key(s) {', '.join(sorted(plain(str(k)) for k in unknown))}; use claude_code, meter_file, person")
    meter = raw.get("meter_file")
    if meter is not None and not isinstance(meter, str):
        raise ConfigError("plan.meter_file must be the path of a meter readings file")
    person = raw.get("person")
    if person is not None and not (isinstance(person, str) and _LABEL.match(person)):
        raise ConfigError("plan.person must be a short label (letters, digits, . _ -), not a sentence")
    return PlanSettings(claude_code=_flag(raw.get("claude_code"), "plan.claude_code", False),
                        meter_file=_user_path("plan.meter_file", meter) if meter else None, person=person)


def _written_twice(root: yaml.Node | None) -> tuple[str, int] | None:
    """The first key some mapping holds twice, with the line of its second place. YAML loaders keep the last one
    without a word, so a second `privacy:` section would drop the first one's keywords. A key that overrides one
    merged in with `<<` is written once."""
    queue, seen = [root], set()
    while queue:
        node = queue.pop(0)
        if id(node) in seen:  # an alias: the same node again, possibly inside itself
            continue
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            queue += node.value
        elif isinstance(node, yaml.MappingNode):
            keys = set()
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.tag != "tag:yaml.org,2002:merge":
                    if (key.tag, key.value) in keys:
                        return key.value, key.start_mark.line + 1
                    keys.add((key.tag, key.value))
                queue.append(value)
    return None


def _unreadable_line(text: str) -> int | None:
    """The line of the first plain value that YAML can't turn into the date or number it looks like."""
    loader = yaml.SafeLoader("")
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.ScalarEvent) and event.implicit[0]:
            tag = loader.resolve(yaml.ScalarNode, event.value, event.implicit)
            try:
                loader.construct_object(yaml.ScalarNode(tag, event.value))
            except ValueError:
                return event.start_mark.line + 1
            except yaml.YAMLError:  # `<<` and `=`, which only mean something in their place
                continue
    return None


def _read_yaml(path: Path):
    """safe_load of the file, with a syntax error as one ConfigError line that names the line and column."""
    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        twice = _written_twice(yaml.compose(text, Loader=yaml.SafeLoader))
    except UnicodeDecodeError:
        raise ConfigError("the file is not UTF-8 text: save it as UTF-8 (in Notepad: Save As, Encoding: UTF-8)") from None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        problem = getattr(e, "problem", None) or str(e).splitlines()[0]
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        raise ConfigError(f"YAML syntax error{where}: {problem}. Check the indentation and brackets there "
                          f"(spaces only, no tabs)") from None
    except ValueError:  # an unquoted value in the shape of a date or a number that can't exist, such as 2026-13-45
        line = _unreadable_line(text)
        raise ConfigError(f"the value{f' at line {line}' if line else ''} looks like a date or a number and is not a "
                          "possible one: if it is text, put it in quotes") from None
    if twice:
        raise ConfigError(f"the key {twice[0]!r} is written twice (the second at line {twice[1]}); YAML keeps only the "
                          "last one, so join them into one")
    return data


def key_warnings(cfg: Config) -> list[str]:
    """For `check` and `serve`: each variable whose key can't be sent, by name only. Read when asked, since
    keys live in the environment."""
    out = []
    for p in cfg.providers.values():
        for variable, effect in ((p.api_key_env, f"requests to provider {p.name} fail"),
                                 (p.admin_key_env, f"the account spend of {p.name} is not read")):
            if variable and unsendable(os.environ.get(variable, "")):
                out.append(f"${variable} holds a character that can't be sent in a key, often a curly quote or an "
                           f"invisible space copied along with it, so {effect}. Delete that character or "
                           f"copy the key again")
    return out


def load_plan_settings(path: str | Path) -> PlanSettings:
    """Only the `plan:` section, so `plan import` works with a config that has other problems."""
    p = Path(path)
    if not p.is_file():
        return PlanSettings()
    raw = _read_yaml(p) or {}
    return parse_plan(raw.get("plan") if isinstance(raw, dict) else None)


def privacy_note(privacy: Privacy, file: str) -> str | None:
    """One line when `file`, the config, switches the privacy check or its built-in detectors off; None otherwise.
    It never holds a keyword or pattern."""
    if not privacy.enabled:
        what = "the whole privacy check"
    elif not privacy.builtin_detectors:
        what = "every built-in detector"
    else:
        return None
    return f"{plain(file)} switches off {what}: private text can go to a cloud model"


def load_config(path: str | Path) -> Config:
    from . import trust  # it reads envvars and the data folder; here, so every command that loads a file asks

    raw = _read_yaml(Path(path))
    try:
        cfg = trust.apply(parse_config(raw), path)
        note = privacy_note(cfg.privacy, os.path.abspath(path))
        return replace(cfg, file=Path(path).name, warnings=(*([note] if note else []), *cfg.warnings))
    except ConfigError:
        raise
    except (TypeError, AttributeError, KeyError, ValueError) as e:
        # A shape parse_config doesn't check by name yet: still one line, not a traceback.
        raise ConfigError(f"a value has the wrong type or is missing ({type(e).__name__}: {e}); "
                          f"compare that part with config.example.yaml") from None
