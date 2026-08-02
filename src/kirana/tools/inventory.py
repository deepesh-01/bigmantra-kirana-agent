"""Skill: inventory — what the shop has, what came in, what is running out.

Seven tools. The boundary against **billing** is: inventory owns the *catalogue
and the ledger*; billing owns *a transaction with a customer*. Selling moves
stock, but the sale is a billing act, so ``finalize_bill`` lives in billing and
writes the movement itself. Splitting it — billing calls an inventory
``decrement_stock`` tool — would put the invoice write and the stock write in
two tool calls and therefore, unavoidably, two transactions with a window
between them. The oversell guard has to fire inside the transaction that cuts
the invoice, so the two cannot be separated. That single constraint fixes the
skill boundary, and it is the honest answer to "why is finalize in billing?".

What is deliberately *absent*: there is no delete-stock tool and no
set-quantity tool. Stock only ever moves by an audited movement, and the one
manual path (:func:`adjust_stock`) demands a reason the database itself
enforces.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..gst import bp_to_percent_str
from ..money import format_paise
from ..units import BASE_UNIT, Dimension, UnitError, parse_quantity
from . import confirm
from .common import (
    catalogue_row,
    cogs_for,
    normalize_name,
    parse_money_arg,
    parse_slab_arg,
    product_card,
    resolve_qty,
    say_delta,
    say_qty,
    stock_card,
)
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, money, ok, refuse
from .lookup import candidate_block, find_product_candidates, product_by_sku
from .registry import register
from .schema import arr, boolean, integer, obj, string

__all__: list[str] = []


# ===========================================================================
# find_products — the only path from the owner's words to a SKU
# ===========================================================================

@register(
    "find_products",
    skill="inventory",
    mutating=False,
    rules=("grounding: every price, slab and stock figure in a reply originates here",
           "ambiguity is returned as candidates, never resolved by a tie-break"),
    description=(
        "Resolve what the owner said into real catalogue SKUs, with live price, GST "
        "slab, HSN and stock for each. This is the ONLY way to turn words like 'atta' "
        "or 'sugar' into something you can bill, receive or quote — every other tool "
        "takes a sku_code. Pass all the items of an order in one call. Every result "
        "says how it resolved: 'unique' is settled; 'ambiguous' lists every candidate "
        "and you must ask which, never choose; 'default_applies' means his own "
        "standing default already settled it, so use it and say which one you used "
        "rather than asking again; 'near_match' means nothing matched exactly and "
        "these are the nearest spellings, so read the full catalogue name back and "
        "get a yes before billing it; 'none' means it is not in the catalogue. Never "
        "state a price, slab or quantity that did not come from this tool."
    ),
    schema=obj(
        {
            "queries": arr(
                "What the owner called the items, one entry each, in their words. A "
                "leading quantity is fine — it is peeled off and handed back.",
                string("an item as the owner said it"), min_items=1,
            ),
            "include_inactive": boolean(
                "Also search delisted products. Default false.", default=False),
        },
        required=["queries"],
    ),
)
def find_products(ctx: ToolContext, conn: sqlite3.Connection, *,
                  queries: list[str], include_inactive: bool = False) -> ToolResult:
    if isinstance(queries, str):
        queries = [queries]
    if not queries:
        return refuse(
            "find_products", RefusalCode.INVALID_ARGUMENT,
            "No item names were given, so there is nothing to look up.",
            next_steps=[("Ask the owner which item they mean, then call find_products "
                        "with their words.")])
    prefs = ctx.prefs()
    blocks = [candidate_block(conn, str(q), prefs, include_inactive=include_inactive)
              for q in queries]
    return ok("find_products", {
        "results": blocks,
        "ambiguous_count": sum(1 for b in blocks if b["resolution"] == "ambiguous"),
        "unmatched": [b["query"] for b in blocks if b["resolution"] == "none"],
        # Spelled close enough to reach a real row, not close enough to act on.
        # Separate from `unmatched` because the answer is different: an unmatched
        # word needs a new question, a near miss needs a yes.
        "needs_confirmation": [b["query"] for b in blocks
                               if b["resolution"] == "near_match"],
    })


# ===========================================================================
# get_stock_ledger — why is the number what it is
# ===========================================================================

@register(
    "get_stock_ledger",
    skill="inventory",
    mutating=False,
    rules=("stock is a ledger; the quantity on hand is explainable, not asserted",),
    description=(
        "The recent movement history for one SKU — receipts, sales, adjustments — with "
        "the running balance after each. Use it when the owner disputes a quantity "
        "('sugar can't be that low, surely') or asks what happened to an item."
    ),
    schema=obj(
        {
            "sku_code": string("Exact sku_code from find_products."),
            "limit": integer("How many recent movements. Default 15.", minimum=1, default=15),
        },
        required=["sku_code"],
    ),
)
def get_stock_ledger(ctx: ToolContext, conn: sqlite3.Connection, *,
                     sku_code: str, limit: int = 15) -> ToolResult:
    row = product_by_sku(conn, sku_code)
    if row is None:
        return _unknown_sku("get_stock_ledger", conn, sku_code, ctx)
    moves = conn.execute(
        "SELECT m.*, b.invoice_no FROM stock_movements m"
        " LEFT JOIN bills b ON b.id = m.ref_id AND m.ref_type = 'bill'"
        " WHERE m.product_id = ? ORDER BY m.id DESC LIMIT ?",
        (row["id"], max(1, int(limit))),
    ).fetchall()
    return ok("get_stock_ledger", {
        "product": product_card(row),
        "movements": [{
            "id": m["id"],
            "type": m["movement_type"],
            "delta_base": m["delta_base"],
            "delta_display": say_delta(row, m["delta_base"], with_pack_size=False),
            "balance_after_display": say_qty(row, m["balance_after_base"],
                                             with_pack_size=False),
            "reason": m["reason"],
            "invoice_no": m["invoice_no"],
            "at": m["created_at"],
        } for m in moves],
    })


# ===========================================================================
# get_low_stock — "what's running out?"
# ===========================================================================

@register(
    "get_low_stock",
    skill="inventory",
    mutating=False,
    rules=("reorder level is per-SKU data, not a heuristic invented at reply time",),
    description=(
        "Everything at or below its reorder level, deepest hole first, with a "
        "suggested order quantity rounded up to whole packs and how much sold in the "
        "last 30 days. Answers 'what's running out?' / 'what should I order?'."
    ),
    schema=obj(
        {"limit": integer("Cap the list. Default 20.", minimum=1, default=20)},
        required=[],
    ),
)
def get_low_stock(ctx: ToolContext, conn: sqlite3.Connection, *,
                  limit: int = 20) -> ToolResult:
    rows = conn.execute(
        "SELECT * FROM v_reorder_suggestions LIMIT ?", (max(1, int(limit)),)
    ).fetchall()
    items = []
    for r in rows:
        pack = r["pack_qty_base"]
        shortfall = max(0, r["shortfall_base"])
        suggested = shortfall
        if pack:
            suggested = -(-shortfall // pack) * pack  # ceil to whole packs
        sold30 = conn.execute(
            "SELECT COALESCE(SUM(qty_base_sold),0) AS q FROM v_sku_sales"
            " WHERE product_id = ? AND business_date >= date('now','+330 minutes','-30 days')",
            (r["id"],),
        ).fetchone()["q"]
        items.append({
            "sku_code": r["sku_code"],
            "name": r["name"],
            "brand": r["brand"],
            "on_hand_display": say_qty(r, r["qty_on_hand_base"]),
            "reorder_level_display": say_qty(r, r["reorder_level_base"],
                                             with_pack_size=False),
            "shortfall_display": (say_qty(r, shortfall, with_pack_size=False)
                                  if shortfall else "0"),
            "suggested_order_display": (say_qty(r, suggested, with_pack_size=False)
                                        if suggested else None),
            "suggested_order_base": suggested,
            "sold_last_30_days_display": (say_qty(r, sold30, with_pack_size=False)
                                          if sold30 else "none"),
            "state": "out" if r["qty_on_hand_base"] <= 0 else "low",
            "last_cost": money(r["cost_paise"]),
        })
    return ok("get_low_stock", {
        "count": len(items),
        "items": items,
        "_note": ("Suggested order quantities are rounded up to whole packs. They are "
                  "a suggestion from the reorder level, not an order."),
    })


# ===========================================================================
# list_catalogue — "show me the full stock list with prices and gst"
# ===========================================================================

#: One page of a listing. Set by the **output medium**, not by the database:
#: the destination is a Telegram bubble on a phone, and twenty lines of
#: "name — pack — price — slab — on hand" is roughly one screen and one message.
#: Ask for more and the reply becomes a wall the owner scrolls past.
CATALOGUE_PAGE_SIZE = 20

#: The ceiling, and the reason the tool is paged at all. This shop has fifteen
#: SKUs; a wholesaler-facing kirana has four hundred. Without a cap, "show me
#: everything" is one call that spends most of the context window on a list
#: nobody reads, and every later turn is answered with less room to think in.
#: A row of this shape measures ~374 bytes, so fifty of them is about 18 kB of
#: JSON — large, but bounded, and the envelope says loudly that it is page N of
#: M so the model cannot mistake a capped page for the lot.
CATALOGUE_PAGE_SIZE_MAX = 50


@register(
    "list_catalogue",
    skill="inventory",
    mutating=False,
    rules=(("a listing is paged with a hard ceiling; there is no 'give me "
           "everything' argument"),
           ("an unrecognised category is refused with the real ones, never "
           "answered with an empty list")),
    description=(
        "Page through the shop's catalogue when the owner wants a LIST rather than one "
        "item: 'show me the full stock list with prices and GST', 'what do we carry in "
        "dairy?', 'print the price list'. Each row is name, pack, shelf price, GST slab, "
        "HSN, stock on hand and reorder level. Use find_products instead when the owner "
        "named something — this tool searches for nothing. It is paged and the page size "
        "is capped, so check has_more and page_count before telling the owner you have "
        "shown them everything; if there are several pages, offer to narrow by category "
        "rather than reading the whole catalogue out."
    ),
    schema=obj(
        {
            "page": integer("Which page, starting at 1. Default 1.", minimum=1,
                            default=1),
            "page_size": integer(
                f"Rows per page. Default {CATALOGUE_PAGE_SIZE}, hard maximum "
                f"{CATALOGUE_PAGE_SIZE_MAX}. A larger number is capped, not honoured, "
                f"and the result says so.",
                minimum=1, default=CATALOGUE_PAGE_SIZE),
            "category": string(
                "Only this category. Must be one the shop actually uses — the refusal "
                "lists them, so call without it first if you do not know."),
            "include_inactive": boolean(
                "Also list delisted products. Default false.", default=False),
        },
        required=[],
    ),
)
def list_catalogue(ctx: ToolContext, conn: sqlite3.Connection, *, page: int = 1,
                   page_size: int = CATALOGUE_PAGE_SIZE, category: str | None = None,
                   include_inactive: bool = False) -> ToolResult:
    tool = "list_catalogue"
    active_clause = "" if include_inactive else " WHERE is_active = 1"

    # The category menu is computed over the *unfiltered* set on purpose: it is
    # what the model offers the owner to narrow with, so it has to list the
    # categories that exist rather than the one already chosen.
    menu = conn.execute(
        f"SELECT COALESCE(category, '(uncategorised)') AS category, COUNT(*) AS n"
        f" FROM products{active_clause} GROUP BY 1 ORDER BY 1"
    ).fetchall()

    clauses = [] if include_inactive else ["is_active = 1"]
    params: list[Any] = []
    chosen: str | None = None
    if category not in (None, ""):
        wanted = str(category).strip().lower()
        for m in menu:
            if m["category"].lower() == wanted:
                chosen = m["category"]
                break
        if chosen is None:
            # Returning an empty page here would have the model tell the owner
            # "you carry nothing in dairy", which is a statement about the shop
            # made out of a typo. Candidates, not a guess — same discipline as
            # an ambiguous product lookup.
            return refuse(
                tool, RefusalCode.INVALID_ARGUMENT,
                f"{category!r} is not a category this shop's catalogue uses.",
                details={"given": category,
                         "available_categories": [{"category": m["category"],
                                                   "count": m["n"]} for m in menu]},
                next_steps=[("Read the real categories back to the owner and ask which "
                            "one they meant."),
                            ("Or call list_catalogue without a category to page through "
                            "everything.")],
            )
        clauses.append("COALESCE(category, '(uncategorised)') = ?")
        params.append(chosen)

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    health = conn.execute(
        "SELECT COUNT(*) AS total,"
        " SUM(qty_on_hand_base <= 0) AS out,"
        " SUM(qty_on_hand_base > 0 AND qty_on_hand_base <= reorder_level_base) AS low"
        f" FROM products{where}", params).fetchone()
    total = health["total"]

    # The lower bounds are declared `minimum=1` in the schema and enforced by
    # `validate_arguments` before dispatch opens the read, so `page_size=0`
    # refuses with a sentence instead of quietly becoming 1. These clamps stay
    # as a second line for any caller that reaches the function directly, but
    # they are no longer the only thing standing between a nonsense page size
    # and a confident answer built on it. The *upper* bound is deliberately not
    # in the schema: an over-large page is capped and reported (D142), because
    # "show me everything" is a reasonable thing to ask and an unreasonable
    # thing to answer.
    requested_size = max(1, int(page_size))
    size = min(requested_size, CATALOGUE_PAGE_SIZE_MAX)
    page_count = -(-total // size) if total else 0
    page = max(1, int(page))
    if page > 1 and page > page_count:
        return refuse(
            tool, RefusalCode.INVALID_ARGUMENT,
            f"There is no page {page}: {total} item(s) at {size} a page is "
            f"{page_count} page(s).",
            details={"requested_page": page, "page_count": page_count,
                     "total_count": total, "page_size": size,
                     "filter": {"category": chosen,
                                "include_inactive": bool(include_inactive)}},
            next_steps=["Ask for a page between 1 and the page_count above.",
                        ("Do not tell the owner the catalogue is empty — it is not; "
                        "the page number was out of range.")],
        )

    offset = (page - 1) * size
    params_page = [*params, size, offset]
    rows = conn.execute(
        # A stable total order is what makes paging coherent at all, so the
        # ordering is fixed rather than an argument: category then name, which
        # is also how the stock sits on the shelf. sku_code breaks ties so two
        # identically named rows cannot swap places between page 1 and page 2.
        f"SELECT * FROM products{where}"
        f" ORDER BY category IS NULL, category, name, sku_code LIMIT ? OFFSET ?",
        params_page,
    ).fetchall()

    items = [catalogue_row(r) for r in rows]
    shown_from = offset + 1 if items else 0
    shown_to = offset + len(items)
    has_more = shown_to < total

    warnings: list[dict[str, Any]] = []
    if requested_size > CATALOGUE_PAGE_SIZE_MAX and has_more:
        # Loud rather than silent: a capped page that looked complete is how the
        # model comes to say "that's everything" over page 1 of eight.
        #
        # `and has_more` is the whole condition, and it was missing. The warning
        # exists for exactly one job — stopping an overclaim — so it has to fire
        # when the cap actually hid rows, and only then. On a fifteen-product
        # shop `page_size=1000` was capped to 50, returned all fifteen with
        # has_more false, and still warned "not the whole catalogue": a warning
        # that stopped the model saying something true. A warning the reader
        # learns to discount is worse than no warning, because the case it was
        # written for is the one it then gets discounted in.
        warnings.append({
            "code": "PAGE_SIZE_CAPPED",
            "message": (f"{requested_size} rows were asked for; the maximum is "
                        f"{CATALOGUE_PAGE_SIZE_MAX}. This is {shown_from}-{shown_to} "
                        f"of {total}, page {page} of {page_count} — not the whole "
                        f"catalogue. Asking for a bigger page will not return more."),
        })

    note = ("Prices are the shelf price and the GST shown is already inside it, not "
            "added to it. Quote name, price, slab and stock as they appear here.")
    if has_more:
        note += (f" This is {shown_from}-{shown_to} of {total}. Do not call this "
                 f"repeatedly to assemble the whole catalogue — tell the owner how "
                 f"many there are and offer to narrow by category, or ask which page.")

    return ok(tool, {
        "page": page,
        "page_size": size,
        "page_count": page_count,
        "total_count": total,
        "shown": f"{shown_from}-{shown_to} of {total}" if items else f"0 of {total}",
        "has_more": has_more,
        "filter": {"category": chosen, "include_inactive": bool(include_inactive)},
        "items": items,
        # The menu is a *navigation aid*, not part of the answer. It exists so a
        # multi-page catalogue can be narrowed — "Staples 6, Dairy 2, which?" —
        # and so a mistyped category can be refused with the real ones. Reciting
        # it alongside a complete list is noise, and a live run was right not to.
        "categories": [{"category": m["category"], "count": m["n"]} for m in menu],
        "_categories_are_for": ("narrowing when there is more than one page, and for "
                                "naming the real ones if the owner asks for a category "
                                "that does not exist. Do not read them out beside a "
                                "list that is already complete."),
        # Counted over the whole filtered set, not this page. A per-page figure
        # would be true and useless: "3 running low" is a sentence about the
        # shop, and the model would say it on page 1 of 8.
        "stock_health": {
            "low": health["low"] or 0,
            "out": health["out"] or 0,
            "_scope": ("the whole list, not just this page. get_low_stock has the "
                       "shortfall and what to order"),
        },
        "_note": note,
    }, warnings=warnings)


# ===========================================================================
# receive_stock — "50 packets of Maggi came in, cost ₹12, MRP ₹14"
# ===========================================================================

@register(
    "receive_stock",
    skill="inventory",
    mutating=True,
    rules=("stock only moves through stock_movements; the cache is trigger-derived",
           "sell price above MRP is refused (Legal Metrology Act)",
           "a new price that puts the SKU permanently below cost needs confirmation",
           "idempotent: a redelivered delivery does not double-receive"),
    description=(
        "Book a delivery in. One call per delivery, all lines together, so the whole "
        "delivery lands atomically. Cost/MRP/selling price are optional per line and "
        "update the catalogue only when the owner actually said them — omit them and "
        "the existing prices stand. Quantities are what the owner said, in his own "
        "words and units — packets, kilos, dozens, whatever he counted in."
    ),
    schema=obj(
        {
            "lines": arr(
                "One entry per SKU in the delivery.",
                obj({
                    "sku_code": string("Exact sku_code from find_products."),
                    "quantity": string(
                        "As the owner said it — the count or the weight together with "
                        "its unit, in one string."),
                    "cost_rupees": string(
                        "New landed cost per pack (or per kg for loose), tax-inclusive, "
                        "only if the owner stated it. Just the number, as he said it."),
                    "mrp_rupees": string(
                        "New MRP, only if the owner stated it. Just the number, as he "
                        "said it."),
                    "sell_price_rupees": string(
                        "New shelf price if different from MRP. Defaults to the MRP when "
                        "an MRP is given and no shelf price is."),
                    "confirm_token": string(
                        "Only when re-sending after a NEGATIVE_MARGIN refusal, using the "
                        "token that refusal returned."),
                }, ["sku_code", "quantity"]),
                min_items=1,
            ),
            "supplier": string("Distributor name, if the owner said one."),
            "supplier_invoice_no": string("The supplier's own invoice number, if given."),
            "note": string("Anything else worth recording against the delivery."),
        },
        required=["lines"],
    ),
)
def receive_stock(ctx: ToolContext, conn: sqlite3.Connection, *,
                  lines: list[dict[str, Any]], supplier: str | None = None,
                  supplier_invoice_no: str | None = None,
                  note: str | None = None) -> ToolResult:
    tool = "receive_stock"
    if not lines:
        return refuse(tool, RefusalCode.INVALID_ARGUMENT, "No lines to receive.")

    prepared: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        sku = str(line.get("sku_code") or "")
        row = product_by_sku(conn, sku)
        if row is None:
            return _unknown_sku(tool, conn, sku, ctx, line_index=idx)

        rq = resolve_qty(row, line.get("quantity"))
        if isinstance(rq, ToolResult):
            return _retool(rq, tool)

        cost = row["cost_paise"]
        mrp = row["mrp_paise"]
        sell = row["sell_price_paise"]
        changed: dict[str, Any] = {}

        for field, key in (("cost_rupees", "cost"), ("mrp_rupees", "mrp"),
                           ("sell_price_rupees", "sell")):
            if line.get(field) in (None, ""):
                continue
            parsed = parse_money_arg(line[field], field)
            if isinstance(parsed, ToolResult):
                return _retool(parsed, tool)
            if parsed <= 0 and key != "cost":
                return refuse(tool, RefusalCode.BAD_AMOUNT,
                              f"{field} must be more than zero.",
                              details={"sku_code": sku, "given": line[field]})
            changed[key] = parsed

        cost = changed.get("cost", cost)
        mrp = changed.get("mrp", mrp)
        if "sell" in changed:
            sell = changed["sell"]
        elif "mrp" in changed:
            sell = mrp  # a kirana sells at MRP unless told otherwise
        if sell > mrp:
            return refuse(
                tool, RefusalCode.ABOVE_MRP,
                f"{row['name']}: a shelf price of {format_paise(sell)} is above the MRP "
                f"of {format_paise(mrp)}. Selling above MRP is an offence under the "
                f"Legal Metrology Act.",
                details={"sku_code": sku, "mrp": money(mrp), "sell_price": money(sell)},
                next_steps=["Ask the owner for a price at or below MRP, or a new MRP."],
            )

        if sell < cost and (changed.get("cost") is not None or changed.get("sell") is not None
                            or changed.get("mrp") is not None):
            payload = {"sku_code": row["sku_code"], "cost_paise": cost,
                       "sell_price_paise": sell}
            valid, why = confirm.verify(line.get("confirm_token"),
                                        confirm.ConfirmKind.NEGATIVE_MARGIN, payload,
                                        conn=conn, turn_key=ctx.turn_key)
            if not valid:
                return refuse(
                    tool, RefusalCode.NEGATIVE_MARGIN,
                    f"{row['name']} would be priced at {format_paise(sell)} against a cost "
                    f"of {format_paise(cost)} — a standing loss of "
                    f"{format_paise(cost - sell)} on every unit sold.",
                    details={
                        "sku_code": sku, "cost": money(cost), "sell_price": money(sell),
                        "loss_per_unit": money(cost - sell),
                        "confirm_token": confirm.issue(
                            confirm.ConfirmKind.NEGATIVE_MARGIN, payload,
                            conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                        "token_check": why,
                    },
                    next_steps=[
                        ("Read the cost and the price back to the owner and ask whether "
                        "that is really intended."),
                        ("Send nothing else this turn. When the owner answers, call "
                        "receive_stock again with confirm_token on that line — the "
                        "token is single-use and will not work in this same message."),
                    ],
                )

        prepared.append({"row": row, "qty": rq, "cost": cost, "mrp": mrp, "sell": sell,
                         "changed": changed})

    conn.execute(
        "INSERT INTO stock_receipts(supplier_name, supplier_invoice_no, note, received_by,"
        " idempotency_key) VALUES (?,?,?,?,?)",
        (supplier, supplier_invoice_no, note or None, ctx.actor,
         ctx.current_idempotency_key),
    )
    receipt_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    received = []
    for item in prepared:
        row, rq = item["row"], item["qty"]
        if item["changed"]:
            conn.execute(
                "UPDATE products SET cost_paise=?, mrp_paise=?, sell_price_paise=?,"
                " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                (item["cost"], item["mrp"], item["sell"], row["id"]),
            )
        before = conn.execute(
            "SELECT qty_on_hand_base FROM products WHERE id=?", (row["id"],)
        ).fetchone()["qty_on_hand_base"]
        conn.execute(
            "INSERT INTO stock_movements(product_id, movement_type, delta_base,"
            " balance_after_base, unit_cost_paise, reason, ref_type, ref_id, actor)"
            " VALUES (?, 'receipt', ?, ?, ?, ?, 'receipt', ?, ?)",
            (row["id"], rq.qty_base, before + rq.qty_base, item["cost"],
             supplier and f"delivery from {supplier}" or "delivery",
             receipt_id, ctx.actor),
        )
        fresh = conn.execute("SELECT * FROM products WHERE id=?", (row["id"],)).fetchone()
        received.append({
            "sku_code": row["sku_code"],
            "name": row["name"],
            "received_display": rq.display,
            "stock_now": stock_card(fresh),
            "cost": money(item["cost"]),
            "mrp": money(item["mrp"]),
            "sell_price": money(item["sell"]),
            "margin_per_unit": money(item["sell"] - item["cost"]),
            "prices_updated": sorted(item["changed"].keys()) or None,
        })

    return ok(tool, {
        "receipt_id": receipt_id,
        "supplier": supplier,
        "lines": received,
        "_note": "Cost is tax-inclusive landed cost, the figure the owner pays the distributor.",
    })


# ===========================================================================
# add_product — the one place the owner supplies a price and a slab
# ===========================================================================

#: Everything ``add_product`` refuses without, in the order the owner would say
#: them. **This is not the same list as the schema's ``required``, and the
#: difference is the point.**
#:
#: ``required`` is a shape check, run by ``dispatch`` before the transaction
#: opens, and ``dispatch`` cannot read the catalogue. The other two entries are
#: *business* refusals whose content is the whole value: no ``hsn_code`` returns
#: HSN codes similar items in this shop already use, which is what stops one
#: being invented; no pack size returns the choice between a sealed pack and a
#: loose weight, which is what decides how every future quantity is parsed.
#: Promoting either into ``required`` would move the refusal to the layer that
#: cannot say anything useful, trading a grounding guard for an error message.
#:
#: So the two lists stay different on purpose, and the **description** is
#: generated from this one rather than written next to it. A live run asked the
#: owner for the four ``required`` fields, got them, then asked for the HSN, then
#: asked for the pack size — which he had typed in his first word ("Colgate
#: Strong Teeth **100g**"). Four owner turns to add one product, because the
#: guidance was keyed off the shorter list.
ADD_PRODUCT_MUST_HAVE: tuple[str, ...] = (
    "name", "gst_rate_percent", "mrp_rupees", "cost_rupees", "hsn_code",
    "pack_size (or sold_by, for something loose)",
)


@register(
    "add_product",
    skill="inventory",
    mutating=True,
    rules=("the only tool that accepts an owner-supplied price and GST slab",
           ("the slab must be a real slab; HSN is mandatory and suggestions come from "
           "the existing catalogue, never invented"),
           "opening stock is written as a movement, never as a column"),
    description=(
        "Create a NEW catalogue item. This is the only tool that accepts a price and a "
        "GST slab from outside the database, so use it only when the owner is genuinely "
        "introducing a product — check with find_products first. Every figure must come "
        "from the owner: never guess an HSN code, a slab, a cost or an MRP. "
        "This tool refuses without EVERY one of: " + ", ".join(ADD_PRODUCT_MUST_HAVE)
        + ". Ask for all of them in one breath before calling — asking for some, then "
        "discovering the rest one refusal at a time, costs the owner a message each. "
        "Read what he has already told you first: the pack size is usually inside the "
        "name he said, and never ask again for something he has typed. If he does not "
        "know the HSN, call without it and "
        "the refusal offers codes already used by similar items in this shop — that is "
        "a way to help him choose, not a way to skip it."
    ),
    schema=obj(
        {
            "name": string("Full product name as it should print on an invoice: brand, "
                           "variant and pack size, the way it reads on the packet."),
            "gst_rate_percent": string(
                "The slab the OWNER stated, as a percentage. Do not infer one. Only a "
                "real GST slab is accepted; anything else is refused, and the refusal "
                "comes back with the real slabs so he can pick."),
            "mrp_rupees": string("Maximum retail price, tax-inclusive, as printed on the pack."),
            "cost_rupees": string("What the shop pays the distributor, tax-inclusive."),
            "hsn_code": string(
                "4-digit HSN, from the owner. Mandatory — a GST invoice without one is "
                "not a tax invoice. Omitting it is not a way to skip it: the refusal "
                "comes back with codes similar items in this shop already use, so the "
                "owner can pick rather than being asked to recall one."),
            "pack_size": string(
                "The sealed pack: a number and its unit in one string, in grams, "
                "kilos, litres, millilitres or pieces. Usually already inside the name "
                "the owner said — if he typed the pack size as part of the name, take "
                "it from there instead of asking again. Give this or sold_by; without "
                "one of the two the shop cannot price the item."),
            "sold_by": string(
                "For a LOOSE item only: the unit it is weighed out in. The alternative "
                "to pack_size, not an extra.",
                enum=["kg", "l", "piece"]),
            "sku_code": string("Short code. Derived from the name if omitted."),
            "brand": string("Brand, if the owner said one."),
            "category": string("e.g. Staples, Dairy, Home Care."),
            "sell_price_rupees": string("Shelf price if it differs from MRP."),
            "opening_quantity": string("Stock on hand right now, as a count or a weight "
                                       "with its unit."),
            "reorder_level": string("Reorder trigger, in the same units as the stock."),
            "aliases": arr("Other names the owner might use for it.",
                           string("an alias")),
            "confirm_token": string(
                "Only when re-sending after a POSSIBLE_DUPLICATE refusal, using the "
                "token that refusal returned, and only after the owner has said it is "
                "genuinely a different product."),
        },
        required=["name", "gst_rate_percent", "mrp_rupees", "cost_rupees"],
    ),
)
def add_product(ctx: ToolContext, conn: sqlite3.Connection, *, name: str,
                gst_rate_percent: Any, mrp_rupees: Any, cost_rupees: Any,
                hsn_code: str | None = None, pack_size: str | None = None,
                sold_by: str | None = None, sku_code: str | None = None,
                brand: str | None = None, category: str | None = None,
                sell_price_rupees: Any = None, opening_quantity: str | None = None,
                reorder_level: str | None = None,
                aliases: list[str] | None = None,
                confirm_token: str | None = None) -> ToolResult:
    tool = "add_product"

    existing = conn.execute(
        "SELECT * FROM products WHERE normalized_name = ?", (normalize_name(name),)
    ).fetchone()
    if existing is not None:
        return refuse(
            tool, RefusalCode.DUPLICATE_PRODUCT,
            f"{existing['name']} is already in the catalogue.",
            details={"existing": product_card(existing)},
            next_steps=[("Ask whether the owner meant to receive stock against it "
                        "(receive_stock) or change its price.")],
        )

    # The exact check above catches "Amul Butter 100g" typed twice. It does not
    # catch "Lifeboy Total 10 Soap 125g" beside "Lifebuoy Total 10 Soap 125g",
    # and that is the case the live run walked straight into: a lookup missed by
    # one letter, and the reply offered to add the item as new. Say yes and the
    # shop has two SKUs for one product for good — every count, every reorder
    # figure and every margin split across two rows, with nothing on screen
    # looking wrong.
    #
    # A refusal would be wrong: `Sona Masoori` and `Sona Masuri` really can both
    # exist, and it is not this code's business which. So it is the same
    # handshake as every other irreversible act — put the existing name to him,
    # end the turn, and add it if he says it is a different product. The pack
    # size protects the common false alarm by itself: a digit-bearing word never
    # fuzzes, so "Amul Butter 500g" beside "Amul Butter 100g" is never
    # challenged.
    near, kind = find_product_candidates(conn, name, include_inactive=True)
    if kind == "near" and near:
        payload = {"normalized_name": normalize_name(name),
                   "near": sorted(r["sku_code"] for r in near)}
        valid, why = confirm.verify(confirm_token, confirm.ConfirmKind.DUPLICATE_PRODUCT,
                                    payload, conn=conn, turn_key=ctx.turn_key)
        if not valid:
            first = near[0]
            return refuse(
                tool, RefusalCode.POSSIBLE_DUPLICATE,
                f"{first['name']} is already in the catalogue, and {name!r} is a "
                f"letter or two away from it.",
                details={
                    "proposed_name": name,
                    "possible_duplicates": [product_card(r) for r in near],
                    "confirm_token": confirm.issue(
                        confirm.ConfirmKind.DUPLICATE_PRODUCT, payload, conn=conn,
                        turn_key=ctx.turn_key, actor=ctx.actor),
                    "token_check": why,
                },
                next_steps=[
                    ("Put the existing name to the owner and ask whether this is the "
                     "same product. End your turn there."),
                    ("If he says it is genuinely a different product, call again with "
                     "confirm_token. If it is the same one, he probably wants "
                     "receive_stock against the existing SKU."),
                ],
                owner_choices=[f"It's {first['name']}", "It's a different product"],
            )

    bp = parse_slab_arg(gst_rate_percent)
    if isinstance(bp, ToolResult):
        return _retool(bp, tool)
    mrp = parse_money_arg(mrp_rupees, "mrp_rupees")
    if isinstance(mrp, ToolResult):
        return _retool(mrp, tool)
    cost = parse_money_arg(cost_rupees, "cost_rupees")
    if isinstance(cost, ToolResult):
        return _retool(cost, tool)
    sell = mrp
    if sell_price_rupees not in (None, ""):
        parsed = parse_money_arg(sell_price_rupees, "sell_price_rupees")
        if isinstance(parsed, ToolResult):
            return _retool(parsed, tool)
        sell = parsed
    if sell > mrp:
        return refuse(tool, RefusalCode.ABOVE_MRP,
                      f"A shelf price of {format_paise(sell)} is above the MRP of "
                      f"{format_paise(mrp)}.",
                      details={"mrp": money(mrp), "sell_price": money(sell)})

    if not hsn_code:
        return refuse(
            tool, RefusalCode.HSN_REQUIRED,
            "A GST invoice must carry an HSN code, and one must not be invented.",
            details={"suggestions": _hsn_suggestions(conn, name, category, bp)},
            next_steps=[
                ("Offer the owner the suggested codes, saying which existing item each "
                "one comes from, and ask which fits."),
                "Only pass hsn_code once the owner has chosen.",
            ],
        )

    # units: pack_size decides packaged vs loose
    if pack_size:
        try:
            parsed_pack = parse_quantity(str(pack_size))
        except UnitError as exc:
            return refuse(tool, RefusalCode.BAD_QUANTITY, f"pack_size: {exc}",
                          details={"given": pack_size})
        if parsed_pack.unit is None or parsed_pack.unit.dimension is None:
            return refuse(
                tool, RefusalCode.BAD_QUANTITY,
                f"pack_size {pack_size!r} needs a unit — '100g', '1l', '12 pc'.",
                details={"given": pack_size})
        dimension = parsed_pack.unit.dimension
        pack_base = int(parsed_pack.value * parsed_pack.unit.factor)
        if pack_base <= 0 or parsed_pack.value * parsed_pack.unit.factor != pack_base:
            return refuse(tool, RefusalCode.BAD_QUANTITY,
                          f"pack_size {pack_size!r} is not a whole number of "
                          f"{BASE_UNIT[dimension]}.")
        is_loose = False
        price_basis = pack_base
        display_unit = ("dozen" if dimension is Dimension.COUNT and pack_base == 12
                        else "packet")
    else:
        if not sold_by:
            return refuse(
                tool, RefusalCode.INVALID_ARGUMENT,
                "Say either how the item is packed (pack_size) or how it is weighed out "
                "(sold_by). Without one of the two the shop cannot price it.",
                next_steps=["Ask the owner: is it a sealed pack, or loose by weight?"],
            )
        dimension = {"kg": Dimension.MASS, "l": Dimension.VOLUME,
                     "piece": Dimension.COUNT}[sold_by]
        is_loose = True
        pack_base = None
        price_basis = 1 if dimension is Dimension.COUNT else 1000
        display_unit = sold_by if sold_by != "piece" else "pc"

    code = (sku_code or _derive_sku(name)).upper()
    if product_by_sku(conn, code) is not None:
        code = f"{code}-{conn.execute('SELECT COUNT(*) AS c FROM products').fetchone()['c'] + 1}"

    conn.execute(
        """INSERT INTO products(sku_code, name, normalized_name, brand, category,
             dimension, base_unit, is_loose, pack_qty_base, display_unit,
             price_basis_base_qty, hsn_code, gst_rate_bp, gst_rate_note,
             price_is_tax_inclusive, cost_paise, mrp_paise, sell_price_paise,
             reorder_level_base)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,0)""",
        (code, name.strip(), normalize_name(name), brand, category,
         str(dimension), BASE_UNIT[dimension], int(is_loose), pack_base, display_unit,
         price_basis, str(hsn_code).strip(), bp,
         f"Added by the owner on {ctx.actor}'s instruction; slab stated by the owner.",
         cost, mrp, sell),
    )
    product_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()

    for alias in {normalize_name(a) for a in (aliases or []) if normalize_name(a)}:
        conn.execute(
            "INSERT OR IGNORE INTO product_aliases(alias, product_id, source)"
            " VALUES (?,?,'owner')", (alias, product_id))

    warnings: list[dict[str, Any]] = []
    if reorder_level:
        rq = resolve_qty(row, reorder_level)
        if isinstance(rq, ToolResult):
            warnings.append({"code": "REORDER_LEVEL_IGNORED",
                             "message": f"reorder_level {reorder_level!r} could not be read."})
        else:
            conn.execute("UPDATE products SET reorder_level_base=? WHERE id=?",
                         (rq.qty_base, product_id))

    if opening_quantity:
        rq = resolve_qty(row, opening_quantity)
        if isinstance(rq, ToolResult):
            return _retool(rq, tool)
        conn.execute(
            "INSERT INTO stock_movements(product_id, movement_type, delta_base,"
            " balance_after_base, unit_cost_paise, reason, actor)"
            " VALUES (?, 'opening', ?, ?, ?, 'opening stock at catalogue creation', ?)",
            (product_id, rq.qty_base, rq.qty_base, cost, ctx.actor))

    fresh = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    return ok(tool, {
        "product": product_card(fresh),
        "_note": (
            f"Slab {bp_to_percent_str(bp)} and HSN {hsn_code} were supplied by the owner "
            f"and are now stored on the SKU. Every future bill snapshots them at bill time."
        ),
    }, warnings=warnings)


def _derive_sku(name: str) -> str:
    words = [w for w in normalize_name(name).split() if w][:3]
    return "-".join(w[:6].upper() for w in words) or "NEW-SKU"


def _hsn_suggestions(conn: sqlite3.Connection, name: str, category: str | None,
                     gst_rate_bp: int) -> list[dict[str, Any]]:
    """HSN codes already in use in *this* catalogue. Nothing invented."""
    tokens = [t for t in normalize_name(name).split() if len(t) > 2]
    seen: dict[str, dict[str, Any]] = {}

    def collect(rows):
        for r in rows:
            entry = seen.setdefault(r["hsn_code"], {
                "hsn_code": r["hsn_code"],
                "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
                "used_by": [],
                "note": r["gst_rate_note"],
            })
            if len(entry["used_by"]) < 3:
                entry["used_by"].append(r["name"])

    if category:
        collect(conn.execute(
            "SELECT hsn_code, gst_rate_bp, name, gst_rate_note FROM products"
            " WHERE category = ? ORDER BY name", (category,)).fetchall())
    for token in tokens:
        collect(conn.execute(
            "SELECT hsn_code, gst_rate_bp, name, gst_rate_note FROM products"
            " WHERE normalized_name LIKE ? ORDER BY name", (f"%{token}%",)).fetchall())
    if not seen:
        collect(conn.execute(
            "SELECT hsn_code, gst_rate_bp, name, gst_rate_note FROM products"
            " WHERE gst_rate_bp = ? ORDER BY name LIMIT 6", (gst_rate_bp,)).fetchall())
    return list(seen.values())[:6]


# ===========================================================================
# adjust_stock — damage, expiry, stocktake. The only manual stock path.
# ===========================================================================

@register(
    "adjust_stock",
    skill="inventory",
    mutating=True,
    rules=("there is no delete-stock tool; a correction is an audited movement",
           "the reason is mandatory — the database refuses an unexplained adjustment",
           ("destroying stock needs an explicit acknowledgement: "
           "CHECK (delta_base > 0 OR movement_type = 'sale' OR write_off_ack = 1)"),
           "an adjustment cannot take stock below zero"),
    description=(
        "Write off damaged or expired goods, or correct the book after a physical "
        "stocktake. There is deliberately no way to delete stock or to set a quantity "
        "silently: every change leaves a movement with a reason attached, and anything "
        "that DESTROYS stock is refused until the owner has confirmed it — you get a "
        "confirm_token back, put the loss to the owner, and only then call again. Use "
        "'quantity' as the amount going out, or 'counted_quantity' for a stocktake."
    ),
    schema=obj(
        {
            "sku_code": string("Exact sku_code from find_products."),
            "reason": string("Why. Mandatory — 'water damage', 'expired', 'stocktake'. "
                             "The database refuses a blank reason."),
            "movement": string("What happened.",
                               enum=["damage", "expiry", "adjustment", "return_in"]),
            "quantity": string("Amount leaving (or, for return_in, coming back), as a "
                               "count or a weight with its unit."),
            "counted_quantity": string(
                "For a stocktake: what is physically on the shelf now. The difference "
                "is posted as the adjustment."),
            "confirm_token": string(
                "Only when re-sending after a STOCK_WRITE_OFF refusal, using the token "
                "that refusal returned."),
        },
        required=["sku_code", "reason"],
    ),
)
def adjust_stock(ctx: ToolContext, conn: sqlite3.Connection, *, sku_code: str,
                 reason: str, movement: str = "adjustment",
                 quantity: str | None = None, counted_quantity: str | None = None,
                 confirm_token: str | None = None) -> ToolResult:
    tool = "adjust_stock"
    row = product_by_sku(conn, sku_code)
    if row is None:
        return _unknown_sku(tool, conn, sku_code, ctx)
    if not (reason or "").strip():
        return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                      "An adjustment must say why. Unexplained stock loss is shrinkage.",
                      next_steps=["Ask the owner what happened to the stock."])
    if bool(quantity) == bool(counted_quantity):
        return refuse(
            tool, RefusalCode.INVALID_ARGUMENT,
            "Give exactly one of 'quantity' (how much moved) or 'counted_quantity' "
            "(what is physically there now).",
            next_steps=[("Ask the owner whether they are writing off an amount or "
                        "reporting a shelf count.")])

    on_hand = row["qty_on_hand_base"]
    if counted_quantity:
        rq = resolve_qty(row, counted_quantity)
        if isinstance(rq, ToolResult):
            return _retool(rq, tool)
        delta = rq.qty_base - on_hand
        movement_type = "adjustment"
        if delta == 0:
            return ok(tool, {"sku_code": row["sku_code"], "name": row["name"],
                             "unchanged": True,
                             "stock": stock_card(row),
                             "_note": "The count matches the book; nothing was posted."})
    else:
        rq = resolve_qty(row, quantity)
        if isinstance(rq, ToolResult):
            return _retool(rq, tool)
        # `movement` is a closed set in the schema and `validate_arguments`
        # enforces it before this runs, so the fallback is unreachable through
        # dispatch. It stays for a direct caller, but it is no longer load
        # bearing — and it must not be, because falling back to "adjustment"
        # turns a `return_in` (stock **in**) into a write-off (stock **out**).
        # The STOCK_WRITE_OFF confirmation below did catch that, which is why it
        # was survivable; a guard whose correctness depends on a later guard
        # noticing is not one.
        movement_type = movement if movement in (
            "damage", "expiry", "adjustment", "return_in") else "adjustment"
        delta = rq.qty_base if movement_type == "return_in" else -rq.qty_base

    if on_hand + delta < 0:
        return refuse(
            tool, RefusalCode.INSUFFICIENT_STOCK,
            f"{row['name']}: only {say_qty(row, on_hand)} on the book, so "
            f"{say_qty(row, abs(delta), with_pack_size=False)} cannot be "
            f"written off.",
            details={"sku_code": row["sku_code"], "on_hand": stock_card(row),
                     "requested_base": abs(delta)},
            next_steps=[(f"Tell the owner the book shows {say_qty(row, on_hand)} and "
                        f"ask how much to write off.")],
        )

    write_off_ack = 0
    if delta < 0:
        # "Don't delete stock" — the third guardrail. The schema refuses an
        # outbound non-sale movement unless write_off_ack = 1, and the flag is
        # only reachable through a token this tool issued in a refusal the owner
        # has seen. See kirana.tools.confirm for why a plain boolean is not
        # enough — and why the token is a single-use nonce rather than a bare
        # MAC. This is the one destructive, non-idempotent act in the system:
        # calling it twice posts two movements, so a replayable authorisation
        # here destroys stock, which is exactly what audit finding C2 was.
        loss = cogs_for(row, abs(delta))
        payload = {"sku_code": row["sku_code"], "delta_base": delta,
                   "movement": movement_type, "loss_paise": loss}
        valid, why = confirm.verify(confirm_token, confirm.ConfirmKind.STOCK_WRITE_OFF,
                                    payload, conn=conn, turn_key=ctx.turn_key)
        if not valid:
            return refuse(
                tool, RefusalCode.STOCK_WRITE_OFF,
                f"Taking {say_qty(row, abs(delta))} of {row['name']} off the book "
                f"destroys stock worth {format_paise(loss)}. That needs the owner's "
                f"say-so — it is not reversible by editing.",
                details={
                    "sku_code": row["sku_code"], "name": row["name"],
                    "movement": movement_type,
                    "quantity_display": say_qty(row, abs(delta)),
                    "on_hand_before": stock_card(row),
                    "on_hand_after_display": say_qty(row, on_hand + delta),
                    "value_at_cost": money(loss),
                    "reason": reason.strip(),
                    "confirm_token": confirm.issue(
                        confirm.ConfirmKind.STOCK_WRITE_OFF, payload,
                        conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                    "token_check": why,
                },
                next_steps=[
                    ("Put the quantity and its cost value to the owner and ask them to "
                    "confirm the write-off. End your turn there — do not call this "
                    "tool again in the same message."),
                    ("Only after they answer, call adjust_stock again with the same "
                    "arguments plus confirm_token. The token authorises exactly one "
                    "write-off; a second one needs a second question."),
                ],
            )
        write_off_ack = 1

    conn.execute(
        "INSERT INTO stock_movements(product_id, movement_type, delta_base,"
        " balance_after_base, reason, ref_type, ref_id, write_off_ack, actor)"
        " VALUES (?,?,?,?,?, 'manual', ?, ?, ?)",
        (row["id"], movement_type, delta, on_hand + delta, reason.strip(),
         row["id"], write_off_ack, ctx.actor),
    )
    fresh = conn.execute("SELECT * FROM products WHERE id=?", (row["id"],)).fetchone()
    return ok(tool, {
        "sku_code": row["sku_code"],
        "name": row["name"],
        "movement": movement_type,
        "delta_display": say_delta(row, delta),
        "reason": reason.strip(),
        "stock": stock_card(fresh),
        "value_written_off": money(cogs_for(row, abs(delta))) if delta < 0 else None,
        "write_off_acknowledged": bool(write_off_ack),
    })


# ---------------------------------------------------------------------------
# shared refusals
# ---------------------------------------------------------------------------


def _unknown_sku(tool: str, conn: sqlite3.Connection, sku: str, ctx: ToolContext,
                 line_index: int | None = None) -> ToolResult:
    block = candidate_block(conn, sku, ctx.prefs()) if sku else {"candidates": []}
    return refuse(
        tool, RefusalCode.UNKNOWN_PRODUCT,
        f"No catalogue item has the SKU code {sku!r}.",
        details={"sku_code": sku, "line_index": line_index,
                 "did_you_mean": block.get("candidates", [])[:5]},
        next_steps=[
            "Call find_products to resolve the owner's words into a real sku_code.",
            "Never invent a SKU, a price or a slab.",
        ],
    )


def _retool(result: ToolResult, tool: str) -> ToolResult:
    """Re-label a refusal produced by a shared helper with the calling tool's name."""
    assert result.refusal is not None
    return ToolResult(tool=tool, ok=False, refusal=result.refusal)
