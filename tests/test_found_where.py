# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Where the privacy check's first match is. One address in an early message keeps every later turn of a chat on
local models, so "email found" alone sent people searching a whole conversation. Never the matched text itself."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.test_trioditis import _env, cfg, make_client  # noqa: F401  (_env: the autouse fixture)
from trioditis.router import RoutingError, decide

MAIL = "jane.roe@example.org"
CARD = "4111 1111 1111 1111"


def _at(messages, **extra):
    d = asyncio.run(decide(cfg(), {"model": "auto", "messages": messages, **extra}))
    return [r for r in d.reasons if r.startswith("first match")]


def test_the_message_is_named_by_number_and_role():
    chat = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hello"},
            {"role": "tool", "tool_call_id": "a", "content": f"Author: {MAIL}"}, {"role": "user", "content": "Thanks"}]
    assert _at(chat) == ["first match: email in message 3 of 4 (tool)"]


def test_a_long_message_gets_the_line_too():
    text = "\n".join(["nothing here"] * 11 + [f"Author: {MAIL}"] + ["nor here"] * 30)
    assert _at([{"role": "user", "content": text}]) == ["first match: email in message 1 of 1 (user), line 12"]
    parts = [{"type": "text", "text": text}]
    assert _at([{"role": "user", "content": parts}]) == ["first match: email in message 1 of 1 (user), line 12"]


def test_the_first_of_several_matches_is_the_one_named():
    text = "\n".join(["x", MAIL, "x", MAIL, MAIL, "x"])
    assert _at([{"role": "user", "content": text}]) == ["first match: email in message 1 of 1 (user), line 2"]


def test_each_kind_gets_its_own_place():
    chat = [{"role": "user", "content": f"Mail {MAIL}"}, {"role": "user", "content": f"Card {CARD}"}]
    assert sorted(_at(chat)[0].removeprefix("first match: ").split("; ")) == [
        "card_number in message 2 of 2 (user)", "email in message 1 of 2 (user)"]


def test_a_match_outside_the_messages_is_named_by_its_field():
    tools = [{"type": "function", "function": {"name": "send", "description": f"Mails {MAIL}"}}]
    assert _at([{"role": "user", "content": "Hi"}], tools=tools) == ["first match: email in tools"]


def test_a_key_over_several_lines_is_named_by_the_line_it_starts_on():
    key = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(["MIIEpAIBAAKCAQEA7" + "b" * 40] * 6) + "\n-----END RSA PRIVATE KEY-----"
    text = "\n".join(["a"] * 9 + [key] + ["b"] * 9)
    where = _at([{"role": "user", "content": text}])[0]
    assert "private_key in message 1 of 1 (user), line 10" in where


def test_one_short_message_needs_no_place():
    """There is only one place to look."""
    assert _at([{"role": "user", "content": f"Write to {MAIL}"}]) == []
    assert _at([{"role": "user", "content": "Hello"}, {"role": "user", "content": "Hi"}]) == []


@pytest.mark.parametrize("model", ["big", "auto"])
def test_no_place_ever_holds_the_matched_text(model):
    text = "\n".join(["x"] * 5 + [MAIL, f"card {CARD}"])
    body = {"model": model, "messages": [{"role": "user", "content": "Hi"}, {"role": "user", "content": text}]}
    try:
        said = json.dumps(asyncio.run(decide(cfg(), body)).as_dict())
    except RoutingError as e:
        said = json.dumps([e.message, *e.reasons])
    assert "message 2 of 2" in said and MAIL not in said and "4111" not in said and "jane" not in said


@pytest.mark.parametrize("role", [["user"], {"a": 1}, 5, None, "jane"])
def test_a_role_that_is_no_known_name_is_left_out_and_the_prompt_stays_private(role):
    asked = []

    def upstream(req):
        if req.method == "POST":
            asked.append(json.loads(req.content)["model"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
        return httpx.Response(404)

    chat = [{"role": "system", "content": "Be brief."}, {"role": role, "content": f"Mail {MAIL}"}]
    assert _at(chat) == ["first match: email in message 2 of 2"]
    client = make_client(upstream)
    r = client.post("/v1/chat/completions", json={"model": "auto", "messages": chat})
    assert r.status_code == 200 and r.headers["x-trioditis-model"] in ("small", "coder")  # the local ones
    assert client.post("/v1/chat/completions", json={"model": "big", "messages": chat}).status_code == 422
    assert len(asked) == 1  # the cloud model was not asked


def test_a_refusal_says_where():
    def upstream(req):  # the local server may be asked which models it has; no prompt goes anywhere
        assert req.method == "GET"
        return httpx.Response(404)

    client = make_client(upstream)
    chat = [{"role": "user", "content": f"Mail {MAIL}"}, {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "Go on"}]
    r = client.post("/v1/chat/completions", json={"model": "big", "messages": chat})
    assert r.status_code == 422
    assert r.json()["error"]["message"].endswith("First match: email in message 1 of 3 (user).")


def test_a_long_chat_is_not_read_twice(monkeypatch):
    """A second full scan would keep a long chat waiting as long again as the privacy check itself."""
    from trioditis import router
    monkeypatch.setattr(router, "FIND_CHARS", 1000)
    read = []
    real = router.detect_sensitive
    monkeypatch.setattr(router, "detect_sensitive", lambda text, p: read.append(len(text)) or real(text, p))
    chat = [{"role": "user", "content": "word " * 60} for _ in range(10)]
    chat[8]["content"] += MAIL
    assert _at(chat) == ["first match: email after message 3 of 10"]
    assert sum(read[1:]) <= 1000  # read[0] is the privacy check itself, of the whole request


def test_the_line_serve_prints_says_where():
    from trioditis.showwork import line
    rec = {"ts": "2026-12-23T16:00:00+0100", "route": "quick", "model": "small", "provider": "ollama", "local": True,
           "status": 200, "latency_ms": 900, "sensitive": ["email"],
           "reasons": ["sensitive content (email) -> local models only", "first match: email in message 3 of 41 (tool)"]}
    assert "email in message 3 of 41 (tool), kept local" in line(rec)
    assert "email found, kept local" in line({**rec, "reasons": rec["reasons"][:1]})  # one short message
