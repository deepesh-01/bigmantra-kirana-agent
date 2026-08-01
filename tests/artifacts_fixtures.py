"""Payload fixtures for the renderer tests.

Two sources, on purpose:

* :func:`invoice_from_db` drives the *real* path — seed the catalogue, cut a
  bill through ``dispatch``, and ask ``build_invoice_payload`` for the payload
  the tool would hand a renderer. That is what proves the renderer and the tool
  layer agree about the shape.
* :func:`synthetic_invoice` builds a payload the seed catalogue cannot produce
  (thirty lines against fifteen SKUs, a 90-character product name, a total that
  lands on a fraction of a rupee). The money in it is computed by
  :mod:`kirana.gst` — the same engine the database CHECKs transcribe — so a
  synthetic fixture is still arithmetically real, and the test can assert the
  page against it to the paisa.

Neither of them lets the renderer near a database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kirana.gst import TaxLineInput, TaxTreatment, bp_to_percent_str, compute_bill
from kirana.money import amount_in_words, format_paise

# The half-rate labels and the conditional declarations are the *tool's*
# decisions, not the fixture's. Importing them keeps a synthetic payload
# shaped exactly like one `build_invoice_payload` would hand a renderer, so a
# renderer test cannot pass against a payload the tool never produces.
from kirana.tools.documents import _declarations, half_rate_str

__all__ = [
    "SHOP",
    "analysis_payload",
    "invoice_from_db",
    "make_invoice_payload",
    "synthetic_invoice",
]

SHOP = {
    "name": "Shree Ganesh Kirana Stores",
    "legal_name": "Shree Ganesh Kirana Stores",
    "address": "Shop No. 4, Laxmi Market, FC Road, Shivajinagar, Pune 411005",
    "gstin": "27XXXXX0000X1Z5",
    "state_code": "27",
    "state_name": "Maharashtra",
    "phone": "+919812345678",
}


# ---------------------------------------------------------------------------
# synthetic — computed by kirana.gst, so the figures reconcile for real
# ---------------------------------------------------------------------------


def make_invoice_payload(
    specs: list[dict[str, Any]],
    *,
    invoice_no: str = "INV/2026-27/00042",
    business_date: str = "2026-08-01",
    customer: str | None = None,
    treatment: TaxTreatment = TaxTreatment.INTRA_STATE,
    payments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an INVOICE_PAYLOAD_V1 whose money comes from :mod:`kirana.gst`.

    ``specs`` entries are ``{name, hsn, rate_bp, qty_base, unit_price_paise,
    basis, qty_display}``.
    """
    inputs = [
        TaxLineInput(
            qty_base=s["qty_base"],
            unit_price_paise=s["unit_price_paise"],
            price_basis_base_qty=s["basis"],
            gst_rate_bp=s["rate_bp"],
            hsn_code=s["hsn"],
            description=s["name"],
            line_no=i,
        )
        for i, s in enumerate(specs, start=1)
    ]
    bill = compute_bill(inputs, treatment)

    lines = []
    for spec, line in zip(specs, bill.lines, strict=True):
        lines.append({
            "position": line.line_no,
            "sku_code": spec.get("sku", f"SKU-{line.line_no:03d}"),
            "name": spec["name"],
            "hsn_code": line.hsn_code,
            "gst_rate": bp_to_percent_str(line.gst_rate_bp),
            "cgst_rate": half_rate_str(line.gst_rate_bp),
            "sgst_rate": half_rate_str(line.gst_rate_bp),
            "quantity_display": spec["qty_display"],
            "unit_price_paise": line.unit_price_paise,
            "unit_price_display": format_paise(line.unit_price_paise),
            "discount_paise": line.discount_paise,
            "taxable_paise": line.taxable_paise,
            "cgst_paise": line.cgst_paise,
            "sgst_paise": line.sgst_paise,
            "igst_paise": line.igst_paise,
            "line_total_paise": line.gross_paise,
            "line_total_display": format_paise(line.gross_paise),
            "below_cost_acknowledged": False,
        })

    hsn_summary = [{
        "hsn_code": s.hsn_code,
        "gst_rate": bp_to_percent_str(s.gst_rate_bp),
        "cgst_rate": half_rate_str(s.gst_rate_bp),
        "sgst_rate": half_rate_str(s.gst_rate_bp),
        "taxable_paise": s.taxable_paise,
        "cgst_paise": s.cgst_paise,
        "sgst_paise": s.sgst_paise,
        "igst_paise": s.igst_paise,
        "tax_paise": s.tax_paise,
    } for s in sorted(bill.slab_summary, key=lambda x: (x.gst_rate_bp, x.hsn_code))]

    pays = payments if payments is not None else [{
        "mode": "cash",
        "amount_paise": bill.total_payable_paise,
        "amount_display": format_paise(bill.total_payable_paise),
        "reference": None,
    }]

    return {
        "payload_version": "invoice/1",
        "shop": dict(SHOP),
        "invoice": {
            "invoice_no": invoice_no,
            "business_date": business_date,
            "finalized_at": f"{business_date}T11:04:02.117Z",
            "fy": "2026-27",
            "tax_treatment": treatment.value if hasattr(treatment, "value")
            else str(treatment),
            "place_of_supply_state_code": (
                "27" if treatment is TaxTreatment.INTRA_STATE else "29"),
            "status": "finalized",
            "void_reason": None,
        },
        "customer": {"name": customer} if customer else None,
        "lines": lines,
        "hsn_summary": hsn_summary,
        "totals": {
            "taxable_paise": bill.total_taxable_paise,
            "cgst_paise": bill.total_cgst_paise,
            "sgst_paise": bill.total_sgst_paise,
            "igst_paise": bill.total_igst_paise,
            "tax_total_paise": bill.total_tax_paise,
            "grand_total_paise": bill.grand_total_paise,
            "round_off_paise": bill.round_off_paise,
            "payable_paise": bill.total_payable_paise,
            "payable_display": format_paise(bill.total_payable_paise),
            "amount_in_words": amount_in_words(bill.total_payable_paise),
        },
        "payments": pays,
        "declarations": _declarations(bill.total_tax_paise),
    }


_CATALOGUE = [
    ("Aashirvaad Whole Wheat Atta 5kg", "1101", 500, 5000, 28500, 5000,
     "1 packet (5 kg)"),
    ("Tata Salt Iodised 1kg", "2501", 0, 2000, 2800, 1000, "2 packets (1 kg each)"),
    ("Amul Butter 100g", "0405", 1200, 100, 6200, 100, "1 pack (100 g)"),
    ("Maggi 2-Minute Masala Noodles 70g", "1902", 1200, 420, 1400, 70,
     "6 packets (70 g each)"),
    ("Parle-G Original Glucose Biscuits 250g", "1905", 1800, 750, 3000, 250,
     "3 packets (250 g each)"),
    ("Surf Excel Easy Wash Detergent Powder 1kg", "3402", 1800, 1000, 13500, 1000,
     "1 packet (1 kg)"),
    ("Sugar (loose)", "1701", 500, 2000, 4800, 1000, "2 kg"),
    ("Sona Masoori Rice (loose)", "1006", 0, 5000, 6200, 1000, "5 kg"),
]

LONG_NAME = (
    "Aashirvaad Select Sharbati Superior MP Whole Wheat Chakki Atta, "
    "Multigrain Fortified, 10 kg Economy Family Pack"
)


def synthetic_invoice(n_lines: int = 30, **kwargs: Any) -> dict[str, Any]:
    """``n_lines`` lines cycling through the catalogue, first one long-named."""
    specs = []
    for index in range(n_lines):
        name, hsn, rate, qty, price, basis, display = _CATALOGUE[
            index % len(_CATALOGUE)]
        specs.append({
            "name": LONG_NAME if index == 0 else f"{name} [lot {index + 1}]",
            "hsn": hsn,
            "rate_bp": rate,
            "qty_base": qty,
            "unit_price_paise": price,
            "basis": basis,
            "qty_display": display,
            "sku": f"SKU-{index + 1:03d}",
        })
    return make_invoice_payload(specs, **kwargs)


def exempt_invoice(**kwargs: Any) -> dict[str, Any]:
    """Every line nil-rated. The awkward case Q4 asks BigMantra about."""
    specs = [
        {"name": "Sona Masoori Rice (loose)", "hsn": "1006", "rate_bp": 0,
         "qty_base": 5000, "unit_price_paise": 6200, "basis": 1000,
         "qty_display": "5 kg", "sku": "LOOSE-RICE-SONA"},
        {"name": "Tata Salt Iodised 1kg", "hsn": "2501", "rate_bp": 0,
         "qty_base": 2000, "unit_price_paise": 2800, "basis": 1000,
         "qty_display": "2 packets (1 kg each)", "sku": "TATA-SALT-1KG"},
        {"name": "Toor (Arhar) Dal (loose)", "hsn": "0713", "rate_bp": 0,
         "qty_base": 1000, "unit_price_paise": 16800, "basis": 1000,
         "qty_display": "1 kg", "sku": "LOOSE-TOOR-DAL"},
    ]
    return make_invoice_payload(specs, **kwargs)


def rounding_invoice(**kwargs: Any) -> dict[str, Any]:
    """A bill whose grand total lands off a whole rupee, so round-off is non-zero."""
    specs = [
        {"name": "Sona Masoori Rice (loose)", "hsn": "1006", "rate_bp": 0,
         "qty_base": 1200, "unit_price_paise": 6200, "basis": 1000,
         "qty_display": "1.2 kg", "sku": "LOOSE-RICE-SONA"},
        {"name": "Toor (Arhar) Dal (loose)", "hsn": "0713", "rate_bp": 0,
         "qty_base": 300, "unit_price_paise": 16800, "basis": 1000,
         "qty_display": "300 g", "sku": "LOOSE-TOOR-DAL"},
        {"name": "Sugar (loose)", "hsn": "1701", "rate_bp": 500,
         "qty_base": 750, "unit_price_paise": 4800, "basis": 1000,
         "qty_display": "750 g", "sku": "LOOSE-SUGAR"},
    ]
    return make_invoice_payload(specs, **kwargs)


# ---------------------------------------------------------------------------
# analysis payloads
# ---------------------------------------------------------------------------


def analysis_payload(*, trading_days: int = 5, days: int = 7,
                     with_reorder: bool = True) -> dict[str, Any]:
    """A deterministic ANALYSIS_PAYLOAD_V1 with a controllable amount of trade.

    ``trading_days`` is the lever the thin-data tests pull: 0, 1, 2 and 5 all
    have to produce a deck, and three of those four have to say out loud that
    there is not enough here to read a trend.
    """
    dates = [f"2026-07-{26 + i:02d}" if 26 + i <= 31 else f"2026-08-{26 + i - 31:02d}"
             for i in range(days)]
    daily = []
    for index, date in enumerate(dates):
        trading = index >= days - trading_days
        sales = (180000 + index * 23000) if trading else 0
        daily.append({
            "date": date,
            "sales_paise": sales,
            "bill_count": (4 + index) if trading else 0,
            "gst_paise": sales // 12 if trading else 0,
            "margin_paise": sales // 8 if trading else 0,
        })
    total_sales = sum(d["sales_paise"] for d in daily)
    total_gst = sum(d["gst_paise"] for d in daily)
    total_margin = sum(d["margin_paise"] for d in daily)
    bills = sum(d["bill_count"] for d in daily)

    top_items = [
        {"sku_code": "MAGGI-70G", "name": "Maggi 2-Minute Masala Noodles 70g",
         "quantity_display": "84 packets (70 g each)", "revenue_paise": 117600,
         "margin_paise": 16800},
        {"sku_code": "AASH-ATTA-5KG", "name": "Aashirvaad Whole Wheat Atta 5kg",
         "quantity_display": "3 packets (5 kg each)", "revenue_paise": 85500,
         "margin_paise": 9000},
        {"sku_code": "LOOSE-RICE-SONA", "name": "Sona Masoori Rice (loose)",
         "quantity_display": "12 kg", "revenue_paise": 74400,
         "margin_paise": 8400},
        {"sku_code": "FORT-SUNFLOWER-1L",
         "name": "Fortune Sunlite Refined Sunflower Oil 1L",
         "quantity_display": "4 pouches (1 l each)", "revenue_paise": 70000,
         "margin_paise": 6800},
        {"sku_code": "SURF-EXCEL-1KG",
         "name": "Surf Excel Easy Wash Detergent Powder 1kg",
         "quantity_display": "2 packets (1 kg each)", "revenue_paise": 27000,
         "margin_paise": 5000},
    ][: (5 if trading_days else 0)]

    slabs = [
        {"gst_rate": "0%", "taxable_paise": 148800, "tax_paise": 0},
        {"gst_rate": "5%", "taxable_paise": 122381, "tax_paise": 6119},
        {"gst_rate": "12%", "taxable_paise": 105000, "tax_paise": 12600},
        {"gst_rate": "18%", "taxable_paise": 82203, "tax_paise": 14797},
    ] if trading_days else []

    reorder = [
        {"sku_code": "MAGGI-70G", "name": "Maggi 2-Minute Masala Noodles 70g",
         "on_hand_display": "8 packets (70 g each)",
         "suggested_order_display": "42 packets"},
        {"sku_code": "AMUL-BUTTER-100G", "name": "Amul Butter 100g",
         "on_hand_display": "0 packs", "suggested_order_display": "24 packs"},
        {"sku_code": "LOOSE-SUGAR", "name": "Sugar (loose)",
         "on_hand_display": "3 kg", "suggested_order_display": "17 kg"},
    ] if with_reorder else []

    return {
        "payload_version": "analysis/1",
        "shop": dict(SHOP),
        "period": {"from": dates[0], "to": dates[-1], "days": days,
                   "label": f"{dates[0]} to {dates[-1]}"},
        "headline": {
            "total_sales_paise": total_sales,
            "total_sales_display": format_paise(total_sales),
            "bill_count": bills,
            "average_bill_paise": (total_sales // bills) if bills else 0,
            "gst_collected_paise": total_gst,
            "gross_margin_paise": total_margin,
            "margin_pct_bp": (total_margin * 10_000 // total_sales) if total_sales else 0,
        },
        "daily": daily,
        "top_items": top_items,
        "slabs": slabs,
        "tender": {"cash_paise": total_sales * 45 // 100,
                   "upi_paise": total_sales * 35 // 100,
                   "card_paise": total_sales * 12 // 100,
                   "khata_paise": total_sales * 8 // 100},
        "stock_health": {"ok": 12, "low": 2 if with_reorder else 0,
                         "out": 1 if with_reorder else 0,
                         "reorder_list": reorder},
        "khata": {"outstanding_paise": 128400, "customer_count": 3,
                  "top_debtors": [{"name": "Ramesh Tailor", "balance_paise": 64200},
                                  {"name": "Sunita Kadam", "balance_paise": 41200},
                                  {"name": "Iqbal Bhai", "balance_paise": 23000}]},
        "insights": [
            f"Best day was {dates[-1]} at {format_paise(daily[-1]['sales_paise'])}.",
            "Gross margin was 12.5% of sales.",
        ] if trading_days else [],
    }


# ---------------------------------------------------------------------------
# the real path — through the tool layer
# ---------------------------------------------------------------------------


def invoice_from_db(tmp_path: Path, lines: list[dict[str, Any]],
                    payments: list[dict[str, Any]] | None = None,
                    customer: str | None = None) -> dict[str, Any]:
    """Cut a real bill through ``dispatch`` and return the tool's own payload."""
    from kirana.db import connect
    from kirana.migrate import migrate
    from kirana.seed import seed
    from kirana.tools import ToolContext, dispatch
    from kirana.tools.documents import build_invoice_payload

    db_path = tmp_path / "artifacts.db"
    conn = connect(db_path)
    migrate(conn)
    seed(conn)
    conn.close()

    ctx = ToolContext(owner_id="7", db_path=db_path, actor="test",
                      artifacts_dir=tmp_path / "artifacts")
    counter = [0]

    def call(tool: str, **args: Any) -> dict[str, Any]:
        counter[0] += 1
        ctx.begin_turn(f"tg:7:{counter[0]}")
        out = json.loads(dispatch(ctx, tool, args).to_json())
        assert out["ok"], f"{tool} refused: {out.get('refusal')}"
        return out["data"]

    if customer:
        call("create_customer", name=customer)
    # the name is snapshotted onto the bill at open time, not at finalize, so a
    # named customer on a cash/UPI bill still prints on the invoice
    bill_id = call("open_bill", **({"customer_name": customer} if customer else {})
                   )["bill"]["bill_id"]
    call("add_bill_lines", bill_id=str(bill_id), lines=lines)
    extra = {"customer_name": customer} if customer else {}
    call("finalize_bill", bill_id=str(bill_id),
         payments=payments or [{"mode": "cash"}], **extra)

    conn = ctx.connection()
    row = conn.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
    payload = build_invoice_payload(ctx, conn, row)
    ctx.close()
    return payload
