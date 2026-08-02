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
    format_quantity,
    parse_quantity,
    pluralise_pack,
    resolve_quantity,
    to_base,
)
from .envelope import RefusalCode, ToolResult, money, refuse

__all__ = [
    "MONEY_ARG_HINT",
    "catalogue_row",
    "cogs_for",
    "fy_label",
    "normalize_name",
    "parse_money_arg",
    "product_card",
    "resolve_qty",
    "say_delta",
    "say_price_basis",
    "say_qty",
    "spec_of",
    "stock_card",
    "translate_db_error",
]

MONEY_ARG_HINT = (
    "Money arguments are rupee strings as the owner says them: the bare number, with "
    "or without a ₹ sign, commas and paise allowed. Results always carry integer paise "
    "plus a formatted ₹ string."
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
        neighbours = _whole_pack_neighbours(row, quantity)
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
                "nearest_whole_packs": [
                    {"quantity": label, "qty_base": base} for label, base in neighbours],
            },
            next_steps=[
                "Quote the pack size back to the owner and ask for a quantity that fits it.",
            ],
            owner_choices=[label for label, _ in neighbours],
        )


def _whole_pack_neighbours(row: sqlite3.Row,
                           quantity: Any) -> tuple[tuple[str, int], ...]:
    """``'500 g'`` against a 70 g pack → ``(('7 packets', 490), ('8 packets', 560))``.

    The live run's model answered *"only as 70g packets… 7 packets (490g,
    closest) or 8?"* by doing the division itself. It got it right, and it should
    never have been asked: quantity arithmetic in the model is the same mistake
    as money arithmetic in the model, one dimension over. The two flanking whole
    pack counts are the entire closed set the owner has to choose between, and
    only the tool knows the pack size.

    Conservative by construction — every path that cannot produce an exact
    answer returns empty, and an empty set simply means no buttons. The
    conversion goes through :func:`kirana.units.to_base` rather than a second
    unit table here.
    """
    if row["is_loose"] or not row["pack_qty_base"]:
        return ()
    dimension = Dimension(row["dimension"])
    try:
        parsed = parse_quantity(str(quantity))
        if parsed.unit is None or parsed.unit.dimension is not dimension:
            return ()
        requested = to_base(parsed.value, parsed.unit.canonical, dimension)
    except (UnitError, ArithmeticError, ValueError):
        return ()
    pack = row["pack_qty_base"]
    if requested <= 0 or requested % pack == 0:
        return ()
    below, above = (requested // pack) * pack, (requested // pack + 1) * pack
    out = [(say_qty(row, base, with_pack_size=False), base)
           for base in (below, above) if base > 0]
    return tuple(out)


def _unit_spec(row: Any) -> ProductUnitSpec:
    """A :class:`ProductUnitSpec` from any row that carries the unit columns.

    Tolerant of views (``v_reorder_suggestions``, the ``v_sku_sales`` join)
    which do not select every column of ``products``.
    """
    keys = row.keys() if hasattr(row, "keys") else row
    pack = row["pack_qty_base"] if "pack_qty_base" in keys else None
    return ProductUnitSpec(
        dimension=Dimension(row["dimension"]),
        is_loose=bool(row["is_loose"]) if "is_loose" in keys else pack is None,
        pack_qty_base=pack,
        display_unit=row["display_unit"] if "display_unit" in keys else "",
        # not read by format_quantity; any positive value satisfies the dataclass
        price_basis_base_qty=pack or 1000,
        name=row["name"] if "name" in keys else "",
    )


def _price_basis(row: Any, spec: ProductUnitSpec) -> int:
    """What one unit of price buys, in base units. Tolerant of partial views.

    Extracted from :func:`say_price_basis` so that :func:`say_qty` can answer
    "which unit does this product deal in" from the same column rather than
    from a second opinion about it.
    """
    keys = row.keys() if hasattr(row, "keys") else row
    basis = row["price_basis_base_qty"] if "price_basis_base_qty" in keys else None
    if basis is None:
        basis = spec.pack_qty_base or 1000
    return int(basis)


def say_qty(row: Any, qty_base: int, *, with_pack_size: bool = True) -> str:
    """A quantity in the words the owner uses for *this* product.

    **Use this, not** :func:`kirana.units.format_base`, in anything the model
    will read back to a shopkeeper. ``format_base`` renders a base-unit integer
    on its own terms, which is right for a loose item and wrong for a packaged
    one: 50 packets of Maggi is 3500 g, and "3.5 kg of Maggi" is not a sentence
    anyone in a kirana has ever said. Worse, a request for 100000 packets came
    back as "7000 kg", which reads like a units bug rather than a stock refusal.
    The oversell refusal is the most likely single sentence to be read out in a
    demo, so it has to be the sentence a shopkeeper would use.

    :func:`kirana.units.format_quantity` already knows the difference — it is
    what produces ``"6 packets (70 g each)"`` on a bill line. This wrapper makes
    it reachable from any row, and adds the one thing a bill line never needs:

    ``with_pack_size=False`` drops the ``(70 g each)`` parenthetical. Use it for
    the **second and later** mentions of the same product in one sentence, and
    for repeated columns in a list — "only 50 packets (70 g each) in stock, and
    the line asks for 100000 packets" reads; saying the pack size twice does
    not. Loose quantities are unaffected: there is no parenthetical to drop.

    ``format_base`` remains correct for a quantity that is *not* a stock level:
    a pack size ("70 g each"), a pricing basis ("per 1 kg"), a loose remainder.
    """
    spec = _unit_spec(row)
    if spec.is_loose and qty_base == 0:
        # "Stock: 0 g" for rice that is sold, priced and reordered in kilos —
        # live round 3, finding L1, on the same catalogue line that said "Sold
        # by: kg" and "Reorder level: 20 kg". `format_base` picks its scale from
        # the magnitude, and zero has no magnitude to pick from, so it falls to
        # grams and contradicts the two figures beside it.
        #
        # Zero is the one quantity whose unit has to be *asked for* rather than
        # derived, and the shop already records the answer: `price_basis_base_qty`
        # is what one unit of price buys. The unit word is read back off
        # `format_base` rather than written out here, so this branch cannot drift
        # away from the scale everything else in the system renders with.
        return f"0 {format_base(_price_basis(row, spec), spec.dimension).rsplit(' ', 1)[-1]}"
    if with_pack_size or spec.is_loose or not spec.pack_qty_base:
        return format_quantity(qty_base, spec)
    # The pack size is the only thing dropped. Pluralisation is
    # units.pluralise_pack, called rather than re-implemented: this branch used
    # to carry its own `+ "s"` and went on saying "30 pouchs" and "20 dozens"
    # after units.py was fixed, because a rule written in two places is a rule
    # that will disagree with itself. It is the same objection as duplicating a
    # validation rule (see this module's header), and it reached the owner:
    # `with_pack_size=False` is what renders the oversell refusal's quantities.
    packs, remainder = divmod(qty_base, spec.pack_qty_base)
    noun = spec.display_unit or "packet"
    text = f"{packs} {pluralise_pack(noun, packs)}"
    if remainder:
        text += f" + {format_base(remainder, spec.dimension)} loose"
    return text


def say_price_basis(row: Any) -> str:
    """What one unit of price buys, in the owner's words.

    ``price_basis_base_qty`` is a base-unit integer, so rendering it with
    ``format_base`` gives "Prices are per 70 g" for Maggi — true, and not how
    anyone quotes a packet. For a packaged item the basis *is* the pack, so name
    the pack and put the weight in brackets: "per packet (70 g)", "per dozen
    (12 pc)". Loose items are already right: "per 1 kg".
    """
    spec = _unit_spec(row)
    basis = _price_basis(row, spec)
    if not spec.is_loose and spec.pack_qty_base and basis == spec.pack_qty_base:
        noun = spec.display_unit or "packet"
        return f"{noun} ({format_base(basis, spec.dimension)})"
    return format_base(basis, spec.dimension)


def say_delta(row: Any, delta_base: int, *, with_pack_size: bool = True) -> str:
    """A signed movement, pack-aware. ``'-3 packets (70 g each)'``."""
    return ("+" if delta_base > 0 else "-") + say_qty(
        row, abs(delta_base), with_pack_size=with_pack_size)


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
        "priced_per": say_price_basis(row),
        "cost": money(row["cost_paise"]),
        "mrp": money(row["mrp_paise"]),
        "sell_price": money(row["sell_price_paise"]),
        "margin": money(row["sell_price_paise"] - row["cost_paise"]),
        "stock": stock_card(row),
        "is_active": bool(row["is_active"]),
        "_note": (
            "Prices are per " + say_price_basis(row)
            + ". MRP is tax-inclusive; the GST shown is inside it, not added to it."
        ),
        "_on_hand_base": on_hand,
    }


def catalogue_row(row: sqlite3.Row) -> dict[str, Any]:
    """One line of a **listing**: what a shelf list needs, and nothing else.

    Deliberately the opposite trade from :func:`product_card`. That one is fat
    because it answers a question about *one* item and a second round trip would
    tempt the model to answer from memory while it waits. A listing is the other
    shape: many rows, shallow use. ``product_card`` is roughly twenty keys, and
    at fifty rows a page most of them — cost, margin, MRP, the tax-inclusivity
    note, the pack breakdown — are context spent on something the owner did not
    ask about. Every field left out is one ``find_products`` call away, keyed by
    the ``sku_code`` this row already carries.

    What survives is exactly what a shopkeeper reads off a stock list: what it
    is, how it is packed, what it sells for, what slab it is on, how much is
    there, and when to reorder.
    """
    pack = row["pack_qty_base"]
    return {
        "sku_code": row["sku_code"],
        "name": row["name"],
        "brand": row["brand"],
        "category": row["category"],
        "pack_size_display": (format_base(pack, Dimension(row["dimension"]))
                              if pack else None),
        "priced_per": say_price_basis(row),
        "sell_price": money(row["sell_price_paise"]),
        "gst_rate": bp_to_percent_str(row["gst_rate_bp"]),
        "hsn_code": row["hsn_code"],
        "on_hand_display": say_qty(row, row["qty_on_hand_base"]),
        "reorder_level_display": (say_qty(row, row["reorder_level_base"],
                                          with_pack_size=False)
                                  if row["reorder_level_base"] else "not set"),
        "state": ("out" if row["qty_on_hand_base"] <= 0
                  else "low" if row["qty_on_hand_base"] <= row["reorder_level_base"]
                  else "ok"),
        "is_active": bool(row["is_active"]),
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
        "qty_display": say_qty(row, on_hand),
        "reorder_level_base": reorder,
        "reorder_level_display": say_qty(row, reorder) if reorder else "0",
        "state": state,
    }
    if pack:
        card["packs_on_hand"] = on_hand // pack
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
     # The second step is the fix for a live sentence that read *"only when the
     # day opens tomorrow — shall I do it now?"*. The refusal used to stop after
     # the first line, and a turn that ends with a closed door and nothing else
     # reads abrupt, so the model manufactured an offer that contradicted the
     # sentence in front of it. A door that closes has to say what is still
     # standing, or the sentence after it invents something.
     ("Tell the owner the day is closed; a sale now belongs to the next business day.",
      ("The draft is untouched and keeps every line — nothing was lost. There is "
       "nothing further to do with it today, so do not offer to finalize it now and "
       "do not ask whether to do it now: there is nothing he could say yes to."))),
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
    # --- owner_prefs format validation.
    # SQLite reports the *text of the failing CHECK expression*, not just the
    # table name, so these are the schema's own words matched back to the rule
    # they encode. Without them a malformed GSTIN reached the model as the
    # generic "the store's books refused that change", which docs/TOOLS.md
    # claimed was translated and was not.
    (r"pref_key <> 'shop_gstin'",
     RefusalCode.INVALID_ARGUMENT,
     ("That is not a well-formed GSTIN, so the database would not store it. A GSTIN "
     "is 15 characters: two state digits, a ten-character PAN, an entity digit, the "
     "letter Z, and a checksum character — e.g. 27AAAAA0000A1Z5. An invoice carrying "
     "a malformed one is not a valid tax invoice, which is why this is refused rather "
     "than saved."),
     (("Read the GSTIN back to the owner character by character and ask them to "
       "confirm it."),
      "Do not pad, reformat or guess at the missing characters.")),
    (r"pref_key <> 'shop_state_code'",
     RefusalCode.INVALID_ARGUMENT,
     ("A GST state code is exactly two digits (27 = Maharashtra, 29 = Karnataka, "
     "07 = Delhi). It decides CGST+SGST versus IGST on every invoice, so the database "
     "will not store anything else."),
     ("Ask the owner which state the shop is registered in and use its two-digit code.",
      "It should match the first two characters of the shop's GSTIN.")),
    (r"pref_key <> 'default_payment_mode'",
     RefusalCode.INVALID_ARGUMENT,
     "The default tender must be one of cash, upi, card or khata.",
     ("Ask the owner which of those four they meant.",)),
    (r"pref_key = lower\(pref_key\)",
     RefusalCode.INVALID_ARGUMENT,
     "A preference key must be lower case and cannot be blank.",
     ("Re-send the same setting with a lower-case key.",)),
    (r"that preference names a sku_code that does not exist",
     RefusalCode.UNKNOWN_PRODUCT,
     ("That preference is supposed to point at a product and the sku_code it names is "
     "not in the catalogue, so the default would silently do nothing every time the "
     "owner used the word."),
     (("Resolve the product with find_products and set the preference to its exact "
       "sku_code."),)),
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
