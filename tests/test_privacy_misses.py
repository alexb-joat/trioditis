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


# ------------------------------------------------------------------ Authorization: Basic

def basic(login: str) -> str:
    return base64.b64encode(login.encode()).decode()


LOGIN = basic("svc-reports:Kv8tQz2Lm")


@pytest.mark.parametrize("text", [
    f"Authorization: Basic {LOGIN}", f"curl -H 'authorization: basic {LOGIN}' https://api.example.com",
    f'headers = {{"Authorization": "Basic {LOGIN}"}}', f"Proxy-Authorization: Basic {LOGIN}",
    f"Authorization: Basic {basic('Zk4qTt9wLm2xRb7c:')}",  # a key as the user name, no password
])
def test_a_login_in_a_basic_header_is_found(text):
    assert detect_sensitive(text, P) == ["password_text"]


@pytest.mark.parametrize("text", [
    "How does Basic auth work?", "Authorization: Basic", "Authorization: Basic authentication is off",
    "Send Authorization: Basic credentials with every call", "Authorization: Basic <base64 of user:password>",
    "Authorization: Basic $TOKEN", "'Authorization': 'Basic ' + btoa(user + ':' + pw)",
    "Authorization: Basic internationalization", "Authorization: Basic " + "A" * 24,
    *(f"Authorization: Basic {basic(login)}" for login in (
        "user:pass", "username:password", "admin:changeme", "Aladdin:open sesame", "user:<password>", "user:", "no colon here")),
])
def test_basic_with_no_login_or_a_sample_stays_free(text):
    assert detect_sensitive(text, P) == []
