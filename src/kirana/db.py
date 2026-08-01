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

**Transaction *kind* is tracked, not just "am I in one".** ``transaction()`` and
``read_only()`` both nest, and both used to nest by looking at
``conn.in_transaction`` alone. That made ``transaction()`` inside ``read_only()``
succeed, write nothing, raise nothing and roll back silently — the worst possible
failure, because the caller is told the write happened. The connection now
carries the kind of the outermost block, so opening a write inside a read is a
``TransactionKindError`` at the point of the mistake.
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
    "Connection",
    "TransactionKindError",
    "close_all",
    "connect",
    "db_path",
    "get_connection",
    "read_only",
    "transaction",
    "transaction_kind",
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


class TransactionKindError(RuntimeError):
    """Raised when a write transaction is opened inside a read-only one.

    ``sqlite3.Connection`` cannot carry attributes and cannot be weak-referenced,
    so the kind is tracked on a thin subclass (:class:`Connection`) that
    :func:`connect` installs as the connection factory.
    """


class Connection(sqlite3.Connection):
    """``sqlite3.Connection`` plus the kind of the transaction currently open.

    ``kirana_tx_kind`` is ``None``, ``'write'`` or ``'read'``. It is set by the
    context managers in this module and by nothing else.
    """

    kirana_tx_kind: str | None = None


def transaction_kind(conn: sqlite3.Connection) -> str | None:
    """The kind of the transaction open on ``conn``, if this module opened it.

    Returns ``None`` for a connection that is not in a transaction, and also for
    one whose transaction was started outside this module (a raw ``BEGIN``), which
    is why callers treat ``None`` + ``in_transaction`` as "unknown".
    """
    return getattr(conn, "kirana_tx_kind", None)


# One connection per thread *per database path*. sqlite3 connections are not
# thread-safe to share, and the bot runs handlers on a small pool. Keying by
# resolved path matters: get_connection('/tmp/a.db') used to return whatever
# connection the thread happened to open first, silently ignoring its argument,
# so a test or a tool pointed at a second database read the first one.
_local = threading.local()
_all_connections: list[sqlite3.Connection] = []
_lock = threading.Lock()


def db_path() -> Path:
    """Resolve the database path from ``KIRANA_DB_PATH`` (default ``data/kirana.db``)."""
    raw = os.environ.get("KIRANA_DB_PATH") or DEFAULT_DB_PATH
    return Path(raw).expanduser()


def _resolve(path: str | Path | None) -> str:
    """Canonical cache key for a database path. ``:memory:`` is never shared."""
    target = Path(path) if path is not None else db_path()
    if str(target) == ":memory:":
        return ":memory:"
    return str(target.expanduser().resolve())


def connect(path: str | Path | None = None) -> Connection:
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
        factory=Connection,
    )
    conn.row_factory = sqlite3.Row
    for pragma in _PRAGMAS:
        conn.execute(pragma)
    return conn


def get_connection(path: str | Path | None = None) -> Connection:
    """Thread-local connection, cached per resolved database path."""
    key = _resolve(path)
    cache: dict[str, Connection] = getattr(_local, "conns", None)  # type: ignore[assignment]
    if cache is None:
        cache = {}
        _local.conns = cache
    existing = cache.get(key)
    if existing is not None:
        return existing
    conn = connect(path)
    cache[key] = conn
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

    Nesting inside :func:`read_only` raises :class:`TransactionKindError`. It used
    to be accepted, because the check was ``conn.in_transaction`` with no notion
    of *what kind* of transaction that was: the writes went into the read
    snapshot's transaction, ``read_only`` rolled it back on exit, and the caller
    got no exception and no data. Silent data loss on a path that reports
    success is worse than a hard failure.

    >>> with transaction() as tx:            # doctest: +SKIP
    ...     tx.execute("INSERT INTO ...")
    """
    conn = conn or get_connection(path)
    if conn.in_transaction:
        kind = transaction_kind(conn)
        if kind == "read":
            raise TransactionKindError(
                "transaction() cannot be opened inside read_only(): the writes "
                "would be rolled back when the read snapshot closes. Restructure "
                "so the write transaction is the outer one."
            )
        if kind is None:
            raise TransactionKindError(
                "this connection is already inside a transaction that kirana.db "
                "did not open, so its kind is unknown and it cannot be safely "
                "joined. Use db.transaction() / db.read_only() for every block."
            )
        # Already inside a write transaction started by an outer caller.
        yield conn
        return

    conn.execute("BEGIN IMMEDIATE")
    _set_kind(conn, "write")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        _set_kind(conn, None)
        raise
    else:
        conn.execute("COMMIT")
        _set_kind(conn, None)


@contextmanager
def read_only(
    conn: sqlite3.Connection | None = None, *, path: str | Path | None = None
) -> Iterator[sqlite3.Connection]:
    """A consistent read snapshot that never blocks a writer (WAL).

    Use for reports and queries. Explicitly *not* a write transaction, so a
    read-only tool cannot accidentally hold the write lock while the model
    thinks.

    Reading inside an open write transaction is legitimate and flattens — a
    mutating tool reads its own uncommitted work all the time. The reverse
    (writing inside a read) is refused by :func:`transaction`.
    """
    conn = conn or get_connection(path)
    if conn.in_transaction:
        # joins the outer block, whatever kind it is; a read is always safe
        yield conn
        return
    conn.execute("BEGIN")
    _set_kind(conn, "read")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")  # a read transaction has nothing to commit
        _set_kind(conn, None)


def _set_kind(conn: sqlite3.Connection, kind: str | None) -> None:
    """Record the kind of the open transaction, if the connection can hold it."""
    try:
        conn.kirana_tx_kind = kind  # type: ignore[attr-defined]
    except AttributeError:  # a plain sqlite3.Connection from elsewhere
        pass


def close_all() -> None:
    """Close every connection this process opened. For tests and shutdown."""
    with _lock:
        for conn in _all_connections:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover
                pass
        _all_connections.clear()
    if hasattr(_local, "conns"):
        del _local.conns
