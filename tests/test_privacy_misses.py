# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Private values a detector missed in one form while it found the next one, each beside harmless neighbours that
must stay free: a false alarm takes a chat away from the model the user chose."""
from __future__ import annotations

import base64

import pytest

from trioditis.config import Privacy
from trioditis.security import detect_sensitive

P = Privacy()


# ------------------------------------------------------------------ a URL with a password and no user name

@pytest.mark.parametrize("url", ["redis://:Kv8tQz2Lm@cache:6379/0", "rediss://:Kv8tQz2Lm@cache",
                                 "amqp://:Kv8tQz2Lm@broker:5672", "https://:Kv8tQz2Lm@host/x"])
def test_a_password_in_a_url_with_no_user_name_is_found(url):
    assert detect_sensitive(f"URL={url}", P) == ["password_text"]


@pytest.mark.parametrize("text", [
    "redis://:6379/0", "redis://cache:6379/0", "http://:8080/path", "redis://:$REDIS_PASSWORD@cache:6379",
    "redis://:${PW}@cache", "redis://:<password>@cache", "redis://:password@cache", "redis://:your-password@cache",
    "redis://:your_redis_password@cache", "redis://:mypassword@cache", "redis://:token@cache", "listen on tcp://:9000, mail @ops",
])
def test_a_url_with_no_password_in_it_stays_free(text):
    assert detect_sensitive(text, P) == []
