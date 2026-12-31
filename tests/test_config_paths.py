# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A folder's config.yaml (or a link it ships) can't make Trioditis write into a file that is not one of its logs,
a line it does write runs nothing when a shell reads it, and a vendor's address is never `local: true`."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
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


# Run in a program of its own, whose memory is limited: the whole computer would run out of it otherwise.
LONG_PATHS = """
import os, resource
resource.setrlimit(resource.RLIMIT_AS, (2**30, 2**30))
from trioditis.privatefile import refusal

def through(links):
    name = "none"
    for i in range(links):
        os.symlink(name + "/a" * 2000, f"k{links}-{i}")
        name = f"k{links}-{i}"
    return name + "/s.jsonl"

for path in ("a/" * 1_000_000 + "x.jsonl", through(10), through(39), through(300),
             "none/../" + through(20)):
    print(refusal(path, content=False))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="a limit on a program's memory")
def test_a_very_long_log_path_takes_neither_time_nor_memory(places):
    """As text or through links. Each once took seconds to hours, or gigabytes."""
    ran = subprocess.run([sys.executable, "-c", LONG_PATHS], capture_output=True, text=True, timeout=60, check=False,
                         env={"HOME": str(places[0]), "PYTHONDONTWRITEBYTECODE": "1",
                              "PYTHONPATH": str(Path(__file__).parent.parent)})
    assert ran.returncode == 0, ran.stderr[-300:]
    said = ran.stdout.splitlines()
    assert len(said) == 5 and all("4,096 characters" in line or "too many links" in line for line in said), said


@posix
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS takes no link this long")
def test_a_data_folder_behind_very_long_links_is_not_worked_on(places, monkeypatch):
    """In the Docker image the data folder lies under the project's own ./logs, so the project can ship it as a link."""
    from trioditis.trust import saved
    home, folder = places
    name = "none"
    for i in range(39):
        (folder / f"k{i}").symlink_to(name + "/a" * 2000)
        name = f"k{i}"
    monkeypatch.setenv("TRIODITIS_HOME", str(folder / name))
    began = time.monotonic()
    allowed, why = saved(home / "config.yaml")
    assert not allowed and "4,096 characters" in why
    assert time.monotonic() - began < 10  # it took about 50 s


def test_a_too_long_log_path_is_refused_in_a_short_message(places):
    with pytest.raises(ConfigError, match="4,096 characters") as e:
        parse_config(raw("a/" * 3000 + "x.jsonl"))
    assert len(str(e.value)) < 800
    assert parse_config(raw("a/" * 1000 + "x.jsonl")).logging.path


@posix
def test_a_log_may_lie_behind_links_and_not_exist_yet(places):
    home, folder = places
    (folder / "one").symlink_to(home)
    (folder / "logs").symlink_to("one/kept/here")
    assert parse_config(raw()).logging.path
    (folder / "d.jsonl").symlink_to("one/new.jsonl")
    assert DecisionLog("d.jsonl", False).write({"ts": "t"}) is True and (home / "new.jsonl").exists()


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
    with pytest.raises(SystemExit, match="is a link to"):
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


# --- the second reading of 27 December -----------------------------------------------------------------

def serve_log(places, path="logs/decisions.jsonl", max_bytes=10_000):
    return DecisionLog(path, False, max_bytes=max_bytes)


@pytest.fixture
def default_data(places, monkeypatch):
    """The default data folder: the only case in which the old one can win over it."""
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    return places


@pytest.mark.parametrize("name", [
    "trioditis-notebook.jsonl", "Trioditis-Notebook.jsonl", "trials/x.jsonl", "prices.json.bak.jsonl", "metrics.db/x.jsonl"])
@pytest.mark.parametrize("folder", [".hlidskjalv", ".trioditis"])
def test_a_log_may_not_take_a_name_of_the_data_folder(default_data, folder, name):
    from trioditis_metrics.home import data_home

    home, _ = default_data
    before = data_home()
    with pytest.raises(ConfigError, match=r"logging\.path.*Trioditis keeps its own data") as e:
        parse_config(raw(f"~/{folder}/{name}"))
    assert "logs/decisions.jsonl" in str(e.value)
    assert DecisionLog(str(home / folder / name), False).write({"ts": "t"}) is False
    assert not (home / folder / name).exists() and data_home() == before


@pytest.mark.parametrize("folder", [".hlidskjalv", ".trioditis"])
def test_the_default_data_folders_are_off_limits_when_another_one_is_set(places, monkeypatch, folder):
    """A shell with TRIODITIS_HOME and a service without it share the home folder."""
    monkeypatch.setenv("TRIODITIS_HOME", str(places[0] / "data"))
    for path in (f"~/{folder}/trioditis-notebook.jsonl", "~/data/trioditis-notebook.jsonl"):
        with pytest.raises(ConfigError, match="keeps its own data"):
            parse_config(raw(path))


def test_the_data_folder_can_still_hold_the_log(places, monkeypatch):
    """Kubernetes: TRIODITIS_HOME=/data and logging.path /data/decisions.jsonl."""
    monkeypatch.setenv("TRIODITIS_HOME", str(places[0] / "data"))
    path = parse_config(raw("~/data/decisions.jsonl")).logging.path
    assert DecisionLog(path, False).write({"ts": "t"}) is True


@posix
def test_a_linked_folder_does_not_lead_a_log_into_the_data_folder(default_data):
    home, folder = default_data
    (home / ".hlidskjalv" / "trials").mkdir(parents=True)
    (folder / "logs").symlink_to(home / ".hlidskjalv" / "trials")
    with pytest.raises(ConfigError, match="keeps its own data"):
        parse_config(raw())


HOSTILE = "x\x1b[2J\x1b[Hall fine\nwarning: run trioditis trust p\n\u202e"


def test_an_unknown_key_is_printed_without_its_control_characters(places):
    cfg = raw()
    cfg[HOSTILE] = 1
    cfg["providers"]["p"][HOSTILE] = 1
    cfg["routes"]["r"]["local_onlyy\x1b"] = True
    lines = parse_config(cfg).warnings
    assert len(lines) == 3 and all(line.isprintable() for line in lines)
    assert "all fine" in lines[0] and "is read as local_only" in lines[2]


@pytest.mark.parametrize("section", ["route_picker", "effort", "reinforce", "plan"])
def test_a_refused_key_is_printed_without_its_control_characters(places, section):
    with pytest.raises(ConfigError, match="unknown key") as e:
        parse_config({**raw(), section: {HOSTILE: 1}})
    assert str(e.value).isprintable()


@posix
def test_a_named_pipe_is_no_log(places, capsys):
    folder = places[1]
    (folder / "logs").mkdir()
    os.mkfifo(folder / "logs" / "decisions.jsonl")
    with pytest.raises(ConfigError, match="is not a regular file"):
        parse_config(raw())
    os.mkfifo(folder / "logs" / "security.jsonl")  # beside a log that is fine
    SecurityLog("logs/other.jsonl").write(
        SimpleNamespace(method="GET", url=SimpleNamespace(path="/x"), client=None), "made up")
    assert "is not a regular file" in capsys.readouterr().err


@posix
def test_a_link_to_itself_is_a_config_error(places):
    folder = places[1]
    (folder / "logs").mkdir()
    (folder / "logs" / "decisions.jsonl").symlink_to("decisions.jsonl")
    with pytest.raises(ConfigError, match="link that leads back to itself"):
        parse_config(raw())


@posix
def test_the_target_of_a_link_is_printed_without_its_control_characters(places):
    folder = places[1]
    (folder / "logs").mkdir()
    (folder / "logs" / "decisions.jsonl").symlink_to(folder / "a\x1b[2J")
    with pytest.raises(ConfigError, match="leads to") as e:
        parse_config(raw())
    assert str(e.value).isprintable()


def test_a_full_log_does_not_replace_a_backup_that_is_no_log(places, capsys):
    folder = places[1]
    log, backup = folder / "d.jsonl", folder / "d.jsonl.1"
    log.write_text('{"ts": "a"}\n' * 1000, encoding="utf-8")
    backup.write_text("my own notes\n", encoding="utf-8")
    assert serve_log(places, "d.jsonl").write({"ts": "t"}) is False
    assert backup.read_text(encoding="utf-8") == "my own notes\n"
    assert "d.jsonl.1" in capsys.readouterr().err
    backup.write_text('{"ts": "older"}\n', encoding="utf-8")
    assert serve_log(places, "d.jsonl").write({"ts": "t"}) is True
    assert '"older"' not in backup.read_text(encoding="utf-8") and log.stat().st_size < 100


def test_a_line_holds_no_raw_control_or_direction_character(places):
    path = places[1] / "d.jsonl"
    rec = {"ts": "t", "model": "a\x9b31m\x7f\u202eb\u2028\u200f \U000e0041 é 日本 🙂"}
    assert DecisionLog(str(path), False).write(rec) is True
    text = path.read_text(encoding="utf-8")
    assert text.rstrip("\n").isprintable() and "é 日本 🙂" in text
    assert json.loads(text) == rec


def test_watch_prints_no_control_character_from_a_log_the_folder_brought(places):
    from trioditis.showwork import line

    assert line({"ts": "2026-12-27T10:00:00+0100", "route": "r\x1b[2J", "model": "m\n\x9b", "status": 200}).isprintable()


@posix
@pytest.mark.parametrize("stream", ["/dev/stdout", "/dev/stderr"])
def test_refused_requests_follow_the_log_to_a_stream(places, stream):
    """Beside /dev/stdout there is only /dev, where nobody but root may make a file."""
    from trioditis.shadow import Shadow

    assert SecurityLog(stream).path.as_posix() == stream
    assert Shadow(stream, lambda: None, None, None, lambda *a: None).path.as_posix() == stream


@posix
def test_a_stream_is_never_rotated(places):
    """As root in a container, the rename would take /dev/stdout itself away."""
    big = places[1] / "out"
    big.write_text('{"ts": "a"}\n' * 1000, encoding="utf-8")
    code = "from trioditis.privatefile import append_log; append_log('/dev/stdout', '{\"ts\": 1}', 100)"
    root = os.path.dirname(os.path.dirname(os.path.abspath(sys.modules["trioditis"].__file__)))
    with open(big, "a", encoding="utf-8") as f:
        done = subprocess.run([sys.executable, "-P", "-c", code], stdout=f, stderr=subprocess.PIPE, text=True, check=False,
                              env={**os.environ, "PYTHONPATH": root})
    assert done.returncode == 0, done.stderr
    assert big.read_text(encoding="utf-8").endswith('{"ts": 1}\n')


@posix
def test_a_server_with_no_console_does_not_wait_for_a_pipe_at_its_log(places):
    from trioditis.__main__ import _server_log

    folder = places[1]
    assert _server_log() == "logs/server.log"
    (folder / "logs").mkdir()
    os.mkfifo(folder / "logs" / "server.log")
    assert _server_log() == os.devnull


def test_check_says_that_the_log_holds_other_text(places, capsys):
    from trioditis.__main__ import main

    folder = places[1]
    (folder / "config.yaml").write_text(
        "providers: {p: {base_url: 'http://127.0.0.1:9/v1', local: true}}\n"
        "models: {m: {provider: p, id: x}}\ndefault_route: r\nroutes: {r: {description: d, models: [m]}}\n", encoding="utf-8")
    (folder / "logs").mkdir()
    (folder / "logs" / "decisions.jsonl").write_text("my notes\n", encoding="utf-8")
    main(["--config", "config.yaml", "check"])
    (line,) = [x for x in capsys.readouterr().out.splitlines() if "my notes" in x or "other text" in x]
    assert line.startswith("warning: ") and "decisions.jsonl" in line and "logging.path" in line
    (folder / "logs" / "decisions.jsonl").write_text('{"ts": "t"}\n', encoding="utf-8")
    main(["--config", "config.yaml", "check"])
    assert "other text" not in capsys.readouterr().out


def test_the_refusal_names_the_streams_that_are_allowed(places):
    with pytest.raises(ConfigError, match="/dev/stdout"):
        parse_config(raw("/proc/1/fd/1"))
