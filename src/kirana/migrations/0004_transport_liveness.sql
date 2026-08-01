-- Transport-owned state, second pass. Both changes answer an audit finding
-- about the seam between the Telegram transport and the tool layer.
--
--   transport_updates.claimed_by
--       Who is holding an `in_progress` claim. A timer cannot tell "the process
--       that is running right now claimed this" from "a dead process claimed
--       this": a crashed worker restarts in seconds and Telegram redelivers
--       immediately, so a ten-minute staleness window is never reached on a
--       realistic crash timeline and the redelivery is silently swallowed.
--       An instance id can tell them apart in one comparison, with no timer at
--       all. Deployment runs exactly one poller (fly.toml, auto-stop off), so a
--       claim held by an instance id that is not ours is, by construction, debris
--       from a process that is gone.
--
--       Nullable because rows written before this migration have no id. A NULL
--       claimed_by on an `in_progress` row is treated as "not ours", which is
--       the safe reading: it predates this process.
--
--   chat_resets
--       `/new` and an in-flight turn race. `/new` deletes the agent_sessions
--       row; the turn that was already running then finishes and re-inserts it,
--       so the owner is told the conversation was cleared and the next message
--       silently resumes the old one. A lock cannot fix this without making
--       `/new` wait up to the turn timeout for its reply.
--
--       Instead every chat carries a monotonic epoch. `/new` bumps it and
--       deletes the session row in ONE transaction; a turn remembers the epoch
--       it started under and its session write is conditional on that epoch
--       still being current, inside the same write transaction that would do the
--       insert. The late write becomes a no-op rather than a resurrection. This
--       is the same shape as the idempotency guard: the check lives inside the
--       transaction that performs the effect, not before it.
--
--       Rows are never deleted, so the epoch never goes backwards and a `/new`
--       cannot be undone by a turn that outlived it.

-- Order matters: `ALTER TABLE ... ADD COLUMN` is the one statement in this
-- repository's migrations that has no `IF NOT EXISTS` form, so it goes last.
-- A half-applied run then leaves only re-runnable statements behind it.

CREATE TABLE IF NOT EXISTS chat_resets (
    chat_id  TEXT PRIMARY KEY,
    epoch    INTEGER NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    reset_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

ALTER TABLE transport_updates ADD COLUMN claimed_by TEXT;
