# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A dearer `service_tier` (OpenAI's Fast and Ultrafast, Gemini's priority) counts at its own price.

The answer's `service_tier` names the tier the provider used (read on 25 December 2026):
https://developers.openai.com/api/docs/guides/fast-mode and
https://ai.google.dev/gemini-api/docs/priority-inference. The provider here is a stand-in."""
import json
import math
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis import billedfields
from trioditis.app import _clean_usage, create_app
from trioditis.config import parse_config
from trioditis.pricefacts import keep_own_tier
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices

STANDARD = {"input": 2, "output": 10}
FAST = {"input": 4, "output": 20}
USED = {"prompt_tokens": 100_000, "completion_tokens": 20_000, "total_tokens": 120_000}  # $0.40 standard, $0.80 fast
HELLO = [{"role": "user", "content": "hello"}]
NO_CAP = {"daily_usd": math.inf, "monthly_usd": math.inf}  # as {"daily_usd": Infinity, ...} in budget.json reads


def config(url="https://api.openai.com/v1"):
    return {"providers": {"cloud": {"base_url": url, "api_key_env": "CLOUD_KEY"}},
            "models": {"big": {"provider": "cloud", "id": "gpt-x", "context_tokens": 200_000}},
            "default_route": "chat", "routes": {"chat": {"models": ["big"]}}}


def answer(tier=None, stream=False):
    top = {"id": "x", **({"service_tier": tier} if tier else {})}
    if not stream:
        return httpx.Response(200, json={**top, "object": "chat.completion", "usage": USED, "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]})
    events = [{**top, "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]},
              {**top, "choices": [], "usage": USED}]
    text = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream"})


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(body, price=..., reply=...) -> (the answer, how many calls were sent, the recorded rows)."""
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLOUD_KEY", "sk-test-cloud")
    monkeypatch.setattr(billedfields, "_said", set())  # a warning is printed once per process
    opened = []

    def go(body=None, price=None, reply=answer, caps=None, url="https://api.openai.com/v1", cfg=None,
           path="chat/completions", table=None, sent_to=None):
        sent = [] if sent_to is None else sent_to
        table = table or ({} if price == {} else {"big": price or STANDARD})
        (tmp_path / "prices.json").write_text(json.dumps(table), encoding="utf-8")

        def upstream(req):
            sent.append(json.loads(req.content))
            return reply()
        metrics = MetricsDB(tmp_path / f"m{len(opened)}.db")
        opened.append(metrics)
        app = create_app(parse_config(cfg or config(url)), transport=httpx.MockTransport(upstream), metrics=metrics,
                         prices=Prices(tmp_path / "prices.json"),
                         budget=BudgetGuard(metrics, BudgetCaps(**(caps or {"daily_usd": 100}))))
        with TestClient(app, base_url="http://127.0.0.1:8787") as client:
            got = client.post(f"/v1/{path}", json={"model": "big", "messages": HELLO, **(body or {})})
        with closing(metrics.conn.execute("SELECT cost, unpriced FROM calls ORDER BY id")) as cur:
            return got, len(sent), [tuple(r) for r in cur.fetchall()]
    yield go
    for m in opened:
        m.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("asked, answered", [("fast", "priority"), ("priority", "priority"), (None, "fast"),
                                             ("priority", None)])
def test_the_dearer_tier_counts_at_its_price(run, asked, answered, stream):
    body = {"stream": stream, **({"service_tier": asked} if asked else {})}
    got, sent, rows = run(body, price={**STANDARD, "priority": FAST}, reply=lambda: answer(answered, stream))
    assert got.status_code == 200 and sent == 1
    assert rows == [(0.8, 0)]


@pytest.mark.parametrize("asked, answered", [("priority", "default"), ("flex", "flex"), ("auto", "default"),
                                             (None, None)])
def test_the_standard_tier_counts_at_the_standard_price(run, asked, answered):
    got, _, rows = run({"service_tier": asked} if asked else {}, price={**STANDARD, "priority": FAST},
                       reply=lambda: answer(answered))
    assert got.status_code == 200 and rows == [(0.4, 0)]


@pytest.mark.parametrize("tier, key", [("fast", "priority"), ("priority", "priority"), ("ultrafast", "ultrafast")])
def test_a_tier_without_a_price_is_refused_before_it_is_sent(run, tier, key):
    got, sent, _ = run({"service_tier": tier})
    assert got.status_code == 429 and sent == 0
    said = got.json()["error"]["message"]
    assert f'"{key}"' in said and "prices.json" in said and "\n" not in said
    # `auto` would send the same field, and no cap is used up: the two ways out are the price and the field
    assert said.startswith("cloud call refused: ") and said.endswith("or leave service_tier out of the request")
    assert "send model auto" not in said and "budget exceeded" not in said


def test_a_long_prompt_needs_the_tiers_long_price_too(run):
    tiered = {**STANDARD, "long_context": {"threshold": 2, "input": 4, "output": 15}, "priority": FAST}
    got, sent, _ = run({"service_tier": "priority", "messages": [{"role": "user", "content": "word " * 100}]},
                       price=tiered)
    assert got.status_code == 429 and sent == 0


def test_an_unasked_tier_without_a_price_is_not_recorded_as_standard(run, capsys):
    """A project set to Fast answers `priority` to a request without the field."""
    got, _, rows = run(reply=lambda: answer("priority"))
    assert got.status_code == 200 and rows == [(1.0, 1)]  # 2.5 times the standard price (GPT-5.5 Fast), marked
    assert '"priority"' in capsys.readouterr().err


def test_the_dearer_price_is_held_before_the_call(run):
    got, sent, _ = run({"service_tier": "priority", "max_tokens": 20_000}, price={**STANDARD, "priority": FAST},
                       caps={"daily_usd": 0.3})  # the output alone: $0.20 standard, $0.40 fast
    assert got.status_code == 429 and sent == 0


def test_claude_ignores_the_field_so_nothing_is_refused(run):
    got, sent, rows = run({"service_tier": "priority"}, url="https://api.anthropic.com/v1")
    assert got.status_code == 200 and sent == 1 and rows == [(0.4, 0)]


def test_a_misspelt_tier_price_holds_cloud_calls(tmp_path):
    (tmp_path / "p.json").write_text(json.dumps({"big": {**STANDARD, "priority": {"input": 4}}}), encoding="utf-8")
    prices = Prices(tmp_path / "p.json")
    prices.table()
    assert "priority" in (prices.problem or "")


def test_a_price_import_keeps_a_tier_price_written_by_hand():
    merged = keep_own_tier({**STANDARD, "priority": FAST}, {"input": 3, "output": 12})
    assert merged == {"input": 3, "output": 12, "priority": FAST}


@pytest.mark.parametrize("usage, out", [
    ((1000, 500, 41_500), 40_500),  # Gemini: thinking tokens only in the total
    ((1000, None, 9000), 8000),  # all of it thinking
    ((1000, 500, 1500), 500),  # a total that is the sum
    ((1000, 500, 1200), 500),  # a smaller total changes nothing
    ((1000, 500, None), 500),
])
def test_tokens_only_the_total_holds_count_as_output(usage, out):
    given = {k: v for k, v in zip(("prompt_tokens", "completion_tokens", "total_tokens"), usage, strict=True)
             if v is not None}
    assert _clean_usage(given)["completion_tokens"] == out


def test_a_thinking_answer_is_recorded_with_its_thinking(run):
    def thought():
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 41_500}})
    _, _, rows = run(reply=thought)
    assert rows == [(0.407, 0)]


@pytest.mark.parametrize("text, capped", [
    (None, True), ("{}", True), ('{"daily_usd": Infinity}', True), ('{"daily_usd": Infinity, "monthly_usd": Infinity}', False),
    ('{"daily_usd": Infinity, "monthly_usd": Infinity, "providers": {"cloud": {"daily_usd": 5}}}', True),
    ('{"daily_usd": 1e400, "monthly_usd": Infinity}', True), ("{", True)])
def test_no_cap_is_only_infinity_for_both_in_budget_json(tmp_path, text, capped):
    if text is not None:
        (tmp_path / "budget.json").write_text(text, encoding="utf-8")
    assert BudgetCaps.load(tmp_path / "budget.json").in_force is capped


CAPS = [{"daily_usd": 100, "monthly_usd": math.inf}, {"daily_usd": math.inf, "monthly_usd": 100}, {}, {"daily_usd": 0}] + [
    {**NO_CAP, "providers": {name: {key: 100}}} for name in ("cloud", "Cloud", "other") for key in ("daily_usd", "monthly_usd")
] + [{**NO_CAP, "problem": "budget.json can't be used"}]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("price", [STANDARD, {}], ids=["no tier price", "no price at all"])
@pytest.mark.parametrize("caps", CAPS, ids=str)
def test_any_cap_refuses_a_tier_without_a_price(run, caps, price, stream):
    got, sent, _ = run({"service_tier": "priority", "stream": stream}, price=price, caps={**caps, "assume_unpriced_usd": 0.01})
    assert got.status_code == 429 and sent == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("price, answered, row", [
    (STANDARD, "priority", (1.0, 1)), (STANDARD, None, (1.0, 1)),  # 2.5 times the standard price, marked
    (STANDARD, "default", (0.4, 0)),  # the provider used the standard tier, whose price is known
    ({}, "priority", (None, 1))])
def test_without_a_cap_it_is_sent_and_its_cost_is_marked_unknown(run, capsys, price, answered, row, stream):
    got, sent, rows = run({"service_tier": "priority", "stream": stream}, price=price, caps=NO_CAP,
                          reply=lambda: answer(answered, stream))
    assert got.status_code == 200 and sent == 1 and rows == [row]
    assert 'no price for service_tier "priority" on big: its cost is not known' in capsys.readouterr().err


def test_without_a_cap_an_answer_without_usage_is_marked_too(run):
    def silent():
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]})
    for reply in (silent, lambda: httpx.Response(200, json={})):  # and one with no answer in it
        _, _, rows = run({"service_tier": "priority"}, caps=NO_CAP, reply=reply)
        assert rows[0][0] > 0 and rows[0][1] == 1


@pytest.mark.parametrize("tier", ["performance", "scale", " priority", "", ["priority"], {"a": 1}, 1, "x\ny"])
def test_a_tier_nobody_knows_is_refused_under_a_cap(run, tier):
    got, sent, _ = run({"service_tier": tier}, price={**STANDARD, "priority": FAST, "ultrafast": FAST})
    assert got.status_code == 429 and sent == 0
    said = got.json()["error"]["message"]
    assert said.endswith("or leave service_tier out of the request") and "\n" not in said
    got, sent, rows = run({"service_tier": tier}, caps=NO_CAP, reply=lambda: answer())
    assert got.status_code == 200 and sent == 1 and rows == [(2.4, 1)]  # as the dearest tier that is known, marked


@pytest.mark.parametrize("tier", [None, "auto", "default", "standard", "flex", "on_demand", "standard_only"])
def test_a_tier_that_is_not_dearer_passes_under_a_cap(run, tier):
    got, _, rows = run({"service_tier": tier}, reply=lambda: answer("on_demand"))
    assert got.status_code == 200 and rows == [(0.4, 0)]


def test_a_tier_inside_extra_body_does_not_pass_the_caps(run):
    """A gateway may unpack it into the request it sends on."""
    inside = {"extra_body": {"service_tier": "priority"}}
    got, sent, _ = run(inside)
    assert got.status_code == 400 and sent == 0
    got, _, _ = run({**inside, "model": "auto"})
    assert got.status_code == 200 and got.headers["X-Trioditis-Dropped"] == "extra_body"


@pytest.mark.parametrize("tier", [None, "auto", "default", "flex"])
def test_a_tier_inside_extra_body_that_is_not_dearer_is_sent(run, tier):
    kept = {"service_tier": tier, "google": {"thinking_config": {"include_thoughts": True}}}
    sent = []
    got, count, _ = run({"extra_body": kept}, sent_to=sent)
    assert got.status_code == 200 and count == 1 and sent[0]["extra_body"] == kept
    assert "X-Trioditis-Dropped" not in got.headers


@pytest.mark.parametrize("caps, asked", [({"daily_usd": 100}, "gpt-y"), (NO_CAP, "gpt-x")])
def test_a_fallback_model_is_judged_by_its_own_price(run, caps, asked):
    cfg = config()
    cfg["models"]["next"] = {**cfg["models"]["big"], "id": "gpt-y"}
    cfg["routes"]["chat"]["models"] = ["big", "next"]
    prices = {"big": STANDARD, "next": {**STANDARD, "priority": FAST}}
    got, sent, _ = run({"service_tier": "priority", "model": "auto"}, cfg=cfg, caps=caps, table=prices,
                       reply=lambda: answer("priority"))
    assert got.status_code == 200 and sent == 1 and got.headers["X-Trioditis-Upstream-Model"] == asked


def test_a_dry_run_says_the_same(run):
    got, sent, _ = run({"service_tier": "priority"}, path="route")
    assert got.json()["model"] is None and "no price for service_tier" in " ".join(got.json()["reasons"]) and sent == 0
    got, _, _ = run({"service_tier": "priority"}, path="route", caps=NO_CAP)
    assert got.json()["model"] == "big" and "its cost is not known" in " ".join(got.json()["reasons"])


@pytest.mark.parametrize("cap, held", [(2, True), (100, False)])
def test_a_dry_run_holds_the_dearer_tiers_price(run, cap, held):
    """Between the standard price and the tier's, it said yes where the call was refused."""
    body = {"service_tier": "priority", "max_tokens": 150_000}  # $1.50 at the standard price, $3 at the tier's
    price, caps = {**STANDARD, "priority": FAST}, {"daily_usd": cap, "monthly_usd": 1000}
    call, sent, _ = run(body, price=price, caps=caps)
    assert (call.status_code == 429 and sent == 0) if held else call.status_code == 200
    dry, _, _ = run(body, price=price, caps=caps, path="route")
    assert dry.json()["model"] == (None if held else "big")
    assert ("daily cap" in " ".join(dry.json()["reasons"])) is held
    standard, _, _ = run({**body, "service_tier": "auto"}, price=price, caps=caps, path="route")
    assert standard.json()["model"] == "big"
