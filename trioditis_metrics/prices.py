# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Per-token prices for cloud models, from prices.json in the data folder (home.py).

Lunete reads the same file and format, so one price list feeds
both Lunete's cost display and Trioditis' budget guard:

    {"claude-sonnet": {"input": 2, "output": 10}}   # USD per 1M tokens

A model whose price rises above a prompt size carries a tier; above the threshold the
tier's prices apply to the whole call:

    {"claude-haiku": {"input": 0.1, "output": 0.5,
                      "long_context": {"threshold": 100000, "input": 0.5, "output": 2.5}}}

"cache_read", "cache_write" and "cache_write_1h", beside "input" in an entry or in its tier, price the prompt
tokens a provider read from its cache or wrote to it. Without them these tokens count at the input price.

"fast": {"input": 8, "output": 40} in an entry prices the calls whose answer says it ran in fast mode. What it leaves
out, or all of it, counts at twice the standard price, and the server's output says so once.

"priority" and "ultrafast", each with the same keys as an entry, price the dearer service tiers (billed.py).

Keys are Trioditis model names (config.yaml). Keys starting with "_" are
notes. The file is re-read when it changes, so edits apply without a restart.
An entry that is written wrong (see _mistakes) holds cloud calls.
"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

from . import billed
from .home import FileMistake, data_home, read_object, shown, unusable

DEFAULT_PRICES_PATH = data_home() / "prices.json"
CACHE_KEYS = ("cache_read", "cache_write", "cache_write_1h")
KNOWN_KEYS = (f"; the keys are input, output, {', '.join(CACHE_KEYS)}, long_context (in it threshold and the same "
              "prices), fast (in it the same prices), priority and ultrafast (in them the same prices and "
              "long_context), and one starting with _ is a note")
FAST_TIMES = 2  # what fast mode cost on every Claude model that had it, caches included (Anthropic, 25 December 2026)
US_TIMES = 1.1  # US-only inference, every token price (Anthropic, 26 December 2026)
SEARCH_FEE = 0.01  # USD a web search: Anthropic and OpenAI (26 December 2026). Others: trioditis/fees.py
_DATE = re.compile(r"-\d{8}$")  # claude-sonnet-4-5-20250929: a dated snapshot of claude-sonnet-4-5


def undated(model: str) -> str:
    return _DATE.sub("", model)


class Prices:
    def __init__(self, path: Path | None = None):
        self.path = path or DEFAULT_PRICES_PATH
        self._mtime: float | None = None
        self._table: dict[str, dict] = {}
        self._good: dict[str, dict] = {}  # each model's last entry without a mistake, for while the file is wrong
        self._wrong: dict[str, dict] = {}  # and the last one with a mistake, where it is newer
        # Why the file can't be used as it is: no call can be priced then, so cloud calls are held (app.py)
        # instead of counting $0 against the caps. None once it can, and while there is no file.
        self.problem: str | None = None
        self._said: set[str] = set()  # the models whose missing fast-mode price was reported

    def table(self) -> dict[str, dict]:
        try:
            mtime = self.path.stat().st_mtime
        except (FileNotFoundError, NotADirectoryError):
            self._mtime, self._table, self._good, self._wrong, self.problem = None, {}, {}, {}, None
            return self._table
        except OSError as err:  # a folder this user can't enter: the file may be there, so this is not "no prices"
            self._mtime, self.problem = None, self._held(unusable(self.path, err), {})
            return self._table
        if mtime != self._mtime:
            self.problem = None
            seen: float | None = mtime
            twice: list[str] = []
            try:
                data = read_object(self.path, twice) or {}
                if wrong := [f"{shown(k)} is written twice" for k in twice] + _mistakes(data):
                    more = f"; and {len(wrong) - 8} more" if len(wrong) > 8 else ""
                    if any(w.startswith("unknown key ") for w in wrong):
                        more += KNOWN_KEYS
                    self.problem = unusable(self.path, FileMistake("; ".join(wrong[:8]) + more))
            except (OSError, ValueError) as err:
                data, self.problem = {}, unusable(self.path, err)
                if isinstance(err, OSError):  # not opened: letting this user read it leaves its time as it was
                    seen = None
            entries = {k: v for k, v in data.items() if isinstance(v, dict) and not k.startswith("_")}
            if self.problem:
                # The passthrough is never held, nor is a call under way, so without a price they would count as $0. The
                # last good entry of each model stays, and one with a mistake counts beside it (see _entries).
                right = {} if twice else {k: v for k, v in entries.items() if not _mistakes({k: v})}
                self.problem = self._held(self.problem, right)
                self._good |= right
                # One without a usable price doesn't take the place of one with it.
                self._wrong |= {k: v for k, v in entries.items()
                                if k not in self._wrong or self.by_entry(k, v, 0, 0) is not None}
                self._wrong = {k: v for k, v in self._wrong.items() if k not in right}
                self._table = {**self._wrong, **self._good}
            else:
                self._table, self._good, self._wrong = entries, dict(entries), {}
            self._mtime = seen
        return self._table

    def _held(self, problem: str, right: dict) -> str:
        """`problem`, and what counts meanwhile when prices read before still do: those of models not in `right`."""
        return problem + ("; until then, a call that is not held counts at the last good prices, or at the new "
                          "ones where they are dearer" if self._good.keys() - right.keys() else "")

    def entries(self, model: str | None) -> list[dict]:
        """The entries that may price the model: one, or while the file is wrong its last good one and the one with a
        mistake. The dearer counts then: a price that was raised can stand beside a misspelt key."""
        table = self.table()
        return [e for of in ((self._good, self._wrong) if self.problem else (table,)) if (e := of.get(model or ""))]

    def cost(self, model: str | None, local: bool | None, usage: dict | None) -> float | None:
        """USD for one call: 0 for local models, None when it can't be priced. `prompt_tokens` holds every prompt
        token; `cached_tokens` and `cache_write_tokens` say how many of them were read from the provider's cache and
        written to it, and `cache_write_1h_tokens` how many of the written ones for an hour. `speed` is "fast" for a call in fast mode."""
        if local:
            return 0.0
        usage = usage or {}
        if any(k in usage for k in billed.KEYS):
            return billed.cost(self, model, usage)
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not isinstance(tin, int) or not isinstance(tout, int):
            return None
        read, write, hour = (n if isinstance(n := usage.get(k), int) else 0
                             for k in ("cached_tokens", "cache_write_tokens", "cache_write_1h_tokens"))
        searches, fee = usage.get("searches"), usage.get("search_fee")
        return self.estimate(model, tin, tout, read, write, hour, usage.get("speed") == "fast",
                             us=usage.get("inference_geo") == "us",
                             searches=searches if isinstance(searches, int) else 0,
                             fee=fee if isinstance(fee, float) else SEARCH_FEE)

    def cost_by_any_name(self, model: str | None, names: list[str], usage: dict | None, floor: float) -> float | None:
        """USD for a call a provider answered under its own model id. A price under that id counts as it is. Without
        one, the dearest price under `names` (what config.yaml calls the model) or under the id without its date
        counts, and never less than `floor`, what the call would have counted unpriced. A price under that id whose
        entry has a mistake, and never had none, can be too low: the dearest of them all counts."""
        cost = self.cost(model, False, usage)
        if not model or (cost is not None and not (self.problem and model not in self._good)):
            return cost
        found = [c for name in (undated(model), *names) if (c := self.cost(name, False, usage)) is not None]
        return max(*found, floor, cost or 0) if found else cost

    def estimate(self, model: str | None, tokens_in: int, tokens_out: int, read: int = 0, write: int = 0,
                 write_1h: int = 0, fast: bool = False, *, us: bool = False, searches: int = 0,
                 fee: float = SEARCH_FEE) -> float | None:
        """USD for a call of this size, or None when the model has no price. Of `tokens_in`, `read` came from the
        provider's cache and `write` went into it, `write_1h` of those for an hour. `fast`: in fast mode. `us`: with
        US-only inference. `searches`: web searches the provider bills beside the tokens, `fee` USD each."""
        return dearest(self.by_entry(model or "", p, tokens_in, tokens_out, read, write, write_1h, fast, us=us,
                                     searches=searches, fee=fee) for p in self.entries(model))

    def by_entry(self, model: str, p: dict, tokens_in: int, tokens_out: int, read: int = 0, write: int = 0,
                 write_1h: int = 0, fast: bool = False, *, us: bool = False, searches: int = 0,
                 fee: float = SEARCH_FEE) -> float | None:
        """The same by one entry `p`."""
        rates = p
        tier = p.get("long_context")
        if isinstance(tier, dict) and _is_num(tier.get("threshold")) and tokens_in > tier["threshold"]:
            rates = tier
        if "input" not in rates and "output" not in rates:  # other words, such as "in" and "out": not a price of $0
            return None
        try:
            a, b = float(rates.get("input", 0)), float(rates.get("output", 0))
        except (TypeError, ValueError, OverflowError):
            return None
        if not (0 <= a < math.inf and 0 <= b < math.inf):
            return None
        # A cache price that is missing or no amount falls back: an hour's write to the short one's, all to the input's.
        r = _amount(rates, "cache_read", a)
        w = _amount(rates, "cache_write", a)
        h = _amount(rates, "cache_write_1h", w)
        if fast:
            a, b, r, w, h = self._fast(model, p.get("fast"), a, b, r, w, h)
        read = min(max(read, 0), tokens_in)
        write = min(max(write, 0), tokens_in - read)
        write_1h = min(max(write_1h, 0), write)
        # The input price for every prompt token, then what each cached one differs by: exactly 0 without cache prices.
        cached = read * (r - a) + (write - write_1h) * (w - a) + write_1h * (h - a)
        tokens = (tokens_in * a + tokens_out * b + cached) / 1e6 * (US_TIMES if us else 1)
        return round(tokens + max(searches, 0) * fee, 6)

    def _fast(self, model: str, own, a: float, b: float, r: float, w: float, h: float) -> tuple[float, ...]:
        """The five prices in fast mode: the entry's own ones, and for what it lacks the standard one times what its
        input costs more (a cache price is a multiple of the input's), or FAST_TIMES. Never the standard price."""
        if not isinstance(own, dict):
            own = {}
            if model not in self._said:
                self._said.add(model)
                print(f"warning: a call to {shown(model)} in fast mode, and {self.path} has no \"fast\" price for it: such calls "
                      "count at twice the standard price, as Anthropic charged on 25 December 2026. Add "
                      '"fast": {"input": ..., "output": ...} to its entry (docs/spending-and-limits.md)', file=sys.stderr)
        fast_in = _amount(own, "input", a * FAST_TIMES)
        times = fast_in / a if a else FAST_TIMES
        return (fast_in, _amount(own, "output", b * FAST_TIMES), _amount(own, "cache_read", r * times),
                _amount(own, "cache_write", w * times), _amount(own, "cache_write_1h", h * times))

    def free(self, model: str) -> bool:
        """Whether the model's entry says that it costs nothing: its calls never move a cap."""
        p = self.table().get(model)
        return self.estimate(model, 0, 0) is not None and not _amount(p, "input", 0.0) and not _amount(p, "output", 0.0)

    def without_cache_price(self, model: str) -> bool:
        """Whether tokens read from a cache count at the input price, because the model's entry has no `cache_read`."""
        return self.estimate(model, 0, 0) is not None and "cache_read" not in self.table()[model]


def dearest(costs) -> float | None:
    return max((c for c in costs if c is not None), default=None)


def _mistakes(data: dict) -> list[str]:
    """What is wrong in the entries, one phrase each. Without this a price under "in" and "out" counted as no price,
    $0, and a misspelt "output" or "long_context" counted less than the call cost."""
    out: list[str] = []
    for name, entry in data.items():
        if not name.startswith("_"):
            _entry(name, entry, ("input", "output", *CACHE_KEYS, "long_context", "fast", *billed.TIER_KEYS), out)
    return out


def _entry(where: str, entry, keys: tuple[str, ...], out: list[str]) -> None:
    if not isinstance(entry, dict):
        out.append(f'{where} is {shown(entry)}, not {{"input": 2, "output": 10}} (USD per 1M tokens)')
        return
    out.extend(f"unknown key {shown(f'{where}.{k}')}" for k in entry if k not in keys and not k.startswith("_"))
    if "input" not in entry and "output" not in entry:
        out.append(f"{where} has neither input nor output")
    out.extend(f"{where}.{k} is {shown(entry[k])}, not an amount" for k in ("input", "output", *CACHE_KEYS)
               if k in entry and not _is_amount(entry[k]))
    if "fast" in keys and entry.get("fast") is not None:
        _entry(f"{where}.fast", entry["fast"], ("input", "output", *CACHE_KEYS), out)
    for key in billed.TIER_KEYS:  # a tier's block is an entry of its own, with both prices
        if key in keys and (block := entry.get(key)) is not None:
            _entry(f"{where}.{key}", block, ("input", "output", *CACHE_KEYS, "long_context"), out)
            if isinstance(block, dict):
                out.extend(f"{where}.{key} has no {k}" for k in ("input", "output") if k not in block)
    if "long_context" in keys and (tier := entry.get("long_context")) is not None:
        if isinstance(tier, dict):
            threshold = tier.get("threshold")
            if not _is_num(threshold) or _no_float(threshold):
                out.append(f"{where}.long_context.threshold is {shown(threshold)}, not a number of tokens")
        _entry(f"{where}.long_context", tier, ("input", "output", *CACHE_KEYS, "threshold"), out)
        if isinstance(tier, dict):  # the tier's prices replace the entry's, so a side it lacks counts $0
            out.extend(f"{where}.long_context has no {k}, though {where} has one" for k in ("input", "output")
                       if k not in tier and _is_amount(entry.get(k)) and float(entry[k]))


def _amount(rates: dict, key: str, otherwise: float) -> float:
    return float(rates[key]) if key in rates and _is_amount(rates[key]) else otherwise


def _is_amount(v) -> bool:
    """What estimate() counts as a price: a number, or one written as text, neither negative nor endless."""
    try:
        return not isinstance(v, bool) and 0 <= float(v) < math.inf
    except (TypeError, ValueError, OverflowError):
        return False


def _no_float(v) -> bool:
    """NaN, or a whole number too big to be a float."""
    try:
        return math.isnan(v)
    except OverflowError:
        return True


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)
