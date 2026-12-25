# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Breaks in the privacy and routing code that the other tests let through. Each test here fails on one of them:
a key format dropped from the list, a card length cut off, a fallback that forgets the prompt is private."""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from trioditis.config import Privacy, parse_config
from trioditis.router import RoutingError, decide, first_matches, scan_text
from trioditis.security import assert_safe_bind, detect_sensitive, host_header_is_local

from .test_gate import CLAUDE_HEADERS, ROUTER_KEY, client_for, home, make_app, sse_response  # noqa: F401 (home: a fixture)

P = Privacy()


def run(alphabet: str, n: int) -> str:
    """n invented characters, mixed but always the same. Keys are put together here, so no whole one is in the file."""
    return "".join(alphabet[(i * 7 + i // 3) % len(alphabet)] for i in range(n))


HEX = "0123456789abcdef"
MIXED = "A3bC5dE7fG9hJ2kL4mN6pQ8rS1tU"
UPPER = "A3BC5DE7FG9HJ2KL4MN6PQ8RS1TU"

SERVICE_KEYS = {
    **{f"gh{c}_": run(MIXED, 36) for c in "pousr"},
    "github_pat_": run(MIXED, 40),
    **{f"{kind}_{mode}_": run(MIXED, 24) for kind in ("sk", "rk", "pk") for mode in ("live", "test")},
    "whsec_": run(MIXED, 24),
    **{f"xox{c}-": run(MIXED, 24) for c in "abeprs"},
    "AIza": run(MIXED, 35),
    "AKIA": run(UPPER, 16),
    "sk-ant-": run(MIXED, 24),
    "sk-": run(MIXED, 24),
    "hf_": run(MIXED, 30),
    "1234567890:AA": run(MIXED, 33),
    **{f"do{c}_v1_": run(HEX, 64) for c in "opr"},
    "hvs.": run(MIXED, 24),
    "hvb.": run(MIXED, 24),
    "key-": run(HEX, 32),
    "SG.": run(MIXED, 22) + "." + run(MIXED, 43),
    "ntn_": run(MIXED, 40),
    "secret_": run(MIXED, 40),
    **{f"gl{kind}-": run(MIXED, 20) for kind in ("pat", "dt", "rt", "ptt", "soat", "cbt")},
    "npm_": run(MIXED, 36),
    "pypi-": run(MIXED, 50),
    **{f"shp{kind}_": run(HEX, 32) for kind in ("at", "ca", "pa", "ss")},
    "SK": run(HEX, 32),
    "gsk_": run(MIXED, 40),
    "xai-": run(MIXED, 40),
    "r8_": run(MIXED, 30),
    "lin_api_": run(MIXED, 30),
    "sq0atp-": run(MIXED, 22),
    "sq0csp-": run(MIXED, 22),
    "EAA": run(MIXED, 80),
    "ATATT": run(MIXED, 40),
    "dapi": run(HEX, 32),
    "figd_": run(MIXED, 30),
    "sbp_": run(HEX, 40),
    "PMAK-": run(HEX, 24) + "-" + run(HEX, 34),
    "NRAK-": run(UPPER, 27),
    "glsa_": run(MIXED, 32),
    "sntrys_": run(MIXED, 40),
    **{f"dp.{kind}.": run(MIXED, 24) for kind in ("st", "pt", "ct", "sa")},
    "pat": run(MIXED, 14) + "." + run(HEX, 64),
    "hooks.slack.com/services/": f"T{run(UPPER, 8)}/B{run(UPPER, 8)}/{run(MIXED, 24)}",
}


@pytest.mark.parametrize("prefix", SERVICE_KEYS)
def test_a_key_of_every_service_on_the_list_is_found_with_no_label(prefix):
    assert detect_sensitive(f"what is {prefix}{SERVICE_KEYS[prefix]} for?", P) == ["api_key"]


@pytest.mark.parametrize("name, text", [
    ("email", "write to ANA.KOVAC@EXAMPLE.ORG today"),
    # A real key may hold four of one character in a row, or the word EXAMPLE before its end.
    ("api_key", "sk-proj-" + "Ab3dE5fG7hJJJJkL1mN3pQ5rS7"),
    ("api_key", "AKIA" + "EXAMPLEQ7ZT4WRMM"),
    # The shortest and the longest numbers the detectors promise.
    ("card_number", "card 4222222222222"),
    ("card_number", "card 6304000000000000000"),
    ("iban", "NO93 8601 1117 947"),
    ("iban", "MT84 MALT 0110 0001 2345 MTLC AST0 01S"),
    ("card_number", "IMEI and card 4111 1111 1111 1111"),  # an IMEI has 15 digits, this has 16
    ("card_number", "pay 100 3782 822463 10005"),  # an Amex card after an amount
    # A password a sentence away from its word.
    ("password_text", "That is the login for the shared printer on the second floor, next to the kitchen, and it only "
                      "takes this: Zr7!mKq2vP"),
    ("password_text", "amqp://app:Kv8tQz2Lm@broker:5672"),
    ("password_text", "mongodb+srv://app:Kv8tQz2Lm@store"),
    ("password_text", "mysqldump -u root -pKv8tQz2Lm shop"),
    ("password_text", "mariadb -u root -pKv8tQz2Lm shop"),
])
def test_a_private_value_at_the_edge_of_a_rule_is_found(name, text):
    assert name in detect_sensitive(text, P)


@pytest.mark.parametrize("builtin", [True, False])
def test_your_own_words_count_with_the_builtin_detectors_on_or_off(builtin):
    own = Privacy(builtin_detectors=builtin, keywords=("bluebird",), patterns=(re.compile(r"PRJ-\d{4}"),))
    assert detect_sensitive("the bluebird deal, PRJ-2041", own) == ["keyword:bluebird", "pattern:0"]


def test_your_own_keyword_is_found_as_it_was_typed():
    # "\_" is read as an escaped "_" and loses its backslash; the keyword ends in that backslash.
    assert detect_sensitive("run as CORP\\_svc", Privacy(keywords=("corp\\",))) == ["keyword:corp\\"]


@pytest.mark.parametrize("text", ["PRJ\u20112041", "PRJ-20\u200b41", "PRJ-\uff12\uff10\uff14\uff11"])
def test_your_own_pattern_is_found_in_text_copied_from_a_page(text):
    assert detect_sensitive(text, Privacy(patterns=(re.compile(r"PRJ-[0-9]{4}"),))) == ["pattern:0"]


# ------------------------------------------------------------------ who may call

def test_a_name_that_only_ends_in_localhost_is_not_this_computer():
    assert not host_header_is_local("evillocalhost:8787")


@pytest.mark.parametrize("length, starts", [(31, False), (32, True)])
def test_the_router_key_must_be_32_characters_to_listen_beyond_this_computer(monkeypatch, length, starts):
    monkeypatch.setenv("TRIODITIS_API_KEY", "k" * length)
    if starts:
        assert_safe_bind("0.0.0.0")  # noqa: S104 (only checked, nothing listens)
    else:
        with pytest.raises(SystemExit, match="at least 32"):
            assert_safe_bind("0.0.0.0")  # noqa: S104


# ------------------------------------------------------------------ what of a request is read

@pytest.mark.parametrize("key", ["model", "data"])
def test_a_private_value_under_a_key_that_is_skipped_elsewhere_is_read(key):
    # Only the request's own `model` and `input_audio.data` are left out.
    call = {"function": {"name": "pay", "arguments": {key: "4111 1111 1111 1111"}}}
    assert detect_sensitive(scan_text({"model": "auto", "messages": [{"role": "assistant", "tool_calls": [call]}]}), P)


def test_a_value_escaped_in_a_tool_calls_json_is_read():
    # json.dumps writes a no-break space as "\\u00a0": only the parsed arguments hold a readable card number.
    args = json.dumps({"note": "4111\u00a01111\u00a01111\u00a01111"})
    call = {"function": {"name": "pay", "arguments": args}}
    assert detect_sensitive(scan_text({"messages": [{"role": "assistant", "tool_calls": [call]}]}), P) == ["card_number"]


def test_a_password_in_a_tool_parameters_list_of_choices_is_read():
    schema = {"admin_password": {"type": "string", "enum": ["hunter22x"]}}
    assert detect_sensitive(scan_text({"tools": [{"function": {"parameters": schema}}]}), P) == ["password_assignment"]


def test_a_private_value_used_as_a_key_is_read():
    args = {"ana.kovac@example.org": "owner"}
    assert detect_sensitive(scan_text({"messages": [{"role": "assistant", "tool_calls": [{"args": args}]}]}), P) == ["email"]


def test_the_note_on_where_a_match_is_never_repeats_the_clients_text():
    # The note goes to the log: a made-up role or field name is the client's text, and may be the private value itself.
    private = "ana.kovac@example.org"
    hi = {"role": "user", "content": "hi"}
    assert first_matches({"messages": [hi, {"role": private, "content": "x"}]}, ["email"], P).endswith("message 2 of 2")
    assert first_matches({"messages": [hi], private: 1}, ["email"], P).endswith("email in another field")


# ------------------------------------------------------------------ local or cloud, and the fallback

CARD = "charge card 4111 1111 1111 1111"
AWAY = {"name": "away:1b", "model": "away:1b", "remote_host": "https://ollama.example"}


def routes(models: list[str], *, local_only: bool = False, spare: str = "spare"):
    """The route in use, and a second one that holds the only other model: the last resort."""
    return parse_config({
        "providers": {"ollama": {"base_url": "http://127.0.0.1:11434/v1", "local": True},
                      "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"}},
        "models": {"small": {"provider": "ollama", "id": "small:1b", "context_tokens": 10},
                   "away": {"provider": "ollama", "id": "away:1b"},
                   "spare": {"provider": "cloud", "id": "spare"}},
        "routes": {"main": {"models": models, "local_only": local_only, "description": "main"},
                   "other": {"models": [spare], "description": "other"}},
        "default_route": "main",
        "logging": {"path": None},
    })


def routed(cfg, text, tags=lambda request: httpx.Response(200, json={"models": [AWAY]})):
    """What decide() says, with a stand-in for the local server's list of models."""
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(tags)) as client:
            return await decide(cfg, {"model": "route/main", "messages": [{"role": "user", "content": text}]},
                                client=client)
    return asyncio.run(go())


@pytest.fixture
def cloud_key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "x")


def test_the_last_resort_of_a_local_only_route_is_never_a_cloud_model(cloud_key):
    # Nothing private is found in the text: the route alone says that it stays here.
    assert routed(routes(["small"]), "hello").candidates == ["spare"]
    with pytest.raises(RoutingError) as e:
        routed(routes(["small"], local_only=True), "hello")
    assert e.value.status == 503


def test_the_last_resort_for_a_private_prompt_is_never_a_model_that_runs_elsewhere(cloud_key):
    with pytest.raises(RoutingError) as e:
        routed(routes(["small"], spare="away"), CARD)
    assert e.value.status == 422


@pytest.mark.parametrize("status", [401, 403])
def test_a_private_prompt_stays_away_from_a_server_that_wont_list_its_models(cloud_key, status):
    with pytest.raises(RoutingError) as e:
        routed(routes(["away"]), CARD, lambda request: httpx.Response(status))
    assert e.value.status == 422


def test_a_model_the_server_lists_under_its_other_name_still_counts_as_running_elsewhere(cloud_key):
    listed = {"name": "my-copy:latest", "model": "away:1b", "remote_host": "https://ollama.example"}
    with pytest.raises(RoutingError) as e:
        routed(routes(["away"]), CARD, lambda request: httpx.Response(200, json={"models": [listed]}))
    assert e.value.status == 422


# ------------------------------------------------------------------ the passthrough to Anthropic

def ask(app, **headers):
    return client_for(app).post("/v1/messages", content=b'{"model": "m", "messages": []}',
                                headers={**CLAUDE_HEADERS, **headers})


def test_the_router_key_between_two_other_words_never_goes_up(home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TRIODITIS_API_KEY", ROUTER_KEY)
    sent = []
    app, _ = make_app(home, lambda request: sent.append(request) or sse_response())
    r = ask(app, authorization=f"Bearer {ROUTER_KEY} extra", **{"x-trioditis-key": ROUTER_KEY})
    assert r.status_code == 407 and sent == []


def test_a_password_meant_for_a_proxy_never_goes_up(home):  # noqa: F811
    seen = {}
    app, _ = make_app(home, lambda request: seen.update(request.headers) or sse_response())
    assert ask(app, **{"proxy-authorization": "Basic Zmlyc3Q6cHJveHk="}).status_code == 200
    assert "authorization" in seen and "proxy-authorization" not in seen
