# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Per-token prices for cloud models, from prices.json in the data folder (home.py).

Lunete reads the same file and format, so one price list feeds
both Lunete's cost display and Trioditis' budget guard:

    {"claude-sonnet": {"input": 3.0, "output": 15.0}}   # USD per 1M tokens

A model whose price rises above a prompt size carries a tier; above the threshold the
tier's prices apply to the whole call:

    {"claude-haiku": {"input": 0.1, "output": 0.5,
                      "long_context": {"threshold": 100000, "input": 0.5, "output": 2.5}}}

Keys are Trioditis model names (config.yaml). Keys starting with "_" are
notes. The file is re-read when it changes, so edits apply without a restart.
An entry that is written wrong (see _mistakes) holds cloud calls.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from .home import FileMistake, data_home, read_object, shown, unusable

DEFAULT_PRICES_PATH = data_home() / "prices.json"
_DATE = re.compile(r"-\d{8}$")  # claude-sonnet-4-5-20250929: a dated snapshot of claude-sonnet-4-5


def undated(model: str) -> str:
    return _DATE.sub("", model)


class Prices:
    def __init__(self, path: Path | None = None):
        self.path = path or DEFAULT_PRICES_PATH
        self._mtime: float | None = None
        self._table: dict[str, dict] = {}
        # Why the file can't be used as it is: no call can be priced then, so cloud calls are held (app.py)
        # instead of counting $0 against the caps. None once it can, and while there is no file.
        self.problem: str | None = None

    def table(self) -> dict[str, dict]:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime, self._table, self.problem = None, {}, None
            return self._table
        if mtime != self._mtime:
            self.problem = None
            try:
                twice: list[str] = []
                data = read_object(self.path, twice) or {}
                if wrong := [f"{shown(k)} is written twice" for k in twice] + _mistakes(data):
                    more = f"; and {len(wrong) - 8} more" if len(wrong) > 8 else ""
                    self.problem = unusable(self.path, FileMistake("; ".join(wrong[:8]) + more))
            except (OSError, ValueError) as err:
                data, self.problem = {}, unusable(self.path, err)
            # Entries that can still be priced stay, mistake or not: the passthrough is never held, so dropping them
            # would count its calls as $0.
            self._table = {k: v for k, v in data.items() if isinstance(v, dict) and not k.startswith("_")}
            self._mtime = mtime
        return self._table

    def cost(self, model: str | None, local: bool | None, usage: dict | None) -> float | None:
        """USD for one call: 0 for local models, None when it can't be priced."""
        if local:
            return 0.0
        usage = usage or {}
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if not isinstance(tin, int) or not isinstance(tout, int):
            return None
        return self.estimate(model, tin, tout)

    def cost_by_any_name(self, model: str | None, names: list[str], usage: dict | None, floor: float) -> float | None:
        """USD for a call a provider answered under its own model id. A price under that id counts as it is. Without
        one, the dearest price under `names` (what config.yaml calls the model) or under the id without its date
        counts, and never less than `floor`, what the call would have counted unpriced."""
        cost = self.cost(model, False, usage)
        if cost is not None or not model:
            return cost
        found = [c for name in (undated(model), *names) if (c := self.cost(name, False, usage)) is not None]
        return max(*found, floor) if found else None

    def estimate(self, model: str | None, tokens_in: int, tokens_out: int) -> float | None:
        """USD for a call of this size, or None when the model has no price."""
        p = self.table().get(model or "")
        if not p:
            return None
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
        return round((tokens_in * a + tokens_out * b) / 1e6, 6) if 0 <= a < math.inf and 0 <= b < math.inf else None


def _mistakes(data: dict) -> list[str]:
    """What is wrong in the entries, one phrase each. Without this a price under "in" and "out" counted as no price,
    $0, and a misspelt "output" or "long_context" counted less than the call cost."""
    out: list[str] = []
    for name, entry in data.items():
        if not name.startswith("_"):
            _entry(name, entry, ("input", "output", "long_context"), out)
    return out


def _entry(where: str, entry, keys: tuple[str, ...], out: list[str]) -> None:
    if not isinstance(entry, dict):
        out.append(f'{where} is {shown(entry)}, not {{"input": 3, "output": 15}} (USD per 1M tokens)')
        return
    out.extend(f"unknown key {shown(f'{where}.{k}')}" for k in entry if k not in keys and not k.startswith("_"))
    if "input" not in entry and "output" not in entry:
        out.append(f"{where} has neither input nor output")
    out.extend(f"{where}.{k} is {shown(entry[k])}, not an amount" for k in ("input", "output")
               if k in entry and not _is_amount(entry[k]))
    if "long_context" in keys and (tier := entry.get("long_context")) is not None:
        if isinstance(tier, dict):
            threshold = tier.get("threshold")
            if not _is_num(threshold) or _no_float(threshold):
                out.append(f"{where}.long_context.threshold is {shown(threshold)}, not a number of tokens")
        _entry(f"{where}.long_context", tier, ("input", "output", "threshold"), out)
        if isinstance(tier, dict):  # the tier's prices replace the entry's, so a side it lacks counts $0
            out.extend(f"{where}.long_context has no {k}, though {where} has one" for k in ("input", "output")
                       if k not in tier and _is_amount(entry.get(k)) and float(entry[k]))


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
