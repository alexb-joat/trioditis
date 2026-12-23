# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a person meets in their first hour with the README: each test is a place where the published 1.4.0 misled
(23 December 2026, with stand-in servers for Ollama and Anthropic)."""
import time

import pytest

from trioditis.__main__ import main
from trioditis_metrics.db import MetricsDB

from .test_remote_models import run_cli
from .test_trioditis import cfg


@pytest.fixture
def data_folder(tmp_path, monkeypatch):
    """Caps, prices and calls in a folder of the test's own."""
    monkeypatch.delenv("TRIODITIS_DATABASE_URL", raising=False)
    monkeypatch.setattr("trioditis_metrics.prices.DEFAULT_PRICES_PATH", tmp_path / "prices.json")
    monkeypatch.setattr("trioditis_metrics.guard.DEFAULT_CONFIG_PATH", tmp_path / "budget.json")
    return tmp_path


def flat(text: str) -> str:
    return " ".join(text.split())


def usage_of(folder, monkeypatch, capsys, *argv) -> str:
    monkeypatch.setattr("sys.argv", ["trioditis", "usage", "--db", str(folder / "metrics.db"), *argv])
    with pytest.raises(SystemExit) as done:
        main()
    assert not done.value.code
    return flat(capsys.readouterr().out)


# ------------------------------------------------------------------ a key, but no price: the caps can't hold

def test_check_says_the_caps_cannot_hold_a_cloud_model_without_a_price(data_folder, monkeypatch, capsys):
    monkeypatch.setenv("CLOUD_KEY", "made-up")
    out = flat(run_cli(monkeypatch, capsys, cfg(), "check"))
    assert "spending caps for cloud: $1 a day" in out
    assert "warning: no price for big in" in out and "count $0 toward the caps" in out


def test_check_is_quiet_about_prices_when_they_are_there_or_the_key_is_not(data_folder, monkeypatch, capsys):
    monkeypatch.delenv("CLOUD_KEY", raising=False)
    assert "no price" not in run_cli(monkeypatch, capsys, cfg(), "check")  # a model without a key is never called
    monkeypatch.setenv("CLOUD_KEY", "made-up")
    (data_folder / "prices.json").write_text('{"big": {"input": 1, "output": 2}}', encoding="utf-8")
    assert "no price" not in run_cli(monkeypatch, capsys, cfg(), "check")


@pytest.mark.parametrize("budget, counts", [(None, "$0"), ('{"assume_unpriced_usd": 0.05}', "$0.05")])
def test_usage_says_what_a_call_without_a_price_counts_toward_the_caps(data_folder, monkeypatch, capsys, budget, counts):
    if budget:
        (data_folder / "budget.json").write_text(budget, encoding="utf-8")
    db = MetricsDB(data_folder / "metrics.db")
    db.record({"route": "code", "model": "big", "provider": "cloud", "local": False, "status": 200, "unpriced": True,
               "usage": {"prompt_tokens": 20, "completion_tokens": 9}}, ts=time.time())
    db.close()
    out = usage_of(data_folder, monkeypatch, capsys)
    assert "1 cloud call(s) had no price" in out and f"counts {counts} toward the spending caps" in out
