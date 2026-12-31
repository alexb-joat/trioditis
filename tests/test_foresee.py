# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A dry run names the model that would answer now, spending caps included, and spends nothing itself."""
import json
import tempfile
from pathlib import Path

import httpx
import pytest

from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps
from trioditis_metrics.prices import Prices

from .test_remote_models import run_cli
from .test_trioditis import body, cfg, make_client, not_ollama, ok, overspent_db

BUG = "python bug"


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def nothing_asked(request):
    raise AssertionError("a dry run calls no answering model")


def fresh_db():
    return MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")


def dry(client, **kw):
    r = client.post("/v1/route", json=body(BUG, **kw))
    assert r.status_code == 200, r.text
    return r.json()


def test_route_names_the_model_that_answers_when_the_cap_is_reached():
    client = make_client(not_ollama(lambda r: ok("qwen-coder")), metrics=overspent_db())
    said = dry(client)
    answered = client.post("/v1/chat/completions", json=body(BUG)).headers["x-trioditis-model"]
    assert said["model"] == answered == "coder" and "big" not in said["fallbacks"]
    assert any(r.startswith("skip big: the spending caps hold it now (daily cap reached") for r in said["reasons"])


def test_route_under_the_cap_is_unchanged_and_says_nothing_of_it():
    said = dry(make_client(not_ollama(nothing_asked)))
    assert said["model"] == "big" and "coder" in said["fallbacks"]
    assert not any("caps" in r for r in said["reasons"])


def test_route_says_so_when_every_model_is_held():
    config = cfg(routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    client = make_client(not_ollama(nothing_asked), config, metrics=overspent_db())
    said = dry(client)
    assert said["model"] is None and said["fallbacks"] == []
    assert "429" in said["reasons"][-1]
    assert client.post("/v1/chat/completions", json=body(BUG)).status_code == 429


def test_a_dry_run_reserves_and_records_nothing(tmp_path):
    """One call fits under the cap: many questions about it must leave room for the call itself."""
    (tmp_path / "prices.json").write_text('{"big": {"input": 0, "output": 100}}', encoding="utf-8")
    db = fresh_db()
    client = make_client(not_ollama(lambda r: ok("big-1")), metrics=db, caps=BudgetCaps(daily_usd=0.015),
                         prices=Prices(tmp_path / "prices.json"))
    for _ in range(5):
        assert dry(client, max_tokens=100)["model"] == "big"  # about $0.01
    assert db.recent() == [] and db.spend_today() == 0
    assert client.post("/v1/chat/completions", json=body(BUG, max_tokens=100)).headers["x-trioditis-model"] == "big"
    assert dry(client, max_tokens=1000)["model"] == "coder"  # about $0.10: this one would not fit


# ------------------------------------------------------------------ trioditis explain

@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("TRIODITIS_DATABASE_URL", raising=False)
    monkeypatch.setattr("trioditis_metrics.prices.DEFAULT_PRICES_PATH", tmp_path / "prices.json")
    monkeypatch.setattr("trioditis_metrics.guard.DEFAULT_CONFIG_PATH", tmp_path / "budget.json")
    monkeypatch.setattr("trioditis_metrics.db.DEFAULT_PATH", tmp_path / "metrics.db")
    monkeypatch.setattr("trioditis.localcheck._client", lambda **kw: httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(404)), **kw))
    return tmp_path


def explained(monkeypatch, capsys):
    return json.loads(run_cli(monkeypatch, capsys, cfg(), "explain", BUG))


def test_explain_counts_the_recorded_spend(folder, monkeypatch, capsys):
    db = MetricsDB(folder / "metrics.db")
    db.record({"route": "code", "model": "big", "provider": "cloud", "local": False, "status": 200, "cost": 5.0})
    before = db.recent()
    d = explained(monkeypatch, capsys)
    assert d["model"] == "coder" and any("skip big: the spending caps hold it now" in r for r in d["reasons"])
    assert db.recent() == before


def test_explain_without_a_record_makes_none_and_still_minds_a_cap_of_zero(folder, monkeypatch, capsys):
    assert explained(monkeypatch, capsys)["model"] == "big"
    (folder / "budget.json").write_text('{"daily_usd": 0}', encoding="utf-8")
    assert explained(monkeypatch, capsys)["model"] == "coder"
    assert not (folder / "metrics.db").exists()


def test_explain_says_when_it_cannot_read_the_spend(folder, monkeypatch, capsys):
    (folder / "metrics.db").write_text("not a database, and long enough to be taken for one" * 40, encoding="utf-8")
    d = explained(monkeypatch, capsys)
    assert d["model"] == "big" and any("spending caps not checked" in r for r in d["reasons"])


@pytest.mark.parametrize("more", [
    {"max_tokens": 100, "n": 2}, {"max_tokens": 100, "best_of": 2}, {"max_tokens": 10, "max_output_tokens": 1000},
    {"max_tokens": 1000.0}, {"thinking": {"type": "enabled", "budget_tokens": 5000}},
])
def test_a_dry_run_counts_the_output_asked_for_as_the_call_does(tmp_path, more):
    """Several answers, or a limit under another name: the dry run and the call hold the same amount."""
    (tmp_path / "prices.json").write_text('{"big": {"input": 0, "output": 100}}', encoding="utf-8")
    client = make_client(not_ollama(lambda r: ok("qwen-coder")), metrics=fresh_db(),
                         caps=BudgetCaps(daily_usd=0.015, assume_output_tokens=100), prices=Prices(tmp_path / "prices.json"))
    assert dry(client)["model"] == "big"  # one short answer fits
    answered = client.post("/v1/chat/completions", json=body(BUG, **more)).headers["x-trioditis-model"]
    assert dry(client, **more)["model"] == answered == "coder"
