# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Shared test setup: the suite never touches the network, the developer's own .env or their data folder,
and leaves nothing in the temp folder."""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import time
from pathlib import Path

_PREFIX = "trioditis-tests-"


def _run_folder() -> str:
    """One folder for every temp folder the run makes (pytest's tmp_path too), removed at exit.

    Tests call tempfile.mkdtemp() freely and many never clean up: each run left about 250 folders and 51 MB, and on a
    computer whose /tmp is a RAM disk they filled it. TMPDIR, TEMP and TMP carry the folder to programs a test starts.
    A folder a killed run left goes when a later run starts a day on (a run may still be using a newer one)."""
    for old in Path(tempfile.gettempdir()).glob(_PREFIX + "*"):
        try:
            if time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    run = tempfile.mkdtemp(prefix=_PREFIX)
    atexit.register(shutil.rmtree, run, True)
    tempfile.tempdir = run
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = run
    return run


RUN_FOLDER = _run_folder()

# Before anything imports trioditis: its default files (metrics database, prices, budget) are
# resolved at import time, and a test that forgets to pass its own would write to the developer's.
os.environ["TRIODITIS_HOME"] = tempfile.mkdtemp(prefix="trioditis-test-home-")

import httpx  # noqa: E402
import pytest  # noqa: E402


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no network in tests", request=request)


@pytest.fixture(autouse=True)
def _no_real_probe(monkeypatch):
    """A local-server probe that no test mocked behaves as "server not answering", with no socket opened.
    Tests that need an answering server replace the same function with an httpx.MockTransport."""
    monkeypatch.setattr("trioditis.localcheck._client",
                        lambda **kw: httpx.Client(**{**kw, "transport": httpx.MockTransport(_refused)}))


@pytest.fixture(autouse=True)
def _no_real_env_file(monkeypatch, tmp_path):
    """The CLI loads .env from the working directory into os.environ, where it would stay for the
    rest of the run (a developer's router key then turns later requests into 401s). Point it at a
    file that does not exist; a test of the .env loader sets TRIODITIS_ENV_FILE itself. A router key
    already in the developer's shell (set for their own router) is left out the same way; a test that
    needs a key sets TRIODITIS_API_KEY itself."""
    monkeypatch.setenv("TRIODITIS_ENV_FILE", str(tmp_path / "no-such.env"))
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _tests_call_from_this_computer(monkeypatch):
    """Starlette's TestClient calls from the made-up address "testclient". Without a router key Trioditis answers
    only this computer, so tests call from 127.0.0.1, as a local tool does; a test of a remote caller passes client=."""
    from starlette.testclient import TestClient

    init = TestClient.__init__

    def from_loopback(self, *args, client=("127.0.0.1", 50000), **kwargs):
        init(self, *args, client=client, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", from_loopback)


@pytest.fixture(autouse=True)
def _close_metrics_dbs(monkeypatch):
    """Every MetricsDB a test opens is closed when the test ends. Each holds three files (the database, its -wal
    and its -shm), an app keeps its own alive, and few tests close theirs: a run ended with 1,355 files open,
    above the 1,024 a terminal usually allows (tests/test_open_files.py). One a module- or session-scoped
    fixture opened is left alone: it was built before this fixture started counting."""
    from trioditis_metrics.db import MetricsDB

    init = MetricsDB.__init__
    opened = []

    def counted(self, *args, **kwargs):
        init(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(MetricsDB, "__init__", counted)
    yield
    for db in opened:
        db.close()
