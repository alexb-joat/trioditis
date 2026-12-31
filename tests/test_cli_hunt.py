# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Command line edge inputs: every command ends with a documented exit code and a message, never a traceback."""
from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trioditis import asyncrun
from trioditis.__main__ import load_dotenv, main
from trioditis.envvars import env, env_flag


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    """(exit code, everything said) of `trioditis <argv>` in an empty folder with its own home and environment."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("TRIODITIS_", "ANTHROPIC_"))}
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(os, "environ", {**kept, "HOME": str(home), "USERPROFILE": str(home),
                                        "TRIODITIS_HOME": str(home / "data")})
    monkeypatch.chdir(tmp_path)

    def run(*argv: str) -> tuple[int, str]:
        code = 0
        try:
            main(list(argv))
        except SystemExit as e:
            if isinstance(e.code, str):
                print(e.code, file=sys.stderr)
                code = 1
            else:
                code = e.code or 0
        out = capsys.readouterr()
        return code, out.out + out.err
    return run


# ---- asyncrun, envvars

def test_run_returns_the_value_and_passes_an_error_on():
    async def ok():
        return 7

    async def bad():
        raise KeyError("x")

    assert asyncrun.run(ok()) == 7
    with pytest.raises(KeyError):
        asyncrun.run(bad())


def test_a_reset_outside_closing_still_reaches_asyncios_handler(caplog):
    async def go():
        asyncio.get_running_loop().call_exception_handler({"message": "invented", "exception": ConnectionResetError()})

    asyncrun.run(go())
    assert "invented" in caplog.text


@given(st.text(alphabet=st.characters(blacklist_characters="\0", blacklist_categories=["Cs"])))
@settings(max_examples=200)
def test_a_flag_is_yes_only_for_the_four_words(value):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TRIODITIS_QUIET", value)
        assert env_flag("QUIET") == (value.strip().lower() in ("1", "true", "yes", "on"))
        assert env("QUIET", "d") == (os.environ.get("TRIODITIS_QUIET") or "d")


# ---- exit codes and messages

@pytest.mark.parametrize("cmd", ["init", "serve", "watch", "check", "explain", "eval-routes", "oversee", "results", "migrate",
                                 "hardware", "usage", "plan", "prices", "refit", "reinforce", "plan import",
                                 "prices import", "reinforce run", "reinforce revert"])
def test_help_of_every_command(cli, cmd):
    code, said = cli(*cmd.split(), "--help")
    assert code == 0 and "usage: trioditis" in said


@pytest.mark.parametrize("argv", [["eval-routes", "--labels", "."], ["oversee", "--max-calls", "-1", "--dry-run"],
                                  ["explain", ""], ["watch", "-n", "-1", "--no-follow"]])
def test_other_odd_inputs_end_in_an_exit_code(cli, argv):
    cli("init")
    code, said = cli(*argv)
    assert code in (0, 1, 2), said


def test_a_config_in_another_encoding(cli, tmp_path):
    (tmp_path / "bad.yaml").write_bytes(b"\xff\xfe\x00")
    code, said = cli("--config", "bad.yaml", "check")
    assert code == 1 and "bad.yaml" in said


# ---- .env

@pytest.mark.parametrize("raw", [b"A=\xff\n", "A=1\n".encode("utf-16"), b"A=1\x00x\n", b"\xc3"],
                         ids=["ansi", "utf-16", "nul", "cut"])
def test_an_env_file_in_another_encoding_is_an_error_line_not_a_traceback(cli, tmp_path, raw):
    (tmp_path / ".env").write_bytes(raw)
    code, said = cli("hardware", "--help")
    assert code in (0, 1) and ".env" in said


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a file the user can't read")
def test_an_env_file_that_cannot_be_read_is_an_error_line(cli, tmp_path):
    (tmp_path / ".env").write_text("A=1\n")
    (tmp_path / ".env").chmod(0)
    code, said = cli("usage")
    assert code == 1 and ".env" in said


@pytest.mark.parametrize("raw", ["TRIODITIS_API_KEY=invented\n".encode("utf-16-le"),
                                 "TRIODITIS_API_KEY=invented\n".encode("utf-16-be"),
                                 b"# a note\x00\nTRIODITIS_API_KEY=invented\n"],
                         ids=["utf-16-le", "utf-16-be", "nul-in-a-note"])
def test_an_env_file_in_utf_16_without_a_mark_stops_the_command(cli, tmp_path, raw):
    (tmp_path / ".env").write_bytes(raw)  # it reads as UTF-8 with NULs: skipped lines would start serve without its key
    code, said = cli("usage")
    assert code == 1 and "line 1 holds a NUL byte" in said
    assert "invented" not in said and "skipped" not in said


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a folder the user can't enter")
def test_an_env_file_in_a_folder_that_cannot_be_entered_is_an_error_line(cli, tmp_path, monkeypatch):
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / ".env").write_text("TRIODITIS_API_KEY=invented\n")
    monkeypatch.setitem(os.environ, "TRIODITIS_ENV_FILE", "locked/.env")
    locked.chmod(0)
    try:
        code, said = cli("usage")
    finally:
        locked.chmod(0o700)
    assert code == 1 and ".env" in said and "Permission denied" in said and "invented" not in said


@pytest.mark.parametrize("where", ["no-such-folder/.env", "a-file/.env", "."])
def test_no_env_file_at_that_place_is_not_an_error(cli, tmp_path, monkeypatch, where):
    (tmp_path / "a-file").write_text("")
    monkeypatch.setitem(os.environ, "TRIODITIS_ENV_FILE", where)
    code, said = cli("usage")
    assert code == 0 and ".env" not in said


@given(st.binary(max_size=200))
@settings(max_examples=150, deadline=None)
def test_no_env_file_makes_the_loader_raise_a_traceback(tmp_path_factory, raw):
    path = tmp_path_factory.mktemp("env") / ".env"
    path.write_bytes(raw)
    path.chmod(0o600)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "environ", {})
        try:
            load_dotenv(path)
        except SystemExit:
            pass


# ---- .env again, with the real environment

def test_a_nul_byte_in_the_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("HUNT_NUL", raising=False)
    path = tmp_path / ".env"
    path.write_bytes(b"HUNT_NUL=invented\x00secret\n")
    path.chmod(0o600)
    with pytest.raises(SystemExit) as e:
        load_dotenv(path)
    assert "line 1" in str(e.value.code) and "invented" not in str(e.value.code)


def test_init_where_a_file_is(cli, tmp_path):
    (tmp_path / "f").write_text("x")
    code, said = cli("init", "--dir", "f")
    assert code == 1 and "f" in said


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a folder the user can't write")
def test_init_in_a_folder_that_cannot_be_written(cli, tmp_path):
    (tmp_path / "ro").mkdir(mode=0o500)
    code, said = cli("init", "--dir", "ro")
    assert code == 1 and "ro" in said


# ---- with calls recorded

def _calls(path):
    from trioditis_metrics.db import MetricsDB
    db = MetricsDB(path)
    db.record({"route": "quick", "model": "small", "local": True, "status": 200, "cost": 0.0, "client": "漢",
               "session_fp": "f" * 64, "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    db.close()


@pytest.mark.parametrize("flag", ["--since", "--until"])
@pytest.mark.parametrize("when", ["99999999999999999999d", "99999999d", "0001-01-01", "9999-12-31", "0d", "", "١d"])
@pytest.mark.parametrize("plan", [[], ["--plan"]], ids=["calls", "plan"])
def test_usage_with_an_extreme_time(cli, flag, when, plan):
    code, said = cli("usage", *plan, flag, when)
    assert code in (0, 2), said


def test_a_date_past_the_end_of_the_clock_is_refused_in_words(cli, monkeypatch):
    """Windows' clock ends in the year 3000."""
    def mktime(_):
        raise OverflowError("mktime argument out of range")
    monkeypatch.setattr(time, "mktime", mktime)
    code, said = cli("usage", "--until", "9999-12-31")
    assert code == 2 and "9999-12-31" in said and "too far" in said and "Traceback" not in said


@pytest.mark.parametrize("when", ["99999999999999999999d", "9999999d", "1" + "0" * 400 + "w"],
                         ids=["1e20d", "9999999d", "400-digits"])
def test_usage_since_longer_ago_than_the_clock_goes(cli, when):
    _calls(Path("m.db"))
    code, said = cli("usage", "--db", "m.db", "--since", when)
    assert code == 0 and "quick" not in said and "small" in said, said


@pytest.mark.parametrize("argv", [["watch", "--log", ".", "--no-follow"], ["watch", "--log", "."]])
def test_watch_of_a_folder(cli, argv):
    cli("init")
    code, said = cli(*argv)
    assert code == 1 and "can't read" in said


def test_prices_import_onto_a_folder(cli, tmp_path):
    cli("init")
    (tmp_path / "facts.json").write_text("{}")
    code, said = cli("prices", "import", "facts.json", "--prices", ".")
    assert code == 2, said


# ---- a console that cannot show every character (Windows, output sent to a file)

@pytest.mark.parametrize("argv", [["usage", "--db", "漢.db"], ["init", "--dir", "漢"]])
def test_a_path_the_console_cannot_show(cli, monkeypatch, argv):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    assert cli(*argv)[0] == 0


def test_usage_of_a_client_the_console_cannot_show(cli, monkeypatch):
    _calls(Path("m.db"))
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert cli("usage", "--db", "m.db", "--by", "client")[0] == 0
    sys.stdout.flush()
    assert b"\\u6f22" in raw.getvalue()


def test_an_empty_session_is_not_every_session(cli):
    _calls(Path("m.db"))
    code, said = cli("usage", "--db", "m.db", "--session", "")
    assert code == 2 and "--session" in said, said


@pytest.mark.parametrize("days", ["0", "-5", "99999999999999999999"])
def test_refit_with_an_odd_window(cli, days):
    cli("init")
    code, said = cli("refit", "--dry-run", "--days", days)
    assert code in (0, 1, 2), said


@pytest.mark.parametrize("days", ["0", "-5", "99999999999999999999"])
def test_refit_window_over_recorded_calls(cli, days):
    cli("init")
    _calls(Path("m.db"))
    code, said = cli("refit", "--dry-run", "--db", "m.db", "--days", days)
    assert code == (0 if int(days) > 0 else 2), said


# ---- serve

def test_serve_says_where_calls_are_recorded(cli, monkeypatch):
    cli("init")
    monkeypatch.setattr("trioditis.migrate.at_start", lambda: None)
    monkeypatch.setattr("trioditis.app.create_app", lambda *a, **kw: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    monkeypatch.setattr("trioditis.__main__._store_lines", lambda: ["calls are recorded in an invented store"])
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: None)
    assert "invented store" in cli("serve")[1]


def test_serve_stops_on_a_store_it_cannot_reach(cli, monkeypatch):
    from trioditis_metrics.postgres import StoreError

    def unreachable():
        raise StoreError("invented: no database")

    cli("init")
    monkeypatch.setattr("trioditis.migrate.at_start", lambda: None)
    monkeypatch.setattr("trioditis.app.create_app", lambda *a, **kw: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    monkeypatch.setattr("trioditis.__main__._store_lines", unreachable)
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: None)
    code, said = cli("serve")
    assert code == 1 and "invented: no database" in said


# ---- a reader that goes away, and Ctrl+C

def test_ctrl_c_in_check_is_not_a_traceback(cli, monkeypatch):
    cli("init")

    def stop(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr("trioditis.localcheck.local_states", stop)
    try:
        code = cli("check")[0]
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C left as a traceback")
    assert code == 130


# ---- a reader that goes away

@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports a closed pipe as OSError 22, not handled")
def test_a_closed_pipe_is_not_a_traceback(tmp_path):
    env_ = {**os.environ, "TRIODITIS_HOME": str(tmp_path / "data"), "TRIODITIS_ENV_FILE": str(tmp_path / "no.env"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env_.pop("TRIODITIS_DATABASE_URL", None)
    p = subprocess.Popen([sys.executable, "-m", "trioditis", "usage", "--db", str(tmp_path / "none.db")],
                         cwd=tmp_path, env=env_, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdout.close()  # `| head` that has read enough
    err = p.stderr.read().decode()
    p.wait(timeout=60)
    p.stderr.close()
    assert "Traceback" not in err and "BrokenPipeError" not in err, err


# ---- TRIODITIS_* overrides

@pytest.mark.parametrize("name, value, argv, code, words", [
    ("PORT", "abc", ["serve"], 2, "TRIODITIS_PORT"),
    ("PORT", "70000", ["serve"], 2, "TRIODITIS_PORT"),
    ("PORT", "abc", ["usage", "--db", "none.db"], 0, "no calls"),
    ("HOST", "0.0.0.0", ["serve"], 1, "TRIODITIS_API_KEY"),
    ("CONFIG", "漢.yaml", ["check"], 1, "漢.yaml"),
    ("CONFIG", "", ["check"], 1, "config.yaml"),
])
def test_an_override_from_the_environment(cli, name, value, argv, code, words):
    if name != "CONFIG":
        cli("init")
    os.environ["TRIODITIS_" + name] = value
    got, said = cli(*argv)
    assert got == code and words in said, said
