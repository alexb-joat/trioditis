# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis migrate`: Trioditis's files leave the old shared folder for ~/.trioditis, a link stays at
each old path, Lunete's files stay put, nothing is merged, and an interrupted move finishes."""
from __future__ import annotations

import argparse
import contextlib
import errno
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from trioditis import migrate
from trioditis.privatefile import write_private
from trioditis_metrics import home
from trioditis_metrics.db import MetricsDB

LINUX_PROC = Path("/proc/self/fdinfo").is_dir()
# Nothing moves on Windows yet (links there need extra rights): test_windows_keeps_the_old_folder covers it.
MOVES = pytest.mark.skipif(sys.platform == "win32", reason="nothing moves on Windows yet")


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """The layout on a machine that ran Hlidskjalv: ~/.lunete is the real folder, ~/.hlidskjalv links to it,
    and Trioditis's files sit there next to Lunete's."""
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(migrate, "WRITER_WAIT_S", 0)
    shared = tmp_path / ".lunete"
    shared.mkdir()
    (tmp_path / ".hlidskjalv").symlink_to(shared)
    db = MetricsDB(shared / "metrics.db")
    db.record({"route": "plain", "model": "m", "status": 200})
    db.close()
    with sqlite3.connect(shared / "metrics.db") as old:  # as older versions left it: no write-ahead log
        old.execute("PRAGMA journal_mode=DELETE")
    (shared / "budget.json").write_text('{"daily_usd": 2}')
    (shared / "prices.json").write_text("{}")
    (shared / "prices.json.bak-2026-10-30").write_text("{}")
    (shared / "plan-salt").write_text("salt")
    (shared / "trials" / "2026-11-09").mkdir(parents=True)
    (shared / "trials" / "2026-11-09" / "run.jsonl").write_text("{}\n")
    (shared / "settings.json").write_text("{}")      # Lunete's
    (shared / "alerts.jsonl").write_text("")         # Lunete's
    return tmp_path


def _run(dry_run=False) -> int:
    return migrate.run(argparse.Namespace(dry_run=dry_run))


def _snapshot(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (p.is_symlink(), p.read_bytes() if p.is_file() else None)
            for p in sorted(folder.rglob("*"))}


@MOVES
def test_dry_run_lists_the_move_and_writes_nothing(machine, capsys):
    before = _snapshot(machine)
    assert _run(dry_run=True) == 0
    out = capsys.readouterr().out
    assert f"from {machine / '.lunete'} to {machine / '.trioditis'}" in out
    assert "metrics.db, budget.json, prices.json, plan-salt, trials, prices.json.bak-2026-10-30" in out
    assert "nothing written (dry run)" in out
    assert _snapshot(machine) == before


@MOVES
def test_move_leaves_links_and_lunete_files(machine, capsys):
    shared, new = machine / ".lunete", machine / ".trioditis"
    inode = (shared / "metrics.db").stat().st_ino
    assert _run() == 0
    for n in ("metrics.db", "budget.json", "prices.json", "prices.json.bak-2026-10-30", "plan-salt", "trials"):
        assert (new / n).exists() and not (new / n).is_symlink(), n
        assert (shared / n).is_symlink() and (shared / n).resolve() == new / n, n
    assert (new / "metrics.db").stat().st_ino == inode  # the same file, not a copy
    assert (new / "budget.json").read_text() == '{"daily_usd": 2}'
    assert (new / "trials" / "2026-11-09" / "run.jsonl").exists()
    for n in ("settings.json", "alerts.jsonl"):
        assert (shared / n).is_file() and not (shared / n).is_symlink() and not (new / n).exists()
    assert home.data_home() == new
    # Readers that still use the old paths see the same data.
    ro = sqlite3.connect(f"file:{machine / '.hlidskjalv' / 'metrics.db'}?mode=ro", uri=True)
    assert ro.execute("SELECT count(*) FROM calls").fetchone()[0] == 1
    ro.close()
    out = capsys.readouterr().out
    assert "edit budget.json and prices.json in" in out
    log = (new / "migrate.log").read_text().splitlines()
    assert len(log) == 6 and all("the old path is now a link" in ln for ln in log)
    assert not list(machine.glob(".*migrating*"))


@MOVES
def test_running_again_does_nothing(machine, capsys):
    assert _run() == 0
    after = _snapshot(machine)
    capsys.readouterr()
    assert _run() == 0
    assert "nothing to move: no Trioditis files left" in capsys.readouterr().out
    assert _snapshot(machine) == after


@MOVES
def test_both_folders_with_different_files_merge_nothing(machine, capsys):
    """One file already in the new folder (copied there by hand, from a backup) stops the move. Trioditis
    must then keep the old folder, where metrics.db and everything else still are, not start a second
    metrics.db and plan-salt in the nearly empty new one; and the advice must clear the clash, not grow it."""
    new = machine / ".trioditis"
    new.mkdir()
    (new / "budget.json").write_text('{"daily_usd": 9}')
    before = _snapshot(machine)
    assert _run() == 1
    out = capsys.readouterr().out
    assert "budget.json" in out and "nothing is merged" in out
    assert f"keeps using {machine / '.lunete'}" in out and "ln -sf" not in out
    assert _snapshot(machine) == before
    assert home.data_home() == machine / ".hlidskjalv"  # the folder that holds metrics.db
    assert migrate.check_lines() and "nothing is merged" in migrate.check_lines()[0]
    (new / "budget.json").unlink()  # what the message says to do
    assert _run() == 0
    assert (machine / ".lunete" / "metrics.db").resolve() == new / "metrics.db"
    assert home.data_home() == new


@MOVES
def test_a_clash_after_the_move_keeps_the_new_folder(machine):
    """Once everything else has moved, a file saved over its old link doesn't send Trioditis back."""
    assert _run() == 0
    shared = machine / ".lunete"
    (shared / "budget.json").unlink()
    (shared / "budget.json").write_text('{"daily_usd": 5}')
    assert home.data_home() == machine / ".trioditis"


@MOVES
def test_an_old_file_saved_over_its_link_is_reported(machine, capsys):
    assert _run() == 0
    shared = machine / ".lunete"
    (shared / "budget.json").unlink()
    (shared / "budget.json").write_text('{"daily_usd": 5}')  # what an editor's atomic save leaves
    lines = migrate.check_lines()
    assert len(lines) == 1 and "budget.json" in lines[0] and "nothing is merged" in lines[0]


def _older_version_writes(path: Path, text: str) -> None:
    """How 0.9.0 and earlier save hardware.json and accounts.json: a temporary file, then a rename over the
    old path, which turns a link back into a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


@MOVES
def test_files_an_older_version_rewrote_are_linked_again_keeping_the_newer_copy(machine, capsys):
    shared, new = machine / ".lunete", machine / ".trioditis"
    (shared / "hardware.json").write_text('{"gpu": "first"}')
    (shared / "accounts.json").write_text('{"providers": {}}')
    assert _run() == 0
    (new / "accounts.json").write_text('{"providers": {"newer": 1}}')
    os.utime(new / "accounts.json", (1, 1))  # older than what 0.9.0 is about to write
    _older_version_writes(shared / "hardware.json", '{"gpu": "from 0.9.0"}')
    _older_version_writes(shared / "accounts.json", '{"providers": {"from 0.9.0": 1}}')
    os.utime(shared / "hardware.json", (1, 1))  # older than the new folder's copy
    capsys.readouterr()
    lines = migrate.check_lines()
    assert len(lines) == 1 and "nothing is merged" not in lines[0] and "older Trioditis" in lines[0]
    assert _run() == 0
    out = capsys.readouterr().out
    assert "editor" not in out and "older Trioditis" in out
    for n in ("hardware.json", "accounts.json"):
        assert (shared / n).is_symlink() and (shared / n).resolve() == new / n
    assert (new / "hardware.json").read_text() == '{"gpu": "first"}'          # the newer copy stays
    assert (new / "accounts.json").read_text() == '{"providers": {"from 0.9.0": 1}}'


@MOVES
def test_a_hand_edited_file_cut_by_an_older_version_names_it_and_a_relative_link(machine, capsys):
    shared, new = machine / ".lunete", machine / ".trioditis"
    assert _run() == 0
    _older_version_writes(shared / "budget.json", '{"daily_usd": 5}')
    capsys.readouterr()
    assert _run() == 1
    out = capsys.readouterr().out
    assert "older Trioditis" in out and "ln -sf ../.trioditis/budget.json " in out
    assert home.data_home() == new


@MOVES
def test_an_interrupted_move_finishes(machine):
    """Killed after the new folder appeared but before the old paths became links: same files in both."""
    shared, new = machine / ".lunete", machine / ".trioditis"
    new.mkdir()
    for n in ("metrics.db", "budget.json"):
        os.link(shared / n, new / n)
    p = migrate.plan()
    assert p.finish == ["metrics.db", "budget.json"] and not p.clash
    assert _run() == 0
    for n in ("metrics.db", "budget.json", "plan-salt", "trials"):
        assert (shared / n).is_symlink() and (shared / n).resolve() == new / n


@MOVES
def test_an_interrupted_move_across_disks_finishes(machine):
    """Across disks the new folder holds copies, not links: killed before the old paths became links,
    and while the old trials/ was half removed. Equal copies finish; nothing is reported as a clash."""
    import shutil
    shared, new = machine / ".lunete", machine / ".trioditis"
    new.mkdir()
    for n in ("metrics.db", "budget.json", "prices.json", "prices.json.bak-2026-10-30", "plan-salt"):
        shutil.copy2(shared / n, new / n)
    shutil.copytree(shared / "trials", new / "trials")
    (new / "trials" / "2026-11-10").mkdir()          # the part of the old folder already removed
    (new / "trials" / "2026-11-10" / "run.jsonl").write_text("{}\n")
    p = migrate.plan()
    assert not p.clash and not p.move
    assert set(p.finish) == {"metrics.db", "budget.json", "prices.json", "prices.json.bak-2026-10-30",
                             "plan-salt", "trials"}
    assert _run() == 0
    for n in p.finish:
        assert (shared / n).is_symlink() and (shared / n).resolve() == new / n, n
    assert (new / "trials" / "2026-11-10" / "run.jsonl").is_file()
    assert (new / "trials" / "2026-11-09" / "run.jsonl").is_file()


@MOVES
def test_a_copy_that_differs_is_still_a_clash(machine):
    import shutil
    shared, new = machine / ".lunete", machine / ".trioditis"
    shutil.copytree(shared / "trials", new / "trials")
    (new / "trials" / "2026-11-09" / "run.jsonl").write_text("changed\n")
    (new / "plan-salt").write_text("other salt")
    assert sorted(migrate.plan().clash) == ["plan-salt", "trials"]


@MOVES
def test_a_folder_copied_across_disks_never_sits_half_copied(machine, monkeypatch):
    import shutil
    real_rename, real_copytree = os.rename, shutil.copytree

    def rename(a, b, *args, **kw):
        if Path(a).name == "trials":
            raise OSError(18, "Invalid cross-device link")
        return real_rename(a, b, *args, **kw)

    def copytree(a, b, *args, **kw):
        assert Path(b).name != "trials", "copied straight under the real name"
        return real_copytree(a, b, *args, **kw)

    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(shutil, "copytree", copytree)
    assert _run() == 0
    new = machine / ".trioditis"
    assert (new / "trials" / "2026-11-09" / "run.jsonl").is_file() and not (new / ".trials.migrating").exists()
    assert (machine / ".lunete" / "trials").is_symlink()


@MOVES
def test_a_move_that_stops_partway_says_how_to_finish(machine, monkeypatch, capsys):
    def no_links(*a, **k):
        raise PermissionError(13, "Permission denied", str(machine / ".lunete"))

    monkeypatch.setattr(os, "symlink", no_links)
    assert _run() == 1
    err = capsys.readouterr().err
    assert "the move stopped partway" in err and "Permission denied" in err and "run `trioditis migrate` again" in err
    monkeypatch.undo()
    monkeypatch.setattr(Path, "home", lambda: machine)
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    assert _run() == 0  # the second run finishes it
    assert (machine / ".lunete" / "metrics.db").resolve() == machine / ".trioditis" / "metrics.db"


NON_ROOT = pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0,
                              reason="needs POSIX permissions and a non-root user")


@MOVES
@NON_ROOT
def test_an_old_folder_it_cant_write_keeps_it_in_use_and_the_retry_finishes(machine, capsys):
    """The move stops when the old folder is read-only. Trioditis must then use the folder the warning
    names (the old one), and once the folder is writable again `trioditis migrate` must finish, even if
    a restarted service rewrote a file there in between."""
    shared, new = machine / ".lunete", machine / ".trioditis"
    (shared / "hardware.json").write_text('{"gpu": "old"}')
    shared.chmod(0o555)
    try:
        assert _run() == 1
        assert "the move stopped partway" in capsys.readouterr().err
        assert home.owned_names(new) == []  # no half-filled new folder left behind
        assert home.data_home() == machine / ".hlidskjalv"
        migrate.at_start()  # what the next `serve` does
        assert f"Trioditis keeps using {shared}" in capsys.readouterr().err
        assert home.data_home() == machine / ".hlidskjalv"
    finally:
        shared.chmod(0o755)
    tmp = shared / "hardware.json.tmp"  # a restarted serve rewrites it by replacing the file
    tmp.write_text('{"gpu": "new"}')
    os.replace(tmp, shared / "hardware.json")
    assert _run() == 0
    assert (shared / "hardware.json").resolve() == new / "hardware.json"
    assert (new / "hardware.json").read_text() == '{"gpu": "new"}'


@MOVES
@NON_ROOT
def test_the_dry_run_says_when_the_old_folder_cant_be_written(machine, capsys):
    shared = machine / ".lunete"
    shared.chmod(0o555)
    try:
        assert _run(dry_run=True) == 1
    finally:
        shared.chmod(0o755)
    out = capsys.readouterr().out
    assert f"{shared} is not writable" in out and "the move would stop" in out
    assert "nothing written (dry run)" in out
    assert not (machine / ".trioditis").exists()


@MOVES
def test_a_stale_staging_folder_is_cleared(machine):
    stage = machine / "..trioditis.migrating"
    stage.mkdir()
    (stage / "metrics.db").write_text("half a copy")
    assert _run() == 0
    assert not stage.exists()
    assert sqlite3.connect(machine / ".trioditis" / "metrics.db").execute("SELECT count(*) FROM calls").fetchone()[0] == 1


@MOVES
def test_a_new_folder_on_another_file_system_gets_the_files(machine, monkeypatch):
    """TRIODITIS_HOME as its own mount (a Docker volume): no link and no rename can cross into it."""
    shared, new = machine / ".lunete", machine / "mount" / "trioditis"
    new.mkdir(parents=True)
    monkeypatch.setenv("HLIDSKJALV_HOME", str(shared))
    monkeypatch.setenv("TRIODITIS_HOME", str(new))
    real_link, real_rename = os.link, os.rename

    def crosses(a, b) -> bool:
        return Path(b).resolve().is_relative_to(new) and not Path(a).resolve().is_relative_to(new)

    def link(a, b, *args, **kw):
        if crosses(a, b):
            raise OSError(18, "Invalid cross-device link")
        return real_link(a, b, *args, **kw)

    def rename(a, b, *args, **kw):
        if crosses(a, b):
            raise OSError(18, "Invalid cross-device link")
        return real_rename(a, b, *args, **kw)

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "rename", rename)
    assert _run() == 0
    for n in ("metrics.db", "budget.json", "plan-salt", "trials"):
        assert not (new / n).is_symlink() and (new / n).exists(), n
        assert (shared / n).is_symlink() and (shared / n).resolve() == new / n, n
    assert not list(new.glob(f"{migrate.STAGE_NAME}*"))
    assert (new / "budget.json").read_text() == '{"daily_usd": 2}'


@pytest.mark.parametrize("env, note", [
    ({"TRIODITIS_HOME": "chosen"}, "TRIODITIS_HOME is set"),
    ({"HLIDSKJALV_HOME": "chosen"}, "rename the variable to TRIODITIS_HOME"),
])
def test_one_variable_alone_moves_nothing(machine, monkeypatch, env, note):
    for k, v in env.items():
        monkeypatch.setenv(k, str(machine / v))
    p = migrate.plan()
    assert not p.work and note in p.note
    assert migrate.check_lines() == []


@MOVES
def test_both_variables_move_between_them(machine, monkeypatch):
    """The Docker image's case: the old variable names the old folder in the volume."""
    monkeypatch.setenv("HLIDSKJALV_HOME", str(machine / ".lunete"))
    monkeypatch.setenv("TRIODITIS_HOME", str(machine / "volume" / "trioditis"))
    assert _run() == 0
    assert (machine / ".lunete" / "metrics.db").resolve() == machine / "volume" / "trioditis" / "metrics.db"
    assert home.data_home() == machine / "volume" / "trioditis"


@MOVES
def test_a_failed_move_with_both_variables_keeps_the_old_folder(machine, monkeypatch, capsys):
    """The Docker image sets both variables: when the move is refused, the router must not start
    from the new, empty folder while the warning says it keeps using the old one."""
    old, new = machine / ".lunete", machine / "volume" / "trioditis"
    monkeypatch.setenv("HLIDSKJALV_HOME", str(old))
    monkeypatch.setenv("TRIODITIS_HOME", str(new))
    monkeypatch.setattr(migrate, "writers", lambda db: ["pid 1 (an older router)"])  # a writer refuses the move
    migrate.at_start()
    assert f"Trioditis keeps using {old}" in capsys.readouterr().err
    assert home.data_home() == old
    new.mkdir(parents=True)  # an empty new folder (a fresh volume mount) changes nothing
    assert home.data_home() == old


@MOVES
def test_calls_in_a_write_ahead_log_move_with_metrics_db(machine):
    """A newer router keeps metrics.db in WAL mode; calls a crashed one left in the log must
    arrive in the new folder, and the empty log a dashboard opens must not refuse the move."""
    shared = machine / ".lunete"
    db = MetricsDB(shared / "metrics.db")
    db.record({"route": "plain", "model": "m", "status": 200})
    assert db.journal == "wal" and (shared / "metrics.db-wal").stat().st_size > 0
    try:  # still open, like a router that died: the call sits in the log, not yet in metrics.db
        assert _run() == 0
    finally:
        db.close()
    with sqlite3.connect(machine / ".trioditis" / "metrics.db") as moved:
        assert moved.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2


@MOVES
@NON_ROOT
def test_a_write_ahead_log_in_a_read_only_folder_names_the_folder(machine, capsys):
    shared = machine / ".lunete"
    MetricsDB(shared / "metrics.db").close()  # WAL mode, as newer routers leave it
    shared.chmod(0o555)
    try:
        assert _run() == 1
    finally:
        shared.chmod(0o755)
    err = capsys.readouterr().err
    assert f"{shared} is not writable" in err and "another program" not in err
    assert home.owned_names(machine / ".trioditis") == []


def test_windows_with_both_variables_keeps_the_old_folder(machine, monkeypatch):
    monkeypatch.setattr(migrate, "_windows", lambda: True)
    monkeypatch.setenv("HLIDSKJALV_HOME", str(machine / ".lunete"))
    monkeypatch.setenv("TRIODITIS_HOME", str(machine / "volume" / "trioditis"))
    migrate.at_start()
    assert home.data_home() == machine / ".lunete"


def test_an_empty_new_folder_does_not_hide_the_old_files(machine):
    (machine / ".trioditis").mkdir()
    assert home.data_home() == machine / ".hlidskjalv"


@MOVES
def test_links_still_work_when_the_volume_is_seen_from_another_root(machine, monkeypatch):
    """The image's volume is /app/logs inside and ./logs on the host: absolute links would dangle there."""
    volume = machine / "app" / "logs"
    (volume / "hlidskjalv").mkdir(parents=True)
    for n in ("metrics.db", "budget.json", "trials"):
        os.rename(machine / ".lunete" / n, volume / "hlidskjalv" / n)
    monkeypatch.setenv("HLIDSKJALV_HOME", str(volume / "hlidskjalv"))
    monkeypatch.setenv("TRIODITIS_HOME", str(volume / "trioditis"))
    assert _run() == 0
    assert os.readlink(volume / "hlidskjalv" / "metrics.db") == os.path.join("..", "trioditis", "metrics.db")
    host = machine / "host-logs"
    os.rename(volume, host)  # the same folder under another path, as the host sees it
    db = sqlite3.connect(f"file:{host / 'hlidskjalv' / 'metrics.db'}?mode=ro", uri=True)
    assert db.execute("select count(*) from calls").fetchone() == (1,)
    db.close()
    assert (host / "hlidskjalv" / "budget.json").read_text() == '{"daily_usd": 2}'
    assert (host / "hlidskjalv" / "trials" / "2026-11-09" / "run.jsonl").is_file()


def test_windows_keeps_the_old_folder(machine, monkeypatch, capsys):
    monkeypatch.setattr(migrate, "_windows", lambda: True)
    before = _snapshot(machine)
    assert _run() == 0
    assert "on Windows the files stay in" in capsys.readouterr().out
    assert _snapshot(machine) == before
    assert home.data_home() == machine / ".hlidskjalv"


def test_a_folder_with_only_lunete_files_is_not_trioditis_home(monkeypatch, tmp_path):
    """A fresh Trioditis next to an existing Lunete starts its own folder, never writes into Lunete's."""
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".hlidskjalv").mkdir()
    (tmp_path / ".hlidskjalv" / "settings.json").write_text("{}")
    assert home.data_home() == tmp_path / ".trioditis"
    assert migrate.plan().note.startswith("nothing to move")


@pytest.mark.skipif(not LINUX_PROC, reason="the writer check reads /proc (Linux)")
def test_a_running_writer_stops_the_move(machine, capsys):
    db = machine / ".lunete" / "metrics.db"
    holder = subprocess.Popen([sys.executable, "-c",
                               "import os,sys,time; fd=os.open(sys.argv[1], os.O_RDWR); print('open', flush=True); "
                               "time.sleep(30)", str(db)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        before = _snapshot(machine)
        assert _run() == 1
        err = capsys.readouterr().err
        assert f"pid {holder.pid}" in err and "systemctl --user stop trioditis" in err
        assert _snapshot(machine) == before
    finally:
        holder.kill()
        holder.wait()


@pytest.mark.skipif(not LINUX_PROC, reason="the writer check reads /proc (Linux)")
def test_a_reader_does_not_stop_the_move(machine):
    db = machine / ".lunete" / "metrics.db"
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sqlite3,sys,time; c=sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True); "
                               "c.execute('SELECT count(*) FROM calls').fetchone(); print('open', flush=True); "
                               "time.sleep(30)", str(db)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        assert migrate.writers(db) == []
        assert _run() == 0
    finally:
        holder.kill()
        holder.wait()


@MOVES
def test_a_crashed_writers_journal_is_rolled_back_before_the_move(machine):
    db = machine / ".lunete" / "metrics.db"
    writer = subprocess.Popen([sys.executable, "-c",
                               "import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1], isolation_level=None); "
                               "c.execute('PRAGMA cache_size=1'); c.execute('BEGIN IMMEDIATE'); "
                               "c.executemany('INSERT INTO calls (ts, route, model, local, status) VALUES (0,?,?,0,200)', "
                               "[('x'*400, 'y'*400)]*3000); print('mid', flush=True); time.sleep(30)", str(db)],
                              stdout=subprocess.PIPE, text=True)
    assert writer.stdout.readline().strip() == "mid"
    writer.kill()
    writer.wait()
    assert Path(str(db) + "-journal").exists()  # a hot journal, and pages of the unfinished write in the file
    assert _run() == 0
    new = sqlite3.connect(machine / ".trioditis" / "metrics.db")
    assert new.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert new.execute("SELECT count(*) FROM calls").fetchone()[0] == 1  # the unfinished write is gone
    new.close()
    assert not Path(str(db) + "-journal").exists()


@MOVES
def test_writers_write_through_an_old_path_link(machine):
    """`prices import --prices ~/.hlidskjalv/prices.json` after the move updates the file, keeps the link."""
    from trioditis.pricefacts import write_prices
    assert _run() == 0
    old = machine / ".hlidskjalv" / "prices.json"
    write_prices(old, {"m": {"input": 1, "output": 2}})
    assert (machine / ".lunete" / "prices.json").is_symlink()
    assert '"input": 1' in (machine / ".trioditis" / "prices.json").read_text()


def test_serve_moves_the_folder_before_anything_opens_it(monkeypatch, tmp_path):
    """The modules that fix a default path at import time are not loaded before `serve` calls at_start."""
    code = ("import sys, trioditis.__main__, trioditis.config, trioditis.migrate; "
            "print([m for m in ('trioditis_metrics.db', 'trioditis_metrics.prices', 'trioditis_metrics.guard', "
            "'trioditis.app', 'trioditis.refit', 'trioditis.adopted', 'trioditis.plan', 'trioditis.hardware') "
            "if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parent.parent).stdout.strip()
    assert out == "[]"

    from trioditis import __main__ as cli
    calls = []
    monkeypatch.setattr(migrate, "at_start", lambda: calls.append("migrate"))
    monkeypatch.setattr("trioditis.app.create_app", lambda cfg, **kw: calls.append("app"))
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: calls.append("run"))
    monkeypatch.chdir(tmp_path)
    assert cli.init_folder(tmp_path) == 0
    import socket
    with socket.socket() as free:  # serve checks its port first; 8787 may be taken by a running router
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    cli.main(["--config", str(tmp_path / "config.yaml"), "serve", "--port", str(port)])
    assert calls == ["migrate", "app", "run"]


# ---------------------------------------------------------------- two moves at once

NAMES = ("metrics.db", "budget.json", "prices.json", "prices.json.bak-2026-10-30", "plan-salt", "trials")


def _all_there(machine) -> None:
    for folder in (machine / ".lunete", machine / ".trioditis"):
        for n in NAMES:
            assert (folder / n).exists(), folder / n  # follows the link: False for one that points to itself
        assert (folder / "budget.json").read_text() == '{"daily_usd": 2}'
    db = sqlite3.connect(machine / ".trioditis" / "metrics.db")
    assert db.execute("SELECT count(*) FROM calls").fetchone()[0] == 1
    db.close()
    assert not list(machine.rglob(".*migrating*"))


@MOVES
def test_a_plan_another_run_has_carried_out_is_refused_before_anything_changes(machine):
    """Two starts within 0.1 s after an upgrade: the second made its plan before the first moved the files.
    Python 3.11 to 3.13 hard-link the link itself, so it then replaced every real file with a link to itself."""
    stale = migrate.plan()
    assert _run() == 0
    with pytest.raises(migrate.Refused):
        migrate.apply(stale, lambda line: None)
    _all_there(machine)


@MOVES
@pytest.mark.parametrize("start", ["serve", "migrate"])
def test_a_run_that_finds_the_move_done_says_so_and_changes_nothing(machine, monkeypatch, capsys, start):
    real, calls = migrate.plan, []

    def plan():
        p = real()
        calls.append(p)
        if len(calls) == 1:  # the other run moves everything right after this one has looked
            migrate.apply(real(), lambda line: None)
        return p

    monkeypatch.setattr(migrate, "plan", plan)
    if start == "serve":
        migrate.at_start()
    else:
        assert _run() == 0
    said = "".join(capsys.readouterr())
    assert f"another Trioditis has just moved the data folder to {machine / '.trioditis'}" in said
    assert "keeps using" not in said and "Traceback" not in said
    _all_there(machine)


@MOVES
def test_a_move_waits_for_the_one_that_is_running(machine):
    """Without metrics.db in the old folder there is no database lock, so the folder itself is held."""
    pytest.importorskip("fcntl")
    (machine / ".lunete" / "metrics.db").unlink()
    code = ("import argparse, sys; from pathlib import Path; from trioditis import migrate; "
            "Path.home = classmethod(lambda cls: Path(sys.argv[1])); print('up', flush=True); "
            "sys.exit(migrate.run(argparse.Namespace(dry_run=False)))")
    env = {k: v for k, v in os.environ.items() if k not in ("TRIODITIS_HOME", "HLIDSKJALV_HOME")}
    with migrate._turn(machine / ".lunete"):
        other = subprocess.Popen([sys.executable, "-c", code, str(machine)], stdout=subprocess.PIPE, text=True, env=env,
                                 cwd=Path(__file__).parents[1])
        assert other.stdout.readline() == "up\n"
        with pytest.raises(subprocess.TimeoutExpired):
            other.wait(timeout=0.7)
        assert not (machine / ".trioditis").exists()
    assert "moved" in other.communicate(timeout=30)[0] and other.returncode == 0
    assert (machine / ".trioditis" / "plan-salt").read_text() == "salt"


@MOVES
def test_a_move_that_never_gets_its_turn_is_refused_in_one_line(machine, monkeypatch, capsys):
    pytest.importorskip("fcntl")
    monkeypatch.setattr(migrate, "TURN_WAIT_S", 0.1)
    before = _snapshot(machine)
    with migrate._turn(machine / ".lunete"):
        assert _run() == 1
    err = capsys.readouterr().err
    assert err.count("; waiting for it") == 1 and "has not finished after 0.1 s" in err
    assert _snapshot(machine) == before


@MOVES
def test_a_file_system_without_locks_still_moves(machine, monkeypatch):
    fcntl = pytest.importorskip("fcntl")

    def no_locks(*a):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    assert _run() == 0
    _all_there(machine)


@MOVES
def test_a_move_overtaken_while_it_links_the_files_is_refused(machine, monkeypatch):
    """Where the folder can't be locked and there is no metrics.db, another run can finish between this one's look at
    the old paths and its first hard link."""
    (machine / ".lunete" / "metrics.db").unlink()
    mine, other, real, calls = migrate.plan(), migrate.plan(), os.link, []

    def link(src, dst, **kw):
        calls.append(src)
        if len(calls) == 1:
            migrate.apply(other, lambda line: None, alone=False)
        real(src, dst, **kw)

    monkeypatch.setattr(migrate.os, "link", link)
    with pytest.raises(migrate.Refused):
        migrate.apply(mine, lambda line: None, alone=False)
    for folder in (machine / ".lunete", machine / ".trioditis"):
        assert (folder / "budget.json").read_text() == '{"daily_usd": 2}'
        assert (folder / "plan-salt").read_text() == "salt"
    assert not list(machine.rglob(".*migrating*"))


@MOVES
def test_a_failed_move_never_takes_back_a_file_another_run_has_linked(machine, monkeypatch):
    """This run fails while it turns old paths into links; meanwhile another run has turned them. The new folder then
    holds the only copy, so taking "this run's copy" back would delete the file."""
    (machine / ".lunete" / "metrics.db").unlink()
    mine, real = migrate.plan(), os.replace

    def replace(src, dst):
        monkeypatch.setattr(migrate.os, "replace", real)
        for n in ("budget.json", "prices.json", "plan-salt"):
            (machine / ".lunete" / n).unlink()
            (machine / ".lunete" / n).symlink_to(machine / ".trioditis" / n)
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(migrate.os, "replace", replace)
    with pytest.raises(OSError):
        migrate.apply(mine, lambda line: None)
    for n, text in (("budget.json", '{"daily_usd": 2}'), ("prices.json", "{}"), ("plan-salt", "salt")):
        assert (machine / ".lunete" / n).read_text() == text


def _no_links(*a, **k):
    raise OSError(18, "Invalid cross-device link")


@MOVES
def test_a_copy_to_another_disk_is_flushed_before_the_old_file_goes(machine, monkeypatch):
    # Without the flush, a power cut soon after the move could leave an empty new file and no old one.
    flushed, swapped = set(), []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        flushed.add(os.fstat(fd).st_ino)
        return real_fsync(fd)

    def replace(tmp, dst):
        new = machine / ".trioditis" / Path(dst).name
        swapped.append((Path(dst).name, new.stat().st_ino in flushed))
        return real_replace(tmp, dst)
    monkeypatch.setattr(os, "link", _no_links)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    assert _run() == 0
    assert ("metrics.db", True) in swapped
    assert all(ok for _, ok in swapped), swapped


@MOVES
def test_a_folder_copied_to_another_disk_is_flushed_before_the_old_one_goes(machine, monkeypatch):
    flushed, gone = set(), []
    real_fsync, real_rename, real_rmtree = os.fsync, os.rename, migrate.shutil.rmtree

    def fsync(fd):
        flushed.add(os.fstat(fd).st_ino)
        return real_fsync(fd)

    def rename(a, b):
        if Path(a) == machine / ".lunete" / "trials":
            _no_links()
        return real_rename(a, b)

    def rmtree(p, *a, **k):
        if Path(p) == machine / ".lunete" / "trials":
            copy = machine / ".trioditis" / "trials" / "2026-11-09"
            gone.append(copy.stat().st_ino in flushed and (copy / "run.jsonl").stat().st_ino in flushed)
        return real_rmtree(p, *a, **k)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(migrate.shutil, "rmtree", rmtree)
    assert _run() == 0
    assert gone == [True]


@MOVES
@pytest.mark.parametrize("two_disks", [False, True])
def test_a_file_saved_during_the_move_is_not_lost(machine, monkeypatch, capsys, two_disks):
    budget, real_symlink = machine / ".lunete" / "budget.json", os.symlink

    def symlink(target, link, **k):
        if ".budget.json." in str(link):
            other = budget.with_name("saved")
            other.write_text('{"daily_usd": 1}')
            os.rename(other, budget)
        return real_symlink(target, link, **k)
    if two_disks:
        monkeypatch.setattr(os, "link", _no_links)
    monkeypatch.setattr(os, "symlink", symlink)
    assert _run() == 1
    assert "budget.json changed" in capsys.readouterr().err
    assert budget.read_text() == '{"daily_usd": 1}'
    monkeypatch.setattr(os, "symlink", real_symlink)
    assert _run() == 0
    assert (machine / ".trioditis" / "budget.json").read_text() == '{"daily_usd": 1}'


@MOVES
def test_calls_recorded_after_a_move_cut_short_are_not_replaced_by_the_older_copy(machine, monkeypatch):
    shared, new = machine / ".lunete", machine / ".trioditis"
    new.mkdir()
    MetricsDB(shared / "metrics.db").close()  # as a router that keeps a write-ahead log leaves it
    (new / "metrics.db").write_bytes((shared / "metrics.db").read_bytes())  # copied, then the move was killed
    assert home.data_home() == machine / ".hlidskjalv"                      # so the router goes on in the old folder
    subprocess.run([sys.executable, "-c",
                    "import os, sys; from pathlib import Path; from trioditis_metrics.db import MetricsDB\n"
                    "db = MetricsDB(Path(sys.argv[1]))\n"
                    "db.record({'route': 'plain', 'model': 'm', 'status': 200})\n"
                    "os._exit(1)", str(shared / "metrics.db")], cwd=Path(__file__).parent.parent)
    monkeypatch.setattr(os, "link", _no_links)
    _run()
    with sqlite3.connect(home.data_home() / "metrics.db") as db:
        assert db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2


@MOVES
def test_the_printed_link_command_works_in_a_folder_with_a_space(machine, monkeypatch, capsys):
    home_dir = machine / "Ana Maria"
    home_dir.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home_dir)
    old, new = home_dir / ".hlidskjalv", home_dir / ".trioditis"
    old.mkdir()
    (old / "budget.json").write_text("{}")
    (old / "trials").mkdir()
    (old / "trials" / "a").write_text("a")
    assert _run() == 0
    for name in ("budget.json", "trials"):
        (old / name).unlink()
        if name == "trials":
            (old / name).mkdir()
            (old / name / "b").write_text("mine")
        else:
            (old / name).write_text("mine")
        capsys.readouterr()
        assert _run() == 1
        command = capsys.readouterr().out.split("link the old path again: ")[1].strip()
        subprocess.run(["sh", "-c", command], check=True)
        assert (old / name).is_symlink() and (old / name).samefile(new / name)
    assert (old / "trials.old" / "b").read_text() == "mine"


@MOVES
@pytest.mark.parametrize("folder, encoding", [("Дом", "ascii"), (b"Jos\xe9".decode("utf-8", "surrogateescape"), "utf-8")])
def test_a_home_folder_the_terminal_or_log_cant_write_still_moves(tmp_path, folder, encoding):
    home_dir = tmp_path / folder
    try:
        (home_dir / ".hlidskjalv").mkdir(parents=True)
    except (OSError, UnicodeError):
        pytest.skip("this file system can't hold the name")
    for name in ("budget.json", "prices.json"):
        (home_dir / ".hlidskjalv" / name).write_text("{}")
    env = {k: v for k, v in os.environ.items() if k not in ("TRIODITIS_HOME", "HLIDSKJALV_HOME")}
    r = subprocess.run([sys.executable, "-c", "import argparse, sys; from trioditis import migrate\n"
                        "sys.exit(migrate.run(argparse.Namespace(dry_run=False)))"], capture_output=True,
                       env={**env, "HOME": str(home_dir), "PYTHONIOENCODING": f"{encoding}:strict"},
                       cwd=Path(__file__).parent.parent)
    assert r.returncode == 0, r.stderr.decode("ascii", "replace")[-300:]
    assert (home_dir / ".hlidskjalv" / "prices.json").is_symlink()
    assert "prices.json" in (home_dir / ".trioditis" / "migrate.log").read_text(encoding="utf-8")


def _at_link(monkeypatch, name, do):
    """Run `do` once, as another program would, just before the old path of `name` is swapped for its link."""
    real, done = os.symlink, []

    def symlink(target, link, **k):
        if f".{name}." in str(link) and not done:
            done.append(1)
            do()
        return real(target, link, **k)
    monkeypatch.setattr(os, "symlink", symlink)


@MOVES
@pytest.mark.parametrize("two_disks", [False, True])
def test_a_file_saved_in_the_new_folder_during_the_move_is_kept(machine, monkeypatch, two_disks):
    # The new folder is in use from the moment the files are in it: a cap lowered there must stay lowered.
    new = machine / ".trioditis" / "budget.json"
    if two_disks:
        monkeypatch.setattr(os, "link", _no_links)
    _at_link(monkeypatch, "budget.json", lambda: write_private(new, '{"daily_usd": 1}'))
    assert _run() == 0
    assert new.read_text() == '{"daily_usd": 1}'
    assert (machine / ".lunete" / "budget.json").samefile(new)


@MOVES
@pytest.mark.parametrize("still_open", [False, True])
def test_a_call_recorded_in_the_new_folder_during_the_move_is_kept(machine, monkeypatch, still_open):
    monkeypatch.setattr(os, "link", _no_links)
    _at_link(monkeypatch, "metrics.db", lambda: subprocess.run(
        [sys.executable, "-c", "import os, sys; from pathlib import Path; from trioditis_metrics.db import MetricsDB\n"
         "db = MetricsDB(Path(sys.argv[1])); db.record({'route': 'plain', 'model': 'm', 'status': 200})\n"
         + ("os._exit(0)" if still_open else "db.close()"), str(machine / ".trioditis" / "metrics.db")],
        cwd=Path(__file__).parent.parent, check=True))
    assert _run() == 0
    with sqlite3.connect(home.data_home() / "metrics.db") as db:
        assert db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2


@MOVES
@pytest.mark.parametrize("two_disks", [False, True])
def test_a_file_saved_in_both_folders_during_the_move_keeps_both(machine, monkeypatch, capsys, two_disks):
    old, new = machine / ".lunete" / "budget.json", machine / ".trioditis" / "budget.json"

    def both():
        write_private(old, '{"daily_usd": 3}')
        write_private(new, '{"daily_usd": 1}')
    if two_disks:
        monkeypatch.setattr(os, "link", _no_links)
    _at_link(monkeypatch, "budget.json", both)
    assert _run() == 1
    assert (old.read_text(), new.read_text()) == ('{"daily_usd": 3}', '{"daily_usd": 1}')
    capsys.readouterr()
    assert _run() == 1
    assert "nothing is merged" in capsys.readouterr().out


@MOVES
@pytest.mark.parametrize("code, moved", [("EINVAL", True), ("ENOTSUP", True), ("ENOSYS", True),
                                         ("EIO", False), ("ENOSPC", False)])
def test_a_disk_without_flushing_still_gets_the_files_but_a_failing_one_stops_the_move(machine, monkeypatch, code, moved):
    def fsync(fd):
        raise OSError(getattr(errno, code), code)
    monkeypatch.setattr(os, "link", _no_links)
    monkeypatch.setattr(os, "fsync", fsync)
    assert _run() == (0 if moved else 1)
    assert (machine / ".lunete" / "budget.json").is_symlink() == moved
    assert (home.data_home() / "budget.json").read_text() == '{"daily_usd": 2}'


@MOVES
@pytest.mark.parametrize("cut_short_before", [False, True])
def test_a_file_saved_into_a_folder_while_it_is_copied_is_kept(machine, monkeypatch, capsys, cut_short_before):
    old, new = machine / ".lunete" / "trials", machine / ".trioditis" / "trials"
    real_rename, real_same = os.rename, migrate._same
    if cut_short_before:  # the copy was finished, the old folder not yet removed; the save comes after the plan
        new.parent.mkdir()
        migrate.shutil.copytree(old, new)
        monkeypatch.setattr(migrate, "_turn", lambda folder: contextlib.nullcontext(True))
        real_plan, plans = migrate.plan, []

        def plan():
            plans.append(real_plan())
            if len(plans) == 2:
                (old / "late.json").write_text("late")
            return plans[-1]
        monkeypatch.setattr(migrate, "plan", plan)
    else:
        def rename(a, b):
            if Path(a) == old:
                _no_links()
            real_rename(a, b)
            if Path(b) == new:
                (old / "late.json").write_text("late")
        monkeypatch.setattr(os, "rename", rename)
    assert _run() == 1
    said = capsys.readouterr().err
    assert "trials changed while it was being copied" in said and f"keeps using {home.data_home()}" in said
    assert (old / "late.json").read_text() == "late"
    assert (new / "2026-11-09" / "run.jsonl").is_file() and real_same(old / "2026-11-09", new / "2026-11-09")
    if cut_short_before:
        monkeypatch.setattr(migrate, "plan", real_plan)
    assert _run() == 1
    assert "nothing is merged" in capsys.readouterr().out


@MOVES
@pytest.mark.parametrize("cut_short_before", [False, True])
def test_metrics_db_stays_locked_while_it_is_copied_to_another_disk(machine, monkeypatch, cut_short_before):
    # Closing a handle on metrics.db after the copy dropped the lock: a router could then record a call in the old
    # folder's write-ahead log, and it stayed behind there, or went with the log when the move closed the file.
    shared = machine / ".lunete"
    MetricsDB(shared / "metrics.db").close()  # keeps a write-ahead log from here on
    if cut_short_before:
        (machine / ".trioditis").mkdir()
        migrate.shutil.copy2(shared / "metrics.db", machine / ".trioditis" / "metrics.db")
    script = ("import sqlite3, sys\n"
              "c = sqlite3.connect(sys.argv[1], timeout=0.2)\n"
              "try:\n    c.execute('SELECT 1 FROM calls').fetchall()\n"
              "except sqlite3.OperationalError:\n    pass  # a copy keeps readers out too\n"
              "c.close()\n"
              "c = sqlite3.connect(sys.argv[1], timeout=0.2)\n"
              "try:\n    c.execute(\"INSERT INTO calls (ts, route, model, local) VALUES (1, 'r', 'm', 0)\"); c.commit()\n"
              "    print('written')\n"
              "except sqlite3.OperationalError as err:\n    print(err)")
    said = []
    monkeypatch.setattr(os, "link", _no_links)
    _at_link(monkeypatch, "metrics.db", lambda: said.append(subprocess.run(
        [sys.executable, "-c", script, str(shared / "metrics.db")], capture_output=True, text=True).stdout.strip()))
    assert _run() == 0
    assert said == ["database is locked"]
    assert (machine / ".trioditis" / "metrics.db").stat().st_mode & 0o777 == 0o600


@MOVES
def test_a_copy_to_another_disk_is_refused_while_an_unseen_server_has_metrics_db_open(machine, monkeypatch, capsys):
    """On macOS, or in another container, no list of processes shows it. It would go on writing to the old file, which
    is gone after a copy, and the move would report success."""
    old, call = machine / ".lunete" / "metrics.db", {"route": "plain", "model": "m", "status": 200}
    server = MetricsDB(old)
    monkeypatch.setattr(migrate, "writers", lambda db: [])
    monkeypatch.setattr(migrate, "LOCK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(os, "link", _no_links)
    assert _run() == 1
    said = capsys.readouterr()
    assert "another program has it open" in said.out + said.err and "Traceback" not in said.err
    assert not old.is_symlink() and not (machine / ".trioditis" / "metrics.db").exists()
    server.record(call)
    server.close()
    assert _run() == 0
    with sqlite3.connect(home.data_home() / "metrics.db") as db:
        assert db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2


@MOVES
def test_an_unseen_server_does_not_stop_a_move_on_the_same_disk(machine, monkeypatch):
    """There the old and the new path are one file, so its calls are kept."""
    server = MetricsDB(machine / ".lunete" / "metrics.db")
    monkeypatch.setattr(migrate, "writers", lambda db: [])
    assert _run() == 0
    server.record({"route": "plain", "model": "m", "status": 200})
    server.close()
    with sqlite3.connect(home.data_home() / "metrics.db") as db:
        assert db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2
