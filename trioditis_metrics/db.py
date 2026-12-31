# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Call history for Trioditis, in SQLite or (optional) Postgres.

Replaces the plain decisions.jsonl log with a queryable store, so Trioditis
can answer "how much have I spent today / this month" before making a cloud
call, and so other tools (dashboards such as Lunete) can query
history without re-parsing a growing log file.

Stdlib only (sqlite3) by default. With TRIODITIS_DATABASE_URL set, the same tables live on a
Postgres server instead (postgres.py, an optional extra), so several routers share one record.

Usage inside Trioditis, once per process:

    from trioditis_metrics import MetricsDB
    db = MetricsDB()  # defaults to metrics.db in the data folder (home.py)

After each request completes (Trioditis already builds a dict with this
shape to write to decisions.jsonl -- pass that same object straight in):

    db.record({
        "route": "code", "model": "claude-sonnet", "local": False,
        "status": 200, "latency_ms": 2200,
        "usage": {"prompt_tokens": 1200, "completion_tokens": 300},
        "cost": 0.0123, "sensitive": [], "failed_attempts": [],
    })

Before dispatching a cloud call, ask the budget guard (guard.py) whether
it's allowed -- see that module for the other half of Phase 1.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

from .home import data_home
from .postgres import SCHEMA_LOCK, DatabaseUrl
from .postgres import Connection as PostgresConnection
from .postgres import schema as postgres_schema

DEFAULT_PATH = data_home() / "metrics.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    route       TEXT NOT NULL,
    model       TEXT NOT NULL,
    local       INTEGER NOT NULL,
    status      INTEGER,
    latency_ms  INTEGER,
    tokens_in   INTEGER,
    tokens_out  INTEGER,
    cost        REAL,
    fallbacks   INTEGER NOT NULL DEFAULT 0,
    sensitive   TEXT NOT NULL DEFAULT '[]',
    provider    TEXT,
    unpriced    INTEGER NOT NULL DEFAULT 0,  -- a cloud call with usage but no price in prices.json
    estimated   INTEGER NOT NULL DEFAULT 0   -- cost is Trioditis's estimate, not worked out from reported usage
);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS idx_calls_route ON calls(route);
CREATE TABLE IF NOT EXISTS provider_limits (
    provider    TEXT NOT NULL,
    name        TEXT NOT NULL,      -- requests | tokens | input_tokens | output_tokens | ...
    lim         INTEGER,
    remaining   INTEGER,
    reset_at    REAL,               -- epoch seconds, when the limit is fully replenished
    seen        REAL NOT NULL,
    PRIMARY KEY (provider, name)
);
-- Plan usage (0.6): what a subscription's chats and agents used, kept apart from `calls` so spend
-- and caps never count it. Counts, model names and hashes only: never any text (see plan.py).
CREATE TABLE IF NOT EXISTS plan_usage (
    id              TEXT PRIMARY KEY,   -- salted hash or the exporting tool's own event id
    at              REAL NOT NULL,
    source          TEXT NOT NULL,      -- claude-code | the exporting tool's name | ...
    person          TEXT,
    service         TEXT,
    model           TEXT NOT NULL,
    effort          TEXT,
    task            TEXT,
    tokens_in       INTEGER,            -- uncached prompt tokens
    tokens_out      INTEGER,
    cache_read      INTEGER,
    cache_write     INTEGER,
    tokens_measured INTEGER NOT NULL DEFAULT 0,  -- 1: real counts; 0: the tool's estimate
    speed           TEXT,
    agent           INTEGER,            -- 1: a subagent's message
    thread_turns    INTEGER,
    thread_tokens   INTEGER,
    thread_fp       TEXT,
    suggested       TEXT,
    followed        INTEGER,
    regenerated     INTEGER,
    asked_again     INTEGER,
    vote            INTEGER
);
CREATE INDEX IF NOT EXISTS idx_plan_usage_at ON plan_usage(at);
CREATE TABLE IF NOT EXISTS plan_meter (
    meter       TEXT NOT NULL,          -- session | weekly_all | weekly_scoped | ...
    model       TEXT NOT NULL DEFAULT '',
    at          REAL NOT NULL,
    percent     REAL NOT NULL,
    resets_at   REAL,
    PRIMARY KEY (meter, model, at)
);
CREATE TABLE IF NOT EXISTS plan_files (
    path_fp     TEXT PRIMARY KEY,       -- salted hash of a transcript's path, never the path
    size        INTEGER NOT NULL,
    mtime       REAL NOT NULL
);
"""
# Added after 0.2: older databases get them on open.
MIGRATIONS = ["ALTER TABLE calls ADD COLUMN provider TEXT",
              "ALTER TABLE calls ADD COLUMN unpriced INTEGER NOT NULL DEFAULT 0",
              "ALTER TABLE calls ADD COLUMN session_fp TEXT",   # 0.4: hash of X-Session-Id / user, never the id
              "ALTER TABLE calls ADD COLUMN client TEXT",       # 0.4: the calling tool's name (X-Trioditis-Client, User-Agent)
              "ALTER TABLE calls ADD COLUMN finish_reason TEXT",  # 0.6: stop | length | tool_calls | ... as the provider said
              "ALTER TABLE calls ADD COLUMN error TEXT",          # 0.6: why no model answered (rate_limited, budget_exceeded, ...)
              "ALTER TABLE calls ADD COLUMN prompt_fp TEXT",      # 0.6: hash of the conversation, to spot a repeated request
              "ALTER TABLE calls ADD COLUMN cached_tokens INTEGER",  # 0.6: prompt tokens read from the provider's cache, if reported
              "ALTER TABLE calls ADD COLUMN failed_tries TEXT",      # models asked in vain before the answer, and why: [["big", "503"], ...]
              "ALTER TABLE calls ADD COLUMN estimated INTEGER NOT NULL DEFAULT 0"]

# The columns record() writes, in the order _values() gives them.
COLUMNS = ("ts", "route", "model", "local", "status", "latency_ms", "tokens_in", "tokens_out", "cost", "fallbacks",
           "sensitive", "provider", "unpriced", "session_fp", "client", "finish_reason", "error", "prompt_fp",
           "cached_tokens", "failed_tries", "estimated")

# The status of a cloud call that was sent and has no outcome yet (HTTP's "processing": neither an error nor a number
# that readers can't compare). A row that keeps it belongs to a call that was cut off: its estimate stays.
OPEN = 102

# A successful call followed this soon (from its end to the next one's start) by the same conversation from the same session and tool
# counts as "retried": the caller asked again, so the first answer probably didn't serve.
RETRY_WINDOW_S = 120

# Cloud calls kept in memory while the store can't be written. Routed ones are held meanwhile, so only those under way
# add up; the Claude Code passthrough is never held, and a long outage must not fill the memory.
MISSED_MAX = 1000
MISSED_S = 1.0  # how long one record() stores them for: every other request waits meanwhile

# What `usage()` can group by; a column an older database lacks reads as NULL.
GROUPS = {
    "model": "model",
    "route": "route",
    "provider": "provider",
    "client": "client",
    "session": "session_fp",
    "day": "date(ts, 'unixepoch', 'localtime')",   # Postgres: see day_key()
}


def default_store() -> Path | DatabaseUrl:
    """Where calls are recorded: the Postgres database TRIODITIS_DATABASE_URL names, else metrics.db in the data folder."""
    url = (os.environ.get("TRIODITIS_DATABASE_URL") or "").strip()
    return DatabaseUrl(url) if url else DEFAULT_PATH


def _locate(target: Path | DatabaseUrl | None) -> Path | DatabaseUrl:
    return default_store() if target is None else target


class MetricsDB:
    """One connection per process. Safe for a single writer (Trioditis's
    request handler) plus any number of read-only reporting queries run
    from elsewhere (a CLI report, a dashboard). On Postgres, several routers
    may write at once."""

    def __init__(self, path: Path | DatabaseUrl | None = None, patient: bool = False):
        # patient: Postgres queries may take a report's time; never on the router's event loop.
        self.path = _locate(path)
        # Why the last record() failed, or None once one succeeds: calls aren't counted meanwhile, so the
        # spending caps (BudgetGuard) can't hold and cloud calls are refused until a write works again.
        self.write_error: str | None = None
        self._missed: list[tuple[dict, float]] = []  # cloud calls whose record failed, for the next write that works
        self._last_ts = 0.0  # the newest time _now() gave
        self._dropped = False  # MISSED_MAX was reached: said once, until they are stored
        if isinstance(self.path, DatabaseUrl):
            self.journal = None
            self._conn = PostgresConnection(self.path, patient=patient)
            try:
                with self._conn:
                    self._conn.execute("SELECT pg_advisory_xact_lock(?)", (SCHEMA_LOCK,))
                    self._conn.execute(postgres_schema(SCHEMA))
                    self._add_missing_columns()
            except sqlite3.Error:
                self._conn.close()
                raise
            return
        if not self.path.parent.is_dir():
            self.path.parent.mkdir(mode=0o700, parents=True)  # the data folder (parents keep the default mode)
        # Created owner-only before SQLite opens it, so the file is never readable by others, not even briefly.
        _make_private(self.path)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.journal = _fast_commits(self._conn)
        with self._conn:
            self._conn.executescript(SCHEMA)
            self._add_missing_columns()
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    def _add_missing_columns(self) -> None:
        def missing():
            have = columns(self._conn, "calls")
            return [stmt for stmt in MIGRATIONS if stmt.split("ADD COLUMN ")[1].split()[0] not in have]
        if todo := missing():
            if not on_postgres(self._conn):  # there the caller holds SCHEMA_LOCK
                # One process at a time, and a second look: another one may have added them just now.
                self._conn.execute("BEGIN IMMEDIATE")
                todo = missing()
            for stmt in todo:
                self._conn.execute(postgres_schema(stmt) if on_postgres(self._conn) else stmt)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_session ON calls(session_fp)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_prompt ON calls(prompt_fp)")

    @property
    def conn(self) -> sqlite3.Connection | PostgresConnection:
        return self._conn

    @property
    def place(self) -> str:
        """The store in words, for the terminal and the server's log: names the Postgres server, never the password."""
        return str(self.path) if isinstance(self.path, DatabaseUrl) else f"{Path(self.path).name} in {Path(self.path).parent}"

    @property
    def place_for_callers(self) -> str:
        """The store in words, for an answer to a request: a caller doesn't learn where the Postgres server is."""
        return "the call record in Postgres" if isinstance(self.path, DatabaseUrl) else self.place

    @property
    def remedy(self) -> str:
        """What to do when it can't be used."""
        if isinstance(self.path, DatabaseUrl):
            return "check that the Postgres server runs and that TRIODITIS_DATABASE_URL still fits it"
        return "free disk space or make that folder writable"

    def _now(self) -> float:
        """The time, never the same twice: before Python 3.13 Windows' clock moves in steps of 16 ms, and
        _store_missed() takes a call with the time and model of a stored one for that one."""
        now = time.time()
        if now <= self._last_ts < now + 0.1:
            now = self._last_ts + 1e-6
        self._last_ts = now
        return now

    def open_call(self, decision: dict, ts: float | None = None) -> int:
        """Store the estimate of a cloud call that is about to be sent and return its row, which record(row=...)
        settles and drop() removes. A row nobody settles stays, so a call whose process stopped is still counted.
        Raises sqlite3.Error, and then the call must not be sent."""
        try:
            self._store_missed()
            rowid = self._insert({**decision, "status": OPEN}, self._now() if ts is None else ts)
        except sqlite3.Error as err:
            self.write_error = f"{type(err).__name__}: {err}"
            raise
        self._written()
        return rowid

    def record(self, decision: dict, ts: float | None = None, row: int | None = None) -> int:
        """Store one completed call, in the row open_call() gave when `row` is set. `ts` defaults to now; pass it
        explicitly only for backfilling or tests. A cloud call that can't be stored is kept in memory and stored
        before the next one that can: its money is spent, so the caps must see it."""
        ts = self._now() if ts is None else ts
        try:
            self._store_missed()
            rowid = self._insert(decision, ts) if row is None else self._settle(row, decision, ts)
        except sqlite3.Error as err:
            self.write_error = f"{type(err).__name__}: {err}"
            if not decision.get("local") and (row is not None or decision.get("cost") or decision.get("unpriced")):
                self._miss(_storable(decision), ts, row)
            raise
        self._written()
        return rowid

    def drop(self, row: int) -> None:
        """Remove the row of a call that surely did no work at the provider."""
        try:
            self._delete(row)
        except sqlite3.Error as err:
            self.write_error = f"{type(err).__name__}: {err}"
            self._miss(None, time.time(), row)
            raise
        self._written()

    def _written(self) -> None:
        # Until the last one is in, the caps would see too little spend: cloud calls stay held.
        self.write_error = f"{len(self._missed)} earlier calls are still to be stored" if self._missed else None
        self._dropped = self._dropped and bool(self._missed)

    def _miss(self, decision: dict | None, ts: float, row: int | None) -> None:
        if len(self._missed) < MISSED_MAX:
            self._missed.append((decision, ts, row))
        elif not self._dropped:
            self._dropped = True
            print(f"warning: {MISSED_MAX:,} cloud calls wait to be stored in {self.place}, and no more are kept: what "
                  f"further ones cost will be missing from the spending caps and `trioditis usage`", file=sys.stderr)

    def _store_missed(self) -> None:
        until = time.monotonic() + MISSED_S
        while self._missed:
            decision, ts, *kept = self._missed[0]
            row = kept[0] if kept else None
            if decision is None:
                self._delete(row)
            elif row is not None:
                self._settle(row, decision, ts)
            # The failed write may have arrived after all, when the connection dropped before the answer to it.
            elif not self._conn.execute("SELECT 1 FROM calls WHERE ts = ? AND model = ?",
                                        (ts, str(decision.get("model") or "none")[:60])).fetchone():
                self._insert(decision, ts)
            del self._missed[0]
            if time.monotonic() >= until:
                return

    def _delete(self, row: int) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM calls WHERE id = ?", (row,))

    def _settle(self, row: int, decision: dict, ts: float) -> int:
        with self._conn:
            sets = ", ".join(f"{c} = ?" for c in COLUMNS)
            cur = self._conn.execute(f"UPDATE calls SET {sets} WHERE id = ?",  # noqa: S608 (fixed column names)
                                     (*_values(decision, ts), row))
            found = cur.rowcount
        return row if found else self._insert(decision, ts)  # the row was taken away meanwhile: the cost still counts

    def _insert(self, decision: dict, ts: float) -> int:
        with self._conn:
            cur = self._conn.execute(
                f"INSERT INTO calls ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})"  # noqa: S608
                + (" RETURNING id" if on_postgres(self._conn) else ""),
                _values(decision, ts),
            )
            return cur.fetchone()[0] if on_postgres(self._conn) else cur.lastrowid

    def spend_since(self, since_ts: float, provider: str | None = None, skip: tuple[int, ...] = ()) -> float:
        """`skip`: rows of calls under way, which the guard counts as holds instead."""
        where, args = _counted(since_ts, provider, skip)
        sql = f"SELECT COALESCE(SUM(cost), 0) AS s FROM calls WHERE {where}"  # noqa: S608 (fixed text)
        return float(self._conn.execute(sql, args).fetchone()["s"])

    def unpriced_since(self, since_ts: float, provider: str | None = None, skip: tuple[int, ...] = ()) -> int:
        """Cloud calls that answered but had no price: the caps can't see their cost."""
        where, args = _counted(since_ts, provider, skip)
        sql = f"SELECT COUNT(*) AS n FROM calls WHERE {where} AND unpriced = 1"  # noqa: S608 (fixed text)
        return int(self._conn.execute(sql, args).fetchone()["n"])

    def unpriced_today(self, now: float | None = None, provider: str | None = None, skip: tuple[int, ...] = ()) -> int:
        return self.unpriced_since(_start_of_day(now), provider, skip)

    def unpriced_this_month(self, now: float | None = None, provider: str | None = None,
                            skip: tuple[int, ...] = ()) -> int:
        return self.unpriced_since(_start_of_month(now), provider, skip)

    def spend_today(self, now: float | None = None, provider: str | None = None, skip: tuple[int, ...] = ()) -> float:
        return self.spend_since(_start_of_day(now), provider, skip)

    def spend_this_month(self, now: float | None = None, provider: str | None = None,
                         skip: tuple[int, ...] = ()) -> float:
        return self.spend_since(_start_of_month(now), provider, skip)

    def record_limits(self, provider: str, limits: dict[str, dict], seen: float | None = None) -> None:
        """Keep the latest rate-limit snapshot a provider sent back: {name: {limit, remaining, reset_at}}."""
        seen = seen if seen is not None else time.time()
        with self._conn:
            # One order for every router: two that lock the same rows in different orders deadlock on Postgres.
            for name, v in sorted(limits.items()):
                self._conn.execute(
                    "INSERT INTO provider_limits (provider, name, lim, remaining, reset_at, seen) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(provider, name) DO UPDATE SET lim=excluded.lim, remaining=excluded.remaining, "
                    "reset_at=excluded.reset_at, seen=excluded.seen",
                    (provider[:40], name[:40], v.get("limit"), v.get("remaining"), v.get("reset_at"), seen),
                )

    def latency_p50(self, model: str, since: float) -> int | None:
        return latency_p50(self._conn, model, since)

    def usage(self, since: float, until: float | None = None, by: str = "model",
              session_fp: str | list[str] | None = None) -> list[dict]:
        return usage(self._conn, since, until, by, session_fp)

    def limits(self) -> list[dict]:
        return [dict(r) for r in self._conn.execute("SELECT * FROM provider_limits ORDER BY provider, name")]

    def recent(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM calls ORDER BY ts DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self._conn.close()


def _counted(since_ts: float, provider: str | None, skip: tuple[int, ...]) -> tuple[str, tuple]:
    where, args = "ts >= ? AND local = 0", (since_ts,)
    if provider:
        where, args = where + " AND provider = ?", (*args, provider)
    if skip:
        where, args = f"{where} AND id NOT IN ({', '.join('?' * len(skip))})", (*args, *skip)
    return where, args


def _make_private(path: Path) -> None:
    """An owner-only file for SQLite to open: a new one, or the one there with looser rights taken away, its write-ahead
    log's too (SQLite gives a new log the mode the database has at that moment, and the newest calls are in it).
    A file that is there is never opened here: closing it would drop the locks this process holds on it through
    another connection, and another program could then remove the log under a running router."""
    real = os.path.realpath(path)  # O_EXCL refuses a link, also one whose file is gone
    try:
        os.close(os.open(real, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        return
    except FileExistsError:
        pass
    except PermissionError:  # what Windows says of a folder that is there
        if not os.path.isdir(real):
            raise
    if os.path.isdir(real):  # Docker makes one for a bind mount of a file that isn't there
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
    if not os.access(real, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    if os.name == "posix":
        for name in (real, real + "-wal", real + "-shm"):
            with contextlib.suppress(OSError):  # no log yet, or another user's file
                if stat.S_IMODE(os.stat(name).st_mode) != 0o600:
                    os.chmod(name, 0o600)


def _values(decision: dict, ts: float) -> tuple:
    """One call as the values of COLUMNS."""
    usage = decision.get("usage") or {}
    return (
        ts,
        str(decision.get("route") or "?")[:40],
        str(decision.get("model") or "none")[:60],
        1 if decision.get("local") else 0,
        decision.get("status"),
        decision.get("latency_ms"),
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        decision.get("cost"),
        len(decision.get("failed_attempts") or []),
        json.dumps([str(s)[:30] for s in (decision.get("sensitive") or [])][:10]),
        str(decision["provider"])[:40] if decision.get("provider") else None,
        1 if decision.get("unpriced") else 0,
        str(decision["session_fp"])[:32] if decision.get("session_fp") else None,
        str(decision["client"])[:40] if decision.get("client") else None,
        str(decision["finish_reason"])[:20] if decision.get("finish_reason") else None,
        str(decision["error"])[:40] if decision.get("error") else None,
        str(decision["prompt_fp"])[:32] if decision.get("prompt_fp") else None,
        usage["cached_tokens"] if isinstance(usage.get("cached_tokens"), int) else None,
        _tries(decision.get("failed_attempts")),
        1 if decision.get("estimated") else 0,
    )


def _storable(decision: dict) -> dict:
    """The call without what no database column holds, a number too large or half an emoji: such a row would fail each
    time, and with it every later record, and keep cloud calls held. And without the conversation (`log_prompts`), which
    is in no column and shouldn't stay in memory."""
    def fits(v):
        return not isinstance(v, int) or abs(v) < 2**63
    usage = {k: v for k, v in (decision.get("usage") or {}).items() if fits(v)}
    kept = {k: v.encode("utf-8", "replace").decode() if isinstance(v, str) else v for k, v in decision.items()
            if fits(v) and k != "prompt"}
    return kept | {"usage": usage}


def _tries(attempts: list | None) -> str | None:
    """The failed attempts in which a model was asked, as [[model, status or error], ...], or None. Left out: a model
    held by a cap, and those after the one that used up the request's total time."""
    tries: list[list[str]] = []
    timed_out = False
    for a in attempts or []:
        a = a if isinstance(a, dict) else {"model": a}  # another tool may pass only the names
        why = str(a.get("status") or a.get("error") or "reason not recorded")
        if why != "budget_blocked" and not (timed_out and why == "total_timeout"):
            tries.append([str(a.get("model") or "?")[:60], why[:40]])
        timed_out = timed_out or why == "total_timeout"
    return json.dumps(tries[:20]) if tries else None


def _fast_commits(conn: sqlite3.Connection) -> str:
    """Write-ahead log with synchronous=NORMAL: record() runs on the router's event loop once per call, and a
    fully synced commit in the default rollback journal waited 20-40 ms on disk under load, holding up every
    other request meanwhile (idle on one ext4 laptop: about 1.1 ms per commit before, 0.03 ms with this). A crash of the process
    loses nothing; a power cut can lose the last few calls, never the file. Readers keep working, read-only
    ones too (Lunete, `trioditis usage`), and see each call as soon as it's committed. Where the file system
    can't hold a write-ahead log (some network mounts), SQLite keeps the old journal, still fully synced.
    Returns the journal mode in use."""
    try:
        mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
    except sqlite3.OperationalError:  # locked by another writer right now: keep what the file has
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if mode == "wal":
        conn.execute("PRAGMA synchronous=NORMAL")  # never corrupts in WAL mode; a rollback journal keeps FULL
    return mode


def open_readonly(path: Path | DatabaseUrl | None = None) -> sqlite3.Connection | PostgresConnection:
    """For reports: never creates, migrates or locks the database Trioditis writes."""
    path = _locate(path)
    if isinstance(path, DatabaseUrl):
        return PostgresConnection(path, readonly=True)
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


def unreadable(path: Path | DatabaseUrl, err: sqlite3.Error) -> str | None:
    """Why a report can't read the call record and what to do, in one line, or None when there is no record yet (no such
    file). A record that is there and can't be read must never look like one with no calls."""
    if isinstance(path, DatabaseUrl):
        return str(err)
    try:
        os.stat(path)
        allowed = os.access(path, os.R_OK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:  # a folder above it is closed to us
        allowed = False
    code = (getattr(err, "sqlite_errorcode", None) or 0) & 0xFF
    if not allowed:
        do = "you have no permission to read it; run this as the user Trioditis runs as"
    elif code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        do = "another program is using it; try again in a moment"
    elif code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        do = ("it is damaged or not a Trioditis database; keep a copy, and put a back-up in its place (the spending "
              "caps count the calls in it, so don't only delete it)")
    elif code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY) and not os.access(Path(path).parent, os.W_OK):
        do = ("SQLite needs to write beside it and its folder is read-only; copy it, with its -wal file if there is one, "
              "to a folder of yours and name the copy with --db")
    else:
        do = "check that it is a file on a disk that works"
    return f"cannot read the metrics database {path}: {err}; {do}"


def on_postgres(conn) -> bool:
    return getattr(conn, "postgres", False)


def columns(conn, table: str) -> set[str]:
    """The table's column names; empty when there is no such table."""
    if on_postgres(conn):
        return {r[0] for r in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(?) "
                                           "AND attnum > 0 AND NOT attisdropped", (table,))}
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def day_key(conn, table: str, column: str, since: float) -> str:
    """SQL for the local day (YYYY-MM-DD) of a time column. The server's clock may be in another time zone, and
    this computer's zone has no name Postgres is sure to know, so there the local midnights come from here."""
    if not on_postgres(conn):
        return f"date({column}, 'unixepoch', 'localtime')"
    midnights: dict[int, str] = {}
    # Fixed names from the callers in this package; the one value is a bound parameter.
    for (utc_day,) in conn.execute(f"SELECT DISTINCT floor({column} / 86400) FROM {table} WHERE {column} >= ?", (since,)):  # noqa: S608
        for edge in (utc_day * 86400, utc_day * 86400 + 86399):
            try:
                start = _start_of_day(edge)
                midnights[int(start)] = time.strftime("%Y-%m-%d", time.localtime(start))
            except (OverflowError, ValueError, OSError):  # a time no calendar holds: it stays in the last day before it
                continue
    if not midnights:
        return "NULL::text"
    days = sorted(midnights.items())
    names, starts = ", ".join(f"'{d}'" for _, d in days), ", ".join(str(t) for t, _ in days)
    return f"(ARRAY[{names}])[width_bucket({column}, ARRAY[{starts}]::float8[])]"


def latency_p50(conn: sqlite3.Connection, model: str, since: float, sample: int = 200) -> int | None:
    """Median latency (ms) of the model's most recent successful calls since `since`, or None."""
    rows = [r[0] for r in conn.execute(
        "SELECT latency_ms FROM calls WHERE model = ? AND ts >= ? AND status < 400 AND latency_ms IS NOT NULL "
        "ORDER BY ts DESC LIMIT ?", (model, since, sample))]
    from .stats import quantile
    return round(quantile(rows, 0.5)) if rows else None


def usage(conn: sqlite3.Connection, since: float, until: float | None = None, by: str = "model",
          session_fp: str | list[str] | None = None) -> list[dict]:
    """Calls, errors, tokens and cost per group between `since` and `until` (epoch seconds),
    only of the session(s) `session_fp` names when given (a list: rows with any of them),
    most expensive first, with the counts behind the outcome rates: answers cut off at the
    length limit (of those that reported a finish reason), answers asked again within
    RETRY_WINDOW_S (of those recorded with a prompt fingerprint), and prompt tokens read from cache (of those whose provider reports it).
    Works on databases from before 0.4 and 0.6 (the missing columns count as unknown)."""
    if by not in GROUPS:
        raise ValueError(f"cannot group by {by!r}; choose from {', '.join(GROUPS)}")
    have = columns(conn, "calls")
    key = day_key(conn, "calls", "ts", since) if by == "day" else GROUPS[by]
    same = "IS NOT DISTINCT FROM" if on_postgres(conn) else "IS"  # equal, or both unknown
    if key in ("provider", "client", "session_fp") and key not in have:
        key = "NULL"
    where, args = "ts >= ?", [since]
    if until is not None:
        where += " AND ts < ?"
        args.append(until)
    if session_fp is not None:
        if "session_fp" not in have:
            return []
        fps = [session_fp] if isinstance(session_fp, str) else list(session_fp)
        if not fps:
            return []
        where += f" AND session_fp IN ({', '.join('?' * len(fps))})"
        args.extend(fps)
    unpriced = "SUM(unpriced)" if "unpriced" in have else "0"
    finished, truncated, fingerprinted, retried, cached, cache_base = "0", "0", "0", "0", "0", "0"
    if "finish_reason" in have:
        finished = "SUM(CASE WHEN finish_reason IS NOT NULL THEN 1 ELSE 0 END)"
        truncated = "SUM(CASE WHEN finish_reason = 'length' THEN 1 ELSE 0 END)"
    if "prompt_fp" in have:
        fingerprinted = "SUM(CASE WHEN status < 400 AND prompt_fp IS NOT NULL THEN 1 ELSE 0 END)"
        retried = ("SUM(CASE WHEN c.status < 400 AND c.prompt_fp IS NOT NULL AND EXISTS (SELECT 1 FROM calls n "  # noqa: S608 (fixed text)
                   # A row's time is when its answer ended, so its own duration comes off: what counts is when it was asked,
                   # and a call asked before this one was is not this one asked again.
                   "WHERE n.prompt_fp = c.prompt_fp AND n.ts > c.ts AND n.ts - COALESCE(n.latency_ms, 0) / 1000.0 <= c.ts + ? "
                   "AND n.ts - COALESCE(n.latency_ms, 0) / 1000.0 > c.ts - COALESCE(c.latency_ms, 0) / 1000.0 "
                   f"AND n.session_fp {same} c.session_fp AND n.client {same} c.client) THEN 1 ELSE 0 END)")
        args.insert(0, RETRY_WINDOW_S)  # its placeholder comes before the WHERE clause's
    if "cached_tokens" in have:
        cached = "COALESCE(SUM(cached_tokens), 0)"
        cache_base = "COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL THEN tokens_in END), 0)"
    cost = "ROUND(COALESCE(SUM(cost), 0)::numeric, 6)::float8" if on_postgres(conn) else "ROUND(COALESCE(SUM(cost), 0), 6)"
    guessed = "0"
    if "estimated" in have:
        guessed = "COALESCE(SUM(CASE WHEN estimated = 1 THEN cost END), 0)"
        guessed = f"ROUND(({guessed})::numeric, 6)::float8" if on_postgres(conn) else f"ROUND({guessed}, 6)"
    # The column comes from GROUPS and the filters are fixed text; every value is a bound parameter.
    rows = conn.execute(
        f"SELECT {key} AS key, COUNT(*) AS calls, "  # noqa: S608
        "SUM(CASE WHEN status IS NULL OR status >= 400 THEN 1 ELSE 0 END) AS errors, "
        "COALESCE(SUM(tokens_in), 0) AS tokens_in, COALESCE(SUM(tokens_out), 0) AS tokens_out, "
        f"{cost} AS cost, {guessed} AS estimated_cost, {unpriced} AS unpriced, SUM(fallbacks) AS fallbacks, "
        "SUM(local) AS local_calls, MIN(ts) AS first_ts, MAX(ts) AS last_ts, "
        f"{finished} AS finished, {truncated} AS truncated, {fingerprinted} AS fingerprinted, {retried} AS retried, "
        f"{cached} AS cached_tokens, {cache_base} AS cache_base_tokens "
        f"FROM calls c WHERE {where} GROUP BY 1 ORDER BY cost DESC, calls DESC, key{' NULLS FIRST' if on_postgres(conn) else ''}",
        args,
    ).fetchall()
    return [dict(r) for r in rows]


def outcome_rates(row: dict) -> dict:
    """Outcome rates of one `usage()` row. Calls are the trials, so errors, cut-off and retried
    answers get a 95% interval; cache hits are a token ratio (one call's tokens aren't
    independent trials), so they get none. A rate with no data is None, never zero."""
    from .stats import wilson

    def rate(k, n):
        ci = wilson(k, n)
        return {"value": k / n if n else None, "lo": ci[0] if ci else None, "hi": ci[1] if ci else None,
                "k": k, "n": n}
    base = row["cache_base_tokens"]
    return {"error": rate(row["errors"], row["calls"]), "truncated": rate(row["truncated"], row["finished"]),
            "retried": rate(row["retried"], row["fingerprinted"]),
            "cache_hit": {"value": row["cached_tokens"] / base if base else None, "tokens": base}}


def failed_tries(conn: sqlite3.Connection, since: float, until: float | None = None,
                 session_fp: list[str] | None = None) -> dict[str, dict]:
    """Per model, how often it was asked and gave no answer, and why: {model: {"tries": n, "why": {"503": n}}}, most
    first. `usage` counts a call under the model that answered, so a model that always fails is only here."""
    if "failed_tries" not in columns(conn, "calls"):  # recorded before the names were kept
        return {}
    where, args = "failed_tries IS NOT NULL AND ts >= ?", [since]
    if until is not None:
        where += " AND ts < ?"
        args.append(until)
    if session_fp is not None:
        where += f" AND session_fp IN ({', '.join('?' * len(session_fp))})"
        args.extend(session_fp)
    out: dict[str, dict] = {}
    for (tries,) in conn.execute(f"SELECT failed_tries FROM calls WHERE {where}", args):  # noqa: S608 (fixed text)
        for model, why in json.loads(tries):
            m = out.setdefault(model, {"tries": 0, "why": {}})
            m["tries"] += 1
            m["why"][why] = m["why"].get(why, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1]["tries"], kv[0])))


def failed_tries_line(tries: dict[str, dict]) -> str:
    """In words, for a report's text."""
    def why(m):
        return ", ".join(w if len(m["why"]) == 1 else f"{w}: {n:,}" for w, n in sorted(m["why"].items(), key=lambda kv: (-kv[1], kv[0])))
    return "; ".join(f"{name} {m['tries']:,} ({why(m)})" for name, m in tries.items())


def daily_outcomes(conn: sqlite3.Connection, since: float, until: float | None = None) -> list[dict]:
    """Calls and errors per model and local day, oldest first: the series a refit charts."""
    where, args = "ts >= ?", [since]
    if until is not None:
        where += " AND ts < ?"
        args.append(until)
    return [dict(r) for r in conn.execute(
        f"SELECT model, {day_key(conn, 'calls', 'ts', since)} AS day, COUNT(*) AS calls, "  # noqa: S608
        "SUM(CASE WHEN status IS NULL OR status >= 400 THEN 1 ELSE 0 END) AS errors "
        f"FROM calls WHERE {where} GROUP BY model, day ORDER BY model, day", args)]


def latencies(conn: sqlite3.Connection, since: float, until: float | None = None) -> dict[str, list[int]]:
    """Latency (ms) of every successful call per model in the window."""
    where, args = "ts >= ? AND status < 400 AND latency_ms IS NOT NULL", [since]
    if until is not None:
        where += " AND ts < ?"
        args.append(until)
    out: dict[str, list[int]] = {}
    for model, ms in conn.execute(f"SELECT model, latency_ms FROM calls WHERE {where}", args):  # noqa: S608
        out.setdefault(model, []).append(ms)
    return out


def _start_of_day(now: float | None = None) -> float:
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def _start_of_month(now: float | None = None) -> float:
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1))
