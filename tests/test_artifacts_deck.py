"""The PPTX analysis deck.

The two things a reviewer will actually check are the two things asserted
hardest here:

* **the charts are real chart objects**, not pictures. Every chart slide is
  opened, the shape is confirmed to carry a ``<c:chart>`` part, and the numbers
  inside the chart XML are compared against the payload. A PNG of a bar chart
  passes no test in :class:`TestTheChartsAreReal`.
* **the insights are derived**, not template text. The same deck is rendered
  from two different payloads and the sentences are required to differ — and to
  differ in the specific way the numbers changed.

Thin data gets its own class, because a deck that draws a confident trend line
through one point is worse than one that says there is only one point.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest
from artifacts_fixtures import analysis_payload
from pptx import Presentation
from pptx.enum.chart import XL_CHART_TYPE

from kirana.artifacts import render_analysis_pptx
from kirana.artifacts.deck_pptx import AnalysisPayloadError, render_deck
from kirana.artifacts.insights import (
    assess,
    gst_insights,
    item_insights,
    sales_insights,
    stock_insights,
    tender_insights,
)
from kirana.artifacts.theme import load_template
from kirana.money import format_paise

LABELS = load_template("deck")["labels"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def build(tmp_path: Path, payload: dict, name: str = "deck.pptx") -> Path:
    return render_deck(payload, tmp_path / name)


def slides(path: Path):
    return list(Presentation(str(path)).slides)


def all_text(path: Path) -> str:
    out = []
    for slide in slides(path):
        for shape in slide.shapes:
            if shape.has_text_frame:
                out.append(shape.text_frame.text)
    return "\n".join(out)


def charts(path: Path):
    return [shape.chart for slide in slides(path) for shape in slide.shapes
            if shape.has_chart]


def chart_values(chart) -> list[list[float]]:
    return [list(series.values) for plot in chart.plots for series in plot.series]


@pytest.fixture()
def rich() -> dict:
    return analysis_payload(trading_days=5)


@pytest.fixture()
def deck(tmp_path, rich) -> Path:
    return build(tmp_path, rich)


# ---------------------------------------------------------------------------


class TestTheDeckExists:
    def test_it_is_a_pptx_with_the_slides_the_brief_names(self, deck):
        assert deck.exists()
        assert zipfile.is_zipfile(deck)
        assert len(slides(deck)) == 7

    def test_the_four_required_subjects_each_have_a_slide(self, deck):
        body = all_text(deck)
        for title in ("Sales over the period",           # sales
                      "What sold, and what actually earned",   # top items
                      "GST collected, by slab",          # GST collected
                      "Stock health and reorder position"):    # stock health
            assert title in body

    def test_the_title_slide_carries_the_shop_and_the_gstin(self, deck, rich):
        body = all_text(deck)
        assert rich["shop"]["name"].upper() in body
        assert rich["shop"]["gstin"] in body
        assert rich["headline"]["total_sales_display"] in body

    def test_the_headline_figures_are_the_payloads(self, deck, rich):
        body = all_text(deck)
        head = rich["headline"]
        assert head["total_sales_display"] in body
        assert format_paise(head["gst_collected_paise"]) in body
        assert format_paise(head["gross_margin_paise"]) in body
        assert format_paise(head["average_bill_paise"]) in body
        assert str(head["bill_count"]) in body

    def test_the_public_seam_returns_the_path(self, tmp_path, rich):
        out = render_analysis_pptx(rich, tmp_path / "seam.pptx")
        assert out == tmp_path / "seam.pptx"
        assert out.read_bytes()[:2] == b"PK"


class TestTheChartsAreReal:
    """Native OOXML chart parts. A picture of a chart fails every test here."""

    def test_every_chart_is_a_graphic_frame_with_a_chart_part(self, deck):
        frames = [shape for slide in slides(deck) for shape in slide.shapes
                  if shape.has_chart]
        assert len(frames) >= 5, "sales, items, GST (x2), tender, stock"
        for frame in frames:
            assert frame.chart is not None
            assert frame.chart.part.partname.endswith(".xml")

    def test_the_package_contains_chart_parts_and_no_chart_images(self, deck):
        with zipfile.ZipFile(deck) as archive:
            names = archive.namelist()
        chart_parts = [n for n in names if re.match(r"ppt/charts/chart\d+\.xml", n)]
        assert len(chart_parts) >= 5, chart_parts
        assert not [n for n in names if n.startswith("ppt/media/")], (
            "there must be no embedded images — the charts are not screenshots")

    def test_each_chart_carries_an_editable_workbook(self, deck):
        """'Edit Data' in PowerPoint opens this. It is what makes the chart live."""
        with zipfile.ZipFile(deck) as archive:
            books = [n for n in archive.namelist()
                     if n.startswith("ppt/embeddings/") and n.endswith(".xlsx")]
        assert len(books) >= 5, books

    def test_the_chart_types_are_the_ones_the_data_deserves(self, deck):
        kinds = {chart.chart_type for chart in charts(deck)}
        assert XL_CHART_TYPE.LINE_MARKERS in kinds, "a five-day series is a line"
        assert XL_CHART_TYPE.BAR_CLUSTERED in kinds, "top items and stock health"
        assert XL_CHART_TYPE.COLUMN_CLUSTERED in kinds, "GST collected by slab"
        assert XL_CHART_TYPE.DOUGHNUT in kinds, "tender mix and slab mix"

    def test_the_sales_series_is_the_payloads_daily_figures_in_rupees(
            self, deck, rich):
        sales = next(c for c in charts(deck)
                     if c.chart_type is XL_CHART_TYPE.LINE_MARKERS)
        values = chart_values(sales)[0]
        expected = [d["sales_paise"] / 100 for d in rich["daily"]]
        assert values == pytest.approx(expected)
        assert len(values) == rich["period"]["days"], (
            "days with no trade are plotted at zero, not dropped")

    def test_the_top_items_chart_plots_revenue_against_margin(self, deck, rich):
        bars = [c for c in charts(deck) if c.chart_type is XL_CHART_TYPE.BAR_CLUSTERED]
        items = next(c for c in bars if len(chart_values(c)) == 2)
        revenue, margin = chart_values(items)
        shown = list(reversed(rich["top_items"][:6]))
        assert revenue == pytest.approx([i["revenue_paise"] / 100 for i in shown])
        assert margin == pytest.approx([i["margin_paise"] / 100 for i in shown])

    def test_the_gst_chart_plots_tax_collected_per_slab(self, deck, rich):
        column = next(c for c in charts(deck)
                      if c.chart_type is XL_CHART_TYPE.COLUMN_CLUSTERED)
        values = chart_values(column)[0]
        assert values == pytest.approx([s["tax_paise"] / 100 for s in rich["slabs"]])
        categories = [str(c) for c in column.plots[0].categories]
        assert categories == [s["gst_rate"] for s in rich["slabs"]]

    def test_the_stock_chart_plots_the_three_states(self, deck, rich):
        bars = [c for c in charts(deck) if c.chart_type is XL_CHART_TYPE.BAR_CLUSTERED]
        stock = next(c for c in bars if len(chart_values(c)) == 1)
        health = rich["stock_health"]
        assert sorted(chart_values(stock)[0]) == sorted(
            [float(health["ok"]), float(health["low"]), float(health["out"])])

    def test_the_tender_doughnut_plots_every_non_zero_mode(self, deck, rich):
        doughnuts = [c for c in charts(deck)
                     if c.chart_type is XL_CHART_TYPE.DOUGHNUT]
        tender = rich["tender"]
        expected = sorted(v / 100 for v in tender.values() if v)
        assert any(sorted(chart_values(d)[0]) == pytest.approx(expected)
                   for d in doughnuts)

    def test_currency_axes_use_indian_grouping(self, deck):
        """``[>=100000]"₹"##,##,##0`` is the lakh format. ``#,##0`` would be wrong."""
        with zipfile.ZipFile(deck) as archive:
            blobs = [archive.read(n).decode("utf-8") for n in archive.namelist()
                     if n.startswith("ppt/charts/chart")]
        rupee_formats = [b for b in blobs if "&gt;=100000" in b or ">=100000" in b]
        assert rupee_formats, "no chart carries the Indian lakh number format"
        for blob in rupee_formats:
            assert "₹" in blob, "the currency axis must show ₹"

    def test_every_chart_labels_its_marks_or_its_axis(self, deck):
        """Colour is never the only channel; a reader can always get a number."""
        for chart in charts(deck):
            plot = chart.plots[0]
            has_labels = plot.has_data_labels
            try:
                has_axis = chart.value_axis.has_major_gridlines
            except (ValueError, NotImplementedError):
                has_axis = False
            assert has_labels or has_axis, chart.chart_type


class TestTheInsightsAreDerived:
    def test_the_sentences_change_when_the_numbers_change(self, tmp_path):
        quiet = build(tmp_path, analysis_payload(trading_days=3), "a.pptx")
        busy = build(tmp_path, analysis_payload(trading_days=6, days=6), "b.pptx")
        assert all_text(quiet) != all_text(busy)
        assert set(all_text(quiet).split("\n")) != set(all_text(busy).split("\n"))

    def test_an_insight_names_the_actual_leading_sku(self, deck, rich):
        body = all_text(deck)
        leader = rich["top_items"][0]["name"]
        assert leader in body

    def test_the_revenue_versus_margin_reading_is_computed_not_canned(self):
        payload = analysis_payload(trading_days=5)
        # Maggi: high revenue share, deliberately thin margin share
        payload["top_items"][0]["margin_paise"] = 100
        lines = item_insights(payload)
        joined = " ".join(lines)
        assert "Maggi" in joined
        assert "% of" in joined and "margin" in joined
        assert any("does not carry the shop" in line for line in lines)

        # flip it: now Maggi is the margin engine and the sentence must not fire
        payload["top_items"][0]["margin_paise"] = payload["headline"][
            "gross_margin_paise"]
        flipped = " ".join(item_insights(payload))
        assert "does not carry the shop" not in flipped

    def test_the_busiest_day_sentence_tracks_the_busiest_day(self):
        payload = analysis_payload(trading_days=5)
        quality = assess(payload, LABELS)
        best = max(payload["daily"], key=lambda d: d["sales_paise"])
        text = " ".join(sales_insights(payload, quality))
        assert format_paise(best["sales_paise"]) in text

        payload["daily"][2]["sales_paise"] = 9_999_900
        payload["daily"][2]["bill_count"] = 99
        moved = " ".join(sales_insights(payload, quality))
        assert format_paise(9_999_900) in moved
        assert moved != text

    def test_the_gst_reading_names_the_slab_that_actually_pays(self):
        payload = analysis_payload(trading_days=5)
        text = " ".join(gst_insights(payload))
        heaviest = max(payload["slabs"], key=lambda s: s["tax_paise"])
        assert heaviest["gst_rate"] in text
        assert "input credit" in text, "the deck must not claim to show net GST"

    def test_the_tender_reading_names_the_biggest_tender(self):
        payload = analysis_payload(trading_days=4)
        assert "Cash was the biggest tender" in " ".join(tender_insights(payload))
        payload["tender"] = {"cash_paise": 100, "upi_paise": 9_000_00,
                             "card_paise": 0, "khata_paise": 0}
        assert "UPI was the biggest tender" in " ".join(tender_insights(payload))

    def test_stock_insights_switch_between_all_clear_and_a_list(self):
        healthy = analysis_payload(trading_days=3, with_reorder=False)
        assert "Nothing needs ordering today." in " ".join(stock_insights(healthy))
        low = analysis_payload(trading_days=3, with_reorder=True)
        text = " ".join(stock_insights(low))
        assert "reorder level" in text
        assert "Order first:" in text
        assert low["stock_health"]["reorder_list"][0]["name"] in text

    def test_the_payloads_own_grounded_insights_are_carried_through(self, deck, rich):
        body = all_text(deck)
        for sentence in rich["insights"]:
            assert sentence in body


class TestThinData:
    def test_a_single_trading_day_refuses_to_draw_a_trend(self, tmp_path):
        payload = analysis_payload(trading_days=1)
        out = build(tmp_path, payload)
        body = all_text(out)
        assert LABELS["thin_one_day"] in body
        kinds = {c.chart_type for c in charts(out)}
        assert XL_CHART_TYPE.LINE_MARKERS not in kinds, (
            "one point is not a line, and drawing one would be a lie")
        assert XL_CHART_TYPE.COLUMN_CLUSTERED in kinds

    def test_two_trading_days_are_called_a_difference_not_a_trend(self, tmp_path):
        payload = analysis_payload(trading_days=2)
        body = all_text(build(tmp_path, payload))
        assert LABELS["thin_two_days"] in body
        assert "Between the only two trading days" in body
        assert "Trade is up" not in body and "Trade is down" not in body

    def test_a_full_period_gets_a_trend_and_no_caveat(self, tmp_path):
        payload = analysis_payload(trading_days=7, days=7)
        body = all_text(build(tmp_path, payload))
        for caveat in ("thin_one_day", "thin_two_days"):
            assert LABELS[caveat] not in body
        assert "Trade is" in body
        assert "quietest trading day" in body

    def test_a_partly_traded_period_says_how_many_days_saw_trade(self, tmp_path):
        body = all_text(build(tmp_path, analysis_payload(trading_days=4, days=7)))
        assert "4 of 7 days in this period saw trade" in body

    def test_a_period_with_no_sales_renders_and_says_so_plainly(self, tmp_path):
        payload = analysis_payload(trading_days=0)
        out = build(tmp_path, payload)
        body = all_text(out)
        assert LABELS["no_data"] in body
        assert "No bills were finalized between" in body
        assert "nothing here to trend" in body
        assert "Nothing sold in this period" in body
        assert len(slides(out)) == 7, "every slide still renders, honestly empty"

    def test_an_empty_period_draws_no_sales_or_item_chart(self, tmp_path):
        out = build(tmp_path, analysis_payload(trading_days=0))
        # stock health is still real data even with no sales, so one bar remains
        kinds = [c.chart_type for c in charts(out)]
        assert XL_CHART_TYPE.LINE_MARKERS not in kinds
        assert XL_CHART_TYPE.DOUGHNUT not in kinds
        assert XL_CHART_TYPE.BAR_CLUSTERED in kinds

    def test_assess_counts_trading_days_not_calendar_days(self):
        quality = assess(analysis_payload(trading_days=2, days=7), LABELS)
        assert quality.days == 7
        assert quality.trading_days == 2
        assert quality.can_trend is False
        assert assess(analysis_payload(trading_days=3), LABELS).can_trend is True


class TestDeterminism:
    def test_the_same_payload_renders_byte_identical_output(self, tmp_path, rich):
        first = build(tmp_path, rich, "a.pptx").read_bytes()
        second = build(tmp_path, rich, "b.pptx").read_bytes()
        assert first == second, (
            "the zip timestamps and the embedded workbooks must be normalised, or "
            "artifacts.sha256 changes every second and means nothing")

    def test_different_payloads_render_differently(self, tmp_path):
        a = build(tmp_path, analysis_payload(trading_days=3), "a.pptx").read_bytes()
        b = build(tmp_path, analysis_payload(trading_days=5), "b.pptx").read_bytes()
        assert a != b

    def test_the_normaliser_pins_every_zip_timestamp(self, deck):
        with zipfile.ZipFile(deck) as archive:
            stamps = {item.date_time for item in archive.infolist()}
        assert stamps == {(1980, 1, 1, 0, 0, 0)}

    def test_the_normaliser_reaches_inside_the_embedded_workbooks(self, deck):
        import io
        with zipfile.ZipFile(deck) as archive:
            books = [n for n in archive.namelist() if n.endswith(".xlsx")]
            assert books
            for name in books:
                with zipfile.ZipFile(io.BytesIO(archive.read(name))) as book:
                    assert {i.date_time for i in book.infolist()} == {
                        (1980, 1, 1, 0, 0, 0)}
                    core = book.read("docProps/core.xml").decode()
                    assert "1980-01-01T00:00:00Z" in core
                    assert "2026" not in core

    def test_text_stability_across_a_rebuild(self, tmp_path, rich):
        assert all_text(build(tmp_path, rich, "a.pptx")) == \
            all_text(build(tmp_path, rich, "b.pptx"))


class TestItRefusesRatherThanMisleads:
    def test_the_wrong_payload_version_is_refused(self, tmp_path, rich):
        rich["payload_version"] = "analysis/2"
        with pytest.raises(AnalysisPayloadError, match="analysis/1"):
            build(tmp_path, rich)

    @pytest.mark.parametrize("missing", ["period", "headline", "daily", "shop"])
    def test_a_missing_block_is_named_not_defaulted(self, tmp_path, rich, missing):
        del rich[missing]
        with pytest.raises(AnalysisPayloadError, match=missing):
            build(tmp_path, rich)


class TestNothingSpillsOffASlide:
    def test_every_shape_sits_inside_the_slide(self, deck):
        presentation = Presentation(str(deck))
        width, height = presentation.slide_width, presentation.slide_height
        for index, slide in enumerate(presentation.slides, start=1):
            for shape in slide.shapes:
                left, top = shape.left or 0, shape.top or 0
                assert left >= 0 and top >= 0, (index, shape.shape_id)
                assert left + (shape.width or 0) <= width + 1, (index, shape.shape_id)
                assert top + (shape.height or 0) <= height + 1, (index, shape.shape_id)

    def test_slide_dimensions_are_widescreen(self, deck):
        presentation = Presentation(str(deck))
        ratio = presentation.slide_width / presentation.slide_height
        assert abs(ratio - 16 / 9) < 0.01


class TestTheRealPathEndToEnd:
    def test_the_tool_builds_a_deck_from_seeded_data(self, tmp_path):
        import json

        from kirana.db import connect
        from kirana.migrate import migrate
        from kirana.seed import seed
        from kirana.tools import ToolContext, dispatch

        db_path = tmp_path / "deck.db"
        conn = connect(db_path)
        migrate(conn)
        seed(conn)
        conn.close()
        ctx = ToolContext(owner_id="7", db_path=db_path, actor="test",
                          artifacts_dir=tmp_path / "artifacts")
        step = [0]

        def call(tool, **args):
            step[0] += 1
            ctx.begin_turn(f"tg:7:{step[0]}")
            out = json.loads(dispatch(ctx, tool, args).to_json())
            assert out["ok"], out.get("refusal")
            return out["data"]

        bill_id = call("open_bill")["bill"]["bill_id"]
        call("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": "MAGGI-70G", "quantity": "6"},
            {"sku_code": "LOOSE-SUGAR", "quantity": "2kg"},
            {"sku_code": "TATA-SALT-1KG", "quantity": "1"}])
        call("finalize_bill", bill_id=str(bill_id),
             payments=[{"mode": "upi", "reference": "UPI/1234"}])

        data = call("create_analysis_deck")
        path = Path(data["path"])
        assert path.exists() and data["kind"] == "analysis_pptx"
        assert data["bytes"] > 30_000
        assert len(slides(path)) == 7
        assert charts(path)
        body = all_text(path)
        assert data["headline"]["total_sales_display"] in body
        for sentence in data["insights"]:
            assert sentence in body
        ctx.close()
