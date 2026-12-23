# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Edge inputs for the privacy detectors and the router's local-caller checks."""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trioditis.config import Privacy
from trioditis.router import scan_text
from trioditis.security import detect_sensitive, fingerprint, host_header_is_local, origin_is_local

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
