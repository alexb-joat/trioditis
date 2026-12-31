# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a request asks a provider to bill beside tokens: web searches, and US-only inference. The prices, their sources
and what is left out: docs/spending-and-limits.md."""
from __future__ import annotations

from trioditis_metrics.prices import SEARCH_FEE, US_TIMES

# A search tool without max_uses has no published most. Ten is an assumption, as are all figures of this kind.
ASSUMED_SEARCHES = 10
_SEARCH_TOOLS = ("web_search", "openrouter:web_search", "google_search")


def search_fee(model: str) -> float:
    """USD for one search at the provider of this model id."""
    name = model.lower()
    if "gemini-1" in name or "gemini-2" in name:
        return 0.035  # Google, a grounded prompt
    if "gemini" in name:
        return 0.014  # Google, a search query
    if "search-preview" in name:
        return 0.025  # OpenAI's preview search on a model that doesn't reason
    return SEARCH_FEE


def _search_tools(body: dict) -> list[dict]:
    """The tools of a request that the provider searches the web with. A function of the client's own is not one."""
    tools = body.get("tools")
    return [t for t in (tools if isinstance(tools, list) else [])
            if isinstance(t, dict) and ("google_search" in t or str(t.get("type", "")).startswith(_SEARCH_TOOLS))]


def searches_once(body: dict, model: str) -> int:
    """1 for a request that has the provider search without being asked by the model: it pays for a search even when
    the answer counts none."""
    plugins = body.get("plugins")
    web = isinstance(plugins, list) and any(isinstance(p, dict) and p.get("id") == "web" for p in plugins)
    return int(body.get("web_search_options") is not None or web or model.endswith(":online"))


def searches_held(body: dict, model: str) -> int:
    """The most searches the caps count for a request before it is made."""
    total = searches_once(body, model)
    for tool in _search_tools(body):
        most = tool.get("max_uses")
        total += most if type(most) is int and most > 0 else ASSUMED_SEARCHES
    return total


def extras(body: dict, model: str) -> dict:
    """The arguments of Prices.estimate for what a request asks beside tokens."""
    return {"us": body.get("inference_geo") == "us", "searches": searches_held(body, model), "fee": search_fee(model)}


def with_extras(cost: float | None, extra: dict) -> float | None:
    """`cost` of the tokens alone, with what `extras` found: for a price Prices.estimate did not make, a tier's."""
    if cost is None:
        return None
    return round(cost * (US_TIMES if extra["us"] else 1) + extra["searches"] * extra["fee"], 6)
