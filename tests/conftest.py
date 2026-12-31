# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Shared test setup: the suite never touches the network, the developer's own .env or their data folder,
and leaves nothing in the temp folder."""
from __future__ import annotations

import atexit
import os
import shutil
import socketserver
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
os.environ.pop("TRIODITIS_DATABASE_URL", None)  # nor to the developer's Postgres

# serve_forever() looks for shutdown() every 0.5 s, so each test server took up to that long to stop. Tests only:
# the product's own servers keep the standard library's default.
_serve_forever = socketserver.BaseServer.serve_forever
socketserver.BaseServer.serve_forever = lambda self, poll_interval=0.01: _serve_forever(self, poll_interval)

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
    # What a loaded .env set or held back is kept for the whole process.
    monkeypatch.setattr("trioditis.envvars._held", {})
    monkeypatch.setattr("trioditis.envvars._from_dotenv", set())


@pytest.fixture(autouse=True)
def _tests_call_from_this_computer(monkeypatch):
    """Starlette's TestClient calls from the made-up address "testclient". Without a router key Trioditis answers
    only this computer, so tests call from 127.0.0.1, as a local tool does; a test of a remote caller passes client=."""
    from starlette.testclient import TestClient

    init = TestClient.__init__

    def from_loopback(self, *args, client=("127.0.0.1", 50000), **kwargs):
        init(self, *args, client=client, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", from_loopback)


TEST_SERVER = os.environ.get("TRIODITIS_TEST_DATABASE_URL")
_schemas: set[str] = set()


def pytest_configure(config):
    config.addinivalue_line("markers", "sqlite: about the SQLite file itself; skipped when the metrics tests run on Postgres")


def pytest_collection_modifyitems(items):
    if TEST_SERVER:
        for item in items:
            if item.get_closest_marker("sqlite"):
                item.add_marker(pytest.mark.skip(reason="about the SQLite file; this run is on Postgres"))


def postgres_schema(path):
    """A Postgres address with a schema of its own for each metrics.db path, on the throwaway test server."""
    import hashlib

    import psycopg

    from trioditis_metrics.postgres import DatabaseUrl
    name = "t_" + hashlib.sha256(f"{RUN_FOLDER} {path}".encode()).hexdigest()[:20]
    if name not in _schemas:
        with psycopg.connect(TEST_SERVER, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA IF NOT EXISTS {name}")
        _schemas.add(name)
    return DatabaseUrl(f"{TEST_SERVER}{'&' if '?' in TEST_SERVER else '?'}options=-csearch_path%3D{name}&application_name={name}")


@pytest.fixture
def url(tmp_path):
    """An empty store on the test server."""
    return postgres_schema(tmp_path / "metrics.db")


@pytest.fixture(scope="session", autouse=True)
def _drop_test_schemas():
    yield
    if _schemas:
        import psycopg
        with psycopg.connect(TEST_SERVER, autocommit=True) as c:
            for name in _schemas:
                c.execute(f"DROP SCHEMA {name} CASCADE")


@pytest.fixture(autouse=True)
def _metrics_on_the_test_server(monkeypatch):
    """With TRIODITIS_TEST_DATABASE_URL set, every metrics.db a test names is a schema on that server instead, so
    the same tests check both stores."""
    if TEST_SERVER:
        from trioditis_metrics import db

        locate = db._locate

        def on_server(target):
            store = locate(target)
            return postgres_schema(store) if isinstance(store, Path) else store
        monkeypatch.setattr(db, "_locate", on_server)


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
