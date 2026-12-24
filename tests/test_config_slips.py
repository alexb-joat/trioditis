# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A slip in a key, an address, a path or an .env line is named in one line, never shows a key's value, and
one provider with a slip doesn't take down the models after it."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml

from trioditis.__main__ import main
from trioditis.config import load_config, parse_config

from .test_trioditis import make_client

RAW = {
    "providers": {"first": {"base_url": "https://first.example/v1", "api_key_env": "FIRST_KEY"},
                  "second": {"base_url": "https://second.example/v1", "api_key_env": "SECOND_KEY"}},
    "models": {"m1": {"provider": "first"}, "m2": {"provider": "second"}},
    "routes": {"quick": {"models": ["m1", "m2"]}},
    "default_route": "quick",
    "logging": {"path": None},
}
HELLO = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
BAD_KEYS = ["\u201cinvented-value\u201d", "invented-value\u00a0", "invented-value\n", "invented-value "]


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Its own home and data folder, with the working folder in it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("SECOND_KEY", "another-invented-value")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _config(folder: Path, raw: dict = RAW) -> str:
    path = folder / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- keys

@pytest.mark.parametrize("key", BAD_KEYS)
def test_a_key_that_cannot_be_sent_falls_back_to_the_next_model(home, monkeypatch, key):
    monkeypatch.setenv("FIRST_KEY", key)
    asked = []

    def upstream(request):
        asked.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}}]})

    r = make_client(upstream, parse_config(RAW)).post("/v1/chat/completions", json=HELLO)
    assert r.status_code == 200, r.text
    assert asked == ["second.example"]


@pytest.mark.parametrize("key", BAD_KEYS)
def test_check_names_the_variable_and_never_the_value(home, monkeypatch, capsys, key):
    monkeypatch.setenv("FIRST_KEY", key)
    main(["--config", _config(home), "check"])
    out = "".join(capsys.readouterr())
    assert "warning: $FIRST_KEY" in out and "provider first is skipped" in " ".join(out.split())
    assert "m1" in out and "$FIRST_KEY can't be sent" in out
    assert "invented" not in out and "\u201c" not in out


def test_check_survives_such_a_key_on_a_local_provider(home, monkeypatch, capsys):
    monkeypatch.setenv("FIRST_KEY", BAD_KEYS[0])
    raw = {**RAW, "providers": {**RAW["providers"], "first": {"base_url": "http://127.0.0.1:9/v1", "local": True,
                                                              "api_key_env": "FIRST_KEY"}}}
    main(["--config", _config(home, raw), "check"])
    assert "$FIRST_KEY can't be sent" in "".join(capsys.readouterr())


def test_serve_names_the_variable_when_it_starts(home, monkeypatch, capsys):
    import uvicorn
    monkeypatch.setenv("FIRST_KEY", BAD_KEYS[0])
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    main(["--config", _config(home), "serve"])
    err = capsys.readouterr().err
    assert "warning: $FIRST_KEY" in err and "invented" not in err


def test_an_admin_key_that_cannot_be_sent_is_named_and_not_used(home, monkeypatch, capsys):
    monkeypatch.setenv("FIRST_KEY", "plain")
    monkeypatch.setenv("FIRST_ADMIN", BAD_KEYS[0])
    raw = {**RAW, "providers": {**RAW["providers"], "first": {**RAW["providers"]["first"], "admin_key_env": "FIRST_ADMIN"}}}
    cfg = load_config(_config(home, raw))
    assert cfg.providers["first"].admin_key() is None and cfg.providers["first"].available()
    main(["--config", _config(home, raw), "check"])
    out = " ".join("".join(capsys.readouterr()).split())
    assert "warning: $FIRST_ADMIN" in out and "account spend of first is not read" in out


def test_the_refusal_says_the_key_is_there_but_unusable(home, monkeypatch):
    monkeypatch.setenv("FIRST_KEY", BAD_KEYS[0])
    raw = {**RAW, "routes": {"quick": {"models": ["m1"]}}}
    r = make_client(lambda request: httpx.Response(500), parse_config(raw)).post("/v1/chat/completions", json=HELLO)
    assert r.status_code == 503 and "can't be sent" in r.text and "trioditis check" in r.text
    assert "invented" not in r.text


@pytest.mark.parametrize("key", ["plain", "with space", "sk-a_b.c/d+e=~"])
def test_an_ordinary_key_is_used_as_it_is(home, monkeypatch, key):
    monkeypatch.setenv("FIRST_KEY", key)
    assert parse_config(RAW).providers["first"].api_key() == key
