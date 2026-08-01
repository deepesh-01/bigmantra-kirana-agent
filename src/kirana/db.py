"""SQLite connection factory and transaction discipline.

Three decisions are encoded here and everything above this layer depends on them.

**WAL.** ``journal_mode=WAL`` lets readers run while a writer holds the write
lock. A Telegram bot answers "how much sugar is left?" for one message while
another message is finalising a bill; in rollback-journal mode the reader would
block. WAL is also durable across a process restart, which the brief requires.

**Writers take the write lock up front (``BEGIN IMMEDIATE``).** SQLite's default
``BEGIN`` is deferred: the transaction starts as a reader and tries to *upgrade*
on the first write. If two connections both read then both try to upgrade, one
gets ``SQLITE_BUSY`` and — critically — cannot simply wait, because it already
holds a read snapshot the other writer needs to invalidate. The busy handler is
bypassed and you get an immediate ``database is locked``. ``BEGIN IMMEDIATE``
acquires the write lock at the start, so the second writer *queues* on
``busy_timeout`` instead of failing. Two concurrent bill finalisations therefore
serialise rather than deadlock. This is hard part #6 of the brief, and it is
solved here, once, rather than in each tool.

**``foreign_keys=ON`` per connection.** SQLite defaults foreign keys OFF for
backwards compatibility, per connection, every time. Without this the FK from
``khata_entries.customer_id`` to ``customers.id`` is decorative, and settling a
khata for a customer who does not exist would silently succeed.

Also set here: ``recursive_triggers=OFF`` (the default, pinned explicitly because
the stock-ledger guard triggers in ``schema.sql`` rely on a trigger body's UPDATE
not re-entering the trigger that raised it) and ``synchronous=NORMAL``, which is
the correct pairing with WAL — durable across process crash, and only at risk
from an OS-level crash, which is the right trade for a shop till.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

__all__ = [
    "BUSY_TIMEOUT_MS",
    "DEFAULT_DB_PATH",
    "close_all",
    "connect",
    "db_path",
    "get_connection",
    "read_only",
    "transaction",
]

DEFAULT_DB_PATH = "data/kirana.db"

#: How long a queued writer waits for the write lock before giving up.
#: 10s is generous for a single-shop workload where the longest transaction is a
#: bill finalise (a handful of INSERTs), and short enough that a genuine deadlock
#: surfaces as an error instead of a hung Telegram reply.
BUSY_TIMEOUT_MS = 10_000

_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA recursive_triggers = OFF",
    "PRAGMA temp_store = MEMORY",
)

# One connection per thread. sqlite3 connections are not thread-safe to share,
# and the bot runs handlers on a small pool.
_local = threading.local()
_all_connections: list[sqlite3.Connection] = []
_lock = threading.Lock()


def db_path() -> Path:
    """Resolve the database path from ``KIRANA_DB_PATH`` (default ``data/kirana.db``)."""
    raw = os.environ.get("KIRANA_DB_PATH") or DEFAULT_DB_PATH
    return Path(raw).expanduser()


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open a *new* configured connection. Callers usually want :func:`get_connection`.

    ``isolation_level=None`` puts the driver in autocommit mode so that this
    module — not ``sqlite3``'s implicit-BEGIN heuristics — decides exactly when a
    transaction starts and what kind it is.
    """
    target = Path(path) if path is not None else db_path()
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        str(target),
        isolation_level=None,
        timeout=BUSY_TIMEOUT_MS / 1000,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    for pragma in _PRAGMAS:
        conn.execute(pragma)
    return conn


def get_connection(path: str | Path | None = None) -> sqlite3.Connection:
    """Thread-local, cached connection."""
    existing = getattr(_local, "conn", None)
    if existing is not None:
        return existing
    conn = connect(path)
    _local.conn = conn
    with _lock:
        _all_connections.append(conn)
    return conn


@contextmanager
def transaction(
    conn: sqlite3.Connection | None = None, *, path: str | Path | None = None
) -> Iterator[sqlite3.Connection]:
    """A write transaction that takes the write lock immediately.

    Every mutating tool must run inside this. The oversell guard, the khata
    balance guard and the idempotency-key uniqueness check are all *inside* the
    same transaction as the write they protect, which is what makes them guards
    rather than advisory read-then-write races.

    Nesting is supported and flattens: an inner ``transaction()`` joins the outer
    one rather than opening a savepoint, so a tool that composes two other tools
    still commits atomically.

    >>> with transaction() as tx:            # doctest: +SKIP
    ...     tx.execute("INSERT INTO ...")
    """
    conn = conn or get_connection(path)
    if conn.in_transaction:
        # Already inside a write transaction started by an outer caller.
        yield conn
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_only(
    conn: sqlite3.Connection | None = None, *, path: str | Path | None = None
) -> Iterator[sqlite3.Connection]:
    """A consistent read snapshot that never blocks a writer (WAL).

    Use for reports and queries. Explicitly *not* a write transaction, so a
    read-only tool cannot accidentally hold the write lock while the model
    thinks.
    """
    conn = conn or get_connection(path)
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")  # a read transaction has nothing to commit


def close_all() -> None:
    """Close every connection this process opened. For tests and shutdown."""
    with _lock:
        for conn in _all_connections:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover
                pass
        _all_connections.clear()
    if hasattr(_local, "conn"):
        del _local.conn
