# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Claude reports advisor, compaction and fallback work only in `usage.iterations`; each part is billed at its
own model's price (read on 25 December 2026):
https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool,
https://platform.claude.com/docs/en/build-with-claude/compaction-threshold and
https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/server-side-fallback.
The provider here is a stand-in, the counts are invented."""
import json
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import create_app
from trioditis.config import parse_config
from trioditis_metrics.db import MetricsDB
from trioditis_metrics.guard import BudgetCaps, BudgetGuard
from trioditis_metrics.prices import Prices

PRICES = {"claude-sonnet-5-5": {"input": 2, "output": 10}, "claude-opus-5-6": {"input": 4, "output": 20}}
CONFIG = {"providers": {"home": {"base_url": "http://localhost:11434/v1", "local": True}},
          "models": {"near": {"provider": "home", "id": "small:1b"}}, "default_route": "chat",
          "routes": {"chat": {"models": ["near"]}}}
KEY = {"x-api-key": "invented", "anthropic-version": "2023-06-01"}


def part(kind, tokens_in, out, model=None):
    return {"type": kind, "input_tokens": tokens_in, "output_tokens": out, **({"model": model} if model else {})}


ADVISOR = ({"input_tokens": 2000, "output_tokens": 500},
           [part("message", 2000, 500), part("advisor_message", 150_000, 4000, "claude-opus-5-6")])
COMPACTION = ({"input_tokens": 0, "output_tokens": 0}, [part("compaction", 180_000, 4000)])
FALLBACK = ({"input_tokens": 1000, "output_tokens": 200},
            [part("message", 3000, 0, "claude-opus-5-6"), part("fallback_message", 1000, 200, "claude-sonnet-5-5")])


def reply(usage, iterations, stream, model="claude-sonnet-5-5"):
    message = {"id": "msg_invented", "type": "message", "role": "assistant", "model": model,
               "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
    whole = {**usage, "iterations": iterations}
    if not stream:
        return _raw(json.dumps({**message, "usage": whole}), "application/json")
    events = [{"type": "message_start", "message": {**message, "content": [],
                                                     "usage": {"input_tokens": usage["input_tokens"], "output_tokens": min(1, usage["output_tokens"])}}},
              {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": whole},
              {"type": "message_stop"}]
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return _raw(text, "text/event-stream")


def _raw(text, content_type):
    """An answer the passthrough can relay as raw bytes: not read yet."""
    async def body():
        yield text.encode()
    return httpx.Response(200, content=body(), headers={"content-type": content_type})


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(answer, prices) -> the recorded (cost, unpriced, tokens_in, tokens_out) rows."""
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    opened = []

    def go(answer, prices=PRICES):
        (tmp_path / "prices.json").write_text(json.dumps(prices), encoding="utf-8")
        metrics = MetricsDB(tmp_path / f"m{len(opened)}.db")
        opened.append(metrics)
        app = create_app(parse_config(CONFIG), transport=httpx.MockTransport(
            lambda req: answer if req.url.path == "/v1/messages" else httpx.Response(200, json={})), metrics=metrics,
                         prices=Prices(tmp_path / "prices.json"),
                         budget=BudgetGuard(metrics, BudgetCaps(daily_usd=100)))
        with TestClient(app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 5000)) as client:
            got = client.post("/v1/messages", headers=KEY, json={"model": "claude-sonnet-5-5", "max_tokens": 1000,
                                                                 "messages": [{"role": "user", "content": "hi"}]})
            assert got.status_code == 200
        with closing(metrics.conn.execute("SELECT cost, unpriced, tokens_in, tokens_out FROM calls")) as cur:
            return [tuple(r) for r in cur.fetchall()]
    yield go
    for m in opened:
        m.close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("answer, cost, tokens", [
    (ADVISOR, 0.689, (152_000, 4500)),
    (COMPACTION, 0.4, (180_000, 4000)),
    (FALLBACK, 0.016, (4000, 200)),
])
def test_each_part_counts_at_its_own_models_price(run, answer, cost, tokens, stream):
    assert run(reply(*answer, stream)) == [(cost, 0, *tokens)]


def test_a_part_without_a_price_is_marked_and_the_rest_counts(run, capsys):
    rows = run(reply(*ADVISOR, False), prices={"claude-sonnet-5-5": PRICES["claude-sonnet-5-5"]})
    assert rows == [(0.009, 1, 152_000, 4500)]
    assert "claude-opus-5-6" in capsys.readouterr().err


def test_no_part_with_a_price_is_unknown_not_zero(run):
    assert run(reply(*ADVISOR, False), prices={}) == [(None, 1, 152_000, 4500)]


def test_plain_iterations_count_as_the_top_level_says(run):
    usage = {"input_tokens": 3000, "output_tokens": 600}
    iterations = [part("message", 1000, 100), part("message", 2000, 500)]
    assert run(reply(usage, iterations, False)) == [(0.012, 0, 3000, 600)]
