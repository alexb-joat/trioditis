# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""How .env lines are read: notes and `export` as in python-dotenv and Docker Compose, and a line that is skipped is said aloud
by its number, never by its text, which may be a key."""
from __future__ import annotations

import os

import pytest

from trioditis import envvars
from trioditis.__main__ import load_dotenv


@pytest.fixture
def read(tmp_path, monkeypatch):
    """({name: value} set from the text, what was printed)"""
    def go(text: str, capsys) -> tuple[dict[str, str], str]:
        monkeypatch.setattr(os, "environ", {"ALREADY_SET": "kept"})
        path = tmp_path / ".env"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        load_dotenv(path)
        envvars.admit(list(envvars._held))  # as if the config named them all as keys; test_dotenv_names.py has the rest
        return {k: v for k, v in os.environ.items() if k != "ALREADY_SET"}, "".join(capsys.readouterr())
    return go


@pytest.mark.parametrize("line, value", [
    ("MY_KEY=abc # mine", "abc"),
    ("MY_KEY=abc\t# mine", "abc"),
    ('MY_KEY="abc" # mine', "abc"),
    ("MY_KEY='abc'   # it's mine", "abc"),
    ('MY_KEY="abc" # the "new" one"', "abc"),
    ("export MY_KEY=abc", "abc"),
    ("  export   MY_KEY = abc # mine", "abc"),
    # what must stay as it was
    ("MY_KEY=abc", "abc"),
    ("MY_KEY=abc#def", "abc#def"),
    ("MY_KEY=#abc", "#abc"),
    ("MY_KEY= #abc", "#abc"),
    ('MY_KEY="abc # def"', "abc # def"),
    ("MY_KEY='abc # def'", "abc # def"),
    ('MY_KEY="ab"cd"', 'ab"cd'),
    ("MY_KEY=a=b=c", "a=b=c"),
    ("MY_KEY=two words", "two words"),
    ("MY_KEY='", "'"),
    ("MY_KEY=postgresql://u:p@h:5432/d?x=1#frag", "postgresql://u:p@h:5432/d?x=1#frag"),
])
def test_a_value_is_read_as_other_tools_read_it(read, capsys, line, value):
    assert read(line + "\n", capsys)[0] == {"MY_KEY": value}


def test_a_name_in_small_letters_is_read(read, capsys):
    assert read("my_key=abc\n", capsys) == ({"my_key": "abc"}, "")


@pytest.mark.parametrize("line", ["MY_KEY=", "MY_KEY=''", "MY_KEY=   # to fill in", "MY_KEY= #", "# MY_KEY=abc", "", "ALREADY_SET=x # y"])
def test_nothing_is_set_and_nothing_is_said(read, capsys, line):
    assert read(line + "\n", capsys) == ({}, "")


@pytest.mark.parametrize("line", ["invented-secret", "MY KEY=invented-secret", "my-key=invented-secret", "=invented-secret",
                                  "export MY_KEY", "MY_KEY: invented-secret"])
def test_a_line_that_is_skipped_is_named_by_its_number_only(read, capsys, tmp_path, line):
    values, said = read(f"# first\nFINE_KEY=1\n{line}\n", capsys)
    assert values == {"FINE_KEY": "1"}
    assert "line 3 is skipped" in said and "NAME=value" in said
    said = said.replace(str(tmp_path), "")  # the message names the file, and a folder's own name may hold "key"
    assert "invented" not in said and "KEY" not in said.upper().replace("NAME=VALUE", "")


@pytest.mark.parametrize("line, value", [('MY_KEY="abc', '"abc'), ('MY_KEY="abc"def', '"abc"def'), ("MY_KEY='abc # x", "'abc # x")])
def test_a_quote_left_open_keeps_the_value_and_is_said(read, capsys, line, value):
    """Not dropped: without its TRIODITIS_API_KEY the router would answer everyone on this computer."""
    values, said = read(line + "\n", capsys)
    assert values == {"MY_KEY": value}
    assert "line 1" in said and "quote" in said and "abc" not in said
