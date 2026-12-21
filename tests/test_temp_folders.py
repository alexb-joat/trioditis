# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A test run leaves nothing in the temp folder (tests/conftest.py): each run used to leave about 250 folders and
51 MB, and on a computer whose /tmp is a RAM disk they filled it."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_in(tmp: Path, code: str) -> None:
    env = {**os.environ, "TMPDIR": str(tmp), "TEMP": str(tmp), "TMP": str(tmp)}
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, check=True, timeout=60)


def test_folders_a_test_makes_are_gone_when_the_run_ends(tmp_path):
    # mkstemp's file is closed, as a test's would be: Windows can't delete a file that is still open.
    run_in(tmp_path, "import os, tests.conftest, tempfile, subprocess, sys\n"
                     "tempfile.mkdtemp(); os.close(tempfile.mkstemp()[0])\n"
                     "subprocess.run([sys.executable, '-c', 'import tempfile; tempfile.mkdtemp()'], check=True)")
    assert sorted(p.name for p in tmp_path.iterdir()) == [], "left behind in the temp folder"


def test_a_run_folder_a_killed_run_left_goes_a_day_later(tmp_path):
    old, recent = tmp_path / "trioditis-tests-old", tmp_path / "trioditis-tests-recent"
    for folder in (old, recent):
        (folder / "inside").mkdir(parents=True)
    day_ago = time.time() - 86400 - 60
    os.utime(old, (day_ago, day_ago))
    run_in(tmp_path, "import tests.conftest")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["trioditis-tests-recent"], \
        "the old run's folder goes; one a run may still be using stays"
