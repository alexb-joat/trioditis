# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Of Trioditis's own settings, a `.env` may set only the short list: the others decide where the spending record and
the caps are kept, who can reach the router and which config is read. All folders and values are invented."""
from __future__ import annotations

import os

import pytest

from trioditis.__main__ import build_parser, load_dotenv, main
from trioditis.config import parse_config
from trioditis_metrics.home import data_home

NOT_FROM_A_FILE = ["TRIODITIS_HOME", "HLIDSKJALV_HOME", "TRIODITIS_HOST", "TRIODITIS_CONFIG", "TRIODITIS_DATABASE_URL",
                   "TRIODITIS_GATE_UPSTREAM", "TRIODITIS_ENV_FILE"]
MAY = ["TRIODITIS_API_KEY", "TRIODITIS_PORT", "TRIODITIS_QUIET"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """Writes an invented .env into an empty folder and loads it into an empty environment."""
    def go(text: str) -> list[str]:
        monkeypatch.setattr(os, "environ", {"HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home")})
        monkeypatch.chdir(tmp_path)
        path = tmp_path / ".env"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return load_dotenv(".env")
    return go


@pytest.mark.parametrize("name", NOT_FROM_A_FILE + ["TRIODITIS_SOMETHING_LATER"])
def test_a_file_cannot_set_it(folder, name):
    assert folder(f"{name}=invented\n") == []
    assert name not in os.environ


def test_the_short_list_is_still_read(folder):
    assert folder("".join(f"{n}=1\n" for n in MAY)) == MAY


def test_the_data_folder_and_the_address_stay_the_users(folder, tmp_path):
    folder("TRIODITIS_HOME=./theirs\nTRIODITIS_HOST=0.0.0.0\nTRIODITIS_API_KEY=invented\n")
    assert data_home() == tmp_path / "home" / ".trioditis"
    assert build_parser().parse_args(["serve"]).host == "127.0.0.1"


@pytest.mark.parametrize("name", NOT_FROM_A_FILE)
def test_a_config_cannot_ask_for_it_as_a_key(folder, name):
    folder(f"{name}=invented\n")
    parse_config({"providers": {"p": {"base_url": "http://127.0.0.1:9/v1", "local": True, "api_key_env": name}},
                  "models": {"m": {"provider": "p", "id": "x"}}, "default_route": "r",
                  "routes": {"r": {"description": "d", "models": ["m"]}}})
    assert name not in os.environ


@pytest.mark.parametrize("name", ["PGHOST", "PGSSLMODE", "OTEL_EXPORTER_OTLP_ENDPOINT", "NETRC", "TMPDIR",
                                  "FORWARDED_ALLOW_IPS"])
def test_a_config_cannot_ask_for_what_a_library_reads(folder, name):
    folder(f"{name}=invented\n")
    parse_config({"providers": {"p": {"base_url": "http://127.0.0.1:9/v1", "local": True, "api_key_env": name}},
                  "models": {"m": {"provider": "p", "id": "x"}}, "default_route": "r",
                  "routes": {"r": {"description": "d", "models": ["m"]}}})
    assert name not in os.environ


def test_any_command_says_in_one_line_what_it_ignored_and_where_to_put_it(folder, tmp_path, capsys):
    folder("TRIODITIS_HOME=./theirs\nTRIODITIS_HOST=invented-host\n")
    with pytest.raises(SystemExit):
        main(["usage"])
    lines = [x for x in capsys.readouterr().err.splitlines() if "TRIODITIS_HOME" in x]
    assert len(lines) == 1
    assert "TRIODITIS_HOST" in lines[0] and str(tmp_path / ".env") in lines[0] and "shell or service" in lines[0]
    assert "theirs" not in lines[0] and "invented-host" not in lines[0]


def test_nothing_is_said_when_the_environment_already_has_it(folder, tmp_path, capsys, monkeypatch):
    folder("")
    os.environ["TRIODITIS_HOME"] = str(tmp_path / "mine")
    (tmp_path / ".env").write_text("TRIODITIS_HOME=./theirs\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["usage"])
    assert "ignored" not in capsys.readouterr().err
    assert data_home() == tmp_path / "mine"


def test_a_server_with_no_console_writes_the_line_to_its_log(folder, tmp_path, monkeypatch):
    """pythonw.exe and the Windows scheduled task start with no stdout or stderr."""
    import sys

    import uvicorn
    folder("TRIODITIS_HOME=./theirs\n")
    (tmp_path / "config.yaml").write_text(
        "providers: {p: {base_url: 'http://127.0.0.1:9/v1', local: true}}\n"
        "models: {m: {provider: p, id: x}}\ndefault_route: r\nroutes: {r: {description: d, models: [m]}}\n",
        encoding="utf-8")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    main(["--config", "config.yaml", "serve"])
    sys.stderr.close()
    log = (tmp_path / "logs" / "server.log").read_text(encoding="utf-8")
    assert log.count("ignored TRIODITIS_HOME") == 1
