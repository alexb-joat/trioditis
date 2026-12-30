# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a routed cloud stream that ends unfinished counts toward the spending caps. Prices and texts are invented."""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_trioditis import body, cfg, make_client
from trioditis_metrics import MetricsDB, Prices


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")


def event(**delta) -> bytes:
    return b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}).encode() + b"\n\n"


def broken_off(tmp_path, events: list[bytes], while_running=lambda: None, **fields) -> dict:
    """The row of a stream that sends `events` and then loses its connection."""
    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            for e in events:
                yield e
            while_running()
            raise httpx.ReadError("connection lost")

    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"big": {"input": 0, "output": 10}}))
    metrics = MetricsDB(tmp_path / "metrics.db")
    client = make_client(lambda req: httpx.Response(200, stream=Cut(), headers={"content-type": "text/event-stream"}),
                         cfg(), metrics=metrics, prices=Prices(prices))
    r = client.post("/v1/chat/completions", json=body("hi", stream=True, **fields) | {"model": "big"})
    assert r.status_code == 200, r.text
    return metrics.recent(1)[0]


@pytest.mark.parametrize("fields, tokens", [
    ({}, 20_000), ({"reasoning": {"max_tokens": 2000}}, 20_000),
    ({"max_tokens": 100_000}, 20_000), ({"max_tokens": 3000}, 3000), ({"max_completion_tokens": 3000, "n": 2}, 6000),
], ids=["no limit", "only a thinking budget", "a high limit", "a low limit", "two answers"])
def test_without_an_output_limit_all_that_was_streamed_counts(tmp_path, fields, tokens):
    row = broken_off(tmp_path, [event(content="x" * 4000)] * 10, **fields)
    assert row["cost"] == pytest.approx(tokens * 10 / 1e6) and row["estimated"]
