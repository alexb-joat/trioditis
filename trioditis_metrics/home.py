# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Trioditis's data folder: metrics.db, budget.json, prices.json, hardware.json,
accounts.json, plan-salt and the refit files.

$TRIODITIS_HOME, else the old $HLIDSKJALV_HOME (with a one-line warning), else
~/.trioditis. While a move is pending, the old folder is used instead: with neither
variable set, ~/.hlidskjalv; with both set, $HLIDSKJALV_HOME. A move is pending when the
old folder holds a Trioditis file of its own (not a link) that the new one lacks, so an
upgrade never starts from an empty or half-filled folder, even when the move failed or
can't run (Windows); `trioditis migrate` (also run when `serve` starts) moves them.
Dashboards such as Lunete read some of these files; Trioditis reads nothing of theirs.

(The pre-rename ~/.arcade and $ARCADE_HOME, and the one-time move from them,
were dropped in 0.5.)
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

# The files Trioditis owns in its data folder: `trioditis migrate` moves exactly these.
# Everything else in an old shared folder (Lunete's files) stays where it is.
OWNED_FILES = ("metrics.db", "budget.json", "prices.json", "hardware.json", "accounts.json",
               "plan-salt", "trioditis-fitted.json", "trioditis-notebook.jsonl", "trioditis-adopted.json", "trusted.json")
OWNED_DIRS = ("trials",)
OWNED_PREFIXES = ("prices.json.bak",)  # hand-made backups move with prices.json

_warned = False


def owned_names(folder: Path) -> list[str]:
    """The Trioditis entries present in `folder`, in a fixed order (metrics.db first)."""
    try:
        present = {p.name for p in folder.iterdir()}
    except OSError:
        return []
    names = [n for n in OWNED_FILES + OWNED_DIRS if n in present]
    return names + sorted(n for n in present if n.startswith(OWNED_PREFIXES) and n not in names)


def movable(old: Path) -> list[str]:
    """What a move takes out of `old`, the folder as the user named it. trusted.json says where keys may go, so it
    moves only from a full path: a relative one can be a folder that came with someone else's project."""
    return [n for n in owned_names(old) if n != "trusted.json" or old.is_absolute()]


def folder_pair(environ: Mapping[str, str] | None = None) -> tuple[Path | None, Path | None]:
    """(old, new): the two folders a move is between, or (None, None) when only one variable is set
    (then that folder is the user's choice and nothing moves)."""
    environ = os.environ if environ is None else environ
    new, old = environ.get("TRIODITIS_HOME"), environ.get("HLIDSKJALV_HOME")
    if new and old:
        return Path(old).expanduser(), Path(new).expanduser()
    if not new and not old:
        return Path.home() / ".hlidskjalv", Path.home() / ".trioditis"
    return None, None


def move_pending(old: Path, new: Path) -> bool:
    """The old folder still holds a Trioditis file of its own (not a link) that the new one lacks. Until
    every file has moved, the old folder stays in use: a stray file in the new one (copied there by hand,
    or a clash that stopped the move) never makes Trioditis start a second metrics.db and plan-salt there."""
    there = set(owned_names(new))
    return any(n not in there and not (old / n).is_symlink() for n in movable(old))


def data_home(environ: Mapping[str, str] | None = None) -> Path:
    """`environ`: answer for another environment than this process's, without a warning."""
    old, new = folder_pair(environ)
    if old is not None and new is not None:
        return old if move_pending(old, new) else new
    own = os.environ if environ is None else environ
    if own.get("TRIODITIS_HOME"):
        return Path(own["TRIODITIS_HOME"]).expanduser()
    if environ is None:
        _warn_once("warning: HLIDSKJALV_HOME is deprecated and will be removed; "
                   "rename it to TRIODITIS_HOME (same value)")
    return Path(own["HLIDSKJALV_HOME"]).expanduser()


def _warn_once(message: str) -> None:
    global _warned
    if not _warned:
        _warned = True
        print(message, file=sys.stderr)


class FileMistake(ValueError):
    """What is wrong in a file people edit by hand, in a sentence written here. It is shown to whoever sent the request;
    the text of any other exception is not."""

    def __init__(self, says: str):
        super().__init__(says)
        self.says = says


def read_object(path: Path, twice: list[str] | None = None) -> dict | None:
    """The JSON object in a file people edit by hand; None when there is no such file. OSError when it can't be
    opened, FileMistake with the place of the mistake when it holds something else. `twice`, when given, collects the keys
    written more than once in one object: JSON keeps the last one without a word."""
    import json
    import math

    def finite(text: str):
        v = float(text)  # 1e400 overflows to inf, which would read as no cap: hand on a number too big to use
        return v if math.isfinite(v) else int(math.copysign(1, v)) * 10**400

    doubled: dict[int, tuple[dict, list[str]]] = {}  # by object: the hook runs inside out, and can't tell it is in a note

    def keep_last(pairs):
        out, again = {}, []
        for k, v in pairs:
            if k in out:
                again.append(k)
            out[k] = v
        if again:
            doubled[id(out)] = (out, again)
        return out
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows PowerShell writes a byte order mark
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise FileMistake("it isn't UTF-8 text") from None
    if not text.strip():
        raise FileMistake("it is empty")
    try:
        data = json.loads(text) if twice is None else json.loads(text, object_pairs_hook=keep_last, parse_float=finite)
    except json.JSONDecodeError as err:
        raise FileMistake(f"line {err.lineno}, column {err.colno}: {err.msg}") from None
    except RecursionError:
        raise FileMistake("it is nested too deep") from None
    if not isinstance(data, dict):
        raise FileMistake("it must be one {...} object")
    todo = [data] if doubled else []
    while todo:  # all of the file but its notes; no recursion, however deep it goes
        v = todo.pop()
        if isinstance(v, dict):
            twice.extend(k for k in doubled.get(id(v), (None, []))[1] if not k.startswith("_"))
            todo.extend(x for k, x in v.items() if not k.startswith("_"))
        elif isinstance(v, list):
            todo.extend(v)
    return data


def shown(v) -> str:
    """A value or key from such a file, as written there and short enough for a message."""
    import json
    text = json.dumps(v, ensure_ascii=False)
    return text if len(text) <= 40 else text[:37] + "..."


def unusable(path: Path, err: Exception) -> str:
    """Why cloud calls are held, for the 429, the decision log and `trioditis check`."""
    if isinstance(err, FileMistake):
        why = err.says
    else:
        why = (isinstance(err, OSError) and err.strerror) or type(err).__name__
    return (f"{path} can't be used ({why}), so spend can't be counted against the caps; correct the file, "
            "and cloud calls resume by themselves")
