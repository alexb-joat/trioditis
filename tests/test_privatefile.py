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
