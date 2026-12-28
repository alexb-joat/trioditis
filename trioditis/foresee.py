# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""What a dry run (`trioditis explain`, `POST /v1/route`) adds to a decision: which of its models would not answer
right now: held by the spending caps, or not pulled. The chat handler finds that out while it calls them, so a dry run has to ask separately. It only
looks: nothing is reserved or recorded."""
from __future__ import annotations

import math
import sqlite3

from trioditis_metrics import billed
from trioditis_metrics.db import SCHEMA, MetricsDB, default_store, open_readonly, unreadable

from . import billedfields, claudecache
from .fees import extras, with_extras
from .router import Decision, answer_counts, billed_reason, free_reason, not_pulled, stand_in
from .sentsize import sent_size, writes_cache


def _whole(v) -> int | None:
    """A count of 1 or more, sent as 5 or as 5.0. Past a trillion it counts as a trillion, because Python can't
    multiply a price by a number with hundreds of digits."""
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < math.inf
    return min(math.ceil(v), 10**12) if ok else None


def max_output(body: dict) -> int | None:
    """The longest answer a request allows. With several fields set it is the largest: some providers read only one."""
    return max((n for key in ("max_completion_tokens", "max_tokens", "max_output_tokens") if (n := _whole(body.get(key)))), default=None)


def _thinking(body: dict) -> int:
    """The thinking tokens a request without an output limit allows: they are paid for beside the answer. Zero when
    the request switches thinking off."""
    reasoning, thinking = (o if isinstance(o, dict) else {} for o in (body.get("reasoning"), body.get("thinking")))
    return max(0 if reasoning.get("enabled") is False else _whole(reasoning.get("max_tokens")) or 0,
               0 if thinking.get("type") == "disabled" else _whole(thinking.get("budget_tokens")) or 0)


def _answers(body: dict) -> int:
    """How many answers a request asks for: each may be as long as the limit, and each is paid for."""
    return max(_whole(n) or 1 for n in answer_counts(body).values())


def tokens_held(body: dict, caps) -> int:
    """The output tokens the caps hold for a request, for a call and for a dry run alike."""
    return (max_output(body) or caps.assume_output_tokens + _thinking(body)) * _answers(body)


def estimated_cost(prices, model: str, tokens_in: int, tokens_out: int, cached: bool,
                   fast: bool = False, hour: bool = False, **extra) -> float | None:
    """What the caps count for a call before it is made. `fast`: it asks for fast mode. `hour`: the client's marks
    ask to keep the cache for an hour. None: no price."""
    # Prompt caching: at worst the whole prompt is written to the cache, which costs more.
    write = tokens_in if cached else 0
    return prices.estimate(model, tokens_in, tokens_out, write=write, write_1h=write if hour else 0, fast=fast, **extra)


async def look_ahead(cfg, d: Decision, body: dict, budget, prices) -> None:
    """Take the models that would not answer now out of the decision, each with its reason, and add a stand-in."""
    caps = budget.caps
    size, tokens_out = sent_size(body), tokens_held(body, caps)
    keep, held, missing = [], False, None
    for model in d.candidates:
        m = cfg.models[model]
        prov = cfg.providers[m.provider]
        why = await d.where.billed(model)
        if why and (counted := billed_reason(model, why, prices)) not in d.reasons:
            d.reasons.append(counted)
        reason = None
        if why or not prov.local:
            if (free := free_reason(model, m.upstream_id, prices)) and free not in d.reasons:
                d.reasons.append(free)
            writes = bool(claudecache.mark_for(body, prov, m) or claudecache.client_marks(body)) or writes_cache(m.upstream_id)
            tokens_in = size.tokens(m.upstream_id, m.held_window)
            tier = billedfields.asked_tier(body, prov.base_url)
            refused, unsure = billedfields.unpriced(prices, caps, model, tier, body, tokens_in)
            if unsure and unsure not in d.reasons:
                d.reasons.append(unsure)
            cost = estimated_cost(prices, model, tokens_in, tokens_out, writes,
                                  body.get("speed") == "fast", claudecache.kept_an_hour(body),
                                  **extras(body, m.upstream_id))
            if tier and not refused and cost is not None:  # the dearer price is held, as the call holds it
                tiered = billed.estimate(prices, model, tier, tokens_in, tokens_out, write=tokens_in if writes else 0,
                                         write_1h=tokens_in if claudecache.kept_an_hour(body) else 0)
                cost = max(cost, with_extras(tiered, extras(body, m.upstream_id)) or 0)
            reason = refused or prices.problem or budget.check(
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
    if missing and (found := await stand_in(d, missing)):
        other, why = found
        d.reasons.append(f"{other} would stand in {why}, if {' and '.join(keep)} can't answer" if keep
                         else f"{other} stands in {why}")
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
