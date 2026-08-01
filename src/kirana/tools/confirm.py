"""The confirmation handshake, as data rather than as trust.

Two of the brief's guardrails are "confirm **or** refuse", not "refuse": selling
below cost (clearing near-expiry stock is normal retail) and accepting a khata
payment larger than the outstanding balance (that is an advance, which is real).
Both therefore need a way for the owner to say *yes, do it anyway*.

The obvious implementation is a boolean argument — ``below_cost_ack: true`` —
and it is wrong on its own. Nothing stops the model from setting it on the first
call to avoid a refusal it has not yet shown to anybody. The acknowledgement
would then be the model's, not the owner's, which is precisely the "hoped for in
the prompt" failure mode.

So the acknowledgement is a **token the refusal issues**:

    1. the tool computes the loss and refuses with ``CONFIRMATION_REQUIRED``,
       returning ``confirm_token`` alongside the numbers;
    2. the model puts the numbers to the owner in plain language;
    3. if the owner agrees, the model calls the same tool again with the token;
    4. the tool recomputes the payload from the *current* arguments and verifies
       the HMAC. A pre-emptive acknowledgement is impossible because the model
       cannot manufacture a valid token, and a token cannot be moved to a
       different line, price or amount because those fields are inside the MAC.

The token is a keyed MAC rather than a database row so that it needs no schema
change and cannot leak state between turns. The key is per-process unless
``KIRANA_CONFIRM_SECRET`` is set; a restart mid-handshake therefore invalidates
outstanding tokens, which fails **closed** — the owner is simply asked again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any

__all__ = ["DEFAULT_TTL_SECONDS", "ConfirmKind", "issue", "verify"]

DEFAULT_TTL_SECONDS = 900  # 15 minutes: long enough to ask, short enough to expire


class ConfirmKind:
    """Namespaces, so a below-cost token cannot acknowledge an overpayment."""

    BELOW_COST = "below_cost"
    KHATA_OVERPAY = "khata_overpay"
    NEGATIVE_MARGIN = "negative_margin"
    CREDIT_LIMIT = "credit_limit"
    STOCK_WRITE_OFF = "stock_write_off"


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


def issue(kind: str, payload: dict[str, Any], *, ttl: int = DEFAULT_TTL_SECONDS,
          now: float | None = None) -> str:
    """Mint a confirmation token bound to ``kind`` and every field of ``payload``."""
    expires = int((now if now is not None else time.time()) + ttl)
    body = _canonical(kind, payload) + b"|" + str(expires).encode()
    mac = hmac.new(_secret(), body, hashlib.sha256).hexdigest()[:32]
    return f"cfm1.{expires}.{mac}"


def verify(token: str | None, kind: str, payload: dict[str, Any], *,
           now: float | None = None) -> tuple[bool, str]:
    """Check a token against the arguments of the call presenting it.

    Returns ``(valid, reason)``. ``reason`` is aimed at the model: it says
    whether to re-ask the owner or whether something changed underneath.
    """
    if not token:
        return False, "no confirmation token supplied"
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "cfm1":
        return False, "confirmation token is malformed"
    try:
        expires = int(parts[1])
    except ValueError:
        return False, "confirmation token is malformed"
    current = now if now is not None else time.time()
    if expires < current:
        return False, "confirmation token has expired; ask the owner again"

    body = _canonical(kind, payload) + b"|" + str(expires).encode()
    expected = hmac.new(_secret(), body, hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, parts[2]):
        return False, (
            "confirmation token does not match this request — the quantity, "
            "price or amount changed since the owner was asked"
        )
    return True, "ok"
