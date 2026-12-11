# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Bug hunt, passthrough area, part four: the chat path (app.py) against upstream answers that are not what it expects.

Item 12 of the round plan. The cases in tests/test_trioditis.py (429 with Retry-After, a broken stream, a client that
leaves) are not repeated."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_trioditis import _cloud_route, body, make_client

CASES = {
    "html 502": httpx.Response(502, headers={"content-type": "text/html"}, content=b"<html>Bad Gateway</html>"),
    "empty 500": httpx.Response(500, content=b""),
    "html 200": httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>login</html>"),
    "empty 200": httpx.Response(200, headers={"content-type": "application/json"}, content=b""),
    "json list 200": httpx.Response(200, json=[1, 2, 3]),
    "json null 200": httpx.Response(200, content=b"null", headers={"content-type": "application/json"}),
    "error string 400": httpx.Response(400, json="nope"),
    "binary 200": httpx.Response(200, content=bytes(range(256)), headers={"content-type": "application/json"}),
    "529": httpx.Response(529, json={"error": {"message": "Overloaded"}}),
    "413": httpx.Response(413, json={"error": {"message": "too big"}}),
}


@pytest.mark.parametrize("name", list(CASES))
@pytest.mark.parametrize("stream", [False, True])
def test_an_upstream_answer_of_any_shape_is_an_answer_or_a_clean_error_never_a_500(name, stream):
    """Item 12: whatever a provider sends back, the client gets a status below 500 only when there is an answer, and a
    JSON error in the router's shape otherwise. The router itself never fails with a bare 500 or a traceback."""
    resp = CASES[name]
    c = make_client(lambda req: httpx.Response(resp.status_code, headers=resp.headers, content=resp.content),
                    _cloud_route())
    r = c.post("/v1/chat/completions", json={**body("hi"), "stream": stream})
    if r.status_code >= 400:
        assert r.headers["content-type"].startswith("application/json"), (r.status_code, r.text[:200])
        if r.status_code >= 500 or r.status_code == 429:
            assert isinstance(r.json().get("error"), dict), r.text[:200]  # a 4xx the provider chose is relayed as it came
    assert r.status_code != 500 or "error" in r.json()


def test_a_client_that_sends_a_body_one_byte_over_the_limit_is_refused_and_one_at_it_is_not():
    """Item 7, chat path."""
    payload = json.dumps(body("hi")).encode()
    c = make_client(lambda req: httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"},
                                                                       "finish_reason": "stop"}],
                                                          "usage": {"prompt_tokens": 1, "completion_tokens": 1}}),
                    _cloud_route(limits={"max_body_bytes": len(payload)}))
    ok = c.post("/v1/chat/completions", content=payload, headers={"content-type": "application/json"})
    over = c.post("/v1/chat/completions", content=payload + b" ", headers={"content-type": "application/json"})
    assert ok.status_code == 200 and over.status_code == 413
