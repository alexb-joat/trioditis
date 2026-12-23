# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A model Ollama runs on its own servers is not free because its provider is `local: true`: it is ordered, capped,
recorded and shown as a cloud model, and where no price is known that is said and none is made up. Every provider here
is a mock; nothing goes out. tests/test_remote_models.py holds the privacy side."""
from __future__ import annotations

import json
import time
from dataclasses import replace

import httpx
import pytest

from tests.test_remote_models import AWAY, UNLISTED, config, ollama, real_probe, run_cli  # noqa: F401 -- a fixture
from tests.test_trioditis import make_client, overspent_db
from trioditis.config import parse_config
from trioditis_metrics import BudgetCaps, MetricsDB, Prices

LISTING = {"models": [{"name": "here:1b"}, {"name": AWAY, "remote_host": "https://ollama.example:443"}]}
USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 0}


class Servers:
    """A local Ollama and a cloud provider: what each was asked, and what the listing answers."""

    def __init__(self, tags=None, usage=USAGE):
        self.tags = tags or (lambda: httpx.Response(200, json=LISTING))
        self.usage = usage
        self.chats: list[str] = []
        self.listed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            self.listed += 1
            return self.tags()
        if request.url.path != "/v1/chat/completions":
            return httpx.Response(404)
        model = json.loads(request.content)["model"]
        self.chats.append(model)
        return httpx.Response(200, json={"choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": "hi"}}], **({"usage": self.usage} if self.usage else {})})


def settings(tmp_path, *models, prefer="cheapest", **over):
    known = {"away": {"provider": "ollama", "id": AWAY}, "unlisted": {"provider": "ollama", "id": UNLISTED},
             "here": {"provider": "ollama", "id": "here:1b"}, "paid": {"provider": "cloud", "id": "paid-1"}}
    return parse_config({
        "providers": {"ollama": {"base_url": "http://127.0.0.1:11434/v1", "local": True},
                      "cloud": {"base_url": "https://cloud.example/v1", "api_key_env": "CLOUD_KEY"}},
        "models": {n: known[n] for n in models},
        "routes": {"code": {"models": list(models), "prefer": prefer, "description": "code"}},
        "default_route": "code",
        "logging": {"path": str(tmp_path / "decisions.jsonl")},
        **over,
    })


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")


def priced(tmp_path, **usd_per_million):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({m: {"input": usd, "output": usd} for m, usd in usd_per_million.items()}), encoding="utf-8")
    return Prices(path)


def hello(model="auto", **over):
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **over}


def dry_run(servers, cfg, prices, **body):
    return make_client(servers, cfg, prices=prices).post("/v1/route", json=hello(**body)).json()


def calls(db):
    return [dict(r) for r in db.conn.execute("SELECT * FROM calls ORDER BY id")]


# ------------------------------------------------------------------ prefer: cheapest

@pytest.mark.parametrize("remote", ["away", "unlisted"])
def test_cheapest_puts_an_unpriced_remote_model_last_and_says_so(tmp_path, remote):
    d = dry_run(Servers(), settings(tmp_path, remote, "paid", "here"), priced(tmp_path, paid=3))
    assert [d["model"], *d["fallbacks"]] == ["here", "paid", remote]
    assert d["estimates"][remote] == {"usd": None} and d["estimates"]["here"] == {"usd": 0.0}
    why = "\n".join(d["reasons"])
    assert f"{remote} runs on another server" in why and "counted as cloud" in why
    assert f"no price for {remote} (last)" in why


def test_cheapest_orders_a_priced_remote_model_by_its_price(tmp_path):
    d = dry_run(Servers(), settings(tmp_path, "paid", "away", "here"), priced(tmp_path, paid=3, away=1))
    assert [d["model"], *d["fallbacks"]] == ["here", "away", "paid"]
    assert d["estimates"]["away"]["usd"] > 0
    assert "no price" not in "\n".join(d["reasons"])


@pytest.mark.parametrize("tags", [lambda: httpx.Response(404), lambda: httpx.Response(500)], ids=["none", "unreadable"])
def test_a_model_not_known_to_run_elsewhere_stays_free(tmp_path, tags):
    """A listing that can't be read keeps a private prompt away from the model (test_remote_models.py), but is no
    evidence of a bill: any local server that refuses /api/tags would be capped."""
    d = dry_run(Servers(tags), settings(tmp_path, "paid", "here"), priced(tmp_path, paid=3))
    assert [d["model"], *d["fallbacks"]] == ["here", "paid"] and d["estimates"]["here"] == {"usd": 0.0}


def test_a_remote_model_in_no_route_is_not_reached_by_surprise(tmp_path):
    """Like a cloud model configured only for calling by name; a model the server runs itself may step in."""
    cfg = settings(tmp_path, "here", "away")
    cfg.routes["code"] = replace(cfg.routes["code"], models=["here"])
    cfg.models["here"] = replace(cfg.models["here"], context_tokens=10)
    servers = Servers()
    r = make_client(servers, cfg).post("/v1/chat/completions", json=hello(max_tokens=500))
    assert r.status_code == 503 and servers.chats == []


# ------------------------------------------------------------------ the spending caps

def test_over_a_cap_the_remote_model_is_skipped_and_the_local_one_answers(tmp_path):
    servers = Servers()
    client = make_client(servers, settings(tmp_path, "away", "here", prefer="configured"), metrics=overspent_db())
    r = client.post("/v1/chat/completions", json=hello())
    assert r.status_code == 200 and servers.chats == ["here:1b"]
    rec = json.loads((tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert rec["failed_attempts"][0]["error"] == "budget_blocked" and rec["local"] is True


@pytest.mark.parametrize(("model", "remote"), [("auto", "away"), ("auto", "unlisted"), ("away", "away")])
def test_over_a_cap_with_only_a_remote_model_the_answer_is_429(tmp_path, model, remote):
    servers = Servers()
    client = make_client(servers, settings(tmp_path, remote), metrics=overspent_db())
    r = client.post("/v1/chat/completions", json=hello(model))
    assert r.status_code == 429 and servers.chats == []
    assert r.json()["error"]["type"] == "budget_exceeded"


def test_a_priced_remote_call_is_recorded_as_cloud_and_fills_the_cap(tmp_path):
    servers, db = Servers(), MetricsDB(tmp_path / "metrics.db")
    client = make_client(servers, settings(tmp_path, "away"), metrics=db, prices=priced(tmp_path, away=2),
                         caps=BudgetCaps(daily_usd=1.0, monthly_usd=15.0))
    assert client.post("/v1/chat/completions", json=hello()).status_code == 200
    row = calls(db)[0]
    assert (row["local"], row["cost"], row["unpriced"], row["provider"]) == (0, 2.0, 0, "ollama")
    assert client.post("/v1/chat/completions", json=hello()).status_code == 429  # $2 spent, over $1 a day
    assert servers.chats == [AWAY]


@pytest.mark.parametrize("stream", [False, True])
def test_an_unpriced_remote_call_is_recorded_as_unpriced_not_as_free(tmp_path, stream):
    servers, db = Servers(), MetricsDB(tmp_path / "metrics.db")
    client = make_client(servers, settings(tmp_path, "away"), metrics=db)
    assert client.post("/v1/chat/completions", json=hello(stream=stream)).status_code == 200
    row = calls(db)[0]
    assert (row["local"], row["cost"], row["unpriced"]) == (0, None, 1)
    rec = json.loads((tmp_path / "decisions.jsonl").read_text(encoding="utf-8"))
    assert rec["local"] is False
    assert any("counted as cloud" in why and "no price" in why for why in rec["reasons"])


def test_an_assumed_price_holds_unpriced_remote_calls(tmp_path):
    servers = Servers()
    client = make_client(servers, settings(tmp_path, "away"),
                         caps=BudgetCaps(daily_usd=1.0, monthly_usd=15.0, assume_unpriced_usd=0.6))
    assert [client.post("/v1/chat/completions", json=hello()).status_code for _ in range(2)] == [200, 429]


def test_a_remote_answer_without_usage_is_charged_its_estimate(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    client = make_client(Servers(usage=None), settings(tmp_path, "away"), metrics=db, prices=priced(tmp_path, away=2))
    client.post("/v1/chat/completions", json=hello(max_tokens=1000))
    assert calls(db)[0]["cost"] > 0


def test_a_broken_price_file_holds_a_remote_model(tmp_path):
    (tmp_path / "prices.json").write_text("{", encoding="utf-8")
    servers = Servers()
    client = make_client(servers, settings(tmp_path, "away", "here", prefer="configured"),
                         prices=Prices(tmp_path / "prices.json"))
    assert client.post("/v1/chat/completions", json=hello()).status_code == 200 and servers.chats == ["here:1b"]


def test_the_note_in_the_reply_calls_it_cloud(tmp_path):
    cfg = settings(tmp_path, "away", logging={"path": str(tmp_path / "d.jsonl"), "show_work_in_reply": True})
    r = make_client(Servers(), cfg).post("/v1/chat/completions", json=hello())
    assert "ollama · cloud" in r.json()["choices"][0]["message"]["content"]


def test_a_local_model_is_neither_capped_nor_charged(tmp_path):
    db = overspent_db()
    servers = Servers()
    client = make_client(servers, settings(tmp_path, "here"), metrics=db)
    assert client.post("/v1/chat/completions", json=hello()).status_code == 200
    assert (calls(db)[-1]["local"], calls(db)[-1]["cost"]) == (1, 0.0)


def test_the_listing_is_asked_once_a_request_and_not_for_a_name_that_settles_it(tmp_path):
    servers = Servers()
    client = make_client(servers, settings(tmp_path, "away", "here", "paid"), metrics=overspent_db())
    client.post("/v1/chat/completions", json=hello())
    assert servers.listed == 1
    servers = Servers()
    make_client(servers, settings(tmp_path, "unlisted")).post("/v1/chat/completions", json=hello())
    assert servers.listed == 0


def test_a_slow_listing_does_not_outlast_the_request(tmp_path):

    async def slow(request):
        import asyncio
        await asyncio.sleep(30)

    cfg = settings(tmp_path, "here", limits={"total_timeout_s": 1})
    t0 = time.monotonic()
    r = make_client(slow, cfg).post("/v1/chat/completions", json=hello())
    assert r.status_code == 502 and time.monotonic() - t0 < 10


# ------------------------------------------------------------------ trioditis check, explain

def checked(ollama, tmp_path, monkeypatch, capsys, prices="{}", budget=None):  # noqa: F811
    real_probe(monkeypatch)
    (tmp_path / "prices.json").write_text(prices, encoding="utf-8")
    monkeypatch.setattr("trioditis_metrics.prices.DEFAULT_PRICES_PATH", tmp_path / "prices.json")
    if budget:
        (tmp_path / "budget.json").write_text(budget, encoding="utf-8")
    monkeypatch.setattr("trioditis_metrics.guard.DEFAULT_CONFIG_PATH", tmp_path / "budget.json")
    out = run_cli(monkeypatch, capsys, config(ollama, tmp_path, {"away": AWAY, "here": "here:1b"}), "check")
    rows = {line.split()[0]: line for line in out.splitlines() if line.startswith("  ") and line.split()}
    return rows, " ".join(out.split())


def test_check_says_a_remote_model_counts_as_cloud_and_has_no_price(ollama, tmp_path, monkeypatch, capsys):  # noqa: F811
    rows, out = checked(ollama, tmp_path, monkeypatch, capsys)
    assert "counted as cloud, no price known" in rows["away"] and "cloud" not in rows["here"]
    assert "spending caps for cloud: $1 a day" in out  # though no provider here is a cloud one
    assert "no price for away in" in out and "count $0 toward the caps" in out


def test_check_with_a_price_or_an_assumed_one(ollama, tmp_path, monkeypatch, capsys):  # noqa: F811
    rows, out = checked(ollama, tmp_path, monkeypatch, capsys, budget='{"assume_unpriced_usd": 0.05}')
    assert "count $0.05 each toward the caps" in out
    rows, out = checked(ollama, tmp_path, monkeypatch, capsys, prices='{"away": {"input": 1, "output": 2}}')
    assert "counted as cloud" in rows["away"] and "no price" not in out


def test_explain_orders_it_as_cloud(ollama, tmp_path, monkeypatch, capsys):  # noqa: F811
    real_probe(monkeypatch)
    cfg = config(ollama, tmp_path, {"away": AWAY, "here": "here:1b"})
    cfg.routes["code"] = replace(cfg.routes["code"], prefer="cheapest")
    d = json.loads(run_cli(monkeypatch, capsys, cfg, "explain", "hello"))
    assert d["model"] == "here" and d["estimates"]["away"] == {"usd": None}
