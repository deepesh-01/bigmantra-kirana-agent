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

4. **A refusal that puts a closed choice to the owner says so, in the owner's
   words.** ``owner_choices`` is a short, closed list of phrasings the owner
   could have typed — *"Bill 100 packets instead"*, *"Leave it off the bill"*.
   It is separate from ``next_steps`` on purpose and the distinction is
   load-bearing: see :data:`Refusal.owner_choices`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..money import format_paise

__all__ = [
    "MAX_CHOICE_LABEL_CHARS",
    "MAX_OWNER_CHOICES",
    "ONE_WAY_DOOR_CODES",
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
    #: A *possible* duplicate: the proposed name is one or two letters from
    #: something already on the shelf. Not the same refusal as the exact one
    #: above, because the answer is different — that one is "you already have
    #: this", this one is a question only the owner can settle.
    POSSIBLE_DUPLICATE = "POSSIBLE_DUPLICATE"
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


# ---------------------------------------------------------------------------
# owner_choices — the closed set, in the owner's words
# ---------------------------------------------------------------------------

#: More than three is a menu, and a menu is the thing the brief calls an
#: automatic fail wearing a nicer skin. The transport caps at three as well;
#: this is the earlier of the two, and it is a constant rather than a setting.
MAX_OWNER_CHOICES = 3

#: Deliberately tighter than the transport's own 48. A label is a sentence the
#: owner could have typed at the counter; anything longer is a paragraph, and a
#: paragraph on a button gets truncated on a narrow phone into something the
#: owner did not agree to.
MAX_CHOICE_LABEL_CHARS = 35

#: Refusals that guard a **one-way door**, which never carry ``owner_choices``
#: even though each is a perfectly good closed set. Destroying stock, closing
#: the books, voiding an issued invoice, allowing a sale past a credit limit and
#: banking an overpayment are all acts that cannot be walked back by editing a
#: draft. The tokens and the turn boundary still hold either way — a tap arrives
#: as its own Telegram update, so D117 is untouched — but the few seconds of
#: typing "haan" is the last human checkpoint before an irreversible act, and a
#: mis-tap while scrolling is a real thing on a phone. Enumerated here, and a
#: surface test sweeps every refusal the suite can reach to prove none of them
#: acquires a keyboard by accident.
ONE_WAY_DOOR_CODES: frozenset[str] = frozenset({
    "STOCK_WRITE_OFF",
    "CONFIRMATION_REQUIRED",
    "KHATA_OVERPAY",
    "CREDIT_LIMIT",
})


def _clean_choices(choices: Any) -> tuple[str, ...]:
    """Normalise an authored choice set, or drop it entirely.

    Never raises and never truncates a label: a mangled button is worse than no
    button, so anything that fails the contract removes the *whole* set and the
    owner is left with the composer, which always works. The strictness lives in
    ``TestOwnerChoices`` instead, where a developer typo is a red test rather
    than a silently missing keyboard in production.
    """
    if not choices:
        return ()
    seen: list[str] = []
    for choice in choices:
        label = str(choice).strip()
        if not label or label in seen:
            continue
        if len(label) > MAX_CHOICE_LABEL_CHARS:
            return ()
        # Two of these labels interpolate owner-typed text — "Open a page for
        # {name}" on both unknown-customer refusals — so the contents are not
        # all author-controlled. A newline or a tab inside a label renders as a
        # squashed or truncated button, and on a tap the whole string is
        # replayed as the owner's own words, which would put a multi-line
        # message into his mouth. Length was already checked; control
        # characters were not.
        if any(ch.isspace() and ch != " " for ch in label):
            return ()
        seen.append(label)
    # One option is not a choice; more than the cap is a menu.
    if len(seen) < 2 or len(seen) > MAX_OWNER_CHOICES:
        return ()
    return tuple(seen)


def _offer_step(choices: tuple[str, ...]) -> str:
    """The ``next_step`` that keeps the prose and the buttons in step.

    Generated *with* the set rather than written at each call site, so the two
    cannot drift. A button offering an option the message never mentioned is
    worse than no button, and since the tool does not write the prose this is
    the strongest thing it can do about it — the transport's half is structural,
    because buttons are attached to the reply that was already sent.
    """
    return ("Put exactly these options to the owner, in these words, and end your turn "
            "there: " + " / ".join(f"'{c}'" for c in choices) + ".")


@dataclass(frozen=True, slots=True)
class Refusal:
    """A structured no.

    ``next_steps`` and ``owner_choices`` are **not** two renderings of the same
    thing, and conflating them was the bug that kept the inline-keyboard feature
    switched off:

    ``next_steps``
        Imperatives addressed to *the model*, written by the tool author. They
        name tools, they name arguments, and they describe protocol —
        *"call add_bill_lines again with the same line plus confirm_token"*.
        Putting one on a button would make the tool-name leak the live run was
        criticised for (F1) into permanent UI, and replaying one as the owner's
        words would have the transport manufacturing the meaning of a
        confirmation.

    ``owner_choices``
        A closed set of sentences **the owner could have typed**, in shop
        vocabulary, with no tool name, no SKU code and no field name in them.
        The transport may render them as buttons; on a tap it replays the label
        verbatim as an ordinary message through a normal turn, so a tapped
        option and a typed one are the same input.

    The field is **absent** unless a genuine closed set exists. That is not
    tidiness: an empty list on every refusal would be a claim that a decision
    was on offer and happened to have no options, and it would add a line of
    noise to thirty refusal paths the model has to read.
    """

    code: RefusalCode
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    next_steps: tuple[str, ...] = ()
    owner_choices: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        out = {
            "code": str(self.code),
            "message": self.message,
            "details": self.details,
            "next_steps": list(self.next_steps),
        }
        if self.owner_choices:
            out["owner_choices"] = list(self.owner_choices)
        return out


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
           next_steps: list[str] | tuple[str, ...] = (),
           owner_choices: list[str] | tuple[str, ...] = ()) -> ToolResult:
    """Build a refusal. ``owner_choices`` is normalised, never trusted verbatim.

    A choice set on a one-way-door code is dropped here rather than at the call
    site, so the rule holds for a tool written next year by someone who never
    read :data:`ONE_WAY_DOOR_CODES`.
    """
    clean = () if str(code) in ONE_WAY_DOOR_CODES else _clean_choices(owner_choices)
    steps = tuple(next_steps)
    if clean:
        steps = (*steps, _offer_step(clean))
    return ToolResult(
        tool=tool, ok=False,
        refusal=Refusal(code, message, details or {}, steps, clean),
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
