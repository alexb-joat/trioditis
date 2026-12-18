# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`.githooks/pre-push` runs scripts/check.py before a push, but not when the push only deletes branches or tags:
no commit goes out then, and the whole suite ran (and could fail) before `git push origin --delete old-branch`."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ZERO = "0" * 40
SHA = "4f7b1c9" + "a" * 33
pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None,
                                reason="runs the hook under sh with python3 on the PATH")


def _run_hook(tmp_path, stdin: str) -> subprocess.CompletedProcess:
    """The hook in a folder whose scripts/check.py only says that it ran, with `python3` as the interpreter."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check.py").write_text('print("check.py ran")\nraise SystemExit(3)\n', encoding="utf-8")
    hook = tmp_path / "pre-push"
    shutil.copy(ROOT / ".githooks" / "pre-push", hook)
    return subprocess.run(["sh", str(hook), "origin", "git@example.invalid:a/b.git"], input=stdin, cwd=tmp_path,  # noqa: S603, S607
                          capture_output=True, text=True, timeout=30)


def test_a_push_that_only_deletes_skips_the_check(tmp_path):
    done = _run_hook(tmp_path, f"(delete) {ZERO} refs/heads/old-a {SHA}\n(delete) {ZERO} refs/heads/old-b {SHA}\n")
    assert done.returncode == 0
    assert "check.py ran" not in done.stdout
    assert "only deletes" in done.stdout + done.stderr


def test_a_push_with_a_commit_runs_the_check_and_keeps_its_exit_code(tmp_path):
    done = _run_hook(tmp_path, f"refs/heads/main {SHA} refs/heads/main {ZERO}\n")
    assert "check.py ran" in done.stdout
    assert done.returncode == 3


def test_a_delete_next_to_a_commit_still_runs_the_check(tmp_path):
    done = _run_hook(tmp_path, f"(delete) {ZERO} refs/heads/old {SHA}\nrefs/heads/main {SHA} refs/heads/main {SHA}\n")
    assert "check.py ran" in done.stdout
    assert done.returncode == 3


def test_a_push_of_nothing_runs_the_check(tmp_path):
    """No ref lines (git sends none when everything is up to date): the hook behaves as before."""
    done = _run_hook(tmp_path, "")
    assert "check.py ran" in done.stdout
