# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, routing and streaming, second round: what a request holds, and which provider answers mean "try the next model"."""
from __future__ import annotations

import copy
import json

import httpx
import pytest

from tests.test_trioditis import BASE, body, make_client, not_ollama, ok
from trioditis.config import parse_config
from trioditis.router import estimate_tokens, prompt_tokens


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


def two_models(log=None, **small):
    """A route that asks `first`, then `second`; `small` goes to the first one's settings."""
    raw = copy.deepcopy(BASE)
    raw["models"] = {"first": {"provider": "local", "id": "first", **small},
                     "second": {"provider": "local", "id": "second", "context_tokens": 200_000}}
    raw["routes"] = {"general": {"models": ["first", "second"]}}
    raw["default_route"] = "general"
    raw["logging"] = {"path": str(log) if log else None}
    return parse_config(raw)


def called(arguments, **message):
    call = {"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": arguments}}
    return {"model": "auto", "messages": [{"role": "user", "content": "go on"},
                                          {"role": "assistant", "content": None, "tool_calls": [call], **message},
                                          {"role": "tool", "tool_call_id": "c1", "content": "ok"}]}


# ------------------------------------------------------------------ the size of a prompt

def test_tool_call_arguments_count_in_the_prompt_size():
    # A coding agent sends each file it wrote back here, every turn: the model must have room for them.
    text = json.dumps({"path": "a.txt", "text": "word " * 72_000})
    r = make_client(lambda req: ok("x"), two_models(context_tokens=8192)).post("/v1/route", json=called(text))
    assert r.json()["model"] == "second"
    assert any("skip first: context too small" in why for why in r.json()["reasons"])


def test_every_form_of_tool_call_arguments_is_counted_and_a_malformed_one_is_not_a_crash():
    base = prompt_tokens(called(""))
    assert prompt_tokens(called("x" * 4000)) == base + 1000
    assert estimate_tokens(called("x" * 4000)) == estimate_tokens(called("")) + 1000
    assert prompt_tokens(called({"text": "x" * 4000})) > base + 1000  # sent as an object, not as text
    old = {"messages": [{"role": "assistant", "content": None, "function_call": {"name": "f", "arguments": "x" * 4000}}]}
    assert prompt_tokens(old) >= 1000
    for bad in ("text", 7, [None], [{"function": None}], [{"function": {"arguments": None}}]):
        assert prompt_tokens(called("", tool_calls=bad)) == base


def test_a_prompt_cut_inside_tool_call_arguments_is_noticed(tmp_path):
    def handler(req):
        return httpx.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
                                         "usage": {"prompt_tokens": 4096, "completion_tokens": 1}})
    log = tmp_path / "decisions.jsonl"
    make_client(not_ollama(handler), two_models(log)).post("/v1/chat/completions", json=called("word " * 20_000))
    assert json.loads(log.read_text().splitlines()[-1])["prompt_truncated"] is True
