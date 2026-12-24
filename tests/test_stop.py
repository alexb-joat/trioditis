# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Stopping `serve` while a request is still open.

Found live on 11 Dec 2026 (ledger Lstopkill1211): `systemctl --user restart trioditis` waited 90 s on
"Waiting for connections to close", then systemd killed the server, because Claude Code sessions
going through the gate keep a stream open. uvicorn waits for open requests with no limit unless
it is given one."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from trioditis import __main__ as cli

REPO = Path(__file__).resolve().parent.parent


def _record(exc: BaseException | None) -> logging.LogRecord:
    info = (type(exc), exc, None) if exc else None
    return logging.LogRecord("uvicorn.error", logging.ERROR, "", 0, "Exception in ASGI application\n", (), info)


def test_quiet_stop_cut_drops_only_the_traceback_of_a_request_cut_at_stop():
    f = cli.QuietStopCut()
    assert not f.filter(_record(asyncio.CancelledError("Task cancelled, timeout graceful shutdown exceeded")))
    assert f.filter(_record(asyncio.CancelledError()))  # any other cancellation still prints
    assert f.filter(_record(RuntimeError("timeout graceful shutdown exceeded")))
    assert f.filter(_record(None))


@pytest.mark.skipif(os.name != "posix", reason="sends SIGTERM, as systemd and Docker do")
def test_stop_closes_an_open_request_after_the_grace_and_exits_cleanly(tmp_path):
    assert cli.init_folder(tmp_path) == 0
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRIODITIS")}
    env["PYTHONPATH"] = str(REPO)
    # Its own data folder: without one, this server would open and write the developer's real ~/.trioditis.
    home = tmp_path / "data"
    env["TRIODITIS_HOME"] = str(home)
    proc = subprocess.Popen([sys.executable, "-m", "trioditis", "--config", "config.yaml", "serve", "--port", str(port)],
                            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)  # noqa: S310 -- local test server
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    proc.kill()  # reading the output of a server that still runs would wait for ever
                    pytest.fail(f"serve did not start:\n{proc.communicate()[0]}")
                time.sleep(0.1)
        assert (home / "metrics.db").exists()  # the server took the folder it was given
        with socket.create_connection(("127.0.0.1", port), timeout=5) as held:
            # A body is promised and never sent, so the request stays open, as a long stream would.
            held.sendall(f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                         "Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n{".encode())
            held.settimeout(0.5)
            with pytest.raises(TimeoutError):
                held.recv(1)  # still open: nothing answered yet
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            out = proc.communicate(timeout=cli.STOP_GRACE_S + 10)[0]
            took = time.monotonic() - started
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert took < cli.STOP_GRACE_S + 5, out
    assert "Application shutdown complete" in out  # the app's own shutdown ran: not a kill
    assert "Traceback" not in out, out
    assert "timeout graceful shutdown exceeded" in out  # uvicorn's one line says what was cut
