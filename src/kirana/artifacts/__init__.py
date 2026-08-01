"""The renderer seam. Two functions, one owner each.

The split between this package and :mod:`kirana.tools.documents` is deliberate
and it is the whole point of the seam:

* **the tool owns the data.** It reads the finalized invoice out of the
  database, assembles a complete, self-contained payload, and records the
  resulting file in the ``artifacts`` table. Every number on the page is a
  number the tool put in the payload, snapshotted from the invoice as issued.
* **the renderer owns the bytes.** It receives that payload and writes a file.
  It does no SQL, so it *cannot* re-query a product row and quietly reprint
  yesterday's invoice at today's prices — which would be a different tax
  document, and is not allowed.

That is why these take a dict rather than a ``bill_id``. Anyone can call
``render_invoice_pdf`` with a fixture and diff the output; nobody can make it
disagree with the ledger.

The payload schemas are pinned in :data:`INVOICE_PAYLOAD_V1` and
:data:`ANALYSIS_PAYLOAD_V1` below, and ``kirana.tools.documents`` builds exactly
those shapes. If a renderer needs another field, add it to the builder and to
the schema note here in the same change.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

__all__ = [
    "ANALYSIS_PAYLOAD_V1",
    "INVOICE_PAYLOAD_V1",
    "RendererNotAvailable",
    "render_analysis_pptx",
    "render_invoice_pdf",
]


class RendererNotAvailable(RuntimeError):
    """Raised while a renderer is still a stub. The tool turns this into a refusal."""


INVOICE_PAYLOAD_V1 = """
{
  "payload_version": "invoice/1",
  "shop":     {name, legal_name, address, gstin, state_code, state_name, phone},
  "invoice":  {invoice_no, business_date, finalized_at, fy, tax_treatment,
               place_of_supply_state_code},
  "customer": {name} | null,
  "lines": [ {position, sku_code, name, hsn_code, gst_rate, cgst_rate, sgst_rate,
              quantity_display,
              unit_price_paise, unit_price_display, discount_paise, taxable_paise,
              cgst_paise, sgst_paise, igst_paise, line_total_paise,
              line_total_display, below_cost_acknowledged} ],
  "hsn_summary": [ {hsn_code, gst_rate, cgst_rate, sgst_rate, taxable_paise,
                    cgst_paise, sgst_paise, igst_paise, tax_paise} ],
  "totals":   {taxable_paise, cgst_paise, sgst_paise, igst_paise, tax_total_paise,
               grand_total_paise, round_off_paise, payable_paise, payable_display,
               amount_in_words},
  "payments": [ {mode, amount_paise, amount_display, reference} ],
  "declarations": [str]           # conditional: see below
}
All *_paise fields are integers. Every *_display field is already formatted with
Indian digit grouping — render it verbatim, do not reformat and never re-derive
a figure by arithmetic.

`gst_rate` is the combined slab ("12%"); `cgst_rate` and `sgst_rate` are its
halves ("6%"), carried rather than derived because an intra-state invoice must
show each component's own rate. They are exact for every slab including 0.25%,
whose half is not representable in basis points.

`declarations` depends on the bill: the tax-inclusive note is present only when
the invoice actually carries tax, because on a wholly exempt bill nothing was
carved out of the price and saying so would contradict the exemption note on
the same page.
"""

ANALYSIS_PAYLOAD_V1 = """
{
  "payload_version": "analysis/1",
  "shop":   {name, gstin, ...},
  "period": {from, to, days, label},
  "headline": {total_sales_paise, total_sales_display, bill_count,
               average_bill_paise, gst_collected_paise, gross_margin_paise,
               margin_pct_bp},
  "daily":  [ {date, sales_paise, bill_count, gst_paise, margin_paise} ],
  "top_items":  [ {sku_code, name, quantity_display, revenue_paise, margin_paise} ],
  "slabs":      [ {gst_rate, taxable_paise, tax_paise} ],
  "tender":     {cash_paise, upi_paise, card_paise, khata_paise},
  "stock_health": {ok, low, out, reorder_list: [{sku_code, name, on_hand_display,
                   suggested_order_display}]},
  "khata":  {outstanding_paise, customer_count, top_debtors: [{name, balance_paise}]},
  "insights": [str]               # short, already-grounded sentences
}
`daily` is ordered and gap-filled, so a chart can plot it without inventing days.
"""


class InvoiceRenderer(Protocol):
    def __call__(self, invoice: dict[str, Any], out_path: Path) -> Path: ...


class AnalysisRenderer(Protocol):
    def __call__(self, analysis: dict[str, Any], out_path: Path) -> Path: ...


def render_invoice_pdf(invoice: dict[str, Any], out_path: Path) -> Path:
    """Write a GST tax invoice PDF at ``out_path`` from ``invoice``.

    Shows the supplier block with GSTIN, the invoice serial and date, per-line
    HSN and slab, separate CGST and SGST rate/amount column pairs, the HSN-wise
    summary required by Rule 46, the round-off line, the payable and the amount
    in words. Paginates with the header and column titles repeating.

    Deterministic: no clock is read, so one payload always yields one file.
    Layout lives in ``artifacts/templates/invoice.toml``. No database access.
    """
    from .invoice_pdf import render_invoice

    return render_invoice(invoice, out_path)


def render_analysis_pptx(analysis: dict[str, Any], out_path: Path) -> Path:
    """Write the business-analysis PPTX at ``out_path`` from ``analysis``.

    Native OOXML chart objects — clickable and editable in PowerPoint, not
    pictures — drawn from ``daily``, ``top_items``, ``slabs``, ``tender`` and
    ``stock_health``. Insight sentences are derived from those figures, and a
    period with too few trading days to read says so rather than drawing a
    confident trend. No database access.
    """
    from .deck_pptx import render_deck

    return render_deck(analysis, out_path)
