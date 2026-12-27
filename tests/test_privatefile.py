# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
import json
import os
import stat
import sys
import threading

import pytest

from trioditis import privatefile
from trioditis.pricefacts import write_prices
from trioditis.privatefile import write_private


def test_two_writers_at_once_never_mix_their_files(tmp_path):
    # Audit C13: every writer used the same `<name>.tmp`, so a daily refit and a manual one (or two
    # `prices import` runs) truncated each other's half-written file, or renamed it away mid-write.
    path = tmp_path / "prices.json"
    tables = [{f"model-{w}-{i}": {"input": w, "output": i} for i in range(20_000)} for w in range(6)]
    errors = []

    def writer(table):
        try:
            for _ in range(8):
                write_prices(path, table)
        except Exception as e:  # noqa: BLE001 - any failure is the finding
            errors.append(repr(e))

    threads = [threading.Thread(target=writer, args=(t,)) for t in tables]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert json.loads(path.read_text(encoding="utf-8")) in tables
    assert [p.name for p in tmp_path.iterdir()] == ["prices.json"]


def test_written_owner_only_and_flushed(tmp_path, monkeypatch):
    synced = []
    real = os.fsync
    monkeypatch.setattr(privatefile.os, "fsync", lambda fd: synced.append(fd) or real(fd))
    path = tmp_path / "sub" / "doc.json"
    write_private(path, "one\n")
    write_private(path, "two\n")
    assert path.read_text(encoding="utf-8") == "two\n"
    assert synced, "the text must reach the disk before the rename"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failed_write_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "doc.json"
    write_private(path, "old\n")

    def no_rename(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(privatefile.os, "replace", no_rename)
    with pytest.raises(OSError, match="disk full"):
        write_private(path, "new\n")
    assert path.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["doc.json"]


def test_windows_retries_a_rename_that_is_denied_for_a_moment(tmp_path, monkeypatch):
    # CI on Windows (0.9.2 push): two writers at once got PermissionError 'Access is denied' from
    # os.replace while the other one was renaming onto the same file. Faked here on any system.
    path = tmp_path / "doc.json"
    write_private(path, "old\n")
    monkeypatch.setattr(privatefile, "_WINDOWS", True)
    real, calls = os.replace, []

    def busy_twice(src, dst):
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError(13, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(privatefile.os, "replace", busy_twice)
    write_private(path, "new\n")
    assert path.read_text(encoding="utf-8") == "new\n"
    assert len(calls) == 3
    assert [p.name for p in tmp_path.iterdir()] == ["doc.json"]


def test_windows_gives_up_on_a_rename_that_stays_denied(tmp_path, monkeypatch):
    path = tmp_path / "doc.json"
    write_private(path, "old\n")
    monkeypatch.setattr(privatefile, "_WINDOWS", True)
    monkeypatch.setattr(privatefile, "_REPLACE_WAIT_S", 0.05)

    def denied(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(privatefile.os, "replace", denied)
    with pytest.raises(PermissionError):
        write_private(path, "new\n")
    assert path.read_text(encoding="utf-8") == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["doc.json"]


def test_the_fixed_temp_file_of_older_versions_is_cleared(tmp_path):
    (tmp_path / "doc.json.tmp").write_text("half a file from a crash")
    write_private(tmp_path / "doc.json", "{}\n")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["doc.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_a_link_left_by_migrate_stays_a_link(tmp_path):
    real = tmp_path / "new" / "doc.json"
    real.parent.mkdir()
    real.write_text("old\n")
    link = tmp_path / "doc.json"
    link.symlink_to(real)
    write_private(link, "new\n")
    assert link.is_symlink() and real.read_text(encoding="utf-8") == "new\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
@pytest.mark.sqlite
def test_new_folders_are_owner_only_and_old_loose_files_are_tightened(tmp_path, monkeypatch):
    # Audit S12: folders came out 0775 (umask), and a log or data file an older version left
    # 0644 stayed 0644, because O_CREAT's mode only applies to a new file.
    from trioditis import app as app_module
    from trioditis_metrics.db import MetricsDB
    old_umask = os.umask(0o022)
    try:
        log = tmp_path / "logs" / "deep" / "decisions.jsonl"
        app_module._append_private(log, "{}", 10_000)
        assert stat.S_IMODE((tmp_path / "logs").stat().st_mode) == 0o700
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700

        loose = tmp_path / "shared" / "shadow.jsonl"
        loose.parent.mkdir(mode=0o755)
        loose.write_text('{"ts": "old line"}\n')
        loose.chmod(0o644)
        app_module._append_private(loose, "{}", 10_000)
        assert stat.S_IMODE(loose.stat().st_mode) == 0o600
        assert stat.S_IMODE(loose.parent.stat().st_mode) == 0o755  # a folder you made keeps its mode

        doc = tmp_path / "home" / "hardware.json"
        write_private(doc, "{}")
        assert stat.S_IMODE(doc.parent.stat().st_mode) == 0o700

        db_path = tmp_path / "data" / "metrics.db"
        seen = []
        real_connect = __import__("sqlite3").connect

        def spy(path, *a, **k):  # the mode at the moment SQLite opens the file
            seen.append(stat.S_IMODE(os.stat(path).st_mode))
            return real_connect(path, *a, **k)

        monkeypatch.setattr("trioditis_metrics.db.sqlite3.connect", spy)
        MetricsDB(db_path)._conn.close()
        assert seen == [0o600]
        assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
    finally:
        os.umask(old_umask)


@pytest.mark.skipif(sys.platform == "win32", reason="no folder locks on Windows")
def test_two_processes_rotating_one_log_keep_the_backup(tmp_path, monkeypatch):
    """Both see a full log; the other one rotates it between this one's look and its rename."""
    log = tmp_path / "decisions.jsonl"
    log.write_text("old\n" * 100)
    real, turns = privatefile._replace, []
    real_stat = type(log).stat

    def stat_then_other(self, **kw):
        got = real_stat(self, **kw)
        if self == log and not turns:
            turns.append(1)
            real(log, tmp_path / "decisions.jsonl.1")
            log.write_text("from the other\n")
        return got

    monkeypatch.setattr(type(log), "stat", stat_then_other)
    privatefile.append_private(log, "mine\n", max_bytes=100)
    monkeypatch.undo()
    assert (tmp_path / "decisions.jsonl.1").read_text() == "old\n" * 100
    assert log.read_text() == "from the other\nmine\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["decisions.jsonl", "decisions.jsonl.1"]


@pytest.mark.skipif(sys.platform == "win32", reason="no folder locks on Windows")
def test_a_line_is_written_without_waiting_while_another_process_rotates(tmp_path):
    import fcntl
    log = tmp_path / "decisions.jsonl"
    log.write_text("old\n" * 100)
    fd = os.open(tmp_path, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        privatefile.append_private(log, "mine\n", max_bytes=100)
        assert log.read_text() == "old\n" * 100 + "mine\n"
    finally:
        os.close(fd)
    privatefile.append_private(log, "next\n", max_bytes=100)  # its turn now
    assert log.read_text() == "next\n"
    assert (tmp_path / "decisions.jsonl.1").read_text() == "old\n" * 100 + "mine\n"


@pytest.mark.skipif(sys.platform == "win32", reason="no folder locks on Windows")
def test_a_folder_that_cannot_be_locked_still_rotates(tmp_path, monkeypatch):
    import fcntl

    def no_locks(*a):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    log = tmp_path / "decisions.jsonl"
    log.write_text("old\n" * 100)
    privatefile.append_private(log, "mine\n", max_bytes=100)
    assert log.read_text() == "mine\n" and (tmp_path / "decisions.jsonl.1").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_a_loose_metrics_db_gets_an_owner_only_write_ahead_log(tmp_path):
    # SQLite gives the log the mode metrics.db has when it is opened, and the newest calls are in the log.
    import sqlite3

    from trioditis_metrics.db import MetricsDB
    db_path = tmp_path / "metrics.db"
    with sqlite3.connect(db_path) as old:
        old.execute("CREATE TABLE other (a)")
    old.close()
    db_path.chmod(0o644)
    db = MetricsDB(db_path)
    db.record({"route": "plain", "model": "m", "status": 200})
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
    db.close()
    assert modes == {"metrics.db": 0o600, "metrics.db-wal": 0o600, "metrics.db-shm": 0o600}


@pytest.mark.skipif(os.name != "posix", reason="POSIX file locks")
def test_opening_metrics_db_twice_in_one_process_keeps_the_locks(tmp_path):
    # Closing any handle on the file drops the process's locks on it. Another program that then came and went took
    # the write-ahead log with it, and the router kept writing to a file that was no longer there.
    import subprocess

    from trioditis_metrics.db import MetricsDB
    db_path = tmp_path / "metrics.db"
    router = MetricsDB(db_path)
    router.record({"route": "plain", "model": "m", "status": 200})
    MetricsDB(db_path).close()
    count = [sys.executable, "-c", "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
             "print(c.execute('SELECT COUNT(*) FROM calls').fetchone()[0]); c.close()", str(db_path)]
    assert subprocess.run(count, capture_output=True, text=True).stdout.strip() == "1"
    router.record({"route": "plain", "model": "m", "status": 200})
    seen = subprocess.run(count, capture_output=True, text=True)
    router.close()
    assert seen.stdout.strip() == "2", seen.stderr[-200:]


@pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0, reason="root writes everywhere")
def test_a_metrics_db_made_read_only_stays_so_and_is_named(tmp_path):
    from trioditis_metrics.db import MetricsDB
    db_path = tmp_path / "metrics.db"
    MetricsDB(db_path).close()
    db_path.chmod(0o444)
    with pytest.raises(PermissionError) as err:
        MetricsDB(db_path)
    assert err.value.filename == str(db_path)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o444


@pytest.mark.skipif(os.name != "posix", reason="links need extra rights on Windows")
def test_a_link_whose_metrics_db_was_deleted_makes_a_new_one_there(tmp_path):
    from trioditis_metrics.db import MetricsDB
    (tmp_path / "new").mkdir()
    link = tmp_path / "metrics.db"
    link.symlink_to(tmp_path / "new" / "metrics.db")
    MetricsDB(link).close()
    assert link.is_symlink() and stat.S_IMODE((tmp_path / "new" / "metrics.db").stat().st_mode) == 0o600


def test_a_folder_named_metrics_db_is_named_and_keeps_its_mode(tmp_path):
    # Docker makes a folder where a bind mount names a file that isn't there.
    from trioditis_metrics.db import MetricsDB
    db_path = tmp_path / "metrics.db"
    db_path.mkdir()
    mode = stat.S_IMODE(db_path.stat().st_mode)
    with pytest.raises(IsADirectoryError) as err:
        MetricsDB(db_path)
    assert err.value.filename == str(db_path)
    assert stat.S_IMODE(db_path.stat().st_mode) == mode
