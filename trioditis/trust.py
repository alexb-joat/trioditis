# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Which key may go to which address.

A config.yaml sits in whatever folder Trioditis is started in, which may be someone else's, and it names both a key
variable and the address the key is sent to. So a pair (variable or none, address) is used only when it is built in or
the user allowed it on this computer: in trusted.json in the data folder, or in TRIODITIS_TRUST from the shell or
service that starts Trioditis (never from .env). A provider with any other pair is held: no key, no prompt, no probe.
A provider marked `local: true` elsewhere than on this computer needs a permission of its own, `local=` before the pair:
the caps don't count it, and the prompts that must stay local go to it.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx

from trioditis_metrics.home import data_home

from . import envvars
from .envvars import env
from .privatefile import LONGEST, private_dir, too_long, write_private
from .privatefile import plain as _plain

# The one place that decides between stopping and warning. False = warn and send as before.
ENFORCE = True

# .invalid never resolves (RFC 6761): a sender that forgets to ask `available()` still reaches nobody.
HELD_URL = "https://held.invalid/v1"

# How a refusal over unconfirmed data begins.
HELD_LEAD = "routed cloud calls are held"

# All that a client of the router is told: it may be on another computer, or a coding agent that would run the line itself.
HELD_SHORT = f"{HELD_LEAD}; run `trioditis check` on the router's computer"

# This computer, under the names the config accepts for plain http: any variable, or none.
_THIS_COMPUTER = {b"localhost", b"127.0.0.1", b"::1", b"host.docker.internal"}

# A vendor's own address (https, port 443, this exact host) with the vendor's own variable names, or with no key.
_VENDORS = {
    b"api.openai.com": {"OPENAI_API_KEY", "OPENAI_ADMIN_KEY"},
    b"api.anthropic.com": {"ANTHROPIC_API_KEY", "ANTHROPIC_ADMIN_KEY"},
    b"openrouter.ai": {"OPENROUTER_API_KEY", "OPENROUTER_MANAGEMENT_KEY"},
    b"generativelanguage.googleapis.com": {"GEMINI_API_KEY", "GOOGLE_API_KEY"},
}


def built_in(variable: str | None, url: str, local: bool = False) -> bool:
    parsed = httpx.URL(url)  # the same reading of the address as the one that sends the request
    if parsed.raw_host in _THIS_COMPUTER:
        return True
    if local:
        return False
    names = _VENDORS.get(parsed.raw_host)
    return names is not None and parsed.scheme == "https" and parsed.port is None and (not variable or variable in names)


def pair(variable: str | None, url: str, local: bool = False) -> str:
    return ("local=" if local else "") + (f"{variable}@{url}" if variable else url)


def _is_allowed(variable: str | None, url: str, local: bool, allowed: set[str]) -> bool:
    """Allowed as local covers the same pair as a cloud provider, which gets less; not the other way round."""
    return pair(variable, url, True) in allowed or (not local and pair(variable, url) in allowed)


def trust_file() -> Path:
    return data_home() / "trusted.json"


def _inside(folder: Path, config: Path) -> str | None:
    """Which folder that somebody else may have written holds this data folder: the config's, or the one Trioditis was
    started in (in the Docker image, the project's ./logs is mounted there). The home folder and those above it, where
    a service often starts, are nobody else's. Both the path as written and where it leads count: a link in such a
    folder can lead out of it, to the folder beside it that came along too."""
    if too_long(folder):  # nothing can be kept there, and comparing it with other folders would take minutes
        return f"a path longer than {LONGEST:,} characters, counted with the links it goes through"
    ways = (Path(os.path.abspath(folder)), folder.resolve())
    if any(way.is_relative_to(config.resolve().parent) for way in ways):
        return f"the folder of {_plain(str(config))}"
    here, home = Path.cwd(), Path(os.path.expanduser("~"))
    if home.is_absolute() and home.resolve().is_relative_to(here):
        return None
    if any(way.is_relative_to(here) for way in ways):
        return f"{_plain(str(here))}, the folder Trioditis was started in"
    return None


def _brought_along(path: Path, config: Path) -> str | None:
    """Why this trust file may have come with the folder it would vouch for. The default data folder is the user's own;
    one named in the environment counts only as a full path outside the config's folder and the current one."""
    named = os.environ.get("TRIODITIS_HOME") or os.environ.get("HLIDSKJALV_HOME")
    if not named:
        return None
    where = "is a relative path"
    if Path(named).expanduser().is_absolute():
        inside = _inside(path.parent, config) or _inside(path.resolve().parent, config)
        if not inside:
            return None
        where = f"is inside {inside}"
    return (f"{_plain(str(path))} is not used: the data folder {where}, so someone else's project could have brought the "
            "file. Use TRIODITIS_TRUST, or set TRIODITIS_HOME to a full path outside that folder and move the data "
            "folder's files there. Moved without its files, the spending count starts at zero. The caps, prices and "
            "count in it are used as before")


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


def _lookalike(url: str) -> str:
    """A line for an address whose letters are not the plain ones they may pass for: the name that is really asked for."""
    host = httpx.URL(url).raw_host.decode("ascii")
    if not any(label.startswith("xn--") for label in host.split(".")):
        return ""
    return (f"\n  Its real name is {host}: letters in it can look like other letters. It is not a vendor's address, "
            "whatever it looks like.")


def _quote(text: str) -> str:
    """One word for the shell the user types in: PowerShell on Windows. A control character is written as its code."""
    if os.name == "nt":
        return "'" + text.replace("'", "''") + "'"
    if text.isprintable():
        return shlex.quote(text)
    return "$'" + "".join(chr(b) if 32 <= b < 127 and chr(b) not in "\\'" else f"\\x{b:02x}" for b in os.fsencode(text)) + "'"


def _with(names: dict[str, str]) -> str:
    """The variables a printed command needs, in front of it."""
    if os.name == "nt":
        return "".join(f"$env:{name} = {_quote(value)}; " for name, value in names.items())
    return "".join(f"{name}={_quote(value)} " for name, value in names.items())


def _program(names: dict[str, str]) -> str:
    """This Trioditis by its full path, with the variables it needs, for a shell where neither `trioditis` nor `python`
    is found. A clone is not installed, so Python is told where it is. Not by starting in it, and with -P: plain
    `python -m` looks in the current folder first, and a yaml.py in somebody else's folder would run."""
    call = "& " if os.name == "nt" else ""
    script, package = Path(sys.executable).with_name("trioditis.exe" if os.name == "nt" else "trioditis"), Path(__file__).parent
    if script.is_file() and package.is_relative_to(sys.prefix):
        return _with(names) + call + _quote(str(script))
    if not package.is_relative_to(sys.prefix):
        names = {**names, "PYTHONPATH": str(package.resolve().parent)}
    return f"{_with(names)}{call}{_quote(sys.executable or 'python')} -P -m trioditis"


def _folders_set() -> dict[str, str]:
    """The data folder as this process was given it: a service can have its own, which the user's shell doesn't know."""
    return {name: os.environ[name] for name in _FOLDERS if name in os.environ}


def _from_here(folders: Iterable[str]) -> str:
    """What a printed command begins with when one of these data folders is a relative path: it means the one in the folder
    Trioditis was started in, not in the one the command is typed in."""
    if all(not f or f.startswith("~") or Path(f).is_absolute() for f in folders):
        return ""
    here = _quote(os.getcwd())
    return f"Set-Location -LiteralPath {here}; " if os.name == "nt" else f"cd {here} && "


def _right_here() -> str:
    """The start of a command that finds this program, this data folder and this `.env` from any folder and any shell."""
    names = {**_folders_set(), "TRIODITIS_ENV_FILE": envvars.file()}
    if _DATABASE in os.environ:
        names[_DATABASE] = ""  # set, so the one in `.env` is not asked about; the address itself is not shown
    in_file = (envvars.read_before(name) for name in envvars.unread(_FOLDERS))
    return _from_here([*_folders_set().values(), *in_file]) + _program(names)


def _allowing(config: Path | str) -> str:
    """The command that allows a provider, up to its name."""
    names = _folders_set()
    program = _with(names) + "trioditis" if shutil.which("trioditis") else _program(names)
    return f"{_from_here(names.values())}{program} --config {_quote(str(Path(config).resolve()))} trust"


def _message(provider, wanted: list[tuple[str | None, str]], config: Path, allowed: set[str], can_save: bool) -> str:
    url = _plain(provider.base_url)
    keys = " and ".join(f"${_plain(n)}" for n, _ in wanted if n)
    what = f"{keys} and your prompts" if keys else "your prompts"
    out = (f"provider {provider.name} is {'off' if ENFORCE else 'not allowed yet'}: {_plain(str(config))} would send "
           f"{what} to {url}, and you have not allowed that.{_lookalike(provider.base_url)}\n"
           + (f"  If you wrote this config or trust it:  {_allowing(config)} {provider.name}\n" if can_save else
              "  If you wrote this config or trust it, put the TRIODITIS_TRUST line below in the shell or service that starts Trioditis.\n") +
           "  If you do not know this address, do not allow it.")
    if provider.local:
        out += "\n  It is marked local: true, so prompts your rules keep local would go there too, and no spending cap counts it."
        if all(pair(n, u) in allowed for n, u in wanted):
            out += "\n  You allowed this address as a cloud provider only."
    if not ENFORCE:
        out += "\n  For now it is still sent; a later release will stop it."
    return out


# Up to 1.4.0 a `.env` could say where data is kept. Who did that would now start with the default caps and a count of $0,
# so cloud calls are held until they point back at their data or say that they go on with the one in use.
_DATABASE = "TRIODITIS_DATABASE_URL"
_FOLDERS = ("TRIODITIS_HOME", "HLIDSKJALV_HOME")
_CAPS_AND_COUNT = ("metrics.db", "budget.json", "prices.json")
_NO_FOLDER = {errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP, errno.EINVAL}  # nothing is there to read


@dataclasses.dataclass(frozen=True)
class MoneyHold:
    """Asked before each cloud call: a short refusal while nobody has confirmed, else None. `message` is the whole text,
    for `check` and the start of `serve`. `entry` is what a confirmation is saved as, in trusted.json or TRIODITIS_TRUST."""
    config: Path
    entry: str
    old: Path | None  # the folder `.env` names, when it may hold earlier spending
    readable: bool
    folders: dict[str, int]  # the names that point there -> their line in `.env`
    database: int | None  # the line with the database's address, which is never kept here

    def __call__(self) -> str | None:
        return HELD_SHORT if self.message() else None

    def message(self) -> str | None:
        allowed, broken = saved(self.config)
        if self.entry in allowed | set((env("TRUST") or "").split()):
            return None
        return f"{_held_message(self)}\n  {broken}" if broken else _held_message(self)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def _left_behind(was: Path, now: Path) -> str | None:
    """"data" when `was` has caps, prices or a record that are not the ones in use, "unreadable", "missing", or None."""
    try:
        present = os.listdir(was)
    except OSError as err:
        if err.errno not in _NO_FOLDER:
            return "unreadable"
        return "missing" if err.errno == errno.ENOENT and os.path.abspath(was) != os.path.abspath(now) else None
    return "data" if any(n in present and not _same_file(was / n, now / n) for n in _CAPS_AND_COUNT) else None


def _which_database(address: str) -> list | None:
    """Host, port and name: what tells one database from another. Never the user or the password."""
    try:
        url = urlsplit(address.strip())
        if "@" in url.path + url.query + url.fragment:  # a password with a / in it, cut at the wrong place
            return None
        named = [(k, v) for k, v in parse_qsl(url.query) if k in ("host", "hostaddr", "port", "dbname")]
        return [url.hostname, url.port, url.path, named]
    except ValueError:
        return None


def money_hold(config: Path) -> tuple[MoneyHold | None, str | None]:
    """A hold when `.env` names a data folder or a database that is not the one in use and may hold earlier spending;
    and a line when the folder it names is not there."""
    unread = envvars.unread((*_FOLDERS, _DATABASE))
    database = unread.pop(_DATABASE, None)
    if database and not database[0].strip():
        database = None
    now, old, readable, missing = data_home(), None, True, None
    # First as 1.4.0 read the lines: it took a note behind the value for a part of the folder's name.
    for values in ({n: envvars.read_before(n) for n in unread}, {n: value for n, (value, _) in unread.items()}):
        if not unread or old:
            break
        try:
            was = data_home({**os.environ, **values})
            state = _left_behind(was, now)
        except (OSError, RuntimeError, ValueError):
            continue  # no folder can be meant by that value: there is nothing to lose
        if state in ("data", "unreadable"):
            old, readable = was.resolve(), state == "data"
        missing = os.path.abspath(was) if state == "missing" else None
    folders = {name: line for name, (_, line) in unread.items()}
    note = None
    if missing and not old:  # not held: it can't be told from a folder that never was, and there is nothing to go back to
        lines = " and ".join(f"line {line} ({name})" for name, line in folders.items())
        note = (f"{_plain(envvars.file())} {lines} names a data folder that is not there now: {_plain(missing)}. If your caps "
                "and spending record are in it (on a drive that is not connected?), stop Trioditis, connect it and start "
                f"again. Until then the caps and spending count are those of {_plain(str(now.resolve()))}")
    if old is None and database is None:
        return None, note
    # A confirmation covers this folder, or this database named by this file; another one is asked about again.
    what = [str(old), [envvars.file(), _which_database(database[0])] if database else None]
    entry = "current-data:" + hashlib.sha256(json.dumps(what).encode()).hexdigest()[:32]
    return MoneyHold(config, entry, old, readable, folders if old else {}, database[1] if database else None), note


def _held_message(hold: MoneyHold) -> str:
    """What changed, where the other data is, and both ways on. The database's address is never printed. Only the way that
    is safe in a stranger's folder is a line ready to paste: a data folder that came with a `.env` can bring a price of $0,
    a huge cap and a trusted.json, so taking it is for the user to write, and one line of their own `.env` says how."""
    file, now = _plain(envvars.file()), data_home().resolve()
    named = {**hold.folders, **({_DATABASE: hold.database} if hold.database else {})}
    lines = " and ".join(f"line {line} ({name})" for name, line in named.items())
    out = [f"{HELD_LEAD} until you say which data to go on with. Since 1.5.0 a .env no longer sets where data is kept, "
           f"so {file} {lines} {'is' if len(named) == 1 else 'are'} not read.",
           f"  In use now: {_plain(str(now))}, with its own caps, prices and spending count."]
    sets, risk = [], []
    if hold.old:
        out.append(f"  That .env names other data (caps, prices, spending record), in {_plain(str(hold.old))}"
                   + ("" if hold.readable else "  (it can't be read now)"))
        sets.append("TRIODITIS_HOME to that folder")
        risk.append("the folder sets your caps and prices, and can allow other addresses for your keys")
    if hold.database:
        out.append(f"  That .env names a database for the spending record: its address is on line {hold.database}.")
        sets.append(f"{_DATABASE} to the address on line {hold.database}")
        risk.append("the database gets a record of your calls")
    out.append(f"  To use {'that' if len(sets) == 1 else 'those'}, set {' and '.join(sets)} in the shell or service that "
               "starts Trioditis, then start it again.")
    out.append(f"  Do that only if you wrote that .env: {', and '.join(risk)}.")
    out.append("  Or go on with the data in use now (spending recorded elsewhere does not count there): run")
    out.append(f"    {_right_here()} --config {_quote(str(hold.config))} trust --current-data")
    # A data folder inside a folder somebody else may have written is not believed about trusted.json: don't suggest it.
    if _inside(now, hold.config) or not str(now).isprintable():
        empty = []
    else:
        empty = [f"{name}={_quote(str(now))}" for name in hold.folders]
    if hold.database and (empty or not hold.folders):
        empty.append(f"{_DATABASE}=")
    if empty:
        out.append(f"  In a service or container, setting {' and '.join(empty)} where it starts says the same.")
    out.append("  Local models keep working.")
    return "\n".join(out)


def apply(cfg, path: str | Path):
    """The config with every provider that has a pair nobody allowed held, and a warning for each."""
    from_file, broken = saved(path)
    brought = _brought_along(trust_file(), Path(path))
    allowed = from_file | set((env("TRUST") or "").split())
    providers, lines, missing = dict(cfg.providers), [], []
    for name, p in cfg.providers.items():
        wanted = [(n, u) for n, u in pairs(p) if not built_in(n, u, p.local) and not _is_allowed(n, u, p.local, allowed)]
        if not wanted:
            continue
        lines.append(_message(p, wanted, Path(path).resolve(), allowed, not brought))
        missing += [pair(n, u, p.local) for n, u in wanted]
        if ENFORCE:
            providers[name] = dataclasses.replace(p, base_url=HELD_URL, held_url=p.base_url)
    hold, note = money_hold(Path(path).resolve())
    money = tuple(line for line in (hold and hold.message(), note) if line)
    if not lines:
        return dataclasses.replace(cfg, money_hold=hold, warnings=(*money, *cfg.warnings)) if hold or note else cfg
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
    wanted = [(n, u) for n, u in pairs(provider) if not built_in(n, u, provider.local)]
    if not wanted:
        return f"{provider.name} already goes to a known address. Nothing to allow."
    for variable, _ in wanted:
        if variable and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
            raise SystemExit(f"{ascii(variable)} is not a variable name; nothing was changed")
    allowed, broken = saved(args.config)
    if broken:
        raise SystemExit(f"error: {broken}")
    keys = " and ".join(f"${n}" for n, _ in wanted if n)
    what = f"{keys} and your prompts" if keys else "your prompts"
    url = _plain(wanted[0][1])
    warning = _lookalike(wanted[0][1])
    if args.remove:
        save(allowed - {pair(n, u, local) for n, u in wanted for local in (True, False)})
        return f"No longer allowed: {what} to {url}. Restart Trioditis to use this."
    save(allowed | {pair(n, u, provider.local) for n, u in wanted})
    local = " It is marked local: true: prompts your rules keep local go there too, and no spending cap counts it." if provider.local else ""
    return (f"Allowed on this computer: {what} may go to {url}.{local}{warning}\n"
            f"Saved in {trust_file()}. To undo: {_allowing(args.config)} --remove {provider.name}\nRestart Trioditis to use it.")


def _current_data(hold: MoneyHold | None, args) -> str:
    if hold is None:
        return ("Nothing is held: the .env read here names no data folder or database that is left unused. "
                "Nothing was saved. If a service is held, run the line its log shows: it names the service's own data.")
    allowed, broken = saved(args.config)
    if broken:
        raise SystemExit(f"error: {broken}")
    if args.remove:
        save(allowed - {hold.entry})
        return "Taken back: routed cloud calls are held again until you confirm."
    save(allowed | {hold.entry})
    return (f"Saved in {trust_file()}: routed cloud calls go on with the caps, prices and count of {data_home().resolve()}. "
            f"Earlier spending does not count there.\nTo undo: {_right_here()} "
            f"--config {_quote(str(Path(args.config).resolve()))} trust --remove --current-data")
