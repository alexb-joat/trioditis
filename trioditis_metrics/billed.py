# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What an answer says it was billed at, beside its token counts.

A dearer service tier has its own price in prices.json, under "priority" (also OpenAI's "fast") or
"ultrafast", with the same keys as the entry itself. A routed call that asks for a tier without a price is
refused while a spending cap is set. An answer that used one anyway (no cap is set, or a provider's project is set
to the tier) counts at TIER_TIMES the standard price and is marked as not priced, so it never passes for a
standard call.
"""

from __future__ import annotations

import sys

TIERS = {"priority": "priority", "fast": "priority", "ultrafast": "ultrafast"}  # as sent or answered: the price key
TIER_KEYS = ("priority", "ultrafast")
# flex costs less, so the standard price is on the safe side. on_demand is Groq's name for it
# (https://console.groq.com/docs/service-tiers, read on 28 December 2026).
STANDARD = ("standard", "default", "flex", "on_demand")
UNKNOWN = "unknown"  # a tier asked for by a word that is in neither: it can't have a price
# Only for a tier that has no price, so the high side: OpenAI's Fast costs up to 2.5 times Standard (GPT-5.5;
# GPT-6 and 5.6 cost 2 times) and Ultrafast up to 6 times (https://developers.openai.com/api/docs/pricing, read
# on 26 December 2026), Gemini's priority 1.75 to 2 times
# (https://ai.google.dev/gemini-api/docs/priority-inference, read on 25 December 2026).
TIER_TIMES = {"priority": 2.5, "ultrafast": 6, UNKNOWN: 6}
# Claude's US-only inference costs 1.1 times on every token, and a web search $10 per 1,000
# (https://platform.claude.com/docs/en/about-claude/pricing, read on 25 December 2026). Both are named in the answer.
US_TIMES = 1.1
SEARCH_USD = 0.01
KEYS = ("service_tier", "inference_geo", "web_search_requests", "provider_cost")  # of a usage block; speed: prices.py
SEARCH_KEYS = ("searches", "search_fee")  # the same searches as fees.py counts them, and its price for one

_said: set = set()


def searches(usage: dict) -> int:
    """The web searches of one call. Two readers of an answer name them; they are the same searches, counted once."""
    return max((n for k in ("web_search_requests", "searches") if isinstance(n := usage.get(k), int)), default=0)


def tier_block(prices, model: str | None, tier: str, tokens_in: int) -> dict | None:
    """The tier's prices for a prompt of this size, or None without them."""
    return _block(prices.table().get(model or "") or {}, tier, tokens_in)


def _block(entry: dict, tier: str, tokens_in: int) -> dict | None:
    block = entry.get(tier)
    if not isinstance(block, dict):
        return None
    long = entry.get("long_context")
    threshold = long.get("threshold") if isinstance(long, dict) else None
    if isinstance(threshold, (int, float)) and tokens_in > threshold and "long_context" not in block:
        return None  # the dearer size has no price under this tier
    return block


def unpriced_tier(prices, model: str, tier: str, tokens_in: int) -> bool:
    """A model with a price, but none for this tier."""
    return prices.estimate(model, 0, 0) is not None and tier_block(prices, model, tier, tokens_in) is None


def estimate(prices, model: str, tier: str | None, tokens_in: int, tokens_out: int, write: int = 0,
             read: int = 0, write_1h: int = 0) -> float | None:
    standard = prices.estimate(model, tokens_in, tokens_out, read, write, write_1h)
    if not tier or standard is None:
        return standard
    costs = []
    for entry in prices.entries(model):  # two while prices.json has a mistake: the dearer counts
        if (block := _block(entry, tier, tokens_in)) is not None:
            costs.append(prices.by_entry(model, block, tokens_in, tokens_out, read, write, write_1h))
        elif (plain := prices.by_entry(model, entry, tokens_in, tokens_out, read, write, write_1h)) is not None:
            costs.append(round(plain * TIER_TIMES[tier], 6))
    return max((c for c in costs if c is not None), default=None)


def cost(prices, model: str | None, usage: dict) -> float | None:
    """Prices.cost for a usage block that has one of KEYS."""
    listed = _listed(prices, model, usage)
    if listed is not None:
        if usage.get("inference_geo") == "us":
            listed *= US_TIMES  # the tokens only, not the searches
        listed = round(listed + searches(usage) * usage.get("search_fee", SEARCH_USD), 6)
    said = usage.get("provider_cost")  # what the provider says it charged, in USD
    return listed if said is None else max(said, listed or 0)


def _listed(prices, model: str | None, usage: dict) -> float | None:
    """By the price list: the tokens at the price of the tier that was used."""
    plain = {k: v for k, v in usage.items() if k not in KEYS + SEARCH_KEYS}
    standard = prices.cost(model, False, plain)
    tier = usage.get("service_tier")
    if standard is None or tier not in TIER_TIMES:
        return standard
    if tier_block(prices, model, tier, plain["prompt_tokens"]) is None \
            and (key := (str(prices.path), model, tier)) not in _said:
        _said.add(key)
        add = "" if tier == UNKNOWN else f'. Add "{tier}" to its entry'
        print(f'warning: {model} was answered in the "{tier}" service tier, which has no price in {prices.path}: '
              f'counted at {TIER_TIMES[tier]} times the standard price{add}', file=sys.stderr)
    read, write, hour = (n if isinstance(n := plain.get(k), int) else 0
                         for k in ("cached_tokens", "cache_write_tokens", "cache_write_1h_tokens"))
    return estimate(prices, model, tier, plain["prompt_tokens"], plain["completion_tokens"], write, read, hour)


def guessed(prices, model: str | None, usage: dict | None) -> bool:
    """Whether the cost of this call rests on a price nobody wrote down."""
    usage = usage or {}
    tier = usage.get("service_tier")
    return ("provider_cost" not in usage and tier in TIER_TIMES and isinstance(tokens := usage.get("prompt_tokens"), int)
            and unpriced_tier(prices, model or "", tier, tokens))
