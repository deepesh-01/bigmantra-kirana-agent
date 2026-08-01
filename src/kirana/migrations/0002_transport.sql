-- Transport-owned state. Nothing here is domain data.
--
-- Two tables, both of which exist because the *transport* has durability
-- requirements the domain layer does not:
--
--   transport_updates  Telegram redelivers an update when the poll that carried
--                      it was never acknowledged. The tool layer already makes a
--                      replayed update harmless (idempotency_keys), but harmless
--                      is not free: a redelivered message would still spend a
--                      model call and still emit a second reply to the owner.
--                      This table stops the turn before it starts. It is on disk
--                      rather than in a set in memory because a process restart
--                      is precisely when Telegram redelivers.
--
--   agent_sessions     The Claude Agent SDK session id for a chat. Conversation
--                      only — no stock, no khata, no preferences. `/new` deletes
--                      the row and nothing else, which is what makes hard part #9
--                      true by construction rather than by discipline.
--
-- These live in the same database file as the domain tables on purpose: one
-- file, one volume, one backup, one restore. They are kept in their own
-- migration so the layer boundary is still legible in the schema.

CREATE TABLE IF NOT EXISTS transport_updates (
    -- 'tg:<chat_id>:<update_id>' — the same string that becomes ToolContext.turn_key
    -- and therefore the prefix of every idempotency key the turn produces. One
    -- identifier spans both seams, so a claim here and a replay in the tool layer
    -- cannot disagree about what "the same update" means.
    turn_key     TEXT PRIMARY KEY,
    source       TEXT NOT NULL CHECK (source IN ('telegram', 'console')),
    update_id    INTEGER,
    chat_id      TEXT NOT NULL,
    owner_id     TEXT,
    status       TEXT NOT NULL CHECK (status IN ('in_progress', 'done', 'failed')),
    received_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    completed_at TEXT,
    note         TEXT
) STRICT;

-- Telegram update ids are unique per bot, so this is a second, independent lock
-- on the same fact — it holds even if the turn_key format ever changes.
CREATE UNIQUE INDEX IF NOT EXISTS ux_transport_updates_source_update
    ON transport_updates(source, update_id) WHERE update_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_transport_updates_chat
    ON transport_updates(chat_id, received_at);

CREATE TABLE IF NOT EXISTS agent_sessions (
    chat_id    TEXT PRIMARY KEY,
    session_id TEXT,
    owner_id   TEXT,
    turns      INTEGER NOT NULL DEFAULT 0 CHECK (turns >= 0),
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;
