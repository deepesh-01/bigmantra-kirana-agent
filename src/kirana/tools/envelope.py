"""The result contract every tool returns.

Tool results are read by a language model and become the shopkeeper's reply, so
the shape of a result is a *design surface*, not plumbing. Three rules:

1. **A refusal explains what to do next.** ``{"ok": false}`` carries a machine
   code, a plain sentence, the numbers that caused it, and ``next_steps`` —
   instructions aimed at the model ("only 6 packets in stock; ask the owner
   whether to bill 6 or drop the line, then call add_bill_lines again"). A bare
   exception string makes the model improvise, which is how invented prices get
   into replies.

2. **Every money figure appears twice**: ``*_paise`` (integer, for any further
   tool call) and ``*_display`` (``"₹56.00"``, Indian grouping, for quoting
   verbatim). The model never formats or adds up money — if it did, the design
   would be wrong. Same for quantities: ``qty_base`` plus ``qty_display``
   ("6 packets (70 g each)").

3. **Ambiguity is a success, not an error.** A lookup that matches two SKUs
   returns ``ok: true`` with ``resolution: "ambiguous"`` and both candidates.
   The model asks the question. A tool that guessed, or that raised, would move
   that decision out of the model — which the brief explicitly forbids.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..money import format_paise

__all__ = [
    "Refusal",
    "RefusalCode",
    "ToolResult",
    "money",
    "ok",
    "refuse",
    "to_mcp",
]


class RefusalCode(StrEnum):
    """Every way a tool can say no.

    The set is closed and enumerated so the skill files can describe recovery
    for each one, and so a test can assert that a guard fired for the *right*
    reason rather than merely that something failed.
    """

    # --- lookup / grounding -------------------------------------------------
    UNKNOWN_PRODUCT = "UNKNOWN_PRODUCT"
    UNKNOWN_CUSTOMER = "UNKNOWN_CUSTOMER"
    UNKNOWN_BILL = "UNKNOWN_BILL"
    AMBIGUOUS_PRODUCT = "AMBIGUOUS_PRODUCT"
    AMBIGUOUS_CUSTOMER = "AMBIGUOUS_CUSTOMER"

    # --- quantities and units ----------------------------------------------
    BAD_QUANTITY = "BAD_QUANTITY"
    AMBIGUOUS_QUANTITY = "AMBIGUOUS_QUANTITY"

    # --- money --------------------------------------------------------------
    BAD_AMOUNT = "BAD_AMOUNT"
    TENDER_MISMATCH = "TENDER_MISMATCH"

    # --- the guardrails the brief names ------------------------------------
    INSUFFICIENT_STOCK = "INSUFFICIENT_STOCK"      # advisory, at draft time
    OVERSELL_REFUSED = "OVERSELL_REFUSED"          # the guard, inside finalize
    BELOW_COST = "BELOW_COST"
    ABOVE_MRP = "ABOVE_MRP"
    NEGATIVE_MARGIN = "NEGATIVE_MARGIN"
    STOCK_WRITE_OFF = "STOCK_WRITE_OFF"
    KHATA_NO_BALANCE = "KHATA_NO_BALANCE"
    KHATA_OVERPAY = "KHATA_OVERPAY"
    CREDIT_LIMIT = "CREDIT_LIMIT"

    # --- bill lifecycle -----------------------------------------------------
    BILL_NOT_DRAFT = "BILL_NOT_DRAFT"
    BILL_EMPTY = "BILL_EMPTY"
    LINE_NOT_ON_BILL = "LINE_NOT_ON_BILL"
    DAY_CLOSED = "DAY_CLOSED"
    OPEN_DRAFTS = "OPEN_DRAFTS"
    ALREADY_CLOSED = "ALREADY_CLOSED"

    # --- catalogue ----------------------------------------------------------
    DUPLICATE_PRODUCT = "DUPLICATE_PRODUCT"
    DUPLICATE_CUSTOMER = "DUPLICATE_CUSTOMER"
    HSN_REQUIRED = "HSN_REQUIRED"
    NOT_A_GST_SLAB = "NOT_A_GST_SLAB"
    UNKNOWN_PREFERENCE = "UNKNOWN_PREFERENCE"

    # --- confirmation handshake --------------------------------------------
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    CONFIRMATION_INVALID = "CONFIRMATION_INVALID"

    # --- idempotency / concurrency -----------------------------------------
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"
    BUSY = "BUSY"

    # --- generic ------------------------------------------------------------
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    CONSTRAINT_VIOLATION = "CONSTRAINT_VIOLATION"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True, slots=True)
class Refusal:
    code: RefusalCode
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    next_steps: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": str(self.code),
            "message": self.message,
            "details": self.details,
            "next_steps": list(self.next_steps),
        }


@dataclass(frozen=True, slots=True)
class ToolResult:
    """What a tool hands back. Serialised to JSON text for the model."""

    tool: str
    ok: bool
    data: dict[str, Any] | None = None
    refusal: Refusal | None = None
    warnings: tuple[dict[str, Any], ...] = ()
    replayed: bool = False

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "tool": self.tool}
        if self.replayed:
            # A redelivered Telegram update. The model should report the
            # original outcome, not claim it just did the work again.
            out["replayed"] = True
            out["replay_note"] = (
                "This is the stored result of an earlier identical call "
                "(Telegram redelivered the message). Nothing was applied twice."
            )
        if self.ok:
            out["data"] = self.data or {}
        else:
            assert self.refusal is not None
            out["refusal"] = self.refusal.as_dict()
        if self.warnings:
            out["warnings"] = list(self.warnings)
        return out

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, default=str)


def ok(tool: str, data: dict[str, Any], *, warnings: list[dict[str, Any]] | None = None,
       replayed: bool = False) -> ToolResult:
    return ToolResult(tool=tool, ok=True, data=data,
                      warnings=tuple(warnings or ()), replayed=replayed)


def refuse(tool: str, code: RefusalCode, message: str, *,
           details: dict[str, Any] | None = None,
           next_steps: list[str] | tuple[str, ...] = ()) -> ToolResult:
    return ToolResult(
        tool=tool, ok=False,
        refusal=Refusal(code, message, details or {}, tuple(next_steps)),
    )


def money(paise: int | None) -> dict[str, Any]:
    """The standard money pair: integer paise plus a quotable ₹ string.

    >>> money(5600)
    {'paise': 5600, 'display': '₹56.00'}
    """
    if paise is None:
        return {"paise": None, "display": None}
    return {"paise": int(paise), "display": format_paise(int(paise))}


def to_mcp(result: ToolResult) -> dict[str, Any]:
    """Wrap a :class:`ToolResult` in the MCP content envelope the SDK expects.

    ``is_error`` is set for refusals so the CLI surfaces them as tool errors and
    the model cannot skim past one — but the body is still the structured
    refusal, so the model has everything it needs to ask the owner a question
    instead of apologising vaguely.
    """
    return {
        "content": [{"type": "text", "text": result.to_json()}],
        "is_error": not result.ok,
    }
