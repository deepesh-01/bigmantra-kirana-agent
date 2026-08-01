"""Durable transport state: which updates were handled, which session a chat is on.

Two responsibilities, both of which have to survive a process restart, because a
restart is exactly the moment Telegram redelivers.

**Update claims.** :meth:`TransportStore.claim` is a single ``INSERT`` inside
``BEGIN IMMEDIATE``. It is not "read, decide, write" — the decision *is* the
insert, so two deliveries of the same update racing on two tasks cannot both win.
There is no in-memory set anywhere in this file; an in-memory set is correct
until the process dies, which is the only case that matters.

**Session ids.** One row per chat holding the Claude Agent SDK session id. This
table is conversation, and nothing else. ``/new`` deletes the row. Stock, khata,
bills, artifacts and preferences are in the domain tables and are not reachable
from here — a bug in this file cannot lose them.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..db import connect, read_only, transaction

__all__ = ["STALE_TURN_SECONDS", "ClaimDecision", "TransportStore"]

log = logging.getLogger(__name__)

#: An ``in_progress`` claim older than this is debris from a crashed process, so
#: a redelivery of that update is allowed to run again. Re-running is safe: the
#: turn key is unchanged, so every mutating tool call replays against the same
#: idempotency keys and returns the stored result instead of acting twice.
#: Deliberately longer than the turn timeout, so a slow-but-alive turn is never
#: mistaken for a dead one.
STALE_TURN_SECONDS = 600.0


@dataclass(frozen=True)
class ClaimDecision:
    """Whether this delivery of an update should start an agent turn."""

    fresh: bool
    reason: str
    status: str | None = None
    age_seconds: float | None = None

    def __bool__(self) -> bool:
        return self.fresh


class TransportStore:
    """Transport-owned rows in the shop database. One connection, short writes."""

    def __init__(self, db_path: str | Path | None = None,
                 conn: sqlite3.Connection | None = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self._conn = conn

    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = connect(self._db_path)
        return self._conn

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover
                pass

    # -- update dedupe -----------------------------------------------------

    def claim(self, turn_key: str, *, source: str, chat_id: str,
              owner_id: str | None = None, update_id: int | None = None) -> ClaimDecision:
        """Try to become the one delivery of ``turn_key`` that runs.

        Returns a falsy decision when this delivery is a redelivery that must be
        dropped before any model call happens. A redelivered update is not just
        a correctness problem — it is a second reply to the owner and a second
        bill of costs.
        """
        conn = self.connection()
        with transaction(conn):
            try:
                conn.execute(
                    "INSERT INTO transport_updates(turn_key, source, update_id, chat_id,"
                    " owner_id, status) VALUES (?,?,?,?,?,'in_progress')",
                    (turn_key, source, update_id, str(chat_id),
                     None if owner_id is None else str(owner_id)),
                )
                return ClaimDecision(True, "new")
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT status, (julianday('now') - julianday(received_at)) * 86400.0"
                    " AS age_s FROM transport_updates WHERE turn_key = ?"
                    " OR (source = ? AND update_id IS NOT NULL AND update_id = ?)",
                    (turn_key, source, update_id),
                ).fetchone()
                if row is None:  # pragma: no cover - the constraint fired, a row exists
                    raise
                age = float(row["age_s"] or 0.0)
                if row["status"] == "done":
                    return ClaimDecision(False, "already_handled", row["status"], age)
                if row["status"] == "in_progress" and age < STALE_TURN_SECONDS:
                    return ClaimDecision(False, "in_flight", row["status"], age)
                # Crashed part way, or failed outright. Let it run again: the tool
                # layer keys off the same turn_key and will not re-apply anything
                # that already committed.
                conn.execute(
                    "UPDATE transport_updates SET status='in_progress',"
                    " received_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), completed_at=NULL,"
                    " note='retry after ' || ? WHERE turn_key = ?",
                    (row["status"], turn_key),
                )
                return ClaimDecision(True, "retry_after_" + str(row["status"]),
                                     row["status"], age)

    def finish(self, turn_key: str, *, status: str = "done", note: str | None = None) -> None:
        conn = self.connection()
        with transaction(conn):
            conn.execute(
                "UPDATE transport_updates SET status=?, note=?,"
                " completed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE turn_key = ?",
                (status, (note or "")[:500] or None, turn_key),
            )

    def update_status(self, turn_key: str) -> str | None:
        conn = self.connection()
        with read_only(conn):
            row = conn.execute(
                "SELECT status FROM transport_updates WHERE turn_key = ?", (turn_key,)
            ).fetchone()
        return row["status"] if row else None

    # -- conversation sessions --------------------------------------------

    def get_session(self, chat_id: str) -> str | None:
        conn = self.connection()
        with read_only(conn):
            row = conn.execute(
                "SELECT session_id FROM agent_sessions WHERE chat_id = ?", (str(chat_id),)
            ).fetchone()
        return row["session_id"] if row else None

    def save_session(self, chat_id: str, session_id: str | None,
                     owner_id: str | None = None) -> None:
        if not session_id:
            return
        conn = self.connection()
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO agent_sessions(chat_id, session_id, owner_id, turns)
                VALUES (?,?,?,1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    owner_id   = COALESCE(excluded.owner_id, agent_sessions.owner_id),
                    turns      = agent_sessions.turns + 1,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                """,
                (str(chat_id), session_id, None if owner_id is None else str(owner_id)),
            )

    def clear_session(self, chat_id: str) -> bool:
        """``/new``. Deletes one row from one table and touches nothing else.

        Everything the store knows — stock, khata, bills, artifacts, and the
        owner's standing preferences — lives in tables this method cannot reach.
        That is hard part #9, and it is a property of the schema rather than of
        anybody remembering to be careful.
        """
        conn = self.connection()
        with transaction(conn):
            cur = conn.execute("DELETE FROM agent_sessions WHERE chat_id = ?", (str(chat_id),))
        return cur.rowcount > 0

    # -- diagnostics -------------------------------------------------------

    def recent_turns(self, chat_id: str, limit: int = 20) -> list[dict]:
        """Claim history for a chat. For debugging a live bot, not for logic."""
        conn = self.connection()
        with read_only(conn):
            rows = conn.execute(
                "SELECT turn_key, status, received_at, completed_at, note"
                " FROM transport_updates WHERE chat_id = ?"
                " ORDER BY received_at DESC LIMIT ?",
                (str(chat_id), int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]
