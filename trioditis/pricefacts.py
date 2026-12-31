# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Prices from a provider-facts file instead of typed by hand.

A provider-facts file (schema "provider-facts.v1", which `ninshubur export provider-facts` writes) lists,
per provider, each model's API id and price with the documentation page it was read from. This module
matches it against config.yaml by the model id sent upstream and writes prices.json
(in the data folder) entries that carry their source:

    {"claude-haiku": {"input": 0.1, "output": 0.5,
                      "long_context": {"threshold": 100000, "input": 0.5, "output": 2.5},
                      "_source": "https://…/pricing", "_fetched": "2026-10-14"}}
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

from trioditis_metrics.billed import TIER_KEYS
from trioditis_metrics.prices import CACHE_KEYS

from .privatefile import write_private

SCHEMA = "provider-facts.v1"
STALE_DAYS = 30


class FactsError(ValueError):
    pass


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < math.inf


def _obj(v) -> dict:
    return v if isinstance(v, dict) else {}


def _models(facts):
    """(provider name, its sources, model) for every model entry that is an object. A file of the wrong
    shape raises FactsError; an odd entry inside it (a price given as text, say) is skipped, never a crash."""
    if not isinstance(facts, dict) or facts.get("$schema") != SCHEMA:
        raise FactsError(f"not a {SCHEMA} file")
    providers = facts.get("providers") or {}
    if not isinstance(providers, dict):
        raise FactsError('"providers" must be an object with one entry per provider')
    for pname, prov in providers.items():
        prov = _obj(prov)
        for m in _obj(prov.get("models")).values():
            if isinstance(m, dict):
                yield pname, _obj(prov.get("sources")), m


def _source(sources: dict, ref) -> dict:
    return _obj(sources.get(ref)) if isinstance(ref, str) else {}


def facts_by_api_id(facts: dict) -> dict[str, dict]:
    """{api id: {"input", "output", "long_context"?, "_source", "_fetched"}} for every model with one sure price."""
    return _priced(facts)[0]


def _priced(facts: dict) -> tuple[dict[str, dict], dict[str, str]]:
    """(facts_by_api_id, {api id: why its price can't be taken}). Taking one of two prices, or a price without
    its unreadable long-context tier, could count calls at less than they cost."""
    out: dict[str, dict] = {}
    unsure: dict[str, str] = {}
    first: dict[str, str] = {}
    for pname, sources, m in _models(facts):
        api_id, given = m.get("apiId"), m.get("price")
        price = _obj(given)
        if not isinstance(api_id, str) or not given or (price and all(v is None for v in price.values())):
            continue  # no price listed
        if not (_num(price.get("input")) and _num(price.get("output"))):
            unsure.setdefault(api_id, f"its price under {pname} in the facts can't be read")
            continue
        src = _source(sources, _obj(m.get("sources")).get("price"))
        entry = {"input": price["input"], "output": price["output"]}
        tier = price.get("longContext")
        if tier:
            if not (isinstance(tier, dict) and all(_num(tier.get(k)) for k in ("threshold", "input", "output"))):
                unsure.setdefault(api_id, "the facts' long-context price for it can't be read")
                continue
            entry["long_context"] = {k: tier[k] for k in ("threshold", "input", "output")}
        entry["_source"] = src.get("url")
        entry["_fetched"] = src.get("fetched")
        if api_id in out and not same_price(out[api_id], entry):
            unsure.setdefault(api_id, f"the facts give it different prices under {first[api_id]} and {pname}")
            continue
        first.setdefault(api_id, pname)
        out[api_id] = entry
    return {k: v for k, v in out.items() if k not in unsure}, unsure


def keep_own_tier(old: dict | None, new: dict) -> dict:
    """The facts entry, plus what only your own entry has: the long-context tier when the facts list none, and the
    cache and fast-mode prices, which they never list. What you wrote by hand is never dropped silently (calls above the tier
    would be priced at the base rate, and tokens written to the cache at the input price)."""
    if not isinstance(old, dict):
        return new
    own, tier = old.get("long_context"), new.get("long_context")
    merged = {**new, **_cache_prices(old), **{k: old[k] for k in ("fast", *TIER_KEYS) if k in old}}
    if isinstance(own, dict):
        merged["long_context"] = {**tier, **_cache_prices(own)} if tier else own
    return merged


def _cache_prices(entry: dict) -> dict:
    return {k: entry[k] for k in CACHE_KEYS if k in entry}


def same_price(old: dict | None, new: dict) -> bool:
    return old is not None and all(old.get(k) == new.get(k) for k in ("input", "output", *CACHE_KEYS, "long_context", "fast"))


def plan_import(facts: dict, cloud_models: dict[str, str], current: dict) -> tuple[dict, list[str], list[str]]:
    """cloud_models: {config name: upstream id}. Returns (new prices table, change lines, unmatched names)."""
    known, unsure = _priced(facts)
    table = dict(current)
    changes, unmatched = [], []
    for name, upstream_id in sorted(cloud_models.items()):
        if upstream_id in unsure:
            changes.append(f"{name} ({upstream_id}): left as it is: {unsure[upstream_id]}; set its price in prices.json yourself")
            continue
        new = known.get(upstream_id)
        if new is None:
            unmatched.append(name)
            continue
        old = current.get(name) if isinstance(current.get(name), dict) else None
        merged = keep_own_tier(old, new)
        kept = "long_context" in merged and "long_context" not in new
        if kept and (lacks := [k for k in ("input", "output") if new[k] and k not in merged["long_context"]]):
            # With the facts' price beside it, the tier would count that side $0, and the file would hold cloud calls.
            changes.append(f"{name} ({upstream_id}): left as it is: your long-context tier has no {' or '.join(lacks)} "
                           "price, and the facts give the model one; add it to the tier, then import again")
            continue
        new = merged
        same = same_price(old, new)
        table[name] = new
        before = f"${old.get('input')}/${old.get('output')}" if old else "no price"
        tier = (f", ${new['long_context']['input']}/${new['long_context']['output']} above "
                f"{new['long_context']['threshold']:,} input tokens") if "long_context" in new and not kept else ""  # your own is said below
        verb = "unchanged" if same else f"{before} -> ${new['input']}/${new['output']}{tier}"
        line = f"{name} ({upstream_id}): {verb} per 1M tokens"
        if kept:
            lc = new["long_context"]
            line += (f"; your long-context tier (${lc.get('input')}/${lc.get('output')} above "
                     f"{lc.get('threshold')} input tokens) stays: the facts list none")
        if _cache_prices(new) or _cache_prices(_obj(new.get("long_context"))):
            line += "; your cache prices stay: the facts list none" + ("" if same else ", so check them against the new price")
        if "fast" in new:
            line += "; your fast-mode price stays: the facts list none" + ("" if same else ", so check it against the new price")
        changes.append(line)
    return table, changes, unmatched


def _days_read(facts: dict, api_id: str) -> list:
    """When each provider's price for this id was read, for an id without one sure price."""
    return [_source(sources, _obj(m.get("sources")).get("price")).get("fetched")
            for _, sources, m in _models(facts) if m.get("apiId") == api_id and m.get("price")]


def stale_warning(facts: dict, today: dt.date | None = None, configured: dict[str, str] | None = None) -> str | None:
    """Warn when prices may have moved. With `configured` ({name: api id}), it goes by the day each configured
    model's price was read (its price source's `fetched`), since one file can mix a fresh crawl with older
    hand-read copies; models the facts don't price fall back to the file's `generatedAt`."""
    today = today or dt.date.today()
    read: dict[str, dt.date] = {}
    known, unsure = _priced(facts) if configured else ({}, {})
    for name, api_id in (configured or {}).items():
        days = [known[api_id]["_fetched"]] if api_id in known else _days_read(facts, api_id) if api_id in unsure else []
        for text in days:
            try:
                day = dt.date.fromisoformat(str(text)[:10])
            except ValueError:
                continue
            read[name] = min(day, read.get(name, day))
    if read:
        old = sorted(name for name, day in read.items() if (today - day).days > STALE_DAYS)
        if not old:
            return None
        first = min(read[name] for name in old)
        return (f"the price of {', '.join(old)} was read {(today - first).days} days ago (on {first}); "
                f"it may have changed since")
    try:
        made = dt.date.fromisoformat(str(facts.get("generatedAt"))[:10])
    except ValueError:
        return "the facts file has no generatedAt date; check its prices against the provider's page"
    age = (today - made).days
    if age > STALE_DAYS:
        return f"the facts are {age} days old (from {made}); prices may have changed since"
    return None


def retirement(text) -> tuple[dt.date, bool] | None:
    """(date, firm) from a facts `retiresAt`: "2026-11-19" is a set date; "not before 2027-06-09"
    only the earliest one (Anthropic's wording for models without a set date). Anything else: None."""
    if not isinstance(text, str):
        return None
    t = text.strip().lower()
    firm = not t.startswith("not before")
    try:
        return dt.date.fromisoformat(t.removeprefix("not before").strip()[:10]), firm
    except ValueError:
        return None


def lifecycle_by_api_id(facts: dict) -> dict[str, dict]:
    """{api id: {"provider", "name", "status", "retires", "note", "price", "_source", "_fetched"}}
    for every model the facts list, priced or not. The source is the page the status (or, failing
    that, the retirement date) was read from."""
    out: dict[str, dict] = {}
    for pname, sources, m in _models(facts):
        api_id = m.get("apiId")
        if not isinstance(api_id, str):
            continue
        refs = _obj(m.get("sources"))
        src = _source(sources, refs.get("status") or refs.get("retiresAt"))
        price = _obj(m.get("price"))
        out[api_id] = {
            "provider": pname, "name": m.get("name"), "status": m.get("status"),
            "retires": m.get("retiresAt"), "note": m.get("note"),
            "price": {"input": price["input"], "output": price["output"]}
            if _num(price.get("input")) and _num(price.get("output")) else None,
            "_source": src.get("url"), "_fetched": src.get("fetched"),
        }
    return out


def lifecycle_report(facts: dict, configured: dict[str, str], today: dt.date | None = None,
                     horizon_days: int = 30) -> dict:
    """What the facts say about the configured cloud models ({config name: upstream id}).

    warnings: a model listed as deprecated or retired, or retiring (or allowed to retire) within
    `horizon_days`. Each quotes the fact, its source page and the facts' own note, because a
    status can be narrower than it looks (OpenAI's "retired" may mean retired from ChatGPT only).
    unknown: configured models the facts don't list, so nothing can be said about them.
    challengers: active models of the same providers that the config doesn't use yet. Listed to
    be tried, never added.
    """
    today = today or dt.date.today()
    known = lifecycle_by_api_id(facts)
    warnings, unknown, in_use = [], [], set()
    for name, upstream_id in sorted(configured.items()):
        f = known.get(upstream_id)
        if f is None:
            unknown.append({"model": name, "api_id": upstream_id})
            continue
        in_use.add(f["provider"])
        why = []
        if f["status"] in ("deprecated", "retired"):
            why.append(f"listed as {f['status']}")
        when = retirement(f["retires"])
        if when and when[0] <= today + dt.timedelta(days=horizon_days):
            date, firm = when
            if firm:
                why.append(f"{'retired' if date <= today else 'retires'} on {date}")
            elif f["status"] != "active":
                why.append(f"may retire from {date} (the provider says not before)")
        if why:
            warnings.append({"model": name, "api_id": upstream_id, "why": "; ".join(why), "status": f["status"],
                             "retires": f["retires"], "note": f["note"], "source": f["_source"],
                             "fetched": f["_fetched"]})
    used_ids = set(configured.values())
    challengers = [{"provider": f["provider"], "api_id": api_id, "name": f["name"], "price": f["price"]}
                   for api_id, f in sorted(known.items())
                   if f["provider"] in in_use and f["status"] == "active" and api_id not in used_ids]
    return {"warnings": warnings, "unknown": unknown, "challengers": challengers}


def lifecycle_lines(report: dict) -> list[str]:
    """The report as lines for `check`, the startup log and `refit`."""
    lines = []
    for w in report["warnings"]:
        line = f"{w['model']} ({w['api_id']}): {w['why']}"
        if w.get("note"):
            line += f"; note: {w['note']}"
        if w.get("source"):
            line += f" [{w['source']}, {w['fetched']}]"
        lines.append(line)
    for u in report["unknown"]:
        lines.append(f"{u['model']} ({u['api_id']}): not in the facts file, so its status is unknown")
    return lines


def check_lines(path: str, configured: dict[str, str], today: dt.date | None = None) -> list[str]:
    """Warnings about the configured cloud models from the facts file at `path`, for `check` and
    the startup log. Never raises: an unreadable file is itself the warning."""
    try:
        facts = json.loads(Path(path).read_text(encoding="utf-8"))
        report = lifecycle_report(facts, configured, today)
    except (OSError, ValueError, RecursionError) as err:  # FactsError is a ValueError
        return [f"model facts: cannot use {path}: {err}"]
    lines = [f"model facts: {line}" for line in lifecycle_lines(report)]
    if stale := stale_warning(facts, today, configured):
        lines.append(f"model facts: {stale}")
    return lines


def write_prices(path: Path, table: dict) -> None:
    write_private(path, json.dumps(table, indent=2) + "\n")
