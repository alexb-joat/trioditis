# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Keys that went to a cloud model unnoticed: glued after "_", split over two messages, and the older kinds in the
escaped forms. Every value is invented and put together at run time."""

from __future__ import annotations

import base64
import random
import string
import time

import pytest

from trioditis.config import Privacy
from trioditis.router import scan_text
from trioditis.security import detect_sensitive

PRIVACY = Privacy()
AN = string.ascii_letters + string.digits
HEX = "0123456789abcdef"


def _r(alphabet: str, n: int) -> str:
    return "".join(random.Random(n * 7 + len(alphabet)).choices(alphabet, k=n))


KEYS = {
    "openai": "s" + "k-proj-" + _r(AN, 48),
    "anthropic": "s" + "k-ant-api03-" + _r(AN, 80),
    "github": "gh" + "p_" + _r(AN, 36),
    "github_fine": "github" + "_pat_" + _r(AN, 60),
    "aws": "AK" + "IA" + _r("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16),
    "google": "AI" + "za" + _r(AN, 35),
    "slack": "xo" + "xb-" + _r(string.digits, 12) + "-" + _r(AN, 24),
    "hugging_face": "h" + "f_" + _r(AN, 34),
    "stripe": "sk" + "_live_" + _r(AN, 24),
    "gitlab": "gl" + "pat-" + _r(AN, 20),
}
FORMS = {
    "after_underscore": lambda k: f"see backup_{k} in the folder",
    "after_backslash_n": lambda k: f'log: "first line\\n{k}\\nlast"',
    "after_percent": lambda k: f"curl -d value%3D{k}%26x%3D1",
    "base64": lambda k: "blob " + base64.b64encode(f"value {k} end".encode()).decode(),
}


def _fires(*messages: tuple[str, str]) -> bool:
    body = {"model": "auto", "messages": [{"role": r, "content": c} for r, c in messages]}
    return "api_key" in detect_sensitive(scan_text(body), PRIVACY)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("kind", KEYS)
def test_older_kinds_are_read_glued_and_escaped(kind, form):
    assert _fires(("user", FORMS[form](KEYS[kind])))


@pytest.mark.parametrize("kind", KEYS)
def test_a_key_split_over_two_messages(kind):
    key = KEYS[kind]
    for cut in (6, len(key) // 2, len(key) - 6):
        a, b = key[:cut], key[cut:]
        assert _fires(("user", f"here it comes {a}"), ("user", f"{b} and that is all")), cut
        assert _fires(("user", a), ("assistant", "Go on."), ("user", b)), cut


def test_a_key_split_over_two_text_parts_of_one_message():
    key = KEYS["openai"]
    parts = [{"type": "text", "text": key[:20]}, {"type": "text", "text": key[20:]}]
    body = {"messages": [{"role": "user", "content": parts}]}
    assert "api_key" in detect_sensitive(scan_text(body), PRIVACY)


HARMLESS = [
    "cache_key-" + _r(HEX, 32),
    "test_sk-the-long-road-home-again",
    "user_task-manager-for-the-whole-team",
    "my_hf_transformers_cache_directory_for_models",
    "half_hf_" + "abcdefghij" * 4,
    "x_AIzaSomething",
    "client_secret_expires_at",
]


@pytest.mark.parametrize("text", HARMLESS)
def test_harmless_names_stay_quiet(text):
    assert not _fires(("user", text))


@pytest.mark.parametrize(
    "pair",
    [
        ("ask-", "me anything about the plan"),
        ("the desk", "-mounted lamp arrived today"),
        ("Please review this gh", "and tell me"),
        ("I like sk", "iing in the winter months"),
    ],
)
def test_harmless_message_ends_stay_quiet(pair):
    assert not _fires(("user", pair[0]), ("assistant", "Sure."), ("user", pair[1]))


@pytest.mark.parametrize("unit", ["_sk-", "_gh", "a%3D", "\\n", "_eyJ", "-eyJ"])
def test_long_hostile_text_stays_fast(unit):
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    _fires(("user", text), ("user", text))
    assert time.perf_counter() - started < 3


def _cpu(text: str) -> float:
    spans = []
    for _ in range(3):
        started = time.process_time()
        detect_sensitive(text, PRIVACY)
        spans.append(time.process_time() - started)
    return min(spans)


# Prefixes put together at run time. The first six were read to the end of the text from every "_".
@pytest.mark.parametrize("unit", ["_s" + "k-ant-", "_s" + "k-proj-", "_s" + "k-svcacct-", "_gl" + "pat-", "_AI" + "za",
                                  "_github" + "_pat", "_h" + "f_", "_sk" + "_live_", "_AK" + "IA"])
def test_the_time_for_glued_prefixes_grows_in_line_with_the_length(unit):
    """Four times the text may take about four times as long; it took eleven to sixteen, 2 to 4 s for 64,000 characters."""
    short, long = (_cpu(unit * (n // len(unit))) for n in (12_000, 48_000))
    assert long < 6.5 * short + 0.2  # Windows counts a program's time in steps of 16 ms


# A key's first digit may stand far into it, and for Google's 35 characters even after it, in the name it is glued into.
@pytest.mark.parametrize("text", [
    "backup_" + "s" + "k-ant-" + "aBcDeFgHiJ" * 9 + "7",
    "backup_" + "gl" + "pat-" + "qWeRtYuIoPaSdFgHjKlZ4x",
    "backup_" + "AI" + "za" + "qWeRtYuIoPaSdFgHjKlZxCvBnMqWeRtYuIo" + "_2024",
    "backup_" + "github" + "_pat_" + "qWeRtYuIoPaSdFgHjKlZxCvBnM" * 2 + "5",
])
def test_a_glued_key_whose_first_digit_comes_late(text):
    assert _fires(("user", f"see {text} there"))
