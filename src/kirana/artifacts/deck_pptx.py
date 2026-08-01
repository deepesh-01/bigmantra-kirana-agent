"""The business-analysis deck. Payload in, PPTX bytes out.

**Native OOXML charts, not pictures.** ``python-pptx`` writes a real
``<c:chart>`` part with an embedded workbook behind it, so a reviewer who clicks
a chart in PowerPoint gets handles, a data range and an "Edit Data" button —
which is the difference the brief is asking about. The alternative, rendering
with matplotlib and dropping in a PNG, gives finer typographic control and a
flat picture; a picture of a chart is a screenshot with extra steps, and
screenshots are what the brief explicitly excludes. matplotlib is still a
dependency of this package, but only because its font bundle carries the rupee
glyph the invoice needs (see ``theme.py``).

What that choice costs, stated plainly: OOXML has no ordered-ramp colour scale,
no automatic direct labelling and no small multiples, so the styling here is
hand-set point by point. The palette, the number formats and the axis decisions
live in ``templates/deck.toml``.

Money on a slide is always a single payload field passed through
:func:`kirana.money.format_paise`. Percentages are derived — a pie chart is a
division — and that boundary is written up in ``docs/ARTIFACTS.md`` §4.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

from ..money import format_paise
from .format import date_display, paise_to_rupees
from .insights import (
    DataQuality,
    assess,
    gst_insights,
    headline_cards,
    item_insights,
    sales_insights,
    stock_insights,
    tender_insights,
)
from .theme import load_template
from .zipdet import normalise

__all__ = ["AnalysisPayloadError", "render_deck"]


class AnalysisPayloadError(ValueError):
    """The payload does not conform to ANALYSIS_PAYLOAD_V1.

    ``ValueError`` so ``dispatch`` turns it into a clean ``INVALID_ARGUMENT``
    refusal rather than a stack trace in a Telegram chat.
    """


def _rgb(hex_string: str) -> RGBColor:
    return RGBColor.from_string(hex_string.lstrip("#").upper())


# ---------------------------------------------------------------------------
# a thin slide-building layer over python-pptx
# ---------------------------------------------------------------------------


class _Deck:
    def __init__(self, tpl: dict[str, Any]):
        self.tpl = tpl
        self.font = tpl["font"]
        self.labels = tpl["labels"]
        self.colour = {k: v for k, v in tpl["colour"].items() if isinstance(v, str)}
        self.ramp: list[str] = tpl["colour"]["ramp"]
        self.categorical: list[str] = tpl["colour"]["categorical"]
        self.fmt = tpl["chart"]

        self.prs = Presentation()
        self.prs.slide_width = Inches(tpl["slide"]["width_in"])
        self.prs.slide_height = Inches(tpl["slide"]["height_in"])
        self.margin = Inches(tpl["slide"]["margin_in"])
        self.width = self.prs.slide_width
        self.height = self.prs.slide_height
        self.content_width = self.width - 2 * self.margin
        self._blank = self.prs.slide_layouts[6]

    # -- primitives -------------------------------------------------------

    def slide(self):
        return self.prs.slides.add_slide(self._blank)

    def hue(self, value: str) -> RGBColor:
        """Accept either a palette key (``"accent"``) or a literal ``#RRGGBB``."""
        return _rgb(self.colour.get(value, value))

    def rect(self, slide, x, y, cx, cy, fill: str, line: str | None = None):
        from pptx.enum.shapes import MSO_SHAPE
        shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, x, y, cx, cy)
        shape.shadow.inherit = False
        shape.fill.solid()
        shape.fill.fore_color.rgb = self.hue(fill)
        if line:
            shape.line.color.rgb = self.hue(line)
            shape.line.width = Pt(0.75)
        else:
            shape.line.fill.background()
        shape.text_frame.word_wrap = True
        return shape

    def text(self, slide, x, y, cx, cy, runs, *, align=PP_ALIGN.LEFT,
             anchor=MSO_ANCHOR.TOP):
        """``runs`` is a list of ``(text, size, colour_key, bold, space_before)``."""
        box = slide.shapes.add_textbox(x, y, cx, cy)
        frame = box.text_frame
        frame.word_wrap = True
        frame.vertical_anchor = anchor
        frame.margin_left = frame.margin_right = 0
        frame.margin_top = frame.margin_bottom = 0
        for index, (body, size, colour, bold, space) in enumerate(runs):
            para = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            para.alignment = align
            para.space_before = Pt(space)
            run = para.add_run()
            run.text = body
            run.font.size = Pt(size)
            run.font.bold = bold
            run.font.name = self.font["family"]
            run.font.color.rgb = _rgb(self.colour[colour])
        return box

    def slide_header(self, slide, kicker: str, title: str):
        self.text(slide, self.margin, Inches(0.42), self.content_width, Inches(0.3),
                  [(kicker.upper(), self.font["size_kicker"], "muted", True, 0)])
        self.text(slide, self.margin, Inches(0.72), self.content_width, Inches(0.6),
                  [(title, self.font["size_slide_title"], "ink", True, 0)])
        self.rect(slide, self.margin, Inches(1.42), Inches(1.5), Emu(28575), "accent")

    def bullets(self, slide, x, y, cx, cy, heading: str, items: list[str]):
        self.rect(slide, x, y, cx, cy, self.colour["panel"])
        runs = [(heading.upper(), self.font["size_kicker"], "muted", True, 0)]
        for text in items:
            runs.append((f"•  {text}", self.font["size_small"], "ink", False, 9))
        self.text(slide, x + Inches(0.22), y + Inches(0.18),
                  cx - Inches(0.44), cy - Inches(0.36), runs)

    def footnote(self, slide, text: str):
        self.text(slide, self.margin, self.height - Inches(0.52),
                  self.content_width, Inches(0.3),
                  [(text, self.font["size_footnote"], "muted", False, 0)])

    # -- charts -----------------------------------------------------------

    def _style_chart(self, chart, *, legend: bool, number_format: str | None = None,
                     gridlines: bool = True):
        chart.font.size = Pt(self.font["size_chart"])
        chart.font.name = self.font["family"]
        chart.font.color.rgb = _rgb(self.colour["ink"])
        chart.has_legend = legend
        if legend:
            chart.legend.position = XL_LEGEND_POSITION.BOTTOM
            chart.legend.include_in_layout = False
            chart.legend.font.size = Pt(self.font["size_footnote"])
        try:
            value_axis = chart.value_axis
        except (ValueError, NotImplementedError):
            return
        value_axis.has_major_gridlines = gridlines
        if gridlines:
            gridline = value_axis.major_gridlines.format.line
            gridline.color.rgb = _rgb(self.colour["rule"])
            gridline.width = Pt(0.5)
        value_axis.format.line.color.rgb = _rgb(self.colour["rule"])
        value_axis.has_minor_gridlines = False
        if number_format:
            value_axis.tick_labels.number_format = number_format
            value_axis.tick_labels.number_format_is_linked = False
        value_axis.tick_labels.font.size = Pt(self.font["size_footnote"])
        chart.category_axis.format.line.color.rgb = _rgb(self.colour["rule"])
        chart.category_axis.has_major_gridlines = False
        chart.category_axis.tick_labels.font.size = Pt(self.font["size_footnote"])

    def _paint_points(self, series, colours: list[str]):
        """Per-point fills. OOXML has no colour scale, so an ordered ramp or a
        semantic red/amber/green has to be applied one point at a time."""
        for index, colour in enumerate(colours):
            fill = series.points[index].format.fill
            fill.solid()
            fill.fore_color.rgb = _rgb(colour)

    def label_points(self, plot, *, number_format: str | None = None,
                     position=None, percentage: bool = False):
        """Direct labels on the marks.

        Every chart in the deck carries them, so colour is never the only
        channel and the deck survives a black-and-white printout — and so a
        reader never has to measure a bar against a gridline to get a number
        the payload already knows exactly.
        """
        plot.has_data_labels = True
        labels = plot.data_labels
        labels.show_value = not percentage
        labels.show_percentage = percentage
        if number_format:
            labels.number_format = number_format
            labels.number_format_is_linked = False
        if position is not None:
            labels.position = position
        labels.font.size = Pt(self.font["size_footnote"])
        labels.font.name = self.font["family"]
        return labels

    def add_chart(self, slide, kind, x, y, cx, cy, categories, series,
                  *, legend=False, number_format=None, gridlines=True):
        data = CategoryChartData()
        data.categories = categories
        for name, values in series:
            data.add_series(name, values, number_format=number_format)
        frame = slide.shapes.add_chart(kind, x, y, cx, cy, data)
        chart = frame.chart
        self._style_chart(chart, legend=legend, number_format=number_format,
                          gridlines=gridlines)
        return chart

    # -- output -----------------------------------------------------------

    def save(self, out_path: Path, *, stamp: str) -> Path:
        core = self.prs.core_properties
        core.title = self.labels["deck_title"]
        core.author = "kirana-agent"
        core.comments = f"Generated from the shop ledger for {stamp}."
        buffer = io.BytesIO()
        self.prs.save(buffer)
        Path(out_path).write_bytes(normalise(buffer.getvalue()))
        return Path(out_path)


# ---------------------------------------------------------------------------
# slides
# ---------------------------------------------------------------------------


def _short(name: str, limit: int = 26) -> str:
    """Chart category labels have to fit. Truncate on a word boundary."""
    if len(name) <= limit:
        return name
    cut = name[:limit].rsplit(" ", 1)[0]
    return f"{cut or name[:limit]}…"


def _title_slide(deck: _Deck, payload: dict[str, Any], quality: DataQuality) -> None:
    slide = deck.slide()
    shop = payload.get("shop") or {}
    period = payload.get("period") or {}
    deck.rect(slide, 0, 0, deck.width, Inches(3.05), deck.colour["accent"])
    deck.text(slide, deck.margin, Inches(0.7), deck.content_width, Inches(0.4),
              [(shop.get("name", "").upper(), deck.font["size_kicker"],
                "accent_text", True, 0)])
    deck.text(slide, deck.margin, Inches(1.15), deck.content_width, Inches(1.0),
              [(deck.labels["deck_title"], deck.font["size_title"],
                "accent_text", True, 0)])
    deck.text(slide, deck.margin, Inches(2.15), deck.content_width, Inches(0.6),
              [((f"{date_display(period.get('from'))} to "
                f"{date_display(period.get('to'))}"
                f"   ·   GSTIN {shop.get('gstin', '')}"),
                deck.font["size_body"], "accent_text", False, 0)])

    cards = headline_cards(payload)
    gap = Inches(0.22)
    card_w = int((deck.content_width - gap * (len(cards) - 1)) / len(cards))
    top = Inches(3.45)
    for index, (value, label, note) in enumerate(cards):
        x = deck.margin + index * (card_w + gap)
        deck.rect(slide, x, top, card_w, Inches(1.6), deck.colour["panel"])
        deck.text(slide, x + Inches(0.2), top + Inches(0.18),
                  card_w - Inches(0.4), Inches(0.6),
                  [(value, deck.font["size_kpi"], "accent", True, 0)])
        deck.text(slide, x + Inches(0.2), top + Inches(0.85),
                  card_w - Inches(0.4), Inches(0.6),
                  [(label.upper(), deck.font["size_kpi_label"], "ink", True, 0),
                   (note, deck.font["size_footnote"], "muted", False, 2)])

    if quality.caveat:
        deck.rect(slide, deck.margin, Inches(5.35), deck.content_width, Inches(0.62),
                  deck.colour["panel"], line=deck.colour["warn"])
        deck.text(slide, deck.margin + Inches(0.2), Inches(5.5),
                  deck.content_width - Inches(0.4), Inches(0.4),
                  [(quality.caveat, deck.font["size_small"], "warn", True, 0)])

    deck.footnote(slide, deck.labels["provenance"])


def _sales_slide(deck: _Deck, payload: dict[str, Any], quality: DataQuality) -> None:
    slide = deck.slide()
    period = payload.get("period") or {}
    deck.slide_header(slide,
                      f"{date_display(period.get('from'))} to "
                      f"{date_display(period.get('to'))}",
                      deck.labels["sales_title"])

    daily = payload.get("daily") or []
    categories = [date_display(d["date"])[:6] for d in daily]
    values = [paise_to_rupees(d["sales_paise"]) for d in daily]

    chart_x, chart_y = deck.margin, Inches(1.75)
    chart_w, chart_h = Inches(8.0), Inches(4.7)

    if not quality.has_trade:
        deck.rect(slide, chart_x, chart_y, chart_w, chart_h, deck.colour["panel"])
        deck.text(slide, chart_x + Inches(0.4), chart_y + Inches(2.0),
                  chart_w - Inches(0.8), Inches(0.8),
                  [(deck.labels["no_data"], deck.font["size_body"], "muted", True, 0)],
                  align=PP_ALIGN.CENTER)
    else:
        # A line implies continuity between points. With one or two trading days
        # there is no continuity to imply, so those get columns and say why.
        kind = (XL_CHART_TYPE.LINE_MARKERS if quality.can_trend
                else XL_CHART_TYPE.COLUMN_CLUSTERED)
        chart = deck.add_chart(slide, kind, chart_x, chart_y, chart_w, chart_h,
                               categories, [("Sales", values)],
                               number_format=deck.fmt["rupee"])
        series = chart.plots[0].series[0]
        if quality.can_trend:
            line = series.format.line
            line.color.rgb = _rgb(deck.colour["accent"])
            line.width = Pt(2.5)
            series.smooth = False
        else:
            chart.plots[0].gap_width = 180
            chart.plots[0].vary_by_categories = False
            fill = series.format.fill
            fill.solid()
            fill.fore_color.rgb = _rgb(deck.colour["accent"])
            deck.label_points(chart.plots[0], number_format=deck.fmt["rupee"],
                              position=XL_LABEL_POSITION.OUTSIDE_END)

    deck.bullets(slide, deck.margin + chart_w + Inches(0.25), chart_y,
                 deck.content_width - chart_w - Inches(0.25), chart_h,
                 "What it says", sales_insights(payload, quality))
    deck.footnote(slide, "Days with no bills are plotted at zero, not skipped — the "
                         "gaps are part of the picture.")


def _items_slide(deck: _Deck, payload: dict[str, Any]) -> None:
    slide = deck.slide()
    deck.slide_header(slide, "Top sellers by turnover", deck.labels["items_title"])

    items = payload.get("top_items") or []
    chart_x, chart_y = deck.margin, Inches(1.75)
    chart_w, chart_h = Inches(8.0), Inches(4.7)

    if not items:
        deck.rect(slide, chart_x, chart_y, chart_w, chart_h, deck.colour["panel"])
        deck.text(slide, chart_x + Inches(0.4), chart_y + Inches(2.0),
                  chart_w - Inches(0.8), Inches(0.8),
                  [("Nothing sold in this period.", deck.font["size_body"],
                    "muted", True, 0)], align=PP_ALIGN.CENTER)
    else:
        # Reversed: a horizontal bar chart plots the first category at the
        # bottom, so the biggest seller has to go last to appear on top.
        shown = list(reversed(items[:6]))
        categories = [_short(i["name"]) for i in shown]
        chart = deck.add_chart(
            slide, XL_CHART_TYPE.BAR_CLUSTERED, chart_x, chart_y, chart_w, chart_h,
            categories,
            [("Revenue", [paise_to_rupees(i["revenue_paise"]) for i in shown]),
             ("Gross margin", [paise_to_rupees(i["margin_paise"]) for i in shown])],
            legend=True, number_format=deck.fmt["rupee"])
        plot = chart.plots[0]
        plot.gap_width = 60
        plot.overlap = -10
        for series, colour in zip(plot.series,
                                  (deck.colour["accent"], deck.colour["good"]),
                                  strict=False):
            fill = series.format.fill
            fill.solid()
            fill.fore_color.rgb = _rgb(colour)

    deck.bullets(slide, deck.margin + chart_w + Inches(0.25), chart_y,
                 deck.content_width - chart_w - Inches(0.25), chart_h,
                 "What it says", item_insights(payload))
    deck.footnote(slide, "Margin is selling price less tax-inclusive landed cost — "
                         "no input tax credit is assumed.")


def _gst_slide(deck: _Deck, payload: dict[str, Any]) -> None:
    slide = deck.slide()
    deck.slide_header(slide, "CGST + SGST, intra-state", deck.labels["gst_title"])

    slabs = payload.get("slabs") or []
    left_x, top = deck.margin, Inches(1.75)
    left_w, chart_h = Inches(5.1), Inches(4.7)
    mid_x = left_x + left_w + Inches(0.2)
    mid_w = Inches(3.1)

    if not slabs:
        deck.rect(slide, left_x, top, left_w + mid_w, chart_h, deck.colour["panel"])
        deck.text(slide, left_x + Inches(0.4), top + Inches(2.0),
                  left_w + mid_w - Inches(0.8), Inches(0.8),
                  [("No taxable supplies in this period.", deck.font["size_body"],
                    "muted", True, 0)], align=PP_ALIGN.CENTER)
    else:
        categories = [s["gst_rate"] for s in slabs]
        # Slabs are an ordered scale (0 -> 28%), so they get one hue darkening,
        # not five unrelated colours.
        ramp = [deck.ramp[min(i, len(deck.ramp) - 1)] for i in range(len(slabs))]

        chart = deck.add_chart(
            slide, XL_CHART_TYPE.COLUMN_CLUSTERED, left_x, top, left_w, chart_h,
            categories,
            [("GST collected", [paise_to_rupees(s["tax_paise"]) for s in slabs])],
            number_format=deck.fmt["rupee"])
        plot = chart.plots[0]
        plot.gap_width = 90
        plot.vary_by_categories = True
        deck._paint_points(plot.series[0], ramp)
        deck.label_points(plot, number_format=deck.fmt["rupee"],
                          position=XL_LABEL_POSITION.OUTSIDE_END)

        doughnut = deck.add_chart(
            slide, XL_CHART_TYPE.DOUGHNUT, mid_x, top, mid_w, chart_h,
            categories,
            [("Taxable value", [paise_to_rupees(s["taxable_paise"]) for s in slabs])],
            legend=True, number_format=deck.fmt["rupee"], gridlines=False)
        deck._paint_points(doughnut.plots[0].series[0], ramp)
        deck.label_points(doughnut.plots[0], number_format="0%", percentage=True)
        deck.text(slide, mid_x, top + chart_h - Inches(0.18), mid_w, Inches(0.25),
                  [("Share of taxable value", deck.font["size_footnote"],
                    "muted", False, 0)], align=PP_ALIGN.CENTER)

    right_x = mid_x + mid_w + Inches(0.2)
    deck.bullets(slide, right_x, top, deck.margin + deck.content_width - right_x,
                 chart_h, "What it says", gst_insights(payload))
    deck.footnote(slide, "Tax is carved out of MRP, not added to it — the customer "
                         "paid the printed price.")


def _tender_slide(deck: _Deck, payload: dict[str, Any]) -> None:
    slide = deck.slide()
    deck.slide_header(slide, "Tender mix and credit exposure",
                      deck.labels["tender_title"])

    tender = payload.get("tender") or {}
    order = [("cash_paise", "Cash"), ("upi_paise", "UPI"), ("card_paise", "Card"),
             ("khata_paise", "Khata (credit)")]
    present = [(label, tender.get(key, 0)) for key, label in order
               if tender.get(key, 0)]

    chart_x, top = deck.margin, Inches(1.75)
    chart_w, chart_h = Inches(4.6), Inches(4.7)

    if not present:
        deck.rect(slide, chart_x, top, chart_w, chart_h, deck.colour["panel"])
        deck.text(slide, chart_x + Inches(0.3), top + Inches(2.0),
                  chart_w - Inches(0.6), Inches(0.8),
                  [("No takings in this period.", deck.font["size_body"],
                    "muted", True, 0)], align=PP_ALIGN.CENTER)
    else:
        chart = deck.add_chart(
            slide, XL_CHART_TYPE.DOUGHNUT, chart_x, top, chart_w, chart_h,
            [label for label, _ in present],
            [("Takings", [paise_to_rupees(value) for _, value in present])],
            legend=True, number_format=deck.fmt["rupee"], gridlines=False)
        deck._paint_points(chart.plots[0].series[0],
                           deck.categorical[:len(present)])
        deck.label_points(chart.plots[0], number_format="0%", percentage=True)

    # khata table — the payload has names and balances, not a numeric series
    # worth charting, so it is presented as what it is: a short list.
    khata = payload.get("khata") or {}
    debtors = khata.get("top_debtors") or []
    table_x = chart_x + chart_w + Inches(0.3)
    table_w = Inches(3.5)
    deck.rect(slide, table_x, top, table_w, chart_h, deck.colour["panel"])
    runs = [("ON THE KHATA", deck.font["size_kicker"], "muted", True, 0),
            (format_paise(khata.get("outstanding_paise", 0)),
             deck.font["size_kpi"] - 8, "accent", True, 4),
            ("outstanding across the book", deck.font["size_footnote"],
             "muted", False, 0)]
    if debtors:
        runs.append(("Largest balances", deck.font["size_kicker"], "muted", True, 14))
        for debtor in debtors[:5]:
            runs.append(((f"{debtor['name']}  —  "
                         f"{format_paise(debtor['balance_paise'])}"),
                         deck.font["size_small"], "ink", False, 6))
    else:
        runs.append(("Nobody owes the shop anything.", deck.font["size_small"],
                     "ink", False, 12))
    deck.text(slide, table_x + Inches(0.22), top + Inches(0.2),
              table_w - Inches(0.44), chart_h - Inches(0.4), runs)

    right_x = table_x + table_w + Inches(0.3)
    deck.bullets(slide, right_x, top, deck.margin + deck.content_width - right_x,
                 chart_h, "What it says", tender_insights(payload))
    deck.footnote(slide, "Khata is goods gone out against a promise; it is turnover "
                         "and GST today, cash later.")


def _stock_slide(deck: _Deck, payload: dict[str, Any]) -> None:
    slide = deck.slide()
    deck.slide_header(slide, "Reorder position", deck.labels["stock_title"])

    stock = payload.get("stock_health") or {}
    counts = [("Above reorder level", stock.get("ok", 0), deck.colour["good"]),
              ("At or below reorder", stock.get("low", 0), deck.colour["warn"]),
              ("Out of stock", stock.get("out", 0), deck.colour["bad"])]

    chart_x, top = deck.margin, Inches(1.75)
    chart_w, chart_h = Inches(5.0), Inches(4.7)

    chart = deck.add_chart(
        slide, XL_CHART_TYPE.BAR_CLUSTERED, chart_x, top, chart_w, chart_h,
        [label for label, _, _ in reversed(counts)],
        [("SKUs", [float(value) for _, value, _ in reversed(counts)])],
        number_format=deck.fmt["count"])
    plot = chart.plots[0]
    plot.gap_width = 70
    plot.vary_by_categories = True
    deck._paint_points(plot.series[0], [c for _, _, c in reversed(counts)])
    deck.label_points(plot, number_format=deck.fmt["count"],
                      position=XL_LABEL_POSITION.OUTSIDE_END)

    reorder = stock.get("reorder_list") or []
    list_x = chart_x + chart_w + Inches(0.3)
    list_w = Inches(3.4)
    deck.rect(slide, list_x, top, list_w, chart_h, deck.colour["panel"])
    runs = [("ORDER LIST", deck.font["size_kicker"], "muted", True, 0)]
    if reorder:
        for item in reorder[:7]:
            runs.append((_short(item["name"], 34), deck.font["size_small"],
                         "ink", True, 10))
            runs.append(((f"on hand {item['on_hand_display']}  ·  "
                         f"order {item['suggested_order_display']}"),
                         deck.font["size_footnote"], "muted", False, 1))
    else:
        runs.append(("Nothing is below its reorder level.",
                     deck.font["size_small"], "ink", False, 12))
    deck.text(slide, list_x + Inches(0.22), top + Inches(0.2),
              list_w - Inches(0.44), chart_h - Inches(0.4), runs)

    right_x = list_x + list_w + Inches(0.3)
    deck.bullets(slide, right_x, top, deck.margin + deck.content_width - right_x,
                 chart_h, "What it says", stock_insights(payload))
    deck.footnote(slide, "Reorder quantities come from the shop's own reorder levels, "
                         "not from a forecast.")


def _method_slide(deck: _Deck, payload: dict[str, Any], quality: DataQuality) -> None:
    slide = deck.slide()
    period = payload.get("period") or {}
    shop = payload.get("shop") or {}
    deck.slide_header(slide, "Provenance", deck.labels["method_title"])

    notes = [
        (f"Period: {date_display(period.get('from'))} to "
        f"{date_display(period.get('to'))} ({period.get('days', 0)} days, "
        f"{quality.trading_days} with trade)."),
        (f"Source: the finalized bills, payments, khata entries and stock ledger of "
        f"{shop.get('name', 'the shop')} (GSTIN {shop.get('gstin', '')})."),
        "Drafts are excluded — a draft has no invoice number and no legal total.",
        ("Every rupee figure is integer paise from the ledger, formatted once. The "
        "deck does no tax arithmetic of its own."),
        ("Charts are native PowerPoint objects: click one and Edit Data opens the "
        "figures behind it."),
    ]
    if quality.caveat:
        notes.append(quality.caveat)

    deck.bullets(slide, deck.margin, Inches(1.75),
                 int(deck.content_width * 0.58), Inches(4.7), "Method", notes)

    payload_insights = payload.get("insights") or []
    right_x = deck.margin + int(deck.content_width * 0.58) + Inches(0.3)
    deck.bullets(slide, right_x, Inches(1.75),
                 deck.margin + deck.content_width - right_x, Inches(4.7),
                 "Reported by the shop's own tools",
                 payload_insights or ["No grounded insights for this period."])
    deck.footnote(slide, deck.labels["provenance"])


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def render_deck(analysis: dict[str, Any], out_path: Path, *,
                template: str = "deck") -> Path:
    """Write the analysis PPTX and return the path.

    Deterministic: no clock is read here, and the OOXML package is normalised on
    the way out (see :mod:`kirana.artifacts.zipdet`), so one payload always
    produces one file with one sha256.
    """
    version = analysis.get("payload_version")
    if version != "analysis/1":
        raise AnalysisPayloadError(
            f"expected payload_version 'analysis/1', got {version!r}")
    for key in ("period", "headline", "daily", "shop"):
        if key not in analysis:
            raise AnalysisPayloadError(
                f"analysis payload is missing {key!r}; the renderer will not invent it")

    tpl = load_template(template)
    deck = _Deck(tpl)
    quality = assess(analysis, tpl["labels"])

    _title_slide(deck, analysis, quality)
    _sales_slide(deck, analysis, quality)
    _items_slide(deck, analysis)
    _gst_slide(deck, analysis)
    _tender_slide(deck, analysis)
    _stock_slide(deck, analysis)
    _method_slide(deck, analysis, quality)

    return deck.save(out_path, stamp=(analysis.get("period") or {}).get("label", ""))
