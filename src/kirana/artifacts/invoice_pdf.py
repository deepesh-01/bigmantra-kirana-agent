"""The GST tax invoice renderer. Payload in, PDF bytes out.

**This module performs no monetary arithmetic.** Every rupee figure on the page
is an integer the payload supplied, passed through :func:`kirana.money.format_paise`
or ``format_paise_plain`` — the project's one formatter — and nothing else. There
is no ``+`` between two ``_paise`` values anywhere in this file, and
``tests/test_artifacts_invoice.py`` asserts the printed digits equal the payload
to the paisa. If a figure the invoice needs is not in the payload, that is a
payload bug and it is reported as one, not patched here: a renderer that can
compute a tax figure is a second source of truth for the tax figure, and two
sources of truth for a tax figure eventually disagree.

There are **no exceptions**. The CGST and SGST rate labels — 6% + 6% against a
12% slab — used to be halved here; they now arrive in the payload as
``cgst_rate`` and ``sgst_rate``, because what a tax invoice must state is
invoice data and not a rendering choice. Nothing on the page is now derived by
this module.

Statutory anatomy — why each block is on the page — is written up in
``docs/ARTIFACTS.md`` §2 rather than repeated here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas as pdfcanvas
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

from ..money import format_paise, format_paise_plain
from .format import date_display, signed_paise, tender_label
from .theme import ensure_pdf_fonts, load_template

__all__ = ["InvoicePayloadError", "render_invoice"]

_PAGE_SIZES = {"A4": A4, "LETTER": LETTER}


class InvoicePayloadError(ValueError):
    """The payload does not conform to INVOICE_PAYLOAD_V1.

    A ``ValueError`` on purpose: :func:`kirana.tools.registry.dispatch` turns one
    into an ``INVALID_ARGUMENT`` refusal, so a malformed payload produces a clean
    "I could not do that" rather than a stack trace or, worse, a plausible-looking
    document with a hole in it.
    """


# ---------------------------------------------------------------------------
# payload access — every read goes through here so a gap fails loudly
# ---------------------------------------------------------------------------


def _require(payload: dict[str, Any], *path: str) -> Any:
    node: Any = payload
    for step in path:
        if not isinstance(node, dict) or step not in node:
            raise InvoicePayloadError(
                f"invoice payload is missing {'.'.join(path)!r}; "
                f"the renderer will not invent it"
            )
        node = node[step]
    return node


def _cell_text(row: dict[str, Any], column: dict[str, Any]) -> str:
    """One table cell. The only place a payload value becomes ink.

    Every branch below is a lookup or a format. There is no branch that
    computes: a column can only name a payload key, so a template cannot ask
    for a figure the ledger did not decide.
    """
    key = column["key"]
    if key not in row:
        raise InvoicePayloadError(
            f"invoice payload row is missing {key!r}, which the template asks to print"
        )
    value = row[key]
    if column.get("money"):
        if not isinstance(value, int):
            raise InvoicePayloadError(
                f"{key!r} must be integer paise, got {type(value).__name__}"
            )
        return format_paise_plain(value)
    return "" if value is None else str(value)


# ---------------------------------------------------------------------------
# the header, painted on every page
# ---------------------------------------------------------------------------


class _Header:
    """Supplier / invoice / customer block.

    Painted straight onto the canvas rather than as flowables so that it repeats
    identically on page 2 of a 30-line bill without any story bookkeeping. Its
    height is measured once, from the payload, before the frame is built — so it
    is a pure function of the data and the page stays deterministic.
    """

    def __init__(self, payload: dict[str, Any], tpl: dict[str, Any], width: float):
        self.payload = payload
        self.tpl = tpl
        self.width = width
        self.regular, self.bold, _ = ensure_pdf_fonts()
        font = tpl["font"]
        self.s_body = font["size_body"]
        self.s_label = font["size_label"]
        self.s_title = font["size_title"]
        self.colour = {k: colors.HexColor(v) for k, v in tpl["colour"].items()}

        shop = _require(payload, "shop")
        inv = _require(payload, "invoice")
        labels = tpl["labels"]

        self.title = (labels["title_void"] if inv.get("status") == "void"
                      else labels["title"])
        self.copy_mark = (labels.get("copy_marks") or [""])[0]

        # left column: who is supplying
        self.left_lines: list[tuple[str, str]] = []
        self.supplier_name = shop.get("legal_name") or shop.get("name") or ""
        trading_as = shop.get("name") or ""
        if trading_as and trading_as != self.supplier_name:
            self.left_lines.append(("", f"trading as {trading_as}"))
        for line in self._wrap(shop.get("address") or "", self.width * 0.52 - 4 * mm,
                               self.s_body):
            self.left_lines.append(("", line))
        self.left_lines.append(("GSTIN", shop.get("gstin") or ""))
        state = shop.get("state_name") or ""
        code = shop.get("state_code") or ""
        self.left_lines.append(("State", f"{state} ({code})" if state else code))
        if shop.get("phone"):
            self.left_lines.append(("Phone", shop["phone"]))

        # right column: which invoice
        pos_code = inv.get("place_of_supply_state_code") or ""
        # A state *name* for the place of supply is only safe when it is this
        # shop's own state; the payload carries no code->name table and the
        # renderer will not keep a second one. Inter-state prints the bare code.
        pos = (f"{pos_code} - {state}" if pos_code and pos_code == code and state
               else pos_code)
        treatment = inv.get("tax_treatment") or ""
        self.right_lines: list[tuple[str, str]] = [
            ("Invoice No.", inv.get("invoice_no") or ""),
            ("Dated", date_display(inv.get("business_date"))),
            ("Place of supply", pos),
            ("Supply type", {"intra_state": "Intra-state (CGST + SGST)",
                             "inter_state": "Inter-state (IGST)"}.get(treatment, treatment)),
            ("Financial year", inv.get("fy") or ""),
        ]

        customer = payload.get("customer")
        self.customer = (customer or {}).get("name") or labels["cash_customer"]

        rows = max(len(self.left_lines) + 1, len(self.right_lines))
        self.title_h = self.s_title + 6 * mm
        self.box_h = rows * (self.s_body + 2.4) + 4 * mm
        self.cust_h = self.s_label + 4 * mm
        self.height = self.title_h + self.box_h + self.cust_h + 2 * mm

    def _wrap(self, text: str, width: float, size: float) -> list[str]:
        words, lines, current = text.split(), [], ""
        for word in words:
            trial = f"{current} {word}".strip()
            if pdfmetrics.stringWidth(trial, self.regular, size) <= width or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines or [""]

    # -- painting ---------------------------------------------------------

    def draw(self, canvas: Any, x: float, top: float) -> None:
        c = self.colour
        w = self.width
        y = top

        # title band
        canvas.setFillColor(c["accent"])
        canvas.rect(x, y - self.title_h + 2 * mm, w, self.title_h - 2 * mm,
                    stroke=0, fill=1)
        canvas.setFillColor(c["accent_text"])
        canvas.setFont(self.bold, self.s_title)
        canvas.drawCentredString(x + w / 2, y - self.title_h + 4.6 * mm, self.title)
        if self.copy_mark:
            canvas.setFont(self.regular, self.tpl["font"]["size_small"])
            canvas.drawRightString(x + w - 2 * mm, y - self.title_h + 4.9 * mm,
                                   self.copy_mark)
        y -= self.title_h

        # supplier / invoice box
        canvas.setStrokeColor(c["rule"])
        canvas.setLineWidth(0.6)
        canvas.rect(x, y - self.box_h, w, self.box_h, stroke=1, fill=0)
        split = x + w * 0.56
        canvas.setStrokeColor(c["hairline"])
        canvas.line(split, y - self.box_h, split, y)

        canvas.setFillColor(c["ink"])
        canvas.setFont(self.bold, self.s_label + 1.0)
        ty = y - 2 * mm - self.s_label
        canvas.drawString(x + 2 * mm, ty, self.supplier_name)
        ty -= self.s_body + 2.4
        canvas.setFont(self.regular, self.s_body)
        for label, value in self.left_lines:
            canvas.setFillColor(c["muted"] if label else c["ink"])
            if label:
                canvas.setFont(self.bold, self.s_body)
                canvas.drawString(x + 2 * mm, ty, f"{label}: ")
                offset = pdfmetrics.stringWidth(f"{label}: ", self.bold, self.s_body)
                canvas.setFont(self.regular, self.s_body)
                canvas.setFillColor(c["ink"])
                canvas.drawString(x + 2 * mm + offset, ty, value)
            else:
                canvas.drawString(x + 2 * mm, ty, value)
            ty -= self.s_body + 2.4

        ty = y - 2 * mm - self.s_label
        for label, value in self.right_lines:
            canvas.setFont(self.regular, self.s_body)
            canvas.setFillColor(c["muted"])
            canvas.drawString(split + 2 * mm, ty, label)
            canvas.setFont(self.bold, self.s_body)
            canvas.setFillColor(c["ink"])
            canvas.drawString(split + 26 * mm, ty, value)
            ty -= self.s_body + 2.4
        y -= self.box_h

        # billed-to strip
        canvas.setFillColor(c["band"])
        canvas.rect(x, y - self.cust_h, w, self.cust_h, stroke=0, fill=1)
        canvas.setStrokeColor(c["rule"])
        canvas.rect(x, y - self.cust_h, w, self.cust_h, stroke=1, fill=0)
        canvas.setFillColor(c["muted"])
        canvas.setFont(self.regular, self.s_body)
        canvas.drawString(x + 2 * mm, y - self.cust_h + 1.4 * mm,
                          f"{self.tpl['labels']['customer_heading']}:")
        canvas.setFont(self.bold, self.s_label)
        canvas.setFillColor(c["ink"])
        canvas.drawString(x + 20 * mm, y - self.cust_h + 1.3 * mm, self.customer)


# ---------------------------------------------------------------------------
# canvas: page x of y, the continued marker, and the VOID overlay
# ---------------------------------------------------------------------------


def _canvas_maker(header: _Header, tpl: dict[str, Any], payload: dict[str, Any],
                  left: float, bottom: float, width: float):
    labels = tpl["labels"]
    colour = {k: colors.HexColor(v) for k, v in tpl["colour"].items()}
    regular, bold, _ = ensure_pdf_fonts()
    small = tpl["font"]["size_small"]
    voided = _require(payload, "invoice").get("status") == "void"
    invoice_no = _require(payload, "invoice").get("invoice_no") or ""

    class _Canvas(pdfcanvas.Canvas):
        """Two-pass canvas: 'Page 1 of 3' needs to know 3, which is only true at save."""

        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            self._pages: list[dict[str, Any]] = []

        def showPage(self) -> None:
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self) -> None:
            total = len(self._pages)
            for index, state in enumerate(self._pages, start=1):
                self.__dict__.update(state)
                self._paint_furniture(index, total)
                super().showPage()
            super().save()

        def _paint_furniture(self, page: int, total: int) -> None:
            if voided:
                self.saveState()
                self.setFont(bold, 64)
                self.setFillColor(colour["void"], alpha=0.12)
                self.translate(left + width / 2, bottom + 110 * mm)
                self.rotate(28)
                self.drawCentredString(0, 0, "VOID")
                self.restoreState()

            self.setStrokeColor(colour["hairline"])
            self.setLineWidth(0.5)
            self.line(left, bottom - 3 * mm, left + width, bottom - 3 * mm)
            self.setFont(regular, small)
            self.setFillColor(colour["muted"])
            self.drawString(left, bottom - 7 * mm, invoice_no)
            self.drawRightString(left + width, bottom - 7 * mm,
                                 f"Page {page} of {total}")
            if page < total:
                self.setFont(bold, small)
                self.setFillColor(colour["ink"])
                self.drawCentredString(left + width / 2, bottom - 7 * mm,
                                       labels["continued"])

    return _Canvas


# ---------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------


def _columns_for(spec: list[dict[str, Any]], treatment: str) -> list[dict[str, Any]]:
    return [c for c in spec if c.get("treatment", treatment) == treatment]


def _header_rows(columns: list[dict[str, Any]]) -> tuple[list[str], list[str], list[Any]]:
    """Build the two-level header and the spans that glue it together."""
    top: list[str] = []
    bottom: list[str] = []
    spans: list[Any] = []
    index = 0
    while index < len(columns):
        group = columns[index].get("group")
        if group is None:
            top.append(columns[index]["header"])
            bottom.append("")
            spans.append(("SPAN", (index, 0), (index, 1)))
            index += 1
            continue
        run = index
        while run < len(columns) and columns[run].get("group") == group:
            run += 1
        top.append(group)
        bottom.append(columns[index]["header"])
        for offset in range(index + 1, run):
            top.append("")
            bottom.append(columns[offset]["header"])
        spans.append(("SPAN", (index, 0), (run - 1, 0)))
        index = run
    return top, bottom, spans


def _grid_style(tpl: dict[str, Any], columns: list[dict[str, Any]], spans: list[Any],
                body_rows: int, *, zebra: bool, bold_last: bool = False) -> TableStyle:
    colour = {k: colors.HexColor(v) for k, v in tpl["colour"].items()}
    regular, bold, _ = ensure_pdf_fonts()
    body = tpl["font"]["size_body"]
    commands: list[Any] = [
        ("GRID", (0, 0), (-1, -1), 0.4, colour["hairline"]),
        ("BOX", (0, 0), (-1, -1), 0.7, colour["rule"]),
        ("LINEBELOW", (0, 1), (-1, 1), 0.7, colour["rule"]),
        ("BACKGROUND", (0, 0), (-1, 1), colour["band"]),
        ("FONT", (0, 0), (-1, 1), bold, body),
        ("FONT", (0, 2), (-1, -1), regular, body),
        ("TEXTCOLOR", (0, 0), (-1, -1), colour["ink"]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, 1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
        ("LEFTPADDING", (0, 0), (-1, -1), 2.4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2.4),
        *spans,
    ]
    for index, column in enumerate(columns):
        commands.append(("ALIGN", (index, 2), (index, -1),
                         column.get("align", "left").upper()))
    if zebra:
        for row in range(2, 2 + body_rows):
            if row % 2 == 0:
                commands.append(("BACKGROUND", (0, row), (-1, row), colour["zebra"]))
    if bold_last:
        commands += [
            ("FONT", (0, -1), (-1, -1), bold, body),
            ("BACKGROUND", (0, -1), (-1, -1), colour["band"]),
            ("LINEABOVE", (0, -1), (-1, -1), 0.7, colour["rule"]),
        ]
    return TableStyle(commands)


def _data_table(rows: list[dict[str, Any]], columns: list[dict[str, Any]],
                tpl: dict[str, Any], styles: dict[str, ParagraphStyle], *,
                repeat: bool, total_row: list[str] | None = None) -> Table:
    top, bottom, spans = _header_rows(columns)
    # Header cells are Paragraphs so a long column title ("Taxable value" in an
    # 18 mm column) wraps instead of spilling over the rule into the next group.
    head = styles["th"]
    data: list[list[Any]] = [
        [Paragraph(_escape(t), head) if t else "" for t in top],
        [Paragraph(_escape(t), head) if t else "" for t in bottom],
    ]
    for row in rows:
        cells: list[Any] = []
        for column in columns:
            text = _cell_text(row, column)
            if column.get("wrap"):
                cells.append(Paragraph(_escape(text), styles["cell"]))
            else:
                cells.append(text)
        data.append(cells)
    if total_row is not None:
        data.append(total_row)
    widths = [c["width_mm"] * mm for c in columns]
    table = Table(data, colWidths=widths, repeatRows=2 if repeat else 0,
                  hAlign="LEFT")
    table.setStyle(_grid_style(tpl, columns, spans, len(rows), zebra=True,
                               bold_last=total_row is not None))
    return table


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ---------------------------------------------------------------------------
# the tail: totals, words, payment, declarations, signature
# ---------------------------------------------------------------------------


def _totals_table(payload: dict[str, Any], tpl: dict[str, Any], treatment: str,
                  width: float) -> Table:
    totals = _require(payload, "totals")
    colour = {k: colors.HexColor(v) for k, v in tpl["colour"].items()}
    regular, bold, _ = ensure_pdf_fonts()
    body = tpl["font"]["size_body"]

    data: list[list[str]] = []
    commands: list[Any] = []
    for spec in tpl["totals_rows"]:
        if spec.get("treatment", treatment) != treatment:
            continue
        key = spec["key"]
        if key not in totals:
            raise InvoicePayloadError(f"invoice payload totals is missing {key!r}")
        value = totals[key]
        # Every row the template lists is printed, zero or not. A tax invoice
        # that silently drops "CGST 0.00" on an exempt bill leaves the reader
        # unable to tell "nil" from "forgotten"; the round-off line is the same
        # argument and the reason it is here at 0.00 too.
        text = signed_paise(value) if spec.get("signed") else format_paise(value)
        row = len(data)
        data.append([spec["label"], text])
        if spec.get("rule_above"):
            commands.append(("LINEABOVE", (0, row), (-1, row), 0.6, colour["rule"]))
        if spec.get("emphasis"):
            commands += [
                ("FONT", (0, row), (-1, row), bold, body + 1.6),
                ("BACKGROUND", (0, row), (-1, row), colour["band"]),
                ("LINEABOVE", (0, row), (-1, row), 0.9, colour["rule"]),
                ("TOPPADDING", (0, row), (-1, row), 3.2),
                ("BOTTOMPADDING", (0, row), (-1, row), 3.2),
            ]

    table = Table(data, colWidths=[width * 0.56, width * 0.44], hAlign="RIGHT")
    table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), regular, body),
        ("TEXTCOLOR", (0, 0), (-1, -1), colour["ink"]),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("BOX", (0, 0), (-1, -1), 0.7, colour["rule"]),
        ("LINEBELOW", (0, 0), (-1, -2), 0.3, colour["hairline"]),
        ("TOPPADDING", (0, 0), (-1, -1), 2.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.2),
        ("LEFTPADDING", (0, 0), (-1, -1), 3.0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3.0),
        *commands,
    ]))
    return table


def _payment_lines(payload: dict[str, Any]) -> list[str]:
    out = []
    for pay in payload.get("payments") or []:
        text = f"{tender_label(pay.get('mode', ''))} — {pay.get('amount_display', '')}"
        if pay.get("reference"):
            text += f"  (ref {pay['reference']})"
        out.append(text)
    return out or ["Not recorded"]


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def render_invoice(invoice: dict[str, Any], out_path: Path, *,
                   template: str = "plain") -> Path:
    """Write the tax invoice PDF and return the path.

    Deterministic: the same payload produces byte-identical output, which is why
    the ``artifacts`` table's sha256 means something and why the golden test in
    ``tests/test_artifacts_invoice.py`` can exist at all.
    """
    version = invoice.get("payload_version")
    if version != "invoice/1":
        raise InvoicePayloadError(
            f"expected payload_version 'invoice/1', got {version!r}")
    lines = _require(invoice, "lines")
    if not lines:
        raise InvoicePayloadError(
            "a finalized invoice with no lines cannot exist; refusing to print one")

    tpl = load_template(template)
    regular, bold, _ = ensure_pdf_fonts()
    colour = {k: colors.HexColor(v) for k, v in tpl["colour"].items()}
    font = tpl["font"]
    page = _PAGE_SIZES[tpl["page"]["size"]]
    margin = tpl["page"]["margin_mm"] * mm
    bottom_margin = tpl["page"]["bottom_margin_mm"] * mm
    width = page[0] - 2 * margin

    treatment = _require(invoice, "invoice").get("tax_treatment") or "intra_state"
    header = _Header(invoice, tpl, width)

    styles = {
        "cell": ParagraphStyle("cell", fontName=regular, fontSize=font["size_body"],
                               leading=font["size_body"] + 1.5,
                               textColor=colour["ink"], alignment=TA_LEFT),
        "th": ParagraphStyle("th", fontName=bold, fontSize=font["size_body"],
                             leading=font["size_body"] + 1.4,
                             textColor=colour["ink"], alignment=TA_CENTER),
        "label": ParagraphStyle("label", fontName=bold, fontSize=font["size_label"],
                                leading=font["size_label"] + 2,
                                textColor=colour["ink"], alignment=TA_LEFT),
        "body": ParagraphStyle("body", fontName=regular, fontSize=font["size_body"],
                               leading=font["size_body"] + 2.2,
                               textColor=colour["ink"], alignment=TA_LEFT),
        "muted": ParagraphStyle("muted", fontName=regular, fontSize=font["size_small"],
                                leading=font["size_small"] + 2,
                                textColor=colour["muted"], alignment=TA_LEFT),
        "note": ParagraphStyle("note", fontName=bold, fontSize=font["size_body"],
                               leading=font["size_body"] + 2,
                               textColor=colour["void"], alignment=TA_LEFT),
        "words": ParagraphStyle("words", fontName=bold, fontSize=font["size_label"],
                                leading=font["size_label"] + 2.5,
                                textColor=colour["ink"], alignment=TA_LEFT),
        "heading": ParagraphStyle("heading", fontName=bold, fontSize=font["size_heading"],
                                  leading=font["size_heading"] + 2,
                                  textColor=colour["ink"], alignment=TA_LEFT),
        "sign": ParagraphStyle("sign", fontName=regular, fontSize=font["size_body"],
                               leading=font["size_body"] + 2,
                               textColor=colour["ink"], alignment=TA_RIGHT),
        "centre": ParagraphStyle("centre", fontName=regular, fontSize=font["size_small"],
                                 leading=font["size_small"] + 2,
                                 textColor=colour["muted"], alignment=TA_CENTER),
    }

    story: list[Any] = []

    if _require(invoice, "invoice").get("status") == "void":
        story.append(Paragraph(tpl["labels"]["void_note"], styles["note"]))
        reason = _require(invoice, "invoice").get("void_reason")
        if reason:
            story.append(Paragraph(f"Reason: {_escape(str(reason))}", styles["muted"]))
        story.append(Spacer(1, 2 * mm))

    # -- line items ------------------------------------------------------
    line_columns = _columns_for(tpl["line_columns"], treatment)
    story.append(_data_table(lines, line_columns, tpl, styles, repeat=True))
    story.append(Spacer(1, 3 * mm))

    # -- wholly exempt bills say so out loud -----------------------------
    if all((line.get("gst_rate") or "0%") == "0%" for line in lines):
        story.append(Paragraph(tpl["labels"]["exempt_note"], styles["label"]))
        story.append(Spacer(1, 2 * mm))

    # -- HSN summary (Rule 46) -------------------------------------------
    hsn_rows = _require(invoice, "hsn_summary")
    totals = _require(invoice, "totals")
    hsn_columns = _columns_for(tpl["hsn_columns"], treatment)
    total_row: list[str] = []
    for column in hsn_columns:
        key = column["key"]
        mapping = {
            "hsn_code": "Total",
            "taxable_paise": format_paise_plain(totals["taxable_paise"]),
            "cgst_paise": format_paise_plain(totals["cgst_paise"]),
            "sgst_paise": format_paise_plain(totals["sgst_paise"]),
            "igst_paise": format_paise_plain(totals["igst_paise"]),
            "tax_paise": format_paise_plain(totals["tax_total_paise"]),
        }
        total_row.append(mapping.get(key, ""))

    tail: list[Any] = [
        Paragraph(tpl["labels"]["hsn_summary_heading"], styles["heading"]),
        Spacer(1, 1.5 * mm),
        _data_table(hsn_rows, hsn_columns, tpl, styles, repeat=False,
                    total_row=total_row),
        Spacer(1, 3.5 * mm),
    ]

    # -- words / payment / declarations beside the totals ----------------
    left_width = width * 0.56
    right_width = width - left_width - 4 * mm

    left_flow: list[Any] = [
        Paragraph(tpl["labels"]["words_label"], styles["muted"]),
        Paragraph(_escape(totals["amount_in_words"]), styles["words"]),
        Spacer(1, 2.5 * mm),
        Paragraph(tpl["labels"]["payment_heading"], styles["muted"]),
    ]
    for text in _payment_lines(invoice):
        left_flow.append(Paragraph(_escape(text), styles["body"]))
    left_flow.append(Spacer(1, 2.5 * mm))
    for text in list(invoice.get("declarations") or []) + list(
            tpl.get("declarations", {}).get("lines") or []):
        left_flow.append(Paragraph(f"• {_escape(str(text))}", styles["muted"]))

    right_flow: list[Any] = [
        _totals_table(invoice, tpl, treatment, right_width),
        Spacer(1, 6 * mm),
        Paragraph(_escape(tpl["labels"]["signature"].format(
            shop=_require(invoice, "shop").get("name", ""))), styles["sign"]),
        Spacer(1, 9 * mm),
        Paragraph(tpl["labels"]["signature_line"], styles["sign"]),
    ]

    layout = Table([[left_flow, right_flow]],
                   colWidths=[left_width, right_width + 4 * mm], hAlign="LEFT")
    layout.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (0, 0), 4 * mm),
        ("RIGHTPADDING", (1, 0), (1, 0), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    tail.append(layout)
    story.append(KeepTogether(tail))

    # -- document --------------------------------------------------------
    frame_top = page[1] - margin - header.height
    frame = Frame(margin, bottom_margin, width, frame_top - bottom_margin,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0,
                  id="body")

    def on_page(canvas: Any, _doc: Any) -> None:
        header.draw(canvas, margin, page[1] - margin)

    doc = BaseDocTemplate(
        str(out_path), pagesize=page,
        leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=bottom_margin,
        title=f"Tax Invoice {_require(invoice, 'invoice').get('invoice_no', '')}",
        author=_require(invoice, "shop").get("legal_name", ""),
        subject="GST tax invoice",
        creator="kirana-agent",
        # invariant kills ReportLab's clock-derived document id and creation
        # date. Without it the same payload produces different bytes every
        # second and neither the golden test nor the artifact sha256 is worth
        # anything.
        invariant=1,
    )
    doc.addPageTemplates([PageTemplate(id="invoice", frames=[frame], onPage=on_page)])
    doc.build(story, canvasmaker=_canvas_maker(header, tpl, invoice, margin,
                                               bottom_margin, width))
    return Path(out_path)
