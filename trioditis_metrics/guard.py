# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Budget guard: decide whether a cloud call is allowed right now.

Reads today's and this month's spend from MetricsDB and compares against
caps loaded from budget.json in the data folder (home.py), next to
prices.json. Call `guard.check()` before dispatching to a cloud
provider; if it returns a reason (a string), skip the cloud call and fall
back to a local model instead, and log the reason so it shows up as a
"blocked -- over budget" event in a dashboard such as Lunete.

Defaults: $1.00/day, $15.00/month. Edit budget.json in the data folder to change
them -- no code change or restart-time flag needed, just a file write:

    {"daily_usd": 1.0, "monthly_usd": 15.0}

Concurrent calls: a call reserves its estimated cost before it starts and releases it once
its real cost is recorded, so a burst of requests cannot all pass a cap that only the first
of them fits under. A call whose estimate would cross a cap is skipped like one over it.
"""

from __future__ import annotations

import itertools
import math
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .db import MetricsDB
from .home import FileMistake, data_home, read_object, shown, unusable

DEFAULT_CONFIG_PATH = data_home() / "budget.json"


@dataclass
class BudgetCaps:
    daily_usd: float = 1.0
    monthly_usd: float = 15.0
    # Optional caps per provider (the names from config.yaml), on top of the global ones:
    # {"openrouter": {"monthly_usd": 5.0}, "anthropic": {"daily_usd": 0.5}}
    providers: dict = field(default_factory=dict)
    # What a cloud call without a price is assumed to have cost, so the caps still count it (0 = ignore).
    assume_unpriced_usd: float = 0.0
    # Output tokens assumed for the estimate when a request sets no max_tokens.
    assume_output_tokens: int = 1024
    # Why budget.json can't be used as it is. The caps in it are unknown then, so cloud calls are held: falling back
    # to the defaults would quietly raise a lower cap.
    problem: str | None = None

    @property
    def in_force(self) -> bool:
        """Whether any cap is set, global or of any provider. Only an endless one (Infinity) is none; caps that can't
        be read count as set."""
        every = [self.daily_usd, self.monthly_usd, *(v for own in self.providers.values() for v in own.values())]
        return bool(self.problem) or any(v != math.inf for v in every)

    @classmethod
    def load(cls, path: Path | None = None) -> BudgetCaps:
        """The caps in budget.json; the defaults when there is no such file, for a missing key and for null."""
        p = path or DEFAULT_CONFIG_PATH
        try:
            twice: list[str] = []
            data = read_object(p, twice)
            if data is None:
                return cls()
            own = data.get("providers")
            if own is None:
                own = {}
            if not isinstance(own, dict):
                raise FileMistake(f"providers is {shown(own)}; {PROVIDERS_FORM}")
            providers = {}
            own = {n: caps for n, caps in own.items() if not n.startswith("_")}  # no provider name starts with _
            for name, caps in own.items():
                if not isinstance(caps, dict):
                    raise FileMistake(f"providers.{name} is {shown(caps)}; {PROVIDERS_FORM}")
                providers[name] = {k: _num(caps, k, 0.0, f"providers.{name}.") for k in CAP_KEYS if caps.get(k) is not None}
            # A key that would be ignored is a cap that isn't there: "daily" for "daily_usd" left the default in force.
            unknown = [k for k in data if k not in KEYS and not k.startswith("_")]
            unknown += [f"providers.{n}.{k}" for n, caps in own.items() for k in caps if k not in CAP_KEYS and not k.startswith("_")]
            mistakes = [f"{shown(k)} is written twice" for k in twice]
            if unknown:
                mistakes.append(f"unknown key {', '.join(shown(k) for k in unknown)}; the keys are {', '.join(KEYS)}, "
                                f"with {' and '.join(CAP_KEYS)} under providers.NAME, and one starting with _ is a note")
            if mistakes:
                raise FileMistake("; ".join(mistakes))
            return cls(
                daily_usd=_num(data, "daily_usd", cls.daily_usd),
                monthly_usd=_num(data, "monthly_usd", cls.monthly_usd),
                providers=providers,
                assume_unpriced_usd=_num(data, "assume_unpriced_usd", 0.0, limited=True),
                assume_output_tokens=int(_num(data, "assume_output_tokens", cls.assume_output_tokens, limited=True)),
            )
        except (OSError, ValueError) as err:
            return cls(problem=unusable(p, err))


CAP_KEYS = ("daily_usd", "monthly_usd")
KEYS = (*CAP_KEYS, "providers", "assume_unpriced_usd", "assume_output_tokens")
PROVIDERS_FORM = 'write {"providers": {"NAME": {"daily_usd": 1}}}'


def _num(data: dict, key: str, default: float, where: str = "", limited: bool = False) -> float:
    """The number under `key`. limited: neither negative nor endless, for an amount that is multiplied. A cap may be
    either: 0 or less stops every cloud call, an endless one none."""
    v = data.get(key)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, int) and abs(v) > sys.float_info.max) \
            or math.isnan(v) or (limited and not 0 <= v < math.inf):
        raise FileMistake(f"{where}{key} is {shown(v)}, not {'an amount' if limited else 'a number'}")
    return float(v)


def miscased(caps: BudgetCaps, providers: tuple[str, ...]) -> str | None:
    """Why cloud calls are held for a cap under a provider's name in other capitals ("OpenRouter" for openrouter):
    it would cap nothing. `providers` are the names in config.yaml; empty checks nothing."""
    right = {n.lower(): n for n in providers}
    wrong = [f"providers.{n} caps nothing; calls are recorded under {shown(right[n.strip().lower()])}"
             for n, own in caps.providers.items() if own and n not in providers and n.strip().lower() in right]
    return unusable(DEFAULT_CONFIG_PATH, FileMistake("; ".join(wrong))) if wrong else None


@dataclass
class Reservation:
    id: int
    provider: str | None
    usd: float
    at: float  # when its answer was handed over to be sent; endless while the call is open
    row: int | None = None  # its estimate's row in metrics.db, once written
    unpriced: bool = False  # the estimate rests on a price nobody wrote down (a service tier without one)


class BudgetGuard:
    # An answer that was handed over to be sent, and is not begun this long after, was abandoned: it never reports back,
    # and must not hold the cap forever. Before and after that moment the call is open, however long it takes, and its
    # own code releases the hold at the end, a crash or a client that left included.
    RESERVATION_TTL_S = 900

    def __init__(self, db: MetricsDB, caps: BudgetCaps | None = None):
        self.db = db
        self._fixed = caps  # None = re-read budget.json on every check
        self.providers: tuple[str, ...] = ()  # the names calls are recorded under, set by the app (see miscased)
        # Set by the app: why no cloud call may go yet, whatever the caps say, or None.
        self.hold: Callable[[], str | None] | None = None
        self._pending: dict[int, Reservation] = {}
        self._ids = itertools.count(1)
        self._unread = False  # the last look at what has been spent failed, and the server's log says so

    @property
    def caps(self) -> BudgetCaps:
        return self._fixed or BudgetCaps.load()

    def pending(self, provider: str | None = None) -> float:
        """Estimated cost of calls that started and have not been recorded yet."""
        cutoff = time.monotonic() - self.RESERVATION_TTL_S
        for rid in [rid for rid, r in self._pending.items() if r.at < cutoff]:
            del self._pending[rid]
        return sum(r.usd for r in self._pending.values() if provider is None or r.provider == provider)

    def uncounted(self) -> str | None:
        """Why spend can't be counted right now (metrics.db writes fail), or None. The caps are sums over
        metrics.db, so while calls can't be recorded no cap can hold: cloud calls are refused, never let
        through uncounted. It clears by itself once a write succeeds (a local call, or a refusal's record)."""
        return self._held("written") if getattr(self.db, "write_error", None) else None

    def _held(self, how: str) -> str:
        """The answer to a caller, who may be on another computer: never the store's own error text, which with Postgres
        names the host and the user. That goes to the server's log (a failed write: app.py; a failed read: check)."""
        return (f"{self.db.place_for_callers} can't be {how} (the server's log says why), so spend can't be counted "
                f"against the caps; {self.db.remedy}, and cloud calls resume by themselves")

    def check(self, provider: str | None = None, estimate: float = 0.0, caps: BudgetCaps | None = None) -> str | None:
        """Returns None if a cloud call costing about `estimate` is allowed right now, or a short
        human-readable reason why it's blocked. With `provider`, that provider's own caps (if any)
        are checked too."""
        if self.hold and (reason := self.hold()):
            return reason
        if reason := self.uncounted():
            return reason
        try:
            reason = self._check(provider, estimate, caps)
        except sqlite3.Error as err:  # what has been spent can't be read, so no cap can hold either
            if not self._unread:  # once, not at every request
                print(f"warning: could not read {self.db.place} ({type(err).__name__}: {err}); cloud calls are held until "
                      f"it can be read. To fix it, {self.db.remedy}; nothing needs a restart", file=sys.stderr)
            self._unread = True
            return self._held("read")
        self._unread = False
        return reason

    def _check(self, provider: str | None, estimate: float, caps: BudgetCaps | None) -> str | None:
        caps = caps or self.caps
        if reason := caps.problem or miscased(caps, self.providers):
            return reason
        assume = caps.assume_unpriced_usd
        pending = self.pending()
        # A call under way has its estimate on disk too (MetricsDB.open_call): counted once, as this process's hold.
        mine_open = tuple(r.row for r in self._pending.values() if r.row is not None)
        skip = {"skip": mine_open} if mine_open else {}
        windows = [("daily", caps.daily_usd, self.db.spend_today(**skip) + self.db.unpriced_today(**skip) * assume),
                   ("monthly", caps.monthly_usd, self.db.spend_this_month(**skip) + self.db.unpriced_this_month(**skip) * assume)]
        for label, cap, spent in windows:
            if reason := _over(label, cap, spent, pending, estimate):
                return reason
        own = caps.providers.get(provider or "")
        if own:
            mine = self.pending(provider)
            if "daily_usd" in own:
                spent = (self.db.spend_today(provider=provider, **skip)
                         + self.db.unpriced_today(provider=provider, **skip) * assume)
                if reason := _over(f"{provider} daily", own["daily_usd"], spent, mine, estimate):
                    return reason
            if "monthly_usd" in own:
                spent = (self.db.spend_this_month(provider=provider, **skip)
                         + self.db.unpriced_this_month(provider=provider, **skip) * assume)
                if reason := _over(f"{provider} monthly", own["monthly_usd"], spent, mine, estimate):
                    return reason
        return None

    def reserve(self, provider: str | None, estimate: float,
                caps: BudgetCaps | None = None) -> tuple[Reservation | None, str | None]:
        """Check and hold `estimate` in one step (no await in between, so concurrent requests on
        the event loop see each other's holds). Returns (reservation, None) or (None, reason)."""
        reason = self.check(provider, estimate, caps)
        if reason:
            return None, reason
        r = Reservation(next(self._ids), provider, max(0.0, estimate), math.inf)
        self._pending[r.id] = r
        return r, None

    def hand_over(self, reservation: Reservation | None) -> None:
        """Call when the answer goes to the server to be sent: from now on the hold can expire."""
        if reservation is not None:
            reservation.at = time.monotonic()

    def begin(self, reservation: Reservation | None) -> None:
        """Call when the sending begins: the hold lasts until its release again."""
        if reservation is not None:
            reservation.at = math.inf
            self._pending[reservation.id] = reservation

    def release(self, reservation: Reservation | None) -> None:
        """Call after the real cost is recorded (or the call failed): the hold goes away."""
        if reservation is not None:
            self._pending.pop(reservation.id, None)


def _over(label: str, cap: float, spent: float, pending: float, estimate: float) -> str | None:
    if spent >= cap:
        return f"{label} cap reached (${spent:.4f} >= ${cap:.2f})"
    if spent + pending + estimate > cap:
        return (f"{label} cap would be crossed (${spent:.4f} spent + ${pending:.4f} pending "
                f"+ ${estimate:.4f} this call > ${cap:.2f})")
    return None


# _over's own words, read back by ways_out: change them together.
_HELD = re.compile(r"(?:(?P<provider>.+) )?(?P<period>daily|monthly) cap (?:reached \(\$\S+ >= |would be crossed \(.*\+ "
                   r"\$(?P<call>\S+) this call > )\$(?P<cap>\S+)\)")


def ways_out(reason: str, now: float | None = None) -> list[str]:
    """What the person refused over a cap can do: wait, when that helps, or raise the setting that held the call.
    [] for a reason that is not a cap (it says itself what to do)."""
    held = _HELD.fullmatch(reason)
    if not held:
        return []
    out = []
    cap, call = float(held["cap"]), float(held["call"] or 0)
    if 0 < cap and call <= cap:  # else it doesn't fit under an unused cap either
        t = time.localtime(now)
        first = time.localtime(time.mktime((t.tm_year, t.tm_mon + 1, 1, 0, 0, 0, 0, 0, -1)))
        out.append("wait until midnight, when the daily count starts again" if held["period"] == "daily"
                   else f"wait until {time.strftime('%Y-%m-%d', first)}, when the monthly count starts again")
    elif call > cap > 0:
        out.append("ask for a shorter answer (max_tokens)")
    key = f"providers.{held['provider']}." if held["provider"] else ""
    return [*out, f"raise {key}{held['period']}_usd in {DEFAULT_CONFIG_PATH} (no restart needed)"]
