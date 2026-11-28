"""Whole-file writes to Trioditis's data folder, readable only by their owner."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def write_private(path: str | Path, text: str) -> None:
    """Replace `path` with `text` in one step, owner-only (0600).

    The text goes to a temp file with a unique name in the same folder and is flushed to disk
    before the rename, so two writers at once (the daily refit and a manual one) never mix their
    output, and after a power cut the file is the old one or the new one, never empty. An old path
    left as a link by `trioditis migrate` stays a link: the file it points to is replaced.
    """
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)
    # Versions before 0.9.2 wrote through a fixed `<name>.tmp`; one may be left from a crash.
    with contextlib.suppress(OSError):
        path.with_name(path.name + ".tmp").unlink()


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
