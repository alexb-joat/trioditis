# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""How often `trioditis refit`'s drift chart alarms by chance, and how often it catches a real rise.

Simulates 28-day windows of binomial daily errors, charts them the way refit does (the first 10 days
set the baseline, the rest are charted with ewma_rate_chart) and counts windows with an alarm.
docs/staying-current.md quotes its output. Run: python scripts/drift_false_alarms.py
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trioditis.refit import _chart  # noqa: E402

WEEK = [500] * 5 + [15] * 2


def window(rng: random.Random, sizes: list[int], rate: float, rise_from: int | None = None,
           rate_after: float | None = None) -> bool:
    days = []
    for i, n in enumerate(sizes):
        p = rate_after if rise_from is not None and i >= rise_from else rate
        days.append({"day": f"d{i}", "calls": n, "errors": sum(rng.random() < p for _ in range(n))})
    return bool(_chart(days).get("alarms"))


def main() -> None:
    rng = random.Random(7)  # noqa: S311 - a seeded simulation, not a secret
    for name, sizes in (("500 calls every day", [500] * 28), ("500 on weekdays, 15 at weekends", WEEK * 4)):
        hits = sum(window(rng, sizes, 0.02) for _ in range(300))
        print(f"rate held at 2%, {name}: false alarm in {hits} of 300 windows")
    hits = sum(window(rng, WEEK * 4, 0.02, rise_from=18, rate_after=0.04) for _ in range(200))
    print(f"rate doubles to 4% on day 18, weekly sizes: caught in {hits} of 200 windows")


if __name__ == "__main__":
    main()
