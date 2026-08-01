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

**``begin_turn`` is the turn boundary for idempotency too.**
:func:`kirana.tools.idempotency.turn_scope` is what makes the per-call keys
positional and therefore stable across a re-sampled re-run. ``AgentRuntime``
opens one; anything else reaching :func:`kirana.tools.dispatch` directly used to
get the weaker fingerprint keying and, with it, the double-apply the second
audit found. Production always goes through the runtime, so that was a footgun
rather than a live hole — but ``begin_turn`` is already the exact signal, so it
now arms a scope as well.

*Arms*, not *opens*, and the distinction is forced. ``AgentRuntime`` calls
``begin_turn(turn_key)`` and then opens ``turn_scope(turn_key)`` itself, and
``turn_scope`` raises on a duplicate key — so opening eagerly here would break
the one caller that was already correct. Instead ``begin_turn`` closes whatever
scope this context previously owned, and :meth:`ensure_turn_scope` — called by
``dispatch`` before it derives a key — opens one *only if nobody else has*. The
harness keeps ownership where it already had it; every other entry point gets
the same guarantee without knowing it needed to ask.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import ExitStack
from pathlib import Path

from .. import db as dbmod
from . import idempotency as idem

__all__ = ["NOTE_PREFIX", "ToolContext"]

#: Preference keys under this prefix are free text the agent wrote down in
#: conversation. They are memory, but they are not *shop facts*, and
#: :meth:`ToolContext.prefs` keeps them out of the settings so nothing can
#: render them as though the owner had configured them. See
#: :mod:`kirana.tools.preferences`.
NOTE_PREFIX = "note_"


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
        #: Idempotency turn scopes this context opened, by thread. Not
        #: thread-local, because close() has to be able to release the ones a
        #: worker thread opened — see _release_all_turn_scopes.
        self._scope_stacks: dict[int, ExitStack] = {}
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
        """Called by the transport once per inbound Telegram update.

        Also the idempotency turn boundary: any scope this context opened for the
        *previous* turn is closed here, so a counter can never outlive the turn
        it counts. See the module docstring for why the new scope is armed rather
        than opened.
        """
        self._release_turn_scope()
        self.turn_key = turn_key
        if owner_id is not None:
            self.owner_id = str(owner_id)

    # -- the idempotency turn scope ---------------------------------------

    def ensure_turn_scope(self) -> None:
        """Open a positional idempotency scope for this turn, if nobody else has.

        Called by ``registry.dispatch`` before it derives a key. Idempotent, and
        deliberately a no-op in the two cases where acting would be wrong:

        * ``turn_key is None`` — a caller with no turn identity has no replay
          protection to organise, and inventing a scope would number calls that
          nothing will ever re-run.
        * a scope for this ``turn_key`` already exists — the harness opened it
          and owns its lifetime. Opening a second one raises, which is the
          correct behaviour in ``turn_scope`` and the reason this checks first.
        """
        key = self.turn_key
        if key is None:
            return
        if getattr(self._local, "scoped_turn", None) == key:
            return
        self._release_turn_scope()
        if idem.scope_for(key) is not None:
            return  # the harness owns this turn
        stack = ExitStack()
        try:
            stack.enter_context(idem.turn_scope(key))
        except RuntimeError:  # pragma: no cover - another thread won the race
            return
        self._local.scoped_turn = key
        with self._lock:
            self._scope_stacks[threading.get_ident()] = stack

    def _release_turn_scope(self) -> None:
        """Close the scope this context opened on this thread, if any."""
        with self._lock:
            stack = self._scope_stacks.pop(threading.get_ident(), None)
        if stack is not None:
            stack.close()
        self._local.scoped_turn = None

    def _release_all_turn_scopes(self) -> None:
        """Close every scope this context opened, on any thread.

        ``close()`` runs on whichever thread is tearing the context down, but the
        concurrency tests call ``begin_turn`` from worker threads, and a scope
        those opened would otherwise sit in the module-level registry for the
        life of the process. A later turn reusing that key would then find a
        stale scope, decline to open its own, and continue its ordinals — keys
        that diverge for a reason nobody would find.
        """
        with self._lock:
            stacks = list(self._scope_stacks.values())
            self._scope_stacks.clear()
        for stack in stacks:
            stack.close()
        self._local.scoped_turn = None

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
        self._release_all_turn_scopes()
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

    def _effective(self) -> dict[str, str]:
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

    def prefs(self) -> dict[str, str]:
        """Effective **settings** for this owner: user rows shadow the ``'*'`` defaults.

        Read fresh on every call rather than cached, because a preference set in
        this turn ("always assume UPI") must apply to the next tool call in the
        same turn. It is one indexed lookup over a table with a dozen rows.

        ``note_*`` keys are deliberately **excluded** — see :meth:`notes`. This
        is the whole of the fix for audit finding M2, and it is here rather than
        in the renderer because this method is what the harness feeds into the
        per-turn ``<store_context source="database">`` block. That block asserts
        *"the owner set these"* about everything in it, sitting alongside
        ``shop_gstin``. A free-text note is not a shop fact: it is whatever the
        model wrote down in an earlier conversation, and a price the model
        invented in turn 1 must not come back in turn 9 wearing the database's
        authority. Excluding them at the source means no consumer can make that
        mistake by forgetting to filter.
        """
        return {k: v for k, v in self._effective().items()
                if not k.startswith(NOTE_PREFIX)}

    def notes(self) -> dict[str, str]:
        """Free-text ``note_*`` recall, kept apart from the settings.

        Same table, same durability, different epistemic status. Whatever
        renders these must label them as *conversation* — something that was
        said, not something the shop knows — and must never present them beside
        a GSTIN or a default tender as though they were the same kind of thing.
        """
        return {k: v for k, v in self._effective().items()
                if k.startswith(NOTE_PREFIX)}

    def pref(self, key: str, default: str | None = None) -> str | None:
        return self.prefs().get(key, default)
