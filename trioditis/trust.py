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
import hashlib
import json
import os
import re
import shlex
import shutil
from pathlib import Path

import httpx

from trioditis_metrics.home import data_home, owned_names

from . import envvars
from .envvars import env
from .privatefile import private_dir, write_private

# The one place that decides between stopping and warning. False = warn and send as before.
ENFORCE = True

# .invalid never resolves (RFC 6761): a sender that forgets to ask `available()` still reaches nobody.
HELD_URL = "https://held.invalid/v1"

# How a refusal over unconfirmed data begins: the router sends such a message as it is.
HELD_LEAD = "cloud calls are held"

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


# Up to 1.4.0 a `.env` could say where data is kept. Who did that would now start with the default caps and a count of $0,
# so cloud calls are held until they point back at their data or say that they go on with the one in use.
_DATABASE = "TRIODITIS_DATABASE_URL"
_FOLDERS = ("TRIODITIS_HOME", "HLIDSKJALV_HOME")
_CAPS_AND_COUNT = ("metrics.db", "budget.json", "prices.json")


@dataclasses.dataclass(frozen=True)
class MoneyHold:
    """Asked before each cloud call: the message while nobody has confirmed, else None. `entry` is what a
    confirmation is saved as, in trusted.json or TRIODITIS_TRUST."""
    config: Path
    entry: str
    message: str

    def __call__(self) -> str | None:
        allowed, broken = saved(self.config)
        if self.entry in allowed | set((env("TRUST") or "").split()):
            return None
        return f"{self.message}\n  {broken}" if broken else self.message


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def _setting(name: str, value: str) -> str:
    """The line that sets a variable in the shell that will start Trioditis."""
    if os.name == "nt":
        return f"$env:{name} = '" + value.replace("'", "''") + "'"
    return f"export {name}={shlex.quote(value)}"


def money_hold(config: Path) -> MoneyHold | None:
    """None unless `.env` names a data folder or a database that is not the one in use and may hold earlier spending."""
    unread = envvars.unread((*_FOLDERS, _DATABASE))
    database = unread.pop(_DATABASE, None)
    if database and not database[0].strip():
        database = None
    now, old = data_home(), None
    if unread:
        try:
            was = data_home({**os.environ, **{name: value for name, (value, _) in unread.items()}})
            if any(n in _CAPS_AND_COUNT and not _same_file(was / n, now / n) for n in owned_names(was)):
                old = was.resolve()
        except (OSError, RuntimeError, ValueError):
            pass  # no folder can be meant by that value: there is nothing to lose
    if old is None and database is None:
        return None
    entry = "current-data:" + hashlib.sha256(json.dumps([str(old), bool(database)]).encode()).hexdigest()[:32]
    return MoneyHold(config, entry, _held_message(config, now.resolve(), old, unread if old else {}, database))


def _held_message(config: Path, now: Path, old: Path | None, folders: dict, database: tuple[str, int] | None) -> str:
    """What changed, where the earlier data is, and the line for each choice. The database's address is never printed."""
    file = envvars.file()
    named = [(name, line) for name, (_, line) in folders.items()] + ([(_DATABASE, database[1])] if database else [])
    lines = " and ".join(f"line {line} ({name})" for name, line in named)
    out = [f"{HELD_LEAD} until you say which data to go on with. Since 1.5.0 a .env no longer sets where data is kept, "
           f"so {_plain(file)} {lines} {'is' if len(named) == 1 else 'are'} not read.",
           f"  In use now: {_plain(str(now))}, with its own caps and spending count."]
    keep = []
    if old:
        out.append(f"  Your earlier data (caps, prices, spending record) is in {_plain(str(old))}")
        for name, (value, line) in folders.items():
            value = os.path.abspath(os.path.expanduser(value))
            keep.append(_setting(name, value) if value.isprintable() else
                        f"(set {name} to the path on line {line}: it has characters that can't be shown here)")
    if database:
        out.append(f"  Your earlier spending record is in the database whose address is on line {database[1]}.")
        keep.append(_setting(_DATABASE, f"<the address on line {database[1]} of that file>"))
    out.append("  To keep using it, set this in the shell or service that starts Trioditis, then start Trioditis again:")
    out += [f"    {line}" for line in keep]
    if database or old.is_relative_to(Path(file).parent.resolve()):
        out.append("  If you did not write that .env, do not do that: it would be someone else's data.")
    chdir, then = f"cd {shlex.quote(os.getcwd())}", ";" if os.name == "nt" else " &&"
    env_file = env("ENV_FILE")  # the command has to read the same file, or it finds nothing held
    before = f"{_setting('TRIODITIS_ENV_FILE', env_file)}{then} " if env_file else ""
    out.append("  Or go on with the data in use now (earlier spending does not count there): run")
    out.append(f"    {chdir}{then} {before}{command()} --config {shlex.quote(str(config))} trust --current-data")
    empty = [f"{name}={shlex.quote(str(now))}" for name in folders] + ([f"{_DATABASE}="] if database else [])
    out.append(f"  In a service or container, setting {' and '.join(empty)} where it starts says the same.")
    out.append("  Local models keep working.")
    return "\n".join(out)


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
    hold = money_hold(Path(path).resolve())
    money = (held,) if hold and (held := hold()) else ()
    if not lines:
        return dataclasses.replace(cfg, money_hold=hold, warnings=(*money, *cfg.warnings)) if hold else cfg
    # One line for all of them, keeping what the variable holds now: a second line would replace the first.
    every = " ".join(_plain(a) for a in dict.fromkeys([*(env("TRUST") or "").split(), *missing]))
    lines.append(f"In a service or container, set this one line where it starts:  TRIODITIS_TRUST={shlex.quote(every)}")
    if broken:
        lines.insert(0, broken)
    return dataclasses.replace(cfg, providers=providers, money_hold=hold, warnings=(*money, *lines, *cfg.warnings))


def run(cfg, args) -> str:
    """`trioditis trust NAME`, `trust --current-data`, and each with `--remove`."""
    current_data = getattr(args, "current_data", False)
    if bool(args.provider) == current_data:
        raise SystemExit("error: give one provider's name, or --current-data")
    if current_data:
        return _current_data(cfg.money_hold, args)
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


def _current_data(hold: MoneyHold | None, args) -> str:
    if hold is None:
        return ("Nothing is held: the .env read here names no data folder or database that is left unused. "
                "Nothing was saved.")
    allowed, broken = saved(args.config)
    if broken:
        raise SystemExit(f"error: {broken}")
    if args.remove:
        save(allowed - {hold.entry})
        return "Taken back: cloud calls are held again until you confirm."
    save(allowed | {hold.entry})
    return (f"Saved in {trust_file()}: cloud calls go on with the caps and count of {data_home().resolve()}. "
            f"Earlier spending does not count there.\nTo undo: {command()} --config {shlex.quote(str(args.config))} "
            "trust --remove --current-data")
