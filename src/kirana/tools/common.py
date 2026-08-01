"""Shared helpers for the tool layer. Not tools themselves.

Nothing here decides anything a shopkeeper would recognise as a decision — that
is the model's job. This module does the mechanical work every tool repeats:
turning owner-typed money and quantity strings into integers, turning a
``products`` row into the shape a reply can quote from, and turning a SQLite
constraint failure into a refusal the model can act on.

The constraint translator is the load-bearing piece. ``docs/DOMAIN.md`` §10
lists thirty-odd business rules enforced by CHECKs and triggers; when one fires
the tool layer must not surface ``sqlite3.IntegrityError: CHECK constraint
failed: bill_items`` to a shopkeeper. :func:`translate_db_error` maps the
database's own message back to the business rule it encodes, so the guard stays
in the database and the *explanation* is still good.
"""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any

from ..gst import GST_SLABS_BP, bp_to_percent_str
from ..money import AmountParseError, div_round_half_up, format_paise, parse_amount
from ..units import (
    AmbiguousUnitError,
    Dimension,
    ProductUnitSpec,
    ResolvedQuantity,
    UnitError,
    format_base,
    resolve_quantity,
)
from .envelope import RefusalCode, ToolResult, money, refuse

__all__ = [
    "MONEY_ARG_HINT",
    "cogs_for",
    "fy_label",
    "normalize_name",
    "parse_money_arg",
    "product_card",
    "resolve_qty",
    "spec_of",
    "stock_card",
    "translate_db_error",
]

MONEY_ARG_HINT = (
    "Money arguments are rupee strings as the owner says them: \"62\", \"₹1,234.50\", "
    "\"rs 500\". Results always carry integer paise plus a formatted ₹ string."
)


def normalize_name(text: str) -> str:
    """Same normalisation the catalogue was seeded with."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def fy_label(iso_date: str) -> str:
    """Indian financial year label. 1 Apr - 31 Mar. ``'2026-08-01' -> '2026-27'``."""
    year, month = int(iso_date[0:4]), int(iso_date[5:7])
    start = year if month >= 4 else year - 1
    return f"{start}-{(start + 1) % 100:02d}"


# ---------------------------------------------------------------------------
# argument coercion
# ---------------------------------------------------------------------------


def parse_money_arg(value: Any, field: str) -> int | ToolResult:
    """Owner-typed rupees -> integer paise, or a refusal.

    Accepts the strings a person types. Numbers are routed through ``str()`` so
    they land in :func:`kirana.money.parse_amount`'s ``Decimal`` path — a float
    that cannot be written in two decimals (``0.1 + 0.2``) is *rejected* rather
    than silently rounded, which is the correct behaviour for money.
    """
    if value is None:
        return refuse("", RefusalCode.BAD_AMOUNT, f"{field} is required.")
    try:
        return parse_amount(value if isinstance(value, str) else str(value))
    except AmountParseError as exc:
        return refuse(
            "", RefusalCode.BAD_AMOUNT, f"{field}: {exc}",
            details={"field": field, "given": value},
            next_steps=[f"Ask the owner to restate the amount. {MONEY_ARG_HINT}"],
        )


def parse_slab_arg(value: Any) -> int | ToolResult:
    """``12`` / ``"12%"`` / ``"12.0"`` -> 1200 basis points, or a refusal."""
    if value is None:
        return refuse("", RefusalCode.NOT_A_GST_SLAB, "gst_rate_percent is required.")
    text = str(value).strip().rstrip("%").strip()
    try:
        bp_dec = Decimal(text) * 100
        if bp_dec != bp_dec.to_integral_value():
            raise InvalidOperation
        bp = int(bp_dec)
    except (InvalidOperation, ValueError, ArithmeticError):
        return refuse(
            "", RefusalCode.NOT_A_GST_SLAB,
            f"{value!r} is not a readable GST rate.",
            details={"valid_slabs": [bp_to_percent_str(b) for b in sorted(GST_SLABS_BP)]},
        )
    if bp not in GST_SLABS_BP:
        return refuse(
            "", RefusalCode.NOT_A_GST_SLAB,
            f"{bp_to_percent_str(bp)} is not a GST slab.",
            details={"given_bp": bp,
                     "valid_slabs": [bp_to_percent_str(b) for b in sorted(GST_SLABS_BP)]},
            next_steps=["Ask the owner which of the real slabs applies; do not pick one."],
        )
    return bp


# ---------------------------------------------------------------------------
# products
# ---------------------------------------------------------------------------


def spec_of(row: sqlite3.Row) -> ProductUnitSpec:
    return ProductUnitSpec(
        Dimension(row["dimension"]),
        bool(row["is_loose"]),
        row["pack_qty_base"],
        row["display_unit"],
        row["price_basis_base_qty"],
        row["name"],
    )


def resolve_qty(row: sqlite3.Row, quantity: str) -> ResolvedQuantity | ToolResult:
    """Owner-typed quantity against a specific product, or a refusal.

    ``AmbiguousUnitError`` is *not* swallowed: it becomes an
    ``AMBIGUOUS_QUANTITY`` refusal so the model asks "how much?", which is the
    only correct answer when the product cannot fix the meaning of a bare number.
    """
    try:
        return resolve_quantity(str(quantity), spec_of(row))
    except AmbiguousUnitError as exc:
        return refuse(
            "", RefusalCode.AMBIGUOUS_QUANTITY, str(exc),
            details={"sku_code": row["sku_code"], "name": row["name"],
                     "sold_by": row["display_unit"], "quantity_given": quantity},
            next_steps=["Ask the owner for the amount with a unit (e.g. '2 kg', '500 g')."],
        )
    except UnitError as exc:
        return refuse(
            "", RefusalCode.BAD_QUANTITY, str(exc),
            details={
                "sku_code": row["sku_code"], "name": row["name"],
                "quantity_given": quantity,
                "is_loose": bool(row["is_loose"]),
                "pack_size_display": (
                    format_base(row["pack_qty_base"], Dimension(row["dimension"]))
                    if row["pack_qty_base"] else None),
                "sold_by": row["display_unit"],
            },
            next_steps=[
                "Quote the pack size back to the owner and ask for a quantity that fits it.",
            ],
        )


def cogs_for(row: sqlite3.Row, qty_base: int) -> int:
    """Landed cost of the quantity sold, on the same basis as the price.

    ``cost_paise`` is quoted per ``price_basis_base_qty`` base units, exactly
    like ``sell_price_paise``, so the below-cost comparison is like for like.
    """
    return div_round_half_up(qty_base * row["cost_paise"], row["price_basis_base_qty"])


def product_card(row: sqlite3.Row) -> dict[str, Any]:
    """Everything a reply might need to quote about one SKU.

    Deliberately fat. The alternative — a lean summary plus a ``get_product``
    detail tool — costs a round trip on the single most common question in the
    shop ("how much sugar is left, and what's it going for?") and invites the
    model to answer from memory while it waits.
    """
    dimension = Dimension(row["dimension"])
    pack = row["pack_qty_base"]
    on_hand = row["qty_on_hand_base"]
    return {
        "sku_code": row["sku_code"],
        "name": row["name"],
        "brand": row["brand"],
        "category": row["category"],
        "hsn_code": row["hsn_code"],
        "gst_rate_bp": row["gst_rate_bp"],
        "gst_rate": bp_to_percent_str(row["gst_rate_bp"]),
        "gst_rate_note": row["gst_rate_note"],
        "price_is_tax_inclusive": bool(row["price_is_tax_inclusive"]),
        "is_loose": bool(row["is_loose"]),
        "sold_by": row["display_unit"],
        "pack_size_display": format_base(pack, dimension) if pack else None,
        "priced_per": format_base(row["price_basis_base_qty"], dimension),
        "cost": money(row["cost_paise"]),
        "mrp": money(row["mrp_paise"]),
        "sell_price": money(row["sell_price_paise"]),
        "margin": money(row["sell_price_paise"] - row["cost_paise"]),
        "stock": stock_card(row),
        "is_active": bool(row["is_active"]),
        "_note": (
            "Prices are per " + format_base(row["price_basis_base_qty"], dimension)
            + ". MRP is tax-inclusive; the GST shown is inside it, not added to it."
        ),
        "_on_hand_base": on_hand,
    }


def stock_card(row: sqlite3.Row) -> dict[str, Any]:
    dimension = Dimension(row["dimension"])
    pack = row["pack_qty_base"]
    on_hand = row["qty_on_hand_base"]
    reorder = row["reorder_level_base"]
    if on_hand <= 0:
        state = "out"
    elif on_hand <= reorder:
        state = "low"
    else:
        state = "ok"
    card = {
        "qty_base": on_hand,
        "qty_display": format_base(on_hand, dimension),
        "reorder_level_base": reorder,
        "reorder_level_display": format_base(reorder, dimension),
        "state": state,
    }
    if pack:
        card["packs_on_hand"] = on_hand // pack
        card["qty_display"] = f"{on_hand // pack} {row['display_unit']}" + (
            "" if on_hand // pack == 1 else "s"
        ) + f" ({format_base(pack, dimension)} each)"
        if on_hand % pack:
            card["loose_remainder_display"] = format_base(on_hand % pack, dimension)
    return card


# ---------------------------------------------------------------------------
# database errors -> business refusals
# ---------------------------------------------------------------------------

#: ``(regex on the sqlite message, refusal code, sentence, next steps)``.
#: Order matters: first match wins.
_DB_RULES: tuple[tuple[str, RefusalCode, str, tuple[str, ...]], ...] = (
    (r"balance_after_base >= 0|qty_on_hand_base >= 0",
     RefusalCode.OVERSELL_REFUSED,
     ("Stock would go negative. The sale was rolled back in full — nothing was "
     "billed and nothing was decremented."),
     ("Call find_products for the SKU to get the real quantity on hand.",
      "Ask the owner whether to bill the available quantity or drop the line.")),
    (r"below_cost_ack",
     RefusalCode.BELOW_COST,
     ("That line sells below what the stock cost. Refused by the database until it "
     "is explicitly acknowledged."),
     (("Quote the cost and the proposed price to the owner and ask whether to clear "
      "it at a loss."),)),
    (r"no outstanding khata balance",
     RefusalCode.KHATA_NO_BALANCE,
     "That customer has nothing outstanding on the khata, so there is nothing to settle.",
     ("Read the balance back to the owner with get_khata_statement.",
      ("If the customer is paying in advance, that is an overpayment — ask, then "
      "re-call with the confirmation token."))),
    (r"exceeds the outstanding khata balance",
     RefusalCode.KHATA_OVERPAY,
     "The payment is larger than the outstanding balance.",
     (("Tell the owner the exact outstanding amount and ask whether to record the "
      "difference as an advance."),)),
    (r"that business day is already closed",
     RefusalCode.DAY_CLOSED,
     ("That business day has already been closed off, so no further sale can be "
     "dated into it."),
     ("Tell the owner the day is closed; a sale now belongs to the next business day.",)),
    (r"cannot finalize an empty bill",
     RefusalCode.BILL_EMPTY,
     "The bill has no lines.",
     ("Ask the owner what to put on it.",)),
    (r"items can only be added to a draft bill|finalized bill cannot be edited",
     RefusalCode.BILL_NOT_DRAFT,
     "That bill is already finalized. A tax invoice cannot be edited.",
     (("Tell the owner the invoice is already issued; a correction means voiding it "
      "and re-issuing."),)),
    (r"a finalized invoice cannot be deleted",
     RefusalCode.BILL_NOT_DRAFT,
     ("A finalized invoice cannot be deleted — GST requires the serial to stay "
     "accounted for. It can be voided."),
     ("Offer to void it with a reason instead.",)),
    (r"qty_on_hand_base is derived",
     RefusalCode.CONSTRAINT_VIOLATION,
     ("Stock cannot be set directly; it only moves through the movement ledger. "
     "This is an internal error, not something the owner did."),
     ("Report that the operation failed and was not applied.",)),
    (r"bill totals do not reconcile",
     RefusalCode.CONSTRAINT_VIOLATION,
     "The bill totals did not match its line items, so the invoice was rejected.",
     ("Re-read the draft with get_draft_bill and try again.",)),
    (r"tendered payments do not add up",
     RefusalCode.TENDER_MISMATCH,
     "The payments do not add up to the bill total.",
     ("Read the payable back to the owner and ask how it is being settled.",)),
    (r"UNIQUE constraint failed: products.sku_code",
     RefusalCode.DUPLICATE_PRODUCT,
     "A product with that SKU code already exists.",
     (("Look it up with find_products and ask whether the owner meant to receive "
      "stock against it."),)),
    (r"UNIQUE constraint failed: customers.normalized_name",
     RefusalCode.DUPLICATE_CUSTOMER,
     ("There is already a khata page under that name. One page per name is "
     "deliberate — two 'Ramesh' pages is how a shop loses money."),
     ("Ask the owner for a distinguishing name, e.g. 'Ramesh Tailor'.",)),
    (r"UNIQUE constraint failed: bill_items\.bill_id, bill_items\.product_id",
     RefusalCode.CONSTRAINT_VIOLATION,
     ("That product is already on the bill. Setting a new quantity replaces the "
     "line rather than adding a second one."),
     ("Re-call add_bill_lines with mode 'set' for that SKU.",)),
    (r"sell_price_paise <= mrp_paise|unit_price_paise <= mrp_paise_snapshot",
     RefusalCode.ABOVE_MRP,
     ("The selling price would be above MRP. Selling above MRP is an offence under "
     "the Legal Metrology Act, so the database will not store it."),
     ("Tell the owner the MRP and ask for a price at or below it, or a new MRP.",)),
    (r"cogs_paise",
     RefusalCode.CONSTRAINT_VIOLATION,
     ("The cost of goods on that line does not follow from the cost recorded against "
     "the SKU, so the below-cost guard could not be evaluated and the line was "
     "rejected. This is an internal error, not something the owner did."),
     ("Report that the line was not added.",
      "Do not retry with a different cost figure.")),
    (r"taxable_paise",
     RefusalCode.CONSTRAINT_VIOLATION,
     ("The tax split on that line does not follow from the item's GST slab, so the "
     "line was rejected. This is an internal error, not something the owner did."),
     ("Report that the line was not added; do not restate any tax figure.",)),
    (r"stock can only be decremented by a finalized bill|ref_type",
     RefusalCode.CONSTRAINT_VIOLATION,
     "Stock can only be moved by a finalized bill or by an audited adjustment.",
     ("Report that nothing moved.",)),
    (r"gst_rate_bp IN",
     RefusalCode.NOT_A_GST_SLAB,
     "That is not a real GST slab.",
     ("Ask the owner which of 0%, 0.25%, 3%, 5%, 12%, 18%, 28%, 40% applies.",)),
    (r"khata_entries is append-only|stock_movements is append-only|payments are immutable",
     RefusalCode.CONSTRAINT_VIOLATION,
     ("That ledger is append-only; history cannot be rewritten. A correction is a "
     "new, reversing entry."),
     ("Offer the owner a correcting entry instead.",)),
    (r"FOREIGN KEY constraint failed",
     RefusalCode.UNKNOWN_CUSTOMER,
     "That record does not exist.",
     ("Look the name up first; creating a customer is a separate, deliberate step.",)),
    (r"database is locked|database table is locked",
     RefusalCode.BUSY,
     ("The till is busy with another write and did not free up in time. Nothing "
     "was applied."),
     ("Tell the owner to try again in a moment.",)),
)


def translate_db_error(tool: str, exc: sqlite3.Error,
                       details: dict[str, Any] | None = None) -> ToolResult:
    """Turn a constraint failure back into the business rule it encodes."""
    text = str(exc)
    for pattern, code, message, steps in _DB_RULES:
        if re.search(pattern, text, re.IGNORECASE):
            return refuse(tool, code, message,
                          details={**(details or {}), "db_error": text},
                          next_steps=steps)
    return refuse(
        tool, RefusalCode.CONSTRAINT_VIOLATION,
        "The store's books refused that change, so nothing was applied.",
        details={**(details or {}), "db_error": text},
        next_steps=["Tell the owner it did not go through, and why if you can read the reason.",
                    "Do not retry the same call unchanged."],
    )


def fmt(paise: int) -> str:
    return format_paise(paise)
