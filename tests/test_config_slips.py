# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A slip in a key, an address, a path or an .env line is named in one line, never shows a key's value, and
one provider with a slip doesn't take down the models after it."""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
import yaml

from trioditis.__main__ import _left_behind_lines, main
from trioditis.config import ConfigError, parse_config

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

@pytest.mark.parametrize("key", BAD_KEYS[:2])  # the real client refuses the others: test_accounts_hunt.py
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
    assert "warning: $FIRST_KEY" in out and "requests to provider first fail" in " ".join(out.split())
    assert "m1" in out and "$FIRST_KEY can't be sent" in out
    assert "invented" not in out and "\u201c" not in out


def test_check_survives_such_a_key_on_a_local_provider(home, monkeypatch, capsys):
    monkeypatch.setenv("FIRST_KEY", BAD_KEYS[0])
    raw = {**RAW, "providers": {**RAW["providers"], "first": {"base_url": "http://127.0.0.1:9/v1", "local": True,
                                                              "api_key_env": "FIRST_KEY"}}}
    main(["--config", _config(home, raw), "check"])
    assert "not asked: its key can't be sent" in "".join(capsys.readouterr())


def test_serve_names_the_variable_when_it_starts(home, monkeypatch, capsys):
    import uvicorn
    monkeypatch.setenv("FIRST_KEY", BAD_KEYS[0])
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    main(["--config", _config(home), "serve"])
    err = capsys.readouterr().err
    assert "warning: $FIRST_KEY" in err and "invented" not in err


def test_an_admin_key_that_cannot_be_sent_is_named(home, monkeypatch, capsys):
    monkeypatch.setenv("FIRST_KEY", "plain")
    monkeypatch.setenv("FIRST_ADMIN", BAD_KEYS[0])
    raw = {**RAW, "providers": {**RAW["providers"], "first": {**RAW["providers"]["first"], "admin_key_env": "FIRST_ADMIN"}}}
    main(["--config", _config(home, raw), "check"])
    out = " ".join("".join(capsys.readouterr()).split())
    assert "warning: $FIRST_ADMIN" in out and "account spend of first is not read" in out


@pytest.mark.parametrize("key", ["plain", "with space", "sk-a_b.c/d+e=~"])
def test_an_ordinary_key_is_used_as_it_is(home, monkeypatch, key):
    monkeypatch.setenv("FIRST_KEY", key)
    assert parse_config(RAW).providers["first"].api_key() == key


# ---------------------------------------------------------------- addresses

def _with_url(url: str) -> dict:
    return {**RAW, "providers": {**RAW["providers"], "first": {"base_url": url, "local": True}}}


@pytest.mark.parametrize("url", ["http://localhost:<port>/v1", "http://localhost:11434v1", "http://localhost:114340/v1",
                                 "http://localhost:0/v1", "http://localhost:-1/v1"])
def test_a_wrong_port_is_one_line(home, url):
    with pytest.raises(SystemExit) as e:
        main(["--config", _config(home, _with_url(url)), "check"])
    assert str(e.value.code).endswith("provider first: base_url has a wrong port: after the host comes : and a number "
                                      "from 1 to 65535, then / (http://localhost:11434/v1)")


@pytest.mark.parametrize("url", ["https://\u201chost.example\u201d/v1", "https://host.example/v1\n", "https://xn--/v1"])
def test_an_address_no_request_can_use_is_one_line(home, url):
    with pytest.raises(SystemExit) as e:
        main(["--config", _config(home, _with_url(url)), "check"])
    assert "provider first: base_url is not a valid URL" in str(e.value.code) and "\n" not in str(e.value.code)


@pytest.mark.parametrize("url", ["http://localhost:11434/v1", "http://localhost/v1", "http://localhost:/v1",
                                 "http://[::1]:8080/v1", "https://b\u00fccher.example/v1", "https://host.example:65535"])
def test_an_ordinary_address_still_loads(url):
    assert parse_config(_with_url(url)).providers["first"].base_url == url


# ---------------------------------------------------------------- the log's path

def test_a_log_path_under_home_is_not_a_folder_called_tilde(home):
    cfg = parse_config({**RAW, "logging": {"path": "~/logs/decisions.jsonl"}})
    assert Path(cfg.logging.path) == home / "logs" / "decisions.jsonl"


@pytest.mark.parametrize("path", ["logs/decisions.jsonl", "./logs/d.jsonl", "a~b/d.jsonl"])
def test_another_log_path_stays_relative_to_the_folder_serve_runs_in(home, path):
    assert Path(parse_config({**RAW, "logging": {"path": path}}).logging.path) == Path(path)


def test_a_log_path_under_an_unknown_home_is_one_line(home):
    with pytest.raises(ConfigError, match="logging.path: .* starts with a home folder this machine doesn't have"):
        parse_config({**RAW, "logging": {"path": "~nobody-by-this-name/d.jsonl"}})


# ---------------------------------------------------------------- a data folder named in .env

@pytest.mark.parametrize("line, new_has, old_has, warned", [
    ("export TRIODITIS_HOME={new}", False, ".trioditis", True), ("TRIODITIS_HOME={new}", False, ".hlidskjalv", True),
    ("export TRIODITIS_HOME={new}", True, ".trioditis", False), ("export TRIODITIS_HOME={new}", False, None, False),
    ("export TRIODITIS_HOME={same}", False, ".trioditis", False)])
def test_check_says_when_the_folder_from_dotenv_leaves_the_caps_behind(home, monkeypatch, capsys, line, new_has, old_has, warned):
    monkeypatch.delenv("TRIODITIS_HOME")
    monkeypatch.setenv("FIRST_KEY", "plain")
    monkeypatch.setenv("TRIODITIS_ENV_FILE", str(home / ".env"))
    monkeypatch.setattr("trioditis.__main__.os.environ", dict(os.environ))  # load_dotenv writes into it
    new = home / "elsewhere"
    new.mkdir()
    if new_has:
        (new / "budget.json").write_text("{}")
    if old_has:
        (home / old_has).mkdir()
        (home / old_has / "budget.json").write_text('{"daily_usd": 2}')
    (home / ".env").write_text(line.format(new=new, same=home / ".trioditis") + "\n")
    (home / ".env").chmod(0o600)
    main(["--config", _config(home), "check"])
    out = " ".join(capsys.readouterr().out.split())
    assert (f"has no budget.json, so the caps in {home / (old_has or '')}" in out) is warned


def _left_behind(home, monkeypatch, dotenv):
    monkeypatch.delenv("TRIODITIS_HOME")
    monkeypatch.setenv("FIRST_KEY", "plain")
    monkeypatch.setenv("TRIODITIS_ENV_FILE", str(home / ".env"))
    monkeypatch.setattr("trioditis.__main__.os.environ", dict(os.environ))  # load_dotenv writes into it
    (home / "elsewhere").mkdir()
    (home / ".trioditis").mkdir()
    (home / ".trioditis" / "budget.json").write_text('{"daily_usd": 2}')
    (home / ".env").write_text(dotenv)
    (home / ".env").chmod(0o600)


def test_serve_says_it_too_and_names_the_way_back(home, monkeypatch, capsys):
    """A service restarted by an upgrade never runs `check`, and would go on under the default caps without a word."""
    _left_behind(home, monkeypatch, f"export TRIODITIS_HOME={home / 'elsewhere'}\n")
    (home / ".trioditis" / "metrics.db").touch()
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    main(["--config", _config(home), "serve"])
    err = " ".join(capsys.readouterr().err.split())
    assert f"has no budget.json, so the caps in {home / '.trioditis'} don't apply" in err
    assert "the calls recorded there don't count" in err and "Delete that line" in err and "copy all its files" in err


def test_a_folder_with_calls_of_its_own_is_not_told_to_overwrite_them(home, monkeypatch):
    _left_behind(home, monkeypatch, "")
    for folder in (home / ".trioditis", home / "elsewhere"):
        (folder / "metrics.db").touch()
    monkeypatch.setenv("TRIODITIS_HOME", str(home / "elsewhere"))
    (line,) = _left_behind_lines(["TRIODITIS_HOME"])
    assert "copy budget.json and prices.json over" in line and "calls recorded" not in line


@pytest.mark.parametrize("url", ["postgresql://u:p@db.example:5432/t", "nonsense://%%"])
def test_calls_kept_in_postgres_are_not_called_left_behind(home, monkeypatch, url):
    _left_behind(home, monkeypatch, "")
    (home / ".trioditis" / "metrics.db").touch()
    monkeypatch.setenv("TRIODITIS_HOME", str(home / "elsewhere"))
    monkeypatch.setenv("TRIODITIS_DATABASE_URL", url)
    (line,) = _left_behind_lines(["TRIODITIS_HOME"])
    assert "calls recorded" not in line


@pytest.mark.parametrize("err", [PermissionError("no"), RuntimeError("no home")])
def test_a_home_that_cannot_be_read_never_stops_serve(home, monkeypatch, err):
    _left_behind(home, monkeypatch, "")
    monkeypatch.setenv("TRIODITIS_HOME", str(home / "elsewhere"))

    def boom(*a):
        raise err
    monkeypatch.setattr("trioditis.__main__.Path.home", boom)
    assert _left_behind_lines(["TRIODITIS_HOME"]) == []


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder this user can't read")
def test_an_unreadable_old_folder_gives_no_line(home, monkeypatch):
    _left_behind(home, monkeypatch, "")
    monkeypatch.setenv("TRIODITIS_HOME", str(home / "elsewhere"))
    (home / ".trioditis").chmod(0)
    try:
        assert _left_behind_lines(["TRIODITIS_HOME"]) == []
    finally:
        (home / ".trioditis").chmod(0o700)


def test_check_is_quiet_while_the_old_folder_stays_in_use(home, monkeypatch, capsys):
    """With HLIDSKJALV_HOME set too and the move still to come, the caps in the old folder do apply."""
    _left_behind(home, monkeypatch, f"TRIODITIS_HOME={home / 'elsewhere'}\nHLIDSKJALV_HOME={home / '.trioditis'}\n")
    main(["--config", _config(home), "check"])
    assert "has no budget.json" not in " ".join(capsys.readouterr().out.split())
