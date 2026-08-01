"""Durable transport state: which updates were handled, which session a chat is on.

Two responsibilities, both of which have to survive a process restart, because a
restart is exactly the moment Telegram redelivers.

**Update claims.** :meth:`TransportStore.claim` is a single ``INSERT`` inside
``BEGIN IMMEDIATE``. It is not "read, decide, write" — the decision *is* the
insert, so two deliveries of the same update racing on two tasks cannot both win.
There is no in-memory set anywhere in this file; an in-memory set is correct
until the process dies, which is the only case that matters.

A claim also records **which process** holds it. A timer cannot tell a turn that
is running right now from a turn whose process died two seconds ago, and the
second is the common case: a crashed worker restarts in seconds and Telegram
redelivers immediately, well inside any staleness window worth having. An
instance id tells them apart in one comparison, which is what stops a crashed
turn's redelivery from being silently dropped as "in flight".

**Session ids.** One row per chat holding the Claude Agent SDK session id. This
table is conversation, and nothing else. ``/new`` deletes the row *and* bumps the
chat's epoch in the same transaction; a turn that was already in flight writes
its session back only if the epoch it started under is still current, so a `/new`
cannot be undone by a turn that outlived it. Stock, khata, bills, artifacts and
preferences are in the domain tables and are not reachable from here — a bug in
this file cannot lose them.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..db import connect, read_only, transaction

__all__ = ["STALE_TURN_SECONDS", "ClaimDecision", "TransportStore", "instance_id"]

log = logging.getLogger(__name__)

#: Backstop only. With ``claimed_by`` on the row, liveness is decided by *who*
#: holds the claim rather than by how long they have held it — so this timer is
#: reached only in the one case an instance id cannot cover: the same process,
#: still alive, holding a claim for a turn that is genuinely gone (a cancelled
#: task, a coroutine dropped on the floor). Deliberately longer than the turn
#: timeout, so a slow-but-alive turn is never mistaken for a dead one.
STALE_TURN_SECONDS = 600.0


def instance_id() -> str:
    """A fresh id for one running process. Never persisted across a restart.

    Host and pid are in it for a human reading the table; the random suffix is
    what makes it correct, because a pid is reused and a container restart can
    hand the new process the same one.
    """
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@dataclass(frozen=True)
class ClaimDecision:
    """Whether this delivery of an update should start an agent turn.

    ``reason`` is the whole vocabulary of the dedupe seam:

    ``new``
        First delivery. Run it.
    ``already_handled``
        The turn finished. Drop it; the owner has the answer.
    ``in_flight``
        *This* process is running it now. Drop it.
    ``abandoned``
        A process that no longer exists was running it. Do **not** run it again
        and do **not** drop it silently — say so. See ``docs/HARNESS.md`` §4.
    ``retry_after_failed``
        The turn failed and said so. A redelivery may run again, under the replay
        lock, so it can report but not re-apply.
    """

    fresh: bool
    reason: str
    status: str | None = None
    age_seconds: float | None = None
    #: True when this delivery must run the model against an update that has
    #: already been run once. Everything mutating is then read-only-by-replay.
    replay: bool = False
    #: Who held the claim we collided with, for the log and for the tests.
    held_by: str | None = None

    def __bool__(self) -> bool:
        return self.fresh


class TransportStore:
    """Transport-owned rows in the shop database. One connection, short writes."""

    def __init__(self, db_path: str | Path | None = None,
                 conn: sqlite3.Connection | None = None,
                 instance: str | None = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self._conn = conn
        #: One per store, and a store is built once per process by
        #: ``AgentRuntime``. The tests build a second store against the same file
        #: to stand in for a restarted process, which is exactly what it models.
        self.instance = instance or instance_id()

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
                    " owner_id, status, claimed_by) VALUES (?,?,?,?,?,'in_progress',?)",
                    (turn_key, source, update_id, str(chat_id),
                     None if owner_id is None else str(owner_id), self.instance),
                )
                return ClaimDecision(True, "new")
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT status, claimed_by,"
                    " (julianday('now') - julianday(received_at)) * 86400.0"
                    " AS age_s FROM transport_updates WHERE turn_key = ?"
                    " OR (source = ? AND update_id IS NOT NULL AND update_id = ?)",
                    (turn_key, source, update_id),
                ).fetchone()
                if row is None:  # pragma: no cover - the constraint fired, a row exists
                    raise
                age = float(row["age_s"] or 0.0)
                held_by = row["claimed_by"]
                if row["status"] == "done":
                    return ClaimDecision(False, "already_handled", row["status"], age,
                                         held_by=held_by)

                if row["status"] == "in_progress":
                    # Who is holding it decides, not how long they have held it.
                    # Exactly one poller runs (fly.toml, auto-stop off), so a
                    # claim held by an id that is not ours belongs to a process
                    # that is gone. A NULL id predates this migration and reads
                    # the same way, which is the safe direction.
                    mine = held_by is not None and held_by == self.instance
                    if mine and age < STALE_TURN_SECONDS:
                        return ClaimDecision(False, "in_flight", row["status"], age,
                                             held_by=held_by)
                    # Debris. Re-running the model here would re-sample it against
                    # an update whose effects have already partly landed, so we
                    # refuse to and let the caller tell the owner instead. The row
                    # is closed out now so a third delivery is not stuck on it.
                    conn.execute(
                        "UPDATE transport_updates SET status='failed',"
                        " completed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
                        " note=? WHERE turn_key = ?",
                        (f"abandoned by {held_by or 'an earlier process'}"[:500], turn_key),
                    )
                    return ClaimDecision(False, "abandoned", row["status"], age,
                                         held_by=held_by)

                # `failed`: the turn ended and said so. A redelivery may run
                # again — but under the replay lock, so it can re-read and report
                # and cannot apply anything the first attempt did not.
                conn.execute(
                    "UPDATE transport_updates SET status='in_progress',"
                    " received_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), completed_at=NULL,"
                    " claimed_by=?, note='retry after ' || ? WHERE turn_key = ?",
                    (self.instance, row["status"], turn_key),
                )
                return ClaimDecision(True, "retry_after_" + str(row["status"]),
                                     row["status"], age, replay=True, held_by=held_by)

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
                     owner_id: str | None = None, *, epoch: int | None = None) -> bool:
        """Write the chat's session id back. Returns whether it was written.

        ``epoch`` is the value :meth:`chat_epoch` returned when the turn started.
        Passing it makes the write conditional: if `/new` ran while the turn was
        in flight the epoch has moved, and the write is skipped. The read of the
        epoch and the write of the row are in the **same** ``BEGIN IMMEDIATE``
        block, so this is a guard rather than a check-then-act — the same shape
        as every other guard in this codebase.
        """
        if not session_id:
            return False
        conn = self.connection()
        with transaction(conn):
            if epoch is not None and self._epoch(conn, chat_id) != epoch:
                return False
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
            return True

    @staticmethod
    def _epoch(conn: sqlite3.Connection, chat_id: str) -> int:
        row = conn.execute(
            "SELECT epoch FROM chat_resets WHERE chat_id = ?", (str(chat_id),)
        ).fetchone()
        return int(row["epoch"]) if row else 0

    def chat_epoch(self, chat_id: str) -> int:
        """How many times `/new` has been run for this chat. Starts at 0."""
        conn = self.connection()
        with read_only(conn):
            return self._epoch(conn, chat_id)

    def clear_session(self, chat_id: str) -> bool:
        """``/new``. Deletes one row, bumps one counter, touches nothing else.

        Everything the store knows — stock, khata, bills, artifacts, and the
        owner's standing preferences — lives in tables this method cannot reach.
        That is hard part #9, and it is a property of the schema rather than of
        anybody remembering to be careful.

        The epoch bump is in the same transaction as the delete so the two cannot
        be seen apart. Without it, a turn that was already running when `/new`
        arrived would finish a moment later and re-insert the row it just
        deleted — the owner is told the conversation was cleared and his next
        message quietly resumes the old one.
        """
        conn = self.connection()
        with transaction(conn):
            cur = conn.execute("DELETE FROM agent_sessions WHERE chat_id = ?", (str(chat_id),))
            conn.execute(
                "INSERT INTO chat_resets(chat_id, epoch) VALUES (?, 1)"
                " ON CONFLICT(chat_id) DO UPDATE SET epoch = chat_resets.epoch + 1,"
                " reset_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                (str(chat_id),),
            )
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
