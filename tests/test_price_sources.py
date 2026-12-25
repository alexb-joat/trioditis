# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A price file that opens late, and price facts that can't be sure of a price."""
import os

import pytest

from trioditis.pricefacts import plan_import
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
