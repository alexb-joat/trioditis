# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A figure from the provider that can't be the whole call (0 tokens, or one sent early in a stream that then broke
off) does not lower what counts against the spending caps below the estimate."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_caps_with_retries import ANSWER, SSE, Setup, _env, broken, event, usd  # noqa: F401
from tests.test_gate import KEYED, client_for, home, make_app, wire  # noqa: F401
from trioditis_metrics.db import MetricsDB

ZERO = {"prompt_tokens": 0, "completion_tokens": 0}
EARLY = {"prompt_tokens": 4, "completion_tokens": 1}
WORD = event(choices=[{"index": 0, "delta": {"content": "word " * 80}}])  # 200 tokens as sized on the high side (router.token_weight), $0.12
DONE = event(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])


@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_that_reports_no_tokens_counts_its_estimate(tmp_path, stream):
    reply = (httpx.Response(200, content=WORD + DONE + event(choices=[], usage=ZERO) + b"data: [DONE]\n\n",
                            headers=SSE) if stream else httpx.Response(200, json={**ANSWER, "usage": ZERO}))
    s = Setup(tmp_path, {"first": reply})
    assert s.ask(stream=stream).status_code == 200
    assert s.spent() == usd(0.6) and s.last_line()["usage_missing"] is True


def test_a_stream_cut_after_an_early_figure_counts_what_was_streamed(tmp_path):
    s = Setup(tmp_path, {"first": broken(event(choices=[], usage=EARLY), WORD, WORD)})
    s.ask(stream=True)
    assert s.spent() == pytest.approx(0.24, abs=0.001) and s.last_line()["usage_missing"] is True


def test_a_cut_stream_keeps_the_reported_figure_when_it_is_the_higher_one(tmp_path):
    s = Setup(tmp_path, {"first": broken(WORD, event(choices=[], usage={"prompt_tokens": 4, "completion_tokens": 900}))})
    s.ask(stream=True)
    assert s.spent() == usd(0.54) and "usage_missing" not in s.last_line()


def test_a_finished_answer_keeps_a_figure_below_the_estimate(tmp_path):
    s = Setup(tmp_path, {"first": httpx.Response(200, content=WORD + DONE + event(choices=[], usage=EARLY)
                                                 + b"data: [DONE]\n\n", headers=SSE)})
    s.ask(stream=True)
    assert s.spent() == usd(0.0006) and "usage_missing" not in s.last_line()


# ------------------------------------------------------------------ Claude Code calls billed to an API key


@pytest.mark.parametrize("tokens, dollars", [(0, 0.1), (9, 0.000909)])
def test_a_call_on_a_key_that_reports_no_tokens_counts_its_estimate(home, tokens, dollars):  # noqa: F811
    usage = {"input_tokens": tokens, "output_tokens": tokens}
    reply = {"id": "msg_x", "type": "message", "role": "assistant", "model": "claude-x-1", "content": [], "usage": usage}
    app, _ = make_app(home, lambda req: wire(200, json.dumps(reply).encode(), **{"content-type": "application/json"}))
    (home / "prices.json").write_text('{"claude-x-1": {"input": 1.0, "output": 100.0}}', encoding="utf-8")
    sent = {"model": "claude-x-1", "max_tokens": 1000, "messages": [{"role": "user", "content": "hi"}]}
    assert client_for(app).post("/v1/messages", json=sent, headers=KEYED).status_code == 200
    assert MetricsDB(home / "metrics.db").spend_today() == usd(dollars)
