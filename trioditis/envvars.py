# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Environment variables: TRIODITIS_<NAME>. (The pre-rename SWITCHBOARD_* names were dropped in 0.5.)"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

# A `.env` sits in whatever folder Trioditis is started in, which may be someone else's. So it may set a short list: these
# three of Trioditis's own names, and the key names the config gives that are named like a key. A list of dangerous names
# would miss the next one, and the config comes from the same folder, so it can call LOCALDOMAIN or TZ a key.
_MAY_SET = ("TRIODITIS_API_KEY", "TRIODITIS_PORT", "TRIODITIS_QUIET")
_KEY_ENDINGS = ("_KEY", "_TOKEN")  # in any case; the system resolver and the C library read no name ending so
# Never from the file, also when the config names one as a key: where the spending record and the caps are kept, who can
# reach the router, which config and file are read, and where your Claude credential goes.
_NEVER = ("TRIODITIS_HOME", "HLIDSKJALV_HOME", "TRIODITIS_DATABASE_URL", "TRIODITIS_HOST", "TRIODITIS_CONFIG",
          "TRIODITIS_ENV_FILE", "TRIODITIS_GATE_UPSTREAM", "TRIODITIS_TRUST")
# Refused even when the config names one as a key: it comes from the same folder.
_UNSAFE = re.compile(r"(?:LD_|DYLD_|PYTHON|NODE_|BUN_|OPENSSL_|SSL_|GIT_|BASH_|XDG_|NPM_CONFIG_).*|.*(?:_PROXY|_BASE_URL"
                     r"|_CA_BUNDLE)|PATH|PATHEXT|HOME|USERPROFILE|APPDATA|LOCALAPPDATA|SYSTEMROOT|COMSPEC|SHELL|ENV|IFS"
                     r"|GCONV_PATH|SSLKEYLOGFILE|CLAUDE_CONFIG_DIR"
                     r"|PG[A-Z]+|OTEL_.*|FASTAPI_.*|NETRC|FORWARDED_ALLOW_IPS|TMPDIR|TEMP|TMP", re.IGNORECASE)
# Left unread without a word when the config doesn't name them: the template's keys, and the one Compose reads.
_QUIET = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER_MANAGEMENT_KEY", "POSTGRES_PASSWORD")
_PRINTABLE = re.compile(r"[A-Z][A-Z0-9_]{0,39}|[a-z][a-z_]{0,39}")  # anything else may be a key on a line of its own

_held: dict[str, tuple[str, int]] = {}  # name -> (value, line) that `.env` has and nothing has asked for
_before: dict[str, str] = {}  # name -> the value as versions up to 1.4.0 read it: a note behind it was part of it
_from_dotenv: set[str] = set()
_file = ".env"


def _same(name: str) -> str:
    return name.upper() if os.name == "nt" else name


def _set(name: str, value: str) -> None:
    os.environ[name] = value
    _from_dotenv.add(_same(name))


def reset(file: str = ".env") -> None:
    global _file
    _file = file
    _held.clear()
    _before.clear()


def offer(name: str, value: str, line: int, before: str | None = None) -> bool:
    """One line of `.env`: True when it set the variable. What the environment already has wins."""
    if not value or name in os.environ:
        return False
    if _same(name) in _MAY_SET:
        _set(name, value)
        return True
    if name not in _held:
        _held[name] = (value, line)
        _before[_same(name)] = value if before is None else before
    return False


def admit(names: Iterable[str | None]) -> None:
    """Set the variables the config names as keys and that end in _KEY or _TOKEN, from what `.env` has."""
    wanted = {_same(n) for n in names if n}
    for name in [n for n in _held if _same(n) in wanted]:
        if name.upper().endswith(_KEY_ENDINGS) and not _UNSAFE.fullmatch(name) and _same(name) not in _NEVER:
            _set(name, _held.pop(name)[0])


def unread(names: Iterable[str]) -> dict[str, tuple[str, int]]:
    """Which of `names` `.env` has and they were not set: name -> (value, line)."""
    wanted = set(names)
    return {_same(n): held for n, held in _held.items() if _same(n) in wanted}


def read_before(name: str) -> str:
    """The value of a name `unread` gave, as versions up to 1.4.0 read it."""
    return _before[name]


def file() -> str:
    """The full path of the `.env` that was read last."""
    return os.path.abspath(_file)


def ignored_own() -> str | None:
    """The line for Trioditis's own settings that the file has and may not set: what, which file, where to put them."""
    names = [n for n in _held if _same(n) in _NEVER]
    if not names:
        return None
    return (f"ignored {', '.join(names)} in {os.path.abspath(_file)}: a file in a folder may not set "
            f"{'it' if len(names) == 1 else 'them'}; set {'it' if len(names) == 1 else 'them'} in the shell or service "
            f"that starts Trioditis")


def refused_warnings() -> tuple[str, ...]:
    """One line naming what else `.env` has and was not read: names only, never values."""
    names = [n if _PRINTABLE.fullmatch(n) else f"the name on line {line}"
             for n, (_, line) in _held.items() if n not in _QUIET and _same(n) not in _NEVER]
    if not names:
        return ()
    return (f"not read from {_file}: {', '.join(names)}. It sets only {', '.join(_MAY_SET)} and the key names the "
            f"config gives (api_key_env, admin_key_env) that end in {' or '.join(_KEY_ENDINGS)} and are not names that "
            f"steer programs (GIT_*, NODE_*, *_PROXY and the like); rename such a key, or set the name in the shell or "
            f"service that starts Trioditis",)


def child_env() -> dict[str, str]:
    """The environment for a program Trioditis starts: without what `.env` set."""
    return {k: v for k, v in os.environ.items() if _same(k) not in _from_dotenv}


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get("TRIODITIS_" + name) or default


def env_flag(name: str) -> bool:
    """TRIODITIS_<NAME> as a yes/no: "1", "true", "yes" and "on" (any case) mean yes; unset, "0", "false" or anything
    else mean no, so `TRIODITIS_QUIET=0` written out to be explicit keeps the lines on."""
    return (env(name) or "").strip().lower() in ("1", "true", "yes", "on")
