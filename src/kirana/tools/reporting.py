"""Skill: reporting — three tools, and the boundary is the point.

``get_sales_summary`` answers "today's sales?". ``close_day`` *closes the day*.
They are deliberately not one tool, because the brief phrases them as one
capability ("Daily close: `today's sales?` / `close the day`") and merging them
would mean the owner asking a question and accidentally locking the books.
Closing writes a ``day_closures`` row, after which a trigger refuses to date any
further sale into that day — that is a real, irreversible event and it needs its
own verb.

Having its own verb is not, on its own, enough. ``close_day()`` with no arguments
used to succeed on the first call, which meant the single most destructive read
of an ambiguous message ("let's wrap up today") locked the books with nothing but
a skill file standing in the way. Since there is no reopen tool, it now takes the
same single-use confirmation token as a stock write-off: the first call refuses
with the day's figures, and only a token issued in an *earlier* turn closes
anything. The asymmetry a reviewer would otherwise notice — writing off two
packets of Maggi needs an HMAC, locking the day's books does not — is gone.

And the guard is still not the same thing as the judgement. The eval case
``asking-about-the-day-does-not-close-it`` went 0/3 with the handshake refusing
every time: the books were never at risk, and the model reached for the one-way
door on every repetition of *"chalo aaj ka kaam khatam karte hain"*. The cause
was in this file. ``close_day``'s own description said *"The first call is also
REFUSED, with the day's figures and a confirm_token: read the figures to the
owner"* — which describes the eager first call as the sanctioned way to raise the
subject, two sentences after telling the model not to make it. The description is
re-read on every request; the caveat lost to the operational instruction next to
it. So the fix is here and not in a playbook: the first call is now described as
what it is — an act that mints a live authorisation redeemable on the owner's
next message — and the route to *asking* is named explicitly as
``get_sales_summary``, which is free. See D316.

``get_gst_summary`` is separate from ``get_sales_summary`` for a different
reason: it is grouped by HSN and slab rather than by day and tender, because
that is the shape GSTR-1 wants. Same rows, different question, different
grouping — and a single tool with a ``group_by`` argument would return two
incompatible shapes under one schema, which is how a model ends up quoting the
wrong column.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..gst import bp_to_percent_str
from ..money import format_paise
from . import confirm
from .common import say_qty
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, money, ok, refuse
from .registry import register
from .schema import integer, obj, string

__all__: list[str] = []


def _today(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT date('now','+330 minutes') AS d").fetchone()["d"]


#: How many business dates ``day_status`` will name individually. A month-long
#: GST query would otherwise put thirty-one date strings in front of the model
#: to make a point about one of them.
MAX_LISTED_DATES = 14


def _dates(conn: sqlite3.Connection, start: str, end: str) -> list[str]:
    """Every business date in the range, oldest first, capped."""
    rows = conn.execute(
        "WITH RECURSIVE d(x) AS (SELECT ? UNION ALL"
        " SELECT date(x,'+1 day') FROM d WHERE x < ?)"
        " SELECT x FROM d LIMIT ?", (start, end, MAX_LISTED_DATES)).fetchall()
    return [r["x"] for r in rows]


def _range(conn: sqlite3.Connection, date: str | None, date_from: str | None,
           date_to: str | None) -> tuple[str, str]:
    if date:
        return date, date
    today = _today(conn)
    return (date_from or today), (date_to or date_from or today)


def _sales_block(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    agg = conn.execute(
        "SELECT COUNT(DISTINCT id) AS bills,"
        " COALESCE(SUM(total_taxable_paise),0) AS taxable,"
        " COALESCE(SUM(total_cgst_paise),0) AS cgst,"
        " COALESCE(SUM(total_sgst_paise),0) AS sgst,"
        " COALESCE(SUM(total_igst_paise),0) AS igst,"
        " COALESCE(SUM(total_payable_paise),0) AS payable"
        " FROM bills WHERE status='finalized' AND business_date BETWEEN ? AND ?",
        (start, end),
    ).fetchone()
    tender = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN p.mode='cash'  THEN p.amount_paise END),0) AS cash,"
        " COALESCE(SUM(CASE WHEN p.mode='upi'   THEN p.amount_paise END),0) AS upi,"
        " COALESCE(SUM(CASE WHEN p.mode='card'  THEN p.amount_paise END),0) AS card,"
        " COALESCE(SUM(CASE WHEN p.mode='khata' THEN p.amount_paise END),0) AS khata"
        " FROM payments p JOIN bills b ON b.id=p.bill_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?",
        (start, end),
    ).fetchone()
    margin = conn.execute(
        "SELECT COALESCE(SUM(bi.gross_paise - bi.cogs_paise),0) AS m"
        " FROM bill_items bi JOIN bills b ON b.id=bi.bill_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?",
        (start, end),
    ).fetchone()["m"]
    tax = agg["cgst"] + agg["sgst"] + agg["igst"]
    return {
        "bill_count": agg["bills"],
        "taxable": money(agg["taxable"]),
        "cgst": money(agg["cgst"]),
        "sgst": money(agg["sgst"]),
        "igst": money(agg["igst"]),
        "gst_collected": money(tax),
        "total_sales": money(agg["payable"]),
        "gross_margin": money(margin),
        "tender": {
            "cash": money(tender["cash"]), "upi": money(tender["upi"]),
            "card": money(tender["card"]), "khata_credit": money(tender["khata"]),
        },
    }


def _top_items(conn: sqlite3.Connection, start: str, end: str, limit: int = 5):
    rows = conn.execute(
        "SELECT bi.sku_code, bi.name_snapshot, p.dimension, p.is_loose,"
        " p.pack_qty_base, p.display_unit, p.name,"
        " SUM(bi.qty_base) AS qty, SUM(bi.gross_paise) AS gross,"
        " SUM(bi.gross_paise - bi.cogs_paise) AS margin,"
        " COUNT(DISTINCT bi.bill_id) AS bills"
        " FROM bill_items bi JOIN bills b ON b.id=bi.bill_id"
        " JOIN products p ON p.id=bi.product_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?"
        " GROUP BY bi.sku_code, bi.name_snapshot, p.dimension, p.is_loose,"
        " p.pack_qty_base, p.display_unit, p.name"
        " ORDER BY gross DESC LIMIT ?",
        (start, end, limit),
    ).fetchall()
    return [{
        "sku_code": r["sku_code"], "name": r["name_snapshot"],
        "quantity_display": say_qty(r, r["qty"]),
        "revenue": money(r["gross"]), "margin": money(r["margin"]),
        "appeared_on_bills": r["bills"],
    } for r in rows]


# ===========================================================================

@register(
    "get_sales_summary",
    skill="reporting",
    mutating=False,
    rules=("read-only: asking about the day never closes it",
           "the business date is IST, so a 23:00 UTC sale belongs to the next Indian day"),
    description=(
        "Sales for a day or a date range: total, GST collected, cash/UPI/card/khata "
        "split, bill count, gross margin and the top items. It changes nothing.\n"
        "This is the answer to 'today's sales?', and it is also what you read before "
        "putting the closing question to the owner: it carries every figure that "
        "question needs, so asking whether to close costs nothing and moves nothing. "
        "close_day is for after he has answered."
    ),
    schema=obj(
        {
            "date": string("A single business date, YYYY-MM-DD. Defaults to today (IST)."),
            "date_from": string("Start of a range, YYYY-MM-DD."),
            "date_to": string("End of a range, YYYY-MM-DD."),
            "top_items": integer("How many top items. Default 5.", minimum=1, default=5),
        },
        required=[],
    ),
)
def get_sales_summary(ctx: ToolContext, conn: sqlite3.Connection, *,
                      date: str | None = None, date_from: str | None = None,
                      date_to: str | None = None, top_items: int = 5) -> ToolResult:
    start, end = _range(conn, date, date_from, date_to)
    block = _sales_block(conn, start, end)
    closed = conn.execute(
        "SELECT business_date FROM day_closures WHERE business_date BETWEEN ? AND ?",
        (start, end)).fetchall()
    drafts = conn.execute(
        "SELECT COUNT(*) AS c FROM bills WHERE status='draft'").fetchone()["c"]
    shut = {r["business_date"] for r in closed}
    return ok("get_sales_summary", {
        "from": start, "to": end,
        **block,
        "top_items": _top_items(conn, start, end, max(1, int(top_items))),
        "days_already_closed": sorted(shut),
        # The holding line, and it is here rather than in a playbook because this
        # is the result the model is holding in the turn where it decides whether
        # to reach for the one-way door. See D317: the two surfaces that are
        # re-read every turn are a tool's description and a tool's result, and
        # "the day is still open" is a fact, not an exhortation.
        "day_status": {
            "business_dates_still_open": [d for d in _dates(conn, start, end)
                                          if d not in shut],
            "business_dates_closed": sorted(shut),
            "_note": ("Open is the ordinary state of a business day and needs no "
                      "action. Closing one is a separate instruction the owner "
                      "gives in words; nothing in this result closes anything, and "
                      "nothing here is a reason to. If he has only gestured at the "
                      "day ending, put the question to him and wait for the answer "
                      "before anything is closed."),
        },
        "open_drafts": drafts,
        "_note": ("Business dates are IST. 'khata_credit' is the value of goods that "
                  "left on credit — it is not money in the till."),
    })


@register(
    "get_gst_summary",
    skill="reporting",
    mutating=False,
    rules=(("tax figures are read from what was stored on each invoice line, never "
           "recomputed from live product rows"),),
    description=(
        "GST collected, broken down by HSN code and slab, for a date range. The shape "
        "a GSTR-1 return wants. Use it for 'how much GST did I collect this month?' and "
        "for the tax slide of an analysis deck."
    ),
    schema=obj(
        {
            "date_from": string("Start, YYYY-MM-DD. Defaults to today."),
            "date_to": string("End, YYYY-MM-DD. Defaults to date_from."),
        },
        required=[],
    ),
)
def get_gst_summary(ctx: ToolContext, conn: sqlite3.Connection, *,
                    date_from: str | None = None,
                    date_to: str | None = None) -> ToolResult:
    start, end = _range(conn, None, date_from, date_to)
    rows = conn.execute(
        "SELECT bi.hsn_code, bi.gst_rate_bp,"
        " SUM(bi.taxable_paise) AS taxable, SUM(bi.cgst_paise) AS cgst,"
        " SUM(bi.sgst_paise) AS sgst, SUM(bi.igst_paise) AS igst,"
        " COUNT(DISTINCT bi.bill_id) AS bills"
        " FROM bill_items bi JOIN bills b ON b.id=bi.bill_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?"
        " GROUP BY bi.hsn_code, bi.gst_rate_bp ORDER BY bi.gst_rate_bp, bi.hsn_code",
        (start, end),
    ).fetchall()
    total_tax = sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows)
    return ok("get_gst_summary", {
        "from": start, "to": end,
        "by_hsn_and_slab": [{
            "hsn_code": r["hsn_code"], "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
            "taxable": money(r["taxable"]), "cgst": money(r["cgst"]),
            "sgst": money(r["sgst"]), "igst": money(r["igst"]),
            "tax": money(r["cgst"] + r["sgst"] + r["igst"]),
            "bills": r["bills"],
        } for r in rows],
        "total_taxable": money(sum(r["taxable"] for r in rows)),
        "total_gst": money(total_tax),
        "_note": ("Zero-rated rows are real supplies with no tax — report them, do not "
                  "drop them. Figures come from the slab snapshotted on each invoice "
                  "line, so a later rate change does not rewrite history."),
    })


@register(
    "close_day",
    skill="reporting",
    mutating=True,
    rules=(("closing is an event: after it, a trigger refuses to finalize any bill into "
           "that business date"),
           "refuses while drafts are still open, naming them",
           ("irreversible and there is no reopen tool, so it is refused with "
           "CONFIRMATION_REQUIRED and a single-use token until the owner has seen the "
           "day's figures"),
           "idempotent: closing twice returns the original closure"),
    description=(
        "Lock the books for a business day. A real, one-way event: afterwards no bill "
        "can be dated into that day and there is no tool that reopens it.\n"
        "Reach for it only when the owner has told you to close and the message admits "
        "no other reading. A message that gestures at the day ending — that the work is "
        "finished, that it is time to wrap up — is not that instruction. With one of "
        "those, ask him whether to close the books, and call nothing that turn.\n"
        "You never need this tool in order to ask. get_sales_summary already holds every "
        "figure the closing question needs and changes nothing, so the question is free; "
        "this call is not.\n"
        "Two calls, and the first one is not free either. It is REFUSED, and it mints a "
        "single-use confirm_token, live for fifteen minutes and redeemable on whatever "
        "the owner says next — so a first call made on a maybe leaves a loaded "
        "authorisation lying in the conversation. That refusal is a safety net under a "
        "close that was already meant, not a way to raise the subject. The second call, "
        "in a later message and only after the owner has answered, carries the token and "
        "closes the day.\n"
        "Also refused while any bill is still a draft, naming them, so nothing "
        "half-built is stranded."
    ),
    schema=obj(
        {
            "date": string("Business date to close, YYYY-MM-DD. Defaults to today (IST)."),
            "note": string("Anything the owner wants recorded against the close."),
            "confirm_token": string(
                "Only when re-sending after a CONFIRMATION_REQUIRED refusal, using the "
                "token that refusal returned, in a later message than the one that got "
                "it."),
        },
        required=[],
    ),
)
def close_day(ctx: ToolContext, conn: sqlite3.Connection, *, date: str | None = None,
              note: str | None = None,
              confirm_token: str | None = None) -> ToolResult:
    tool = "close_day"
    business_date = date or _today(conn)

    existing = conn.execute(
        "SELECT * FROM day_closures WHERE business_date=?", (business_date,)).fetchone()
    if existing is not None:
        return refuse(
            tool, RefusalCode.ALREADY_CLOSED,
            f"{business_date} was already closed at {existing['closed_at']}.",
            details={"business_date": business_date,
                     "bill_count": existing["bill_count"],
                     "total_sales": money(existing["total_sales_paise"]),
                     "gst_collected": money(existing["total_tax_paise"])},
            next_steps=["Read the stored figures back rather than closing again."],
        )

    drafts = conn.execute(
        "SELECT id, created_at FROM bills WHERE status='draft' ORDER BY id").fetchall()
    if drafts:
        from .billing import _bill, draft_view
        return refuse(
            tool, RefusalCode.OPEN_DRAFTS,
            f"{len(drafts)} bill(s) are still being built. Closing now would strand them.",
            details={"drafts": [draft_view(conn, _bill(conn, d["id"])) for d in drafts]},
            next_steps=[
                "Read the open drafts back to the owner.",
                ("Ask for each: finalize it (finalize_bill) or throw it away "
                "(discard_draft), then close again."),
            ],
        )

    block = _sales_block(conn, business_date, business_date)

    # Closing is irreversible and there is no reopen tool. Writing off two
    # packets of Maggi asks the owner first; locking a day's books must not ask
    # for less. Same handshake as every other irreversible act — see
    # kirana.tools.confirm.
    #
    # The payload carries the day's own figures, so the token self-invalidates
    # if anything is finalized between the question and the answer: the owner
    # confirmed *these* numbers, and if they moved they are asked again. That
    # matters here more than anywhere else, because "close the day" is the one
    # command whose whole content is the figures that go with it.
    payload = {"business_date": business_date,
               "bill_count": block["bill_count"],
               "total_sales_paise": block["total_sales"]["paise"],
               "total_tax_paise": block["gst_collected"]["paise"]}
    valid, why = confirm.verify(confirm_token, confirm.ConfirmKind.DAY_CLOSE, payload,
                                conn=conn, turn_key=ctx.turn_key)
    if not valid:
        collected = (block["tender"]["cash"]["paise"] + block["tender"]["upi"]["paise"]
                     + block["tender"]["card"]["paise"])
        return refuse(
            tool, RefusalCode.CONFIRMATION_REQUIRED,
            f"Closing {business_date} locks the books for that day — no bill can be "
            f"dated into it afterwards, and there is no way to reopen it. "
            f"{block['bill_count']} bill(s), "
            f"{format_paise(block['total_sales']['paise'])} in sales, "
            f"{format_paise(block['gst_collected']['paise'])} GST. Nothing has been "
            f"closed yet.",
            details={
                "business_date": business_date,
                **block,
                "money_collected": money(collected),
                "top_items": _top_items(conn, business_date, business_date, 5),
                "confirm_token": confirm.issue(
                    confirm.ConfirmKind.DAY_CLOSE, payload,
                    conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                "token_check": why,
            },
            next_steps=[
                # First, because the cheapest recovery from an early reach is to
                # not compound it. A refusal that only describes how to go
                # forward turns a misread into a close-shaped question, and the
                # owner then has to argue his way out of an act he never asked
                # for. D270: name what survives — here, an open day and a
                # conversation that never mentioned closing.
                ("If the owner did not actually ask to close — if this was a reading of "
                "what he might have meant — do not put it to him as a confirmation. The "
                "day is untouched. Answer what he did ask, and let him raise closing."),
                ("Otherwise read the day back to the owner — takings, tender split, GST "
                "— and ask whether to close. End your turn on that question."),
                ("Only after they answer, call close_day again with the same date plus "
                "confirm_token."),
                ("If another bill is finalized in the meantime the token stops matching "
                "and the owner is asked again with the new figures. That is intended."),
            ],
        )

    conn.execute(
        "INSERT INTO day_closures(business_date, closed_by, bill_count, total_sales_paise,"
        " total_tax_paise, cash_paise, upi_paise, card_paise, khata_paise, note,"
        " idempotency_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (business_date, ctx.actor, block["bill_count"], block["total_sales"]["paise"],
         block["gst_collected"]["paise"], block["tender"]["cash"]["paise"],
         block["tender"]["upi"]["paise"], block["tender"]["card"]["paise"],
         block["tender"]["khata_credit"]["paise"], note, f"close:{business_date}"),
    )

    outstanding = conn.execute(
        "SELECT COALESCE(SUM(balance_paise),0) AS b FROM v_khata_balance"
        " WHERE balance_paise > 0").fetchone()["b"]
    return ok(tool, {
        "business_date": business_date,
        **block,
        "top_items": _top_items(conn, business_date, business_date, 5),
        "khata_outstanding_after_close": money(outstanding),
        "cash_in_till": money(block["tender"]["cash"]["paise"]),
        "confirmed_by_owner": True,
        "_note": (
            f"{business_date} is now closed. No further bill can be dated into it. "
            f"Money actually collected is cash + UPI + card = "
            f"{format_paise(block['tender']['cash']['paise'] + block['tender']['upi']['paise'] + block['tender']['card']['paise'])}"
            f"; the khata figure is goods that left on credit."
        ),
    })
