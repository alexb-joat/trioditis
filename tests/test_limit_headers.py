# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Rate-limit headers no database can hold."""
import httpx
import pytest

from tests.test_trioditis import body, make_client
from trioditis_metrics.ratelimits import parse


@pytest.mark.parametrize("name, value", [
    ("x-ratelimit-limit-tokens", "inf"), ("x-ratelimit-remaining-tokens", "1e999"),
    ("x-ratelimit-limit-tokens", "18446744073709551615"),  # "no limit" as the largest unsigned 64-bit number
    ("x-ratelimit-reset-tokens", "9" * 400)])
def test_a_limit_header_too_big_to_store_never_costs_the_answer(name, value):
    assert parse({name: value}, 0) == {}
    answer = {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}
    client = make_client(lambda req: httpx.Response(200, headers={name: value}, json=answer))
    r = client.post("/v1/chat/completions", json=body("hi"))
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "hello"
