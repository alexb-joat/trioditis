# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The suite closes what it opens. Each MetricsDB holds three files (the database, its -wal and its -shm), and
tests that never closed theirs left 1,355 files open by the end of a run (peak 1,514, 18 Dec 2026). A terminal's
usual limit is 1,024, so `scripts/check.py` ended there in "OSError: [Errno 24] Too many open files" and the
pre-push hook refused the push. conftest.py now closes every MetricsDB a test opened."""
from __future__ import annotations

from pathlib import Path

import pytest

from trioditis_metrics.db import MetricsDB

PROC = Path("/proc/self/fd")
linux_only = pytest.mark.skipif(not PROC.is_dir(), reason="reads the open files from /proc (Linux)")
left_open: list[Path] = []
kept: list[MetricsDB] = []


def _open_files_under(folder: Path) -> list[str]:
    held = []
    for fd in PROC.iterdir():
        try:
            target = str(fd.readlink())
        except OSError:                                        # the fd closed while we listed them
            continue
        if target.startswith(str(folder)):
            held.append(target.removeprefix(str(folder)))
    return sorted(held)


@linux_only
def test_a_test_may_forget_to_close_its_metrics_db(tmp_path):
    """The first half: open one and leave it, as most tests do. The next test looks at what stayed open."""
    kept.append(MetricsDB(tmp_path / "metrics.db"))            # something still refers to it, as an app would
    left_open.append(tmp_path)
    assert _open_files_under(tmp_path)                         # open while the test runs


@linux_only
def test_the_forgotten_metrics_db_was_closed_after_its_test():
    if not left_open:
        pytest.skip("needs the test above to have run first")
    assert _open_files_under(left_open[0]) == []


def test_a_metrics_db_closed_by_its_test_can_be_closed_again(tmp_path):
    """conftest closes every MetricsDB after the test, also the ones a test closed itself."""
    db = MetricsDB(tmp_path / "metrics.db")
    db.close()
    db.close()
