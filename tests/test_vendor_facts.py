# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The price samples in the docs against docs/vendor-facts.json, which says what the providers' pages gave and when.

A sample gets copied into someone's prices.json, so a stale one moves their caps. No network: the age of the facts is
checked at a release (scripts/release_grade.py), so that a normal day's tests don't fail because time has passed."""
import json
from pathlib import Path

import pytest
import yaml

from trioditis_metrics.prices import Prices

ROOT = Path(__file__).resolve().parent.parent
FACTS_FILE = ROOT / "docs" / "vendor-facts.json"
FACTS = {k: v for k, v in json.loads(FACTS_FILE.read_text(encoding="utf-8")).items() if not k.startswith("_")}
IDS = {name: m["id"] for name, m in yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))["models"].items()}
PLACES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")), ROOT / "trioditis" / "pricefacts.py",
          ROOT / "trioditis_metrics" / "prices.py"]


def samples(text: str):
    """Every {"claude-...": {...}} in a text, wherever it stands."""
    at = text.find('{"claude-')
    while at >= 0:
        yield json.JSONDecoder().raw_decode(text, at)[0]
        at = text.find('{"claude-', at + 1)


def differences(sample: dict) -> list[str]:
    out = []
    for name, entry in sample.items():
        said = FACTS.get(IDS.get(name, name), {})
        for where, given, facts in ((name, entry, said), *((f"{name}.{k}", entry[k], said.get(k) or {})
                                                           for k in ("long_context", "fast") if k in entry)):
            out += [f"{where}.{k} is {v}, the provider's page says {facts.get(k)}" for k, v in given.items()
                    if not isinstance(v, dict) and not k.startswith("_") and v != facts.get(k)]
    return out


def test_every_price_sample_is_what_the_providers_page_says():
    found = [(p.name, s) for p in PLACES for s in samples(p.read_text(encoding="utf-8"))]
    assert len(found) >= 6, "the samples moved: tell PLACES where"
    assert [f"{place}: {d}" for place, s in found for d in differences(s)] == []


@pytest.mark.parametrize("wrong", [{"input": 3.0, "output": 15.0}, {"input": 0, "output": 0}])
def test_a_stale_or_empty_sample_is_named(wrong):
    [sample] = samples("text " + json.dumps({"claude-sonnet": wrong}) + " text")
    assert len(differences(sample)) == 2


def test_the_facts_are_a_prices_file_with_sources_and_dates():
    prices = Prices(FACTS_FILE)
    assert prices.table() and prices.problem is None
    for model, row in FACTS.items():
        assert not prices.free(model) and row["_source"].startswith("https://") and row["_fetched"], model
