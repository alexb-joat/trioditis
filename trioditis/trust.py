# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Which key may go to which address.

A config.yaml sits in whatever folder Trioditis is started in, which may be someone else's, and it names both a key
variable and the address the key is sent to. So a pair (variable or none, address) is used only when it is built in or
the user allowed it on this computer: in trusted.json in the data folder, or in TRIODITIS_TRUST from the shell or
service that starts Trioditis (never from .env). A provider with any other pair is held: no key, no prompt, no probe.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import shutil
from pathlib import Path

import httpx

from trioditis_metrics.home import data_home

from .envvars import env
from .privatefile import private_dir, write_private

# The one place that decides between stopping and warning. False = warn and send as before.
ENFORCE = True

# .invalid never resolves (RFC 6761): a sender that forgets to ask `available()` still reaches nobody.
HELD_URL = "https://held.invalid/v1"

# This computer, under the names the config accepts for plain http: any variable, or none.
_THIS_COMPUTER = {b"localhost", b"127.0.0.1", b"::1", b"host.docker.internal"}

# A vendor's own address (https, port 443, this exact host) with the vendor's own variable names, or with no key.
_VENDORS = {
    b"api.openai.com": {"OPENAI_API_KEY", "OPENAI_ADMIN_KEY"},
    b"api.anthropic.com": {"ANTHROPIC_API_KEY", "ANTHROPIC_ADMIN_KEY"},
    b"openrouter.ai": {"OPENROUTER_API_KEY", "OPENROUTER_MANAGEMENT_KEY"},
    b"generativelanguage.googleapis.com": {"GEMINI_API_KEY", "GOOGLE_API_KEY"},
}


def built_in(variable: str | None, url: str) -> bool:
    parsed = httpx.URL(url)  # the same reading of the address as the one that sends the request
    if parsed.raw_host in _THIS_COMPUTER:
        return True
    names = _VENDORS.get(parsed.raw_host)
    return names is not None and parsed.scheme == "https" and parsed.port is None and (not variable or variable in names)


def pair(variable: str | None, url: str) -> str:
    return f"{variable}@{url}" if variable else url


def trust_file() -> Path:
    return data_home() / "trusted.json"


def _brought_along(path: Path, config: Path) -> str | None:
    """Why this trust file may have come with the folder it would vouch for. The default data folder is the user's own;
    one named in the environment counts only as a full path outside the config's folder."""
    named = os.environ.get("TRIODITIS_HOME") or os.environ.get("HLIDSKJALV_HOME")
    if not named:
        return None
    full = Path(named).expanduser().is_absolute()
    if full and not path.resolve().is_relative_to(config.resolve().parent):
        return None
    where = f"is inside the folder of {config}" if full else "is a relative path"
    return (f"{path} is not used: the data folder {where}, so the folder of the config could have brought the file. Set "
            "TRIODITIS_HOME to a full path outside that folder and move the data folder's files there, or use "
            "TRIODITIS_TRUST. Moved without its files, the spending count starts at zero")


def saved(config: str | Path) -> tuple[set[str], str | None]:
    """The pairs in trusted.json, and why it is not used (then it allows nothing)."""
    path = trust_file()
    refused = _brought_along(path, Path(config))
    if refused:
        return set(), refused
    try:
        allowed = json.loads(path.read_text(encoding="utf-8"))["allowed"]
        if not isinstance(allowed, list) or not all(isinstance(a, str) for a in allowed):
            raise ValueError("not a list of pairs")
    except FileNotFoundError:
        return set(), None
    except (OSError, ValueError, KeyError, TypeError):
        return set(), f"{path} can't be read, so it allows nothing: repair or remove it"
    return set(allowed), None


def save(allowed: set[str]) -> None:
    path = trust_file()
    private_dir(path.parent)
    write_private(path, json.dumps({"allowed": sorted(allowed)}, indent=2) + "\n")


def pairs(provider) -> list[tuple[str | None, str]]:
    """Each (variable or none, address) this provider would use."""
    url = provider.held_url or provider.base_url
    names = [n for n in (provider.api_key_env, provider.admin_key_env) if n]
    if not provider.api_key_env:
        names.insert(0, None)  # prompts go there with no key
    return [(n, url) for n in names]


def _plain(text: str) -> str:
    """A variable name or address from a stranger's file, safe to print: no terminal control characters."""
    return text if text.isprintable() else ascii(text)


def _lookalike(url: str) -> str:
    """A line for an address whose letters are not the plain ones they may pass for: the name that is really asked for."""
    host = httpx.URL(url).raw_host.decode("ascii")
    if not any(label.startswith("xn--") for label in host.split(".")):
        return ""
    return (f"\n  Its real name is {host}: letters in it can look like other letters. It is not a vendor's address, "
            "whatever it looks like.")


def command() -> str:
    """How to type Trioditis here: the Docker image and a bare clone have no `trioditis` command."""
    return "trioditis" if shutil.which("trioditis") else "python -m trioditis"


def _message(provider, wanted: list[tuple[str | None, str]], config: Path) -> str:
    url = _plain(provider.base_url)
    keys = " and ".join(f"${_plain(n)}" for n, _ in wanted if n)
    what = f"{keys} and your prompts" if keys else "your prompts"
    out = (f"provider {provider.name} is {'off' if ENFORCE else 'not allowed yet'}: {_plain(str(config))} would send "
           f"{what} to {url}, and you have not allowed that.{_lookalike(provider.base_url)}\n"
           f"  If you wrote this config or trust it:  {command()} --config {shlex.quote(str(config))} trust {provider.name}\n"
           "  If you do not know this address, do not allow it.")
    if provider.local:
        out += "\n  It is marked local: true, so prompts your rules keep local would go there too."
    if not ENFORCE:
        out += "\n  For now it is still sent; a later release will stop it."
    return out


def apply(cfg, path: str | Path):
    """The config with every provider that has a pair nobody allowed held, and a warning for each."""
    from_file, broken = saved(path)
    allowed = from_file | set((env("TRUST") or "").split())
    providers, lines, missing = dict(cfg.providers), [], []
    for name, p in cfg.providers.items():
        wanted = [(n, u) for n, u in pairs(p) if not built_in(n, u) and pair(n, u) not in allowed]
        if not wanted:
            continue
        lines.append(_message(p, wanted, Path(path).resolve()))
        missing += [pair(n, u) for n, u in wanted]
        if ENFORCE:
            providers[name] = dataclasses.replace(p, base_url=HELD_URL, held_url=p.base_url)
    if not lines:
        return cfg
    # One line for all of them, keeping what the variable holds now: a second line would replace the first.
    every = " ".join(_plain(a) for a in dict.fromkeys([*(env("TRUST") or "").split(), *missing]))
    lines.append(f"In a service or container, set this one line where it starts:  TRIODITIS_TRUST={shlex.quote(every)}")
    if broken:
        lines.insert(0, broken)
    return dataclasses.replace(cfg, providers=providers, warnings=(*lines, *cfg.warnings))


def run(cfg, args) -> str:
    """`trioditis trust NAME` and `trust --remove NAME`."""
    provider = cfg.providers.get(args.provider)
    if provider is None:
        raise SystemExit(f"no provider {args.provider!r} in {args.config}; it has: {', '.join(cfg.providers)}")
    wanted = [(n, u) for n, u in pairs(provider) if not built_in(n, u)]
    if not wanted:
        return f"{provider.name} already goes to a known address. Nothing to allow."
    for variable, _ in wanted:
        if variable and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            raise SystemExit(f"{ascii(variable)} is not a variable name; nothing was changed")
    allowed, broken = saved(args.config)
    if broken:
        raise SystemExit(f"error: {broken}")
    entries = {pair(n, u) for n, u in wanted}
    keys = " and ".join(f"${n}" for n, _ in wanted if n)
    what = f"{keys} and your prompts" if keys else "your prompts"
    url = _plain(wanted[0][1])
    warning = _lookalike(wanted[0][1])
    if args.remove:
        save(allowed - entries)
        return f"No longer allowed: {what} to {url}. Restart Trioditis to use this."
    save(allowed | entries)
    return (f"Allowed on this computer: {what} may go to {url}.{warning}\n"
            f"Saved in {trust_file()}. To undo: {command()} --config {shlex.quote(str(args.config))} trust --remove "
            f"{provider.name}\nRestart Trioditis to use it.")
