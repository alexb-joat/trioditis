# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The size the caps count for text no provider has counted yet. It must not come out under what a call uses, or calls
slip past a cap: four characters a token was 15% too low for English with Claude's newer tokenizer and up to 77% for
other text. The counts here are Claude Opus 5.6's own for these passages, measured 25 December 2026."""
import gzip
import json

import httpx
import pytest

from tests.test_gate import KEYED, client_for, home, make_app, wire  # noqa: F401 -- home is a fixture
from tests.test_trioditis import _env, body, cfg, make_client, not_ollama, ok  # noqa: F401 -- _env is a fixture
from trioditis.app import _Tail
from trioditis.router import prompt_tokens, token_weight, tokens_of
from trioditis.sentsize import held_prompt_tokens
from trioditis_metrics import BudgetCaps
from trioditis_metrics.prices import Prices

ENGLISH = "The kitchen was closed, but a boy with a notebook sold her a paper cup of something warm.\n"
SERBIAN = "Kuhinja je već bila zatvorena, ali joj je dečak sa sveskom prodao čašu nečeg vrućeg.\n"
RUSSIAN = "Кухня была закрыта, но мальчик с тетрадкой продал ей бумажный стаканчик чего-то горячего.\n"
CODE = 'for box in sorted(boxes, key=lambda b: (-b.weight_kg, b.label)):\n    shelf.boxes.append(box)\n'
NUMBERS = "43445,853.0788,250c5c7fd0,2031-09-11\n"
CHINESE = "厨房已经关门，但一个拿着笔记本的男孩卖给她一杯热饮。\n"


# Characters a token, measured on whole passages of each kind (docs/spending-and-limits.md).
@pytest.mark.parametrize("text, chars_a_token", [(ENGLISH, 3.39), (SERBIAN, 2.14), (CODE, 2.27),
                                                 (RUSSIAN, 2.42), (NUMBERS, 1.64), (CHINESE, 0.90)])
def test_the_count_is_not_under_what_the_model_counted(text, chars_a_token):
    counted = tokens_of(token_weight(text * 50))
    used = len(text) * 50 / chars_a_token
    assert used <= counted <= 2.3 * used
    assert counted > len(text) * 50 // 4


@pytest.mark.parametrize("text", ["", "a", "é", "\ud83d", "\ud83d\ude00", "\x00", "0" * 7])
def test_any_text_has_a_count_that_is_never_under_the_old_one(text):
    assert tokens_of(token_weight(text)) >= -(-len(text) // 4)


def test_the_hold_reads_everything_a_request_sends():
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "a" * 3000}}
    asked = body("b" * 3000, tools=[{"type": "function", "function": {"name": "g", "description": "c" * 3000}}])
    asked["messages"].append({"role": "assistant", "content": None, "tool_calls": [call]})
    assert 4500 <= held_prompt_tokens(asked) - 804 < 4700 and prompt_tokens(asked) < 2400


def test_a_call_that_would_cross_the_cap_is_held(tmp_path):
    (tmp_path / "prices.json").write_text(json.dumps({"big": {"input": 10, "output": 0.001}}), encoding="utf-8")
    text = RUSSIAN * 100  # about 6,900 tokens, $0.069; four characters a token made them 2,250
    client = make_client(not_ollama(lambda r: ok("big")), cfg(routes={"c": {"models": ["big"]}}, default_route="c"),
                         prices=Prices(tmp_path / "prices.json"), caps=BudgetCaps(daily_usd=0.03))
    dry = client.post("/v1/route", json=body(text)).json()["reasons"]
    assert any("daily cap would be crossed" in r for r in dry)
    assert client.post("/v1/chat/completions", json=body(text)).status_code == 429


@pytest.mark.parametrize("pack", [bytes, gzip.compress])
def test_a_lost_claude_code_answer_counts_its_prompt_with_the_same_care(home, pack):  # noqa: F811
    (home / "prices.json").write_text(json.dumps({"claude-x": {"input": 1000, "output": 0}}))

    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"id": "msg_x"'
            raise httpx.ReadError("gone")

    app, metrics = make_app(home, lambda req: httpx.Response(200, headers={"content-type": "application/json"}, stream=Cut()))
    asked = {"model": "claude-x", "max_tokens": 5, "messages": [{"role": "user", "content": RUSSIAN * 100}]}
    with pytest.raises(httpx.HTTPError):
        client_for(app).post("/v1/messages", content=pack(json.dumps(asked).encode()), headers=KEYED)
    assert metrics.conn.execute("SELECT tokens_in FROM calls").fetchone()[0] >= len(RUSSIAN) * 100 / 2.42


def test_a_cut_stream_counts_the_text_it_carried_with_the_same_care():
    events = "".join("data: " + json.dumps({"choices": [{"delta": {"content": RUSSIAN}}]}) + "\n\n" for _ in range(20)).encode()
    tail = _Tail()
    for _ in range(5):
        tail.add(events)
    assert tail.streamed_tokens() >= len(RUSSIAN) * 100 / 2.42
