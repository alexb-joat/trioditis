# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Environment variables: TRIODITIS_<NAME>. (The pre-rename SWITCHBOARD_* names were dropped in 0.5.)"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

# A `.env` sits in whatever folder Trioditis is started in, which may be someone else's: only Trioditis's own names
# and the key names the config gives are read from it. A list of dangerous names alone would miss the next one.
_OWN_NEVER = ("TRIODITIS_GATE_UPSTREAM", "TRIODITIS_ENV_FILE")  # where your Claude credential goes, and which file
# Refused even when the config names one as a key: it comes from the same folder.
_UNSAFE = re.compile(r"(?:LD_|DYLD_|PYTHON|NODE_|BUN_|OPENSSL_|SSL_|GIT_|BASH_|XDG_|NPM_CONFIG_).*|.*(?:_PROXY|_BASE_URL"
                     r"|_CA_BUNDLE)|PATH|PATHEXT|HOME|USERPROFILE|APPDATA|LOCALAPPDATA|SYSTEMROOT|COMSPEC|SHELL|ENV|IFS"
                     r"|GCONV_PATH|SSLKEYLOGFILE|CLAUDE_CONFIG_DIR", re.IGNORECASE)
# Left unread without a word when the config doesn't name them: the template's keys, and the one Compose reads.
_QUIET = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER_MANAGEMENT_KEY", "POSTGRES_PASSWORD")
_PRINTABLE = re.compile(r"[A-Z][A-Z0-9_]{0,39}|[a-z][a-z_]{0,39}")  # anything else may be a key on a line of its own

_held: dict[str, tuple[str, int]] = {}  # name -> (value, line) that `.env` has and nothing has asked for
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


def offer(name: str, value: str, line: int) -> bool:
    """One line of `.env`: True when it set the variable. What the environment already has wins."""
    if not value or name in os.environ:
        return False
    if (_same(name).startswith("TRIODITIS_") and _same(name) not in _OWN_NEVER) or _same(name) == "HLIDSKJALV_HOME":
        _set(name, value)
        return True
    _held.setdefault(name, (value, line))
    return False


def admit(names: Iterable[str | None]) -> None:
    """Set the variables the config names as keys, from what `.env` has."""
    wanted = {_same(n) for n in names if n}
    for name in [n for n in _held if _same(n) in wanted]:
        if not _UNSAFE.fullmatch(name) and _same(name) not in _OWN_NEVER:
            _set(name, _held.pop(name)[0])


def refused_warnings() -> tuple[str, ...]:
    """One line naming what `.env` has and was not read: names only, never values."""
    names = [n if _PRINTABLE.fullmatch(n) else f"the name on line {line}"
             for n, (_, line) in _held.items() if n not in _QUIET]
    if not names:
        return ()
    return (f"not read from {_file}: {', '.join(names)}. It sets only TRIODITIS_* and the key names the config gives "
            f"(api_key_env, admin_key_env), never TRIODITIS_GATE_UPSTREAM or TRIODITIS_ENV_FILE; set others in the "
            f"environment Trioditis starts in",)


def child_env() -> dict[str, str]:
    """The environment for a program Trioditis starts: without what `.env` set."""
    return {k: v for k, v in os.environ.items() if _same(k) not in _from_dotenv}


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get("TRIODITIS_" + name) or default


def env_flag(name: str) -> bool:
    """TRIODITIS_<NAME> as a yes/no: "1", "true", "yes" and "on" (any case) mean yes; unset, "0", "false" or anything
    else mean no, so `TRIODITIS_QUIET=0` written out to be explicit keeps the lines on."""
    return (env(name) or "").strip().lower() in ("1", "true", "yes", "on")
