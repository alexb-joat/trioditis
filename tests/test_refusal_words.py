# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a refusal over a spending cap tells the person who gets it: which setting, and when the count starts again."""
import time

import pytest

from trioditis_metrics.guard import BudgetCaps

from .test_trioditis import BASE, body, cfg, make_client, not_ollama, ok, overspent_db


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def refusal(caps=None, model="big", **over):
    client = make_client(not_ollama(lambda r: ok("never")), cfg(**over), metrics=overspent_db(), caps=caps)
    r = client.post("/v1/chat/completions", json=body("hello", model=model))
    assert r.status_code == 429 and r.json()["error"]["type"] == "budget_exceeded"
    return r.json()["error"]["message"]


def test_a_model_asked_by_name_over_the_daily_cap():
    said = refusal()
    assert said.startswith("cloud budget exceeded: daily cap reached ($5.0000 >= $1.00)")
    assert "you asked for big by name" in said and "route explicit" not in said and "ask for small, a local model" in said
    assert "daily_usd in " in said and "budget.json" in said and "midnight" in said


def test_a_model_asked_by_name_with_cloud_models_only():
    """`auto` would meet the same cap: nothing on this computer can answer instead."""
    said = refusal(providers={"cloud": BASE["providers"]["cloud"]}, models={"big": BASE["models"]["big"]},
                   routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    assert "you asked for big by name" in said and "model auto" not in said
    assert "To fix: wait until midnight" in said and "daily_usd in " in said


def test_the_local_model_named_is_one_that_runs_here():
    """Not one that Ollama runs on its own servers: the caps count it too."""
    models = {"far": {**BASE["models"]["small"], "id": "gpt-oss:120b-cloud"}, "big": BASE["models"]["big"]}
    said = refusal(models=models, routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    assert "local model" not in said and "To fix: wait until midnight" in said
    said = refusal(models={**models, "small": BASE["models"]["small"]}, routes={"cloudy": {"models": ["big"]}},
                   default_route="cloudy")
    assert "To fix: ask for small, a local model, or wait until midnight" in said


PICTURE = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
SMALL = {**BASE["models"]["small"], "capabilities": ["tools"], "context_tokens": 4000}


@pytest.mark.parametrize("asks, other", [
    ({"messages": PICTURE}, {"capabilities": ["vision"]}),
    ({"messages": [{"role": "user", "content": "word " * 9000}]}, {"context_tokens": 60000}),
    ({"tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]}, {"capabilities": ["tools"]}),
])
def test_the_local_model_named_can_take_this_request(asks, other):
    """The person who follows the advice gets an answer, not a second refusal."""
    first = {**SMALL, "capabilities": [] if "tools" in asks else ["tools"]}
    for more in ({}, {"able": {**SMALL, "id": "able", **other}}):
        client = make_client(not_ollama(lambda r: ok("here")), metrics=overspent_db(),
                             config=cfg(models={"small": first, **more, "big": BASE["models"]["big"]},
                                        routes={"cloudy": {"models": ["big"]}}, default_route="cloudy"))
        sent = {**body("hello", model="big"), **asks}
        said = client.post("/v1/chat/completions", json=sent).json()["error"]["message"]
        assert "ask for small" not in said and ("ask for able, a local model" in said) == bool(more), said
        assert client.post("/v1/chat/completions", json={**sent, "model": "small"}).status_code == 503
        if more:
            assert client.post("/v1/chat/completions", json={**sent, "model": "able"}).status_code == 200


def test_the_local_model_named_has_its_key(monkeypatch):
    providers = {**BASE["providers"], "keyed": {**BASE["providers"]["local"], "api_key_env": "KEYED_KEY"}}
    models = {"keyed": {**BASE["models"]["small"], "provider": "keyed"}, **BASE["models"]}
    monkeypatch.delenv("KEYED_KEY", raising=False)
    assert "ask for small, a local model" in refusal(providers=providers, models=models)
    monkeypatch.setenv("KEYED_KEY", "invented")
    assert "ask for keyed, a local model" in refusal(providers=providers, models=models)


def test_a_route_without_a_local_model():
    said = refusal(model="auto", routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    assert "route cloudy has no local model that can answer" in said and "add one to the route" in said and "model auto" not in said


def test_the_monthly_cap_names_the_first_of_the_next_month():
    said = refusal(BudgetCaps(daily_usd=100, monthly_usd=2))
    t = time.localtime()
    first = time.strftime("%Y-%m-%d", time.localtime(time.mktime((t.tm_year, t.tm_mon + 1, 1, 0, 0, 0, 0, 0, -1))))
    assert "monthly_usd in " in said and first in said and "midnight" not in said


def test_a_cap_of_zero_does_not_promise_that_waiting_helps():
    said = refusal(BudgetCaps(daily_usd=0))
    assert "daily_usd in " in said and "wait" not in said


def test_a_providers_own_cap_names_its_own_setting():
    import tempfile
    from pathlib import Path

    from trioditis_metrics.db import MetricsDB
    db = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    db.record({"route": "code", "model": "big", "provider": "cloud", "local": False, "status": 200, "cost": 5.0})
    client = make_client(not_ollama(lambda r: ok("never")), metrics=db,
                         caps=BudgetCaps(daily_usd=100, monthly_usd=100, providers={"cloud": {"daily_usd": 2}}))
    said = client.post("/v1/chat/completions", json=body("hello", model="big")).json()["error"]["message"]
    assert "providers.cloud.daily_usd in " in said


def test_a_call_bigger_than_the_whole_cap_is_not_told_to_wait():
    from trioditis_metrics.guard import ways_out
    big = ways_out("daily cap would be crossed ($0.0000 spent + $0.0000 pending + $3.0000 this call > $1.00)")
    assert "max_tokens" in big[0] and not any("wait" in w for w in big)
    fits = ways_out("daily cap would be crossed ($0.9000 spent + $0.0000 pending + $0.3000 this call > $1.00)")
    assert "midnight" in fits[0]
