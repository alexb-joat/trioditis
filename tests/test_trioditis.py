# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
import asyncio
import json
import re
import tempfile
import time
from datetime import UTC
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import client_of, create_app
from trioditis.config import ConfigError, parse_config
from trioditis.router import SCAN_INLINE_CHARS, RoutingError, SessionPins, decide
from trioditis.security import assert_safe_bind, detect_sensitive
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices
from trioditis_metrics.db import open_readonly

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


BASE = {
    "providers": {
        "local": {"base_url": "http://localhost:11434/v1", "local": True},
        "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"},
    },
    "models": {
        "small": {"provider": "local", "id": "llama3.2:3b", "capabilities": ["tools"]},
        "coder": {"provider": "local", "id": "qwen-coder"},
        "big": {"provider": "cloud", "id": "big-1", "capabilities": ["vision", "tools"],
                "context_tokens": 200000},
    },
    "routes": {
        "code": {"models": ["big", "coder"], "keywords": ["python", "bug"], "patterns": ["```"]},
        "quick": {"models": ["small"]},
    },
    "default_route": "quick",
    "logging": {"path": None},
}


def cfg(**over):
    raw = json.loads(json.dumps(BASE))
    raw.update(over)
    return parse_config(raw)


def body(text, **kw):
    return {"model": "auto", "messages": [{"role": "user", "content": text}], **kw}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)


# ------------------------------------------------------------------ config

@pytest.mark.parametrize("bad, msg", [
    ({"providers": {"x": {"base_url": "https://a.com", "api_key": "sk-123"}}}, "api_key_env"),
    ({"providers": {"x": {"base_url": "http://evil.com/v1"}}}, "plain http"),
    ({"providers": {"x": {"base_url": "https://u:p@a.com"}}}, "credentials"),
    ({"providers": {"x": {"base_url": "file:///etc/passwd"}}}, "http"),
])
def test_config_rejects_unsafe_providers(bad, msg):
    with pytest.raises(ConfigError, match=msg):
        cfg(**bad)


def test_config_rejects_cloud_embeddings():
    with pytest.raises(ConfigError, match="local provider"):
        cfg(embeddings={"provider": "cloud", "model": "e"})


def test_embeddings_threshold_defaults_to_the_measured_value():
    # Leaving `threshold` out must route like the example config (0.45, docs/route-accuracy.md).
    c = cfg(embeddings={"provider": "local", "model": "e"})
    assert c.embeddings.threshold == 0.45


def test_config_rejects_unknown_route_model():
    with pytest.raises(ConfigError, match="unknown model"):
        cfg(routes={"r": {"models": ["nope"]}}, default_route="r")


# ------------------------------------------------------------------ privacy

def test_detectors():
    p = cfg().privacy
    assert "email" in detect_sensitive("mail me at a.b@corp.com", p)
    assert "card_number" in detect_sensitive("card 4111 1111 1111 1111", p)
    assert "card_number" not in detect_sensitive("order 1234 5678 9012 3456", p)  # fails Luhn
    assert "api_key" in detect_sensitive("key sk-ant-abcdefghijklmnopqrstuvwxyz", p)
    assert detect_sensitive("what's the weather like", p) == []


@pytest.mark.parametrize("name, text", [
    ("card_number", "pay 100 4111 1111 1111 1111"),            # after an amount: the old pattern read 19 digits and gave up
    ("card_number", "card 4111\u00a01111\u00a01111\u00a01111"),  # no-break spaces, as copied from a web page or a PDF
    ("card_number", "4111.1111.1111.1111"),
    ("card_number", "pay 100 4111-1111-1111-1111"),
    ("card_number", "pay 100 4111111111111111 now"),
    ("card_number", "amex 3782 822463 10005"),
    ("card_number", "card ４１１１ １１１１ １１１１ １１１１"),     # full-width digits
    ("iban", "de89 3704 0044 0532 0130 00"),                    # lower case
    ("iban", "BE68 5390 0754 7034 is mine"),                    # a short word after it
    ("email", "me＠example.com"),                                # a full-width at sign
    ("api_key", "sk_live_" + "a1B2" * 6),                       # Stripe
    ("api_key", "github_pat_" + "A1b2_" * 10),
    ("api_key", "gho_" + "a1B2c3" * 6),                   # (a run like "aaaaaaaa" reads as a placeholder)
    ("api_key", "hf_" + "Ab1" * 11),
    ("api_key", "aws_secret_access_key = " + "q7Rt2Lm9Vx/Kp4Wn8Zs1+Hd6Jf3Bc0Ny5Ge2Ta8U"),  # not AWS's documented example key
    ("api_key", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcdefghijk"),  # a JWT
    ("api_key", "sk-proj-abc\u200bdefghijklmnopqrstuvwxyz"),     # a zero-width space inside
])
def test_detectors_read_the_shapes_people_paste(name, text):
    # Each of these got past every detector (audit S5).
    assert name in detect_sensitive(text, cfg().privacy)


@pytest.mark.parametrize("text", [
    "years 2019 2020 2021 2022 2023 2024 2025",     # a card-length stretch of a longer list of 4-digit numbers
    "ids 4111 1111 1111 1111 1111",                 # five 4-digit groups: not a card layout
    "counts 12 345 6789 1011 12131 41516 17181",
    "192.168.1.1 10.0.0.1 172.16.0.1",
    "commit 3f2a9c1d4e5b6a7c8d9e0f1a2b3c4d5e6f7a8b9c",
    "id 123e4567-e89b-12d3-a456-426614174000",
    "python 3.11.4 and 3.12.1, released 2026-11-28 17:08:00",
    "de89 3704 0044 0532 0130 01",                  # an IBAN with wrong check digits
])
def test_detectors_leave_numbers_that_are_not_cards_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


def _assert_linear_time(privacy, head, unit, tail=""):
    """Four times the text may take at most eight times as long: linear work takes about 4 times, quadratic about 16.

    Both sizes are timed on this machine, so a slow one passes too. The sizes take turns, so a busy stretch falls on
    both, and each keeps its fastest of up to three tries. Under 10 ms the small size counts as 10 ms: a ratio of two
    tiny times is mostly noise.
    """
    small, large = (head + unit * (n // len(unit)) + tail for n in (25_000, 100_000))
    fastest = [float("inf"), float("inf")]
    for _ in range(3):
        for i, text in enumerate((small, large)):
            start = time.perf_counter()
            detect_sensitive(text, privacy)
            fastest[i] = min(fastest[i], time.perf_counter() - start)
        if fastest[1] < 8 * max(fastest[0], 0.01):
            return
    pytest.fail(f"{head + unit + tail!r}: {fastest[0]:.3f} s for 25 KB, {fastest[1]:.3f} s for 100 KB")


def test_detectors_take_linear_time_on_hostile_text():
    # The old email pattern retried every position of a run like "a.a.a.": 100 KB took minutes and froze the router.
    p = cfg().privacy
    for unit in ("a.", "a@a.", "a@a-", "1 ", "1.", "1-", "1111 ", "1" * 30 + " ", "de12 ", "sk-", "password=",
                 "password is ", "password a ", "\"password\", \"", "a_token=", "secret ", "1 2 ", "a.b", "mysql -p ",
                 "x://a:", "pass,", "a" * 30 + "_key=", "-\n", "pw a1 ", "a ", "rk_live_" + "a1" * 6 + "\n  ",
                 "pass = ", "token ", "a_" * 20, "password Ab1! ", "login ", "passwords a ", "1234 5678\n",
                 "a@\n", "curl -u a:", "login a / ", "\" a1b2c3 \"", "pw \" ",
                 "1 - ", "ab12-1", "AC" + "a1" * 16 + " ", "a [dot] ", "a [at] ", "a@b.co:x/",
                 "密码", "密码是 a1", "密码密码是", "12345678 ", "12345678\n", "123456789:AA\n", "123456789:AAb1 ",
                 "\t", " \t", "Password:\n", "> Password:\n> ", "Password:\r", "The password is:\n", "API密钥是：",
                 "令牌", "akia ", "AKIA, ", "AKIAQZ7T ", "token — ", "clave_api=", "ключ API: «",
                 "a @ ", "a . ", "a @ a . ", "@ a . a ", "a . a @ ", "key: ", "key Ab1", "key: Ab1Cd2", "my password is\n ",
                 "2204 - ", "1 - 1\n  ", "password = a.b(", "password = a.b(1)", "password=a_b(", "x @ self.fc ",
                 "x://:", "x://:a",
                 "authorization: basic ", "authorization: basic YTpi", "ASIA", "ASIAA1",
                 "ssn ", "ssn is ", "ssn 123 45 ", "123 45 6789 ", "social security ",
                 "1111  ", "1111\t", "4111  1111  1111  1111\n", "4111  1111  1111  1111 x "):
        _assert_linear_time(p, "", unit)
    # A run after one start: the round-11 gapped-address rule re-read every part of "a@bb. bb. …" for each (18 s).
    for head, unit in (("a@", "bb. "), ("a@", "b . "), ("a.b @ ", "No. "), ("key:\n", "Ab1 "), ("4111 -\n", "1111 -\n"),
                       ("my password is\n", "* "), ("password = a_b.", "abcde_")):
        _assert_linear_time(p, head, unit)
    # A long row of numbers that ends in a unit ("14ms"): the wide-gap card rule started again at every number.
    for unit, tail in (("1 ", "14ms"), ("1 ", "1x"), ("1111  ", "1.5x"), ("1\t", "1x")):
        _assert_linear_time(p, "", unit, tail)


async def test_a_long_prompt_is_scanned_off_the_event_loop(monkeypatch):
    seen = []
    real = asyncio.to_thread
    monkeypatch.setattr(asyncio, "to_thread", lambda fn, *a: seen.append(fn.__name__) or real(fn, *a))
    with pytest.raises(RoutingError) as err:  # found: too long for the small local model, so refused, never sent
        await decide(cfg(), body("hello " + "x" * SCAN_INLINE_CHARS + " password=hunter2"))
    assert seen == ["detect_apart", "first_matches"]  # the check, then where its match is
    assert err.value.status == 422
    seen.clear()
    await decide(cfg(), body("hello"))
    assert seen == []


# ------------------------------------------------------------------ routing

async def test_keyword_routing_prefers_first_model():
    d = await decide(cfg(), body("I have a python bug"))
    assert d.route == "code" and d.candidates == ["big", "coder"]


async def test_default_route():
    d = await decide(cfg(), body("hello"))
    assert d.route == "quick" and d.candidates == ["small"]


async def test_missing_key_skips_cloud(monkeypatch):
    monkeypatch.delenv("CLOUD_KEY")
    d = await decide(cfg(), body("python bug"))
    assert d.candidates == ["coder"]


async def test_sensitive_forces_local():
    d = await decide(cfg(), body("python bug, password: hunter2"))
    assert d.local_only and d.candidates == ["coder"]


@pytest.mark.parametrize("earlier", [
    # an agent's earlier tool call carries the card number; no text part does
    {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "save", "arguments": '{"note": "card 4111 1111 1111 1111"}'}}]},
    {"role": "assistant", "content": None, "function_call": {
        "name": "save", "arguments": '{"note": "card 4111 1111 1111 1111"}'}},
    # a text part with an unfamiliar type, or none, is still text the model reads
    {"role": "user", "content": [{"type": "output_text", "text": "card 4111 1111 1111 1111"}]},
    {"role": "user", "content": [{"text": "card 4111 1111 1111 1111"}]},
])
async def test_sensitive_text_outside_text_parts_forces_local(earlier):
    b = {"model": "auto", "messages": [earlier, {"role": "user", "content": "python bug, what next?"}]}
    d = await decide(cfg(), b)
    assert d.local_only and d.candidates == ["coder"]


async def test_a_card_number_sent_as_a_json_number_forces_local():
    d = await decide(cfg(), {**body("python bug"), "metadata": {"card": 4111111111111111}})
    assert d.local_only and d.candidates == ["coder"]


async def test_inline_images_audio_and_files_are_not_read_as_text():
    # base64 is not text: a keyword turning up in it by chance must not move a request to local models
    c = cfg(privacy={"keywords": ["acme"]})
    blob = "data:application/octet-stream;base64,ACMEACMEACME"
    content = [{"type": "text", "text": "python bug"},
               {"type": "image_url", "image_url": {"url": blob}},
               {"type": "input_audio", "input_audio": {"data": "ACMEACME", "format": "wav"}},
               {"type": "file", "file": {"filename": "a.pdf", "file_data": blob}}]
    d = await decide(c, {"model": "auto", "messages": [{"role": "user", "content": content}]})
    assert not d.sensitive and d.candidates == ["big"]  # the cloud model is allowed (coder has no vision)
    d = await decide(c, {"model": "auto", "messages": [{"role": "user", "content": "python bug from acme"}]})
    assert d.sensitive


async def test_sensitive_without_local_is_rejected():
    c = cfg(routes={"code": {"models": ["big"]}}, default_route="code",
            models={"big": BASE["models"]["big"]})
    with pytest.raises(RoutingError) as e:
        await decide(c, body("email jane@corp.com about it"))
    assert e.value.status == 422


async def test_image_needs_vision():
    msg = {"role": "user", "content": [{"type": "text", "text": "what is this"},
                                         {"type": "image_url", "image_url": {"url": "data:,"}}]}
    d = await decide(cfg(), {"model": "auto", "messages": [msg]})
    assert d.candidates == ["big"]  # quick route had no vision model -> global fallback


async def test_explicit_and_forced_route():
    assert (await decide(cfg(), body("x", model="coder"))).candidates == ["coder"]
    assert (await decide(cfg(), body("hello", model="route/code"))).route == "code"
    with pytest.raises(RoutingError):
        await decide(cfg(), body("x", model="gpt-unknown"))


async def test_session_pinning():
    pins = SessionPins(60)
    c = cfg()
    d1 = await decide(c, body("python bug"), pins=pins, session_id="s1")
    d2 = await decide(c, body("thanks, and now?"), pins=pins, session_id="s1")
    assert d1.route == d2.route == "code"


PRIVATE_ROUTES = {**BASE["routes"], "private": {"models": ["small"], "keywords": ["diary"], "local_only": True}}


def talk(*texts):
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": t} for i, t in enumerate(texts)]
    return {"model": "auto", "messages": msgs}


@pytest.mark.parametrize("ask", ["read my diary", "python bug in my diary"])  # the second scores higher on "code"
async def test_a_local_only_match_beats_the_session_pin_and_keeps_the_conversation_local(ask):
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    first = await decide(c, talk("python bug"), pins=pins, session_id="s1")
    assert first.route == "code" and first.candidates[0] == "big"
    d = await decide(c, talk("python bug", "fixed", ask), pins=pins, session_id="s1")
    assert d.route == "private" and d.local_only and d.candidates == ["small"]
    # The next prompt matches nothing, but carries the private question and its local answer.
    d = await decide(c, talk("python bug", "fixed", ask, "you wrote ...", "thanks"), pins=pins, session_id="s1")
    assert d.route == "private" and d.local_only and d.candidates == ["small"]


@pytest.mark.parametrize("tools_first", [True, False])
async def test_a_local_only_match_moves_both_pins_of_a_session(tools_first):
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    tools = {"tools": [{"type": "function", "function": {"name": "editor"}}]}
    one, other = (tools, {}) if tools_first else ({}, tools)
    for extra in (one, other):
        await decide(c, {**talk("python bug"), **extra}, pins=pins, session_id="s1")
    await decide(c, {**talk("python bug", "ok", "read my diary"), **one}, pins=pins, session_id="s1")
    d = await decide(c, {**talk("read my diary", "...", "thanks"), **other}, pins=pins, session_id="s1")
    assert d.local_only and d.candidates == ["small"]


async def test_an_agent_conversation_without_a_session_id_is_moved_too():
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    tools = {"tools": [{"type": "function", "function": {"name": "editor"}}]}
    for texts in (["python bug"], ["python bug", "ok", "read my diary"], ["python bug", "ok", "read my diary", "..", "go"]):
        d = await decide(c, {**talk(*texts), **tools}, pins=pins)
    assert d.route == "private" and d.local_only


async def test_a_pinned_session_is_moved_by_a_local_only_routes_examples_too():
    class Near:
        async def similarities(self, text):
            return {"private": 0.9 if "journal" in text else 0.1, "code": 0.95, "quick": 0.2}

    pins = SessionPins(60)
    c = cfg(routes=PRIVATE_ROUTES, embeddings={"provider": "local", "model": "e"})
    await decide(c, talk("python bug"), pins=pins, session_id="s1", embedder=Near())
    d = await decide(c, talk("python bug", "ok", "and now?"), pins=pins, session_id="s1", embedder=Near())
    assert d.route == "code"
    d = await decide(c, talk("python bug", "ok", "open my journal"), pins=pins, session_id="s1", embedder=Near())
    assert d.route == "private" and d.local_only and d.candidates == ["small"]


async def test_each_turn_renews_a_local_only_pin(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("trioditis.router.time.monotonic", lambda: clock[0])
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    await decide(c, talk("read my diary"), pins=pins, session_id="s1")
    for _ in range(3):
        clock[0] += 40
        d = await decide(c, talk("read my diary", "...", "python bug"), pins=pins, session_id="s1")
        assert d.route == "private" and d.local_only


@pytest.mark.parametrize("session_id, tools", [("s1", False), ("s1", True), (None, True)])
async def test_a_forced_local_only_route_keeps_the_conversation_local(session_id, tools):
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    extra = {"tools": [{"type": "function", "function": {"name": "editor"}}]} if tools else {}
    first = await decide(c, {**talk("python bug"), **extra}, pins=pins, session_id=session_id)
    assert first.candidates[0] == "big"
    forced = {**talk("python bug", "fixed", "read my notes"), **extra, "model": "route/private"}
    await decide(c, forced, pins=pins, session_id=session_id)
    d = await decide(c, {**talk("python bug", "fixed", "read my notes", "...", "thanks"), **extra},
                     pins=pins, session_id=session_id)
    assert d.route == "private" and d.local_only and d.candidates == ["small"]


@pytest.mark.xfail(strict=True, reason="known gap: with no session id and no tools there is no pin, "
                                       "so only the last prompt is matched and the history goes with it")
async def test_without_a_pin_the_history_of_a_local_only_prompt_stays_local():
    pins, c = SessionPins(60), cfg(routes=PRIVATE_ROUTES)
    d = await decide(c, talk("read my diary", "you wrote ...", "fix this python bug"), pins=pins)
    assert d.local_only


@pytest.mark.parametrize("title_first", [True, False])
async def test_a_tool_less_side_request_does_not_move_an_agents_pin(title_first):
    # OpenCode 2.6.7 asks for a session title beside the first turn of a task: same X-Session-Id, no tools. Whichever
    # of the two came last set the pin, and the task's later turns followed the title's route.
    pins, c = SessionPins(60), cfg(routes=AGENT_ROUTES)
    task = {**body("create hello.txt with one line"), "tools": [{"type": "function", "function": {"name": "editor"}}]}
    title = body("Reply with only a title for this conversation")
    for b in ([title, task] if title_first else [task, title]):
        d = await decide(c, b, pins=pins, session_id="ses_1")
        assert d.route == ("code" if b is task else "quick")
    later = {**task, "messages": [*task["messages"], {"role": "user", "content": "proceed"}]}
    d = await decide(c, later, pins=pins, session_id="ses_1")
    assert d.route == "code" and "session pinned to code" in d.reasons


def test_session_pins_drop_expired_conversations(monkeypatch):
    # A pin nobody asks for again must not stay until max_items: each set drops the expired ones in front of it.
    clock = [1000.0]
    monkeypatch.setattr("trioditis.router.time.monotonic", lambda: clock[0])
    pins = SessionPins(60)
    for i in range(50):
        pins.set(f"old{i}", "code")
    clock[0] += 30
    pins.set("recent", "quick")
    clock[0] += 31  # the 50 old pins are now 61 s old, "recent" 31 s
    pins.set("new", "code")
    assert list(pins._d) == ["recent", "new"]
    assert pins.get("recent") == "quick" and pins.get("new") == "code"
    assert pins.get("old0") is None


def test_bind_guard(monkeypatch):
    assert_safe_bind("127.0.0.1")
    with pytest.raises(SystemExit):
        assert_safe_bind("0.0.0.0")
    monkeypatch.setenv("TRIODITIS_API_KEY", "short")
    with pytest.raises(SystemExit):
        assert_safe_bind("0.0.0.0")
    monkeypatch.setenv("TRIODITIS_API_KEY", "x" * 40)
    assert_safe_bind("0.0.0.0")


# ------------------------------------------------------------------ HTTP

def make_client(handler, config=None, metrics=None, caps=None, prices=None, accounts_file=None):
    # Always a throwaway DB, explicit caps and prices: tests must never touch the real data folder.
    transport = httpx.MockTransport(handler)
    tmp = Path(tempfile.mkdtemp())
    metrics = metrics or MetricsDB(tmp / "metrics.db")
    budget = BudgetGuard(metrics, caps or BudgetCaps())
    prices = prices or Prices(tmp / "prices.json")
    # base_url: the router answers only to its own names (127.0.0.1, localhost) without a key.
    return TestClient(create_app(config or cfg(), transport=transport, metrics=metrics, budget=budget,
                                 prices=prices, hardware_file=tmp / "hardware.json",
                                 accounts_file=accounts_file or tmp / "accounts.json"),
                      base_url="http://127.0.0.1:8787")


def not_ollama(handler):
    """`handler` behind a server with no /api/tags: it sees only the calls that carry a prompt."""
    def answer(request):
        return httpx.Response(404) if request.url.path == "/api/tags" else handler(request)
    return answer


def overspent_db():
    db = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    db.record({"route": "code", "model": "big", "local": False, "status": 200, "cost": 5.0})
    return db


def ok(model):
    return httpx.Response(200, json={"id": "x", "model": model, "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "hi"}}]})


def test_chat_routes_and_fallbacks():
    seen = []

    def handler(req: httpx.Request):
        sent = json.loads(req.content)
        seen.append((req.url.host, sent["model"], req.headers.get("authorization")))
        if sent["model"] == "big-1":
            return httpx.Response(503, json={"error": "overloaded"})
        return ok(sent["model"])

    r = make_client(handler).post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 200
    assert r.headers["x-trioditis-model"] == "coder"
    assert seen[0] == ("api.example.com", "big-1", "Bearer cloud-secret")
    assert seen[1] == ("localhost", "qwen-coder", None)  # local: no key sent


@pytest.mark.parametrize("bad,words", [
    ({"messages": ["hi"]}, "messages[0] must be an object"),
    ({"messages": [{"role": "user", "content": 5}]}, "messages[0].content"),
    ({"messages": [{"role": "user", "content": "hi"}], "max_tokens": "lots"}, "max_tokens must be a number"),
    ({"messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 0}, "max_completion_tokens"),
    ({"messages": [{"role": "user", "content": "hi"}], "max_tokens": True}, "max_tokens"),
    ({"messages": [{"role": "user", "content": "hi"}], "tools": {"name": "x"}}, "tools must be a list"),
    ({"messages": [{"role": "user", "content": "hi"}], "stream": True, "stream_options": True},
     "stream_options must be an object"),
])
def test_a_malformed_body_gets_a_400_that_says_what_to_fix(bad, words):
    c = make_client(lambda req: pytest.fail("nothing goes upstream"))
    for path in ("/v1/chat/completions", "/v1/route"):
        r = c.post(path, json={"model": "auto", **bad})
        assert r.status_code == 400, (path, r.text)
        assert words in r.json()["error"]["message"]


def test_float_max_tokens_and_null_content_are_accepted():
    b = {"model": "auto", "max_tokens": 1000.0, "messages": [
        {"role": "assistant", "content": None, "tool_calls": []}, {"role": "user", "content": "hi"}]}
    assert make_client(lambda req: ok("x")).post("/v1/chat/completions", json=b).status_code == 200


@pytest.mark.parametrize("status", [401, 402, 403])
def test_a_refused_cloud_key_falls_back_to_local(status):
    def handler(req: httpx.Request):
        if json.loads(req.content)["model"] == "big-1":
            return httpx.Response(status, json={"error": {"message": "invalid key"}})
        return ok("qwen-coder")

    r = make_client(handler).post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 200
    assert r.headers["x-trioditis-model"] == "coder"


@pytest.mark.parametrize("status,words", [(401, "refused the key in $CLOUD_KEY"), (403, "refused the key"),
                                          (402, "needs credit")])
def test_a_refused_key_with_no_fallback_names_the_key(status, words):
    config = cfg(routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    r = make_client(lambda req: httpx.Response(status, json={"error": {"message": "no"}}), config).post(
        "/v1/chat/completions", json=body("hello"))
    assert r.status_code == 502
    msg = r.json()["error"]["message"]
    assert f"big: HTTP {status}" in msg and words in msg
    assert "cloud-secret" not in msg  # the key's name, never its value


def test_a_model_missing_from_ollama_says_to_pull_it():
    # Step 5 F6: Ollama answers 404 for a model it hasn't pulled; `check` already knew the fix.
    r = make_client(lambda req: httpx.Response(404, json={"error": "model 'llama3.2:3b' not found, try pulling it first"})
                    ).post("/v1/chat/completions", json=body("hello"))
    assert r.status_code == 502
    msg = r.json()["error"]["message"]
    assert msg.startswith("all candidate models failed: small: HTTP 404.")
    assert "small is not on the local server (local at http://localhost:11434/v1): ollama pull llama3.2:3b" in msg


@pytest.mark.parametrize("provider", [
    {"base_url": "http://localhost:8080/v1", "local": True},     # another local server: no Ollama command
    {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"},
])
def test_a_404_elsewhere_gets_no_ollama_hint(provider):
    raw = json.loads(json.dumps(BASE))
    raw["providers"]["local"] = provider
    r = make_client(lambda req: httpx.Response(404, json={"error": "no such model"}), parse_config(raw)).post(
        "/v1/chat/completions", json=body("hello"))
    assert r.status_code == 502 and "ollama pull" not in r.json()["error"]["message"]


def test_a_keyless_gateway_that_refuses_says_no_key_is_configured():
    raw = json.loads(json.dumps(BASE))
    raw["providers"]["cloud"].pop("api_key_env", None)
    raw["routes"] = {"cloudy": {"models": ["big"]}}
    raw["default_route"] = "cloudy"
    r = make_client(lambda req: httpx.Response(401, json={"error": {"message": "no"}}), parse_config(raw)).post(
        "/v1/chat/completions", json=body("hello"))
    msg = r.json()["error"]["message"]
    assert "$None" not in msg and "no key is configured for it: set api_key_env" in msg


def test_a_permission_error_without_a_file_name_still_reads(tmp_path, monkeypatch):
    from trioditis import __main__ as cli
    from trioditis import migrate

    def denied(cfg, **kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(migrate, "at_start", lambda: None)
    monkeypatch.setattr("trioditis.app.create_app", denied)
    monkeypatch.chdir(tmp_path)
    assert cli.init_folder(tmp_path) == 0
    with pytest.raises(SystemExit) as e:
        cli.main(["--config", str(tmp_path / "config.yaml"), "serve"])
    assert "can't write its data or log folder: permission denied" in str(e.value.code)


def test_router_key_required_and_never_forwarded(monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)
    captured = {}

    def handler(req):
        captured["auth"] = req.headers.get("authorization")
        return ok("x")

    c = make_client(handler)
    assert c.post("/v1/chat/completions", json=body("hello")).status_code == 401
    assert c.get("/v1/models").status_code == 401
    assert c.get("/health").status_code == 200
    r = c.post("/v1/chat/completions", json=body("hello"),
               headers={"Authorization": "Bearer router-key-" + "x" * 30})
    assert r.status_code == 200
    assert captured["auth"] is None  # local model gets no auth; router key not leaked


def test_streaming_relay():
    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in sse.split(b"\n\n")[:-1]:
                yield part + b"\n\n"

    def handler(req):
        return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})

    r = make_client(handler).post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.status_code == 200 and r.content == sse


def test_decision_log_records_usage_not_content(tmp_path):
    logf = tmp_path / "decisions.jsonl"
    sse = (b'data: {"choices":[{"delta":{"content":"secret answer"}}]}\n\n'
           b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":3,'
           b'"total_tokens":15,"note":"x"}}\n\ndata: [DONE]\n\n')

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse

    def handler(req):
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})
        r = ok("x").json()
        r["usage"] = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        return httpx.Response(200, json=r)

    c = make_client(handler, cfg(logging={"path": str(logf)}))
    c.post("/v1/chat/completions", json=body("hello there"))
    c.post("/v1/chat/completions", json=body("hello again", stream=True))
    recs = [json.loads(line) for line in logf.read_text().splitlines()]
    assert recs[0]["usage"] == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    assert recs[1]["usage"] == {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
    assert recs[0]["local"] is True
    raw = logf.read_text()
    assert "hello" not in raw and "secret answer" not in raw


def test_all_fail_returns_502():
    def handler(req):
        raise httpx.ConnectError("down")

    r = make_client(handler).post("/v1/chat/completions", json=body("hello"))
    assert r.status_code == 502


def test_keyless_router_refuses_what_a_browser_marks_cross_site(tmp_path, monkeypatch):
    # <img src="http://127.0.0.1:8787/..."> on any web page sends no Origin, but a browser marks it cross-site (audit S7).
    c = make_client(lambda req: ok("x"), cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    r = c.get("/v1/models", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and r.json()["error"]["message"] == "forbidden: a page on another site sent this request"
    for site in ("same-origin", "same-site", "none"):  # a local UI, a page on another local port, a typed address
        assert c.get("/v1/models", headers={"Sec-Fetch-Site": site}).status_code == 200, site
    reasons = [json.loads(line)["reason"] for line in (tmp_path / "security.jsonl").read_text().splitlines()]
    assert reasons == ["cross-site request (Sec-Fetch-Site)"]
    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)  # with a key, the key is the defence
    auth = {"Authorization": "Bearer router-key-" + "x" * 30, "Sec-Fetch-Site": "cross-site"}
    assert c.get("/v1/models", headers=auth).status_code == 200


def test_body_limit_and_bad_json():
    c = make_client(lambda r: ok("x"), cfg(limits={"max_body_bytes": 100}))
    assert c.post("/v1/chat/completions", json=body("a" * 500)).status_code == 413
    assert c.post("/v1/chat/completions", content=b"not json", headers={"Content-Type": "application/json"}).status_code == 400


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_nan_and_infinity_get_a_400_not_a_500(value):
    # Python's json reads these (1e400 as inf); httpx then refused to send them upstream and the request ended in a 500.
    c = make_client(lambda r: ok("x"))
    raw = '{"model": "auto", "messages": [{"role": "user", "content": "hello"}], "temperature": ' + value + "}"
    r = c.post("/v1/chat/completions", content=raw.encode(), headers={"Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["message"] == f"body must be JSON: {value} is not a JSON number"
    ok_big = '{"model": "auto", "messages": [{"role": "user", "content": "hello"}], "temperature": 1e300}'
    assert c.post("/v1/chat/completions", content=ok_big.encode(), headers={"Content-Type": "application/json"}).status_code == 200


def _deep_body(depth, where):
    deep = "[" * depth + "]" * depth
    msg = '{"role": "user", "content": ' + (deep if where == "content" else '"hello"') + "}"
    raw = '{"model": "auto", "messages": [' + msg + "]" + (', "metadata": ' + deep if where == "metadata" else "") + "}"
    return raw.encode()


@pytest.mark.parametrize("depth", [*range(940, 1004, 4), 2000, 1_000_000])
@pytest.mark.parametrize("where", ["metadata", "content"])
def test_deeply_nested_body_gets_a_400_not_a_500(depth, where):
    # Python's json gives up with a RecursionError (about 1,000 levels on 3.11, about 100,000 on 3.14), and on 3.11 a
    # body a few levels under that parsed, then failed when it was encoded for the provider: a 500 either way (audit S6).
    c = make_client(lambda r: ok("x"))
    for path in ("/v1/chat/completions", "/v1/route"):
        r = c.post(path, content=_deep_body(depth, where), headers={"Content-Type": "application/json"})
        assert r.status_code in (200, 400), r.text[:200]
        if r.status_code == 400 or depth == 1_000_000:
            assert r.json()["error"]["message"] == "body is JSON nested too deeply to read"


def test_a_body_too_deep_to_send_still_gets_its_log_line(tmp_path, monkeypatch):
    # Read, but too deep to write back for the provider: the 400 must leave a record, since `serve` drops uvicorn's
    # access line for every request that reaches the chat handler.
    def too_deep(*a, **k):
        raise RecursionError
    monkeypatch.setattr(httpx.AsyncClient, "build_request", too_deep)
    logf = tmp_path / "decisions.jsonl"
    c = make_client(lambda req: ok("x"), cfg(logging={"path": str(logf)}))
    r = c.post("/v1/chat/completions", json=body("hello"))
    assert r.status_code == 400
    rows = [json.loads(x) for x in logf.read_text().splitlines()]
    assert [(x["status"], x["error"]) for x in rows] == [(400, "refused")]


def test_models_list_hides_unavailable(monkeypatch):
    monkeypatch.delenv("CLOUD_KEY")
    ids = [m["id"] for m in make_client(lambda r: ok("x")).get("/v1/models").json()["data"]]
    assert "auto" in ids and "route/code" in ids and "small" in ids and "big" not in ids


def test_dry_run_calls_no_model():
    def handler(req):
        raise AssertionError("no upstream call expected")

    r = make_client(handler).post("/v1/route", json=body("python bug"))
    assert r.json()["model"] == "big"


def test_no_docs_endpoints():
    c = make_client(lambda r: ok("x"))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404


def test_dotenv_loader(tmp_path, monkeypatch):
    from trioditis.__main__ import load_dotenv
    env = tmp_path / ".env"
    env.write_text('# comment\nTRIODITIS_API_KEY="abc"\nEMPTY_KEY=\nCLOUD_KEY=override\nnot a line\n')
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)
    loaded = load_dotenv(env)
    import os
    assert loaded == ["TRIODITIS_API_KEY"] and os.environ["TRIODITIS_API_KEY"] == "abc"
    assert "EMPTY_KEY" not in os.environ
    assert os.environ["CLOUD_KEY"] == "cloud-secret"  # existing env wins
    monkeypatch.delenv("TRIODITIS_API_KEY")


# ------------------------------------------------------------------ metrics / budget

def test_metrics_db_records_each_call():
    db = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    c = make_client(lambda req: ok("x"), metrics=db)
    c.post("/v1/chat/completions", json=body("hello"))
    [row] = db.recent()
    assert (row["route"], row["model"], row["local"], row["status"]) == ("quick", "small", 1, 200)


def test_over_budget_skips_cloud_and_falls_back_to_local(tmp_path):
    logf = tmp_path / "decisions.jsonl"
    seen = []

    @not_ollama
    def handler(req):
        seen.append(req.url.host)
        return ok("x")

    c = make_client(handler, cfg(logging={"path": str(logf)}), metrics=overspent_db())
    r = c.post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 200
    assert r.headers["x-trioditis-model"] == "coder"
    assert seen == ["localhost"]  # cloud never contacted
    [rec] = [json.loads(line) for line in logf.read_text().splitlines()]
    [attempt] = rec["failed_attempts"]
    assert attempt["model"] == "big" and attempt["error"] == "budget_blocked"
    assert "daily cap" in attempt["reason"]


def test_over_budget_without_local_fallback_returns_clear_error():
    config = cfg(routes={"cloudy": {"models": ["big"]}}, default_route="cloudy")
    c = make_client(lambda req: pytest.fail("cloud must not be called"), config,
                    metrics=overspent_db())
    r = c.post("/v1/chat/completions", json=body("hello"))
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "budget_exceeded"
    assert "daily cap" in r.json()["error"]["message"]


def test_under_budget_cloud_is_used():
    seen = []

    def handler(req):
        seen.append(req.url.host)
        return ok("x")

    c = make_client(handler, metrics=overspent_db(), caps=BudgetCaps(daily_usd=10, monthly_usd=100))
    assert c.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    assert seen == ["api.example.com"]


def test_cloud_cost_recorded_from_prices_and_counts_toward_budget(tmp_path):
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"_note": "x", "big": {"input": 3.0, "output": 15.0}}))
    db = MetricsDB(tmp_path / "metrics.db")

    def handler(req):
        r = ok("x").json()
        r["usage"] = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
        return httpx.Response(200, json=r)

    c = make_client(handler, metrics=db, prices=Prices(pf))
    c.post("/v1/chat/completions", json=body("python bug"))   # cloud: big
    c.post("/v1/chat/completions", json=body("hello"))        # local: small
    rows = {r["model"]: r for r in db.recent()}
    assert rows["big"]["cost"] == pytest.approx(0.0045)        # 1000*3/1e6 + 100*15/1e6
    assert rows["small"]["cost"] == 0.0
    assert db.spend_today() == pytest.approx(0.0045)


def test_prices_reload_and_unpriced_is_none(tmp_path):
    pf = tmp_path / "prices.json"
    prices = Prices(pf)
    use = {"prompt_tokens": 10, "completion_tokens": 10}
    assert prices.cost("big", False, use) is None             # no file yet
    pf.write_text(json.dumps({"big": {"input": 1, "output": 1}}))
    assert prices.cost("big", False, use) == pytest.approx(0.00002)
    assert prices.cost("big", False, None) is None             # no usage reported
    assert prices.cost("other", True, None) == 0.0             # local is always free


def test_budget_caps_reload_without_restart(tmp_path, monkeypatch):
    import trioditis_metrics.guard as guard_mod
    cap_file = tmp_path / "budget.json"
    monkeypatch.setattr(guard_mod, "DEFAULT_CONFIG_PATH", cap_file)
    guard = BudgetGuard(overspent_db())                        # $5 spent today
    assert "daily cap" in guard.check()                        # default $1/day
    cap_file.write_text(json.dumps({"daily_usd": 10, "monthly_usd": 100}))
    assert guard.check() is None


def test_refused_requests_are_logged_without_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)
    c = make_client(lambda req: ok("x"), cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    assert c.post("/v1/chat/completions", json=body("hi"), headers={"Authorization": "Bearer wrong-guess"}).status_code == 401
    [rec] = [json.loads(line) for line in (tmp_path / "security.jsonl").read_text().splitlines()]
    assert rec["path"] == "/v1/chat/completions" and rec["reason"] == "invalid or missing API key"
    assert "wrong-guess" not in (tmp_path / "security.jsonl").read_text()


def test_browser_pages_cannot_reach_a_keyless_router(tmp_path, monkeypatch):
    """No key means anyone on 127.0.0.1 is trusted, so a web page must not count as one:
    DNS rebinding shows up as a foreign Host, a cross-site POST as a foreign Origin."""
    from trioditis.security import host_header_is_local, origin_is_local
    for good in ("127.0.0.1:8787", "localhost", "[::1]:8787", "trioditis.localhost:8787", "127.0.0.2"):
        assert host_header_is_local(good), good
    for bad in ("evil.example", "192.168.1.5:8787", "", None, "localhost.evil.example", "::1:8787"):
        assert not host_header_is_local(bad), bad
    assert origin_is_local("http://localhost:3000") and origin_is_local("https://127.0.0.1")
    for bad in ("http://evil.example", "null", "file://", "", "http://localhost.evil.example"):
        assert not origin_is_local(bad), bad

    c = make_client(lambda req: ok("x"), cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    h = {"Host": "evil.example:8787"}
    assert c.post("/v1/chat/completions", json=body("hi"), headers=h).status_code == 403
    assert c.get("/health", headers=h).status_code == 403  # nothing answers a rebound page, not even health
    assert c.post("/v1/chat/completions", json=body("hi"), headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.post("/v1/chat/completions", json=body("hi"), headers={"Origin": "http://localhost:3000"}).status_code == 200  # a local UI
    assert c.post("/v1/chat/completions", json=body("hi")).status_code == 200  # a plain client sends no Origin
    reasons = [json.loads(line)["reason"] for line in (tmp_path / "security.jsonl").read_text().splitlines()]
    assert reasons == ["foreign host 'evil.example:8787'", "foreign host 'evil.example:8787'", "foreign origin 'http://evil.example'"]

    # A form or text/plain POST is what a page can send without a CORS preflight: refused always.
    r = c.post("/v1/chat/completions", content=json.dumps(body("hi")), headers={"Content-Type": "text/plain"})
    assert r.status_code == 415 and "application/json" in r.text
    assert c.post("/v1/chat/completions", content=json.dumps(body("hi")),
                  headers={"Content-Type": "application/json; charset=utf-8"}).status_code == 200

    # With a key, the key is the defence: a page cannot send it, and a remote UI that has it may call from anywhere.
    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)
    auth = {"Authorization": "Bearer router-key-" + "x" * 30}
    assert c.post("/v1/chat/completions", json=body("hi"), headers={**h, **auth, "Origin": "http://ui.example"}).status_code == 200
    assert c.post("/v1/chat/completions", json=body("hi"), headers={**h, "Origin": "http://ui.example"}).status_code == 401


def test_without_a_key_only_this_computer_is_answered(monkeypatch, tmp_path):
    # The Host header proves nothing outside a browser: a remote caller writes "127.0.0.1" itself, and a reverse
    # proxy writes it for everyone (nginx's default). uvicorn --factory skips the bind check, so the guard checks.
    from starlette.testclient import TestClient

    from trioditis.security import is_loopback
    assert is_loopback("::ffff:127.0.0.1") and is_loopback("::1") and not is_loopback("::ffff:203.0.113.9")
    seen = []
    app = make_client(lambda req: seen.append(req.url.host) or ok("x"),
                      cfg(logging={"path": str(tmp_path / "decisions.jsonl")})).app
    remote = TestClient(app, base_url="http://127.0.0.1:8787", client=("203.0.113.9", 40000))
    r = remote.post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 403 and "answers only this computer" in r.text
    assert remote.get("/health").status_code == 403
    local = TestClient(app, base_url="http://127.0.0.1:8787", client=("::ffff:127.0.0.1", 40000))
    for header in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "Via", "X-Forwarded-Host"):
        r = local.post("/v1/chat/completions", json=body("python bug"), headers={header: "203.0.113.9"})
        assert r.status_code == 403 and header.lower() in r.text, header
    assert local.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    assert seen == ["api.example.com"]  # only the local call reached a provider
    reasons = [json.loads(line)["reason"] for line in (tmp_path / "security.jsonl").read_text().splitlines()]
    assert reasons[:3] == ["caller 203.0.113.9 is not this computer"] * 2 + ["forwarded by a proxy (x-forwarded-for)"]

    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)  # with a key, the key is the defence
    auth = {"Authorization": "Bearer router-key-" + "x" * 30, "X-Forwarded-For": "203.0.113.9"}
    assert remote.post("/v1/chat/completions", json=body("python bug"), headers=auth).status_code == 200


def test_old_names_are_ignored_since_0_5(monkeypatch, tmp_path):
    from trioditis.envvars import env
    from trioditis_metrics.home import data_home
    monkeypatch.delenv("TRIODITIS_CONFIG", raising=False)
    monkeypatch.setenv("SWITCHBOARD_CONFIG", "old.yaml")
    assert env("CONFIG") is None
    monkeypatch.setenv("TRIODITIS_CONFIG", "new.yaml")
    assert env("CONFIG") == "new.yaml"
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    monkeypatch.setenv("ARCADE_HOME", str(tmp_path / "old"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".arcade").mkdir()
    assert data_home() == tmp_path / ".trioditis"  # neither $ARCADE_HOME nor ~/.arcade is read


def _fresh_home(monkeypatch, tmp_path):
    from trioditis_metrics import home
    monkeypatch.delenv("TRIODITIS_HOME", raising=False)
    monkeypatch.delenv("HLIDSKJALV_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(home, "_warned", False)
    return home


def test_data_home_is_trioditis_home_first(monkeypatch, tmp_path, capsys):
    home = _fresh_home(monkeypatch, tmp_path)
    assert home.data_home() == tmp_path / ".trioditis"  # nothing set, nothing on disk
    monkeypatch.setenv("HLIDSKJALV_HOME", str(tmp_path / "old"))
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "new"))
    assert home.data_home() == tmp_path / "new"
    assert capsys.readouterr().err == ""  # the old name is not read, so no warning


def test_old_home_variable_still_works_with_one_warning(monkeypatch, tmp_path, capsys):
    home = _fresh_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HLIDSKJALV_HOME", str(tmp_path / "custom"))
    assert home.data_home() == tmp_path / "custom"
    assert home.data_home() == tmp_path / "custom"
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "HLIDSKJALV_HOME is deprecated" in err and "TRIODITIS_HOME" in err


def test_an_old_install_keeps_its_folder_until_the_new_one_holds_its_files(monkeypatch, tmp_path, capsys):
    home = _fresh_home(monkeypatch, tmp_path)
    (tmp_path / ".hlidskjalv").mkdir()
    assert home.data_home() == tmp_path / ".trioditis"  # Lunete's folder alone is not Trioditis's
    (tmp_path / ".hlidskjalv" / "metrics.db").touch()
    assert home.data_home() == tmp_path / ".hlidskjalv"  # an upgrade never starts from an empty folder
    (tmp_path / ".trioditis").mkdir()
    assert home.data_home() == tmp_path / ".hlidskjalv"  # nor from an empty new one
    (tmp_path / ".trioditis" / "metrics.db").touch()
    assert home.data_home() == tmp_path / ".trioditis"
    assert capsys.readouterr().err == ""


# ------------------------------------------------------------------ rate limits, per-provider caps, accounts

def test_ratelimit_headers_parse_all_three_families():
    from trioditis_metrics.ratelimits import parse
    now = 1_800_000_000.0
    a = parse({"anthropic-ratelimit-requests-limit": "1000", "anthropic-ratelimit-requests-remaining": "999",
               "anthropic-ratelimit-requests-reset": "2027-01-15T10:00:30Z",
               "anthropic-ratelimit-input-tokens-remaining": "1999000", "content-type": "application/json"}, now)
    from datetime import datetime
    assert a["requests"] == {"limit": 1000, "remaining": 999,
                             "reset_at": datetime(2027, 1, 15, 10, 0, 30, tzinfo=UTC).timestamp()}
    assert a["input_tokens"]["remaining"] == 1999000
    o = parse({"x-ratelimit-limit-tokens": "30000", "x-ratelimit-remaining-tokens": "29000",
               "x-ratelimit-reset-tokens": "6m0s", "x-ratelimit-reset-requests": "12ms"}, now)
    assert o["tokens"] == {"limit": 30000, "remaining": 29000, "reset_at": now + 360}
    assert o["requests"]["reset_at"] == pytest.approx(now + 0.012)
    r = parse({"X-RateLimit-Limit": "20", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int((now + 30) * 1000))}, now)
    assert r["requests"] == {"limit": 20, "remaining": 0, "reset_at": now + 30}
    assert parse({"x-ratelimit-limit-tokens": "-1"}, now) == {}  # Azure's "unknown"
    assert parse({"content-type": "text/plain"}, now) == {}


@pytest.mark.sqlite
def test_old_metrics_db_gains_the_provider_column(tmp_path):
    import sqlite3
    db = tmp_path / "m.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, route TEXT NOT NULL, "
                "model TEXT NOT NULL, local INTEGER NOT NULL, status INTEGER, latency_ms INTEGER, tokens_in INTEGER, "
                "tokens_out INTEGER, cost REAL, fallbacks INTEGER NOT NULL DEFAULT 0, sensitive TEXT NOT NULL DEFAULT '[]')")
    con.execute("INSERT INTO calls (ts, route, model, local, cost) VALUES (1, 'code', 'big', 0, 0.5)")
    con.commit(); con.close()
    m = MetricsDB(db)
    m.record({"route": "code", "model": "big", "local": False, "cost": 0.25, "provider": "cloud"})
    assert m.spend_since(0) == pytest.approx(0.75)
    assert m.spend_since(0, provider="cloud") == pytest.approx(0.25)
    m.record_limits("cloud", {"requests": {"limit": 10, "remaining": 3, "reset_at": 5.0}})
    m.record_limits("cloud", {"requests": {"limit": 10, "remaining": 2, "reset_at": 6.0}})
    [row] = m.limits()
    assert (row["provider"], row["name"], row["remaining"], row["reset_at"]) == ("cloud", "requests", 2, 6.0)


def test_per_provider_caps(tmp_path):
    cap_file = tmp_path / "budget.json"
    cap_file.write_text(json.dumps({"daily_usd": 10, "monthly_usd": 100, "providers": {"cloud": {"daily_usd": 0.5}}}))
    caps = BudgetCaps.load(cap_file)
    assert caps.providers == {"cloud": {"daily_usd": 0.5}}
    db = MetricsDB(tmp_path / "m.db")
    db.record({"route": "code", "model": "big", "local": False, "cost": 0.6, "provider": "cloud"})
    guard = BudgetGuard(db, caps)
    assert guard.check() is None                         # global caps fine
    assert guard.check("other") is None                  # no own caps
    assert "cloud daily cap" in guard.check("cloud")     # its own cap hit


def test_router_records_provider_and_rate_limits(tmp_path):
    db = MetricsDB(tmp_path / "m.db")

    def handler(req):
        r = ok("x").json()
        r["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        return httpx.Response(200, json=r, headers={"anthropic-ratelimit-requests-limit": "50",
                                                     "anthropic-ratelimit-requests-remaining": "49",
                                                     "anthropic-ratelimit-requests-reset": "2027-01-01T00:00:00Z"})
    c = make_client(handler, metrics=db)
    assert c.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    [row] = db.recent()
    assert (row["model"], row["provider"]) == ("big", "cloud")
    [lim] = db.limits()
    assert (lim["provider"], lim["name"], lim["remaining"]) == ("cloud", "requests", 49)


def test_provider_cap_blocks_only_that_provider(tmp_path):
    db = MetricsDB(tmp_path / "m.db")
    db.record({"route": "code", "model": "big", "local": False, "cost": 5.0, "provider": "cloud"})
    seen = []

    @not_ollama
    def handler(req):
        seen.append(req.url.host)
        return ok("x")
    c = make_client(handler, metrics=db, caps=BudgetCaps(daily_usd=100, monthly_usd=100, providers={"cloud": {"monthly_usd": 1}}))
    r = c.post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "coder"
    assert seen == ["localhost"]


def test_account_adapters(tmp_path, monkeypatch):
    monkeypatch.setenv("OR_KEY", "sk-or-xxxxxxxxxxxxxxxxxxxx")
    monkeypatch.setenv("OR_ADMIN", "sk-or-mgmt-xxxxxxxxxxxxxxxx")
    monkeypatch.setenv("ANTHROPIC_ADMIN", "sk-ant-admin01-xxxxxxxxxxxx")
    monkeypatch.setenv("OPENAI_ADMIN", "sk-admin-xxxxxxxxxxxxxxxxxx")
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    config = cfg(providers={
        "local": {"base_url": "http://localhost:11434/v1", "local": True},
        "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"},
        "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "OR_KEY", "admin_key_env": "OR_ADMIN"},
        "anthropic": {"base_url": "https://api.anthropic.com/v1", "api_key_env": "CLOUD_KEY", "admin_key_env": "ANTHROPIC_ADMIN"},
        "openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "CLOUD_KEY", "admin_key_env": "OPENAI_ADMIN"},
        "nokey": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "UNSET_KEY_ENV"},
    })
    calls = []

    def handler(req):
        calls.append((req.url.host, req.url.path, req.headers.get("authorization") or req.headers.get("x-api-key")))
        if req.url.path == "/api/v1/key":
            return httpx.Response(200, json={"data": {"usage": 12.5, "usage_monthly": 3.25, "usage_daily": 0.1, "limit": 20,
                                                       "limit_remaining": 7.5, "is_free_tier": False, "effective_budget": None}})
        if req.url.path == "/api/v1/credits":
            return httpx.Response(200, json={"data": {"total_credits": 100.5, "total_usage": 25.75}})
        if req.url.path == "/v1/organizations/cost_report":
            assert req.headers["anthropic-version"] == "2023-06-01"
            return httpx.Response(200, json={"data": [{"results": [{"currency": "USD", "amount": "123.45"}, {"currency": "USD", "amount": "6.55"}]}],
                                             "has_more": False})
        if req.url.path == "/v1/organization/costs":
            return httpx.Response(200, json={"data": [{"results": [{"amount": {"value": 0.42, "currency": "usd"}}]}], "has_more": False})
        return httpx.Response(404)

    out = tmp_path / "accounts.json"
    c = make_client(handler, config, accounts_file=out)
    r = c.get("/v1/accounts").json()
    p = r["providers"]
    assert p["openrouter"]["label"] == "OpenRouter balance" and p["openrouter"]["remaining"] == pytest.approx(74.75)
    assert p["openrouter"]["used_month"] == 3.25
    assert p["anthropic"] == {**p["anthropic"], "kind": "spend", "used": 1.3}      # cents -> dollars
    assert p["openai"]["used"] == pytest.approx(0.42)
    assert p["nokey"]["error"] == "no API key set"
    assert p["cloud"]["error"].startswith("no adapter")
    assert "local" not in p
    assert json.loads(out.read_text())["providers"]["openai"]["used"] == pytest.approx(0.42)
    # keys only ever go to the provider's own host, and the admin key only to the admin endpoints
    assert all(h in ("openrouter.ai", "api.anthropic.com", "api.openai.com") for h, _, _ in calls)
    assert [a for h, path, a in calls if path == "/api/v1/credits"] == ["Bearer sk-or-mgmt-xxxxxxxxxxxxxxxx"]

    first = len(calls)
    # Within a minute the last reading is served: a page looping <img src=/v1/accounts> can't make the router hammer the
    # providers' account APIs with the admin keys (audit S7).
    assert [c.get("/v1/accounts").json() for _ in range(5)] == [r] * 5 and len(calls) == first
    monkeypatch.setattr("trioditis.app.ACCOUNTS_FRESH_S", 0)  # an older reading is read again
    c.get("/v1/accounts")
    assert len(calls) == 2 * first


def test_streaming_asks_for_usage_and_retries_without_it_once():
    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: {"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\ndata: [DONE]\n\n'
    seen = []

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in sse.split(b"\n\n")[:-1]:
                yield part + b"\n\n"

    @not_ollama
    def handler(req):
        sent = json.loads(req.content)
        seen.append(sent.get("stream_options"))
        if sent.get("stream_options"):
            return httpx.Response(400, json={"error": {"message": "Unrecognized request argument supplied: stream_options"}})
        return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})

    r = make_client(handler).post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.status_code == 200 and r.content == sse
    assert seen == [{"include_usage": True}, None]  # asked once, then retried without

    from dataclasses import replace
    config = cfg()
    for name, p in list(config.providers.items()):
        config.providers[name] = replace(p, stream_usage=False)
    seen.clear()
    make_client(handler, config=config).post("/v1/chat/completions", json=body("hello", stream=True))
    assert seen == [None]  # switched off per provider: never asked

    @not_ollama
    def other_400(req):  # a 400 for another reason is passed through, not retried
        seen.append(1)
        return httpx.Response(400, json={"error": {"message": "max_tokens too large"}})
    seen.clear()
    r = make_client(other_400).post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.status_code == 400 and len(seen) == 1 and b"max_tokens" in r.content


def test_unpriced_cloud_calls_are_recorded_and_can_count_toward_caps():
    from trioditis_metrics.guard import BudgetCaps, BudgetGuard

    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    tmp = Path(tempfile.mkdtemp())
    metrics = MetricsDB(tmp / "metrics.db")
    c = make_client(handler, config=cfg(), metrics=metrics)
    assert c.post("/v1/chat/completions", json=body("fix my python script", model="route/code")).status_code == 200
    rows = metrics.recent(5)
    assert rows and rows[0]["unpriced"] == 1 and rows[0]["cost"] is None  # a cloud call, answered, no price known
    assert metrics.unpriced_today() == 1
    guard = BudgetGuard(metrics, BudgetCaps(daily_usd=1.0, assume_unpriced_usd=2.0))
    assert "daily cap reached" in (guard.check("cloud") or "")
    assert BudgetGuard(metrics, BudgetCaps(daily_usd=1.0)).check("cloud") is None  # default: unpriced counts $0, as documented


def _sse_stream(parts, fail_after=False):
    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in parts:
                yield part
            if fail_after:
                raise httpx.ReadError("connection reset")
    return Chunks()


def test_a_priced_cloud_stream_without_usage_is_charged_its_estimate(tmp_path):
    # The provider ignores stream_options.include_usage: no usage block, so the call would count $0.
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"big": {"input": 3, "output": 15}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    sse = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b"data: [DONE]\n\n"]
    c = make_client(lambda req: httpx.Response(200, stream=_sse_stream(sse),
                                               headers={"content-type": "text/event-stream"}),
                    metrics=metrics, prices=Prices(pf))
    r = c.post("/v1/chat/completions", json=body("python bug", stream=True, max_tokens=1000))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "big"
    row = metrics.recent(1)[0]
    assert row["cost"] and row["cost"] >= 1000 * 15 / 1e6  # at least the output tokens it may have used
    assert row["unpriced"] == 0
    assert metrics.spend_today() == pytest.approx(row["cost"])


@pytest.mark.parametrize("delta", [{"content": "word "}, {"reasoning": "word "},
                                   {"reasoning_details": [{"type": "reasoning.text", "text": "word "}]}],
                         ids=["answer", "reasoning", "reasoning_details"])
def test_a_stream_the_client_closes_is_charged_for_what_was_streamed_not_max_tokens(tmp_path, delta):
    """Cline asks for max_tokens 32000 and the user stops it after a few words: the provider never sends usage.
    Driven at the ASGI level, as uvicorn does (spec 2.3): the client's disconnect cancels the stream."""
    import anyio
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"big": {"input": 3, "output": 15}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    word = b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n"

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100_000):
                yield word
                await anyio.sleep(0)

    c = make_client(lambda req: httpx.Response(200, stream=Endless(), headers={"content-type": "text/event-stream"}),
                    config=cfg(logging={"path": str(tmp_path / "decisions.jsonl")}), metrics=metrics, prices=Prices(pf))
    data = json.dumps(body("python bug", stream=True, max_tokens=32000)).encode()
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
             "query_string": b"", "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8787),
             "headers": [(b"host", b"127.0.0.1:8787"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(data)).encode())]}
    got = {"bytes": 0, "status": None}

    async def drive():
        gone = anyio.Event()
        asked = []

        async def receive():
            if not asked:
                asked.append(1)
                return {"type": "http.request", "body": data, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                got["status"] = msg["status"]
            elif msg["type"] == "http.response.body":
                got["bytes"] += len(msg.get("body", b""))
                if got["bytes"] >= 50 * len(word):
                    gone.set()

        await c.app(scope, receive, send)

    with c:
        c.portal.call(drive)
        for _ in range(200):  # the call is recorded once the closed stream is finalized
            if metrics.recent(1):
                break
            time.sleep(0.01)
    assert got["status"] == 200 and got["bytes"] < 1000 * len(word)  # it stopped early, not at the end
    row = metrics.recent(1)[0]
    full = Prices(pf).estimate("big", 0, 32000)
    assert row["cost"] and row["cost"] < full / 10  # not the whole max_tokens
    assert row["cost"] >= 50 * len("word ") / 4 * 15 / 1e6  # at least the words the client received
    assert metrics.spend_today() == pytest.approx(row["cost"])
    line = json.loads((tmp_path / "decisions.jsonl").read_text().splitlines()[-1])
    assert line["cancelled"] is True and line["status"] == 200


def _streamed_tokens(stream: bytes) -> int:
    from trioditis.app import _Tail
    tail = _Tail()
    tail.add(stream)
    return tail.streamed_tokens()


def test_the_streamed_text_is_read_from_the_events():
    ev = b'data: {"choices":[{"index":0,"delta":{"content":"abcd"}}]}\n\n'
    assert _streamed_tokens(ev * 100) == 200  # 400 letters of answer text, two to a token
    tool = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"a\\":1}"}}]}}]}\n\n'
    assert _streamed_tokens(tool) == 7  # {"a":1}: six signs and a letter
    assert _streamed_tokens(b"garbage!" * 50) == 200  # nothing readable: every byte counts


def _details(**item) -> dict:
    return {"reasoning_details": [item]}


@pytest.mark.parametrize("delta, letters", [
    ({"reasoning_content": "abcd"}, 4),
    ({"reasoning": "abcd"}, 4),
    (_details(type="reasoning.text", text="abcd", signature="s" * 90), 4),
    (_details(type="reasoning.summary", summary="abcd"), 4),
    ({"reasoning_details": [{"type": "reasoning.text", "text": "ab"}, {"type": "reasoning.text", "text": "cd"}]}, 4),
    ({"reasoning": "abcd", "reasoning_content": "abcd"} | _details(type="reasoning.text", text="abcd"), 4),
    ({"reasoning": "abcd", "reasoning_content": ""}, 4),
    ({"reasoning": "ab"} | _details(type="reasoning.text", text="abcd"), 4),
    ({"content": "efgh", "reasoning": "abcd"} | _details(type="reasoning.text", text="abcd"), 8),
    ({"content": "abcd", "reasoning": {"text": "x"}, "reasoning_details": ["x", {"text": 5}, None]}, 4),
    ({"content": "abcd", "reasoning": None, "reasoning_details": "x"}, 4),
], ids=["reasoning_content", "reasoning", "details", "summary", "two parts", "three fields at once", "one empty",
        "the longer of two", "beside the answer", "odd parts", "odd fields"])
def test_thinking_counts_in_whichever_field_it_streams_and_only_once(delta, letters):
    ev = b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n"
    assert _streamed_tokens(ev * 100) == pytest.approx(letters * 100 / 2, abs=1)


def test_a_cloud_answer_without_usage_or_price_is_flagged_unpriced():
    metrics = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    c = make_client(lambda req: ok("big-1"), metrics=metrics)  # no usage block, no prices.json
    assert c.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    row = metrics.recent(1)[0]
    assert row["cost"] is None and row["unpriced"] == 1


def test_a_stream_that_breaks_halfway_ends_with_an_error_event_and_is_logged_failed(tmp_path):
    logf = tmp_path / "decisions.jsonl"
    metrics = MetricsDB(tmp_path / "metrics.db")
    first = b'data: {"choices":[{"delta":{"content":"half an ans"}}]}\n\n'
    c = make_client(lambda req: httpx.Response(200, stream=_sse_stream([first], fail_after=True),
                                               headers={"content-type": "text/event-stream"}),
                    config=cfg(logging={"path": str(logf)}), metrics=metrics)
    r = c.post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.content.startswith(first)
    events = [e for e in r.content.decode().split("\n\n") if e.startswith("data: ")]
    assert events[-1] == "data: [DONE]"
    err = json.loads(events[-2][len("data: "):])["error"]
    assert err["code"] == "stream_broken" and "ReadError" in err["message"]
    rec = json.loads(logf.read_text().splitlines()[-1])
    assert rec["status"] == 502 and rec["error"] == "stream_broken"
    assert metrics.recent(1)[0]["status"] == 502


def test_a_stream_that_ends_early_without_finish_or_done_is_broken_too(tmp_path):
    # Step 5 F7: a clean end of the body after 3 chunks, no finish_reason and no [DONE], was relayed as a success.
    logf = tmp_path / "decisions.jsonl"
    metrics = MetricsDB(tmp_path / "metrics.db")
    chunks = [b'data: {"choices":[{"delta":{"content":"part %d"}}]}\n\n' % i for i in range(3)]
    c = make_client(lambda req: httpx.Response(200, stream=_sse_stream(chunks),
                                               headers={"content-type": "text/event-stream"}),
                    config=cfg(logging={"path": str(logf)}), metrics=metrics)
    r = c.post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.content.startswith(b"".join(chunks))
    events = [e for e in r.content.decode().split("\n\n") if e.startswith("data: ")]
    assert events[-1] == "data: [DONE]"
    err = json.loads(events[-2][len("data: "):])["error"]
    assert err["code"] == "stream_broken" and err["type"] == "upstream_error"
    assert "ended before the answer finished" in err["message"]
    rec = json.loads(logf.read_text().splitlines()[-1])
    assert rec["status"] == 502 and rec["error"] == "stream_broken"
    assert metrics.recent(1)[0]["status"] == 502


@pytest.mark.parametrize("ending", [
    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',   # Ollama, OpenRouter
    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',                  # a finish_reason, no [DONE]
    b'data: [DONE]\n\n',                                                               # [DONE], no finish_reason
])
def test_a_stream_that_ends_with_a_finish_or_done_stays_a_success(tmp_path, ending):
    logf = tmp_path / "decisions.jsonl"
    first = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    c = make_client(lambda req: httpx.Response(200, stream=_sse_stream([first, ending]),
                                               headers={"content-type": "text/event-stream"}),
                    config=cfg(logging={"path": str(logf)}))
    r = c.post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.content == first + ending
    rec = json.loads(logf.read_text().splitlines()[-1])
    assert rec["status"] == 200 and "error" not in rec


# ------------------------------------------------------------------ VS Code (Cline) shapes

def cline_turn(name="first"):
    return json.loads((Path(__file__).parent / "fixtures" / "cline_request.json").read_text())["turns"][name]


def test_cline_request_streams_tool_calls_and_usage(tmp_path):
    """What Cline 4.1 sends: a 4 KB system prompt, six tools with tool_choice auto, a short user line,
    streaming with usage requested. The router must forward the tools, keep the stream intact,
    log usage and never the prompt, and keep the client's key to itself."""
    seen = []
    sse = (b'data: {"id":"c","choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_1",'
           b'"type":"function","function":{"name":"editor","arguments":""}}]},"finish_reason":null}]}\n\n'
           b'data: {"id":"c","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":'
           b'"{\\"command\\":\\"create\\",\\"path\\":\\"hello.txt\\",\\"content\\":\\"hi\\\\n\\"}"}}]},"finish_reason":null}]}\n\n'
           b'data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
           b'data: {"id":"c","choices":[],"usage":{"prompt_tokens":3200,"completion_tokens":40,"total_tokens":3240}}\n\n'
           b'data: [DONE]\n\n')

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(sse), 64):
                yield sse[i:i + 64]

    def handler(req):
        seen.append((req.url.path, req.headers.get("authorization"), json.loads(req.content)))
        return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})

    c = make_client(handler, cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    turn = cline_turn()
    r = c.post("/v1/chat/completions", json=turn, headers={"Authorization": "Bearer my-router-key", **{"User-Agent": "ai-sdk/openai-compatible/3.0.37"}})
    assert r.status_code == 200 and r.content == sse  # the stream is relayed byte for byte, [DONE] included
    assert r.headers["content-type"].startswith("text/event-stream")
    # 30 chars of task text: the default route, and small can call tools
    assert r.headers["X-Trioditis-Route"] == "quick" and r.headers["X-Trioditis-Model"] == "small"
    path, auth, up = seen[0]
    assert auth is None  # the client's router key never goes upstream
    assert [t["function"]["name"] for t in up["tools"]] == [t["function"]["name"] for t in turn["tools"]]
    assert up["tool_choice"] == "auto" and up["stream"] is True and up["stream_options"] == {"include_usage": True}
    assert up["model"] == "llama3.2:3b" and len(up["messages"]) == 2 and up["messages"][0]["content"] == turn["messages"][0]["content"]
    [rec] = [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert rec["usage"] == {"prompt_tokens": 3200, "completion_tokens": 40, "total_tokens": 3240}
    assert "hello.txt" not in (tmp_path / "decisions.jsonl").read_text() and "ACT MODE" not in (tmp_path / "decisions.jsonl").read_text()
    assert "tools present -> needs tool calling" in rec["reasons"]

    # The follow-up turn carries the assistant's reply and a new user line; still one upstream call, same route.
    r = c.post("/v1/chat/completions", json=cline_turn("followup"))
    assert r.status_code == 200 and len(seen) == 2 and len(seen[1][2]["messages"]) == 4


def test_cline_tools_skip_models_that_cannot_call_them():
    """`coder` has no tools capability: with Cline's tools attached the code route must skip it, say why,
    and fall through to any model that can call tools rather than send a request coder cannot honour."""
    seen = []

    def handler(req):
        seen.append(json.loads(req.content)["model"])
        return ok("x")

    turn = {**cline_turn(), "model": "route/code", "stream": False}
    turn["messages"][-1]["content"] = "fix the python bug in main.py"
    import os
    os.environ.pop("CLOUD_KEY", None)  # only local models: big (tools) is unavailable, coder has none
    r = make_client(handler).post("/v1/chat/completions", json=turn)
    assert r.status_code == 200 and seen == ["llama3.2:3b"] and r.headers["X-Trioditis-Model"] == "small"
    d = make_client(handler).post("/v1/route", json=turn).json()
    assert "skip coder: no tool calling" in d["reasons"] and "no route model fits; using another route's capable model" in d["reasons"]


def test_truncated_prompt_is_flagged_from_reported_usage(tmp_path):
    """Ollama cuts a prompt past its context window without saying so; the only trace is a prompt_tokens
    count far below what was sent. The decision log marks that, with a reason Lunete can show."""
    reported = [120, 1300, 3]

    @not_ollama
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": reported.pop(0), "completion_tokens": 5}})

    c = make_client(handler, cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    turn = {**cline_turn(), "stream": False}  # ~1,500 tokens of system prompt and tools
    assert c.post("/v1/chat/completions", json=turn).status_code == 200
    assert c.post("/v1/chat/completions", json=turn).status_code == 200
    cut, fine = [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert cut["prompt_truncated"] is True and any("OLLAMA_CONTEXT_LENGTH" in r for r in cut["reasons"])
    assert "prompt_truncated" not in fine and not any("cut" in r for r in fine["reasons"])
    assert c.post("/v1/chat/completions", json=body("hi")).status_code == 200  # a tiny prompt is never judged


def test_gzipped_upstream_stream_reaches_the_client_decoded(tmp_path):
    """Anthropic's streams arrive gzip-compressed. The router sends its own headers (no Content-Encoding),
    so relaying the raw bytes gave Cline garbage ("stream ended without a finish reason") and no usage."""
    import gzip
    sse = (b'data: {"id":"c","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":null}]}\n\n'
           b'data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
           b'data: {"id":"c","choices":[],"usage":{"prompt_tokens":2100,"completion_tokens":7,"total_tokens":2107}}\n\n'
           b'data: [DONE]\n\n')
    packed = gzip.compress(sse)

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(packed), 16):
                yield packed[i:i + 16]

    def handler(req):
        return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream", "content-encoding": "gzip"})

    c = make_client(handler, cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    r = c.post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.status_code == 200 and r.content == sse and "content-encoding" not in r.headers
    [rec] = [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert rec["usage"] == {"prompt_tokens": 2100, "completion_tokens": 7, "total_tokens": 2107}


def test_chunked_body_over_the_limit_is_refused_and_logged(tmp_path):
    """No Content-Length (chunked) skips the up-front check; the read itself must stop at the cap."""
    c = make_client(lambda r: ok("x"), cfg(limits={"max_body_bytes": 1000}, logging={"path": str(tmp_path / "decisions.jsonl")}))

    def chunks():
        for _ in range(50):
            yield b"a" * 100  # 5,000 bytes in all, sent without a Content-Length

    r = c.post("/v1/chat/completions", content=chunks(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    r = c.post("/v1/chat/completions", json=body("a" * 5000))  # declared length: refused before reading
    assert r.status_code == 413
    reasons = [json.loads(line)["reason"] for line in (tmp_path / "security.jsonl").read_text().splitlines()]
    assert reasons[0] == "body too large (streamed past the limit)" and reasons[1].startswith("body too large (declared")
    assert c.post("/v1/chat/completions", json=body("hi")).status_code == 200  # a normal body is unaffected


def test_logs_rotate_once_at_their_cap(tmp_path):
    from trioditis.app import DecisionLog, SecurityLog
    log = DecisionLog(str(tmp_path / "decisions.jsonl"), False, max_bytes=300)
    for i in range(20):
        log.write({"ts": "t", "i": i, "pad": "x" * 40})
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["decisions.jsonl", "decisions.jsonl.1"]  # one backup, never more
    kept = [json.loads(line)["i"] for name in ("decisions.jsonl.1", "decisions.jsonl") for line in (tmp_path / name).read_text().splitlines()]
    assert kept == sorted(kept) and kept[-1] == 19  # the newest records survive, in order
    import os
    import stat
    if os.name == "posix":
        for p in tmp_path.iterdir():
            assert stat.S_IMODE(p.stat().st_mode) == 0o600, p.name
    sec = SecurityLog(str(tmp_path / "decisions.jsonl"), max_bytes=200)
    req = type("R", (), {"method": "POST", "url": type("U", (), {"path": "/x"})(), "client": None})()
    for _ in range(10):
        sec.write(req, "invalid or missing API key")
    assert (tmp_path / "security.jsonl.1").exists()


def test_version_flag_names_the_release(capsys):
    import pytest

    from trioditis import __version__
    from trioditis.__main__ import main
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0 and f"trioditis {__version__}" in capsys.readouterr().out


def test_client_name_from_header_or_user_agent():
    assert client_of({"user-agent": "ninshubur/0.1 (+https://github.com/alexb-joat/ninshubur)"}) == "ninshubur"
    assert client_of({"user-agent": "ai-sdk/openai-compatible/3.0.37 runtime/node.js/v24"}) == "ai-sdk"
    assert client_of({"x-trioditis-client": "Cline", "user-agent": "curl/8.5"}) == "cline"  # explicit wins
    assert client_of({"user-agent": "curl/8.5.0"}) == "curl"
    for junk in ({}, {"user-agent": ""}, {"user-agent": "<script>/1"}, {"x-trioditis-client": "a b"},
                 {"x-trioditis-client": "x" * 41}):
        assert client_of(junk) is None


def test_session_and_client_reach_the_metrics_db():
    db = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    c = make_client(lambda req: ok("llama3.2:3b"), metrics=db)
    r = c.post("/v1/chat/completions", json=body("hello"),
               headers={"X-Session-Id": "eval/run-7", "User-Agent": "ninshubur/0.1"})
    assert r.status_code == 200
    from trioditis.security import fingerprint, legacy_fingerprint
    row = db.recent()[0]
    assert row["client"] == "ninshubur"
    assert row["session_fp"] == fingerprint("eval/run-7", kind="session")  # the hash, never the id itself
    assert row["session_fp"] != legacy_fingerprint("eval/run-7")  # salted: a guessed id can't be checked
    assert [u["key"] for u in db.usage(0, by="session")] == [fingerprint("eval/run-7", kind="session")]


def test_parse_when_forms():
    from trioditis.__main__ import parse_when
    now = 1_800_000_000.0
    assert parse_when("30m", now) == now - 1800
    assert parse_when("24h", now) == now - 86400
    assert parse_when("2w", now) == now - 14 * 86400
    assert parse_when("today", now) <= now < parse_when("today", now) + 86400 + 3600
    assert parse_when("month", now) <= parse_when("today", now)
    assert parse_when("2026-10-01", now) < parse_when("2026-10-02", now)
    with pytest.raises(ValueError):
        parse_when("yesterday", now)


def test_usage_cli_reads_the_database_without_a_config(capsys, tmp_path):
    from trioditis.__main__ import main
    from trioditis.security import fingerprint
    db = MetricsDB(tmp_path / "metrics.db")
    db.record({"route": "code", "model": "big", "local": False, "status": 200, "cost": 0.02,
               "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
               "client": "ninshubur", "session_fp": fingerprint("eval/run-1", kind="session")})
    db.record({"route": "quick", "model": "small", "local": True, "status": 200, "cost": 0.0,
               "usage": {"prompt_tokens": 50, "completion_tokens": 10}, "client": "curl"})
    db.close()
    args = ["--config", str(tmp_path / "no-config.yaml"), "usage", "--db", str(tmp_path / "metrics.db")]
    with pytest.raises(SystemExit) as e:
        main(args + ["--by", "client", "--json"])
    assert e.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["key"] for r in out["rows"]] == ["ninshubur", "curl"]
    assert out["total"]["calls"] == 2 and out["total"]["cost"] == 0.02
    with pytest.raises(SystemExit):
        main(args + ["--session", "eval/run-1", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["session"] == fingerprint("eval/run-1", kind="session") and [r["key"] for r in out["rows"]] == ["big"]
    with pytest.raises(SystemExit):
        main(args)  # the table
    table = capsys.readouterr().out
    assert "total" in table and "0.0200" in table


def test_outcomes_are_recorded_for_answers_and_streams(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    sse = (b'data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null}]}\n\n'
           b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
           b'data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":2,"total_tokens":42,'
           b'"prompt_tokens_details":{"cached_tokens":32}}}\n\ndata: [DONE]\n\n')

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse

    def handler(req):
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})
        r = ok("x").json()
        r["choices"][0]["finish_reason"] = "length"
        r["usage"] = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
                      "prompt_tokens_details": {}}  # Anthropic's compatible endpoint: always empty
        return httpx.Response(200, json=r)

    c = make_client(handler, cfg(logging={"path": str(tmp_path / "decisions.jsonl")}), metrics=db)
    c.post("/v1/chat/completions", json=body("hello there"))
    c.post("/v1/chat/completions", json=body("hello again", stream=True))
    plain, streamed = sorted(db.recent(10), key=lambda r: r["id"])
    assert (plain["finish_reason"], plain["cached_tokens"]) == ("length", None)
    assert (streamed["finish_reason"], streamed["cached_tokens"]) == ("tool_calls", 32)
    assert plain["prompt_fp"] and plain["prompt_fp"] != streamed["prompt_fp"]
    logged = [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert [r.get("finish_reason") for r in logged] == ["length", "tool_calls"]


def test_usage_cli_shows_outcome_rates(capsys, tmp_path):
    from trioditis.__main__ import main
    db = MetricsDB(tmp_path / "metrics.db")
    for reason in ("stop", "stop", "stop", "length"):
        db.record({"route": "quick", "model": "small", "local": True, "status": 200, "cost": 0.0,
                   "usage": {"prompt_tokens": 50, "completion_tokens": 10}, "finish_reason": reason})
    db.close()
    args = ["usage", "--db", str(tmp_path / "metrics.db")]
    with pytest.raises(SystemExit):
        main(args + ["--json"])
    cut = json.loads(capsys.readouterr().out)["rows"][0]["rates"]["truncated"]
    assert (cut["k"], cut["n"], cut["value"]) == (1, 4, 0.25) and 0 < cut["lo"] < 0.25 < cut["hi"] < 1
    with pytest.raises(SystemExit) as e:
        main(args + ["--outcomes"])
    assert e.value.code == 0
    table = capsys.readouterr().out
    assert "cut off" in table and "25% (" in table and "cache hit" in table


def test_usage_cli_without_a_database(capsys, tmp_path):
    from trioditis.__main__ import main
    with pytest.raises(SystemExit) as e:
        main(["usage", "--db", str(tmp_path / "missing.db")])
    assert e.value.code == 0
    assert "no calls recorded yet" in capsys.readouterr().out
    assert not (tmp_path / "missing.db").exists()
    with pytest.raises(SystemExit) as e:
        main(["usage", "--since", "last tuesday", "--db", str(tmp_path / "missing.db")])
    assert e.value.code == 2


# ------------------------------------------------------------------ cap reservation

def _cloud_only_app(tmp_path, handler, daily=1.0):
    """Route 'cloudy' has only the cloud model; 'big' costs $600 per 1M output tokens, so a request
    with max_tokens=1000 is estimated at $0.60 against a $1.00 daily cap."""
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"big": {"input": 0, "output": 600}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    guard = BudgetGuard(metrics, BudgetCaps(daily_usd=daily, monthly_usd=100))
    app = create_app(cfg(routes={"cloudy": {"models": ["big"]}}, default_route="cloudy"),
                     transport=httpx.MockTransport(handler), metrics=metrics, budget=guard, prices=Prices(pf),
                     hardware_file=tmp_path / "hardware.json", accounts_file=tmp_path / "accounts.json")
    return app, guard


async def test_a_burst_cannot_overshoot_the_cap(tmp_path):
    import anyio
    gate, upstream_calls = anyio.Event(), []

    async def handler(req):
        upstream_calls.append(req.url.host)
        await gate.wait()  # the first call is still running when the second arrives
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 500}})

    app, guard = _cloud_only_app(tmp_path, handler)
    results = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787") as c:
        async def call(name):
            results[name] = await c.post("/v1/chat/completions", json=body("hi", max_tokens=1000))

        async with anyio.create_task_group() as tg:
            tg.start_soon(call, "first")
            while not upstream_calls:
                await anyio.sleep(0.01)
            assert guard.pending() == pytest.approx(0.6)
            await call("second")  # 0 spent + 0.60 held + 0.60 this call > 1.00
            gate.set()
    assert upstream_calls == ["api.example.com"]  # the second never reached the provider
    assert results["second"].status_code == 429
    assert "would be crossed" in results["second"].json()["error"]["message"]
    assert results["first"].status_code == 200
    assert guard.pending() == 0  # released once the real cost ($0.30) was recorded
    assert guard.db.spend_today() == pytest.approx(0.3)


def test_holds_are_released_after_failures_and_streams(tmp_path):
    def failing(req):
        return httpx.Response(503, json={"error": "overloaded"})

    app, guard = _cloud_only_app(tmp_path, failing)
    r = TestClient(app, base_url="http://127.0.0.1:8787").post("/v1/chat/completions", json=body("hi", max_tokens=10))
    assert r.status_code == 502 and guard.pending() == 0

    sse = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
           b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\ndata: [DONE]\n\n')

    def streaming(req):
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    (tmp_path / "s").mkdir()
    app, guard = _cloud_only_app(tmp_path / "s", streaming)
    with TestClient(app, base_url="http://127.0.0.1:8787").stream(
            "POST", "/v1/chat/completions", json=body("hi", max_tokens=10, stream=True)) as r:
        assert r.status_code == 200
        b"".join(r.iter_bytes())
    assert guard.pending() == 0  # the stream's end released it, after recording the real usage
    assert guard.db.recent()[0]["tokens_out"] == 7


# ------------------------------------------------------------------ rate limits

def _cloud_route(**over):
    return cfg(routes={"cloudy": {"models": ["big"]}}, default_route="cloudy", **over)


def test_rate_limit_comes_back_as_429_with_retry_after(tmp_path):
    logf = tmp_path / "decisions.jsonl"
    c = make_client(lambda req: httpx.Response(429, headers={"retry-after": "7"}, json={"error": "slow down"}),
                    _cloud_route(logging={"path": str(logf)}))
    r = c.post("/v1/chat/completions", json=body("hi"))
    assert r.status_code == 429
    assert r.headers["retry-after"] == "7"
    assert r.json()["error"]["type"] == "rate_limited"
    [rec] = [json.loads(line) for line in logf.read_text().splitlines()]
    assert rec["error"] == "rate_limited" and rec["failed_attempts"][0]["retry_after"] == 7


def test_retry_after_as_an_http_date_and_the_shortest_wait_wins():
    import email.utils
    import time as _time
    soon = email.utils.formatdate(_time.time() + 30, usegmt=True)
    config = cfg(providers={**BASE["providers"], "cloud2": {"base_url": "https://api2.example.com/v1"}},
                 models={**BASE["models"], "big2": {"provider": "cloud2", "id": "big-2"}},
                 routes={"cloudy": {"models": ["big", "big2"]}}, default_route="cloudy")

    def handler(req):
        if req.url.host == "api.example.com":
            return httpx.Response(429, headers={"retry-after": "120"})
        return httpx.Response(429, headers={"retry-after": soon})

    r = make_client(handler, config).post("/v1/chat/completions", json=body("hi"))
    assert r.status_code == 429
    assert 25 <= int(r.headers["retry-after"]) <= 31


def test_a_429_without_retry_after_still_says_when_to_come_back():
    # Step 5 F8: docs/compatibility.md promises Retry-After on every rate_limited 429. With none from upstream,
    # it is the wait the router itself holds that provider back for.
    from trioditis.app import DEFAULT_COOLDOWN_S
    r = make_client(lambda req: httpx.Response(429, json={"error": "slow down"}), _cloud_route()).post(
        "/v1/chat/completions", json=body("hi"))
    assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limited"
    assert DEFAULT_COOLDOWN_S - 1 <= int(r.headers["retry-after"]) <= DEFAULT_COOLDOWN_S


def test_a_rate_limit_at_zero_sets_the_retry_after_it_refills_at():
    r = make_client(lambda req: httpx.Response(429, headers={"x-ratelimit-remaining-requests": "0",
                                                             "x-ratelimit-reset-requests": "40s"}),
                    _cloud_route()).post("/v1/chat/completions", json=body("hi"))
    assert r.status_code == 429
    assert 38 <= int(r.headers["retry-after"]) <= 40


def _one_model(model: str, tmp_path, **over):
    return cfg(models={model: BASE["models"][model]}, routes={"quick": {"models": [model]}}, default_route="quick",
               logging={"path": str(tmp_path / "decisions.jsonl")}, **over)


def _records(tmp_path):
    return [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]


def test_a_prompt_longer_than_every_context_says_which_window_and_is_logged(tmp_path):
    # Step 5 F5: the default context_tokens is 8192; a long agent conversation got a bare 503 and no log line.
    c = make_client(lambda req: pytest.fail("nothing goes upstream"), _one_model("small", tmp_path))
    prompt = "secretword " * 4000                   # 44,000 characters, about 11,000 tokens
    r = c.post("/v1/chat/completions", json=body(prompt))
    assert r.status_code == 503 and r.json()["error"]["type"] == "router_error"
    msg = r.json()["error"]["message"]
    assert msg.startswith("no configured model can serve this request: small: context too small (context_tokens "
                          "8192; this request needs about 12024)")
    assert "raise context_tokens" in msg
    [rec] = _records(tmp_path)
    assert rec["status"] == 503 and rec["error"] == "refused" and rec["model"] is None and rec["route"] == "quick"
    assert any("skip small: context too small" in why for why in rec["reasons"])
    assert rec["prompt_chars"] == len(prompt) and "secretword" not in json.dumps(rec)


def test_tools_on_a_route_with_no_tool_model_says_so_and_is_logged(tmp_path):
    c = make_client(lambda req: pytest.fail("nothing goes upstream"), _one_model("coder", tmp_path))
    r = c.post("/v1/chat/completions", json=body("hi", tools=[{"type": "function", "function": {"name": "f"}}]))
    assert r.status_code == 503
    msg = r.json()["error"]["message"]
    assert "coder: no tool calling" in msg and "capabilities" in msg
    assert [rec["status"] for rec in _records(tmp_path)] == [503]


@pytest.mark.parametrize("payload, status, says", [
    (b'{"model": "auto", "messages": [', 400, "body must be JSON"),
    (b'{"model": "gpt-9", "messages": [{"role": "user", "content": "private words"}]}', 404, "unknown model 'gpt-9'"),
    (b'{"model": "route/nope", "messages": [{"role": "user", "content": "private words"}]}', 404, "unknown route"),
    (b'{"model": "auto", "messages": []}', 400, "messages must be a non-empty list"),
    (b'{"model": "auto", "messages": ["private words"]}', 400, "messages[0] must be an object"),
])
def test_the_routers_own_refusals_write_one_line_without_the_prompt(tmp_path, payload, status, says):
    c = make_client(lambda req: pytest.fail("nothing goes upstream"), _one_model("small", tmp_path))
    r = c.post("/v1/chat/completions", content=payload, headers={"content-type": "application/json"})
    assert r.status_code == status
    [rec] = _records(tmp_path)
    assert rec["status"] == status and rec["error"] == "refused" and rec["model"] is None
    assert any(says in why for why in rec["reasons"])
    assert "private words" not in json.dumps(rec)


def test_a_sensitive_prompt_with_no_local_model_is_logged_as_refused(tmp_path):
    c = make_client(lambda req: pytest.fail("nothing goes upstream"), _one_model("big", tmp_path))
    r = c.post("/v1/chat/completions", json=body("email jane@corp.com about it"))
    assert r.status_code == 422
    [rec] = _records(tmp_path)
    assert rec["status"] == 422 and rec["error"] == "refused" and rec["sensitive"]
    assert "jane@corp.com" not in json.dumps(rec)


def test_a_mix_of_rate_limit_and_failure_is_still_a_502():
    def handler(req):
        if req.url.host == "api.example.com":
            return httpx.Response(429, headers={"retry-after": "5"})
        return httpx.Response(500, json={"error": "boom"})

    r = make_client(handler).post("/v1/chat/completions", json=body("python bug"))  # big (cloud) then coder (local)
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "upstream_error"
    assert "retry-after" not in r.headers


def test_retry_after_parsing_edges():
    from trioditis.app import _retry_after
    assert _retry_after({}) is None
    assert _retry_after({"retry-after": "0"}) == 0
    assert _retry_after({"retry-after": "999999"}) == 3600  # never more than an hour
    assert _retry_after({"retry-after": "soon"}) is None
    assert _retry_after({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0  # in the past


# ------------------------------------------------------------------ models by provider id

async def test_a_model_can_be_named_by_its_provider_id():
    c = cfg()
    d = await decide(c, {"model": "big-1", "messages": [{"role": "user", "content": "hi"}]})
    assert d.route == "explicit" and d.candidates == ["big"]
    assert "client asked for big-1 (model big)" in d.reasons
    twice = cfg(models={**BASE["models"], "big-again": {"provider": "cloud", "id": "big-1"}})
    with pytest.raises(RoutingError) as e:
        await decide(twice, {"model": "big-1", "messages": [{"role": "user", "content": "hi"}]})
    assert e.value.status == 400 and "big, big-again" in e.value.message


def test_responses_name_the_exact_provider_model():
    r = make_client(lambda req: ok("x")).post("/v1/chat/completions", json={**body("hi"), "model": "big-1"})
    assert r.status_code == 200
    assert r.headers["x-trioditis-model"] == "big"
    assert r.headers["x-trioditis-upstream-model"] == "big-1"


# ------------------------------------------------------------------ prices from provider facts

FACTS = {
    "$schema": "provider-facts.v1", "generatedAt": "2026-10-14",
    "providers": {"cloudco": {
        "sources": {"pricing": {"url": "https://docs.example.com/pricing", "fetched": "2026-10-14"}},
        "models": {
            "cloudco/big-1": {"apiId": "big-1", "price": {"input": 2, "output": 10}, "sources": {"price": "pricing"}},
            "cloudco/tiny": {"apiId": "tiny-9", "price": {"input": 0.1, "output": 0.5, "longContext": {
                "threshold": 100000, "input": 0.5, "output": 2.5}}, "sources": {"price": "pricing"}},
            "cloudco/unpriced": {"apiId": "mystery"},
        }}},
}


def test_price_import_matches_by_provider_id_and_keeps_its_source():
    import datetime as dt

    from trioditis.pricefacts import FactsError, plan_import, stale_warning
    current = {"big": {"input": 3, "output": 15}, "other": {"input": 1, "output": 1}, "_note": "kept"}
    table, changes, unmatched = plan_import(FACTS, {"big": "big-1", "small": "tiny-9", "gpt": "gpt-unlisted"}, current)
    assert table["big"] == {"input": 2, "output": 10, "_source": "https://docs.example.com/pricing",
                            "_fetched": "2026-10-14"}
    assert table["small"]["long_context"] == {"threshold": 100000, "input": 0.5, "output": 2.5}
    assert table["other"] == current["other"] and table["_note"] == "kept"  # untouched
    assert unmatched == ["gpt"]
    assert any("$3/$15 -> $2/$10" in line for line in changes)
    _, again, _ = plan_import(FACTS, {"big": "big-1"}, table)
    assert again == ["big (big-1): unchanged per 1M tokens"]
    assert stale_warning(FACTS, dt.date(2026, 10, 30)) is None
    assert "47 days old" in stale_warning(FACTS, dt.date(2026, 11, 30))
    with pytest.raises(FactsError):
        plan_import({"providers": {}}, {}, {})



def test_facts_age_is_read_from_the_configured_models_price_sources(tmp_path):
    """A file made today can carry a price read weeks ago (a hand-read copy); the warning goes by the day the
    configured model's price was read, not by the file's date."""
    import datetime as dt

    from trioditis.pricefacts import check_lines, stale_warning
    facts = {"$schema": "provider-facts.v1", "generatedAt": "2026-12-18", "providers": {"google": {
        "sources": {"pricing@2026-10-14": {"url": "https://example.test/old", "fetched": "2026-10-14"},
                    "pricing": {"url": "https://example.test/new", "fetched": "2026-12-18"}},
        "models": {"google/old": {"apiId": "old-1", "status": "active", "price": {"input": 1, "output": 2},
                                  "sources": {"price": "pricing@2026-10-14"}},
                   "google/new": {"apiId": "new-1", "status": "active", "price": {"input": 1, "output": 2},
                                  "sources": {"price": "pricing"}}}}}}
    today = dt.date(2026, 12, 18)
    assert stale_warning(facts, today) is None
    assert stale_warning(facts, today, {"fresh": "new-1"}) is None
    warning = stale_warning(facts, today, {"fresh": "new-1", "gem": "old-1"})
    assert warning and "gem" in warning and "fresh" not in warning and "65 days" in warning and "2026-10-14" in warning
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts), encoding="utf-8")
    assert any("gem" in line and "65 days" in line for line in check_lines(str(path), {"gem": "old-1"}, today))

def test_prices_import_cli_writes_a_private_file(tmp_path, capsys):
    import os
    import stat

    from trioditis.__main__ import main
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(json.dumps(BASE))  # JSON is valid YAML
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps(FACTS))
    prices = tmp_path / "prices.json"
    args = ["--config", str(cfg_file), "prices", "import", str(facts), "--prices", str(prices)]
    with pytest.raises(SystemExit) as e:
        main(args + ["--dry-run"])
    assert e.value.code == 0 and not prices.exists()
    with pytest.raises(SystemExit) as e:
        main(args)
    assert e.value.code == 0
    assert json.loads(prices.read_text())["big"]["input"] == 2
    if os.name == "posix":
        assert stat.S_IMODE(prices.stat().st_mode) == 0o600
    assert Prices(prices).estimate("big", 1_000_000, 0) == 2.0


def test_prices_import_with_nothing_to_import_exits_1_and_writes_nothing(tmp_path, capsys):
    # docs/compatibility.md (stable exit codes): no configured cloud model in the facts file -> 1, no file written.
    from trioditis.__main__ import main
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(json.dumps(BASE))
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({**FACTS, "providers": {}}))
    prices = tmp_path / "prices.json"
    with pytest.raises(SystemExit) as e:
        main(["--config", str(cfg_file), "prices", "import", str(facts), "--prices", str(prices)])
    assert e.value.code == 1 and not prices.exists()
    assert "nothing to import" in capsys.readouterr().out


# ------------------------------------------------------------------ coding agents

AGENT_ROUTES = {"code": {"models": ["big", "coder"], "keywords": ["python"],
                         "tool_keywords": ["editor", "read_file", "run_command", "search_codebase"]},
                "quick": {"models": ["small"]}}


async def test_a_coding_agents_tools_route_it_to_code_and_its_follow_ups_stay():
    from trioditis.router import SessionPins
    c, pins = cfg(routes=AGENT_ROUTES), SessionPins(1800)
    first, follow = cline_turn("first"), cline_turn("followup")
    d1 = await decide(c, {**first, "model": "auto"}, pins=pins)
    assert d1.route == "code"
    assert any("tools: read_files, search_codebase, editor, run_commands" in r for r in d1.reasons)
    d2 = await decide(c, {**follow, "model": "auto"}, pins=pins)  # "proceed": no keyword of its own
    assert d2.route == "code" and "agent conversation pinned to code" in d2.reasons
    # Without tool keywords configured, the same request falls to the default route, as before.
    assert (await decide(cfg(), {**first, "model": "auto"})).route == "quick"


async def test_agent_pins_need_tools_and_differ_per_task():
    from trioditis.router import SessionPins, agent_key
    c, pins = cfg(routes=AGENT_ROUTES), SessionPins(1800)
    plain = body("a python question")  # no tools: never pinned by content
    await decide(c, plain, pins=pins)
    assert (await decide(c, body("thanks"), pins=pins)).route == "quick"
    sys_msg = {"role": "system", "content": "You are an agent."}
    a = [sys_msg, {"role": "user", "content": "task one"}]
    b = [sys_msg, {"role": "user", "content": "task two"}]
    assert agent_key(a) != agent_key(b)
    assert agent_key(a + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "proceed"}]) == agent_key(a)


def test_tool_names_and_token_estimate_count_tools():
    from trioditis.router import estimate_tokens, tool_names
    tools = [{"type": "function", "function": {"name": "Editor", "parameters": {"type": "object", "properties": {}}}},
             {"type": "function", "function": {"name": "run_commands"}}, "junk", {"type": "function"}]
    b = {**body("hi"), "tools": tools}
    assert tool_names(b) == ["editor", "run_commands"]
    assert estimate_tokens(b) > estimate_tokens(body("hi"))


# ------------------------------------------------------------------ ordering, cooldowns, fallbacks

THREE = {
    "providers": {**BASE["providers"], "cloud2": {"base_url": "https://api2.example.com/v1", "api_key_env": "CLOUD_KEY"}},
    "models": {**BASE["models"], "mid": {"provider": "cloud2", "id": "mid-1", "capabilities": ["tools"]},
               "mystery": {"provider": "cloud2", "id": "mystery-1"}},
}


async def test_prefer_cheapest_puts_local_first_then_cost_and_unpriced_last(tmp_path):
    from trioditis.router import Signals
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"big": {"input": 3, "output": 15}, "mid": {"input": 0.1, "output": 0.5}}))
    c = cfg(**THREE, routes={"quick": {"models": ["mystery", "big", "mid", "small"], "prefer": "cheapest"}})
    d = await decide(c, body("hello"), signals=Signals(prices=Prices(pf)))
    assert d.candidates == ["small", "mid", "big", "mystery"]
    assert d.estimates["small"] == {"usd": 0.0} and d.estimates["mystery"] == {"usd": None}
    assert d.estimates["mid"]["usd"] < d.estimates["big"]["usd"]
    assert any("prefer cheapest" in r and "no price for mystery" in r for r in d.reasons)
    assert "estimates" in d.as_dict()
    # configured order (the default) ignores prices
    plain = cfg(**THREE, routes={"quick": {"models": ["mystery", "big", "mid", "small"]}})
    assert (await decide(plain, body("hello"), signals=Signals(prices=Prices(pf)))).candidates[0] == "mystery"


async def test_prefer_fastest_orders_by_median_latency():
    from trioditis.router import Signals
    c = cfg(**THREE, routes={"quick": {"models": ["big", "mid", "small"], "prefer": "fastest"}})
    lat = {"big": 900, "small": 300}
    d = await decide(c, body("hello"), signals=Signals(latency=lat.get))
    assert d.candidates == ["small", "big", "mid"]  # mid has no data yet: last
    assert any("no data yet for mid" in r for r in d.reasons)


def test_prefer_must_be_known():
    with pytest.raises(ConfigError):
        cfg(routes={"quick": {"models": ["small"], "prefer": "random"}})


def test_median_latency_of_recent_successful_calls(tmp_path):
    db = MetricsDB(tmp_path / "metrics.db")
    for ms, status in ((100, 200), (300, 200), (200, 200), (9000, 500)):
        db.record({"route": "quick", "model": "small", "local": True, "status": status, "latency_ms": ms})
    assert db.latency_p50("small", 0) == 200  # the failure is not counted
    assert db.latency_p50("other", 0) is None


def test_a_rate_limited_provider_is_tried_last_until_its_wait_ends():
    seen = []

    @not_ollama
    def handler(req):
        seen.append(req.url.host)
        if req.url.host == "api.example.com":
            return httpx.Response(429, headers={"retry-after": "30"}, json={"error": "slow down"})
        return ok("x")

    c = make_client(handler)  # route code: big (cloud) first, coder (local) second
    assert c.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    assert seen == ["api.example.com", "localhost"]
    seen.clear()
    r = c.post("/v1/route", json=body("python bug"))
    assert r.json()["model"] == "coder"
    assert any(x.startswith("big: rate-limited until") for x in r.json()["reasons"])
    assert c.post("/v1/chat/completions", json=body("python bug")).status_code == 200
    assert seen == ["localhost"]  # the cloud model is not asked again during its wait


def test_cooldowns_expire_cap_at_an_hour_and_follow_a_zero_rate_limit():
    import time as _time

    from trioditis.app import _remember_limits
    from trioditis.router import Cooldowns
    cd = Cooldowns()
    cd.wait("a", seconds=-5)
    assert cd.until("a") is None  # already over
    cd.wait("b", seconds=10 * 86400)
    assert cd.until("b") <= _time.time() + Cooldowns.MAX_S + 1
    cd.wait("c", until=_time.time() - 1)
    assert cd.until("c") is None
    db = MetricsDB(Path(tempfile.mkdtemp()) / "metrics.db")
    _remember_limits(db, "openai", {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "20s",
                                    "x-ratelimit-limit-requests": "500"}, cd)
    assert 15 < cd.until("openai") - _time.time() <= 21


async def test_fallback_never_reaches_a_model_that_is_only_called_by_name():
    c = cfg(**THREE, routes={"quick": {"models": ["small"]}, "vis": {"models": ["coder"]}}, default_route="quick")
    # small has no vision; the fallback may take another route's model or a local one, but never "big" or "mid",
    # which no route lists (callable by name only).
    img = {"model": "route/quick", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": "data:,"}}]}]}
    with pytest.raises(RoutingError):
        await decide(c, img)  # big has vision but is listed in no route here
    c2 = cfg(**THREE, routes={"quick": {"models": ["small"]}, "vis": {"models": ["big"]}}, default_route="quick")
    assert (await decide(c2, img)).candidates == ["big"]  # listed by another route: allowed


# ------------------------------------------------------------------ packaging: templates and init

def test_packaged_templates_match_the_repository_copies():
    root = Path(__file__).resolve().parent.parent
    tpl = root / "trioditis" / "templates"
    assert (tpl / "config.example.yaml").read_text() == (root / "config.example.yaml").read_text()
    assert (tpl / "env.example").read_text() == (root / ".env.example").read_text()


def test_init_writes_a_working_folder_and_never_overwrites(tmp_path, capsys):
    import os
    import stat

    from trioditis.__main__ import main
    folder = tmp_path / "router"
    with pytest.raises(SystemExit) as e:
        main(["init", "--dir", str(folder)])
    assert e.value.code == 0
    assert (folder / "config.yaml").exists() and (folder / ".env").exists()
    if os.name == "posix":
        for f in (".env", "config.yaml"):
            assert stat.S_IMODE((folder / f).stat().st_mode) == 0o600, f
    (folder / "config.yaml").write_text("# mine\n" + (folder / "config.yaml").read_text())
    with pytest.raises(SystemExit):
        main(["init", "--dir", str(folder)])
    assert (folder / "config.yaml").read_text().startswith("# mine")  # kept
    assert "kept" in capsys.readouterr().out
    main(["--config", str(folder / "config.yaml"), "check"])  # the written config is valid as it is
    assert "config OK" in capsys.readouterr().out


def test_init_says_how_big_the_local_models_are_as_the_readme_does(tmp_path, capsys):
    """The quick start's models are a download of several GB, and a first run has to hear it (first ten minutes, 25 Dec)."""
    from trioditis.__main__ import main
    folder = tmp_path / "router"
    with pytest.raises(SystemExit):
        main(["init", "--dir", str(folder)])
    out = capsys.readouterr().out
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    pulled = re.findall(r"ollama pull (\S+)", readme.split("**1.** Install [Ollama]")[1].split("```")[1])
    assert len(pulled) == 3 and all(name in out for name in pulled)
    assert "about 7 GB" in out and "about 7 GB" in readme.split("**1.** Install [Ollama]")[1].split("```")[0]
    with pytest.raises(SystemExit):
        main(["init", "--dir", str(folder)])
    assert "7 GB" not in capsys.readouterr().out  # a folder that is set up already


def test_check_names_a_missing_key_variable_and_never_prints_a_key(tmp_path, capsys, monkeypatch):
    from trioditis.__main__ import main
    folder = tmp_path / "router"
    with pytest.raises(SystemExit):
        main(["init", "--dir", str(folder)])
    capsys.readouterr()
    monkeypatch.chdir(folder)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    main(["--config", str(folder / "config.yaml"), "check"])
    assert "missing $ANTHROPIC_API_KEY" in capsys.readouterr().out  # the variable to set, by name
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-MARKER-never-printed")
    main(["--config", str(folder / "config.yaml"), "check"])
    seen = capsys.readouterr()
    assert "MARKER" not in seen.out + seen.err  # a key that is set shows only as set
    assert "claude-sonnet            cloud  key set (not tested)" in seen.out


def test_unknown_config_keys_are_warnings_with_the_nearest_known_key():
    raw = json.loads(json.dumps(BASE))
    raw["limits"] = {"upstream_timeout": 30}  # the real key is upstream_timeout_s
    raw["providers"]["local"]["locl"] = True
    raw["routes"]["quick"]["zzz"] = 1
    raw["defaults_route"] = "quick"
    c = parse_config(raw)
    assert c.limits.upstream_timeout_s == 120.0  # ignored, so the default stays: the reason for the warning
    assert c.warnings == (
        "unknown key defaults_route is ignored; did you mean default_route?",
        "unknown key providers.local.locl is ignored; did you mean local?",
        "unknown key routes.quick.zzz is ignored; known keys here: description, effort, examples, keywords, local_only, "
        "models, patterns, prefer, tool_keywords",
        "unknown key limits.upstream_timeout is ignored; did you mean upstream_timeout_s?",
    )
    assert cfg().warnings == ()


@pytest.mark.parametrize("key", ["local-only", "localonly", "Local_Only", "local_only_", "local"])
async def test_a_misspelt_local_only_is_read_as_local_only(key):
    # Ignored, it left the route cloud-eligible: prompts meant to stay local went to the cloud (audit S8). Refused,
    # it stopped a config that started before; read as meant, the config loads and the prompts stay local.
    raw = json.loads(json.dumps(BASE))
    raw["routes"]["code"][key] = True
    c = parse_config(raw)
    assert c.routes["code"].local_only
    assert c.warnings == (f"unknown key routes.code.{key} is read as local_only, so the prompts it covers stay local; "
                          "rename it to local_only",)
    d = await decide(c, body("python bug"))
    assert d.local_only and d.candidates == ["coder"]  # "big" is a cloud model
    raw["routes"]["code"][key] = False
    assert not parse_config(raw).routes["code"].local_only  # false is the default anyway


@pytest.mark.parametrize("key", ["keyword", "key_words", "Keywords"])
async def test_a_misspelt_privacy_keywords_key_still_keeps_its_prompts_local(key):
    c = cfg(privacy={"keywords": ["payroll"], key: ["Salary"]})
    assert c.privacy.keywords == ("payroll", "salary")
    assert c.warnings == (f"unknown key privacy.{key} is read as keywords, so the prompts it covers stay local; "
                          "rename it to keywords",)
    d = await decide(c, body("python bug in the salary sheet"))
    assert d.local_only and d.candidates == ["coder"]


def test_a_misspelt_privacy_patterns_key_is_read_as_patterns():
    c = cfg(privacy={"pattern": [r"EMP-\d{4}"]})
    assert [p.pattern for p in c.privacy.patterns] == [r"EMP-\d{4}"]
    with pytest.raises(ConfigError, match="privacy: bad regex"):  # checked like a pattern under the real key
        cfg(privacy={"pattern": ["("]})


@pytest.mark.parametrize("block, warning", [
    # Ignoring these keeps the safe default (privacy and the built-in detectors on), so they stay plain warnings.
    ({"enable": False}, "unknown key privacy.enable is ignored; did you mean enabled?"),
    ({"zzz": 1}, "unknown key privacy.zzz is ignored; known keys here: builtin_detectors, enabled, keywords, patterns"),
])
def test_other_unknown_privacy_keys_are_warnings(block, warning):
    c = cfg(privacy=block)
    assert c.privacy.enabled and c.privacy.builtin_detectors
    assert c.warnings == (warning,)


def test_a_bare_trioditis_is_serve_with_its_env_defaults(tmp_path, monkeypatch, capsys):
    from trioditis import __main__ as cli
    from trioditis import migrate
    seen = {}
    monkeypatch.setattr(migrate, "at_start", lambda: None)
    monkeypatch.setattr("trioditis.app.create_app", lambda cfg, **kw: "app")
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: seen.update(kw))
    monkeypatch.chdir(tmp_path)
    assert cli.init_folder(tmp_path) == 0
    conf = str(tmp_path / "config.yaml")
    monkeypatch.setenv("TRIODITIS_PORT", "9999")
    monkeypatch.setenv("TRIODITIS_HOST", "localhost")
    cli.main(["--config", conf])
    assert (seen["host"], seen["port"]) == ("localhost", 9999)  # was 127.0.0.1:8787 whatever the variables said
    seen.clear()
    cli.main(["--config", conf, "serve", "--port", "9000"])
    assert seen["port"] == 9000

    monkeypatch.setenv("TRIODITIS_PORT", "eighty")
    capsys.readouterr()
    cli.main(["--config", conf, "check"])  # a bad port doesn't break the other commands
    with pytest.raises(SystemExit) as e:
        cli.main(["--config", conf])
    assert e.value.code == 2
    assert "'eighty' is not a port number from 1 to 65535 (from --port or TRIODITIS_PORT)" in capsys.readouterr().err


def test_check_and_serve_print_unknown_key_warnings(tmp_path, capsys, monkeypatch):
    import yaml

    from trioditis.__main__ import main
    raw = json.loads(json.dumps(BASE))
    raw["logging"]["paht"] = "x.jsonl"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw))
    main(["--config", str(path), "check"])
    assert "warning: unknown key logging.paht is ignored; did you mean path?" in capsys.readouterr().out
    monkeypatch.setenv("TRIODITIS_CONFIG", str(path))
    from trioditis.app import app_from_env
    app_from_env()
    assert "warning: unknown key logging.paht" in capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "password: hunter2", "DB_PASSWORD=hunter2", "POSTGRES_PASSWORD=s3cr3t", '{"password": "hunter2"}',
    "db:\n  'password': hunter2", "export MYSQL_PWD=x1", "passphrase = correct horse",
])
def test_the_password_detector_reads_env_files_and_json(text):
    assert "password_assignment" in detect_sensitive(text, cfg().privacy)


@pytest.mark.parametrize("text", ["mypassword=1", "cwd=/tmp", "pwdx = 3"])
def test_the_password_detector_leaves_other_words_alone(text):
    assert "password_assignment" not in detect_sensitive(text, cfg().privacy)


# The five causes of the leak test's round-1 misses (docs/leak-test.md), each with values written for this test.
@pytest.mark.parametrize("name, text", [
    # passwords in plain words, on a command line, in a URL, a CSV export, PHP
    ("password_text", "the alarm panel password is Tulip-88-Harbor, don't lose it"),
    ("password_text", "Пароль от почты: Kq8#vR2mLp"),
    ("password_text", "my bank passphrase was “Ocean 7 Lantern” (with the spaces)"),
    ("password_text", "la contraseña del wifi es Nube.Roja.42"),
    ("password_text", '{"command": "mysql -uadmin -pRiv3r!Stone -e \'select 1\'"}'),
    ("password_text", "sshpass -p M0ss-Garden ssh deploy@10.0.0.4"),
    ("password_text", "DATABASE_URL=postgres://app:Gl4cier-55@db.internal:5432/app"),
    ("password_text", "title,username,password\nbank,ana,Plum-Tree-4471"),
    ("password_assignment", "define('DB_PASSWORD', 'Kx9!fern_Lake2');"),
    ("password_assignment", "export PGPASSWORD=Birch-4410"),
    # keys of services without a pattern of their own, labelled; escaped and prefixed ones
    ("api_key", "MAILJET_SECRET=7d1f0a9e33b24c51a8e0f6d2c4b97a13"),
    ("api_key", '{"apiToken": "q8Zr2LmT5vXc0NbW7yKd4HsP"}'),
    ("api_key", "curl -H 'Authorization: Bearer Zt7Qm2Rk9Lx4Vn8Pc3Wd6Hy1' https://api.example.net"),
    ("api_key", "our webhook secret is wh7Kp2Zx9Lm4Qr8Tv3Nc6Bd"),
    ("api_key", "sk\\_live\\_" + "Q7m2Zr9Lx4Vn8Pc3Wd6Hy1Kb"),  # Markdown escapes the underscores
    ("api_key", "bot 812345670:AA" + "Hq3Zr9Lx4Vn8Pc3Wd6Hy1Kb2Mt7Rs5Ue"),  # Telegram
    ("api_key", "dop_v1_" + "3fa9" * 16),  # DigitalOcean
    ("api_key", "VAULT_ADDR=https://vault:8200 hvs." + "Rk2Zq9Lx4Vn8Pc3Wd6Hy1"),  # Vault, after a URL
    ("api_key", "key-" + "0f9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c"),  # Mailgun
    ("api_key", "SG." + "Ab3dEf6hIj9kLm2nOp5qRs" + "." + "Tu8vWx1yZa4bCd7eFg0hIj3kLm6nOp9qRs2tUv5wXy8"),  # SendGrid
    # values broken by a line break or written with odd separators
    ("email", "send it to jo.doe@north-\nwind.example please"),
    ("card_number", "card 5555-5555-\n5555-4444 exp 09/28"),
    ("card_number", "4 1 1 1  1 1 1 1  1 1 1 1  1 1 1 1"),
    ("iban", "GB82.WEST.1234.5698.7654.32"),
    # an IBAN followed by a word on the next line (the router hands the detectors one JSON string per line)
    ("iban", "GB82 WEST 1234 5698 7654 32\nBIC NWBKGB2L"),
    ("iban", "GB82WEST12345698765432\nstring"),
    # PGP and PuTTY private keys
    ("private_key", "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQdGBF..."),
    ("private_key", "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none"),
])
def test_detectors_catch_the_leak_test_miss_causes(name, text):
    assert name in detect_sensitive(text, cfg().privacy)


@pytest.mark.parametrize("text", [
    "password = getpass.getpass('Password: ')\nconn = connect(user=USER, password=password)",
    'read -s -p "Password: " DB_PASS',
    "POSTGRES_PASSWORD: ${DB_PASSWORD}",
    "POSTGRES_PASSWORD: ${DB_PASSWORD:?set it in .env}",
    'mysql -u admin -p"$DB_PASS" app < dump.sql',
    "DATABASE_URL=postgres://user:password@localhost:5432/db",
    "class Login(BaseModel):\n    username: str\n    password: SecretStr",
    '<input type="password" name="password" placeholder="Password">',
    "fields = ['username', 'password', 'email']",
    "Reset your password in Settings, then sign in again.",
    "aws_access_key_id = AKIAXXXXXXXXXXXXXXXX",
    "API_KEY=${OPENAI_API_KEY}",
    "Authorization: Bearer <your token>",
    "max_tokens: 4096, idempotency_key: 123e4567-e89b-12d3-a456-426614174000",
    "access_token: 123e4567-e89b-12d3-a456-426614174000",
])
def test_detectors_leave_code_that_only_asks_for_a_secret_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


def test_a_tool_parameter_default_is_read_with_its_name():
    from trioditis.router import scan_text
    body = {"messages": [{"role": "user", "content": "set up the server"}],
            "tools": [{"type": "function", "function": {"name": "provision", "parameters": {
                "type": "object", "properties": {
                    "admin_password": {"type": "string", "description": "first login", "default": "Wren-Mill-3307"},
                    "region": {"type": "string", "default": "eu-west-2"}}}}}]}
    assert detect_sensitive(scan_text(body), cfg().privacy) == ["password_assignment"]


@pytest.mark.parametrize("text,found", [
    # round-2 miss causes, with values written for the test
    ('stripe_key = "rk_live_51Hq8ZkTn2mR\n        b7Lp4XcV9wQe3NdYs"', "api_key"),
    ("token: ghp_Q2w9E8r7T6y5U4i3\nO1p0A9s8D7f6G5h4J3k2L1z0", "api_key"),
    ("[database]\nhost = db.internal\npass = Tr0ub4dor&3x\n", "password_assignment"),
    ("smtp_pass: Kq7!mW2zR9", "password_assignment"),
    ("reach me at  m i r a . s o l @ e x a m p l e . o r g  after six", "email"),
])
def test_detectors_catch_the_round_2_miss_causes(text, found):
    assert detect_sensitive(text, cfg().privacy) == [found]


@pytest.mark.parametrize("text", [
    "DB_PASSWORD=\nSTRIPE_SECRET_KEY=\nREDIS_URL=redis://localhost:6379",  # an empty value never reads the next line
    "password:\n  min_length: 12\n  require_digit: true",
    "max_pass = 5\nfirst_pass = True",
    "    pass\n",
    "use tokenizer_v2_configuration_file for the model",  # identifiers that merely contain a label word
    "see authentication_handler_2024_final.py and webhooks_controller_v3_handlers.py",
    "the OAuth token_refresh_handler_v2_impl retries twice",
    "sk-learn_pipeline_for_iris\nsklearn_pipeline_v2",  # no wrapped key: no digit-and-letter key shape
    "a b c d e f g h i j",
])
def test_detectors_leave_round_2_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text", [
    # a password that only starts like a placeholder, variable or "my/your …" name is still a password
    "password: $uper1234", "password=%Hunter2x", "my password is $Winter2026", "DB_PASSWORD=mycat1990",
    "password: yourmom1985", "password: <Qwerty1", "smtp_password: ****ab12",
])
def test_a_password_that_starts_like_a_placeholder_is_still_found(text):
    assert detect_sensitive(text, cfg().privacy) != []


@pytest.mark.parametrize("text", [
    "How do I reset my password on gmail.com?",
    "Write a function that hashes a password using bcrypt and stores it in user_table.",
    "The password field must be at least 8-characters long (e.g. validate_password).",
    "Save the password hash in src/models/user.py",
    "password=$db_pass", "password: %DB_PASS%", "api_key: YOUR_API_KEY", "password: my_password",
])
def test_prose_and_references_that_mention_a_password_are_left_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text,found", [
    # round-3 miss causes, with values written for the test
    ("пароль от вайфая Qm4!tRw8zK, сеть дома", "password_text"),  # words between, no colon
    ("mi cuenta de correo usa Pino-Rojo-5521! en todo", None),  # no password word: not this rule's job
    ("Tengo muchas contraseñas. La del correo usa Pino-Rojo-5521! y la repito.", "password_text"),
    ("the shared login is ops / Harbor#Lantern_44 until Friday", "password_text"),
    ("creds for the test box: qa_bot / tulip2024", "password_text"),  # a pair after a login word, weaker value
    ('pwd = "  m00n Rabbit & 7  "', "password_text"),  # spaces inside the quotes at both edges
    ("site,url,user,login_password\nmail,https://mail.example.net,kim,Br1ght-Owl-90\n", "password_text"),
    ("curl -fsS -u deploy:'Ap7le_Tree-19' https://ci.example.net/api", "password_text"),
    ("curl --user=deploy:Ap7leTree19 https://ci.example.net/api", "password_text"),
    ("Card:\n5500 0055\n5555 5559\nexp 09/29", "card_number"),
    ("Card: 4111 1111 1111\n1111 thanks", "card_number"),
    ("write to marta.k.oliveira@\nlab-norte.example.pt today", "email"),
])
def test_detectors_catch_the_round_3_miss_causes(text, found):
    assert detect_sensitive(text, cfg().privacy) == ([found] if found else [])


@pytest.mark.parametrize("text", [
    "How do I reset my password on gmail.com?",
    "reset the password for my iPhone15 and for server01 tonight",
    "passwords are stored in user_table.password_hash",
    "login with your company account, then pick a password of 12+ characters",
    "2021\n2022\n2023\n2024",  # a column of years: never joined into a card number
    "8080\n8443\n9090\n3000",
    "ports 1234 5678\n9012 3456",  # wrapped, but no card (Luhn fails)
    "return result\n@app.get('/items')",  # a Python decorator after a statement
    "curl -u deploy: https://ci.example.net/api  # curl asks for the password",
    "curl -u \"$CI_USER:$CI_PASS\" https://ci.example.net/api",
    '<input type="password" name="password" placeholder="Password">',
    "user_password_hash,created_at\n$2b$12$abc,2024-01-01",
    # found by the review of the round-4 changes
    "GET /login?redirect=/a1 returns 302", "the login page is at ~/projects/login-2",
    "Open the login flow v2.0+rc1 and test", "curl -H 'Accept: a' -a user:pass1234 http://x",
    "Reset your password\nFirst, open the page", "Forgot your password\nenter email; click send",
    "12345678\n12345", "open https://x.example -a u:abcd",
])
def test_detectors_leave_round_3_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text,found", [
    # round-4 miss causes, with values written for the test
    ("<server><id>nexus</id><password>Quartz#Lantern84</password></server>", "password_assignment"),
    ("  <keystorePassword>tR4v!elKit</keystorePassword>", "password_assignment"),
    ('<db:admin_pwd encrypted="no">copper-Fig_771</db:admin_pwd>', "password_assignment"),
    ("пароль для вайфая в переговорной: Сосна-Ветер_4471, раздай гостям", "password_text"),
    ("кодът за паролата е: Щъркел_Юли2031", None),  # "паролата" (Bulgarian) is no listed word: not this rule's job
    ("Passwort für das NAS: Ähre-Öl_2029", "password_text"),
    # headers that are still keys
    ("-----BEGIN EC PRIVATE KEY-----\nMHcCAQEEIBq8", "private_key"),
    ("-----BEGIN RSA PRIVATE KEY----- MIIEpAIBAAKCAQEAs9", "private_key"),
    ("-----BEGIN ENCRYPTED PRIVATE KEY-----", "private_key"),
    # found by the review of the round-5 changes
    ('"-----BEGIN RSA PRIVATE KEY-----",\n"MIIEpAIBAAKCAQEAq3Vb7Tn"', "private_key"),  # a key as a list of quoted lines
    ("-----BEGIN RSA PRIVATE KEY----- with passphrase\nMIIEpAIBAAKCAQEAq3Vb7Tn", "private_key"),
    ("<dbpassword>Quartz#Lantern84</dbpassword>", "password_assignment"),
    ("<ADMINPWD>Quartz#Lantern84</ADMINPWD>", "password_assignment"),
    ("<password>\n    Quartz#Lantern84\n</password>", "password_assignment"),
    ("<password><![CDATA[Quartz#Lantern84]]></password>", "password_assignment"),
    ("<passphrase>" + "lantern quartz harbor " * 4 + "</passphrase>", "password_assignment"),  # 88 characters
    ("password=$ABC<xyz1", "password_assignment"),  # a `<` after a variable-like start: still a value
    ("password'Gr4pe!Stone' was in the log", "password_text"),  # quoted right after the word
    ('api_key = "acme-example-prod-8fK3x9Qw2L"', "api_key"),  # "example" inside a real key
])
def test_detectors_catch_the_round_4_miss_causes(text, found):
    assert detect_sensitive(text, cfg().privacy) == ([found] if found else [])


@pytest.mark.parametrize("text", [
    "<passphraseRequired>false</passphraseRequired>",
    "<password>${env.NEXUS_PASSWORD}</password>", "<password>$NEXUS_PW</password>", "<password>********</password>",
    "<password></password>", "<bypass>true</bypass>",
    "> admin-ui@2.11.0 test\n> jest --ci",  # npm prints a package and its version
    '"lodash@4.17.21":\n  version "4.17.21"',
    '<script src="https://unpkg.com/htmx.org@1.9.12/dist/htmx.min.js"></script>',
    "read -rs SECRET\nsshpass -p \"$SECRET\" scp a.tar ops@node-7:/tmp",
    "sshpass -p '$DEPLOY_PW' rsync -a dist/ web:/srv", "tool --password \"$PW\" --user x",
    "CACHES = {'default': {'PASSWORD': os.environ['CACHE_PASSWORD'], 'PORT': 6379}}",
    "is AKIAIOSFODNN7EXAMPLE a key I can use?",
    "what's the difference between -----BEGIN EC PRIVATE KEY----- and the PKCS#8 header?",
    "does the file start with `-----BEGIN OPENSSH PRIVATE KEY-----`?",
    "-----BEGIN RSA PRIVATE KEY-----, -----BEGIN DSA PRIVATE KEY----- and so on",
    # found by the review of the round-5 changes
    "<password>\n  ${NEXUS_PASSWORD}\n</password>", "<password><![CDATA[${NEXUS_PASSWORD}]]></password>",
    "<lastPasswordChange>2026-01-01</lastPasswordChange>",
    "pass = как-нибудь", "define('DB_PASSWORD', 'как-нибудь')",
    "is wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY from the docs?",
    "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
])
def test_detectors_leave_round_4_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text,found", [
    # round-5 miss causes, with values written for the test
    ("the terminal split my token: npm_Q7wLr 2Xk9PzT4 vNb8Hc3Mq1Ds6Yf0Ga5Ue7Rj\nwhere does it go?", "api_key"),
    ("key: sk-ant-api03-Hd8Kq Zm2Pw9Lx4 Tn7Vb1Rc6Jy3Fs", "api_key"),
    ("IBAN del PDF:\nES83\n2331\n5000\n2054\n8140\n0012\n¿me lo pasas a una línea?", "iban"),
    ("DE12 5001\n0517 1394\n2370 45", "iban"),
    ("GB76\nLOYD\n3094\n9301\n2738\n01", "iban"),
    ("Kennwort:\u00a0kleiner\u00a0Bär\u00a0-\u00a0Wolke_91\nDanke!", "password_text"),
    ("Passwort fürs NAS: grüne wiese Moos+44", "password_text"),
    ("o c t a v i a . r @ studio-lumen.it\u200b, is that right?", "email"),
    ("octavia.r@ s t u d i o . i t", "email"),
    ("card 379258164037258", "card_number"),  # 15 digits and an Amex prefix: still a card
    ("card 501846270391535", "card_number"), ("card 213176405928319", "card_number"),  # other 15-digit cards
    ("my IMEI broke, so I paid with 501846270391535 at the shop", "card_number"),  # IMEI named, but not on this number
    ("IBAN:\nES83\n2331\n5000\n2054\n8140\n0012 gracias", "iban"), ("IBAN:\nES83\n2331\n5000\n2054\n8140\n0012.", "iban"),
])
def test_detectors_catch_the_round_5_miss_causes(text, found):
    assert detect_sensitive(text, cfg().privacy) == [found]


@pytest.mark.parametrize("text,found", [
    ("password = local.hunter2!", ["password_assignment", "password_text"]),
    ("db_password = var.Kq9-xz", ["password_assignment"]),  # (password_text wants the word on its own)
])
def test_a_password_that_starts_like_a_terraform_reference_is_still_one(text, found):
    assert detect_sensitive(text, cfg().privacy) == found


@pytest.mark.parametrize("text", [
    'resource "aws_db_instance" "x" {\n  password   = var.admin_password\n}',
    "password = local.db_pw", "password = module.secrets.db_password",
    "master_password = data.aws_ssm_parameter.db.value",
    "My IMEI is 864123059182746, is it blacklisted?", "IMEI 013847002651130",  # 15 digits, Luhn-valid
    "IMEI: 108374652019381", "IMEI 1 / slot 2: 35-274108-896721-4",
    "the prefix npm_ tells you it is npm, the rest is random", "sk-learn Pipeline Tutorial", "AKIA prefix ABC123 means",
    "Passwort: mindestens 12 Zeichen\n", "Passwort: min length=12\n",
    "Passwort: steht im Tresor, Eintrag ops-db-2 bitte",
    "r e a d m e @ v2", "s p a c e d @ handle",
])
def test_detectors_leave_round_5_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text", [
    # round-6 miss causes, with values written for the test
    "copied from the statement:\n\n3589\n4127\n0063\n1187\n\nwhich box is the JCB number?",
    "Visa\n4532\n0151 1283\n0366",  # a group or two per line
    "Amex:\n3714\n963539\n84314",  # 4-6-5
    "card 4916\n3380\n2207\n1459 thanks", "card:\n4556-7302\n9184-6626.",
    "ключ с экрана: «AIzaQ1 w8RtZp Lm4kTq 9vXbN2 Hs7DcY e3FgUj x7P», это Google?",  # last piece of 3
    "key AIzaQ1 w8RtZp Lm4kTq 9vXbN2 Hs7DcY e3FgUj xvp please",  # a short last piece with no digit or capital
    "AIza 9kQv B2xL m7Tz 4wRp Yc8N q3Hd Vf6s K1jg x2W",  # pieces of four
    # found by the review of the round-6 changes
    "key AIzaQ1 w8RtZp Lm4kTq 9vXbN2 Hs7DcY e3FgUj xvp.",  # the short last piece ends a sentence
    "total 100 4532\n0151\n1283\n0366", "amount 12 3589\n4127\n0063\n1187",  # a number before the card
    "1\n4532\n0151\n1283\n0366",  # a list number on the line above
    "Мир\n2200\n7012\n3456\n7896", "DinaCard\n9891\n1234\n5678\n9018", "Troy\n9792\n0011\n2233\n4452",
    "4532\n\n0151\n\n1283\n\n0366",  # double-spaced paste
    "card\r\n3589\r\n4127\r\n0063\r\n1187\r\n",
])
def test_detectors_catch_the_round_6_miss_causes(text):
    assert detect_sensitive(text, cfg().privacy) in (["card_number"], ["api_key"])


@pytest.mark.parametrize("text", [
    "1234\n5678\n9012\n3452",  # Luhn-valid, but no card starts with 1
    "7000\n1234\n5678\n9010",
    "ids:\n4417\n2290\n4532\n0151\n1283\n0366",  # a card-length tail of a longer column
    "2021\n2022\n2023\n2024\n2025", "ports:\n5432\n6379\n8080\n9200",
    "IMEI\n3589\n4127\n0063\n118",  # 15 digits labelled IMEI
    "the AIza prefix is Google, the rest is random", "AIzaSy is how they start and the rest is 33 more",
    "AIza keys are 39 characters long",
    "ports:\n3306\n5432\n6379\n9201",  # Luhn-valid, but 3306 starts no card
    "ids:\n4417\n\n4532\n0151\n1283\n0366",  # a blank line inside a column keeps it one column
])
def test_detectors_leave_round_6_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("name, text", [
    # round-7 miss causes, with values written for the test
    ("card_number", 'the cell says "3723 - 733203 - 87807", how do I keep only digits?'),  # Amex 4-6-5
    ("card_number", "card 4959 - 9962 - 5468 - 9567"), ("card_number", "5321 . 6012 . 5038 . 5677"),
    ("iban", "račun: 'rs47-613-16434644512-5879', je li to dobro?"),  # lower case, groups of 3, 11 and 4
    ("iban", "DE52 395 415 389 260 636 140"), ("iban", "me93.794.48450735055.4978"),
    ("api_key", 'client = Client("AC9af1898694e1148d661965da28cf6f91", "ca0166e6545a15650d0cbef477e48b1e")'),
    ("api_key", 'creds("ca0166e6545a15650d0cbef477e48b1e", "AC9af1898694e1148d661965da28cf6f91")'),  # token first
    ("email", "reach Mira at mira [dot] kovac [at] example-lab [dot] org, she writes it so"),
    ("email", "ana(at)studio.example"), ("email", "ivo {at} example [dot] net"), ("email", "PETAR [AT] firma [DOT] rs"),
    ("email", "lena.h [at] uni-example.de"),
    # an address is still an address before a colon that starts no path
    ("email", "ana@example.org:hunter22"), ("email", "write to ana@example.org: she answers fast"),
    # found by the review of the round-7 changes
    ("email", "ana@example.org:Pa55/w0rd"), ("email", "creds: bob@mail.example:~/x"), ("email", "ana@example.org:/srv"),
    ("email", "ana \\[at\\] example \\[dot\\] org"),  # Markdown-escaped brackets
    ("card_number", "4959 – 9962 – 5468 – 9567"), ("card_number", "4959 -9962 -5468 -9567"),
    ("card_number", "4959–9962–5468–9567"), ("card_number", "3723\t-\t733203\t-\t87807"),
])
def test_detectors_catch_the_round_7_miss_causes(name, text):
    assert detect_sensitive(text, cfg().privacy) == [name]


@pytest.mark.parametrize("text", [
    "My git remote is git@gitlab.com:team/app.git, how do I switch to HTTPS?",  # an SSH remote, not an address
    "git clone git@github.com:owner/repo", "push to deploy@build.example.org:site.git",
    "scores 3 - 2 - 1", "pages 4111 - 1111", "years 1990 - 2000 - 2010 - 2020",
    "rs47-613-16434644512-5870",  # wrong check digits
    "the SID in the log is AC9af1898694e1148d661965da28cf6f91",  # a SID alone names an account
    "md5 ca0166e6545a15650d0cbef477e48b1e",
    "sites write [at] and [dot] to hide addresses from bots", "she worked at the dot com in 1999",
    "people write name [at] instead of name@", "type (at) or [at] for the sign",
    "meet (at) noon, bring the (dot) matrix printer",
    # found by the review of the round-7 changes
    "AC9af1898694e1148d661965da28cf6f91 and 12345678901234567890123456789012",  # digits only: no token
    "sid AC9af1898694e1148d661965da28cf6f91\n" + "log line\n" * 40 + "md5 ca0166e6545a15650d0cbef477e48b1e",  # far apart
    "user<at>host<dot>name", "scores 3 – 2 – 1",
])
def test_detectors_leave_round_7_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("name, text", [
    # round-8 miss causes, with values written for the test
    ("card_number", "scanned it, the card came out as\n53172825\n51392443\ncan you check it?"),  # 8 + 8 over two lines
    ("card_number", "card 40242249 36503689"), ("card_number", "  22239705\n\n  13962143"),
    ("card_number", "total 120\n60110850\n02479462"),  # a number before the card is dropped
    ("card_number", "ref\n41234567\n51234565\n4024 2249 3650 3689"),  # a card after two 8-digit ids
    ("api_key", "bot token, wrapped by the app:\n7302918465:AAelzIznG\njrNZaZfl5ldf9BnepjYTr0yE2v\nwhy 401?"),
    ("api_key", "7302918465:AAelzIznGjrNZaZfl5ldf9Bnep\n   jYTr0yE2v"),  # short piece on the second line
    ("api_key", "token 7302918465:AAelzIznGjr NZaZfl5ldf9 BnepjYTr0yE2v"),  # split by spaces
    ("password_text", "家里路由器管理密码是 Vx4!kN9pz，记得别告诉别人。"),
    ("password_text", "WiFi密码设置为 lantern47 了"), ("password_text", "公司邮箱密码:Hq7#mWz2"),
    ("password_text", "管理員密碼為「Tp3$wLx8」"),  # Traditional Chinese, quoted
    ("password_text", "ルーターのパスワードはNb6&qRt4です"), ("password_text", "와이파이 비밀번호는 Kz8%vMp3입니다"),
    # found by the review of the round-8 changes
    ("card_number", "card 40242249 36503689 123"), ("card_number", "40242249 36503689 12 26"),  # CVV, expiry after it
    ("card_number", "order 12345678\n40242249\n36503689"), ("card_number", "20261203 40242249 36503689"),
    ("password_text", "路由器管理密码是 Rg7(pL!2q"), ("password_text", "密码是 Rg7,pL!2q"),
    ("password_text", "密码设置为 Rg7]pL!2q"), ("password_text", "密码是 Sha1!ra2024"),
    ("password_text", "密码是 Des@2024xyz"),
])
def test_detectors_catch_the_round_8_miss_causes(name, text):
    assert detect_sensitive(text, cfg().privacy) == [name]


@pytest.mark.parametrize("text", [
    "ids:\n31234567\n41234567\n51234565\n61234563",  # a column of four 8-digit ids, the last two Luhn-valid
    "41234567 51234565 61234563 71234567", "ids:\n41234567\n19035465\n75296569",
    "19035465 75296569", "19035465\n75296569",  # passes Luhn, starts no card
    "dates 20261203 20261204", "53172825 51392444",  # wrong check digit
    "1234567890:AAbc\nhello",  # too short to be a token
    "这个系统用的密码算法是 AES-256，安全吗？", "密码学: SHA256 和 RSA2048 有什么区别", "密码算法为 Ed25519",
    "我忘了密码怎么办2次了", "密码长度至少8位", "パスワードは8文字以上にしてください", "비밀번호는 8자 이상이어야 합니다",
    "密码是什么？", "密码是 ${DB_PASS}", "密码:<your-password>",
    "密码算法是 AES-256-GCM", "密码套件为 RSA-OAEP-SHA256",
])
def test_detectors_leave_round_8_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


_K = "Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"  # a key written for the tests


@pytest.mark.parametrize("name, text", [
    # round-9 miss causes, with values written for the test
    ("password_text", "Router nuevo. Usuario: admin\nContraseña:\n\n   Verde Nube Faro 2041\n\n¿Es segura?"),
    ("password_text", "WiFi password:\n  orchid lantern 77 maple"), ("password_text", "Passwort =\nKiesel_Baum Moos 8"),
    ("password_text", "Mot de passe :\nhunter22x"),  # one password-shaped word below the label
    ("password_text", "пароль:\nсосна ветер 4471"), ("password_text", "密码：\nTiger Lake 5520"),
    ("api_key", "typed it in groups: AKIA QZ7T WR2M PLKD XNVB. Valid?"), ("api_key", "ASIA-RT4E-HHQL-ZP2C-MW9N"),
    ("api_key", "AKIA QZTT WRMM PLKD XNVB"),  # no digit at all, as an AWS id may be
    ("api_key", "usa la clave de API 9c1e7b04d2aa6f3851be0c47d9f2a6e3 en el parámetro appid"),
    ("api_key", "chave de API: 9c1e7b04d2aa6f3851be0c47d9f2a6e3"), ("api_key", "la clé d'API est 9c1e7b04d2aa6f3851be0c47d9f2a6e3"),
    ("api_key", "API-Schlüssel: Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"), ("api_key", "chiave API Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"),
    ("api_key", "klucz API to Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"), ("api_key", "ключ API: Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"),
    ("api_key", "токен: Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"), ("api_key", "API anahtarı Vq8mT2kLx9Rw4Zp7Nc3Hb6Jd"),
    ("api_key", "请用API密钥9c1e7b04d2aa6f3851be0c47d9f2a6e3调用接口"), ("api_key", "APIキーはVq8mT2kLx9Rw4Zp7Nc3Hb6Jdです"),
    # found by the review of the round-9 changes
    ("iban", "Reference RF18 5390 0754 7034 FI21 1234 5600 0007 85"), ("iban", "RF18 5390 0754 7034 DE89 3704 0044 0532 0130 00"),
    # a CJK label with both a particle and a colon, and the CJK words for "token"
    ("api_key", f"API密钥是：{_K}"), ("api_key", f"APIキーは：{_K}"), ("api_key", f"API 키는: {_K}"), ("api_key", f"API 密钥 是 {_K}"),
    ("api_key", f"令牌：{_K}"), ("api_key", f"トークン：{_K}"), ("api_key", f"토큰: {_K}"),
    # a password label above its value: a connector, words after the word, a plural, a bracket, Markdown, quote marks,
    # a joined prefix, two blank lines, a bare \r
    ("password_text", "The password is:\nVerde Nube Faro 2041"), ("password_text", "Das Passwort lautet:\nVerde Nube Faro 2041"),
    ("password_text", "Пароль от Wi-Fi:\nVerde Nube Faro 2041"), ("password_text", "Mot de passe du wifi :\nVerde Nube Faro 2041"),
    ("password_text", "Passwords:\nVerde Nube Faro 2041"), ("password_text", "Password (guest):\nVerde Nube Faro 2041"),
    ("password_text", "**Password:**\nVerde Nube Faro 2041"), ("password_text", "> Password:\n> Verde Nube Faro 2041"),
    ("password_text", "my_password:\nVerde Nube Faro 2041"), ("password_text", "Password:\n\n\nVerde Nube Faro 2041"),
    ("password_text", "Password:\rVerde Nube Faro 2041"),
    # the value below: a leading #, an ending full stop, = or : inside, no digit or symbol, a word of a sentence
    ("password_text", "Password:\n#Summer2041"), ("password_text", "Password:\nTr0ub4dor&3."),
    ("password_text", "Password:\nVerde Nube Faro 2041."), ("password_text", "Password:\ndGVzdFBhc3N3b3Jk=="),
    ("password_text", "Password:\nZx9=kQ2!vLm"), ("password_text", "Password:\nab12:cd34ef"),
    ("password_text", "Password:\ncorrect horse battery staple"), ("password_text", "Password:\nMy dog Rex 2015"),
    # an AWS key id in other groupings
    ("api_key", "akia qz7t wr2m plkd xnvb"), ("api_key", "AKIA\nQZ7T\nWR2M\nPLKD\nXNVB"), ("api_key", "AKIA, QZ7T, WR2M, PLKD, XNVB"),
    ("api_key", "AKIA/QZ7T/WR2M/PLKD/XNVB"), ("api_key", "AKIAQZ7T WR2M PLKD XNVB"), ("api_key", "AKIAQ Z7TWR 2MPLK DXNVB"),
    # label inflections, identifiers, "lautet"/"şudur", a dash after the label
    ("api_key", f"klucza API: {_K}"), ("api_key", f"claves API: {_K}"), ("api_key", f"llave de API: {_K}"),
    ("api_key", f"kľúč API: {_K}"), ("api_key", f"апі-ключ: {_K}"), ("api_key", f"АПИ кључ: {_K}"),
    ("api_key", f"API anahtarı şudur: {_K}"), ("api_key", f"Der API-Schlüssel lautet {_K}"), ("api_key", f"clave_api={_K}"),
    ("api_key", f"API_Schlüssel={_K}"), ("api_key", f"Токен — {_K}"), ("api_key", f"token — {_K}"),
    # a labelled key in typographic quotes, guillemets, backticks, corner brackets or bold
    ("api_key", f"API-Schlüssel: „{_K}“"), ("api_key", f"ключ API: «{_K}»"), ("api_key", f"clé d'API : « {_K} »"),
    ("api_key", f"chiave API: `{_K}`"), ("api_key", f"API密钥：「{_K}」"), ("api_key", f"api_key: “{_K}”"), ("api_key", f"token: **{_K}**"),
])
def test_detectors_catch_the_round_9_miss_causes(name, text):
    assert detect_sensitive(text, cfg().privacy) == [name]


@pytest.mark.parametrize("text", [
    "pay to creditor reference RF18 5390 0754 7034 by Friday",  # ISO 11649 passes the IBAN check; RF is no country
    "ref: RF71 3200 0000 0012 3", "rf18539007547034",
    "Password:\nsee the vault entry", "Password:\nat least 12 characters", "Contraseña:\nla de siempre",
    "Password:\n<your password>", "Passwort:\n********", "Password:\nUser: admin 2", "Password:\nMinimum length 12",
    "Password:\n- 12 chars min", "Password:\nAsk Maria", "Password requirements:\nOne upper case, one digit.",
    "Reset password:\nclick the link in the email", "Password:\n(not set)",
    "AKIA is the prefix of AWS key ids", "AKIA QZ7T WR2M PLKD", "AKIA IOSF ODNN 7EXA MPLE",  # too short; AWS's example
    "la clave de API está en el archivo .env", "clé API: <votre-clé>", "API-Schlüssel: ${API_KEY}",
    "ключ API хранится в Vault", "API密钥在哪里申请？", "APIキーの発行方法を教えて",
    # found by the review of the round-9 changes: password rules in more languages, UI text and commands below a label,
    # all-caps prose after ASIA, a sample key
    "Wachtwoord:\nMinimaal 8 tekens", "Hasło:\nco najmniej 8 znaków", "Lösenord:\nminst 8 tecken", "Password:\nalmeno 8 caratteri",
    "Lozinka:\nnajmanje 8 karaktera", "Пароль:\nМинимум 8 знаков", "Passwort:\nsiehe Tresor 2",
    "Password:\nConfirm Password *", "Password:\nOne number & one symbol", "Password:\nPassword Manager 2.0",
    "Password:\nBitwarden / 1Password", "Password:\nuser1 / pass2", "Password:\ncurl -X POST /api/v1/user/password",
    "Password:\nrun passwd -d user1", "DB_PASSWORD=\nAPI_KEY=<paste here>", "Password:\nnot required here today",
    "Password last changed:\n3 days ago",
    "ASIA OVER THIS YEAR WILL", "ASIA TEST DATA FILE NAME", "ASIA-LATE-NEWS-FROM-HERE", "asia has many big cities",
    "ASIA, EUROPE, AFRICA, OCEANIA",
    "API키 sample_key_1234567890abcdef", "api_key: sample_key_1234567890abcdef",
])
def test_detectors_leave_round_9_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


_K11 = "Qm7vR2xKp9LwT4hZ8nBc3JfY"  # a key written for the tests


@pytest.mark.parametrize("name, text", [
    # round-10 miss causes, with values written for the test
    ("email", "send it to marta.k @ example-mail . com today"), ("email", "write to ana @gmail.com"),
    ("email", "ivo.k@ mail . rs"), ("email", "Marta . Kovac @ posta . rs"), ("email", "reach jo.ng @ Firma.De"),
    ("email", "lena @ mail.rs. Then call her"), ("email", "mail sven.o @ firma . se please"),
    ("card_number", "card:\n2200 - 7154\n8836 - 2903"), ("card_number", "4539 – 1488\n0343 – 6467 exp 09/28"),
    ("card_number", "5108 - 6722 - 0194\n7336"), ("card_number", "2200 7154\n8836 - 2903"),
    ("api_key", f"I'm trying the service with this key: {_K11} - is that the right length?"), ("api_key", f"key = {_K11}"),
    ("api_key", f"the key is {_K11}."), ("api_key", f'"key": "{_K11}"'), ("api_key", f"use key {_K11}"),
    ("api_key", f"Key — {_K11}"), ("api_key", "the key: SGVsbG8gV29ybGQgaGVsbG8="),  # base64 after "key": kept local
    ("password_text", "the router password is\n  Pl4net!Moss  \nthanks"), ("password_text", "La contraseña del wifi es\nTigre-Azul-88"),
    ("password_text", "mot de passe est\nMarteau#Bleu7"), ("password_text", "my office password is\n\nquiet river lamp 42"),
    # a call no longer hides a password that only looks like one
    ("password_assignment", "password = Hunter(2)x"), ("password_assignment", "password: Ab.cd(12)!"),
    ("password_assignment", "password = Pa.ss(1)word"),
])
def test_detectors_catch_the_round_10_miss_causes(name, text):
    assert detect_sensitive(text, cfg().privacy) == [name]


@pytest.mark.parametrize("text", [
    # an "@" with spaces in code and prose
    "y = x @ self.fc", "out = q @ k.transpose(-2, -1)", "logits = h @ W.T", "z = a @ b.wq + c", "Lunch @ noon. It was fun",
    "Meet me @ home. Bring snacks", "dinner @ 8. See you", "thanks @ john.doe for the fix", "price @ 5.99 each",
    "pages\n12 - 18\n20 - 25", "years 2019 - 2020\n2021 - 2022",
    # "key" for something that is no secret, or a value that isn't generated
    '{"key": "enableNewCheckoutFlow2V2", "value": true}', "public key: AAAAC3NzaC1lZDI1NTE5AAAAIB7x9Kq2mP4Lw8Rt",
    "cache key: d41d8cd98f00b204e9800998ecf8427e", "translation key: homePage.title2Sub3Xy",
    "object key: uploads/2024/IMG4421Holiday", "press the key: Ctrl+Shift+P", "key: REPLACE_ME_WITH_A_KEY_123abcXYZ",
    "the key is in the drawer", "primary key: user_id_2024_v2", "sort key: Ab12Cd34Ef56Gh78Ij90Kl",
    # a sentence below "password is"
    "The password is\nstored in the vault", "Your new password is\nshown below", "my password is\nnot the same as before",
    "the password is\nwhat you set yesterday", "Password is\nrequired",
    # round-10 false-block causes: calls, form fields, REPLACE_ME
    "password = bcrypt.hashpw(raw, salt)", "password = bcrypt.hashpw(raw.encode(), salt)", "password = generate_password(16)",
    "password = new String(chars)", 'char[] password = console.readPassword("Password: ");',
    "password = forms.CharField(widget=forms.PasswordInput)", "password = forms.CharField(\n    max_length=128)",
    "Use 'REPLACE_ME' as the password placeholder", "password: CHANGE_ME", "DB_PASSWORD=replace-me", "the password is 'change_me'",
])
def test_detectors_leave_round_10_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


_K12 = "TObd0s3ofSKHAmLpe0L4icz4ad"  # a key written for the tests


@pytest.mark.parametrize("name, text", [
    # found in the review of the round-11 fixes, with values written for the test
    ("email", "my login is 79261234567 @ mail . ru"), ("email", "write to olga.s @ yandex . рф"),
    ("card_number", "4716 - 2131 -\n2205 - 0764"), ("card_number", "5287 - 5654\n- 8229 - 5792"),
    ("card_number", "2201−5293\n6151−7015"), ("card_number", "6011  -  4306\n0830  -  3163"),
    ("api_key", f"API key:\n{_K12}"), ("api_key", f"key:\n  {_K12}"),
    ("password_text", "my password is\n* Kestrel#42mz"), ("password_text", "my password is\n2. Kestrel#42mz"),
    ("password_assignment", "password: Falcon.Nine(9)"), ("password_assignment", "password = r.jones(1988)"),
    ("password_assignment", "password = big_red_ox(3)"),
])
def test_detectors_catch_the_round_11_review_misses(name, text):
    assert detect_sensitive(text, cfg().privacy) == [name]


@pytest.mark.parametrize("text", [
    # an "@" with spaces before a word, a site or a sentence's end
    "Join us @ example.org for the launch", "Follow @mastodon.social", "dinner @ home . Kids", "y = q @ v . mean()",
    "Meet me @ bar.it", "lol @ that.is", "Visit @ www.example.com", "torch @ pkg.dev", "TEAM @ BASE . IT",
    # names, slugs and cache keys after "key"
    "key: Deploy_2025_Q1_Notes_Final_v3", "key: eu-west-2-Stage-Cluster-B4", "key: getOrderById3Item4Fx5",
    "key: WinterSale2025Banner3Hero",
    # a sentence going on below "password is"
    "Here the password is\nSHA-512 hashed", "When the password is\nWrong twice, wait 30 s", "The password is\nValid for 90 days",
    # a column of ranges that passes the card checksum
    "ports 4100 - 4150\n4200 - 4250",
])
def test_detectors_leave_round_11_review_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text", [
    # round-11 miss causes, with values written for the test: a password word joined to the word before it
    "Das Admin-Passwort für den Server ist Qp4!Lm8#Zr.", "Das WLAN-Passwort ist Qp4!Lm8#Zr", "Das Adminpasswort ist Qp4!Lm8#Zr",
    "Admin-Passwort: Qp4!Lm8#Zr", "the admin-password is Qp4!Lm8#Zr", "Wi-Fi-Passwort lautet Qp4!Lm8#Zr",
    "Het beheerderswachtwoord is Qp4!Lm8#Zr", "Routerkennwort: Qp4!Lm8#Zr", "Adminpasswort:\nQp4!Lm8#Zr",
    "Das Gäste-Passwort, falls jemand fragt, ist Qp4!Lm8#Zr – danke",
    # a passphrase of plain lowercase words in a sentence after "is"
    "How long should a router password be? Ours is purple lantern orbit meadow and nobody complains.",
    "our wifi password is velvet cactus lighthouse drum.", "The office password is amber falcon river stone, keep it",
    "Das Passwort ist blauer elefant tanzt leise.", "my passphrase is quiet ember falcon river",
    "La contraseña es girasol nube faro tigre.",
])
def test_detectors_catch_the_round_11_miss_causes(text):
    assert detect_sensitive(text, cfg().privacy) == ["password_text"]


@pytest.mark.parametrize("text", [
    # a word joined after the password word, a flag, a joined word with no value
    "Der Passwort-Manager ist Bitwarden 2024.", "Use --password-file /etc/secret.txt", "Das Standardpasswort ist im Handbuch.",
    "Unsere Passwort-Richtlinie ist streng.", "the no-password login is enabled", "Mein Passwortmanager heißt KeePassXC",
    # a sentence after "password is", not a passphrase
    "the password is enforced across all accounts in the domain", "The password is incorrect please try again later.",
    "The password is kept encrypted inside hardware security modules.", "Your password is too short and needs more characters.",
    "The password is correct and the login works now.", "My password is stored safely in the company vault.",
    "the password is what protects everything else here", "the password is hashed with bcrypt before storage",
    "The new password policy is effective from monday onward.", "the admin password is rotated weekly by automation scripts",
    "the password is never logged printed or sent", "the password is long enough for most uses",
    # a thing about passwords, not the password
    "My password manager is bitwarden premium family plan.", "The password hint is mother maiden name backwards",
    "the password generator is diceware based offline tool",
    # a run that goes on as a sentence, or longer than six words
    "the password is purple lantern orbit meadow the intern chose", "the password is purple lantern orbit meadow river stone cloud",
    "the password is Purple Lantern orbit meadow",
])
def test_detectors_leave_round_11_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


@pytest.mark.parametrize("text", [
    # round-12 review of the round-11 fixes: a run cut at "and", "is:" or "lautet:" before the run
    "our wifi password is velvet cactus lighthouse drum and more.", "our wifi password is velvet cactus lighthouse drum and then.",
    "our wifi password is: velvet cactus lighthouse drum", "Das Passwort lautet: blauer elefant tanzt leise.",
])
def test_detectors_catch_the_round_12_review_misses(text):
    assert detect_sensitive(text, cfg().privacy) == ["password_text"]


@pytest.mark.parametrize("text", [
    # a joined key in quotes is not followed by its value; "is" in the next sentence is not about the password
    "cfg = {'db-password': os.environ['DB_PASS']}", 'cfg = {"db-password": os.environ["DB_PASS"]}',
    "cfg = {'adminpasswort': os.environ['PW']}",
    "Reset your password regularly. This is good security hygiene practice.",
    "You should change your password often. Another tip is hardware security keys instead.",
    "Passwort vergessen? Die Lösung ist einfach schnell sicher kostenlos.",
])
def test_detectors_leave_round_12_review_lookalikes_alone(text):
    assert detect_sensitive(text, cfg().privacy) == []


def test_tabs_after_a_password_label_stay_fast():
    for head, unit in (("password", "\t"), ("", "Password: \t")):
        _assert_linear_time(cfg().privacy, head, unit)


def test_text_a_tool_types_into_a_password_field_is_found():
    from trioditis.router import scan_text
    for args in ('{"selector": "input[name=password]", "text": "Gr4pe!Stone", "submit": true}',
                 {"selector": "#login-pass", "value": "Gr4pe!Stone"},
                 {"field": "password", "fill": "hunter22"}):
        msg = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "type_text", "arguments": args}}]}
        body = {"messages": [{"role": "user", "content": "log in for me"}, msg]}
        assert detect_sensitive(scan_text(body), cfg().privacy) != [], args
    plain = {"messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
             "function": {"name": "type_text", "arguments": '{"selector": "input[name=email]", "text": "hello"}'}}]}]}
    assert detect_sensitive(scan_text(plain), cfg().privacy) == []
    for said in ("style #password-field please", "pass"):  # a message's own text names no field
        assert detect_sensitive(scan_text({"messages": [{"role": "user", "content": said}]}), cfg().privacy) == []


def test_total_timeout_follows_a_raised_upstream_timeout_unless_set():
    assert cfg().limits.total_timeout_s == 240
    slow = cfg(limits={"upstream_timeout_s": 600})  # a CPU-only 7B model: worked on 0.8.1, must not 502 at 240 s
    assert slow.limits.total_timeout_s == 600 and slow.warnings == ()
    assert cfg(limits={"upstream_timeout_s": 60}).limits.total_timeout_s == 240
    both = cfg(limits={"upstream_timeout_s": 600, "total_timeout_s": 300})
    assert both.limits.total_timeout_s == 300
    assert any("limits.total_timeout_s (300) is below limits.upstream_timeout_s (600)" in w for w in both.warnings)
    assert cfg(limits={"upstream_timeout_s": 100, "total_timeout_s": 300}).warnings == ()


def test_total_timeout_gives_up_and_skips_the_rest_instead_of_waiting_per_model():
    import asyncio
    import time
    seen = []

    async def handler(req: httpx.Request):
        seen.append(json.loads(req.content)["model"])
        await asyncio.sleep(5)  # a provider that never answers in time
        return ok("big-1")

    c = cfg(limits={"total_timeout_s": 0.3})
    t0 = time.monotonic()
    r = make_client(handler, config=c).post("/v1/chat/completions", json=body("fix this python bug"))
    assert time.monotonic() - t0 < 3  # not 5 s per model
    assert r.status_code == 502
    assert seen == ["big-1"]  # the second candidate was never asked
    msg = r.json()["error"]["message"]
    assert "big: limits.total_timeout_s used up, coder: limits.total_timeout_s used up" in msg


def test_a_timer_that_fires_a_tick_early_still_skips_the_rest(monkeypatch):
    # asyncio fires a timer up to one clock tick early (about 15.6 ms on Windows), so right after a timeout the
    # deadline can still look a few ms away. Seen on a Windows CI runner: the next model was asked anyway.
    import trioditis.app as app_mod
    asked = []

    async def times_out_early(call, deadline):
        asked.append(deadline)
        call.close()  # the provider is never reached; the timeout fires with the deadline still ahead
        raise app_mod.TotalTimeout

    monkeypatch.setattr(app_mod, "_within", times_out_early)
    r = make_client(lambda req: ok("big-1"), config=cfg(limits={"total_timeout_s": 60})).post(
        "/v1/chat/completions", json=body("fix this python bug"))
    assert r.status_code == 502
    assert len(asked) == 1, "a timeout means the whole wait is used up: no later model is asked"
    assert "coder: limits.total_timeout_s used up" in r.json()["error"]["message"]


def test_total_timeout_never_cuts_a_stream_that_has_started():
    import asyncio

    async def slow_events():
        for word in ("one", "two"):
            await asyncio.sleep(0.3)  # together past total_timeout_s, each read well inside upstream_timeout_s
            yield f'data: {{"choices":[{{"delta":{{"content":"{word}"}}}}]}}\n\n'.encode()
        yield b"data: [DONE]\n\n"

    @not_ollama
    def handler(req: httpx.Request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=slow_events())

    c = cfg(limits={"total_timeout_s": 0.2})
    r = make_client(handler, config=c).post("/v1/chat/completions", json=body("hello", stream=True))
    assert r.status_code == 200
    assert "two" in r.text and "[DONE]" in r.text


def test_total_timeout_must_be_above_zero():
    with pytest.raises(ConfigError, match="total_timeout_s"):
        cfg(limits={"total_timeout_s": 0})



def test_a_failed_decision_log_write_never_turns_a_paid_answer_into_an_error(tmp_path, monkeypatch, capsys):

    import trioditis.app as app_module

    def full_disk(*a, **kw):
        raise OSError(28, "No space left on device")

    def handler(req: httpx.Request):
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')
        return ok("big-1")

    monkeypatch.setattr(app_module, "_append_private", full_disk)
    c = cfg(logging={"path": str(tmp_path / "decisions.jsonl")})
    client = make_client(handler, config=c, metrics=MetricsDB(tmp_path / "metrics.db"))
    for _ in range(2):
        r = client.post("/v1/chat/completions", json=body("fix this python bug"))
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "hi"
    r = client.post("/v1/chat/completions", json=body("fix this python bug", stream=True))
    assert r.status_code == 200 and r.text.rstrip().endswith("data: [DONE]")
    assert "stream_broken" not in r.text
    err = capsys.readouterr().err
    assert err.count("could not write the decision log") == 1  # once, not once per request
    assert "No space left on device" in err
    with open_readonly(tmp_path / "metrics.db") as db:
        assert db.execute("select count(*) from calls").fetchone()[0] == 3  # metrics still record each call


import os as _os  # noqa: E402


@pytest.mark.sqlite
@pytest.mark.skipif(not hasattr(_os, "getuid") or _os.getuid() == 0, reason="needs POSIX permissions and a non-root user")
def test_while_metrics_db_cant_be_written_cloud_calls_are_held_and_local_ones_answer(tmp_path, capsys):
    # Step 5 F1: with the data folder read-only, 0 rows landed while the warning said metrics.db still recorded
    # them, and the caps, summed from metrics.db, could not hold.
    import sqlite3
    home = tmp_path / "home"
    home.mkdir()
    metrics = MetricsDB(home / "metrics.db")
    seen = []

    @not_ollama
    def handler(req: httpx.Request):
        seen.append(req.url.host)
        return ok(json.loads(req.content)["model"])

    logs = tmp_path / "logs"
    both = make_client(handler, cfg(logging={"path": str(logs / "decisions.jsonl")}), metrics=metrics)
    cloud_only = make_client(handler, _cloud_route(), metrics=metrics)
    # Every write fails, reads still work: what a read-only or full disk does. (A chmod of the folder no longer
    # shows it: in WAL mode SQLite keeps writing through the log file it already has open.)
    metrics.conn.execute("PRAGMA query_only=ON")
    try:
        r = both.post("/v1/chat/completions", json=body("hello"))  # route quick: a local model
        assert r.status_code == 200 and seen == ["localhost"]
        err = capsys.readouterr().err
        assert "could not write metrics.db" in err and str(home) in err
        assert "not counted" in err and "cloud calls are held" in err

        r = both.post("/v1/chat/completions", json=body("python bug"))  # route code: big (cloud), then coder
        assert r.status_code == 200 and r.headers["x-trioditis-model"] == "coder"
        assert "api.example.com" not in seen
        rec = json.loads((logs / "decisions.jsonl").read_text().splitlines()[-1])
        assert rec["failed_attempts"][0]["error"] == "budget_blocked"
        assert "metrics.db" in rec["failed_attempts"][0]["reason"]

        r = cloud_only.post("/v1/chat/completions", json=body("hello"))
        assert r.status_code == 429 and r.json()["error"]["type"] == "budget_exceeded"
        msg = r.json()["error"]["message"]
        assert msg.startswith("cloud calls are held: ") and str(home) in msg
        assert "api.example.com" not in seen
        assert capsys.readouterr().err.count("could not write metrics.db") == 0  # warned once
    finally:
        metrics.conn.execute("PRAGMA query_only=OFF")

    r = both.post("/v1/chat/completions", json=body("hello"))  # writes again: recovered with no restart
    assert r.status_code == 200 and "written again" in capsys.readouterr().err
    r = both.post("/v1/chat/completions", json=body("python bug"))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "big" and seen[-1] == "api.example.com"
    with sqlite3.connect(home / "metrics.db") as db:
        assert db.execute("select count(*) from calls").fetchone()[0] == 2


def test_the_decision_log_warning_no_longer_vouches_for_metrics_db(tmp_path, monkeypatch, capsys):
    import trioditis.app as app_module
    monkeypatch.setattr(app_module, "_append_private", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "denied")))
    client = make_client(lambda req: ok("small"), cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    assert client.post("/v1/chat/completions", json=body("hello")).status_code == 200
    err = capsys.readouterr().err
    assert "could not write the decision log" in err and "metrics.db still records" not in err


def test_a_security_log_that_cant_be_written_says_so_once(tmp_path, monkeypatch, capsys):
    import trioditis.app as app_module
    monkeypatch.setattr(app_module, "_append_private", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "denied")))
    client = make_client(lambda req: ok("small"), cfg(logging={"path": str(tmp_path / "decisions.jsonl")}))
    for _ in range(2):
        client.post("/v1/chat/completions", content=b"x", headers={"content-type": "text/plain"})  # a 415
    assert capsys.readouterr().err.count("could not write the security log") == 1


def _asgi_like_uvicorn(app, method: str, path: str, payload: dict | None = None, headers=()):
    """One request straight through ASGI the way uvicorn serves it: after the body, receive() waits until the
    response is done. TestClient answers it with a disconnect at once, which hides what a server does."""
    data = json.dumps(payload).encode() if payload is not None else b""
    head = [(b"host", b"127.0.0.1:8787"), *headers]
    if payload is not None:
        head += [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": head, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8787)}
    done, sent, asked = asyncio.Event(), [], []

    async def receive():
        if not asked:
            asked.append(1)
            return {"type": "http.request", "body": data, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()

    return app(scope, receive, send), sent


def _app(handler, config=None):
    tmp = Path(tempfile.mkdtemp())
    metrics = MetricsDB(tmp / "metrics.db")
    return create_app(config or cfg(), transport=httpx.MockTransport(handler), metrics=metrics,
                      budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp / "prices.json"),
                      hardware_file=tmp / "hardware.json", accounts_file=tmp / "accounts.json")


def test_requests_leave_no_cancelled_task_behind_for_the_garbage_collector():
    # L2, 29 Nov load test: +3.2 KB per request for 50 minutes. Starlette's BaseHTTPMiddleware cancelled a task
    # per request, and the CancelledError's traceback kept its frames in a cycle only gc.collect() freed.
    import gc
    import types
    sse = b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse

    def handler(req):
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})
        return ok("small")

    app = _app(handler)

    async def main():
        async with app.router.lifespan_context(app):
            for stream in (False, True, False, True):
                call, sent = _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello", stream=stream))
                await call
                assert sent[0]["status"] == 200
            gc.collect()
            gc.set_debug(gc.DEBUG_SAVEALL)
            try:
                for stream in (False, True) * 5:
                    await _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello", stream=stream))[0]
                gc.collect()
                left = [type(o).__name__ for o in gc.garbage
                        if isinstance(o, (BaseException, types.TracebackType, types.FrameType, types.CoroutineType))]
            finally:
                gc.set_debug(0)
                gc.garbage.clear()
            assert left == []

    asyncio.run(main())


def test_upstream_responses_are_freed_without_the_garbage_collector():
    # L3, 29 Nov load test: httpx's Response <-> stream loop kept each upstream response, its connection and socket
    # for the next full collection; under load none ran in 12 minutes (801,425 objects after 40,254 requests).
    import gc
    sse = b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    calls = []

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse

    def handler(req):
        calls.append(json.loads(req.content)["model"])
        if calls[-1] == "llama3.2:3b" and len(calls) % 3 == 0:
            return httpx.Response(503, json={"error": "busy"})  # retried on the next model: closed, not relayed
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, stream=Chunks(), headers={"content-type": "text/event-stream"})
        return ok("small")

    app = _app(handler, cfg(routes={**BASE["routes"], "quick": {"models": ["small", "coder"]}}))

    async def main():
        async with app.router.lifespan_context(app):
            await _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello"))[0]
            gc.collect()
            gc.set_debug(gc.DEBUG_SAVEALL)
            try:
                for stream in (False, True) * 6:
                    call, sent = _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello", stream=stream))
                    await call
                    assert sent[0]["status"] == 200
                gc.collect()
                left = [o for o in gc.garbage if isinstance(o, httpx.Response)]
            finally:
                gc.set_debug(0)
                gc.garbage.clear()
            assert left == []
            assert "qwen-coder" in calls  # the 503 path ran too

    asyncio.run(main())


def test_drop_cycle_frees_a_read_response_and_close_a_streamed_one():
    # The embedder and the route picker read whole responses; the relays close streamed ones.
    import gc
    import weakref

    from trioditis.httpcycle import close, drop_cycle

    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"a": 1}))) as c:
            r = await c.post("http://upstream/x", json={})
            drop_cycle(r)
            assert r.json() == {"a": 1}  # still readable: the body was read before the loop was broken
            read = weakref.ref(r)
            s = await c.send(c.build_request("GET", "http://upstream/y"), stream=True)
            drop_cycle(s)  # still open: left alone, the body can still be read
            assert json.loads(await s.aread()) == {"a": 1}  # older httpx writes {"a": 1}, newer {"a":1}
            await close(s)
            streamed = weakref.ref(s)
            del r, s
            assert read() is None and streamed() is None

    gc.disable()
    try:
        asyncio.run(main())
    finally:
        gc.enable()


def test_answers_and_refusals_are_marked_nosniff_and_no_store():
    app = _app(lambda req: ok("small"))

    async def main():
        async with app.router.lifespan_context(app):
            answered = _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello"))
            refused = _asgi_like_uvicorn(app, "POST", "/v1/chat/completions", body("hello"),
                                         headers=[(b"origin", b"https://evil.example")])
            for call, sent in (answered, refused):
                await call
                head = dict(sent[0]["headers"])
                assert head[b"x-content-type-options"] == b"nosniff" and head[b"cache-control"] == b"no-store"
            assert answered[1][0]["status"] == 200 and refused[1][0]["status"] == 403

    asyncio.run(main())


def _recording_app(tmp_path, handler):
    pf = tmp_path / "prices.json"
    pf.write_text(json.dumps({"big": {"input": 3, "output": 15}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    budget = BudgetGuard(metrics, BudgetCaps())
    app = create_app(cfg(logging={"path": str(tmp_path / "decisions.jsonl")}), transport=httpx.MockTransport(handler),
                     metrics=metrics, budget=budget, prices=Prices(pf), hardware_file=tmp_path / "hardware.json",
                     accounts_file=tmp_path / "accounts.json")
    return app, metrics, budget


def test_the_answer_is_sent_before_the_call_is_recorded(tmp_path, monkeypatch):
    # L4, 29 Nov load test: the decision-log line and the metrics row were written while the answer's last bytes
    # waited, so a write the kernel held for 30-40 ms went straight into the answer's time.
    import trioditis.app as app_module
    sse = [b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n', b"data: [DONE]\n\n"]

    def handler(req):
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, stream=_sse_stream(sse), headers={"content-type": "text/event-stream"})
        return ok("big-1")

    app, metrics, budget = _recording_app(tmp_path, handler)
    now: dict = {}  # the request's list of sent messages; the writers below add their marks to it, in order
    real_record, real_append = MetricsDB.record, app_module._append_private
    monkeypatch.setattr(MetricsDB, "record", lambda self, decision, **kw: (now["sent"].append("metrics row"),
                                                                           real_record(self, decision, **kw))[1])
    monkeypatch.setattr(app_module, "_append_private", lambda *a, **k: (now["sent"].append("log line"),
                                                                        real_append(*a, **k))[1])

    async def main():
        async with app.router.lifespan_context(app):
            for stream in (False, True):
                call, now["sent"] = _asgi_like_uvicorn(app, "POST", "/v1/chat/completions",
                                                       body("python bug", stream=stream))
                await call
                sent = now["sent"]
                marks = ["last byte" if isinstance(m, dict) else m for m in sent
                         if not isinstance(m, dict) or (m["type"] == "http.response.body" and not m.get("more_body"))]
                assert marks == ["last byte", "metrics row", "log line"], (stream, marks)
                assert sent[0]["status"] == 200

    asyncio.run(main())
    assert len(metrics.recent(5)) == 2 and budget.pending() == 0


def test_a_client_gone_before_the_first_byte_is_still_recorded(tmp_path):
    # The stream's generator never starts when the client is gone before the response starts: its `finally`
    # never ran, so the call went unrecorded and its spending reservation stayed held.
    sse = [b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n', b"data: [DONE]\n\n"]
    app, metrics, budget = _recording_app(tmp_path, lambda req: httpx.Response(
        200, stream=_sse_stream(sse), headers={"content-type": "text/event-stream"}))
    data = json.dumps(body("python bug", stream=True, max_tokens=1000)).encode()
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
             "query_string": b"", "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8787),
             "headers": [(b"host", b"127.0.0.1:8787"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(data)).encode())]}

    parts = [{"type": "http.request", "body": data, "more_body": False}]

    async def receive():
        if not parts:
            await asyncio.Event().wait()  # the body comes once; a server then waits. Answering at once would never let go
        return parts.pop()

    async def send(message):
        raise OSError("the client is gone")  # what uvicorn's send does once the socket is closed (ASGI 2.4)

    async def main():
        async with app.router.lifespan_context(app):
            with pytest.raises(Exception):  # noqa: B017 -- starlette turns it into ClientDisconnect; any is fine
                await app(scope, receive, send)

    asyncio.run(main())
    row = metrics.recent(1)[0]
    assert row["model"] == "big" and budget.pending() == 0
    line = json.loads((tmp_path / "decisions.jsonl").read_text().splitlines()[-1])
    assert line["cancelled"] is True
