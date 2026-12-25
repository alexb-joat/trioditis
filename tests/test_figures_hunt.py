# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Figures that were wrong (hunt of 25 December 2026): what the reports say, against what the record holds."""

import os
import sqlite3
from types import SimpleNamespace

import pytest

from tests.test_refit import config
from trioditis.__main__ import main
from trioditis_metrics import MetricsDB


def record(path, n=20, **more):
    db = MetricsDB(path)
    for _ in range(n):
        db.record({"route": "r", "model": "m", "status": 200, "cost": 1.0,
                   "usage": {"prompt_tokens": 10, "completion_tokens": 1}, **more})
    db.close()
    return path


def cli(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main([str(a) for a in args])
    seen = capsys.readouterr()
    return e.value.code, seen.out, seen.err


def damaged(tmp_path):
    p = record(tmp_path / "metrics.db", 300)
    p.write_bytes(p.read_bytes()[:p.stat().st_size // 2])
    return p


def foreign(tmp_path):
    p = tmp_path / "metrics.db"
    p.write_bytes(b"not a database" * 500)
    return p


def no_permission(tmp_path):
    p = record(tmp_path / "metrics.db")
    os.chmod(p, 0)
    return p


def closed_folder(tmp_path):
    (tmp_path / "shut").mkdir()
    p = record(tmp_path / "shut" / "metrics.db")
    os.chmod(tmp_path / "shut", 0)
    return p


def readonly_folder(tmp_path):
    (tmp_path / "ro").mkdir()
    p = record(tmp_path / "ro" / "metrics.db")
    os.chmod(tmp_path / "ro", 0o500)
    return p


UNREADABLE = [(damaged, "back-up"), (foreign, "back-up")]
if os.name == "posix" and os.geteuid() != 0:  # root reads everything
    UNREADABLE += [(no_permission, "permission"), (closed_folder, "permission"), (readonly_folder, "copy")]


@pytest.mark.sqlite
@pytest.mark.parametrize("command", [["usage"], ["usage", "--json"], ["usage", "--outcomes"], ["usage", "--plan"], ["refit"]],
                         ids=" ".join)
@pytest.mark.parametrize("make, do", UNREADABLE, ids=lambda v: getattr(v, "__name__", v))
def test_a_record_that_cannot_be_read_is_never_no_calls(tmp_path, capsys, make, do, command):
    p = make(tmp_path)
    try:
        if command == ["refit"]:
            from trioditis import refit
            args = SimpleNamespace(db=str(p), out=str(tmp_path / "f.json"), notebook=str(tmp_path / "n.jsonl"),
                                   prices=None, days=28, json=False, dry_run=False)
            code = refit.run(config(), args)
            seen = capsys.readouterr()
            out, err = seen.out, seen.err
        else:
            code, out, err = cli(capsys, *command, "--db", p)
    finally:
        if p.parent != tmp_path:
            os.chmod(p.parent, 0o700)
    assert code == 1 and out == ""
    assert "cannot read the metrics database" in err and str(p) in err and do in err and "Traceback" not in err


@pytest.mark.sqlite
def test_a_locked_record_says_so(tmp_path, capsys):
    p = record(tmp_path / "metrics.db")
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("BEGIN EXCLUSIVE")
    try:
        code, out, err = cli(capsys, "usage", "--db", p)
    finally:
        c.rollback()
        c.close()
    assert code == 1 and out == "" and "locked" in err and "again" in err


@pytest.mark.sqlite
def test_a_record_nothing_was_written_to_is_still_no_calls(tmp_path, capsys):
    (tmp_path / "metrics.db").write_bytes(b"")
    code, out, _ = cli(capsys, "usage", "--db", tmp_path / "metrics.db")
    assert code == 0 and "no calls recorded yet" in out and "no metrics database" not in out
    assert cli(capsys, "usage", "--plan", "--db", tmp_path / "missing.db")[0] == 0
