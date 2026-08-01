"""Replay protection for every mutating tool.

Telegram redelivers updates. A redelivered "finalize" must not cut a second
invoice, and a redelivered "50 packets of Maggi came in" must not receive a
hundred.

Where the key comes from
------------------------
**Not from the model.** The transport puts ``tg:<chat_id>:<update_id>`` on the
:class:`~kirana.tools.context.ToolContext` as ``turn_key``, and this module
derives the per-call key. There are two derivations, and which one is used
depends on whether the caller can declare a turn boundary.

**Positional keying — what the harness uses.** ``kirana.agent.runtime`` opens a
:func:`turn_scope` around every turn, so this module knows when a turn starts
and can number the calls inside it::

    key = "<turn_key>#<tool_name>#n<ordinal>"      # ordinal per tool, per turn

The Nth call of a tool in a turn therefore has the same key on the original and
on any re-run of that same update, **regardless of how the model phrased the
arguments the second time**. That is the property the audit found missing.

**Fingerprint keying — the fallback.** A caller that cannot declare a turn
boundary (a scheduled job, a CLI, a test driving ``dispatch`` directly) gets::

    key = "<turn_key>#<tool_name>#h<sha256(canonical args)[:16]>"

which needs no coordination at all but is only stable if the arguments are
byte-identical. The ``n`` / ``h`` marker in the key says which discipline
produced it, so the weaker one is never mistaken for the stronger one in a
database or a log.

Why positional keying is not the call counter that ``D18`` rejected
-------------------------------------------------------------------
``D18`` rejected a counter because "it has to be reset exactly once per turn,
and if the transport ever forgets, replay protection silently disappears". Two
things changed:

* The reset is no longer a separate thing to remember. :func:`turn_scope` is a
  context manager entered in the same block that claims the update, and leaving
  it discards the counters. There is no path that runs a turn without one.
* Forgetting is no longer silent. Outside a scope this module does not fall back
  to a *stale* counter — it falls back to fingerprint keying and marks the key
  ``h``. A missing scope degrades to the old behaviour rather than to no
  protection.

The residual risk of positional keying is misalignment: if the re-run's Nth call
of a tool is a *different* call from the original's Nth, the key collides with a
stored result that answers a different question. That is caught, not applied —
the stored ``request_fingerprint`` is compared on every collision and a mismatch
is refused with ``IDEMPOTENCY_KEY_REUSED``. Misalignment fails closed.

The replay lock
---------------
A scope opened with ``replay=True`` (the transport is re-running an update it has
already run) additionally refuses to create **any** new effect: a mutating call
whose key has no stored counterpart is refused rather than executed. Without
this, a re-run that makes *more* mutating calls than the original would apply the
extra ones, which is the same double-apply by another route. Reads are
unaffected, so the model can still find out what happened and tell the owner.

The protocol
------------
``INSERT INTO idempotency_keys(...)`` runs **inside the same transaction as the
effect it protects**. A replay hits the PRIMARY KEY and raises
``IntegrityError``; we then read the stored result and return it verbatim. There
is no check-then-act window. See ``docs/DOMAIN.md`` §7.

Same key, different payload
---------------------------
Refused with ``IDEMPOTENCY_KEY_REUSED``. We deliberately do **not** return the
stored result: the stored result answers a different question, and handing it
back would report success for work that was never done. Fail closed, and tell
the model to re-read state before saying anything to the owner.

Keys the model minted itself
----------------------------
``registry.dispatch`` accepts an explicit ``idempotency_key`` argument for
callers that are not the harness. No tool schema advertises it, but "not
advertised" is not "not accepted", and at the time nothing on the in-process MCP
path checked a schema at all — so a model that guessed the name could supply
three keys and receive stock three times. Inside a turn scope every key this
module honours must be one :func:`derive_key` issued in that scope; anything
else is refused before the transaction opens.

:mod:`kirana.tools.validate` closed the general hole later, and its
``additionalProperties`` check would reject a guessed ``idempotency_key`` as an
unknown property. ``dispatch`` still pops the argument *before* that check runs,
because "you passed an unknown field" is the wrong sentence for this one: what
the model has to be told is that replay protection belongs to the transport.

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
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from ..db import transaction
from .envelope import RefusalCode, ToolResult, refuse

__all__ = [
    "STALE_IN_PROGRESS_SECONDS",
    "TurnScope",
    "current_scope",
    "derive_key",
    "fingerprint",
    "run_idempotent",
    "scope_for",
    "turn_scope",
]

#: An ``in_progress`` row this old is assumed to be from a crashed process.
#: Under ``BEGIN IMMEDIATE`` a genuinely concurrent writer holds the write lock,
#: so a visible ``in_progress`` row is always the debris of a crash.
STALE_IN_PROGRESS_SECONDS = 300


# ---------------------------------------------------------------------------
# the turn scope
# ---------------------------------------------------------------------------


@dataclass
class TurnScope:
    """One inbound update, from the point of view of replay protection.

    Created and destroyed by the same ``with`` block, so a counter cannot outlive
    the turn it counts — which is the failure mode ``D18`` was worried about when
    it rejected a counter.
    """

    turn_key: str
    #: True when the transport is re-running an update it has already run.
    replay: bool = False
    _ordinals: dict[str, int] = field(default_factory=dict)
    #: Every key this scope minted. A key that is not in here did not come from
    #: the transport, and is refused.
    issued: set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def next_ordinal(self, tool_name: str) -> int:
        with self._lock:
            n = self._ordinals.get(tool_name, 0)
            self._ordinals[tool_name] = n + 1
            return n


#: Live scopes, keyed by ``turn_key``.
#:
#: Deliberately **not** a thread-local or a ``ContextVar``, and both were tried.
#: A ``ContextVar`` does not reach the tools at all: the Agent SDK dispatches an
#: in-process MCP call from a task it spawned when the client connected, which
#: copied its context long before any turn existed. A thread-local does reach
#: them — one event loop, one thread — but two chats run concurrently by design,
#: so "the scope on this thread" is whichever turn most recently suspended, not
#: this one, and the wrong answer there is a silent downgrade to the weaker
#: keying.
#:
#: ``turn_key`` is already the unique identity of an update — it is the primary
#: key of ``transport_updates`` — and the tool call carries it on
#: ``ToolContext.turn_key``. Looking the scope up by it needs no ambient state
#: and is correct under any concurrency model.
_scopes: dict[str, TurnScope] = {}
_scopes_lock = threading.Lock()

#: A per-thread stack of the scopes entered on this thread, used for exactly one
#: question: "is this call happening inside an agent turn at all?" That decides
#: whether an unrecognised idempotency key is a model trying to mint its own
#: (refuse) or a job/CLI/test legitimately supplying one (allow). It is a hint,
#: never the authority — the authority is ``_scopes`` above.
_local = threading.local()


def _thread_stack() -> list[TurnScope]:
    stack = getattr(_local, "stack", None)
    if stack is None:
        stack = []
        _local.stack = stack
    return stack


def current_scope() -> TurnScope | None:
    """The innermost scope entered on this thread, if any. See ``_local`` above."""
    stack = _thread_stack()
    return stack[-1] if stack else None


def scope_for(turn_key: str | None) -> TurnScope | None:
    """The live scope for ``turn_key``. The authoritative lookup."""
    if turn_key is None:
        return None
    with _scopes_lock:
        return _scopes.get(turn_key)


def _scope_that_issued(key: str) -> TurnScope | None:
    with _scopes_lock:
        for scope in _scopes.values():
            if key in scope.issued:
                return scope
    return None


@contextmanager
def turn_scope(turn_key: str | None, *, replay: bool = False) -> Iterator[TurnScope | None]:
    """Number the mutating calls of one turn. Opened by the harness, nobody else.

    ``turn_key=None`` yields ``None`` and changes nothing: a caller with no turn
    identity has no replay protection to organise, and saying so by yielding
    ``None`` is better than inventing a scope that protects nothing.
    """
    if turn_key is None:
        yield None
        return
    scope = TurnScope(turn_key=turn_key, replay=replay)
    with _scopes_lock:
        # One turn per turn_key at a time. The transport's claim already
        # guarantees this; re-entering would mean the claim leaked.
        if turn_key in _scopes:  # pragma: no cover - the claim prevents it
            raise RuntimeError(f"a turn scope for {turn_key!r} is already open")
        _scopes[turn_key] = scope
    _thread_stack().append(scope)
    try:
        yield scope
    finally:
        stack = _thread_stack()
        if scope in stack:
            stack.remove(scope)
        with _scopes_lock:
            _scopes.pop(turn_key, None)


def _canonical(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(tool_name: str, args: dict[str, Any]) -> str:
    """Stable hash of a call. Confirmation tokens are excluded — see below."""
    scrubbed = {k: v for k, v in args.items()
                if k not in ("idempotency_key",) and v is not None}
    payload = f"{tool_name}|{_canonical(scrubbed)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def derive_key(turn_key: str | None, tool_name: str, args: dict[str, Any]) -> str:
    """The per-call key. ``turn_key=None`` means no replay protection.

    Inside a :func:`turn_scope` for this ``turn_key`` the key is positional and
    therefore stable across a re-sampled re-run; outside one it falls back to the
    argument fingerprint, which is stable only if the arguments are identical.
    """
    if turn_key is None:
        return f"no-turn:{uuid.uuid4()}#{tool_name}#h{fingerprint(tool_name, args)[:16]}"

    scope = scope_for(turn_key)
    if scope is not None:
        key = f"{turn_key}#{tool_name}#n{scope.next_ordinal(tool_name)}"
        with _scopes_lock:
            scope.issued.add(key)
        return key

    return f"{turn_key}#{tool_name}#h{fingerprint(tool_name, args)[:16]}"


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
    # The scope that actually minted this key, not "whatever scope is nearby".
    scope = _scope_that_issued(key)

    if scope is None and current_scope() is not None:
        # A turn is running on this thread and this key is not one it issued —
        # most plausibly one the model guessed and passed as `idempotency_key`,
        # which no tool schema advertises but nothing on the in-process MCP path
        # validates away. That is not replay protection, it is a way around it.
        return refuse(
            tool_name, RefusalCode.INVALID_ARGUMENT,
            "That call carried an idempotency key that this turn did not issue, so it "
            "was not run and nothing was changed. Replay protection is the transport's "
            "to set, not a tool argument.",
            details={"tool": tool_name, "rejected_key": key},
            next_steps=[
                "Call the tool again with its documented arguments only.",
                "Do not pass an idempotency_key; it is not part of any tool's schema.",
            ],
        )

    with transaction(conn):
        try:
            # This update has already been run once. Every effect it is allowed
            # to have therefore already exists and can only be read back; a call
            # with no stored counterpart is *new* work, and applying it would be
            # the double-apply this module exists to prevent — reached by a
            # re-run that does more than the original did rather than by a
            # repeated key. Probe first, so the refusal happens instead of the
            # insert; the probe is inside the write transaction, so it cannot go
            # stale between the look and the leap.
            if scope is not None and scope.replay and _stored(conn, key) is None:
                return _replay_lock_refusal(tool_name, key, scope)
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


def _replay_lock_refusal(tool_name: str, key: str, scope: TurnScope) -> ToolResult:
    """A re-run of an already-run update tried to do something new. Refuse it.

    Deliberately not silent and deliberately not a success: the model is told the
    call did not happen, and told to read the current state, so what reaches the
    owner is "that message was already processed, here is where things actually
    stand" rather than a second bill.
    """
    return refuse(
        tool_name, RefusalCode.CONSTRAINT_VIOLATION,
        "This message has already been processed once, so nothing new can be applied "
        "under it. That call was not run and nothing was changed.",
        details={"tool": tool_name, "key": key, "turn_key": scope.turn_key,
                 "reason": "replay_lock"},
        next_steps=[
            ("Read the current state (get_draft_bill / find_products / "
             "get_khata_statement / get_sales_summary) before saying anything."),
            "Tell the owner what actually happened the first time.",
            "If he wants something more done, ask him to send it as a new message.",
        ],
    )


def _refusal_from(stored: dict[str, Any]):
    from .envelope import Refusal
    body = stored.get("refusal", {})
    return Refusal(
        code=RefusalCode(body.get("code", RefusalCode.CONSTRAINT_VIOLATION)),
        message=body.get("message", ""),
        details=body.get("details", {}),
        next_steps=tuple(body.get("next_steps", ())),
    )
