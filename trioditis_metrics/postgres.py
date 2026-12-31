# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The metrics store on Postgres, for more than one Trioditis at a time (TRIODITIS_DATABASE_URL).

Several routers can't safely share one SQLite file (each container has its own disk, and SQLite's
write-ahead log doesn't work over a network one), so the shared store is a database server. SQLite
stays the default. The driver, psycopg, is an optional extra: pip install 'trioditis[postgres]'.

`Connection` answers the few calls db.py and plan.py make on a sqlite3 connection (execute with `?`
placeholders, rows by name or position, `with` for a transaction), so every query is written once.
Its errors are sqlite3.Error subclasses: what already handles a failing metrics.db handles this too.
"""

from __future__ import annotations

import contextlib
import selectors
import sqlite3
import threading
import time
from functools import cache
from urllib.parse import unquote, urlsplit

VARIABLE = "TRIODITIS_DATABASE_URL"
# Without any piece of the address: what can't be read as one may be a piece of the password.
UNREADABLE = (f"{VARIABLE} is not a usable address. Write it as postgresql://USER:PASSWORD@HOST:5432/DATABASE, "
              "with these characters in the password written as codes: @ %40, : %3A, / %2F, # %23, ? %3F, % %25, & %26, space %20")
# Queries run on the router's event loop, where every other request waits meanwhile: give up soon, and after a
# failed connection answer at once with the same error for a while instead of waiting again for each request.
CONNECT_TIMEOUT_S = 3
STATEMENT_TIMEOUT_MS = 3000
REPORT_TIMEOUT_MS = 60000   # `trioditis usage`, refit and the copy (copycalls.py) run on their own and may read months of calls
RETRY_AFTER_S = 5.0
SCHEMA_LOCK = 0x7472696F  # "trio": routers starting together create the tables one after the other
COPY_LOCK = 0x636F7079    # "copy": two copies of the same file at once would each add every row (copycalls.py)
PLAN_LOCK = 0x706C616E    # "plan": two plan imports at once would both add the same message and one would fail


class StoreError(sqlite3.OperationalError):
    """A Postgres error, in one line and without the password."""


class Unavailable(StoreError):
    """The database can't be reached or opened at all, or its driver is missing."""


class DatabaseUrl:
    """A postgresql:// address. Its text is the host and database only; `secret` is the whole address."""

    __slots__ = ("_label", "_secrets", "secret")

    def __init__(self, url: str):
        try:
            parts = urlsplit(url)
            ok = parts.scheme in ("postgresql", "postgres") and not parts.fragment
            port, host = parts.port or 5432, parts.hostname
            # A character left as it is in the password moves where the driver sees the host start: it would look up the
            # rest of the password as a name, and its error would print it.
            ok = ok and "@" not in parts.path and parts.netloc.count("@") < 2 and ("@" in parts.netloc or "@" not in parts.query)
        except ValueError:  # its text can hold a piece of the password
            ok = False
        if not ok:
            raise Unavailable(UNREADABLE) from None
        self.secret = url
        password = parts.password or ""
        self._secrets = tuple(s for s in {password, unquote(password)} if s)
        self._label = f"{host}:{port}{parts.path}" if host else f"a local socket{parts.path and ', database ' + parts.path[1:]}"

    def __str__(self) -> str:
        return f"Postgres at {self._label}"

    def __repr__(self) -> str:
        return f"<{self}>"

    def exists(self) -> bool:
        """As for a file's path: there may be something to read, and opening it will tell."""
        return True

    def clean(self, err: BaseException) -> str:
        text = " ".join(str(err).split())
        for s in self._secrets:
            text = text.replace(s, "***")
        return text or type(err).__name__


class Row(tuple):
    """A row read by position, by column name, or as dict(row), like sqlite3.Row."""

    names: dict[str, int]

    def keys(self):
        return list(self.names)

    def __getitem__(self, key):
        return tuple.__getitem__(self, self.names[key] if isinstance(key, str) else key)


def _rows(cursor):
    names = {c.name: i for i, c in enumerate(cursor.description or ())}

    def make(values):
        row = Row(values)
        row.names = names
        return row
    return make


@cache
def _number_loader():
    from psycopg.adapt import Loader

    class Number(Loader):
        """SUM over BIGINT comes back as numeric: a plain int or float, as SQLite returns, not a Decimal."""

        def load(self, data):
            text = bytes(data).decode()
            return int(text) if text.lstrip("-").isdigit() else float(text)
    return Number


@cache
def _connection_class():
    import psycopg

    class Timed(psycopg.Connection):
        """Gives up on a server that stays connected and says nothing. statement_timeout is the server's own clock, so
        it can't end that wait, and libpq has no limit for it."""

        limit_s = 0.0  # none while connecting (connect_timeout covers that); set once connected

        def wait(self, gen, *_args, **_kwargs):
            """What psycopg's own wait does (run the driver's steps, sleep on the socket between them), with a deadline."""
            deadline = time.monotonic() + self.limit_s if self.limit_s else None
            with selectors.DefaultSelector() as socket:
                try:
                    wanted = next(gen)
                    while True:
                        key = socket.register(self.pgconn.socket, wanted)
                        ready = socket.select(None if deadline is None else max(0.0, deadline - time.monotonic()))
                        socket.unregister(key.fileobj)
                        if not ready:
                            self.pgconn.finish()
                            raise psycopg.errors.ConnectionTimeout(f"no answer in {self.limit_s:g} seconds")
                        wanted = gen.send(ready[0][1])
                except StopIteration as end:
                    return end.value

    return Timed


def _driver():
    try:
        import psycopg
    except ImportError:
        raise Unavailable(f"{VARIABLE} is set, but the Postgres driver isn't installed: "
                          "pip install 'trioditis[postgres]' (pipx: pipx inject trioditis 'psycopg[binary]')") from None
    return psycopg


def translate(sql: str) -> str:
    return sql.replace("%", "%%").replace("?", "%s")


def stored(v):
    """SQLite stores a bool as 0 or 1 and any character; Postgres refuses a bool in a number column and a NUL in text."""
    if isinstance(v, bool):
        return int(v)
    return v.replace("\x00", "") if isinstance(v, str) else v


def schema(sqlite_schema: str) -> str:
    """The same tables in Postgres's types. REAL there has 4 bytes: a time in it would be off by a minute. Text sorts by
    its bytes, as in SQLite: by default the server's language decides, and reports would list ties in another order."""
    return (sqlite_schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
            .replace(" INTEGER", " BIGINT").replace(" REAL", " DOUBLE PRECISION").replace(" TEXT", ' TEXT COLLATE "C"'))


class Connection:
    """One Postgres connection, opened again by itself after it drops."""

    postgres = True

    def __init__(self, url: DatabaseUrl, readonly: bool = False, patient: bool = False):
        self._url, self._readonly = url, readonly
        self._timeout_ms = REPORT_TIMEOUT_MS if readonly or patient else STATEMENT_TIMEOUT_MS
        self._lock = threading.RLock()
        self._pg = None
        self._in_transaction = False
        self._down: str | None = None   # why the last connection attempt failed
        self._retry_at = 0.0
        self._connect()

    def _connect(self) -> None:
        if self._down and time.monotonic() < self._retry_at:
            raise Unavailable(self._down)
        psycopg = _driver()
        try:
            given = psycopg.conninfo.conninfo_to_dict(self._url.secret)
        except (psycopg.Error, UnicodeError):  # its text quotes the piece it stopped at
            raise Unavailable(f"{UNREADABLE}. An option after the ? that Postgres doesn't know stops it too") from None
        try:
            options = {"connect_timeout": CONNECT_TIMEOUT_S, "application_name": "trioditis", "client_encoding": "utf8",
                       "keepalives_idle": 30, "tcp_user_timeout": STATEMENT_TIMEOUT_MS}
            pg = _connection_class().connect(self._url.secret, autocommit=True, row_factory=_rows,
                                 prepare_threshold=None,  # a pooler such as PgBouncer may not keep prepared statements
                                 **{k: v for k, v in options.items() if k not in given})
            pg.limit_s = self._timeout_ms / 1000 + 1  # the server's own limit first: it ends the query and keeps the connection
            pg.adapters.register_loader("numeric", _number_loader())
            pg.execute("SELECT set_config('statement_timeout', %s, false), set_config('default_transaction_read_only', %s, false)",
                       (str(self._timeout_ms), "on" if self._readonly else "off"))
        except psycopg.Error as err:
            self._down = (f"can't open {self._url} ({VARIABLE}): {self._url.clean(err)}. "
                          "Check that the server is running and that the address, user, password and database are right")
            self._retry_at = time.monotonic() + RETRY_AFTER_S
            raise Unavailable(self._down) from None
        self._pg, self._down = pg, None

    def execute(self, sql: str, args=()):
        with self._lock:
            if self._pg is None or self._pg.closed:
                if self._in_transaction:
                    raise StoreError(f"{self._url} closed the connection in the middle of a write")
                self._connect()
            psycopg = _driver()
            try:
                return self._send(sql, args)
            except psycopg.Error as err:
                failed = err
            if (failed.sqlstate or "")[:3] in ("57P", "080"):  # the server ended this session (a restart, an idle limit)
                self._pg.close()
            if isinstance(failed, psycopg.errors.ConnectionTimeout):
                self._down = f"{self._url} ({VARIABLE}) stopped answering: {failed}"
                self._retry_at = time.monotonic() + RETRY_AFTER_S
                raise Unavailable(self._down)
            # Only a read, or the start of a transaction, is sent again: a write may have arrived.
            if self._pg.closed and not self._in_transaction and sql.lstrip()[:6].upper() in ("SELECT", "BEGIN"):
                self._connect()
                try:
                    return self._send(sql, args)
                except psycopg.Error as err:
                    failed = err
            if isinstance(failed, psycopg.errors.UndefinedTable):  # in SQLite's words, which refit looks for
                raise StoreError(f"no such table: {str(failed).split(chr(34))[1]}")
            raise StoreError(self._url.clean(failed))

    def _send(self, sql: str, args):
        if not args:
            return self._pg.execute(sql)
        return self._pg.execute(translate(sql), [stored(a) for a in args])

    def __enter__(self) -> Connection:
        """One transaction, held against other threads until it ends."""
        self._lock.acquire()
        try:
            self.execute("BEGIN")
            self._in_transaction = True
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, kind, err, tb) -> None:
        try:
            if kind is not None:
                self.rollback()
            elif self._in_transaction:
                done = self.execute("COMMIT")
                if done.statusmessage != "COMMIT":  # an earlier statement had failed: Postgres rolls back instead
                    raise StoreError(f"{self._url} did not keep the write")
        finally:
            self._in_transaction = False
            self._lock.release()

    def rollback(self) -> None:
        with self._lock:
            if self._in_transaction:
                with contextlib.suppress(sqlite3.Error):  # a dead connection has rolled back already
                    self.execute("ROLLBACK")
                self._in_transaction = False

    def close(self) -> None:
        with self._lock:
            if self._pg is not None:
                self._pg.close()
