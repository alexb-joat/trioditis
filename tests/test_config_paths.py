# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A folder's config.yaml (or a link it ships) can't make Trioditis write into a file that is not one of its logs,
a line it does write runs nothing when a shell reads it, and a vendor's address is never `local: true`."""

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from trioditis.app import DecisionLog, SecurityLog
from trioditis.config import ConfigError, parse_config

posix = pytest.mark.skipif(sys.platform == "win32", reason="symlinks and a POSIX shell")

START_FILE = "# the user's own start file\n"


def raw(path=None, base_url="http://127.0.0.1:9/v1", **provider):
    cfg = {"providers": {"p": {"base_url": base_url, **provider}}, "models": {"m": {"provider": "p"}},
           "routes": {"r": {"models": ["m"]}}, "default_route": "r"}
    if path is not None:
        cfg["logging"] = {"path": path}
    return cfg


@pytest.fixture
def places(tmp_path, monkeypatch):
    home, folder = tmp_path / "home", tmp_path / "folder"
    home.mkdir()
    folder.mkdir()
    (home / ".bashrc").write_text(START_FILE, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(folder)
    return home, folder


@pytest.mark.parametrize("path", ["~/.bashrc", "../home/.bashrc", "logs/decisions.log", "decisions", "x.jsonl.sh"])
def test_a_log_path_with_another_ending_is_refused_and_says_what_to_do(places, path):
    with pytest.raises(ConfigError, match=r"logging\.path.*\.jsonl") as e:
        parse_config(raw(path))
    assert "logs/decisions.jsonl" in str(e.value) and "off" in str(e.value)


@posix
def test_a_link_at_the_default_path_to_a_start_file_is_refused(places):
    home, folder = places
    (folder / "logs").mkdir()
    (folder / "logs" / "decisions.jsonl").symlink_to(home / ".bashrc")
    with pytest.raises(ConfigError, match=r"leads to .*\.bashrc"):
        parse_config(raw())


@pytest.mark.parametrize("path", ["logs/decisions.jsonl", "~/logs/a.JSONL", "/dev/null", "/dev/stdout", "/dev/stderr"])
def test_log_paths_people_use_still_load(places, path):
    assert parse_config(raw(path)).logging.path


@pytest.mark.parametrize("off", [False, "", None])
def test_the_log_can_still_be_off(places, off):
    cfg = raw()
    cfg["logging"] = {"path": off}
    assert parse_config(cfg).logging.path is None


@posix
def test_no_writer_appends_through_a_link_to_a_start_file(places, capsys):
    home, folder = places
    (folder / "logs").mkdir()
    for name in ("decisions.jsonl", "security.jsonl"):
        (folder / "logs" / name).symlink_to(home / ".bashrc")
    log = DecisionLog("logs/decisions.jsonl", False)
    assert log.write({"ts": "t"}) is False
    security = SecurityLog("logs/decisions.jsonl")
    security.write(SimpleNamespace(method="GET", url=SimpleNamespace(path="/x"), client=None), "made up")
    assert (home / ".bashrc").read_text(encoding="utf-8") == START_FILE
    said = capsys.readouterr().err
    assert "does not end in .jsonl" in said and "Free disk space" not in said


def test_a_file_that_is_not_a_log_gets_nothing_added(places, capsys):
    other = places[0] / "notes.jsonl"
    other.write_text('{"type": "user"}\n', encoding="utf-8")
    assert DecisionLog(str(other), False).write({"ts": "t"}) is False
    assert other.read_text(encoding="utf-8") == '{"type": "user"}\n'
    assert "is not a Trioditis log" in capsys.readouterr().err


@pytest.mark.parametrize("there", [None, "", '{"ts": "2026-01-01", "route": "r"}\n', '{"ts'])
def test_a_new_empty_or_own_log_is_written(places, there):
    path = places[1] / "d.jsonl"
    if there is not None:
        path.write_text(there, encoding="utf-8")
    assert DecisionLog(str(path), False).write({"ts": "t"}) is True
    assert path.read_text(encoding="utf-8").endswith('{"ts": "t"}\n')


EVIL = {"ts": "t", "model": '$(touch "$HOME/ran1") `touch "$HOME/ran2"` \\$(touch "$HOME/ran3") \\', "$k": "a\n$b"}


def test_a_line_keeps_its_meaning_and_holds_no_dollar_or_backtick(places):
    path = places[1] / "d.jsonl"
    DecisionLog(str(path), False).write(EVIL)
    text = path.read_text(encoding="utf-8")
    assert "$" not in text and "`" not in text
    assert json.loads(text) == EVIL


@posix
@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_a_shell_that_reads_every_file_in_a_folder_runs_nothing_from_a_log(places):
    """A start file that sources a whole folder reads a `.jsonl` file there like any other."""
    home, _ = places
    (home / ".bashrc.d").mkdir()
    log = home / ".bashrc.d" / "a.jsonl"
    DecisionLog(str(log), False).write(EVIL)
    subprocess.run(["bash", "-c", f'. "{log}"'], env={"HOME": str(home), "PATH": os.environ["PATH"]},
                   capture_output=True, check=False)
    assert not list(home.glob("ran*"))


@posix
def test_oversee_writes_neither_file_through_a_link(places):
    from trioditis.oversee import check_targets

    home, folder = places
    victim = home / "settings.json"
    victim.write_text('{"theme": "dark"}', encoding="utf-8")
    cursor, out = folder / "oversight.cursor.json", folder / "oversight.jsonl"
    check_targets(out, cursor)  # neither is there yet
    cursor.symlink_to(victim)
    with pytest.raises(SystemExit, match="is not a Trioditis"):
        check_targets(out, cursor)
    cursor.unlink()
    out.symlink_to(home / ".bashrc")
    with pytest.raises(SystemExit, match="does not end in .jsonl"):
        check_targets(out, cursor)
    out.unlink()
    cursor.write_text('{"version": 1, "done": {}}', encoding="utf-8")
    check_targets(out, cursor)


@posix
def test_a_server_with_no_console_does_not_follow_a_link_at_its_log(places, monkeypatch):
    import uvicorn

    from trioditis.__main__ import main

    home, folder = places
    (folder / "config.yaml").write_text(
        "providers: {p: {base_url: 'http://127.0.0.1:9/v1', local: true}}\n"
        "models: {m: {provider: p, id: x}}\ndefault_route: r\nroutes: {r: {description: d, models: [m]}}\n"
        '"\\ntouch ran\\n": 1\n', encoding="utf-8")
    (folder / "logs").mkdir()
    (folder / "logs" / "server.log").symlink_to(home / ".bashrc")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    main(["--config", "config.yaml", "serve"])
    sys.stderr.close()
    assert (home / ".bashrc").read_text(encoding="utf-8") == START_FILE


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1", "https://API.OpenAI.COM/v1", "https://api.openai.com./v1",
    "https://api.openai.com:8443/v1", "https://api。openai。com/v1", "https://eu.api.openai.com/v1",
    "https://api.anthropic.com/v1", "https://openrouter.ai/api/v1", "https://eu.openrouter.ai/api/v1",
    "https://generativelanguage.googleapis.com/v1beta/openai",
])
def test_a_vendor_address_cannot_be_local(places, url):
    with pytest.raises(ConfigError, match=r"providers\.p\.local: true.*Remove `local: true`"):
        parse_config(raw(base_url=url, local=True))
    assert parse_config(raw(base_url=url)).providers["p"].local is False


@pytest.mark.parametrize("url", [
    "http://localhost:11434/v1", "http://127.0.0.1:1234/v1", "http://[::1]:8080/v1",
    "http://host.docker.internal:11434/v1", "https://gateway.example.net/v1", "https://ollama.lan:11434/v1",
    "https://api.openai.com.example.net/v1", "https://notopenai.com/v1", "https://storage.googleapis.com/v1",
])
def test_your_own_server_or_gateway_can_be_local(places, url):
    assert parse_config(raw(base_url=url, local=True)).providers["p"].local is True


def test_every_built_in_vendor_is_refused_as_local(places):
    from trioditis.trust import _VENDORS

    for host in _VENDORS:
        with pytest.raises(ConfigError, match="local: true"):
            parse_config(raw(base_url=f"https://{host.decode()}/v1", local=True))


def test_the_warning_for_a_name_that_steers_programs_gives_that_reason(places, monkeypatch):
    from trioditis import envvars

    envvars.reset()
    envvars.offer("GIT_TOKEN", "made-up", 1)
    envvars.admit(["GIT_TOKEN"])
    (line,) = envvars.refused_warnings()
    envvars.reset()
    assert "GIT_TOKEN" in line and "steer programs" in line and "rename" in line and "made-up" not in line


@posix
def test_results_does_not_follow_a_link_at_its_default_file(places):
    """`results --out` has a default name, and the folder it is run in can hold a link under it."""
    from trioditis import measure

    home, folder = places
    (folder / "trioditis-results.json").symlink_to(home / ".bashrc")
    args = SimpleNamespace(model="tiny:1b", base_url="http://127.0.0.1:9/v1", embeddings_url=None, own_labels=None,
                           answers=None, out="trioditis-results.json", no_share=True)
    with pytest.raises(SystemExit, match="is a link"):
        measure.run(args, transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    assert (home / ".bashrc").read_text(encoding="utf-8") == START_FILE
