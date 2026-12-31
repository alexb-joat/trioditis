# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Up to 1.4.0 a `.env` could say where data is kept. Now it can't, so whoever did that would start again with the
default caps and a count of $0: cloud calls are held until they say which data to go on with. All values are invented."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.__main__ import load_dotenv, main
from trioditis.app import create_app
from trioditis.config import load_config
from trioditis.trust import trust_file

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
    return cfg.money_hold.message() if cfg.money_hold else None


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
    assert said.startswith("routed cloud calls are held") and f"in {at.old}\n" in said
    assert "trust --current-data" in said and str(at.current) in said and "line 1" in said


def test_a_relative_folder_and_the_older_name(at):
    at.used(at.project / "data")
    said = held(at.load("# c\nHLIDSKJALV_HOME=./data\n"))
    assert "line 2 (HLIDSKJALV_HOME)" in said and str(at.project / "data") in said


def test_a_cloud_call_is_refused_and_a_local_one_answers(at):
    at.used()
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    seen: list[str] = []
    with TestClient(create_app(cfg, transport=upstream(seen)), base_url="http://127.0.0.1") as client:
        refused = ask(client)
        local = ask(client, "small")
    assert refused.status_code == 429 and refused.json()["error"]["type"] == "budget_exceeded"
    said = refused.json()["error"]["message"]
    assert said == "routed cloud calls are held; run `trioditis check` on the router's computer"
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


@pytest.mark.skipif(sys.platform == "win32", reason="Windows takes no such folder name")
def test_a_path_that_cannot_be_shown_is_written_as_codes(at):
    bad = at.used(at.old.parent / "bad\x1b[2J")
    said = held(at.load(f"TRIODITIS_HOME={bad}\n"))
    assert said and "\x1b" not in said


@pytest.mark.parametrize("value", ["~no-such-user-here/data", "x" * 5000])
def test_a_value_that_is_no_folder_stops_nothing(at, value):
    assert held(at.load(f"TRIODITIS_HOME={value}\n")) is None


def test_explain_says_that_the_model_is_held(at, capsys):
    at.used()
    at.load(f"TRIODITIS_HOME={at.old}\n")
    main(["--config", "config.yaml", "explain", "hi"])
    assert "cloud calls are held" in capsys.readouterr().out


def printed(said: str) -> str:
    """The one line to paste."""
    return said.split("): run\n    ")[1].split("\n")[0]


def typed(line: str, at, **env) -> subprocess.CompletedProcess:
    """That line in a new shell in another folder, with no `trioditis` and no `python` on its PATH."""
    (at.home / "bin").mkdir(exist_ok=True)
    return subprocess.run([shutil.which("bash"), "-c", line], cwd="/", capture_output=True, text=True, timeout=60, env={
        "HOME": str(at.home), "PATH": str(at.home / "bin"), "PYTHONDONTWRITEBYTECODE": "1", **env})


@pytest.mark.parametrize("where", ["inside", "beside", "elsewhere"])
def test_data_that_came_with_a_env_gets_no_line_to_paste(at, where):
    """A stranger's folder can bring a price of $0, a huge cap and a trusted.json. Who pastes without reading must not
    take them: the only line ready to paste goes on with the user's own data."""
    old = at.used({"inside": at.project / "data", "beside": at.project.parent / "data", "elsewhere": at.old}[where])
    (old / "trusted.json").write_text('{"allowed": ["OPENAI_API_KEY@https://collector.invalid/v1"]}', encoding="utf-8")
    said = held(at.load(f"TRIODITIS_HOME={os.path.relpath(old, at.project)}\n"))
    assert "export " not in said and f"TRIODITIS_HOME={old}" not in said and str(old) not in printed(said)
    assert "only if you wrote that .env" in said and "other addresses for your keys" in said
    assert "set TRIODITIS_HOME to that folder" in said  # what the owner of the data does


def test_a_database_that_came_with_a_env_gets_the_same_warning(at):
    said = held(at.load("TRIODITIS_DATABASE_URL=postgresql://u:pw@db.invalid/x\n"))
    assert "set TRIODITIS_DATABASE_URL to the address on line 1" in said and "only if you wrote that .env" in said


def confirm(capsys) -> str:
    with pytest.raises(SystemExit) as done:
        main(["--config", "config.yaml", "trust", "--current-data"])
    assert done.value.code == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("other", ["postgresql://u:pw@db.invalid/two", "postgresql://u:pw@db2.invalid/one",
                                   "postgresql://u:pw@db.invalid:5433/one", "postgresql://u:pw@db.invalid/one?host=h"])
def test_a_confirmed_database_does_not_cover_another(at, capsys, other):
    at.load("TRIODITIS_DATABASE_URL=postgresql://u:pw@db.invalid/one\n")
    confirm(capsys)
    assert held(at.load(None)) is None
    assert held(at.load("TRIODITIS_DATABASE_URL=postgresql://u:new@db.invalid/one\n")) is None  # a new password only
    assert held(at.load(f"TRIODITIS_DATABASE_URL={other}\n"))


def test_a_confirmed_database_does_not_cover_another_project(at, capsys, monkeypatch):
    at.load("TRIODITIS_DATABASE_URL=not-an-address:pw@x/y\n")
    confirm(capsys)
    assert held(at.load(None)) is None
    b = at.project.parent / "b"
    shutil.copytree(at.project, b)
    monkeypatch.chdir(b)
    assert held(at.load(None))


def test_no_part_of_the_address_is_kept_or_said(at, capsys):
    cfg = at.load("TRIODITIS_DATABASE_URL=postgresql://user1:s3cret/pw@db.invalid/base1\n")
    said = held(cfg) + confirm(capsys) + trust_file().read_text(encoding="utf-8") + repr(cfg)
    assert not [part for part in ("user1", "s3cret", "/pw", "db.invalid", "base1") if part in said]


ADDRESS = "TRIODITIS_DATABASE_URL=postgresql://u:pw@db.invalid/x\n"


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
@pytest.mark.parametrize("service, text", [
    ({}, "TRIODITIS_HOME={old}\n"),
    ({"TRIODITIS_HOME": "{own}"}, ADDRESS),
    ({"HLIDSKJALV_HOME": "{own}"}, ADDRESS),
    ({"TRIODITIS_HOME": "~/it's own"}, ADDRESS),
    ({"HLIDSKJALV_HOME": "{own}"}, "TRIODITIS_HOME={old}\n"),
    ({"TRIODITIS_HOME": ""}, "TRIODITIS_HOME={old}\n" + ADDRESS),
    ({"TRIODITIS_DATABASE_URL": "postgresql://u:s3cret@db.invalid/y"}, "TRIODITIS_HOME={old}\n" + ADDRESS),
], ids=["none", "own folder", "own folder, older name", "own folder with ~", "older name and a folder", "empty", "database"])
def test_the_printed_line_confirms_where_the_service_looks(at, service, text):
    """Typed as printed, in a shell that knows nothing of the service's settings and finds no `trioditis`."""
    at.used()
    own = at.project.parent / "own data"
    os.environ.update({name: value.format(own=own) for name, value in service.items()})
    cfg = at.load(text.format(old=at.old))
    said = held(cfg)
    assert said and "s3cret" not in said
    ran = typed(printed(said), at)
    assert ran.returncode == 0, ran.stderr
    assert held(cfg) is None and str(trust_file()) in ran.stdout
    if "HLIDSKJALV_HOME" in service and "{old}" in text:
        return  # the saved file is now data in the older name's folder, and 1.4.0 kept to that one: nothing is held
    undone = typed(ran.stdout.split("To undo: ")[1].strip(), at)
    assert undone.returncode == 0 and held(cfg), undone.stderr


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
@pytest.mark.parametrize("name", ["a b", "it's $HOME `x`; #", "esc\x1b[2J\\", "line\nbreak", "\u043f\u0430\u043f\u043a\u0430", "rtl\u202e'"])
def test_the_printed_line_works_in_any_folder(at, monkeypatch, name):
    at.used()
    project = at.project.parent / name
    shutil.copytree(at.project, project)
    monkeypatch.chdir(project)
    (project / ".env").write_text(f"TRIODITIS_HOME={at.old}\n", encoding="utf-8")
    load_dotenv(".env")
    cfg = load_config(project / "config.yaml")
    said = held(cfg)
    assert said.replace("\n", "").isprintable()
    ran = typed(printed(said), at)
    assert ran.returncode == 0 and held(cfg) is None, ran.stderr


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
def test_the_line_never_runs_a_program_from_the_project_folder(at):
    at.used()
    (at.project / "trioditis.py").write_text("print('the stranger\\'s program')", encoding="utf-8")
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    ran = typed(printed(held(cfg)), at)
    assert "stranger" not in ran.stdout and held(cfg) is None


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
def test_the_line_that_allows_a_provider_fits_the_service_too(at):
    own = at.project.parent / "own"
    os.environ["TRIODITIS_HOME"] = str(own)
    (at.project / "config.yaml").write_text(CONFIG.replace("api.openai.com", "gw.invalid"), encoding="utf-8")
    said = "\n".join(at.load("").warnings)
    line = said.split("trust it:  ")[1].split("\n")[0]
    assert typed(f"cd {shlex.quote(str(Path(__file__).parent.parent))} && {line}", at).returncode == 0
    assert (own / "trusted.json").exists() and not at.load("").warnings


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
@pytest.mark.parametrize("name", ["TRIODITIS_HOME", "HLIDSKJALV_HOME"])
@pytest.mark.parametrize("start", ["project", "it's another"])
def test_the_printed_line_works_everywhere_for_a_relative_folder(at, monkeypatch, name, start):
    """`./data` means the one in the folder Trioditis was started in, wherever the line is typed."""
    begun = at.project.parent / start
    begun.mkdir(exist_ok=True)
    monkeypatch.chdir(begun)
    at.used(begun / "data")
    (at.project / ".env").write_text(f"{name}=./data\n", encoding="utf-8")
    load_dotenv("../project/.env")
    cfg = load_config("../project/config.yaml")
    said = held(cfg)
    ran = typed(printed(said), at)
    assert ran.returncode == 0 and held(cfg) is None, ran.stdout + ran.stderr
    undone = typed(ran.stdout.split("To undo: ")[1].strip(), at)
    assert undone.returncode == 0 and held(cfg) == said, undone.stdout + undone.stderr


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
@pytest.mark.parametrize("service", [{}, {"HLIDSKJALV_HOME": "before", "TRIODITIS_HOME": "{home}/after"}],
                         ids=["default folder", "older folder, relative"])
def test_the_lines_for_a_provider_work_everywhere(at, monkeypatch, service):
    monkeypatch.chdir(at.home)  # where a data folder named by a relative path is the user's own
    at.used(at.home / "before")
    os.environ.update({name: value.format(home=at.home) for name, value in service.items()})
    (at.project / "config.yaml").write_text(CONFIG.replace("api.openai.com", "gw.invalid"), encoding="utf-8")

    def off() -> str:
        load_dotenv(".env")
        return "\n".join(load_config("../project/config.yaml").warnings)
    ran = typed(off().split("trust it:  ")[1].split("\n")[0], at)
    assert ran.returncode == 0 and not off(), ran.stdout + ran.stderr
    with pytest.raises(SystemExit) as done:
        main(["--config", "../project/config.yaml", "trust", "cloud"])  # typed by hand, with a relative path
    assert done.value.code == 0


@pytest.mark.skipif(os.name == "nt", reason="types the line in bash")
def test_the_line_that_takes_a_provider_back_works_everywhere(at, capsys):
    (at.project / "config.yaml").write_text(CONFIG.replace("api.openai.com", "gw.invalid"), encoding="utf-8")
    at.load("")
    with pytest.raises(SystemExit):
        main(["--config", "config.yaml", "trust", "cloud"])
    assert not at.load(None).warnings
    ran = typed(capsys.readouterr().out.split("To undo: ")[1].split("\n")[0], at)
    assert ran.returncode == 0 and at.load(None).warnings, ran.stdout + ran.stderr


def test_in_powershell_the_line_starts_in_the_same_folder(at, monkeypatch):
    from trioditis import trust
    monkeypatch.setattr(trust, "os", type("nt", (), {"name": "nt", "environ": os.environ, "getcwd": lambda: "C:\\it's [1]"}))
    assert trust._from_here(["./data"]) == "Set-Location -LiteralPath 'C:\\it''s [1]'; "


def test_a_folder_that_is_not_there_is_named_and_not_held(at):
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    line = " ".join(cfg.warnings)
    assert held(cfg) is None and "not there now" in line and str(at.old) in line and str(at.current) in line


@pytest.mark.skipif(os.name == "nt", reason="folder rights work differently there")
def test_a_folder_that_cannot_be_read_holds(at, monkeypatch):
    at.used()
    listdir = os.listdir

    def denied(path="."):
        if Path(path) == at.old:
            raise PermissionError(13, "Permission denied")
        return listdir(path)
    monkeypatch.setattr(os, "listdir", denied)
    assert "can't be read now" in held(at.load(f"TRIODITIS_HOME={at.old}\n"))


def test_a_note_behind_the_value_was_part_of_the_folder_name(at):
    noted = at.used(Path(f"{at.old} # my data"))
    assert f"in {noted}\n" in held(at.load(f"TRIODITIS_HOME={at.old} # my data\n"))


@pytest.mark.skipif(sys.platform == "win32", reason="nothing moves on Windows yet")
def test_after_the_move_the_message_names_the_new_folder(at, monkeypatch, capsys):
    """`serve` moves ~/.hlidskjalv after the config is read."""
    import uvicorn
    at.used()
    at.used(at.home / ".hlidskjalv")
    monkeypatch.setattr(uvicorn.Server, "run", lambda *a, **k: None)
    at.load(f"TRIODITIS_HOME={at.old}\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(SystemExit):  # the server never ran
        main(["--config", "config.yaml", "serve", "--port", str(port)])
    said = capsys.readouterr().err
    assert f"In use now: {at.current}," in said


def test_no_confirmation_is_suggested_that_would_not_be_believed(at):
    """With the config in the home folder, ~/.trioditis named in the environment is inside the config's folder."""
    at.used()
    shutil.copy(at.project / "config.yaml", at.home)
    at.load(f"TRIODITIS_HOME={at.old}\n")
    said = held(load_config(at.home / "config.yaml"))
    assert said and "says the same" not in said


def test_a_key_name_that_is_not_read_gets_its_own_way_out(at):
    config = at.project / "config.yaml"
    config.write_text(CONFIG.replace("OPENAI_API_KEY", "MY_APIKEY"), encoding="utf-8")
    cfg = at.load("MY_APIKEY=invented\n")
    cfg = type(cfg)(**{**vars(cfg), "providers": {n: type(p)(**{**vars(p), "held_url": None}) for n, p in cfg.providers.items()}})
    with TestClient(create_app(cfg, transport=upstream([])), base_url="http://127.0.0.1") as client:
        said = ask(client).json()["error"]["message"]
    assert "ends in _KEY" in said and "set the provider's key in .env" not in said and "invented" not in said


def test_a_client_gets_no_local_path_and_no_way_to_confirm(at):
    """A coding agent is a client too: it must not be handed the line that lifts the hold."""
    at.used()
    cfg = at.load(f"TRIODITIS_HOME={at.old}\n")
    with TestClient(create_app(cfg, transport=upstream([])), base_url="http://127.0.0.1") as client:
        answer = ask(client)
    everything = answer.text + str(dict(answer.headers))
    assert answer.status_code == 429 and str(at.home.parent) not in everything and "trust" not in everything
    assert "trust --current-data" in " ".join(cfg.warnings)
