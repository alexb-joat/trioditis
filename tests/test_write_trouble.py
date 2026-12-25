# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Commands that meet a data folder they can't write or a file they can't use: what was there stays, and one
line says what to do instead of a traceback."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

CONFIG = """\
providers:
  here: {base_url: "http://127.0.0.1:9/v1", local: true}
  cloud: {base_url: "http://127.0.0.1:9/v1", api_key_env: FAKE_KEY}
models:
  small: {provider: here, id: small}
  big: {provider: cloud, id: vendor/big}
routes:
  plain: {models: [small], description: "anything"}
default_route: plain
"""
FACTS = {"$schema": "provider-facts.v1", "providers": {"vendor": {"models": {"big": {
    "apiId": "vendor/big", "price": {"input": 3, "output": 15}}}}}}
READ_ONLY = pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0, reason="root writes everywhere")


@pytest.fixture
def run(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "data").mkdir()

    def go(*args):
        env = {**os.environ, "HOME": str(tmp_path), "TRIODITIS_HOME": str(tmp_path / "data"), "FAKE_KEY": "x",
               "PYTHONPATH": str(Path(__file__).parent.parent)}
        env.pop("TRIODITIS_DATABASE_URL", None)
        return subprocess.run([sys.executable, "-m", "trioditis", "--config", "config.yaml", *args], cwd=tmp_path,
                              env=env, capture_output=True, text=True, timeout=60)
    go.data = tmp_path / "data"
    return go


@READ_ONLY
def test_a_revert_that_cant_be_written_says_so(run):
    path = run.data / "trioditis-adopted.json"
    path.write_text(json.dumps({"schema": "trioditis-adopted.v1", "values": {}, "history": [
        {"kind": "adopt", "at": "2026-12-01T00:00:00+0100", "setting": "route_picker.serves", "before": True,
         "after": False, "values_before": {}}]}))
    before = path.read_text()
    run.data.chmod(0o500)
    try:
        r = run("reinforce", "revert")
    finally:
        run.data.chmod(0o700)
    assert r.returncode == 1 and "Traceback" not in r.stderr
    assert f"cannot write {path}" in r.stderr and "nothing is taken back" in r.stderr
    assert path.read_text() == before


@READ_ONLY
def test_a_price_import_that_cant_be_written_says_so(run):
    path = run.data / "prices.json"
    path.write_text("{}")
    facts = run.data.parent / "facts.json"
    facts.write_text(json.dumps(FACTS))
    run.data.chmod(0o500)
    try:
        r = run("prices", "import", str(facts))
    finally:
        run.data.chmod(0o700)
    assert r.returncode == 1 and "Traceback" not in r.stderr
    assert f"cannot write {path}" in r.stderr
    assert path.read_text() == "{}"


def test_a_price_file_that_is_a_list_is_not_replaced(run):
    path = run.data / "prices.json"
    path.write_text('[{"big": {"input": 1, "output": 2}}]')
    facts = run.data.parent / "facts.json"
    facts.write_text(json.dumps(FACTS))
    r = run("prices", "import", str(facts))
    assert r.returncode == 2 and "must be one {...} object" in r.stderr
    assert path.read_text() == '[{"big": {"input": 1, "output": 2}}]'


@pytest.mark.parametrize("kind", ["damaged", "folder"])
def test_serve_with_a_call_record_it_cant_use_says_what_to_do(run, kind):
    db = run.data / "metrics.db"
    if kind == "folder":
        db.mkdir()
    else:
        db.write_text("not a database " * 100)
    r = run("serve", "--port", "1")  # a port it could never open, should the check fail
    assert r.returncode == 1 and "Traceback" not in r.stderr
    assert str(db) in r.stderr
    if kind == "damaged":
        assert "put a back-up in its place" in r.stderr
        assert db.read_text() == "not a database " * 100
