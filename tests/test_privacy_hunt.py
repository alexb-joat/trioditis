# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Edge inputs for the privacy detectors and the router's local-caller checks."""
from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trioditis.config import Privacy
from trioditis.gate import ROUTER_KEY_HEADER, key_ok
from trioditis.router import scan_text
from trioditis.security import check_bearer, detect_sensitive, fingerprint, host_header_is_local, origin_is_local

# Any code point, lone surrogates included (a JSON body can carry "\ud800").
any_text = st.text(st.characters(), max_size=300)
fragments = st.lists(st.sampled_from(["a@", " . ", "4111 ", "DE89 ", "sk-", "AKIA", "key: ", "password ", "密码", "\n",
                                      "-", "\\_", "\u200b", "\u00a0", "[at] ", "<password>", "://", " "]),
                     max_size=60).map("".join)


@given(text=any_text | fragments)
@settings(max_examples=200, deadline=None)
def test_any_text_is_scanned_without_an_error(text):
    detect_sensitive(text, Privacy(keywords=("acme",)))
    fingerprint(text, kind="prompt")
    detect_sensitive(scan_text({"messages": [{"role": "user", "content": text}]}), Privacy())


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8787", "[::1]", "[::1]:80", "LOCALHOST", "app.localhost"])
def test_local_hosts(host):
    assert host_header_is_local(host)
    assert origin_is_local("http://" + host)


@pytest.mark.parametrize("host", ["", None, "[", "]", "a[::1]", "::1", "127.0.0.1@evil.com", "[::1]evil.com",
                                  "127.0.0.1,evil.com", "localhost.evil.com"])
def test_other_hosts(host):
    assert not host_header_is_local(host)


@pytest.mark.parametrize("body", [
    {"x": 4111111111111111},
    {"messages": [{"role": "assistant", "tool_calls": [{"function": {"arguments": '{"password": "hunter22x"}'}}]}]},
    {"tools": [{"function": {"parameters": {"admin_password": {"type": "string", "default": "hunter22x"}}}}]},
])
def test_values_in_odd_places_are_read(body):
    assert detect_sensitive(scan_text(body), Privacy())


_VALUES = {
    "email": "ana.kovac@example.org",
    "card_number": "4111 1111 1111 1111",
    "iban": "DE89 3704 0044 0532 0130 00",
    "us_ssn": "123-45-6789",
    "api_key": "sk-proj-Ab3dE5fG7hJ9kL1mN3pQ5rS7",
    "password_assignment": "password=hunter22x",
}
# Direction marks and embeddings, a combining grapheme joiner, a variation selector: none shows on screen.
_UNSEEN = ["\u200e", "\u200f", "\u061c", "\u202a", "\u202c", "\u2066", "\u2069", "\u034f", "\ufe0f"]


@pytest.mark.parametrize("mark", _UNSEEN, ids=lambda c: f"U+{ord(c):04X}")
@pytest.mark.parametrize("name", _VALUES)
def test_a_value_with_an_unseen_mark_inside_is_still_found(name, mark):
    value = _VALUES[name]
    half = len(value) // 2
    assert name in detect_sensitive(value[:half] + mark + value[half:], Privacy())


# Hyphen, non-breaking hyphen, minus sign, en dash: what editors and models type where a key or a number has "-".
@pytest.mark.parametrize("dash", ["\u2010", "\u2011", "\u2212", "\u2013"], ids=lambda c: f"U+{ord(c):04X}")
@pytest.mark.parametrize("name,value", [
    ("us_ssn", "123-45-6789"),
    ("iban", "DE89-3704-0044-0532-0130-00"),
    ("api_key", "sk-proj-Ab3dE5fG7hJ9kL1mN3pQ5rS7"),
])
def test_a_value_typed_with_another_hyphen_is_still_found(name, value, dash):
    assert name in detect_sensitive(value.replace("-", dash), Privacy())


@pytest.mark.parametrize("text", ["pages 10\u201312 and the years 2019\u20132024", "a well\u2011known state\u2011of\u2011the\u2011art tool"])
def test_prose_with_other_hyphens_stays_clean(text):
    assert detect_sensitive(text, Privacy()) == []


# Each keyword is in the text as typed; the detectors read a normalised copy of it, which must not hide it.
@pytest.mark.parametrize("keyword,text", [
    ("mu\u0308ller", "ask M\u00fcller"),             # typed decomposed (macOS), sent composed
    ("mu\u0308ller", "ask Mu\u0308ller"),
    ("\ufb01nance", "the \ufb01nance file"),
    ("\uff41\uff43\uff4d\uff45", "for \uff21\uff23\uff2d\uff25"),
    ("a\u00a0b", "plan a\u00a0b"),
    ("c:\\_secret", "open C:\\_secret now"),
    ("\\.ssh", "see C:\\Users\\bo\\.ssh"),
    ("acme-\ncorp", "from acme-\ncorp"),
    ("x\u200by", "x\u200by"),
    ("\u21167", "order \u21167"),
])
def test_a_keyword_typed_in_the_prompt_fires(keyword, text):
    assert detect_sensitive(text, Privacy(keywords=(keyword,))) == [f"keyword:{keyword}"]


@pytest.mark.parametrize("pattern,text", [
    (r"\\\.ssh", r"C:\u\.ssh"),
    ("\u2116\\d+", "order \u2116123"),
    ("acme-\\ncorp", "from acme-\ncorp"),
    ("ID\\u00a0\\d+", "ID\u00a012"),
])
def test_a_custom_pattern_matching_the_prompt_as_sent_fires(pattern, text):
    assert detect_sensitive(text, Privacy(patterns=(re.compile(pattern),))) == ["pattern:0"]


def test_a_keyword_of_unseen_characters_alone_matches_no_text():
    assert detect_sensitive("hello", Privacy(keywords=("\u200b",))) == []


@pytest.mark.parametrize("key", ["caf\u00e9-" * 7, "\u043a\u043b\u044e\u0447-" * 7])
def test_a_router_key_with_non_ascii_letters_opens_the_router(key):
    # A server gives header bytes as latin-1 text; a client may have written the key as UTF-8 or as latin-1.
    assert check_bearer("Bearer " + key.encode("utf-8").decode("latin-1"), key)
    assert not check_bearer("Bearer " + key.encode("utf-8").decode("latin-1") + "x", key)
    if max(key) <= "\u00ff":
        assert check_bearer("Bearer " + key, key)


def test_a_key_that_is_not_valid_text_gives_no_traceback():
    # os.environ holds the bytes of a badly encoded .env or variable as lone surrogates.
    assert not check_bearer("Bearer x", "\udcff" * 40)
    assert check_bearer("Bearer " + "\u00ff" * 40, "\udcff" * 40)


@pytest.mark.parametrize("content", [
    'data: {"delta": "mail ana.kovac@example.org"}',
    [{"type": "text", "text": "data: my card is 4111 1111 1111 1111"}],
    "data:image/png;base64,iVBORw0KGgo= my card is 4111 1111 1111 1111",
    "data:image/png;base64,iVBORw0KGgo=\n4111111111111111",
])
def test_a_text_that_starts_with_data_is_still_read(content):
    assert detect_sensitive(scan_text({"messages": [{"role": "user", "content": content}]}), Privacy())


@pytest.mark.parametrize("url", ["data:image/png;base64,iVBORw0KGgo4111111111111111=", "data:text/plain;charset=utf-8;base64,NDExMQ==", "data:;base64,AAAA"])
def test_a_file_sent_inline_is_not_read_as_text(url):
    assert url not in scan_text({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]})


@pytest.mark.xfail(strict=True, reason="the passthrough (gate.py) compares the header's latin-1 text with the key as "
                                       "UTF-8, so a router key with non-ASCII letters is always refused there")
def test_the_passthrough_takes_a_router_key_with_non_ascii_letters():
    key = "caf\u00e9-" * 7
    assert key_ok({ROUTER_KEY_HEADER: key.encode("utf-8").decode("latin-1")}, key)
