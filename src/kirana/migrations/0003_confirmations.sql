-- Confirmation nonces: one "yes" from the owner buys exactly one act.
--
-- Why this table exists, and why the earlier design was wrong
-- ===========================================================
-- The confirmation handshake (docs/DECISIONS.md D52) was a bare keyed MAC over
-- {kind, payload, expiry}. That binds the *shape of the act* — this SKU, this
-- quantity, this loss — and it does so well: a token minted for 2 packets does
-- not authorise 30. What it does not bind is **how many times**, and **when**.
--
-- Two holes followed, both found by the second adversarial audit:
--
--   C2  A write-off token is valid for its whole 15-minute life and is never
--       recorded as spent. `adjust_stock` is destructive and *not* idempotent —
--       each call posts another movement — so one "yes, write off 2 packets"
--       authorised an unbounded number of two-packet write-offs until the token
--       expired. The overpayment and credit-limit tokens happen to be safe,
--       because their payloads carry the balance and so self-invalidate the
--       moment the balance moves; the one destructive act was the one with no
--       state in the MAC. Safety by coincidence is not safety.
--
--   C3  The refusal hands the model a valid token, and the SDK loop lets it call
--       again in the same turn. So the model could take a BELOW_COST refusal and
--       immediately re-call with the token it was just given, and the owner
--       never saw a word of it. The handshake completed with nobody asked. That
--       made "the model puts the numbers to the owner" a rule living in a skill
--       file — a business rule in the prompt, guarding a guardrail.
--
-- D52 rejected "a nonce row in a new table" on the grounds that it needed a
-- migration and would leak state across turns. The first objection no longer
-- stands (this is that migration). The second was backwards: leaking exactly one
-- fact across turns — *this token was issued in turn X and has not been spent* —
-- is the whole point. A stateless MAC cannot know either thing.
--
-- What the row records
-- --------------------
--   nonce              32 hex chars of CSPRNG, inside the MAC, so a token cannot
--                      be pointed at a different row.
--   kind / payload     what was authorised, for the audit trail and for a
--                      readable refusal. The MAC is still the authority; these
--                      are for humans reading the table afterwards.
--   issued_turn_key    the Telegram update that produced the refusal. Redemption
--                      in that same turn is refused: the owner cannot have
--                      answered a question that was asked in the same message.
--   redeemed_at        set once, in the same transaction as the effect. If the
--                      effect rolls back, so does the redemption, and the token
--                      is still good — which is correct: nothing happened.
--
-- Not a WITHOUT ROWID table: rows are short-lived and pruned opportunistically,
-- so the rowid overhead is irrelevant and STRICT typing matters more.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS confirmations (
    nonce             TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    issued_turn_key   TEXT,
    issued_by         TEXT,
    issued_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    expires_at        INTEGER NOT NULL,
    redeemed_at       TEXT,
    redeemed_turn_key TEXT,

    CHECK (length(nonce) = 32),
    CHECK (kind <> ''),
    -- A redemption must name the turn that spent it, even if that turn is the
    -- string 'no-turn' (a CLI or a test with no transport). Recording NULL there
    -- would make "unspent" and "spent outside a turn" indistinguishable.
    CHECK (redeemed_at IS NULL OR redeemed_turn_key IS NOT NULL)
) STRICT;

-- Redemption is a single UPDATE guarded by `redeemed_at IS NULL`, so a replay
-- inside the same write transaction changes zero rows and the tool refuses. This
-- index is for the opportunistic prune, not for the hot path (the hot path is
-- the primary key).
CREATE INDEX IF NOT EXISTS ix_confirmations_expiry ON confirmations(expires_at);
