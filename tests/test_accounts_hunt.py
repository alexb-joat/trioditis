# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bugs a hunt found in the account readings and in the errors that can hold a key (24 Dec 2026). The keys
are invented, and the only server is this test's own on 127.0.0.1: the HTTP client is the real one, because
its refusal of a header is what carried the key into the answer."""
import asyncio
import dataclasses
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import mkdtemp

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_passthrough_hunt2 import ToLocal
from tests.test_reinforce import AT, GATE_ROWS, WIN_PICKS, WIN_ROWS, WIN_SIMS, Picker, Sims, labels_file, ns, rcfg, watched
from tests.test_trioditis import BASE, _env, body, cfg, make_client, ok  # noqa: F401  (_env: the autouse fixture)
from trioditis import accounts, adopted, evalroutes, localcheck, reinforce
from trioditis.adopted import PICKER_SERVES, THRESHOLD
from trioditis.app import create_app
from trioditis.hardware import installed_models
from trioditis.oversee import JudgeError, ollama_judge
from trioditis.router import Embedder
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


KEY_USAGE = {"data": {"usage": 5, "limit": 20, "limit_remaining": 15}}
STRAY = {"newline": "\n", "carriage return": "\r", "space": " "}


@pytest.fixture
def upstream():
    """Every provider at once: `answers` maps a path to the JSON (or raw text) it answers with; else 404."""
    answers = {"/api/v1/key": KEY_USAGE}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            found = answers.get(self.path.partition("?")[0])
            raw = (found if isinstance(found, str) else json.dumps(found)).encode()
            self.send_response(404 if found is None else 200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    server.answers = answers
    yield server
    server.shutdown()
    server.server_close()


def read_accounts(upstream, providers) -> tuple[httpx.Response, str]:
    """(the answer of GET /v1/accounts, the text of accounts.json) for a router with these cloud providers."""
    tmp = Path(mkdtemp())
    metrics = MetricsDB(tmp / "metrics.db")
    config = cfg(providers={"local": {"base_url": "http://localhost:11434/v1", "local": True},
                            "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "UNSET_KEY_ENV"},
                            **providers})
    app = create_app(config, transport=ToLocal(upstream.server_port), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp / "prices.json"),
                     hardware_file=tmp / "hardware.json", accounts_file=tmp / "accounts.json")
    answer = TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False).get("/v1/accounts")
    saved = tmp / "accounts.json"
    return answer, saved.read_text(encoding="utf-8") if saved.exists() else ""


OPENROUTER = {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "HUNT_KEY"}
ANTHROPIC = {"base_url": "https://api.anthropic.com/v1", "api_key_env": "HUNT_KEY", "admin_key_env": "HUNT_ADMIN"}
OPENAI = {"base_url": "https://api.openai.com/v1", "api_key_env": "HUNT_KEY", "admin_key_env": "HUNT_ADMIN"}


# ------------------------------------------------------------------ a key with a stray character

@pytest.mark.parametrize("stray", STRAY.values(), ids=STRAY)
def test_a_provider_key_with_a_stray_character_is_named_and_never_shown(upstream, monkeypatch, stray):
    monkeypatch.setenv("HUNT_KEY", "sk-or-v1-INVENTED0000" + stray)
    answer, saved = read_accounts(upstream, {"openrouter": OPENROUTER})
    assert "INVENTED" not in answer.text and "INVENTED" not in saved
    for doc in (answer.json(), json.loads(saved)):
        error = doc["providers"]["openrouter"]["error"]
        assert "$HUNT_KEY" in error and "space" in error and "newline" in error


@pytest.mark.parametrize("stray", STRAY.values(), ids=STRAY)
@pytest.mark.parametrize("provider, where", [({**OPENROUTER, "admin_key_env": "HUNT_ADMIN"}, "note"),
                                             (ANTHROPIC, "error"), (OPENAI, "error")],
                         ids=["openrouter", "anthropic", "openai"])
def test_an_admin_key_with_a_stray_character_is_named_and_never_shown(upstream, monkeypatch, provider, where, stray):
    monkeypatch.setenv("HUNT_KEY", "sk-good")
    monkeypatch.setenv("HUNT_ADMIN", "sk-admin-INVENTED" + stray)
    answer, saved = read_accounts(upstream, {"p": provider})
    assert "INVENTED" not in answer.text and "INVENTED" not in saved
    for doc in (answer.json(), json.loads(saved)):
        assert "$HUNT_ADMIN" in doc["providers"]["p"][where]
        assert "HUNT_KEY" not in doc["providers"]["p"][where]  # the key to repair, not the other one


def test_a_key_with_a_letter_no_header_can_hold_names_its_variable(upstream, monkeypatch):
    monkeypatch.setenv("HUNT_KEY", "sk-or-v1-INVENT\u00c9D")
    answer, _ = read_accounts(upstream, {"openrouter": OPENROUTER})
    assert "$HUNT_KEY" in answer.json()["providers"]["openrouter"]["error"]


@pytest.mark.parametrize("stray", STRAY.values(), ids=STRAY)
@pytest.mark.parametrize("embeddings", [True, False], ids=["embeddings", "picker"])
def test_reinforce_run_names_a_local_servers_bad_key_and_never_shows_it(upstream, tmp_path, monkeypatch, capsys,
                                                                       embeddings, stray):
    monkeypatch.setenv("HUNT_KEY", "sk-local-INVENTED" + stray)
    config = rcfg(tmp_path, labels=labels_file(tmp_path, GATE_ROWS))
    # An address without /v1 is not Ollama's, so the key goes out with the first prompt.
    config.providers["local"] = type(config.providers["local"])(
        name="local", base_url=f"http://127.0.0.1:{upstream.server_port}/api", local=True, api_key_env="HUNT_KEY")
    if not embeddings:
        object.__setattr__(config, "embeddings", None)
    with pytest.raises(SystemExit) as stopped:
        reinforce.run(config, ns(dry_run=True))
    said = str(stopped.value) + "".join(capsys.readouterr())
    assert "INVENTED" not in said
    assert "$HUNT_KEY" in said and "newline" in said and "nothing was gated" in said
    assert "ollama serve" not in said  # the server is up: starting it repairs nothing


UNSENDABLE = {**STRAY, "letter": "\u00c9"}  # a letter failed earlier than the others: a 500, and a traceback in `check`


@pytest.mark.parametrize("stray", UNSENDABLE.values(), ids=UNSENDABLE)
def test_a_bad_key_is_named_in_the_chat_answer_and_shown_nowhere(upstream, tmp_path, monkeypatch, capfd, caplog, stray):
    monkeypatch.setenv("CLOUD_KEY", "sk-cloud-INVENTED" + stray)
    log = tmp_path / "decisions.jsonl"
    metrics = MetricsDB(tmp_path / "metrics.db")
    app = create_app(cfg(logging={"path": str(log)}), transport=ToLocal(upstream.server_port), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp_path / "prices.json"),
                     hardware_file=tmp_path / "hardware.json", accounts_file=tmp_path / "accounts.json")
    client = TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False)
    answer = client.post("/v1/chat/completions", json=body("hello", model="big"))
    assert answer.status_code == 502 and "big: bad_key" in answer.text
    assert "big: bad_key. The key in $CLOUD_KEY can't be sent" in answer.json()["error"]["message"]
    assert json.loads(log.read_text())["failed_attempts"] == [{"model": "big", "error": "bad_key"}]
    said = answer.text + log.read_text() + "".join(capfd.readouterr()) + caplog.text
    assert "INVENTED" not in said and "\u00c9" not in said and "xc9" not in said.lower()


def local_with_a_bad_key(upstream, tmp_path, monkeypatch, stray):
    monkeypatch.setenv("HUNT_KEY", "sk-local-INVENTED" + stray)
    monkeypatch.setattr(localcheck, "_client", lambda **kw: httpx.Client(**kw))  # the real one, to this test's own server
    config = rcfg(tmp_path)
    config.providers["local"] = type(config.providers["local"])(
        name="local", base_url=f"http://127.0.0.1:{upstream.server_port}/api", local=True, api_key_env="HUNT_KEY")
    return config


@pytest.mark.parametrize("stray", UNSENDABLE.values(), ids=UNSENDABLE)
def test_check_names_a_local_servers_bad_key_instead_of_asking_to_start_the_server(upstream, tmp_path, monkeypatch, stray):
    config = local_with_a_bad_key(upstream, tmp_path, monkeypatch, stray)
    states, notes = localcheck.local_states(config)
    parts = ["\n".join(notes), "\n".join(localcheck.embeddings_lines(config)), "\n".join(localcheck.picker_lines(config))]
    assert set(states.values()) == {"not asked: its key can't be sent"}
    for text in parts:
        assert "the key in $HUNT_KEY can't be sent" in text and "start the server" not in text
        assert "INVENTED" not in text and "\u00c9" not in text and "xc9" not in text.lower()


@pytest.mark.parametrize("stray", UNSENDABLE.values(), ids=UNSENDABLE)
def test_a_local_servers_bad_key_stays_out_of_the_other_commands(upstream, tmp_path, monkeypatch, stray):
    config = local_with_a_bad_key(upstream, tmp_path, monkeypatch, stray)
    with pytest.raises(JudgeError) as failed:
        ollama_judge(config, "judge", 5)([])

    async def ask():
        async with httpx.AsyncClient(trust_env=False) as client:
            ev = await evalroutes.evaluate(config, evalroutes.read_labels(labels_file(tmp_path, GATE_ROWS), config.routes),
                                           Embedder(config, client))
            return ev.embeddings_note, await installed_models(config, client)

    text = repr([str(x) for x in (failed.value, *asyncio.run(ask()))])
    assert "not graded" in text and "INVENTED" not in text and "\u00c9" not in text and "xc9" not in text.lower()


def test_a_providers_cookie_is_not_kept_and_no_good_key_is_blamed_for_it(monkeypatch):
    """One client serves every caller. A cookie with a letter outside ASCII broke the header of each later
    request, which read as a key that can't be sent."""
    seen = []

    def upstream(request):
        seen.append(request.headers.get("cookie"))
        cookie = [(b"set-cookie", "seen=caf\u00e9; Path=/".encode()), (b"set-cookie", b"plain=1; Path=/")]
        if b"stream_options" in request.content:  # refused once, so the retry on the same client is covered too
            return httpx.Response(400, headers=cookie, json={"error": "unknown field stream_options"})
        return httpx.Response(200, headers=cookie, json=json.loads(ok("fine").content))

    client = make_client(upstream)
    answers = [client.post("/v1/chat/completions", json=body("hello", model="big", stream=stream))
               for stream in (False, False, True, False)]
    assert [a.status_code for a in answers] == [200] * 4, [a.text for a in answers]
    assert seen == [None] * 5


# ------------------------------------------------------------------ an undo while something else writes

class Meanwhile(Sims):
    """An embedder during whose first answer something else happens, as in a second terminal."""
    def __init__(self, table, happens):
        super().__init__(table)
        self.happens = happens

    async def similarities(self, text):
        happens, self.happens = self.happens, None
        if happens:
            happens()
        return await super().similarities(text)


@pytest.mark.parametrize("picks, decision", [(WIN_PICKS, "nothing passed"), ({q: r for q, r in WIN_ROWS}, "one passed")],
                         ids=["nothing passed", "one passed"])
def test_a_revert_during_a_running_reinforce_run_stays(tmp_path, home, capsys, picks, decision):
    sims = WIN_SIMS if decision == "nothing passed" else dict.fromkeys(WIN_SIMS, 0.2)  # 0.2: the router misses every code row
    config = watched(tmp_path, rcfg(tmp_path, labels=labels_file(tmp_path, WIN_ROWS)))
    adopted.write(adopted.adopt(config, adopted.empty(), PICKER_SERVES, False, at=AT, gate=None, reason="a"))

    def undo():
        assert reinforce.revert(config, ns()) == 0

    with pytest.raises(SystemExit) as stopped:
        reinforce.run(config, ns(), embedder=Meanwhile(sims, undo), picker=Picker(picks))
    doc = adopted.read()
    assert doc["values"] == {} and [e["kind"] for e in doc["history"]] == ["adopt", "revert"]
    said = str(stopped.value)
    assert "changed while this run was grading" in said and "nothing is adopted" in said and "next run" in said
    book = [json.loads(line)["kind"] for line in (home / "trioditis-notebook.jsonl").read_text().splitlines()]
    assert book == ["routing_revert"]


def test_a_run_whose_adopted_file_broke_meanwhile_leaves_the_file_alone(tmp_path, home):
    config = watched(tmp_path, rcfg(tmp_path, labels=labels_file(tmp_path, WIN_ROWS)))
    home.mkdir()
    file = home / "trioditis-adopted.json"
    with pytest.raises(SystemExit, match="is not JSON"):
        reinforce.run(config, ns(), embedder=Meanwhile(WIN_SIMS, lambda: file.write_text("{half")), picker=Picker(WIN_PICKS))
    assert file.read_text() == "{half"


def test_a_revert_says_so_when_an_adoption_lands_while_it_reads_the_logs(tmp_path, home, monkeypatch):
    # The other way round: written back blindly, the older document would drop the adoption the run just reported.
    config = rcfg(tmp_path)
    first = adopted.adopt(config, adopted.empty(), THRESHOLD, 0.40, at=AT, gate=None, reason="a")
    second = adopted.adopt(config, first, PICKER_SERVES, False, at="2026-12-06T10:00:00+0100", gate=None, reason="b")
    adopted.write(first)
    monkeypatch.setattr(reinforce.adoptwatch, "current", lambda cfg, doc: (adopted.write(second), (None, None))[1])
    with pytest.raises(SystemExit, match="changed while .*nothing is taken back.*again"):
        reinforce.revert(config, ns())
    assert adopted.read() == second and not (home / "trioditis-notebook.jsonl").exists()


# ------------------------------------------------------------------ an undo after the config block is gone

@pytest.mark.parametrize("setting, value", [(PICKER_SERVES, False), (THRESHOLD, 0.40)])
@pytest.mark.parametrize("everything", [False, True], ids=["last", "all"])
def test_a_revert_works_after_its_config_block_is_removed(tmp_path, home, capsys, setting, value, everything):
    config = rcfg(tmp_path)
    adopted.write(adopted.adopt(config, adopted.empty(), setting, value, at=AT, gate=None, reason="a"))
    without = dataclasses.replace(config, **{setting.partition(".")[0]: None})
    assert reinforce.revert(without, ns(dry_run=True, all=everything)) == 0
    assert adopted.read()["values"][setting]["value"] == value
    assert "back to nothing (not in the config)" in capsys.readouterr().out
    assert reinforce.revert(without, ns(all=everything)) == 0
    assert "back to nothing (not in the config)" in capsys.readouterr().out
    assert adopted.read()["values"] == {}
    line = json.loads((home / "trioditis-notebook.jsonl").read_text())
    assert (line["kind"], line["before"], line["after"]) == ("routing_revert", value, None)
    # With the block put back, the config's own value is in force, not the one taken back.
    assert adopted.effective(config, adopted.read()["values"], setting) == adopted.config_value(config, setting)


# ------------------------------------------------------------------ an adopted file that is not UTF-8

@pytest.mark.parametrize("raw", [json.dumps(adopted.empty()).encode("utf-16"),
                                 json.dumps({**adopted.empty(), "note": "caf\u00e9"}, ensure_ascii=False).encode("latin-1")],
                         ids=["utf-16", "latin-1"])
def test_an_adopted_file_that_is_not_utf8_is_ignored_and_named(tmp_path, home, raw):
    home.mkdir()
    file = home / "trioditis-adopted.json"
    file.write_bytes(raw)
    config = rcfg(tmp_path)
    layer = adopted.Layer(config, every_s=0)
    assert layer.current() is config and "not UTF-8" in layer.error and "fix or delete" in layer.error
    assert "not UTF-8" in reinforce.check_lines(config)[0]
    with pytest.raises(SystemExit, match="not UTF-8"):
        reinforce.revert(config, ns())
    assert file.read_bytes() == raw
    client = make_client(lambda request: ok("hello"), config)
    client = TestClient(client.app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False)
    assert client.post("/v1/chat/completions", json=body("hello", model="small")).status_code == 200  # the first request too


# ------------------------------------------------------------------ one provider's odd answer

COSTS = {"openai": "/v1/organization/costs", "anthropic": "/v1/organizations/cost_report"}


@pytest.mark.parametrize("name, answer", [
    ("anthropic", {"data": 5}), ("anthropic", {"data": [{"results": 5}]}), ("openai", {"data": 5}),
    ("anthropic", {"data": [{"results": [{"currency": "USD", "amount": "NaN"}]}]}),
    ("openai", {"data": [{"results": [{"amount": {"value": float("inf"), "currency": "usd"}}]}]}),
    ("anthropic", {"data": [{"results": [{"currency": "USD", "amount": "1e308"}] * 2}]}),  # finite, their sum is not
    ("openai", {"data": [{"results": [{"amount": {"value": 1e308, "currency": "usd"}}] * 2}]}),
])
def test_an_odd_cost_report_is_that_providers_error_and_hides_no_other_balance(upstream, monkeypatch, name, answer):
    monkeypatch.setenv("HUNT_KEY", "sk-good")
    monkeypatch.setenv("HUNT_ADMIN", "sk-admin")
    upstream.answers[COSTS[name]] = answer
    got, saved = read_accounts(upstream, {"openrouter": OPENROUTER, name: {"openai": OPENAI, "anthropic": ANTHROPIC}[name]})
    assert got.status_code == 200
    for doc in (got.json(), json.loads(saved)):
        assert doc["providers"]["openrouter"]["remaining"] == 15.0
        assert "unexpected response" in doc["providers"][name]["error"] and "used" not in doc["providers"][name]


@pytest.mark.parametrize("data", [[1], "text", {"usage": float("nan")}, {"usage": 10 ** 400}], ids=["list", "text", "NaN", "huge"])
def test_an_odd_openrouter_answer_is_an_error_and_not_a_500_or_a_zero(upstream, monkeypatch, data):
    monkeypatch.setenv("HUNT_KEY", "sk-good")
    upstream.answers["/api/v1/key"] = {"data": data}
    got, _ = read_accounts(upstream, {"openrouter": OPENROUTER})
    assert got.status_code == 200
    assert "unexpected response" in got.json()["providers"]["openrouter"]["error"]


def test_an_odd_openrouter_balance_keeps_the_keys_own_reading(upstream, monkeypatch):
    monkeypatch.setenv("HUNT_KEY", "sk-good")
    monkeypatch.setenv("HUNT_ADMIN", "sk-admin")
    upstream.answers["/api/v1/credits"] = {"data": 5}
    got, _ = read_accounts(upstream, {"openrouter": {**OPENROUTER, "admin_key_env": "HUNT_ADMIN"}})
    reading = got.json()["providers"]["openrouter"]
    assert reading["remaining"] == 15.0 and reading["note"].startswith("balance not read: unexpected response")


def test_a_provider_that_does_not_answer_in_time_is_not_an_empty_error(monkeypatch):
    monkeypatch.setenv("HUNT_KEY", "sk-good")

    def silent(request):
        raise httpx.ReadTimeout("", request=request)  # the real client's timeout has no text either

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(silent)) as client:
            return await accounts.report(cfg(providers={**BASE["providers"], "openrouter": OPENROUTER}), client, now=1.0)

    assert asyncio.run(go())["openrouter"]["error"] == "ReadTimeout"
