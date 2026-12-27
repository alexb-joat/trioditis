# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A refused call must not copy a huge model name into the answer, the decision log and the console."""
import json

import pytest

from .test_trioditis import body, cfg, make_client, not_ollama, ok


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


@pytest.mark.parametrize("prefix", ["", "route/"])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/route"])
def test_a_huge_model_name_is_cut_in_the_answer_and_the_log(tmp_path, path, prefix):
    log = tmp_path / "decisions.jsonl"
    client = make_client(not_ollama(lambda r: ok("never")), cfg(logging={"path": str(log)}))
    r = client.post(path, json=body("hello", model=prefix + "x" * 1_000_000))
    assert r.status_code == 404
    said = r.json()["error"]["message"]
    assert "x" * 100 in said and "x" * 101 not in said and "1,000,000 characters" in said
    assert len(r.content) < 1000
    if path == "/v1/chat/completions":
        assert json.loads(log.read_text())["status"] == 404 and log.stat().st_size < 2000


def test_a_name_of_ordinary_length_is_said_whole(tmp_path):
    client = make_client(not_ollama(lambda r: ok("never")), cfg(logging={"path": str(tmp_path / "d.jsonl")}))
    name = "vendor/" + "m" * 93
    said = client.post("/v1/chat/completions", json=body("hello", model=name)).json()["error"]["message"]
    assert said.startswith(f"unknown model {name!r}. To fix")
