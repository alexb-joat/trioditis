# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Audit S13: the prompt and session fingerprints in the logs are salted per install."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys

import pytest

from trioditis import plan
from trioditis.security import fingerprint, install_salt, legacy_fingerprint
from trioditis_metrics.db import MetricsDB

CALL = {"route": "code", "model": "big", "local": False, "status": 200, "cost": 0.01,
        "usage": {"prompt_tokens": 100, "completion_tokens": 10}}


def test_each_install_has_its_own_values(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "one"))
    one = fingerprint("fix the failing test", kind="prompt")
    assert fingerprint("fix the failing test", kind="prompt") == one  # stable within an install
    assert re.fullmatch(r"[0-9a-f]{16}", one) and one != legacy_fingerprint("fix the failing test")
    assert fingerprint("fix the failing test", kind="session") != one  # a prompt and an id never share one
    salt = tmp_path / "one" / "plan-salt"
    assert len(salt.read_text(encoding="ascii").strip()) == 64
    if sys.platform != "win32":
        assert stat.S_IMODE(salt.stat().st_mode) == 0o600
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "two"))
    assert fingerprint("fix the failing test", kind="prompt") != one


def test_a_session_value_is_the_thread_fp_plan_import_records(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path))
    sid = "3f0c9a52-1111-4000-8000-000000000001"
    fp = fingerprint(sid, kind="session")
    salt = plan.load_salt(create=False)
    assert fp == plan._hash(salt, "session\0" + sid, 16)
    assert fp == hashlib.sha256(f"{salt}\0session\0{sid}".encode()).hexdigest()[:16]


def test_an_unwritable_data_folder_keeps_the_old_formula_and_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "ro"))

    def refused(path=None, create=True):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(plan, "load_salt", refused)
    assert fingerprint("hello", kind="prompt") == legacy_fingerprint("hello")
    assert fingerprint("again", kind="prompt") == legacy_fingerprint("again")
    err = capsys.readouterr().err
    assert err.count("stay unsalted") == 1 and "plan-salt" in err  # once per run, naming the file


def test_reading_the_salt_never_creates_it(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path))
    assert install_salt(create=False) is None
    assert not (tmp_path / "plan-salt").exists()


def _usage(args, capsys) -> dict:
    from trioditis.__main__ import main
    with pytest.raises(SystemExit) as e:
        main(args)
    assert e.value.code == 0
    return json.loads(capsys.readouterr().out)


def test_usage_session_finds_rows_from_before_the_salt(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    db = MetricsDB(tmp_path / "metrics.db")
    db.record({**CALL, "model": "old", "session_fp": legacy_fingerprint("eval/run-1")})  # 0.9.2 or earlier
    db.record({**CALL, "model": "new", "session_fp": fingerprint("eval/run-1", kind="session")})
    db.record({**CALL, "model": "other", "session_fp": fingerprint("eval/run-2", kind="session")})
    db.close()
    args = ["--config", str(tmp_path / "none.yaml"), "usage", "--db", str(tmp_path / "metrics.db"), "--json"]
    out = _usage([*args, "--session", "eval/run-1"], capsys)
    assert sorted(r["key"] for r in out["rows"]) == ["new", "old"]
    assert out["session"] == fingerprint("eval/run-1", kind="session")


def test_usage_session_without_a_salt_reads_only_and_finds_old_rows(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("TRIODITIS_HOME", str(home))
    db = MetricsDB(tmp_path / "metrics.db")
    db.record({**CALL, "model": "old", "session_fp": legacy_fingerprint("eval/run-1")})
    db.close()
    args = ["--config", str(tmp_path / "none.yaml"), "usage", "--db", str(tmp_path / "metrics.db"), "--json"]
    out = _usage([*args, "--session", "eval/run-1"], capsys)
    assert [r["key"] for r in out["rows"]] == ["old"]
    assert not (home / "plan-salt").exists() and not os.path.exists(home)
