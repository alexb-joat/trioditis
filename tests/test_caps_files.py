# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""budget.json and prices.json with a mistake in them. A cap nobody can read can't hold, so cloud calls wait until
the file is right: before, a stray comma silently put the default caps in place of yours, or priced every call at $0."""
from __future__ import annotations

import json
import os
import sqlite3
import sys

import pytest

from tests.test_trioditis import body, cfg, make_client, ok
from trioditis import __main__ as cli
from trioditis_metrics import guard as guard_mod
from trioditis_metrics import prices as prices_mod
from trioditis_metrics.db import DatabaseUrl, MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.home import FileMistake, unusable
from trioditis_metrics.prices import Prices


@pytest.fixture
def caps_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")  # cfg()'s cloud provider
    path = tmp_path / "budget.json"
    monkeypatch.setattr(guard_mod, "DEFAULT_CONFIG_PATH", path)
    return path


@pytest.fixture
def prices_file(tmp_path, monkeypatch):
    path = tmp_path / "prices.json"
    monkeypatch.setattr(prices_mod, "DEFAULT_PRICES_PATH", path)
    return path


@pytest.mark.parametrize("text, says", [
    ('{"daily_usd": 0.1,}', "line 1"), ("", "empty"), ("not json", "line 1"), ("[1]", "{"),
    ('{"daily_usd": "0.1"}', 'daily_usd is "0.1"'), ('{"daily_usd": true}', "daily_usd is true"),
    ('{"monthly_usd": NaN}', "monthly_usd is NaN"), ('{"assume_unpriced_usd": Infinity}', "assume_unpriced_usd is Infinity"),
    ('{"assume_output_tokens": Infinity}', "assume_output_tokens is Infinity"), ('{"assume_output_tokens": -5}', "assume_output_tokens is -5"),
    ('{"providers": ["cloud"]}', "providers"), ('{"providers": {"cloud": 5}}', "providers.cloud"),
    ('{"providers": {"cloud": {"daily_usd": "2"}}}', 'providers.cloud.daily_usd is "2"')])
def test_a_budget_file_with_a_mistake_holds_cloud_calls_and_names_it(tmp_path, caps_file, text, says):
    caps_file.write_text(text, encoding="utf-8")
    guard = BudgetGuard(MetricsDB(tmp_path / "m.db"))
    for reason in (guard.check("cloud"), guard.reserve("cloud", 0.01)[1]):
        assert says in reason and str(caps_file) in reason and "spend can't be counted" in reason
    caps_file.write_text('{"daily_usd": 0.1}', encoding="utf-8")
    assert guard.check("cloud") is None  # right again: no restart


def test_a_file_saved_with_a_byte_order_mark_counts(caps_file):
    caps_file.write_bytes(b"\xef\xbb\xbf" + b'{"daily_usd": 0.1}')  # Windows PowerShell's `Out-File -Encoding utf8`
    caps = BudgetCaps.load()
    assert (caps.daily_usd, caps.problem) == (0.1, None)


@pytest.mark.parametrize("text", ['{}', '{"daily_usd": null}', '{"daily_usd": 0, "monthly_usd": 1e999}', '{"providers": null, "_note": "mine"}'])
def test_what_was_fine_stays_fine(caps_file, text):
    caps_file.write_text(text, encoding="utf-8")
    assert BudgetCaps.load().problem is None


def test_a_file_that_cannot_be_opened_is_not_a_missing_one(caps_file):
    assert BudgetCaps.load().problem is None  # none there: the documented defaults
    caps_file.mkdir()
    assert str(caps_file) in BudgetCaps.load().problem


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions")
def test_a_file_this_user_may_not_read_holds_cloud_calls(caps_file):
    caps_file.write_text('{"daily_usd": 0.1}')
    caps_file.chmod(0)
    assert "ermission" in BudgetCaps.load().problem


@pytest.mark.parametrize("text", ['{"big": {"input": 3, "output": 15},}', "", "[]"])
def test_a_prices_file_with_a_mistake_holds_cloud_calls_and_names_it(tmp_path, caps_file, prices_file, text):
    asked = []
    client = make_client(lambda req: (asked.append(1), ok("x"))[1], cfg(), metrics=MetricsDB(tmp_path / "m.db"), prices=Prices(prices_file))
    prices_file.write_text(text, encoding="utf-8")
    r = client.post("/v1/chat/completions", json=body("hi") | {"model": "big"})
    assert r.status_code == 429 and not asked
    message = r.json()["error"]["message"]
    assert message.startswith("cloud calls are held:") and str(prices_file) in message
    prices_file.write_text('{"big": {"input": 3, "output": 15}}', encoding="utf-8")
    os.utime(prices_file, (1, 1))
    assert client.post("/v1/chat/completions", json=body("hi") | {"model": "big"}).status_code == 200


@pytest.mark.parametrize("price", [{"in": 3, "out": 15}, {}, {"input": float("nan"), "output": 1}, {"input": -1, "output": 1}, {"input": "abc"}])
def test_a_price_that_is_no_price_leaves_the_model_unpriced_not_free(prices_file, price):
    prices_file.write_text(json.dumps({"big": price}), encoding="utf-8")
    assert Prices(prices_file).estimate("big", 1000, 1000) is None
    prices_file.write_text(json.dumps({"big": {"input": 2}}), encoding="utf-8")  # an embeddings model has no output price
    os.utime(prices_file, (1, 1))
    assert Prices(prices_file).estimate("big", 1_000_000, 0) == 2.0


def test_check_shows_the_caps_and_a_key_it_does_not_know(caps_file, prices_file):
    assert cli._caps_lines() == [f"spending caps for cloud: $1 a day, $15 a month (defaults; no {caps_file})"]
    caps_file.write_text('{"daily": 0.1, "monthly_usd": 7.5, "_note": "x"}', encoding="utf-8")
    shown, unknown = cli._caps_lines()
    assert "$1 a day, $7.5 a month" in shown and str(caps_file) in shown
    assert unknown.startswith("warning:") and '"daily"' in unknown and "daily_usd" in unknown and "_note" not in unknown
    caps_file.write_text("{", encoding="utf-8")
    prices_file.write_text("{", encoding="utf-8")
    lines = cli._caps_lines()
    assert len(lines) == 2 and all(line.startswith("warning:") and "cloud calls are held" in line for line in lines)


# What a library says about its own failure stays on this computer: with Postgres it names the host and the user.
LIBRARY_WORDS = 'connection to server at "10.20.30.40" failed: role "ledger_admin" is not permitted to log in'


@pytest.mark.parametrize("fails", ["read", "write"])
def test_a_store_that_fails_is_named_in_the_answer_and_its_own_words_go_to_the_server_log(tmp_path, monkeypatch, capsys, caps_file, fails):
    db = MetricsDB(tmp_path / "m.db")
    guard = BudgetGuard(db)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError(LIBRARY_WORDS)
    if fails == "read":
        monkeypatch.setattr(db, "spend_today", broken)
    else:
        db.write_error = f"OperationalError: {LIBRARY_WORDS}"  # app.py prints this one when the write fails
    for reason in (guard.check("cloud", 0.01), guard.reserve("cloud", 0.01)[1]):
        assert "10.20.30.40" not in reason and "ledger_admin" not in reason
        assert db.place in reason and f"can't be {'read' if fails == 'read' else 'written'}" in reason
        assert "server's log" in reason and "spend can't be counted" in reason and db.remedy in reason
    if fails == "read":
        assert capsys.readouterr().err.count(LIBRARY_WORDS) == 1  # once, not at every request
        monkeypatch.undo()
        assert guard.check("cloud") is None
        monkeypatch.setattr(db, "spend_today", broken)
        assert guard.check("cloud") and LIBRARY_WORDS in capsys.readouterr().err  # a new failure is said again


@pytest.mark.parametrize("fails", ["read", "write"])
def test_a_held_answer_does_not_say_where_the_postgres_server_is(tmp_path, monkeypatch, capsys, caps_file, fails):
    db = MetricsDB(tmp_path / "m.db")
    guard = BudgetGuard(db)
    monkeypatch.setattr(db, "path", DatabaseUrl("postgresql://ledger_admin:pw@db.internal.example:5432/calls"))

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError(LIBRARY_WORDS)
    if fails == "read":
        monkeypatch.setattr(db, "spend_today", broken)
    else:
        db.write_error = f"OperationalError: {LIBRARY_WORDS}"
    for reason in (guard.check("cloud", 0.01), guard.reserve("cloud", 0.01)[1]):
        assert "db.internal.example" not in reason and "5432" not in reason and "ledger_admin" not in reason
        assert reason.startswith("the call record in Postgres can't be ") and "server's log" in reason and db.remedy in reason
    if fails == "read":  # the log stays on this computer, so it says which server
        assert "Postgres at db.internal.example:5432/calls" in capsys.readouterr().err


def test_only_a_sentence_written_here_says_what_is_wrong_with_a_file(tmp_path):
    path = tmp_path / "budget.json"
    assert "daily_usd is true, not a number" in unusable(path, FileMistake("daily_usd is true, not a number"))
    reason = unusable(path, ValueError("text from inside a library"))
    assert "inside a library" not in reason and "ValueError" in reason and str(path) in reason

