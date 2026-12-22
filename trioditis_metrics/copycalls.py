# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis migrate --to-postgres`: copy the record in a metrics.db into the Postgres database.

A router that moves to Postgres starts with an empty record: reports begin again and, worse, so does the spend its
caps are held to, so a month's cap could be spent twice. This copies calls, rate limits and plan usage. The file is
opened read-only and stays as it is. Everything arrives in one transaction or not at all, and a second run adds only
rows that aren't there yet, so it can be run after the new router has started, and again after the old one has stopped.
"""

from __future__ import annotations

import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from . import db
from .postgres import COPY_LOCK, DatabaseUrl, stored

BATCH = 500  # rows per INSERT: one round trip each, and well under Postgres's 65,535 values per statement
# Each table with what tells one row from another. `calls` has no key of its own that means the same in both stores
# (each numbers its rows): time, route and model stand in for it, counted, so two equal calls stay two.
KEYS = {"calls": ("ts", "route", "model"), "provider_limits": ("provider", "name"), "plan_usage": ("id",),
        "plan_meter": ("meter", "model", "at"), "plan_files": ("path_fp",)}
TABLES = tuple(KEYS)
NOUNS = {"calls": ("call", "calls"), "provider_limits": ("rate limit", "rate limits"), "plan_usage": ("plan message", "plan messages"),
         "plan_meter": ("plan meter reading", "plan meter readings"), "plan_files": ("transcript mark", "transcript marks")}


def _names(source, table: str) -> list[str]:
    """The table's columns in the file that the store has too: an older file lacks some."""
    own = db.columns(source, table)
    if missing := {"ts", "route", "model", "local", "cost"} - own if table == "calls" else set():
        raise sqlite3.DatabaseError(f"its calls table has no {', '.join(sorted(missing))} column")
    return sorted(own - {"id"} if table == "calls" else own)


def _new_rows(source, target, table: str) -> tuple[list[str], list[tuple]]:
    """Columns, and the file's rows that the database doesn't hold."""
    names = _names(source, table)
    if not names:
        return [], []
    key = KEYS[table]
    # Table and column names come from this module and from the file's own table; no value is in the text.
    have = Counter(tuple(r) for r in target.execute(f"SELECT {', '.join(key)} FROM {table}")) if db.columns(target, table) else Counter()  # noqa: S608
    at = [names.index(k) for k in key]
    rows = []
    for row in source.execute(f"SELECT {', '.join(names)} FROM {table} ORDER BY {'id' if table == 'calls' else 'rowid'}"):  # noqa: S608
        this = tuple(stored(row[i]) for i in at)
        if have[this] > 0:
            have[this] -= 1
        else:
            rows.append(tuple(row))
    return names, rows


def _batches(rows: list[tuple]) -> Iterator[list[tuple]]:
    for i in range(0, len(rows), BATCH):
        yield rows[i:i + BATCH]


def _insert(conn, table: str, names: list[str], rows: list[tuple]) -> None:
    one = f"({', '.join('?' * len(names))})"
    for batch in _batches(rows):
        conn.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES {', '.join([one] * len(batch))}",  # noqa: S608
                     [v for row in batch for v in row])


def _count(n: int, table: str) -> str:
    return f"{n:,} {NOUNS[table][n != 1]}"


def _summary(found: dict[str, tuple[list[str], list[tuple]]]) -> str:
    parts = []
    for table, (names, rows) in found.items():
        if not rows:
            continue
        text = _count(len(rows), table)
        if table == "calls":
            local, cost = names.index("local"), names.index("cost")
            text += f" (${sum(r[cost] or 0 for r in rows if not r[local]):.2f} of cloud spend)"
        parts.append(text)
    return ", ".join(parts)


def copy(source: Path, url: DatabaseUrl, dry_run: bool = False) -> str:
    """Copy, or only count with dry_run; the summary, "" when there is nothing new. sqlite3.Error: nothing was written."""
    src = db.open_readonly(source)
    try:
        src.execute("BEGIN")  # one moment of the file, even while a router goes on writing to it
        if not db.columns(src, "calls"):
            raise sqlite3.DatabaseError("it holds no call record")
        if dry_run:
            target = db.open_readonly(url)
            try:
                return _summary({t: _new_rows(src, target, t) for t in TABLES})
            finally:
                target.close()
        store = db.MetricsDB(url, patient=True)
        try:
            with store.conn as target:
                target.execute("SELECT pg_advisory_xact_lock(?)", (COPY_LOCK,))  # two copies at once would each add every row
                found = {t: _new_rows(src, target, t) for t in TABLES}
                for table, (names, rows) in found.items():
                    _insert(target, table, names, rows)
            return _summary(found)
        finally:
            store.close()
    finally:
        src.close()


def run(file: str | None, dry_run: bool) -> int:
    """The command. 0: copied, or nothing new; 1: refused or failed, and nothing was written."""
    source = Path(file) if file else db.DEFAULT_PATH
    try:
        url = db.default_store()
        if not isinstance(url, DatabaseUrl):
            print("nothing copied: TRIODITIS_DATABASE_URL isn't set. Put the database's address in .env or the environment "
                  "first (docs/deployment.md, Postgres)", file=sys.stderr)
            return 1
    except sqlite3.Error as err:
        print(f"nothing copied: {err}", file=sys.stderr)
        return 1
    if not source.is_file():
        print(f"nothing copied: there is no file {source}", file=sys.stderr)
        return 1
    try:
        summary = copy(source, url, dry_run)
    except sqlite3.Error as err:
        print(f"nothing copied from {source}: {err}", file=sys.stderr)
        return 1
    if not summary:
        print(f"nothing to copy: {url} has everything {source} holds")
    elif dry_run:
        print(f"would copy {summary} from {source} to {url}; the file stays as it is\nnothing written (dry run)")
    else:
        print(f"copied {summary} from {source} to {url}; the file is unchanged")
    return 0
