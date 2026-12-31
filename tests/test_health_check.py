# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The image's health check, taken from the Dockerfile and run as it is written there."""
import http.server
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

import pytest

DOCKERFILE = (Path(__file__).parent.parent / "Dockerfile").read_text(encoding="utf-8")


@pytest.mark.parametrize("status, healthy", [(200, True), (503, False)])
def test_it_asks_the_router_itself_whatever_proxy_the_environment_names(status, healthy):
    class Health(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status if self.path == "/health" else 404)
            self.end_headers()

        def log_message(self, *_):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    python, flag, code = shlex.split(re.search(r"HEALTHCHECK.*\\\n\s*CMD (.+)", DOCKERFILE)[1])
    assert (python, flag) == ("python", "-c") and "127.0.0.1:8787" in code
    # A proxy for the cloud providers, as in .env or as Docker puts it in each container; port 9 answers nothing.
    env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"} | {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}
    try:
        done = subprocess.run([sys.executable, "-c", code.replace(":8787", f":{server.server_port}")], env=env, capture_output=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert (done.returncode == 0) is healthy, done.stderr.decode()[-300:]
