"""Skill: documents — three tools, and a deliberate seam.

These tools do all the *thinking* about an artifact — resolve which invoice,
refuse a draft, assemble a complete payload from what was stored, hash the file,
record it in ``artifacts`` so "send me that bill again" is a lookup — and then
hand a dict to a renderer in :mod:`kirana.artifacts`, which does nothing but
write bytes.

Why not let the renderer query the database? Because then a PDF regenerated
next month would pick up today's product rows and print a *different tax
document* under the same serial. Snapshotting is a legal requirement, and the
cheapest way to make it structural is to give the renderer no database at all.

The renderers are stubs right now. The tools are not: they build and validate
the payload, then refuse with ``NOT_IMPLEMENTED`` carrying the payload's own
summary, so the seam is visible and testable before a single line of ReportLab
exists.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from ..artifacts import RendererNotAvailable, render_analysis_pptx, render_invoice_pdf
from ..gst import bp_to_percent_str
from ..money import amount_in_words, format_paise
from ..units import Dimension, format_base
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, money, ok, refuse
from .registry import register
from .schema import integer, obj, string

__all__ = ["build_analysis_payload", "build_invoice_payload"]


def _shop(ctx: ToolContext) -> dict[str, Any]:
    p = ctx.prefs()
    return {
        "name": p.get("shop_name", ""),
        "legal_name": p.get("shop_legal_name", p.get("shop_name", "")),
        "address": p.get("shop_address", ""),
        "gstin": p.get("shop_gstin", ""),
        "state_code": p.get("shop_state_code", ""),
        "state_name": p.get("shop_state_name", ""),
        "phone": p.get("shop_phone", ""),
    }


# ---------------------------------------------------------------------------
# payload builders — the tool's real work
# ---------------------------------------------------------------------------


def build_invoice_payload(ctx: ToolContext, conn: sqlite3.Connection,
                          bill: sqlite3.Row) -> dict[str, Any]:
    """Assemble INVOICE_PAYLOAD_V1 from the invoice **as issued**."""
    items = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=? ORDER BY line_no", (bill["id"],)
    ).fetchall()
    hsn = conn.execute(
        "SELECT * FROM v_bill_hsn_summary WHERE bill_id=? ORDER BY gst_rate_bp, hsn_code",
        (bill["id"],)).fetchall()
    pays = conn.execute(
        "SELECT * FROM payments WHERE bill_id=? ORDER BY id", (bill["id"],)).fetchall()
    tax_total = ((bill["total_cgst_paise"] or 0) + (bill["total_sgst_paise"] or 0)
                 + (bill["total_igst_paise"] or 0))
    return {
        "payload_version": "invoice/1",
        "shop": _shop(ctx),
        "invoice": {
            "invoice_no": bill["invoice_no"],
            "business_date": bill["business_date"],
            "finalized_at": bill["finalized_at"],
            "fy": bill["fy"],
            "tax_treatment": bill["tax_treatment"],
            "place_of_supply_state_code": bill["place_of_supply_state_code"],
            "status": bill["status"],
            "void_reason": bill["void_reason"],
        },
        "customer": ({"name": bill["customer_name_snapshot"]}
                     if bill["customer_name_snapshot"] else None),
        "lines": [{
            "position": i,
            "sku_code": r["sku_code"],
            "name": r["name_snapshot"],
            "hsn_code": r["hsn_code"],
            "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
            "quantity_display": r["qty_display"],
            "unit_price_paise": r["unit_price_paise"],
            "unit_price_display": format_paise(r["unit_price_paise"]),
            "discount_paise": r["discount_paise"],
            "taxable_paise": r["taxable_paise"],
            "cgst_paise": r["cgst_paise"],
            "sgst_paise": r["sgst_paise"],
            "igst_paise": r["igst_paise"],
            "line_total_paise": r["gross_paise"],
            "line_total_display": format_paise(r["gross_paise"]),
            "below_cost_acknowledged": bool(r["below_cost_ack"]),
        } for i, r in enumerate(items, start=1)],
        "hsn_summary": [{
            "hsn_code": h["hsn_code"],
            "gst_rate": bp_to_percent_str(h["gst_rate_bp"]),
            "taxable_paise": h["taxable_paise"],
            "cgst_paise": h["cgst_paise"],
            "sgst_paise": h["sgst_paise"],
            "igst_paise": h["igst_paise"],
            "tax_paise": h["cgst_paise"] + h["sgst_paise"] + h["igst_paise"],
        } for h in hsn],
        "totals": {
            "taxable_paise": bill["total_taxable_paise"],
            "cgst_paise": bill["total_cgst_paise"],
            "sgst_paise": bill["total_sgst_paise"],
            "igst_paise": bill["total_igst_paise"],
            "tax_total_paise": tax_total,
            "grand_total_paise": bill["grand_total_paise"],
            "round_off_paise": bill["round_off_paise"],
            "payable_paise": bill["total_payable_paise"],
            "payable_display": format_paise(bill["total_payable_paise"]),
            "amount_in_words": amount_in_words(bill["total_payable_paise"]),
        },
        "payments": [{"mode": p["mode"], "amount_paise": p["amount_paise"],
                      "amount_display": format_paise(p["amount_paise"]),
                      "reference": p["reference"]} for p in pays],
        "declarations": [
            ("Prices are inclusive of GST. The tax shown is carved out of the price, "
            "not added to it."),
            "Goods once sold will not be taken back unless damaged.",
            "E. & O.E.",
        ],
    }


def build_analysis_payload(ctx: ToolContext, conn: sqlite3.Connection,
                           start: str, end: str) -> dict[str, Any]:
    """Assemble ANALYSIS_PAYLOAD_V1. Gap-filled daily series, real figures only."""
    from .reporting import _sales_block, _top_items

    head = _sales_block(conn, start, end)
    daily_rows = {r["business_date"]: r for r in conn.execute(
        "SELECT business_date, COUNT(*) AS bills,"
        " COALESCE(SUM(total_payable_paise),0) AS sales,"
        " COALESCE(SUM(total_cgst_paise+total_sgst_paise+total_igst_paise),0) AS tax"
        " FROM bills WHERE status='finalized' AND business_date BETWEEN ? AND ?"
        " GROUP BY business_date", (start, end)).fetchall()}
    margin_rows = {r["d"]: r["m"] for r in conn.execute(
        "SELECT b.business_date AS d, SUM(bi.gross_paise - bi.cogs_paise) AS m"
        " FROM bill_items bi JOIN bills b ON b.id=bi.bill_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?"
        " GROUP BY b.business_date", (start, end)).fetchall()}
    dates = [r["d"] for r in conn.execute(
        "WITH RECURSIVE d(d) AS (SELECT ? UNION ALL SELECT date(d,'+1 day') FROM d"
        " WHERE d < ?) SELECT d FROM d", (start, end)).fetchall()]
    daily = [{
        "date": d,
        "sales_paise": daily_rows[d]["sales"] if d in daily_rows else 0,
        "bill_count": daily_rows[d]["bills"] if d in daily_rows else 0,
        "gst_paise": daily_rows[d]["tax"] if d in daily_rows else 0,
        "margin_paise": margin_rows.get(d, 0),
    } for d in dates]

    slabs = [{
        "gst_rate": bp_to_percent_str(r["gst_rate_bp"]),
        "taxable_paise": r["taxable"],
        "tax_paise": r["tax"],
    } for r in conn.execute(
        "SELECT bi.gst_rate_bp, SUM(bi.taxable_paise) AS taxable,"
        " SUM(bi.cgst_paise+bi.sgst_paise+bi.igst_paise) AS tax"
        " FROM bill_items bi JOIN bills b ON b.id=bi.bill_id"
        " WHERE b.status='finalized' AND b.business_date BETWEEN ? AND ?"
        " GROUP BY bi.gst_rate_bp ORDER BY bi.gst_rate_bp", (start, end)).fetchall()]

    states = conn.execute(
        "SELECT SUM(CASE WHEN qty_on_hand_base <= 0 THEN 1 ELSE 0 END) AS out_,"
        " SUM(CASE WHEN qty_on_hand_base > 0 AND qty_on_hand_base <= reorder_level_base"
        "     THEN 1 ELSE 0 END) AS low,"
        " SUM(CASE WHEN qty_on_hand_base > reorder_level_base THEN 1 ELSE 0 END) AS ok_"
        " FROM products WHERE is_active=1").fetchone()
    reorder = [{
        "sku_code": r["sku_code"], "name": r["name"],
        "on_hand_display": format_base(r["qty_on_hand_base"], Dimension(r["dimension"])),
        "suggested_order_display": format_base(
            max(0, r["shortfall_base"]), Dimension(r["dimension"])),
    } for r in conn.execute("SELECT * FROM v_reorder_suggestions LIMIT 10").fetchall()]

    debtors = conn.execute(
        "SELECT name, balance_paise FROM v_khata_balance WHERE balance_paise > 0"
        " ORDER BY balance_paise DESC LIMIT 5").fetchall()
    outstanding = conn.execute(
        "SELECT COALESCE(SUM(balance_paise),0) AS b FROM v_khata_balance"
        " WHERE balance_paise > 0").fetchone()["b"]

    bills = head["bill_count"]
    sales = head["total_sales"]["paise"]
    margin = head["gross_margin"]["paise"]
    insights = _insights(head, daily, reorder, outstanding)

    return {
        "payload_version": "analysis/1",
        "shop": _shop(ctx),
        "period": {"from": start, "to": end, "days": len(dates),
                   "label": start if start == end else f"{start} to {end}"},
        "headline": {
            "total_sales_paise": sales,
            "total_sales_display": format_paise(sales),
            "bill_count": bills,
            "average_bill_paise": (sales // bills) if bills else 0,
            "gst_collected_paise": head["gst_collected"]["paise"],
            "gross_margin_paise": margin,
            "margin_pct_bp": (margin * 10_000 // sales) if sales else 0,
        },
        "daily": daily,
        "top_items": [{
            "sku_code": t["sku_code"], "name": t["name"],
            "quantity_display": t["quantity_display"],
            "revenue_paise": t["revenue"]["paise"],
            "margin_paise": t["margin"]["paise"],
        } for t in _top_items(conn, start, end, 8)],
        "slabs": slabs,
        "tender": {
            "cash_paise": head["tender"]["cash"]["paise"],
            "upi_paise": head["tender"]["upi"]["paise"],
            "card_paise": head["tender"]["card"]["paise"],
            "khata_paise": head["tender"]["khata_credit"]["paise"],
        },
        "stock_health": {"ok": states["ok_"] or 0, "low": states["low"] or 0,
                         "out": states["out_"] or 0, "reorder_list": reorder},
        "khata": {
            "outstanding_paise": outstanding,
            "customer_count": len(debtors),
            "top_debtors": [{"name": d["name"], "balance_paise": d["balance_paise"]}
                            for d in debtors],
        },
        "insights": insights,
    }


def _insights(head: dict[str, Any], daily: list[dict[str, Any]],
              reorder: list[dict[str, Any]], outstanding: int) -> list[str]:
    """Short sentences, each one derived from a figure already in the payload."""
    out: list[str] = []
    sales = head["total_sales"]["paise"]
    if daily:
        best = max(daily, key=lambda d: d["sales_paise"])
        if best["sales_paise"]:
            out.append(f"Best day was {best['date']} at "
                       f"{format_paise(best['sales_paise'])} across "
                       f"{best['bill_count']} bills.")
    if sales:
        margin_pct = head["gross_margin"]["paise"] * 100 / sales
        out.append(f"Gross margin was {format_paise(head['gross_margin']['paise'])}, "
                   f"{margin_pct:.1f}% of sales.")
        cash = head["tender"]["cash"]["paise"]
        upi = head["tender"]["upi"]["paise"]
        if cash + upi:
            out.append(f"UPI accounted for {upi * 100 // max(1, cash + upi)}% of "
                       f"counter takings against cash.")
    if head["tender"]["khata_credit"]["paise"]:
        out.append(f"{format_paise(head['tender']['khata_credit']['paise'])} of goods "
                   f"left on credit in the period; "
                   f"{format_paise(outstanding)} is outstanding in total.")
    if reorder:
        out.append(f"{len(reorder)} item(s) are at or below reorder level, starting with "
                   f"{reorder[0]['name']}.")
    return out


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------


def _record(conn: sqlite3.Connection, kind: str, path: Path, *, bill_id: int | None,
            period: tuple[str, str] | None, key: str) -> dict[str, Any]:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    conn.execute(
        "INSERT INTO artifacts(kind, path, bill_id, period_start, period_end, sha256,"
        " bytes, idempotency_key) VALUES (?,?,?,?,?,?,?,?)",
        (kind, str(path), bill_id, period[0] if period else None,
         period[1] if period else None, digest, len(data), key),
    )
    artifact_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    return {"artifact_id": artifact_id, "kind": kind, "path": str(path),
            "sha256": digest, "bytes": len(data)}


@register(
    "create_invoice_pdf",
    skill="documents",
    mutating=True,
    rules=("a draft has no invoice, so it cannot be rendered",
           ("the payload is snapshotted from the invoice as issued; the renderer has "
           "no database access and cannot reprint at today's prices"),
           "regenerating returns the existing file rather than a second copy"),
    description=(
        "Produce the GST tax invoice PDF for a finalized bill and return the file for "
        "sending. Refused for a draft — a draft has no invoice number and no legal "
        "total. Calling it twice returns the file that already exists."
    ),
    schema=obj(
        {
            "bill_id": string("The finalized bill. Use the bill_id from finalize_bill, "
                              "or find it by invoice_no."),
            "invoice_no": string("Alternative to bill_id, e.g. 'INV/2026-27/00007'."),
            "regenerate": string("'true' to rebuild even if a file already exists."),
        },
        required=[],
    ),
)
def create_invoice_pdf(ctx: ToolContext, conn: sqlite3.Connection, *,
                       bill_id: Any = None, invoice_no: str | None = None,
                       regenerate: Any = None) -> ToolResult:
    tool = "create_invoice_pdf"
    if bill_id in (None, "") and not invoice_no:
        recent = conn.execute(
            "SELECT id, invoice_no, total_payable_paise FROM bills"
            " WHERE status='finalized' ORDER BY id DESC LIMIT 5").fetchall()
        return refuse(
            tool, RefusalCode.INVALID_ARGUMENT,
            "Say which bill. 'that bill' has to be resolved to one invoice.",
            details={"recent_invoices": [
                {"bill_id": r["id"], "invoice_no": r["invoice_no"],
                 "payable": money(r["total_payable_paise"])} for r in recent]},
            next_steps=["If the owner means the last one, use the top entry.",
                        "Otherwise read the list back and ask which."],
        )
    if invoice_no and bill_id in (None, ""):
        row = conn.execute("SELECT * FROM bills WHERE invoice_no=?",
                           (invoice_no,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM bills WHERE id=?", (int(bill_id),)).fetchone()
    if row is None:
        return refuse(tool, RefusalCode.UNKNOWN_BILL,
                      f"No bill matches {invoice_no or bill_id!r}.")
    if row["status"] == "draft":
        return refuse(
            tool, RefusalCode.BILL_NOT_DRAFT,
            "That bill is still a draft. A draft has no invoice number and no legal "
            "total, so there is nothing to print.",
            details={"bill_id": row["id"]},
            next_steps=[("Ask the owner how it is being paid, then finalize_bill, then "
                        "come back for the PDF.")],
        )

    existing = conn.execute(
        "SELECT * FROM artifacts WHERE bill_id=? AND kind='invoice_pdf'"
        " ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    if existing is not None and str(regenerate).lower() not in ("true", "1", "yes"):
        return ok(tool, {
            "artifact_id": existing["id"], "kind": "invoice_pdf",
            "path": existing["path"], "sha256": existing["sha256"],
            "bytes": existing["bytes"], "invoice_no": row["invoice_no"],
            "reused_existing": True,
        })

    payload = build_invoice_payload(ctx, conn, row)
    out_dir = Path(ctx.artifacts_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = (row["invoice_no"] or f"bill-{row['id']}").replace("/", "-")
    out_path = out_dir / f"{safe}.pdf"

    try:
        render_invoice_pdf(payload, out_path)
    except RendererNotAvailable as exc:
        return refuse(
            tool, RefusalCode.NOT_IMPLEMENTED, str(exc),
            details={"invoice_no": row["invoice_no"],
                     "payload_version": payload["payload_version"],
                     "payload_summary": {
                         "lines": len(payload["lines"]),
                         "payable": payload["totals"]["payable_display"],
                         "hsn_rows": len(payload["hsn_summary"])}},
            next_steps=[("Tell the owner the PDF is not available yet and read the "
                        "invoice figures out instead.")],
        )

    record = _record(conn, "invoice_pdf", out_path, bill_id=row["id"], period=None,
                     key=f"invoice_pdf:{row['invoice_no']}")
    return ok(tool, {**record, "invoice_no": row["invoice_no"],
                     "payable": money(row["total_payable_paise"])})


@register(
    "create_analysis_deck",
    skill="documents",
    mutating=True,
    rules=(("every figure on a slide comes from the payload this tool builds from the "
           "ledger; the renderer has no database access"),),
    description=(
        "Build the PPTX business-analysis deck: sales trend, top items, GST collected, "
        "tender mix, stock health and khata exposure, with real charts. Defaults to the "
        "last 7 business days."
    ),
    schema=obj(
        {
            "date_from": string("Start of the period, YYYY-MM-DD. Defaults to 6 days ago."),
            "date_to": string("End of the period, YYYY-MM-DD. Defaults to today."),
            "title": string("Deck title, if the owner asked for one."),
        },
        required=[],
    ),
)
def create_analysis_deck(ctx: ToolContext, conn: sqlite3.Connection, *,
                         date_from: str | None = None, date_to: str | None = None,
                         title: str | None = None) -> ToolResult:
    tool = "create_analysis_deck"
    today = conn.execute("SELECT date('now','+330 minutes') AS d").fetchone()["d"]
    end = date_to or today
    start = date_from or conn.execute(
        "SELECT date(?, '-6 days') AS d", (end,)).fetchone()["d"]
    if start > end:
        return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                      f"The period starts ({start}) after it ends ({end}).")

    payload = build_analysis_payload(ctx, conn, start, end)
    if title:
        payload["period"]["label"] = title

    out_dir = Path(ctx.artifacts_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"analysis-{start}_to_{end}.pptx"

    try:
        render_analysis_pptx(payload, out_path)
    except RendererNotAvailable as exc:
        return refuse(
            tool, RefusalCode.NOT_IMPLEMENTED, str(exc),
            details={"period": payload["period"],
                     "payload_version": payload["payload_version"],
                     "headline": payload["headline"],
                     "insights": payload["insights"]},
            next_steps=[("Tell the owner the deck is not available yet and read the "
                        "headline figures and insights out instead — they are real.")],
        )

    record = _record(conn, "analysis_pptx", out_path, bill_id=None,
                     period=(start, end), key=f"analysis:{start}:{end}")
    return ok(tool, {**record, "period": payload["period"],
                     "headline": payload["headline"], "insights": payload["insights"]})


@register(
    "list_artifacts",
    skill="documents",
    mutating=False,
    rules=("'send me that bill again' is a lookup, not a regeneration",),
    description=(
        "List the invoices and decks that have already been generated, newest first, "
        "with their file paths and sizes. 'send me that bill again' is a lookup, not a "
        "rebuild — check here first so the owner gets the file that was actually issued "
        "rather than a fresh one that might differ."
    ),
    schema=obj(
        {
            "kind": string("Filter.", enum=["invoice_pdf", "analysis_pptx", "report_pdf",
                                            "csv"]),
            "bill_id": string("Only artifacts for this bill."),
            "limit": integer("Default 10.", minimum=1, default=10),
        },
        required=[],
    ),
)
def list_artifacts(ctx: ToolContext, conn: sqlite3.Connection, *, kind: str | None = None,
                   bill_id: Any = None, limit: int = 10) -> ToolResult:
    clauses, params = [], []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if bill_id not in (None, ""):
        clauses.append("bill_id = ?")
        params.append(int(bill_id))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))
    rows = conn.execute(
        f"SELECT a.*, b.invoice_no FROM artifacts a LEFT JOIN bills b ON b.id=a.bill_id"
        f"{where} ORDER BY a.id DESC LIMIT ?", params).fetchall()
    return ok("list_artifacts", {
        "artifacts": [{
            "artifact_id": r["id"], "kind": r["kind"], "path": r["path"],
            "invoice_no": r["invoice_no"], "period": [r["period_start"], r["period_end"]],
            "bytes": r["bytes"], "created_at": r["created_at"],
        } for r in rows],
        "count": len(rows),
    })
