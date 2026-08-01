"""Replay protection for every mutating tool.

Telegram redelivers updates. A redelivered "finalize" must not cut a second
invoice, and a redelivered "50 packets of Maggi came in" must not receive a
hundred.

Where the key comes from
------------------------
**Not from the model.** The transport puts ``tg:<chat_id>:<update_id>`` on the
:class:`~kirana.tools.context.ToolContext` as ``turn_key``, and this module
derives the per-call key::

    key = "<turn_key>#<tool_name>#<sha256(canonical args)[:16]>"

Including the argument fingerprint in the key — rather than a call counter — is
deliberate. A counter has to be reset exactly once per turn, and if the
transport ever forgets, replay protection silently disappears. The fingerprint
needs no coordination at all: the same update replayed produces the same tool
calls with the same arguments, which produce the same keys, which collide. It is
also robust to the model reordering its tool calls between the original and the
replay, which a counter is not.

The cost of that choice is that two *deliberately identical* mutating calls in
one turn collapse into one. That is the safe direction for a till (a duplicated
stock receipt is worse than a missing one), and the tools that could plausibly
want repetition — ``receive_stock``, ``add_bill_lines`` — take a list, so the
repetition belongs inside a single call anyway.

The protocol
------------
``INSERT INTO idempotency_keys(...)`` runs **inside the same transaction as the
effect it protects**. A replay hits the PRIMARY KEY and raises
``IntegrityError``; we then read the stored result and return it verbatim. There
is no check-then-act window. See ``docs/DOMAIN.md`` §7.

Same key, different payload
---------------------------
On the derived path this cannot happen: the payload is inside the key. It can
happen on the **explicit** path, where a caller (a scheduled job, a CLI, a test)
passes ``idempotency_key`` itself. That is a client bug or a key collision, not
a replay, and it is refused with ``IDEMPOTENCY_KEY_REUSED``. We deliberately do
**not** return the stored result: the stored result answers a different
question, and handing it back would report success for work that was never done.
Fail closed, and tell the model to re-read state before saying anything to the
owner.

Only successes are recorded
---------------------------
A structured refusal leaves no effect behind, so it releases the key. This
matters for the confirmation handshake: "sell below cost?" refuses, the owner
says yes, and the retry must be allowed to proceed rather than being answered
with the stored refusal.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from typing import Any

from ..db import transaction
from .envelope import RefusalCode, ToolResult, refuse

__all__ = ["STALE_IN_PROGRESS_SECONDS", "derive_key", "fingerprint", "run_idempotent"]

#: An ``in_progress`` row this old is assumed to be from a crashed process.
#: Under ``BEGIN IMMEDIATE`` a genuinely concurrent writer holds the write lock,
#: so a visible ``in_progress`` row is always the debris of a crash.
STALE_IN_PROGRESS_SECONDS = 300


def _canonical(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(tool_name: str, args: dict[str, Any]) -> str:
    """Stable hash of a call. Confirmation tokens are excluded — see below."""
    scrubbed = {k: v for k, v in args.items()
                if k not in ("idempotency_key",) and v is not None}
    payload = f"{tool_name}|{_canonical(scrubbed)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def derive_key(turn_key: str | None, tool_name: str, args: dict[str, Any]) -> str:
    """The per-call key. ``turn_key=None`` means no replay protection."""
    scope = turn_key or f"no-turn:{uuid.uuid4()}"
    return f"{scope}#{tool_name}#{fingerprint(tool_name, args)[:16]}"


def _stored(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT key, tool_name, request_fingerprint, status, result_json, error_json,"
        " created_at, (julianday('now') - julianday(created_at)) * 86400.0 AS age_s"
        " FROM idempotency_keys WHERE key = ?",
        (key,),
    ).fetchone()


def run_idempotent(
    conn: sqlite3.Connection,
    *,
    tool_name: str,
    key: str,
    args: dict[str, Any],
    body: Callable[[sqlite3.Connection], ToolResult],
) -> ToolResult:
    """Run ``body`` at most once for ``key``, atomically with the key insert."""
    fp = fingerprint(tool_name, args)

    with transaction(conn):
        try:
            conn.execute(
                "INSERT INTO idempotency_keys(key, tool_name, request_fingerprint, status)"
                " VALUES (?,?,?,'in_progress')",
                (key, tool_name, fp),
            )
        except sqlite3.IntegrityError:
            row = _stored(conn, key)
            if row is None:  # pragma: no cover - the PK collided, the row must exist
                raise
            if row["tool_name"] != tool_name or row["request_fingerprint"] != fp:
                return refuse(
                    tool_name, RefusalCode.IDEMPOTENCY_KEY_REUSED,
                    "This idempotency key has already been used for a different request. "
                    "That is a client bug or a key collision, not a redelivery, so nothing "
                    "was applied and no earlier result is being returned.",
                    details={
                        "key": key,
                        "originally_used_by": row["tool_name"],
                        "original_fingerprint": row["request_fingerprint"],
                        "this_fingerprint": fp,
                        "original_status": row["status"],
                    },
                    next_steps=[
                        "Do not retry with the same key.",
                        ("Re-read the current state (get_draft_bill / find_products / "
                        "get_khata_statement) before telling the owner anything."),
                        "Report to the owner that the request was not applied.",
                    ],
                )
            if row["status"] == "succeeded":
                stored = json.loads(row["result_json"])
                return ToolResult(
                    tool=tool_name, ok=True, data=stored.get("data", {}),
                    warnings=tuple(stored.get("warnings", ())), replayed=True,
                )
            if row["status"] == "failed":  # not written today; kept for completeness
                stored = json.loads(row["error_json"] or "{}")
                return ToolResult(
                    tool=tool_name, ok=False,
                    refusal=_refusal_from(stored), replayed=True,
                )
            # in_progress
            age = row["age_s"] or 0.0
            if age < STALE_IN_PROGRESS_SECONDS:
                return refuse(
                    tool_name, RefusalCode.IDEMPOTENCY_IN_PROGRESS,
                    "An identical request is already being processed.",
                    details={"key": key, "age_seconds": round(age, 1)},
                    next_steps=["Wait for the first attempt to finish; do not re-send."],
                )
            conn.execute("DELETE FROM idempotency_keys WHERE key = ?", (key,))
            conn.execute(
                "INSERT INTO idempotency_keys(key, tool_name, request_fingerprint, status)"
                " VALUES (?,?,?,'in_progress')",
                (key, tool_name, fp),
            )

        result = body(conn)

        if not result.ok:
            # No effect happened, so the key must not be burned: the owner may
            # confirm and retry the very same call.
            conn.execute("DELETE FROM idempotency_keys WHERE key = ?", (key,))
            return result

        conn.execute(
            "UPDATE idempotency_keys SET status='succeeded', result_json=?,"
            " completed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE key=?",
            (json.dumps(result.as_dict(), ensure_ascii=False, default=str), key),
        )
        return result


def _refusal_from(stored: dict[str, Any]):
    from .envelope import Refusal
    body = stored.get("refusal", {})
    return Refusal(
        code=RefusalCode(body.get("code", RefusalCode.CONSTRAINT_VIOLATION)),
        message=body.get("message", ""),
        details=body.get("details", {}),
        next_steps=tuple(body.get("next_steps", ())),
    )
