# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Private values a detector missed in one form while it found the next one, each beside harmless neighbours that
must stay free: a false alarm takes a chat away from the model the user chose."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest
import uvicorn
import yaml

from trioditis.__main__ import main
from trioditis.app import app_from_env
from trioditis.config import Privacy, load_config
from trioditis.router import decide, scan_text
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


# ------------------------------------------------------------------ a card number with wide gaps between its groups

@pytest.mark.parametrize("text", [
    "4111  1111  1111  1111", "card 4111   1111   1111   1111, please", "4111\t1111\t1111\t1111", "4111 1111  1111 1111",
    "4111 \t 1111 \t 1111 \t 1111", "3782  822463  10005", "4111  1111  1111  1111.", "card\n4111  1111  1111  1111\nexp 12 27",
    "4111  1111  1111  1111\n5555  5555  5555  4444", "4111  1111  1111  1111\n12  2027  123", "4111\u00a0\u00a01111\u00a0\u00a01111\u00a0\u00a01111"])
def test_a_card_number_with_wide_gaps_is_found(text):
    assert detect_sensitive(text, P) == ["card_number"]


@pytest.mark.parametrize("text", [
    "4111  1111  1111  1112",  # the checksum fails
    "1111  1111  1111  1117",  # the checksum passes, no card starts so
    "4111  1111\n1111  1111",  # across lines
    "4111  1111  1111  1111  2024", "2024  4111  1111  1111  1111",  # a row of five numbers
    "41  1111  1111  111111", "4111  1111  1111  1111.50", "4111  1111  1111  1111-7", "x4111  1111  1111  1111",
    "IMEI 3782  822463  10005",
    "4111  1111  1111  1111\n4200  1350  1720  1980", "4200  1350  1720  1980\n4111  1111  1111  1111",  # a table
    "north\t4200\t1350\t1720\t1980\nsouth\t4111\t1111\t1111\t1111\n"])
def test_a_row_of_numbers_that_is_no_card_stays_free(text):
    assert detect_sensitive(text, P) == []


def test_a_large_table_of_numbers_stays_free():
    rows = ["  ".join(str(1000 + (i * 7919 + j * 104729) % 9000) for j in range(4)) for i in range(300)]
    lucky = sum(detect_sensitive(row, P) == ["card_number"] for row in rows)
    assert lucky > 5  # alone on a line, some rows pass every check by chance
    assert detect_sensitive("\n".join(rows), P) == []


# ------------------------------------------------------------------ found by the join's review

WIDE_TABBED = "5500\t0000\t0000\t0004"


@pytest.mark.parametrize("body", [
    {"messages": [{"role": "assistant", "tool_calls": [{"function": {"name": "pay", "arguments": json.dumps(
        {"card": WIDE_TABBED, "amounts": [10, 20, 30, 40]})}}]}]},
    {"messages": [], "row": [WIDE_TABBED, 12, 27, 123, 1]},
    {"messages": [], "row": ["4111  1111  1111  1111", 1250, 3, 2027, 5]},
])
def test_a_list_of_numbers_does_not_hide_a_card_beside_it(body):
    """The numbers of a list, joined on one line, looked like a table row, so the card read as table data."""
    assert detect_sensitive(scan_text(body), P) == ["card_number"]


def _four_groups_as_read_backwards() -> list[int]:
    return [1111, 1111, 1111, 4111]  # each number on a line of its own comes out last first


@pytest.mark.parametrize("body", [
    {"messages": [], "data": _four_groups_as_read_backwards()},
    {"messages": [], "data": {"card": _four_groups_as_read_backwards()}},
])
def test_a_card_sent_as_four_numbers_is_found_as_the_last_release_found_it(body):
    assert detect_sensitive(scan_text(body), P) == ["card_number"]


@pytest.mark.parametrize("arguments", ['[4111111111111111]', '{"values": [1, 4111111111111111, 2]}', [4111111111111111, 7]])
def test_a_card_number_sent_as_a_number_in_a_list_is_still_found(arguments):
    assert found_in_arguments(arguments) == ["card_number"]


def test_a_kubernetes_variable_in_a_url_is_no_password():
    assert detect_sensitive("REDIS_URL=redis://:$(REDIS_PASSWORD)@redis:6379", P) == []


@pytest.mark.parametrize("text", ["SSN number: 123 45 6789", "SSN no. 123 45 6789", "SSN - 123 45 6789",
                                  "SSN:\n123 45 6789", "Social security number:\r\n123 45 6789"])
def test_more_common_ways_to_label_a_social_security_number(text):
    assert detect_sensitive(text, P) == ["us_ssn"]


@pytest.mark.parametrize("text", ["SSN:\n\n123 45 6789", "The SSN field\n123 45 6789", "ssn-report 100 20 2048"])
def test_three_numbers_further_from_the_label_stay_free(text):
    assert detect_sensitive(text, P) == []


# ------------------------------------------------------------------ the check switched off in the config

OFF = [({"builtin_detectors": False}, "switches off every built-in detector:"),
       ({"enabled": False}, "switches off the whole privacy check:"),
       ({"enabled": True, "builtin_detectors": True}, None),
       ({}, None)]


@pytest.fixture
def home(monkeypatch, tmp_path):
    for name, value in {"HOME": tmp_path, "USERPROFILE": tmp_path, "TRIODITIS_HOME": tmp_path / "data"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(home, privacy) -> str:
    raw = {"providers": {"local": {"base_url": "http://localhost:11434/v1", "local": True}},
           "models": {"m": {"provider": "local", "id": "m"}},
           "routes": {"default": {"models": ["m"]}},
           "default_route": "default",
           "privacy": {**privacy, "keywords": ["an-invented-word"]}}
    (home / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return str(home / "config.yaml")


@pytest.mark.parametrize("start", ["check", "serve", "uvicorn"])
@pytest.mark.parametrize("privacy, said", OFF)
def test_every_start_says_in_one_line_what_the_config_switches_off(home, monkeypatch, capsys, start, privacy, said):
    """The config is read from the current folder, which someone else may have written: its full path is named."""
    path = _write(home, privacy)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr("trioditis.__main__._check_port_free", lambda *a: None)
    if start == "uvicorn":
        app_from_env()  # reads config.yaml in the current folder
    else:
        main(["--config", "config.yaml", start])
    text = "".join(capsys.readouterr())
    lines = [line for line in text.splitlines() if "switches off" in line]
    assert len(lines) == (said is not None), lines
    assert said is None or (f"warning: {path} {said}" in lines[0] and lines[0].endswith("can go to a cloud model"))
    assert "an-invented-word" not in text


@pytest.mark.parametrize("privacy, said", OFF)
def test_each_decision_in_the_log_says_what_was_switched_off(home, privacy, said):
    """By the file's name only: `reasons` also go to the caller, who need not learn where the folder is."""
    cfg = load_config(_write(home, privacy))
    body = {"model": "auto", "messages": [{"role": "user", "content": "write to jane@invented-firm.io"}]}
    decision = asyncio.run(decide(cfg, body))
    lines = [reason for reason in decision.reasons if "switches off" in reason]
    assert len(lines) == (said is not None)
    assert said is None or lines[0].startswith(f"config.yaml {said}")
    assert str(home) not in " ".join(decision.reasons)
