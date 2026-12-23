# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""JSON nested too deeply to read is handled like any other unreadable JSON.

`json` raises RecursionError for it, not ValueError. How deep it must be depends on the Python (measured on the
official slim images on 23 Dec 2026: from 992 levels on 3.11, 9,998 on 3.12 and 13, about 52,000 on 3.14 and 3.15);
DEEP is past all of them. Each test is one place that reads a file or an upstream answer."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import httpx
import pytest

from tests.test_plan import env, rows, run  # noqa: F401 -- env is a fixture
from tests.test_reinforce import GATE_ROWS, SIMS, Sims, labels_file, ns, rcfg
from tests.test_trioditis import cfg
from trioditis import accounts, adopted, evallog, evalroutes, localcheck, pricefacts, refit, reinforce, routedeffort, showwork
from trioditis.router import RoutePickerClient

DEPTH = 200_000
DEEP = "[" * DEPTH + "]" * DEPTH


@pytest.fixture
def deep_file(tmp_path):
    path = tmp_path / "deep.json"
    path.write_text(DEEP, encoding="utf-8")
    return path


def answering(body: str, status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, content=body.encode()))


# ------------------------------------------------------------------ the adopted values (read while serving)

def test_a_deep_adopted_file_is_an_adopted_error(deep_file):
    with pytest.raises(adopted.AdoptedError, match="not JSON"):
        adopted.read(deep_file)


def test_the_running_router_keeps_the_config_values_and_says_why(deep_file, tmp_path):
    config = cfg(reinforce={"labels": str(tmp_path / "labels.csv")},
                 embeddings={"provider": "local", "model": "e"})
    layer = adopted.Layer(config, deep_file)
    assert layer.current() is config
    assert "not JSON" in layer.error


# ------------------------------------------------------------------ trioditis plan import

def test_a_deep_events_file_is_cannot_read(env, deep_file, capsys):  # noqa: F811
    assert run("plan", "import", str(deep_file), "--db", str(env["db"])) == 2
    assert "cannot read" in capsys.readouterr().err


def test_a_deep_meter_file_is_cannot_read(env, deep_file, capsys):  # noqa: F811
    assert run("plan", "import", "--meter", str(deep_file), "--db", str(env["db"])) == 2
    assert "cannot read" in capsys.readouterr().err


def test_a_deep_transcript_line_does_not_stop_the_import(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["home"]))
    with open(env["proj"] / "s1.jsonl", "a", encoding="utf-8") as f:
        f.write('{"type":"assistant","x":' + DEEP + "}\n")
    assert run("plan", "import", "--claude-code", "--db", str(env["db"])) == 0
    assert len(rows(env["db"])) == 3  # msg_a, msg_b and the subagent's msg_c, as without that line


# ------------------------------------------------------------------ trioditis check

def test_a_deep_model_listing_is_an_answer_without_models(monkeypatch):
    real = httpx.Client  # conftest replaces localcheck._client with one that refuses; this test's server answers
    monkeypatch.setattr(localcheck, "_client", lambda **kw: real(**kw))
    local = cfg().providers["local"]
    listing = localcheck.probe(local, transport=answering(DEEP))
    assert listing.answered and listing.ids is None


def test_a_deep_picker_reply_is_a_line_in_check(monkeypatch):
    routes = {"code": {"models": ["big", "coder"], "description": "Writing code"},
              "quick": {"models": ["small"], "description": "Short questions"}}
    config = cfg(routes=routes, route_picker={"provider": "local", "model": "llama3.2:3b"})

    def server(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llama3.2:3b"}]})
        return httpx.Response(200, content=DEEP.encode())

    real = httpx.Client
    monkeypatch.setattr(localcheck, "_client",
                        lambda **kw: real(**{**kw, "transport": httpx.MockTransport(server)}))
    assert "a picker call failed (RecursionError)" in localcheck.picker_lines(config)[-1]


def test_a_deep_picker_reply_stops_reinforce_run_with_a_message(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    config = rcfg(tmp_path, labels=labels_file(tmp_path, GATE_ROWS))
    picker = RoutePickerClient(config, httpx.AsyncClient(transport=answering(DEEP)))
    with pytest.raises(SystemExit) as e:
        reinforce.run(config, ns(dry_run=True), embedder=Sims(SIMS), picker=picker)
    assert str(e.value).startswith("reinforce: a local model call failed (RecursionError")


# ------------------------------------------------------------------ account balances

def test_one_deep_account_answer_does_not_lose_the_other_providers(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    providers = {"a": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "CLOUD_KEY"},
                 "b": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"},
                 "local": {"base_url": "http://localhost:11434/v1", "local": True}}
    config = cfg(providers=providers, models={"small": {"provider": "local", "id": "s"}},
                 routes={"quick": {"models": ["small"]}})

    async def go():
        async with httpx.AsyncClient(transport=answering(DEEP)) as client:
            return await accounts.report(config, client, now=1.0)

    out = asyncio.run(go())
    assert "nested too deeply" in out["a"]["error"]
    assert "no adapter" in out["b"]["error"]


# ------------------------------------------------------------------ the model facts file and refit

def test_check_names_a_deep_facts_file_and_goes_on(deep_file):
    lines = pricefacts.check_lines(str(deep_file), {})
    assert len(lines) == 1 and "cannot use" in lines[0]


def test_the_router_starts_with_a_deep_facts_file(deep_file):
    assert routedeffort.load_levels(str(deep_file)) == {}


def test_refit_goes_on_without_a_deep_facts_or_prices_file(deep_file, tmp_path, capsys):
    config = cfg(facts=str(deep_file))
    args = SimpleNamespace(out=str(tmp_path / "fitted.json"), notebook=str(tmp_path / "book.md"),
                           prices=str(deep_file), db=str(tmp_path / "none.db"), json=False)
    refit.run(config, args)
    err = capsys.readouterr().err
    assert "cannot use the facts file" in err
    assert refit._read_json(deep_file) is None


# ------------------------------------------------------------------ logs and notebooks

def record(**kw) -> str:
    return json.dumps({"route": "quick", "model": "small", "status": 200, "local": True, **kw})


def test_a_deep_notebook_line_is_skipped(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(DEEP + '\n{"key": "k1"}\n', encoding="utf-8")
    assert evalroutes._known_keys(book) == {"k1"}


def test_watch_skips_a_deep_line_and_prints_the_rest(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text(record() + "\n" + DEEP + "\n" + record(route="code") + "\n", encoding="utf-8")
    out = io.StringIO()
    assert showwork.watch(log, follow=False, out=out) == 0
    assert len(out.getvalue().strip().splitlines()) == 2


def test_the_log_evaluation_counts_a_deep_line_as_unreadable(tmp_path):
    log = tmp_path / "decisions.jsonl"
    log.write_text(record() + "\n" + DEEP + "\n", encoding="utf-8")
    data = evallog.read_log(log)
    assert (data.lines, data.unreadable) == (1, 1)
    (tmp_path / "shadow.jsonl").write_text(DEEP + "\n", encoding="utf-8")
    evallog.read_shadow(data, log)
    assert data.unreadable == 2
