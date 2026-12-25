# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a dry run (`trioditis explain`, `POST /v1/route`) adds to a decision: which of its models would not answer
right now: held by the spending caps, or not pulled. The chat handler finds that out while it calls them, so a dry run has to ask separately. It only
looks: nothing is reserved or recorded."""
from __future__ import annotations

import sqlite3

from trioditis_metrics.db import SCHEMA, MetricsDB, default_store, open_readonly, unreadable

from . import claudecache
from .router import Decision, billed_reason, not_pulled, prompt_tokens, stand_in


def max_output(body: dict) -> int | None:
    for key in ("max_completion_tokens", "max_tokens"):
        v = body.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def estimated_cost(prices, model: str, tokens_in: int, tokens_out: int, cached: bool) -> float | None:
    """What the caps count for a call before it is made. None: no price."""
    # Prompt caching: at worst the whole prompt is written to the cache, which costs more.
    return prices.estimate(model, tokens_in, tokens_out, write=tokens_in if cached else 0)


async def look_ahead(cfg, d: Decision, body: dict, budget, prices) -> None:
    """Take the models that would not answer now out of the decision, each with its reason, and add a stand-in."""
    caps = budget.caps
    tokens_in, tokens_out = prompt_tokens(body), max_output(body) or caps.assume_output_tokens
    keep, held, missing = [], False, None
    for model in d.candidates:
        m = cfg.models[model]
        prov = cfg.providers[m.provider]
        why = await d.where.billed(model)
        if why and (counted := billed_reason(model, why, prices)) not in d.reasons:
            d.reasons.append(counted)
        reason = None
        if why or not prov.local:
            cost = estimated_cost(prices, model, tokens_in, tokens_out, bool(claudecache.mark_for(body, prov, m)))
            reason = prices.problem or budget.check(
                m.provider, caps.assume_unpriced_usd if cost is None else cost, caps)
        elif absent := await not_pulled(d.where, model):
            missing = missing or model
            d.reasons.append(f"skip {model}: {absent}")
            continue
        if reason:
            held = True
            d.reasons.append(f"skip {model}: the spending caps hold it now ({reason})")
        else:
            keep.append(model)
    if missing and (other := await stand_in(d, missing)):
        keep.append(other)
    d.candidates = keep
    if not keep:
        d.reasons.append("no model can answer now: this request would get a "
                         + ("429 (budget_exceeded)" if held and not missing else "502"))


class RecordedSpend(MetricsDB):
    """The spend in the call record, for a command that runs beside `serve`: reads it, never creates or changes it.
    Raises sqlite3.Error when the record is there and can't be read. No record yet counts as no spend."""

    def __init__(self):
        self.path, self.write_error, self.journal = default_store(), None, None
        try:
            self._conn = open_readonly(self.path)
            self.spend_this_month(), self.unpriced_this_month()
        except sqlite3.Error as err:
            if unreadable(self.path, err):
                raise
            self._conn = sqlite3.connect(":memory:")
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(SCHEMA)
