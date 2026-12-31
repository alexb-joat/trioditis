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

from tests.test_trioditis import body, cfg, make_client, not_ollama, ok
from trioditis import __main__ as cli
from trioditis_metrics import guard as guard_mod
from trioditis_metrics import prices as prices_mod
from trioditis_metrics.db import DatabaseUrl, MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.home import FileMistake, unusable
from trioditis_metrics.prices import Prices

CONFIG = """\
providers:
  here: {base_url: "http://127.0.0.1:9/v1", local: true}
  cloud: {base_url: "http://127.0.0.1:9/v1", api_key_env: CLOUD_KEY}
models:
  small: {provider: here, id: small}
  big: {provider: cloud, id: big}
routes:
  plain: {models: [big, small], description: "anything"}
default_route: plain
"""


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


@pytest.mark.parametrize("text", ['{}', '{"daily_usd": null}', '{"daily_usd": 0, "monthly_usd": Infinity}', '{"providers": null, "_note": "mine"}'])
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


def test_check_shows_the_caps_and_what_holds_them(caps_file, prices_file):
    assert cli._caps_lines() == [f"spending caps for cloud: $1 a day, $15 a month (defaults; no {caps_file})"]
    caps_file.write_text('{"daily": 0.1, "monthly_usd": 7.5, "_note": "x"}', encoding="utf-8")
    (held,) = cli._caps_lines()
    assert held.startswith("warning: cloud calls are held:") and str(caps_file) in held
    assert '"daily"' in held and "daily_usd" in held and '"_note"' not in held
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



@pytest.mark.parametrize("text, says", [
    ('{"daily": 0.1, "monthly": 1}', ('"daily"', '"monthly"')), ('{"Daily_USD": 0.1}', ('"Daily_USD"',)),
    ('{"assume_unpriced": 1}', ('"assume_unpriced"',)), ('{"cloud": {"daily_usd": 1}}', ('"cloud"',)),
    ('{"providers": {"cloud": {"daily": 1}}}', ('"providers.cloud.daily"',)),
    ('{"daily_usd": 0.1, "daily_usd": 100}', ('"daily_usd" is written twice',)),
    ('{"providers": {"cloud": {"daily_usd": 0}, "cloud": {}}}', ('"cloud" is written twice',))])
def test_a_budget_key_that_would_be_ignored_holds_cloud_calls_and_is_named(tmp_path, caps_file, text, says):
    caps_file.write_text(text, encoding="utf-8")
    reason = BudgetGuard(MetricsDB(tmp_path / "m.db")).check("cloud")
    assert reason and all(s in reason for s in says) and str(caps_file) in reason
    assert any(line.startswith("warning: cloud calls are held:") for line in cli._caps_lines())


@pytest.mark.parametrize("name", ["Cloud", "CLOUD", "cloud "])
def test_a_provider_cap_under_a_name_in_the_wrong_case_holds_cloud_calls(tmp_path, caps_file, name):
    caps_file.write_text(json.dumps({"providers": {name: {"daily_usd": 0}}}), encoding="utf-8")
    asked = []
    client = make_client(lambda req: (asked.append(1), ok("x"))[1], cfg(), metrics=MetricsDB(tmp_path / "m.db"),
                         caps=BudgetCaps.load())
    r = client.post("/v1/chat/completions", json=body("hi") | {"model": "big"})
    assert r.status_code == 429 and not asked and f"providers.{name}" in r.json()["error"]["message"]
    held = [line for line in cli._caps_lines(providers=("local", "cloud")) if line.startswith("warning: cloud calls are held")]
    assert held and f"providers.{name}" in held[0]


def test_a_cap_for_a_provider_the_config_lacks_is_shown_and_holds_nothing(tmp_path, caps_file):
    caps_file.write_text('{"providers": {"clodu": {"daily_usd": 0}, "anthropic": {"daily_usd": 1}}}', encoding="utf-8")
    client = make_client(lambda req: ok("x"), cfg(), metrics=MetricsDB(tmp_path / "m.db"), caps=BudgetCaps.load())
    assert client.post("/v1/chat/completions", json=body("hi") | {"model": "big"}).status_code == 200
    lines = "\n".join(cli._caps_lines(providers=("local", "cloud")))
    assert "providers.clodu" in lines and "providers.anthropic" not in lines and "held" not in lines


@pytest.mark.parametrize("price, says", [
    ({"in": 3, "out": 15}, ('"big.in"', '"big.out"')), ({}, ("big has neither",)), (3, ("big is 3",)), ([3, 15], ("big is [3, 15]",)),
    ({"input": 3, "outptu": 15}, ('"big.outptu"',)), ({"Input": 3, "Output": 15}, ('"big.Input"',)),
    ({"input": "$3", "output": 15}, ('big.input is "$3"',)), ({"input": 3, "output": None}, ("big.output is null",)),
    ({"input": -1, "output": 1}, ("big.input is -1",)), ({"input": True, "output": 1}, ("big.input is true",)),
    ({"input": 3, "output": 15, "long_contxt": {}}, ('"big.long_contxt"',)),
    ({"input": 3, "output": 15, "long_context": 5}, ("big.long_context is 5",)),
    ({"input": 3, "output": 15, "long_context": {"input": 6, "output": 30}}, ("big.long_context.threshold",)),
    ({"input": 3, "output": 15, "long_context": {"threshold": "100", "input": 6}}, ('big.long_context.threshold is "100"',)),
    ({"input": 3, "output": 15, "long_context": {"threshold": 100, "in": 6}}, ('"big.long_context.in"',))])
def test_a_price_written_wrong_holds_cloud_calls_and_is_named(tmp_path, caps_file, prices_file, price, says):
    prices_file.write_text(json.dumps({"big": price}), encoding="utf-8")
    asked = []
    client = make_client(lambda req: (asked.append(1), ok("x"))[1], cfg(), metrics=MetricsDB(tmp_path / "m.db"),
                         prices=Prices(prices_file))
    r = client.post("/v1/chat/completions", json=body("hi") | {"model": "big"})
    message = r.json()["error"]["message"]
    assert r.status_code == 429 and not asked and all(s in message for s in says) and str(prices_file) in message
    held = [line for line in cli._caps_lines() if line.startswith("warning: cloud calls are held")]
    assert held and all(s in held[0] for s in says)


def test_a_model_priced_twice_holds_cloud_calls_and_keeps_the_price_it_had(prices_file):
    prices_file.write_text('{"big": {"input": 30, "output": 150}, "big": {"input": 1, "output": 1}}', encoding="utf-8")
    table = Prices(prices_file)
    assert table.estimate("big", 1_000_000, 0) == 1.0 and '"big" is written twice' in table.problem


def test_a_mistake_in_one_entry_leaves_the_prices_that_counted_still_counting(prices_file):
    # The Claude Code passthrough is never held, so dropping the table would count these calls as $0.
    prices_file.write_text('{"big": {"input": 3, "outptu": 15}, "small": {"input": 1, "output": 1}}', encoding="utf-8")
    table = Prices(prices_file)
    assert (table.estimate("big", 1_000_000, 0), table.estimate("small", 1_000_000, 0)) == (3.0, 1.0) and table.problem


@pytest.mark.parametrize("data", [
    {"_note": "mine", "big": {"input": "3", "output": 15, "_source": "x", "_fetched": "2026-01-01"}},
    {"big": {"input": 0, "output": 0}, "embed": {"input": 2}, "other-model": {"output": 4}},
    {"big": {"input": 1, "output": 2, "long_context": {"threshold": 100, "input": 2, "output": 4}}, "_x": 5},
    {"big": {"input": 1, "output": 2, "long_context": None}}, {}])
def test_prices_that_were_right_stay_right(prices_file, data):
    prices_file.write_text(json.dumps(data), encoding="utf-8")
    table = Prices(prices_file)
    table.table()
    assert table.problem is None



@pytest.mark.parametrize("note", ['{"big": 1, "big": 2}', '[{"a": 1, "a": 2}]', '{"x": {"daily_usd": 2, "daily_usd": 5}}'])
def test_a_key_written_twice_inside_a_note_holds_nothing(caps_file, prices_file, note):
    prices_file.write_text('{"big": {"input": 3, "output": 15, "_was": NOTE}, "_old": NOTE}'.replace("NOTE", note), encoding="utf-8")
    caps_file.write_text('{"daily_usd": 1, "_old": NOTE}'.replace("NOTE", note), encoding="utf-8")
    table = Prices(prices_file)
    table.table()
    assert (table.problem, BudgetCaps.load().problem) == (None, None)



def test_a_note_under_providers_is_a_note(caps_file):
    caps_file.write_text('{"providers": {"_note": "caps per provider", "cloud": {"daily_usd": 2}}}', encoding="utf-8")
    caps = BudgetCaps.load()
    assert (caps.problem, caps.providers) == (None, {"cloud": {"daily_usd": 2.0}})



@pytest.mark.parametrize("entry, says", [
    ('{"input": 3, "output": 15, "long_context": {"threshold": 100, "input": 6}}', "big.long_context has no output"),
    ('{"input": 3, "output": 15, "long_context": {"threshold": 100, "output": 30}}', "big.long_context has no input")])
def test_a_tier_that_drops_a_side_the_price_has_holds_cloud_calls(prices_file, entry, says):
    prices_file.write_text(f'{{"big": {entry}}}', encoding="utf-8")
    table = Prices(prices_file)
    table.table()
    assert says in table.problem
    prices_file.write_text('{"big": {"input": 2, "long_context": {"threshold": 100, "input": 4}}}', encoding="utf-8")
    os.utime(prices_file, (1, 1))
    table.table()
    assert table.problem is None  # an embeddings model has no output price in either



HUGE = "1" + "0" * 400


@pytest.mark.parametrize("entry, says", [
    ('{"input": 3, "output": 15, "long_context": {"threshold": HUGE, "input": 6, "output": 30}}'.replace("HUGE", HUGE), "threshold is 1000"),
    ('{"input": HUGE, "output": 15}'.replace("HUGE", HUGE), "big.input is 1000")])
def test_a_price_file_number_too_big_to_use_is_a_mistake_not_a_crash(prices_file, entry, says):
    prices_file.write_text(f'{{"big": {entry}}}', encoding="utf-8")
    table = Prices(prices_file)
    table.estimate("big", 1000, 1000)
    assert says in table.problem



@pytest.mark.parametrize("text", ['{"daily_usd": HUGE}', '{"assume_output_tokens": HUGE}', '{"providers": {"cloud": {"daily_usd": HUGE}}}'])
def test_a_cap_too_big_to_use_is_a_mistake_not_a_crash(caps_file, text):
    caps_file.write_text(text.replace("HUGE", HUGE), encoding="utf-8")
    assert "is 1000" in BudgetCaps.load().problem



def test_check_says_a_cap_under_anthropic_misses_a_provider_written_in_other_capitals(caps_file, prices_file):
    caps_file.write_text('{"providers": {"anthropic": {"daily_usd": 0}}}', encoding="utf-8")
    lines = "\n".join(cli._caps_lines(providers=("Anthropic",)))
    assert 'providers.anthropic does not cap the calls of "Anthropic"' in lines and "held" not in lines
    assert "does not cap" not in "\n".join(cli._caps_lines(providers=("anthropic",)))


def test_a_side_priced_at_zero_needs_no_price_in_the_tier(prices_file):
    prices_file.write_text('{"embed": {"input": 2, "output": 0, "long_context": {"threshold": 100, "input": 4}}}', encoding="utf-8")
    table = Prices(prices_file)
    assert (table.estimate("embed", 1_000_000, 0), table.problem) == (4.0, None)


@pytest.mark.parametrize("output, takes_the_facts", [(10, False), (0, True)])
def test_prices_import_keeps_an_input_only_tier_without_crashing_or_writing_a_held_file(prices_file, output, takes_the_facts):
    from trioditis.pricefacts import plan_import
    own = {"input": 2, "long_context": {"threshold": 100, "input": 4}}
    facts = {"$schema": "provider-facts.v1", "providers": {"p": {"models": {"m": {"apiId": "big-1", "price": {"input": 1, "output": output}}}}}}
    table, changes, _ = plan_import(facts, {"big": "big-1"}, {"big": own})
    prices_file.write_text(json.dumps(table), encoding="utf-8")
    loaded = Prices(prices_file)
    loaded.table()
    assert loaded.problem is None and table["big"]["long_context"] == own["long_context"]
    assert (table["big"]["input"] == 1) is takes_the_facts
    assert takes_the_facts or ("left as it is" in changes[0] and "no output price" in changes[0])


@pytest.mark.parametrize("text", ['{"daily_usd": 1e400}', '{"monthly_usd": -1e400}', '{"providers": {"cloud": {"daily_usd": 1e999}}}'])
def test_a_cap_that_overflows_is_held_not_read_as_no_cap(caps_file, text):
    caps_file.write_text(text, encoding="utf-8")
    assert "_usd is " in BudgetCaps.load().problem
    caps_file.write_text('{"daily_usd": Infinity}', encoding="utf-8")  # written out, it still means no cap
    assert BudgetCaps.load().problem is None


def test_the_prices_message_lists_the_keys_and_how_to_write_a_note(prices_file):
    prices_file.write_text('{"big": {"input": 3, "output": 15, "cached_input": 1, "note": "x"}}', encoding="utf-8")
    table = prices_mod.Prices(prices_file)
    table.table()
    assert 'unknown key "big.cached_input"; unknown key "big.note"' in table.problem
    assert ("the keys are input, output, cache_read, cache_write, cache_write_1h, long_context (in it threshold and the "
            "same prices), fast (in it the same prices), priority and ultrafast (in them the same prices and "
            "long_context), and one starting with _ is a note") in table.problem
    prices_file.write_text('{"big": {"output": 15, "input": "$3"}}', encoding="utf-8")
    os.utime(prices_file, (1, 1))
    table.table()
    assert table.problem and "the keys are" not in table.problem


@pytest.mark.parametrize("mistake", ["budget", "prices", None])
def test_serve_says_at_its_start_that_cloud_calls_are_held(tmp_path, monkeypatch, capsys, caps_file, prices_file, mistake):
    """With a local model in the route its answers hide the hold, so nothing else would tell."""
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    if mistake == "budget":
        caps_file.write_text('{"daily": 1}', encoding="utf-8")
    if mistake == "prices":
        prices_file.write_text('{"big": {"in": 3}}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "data"))
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_check_port_free", lambda *a: None)
    cli.main(["--config", str(tmp_path / "config.yaml"), "serve"])
    held = [line for line in capsys.readouterr().err.splitlines() if "cloud calls are held" in line]
    assert len(held) == (mistake is not None) and all(line.startswith("warning: ") for line in held)


@pytest.mark.parametrize("entry, warned", [
    ({"input": 0, "output": 0}, True), ({"input": "0", "output": 0.0, "cache_read": 0}, True), ({"output": 0}, True),
    ({"input": 0, "output": 0, "long_context": {"threshold": 5, "input": 1, "output": 2}}, True),
    ({"input": 0, "output": 15}, False), ({"input": 3, "output": 15}, False)])
def test_a_cloud_price_of_nothing_is_said_by_check_and_serve(prices_file, monkeypatch, entry, warned):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    prices_file.write_text(json.dumps({"big": entry, "old": {"input": 0, "output": 0}}), encoding="utf-8")
    lines = [line for line in cli._caps_lines(free=cli._free(cfg())) if "price of $0" in line]
    assert len(lines) == warned and not any(" for old " in line for line in lines)  # no model has this name
    assert not warned or (lines[0].startswith("warning: ") and "for big in" in lines[0] and "can't stop" in lines[0])


@pytest.mark.parametrize("model_id, price, said", [
    ("big-model", {"input": 0, "output": 0}, True), ("lab/model:free", {"input": 0, "output": 0}, False),
    ("big-model", {"input": 3, "output": 15}, False)])
def test_a_call_and_a_dry_run_say_that_a_cloud_price_is_nothing(prices_file, tmp_path, monkeypatch, model_id, price, said):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    prices_file.write_text(json.dumps({"big": price}), encoding="utf-8")
    config = cfg(routes={"c": {"models": ["big"]}}, default_route="c",
                 models={"big": {"provider": "cloud", "id": model_id}, "coder": {"provider": "local", "id": "qwen-coder"}},
                 logging={"path": str(tmp_path / "decisions.jsonl")})
    client = make_client(not_ollama(lambda r: ok("big")), config, prices=prices_mod.Prices(prices_file))
    dry = client.post("/v1/route", json=body("hi")).json()["reasons"]
    assert [r for r in dry if "$0" in r] == (["big has a price of $0 in prices.json: its calls count nothing toward the "
                                              "spending caps"] if said else [])
    assert client.post("/v1/chat/completions", json=body("hi")).status_code == 200
    logged = json.loads((tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert [r for r in logged["reasons"] if "$0" in r] == [r for r in dry if "$0" in r]
    assert cli._free(config) == (["big"] if said else [])
