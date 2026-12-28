# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Fields of a request and of its answer that change the bill, for routed calls (the prices: billed.py).

A provider names the service tier it used in `service_tier`, beside the usage block. Its word counts; when it
says nothing, the tier the request asked for does."""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

from trioditis_metrics import billed
from trioditis_metrics.home import shown

from .plan import _count
from .plan import _word as _name

# Claude's OpenAI-compatible endpoint ignores `service_tier`, so asking for it costs nothing there
# (https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk, read 25 December 2026).
IGNORES_TIER = ("api.anthropic.com",)
_said: set = set()


def _word(value) -> str:
    return value.lower().removeprefix("service_tier_") if isinstance(value, str) else ""


def asked_tier(body: dict, base_url: str) -> str | None:
    """The dearer tier a request asks for, as its price key, or None. A word nobody here knows is one too: its price
    can't be known. `auto` leaves the choice to the provider, as no field does; `standard_only` is Claude's."""
    asked = body.get("service_tier")
    if asked is None or urlsplit(base_url).hostname in IGNORES_TIER:
        return None
    word = _word(asked)
    return None if word in (*billed.STANDARD, "auto", "standard_only") else billed.TIERS.get(word, billed.UNKNOWN)


def unpriced(prices, caps, model: str, tier: str | None, body: dict, tokens_in: int) -> tuple[str | None, str | None]:
    """(why the call is refused, what to say about one that is sent) when the tier it asks for has no price. No cap can
    count such a call, so while any is set it is not made."""
    known = prices.estimate(model, 0, 0) is not None
    if not tier or prices.problem or (known and not billed.unpriced_tier(prices, model, tier, tokens_in)):
        return prices.problem if tier else None, None
    asked = body.get("service_tier")
    no_price = f"no price for service_tier {shown(asked[:36]) if isinstance(asked, str) else type(asked).__name__} on {model}"
    if not caps.in_force:
        if (model, tier) not in _said:
            _said.add((model, tier))
            print(f"warning: {no_price}: its cost is not known. No spending cap is set, so such calls are sent, and marked "
                  "unpriced", file=sys.stderr)
        return None, f"{no_price}: its cost is not known (no spending cap is set)"
    if tier == billed.UNKNOWN:
        fix = "ask for a tier Trioditis knows (fast, priority or ultrafast, with its price in prices.json)"
    elif known:
        fix = (f'add "{tier}" with input and output to its entry in prices.json (with long_context if the entry has '
               'one)')
    else:
        fix = f'give it an entry in prices.json with input and output, and in it "{tier}" with input and output'
    return f"{no_price}, so the spending caps can't count it. To fix: {fix}, or leave service_tier out of the request", None


def _usd(value) -> float | None:
    return value if type(value) in (int, float) and 0 <= value < 1e9 else None


def read(usage: dict | None, answer) -> dict | None:
    """`usage` with the tier the answer names, and the cost, when it says one."""
    raw = answer.get("usage") if isinstance(answer, dict) else None
    if usage is not None and isinstance(raw, dict) and (cost := _usd(raw.get("cost"))) is not None:
        details = raw.get("cost_details")
        # With your own key at OpenRouter, `cost` is only its fee: the provider's charge is beside it.
        if raw.get("is_byok") is True and isinstance(details, dict):
            cost += _usd(details.get("upstream_inference_cost")) or 0
        usage["provider_cost"] = cost
    said = _word(answer.get("service_tier")) if isinstance(answer, dict) else ""
    if usage is not None and (tier := billed.TIERS.get(said) or ("standard" if said in billed.STANDARD else None)):
        usage["service_tier"] = tier
    return usage


def thought(usage: dict) -> None:
    """Output tokens that only `total_tokens` holds count as output. Gemini leaves thinking out of
    `completion_tokens` and bills it as output: its total is the sum of the prompt, the answer, tool results and
    thoughts (https://github.com/googleapis/python-genai, `total_token_count` in types.py, and
    https://ai.google.dev/gemini-api/docs/pricing, both read 25 December 2026). Where a total is larger for
    another reason, this counts too much, which is the safe side for a cap."""
    prompt, total = usage.get("prompt_tokens"), usage.get("total_tokens")
    if prompt is not None and total is not None and total - prompt > (usage.get("completion_tokens") or 0):
        usage["completion_tokens"] = total - prompt


def settle(usage: dict | None, asked: str | None, base_url: str) -> dict | None:
    """`usage` as it is priced: a tier only when it is a dearer one, and a cost only from OpenRouter, which
    counts it in credits, and its credits are US dollars (https://openrouter.ai/docs/faq, read 26 December 2026)."""
    if usage is None:
        return None
    tier = usage.get("service_tier") or asked
    out = {k: v for k, v in usage.items() if k != "service_tier"}
    if urlsplit(base_url).hostname != "openrouter.ai":
        out.pop("provider_cost", None)
    if tier and tier != "standard":
        out["service_tier"] = tier
    return out


def claude_fees(usage: dict, fees: dict) -> None:
    """Keep what one of Claude's usage blocks says about charges beside the tokens."""
    if usage.get("inference_geo") == "us":
        fees["inference_geo"] = "us"
    tools = usage.get("server_tool_use")
    if isinstance(tools, dict) and (n := _count(tools.get("web_search_requests"))):
        fees["web_search_requests"] = max(n, fees.get("web_search_requests", 0))
    if usage.get("speed") == "fast":
        fees["speed"] = "fast"


def _claude_usage(counts: dict) -> dict:
    """One part's counts in the shape prices.json is applied to, as gate.py shapes the top level."""
    split = counts.get("cache_creation")
    counts = {**(split if isinstance(split, dict) else {}), **counts}
    tin, read, write, out, short = (_count(counts.get(k)) or 0 for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens",
        "ephemeral_5m_input_tokens"))
    usage = {"prompt_tokens": tin + read + write, "completion_tokens": out}
    if read:
        usage["cached_tokens"] = read
    if write:  # tokens the answer gives no time for count as an hour's, the dearer kind
        usage |= {"cache_write_tokens": write, "cache_write_1h_tokens": max(write - short, 0)}
    return usage


def claude_bill(price, iterations, model: str | None, usage: dict | None, cost: float | None):
    """(usage, cost, whether a part has no price). Claude's top-level usage leaves out what an advisor, a
    compaction or a declined first model used; `usage.iterations` lists every part with its own model
    (https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool, read 25 December 2026).
    Without such a part the top level is the sum, and everything stays as it was."""
    entries = [e for e in iterations or () if isinstance(e, dict)]
    if usage is None or all(e.get("type") == "message" and e.get("model") in (None, model) for e in entries):
        return usage, cost, False
    extra = {k: usage[k] for k in ("speed", "inference_geo") if k in usage}  # said once, for every part
    parts = [(_name(e["model"]) if isinstance(e.get("model"), str) else model, _claude_usage(e) | extra)
             for e in entries]
    if not any(e.get("type") in ("message", "fallback_message") for e in entries):
        # a compaction alone: the answer's own tokens are only at the top
        parts.append((model, {k: v for k, v in usage.items()
                              if k not in ("web_search_requests", *billed.SEARCH_KEYS)}))
    total: dict = {}
    costs, unknown = [], []
    for name, one in parts:
        if not one.get("prompt_tokens") and not one.get("completion_tokens"):
            continue
        for k, v in one.items():
            total[k] = total.get(k, 0) + v if isinstance(v, int) else v
        if (c := price(name, one)) is None:
            unknown.append(name)
        else:
            costs.append(c)
    if searches := billed.searches(usage):  # one count for the whole answer
        total["web_search_requests"] = searches
        fee = usage.get("search_fee", billed.SEARCH_USD)
        costs = [*costs, searches * fee] if costs else costs
    for name in unknown:
        if name not in _said:
            _said.add(name)
            print(f"warning: no price for {name} in prices.json, which did part of a Claude answer: that part is not "
                  "counted, and the call is marked unpriced", file=sys.stderr)
    return total or usage, round(sum(costs), 6) if costs else None, bool(unknown)
