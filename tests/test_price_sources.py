# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A price file that opens late, and price facts that can't be sure of a price."""
import datetime as dt
import json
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


GOOD = '{"big": {"input": 3, "output": 15}, "small": {"input": 1, "output": 5}}'


def _saver(path):
    """Saves a text as the price file, each time under another file time."""
    times = iter(range(1, 100))

    def save(text):
        path.write_text(text, encoding="utf-8")
        os.utime(path, (t := next(times), t))
    return save


@pytest.mark.parametrize("text, big, small", [
    (GOOD + ",", 3, 1), ("", 3, 1), ("[]", 3, 1),
    ('{"big": {"input": -1, "output": 15}, "small": {"input": 2, "output": 5}}', 3, 2),
    ('{"big": {"input": 5, "outptu": 25}, "small": {"input": 1, "output": 5}}', 5, 1),
    ('{"big": {"input": 2, "outptu": 25}, "small": {"input": 1, "output": 5}}', 3, 1),
    ('{"big": "dear", "small": {"input": 1, "output": 5}}', 3, 1),
    ('{"big": {"input": 0, "input": 0, "output": 15}, "small": {"input": 0, "output": 0}}', 3, 1),
    ('{"small": {"input": -1}}', 3, 1),
], ids=["a stray comma", "empty", "a list", "a negative price", "a misspelt key, dearer", "a misspelt key, cheaper",
        "no entry", "a key twice", "an entry gone"])
def test_a_mistake_saved_while_running_leaves_the_last_good_price_of_each_entry(tmp_path, text, big, small):
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    save(GOOD)
    assert prices.estimate("big", 1_000_000, 0) == 3 and prices.problem is None
    for wrong in (text, "{" + text, text):  # wrong again, in another way, and back
        save(wrong)
        assert (prices.estimate("big", 1_000_000, 0), prices.estimate("small", 1_000_000, 0)) == (big, small)
        assert "can't be used" in prices.problem and "the last good prices" in prices.problem
    save('{"big": {"input": 4, "output": 20}}')  # put right: this file alone counts again
    assert prices.estimate("big", 1_000_000, 0) == 4 and prices.estimate("small", 1, 0) is None and prices.problem is None


def test_a_file_wrong_from_the_start_has_no_last_good_price(tmp_path):
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    save('{"big": {"input": -1, "output": 15}, "small": {"input": 1, "output": 5}}')
    assert prices.estimate("big", 1, 0) is None and prices.estimate("small", 1_000_000, 0) == 1
    assert "can't be used" in prices.problem and "last good" not in prices.problem


def test_a_price_file_taken_away_is_no_mistake_and_leaves_no_price(tmp_path):
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    save(GOOD)
    assert prices.table()
    (tmp_path / "prices.json").unlink()
    assert prices.table() == {} and prices.problem is None


def test_the_router_reads_the_prices_when_it_starts(tmp_path):
    """A mistake saved before the first call finds the prices that were good at the start."""
    from tests.test_trioditis import cfg, make_client, ok
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    save(GOOD)
    make_client(lambda req: ok("x"), cfg(), prices=prices)
    save(GOOD + ",")
    assert prices.estimate("big", 1_000_000, 0) == 3


CALL = {"prompt_tokens": 100_000, "completion_tokens": 100_000}
RAISED = {"input": 10, "output": 50, "cach_read": 1}


@pytest.mark.parametrize("raised, usage, cost", [
    (RAISED, {}, 6.0),
    (RAISED, {"speed": "fast"}, 12.0),
    (RAISED, {"service_tier": "priority"}, 15.0),
    (RAISED | {"priority": {"input": 30, "output": 150}}, {"service_tier": "priority"}, 18.0),
    ({"input": 10, "outptu": 50}, {}, 1.0),
], ids=["plain", "fast mode", "a tier at its usual multiple", "a tier with a price", "only one side readable"])
def test_a_raised_price_with_a_mistake_beside_it_counts(tmp_path, raised, usage, cost):
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    save('{"big": {"input": 1, "output": 5}}')
    prices.table()
    save(json.dumps({"big": raised}))
    assert prices.cost("big", False, CALL | usage) == pytest.approx(cost)
    save(json.dumps({"big": raised}) + ",")  # and then nothing can be read: no less than before
    assert prices.cost("big", False, CALL | usage) == pytest.approx(cost)
    save('{"big": {"input": -1}}')  # nor when only this entry can't be
    assert prices.cost("big", False, CALL | usage) == pytest.approx(cost)
    save('{"big": {"input": 2, "output": 5}, "other": {}}')  # an entry put right counts alone, whatever else is wrong
    assert prices.cost("big", False, CALL) == pytest.approx(0.7) and prices.problem


@pytest.mark.parametrize("first", [True, False], ids=["wrong while running", "wrong from the start"])
@pytest.mark.parametrize("entry, cost", [({"input": 1, "outptu": 5}, 0.6), ({"input": 20, "outptu": 5}, 2.0),
                                         ({"input": -1}, 0.6)], ids=["cheaper", "dearer", "unreadable"])
def test_a_wrong_entry_under_the_providers_id_never_counts_less_than_the_name(tmp_path, first, entry, cost):
    save, prices = _saver(tmp_path / "prices.json"), Prices(tmp_path / "prices.json")
    good = {"claude-haiku-4-5": {"input": 1, "output": 5}}
    if first:
        save(json.dumps(good))
        prices.table()
    save(json.dumps(good | {"claude-haiku-4-5-20251001": entry}))
    assert prices.cost_by_any_name("claude-haiku-4-5-20251001", [], CALL, 0.0) == pytest.approx(cost)
    save(json.dumps(good | {"claude-haiku-4-5-20251001": {"input": 0.5, "output": 0}}))  # right: it counts as it is
    assert prices.cost_by_any_name("claude-haiku-4-5-20251001", [], CALL, 0.0) == pytest.approx(0.05)
