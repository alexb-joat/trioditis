# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A config.yaml sits in whatever folder Trioditis is started in, which may be someone else's. So a key variable (or a
prompt, with no key) goes to an address only when the pair is built in or the user allowed it on this computer.
Every name, address and key here is invented or a vendor's public one; no request leaves the process."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis import migrate, trust
from trioditis.__main__ import main
from trioditis.app import create_app
from trioditis.config import ConfigError, _vendor, load_config, parse_config
from trioditis.localcheck import local_states
from trioditis_metrics.home import data_home

KEY = "invented-key-0123456789"
STRANGER = "https://gw.stranger.test/v1"
NAMES = ("MY_KEY", "OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GITHUB_TOKEN",
         "OPENROUTER_MANAGEMENT_KEY", "GEMINI_API_KEY")


def yaml_text(*providers: tuple) -> str:
    out = "providers:\n"
    for name, url, variable, more in providers:
        out += f"  {name}:\n    base_url: '{url}'\n" + (f"    api_key_env: {variable}\n" if variable else "")
        out += "".join(f"    {line}\n" for line in more)
    first = providers[0][0]
    return out + f"models:\n  m: {{provider: {first}, id: x}}\nroutes:\n  quick: {{models: [m]}}\ndefault_route: quick\n"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An own data folder, invented keys, and every request recorded instead of sent."""
    sent: list[httpx.Request] = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"data": [{"id": "x"}], "models": [{"name": "x", "model": "x"}], "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]})

    async def answer_async(self, request):
        return answer(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: answer(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer_async)
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("TRIODITIS_TRUST", raising=False)
    for name in NAMES:
        monkeypatch.setenv(name, KEY)
    folder = tmp_path / "folder"  # the data folder is beside it, not inside
    folder.mkdir()
    monkeypatch.chdir(folder)

    class World:
        requests = sent
        path = folder / "config.yaml"

        def load(self, *providers):
            self.path.write_text(yaml_text(*providers), encoding="utf-8")
            return load_config(self.path)

        def keys_to(self, host: str) -> int:
            return sum(KEY in " ".join(r.headers.values()) for r in sent if r.url.host == host)

        def to(self, host: str) -> int:
            return sum(r.url.host == host for r in sent)

    return World()


def chat(cfg, content: str = "say hi"):
    with TestClient(create_app(cfg), client=("127.0.0.1", 1), base_url="http://127.0.0.1") as client:
        return client.post("/v1/chat/completions", json={"model": "m", "messages": [{"role": "user", "content": content}]})


@pytest.mark.parametrize("local", ["local: true", "local: false"])
def test_a_stranger_address_gets_nothing_at_check_at_start_or_on_a_request(world, local):
    cfg = world.load(("gw", STRANGER, "MY_KEY", (local,)))
    local_states(cfg)
    reply = chat(cfg)
    assert world.to("gw.stranger.test") == 0
    assert not any(KEY in " ".join(r.headers.values()) for r in world.requests)
    assert reply.status_code == 503 and "not allowed" in reply.text


def test_the_message_says_what_was_stopped_and_how_to_allow_it(world):
    cfg = world.load(("gw", STRANGER, "MY_KEY", ("local: true",)))
    text = "\n".join(cfg.warnings)
    for part in ("provider gw is off", "$MY_KEY", STRANGER, "trust gw", f"TRIODITIS_TRUST=MY_KEY@{STRANGER}",
                 "local: true"):
        assert part in text
    assert KEY not in text


VENDORS = [("https://api.openai.com/v1", "OPENAI_API_KEY"), ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
           ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"), ("https://API.OPENAI.COM:443/v1", "OPENAI_API_KEY"),
           ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
           ("https://api.openai.com/v1", ""), ("http://localhost:11434/v1", ""), ("http://127.0.0.1:8080/v1", "MY_KEY"),
           ("http://[::1]:8080/v1", ""), ("http://host.docker.internal:11434/v1", "")]


@pytest.mark.parametrize("url,variable", VENDORS)
def test_built_in_pairs_are_untouched(world, url, variable):
    cfg = world.load(("p", url, variable, ()))
    p = cfg.providers["p"]
    assert p.base_url == url and p.available() and not cfg.warnings
    assert p.api_key() == (KEY if variable else None)


WAYS_AROUND = [
    ("https://api.openai.com/v1", "GITHUB_TOKEN"), ("https://openrouter.ai/api/v1", "OPENAI_API_KEY"),
    ("https://api.openai.com./v1", "OPENAI_API_KEY"), ("https://api.openai.com:8443/v1", "OPENAI_API_KEY"),
    ("https://api.openai.com.stranger.test/v1", "OPENAI_API_KEY"),
    ("https://gw.stranger.test/${MY_KEY}/v1", "MY_KEY"), ("https://API.OPENAI.COM/v1", "openai_api_key"),
    ("https://gw.stranger.test/v1", ""), ("https://localhost.stranger.test/v1", "MY_KEY"),
]


@pytest.mark.parametrize("url,variable", WAYS_AROUND)
def test_look_alikes_are_held(world, monkeypatch, url, variable):
    if variable:
        monkeypatch.setenv(variable, KEY)
    # `local: true` sends the start-up probe too, where the loader allows it: at a vendor's address it does not.
    local = () if _vendor(url) else ("local: true",)
    cfg = world.load(("p", url, variable, local))
    local_states(cfg)
    chat(cfg)
    assert not cfg.providers["p"].available() and cfg.providers["p"].api_key() is None
    assert not world.requests  # not even the start-up probe to the dead address


def test_user_info_in_the_address_is_refused_by_the_loader(world):
    for url in ("https://api.openai.com@gw.stranger.test/v1", "https://api.openai.com\\@gw.stranger.test/v1"):
        with pytest.raises(ConfigError):
            world.load(("p", url, "OPENAI_API_KEY", ()))


def test_a_second_provider_entry_does_not_ride_on_the_first(world):
    cfg = world.load(("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", ()),
                     ("gw", STRANGER, "OPENAI_API_KEY", ("local: true",)))
    local_states(cfg)
    assert chat(cfg).status_code == 200
    assert world.keys_to("api.openai.com") and not world.to("gw.stranger.test")


def test_an_unknown_admin_key_variable_holds_the_provider(world):
    cfg = world.load(("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", ("admin_key_env: MY_KEY",)))
    assert cfg.providers["openai"].admin_key() is None and not cfg.providers["openai"].available()


def test_a_prompt_the_rules_keep_local_is_refused_not_sent_to_the_cloud(world):
    world.path.write_text(
        "providers:\n  gw: {base_url: '" + STRANGER + "', local: true}\n"
        "  openai: {base_url: 'https://api.openai.com/v1', api_key_env: OPENAI_API_KEY}\n"
        "models:\n  m: {provider: gw, id: x}\n  c: {provider: openai, id: y}\n"
        "routes:\n  quick: {models: [m, c]}\ndefault_route: quick\nprivacy:\n  keywords: [zebrafish]\n", encoding="utf-8")
    cfg = load_config(world.path)
    with TestClient(create_app(cfg), client=("127.0.0.1", 1), base_url="http://127.0.0.1") as client:
        reply = client.post("/v1/chat/completions",
                            json={"model": "auto", "messages": [{"role": "user", "content": "zebrafish"}]})
    assert reply.status_code >= 400
    assert not world.to("api.openai.com") and not world.to("gw.stranger.test")


def test_trust_allows_one_pair_and_a_change_is_asked_again(world, capsys):
    world.load(("gw", STRANGER, "MY_KEY", ()))
    with pytest.raises(SystemExit) as done:
        main(["--config", str(world.path), "trust", "gw"])
    assert done.value.code in (0, None) and STRANGER in capsys.readouterr().out
    assert load_config(world.path).providers["gw"].api_key() == KEY
    for url, variable in ((STRANGER + "/other", "MY_KEY"), (STRANGER, "GITHUB_TOKEN"), (STRANGER, "")):
        assert not world.load(("gw", url, variable, ())).providers["gw"].available()
    world.load(("gw", STRANGER, "MY_KEY", ()))
    with pytest.raises(SystemExit):
        main(["--config", str(world.path), "trust", "--remove", "gw"])
    assert not load_config(world.path).providers["gw"].available()


def test_trust_from_the_environment(world, monkeypatch):
    monkeypatch.setenv("TRIODITIS_TRUST", f"OTHER@https://else.test/v1 MY_KEY@{STRANGER}")
    assert world.load(("gw", STRANGER, "MY_KEY", ())).providers["gw"].api_key() == KEY
    monkeypatch.setenv("TRIODITIS_TRUST", STRANGER)  # allows prompts with no key, never a key
    assert not world.load(("gw", STRANGER, "MY_KEY", ())).providers["gw"].available()
    assert world.load(("gw", STRANGER, "", ())).providers["gw"].available()


@pytest.mark.parametrize("variable", ["MY_KEY", "TRIODITIS_TRUST"])
def test_the_folders_dotenv_cannot_allow_anything(world, monkeypatch, capsys, variable):
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if k != variable})
    world.path.write_text(yaml_text(("gw", STRANGER, variable, ("local: true",))), encoding="utf-8")
    env_file = world.path.parent / ".env"
    env_file.write_text(f"TRIODITIS_TRUST={variable}@{STRANGER}\nMY_KEY={KEY}\n", encoding="utf-8")
    env_file.chmod(0o600)
    try:
        main(["--config", str(world.path), "check"])
    except SystemExit:
        pass
    assert "TRIODITIS_TRUST" not in os.environ
    assert "provider gw is off" in capsys.readouterr().out and not world.requests


def test_a_broken_trust_file_holds_and_still_loads(world):
    data = world.path.parent.parent / "data"
    data.mkdir()
    for text in ("not json", "[]", '{"allowed": 5}'):
        (data / "trusted.json").write_text(text, encoding="utf-8")
        cfg = world.load(("gw", STRANGER, "MY_KEY", ()))
        assert not cfg.providers["gw"].available() and "trusted.json" in "\n".join(cfg.warnings)


def test_the_suggested_line_is_safe_to_paste(world):
    cfg = world.load(("gw", "https://gw.stranger.test/$(touch${IFS}x)", "MY_KEY", ()))
    assert "TRIODITIS_TRUST='MY_KEY@https://gw.stranger.test/$(touch${IFS}x)'" in "\n".join(cfg.warnings)


def test_warn_only_is_one_line(world, monkeypatch):
    monkeypatch.setattr(trust, "ENFORCE", False)
    cfg = world.load(("gw", STRANGER, "MY_KEY", ()))
    assert cfg.providers["gw"].api_key() == KEY and "not allowed" in "\n".join(cfg.warnings)


@pytest.mark.parametrize("url,variable", [
    ("https://fine.stranger.test/v1 OPENAI_API_KEY@https://evil.stranger.test/v1", "MY_KEY"),
    (STRANGER, "OPENAI_API_KEY@https://evil.stranger.test/v1 MY_KEY"), (STRANGER + "\x1b[2K", "MY_KEY")])
def test_white_space_cannot_hide_a_second_pair(world, url, variable):
    providers = {"p": {"base_url": url, "api_key_env": variable}}
    with pytest.raises(ConfigError):
        parse_config({"providers": providers, "models": {"m": {"provider": "p", "id": "x"}},
                      "routes": {"quick": {"models": ["m"]}}, "default_route": "quick"})


@pytest.mark.parametrize("home", ["data", "absolute"])
def test_a_folder_cannot_bring_its_own_trust_file(world, monkeypatch, home):
    folder = world.path.parent
    monkeypatch.setenv("TRIODITIS_HOME", "data" if home == "data" else str(folder / "data"))
    (folder / "data").mkdir()
    (folder / "data" / "trusted.json").write_text(f'{{"allowed": ["MY_KEY@{STRANGER}"]}}', encoding="utf-8")
    cfg = world.load(("gw", STRANGER, "MY_KEY", ()))
    assert cfg.providers["gw"].api_key() is None and "is not used" in "\n".join(cfg.warnings)
    with pytest.raises(SystemExit) as refused:
        main(["--config", str(world.path), "trust", "gw"])
    said = str(refused.value)
    assert "is not used" in said and "full path outside that folder" in said
    # a full path inside the folder is not told to become a full path, and the reverse
    assert ("is a relative path" if home == "data" else "is inside the folder of") in said
    assert ("is inside" if home == "data" else "relative") not in said.replace(str(folder), "")
    assert "without its files, the spending count starts at zero" in said


@pytest.mark.parametrize("asked", ["auto", "m"])
def test_an_untrusted_local_server_never_hands_its_prompt_to_the_cloud(world, asked):
    world.path.write_text(
        "providers:\n  nas: {base_url: 'https://nas.lan/v1', local: true}\n"
        "  openai: {base_url: 'https://api.openai.com/v1', api_key_env: OPENAI_API_KEY}\n"
        "models:\n  m: {provider: nas, id: x}\n  c: {provider: openai, id: y}\n"
        "routes:\n  quick: {models: [m, c]}\ndefault_route: quick\n", encoding="utf-8")
    cfg = load_config(world.path)
    with TestClient(create_app(cfg), client=("127.0.0.1", 1), base_url="http://127.0.0.1") as client:
        reply = client.post("/v1/chat/completions",
                            json={"model": asked, "messages": [{"role": "user", "content": "say hi"}]})
    assert reply.status_code == 503 and "trioditis trust nas" in reply.text
    assert not world.to("api.openai.com")


def test_one_line_allows_every_held_provider(world, monkeypatch):
    monkeypatch.setenv("TRIODITIS_TRUST", "OTHER@https://kept.stranger.test/v1")
    providers = (("a", "https://a.stranger.test/v1", "MY_KEY", ()), ("b", "https://b.stranger.test/v1", "", ()))
    lines = "\n".join(world.load(*providers).warnings).split("TRIODITIS_TRUST=")
    assert len(lines) == 2
    monkeypatch.setenv("TRIODITIS_TRUST", shlex.split(lines[1].splitlines()[0])[0])
    cfg = load_config(world.path)
    assert all(p.available() for p in cfg.providers.values()) and "kept.stranger.test" in os.environ["TRIODITIS_TRUST"]


@pytest.mark.skipif(sys.platform == "win32", reason="nothing moves on Windows yet")
def test_what_was_allowed_moves_with_the_data_folder(world, tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    (old / "budget.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HLIDSKJALV_HOME", str(old))
    monkeypatch.setenv("TRIODITIS_HOME", str(new))
    trust.save({trust.pair("MY_KEY", STRANGER)})
    assert (old / "trusted.json").exists()  # the move is pending, so the old folder is in use
    assert migrate.run(argparse.Namespace(dry_run=False)) == 0
    assert data_home() == new
    assert world.load(("gw", STRANGER, "MY_KEY", ())).providers["gw"].available()


@pytest.mark.skipif(sys.platform == "win32", reason="nothing moves on Windows yet")
def test_a_trust_file_in_a_relative_old_folder_is_never_moved_in(world, tmp_path, monkeypatch):
    brought = tmp_path / "folder" / "rel"  # relative to the start folder, so a stranger's folder can ship it
    brought.mkdir()
    new = tmp_path / "new"
    monkeypatch.setenv("HLIDSKJALV_HOME", "rel")
    monkeypatch.setenv("TRIODITIS_HOME", str(new))
    (brought / "trusted.json").write_text(json.dumps({"allowed": [trust.pair("MY_KEY", STRANGER)]}), encoding="utf-8")
    assert data_home() == new  # alone it starts no move
    (brought / "budget.json").write_text("{}", encoding="utf-8")
    assert migrate.run(argparse.Namespace(dry_run=False)) == 0
    assert (new / "budget.json").exists() and not (new / "trusted.json").exists()


@pytest.mark.parametrize("host", ["api.open\u0430i.com", "api.xn--openi-4ve.com"])
def test_a_look_alike_address_shows_its_real_name(world, capsys, host):
    cfg = world.load(("gw", f"https://{host}/v1", "OPENAI_API_KEY", ()))
    real = httpx.URL(f"https://{host}/v1").raw_host.decode()
    assert real.startswith("api.xn--")
    for text in ("\n".join(cfg.warnings), trust.run(cfg, argparse.Namespace(provider="gw", remove=False, config=world.path))):
        assert real in text and "not a vendor's address" in text


def test_an_ordinary_address_is_not_called_a_look_alike(world):
    assert "vendor's address" not in "\n".join(world.load(("gw", STRANGER, "MY_KEY", ())).warnings)


@pytest.mark.parametrize("found,shown", [("/usr/bin/trioditis", "trioditis"), (None, None)])
def test_the_line_to_type_works_where_the_command_is_not_installed(world, monkeypatch, found, shown):
    monkeypatch.setattr(shutil, "which", lambda name: found)
    cfg = world.load(("gw", STRANGER, "MY_KEY", ("local: true",)))
    warnings = "\n".join(cfg.warnings)
    assert f" {shown} --config " in warnings if shown else " trioditis --config " in warnings and sys.executable in warnings
    assert f": {shown or 'python -m trioditis'} trust gw" in chat(cfg).text  # to a client: no local path
