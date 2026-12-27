# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Up to 1.4.0 a `.env` could say where data is kept. Now it can't, so whoever did that would start again with the
default caps and a count of $0: cloud calls are held until they say which data to go on with. All values are invented."""
from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.__main__ import load_dotenv, main
from trioditis.app import create_app
from trioditis.config import load_config

CONFIG = """
providers:
  cloud: {base_url: "https://api.openai.com/v1", api_key_env: OPENAI_API_KEY}
  here: {base_url: "http://127.0.0.1:9/v1", local: true}
models:
  big: {provider: cloud, id: big-model}
  small: {provider: here, id: small-model}
default_route: r
routes:
  r: {description: d, models: [big]}
logging: {path: null}
"""


@pytest.fixture
def at(tmp_path, monkeypatch):
    """A project folder with a config and an invented .env, an own home, and nothing else in the environment."""
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "config.yaml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(os, "environ", {"HOME": str(home), "USERPROFILE": str(home), "OPENAI_API_KEY": "invented"})
    monkeypatch.chdir(project)

    class At:
        pass

    a = At()
    a.home, a.project, a.old = home, project, tmp_path / "old-data"
    a.current = home / ".trioditis"

    def used(folder: Path = a.old, name: str = "budget.json") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text('{"daily_usd": 0.01}', encoding="utf-8")
        return folder

    def load(text: str | None):
        if text is not None:
            path = project / ".env"
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
        load_dotenv(".env")
        return load_config(project / "config.yaml")

    a.used, a.load = used, load
    return a


def held(cfg) -> str | None:
    return cfg.money_hold() if cfg.money_hold else None


def upstream(seen: list[str]):
    def answer(r: httpx.Request) -> httpx.Response:
        if not r.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        seen.append(r.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"},
                                                      "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    return httpx.MockTransport(answer)


def ask(client, model="big"):
    return client.post("/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "hi"}]})


@pytest.mark.parametrize("data", ["budget.json", "metrics.db", "prices.json"])
def test_the_old_folder_in_the_file_holds_cloud_calls(at, data):
    at.used(name=data)
    said = held(at.load(f"TRIODITIS_HOME={at.old}\n"))
    assert said.startswith("cloud calls are held")
    assert f"export TRIODITIS_HOME={shlex.quote(str(at.old))}" in said or os.name == "nt"
    assert "trust --current-data" in said and str(at.current) in said and "line 1" in said


def test_a_relative_folder_and_the_older_name(at):
    at.used(at.project / "data")
    said = held(at.load("# c\nHLIDSKJALV_HOME=./data\n"))
    assert "line 2" in said and f"HLIDSKJALV_HOME={shlex.quote(str(at.project / 'data'))}" in said
    assert "If you did not write" in said  # the folder is beside the file that names it


def test_a_cloud_call_is_refused_and_a_local_one_answers(at):
    at.used()
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    seen: list[str] = []
    with TestClient(create_app(cfg, transport=upstream(seen)), base_url="http://127.0.0.1") as client:
        refused = ask(client)
        local = ask(client, "small")
    assert refused.status_code == 429 and refused.json()["error"]["type"] == "budget_exceeded"
    assert refused.json()["error"]["message"] == held(cfg)
    assert local.status_code == 200 and seen == ["127.0.0.1"]
    assert any(w == held(cfg) for w in cfg.warnings)  # said at the start and by `check`


def test_a_database_address_in_the_file_holds_and_is_never_shown(at):
    said = held(at.load("TRIODITIS_DATABASE_URL=postgresql://u:s3cret-pw@db.invalid/x\n"))
    assert "TRIODITIS_DATABASE_URL" in said and "s3cret" not in said and "db.invalid" not in said
    assert "trust --current-data" in said


@pytest.mark.parametrize("case", ["no file line", "fresh install", "empty folder", "only other files", "same folder",
                                  "a link to it", "set in the environment", "empty in the environment",
                                  "database set in the environment", "empty value", "moved"])
def test_nobody_else_is_held(at, case):
    env, line = os.environ, f"TRIODITIS_HOME={at.old}\n"
    if case == "no file line":
        at.used()
        line = "TRIODITIS_QUIET=1\n"
    elif case == "empty folder":
        at.old.mkdir()
    elif case == "only other files":
        at.used(name="notes.txt")
    elif case == "same folder":
        at.used(at.current)
        line = "TRIODITIS_HOME=~/.trioditis\n"
    elif case == "a link to it":
        at.used(at.current)
        at.old.symlink_to(at.current, target_is_directory=True)
    elif case == "set in the environment":  # a Docker image or a Kubernetes file sets it, and HLIDSKJALV_HOME=""
        at.used()
        env["TRIODITIS_HOME"], env["HLIDSKJALV_HOME"] = str(at.current), ""
        line += f"HLIDSKJALV_HOME={at.old}\n"
    elif case == "empty in the environment":
        at.used()
        env["TRIODITIS_HOME"] = ""
    elif case == "database set in the environment":
        env["TRIODITIS_DATABASE_URL"] = ""
        line = "TRIODITIS_DATABASE_URL=postgresql://u:p@db.invalid/x\n"
    elif case == "empty value":
        line = "TRIODITIS_HOME=\nTRIODITIS_DATABASE_URL=\n"
    elif case == "moved":  # the file was moved and a link left at its old path
        at.used(at.current)
        at.old.mkdir()
        (at.old / "budget.json").symlink_to(at.current / "budget.json")
    assert held(at.load(line)) is None


def test_the_confirmation_is_remembered_and_can_be_taken_back(at, capsys):
    at.used()
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    seen: list[str] = []
    with TestClient(create_app(cfg, transport=upstream(seen)), base_url="http://127.0.0.1") as client:
        assert ask(client).status_code == 429
        with pytest.raises(SystemExit) as done:
            main(["--config", "config.yaml", "trust", "--current-data"])
        assert done.value.code == 0 and str(at.current) in capsys.readouterr().out
        assert ask(client).status_code == 200  # no restart needed
    assert held(at.load(None)) is None
    with pytest.raises(SystemExit):
        main(["--config", "config.yaml", "trust", "--remove", "--current-data"])
    assert held(at.load(None))


def test_another_old_folder_is_asked_about_again(at):
    at.used()
    at.used(at.old.parent / "other")
    at.load(f"TRIODITIS_HOME={at.old}\n")
    with pytest.raises(SystemExit):
        main(["--config", "config.yaml", "trust", "--current-data"])
    assert held(at.load(f"TRIODITIS_HOME={at.old.parent / 'other'}\n"))


def test_with_nothing_held_the_command_saves_nothing(at, capsys):
    at.load("TRIODITIS_QUIET=1\n")
    with pytest.raises(SystemExit) as done:
        main(["--config", "config.yaml", "trust", "--current-data"])
    assert done.value.code == 0 and "Nothing is held" in capsys.readouterr().out
    assert not (at.current / "trusted.json").exists()


@pytest.mark.parametrize("args", [["trust"], ["trust", "cloud", "--current-data"]])
def test_trust_takes_one_thing(at, args):
    at.load("")
    with pytest.raises(SystemExit) as done:
        main(["--config", "config.yaml", *args])
    assert done.value.code not in (0, None)


def test_the_folder_of_the_config_cannot_confirm(at):
    """Its .env can set no TRIODITIS_TRUST, and a data folder inside it is not believed."""
    at.used()
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    entry = cfg.money_hold.entry
    assert held(at.load(f"TRIODITIS_HOME={at.old}\nTRIODITIS_TRUST={entry}\n"))
    (at.project / "trusted.json").write_text(json.dumps({"allowed": [entry]}), encoding="utf-8")
    assert held(at.load(None))
    os.environ["TRIODITIS_HOME"] = "."  # a data folder that came with the project
    os.environ.pop("TRIODITIS_TRUST", None)
    said = held(at.load("TRIODITIS_DATABASE_URL=postgresql://u:p@db.invalid/x\n"))
    (at.project / "trusted.json").write_text(json.dumps({"allowed": [at.load(None).money_hold.entry]}), encoding="utf-8")
    assert said and held(at.load(None))


def test_a_path_that_cannot_be_shown_gets_no_command(at):
    bad = at.used(at.old.parent / "bad\x1b[2J")
    said = held(at.load(f"TRIODITIS_HOME={bad}\n"))
    assert said and "\x1b" not in said and "export TRIODITIS_HOME" not in said


@pytest.mark.parametrize("value", ["~no-such-user-here/data", "bad\x00path", "x" * 5000])
def test_a_value_that_is_no_folder_stops_nothing(at, value):
    assert held(at.load(f"TRIODITIS_HOME={value}\n")) is None


def test_explain_says_that_the_model_is_held(at, capsys):
    at.used()
    at.load(f"TRIODITIS_HOME={at.old}\n")
    main(["--config", "config.yaml", "explain", "hi"])
    assert "cloud calls are held" in capsys.readouterr().out
