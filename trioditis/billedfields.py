# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Fields of a request and of its answer that change the bill, for routed calls (the prices: billed.py).

A provider names the service tier it used in `service_tier`, beside the usage block. Its word counts; when it
says nothing, the tier the request asked for does."""

from __future__ import annotations

from urllib.parse import urlsplit

from trioditis_metrics import billed

# Claude's OpenAI-compatible endpoint ignores `service_tier`, so asking for it costs nothing there
# (https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk, read 25 December 2026).
IGNORES_TIER = ("api.anthropic.com",)


def _word(value) -> str:
    return value.lower().removeprefix("service_tier_") if isinstance(value, str) else ""


def asked_tier(body: dict, base_url: str) -> str | None:
    """The dearer tier a request asks for, as its price key, or None."""
    if urlsplit(base_url).hostname in IGNORES_TIER:
        return None
    return billed.TIERS.get(_word(body.get("service_tier")))


def refusal(prices, model: str, tier: str, body: dict, tokens_in: int) -> str | None:
    if not billed.unpriced_tier(prices, model, tier, tokens_in):
        return None
    return (f'no price for service_tier "{_word(body.get("service_tier"))[:20]}" on {model}: add "{tier}" with input '
            f'and output to its entry in prices.json (with long_context if the entry has one), or leave '
            f'service_tier out')


def read(usage: dict | None, answer) -> dict | None:
    """`usage` with the tier the answer names."""
    said = _word(answer.get("service_tier")) if isinstance(answer, dict) else ""
    if usage is not None and (tier := billed.TIERS.get(said) or ("standard" if said in billed.STANDARD else None)):
        usage["service_tier"] = tier
    return usage


def settle(usage: dict | None, asked: str | None) -> dict | None:
    """`usage` as it is priced: a tier only when it is a dearer one."""
    if usage is None:
        return None
    tier = usage.get("service_tier") or asked
    out = {k: v for k, v in usage.items() if k != "service_tier"}
    if tier and tier != "standard":
        out["service_tier"] = tier
    return out
