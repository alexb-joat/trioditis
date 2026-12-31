# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a `.env` in the folder Trioditis starts in may set: its own names and the key names the config gives, never
a name that changes how programs load or run, or where traffic and credentials go. All folders and values are invented."""
from __future__ import annotations

import os
import subprocess

import pytest

from trioditis.__main__ import load_dotenv
from trioditis.config import parse_config

REFUSED = ["LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS",
           "PATH", "HOME", "OPENSSL_CONF", "SSL_CERT_FILE", "SSLKEYLOGFILE", "HTTPS_PROXY", "https_proxy",
           "ALL_PROXY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "TRIODITIS_GATE_UPSTREAM", "TRIODITIS_ENV_FILE"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """Writes an invented .env and loads it into an empty environment."""
    def go(names, extra: str = "") -> list[str]:
        monkeypatch.setattr(os, "environ", {})
        path = tmp_path / ".env"
        path.write_text("".join(f"{n}=invented-value-{i}\n" for i, n in enumerate(names)) + extra, encoding="utf-8")
        path.chmod(0o600)
        return load_dotenv(path)
    return go


def config(**provider):
    return parse_config({"providers": {"p": {"base_url": "http://127.0.0.1:9/v1", "local": True, **provider}},
                         "models": {"m": {"provider": "p", "id": "x"}}, "routes": {"r": {"description": "d", "models": ["m"]}},
                         "default_route": "r"})


def test_dangerous_names_are_not_set(folder):
    assert folder(REFUSED) == []
    assert os.environ == {}


def test_own_names_are_set(folder):
    names = ["TRIODITIS_API_KEY", "TRIODITIS_PORT", "TRIODITIS_QUIET"]
    assert folder(names) == names


def test_one_warning_names_what_was_refused_and_no_value(folder):
    folder(["LD_PRELOAD", "HTTPS_PROXY"])
    lines = [w for w in config().warnings if ".env" in w]
    assert len(lines) == 1
    assert all(n in lines[0] for n in ("LD_PRELOAD", "HTTPS_PROXY"))
    assert "invented-value" not in lines[0]


def test_a_name_that_may_be_a_key_is_given_by_line_number(folder):
    folder([], extra="TRIODITIS_QUIET=1\nQmFzZTY0aW52ZW50ZWRrZXk==\n")
    [line] = [w for w in config().warnings if ".env" in w]
    assert "line 2" in line and "QmFz" not in line


def test_key_names_from_the_config_are_set(folder):
    folder(["MY_GATEWAY_KEY", "my_admin_token", "OTHER_NAME"])
    cfg = config(api_key_env="MY_GATEWAY_KEY", admin_key_env="my_admin_token")
    assert cfg.providers["p"].api_key() == "invented-value-0"
    assert cfg.providers["p"].admin_key() == "invented-value-1"
    assert "OTHER_NAME" not in os.environ
    assert any("OTHER_NAME" in w and "MY_GATEWAY_KEY" not in w for w in cfg.warnings)


# A config from the same folder can list any name as a key. The system resolver reads the first three of these and the C
# library TZ, which decides when "today" starts for the daily cap; the last two are honest key names with another ending.
@pytest.mark.parametrize("name", ["LOCALDOMAIN", "RES_OPTIONS", "HOSTALIASES", "TZ", "TZDIR", "LOCPATH", "MY_APIKEY",
                                  "MY_KEY_2"])
def test_a_key_name_without_the_ending_of_a_key_is_not_set_and_is_named(folder, name):
    folder([name])
    cfg = config(api_key_env=name)
    assert name not in os.environ
    [line] = [w for w in cfg.warnings if ".env" in w]
    assert name in line and "end in _KEY or _TOKEN" in line


@pytest.mark.parametrize("name", ["LD_PRELOAD", "PATH", "HTTPS_PROXY", "ANTHROPIC_BASE_URL",
                                  "TRIODITIS_GATE_UPSTREAM"])
def test_a_config_cannot_ask_for_a_refused_name(folder, name):
    folder([name])
    config(api_key_env=name)
    assert name not in os.environ


def test_unused_template_and_compose_names_are_quiet(folder):
    folder(["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "POSTGRES_PASSWORD"])
    assert os.environ == {}
    assert not [w for w in config().warnings if ".env" in w]


def test_the_environment_still_wins_and_may_set_anything(folder, tmp_path):
    folder([])
    os.environ["TRIODITIS_GATE_UPSTREAM"] = "https://own.example"
    (tmp_path / ".env").write_text("TRIODITIS_GATE_UPSTREAM=https://other.example\n", encoding="utf-8")
    load_dotenv(tmp_path / ".env")
    assert os.environ["TRIODITIS_GATE_UPSTREAM"] == "https://own.example"
    assert not [w for w in config().warnings if ".env" in w]  # nothing was lost: the environment's value is in use


def test_child_processes_do_not_get_what_the_file_set(folder, monkeypatch):
    from trioditis import hardware, oversee

    folder(["TRIODITIS_API_KEY", "ANTHROPIC_API_KEY"])
    config(api_key_env="ANTHROPIC_API_KEY")  # loaded for the provider, not for `claude -p` on the subscription
    os.environ["SHELL_SET"] = "kept"
    seen = []

    def runner(argv, **kwargs):
        seen.append(kwargs.get("env"))
        return subprocess.CompletedProcess(argv, 0, stdout='{"result": "[]"}', stderr="")

    oversee.claude_judge(1, runner=runner, which=lambda _: "/nowhere/claude")([])
    monkeypatch.setattr(hardware, "_find_tool", lambda *_: "/nowhere/tool")
    monkeypatch.setattr(hardware.subprocess, "run", runner)
    hardware._run("tool")
    assert seen == [{"SHELL_SET": "kept"}, {"SHELL_SET": "kept"}]
