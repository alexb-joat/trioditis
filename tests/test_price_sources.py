# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A price file that opens late, and price facts that can't be sure of a price."""
import datetime as dt
import os

import httpx
import pytest

from trioditis.pricefacts import plan_import, stale_warning
from trioditis_metrics.prices import Prices


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a file this user can't open")
def test_a_price_file_that_becomes_readable_is_read_without_an_edit(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text('{"big": {"input": 3, "output": 15}}', encoding="utf-8")
    path.chmod(0)
    prices = Prices(path)
    assert prices.table() == {} and "Permission denied" in prices.problem
    path.chmod(0o600)  # leaves the file's time as it was
    assert prices.estimate("big", 1_000_000, 0) == 3.0 and prices.problem is None


def _facts(**prices):
    return {"$schema": "provider-facts.v1",
            "providers": {name: {"models": {"m": {"apiId": "open-120b", "price": p}}} for name, p in prices.items()}}


DEAR, CHEAP = {"input": 3, "output": 15}, {"input": 0.1, "output": 0.5}


@pytest.mark.parametrize("facts, says", [
    (_facts(dear=DEAR, cheap=CHEAP), "dear and cheap"), (_facts(cheap=CHEAP, dear=DEAR), "cheap and dear"),
    (_facts(dear={**DEAR, "longContext": {"threshold": 1000, "input": 6, "output": "22.5"}}), "long-context")])
def test_import_leaves_a_price_it_cannot_be_sure_of(facts, says):
    own = {"x": {"input": 2, "output": 9}}
    table, changes, unmatched = plan_import(facts, {"x": "open-120b"}, own)
    assert table == own and unmatched == []
    assert "left as it is" in changes[0] and says in changes[0]


def test_import_takes_a_price_two_providers_agree_on():
    table, _, _ = plan_import(_facts(a=DEAR, b=dict(DEAR)), {"x": "open-120b"}, {})
    assert (table["x"]["input"], table["x"]["output"]) == (3, 15)


@pytest.mark.parametrize("unreadable", [{"input": "3", "output": "15"}, {"input": 3}, "3/15"])
@pytest.mark.parametrize("cheap_last", [True, False])
def test_import_never_takes_the_cheap_price_beside_one_it_cannot_read(unreadable, cheap_last):
    facts = _facts(dear=unreadable, cheap=CHEAP) if cheap_last else _facts(cheap=CHEAP, dear=unreadable)
    table, changes, _ = plan_import(facts, {"x": "open-120b"}, {"x": DEAR})
    assert table == {"x": DEAR} and "left as it is" in changes[0] and "can't be read" in changes[0]


@pytest.mark.parametrize("none_given", [None, {}, {"input": None, "output": None}])
def test_import_takes_the_one_price_when_the_other_provider_lists_none(none_given):
    table, _, _ = plan_import(_facts(a=none_given, b=DEAR), {"x": "open-120b"}, {})
    assert table["x"]["input"] == 3


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a folder this user can't enter")
def test_a_closed_folder_around_the_price_file_holds_cloud_calls(tmp_path, monkeypatch):
    from tests.test_trioditis import MetricsDB, body, cfg, make_client
    from trioditis_metrics.guard import BudgetCaps
    monkeypatch.setenv("CLOUD_KEY", "invented")  # without a key the cloud model would not be tried at all
    folder = tmp_path / "closed"
    folder.mkdir()
    path = folder / "prices.json"
    path.write_text('{"big": {"input": 3, "output": 15}}', encoding="utf-8")
    paid = []

    def cloud(request):
        paid.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hello"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    prices = Prices(path)
    only_cloud = cfg(routes={"code": {"models": ["big"]}}, default_route="code")
    client = make_client(cloud, only_cloud, metrics=MetricsDB(tmp_path / "m.db"), caps=BudgetCaps(daily_usd=5), prices=prices)
    folder.chmod(0)
    try:
        r = client.post("/v1/chat/completions", json=body("hi"))
        assert (r.status_code, paid) == (429, [])
        assert "prices.json can't be used (Permission denied)" in prices.problem
    finally:
        folder.chmod(0o700)
    assert client.post("/v1/chat/completions", json=body("hi")).status_code == 200 and prices.problem is None


def test_no_price_file_is_still_no_mistake(tmp_path):
    prices = Prices(tmp_path / "missing" / "prices.json")
    assert prices.table() == {} and prices.problem is None


def test_a_model_with_two_prices_still_gets_the_old_price_warning():
    facts = {**_facts(dear=DEAR, cheap=CHEAP), "generatedAt": "2026-12-24"}
    for provider, day in (("dear", "2026-01-01"), ("cheap", "2026-12-20")):
        facts["providers"][provider]["sources"] = {"page": {"url": "https://example.com", "fetched": day}}
        facts["providers"][provider]["models"]["m"]["sources"] = {"price": "page"}
    assert "the price of x was read 358 days ago" in (stale_warning(facts, dt.date(2026, 12, 25), {"x": "open-120b"}) or "")
