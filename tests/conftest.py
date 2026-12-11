# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Shared test setup: the suite never touches the network, the developer's own .env or their data folder."""
from __future__ import annotations

import os
import tempfile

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
