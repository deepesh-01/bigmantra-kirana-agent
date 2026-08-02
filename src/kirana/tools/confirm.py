"""The confirmation handshake, as data rather than as trust.

Several of the brief's guardrails are "confirm **or** refuse", not "refuse":
selling below cost (clearing near-expiry stock is normal retail), accepting a
khata payment larger than the outstanding balance (that is an advance, which is
real), destroying stock, closing the books, voiding an issued invoice. Each
therefore needs a way for the owner to say *yes, do it anyway*.

The obvious implementation is a boolean argument — ``below_cost_ack: true`` —
and it is wrong on its own. Nothing stops the model from setting it on the first
call to avoid a refusal it has not yet shown to anybody. The acknowledgement
would then be the model's, not the owner's, which is precisely the "hoped for in
the prompt" failure mode.

So the acknowledgement is a **token the refusal issues**:

    1. the tool computes the consequence and refuses, returning ``confirm_token``
       alongside the numbers;
    2. the model puts the numbers to the owner in plain language and *stops*;
    3. the owner answers, which is a new Telegram update and therefore a new
       turn;
    4. the model calls the same tool again with the token, and the tool checks
       four things before it lets the write through.

The four checks, and the hole each one closes
---------------------------------------------
**1. The MAC.** The token is an HMAC over ``{kind, payload, expiry, nonce}``.
The payload is recomputed from the *current* arguments, so a token cannot be
moved to a different line, quantity, price or amount, and the model cannot
manufacture one. ``kind`` namespaces it, so a below-cost token cannot
acknowledge an overpayment.

**2. Expiry.** Fifteen minutes: long enough to ask, short enough that an
abandoned conversation does not leave a live authorisation lying around.

**3. Single use.** The nonce is a row in ``confirmations``, and redemption is an
``UPDATE ... WHERE redeemed_at IS NULL`` inside the same transaction as the
effect. This is the fix for audit finding **C2**: previously a write-off token
was a pure MAC with no state, so "yes, write off 2 packets" authorised *any
number* of two-packet write-offs for the next fifteen minutes. ``adjust_stock``
is destructive and not idempotent, so that was the one guardrail where replay
actually destroyed something. The redemption is inside the effect's transaction
on purpose: if the write rolls back, the token is unspent again, because nothing
happened.

**4. A different turn.** The refusal hands the model a *valid* token, and the
SDK agent loop lets it call the same tool again without emitting a word to the
owner. That is audit finding **C3**: the handshake could complete with the owner
never seeing it, and the only thing standing in the way was a sentence in a skill
file — a business rule in the prompt, guarding the guardrail the brief names. So
the row records the ``turn_key`` that issued it, and redemption in that same turn
is refused. One Telegram update in, one answer out: if the owner has genuinely
answered, that answer is a *new* update with a new turn key. This is the closest
the tool layer can get to observing "the owner was actually asked" — the tool
cannot read the chat, but it can insist that a round trip happened.

Honest statement of what this does and does not prove
-----------------------------------------------------
It does **not** prove the model asked a good question, or any question. It
proves that the token was issued in one inbound message and redeemed in a
*later* one, and that it was redeemed at most once. A model that stays silent for
a turn and then redeems on the owner's next unrelated message would still get
through; nothing short of reading the outbound text can close that, and reading
the outbound text is not something a tool can do. What is closed is the case
that actually occurs — the model looping inside a single turn, refusal to
redemption, with nothing sent.

Keys and restarts
-----------------
The signing key is per-process unless ``KIRANA_CONFIRM_SECRET`` is set. A restart
mid-handshake therefore invalidates outstanding tokens even though their rows
survive, which fails **closed** — the owner is simply asked again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from typing import Any

__all__ = [
    "DEFAULT_TTL_SECONDS",
    "ConfirmKind",
    "issue",
    "verify",
]

DEFAULT_TTL_SECONDS = 900  # 15 minutes: long enough to ask, short enough to expire

#: Spent and expired rows are pruned opportunistically at issue time. A day's
#: grace keeps a recently-spent token explainable ("that confirmation was already
#: used") rather than merely unknown.
_PRUNE_AFTER_SECONDS = 86_400

#: What a turn key of ``None`` is recorded as. A CLI or a test with no transport
#: has no turn scope; storing the sentinel rather than NULL keeps "unspent" and
#: "spent outside a turn" distinguishable, and keeps the same-turn rule total:
#: two calls that both have no turn are, as far as anything here can tell, the
#: same turn, and the second is refused.
NO_TURN = "no-turn"


class ConfirmKind:
    """Namespaces, so a below-cost token cannot acknowledge an overpayment."""

    BELOW_COST = "below_cost"
    KHATA_OVERPAY = "khata_overpay"
    NEGATIVE_MARGIN = "negative_margin"
    CREDIT_LIMIT = "credit_limit"
    STOCK_WRITE_OFF = "stock_write_off"
    DAY_CLOSE = "day_close"
    VOID_INVOICE = "void_invoice"
    DUPLICATE_PRODUCT = "duplicate_product"


_ENV_KEY = "KIRANA_CONFIRM_SECRET"
_process_secret: bytes | None = None


def _secret() -> bytes:
    global _process_secret
    env = os.environ.get(_ENV_KEY)
    if env:
        return env.encode("utf-8")
    if _process_secret is None:
        _process_secret = secrets.token_bytes(32)
    return _process_secret


def _canonical(kind: str, payload: dict[str, Any]) -> bytes:
    """Stable bytes for the MAC. Sorted keys, no whitespace, ints stay ints."""
    return json.dumps(
        {"kind": kind, "payload": payload},
        sort_keys=True, separators=(",", ":"), default=str,
    ).encode("utf-8")


def _mac(kind: str, payload: dict[str, Any], expires: int, nonce: str) -> str:
    body = b"|".join((_canonical(kind, payload), str(expires).encode(), nonce.encode()))
    return hmac.new(_secret(), body, hashlib.sha256).hexdigest()[:32]


def _scope(turn_key: str | None) -> str:
    return turn_key or NO_TURN


def issue(kind: str, payload: dict[str, Any], *, conn: sqlite3.Connection,
          turn_key: str | None, actor: str | None = None,
          ttl: int = DEFAULT_TTL_SECONDS, now: float | None = None) -> str:
    """Mint a single-use token bound to ``kind``, every field of ``payload``, and this turn.

    Writes the nonce row inside whatever transaction the calling tool is running
    in. A refusal does not roll that transaction back (``run_idempotent`` returns
    the refusal rather than raising), so the row is committed and the token is
    real by the time the model sees it.
    """
    moment = now if now is not None else time.time()
    expires = int(moment + ttl)
    nonce = secrets.token_hex(16)

    conn.execute(
        "DELETE FROM confirmations WHERE expires_at < ?",
        (int(moment) - _PRUNE_AFTER_SECONDS,),
    )
    conn.execute(
        "INSERT INTO confirmations(nonce, kind, payload_json, issued_turn_key,"
        " issued_by, expires_at) VALUES (?,?,?,?,?,?)",
        (nonce, kind,
         json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str),
         _scope(turn_key), actor, expires),
    )
    return f"cfm2.{expires}.{nonce}.{_mac(kind, payload, expires, nonce)}"


def verify(token: str | None, kind: str, payload: dict[str, Any], *,
           conn: sqlite3.Connection, turn_key: str | None,
           now: float | None = None) -> tuple[bool, str]:
    """Check and **spend** a token against the arguments of the call presenting it.

    Returns ``(valid, reason)``. ``reason`` is aimed at the model: it says
    whether to re-ask the owner, whether something changed underneath, or
    whether it has just tried to answer its own question.

    A successful verify marks the nonce spent in the same transaction as the
    effect the caller is about to apply. Callers therefore must not call this
    speculatively: verify only at the point where a ``True`` means the write
    goes ahead.
    """
    if not token:
        return False, "no confirmation token supplied"
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "cfm2":
        return False, "confirmation token is malformed"
    try:
        expires = int(parts[1])
    except ValueError:
        return False, "confirmation token is malformed"
    nonce, mac = parts[2], parts[3]
    if len(nonce) != 32:
        return False, "confirmation token is malformed"

    current = now if now is not None else time.time()
    if expires < current:
        return False, "confirmation token has expired; ask the owner again"

    if not hmac.compare_digest(_mac(kind, payload, expires, nonce), mac):
        return False, (
            "confirmation token does not match this request — the quantity, "
            "price or amount changed since the owner was asked"
        )

    row = conn.execute(
        "SELECT issued_turn_key, redeemed_at, redeemed_turn_key FROM confirmations"
        " WHERE nonce = ? AND kind = ?", (nonce, kind)).fetchone()
    if row is None:
        return False, (
            "this till has no record of issuing that confirmation — it was either "
            "never issued here or the till has been restarted; ask the owner again"
        )
    if row["redeemed_at"] is not None:
        return False, (
            f"that confirmation was already used at {row['redeemed_at']}. One "
            f"confirmation covers one action; if the owner wants it done again, "
            f"ask again"
        )
    if row["issued_turn_key"] == _scope(turn_key):
        return False, (
            "this confirmation was issued by the refusal in this same message, so "
            "the owner has not answered it yet. Put the numbers to them in plain "
            "words and wait for their reply before sending the token back"
        )

    spent = conn.execute(
        "UPDATE confirmations SET redeemed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
        " redeemed_turn_key=? WHERE nonce=? AND redeemed_at IS NULL",
        (_scope(turn_key), nonce),
    )
    if spent.rowcount != 1:  # pragma: no cover - serialised by BEGIN IMMEDIATE
        return False, "that confirmation was used by another request; ask the owner again"
    return True, "ok"
