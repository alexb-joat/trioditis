# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Command line edge inputs: every command ends with a documented exit code and a message, never a traceback."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trioditis import asyncrun
from trioditis.__main__ import main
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
