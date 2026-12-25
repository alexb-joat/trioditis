# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis migrate`: the one-time move of Trioditis's files out of the old shared
folder (~/.hlidskjalv, which Lunete also uses) into its own (~/.trioditis).

Which folders:
  neither variable set              ~/.hlidskjalv     -> ~/.trioditis
  HLIDSKJALV_HOME and TRIODITIS_HOME $HLIDSKJALV_HOME  -> $TRIODITIS_HOME
  only one of them                  nothing moves: that folder is your choice

How: only the files Trioditis owns move (home.OWNED_*); everything else in the old
folder stays. Each file is hard-linked (or, across disks, copied) into a staging folder
that is renamed into place in one step, and then each old path is swapped for a link
to the new file in one step, so a dashboard reading the old path never sees a gap.
metrics.db is held with an exclusive SQLite lock throughout, which also rolls back a
journal left by a crash. Two moves take turns (_turn), and the second looks again before it
acts. It is safe to run again: a finished move is not repeated, an interrupted one is completed, and when both folders hold the same file under different
contents nothing is merged (Trioditis uses the new folder; the old file is left alone).

On Windows, where links need extra rights, nothing moves yet: Trioditis keeps reading
the old folder. Every move is printed and appended to migrate.log in the new folder.
"""

from __future__ import annotations

import contextlib
import errno
import filecmp
import os
import shlex
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from trioditis_metrics.home import OWNED_DIRS, data_home, folder_pair, owned_names

from .privatefile import _fsync_dir, owner_only

WRITER_RETRIES = 3       # a writer seen on metrics.db is asked about this many times...
WRITER_WAIT_S = 0.5      # ...this far apart, before the move is refused
TURN_WAIT_S = 60.0       # how long a second move waits for the one that is running
LOCK_TIMEOUT_S = 5.0     # how long to wait for the exclusive lock on metrics.db
EDITED_BY_HAND = ("budget.json", "prices.json")
# Written by `serve` for dashboards and never read back, so a copy of either in both folders is no
# conflict: the newer one is kept and the old path linked to it again. 0.9.0 and earlier, run after the
# move, write them at the old path by replacing the file, which turns its link back into a file.
REWRITTEN = ("hardware.json", "accounts.json")
OLDER_VERSION = ("an older Trioditis (0.9.0 or before) running after the move, which writes the old folder by "
                 "replacing files")
STAGE_NAME = ".migrating"  # the staging folder inside an existing new folder


@dataclass
class Plan:
    source: Path | None = None        # the old folder, through its links
    target: Path | None = None        # the new folder
    move: list[str] = field(default_factory=list)     # entries to move now
    finish: list[str] = field(default_factory=list)   # already in target (same file): only the link is missing
    clash: list[str] = field(default_factory=list)    # in both folders as different files
    relink: list[str] = field(default_factory=list)   # REWRITTEN files in both: keep the newer, link again
    note: str = ""                    # why nothing moves, when nothing does

    @property
    def work(self) -> bool:
        return bool(self.move or self.finish or self.relink) and not self.clash

    @property
    def todo(self) -> list[str]:
        return self.move + self.finish + self.relink


def _say(line: str, file=None) -> None:
    """print() that never fails on a character the terminal can't show (a home folder in Cyrillic, an ASCII terminal):
    the error would stop the move halfway."""
    file = file or sys.stdout
    try:
        print(line, file=file)
    except UnicodeEncodeError:
        print(line.encode("ascii", "backslashreplace").decode("ascii"), file=file)


def _windows() -> bool:
    return sys.platform == "win32"


def folders() -> tuple[Path | None, Path | None, str]:
    """(old, new, note): which folders the move is between, from the variables the user set."""
    old_dir, new_dir = folder_pair()
    if old_dir is not None:
        return old_dir, new_dir, ""
    new, old = os.environ.get("TRIODITIS_HOME"), os.environ.get("HLIDSKJALV_HOME")
    if new:
        return None, None, f"TRIODITIS_HOME is set ({new}): nothing to move"
    return None, None, (f"HLIDSKJALV_HOME is set ({old}), so Trioditis keeps using that folder. To move, set "
                        f"TRIODITIS_HOME to the new folder as well and run `trioditis migrate`; or just rename "
                        f"the variable to TRIODITIS_HOME and keep the folder")


def plan() -> Plan:
    old, new, note = folders()
    if old is None or new is None:
        return Plan(note=note)
    src = old.resolve()
    if not src.is_dir():
        return Plan(note=f"nothing to move: {old} does not exist")
    names = [n for n in owned_names(src) if not (src / n).is_symlink()]
    if not names:
        return Plan(note=f"nothing to move: no Trioditis files left in {src}")
    dst = new.resolve()
    if dst == src:
        return Plan(note=f"nothing to move: {old} and {new} are the same folder")
    if _windows():
        return Plan(source=src, target=dst, note=(
            f"on Windows the files stay in {src} for now (links there need extra rights); "
            f"Trioditis keeps reading them"))
    p = Plan(source=src, target=dst)
    for n in names:
        there = dst / n
        if not (there.exists() or there.is_symlink()):
            p.move.append(n)
        elif there.exists() and not there.is_symlink() and _same(src / n, there):
            p.finish.append(n)
        elif n in REWRITTEN and there.is_file() and not there.is_symlink():
            p.relink.append(n)
        else:
            p.clash.append(n)
    if p.clash and p.move:  # stopped before anything moved: the old folder, with metrics.db, stays in use
        first = p.clash[0]
        p.note = (f"both {src} and {dst} have {', '.join(p.clash)}, so nothing moved and nothing is merged: "
                  f"Trioditis keeps using {src}, where all its files still are, and ignores the copies in {dst}. "
                  f"To finish the move, keep the old copies: copy anything you want from {dst / first} into "
                  f"{src / first}, then delete {', '.join(str(dst / n) for n in p.clash)} and run "
                  f"`trioditis migrate`")
    elif p.clash:
        first = p.clash[0]
        p.note = (f"both {src} and {dst} have {', '.join(p.clash)}: Trioditis uses {dst} and nothing is merged. "
                  f"The old path should be a link to the new file; something replaced it with a file: usually "
                  f"{OLDER_VERSION}, or an editor that saves by replacing the file. Stop the older version if one "
                  f"runs, copy anything you want from {src / first} into {dst / first}, then link the old path "
                  f"again: {_link_command(src / first, dst / first)}")
    return p


def _copy(old: Path, new: Path, held: list | None = None) -> None:
    """A copy with the file's times and rights. With `held`, the handle on `old` goes there and stays open: closing any
    handle on a database drops the locks this process holds on it, and a router could then write to it unseen."""
    if held is None:
        shutil.copy2(old, new)
        return
    held.append(open(old, "rb"))  # noqa: SIM115 (the caller closes it, after the lock)
    with open(new, "xb") as out:
        shutil.copyfileobj(held[-1], out)
    shutil.copystat(old, new)


def _equal(old: Path, new: Path, held: list) -> bool:
    """Equal bytes, with the handle on `old` left open in `held` (see _copy)."""
    held.append(open(old, "rb"))  # noqa: SIM115
    with open(new, "rb") as other:
        while True:
            a, b = held[-1].read(1 << 20), other.read(1 << 20)
            if a != b:
                return False
            if not a:
                return True


def _same(old: Path, new: Path, held: list | None = None) -> bool:
    """`new` already holds what `old` holds: the same file (a hard link), a copy with equal bytes (a move
    across disks interrupted before the links), or for a folder, every entry of `old` equal in `new`
    (a folder copy interrupted while the old one was being removed)."""
    if old.is_dir():
        if not new.is_dir():
            return False
        for entry in old.rglob("*"):
            there = new / entry.relative_to(old)
            if entry.is_symlink():
                if not (there.is_symlink() and os.readlink(there) == os.readlink(entry)):
                    return False
            elif entry.is_dir():
                if not there.is_dir():
                    return False
            elif not (there.is_file() and filecmp.cmp(entry, there, shallow=False)):
                return False
        return True
    return new.is_file() and (os.path.samefile(old, new) or (
        filecmp.cmp(old, new, shallow=False) if held is None else _equal(old, new, held)))


def writers(db: Path) -> list[str]:
    """Other processes holding `db` open for writing, as "pid N (name)". Linux only (reads /proc);
    elsewhere [] and the exclusive lock is the only guard. Read-only openers (dashboards) don't count."""
    proc = Path("/proc")
    if not (proc / "self" / "fdinfo").is_dir():
        return []
    real, me, found = str(db.resolve()), os.getpid(), []
    for pdir in proc.iterdir():
        if not pdir.name.isdigit() or int(pdir.name) == me:
            continue
        try:
            fds = list((pdir / "fd").iterdir())
        except OSError:  # another user's process, or gone
            continue
        for fd in fds:
            try:
                if os.readlink(fd) != real:
                    continue
                info = (pdir / "fdinfo" / fd.name).read_text()
                flags = int(next(ln for ln in info.splitlines() if ln.startswith("flags:")).split()[1], 8)
            except (OSError, StopIteration, ValueError, IndexError):
                continue
            if flags & os.O_ACCMODE != os.O_RDONLY:
                try:
                    name = (pdir / "comm").read_text().strip()
                except OSError:
                    name = "?"
                found.append(f"pid {pdir.name} ({name})")
                break
    return found


class Refused(Exception):
    """The move cannot start safely right now; nothing was changed."""


@contextlib.contextmanager
def _turn(folder: Path):
    """One move at a time: a lock on the old folder itself, so no lock file is left behind and it works without a
    metrics.db. Where a folder can't be locked (some network file systems) the move goes on, and apply() looks
    at each old path again right after linking it. Yields whether this move has the lock."""
    try:
        import fcntl
    except ImportError:  # Windows, where nothing moves
        yield False
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        yield False
        return
    try:
        give_up, said, locked = time.monotonic() + TURN_WAIT_S, False, True
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise Refused(f"another Trioditis is moving {folder} and has not finished after "
                                  f"{TURN_WAIT_S:g} s; run `trioditis migrate` once it has") from None
                if not said:
                    _say(f"another Trioditis is moving {folder}; waiting for it", file=sys.stderr)
                    said = True
                time.sleep(0.05)
            except OSError:
                locked = False
                break
        yield locked
    finally:
        os.close(fd)  # gives the lock back


def _lock(db: Path) -> sqlite3.Connection:
    for attempt in range(WRITER_RETRIES):
        busy = writers(db)
        if not busy:
            break
        if attempt == WRITER_RETRIES - 1:
            raise Refused(f"{db} is open for writing by {', '.join(busy)}: stop it "
                          f"(for the service: systemctl --user stop trioditis), then run `trioditis migrate`")
        time.sleep(WRITER_WAIT_S)
    conn = sqlite3.connect(db, timeout=LOCK_TIMEOUT_S, isolation_level=None)
    try:
        # A write-ahead log (newer routers write one) goes into metrics.db first, so the move carries every
        # call: one a crashed router left, or the empty one a dashboard opens. Nothing to do in an older file.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("BEGIN EXCLUSIVE")  # rolls back a journal left by a crashed writer, then holds writers off
    except sqlite3.OperationalError as err:
        conn.close()
        if "readonly" in str(err):  # a write-ahead log needs its -shm file next to the database
            raise Refused(f"could not lock {db}: {db.parent} is not writable; make it writable "
                          f"(chmod u+w {shlex.quote(str(db.parent))}), then run `trioditis migrate`") from err
        raise Refused(f"could not lock {db} ({err}): another program is writing to it; retry in a moment") from err
    wal = Path(str(db) + "-wal")
    if wal.exists() and wal.stat().st_size:
        conn.close()
        raise Refused(f"{db} still has calls in its write-ahead log ({wal}) because a program is reading it; "
                      f"close Lunete or `trioditis usage` for a moment, then retry")
    return conn


def _nobody_else(conn: sqlite3.Connection, db: Path) -> None:
    """Before metrics.db is copied and the old file goes: refuse while another program has it open, also one writers()
    can't see (on macOS, in another container). It would go on recording calls in the file that is gone. SQLite gives up
    the write-ahead log only when nobody else has the file open; a file without one doesn't tell."""
    try:
        conn.execute("ROLLBACK")
        conn.execute("PRAGMA journal_mode=DELETE")  # the router turns the log on again when it opens the file
        conn.execute("BEGIN EXCLUSIVE")
        alone = conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    except sqlite3.OperationalError:
        alone = False
    if not alone:
        raise Refused(f"could not copy {db} to another disk: another program has it open, and its later calls would be "
                      f"lost. Stop every running Trioditis, also in containers, and close Lunete, then run `trioditis migrate`")


def apply(p: Plan, log, alone: bool = True) -> list[str]:
    """Carry out the plan. Returns the moved names. Raises Refused before changing anything. `alone`: no other move
    can be running (_turn has the lock), so what an interrupted one left behind can be cleared."""
    if not (p.work and p.source and p.target):
        raise ValueError("apply() needs a plan with work in it")
    src, dst = p.source, p.target
    lock = _lock(src / "metrics.db") if "metrics.db" in p.move + p.finish else None
    # The plan may be older than another run's move. Its old paths are links by now, and on Python 3.11 to 3.13
    # os.link copies the link itself: moved again, each real file would be replaced by a link to itself.
    overtaken = Refused(f"{src} changed while this move was starting, probably because another Trioditis moved it; "
                        f"run `trioditis migrate` to see what is left")
    if any((src / n).is_symlink() for n in p.todo):
        if lock is not None:
            lock.close()
        raise overtaken
    files = [n for n in p.move if n not in OWNED_DIRS]
    links = files + [n for n in p.finish if n not in OWNED_DIRS]
    for n in p.relink:  # keep the newer copy: the old path's when an older version wrote it last
        if (src / n).stat().st_mtime > (dst / n).stat().st_mtime:
            tmp = dst / f".{n}.trioditis-newer"
            shutil.copy2(src / n, tmp)
            _flush(tmp)
            os.replace(tmp, dst / n)
    swapped: list[str] = []
    held: list = []  # open handles on the old metrics.db: closing one before the lock's own end would drop the lock
    made = not dst.exists()
    try:
        dirs = [n for n in p.move if n in OWNED_DIRS]
        copied = set()
        # What each old file is now, and what this run puts in the new folder: both folders are looked at again before
        # an old path turns into a link, since a program may save into either one meanwhile.
        origin = {n: _state(src / n) for n in links}
        placed = {n: _state(dst / n) for n in links if n not in files}
        for n in placed:  # a crashed router's write-ahead log may just have gone into the old metrics.db (_lock)
            if not _same(src / n, dst / n, held if n == "metrics.db" else None):
                raise Refused(f"{src / n} has changed since it was copied to {dst / n}; run `trioditis migrate` again "
                              f"to see what to do")
        if files:
            # Staged next to the new folder, or inside it when it exists already: it may be a mount
            # of its own (a Docker volume), and a rename can't cross into another file system.
            # Its name is this run's own: where two runs meet without a lock, one must not clear the other's folder,
            # which may turn into the new data folder while it is being cleared.
            if alone or lock is not None:
                for left in (*dst.parent.glob(f".{dst.name}.migrating*"), *dst.glob(f"{STAGE_NAME}*")):
                    shutil.rmtree(left)  # left by an interrupted run: it only ever holds links or copies
            own = f"{os.getpid()}-{time.time_ns()}"
            stage = dst / f"{STAGE_NAME}-{own}" if dst.exists() else dst.parent / f".{dst.name}.migrating-{own}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            stage.mkdir(mode=0o700)
            try:
                for n in files:
                    try:
                        os.link(src / n, stage / n)
                    except OSError:  # another disk, or a file system without hard links
                        if not (src / n).is_symlink():
                            if n == "metrics.db":
                                _nobody_else(lock, src / n)
                                origin[n] = _state(src / n)
                            _copy(src / n, stage / n, held if n == "metrics.db" else None)
                            _flush(stage / n)
                            copied.add(n)
                    placed[n] = _state(stage / n)
                    if (src / n).is_symlink():  # looked at again: without a lock, another run may have finished since
                        raise overtaken
                if dst.exists():
                    for n in files:
                        os.rename(stage / n, dst / n)
                else:
                    os.rename(stage, dst)  # the new folder appears whole, never half-filled
            finally:
                shutil.rmtree(stage, ignore_errors=True)
        dst.mkdir(mode=0o700, parents=True, exist_ok=True)
        _fsync_dir(dst)
        _fsync_dir(dst.parent)
        try:
            for n in links + p.relink:
                tmp = src / f".{n}.{os.getpid()}.trioditis-link"  # its own name: two runs never swap each other's
                if tmp.is_symlink() or tmp.exists():
                    tmp.unlink()
                os.symlink(_link_to(dst / n, src), tmp)
                try:
                    _state(dst / n)  # there to link to
                    # Saved in the old folder since: the link would hide it. Saved only in the new one, which is in use
                    # from the moment the files are in it: that is the newer file, and the link leads to it.
                    if n in origin and _state(src / n) != origin[n] and not os.path.samefile(src / n, dst / n):
                        raise OSError(f"{src / n} changed while it was being moved")
                except OSError:
                    tmp.unlink()
                    raise
                os.replace(tmp, src / n)  # the old path turns into a link in one step
                swapped.append(n)
                if n in p.relink:
                    log(f"linked {src / n} to {dst / n} again, keeping the newer copy: the old path had become "
                        f"a file, usually written by {OLDER_VERSION}")
                    continue
                how = "copied (other disk)" if n in copied else "moved"
                log(f"{how} {src / n} -> {dst / n}; the old path is now a link")
        except OSError:
            left = [n for n in links if n in placed and n not in swapped and not (src / n).is_symlink()]
            _take_back([n for n in left if _still_a_copy(src / n, dst / n, placed[n], n in files, held)], dst, made)
            raise
        for n in dirs + [n for n in p.finish if n in OWNED_DIRS]:
            if n in p.finish:  # copied before an interruption: only the old copy is left to remove
                _remove_copied(src / n, dst / n)
                how = "copied (other disk)"
            else:
                try:
                    os.rename(src / n, dst / n)
                    how = "moved"
                except OSError as err:
                    if err.errno != errno.EXDEV:
                        raise
                    part = dst / f".{n}.migrating"  # a copy cut short never sits under the real name
                    if part.exists():
                        shutil.rmtree(part)
                    shutil.copytree(src / n, part, symlinks=True)
                    _flush(part)
                    os.rename(part, dst / n)
                    _fsync_dir(dst)
                    _remove_copied(src / n, dst / n)
                    how = "copied (other disk)"
            os.symlink(_link_to(dst / n, src), src / n, target_is_directory=True)
            log(f"{how} {src / n}/ -> {dst / n}/; the old path is now a link")
    finally:
        if lock is not None:
            if lock.in_transaction:
                lock.execute("ROLLBACK")
            lock.close()
        for f in held:
            f.close()
    return p.todo


def _unwritable(p: Plan) -> list[Path]:
    """The folders the move must write that this user can't: the old one (each old path turns into a link)
    and the new one, or the nearest folder above it that exists."""
    target = p.target
    while not target.exists() and target.parent != target:
        target = target.parent
    return [f for f in dict.fromkeys((p.source, target)) if not os.access(f, os.W_OK | os.X_OK)]


def _remove_copied(old: Path, new: Path) -> None:
    """Remove a folder that was copied, unless a program saved something into it since."""
    if not _same(old, new):
        raise OSError(f"{old} changed while it was being copied, so it stays; `trioditis migrate` says what to do")
    shutil.rmtree(old)


def _in_use(p: Plan) -> Path:
    """The folder Trioditis reads now, after a move that stopped: the new one once every file is there."""
    return p.target if data_home().resolve() == p.target else p.source


def _state(path: Path) -> tuple[int, int, int]:
    """Changes whenever a program saves the file: which file it is, its size and when it was written."""
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns


def _calls_in_log(db: Path) -> bool:
    """`db` is a metrics.db whose write-ahead log holds calls that are not in the file itself."""
    try:
        return db.name == "metrics.db" and Path(str(db) + "-wal").stat().st_size > 0
    except FileNotFoundError:
        return False


def _still_a_copy(old: Path, new: Path, placed: tuple, ours: bool, held: list) -> bool:
    """Whether `new` can be removed: nothing was saved there since it was `placed`. `ours`: this run put it there;
    one that was there before must also still hold what `old` holds."""
    try:
        if _calls_in_log(new):
            return False
        return os.path.samefile(old, new) or (_state(new) == placed and (
            ours or _same(old, new, held if old.name == "metrics.db" else None)))
    except OSError:
        return False


def _take_back(names: list[str], dst: Path, made: bool) -> None:
    """When an old path can't turn into a link (often an old folder that isn't writable), remove the new
    folder's copies of the files whose old path is still a real file: they are hard links or equal copies,
    so nothing is lost, and the old folder alone stays in use (home.move_pending) until a rerun moves them.
    Left in place, a program that replaces one of the files would split the pair and the rerun would clash."""
    for n in names:
        try:
            (dst / n).unlink()
        except OSError:
            pass  # the rerun still finishes it: a copy equal to the old file counts as moved
    if made:  # this run made the new folder: it goes again when nothing is left in it
        try:
            dst.rmdir()
        except OSError:
            pass


def _link_to(target: Path, folder: Path) -> str:
    """The link text for `target`, relative to `folder` (for example ../.trioditis/metrics.db), so the
    link also works where the two folders sit under another root: a Docker volume seen from the host."""
    try:
        return os.path.relpath(target, folder)
    except ValueError:  # another drive on Windows: no relative path exists
        return str(target)


def _link_command(old: Path, new: Path) -> str:
    """The command that makes `old` a link to `new` again, ready to paste. `ln -sf` puts the link inside a real
    folder instead of replacing it, so a folder is set aside first."""
    link, old_q = shlex.quote(_link_to(new, old.parent)), shlex.quote(str(old))
    if old.is_dir():
        return f"mv {old_q} {shlex.quote(str(old) + '.old')} && ln -s {link} {old_q}"
    return f"ln -sf {link} {old_q}"


def _flush(path: Path) -> None:
    """A copy, or a folder with all it holds, on the disk itself before the original goes: a power cut soon after
    the move would otherwise leave an empty new file and no old one."""
    if path.is_symlink():
        return
    if path.is_dir():
        for entry in path.iterdir():
            _flush(entry)
        _fsync_dir(path)
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as err:  # some network and shared folders can't flush; a disk that fails or is full stops the move
        if err.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise
    finally:
        os.close(fd)


def _logger(p: Plan, out):
    def log(line: str) -> None:
        _say(line, file=out)
        try:
            fd = os.open(p.target / "migrate.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            owner_only(fd)
            with os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {line}\n")
        except OSError:
            pass  # the line is printed either way
    return log


def run(args) -> int:
    """The `migrate` command. 0: moved, or nothing to move; 1: refused, or both folders hold the files."""
    p = plan()
    if not p.todo:
        _say(p.note)
        return 1 if p.clash else 0
    if p.clash:
        _say(p.note)
        return 1
    names = ", ".join(p.todo)
    if args.dry_run:
        _say(f"would move from {p.source} to {p.target}, leaving a link at each old path: {names}")
        _say(f"everything else in {p.source} stays there")
        busy = writers(p.source / "metrics.db") if "metrics.db" in p.move + p.finish else []
        if busy:
            _say(f"metrics.db is open for writing by {', '.join(busy)}: stop it before the real run")
        locked = _unwritable(p)
        for folder in locked:
            _say(f"{folder} is not writable, so the move would stop: make it writable for your user "
                  f"(chmod u+w {shlex.quote(str(folder))}) before the real run")
        _say("nothing written (dry run)")
        return 1 if locked else 0
    try:
        with _turn(p.source) as alone:
            first, p = p, plan()  # another run may have moved the files since the first look
            if not p.todo:
                _say(_done_by_another(first))
                return 0
            if p.clash:
                _say(p.note)
                return 1
            moved = apply(p, _logger(p, sys.stdout), alone)
    except Refused as err:
        _say(f"nothing moved: {err}", file=sys.stderr)
        return 1
    except OSError as err:
        _say(f"the move stopped partway: {err}. Trioditis keeps using {_in_use(p)} until it finishes. Fix the "
              f"cause (often {p.source} or {p.target.parent} is not writable) and run `trioditis migrate` again: "
              f"it finishes the move", file=sys.stderr)
        return 1
    _after(moved, p, sys.stdout)
    return 0


def at_start() -> None:
    """Called by `serve` before anything reads the data folder. Never stops the router: if the move
    can't happen now, Trioditis keeps using the old folder and says why on stderr."""
    try:
        p = plan()
    except OSError as err:
        _say(f"warning: data folder check failed ({err}); `trioditis migrate --dry-run` shows the state",
              file=sys.stderr)
        return
    if p.clash or (p.note and p.source):  # both folders hold the files, or Windows
        _say(f"warning: {p.note}", file=sys.stderr)
    if not p.work:
        return
    try:
        with _turn(p.source) as alone:
            first, p = p, plan()  # another run may have moved the files since the first look
            if not p.todo:
                _say(_done_by_another(first), file=sys.stderr)
                return
            if p.clash:
                _say(f"warning: {p.note}", file=sys.stderr)
                return
            moved = apply(p, _logger(p, sys.stderr), alone)
    except (Refused, OSError) as err:
        _say(f"warning: the data folder was not moved completely ({err}); Trioditis keeps using {_in_use(p)}",
              file=sys.stderr)
        return
    _after(moved, p, sys.stderr)


def _done_by_another(p: Plan) -> str:
    return f"another Trioditis has just moved the data folder to {p.target}: nothing left to do"


def _after(moved: list[str], p: Plan, out) -> None:
    _say(f"Trioditis's data folder is now {p.target}", file=out)
    hand = [n for n in EDITED_BY_HAND if n in moved]
    if hand:
        _say(f"edit {' and '.join(hand)} in {p.target} from now on: an editor that saves by replacing "
              f"the file would cut the link at the old path", file=out)


def check_lines() -> list[str]:
    """For `check`: Trioditis files still waiting in the old folder, or in both folders."""
    try:
        p = plan()
    except OSError as err:
        return [f"data folder: could not inspect it ({err})"]
    if p.clash:
        return [f"data folder: {p.note}"]
    if p.work and not (p.move or p.finish):
        return [f"data folder: {', '.join(p.relink)} in {p.source} turned from links back into files, usually "
                f"written by {OLDER_VERSION}; `serve` links them to {p.target} again when it starts, keeping "
                f"the newer copy (or run `trioditis migrate`)"]
    if p.work:
        return [f"data folder: Trioditis files are still in {p.source} ({', '.join(p.todo)}); "
                f"`trioditis migrate --dry-run` shows the move to {p.target}, and `serve` makes it when it starts"]
    if p.note and p.source:  # Windows
        return [f"data folder: {p.note}"]
    return []
