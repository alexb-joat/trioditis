# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Private values a detector missed in one form while it found the next one, each beside harmless neighbours that
must stay free: a false alarm takes a chat away from the model the user chose."""
from __future__ import annotations

import base64
import json

import pytest

from trioditis.config import Privacy
from trioditis.router import scan_text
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


# ------------------------------------------------------------------ tool call arguments sent as a JSON string

TYPED = '{"selector": "input[name=password]", "text": "hunter22x"}'
SEARCH = '{"selector": "#search", "text": "hunter22x"}'


def found_in_arguments(arguments) -> list[str]:
    call = {"function": {"name": "browser_type", "arguments": arguments}}
    return detect_sensitive(scan_text({"messages": [{"role": "assistant", "tool_calls": [call]}]}), P)


def forms(one: str) -> list:
    return [one, "\n" + one, " \t\r\n " + one, f"[{one}]", f"\n[ {one} ]", f"[[{one}]]", json.dumps({"steps": [json.loads(one)]}),
            json.dumps({"input": one}), json.dumps([" " + one]), {"input": one}, {"steps": ["\n" + one]}]


@pytest.mark.parametrize("arguments", forms(TYPED))
def test_a_password_typed_by_a_tool_call_is_found_in_every_form_of_arguments(arguments):
    assert found_in_arguments(arguments) == found_in_arguments(TYPED) != []


@pytest.mark.parametrize("arguments", [
    *forms(SEARCH), "", " ", "[", "\n{", "[1, 2, 3]", '["input[name=password]", "hunter22x"]', "[draft] send the password later",
    '{"text": "[see password field] hunter22x"}', "[" * 100_000, '{"a":' * 100_000])
def test_other_arguments_stay_free(arguments):
    assert found_in_arguments(arguments) == []


def test_json_quoted_in_a_message_is_not_read_as_a_tool_call():
    body = {"messages": [{"role": "user", "content": "\n" + SEARCH}]}
    assert scan_text(body).count("hunter22x") == 1


# ------------------------------------------------------------------ an AWS key id, permanent (AKIA) or temporary (ASIA)

@pytest.mark.parametrize("prefix", ["AKIA", "ASIA"])
@pytest.mark.parametrize("shape", ["{}", "id {}, region eu-west-1", "AWS_ACCESS_KEY_ID={}", '"{}"', "({})"])
def test_an_aws_key_id_in_one_piece_is_found(prefix, shape):
    assert detect_sensitive(shape.format(prefix + "QZ7TWR2MPLKDXNVB"), P) == ["api_key"]


@pytest.mark.parametrize("text", [
    "ASIAPACIFICREGIO2024", "ASIAPACIFICOPERATIONS", "ASIAPACIFICREGIONAL2024REPORT", "ASIA20241225", "ASIA1234567890123456",
    "ASIA_PACIFIC_REGION_2024", "EURASIAQZ7TWR2MPLKDXNVB", "ASIAQZ7TWR2MPLKDXNVBQQ", "ASIAQZ7TWR2MP", "asiaqz7twr2mplkdxnvb",
    "ASIAIOSFODNN7EXAMPLE", "ASIAXXXXXXXXXXXXXXX1"])
def test_a_word_with_asia_or_a_sample_key_id_stays_free(text):
    assert detect_sensitive(text, P) == []


# ------------------------------------------------------------------ a US social security number written with spaces

@pytest.mark.parametrize("text", [
    "SSN 123 45 6789", "SSN: 123 45 6789", "my ssn is 123 45 6789, please check", "Social Security number: 123 45 6789",
    "social security no. 123 45 6789", "**SSN:** 123 45 6789", "SSN = '123 45 6789'", "customer_ssn=123 45 6789", "SSN #123 45 6789",
    "SSN\t123\t45\t6789", "social_security_number: 123 45 6789", "123 45 6789 is my SSN", "123 45 6789 (SSN)"])
def test_a_social_security_number_with_spaces_beside_its_label_is_found(text):
    assert detect_sensitive(text, P) == ["us_ssn"]


@pytest.mark.parametrize("key", ["ssn", "customer_ssn", "socialSecurityNumber", "social_security_number"])
def test_a_social_security_number_in_a_field_of_its_own_is_found(key):
    assert found_in_arguments({key: "123 45 6789"}) == ["us_ssn"]


@pytest.mark.parametrize("text", [
    "123 45 6789", "call 123 45 6789", "order 123 45 6789 shipped", "className 123 45 6789", "What is an SSN?",
    "SSN has 3, 2 and 4 digits", "SSN 000 45 6789", "SSN 666 45 6789", "SSN 912 45 6789", "SSN 123 00 6789", "SSN 123 45 0000",
    "SSN 123 45 67890", "SSN 123 45 6789 0123", "SSN\n123 45 6789", "social security office, call 123 45 6789",
    "SSN field widths are 123 45 6789", "0123 45 6789 SSN", "social 123 45 6789", "123 45 6789\nSSN"])
def test_three_numbers_that_are_no_social_security_number_stay_free(text):
    assert detect_sensitive(text, P) == []


def test_a_field_with_ssn_inside_a_word_is_no_label():
    assert found_in_arguments({"className": "123 45 6789"}) == []
