# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A dearer `service_tier` (OpenAI's Fast and Ultrafast, Gemini's priority) counts at its own price.

The answer's `service_tier` names the tier the provider used (read on 25 December 2026):
https://developers.openai.com/api/docs/guides/fast-mode and
https://ai.google.dev/gemini-api/docs/priority-inference. The provider here is a stand-in."""
import json
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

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
    opened = []

    def go(body=None, price=None, reply=answer, caps=None, url="https://api.openai.com/v1"):
        sent = []
        (tmp_path / "prices.json").write_text(json.dumps({"big": price or STANDARD}), encoding="utf-8")

        def upstream(req):
            sent.append(json.loads(req.content))
            return reply()
        metrics = MetricsDB(tmp_path / f"m{len(opened)}.db")
        opened.append(metrics)
        app = create_app(parse_config(config(url)), transport=httpx.MockTransport(upstream), metrics=metrics,
                         prices=Prices(tmp_path / "prices.json"),
                         budget=BudgetGuard(metrics, BudgetCaps(**(caps or {"daily_usd": 100}))))
        with TestClient(app, base_url="http://127.0.0.1:8787") as client:
            got = client.post("/v1/chat/completions", json={"model": "big", "messages": HELLO, **(body or {})})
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
