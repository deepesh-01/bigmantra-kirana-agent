"""Skill: billing — a bill that builds across messages and only then moves stock.

Seven tools. The shape is driven by three facts about a kirana counter.

**A bill is a conversation, not a form.** "make a bill: 2kg sugar, 1 atta,
4 Maggi" then "drop the butter, make it 6 Maggi" then "UPI". So the draft is a
durable row from the first item, every write returns the *whole* priced draft
(so the model never has to remember what is on it), and :func:`get_draft_bill`
exists purely so the model can look before it amends.

**There is no separate "price the bill" tool.** Every draft read and every draft
write returns the full per-line tax breakup and the provisional total. A
pricing tool would be a third path to the same numbers and an invitation to
quote a stale one. Pricing is not an act; it is a property of the draft.

**Stock moves on finalize, inside the finalize transaction.** That is why there
is no ``decrement_stock`` tool for billing to call: the invoice write and the
decrement have to be one transaction, and two tool calls are two transactions
with a window in between. Finalize is three steps — allocate the serial, insert
the payments, flip the status — and the *schema* derives the stock movements
from ``bill_items`` in that last statement. Which means the oversell CHECK fires
inside the same UPDATE that cuts the invoice: an oversell rolls back the serial,
the payments and the status together, and there is no fourth step a caller can
forget, repeat, or get wrong.

The model never does arithmetic on money here. It says which SKU and how much;
the line value, the tax split, the round-off and the change are computed by
:mod:`kirana.gst` from the slab stored on the SKU.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..gst import TaxLineInput, TaxTreatment, bp_to_percent_str, compute_bill, treatment_for
from ..money import amount_in_words, format_paise
from . import confirm
from .common import (
    cogs_for,
    fy_label,
    parse_money_arg,
    resolve_qty,
    say_qty,
    stock_card,
)
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, money, ok, refuse
from .inventory import _retool, _unknown_sku
from .lookup import customer_by_name, product_by_sku, unknown_customer_refusal
from .registry import register
from .schema import arr, obj, string

__all__: list[str] = []

PAYMENT_MODES = ("cash", "upi", "card", "khata")


# ===========================================================================
# reading a draft
# ===========================================================================


def _bill(conn: sqlite3.Connection, bill_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bills WHERE id = ?", (int(bill_id),)).fetchone()


def _short_stock_choices(product: sqlite3.Row, billable: int,
                         current: int | None) -> list[str]:
    """The closed set for "there is not enough of this", in the owner's words.

    ``current`` is the quantity already on the line, or ``None`` when the item is
    being put on the bill for the first time. That distinction is the whole
    function: *"Leave it off the bill"* and *"Leave it at 6 packets"* are
    different acts, and a button that offers the first when the second is meant
    is a button offering to delete a line the owner asked to enlarge.

    Empty — meaning no keyboard, and the composer, which always works — in three
    cases, each because there is no honest pair to offer:

    * nothing can be billed at all (``billable == 0``);
    * the line is already at the maximum, so "bill that instead" and "leave it"
      are one option written twice;
    * the line already exceeds what is on the shelf, so "leave it as it is" would
      be offering a state the finalize guard will refuse.
    """
    if not billable:
        return []
    if current is None:
        return [f"Bill {say_qty(product, billable, with_pack_size=False)} instead",
                "Leave it off the bill"]
    if not (0 < current < billable):
        return []
    return [f"Bill {say_qty(product, billable, with_pack_size=False)} instead",
            f"Leave it at {say_qty(product, current, with_pack_size=False)}"]


def _treatment(bill: sqlite3.Row) -> TaxTreatment:
    supplier = bill["supplier_state_code"] or "27"
    place = bill["place_of_supply_state_code"] or supplier
    return treatment_for(supplier, place)


def _line_inputs(rows: list[sqlite3.Row]) -> list[TaxLineInput]:
    return [
        TaxLineInput(
            r["qty_base"], r["unit_price_paise"], r["price_basis_base_qty"],
            r["gst_rate_bp"], bool(r["price_is_tax_inclusive"]), r["discount_paise"],
            r["hsn_code"], r["name_snapshot"], r["line_no"],
        )
        for r in rows
    ]


def draft_view(conn: sqlite3.Connection, bill: sqlite3.Row) -> dict[str, Any]:
    """A draft, fully priced, in the shape a reply can read out loud.

    Every line carries its own tax split because rule 46 requires the breakup
    per line, and because a model quoting "₹56.00, of which ₹6.00 GST" must be
    reading a number, not producing one.
    """
    rows = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id = ? ORDER BY line_no", (bill["id"],)
    ).fetchall()
    treatment = _treatment(bill)
    lines_out: list[dict[str, Any]] = []
    for position, r in enumerate(rows, start=1):
        lines_out.append({
            "position": position,
            "line_no": r["line_no"],
            "sku_code": r["sku_code"],
            "name": r["name_snapshot"],
            "hsn_code": r["hsn_code"],
            "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
            "qty_base": r["qty_base"],
            "qty_display": r["qty_display"],
            "unit_price": money(r["unit_price_paise"]),
            "price_source": ("owner_override"
                             if r["unit_price_paise"] != r["mrp_paise_snapshot"]
                             and r["unit_price_paise"] != _catalogue_price(conn, r)
                             else "catalogue"),
            "discount": money(r["discount_paise"]),
            "line_total": money(r["gross_paise"]),
            "taxable": money(r["taxable_paise"]),
            "cgst": money(r["cgst_paise"]),
            "sgst": money(r["sgst_paise"]),
            "igst": money(r["igst_paise"]),
            "below_cost_acknowledged": bool(r["below_cost_ack"]),
        })

    if rows:
        bt = compute_bill(_line_inputs(rows), treatment)
        totals = {
            "line_count": len(rows),
            "taxable": money(bt.total_taxable_paise),
            "cgst": money(bt.total_cgst_paise),
            "sgst": money(bt.total_sgst_paise),
            "igst": money(bt.total_igst_paise),
            "tax_total": money(bt.total_tax_paise),
            "grand_total_before_round_off": money(bt.grand_total_paise),
            "round_off": money(bt.round_off_paise),
            "provisional_payable": money(bt.total_payable_paise),
            "slab_summary": [{
                "hsn_code": s.hsn_code, "gst_rate": bp_to_percent_str(s.gst_rate_bp),
                "taxable": money(s.taxable_paise), "cgst": money(s.cgst_paise),
                "sgst": money(s.sgst_paise), "igst": money(s.igst_paise),
            } for s in bt.slab_summary],
        }
    else:
        totals = {"line_count": 0, "provisional_payable": money(0)}

    return {
        "bill_id": bill["id"],
        "status": bill["status"],
        "customer": bill["customer_name_snapshot"],
        "tax_treatment": str(treatment),
        "lines": lines_out,
        "totals": totals,
        "_note": (
            "Provisional. A draft has no invoice total until it is finalized — the "
            "figures above are computed from the current lines and will be recomputed "
            "at finalize."
        ),
    }


def _catalogue_price(conn: sqlite3.Connection, item: sqlite3.Row) -> int:
    row = conn.execute("SELECT sell_price_paise FROM products WHERE id=?",
                       (item["product_id"],)).fetchone()
    return row["sell_price_paise"] if row else -1


# ===========================================================================
# open_bill
# ===========================================================================

@register(
    "open_bill",
    skill="billing",
    mutating=True,
    rules=("a draft is a durable row from the first message; it survives a restart",
           "place of supply is snapshotted from the shop's registration at open time"),
    description=(
        "Start a new draft bill and return its bill_id. Nothing is billed and no stock "
        "moves until finalize_bill. If the owner already has open drafts they are listed "
        "in the result — ask which one they mean rather than silently starting another."
    ),
    schema=obj(
        {
            "customer_name": string(
                "Only if the owner named a customer. Required later if the bill goes on "
                "khata, and the customer must already exist."),
            "note": string("Anything the owner said about this bill."),
        },
        required=[],
    ),
)
def open_bill(ctx: ToolContext, conn: sqlite3.Connection, *,
              customer_name: str | None = None, note: str | None = None) -> ToolResult:
    tool = "open_bill"
    prefs = ctx.prefs()
    state = prefs.get("shop_state_code", "27")

    customer = None
    if customer_name:
        customer = customer_by_name(conn, customer_name)
        if customer is None:
            return _unknown_customer(tool, conn, customer_name)

    existing = conn.execute(
        "SELECT id FROM bills WHERE owner_id = ? AND status='draft' ORDER BY id DESC",
        (ctx.owner_id,),
    ).fetchall()

    conn.execute(
        "INSERT INTO bills(status, owner_id, customer_id, customer_name_snapshot,"
        " supplier_state_code, place_of_supply_state_code, note, idempotency_key)"
        " VALUES ('draft', ?, ?, ?, ?, ?, ?, ?)",
        (ctx.owner_id, customer["id"] if customer else None,
         customer["name"] if customer else None, state, state, note,
         ctx.current_idempotency_key),
    )
    bill_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    warnings = []
    if existing:
        warnings.append({
            "code": "OTHER_OPEN_DRAFTS",
            "message": f"{len(existing)} other draft bill(s) are still open.",
            "bill_ids": [r["id"] for r in existing],
            "advice": "Ask the owner whether this is a new customer or whether they "
                      "meant to keep adding to an existing bill.",
        })
    return ok(tool, {"bill": draft_view(conn, _bill(conn, bill_id))}, warnings=warnings)


# ===========================================================================
# get_draft_bill
# ===========================================================================

@register(
    "get_draft_bill",
    skill="billing",
    mutating=False,
    rules=("makes the draft inspectable before it is amended",),
    description=(
        "Read a draft bill: every line with its quantity, price and tax, plus the "
        "provisional total. Call this before amending a bill you did not build in this "
        "same message — 'drop the butter, make it six of those' needs to know what is on "
        "it. "
        "With no bill_id it lists the owner's open drafts."
    ),
    schema=obj(
        {"bill_id": string("The draft to read. Omit to list all open drafts.")},
        required=[],
    ),
)
def get_draft_bill(ctx: ToolContext, conn: sqlite3.Connection, *,
                   bill_id: Any = None) -> ToolResult:
    tool = "get_draft_bill"
    if bill_id in (None, ""):
        rows = conn.execute(
            "SELECT * FROM bills WHERE owner_id = ? AND status='draft' ORDER BY id DESC",
            (ctx.owner_id,),
        ).fetchall()
        return ok(tool, {
            "open_drafts": [draft_view(conn, r) for r in rows],
            "count": len(rows),
            "_note": ("Drafts do not reserve stock. Whichever bill is finalized first "
                      "gets the goods."),
        })
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.",
                      next_steps=["Call get_draft_bill with no bill_id to list open drafts."])
    if bill["status"] != "draft":
        return ok(tool, {"bill": _finalized_view(conn, bill),
                         "_note": "This bill is already finalized; it cannot be edited."})
    return ok(tool, {"bill": draft_view(conn, bill)})


# ===========================================================================
# add_bill_lines
# ===========================================================================

@register(
    "add_bill_lines",
    skill="billing",
    mutating=True,
    rules=("price comes from the catalogue unless the owner states an override",
           "below-cost lines are refused by a CHECK until acknowledged with a token",
           "a price above MRP is refused (Legal Metrology Act)",
           ("insufficient stock is refused here as a courtesy; the real guard is the "
           "CHECK inside finalize_bill"),
           "one line per product: 'make it 6' replaces, it does not stack"),
    description=(
        "Put items on a draft bill, or change quantities on it. Send every item of the "
        "owner's order in one call. Each line needs an exact sku_code from "
        "find_products and the quantity as the owner said it. Prices come from the "
        "catalogue — do not pass a price unless the owner actually stated one. "
        "All-or-nothing: if any line is refused, none are applied and the draft is "
        "unchanged. The whole priced draft comes back, so quote your figures from it."
    ),
    schema=obj(
        {
            "bill_id": string("The draft to amend, from open_bill or get_draft_bill."),
            "lines": arr(
                "The items.",
                obj({
                    "sku_code": string("Exact sku_code from find_products."),
                    "quantity": string(
                        "As the owner said it — a bare count for something packaged, a "
                        "weight or a volume with its unit for something loose."),
                    "mode": string(
                        "'set' (default) makes the line exactly this quantity — use it "
                        "when he restates the number, 'make it six'. 'increase' adds to "
                        "what is already on the line — use it for 'two more'.",
                        enum=["set", "increase"], default="set"),
                    "discount_rupees": string(
                        "A discount on this line, only if the owner gave one."),
                    "override_unit_price_rupees": string(
                        "ONLY when the owner has stated a price for this sale. Leave it "
                        "out for a normal sale and the catalogue price is used. Never "
                        "supply a price you inferred."),
                    "confirm_token": string(
                        "Only when re-sending after a BELOW_COST refusal, using the "
                        "token that refusal returned."),
                }, ["sku_code", "quantity"]),
                min_items=1,
            ),
        },
        required=["bill_id", "lines"],
    ),
)
def add_bill_lines(ctx: ToolContext, conn: sqlite3.Connection, *, bill_id: Any,
                   lines: list[dict[str, Any]]) -> ToolResult:
    tool = "add_bill_lines"
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.",
                      next_steps=["Call open_bill to start one."])
    if bill["status"] != "draft":
        return refuse(
            tool, RefusalCode.BILL_NOT_DRAFT,
            f"Bill {bill['invoice_no']} is already finalized. A tax invoice cannot be "
            f"edited.",
            details={"bill_id": bill["id"], "invoice_no": bill["invoice_no"]},
            next_steps=["Tell the owner the invoice is already issued.",
                        "A correction means voiding it and cutting a new one."])

    treatment = _treatment(bill)
    from ..gst import compute_line

    staged: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        sku = str(line.get("sku_code") or "")
        product = product_by_sku(conn, sku)
        if product is None:
            return _unknown_sku(tool, conn, sku, ctx, line_index=index)

        rq = resolve_qty(product, line.get("quantity"))
        if isinstance(rq, ToolResult):
            return _retool(rq, tool)
        qty_base = rq.qty_base

        existing = conn.execute(
            "SELECT * FROM bill_items WHERE bill_id=? AND product_id=?",
            (bill["id"], product["id"]),
        ).fetchone()
        if str(line.get("mode") or "set") == "increase" and existing is not None:
            qty_base += existing["qty_base"]

        # --- advisory stock check (see the module docstring; the guard is at finalize)
        on_hand = product["qty_on_hand_base"]
        if qty_base > on_hand:
            pack = product["pack_qty_base"]
            billable = (on_hand // pack) * pack if pack else on_hand
            asked = say_qty(product, qty_base, with_pack_size=False)
            # The line's quantity *before* this call. Present for an amendment,
            # absent when the item is being put on the bill for the first time —
            # and the difference decides both the sentence and the buttons.
            current = existing["qty_base"] if existing is not None else None
            if current is None:
                message = (f"{product['name']}: only {say_qty(product, on_hand)} in "
                           f"stock, and the line asks for {asked}.")
                fallback = "drop the line"
            else:
                message = (f"{product['name']}: only {say_qty(product, on_hand)} in "
                           f"stock. The line is at "
                           f"{say_qty(product, current, with_pack_size=False)} now and "
                           f"this would take it to {asked}.")
                fallback = ("leave the line where it is at "
                            f"{say_qty(product, current, with_pack_size=False)}")
            return refuse(
                tool, RefusalCode.INSUFFICIENT_STOCK, message,
                details={
                    "sku_code": product["sku_code"], "name": product["name"],
                    "line_index": index,
                    "requested_display": say_qty(product, qty_base),
                    "available_display": stock_card(product)["qty_display"],
                    "max_billable_base": billable,
                    "max_billable_display": (say_qty(product, billable) if billable
                                             else "nothing"),
                    # Absent, not null, when the line is new: the model reads
                    # "is this an amendment?" off whether this key is here.
                    **({"already_on_bill_base": current,
                        "already_on_bill_display": say_qty(product, current)}
                       if current is not None else {}),
                },
                next_steps=[
                    (f"Tell the owner exactly what is left "
                    f"({stock_card(product)['qty_display']}) and ask whether to bill "
                    f"that instead, or {fallback}."),
                    "Do not bill more than is on the shelf.",
                ],
                # The live run's best sentence — "Bill 100 instead, or keep at
                # 6?" — came off this refusal. Both branches only edit a draft,
                # so neither is a one-way door.
                #
                # This comment used to claim `billable` is "the same figure the
                # message quotes, so the button cannot contradict the prose".
                # That is not what the code does: the message quotes `on_hand`
                # and the button quotes `(on_hand // pack) * pack`. They agree
                # only because `qty_on_hand_base` is always a whole multiple of
                # `pack_qty_base` for a packed SKU — `resolve_qty` refuses a
                # part-pack on every inbound path (receive, adjust, stocktake),
                # so a non-multiple cannot be created through the tool layer,
                # and for a loose SKU `pack` is None and `billable == on_hand`.
                # The button is safe because of that invariant, not because the
                # two expressions are the same one. Written down because a
                # comment that overstates its guarantee is how the invariant
                # gets broken by someone who believed it did not exist.
                #
                # The second label is not static, and that was a live defect. On
                # "actually make it 500 maggi" — an *amendment* to a line already
                # holding 6 — the model wrote "Bill 100 instead, or leave Maggi as
                # is (6)?" and the button underneath read "Leave it off the bill",
                # a different and destructive action. The static label assumed the
                # item was being added. `existing` already told this function
                # which case it was in; it just was not being read.
                owner_choices=_short_stock_choices(product, billable, current),
            )

        unit_price = product["sell_price_paise"]
        price_source = "catalogue"
        if line.get("override_unit_price_rupees") not in (None, ""):
            parsed = parse_money_arg(line["override_unit_price_rupees"],
                                     "override_unit_price_rupees")
            if isinstance(parsed, ToolResult):
                return _retool(parsed, tool)
            unit_price = parsed
            price_source = "owner_override"
            if unit_price > product["mrp_paise"]:
                return refuse(
                    tool, RefusalCode.ABOVE_MRP,
                    f"{product['name']} has an MRP of "
                    f"{format_paise(product['mrp_paise'])}; it cannot be sold at "
                    f"{format_paise(unit_price)}. Selling above MRP is an offence under "
                    f"the Legal Metrology Act.",
                    details={"sku_code": product["sku_code"],
                             "mrp": money(product["mrp_paise"]),
                             "requested": money(unit_price)},
                    next_steps=["Tell the owner the MRP and ask for a price at or below it."],
                )

        discount = 0
        if line.get("discount_rupees") not in (None, ""):
            parsed = parse_money_arg(line["discount_rupees"], "discount_rupees")
            if isinstance(parsed, ToolResult):
                return _retool(parsed, tool)
            discount = parsed

        try:
            lt = compute_line(
                TaxLineInput(qty_base, unit_price, product["price_basis_base_qty"],
                             product["gst_rate_bp"], bool(product["price_is_tax_inclusive"]),
                             discount, product["hsn_code"], product["name"], 0),
                treatment,
            )
        except ValueError as exc:
            return refuse(tool, RefusalCode.BAD_AMOUNT, str(exc),
                          details={"sku_code": product["sku_code"], "line_index": index})

        cogs = cogs_for(product, qty_base)
        ack = 0
        if lt.gross_paise < cogs:
            payload = {"bill_id": bill["id"], "sku_code": product["sku_code"],
                       "qty_base": qty_base, "gross_paise": lt.gross_paise,
                       "cogs_paise": cogs}
            valid, why = confirm.verify(line.get("confirm_token"),
                                        confirm.ConfirmKind.BELOW_COST, payload,
                                        conn=conn, turn_key=ctx.turn_key)
            if not valid:
                return refuse(
                    tool, RefusalCode.BELOW_COST,
                    f"{product['name']}: {rq.display} at "
                    f"{format_paise(lt.gross_paise)} is below what that stock cost "
                    f"({format_paise(cogs)}) — a loss of "
                    f"{format_paise(cogs - lt.gross_paise)}.",
                    details={
                        "sku_code": product["sku_code"], "name": product["name"],
                        "line_index": index,
                        "quantity_display": rq.display,
                        "line_total": money(lt.gross_paise),
                        "cost_of_goods": money(cogs),
                        "loss": money(cogs - lt.gross_paise),
                        "unit_price": money(unit_price),
                        "catalogue_price": money(product["sell_price_paise"]),
                        "confirm_token": confirm.issue(
                            confirm.ConfirmKind.BELOW_COST, payload,
                            conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                        "token_check": why,
                    },
                    next_steps=[
                        ("Put the loss to the owner in rupees and ask whether to clear it "
                        "at that price anyway. End your turn on the question."),
                        ("Only after they answer, call add_bill_lines again with the same "
                        "line plus confirm_token. Sending it back in this same message "
                        "is refused — the owner cannot have answered yet."),
                        "The acknowledgement is recorded against the invoice line.",
                    ],
                    # A confirmation, but not a one-way door: both branches only
                    # change a draft, and the token still has to be redeemed in
                    # a *later* turn — a tapped button arrives as its own
                    # Telegram update, so D117 holds exactly as for a typed reply.
                    #
                    # The label quotes the **loss**, not the line total and not
                    # the unit price. It used to read "Sell at {gross} anyway",
                    # which was the number the prose quotes — but only under the
                    # clause that gives it meaning ("2 packets … at ₹16.00").
                    # Standing alone on a button, ₹16.00 reads as the price of
                    # the thing, and for 2 packets at ₹8 it reads as a price the
                    # owner never said and one *above* the catalogue's. Worse, a
                    # tap replays the label as the owner's own words with the
                    # quantity stripped, so a model re-deriving
                    # override_unit_price_rupees from it would change the payload
                    # the confirm token is MAC'd over and dead-end the handshake.
                    # The loss is the only figure that means the same thing with
                    # the sentence around it and without: it is the decision, it
                    # is the same number the message ends on, and it cannot be
                    # mistaken for a price to bill at.
                    owner_choices=[f"Sell at a loss of {format_paise(cogs - lt.gross_paise)}",
                                   "No, keep the usual price"],
                )
            ack = 1

        staged.append({"product": product, "qty": rq, "qty_base": qty_base,
                       "unit_price": unit_price, "discount": discount, "lt": lt,
                       "cogs": cogs, "ack": ack, "existing": existing,
                       "price_source": price_source})

    # --- nothing was refused: write them all
    next_line_no = (conn.execute(
        "SELECT COALESCE(MAX(line_no),0) AS m FROM bill_items WHERE bill_id=?",
        (bill["id"],)).fetchone()["m"]) + 1

    for item in staged:
        product, rq, lt = item["product"], item["qty"], item["lt"]
        from ..units import format_quantity
        from .common import spec_of
        display = format_quantity(item["qty_base"], spec_of(product))
        if item["existing"] is not None:
            conn.execute(
                """UPDATE bill_items SET qty_base=?, qty_display=?, unit_price_paise=?,
                     line_value_paise=?, discount_paise=?, gross_paise=?, taxable_paise=?,
                     cgst_paise=?, sgst_paise=?, igst_paise=?, cogs_paise=?,
                     below_cost_ack=? WHERE id=?""",
                (item["qty_base"], display, item["unit_price"], lt.line_value_paise,
                 item["discount"], lt.gross_paise, lt.taxable_paise, lt.cgst_paise,
                 lt.sgst_paise, lt.igst_paise, item["cogs"], item["ack"],
                 item["existing"]["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO bill_items(bill_id,line_no,product_id,sku_code,name_snapshot,
                     hsn_code,gst_rate_bp,dimension,is_loose,pack_qty_base,
                     price_basis_base_qty,unit_price_paise,mrp_paise_snapshot,
                     cost_paise_snapshot,price_is_tax_inclusive,qty_base,qty_display,
                     line_value_paise,discount_paise,gross_paise,taxable_paise,cgst_paise,
                     sgst_paise,igst_paise,cogs_paise,below_cost_ack)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (bill["id"], next_line_no, product["id"], product["sku_code"],
                 product["name"], product["hsn_code"], product["gst_rate_bp"],
                 product["dimension"], product["is_loose"], product["pack_qty_base"],
                 product["price_basis_base_qty"], item["unit_price"], product["mrp_paise"],
                 product["cost_paise"], product["price_is_tax_inclusive"],
                 item["qty_base"], display, lt.line_value_paise, item["discount"],
                 lt.gross_paise, lt.taxable_paise, lt.cgst_paise, lt.sgst_paise,
                 lt.igst_paise, item["cogs"], item["ack"]),
            )
            next_line_no += 1

    view = draft_view(conn, _bill(conn, bill["id"]))
    warnings = [{
        "code": "PRICE_OVERRIDE",
        "message": f"{i['product']['name']} was billed at "
                   f"{format_paise(i['unit_price'])} instead of the catalogue price "
                   f"{format_paise(i['product']['sell_price_paise'])}.",
        "advice": "Say so in the reply so the owner can catch a mistake.",
    } for i in staged if i["price_source"] == "owner_override"]
    warnings += [{
        "code": "BELOW_COST_ACKNOWLEDGED",
        "message": f"{i['product']['name']} is being sold below cost with the owner's "
                   f"acknowledgement; it is recorded on the invoice line.",
    } for i in staged if i["ack"]]

    return ok(tool, {"bill": view,
                     "applied": [{"sku_code": i["product"]["sku_code"],
                                  "quantity_display": i["qty"].display,
                                  "price_source": i["price_source"]} for i in staged]},
              warnings=warnings)


# ===========================================================================
# remove_bill_lines
# ===========================================================================

@register(
    "remove_bill_lines",
    skill="billing",
    mutating=True,
    rules=("only a draft can be edited; a finalized invoice is immutable",),
    description=(
        "Take items off a draft bill — 'drop the butter'. Give the sku_codes to remove. "
        "Refused with the current contents listed if a SKU is not on the bill, so you "
        "can ask rather than guess."
    ),
    schema=obj(
        {
            "bill_id": string("The draft to amend."),
            "sku_codes": arr("Exact sku_codes to remove.", string("a sku_code"),
                             min_items=1),
        },
        required=["bill_id", "sku_codes"],
    ),
)
def remove_bill_lines(ctx: ToolContext, conn: sqlite3.Connection, *, bill_id: Any,
                      sku_codes: list[str]) -> ToolResult:
    tool = "remove_bill_lines"
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.")
    if bill["status"] != "draft":
        return refuse(tool, RefusalCode.BILL_NOT_DRAFT,
                      "That bill is already finalized and cannot be edited.",
                      details={"bill_id": bill["id"], "invoice_no": bill["invoice_no"]})
    if isinstance(sku_codes, str):
        sku_codes = [sku_codes]

    on_bill = {r["sku_code"].upper(): r for r in conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=?", (bill["id"],)).fetchall()}
    missing = [s for s in sku_codes if str(s).upper() not in on_bill]
    if missing:
        return refuse(
            tool, RefusalCode.LINE_NOT_ON_BILL,
            f"{', '.join(missing)} is not on this bill.",
            details={"requested": list(sku_codes),
                     "on_bill": [{"sku_code": r["sku_code"], "name": r["name_snapshot"],
                                  "quantity_display": r["qty_display"]}
                                 for r in on_bill.values()]},
            next_steps=[("Read the bill's contents back to the owner and ask which line "
                        "they meant.")],
        )

    for sku in sku_codes:
        conn.execute("DELETE FROM bill_items WHERE bill_id=? AND sku_code=?",
                     (bill["id"], on_bill[str(sku).upper()]["sku_code"]))

    return ok(tool, {
        "removed": [on_bill[str(s).upper()]["name_snapshot"] for s in sku_codes],
        "bill": draft_view(conn, _bill(conn, bill["id"])),
    })


# ===========================================================================
# discard_draft
# ===========================================================================

@register(
    "discard_draft",
    skill="billing",
    mutating=True,
    rules=("a draft is deleted; a finalized invoice is never deleted, only voided",),
    description=(
        "Throw away a draft bill the owner has abandoned. Only works on a draft — a "
        "finalized invoice keeps its serial for GST and can only be voided."
    ),
    schema=obj({"bill_id": string("The draft to discard.")}, required=["bill_id"]),
)
def discard_draft(ctx: ToolContext, conn: sqlite3.Connection, *,
                  bill_id: Any) -> ToolResult:
    tool = "discard_draft"
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.")
    if bill["status"] != "draft":
        return refuse(
            tool, RefusalCode.BILL_NOT_DRAFT,
            f"Invoice {bill['invoice_no']} is finalized. GST requires the serial to stay "
            f"accounted for, so it cannot be deleted.",
            details={"bill_id": bill["id"], "invoice_no": bill["invoice_no"]},
            next_steps=["Offer to void it with a reason instead."])
    view = draft_view(conn, bill)
    conn.execute("DELETE FROM bills WHERE id=?", (bill["id"],))
    # `status` is overwritten rather than left reading "draft". It described the
    # row's state at the moment it was read, which is a true statement about a
    # bill that no longer exists — and any consumer walking the envelope for
    # open drafts would count this one as open. The transport was working around
    # exactly that, by treating the key name `discarded` as a close signal: the
    # single place its draft tracker knew about one specific tool instead of the
    # contract. A status the contract already carries removes the special case.
    view = {**view, "status": "discarded"}
    return ok(tool, {
        "discarded": view,
        "bill_id": view.get("bill_id"),
        "status": "discarded",
        "_note": "No stock moved; nothing was billed. That bill no longer exists.",
    })


# ===========================================================================
# finalize_bill — the transaction that matters
# ===========================================================================

@register(
    "finalize_bill",
    skill="billing",
    mutating=True,
    rules=(("THE oversell guard: the schema decrements stock inside the same UPDATE "
           "that flips the status, and CHECK (balance_after_base >= 0) rolls the "
           "whole invoice back, serial included"),
           "the invoice serial is drawn inside the same transaction (rule 46(b))",
           "GST is computed from each line's snapshotted slab, never by the model",
           "payments must reconcile to the payable, enforced by a trigger",
           "khata mode requires an existing customer; a credit limit needs confirmation",
           "idempotent: a redelivered finalize returns the original invoice"),
    description=(
        "Turn a draft into a real GST invoice: allocate the serial, record the tender, "
        "and decrement stock — all in one transaction. This is the only thing that moves "
        "stock for a sale, and if any item would go negative the whole invoice is rolled "
        "back, serial included. Do not compute the total yourself: give the tender modes "
        "and leave the amount off the last one to have it absorb the balance. Payment "
        "mode defaults to the owner's standing preference if you omit payments entirely."
    ),
    schema=obj(
        {
            "bill_id": string("The draft to finalize."),
            "payments": arr(
                "How it is being paid. Omit entirely to use the owner's default mode "
                "for the whole amount. For a split, give the amount on the parts the "
                "owner named and leave amount_rupees off exactly one entry — that one "
                "absorbs the remainder.",
                obj({
                    "mode": string("Tender.", enum=list(PAYMENT_MODES)),
                    "amount_rupees": string("Only if the owner named an amount."),
                    "reference": string("UPI ref / card last four, if given."),
                }, ["mode"]),
            ),
            "customer_name": string(
                "Required for khata. The customer must already exist — creating one is a "
                "separate, deliberate step (create_customer)."),
            "confirm_token": string(
                "Only when re-sending after a CREDIT_LIMIT refusal."),
        },
        required=["bill_id"],
    ),
)
def finalize_bill(ctx: ToolContext, conn: sqlite3.Connection, *, bill_id: Any,
                  payments: list[dict[str, Any]] | None = None,
                  customer_name: str | None = None,
                  confirm_token: str | None = None) -> ToolResult:
    tool = "finalize_bill"
    prefs = ctx.prefs()
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.")
    if bill["status"] == "finalized":
        return ok(tool, {"bill": _finalized_view(conn, bill), "already_finalized": True,
                         "_note": "This bill was already finalized; nothing was applied "
                                  "a second time."})
    if bill["status"] != "draft":
        return refuse(tool, RefusalCode.BILL_NOT_DRAFT,
                      f"Bill {bill['id']} is {bill['status']}.")

    rows = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=? ORDER BY line_no", (bill["id"],)
    ).fetchall()
    if not rows:
        return refuse(tool, RefusalCode.BILL_EMPTY,
                      "The bill has no lines, so there is nothing to invoice.",
                      details={"bill_id": bill["id"]},
                      next_steps=["Ask the owner what to put on it."])

    treatment = _treatment(bill)
    bt = compute_bill(_line_inputs(rows), treatment)
    payable = bt.total_payable_paise

    # --- tender -----------------------------------------------------------
    resolved = _resolve_payments(payments, payable, prefs)
    if isinstance(resolved, ToolResult):
        return _retool(resolved, tool)

    # --- khata ------------------------------------------------------------
    customer = None
    khata_total = sum(p["amount"] for p in resolved if p["mode"] == "khata")
    if khata_total:
        name = customer_name or bill["customer_name_snapshot"]
        if not name:
            return refuse(
                tool, RefusalCode.UNKNOWN_CUSTOMER,
                "A khata sale needs a named customer — credit has to go on somebody's page.",
                details={"bill_id": bill["id"], "khata_amount": money(khata_total)},
                next_steps=["Ask the owner whose khata this goes on."])
        customer = customer_by_name(conn, name)
        if customer is None:
            return _unknown_customer(tool, conn, name, khata_amount=khata_total)
        limit = customer["credit_limit_paise"]
        if limit is not None:
            balance = conn.execute(
                "SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                (customer["id"],)).fetchone()["balance_paise"]
            if balance + khata_total > limit:
                payload = {"customer_id": customer["id"], "amount_paise": khata_total,
                           "balance_paise": balance, "limit_paise": limit}
                valid, why = confirm.verify(confirm_token,
                                            confirm.ConfirmKind.CREDIT_LIMIT, payload,
                                            conn=conn, turn_key=ctx.turn_key)
                if not valid:
                    return refuse(
                        tool, RefusalCode.CREDIT_LIMIT,
                        f"{customer['name']} already owes {format_paise(balance)} against "
                        f"a credit limit of {format_paise(limit)}; this sale would take "
                        f"them to {format_paise(balance + khata_total)}.",
                        details={"customer": customer["name"],
                                 "balance": money(balance), "limit": money(limit),
                                 "after_sale": money(balance + khata_total),
                                 "confirm_token": confirm.issue(
                                     confirm.ConfirmKind.CREDIT_LIMIT, payload,
                                     conn=conn, turn_key=ctx.turn_key,
                                     actor=ctx.actor),
                                 "token_check": why},
                        next_steps=[("Tell the owner the balance and the limit and ask "
                                    "whether to allow it, and end your turn there."),
                                    ("After they answer, re-call finalize_bill with "
                                    "confirm_token.")])

    shortfall = _oversell_message(conn, rows, bill["id"])
    if shortfall is not None:
        return shortfall

    # --- the finalise order from docs/DOMAIN.md §6 ------------------------
    today = conn.execute("SELECT date('now','+330 minutes') AS d").fetchone()["d"]
    fy = fy_label(today)
    series = prefs.get("invoice_series", "INV")

    # 1. allocate the serial
    conn.execute("INSERT OR IGNORE INTO invoice_sequences(fy, series, next_seq)"
                 " VALUES (?,?,1)", (fy, series))
    seq = conn.execute("SELECT next_seq FROM invoice_sequences WHERE fy=?",
                       (fy,)).fetchone()["next_seq"]
    conn.execute("UPDATE invoice_sequences SET next_seq = next_seq + 1 WHERE fy=?", (fy,))
    invoice_no = f"{series}/{fy}/{seq:05d}"

    if customer is not None:
        conn.execute("UPDATE bills SET customer_id=?, customer_name_snapshot=? WHERE id=?",
                     (customer["id"], customer["name"], bill["id"]))

    # 2. payments
    base_key = f"bill{bill['id']}"
    for i, pay in enumerate(resolved):
        conn.execute(
            "INSERT INTO payments(bill_id, customer_id, mode, amount_paise, reference,"
            " idempotency_key) VALUES (?,?,?,?,?,?)",
            (bill["id"], customer["id"] if pay["mode"] == "khata" else None,
             pay["mode"], pay["amount"], pay.get("reference"), f"{base_key}#pay{i}"),
        )

    # 3. the status flip. One statement, and it fires everything: has-items,
    #    totals-reconcile, payments-reconcile, closed-day, legal-transition —
    #    AND the stock movements, which the schema derives from bill_items
    #    itself. The oversell CHECK therefore fires *inside this UPDATE*, so an
    #    oversell rolls back the invoice number, the payments and the status
    #    together. There is nothing left for the caller to forget.
    conn.execute(
        """UPDATE bills SET status='finalized', invoice_no=?, fy=?, tax_treatment=?,
             finalized_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), finalized_by=?,
             total_taxable_paise=?, total_cgst_paise=?, total_sgst_paise=?,
             total_igst_paise=?, total_discount_paise=?, grand_total_paise=?,
             round_off_paise=?, total_payable_paise=? WHERE id=?""",
        (invoice_no, fy, str(treatment), ctx.actor,
         bt.total_taxable_paise, bt.total_cgst_paise,
         bt.total_sgst_paise, bt.total_igst_paise, bt.total_discount_paise,
         bt.grand_total_paise, bt.round_off_paise, bt.total_payable_paise, bill["id"]),
    )

    low_after: list[dict[str, Any]] = []
    for r in rows:
        after = conn.execute("SELECT * FROM products WHERE id=?",
                             (r["product_id"],)).fetchone()
        if after["qty_on_hand_base"] <= after["reorder_level_base"]:
            low_after.append({"sku_code": after["sku_code"], "name": after["name"],
                              "stock": stock_card(after)})

    final = _bill(conn, bill["id"])
    data = _finalized_view(conn, final)
    data["amount_in_words"] = amount_in_words(bt.total_payable_paise)
    if low_after and prefs.get("low_stock_alert", "1") == "1":
        data["low_stock_after_sale"] = low_after
    if customer is not None:
        balance_now = conn.execute(
            "SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
            (customer["id"],)).fetchone()["balance_paise"]
        # NULL `credit_limit_paise` means the owner has not set a ceiling, and
        # that is allowed to mean *no ceiling* — see D268. A shop where every
        # unlimited page silently refuses is a shop that cannot give credit
        # until it has typed a number for everyone in the book, and a threshold
        # invented here would be a business rule nobody agreed to.
        #
        # What was missing was not a guard but a fact: a ₹6,298 credit sale
        # reported the new balance and said nothing about the ceiling that had
        # not been checked, because there was nothing in the result to say it
        # with. Both figures are here now, and `set_credit_limit` is named so a
        # reply can offer the thing that would change it.
        limit = customer["credit_limit_paise"]
        data["khata"] = {
            "customer": customer["name"],
            "balance_now": money(balance_now),
            "credit_limit": money(limit) if limit else None,
            "headroom": money(limit - balance_now) if limit else None,
            "_note": (
                f"{customer['name']} has no credit limit set, so nothing capped this "
                f"sale — the balance is the whole of it. Mention the balance; only "
                f"raise a limit if he asks, and it is set_credit_limit that sets one."
                if not limit else
                f"{format_paise(limit - balance_now)} of credit left against a limit "
                f"of {format_paise(limit)}."
            ),
        }
    return ok(tool, data)


def _oversell_message(conn: sqlite3.Connection, rows: list[sqlite3.Row],
                      bill_id: int) -> ToolResult | None:
    """A *better message* for an oversell. Explicitly not the guard.

    The guard is ``CHECK (balance_after_base >= 0)``, which fires inside the
    UPDATE that finalizes the bill and unwinds the whole statement — invoice
    number, payments and status with it. What a CHECK cannot do is say
    *"Maggi: the bill needs 10 packets and there are 6"*, and that sentence is
    what turns a failure into a question the owner can answer.

    So this runs first, inside the same ``BEGIN IMMEDIATE`` transaction (we
    already hold the write lock, so the read cannot go stale before the write).
    ``tests/test_tools_billing.py::TestOversellGuard`` disables this function
    and asserts the database still refuses and still rolls everything back —
    which is the only honest way to show which of the two is the guard.
    """
    for r in rows:
        product = conn.execute("SELECT * FROM products WHERE id=?",
                               (r["product_id"],)).fetchone()
        if r["qty_base"] > product["qty_on_hand_base"]:
            on_hand = product["qty_on_hand_base"]
            pack = product["pack_qty_base"]
            billable = (on_hand // pack) * pack if pack else on_hand
            return refuse(
                "finalize_bill", RefusalCode.OVERSELL_REFUSED,
                f"{product['name']}: the bill needs "
                f"{say_qty(product, r['qty_base'])} and stock is down to "
                f"{say_qty(product, product['qty_on_hand_base'], with_pack_size=False)}"
                f". Nothing was invoiced and no stock moved.",
                details={"sku_code": product["sku_code"], "name": product["name"],
                         "required_display": say_qty(product, r["qty_base"]),
                         "available": stock_card(product),
                         "bill_id": bill_id},
                next_steps=[
                    "Tell the owner exactly what is short.",
                    ("Ask whether to reduce that line (add_bill_lines, mode 'set') or "
                    "remove it (remove_bill_lines), then finalize again."),
                ],
                # The next_step directly above is the reason owner_choices had to
                # exist as a separate field: it is correct, it is addressed to
                # the model, and it names two tools and an argument value. On a
                # button it would be the F1 tool-name leak made permanent.
                owner_choices=(
                    [f"Bill {say_qty(product, billable, with_pack_size=False)} instead",
                     "Take it off the bill"] if billable else []))
    return None


def _resolve_payments(payments: list[dict[str, Any]] | None, payable: int,
                      prefs: dict[str, str]) -> list[dict[str, Any]] | ToolResult:
    """Turn stated tender into amounts that add up. The model never does this sum."""
    tool = "finalize_bill"
    entries = list(payments or [])
    if not entries:
        entries = [{"mode": prefs.get("default_payment_mode", "cash")}]

    resolved: list[dict[str, Any]] = []
    blanks: list[int] = []
    total = 0
    for i, entry in enumerate(entries):
        mode = str(entry.get("mode") or "").lower()
        if mode not in PAYMENT_MODES:
            return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                          f"{mode!r} is not a payment mode.",
                          details={"valid": list(PAYMENT_MODES)})
        amount = None
        if entry.get("amount_rupees") not in (None, ""):
            parsed = parse_money_arg(entry["amount_rupees"], "amount_rupees")
            if isinstance(parsed, ToolResult):
                return parsed
            amount = parsed
            total += amount
        else:
            blanks.append(i)
        resolved.append({"mode": mode, "amount": amount,
                         "reference": entry.get("reference")})

    if len(blanks) > 1:
        return refuse(
            tool, RefusalCode.TENDER_MISMATCH,
            "Only one tender line may be left without an amount — that one takes the "
            "balance.",
            details={"payable": money(payable), "lines_without_amount": len(blanks)},
            next_steps=["Ask the owner how much went on each mode."])
    if blanks:
        remainder = payable - total
        if remainder <= 0:
            return refuse(
                tool, RefusalCode.TENDER_MISMATCH,
                f"The amounts given ({format_paise(total)}) already meet or exceed the "
                f"bill total of {format_paise(payable)}, so there is nothing left for "
                f"the {resolved[blanks[0]]['mode']} line.",
                details={"payable": money(payable), "given": money(total)},
                next_steps=["Read the total back to the owner and ask how it is split."])
        resolved[blanks[0]]["amount"] = remainder
    elif total != payable:
        return refuse(
            tool, RefusalCode.TENDER_MISMATCH,
            f"The tender adds up to {format_paise(total)} but the bill is "
            f"{format_paise(payable)}.",
            details={"payable": money(payable), "given": money(total),
                     "difference": money(payable - total)},
            next_steps=[(f"Tell the owner the bill is {format_paise(payable)} and ask how "
                        f"they want to settle the difference.")])
    return resolved


def _finalized_view(conn: sqlite3.Connection, bill: sqlite3.Row) -> dict[str, Any]:
    """A finalized invoice, read back from what was stored, not recomputed."""
    items = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=? ORDER BY line_no", (bill["id"],)
    ).fetchall()
    pays = conn.execute(
        "SELECT * FROM payments WHERE bill_id=? ORDER BY id", (bill["id"],)
    ).fetchall()
    hsn = conn.execute(
        "SELECT * FROM v_bill_hsn_summary WHERE bill_id=?", (bill["id"],)
    ).fetchall()
    return {
        "bill_id": bill["id"],
        "status": bill["status"],
        "invoice_no": bill["invoice_no"],
        "business_date": bill["business_date"],
        "finalized_at": bill["finalized_at"],
        "customer": bill["customer_name_snapshot"],
        "tax_treatment": bill["tax_treatment"],
        "lines": [{
            "position": i,
            "sku_code": r["sku_code"],
            "name": r["name_snapshot"],
            "hsn_code": r["hsn_code"],
            "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
            "quantity_display": r["qty_display"],
            "unit_price": money(r["unit_price_paise"]),
            "discount": money(r["discount_paise"]),
            "taxable": money(r["taxable_paise"]),
            "cgst": money(r["cgst_paise"]),
            "sgst": money(r["sgst_paise"]),
            "igst": money(r["igst_paise"]),
            "line_total": money(r["gross_paise"]),
            "below_cost_acknowledged": bool(r["below_cost_ack"]),
        } for i, r in enumerate(items, start=1)],
        "hsn_summary": [{
            "hsn_code": h["hsn_code"], "gst_rate": bp_to_percent_str(h["gst_rate_bp"]),
            "taxable": money(h["taxable_paise"]), "cgst": money(h["cgst_paise"]),
            "sgst": money(h["sgst_paise"]), "igst": money(h["igst_paise"]),
        } for h in hsn],
        "totals": {
            "taxable": money(bill["total_taxable_paise"]),
            "cgst": money(bill["total_cgst_paise"]),
            "sgst": money(bill["total_sgst_paise"]),
            "igst": money(bill["total_igst_paise"]),
            "tax_total": money((bill["total_cgst_paise"] or 0) + (bill["total_sgst_paise"] or 0)
                               + (bill["total_igst_paise"] or 0)),
            "grand_total_before_round_off": money(bill["grand_total_paise"]),
            "round_off": money(bill["round_off_paise"]),
            "payable": money(bill["total_payable_paise"]),
        },
        "payments": [{"mode": p["mode"], "amount": money(p["amount_paise"]),
                      "reference": p["reference"]} for p in pays],
        "_note": ("MRP is tax-inclusive: the CGST and SGST above are carved out of the "
                  "price, not added to it. The customer pays the payable figure."),
    }


# ===========================================================================
# void_bill
# ===========================================================================

@register(
    "void_bill",
    skill="billing",
    mutating=True,
    rules=("a finalized invoice is voided, never deleted — the serial stays accounted for",
           ("voiding writes reversing stock movements and, for a credit sale, a "
           "reversing khata adjustment"),
           ("irreversible: refused with CONFIRMATION_REQUIRED and a single-use token "
           "until the owner has been shown what unwinds")),
    description=(
        "Void a finalized invoice that was cut in error. The serial is kept (GST "
        "requires it), the stock goes back on the shelf as reversing movements, and a "
        "credit sale's khata charge is reversed. Requires a reason. It cannot be undone, "
        "so the first call is REFUSED with the invoice number, the total, the stock that "
        "would go back and any khata that would be reversed, plus a confirm_token: read "
        "those to the owner, and only call again with the token once they have answered."
    ),
    schema=obj(
        {
            "bill_id": string("The finalized bill to void."),
            "reason": string("Why it is being voided. Mandatory and recorded."),
            "confirm_token": string(
                "Only when re-sending after a CONFIRMATION_REQUIRED refusal, using the "
                "token that refusal returned, in a later message than the one that got "
                "it."),
        },
        required=["bill_id", "reason"],
    ),
)
def void_bill(ctx: ToolContext, conn: sqlite3.Connection, *, bill_id: Any,
              reason: str, confirm_token: str | None = None) -> ToolResult:
    tool = "void_bill"
    bill = _bill(conn, bill_id)
    if bill is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL, f"No bill with id {bill_id}.")
    if bill["status"] == "void":
        return ok(tool, {"bill_id": bill["id"], "invoice_no": bill["invoice_no"],
                         "already_void": True})
    if bill["status"] != "finalized":
        return refuse(tool, RefusalCode.BILL_NOT_DRAFT,
                      "Only a finalized invoice is voided. A draft is simply discarded.",
                      next_steps=["Use discard_draft instead."])
    if not (reason or "").strip():
        return refuse(tool, RefusalCode.INVALID_ARGUMENT, "A void must record a reason.")

    rows = conn.execute("SELECT * FROM bill_items WHERE bill_id=?", (bill["id"],)).fetchall()
    khata_before = conn.execute(
        "SELECT SUM(amount_paise) AS a, customer_id FROM payments"
        " WHERE bill_id=? AND mode='khata' GROUP BY customer_id", (bill["id"],)
    ).fetchone()
    khata_amount = (khata_before["a"] or 0) if khata_before else 0

    # Voiding unwinds an issued tax document, puts stock back and rewrites a
    # customer's credit. Writing off two packets of Maggi needs the owner's
    # say-so; unwinding a whole invoice must not need less. Same handshake, and
    # the payload carries the figures so a token cannot survive the bill
    # changing underneath it.
    payload = {"bill_id": bill["id"], "invoice_no": bill["invoice_no"],
               "payable_paise": bill["total_payable_paise"],
               "khata_paise": khata_amount}
    valid, why = confirm.verify(confirm_token, confirm.ConfirmKind.VOID_INVOICE,
                                payload, conn=conn, turn_key=ctx.turn_key)
    if not valid:
        return refuse(
            tool, RefusalCode.CONFIRMATION_REQUIRED,
            f"Voiding {bill['invoice_no']} unwinds an issued tax invoice for "
            f"{format_paise(bill['total_payable_paise'])}. It cannot be undone, so it "
            f"needs the owner's say-so. Nothing has been changed.",
            details={
                "bill_id": bill["id"],
                "invoice_no": bill["invoice_no"],
                "business_date": bill["business_date"],
                "customer": bill["customer_name_snapshot"],
                "payable": money(bill["total_payable_paise"]),
                "reason": reason.strip(),
                "stock_that_goes_back": [
                    {"sku_code": r["sku_code"], "name": r["name_snapshot"],
                     "quantity_display": r["qty_display"]} for r in rows],
                "khata_to_reverse": money(khata_amount) if khata_amount else None,
                "confirm_token": confirm.issue(
                    confirm.ConfirmKind.VOID_INVOICE, payload,
                    conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                "token_check": why,
            },
            next_steps=[
                ("Read the invoice number, the total and what goes back on the shelf to "
                "the owner, and ask whether to void it. End your turn on that question."),
                ("Only after they answer, call void_bill again with the same bill_id and "
                "reason plus confirm_token."),
                ("If the invoice is only partly wrong, ask whether they want it voided "
                "and re-cut, or left alone."),
            ],
        )

    # One statement. `trg_bills_void_returns_stock` derives the reversing
    # movements from bill_items, for the same reason finalize does: a caller
    # that forgot, repeated or mis-sized them would leave the ledger disagreeing
    # with the invoice and nothing would notice.
    conn.execute(
        "UPDATE bills SET status='void', voided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
        " void_reason=? WHERE id=?", (reason.strip(), bill["id"]))

    # The khata, however, is ours: the schema reverses stock, not credit.
    khata = khata_before
    if khata and khata["a"]:
        conn.execute(
            "INSERT INTO khata_entries(customer_id, entry_type, delta_paise, bill_id,"
            " reason, actor, idempotency_key) VALUES (?, 'adjustment', ?, ?, ?, ?, ?)",
            (khata["customer_id"], -khata["a"], bill["id"],
             f"reversal of voided invoice {bill['invoice_no']}: {reason.strip()}",
             ctx.actor, f"void-khata:{bill['id']}"),
        )

    return ok(tool, {
        "bill_id": bill["id"],
        "invoice_no": bill["invoice_no"],
        "reason": reason.strip(),
        "stock_returned": [{"sku_code": r["sku_code"], "quantity_display": r["qty_display"]}
                           for r in rows],
        "khata_reversed": money(khata["a"]) if khata and khata["a"] else None,
        "confirmed_by_owner": True,
        "_note": ("The invoice number stays allocated and the row stays in the books — "
                  "GST requires the serial to remain accounted for."),
    })


# ---------------------------------------------------------------------------


def _unknown_customer(tool: str, conn: sqlite3.Connection, name: str,
                      khata_amount: int | None = None) -> ToolResult:
    # One builder for both sides — see `lookup.unknown_customer_refusal`. The
    # sentence stays here because this one has a sale in flight; the candidate
    # list, the next steps and the closed set do not differ between the two and
    # so are not written twice.
    #
    # Opening a page is additive and reversible in the only sense that matters:
    # no money moves and no stock moves. The decline is not "No" — it carries
    # the other half of the fact, which is that the *name* was wrong, and that
    # is what the model needs to hear to ask again.
    parts = unknown_customer_refusal(
        tool, conn, name,
        khata_amount_display=money(khata_amount) if khata_amount else None)
    return refuse(
        tool, RefusalCode.UNKNOWN_CUSTOMER,
        f"There is no khata page for {name!r}.",
        **parts,
    )
