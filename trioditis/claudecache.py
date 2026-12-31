# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Prompt caching for Claude models at OpenRouter: one `cache_control` field at the top level of the request.

OpenRouter then keeps the prompt up to its last block for 5 minutes, and the next turn reads what it shares with this
one from the cache (https://openrouter.ai/docs/guides/best-practices/prompt-caching.md, read on 25 December 2026). By
that page a write costs 1.25x the input price and a read 0.1x (0.05x for Opus and Sonnet 5.5 and 5.6 in its model list),
so a prompt that is written and never read back costs a quarter more. A chat's first turn can be its only one, so the
mark goes on from the second turn on: a one-turn chat costs what it did. Each write pays for itself when the next turn
comes within the 5 minutes (1.25 + 0.1 against 2).

Nothing is added when the client sent marks of its own, for another model, or at any other address."""
from __future__ import annotations

import re
from collections.abc import Iterator
from urllib.parse import urlsplit

HOST = "openrouter.ai"
MARK = {"type": "ephemeral"}  # kept 5 minutes; an hour's write costs 2x
_CLAUDE = re.compile(r"~?anthropic/claude", re.IGNORECASE)  # "~anthropic/claude-sonnet-latest" is an alias
_KEYS = ("cache_control", "prompt_cache_breakpoint")  # the second is OpenAI's, which OpenRouter turns into the first


def at_openrouter(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "").lower() == HOST


def applies(prov, model) -> bool:
    """Whether Trioditis marks this model's requests: a Claude model at OpenRouter, with the switch on."""
    return prov.cache_claude and at_openrouter(prov.base_url) and bool(_CLAUDE.match(model.upstream_id))


def _dicts(items) -> Iterator[dict]:
    return (i for i in items if isinstance(i, dict)) if isinstance(items, list) else iter(())


def client_marks(body: dict) -> list:
    """The cache marks the client sent, wherever one can stand: the request, a message, a block of it, a tool."""
    places = [body]
    for message in _dicts(body.get("messages")):
        places += [message, *_dicts(message.get("content"))]
    for tool in _dicts(body.get("tools")):
        places += [tool, *_dicts([tool.get("function")])]
    return [place[key] for place in places for key in _KEYS if key in place]


def _later_turn(body: dict) -> bool:
    """An earlier answer is in the conversation. One in last place is the start of the first answer, not a turn."""
    messages = body.get("messages")
    return isinstance(messages, list) and any(m.get("role") == "assistant" for m in _dicts(messages[:-1]))


def mark_for(body: dict, prov, model) -> dict | None:
    """The mark to add to this request, or None to send it as it is."""
    return dict(MARK) if applies(prov, model) and _later_turn(body) and not client_marks(body) else None


def kept_an_hour(body: dict) -> bool:
    """Whether the client asked to keep something for an hour. OpenRouter reports one count for all written tokens, so
    they all count at the hour's price then: never less than they cost."""
    return any(isinstance(m, dict) and m.get("ttl") == "1h" for m in client_marks(body))
