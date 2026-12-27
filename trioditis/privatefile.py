# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Files Trioditis writes (data folder, logs), readable only by their owner.

New folders are created 0700; a folder that already exists keeps its mode (you may have
chosen a shared one on purpose). Files are 0600, also when they already existed with a looser
mode, since the docs promise owner-only logs and data."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import tempfile
import time
from pathlib import Path

from trioditis_metrics.home import OWNED_DIRS, OWNED_FILES, OWNED_PREFIXES, data_home, folder_pair

# On Windows a rename onto a file fails with "Access is denied" while another writer is renaming
# onto it or a reader has it open (Python's open() doesn't share delete access). Both last
# milliseconds, so the rename is retried for up to this long before the error is raised.
_WINDOWS = os.name == "nt"
_REPLACE_WAIT_S = 2.0


def private_dir(folder: str | Path) -> None:
    """Create `folder` and any missing parents owner-only (0700).

    Not `mkdir(parents=True)` or `os.makedirs`: both create the parents with the default mode.
    """
    missing = []
    p = Path(folder)
    while not p.is_dir() and p.parent != p:
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            if not d.is_dir():
                raise


def owner_only(fd: int) -> None:
    """Make an open file 0600 if it is looser (a file left by an older version). POSIX only."""
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            os.fchmod(fd, 0o600)


def append_private(path: str | Path, text: str, max_bytes: int | None = None, new_line: bool = False) -> None:
    """Append `text` to an owner-only file. With `max_bytes`, a file that has reached it is first
    moved to `<name>.1` (one backup, so the disk use stays near twice the cap). With `new_line`, a file whose
    last line was cut short (a full disk) gets a line end first, so the text doesn't join it."""
    path = Path(path)
    private_dir(path.parent)
    if max_bytes is not None:
        try:
            if path.stat().st_size >= max_bytes:
                _rotate(path, max_bytes)
        except FileNotFoundError:
            pass
    if new_line and _ends_mid_line(path):
        text = "\n" + text
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    owner_only(fd)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(text)


def _rotate(path: Path, max_bytes: int) -> None:
    """Move a full log to `<name>.1`. Two processes on one log would both see it full, and the second rename would
    put the first one's nearly empty new log over the backup. So the folder is locked and the size read again; a
    process that finds the lock taken doesn't wait, since the next line it writes looks again. Where a folder can't
    be locked (Windows, some network file systems), the log rotates without it."""
    fd = None
    try:
        try:
            import fcntl
            fd = os.open(path.parent, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        except (ImportError, OSError):
            pass
        if path.stat().st_size >= max_bytes:
            _replace(path, path.with_name(path.name + ".1"))
    finally:
        if fd is not None:
            os.close(fd)  # gives the lock back


def _ends_mid_line(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            if f.seek(0, os.SEEK_END) == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except OSError:  # no file yet, or the append itself will say what is wrong
        return False


# What a log may be although it is no `.jsonl` file: a container's log of its own output, or nowhere.
_STREAMS = ("/dev/null", "/dev/stdout", "/dev/stderr")
_FIRST = b'{"ts":'  # how every line of every log begins, in every version since 0.3.0


class NotALog(OSError):
    """The file a log would be written to is something else."""


def plain(text: str) -> str:
    """Text from a stranger's file, safe to print: no terminal control or direction characters."""
    return text if text.isprintable() else ascii(text)


def _is_stream(path: str | Path) -> bool:
    return Path(path).as_posix() in _STREAMS


def beside(log: str | Path, name: str) -> Path:
    """The path of another log that goes next to `log`. Next to /dev/stdout is only /dev: it goes to the same stream."""
    return Path(log) if _is_stream(log) else Path(log).with_name(name)


def _data_folder_of(real: str) -> str | None:
    """The data folder in which `real` has a name that Trioditis keeps for its own files, else None. A log there would
    be read as one of them; in the old folder it also looks like data left to move, and then that folder's caps and
    count are used. Both default folders count even when a variable names another: the next start may lack it."""
    at = Path(real.casefold())  # no difference between capitals: macOS and Windows make none
    ours = [p.parent for p in (at, *at.parents)
            if p.name in (*OWNED_FILES, *OWNED_DIRS) or p.name.startswith(OWNED_PREFIXES)]
    if not ours:
        return None
    both = (os.path.expanduser("~/.hlidskjalv"), os.path.expanduser("~/.trioditis"))
    folders = (*both, data_home(), *filter(None, folder_pair()))
    return next((base for base in map(os.path.realpath, folders) if Path(base.casefold()) in ours), None)


# Linux and macOS open no path longer than this, but Python goes on working on one, for hours or until the memory is full.
LONGEST = 4096
_LOOP = "it is a link that leads back to itself, or through too many links"


def too_long(path: str | Path) -> bool:
    """Whether `path` and the text of the links it goes through come to more than `LONGEST` characters. Asked before
    anything else is done with the path of a log or a trust file: a stranger's folder can hold links that lead through
    each other."""
    rest = os.fspath(path)
    length = len(rest)
    if length > LONGEST or _WINDOWS:
        return length > LONGEST
    at, todo = "/" if rest.startswith("/") else os.getcwd(), rest.split("/")[::-1]
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        at = os.path.dirname(at) if part == ".." else os.path.join(at, part)  # the same steps as os.path.realpath
        try:
            to = os.readlink(at)
        except (OSError, ValueError):  # no link, or nothing is there
            continue
        length += len(to)
        if length > LONGEST:
            return True
        at = "/" if to.startswith("/") else os.path.dirname(at)
        todo += to.split("/")[::-1]
    return False


def _holds_other_text(real: str | Path) -> bool:
    """Whether a file that is there begins otherwise than every log does. An empty or a cut-short one is still ours."""
    try:
        if not stat.S_ISREG(os.stat(real).st_mode):
            return True
        with open(real, "rb") as f:
            return not _FIRST.startswith(f.read(len(_FIRST)))
    except FileNotFoundError:
        return False


def refusal(path: str | Path, content: bool = True) -> str | None:
    """Why `path` may not be written as a log, else None. The config of a folder names the log, and the folder can
    hold a link under any name in it, so what counts is where the path leads and, with `content`, what is already
    there: nothing, or lines that begin as ours do."""
    if too_long(path):
        try:
            os.stat(path)
        except (OSError, ValueError) as err:
            if getattr(err, "errno", None) == errno.ELOOP:
                return _LOOP
        return f"it is longer than {LONGEST:,} characters, counted with the links it goes through"
    if _is_stream(path):
        return None
    real = os.path.realpath(path)
    there = "it" if real == os.path.abspath(path) else f"it leads to {plain(real)}, which"
    if not real.lower().endswith(".jsonl"):
        return f"{there} does not end in .jsonl"
    if folder := _data_folder_of(real):
        return f"{there} has a name under which Trioditis keeps its own data in {plain(folder)}"
    try:
        if not stat.S_ISREG(os.stat(real).st_mode):  # opening a named pipe waits until somebody reads it
            return f"{there} is not a regular file"
    except OSError as err:
        if err.errno == errno.ELOOP:
            return _LOOP
        if content and not isinstance(err, FileNotFoundError):
            raise
        return None
    if content and _holds_other_text(real):
        return f"{there} holds other text, so it is not a Trioditis log"
    return None


def append_log(path: str | Path, line: str, max_bytes: int) -> None:
    """`append_private` for a JSON line of a log the config places. `$` and a backtick are written as JSON escapes:
    the line means the same, and a shell that reads the file (some start files read a whole folder) runs nothing. So
    are characters that steer a terminal or turn the direction of the text."""
    why = refusal(path)
    if why:
        raise NotALog(f"nothing was added to {path}: {why}. Name another file in logging.path, or move this one away")
    stream = _is_stream(path)
    if not stream and _is_full(path, max_bytes) and _holds_other_text(backup := f"{path}.1"):
        raise NotALog(f"nothing was added to {path}: it is full, and {backup}, where it would go now, holds something "
                      "else than a Trioditis log. Move that one away")
    line = line.replace("$", "\\u0024").replace("`", "\\u0060")
    if not line.isprintable():
        line = "".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in line)
    append_private(path, line + "\n", None if stream else max_bytes)


def _is_full(path: str | Path, max_bytes: int) -> bool:
    try:
        return os.stat(path).st_size >= max_bytes
    except FileNotFoundError:
        return False


def write_private(path: str | Path, text: str) -> None:
    """Replace `path` with `text` in one step, owner-only (0600).

    The text goes to a temp file with a unique name in the same folder and is flushed to disk
    before the rename, so two writers at once (the daily refit and a manual one) never mix their
    output, and after a power cut the file is the old one or the new one, never empty. An old path
    left as a link by `trioditis migrate` stays a link: the file it points to is replaced.
    """
    path = Path(path).resolve()
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)
    # Versions before 0.9.2 wrote through a fixed `<name>.tmp`; one may be left from a crash.
    with contextlib.suppress(OSError):
        path.with_name(path.name + ".tmp").unlink()


def _replace(src: str | Path, dst: str | Path) -> None:
    """`os.replace`, retried on Windows while the target is briefly denied (see `_WINDOWS`)."""
    if not _WINDOWS:
        os.replace(src, dst)
        return
    deadline = time.monotonic() + _REPLACE_WAIT_S
    delay = 0.005
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


def _fsync_dir(folder: Path) -> None:
    """Make a rename in `folder` survive a power cut (POSIX; Windows has no directory fsync)."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
