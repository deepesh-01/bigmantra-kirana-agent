"""Ambient state a tool needs but the model must never supply.

Three things live here, and the reason they are *not* tool arguments is the same
in each case: if the model can choose the value, the value is not a control.

``owner_id``
    Which Telegram user is talking. Selects the effective preference set. A
    model-supplied owner id would let a conversation address someone else's
    defaults.

``turn_key``
    The idempotency scope, derived by the transport from the Telegram update id
    (``tg:<chat_id>:<update_id>``). See :mod:`kirana.tools.idempotency`. If the
    model minted its own key, a retry could simply invent a fresh one and
    double-bill — the thing idempotency exists to prevent.

``connection``
    One SQLite connection per (context, thread). The ledger's correctness
    depends on ``BEGIN IMMEDIATE``, which is a property of the connection, and
    the concurrency tests run two threads against one database file; a shared
    connection would be neither safe nor a faithful model of the deployment.

    This deliberately does **not** use ``db.get_connection()``: that helper
    caches per thread and ignores its ``path`` argument on any call after the
    first, which would quietly point every test at whichever database that
    thread opened first.

**One context per Telegram chat.** Turn state — the idempotency scope and the
key of the call in flight — is held in thread-local storage, so two updates
being handled at once cannot pick up each other's key. The alternative, plain
attributes, is a race that would show up as a mysterious
``IDEMPOTENCY_KEY_REUSED`` under load and be very hard to reproduce.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from .. import db as dbmod

__all__ = ["ToolContext"]


class ToolContext:
    """Everything a tool needs that does not come from the model."""

    def __init__(
        self,
        owner_id: str = "*",
        db_path: str | Path | None = None,
        turn_key: str | None = None,
        actor: str = "agent",
        artifacts_dir: str | Path | None = None,
    ) -> None:
        self.owner_id = str(owner_id)
        self.db_path = Path(db_path) if db_path is not None else None
        self.actor = actor
        self.artifacts_dir = Path(
            artifacts_dir if artifacts_dir is not None
            else os.environ.get("KIRANA_ARTIFACTS_DIR", "data/artifacts"))
        self._default_turn_key = turn_key
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def __repr__(self) -> str:  # pragma: no cover
        return (f"ToolContext(owner_id={self.owner_id!r}, db_path={self.db_path!r}, "
                f"turn_key={self.turn_key!r})")

    # -- per-turn state, thread-local -------------------------------------

    @property
    def turn_key(self) -> str | None:
        return getattr(self._local, "turn_key", self._default_turn_key)

    @turn_key.setter
    def turn_key(self, value: str | None) -> None:
        self._local.turn_key = value

    @property
    def current_idempotency_key(self) -> str | None:
        """The key the registry derived for the call currently running.

        Exposed because six domain tables carry their own ``UNIQUE
        idempotency_key`` (``stock_receipts``, ``payments``, ``bills``,
        ``day_closures``, ``artifacts``, ``khata_entries``). Stamping it there
        means a redelivered update collides on the row itself even if the
        central replay table were somehow bypassed. Set by the registry, never
        by the model.
        """
        return getattr(self._local, "idem_key", None)

    @current_idempotency_key.setter
    def current_idempotency_key(self, value: str | None) -> None:
        self._local.idem_key = value

    def begin_turn(self, turn_key: str | None, owner_id: str | None = None) -> None:
        """Called by the transport once per inbound Telegram update."""
        self.turn_key = turn_key
        if owner_id is not None:
            self.owner_id = str(owner_id)

    # -- database ----------------------------------------------------------

    def connection(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = dbmod.connect(self.db_path)
        self._local.conn = conn
        with self._lock:
            self._conns.append(conn)
        return conn

    def close(self) -> None:
        with self._lock:
            for conn in self._conns:
                try:
                    conn.close()
                except sqlite3.Error:  # pragma: no cover
                    pass
            self._conns.clear()
        if hasattr(self._local, "conn"):
            del self._local.conn

    # -- preferences -------------------------------------------------------

    def prefs(self) -> dict[str, str]:
        """Effective preferences for this owner: user rows shadow the ``'*'`` defaults.

        Read fresh on every call rather than cached, because a preference set in
        this turn ("always assume UPI") must apply to the next tool call in the
        same turn. It is one indexed lookup over a table with a dozen rows.
        """
        conn = self.connection()
        rows = conn.execute(
            """
            SELECT pref_key, pref_value FROM owner_prefs WHERE owner_id = '*'
            UNION ALL
            SELECT pref_key, pref_value FROM owner_prefs WHERE owner_id = ?
            """,
            (self.owner_id,),
        ).fetchall()
        # the per-owner rows come second, so they win
        return {r["pref_key"]: r["pref_value"] for r in rows}

    def pref(self, key: str, default: str | None = None) -> str | None:
        return self.prefs().get(key, default)
