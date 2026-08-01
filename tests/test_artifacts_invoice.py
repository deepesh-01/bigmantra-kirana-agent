"""The GST invoice PDF.

These tests read the *text of the page*, not the return value of the function.
A renderer that writes a 40 KB file containing nothing useful passes an
"a file was produced" test; it fails every test in here.

The load-bearing assertion is :class:`TestTheArithmeticOnThePageIsThePayloads`:
for every money column of every line, of every HSN summary row and of the totals
block, the digits printed on the page are compared against the payload figure to
the paisa. That is the mechanical guarantee behind the claim that the renderer
does no arithmetic — if it ever started doing some, this test would catch the
first figure that disagreed with the ledger.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from artifacts_fixtures import (
    LONG_NAME,
    exempt_invoice,
    invoice_from_db,
    make_invoice_payload,
    rounding_invoice,
    synthetic_invoice,
)
from pypdf import PdfReader

from kirana.artifacts import render_invoice_pdf
from kirana.artifacts.format import half_rate_label
from kirana.artifacts.invoice_pdf import InvoicePayloadError, render_invoice
from kirana.gst import TaxTreatment
from kirana.money import format_paise, format_paise_plain

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def pages(path: Path) -> list[str]:
    return [page.extract_text() for page in PdfReader(str(path)).pages]


def text_of(path: Path) -> str:
    return "\n".join(pages(path))


def flat(path: Path) -> str:
    """All text with whitespace collapsed, for 'is this number on the page' checks."""
    return re.sub(r"\s+", " ", text_of(path))


@pytest.fixture()
def mixed(tmp_path: Path) -> dict:
    """A real bill through the real tools: five slabs, a khata customer, one UPI ref."""
    return invoice_from_db(
        tmp_path,
        [{"sku_code": "LOOSE-SUGAR", "quantity": "2kg"},        # 5%, loose
         {"sku_code": "AASH-ATTA-5KG", "quantity": "1"},        # 5%, packeted
         {"sku_code": "MAGGI-70G", "quantity": "6"},            # 12%
         {"sku_code": "PARLEG-250G", "quantity": "3"},          # 18%
         {"sku_code": "TATA-SALT-1KG", "quantity": "2"}],       # 0%
        payments=[{"mode": "upi", "reference": "UPI/412233998877"}],
        customer="Ramesh Tailor",
    )


# ---------------------------------------------------------------------------


class TestTheStatutoryFaceOfTheDocument:
    def test_it_is_titled_a_tax_invoice_and_carries_the_supplier_block(
            self, mixed, tmp_path):
        out = render_invoice(mixed, tmp_path / "inv.pdf")
        body = flat(out)
        assert "TAX INVOICE" in body
        assert mixed["shop"]["legal_name"] in body
        assert mixed["shop"]["gstin"] in body, "an invoice without a GSTIN is not one"
        assert mixed["shop"]["state_name"] in body
        assert f"({mixed['shop']['state_code']})" in body
        assert mixed["shop"]["address"].split(",")[0] in body

    def test_the_gstin_is_the_seeded_placeholder_not_a_tutorial_credential(
            self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        assert "27XXXXX0000X1Z5" in body
        assert "27AABCU9603R1ZM" not in body, (
            "that GSTIN belongs to a real registration; the seed uses a synthetic one")

    def test_serial_date_place_of_supply_and_customer(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        assert mixed["invoice"]["invoice_no"] in body
        assert re.search(r"\d{2} [A-Z][a-z]{2} \d{4}", body), "a human-readable date"
        assert "Place of supply" in body and "27 - Maharashtra" in body
        assert "Intra-state (CGST + SGST)" in body
        assert "Ramesh Tailor" in body

    def test_a_bill_with_no_customer_says_cash_sale_rather_than_leaving_it_blank(
            self, tmp_path):
        payload = synthetic_invoice(3)
        assert payload["customer"] is None
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "Cash Sale" in body

    def test_payment_mode_and_reference(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        assert "UPI" in body
        assert "UPI/412233998877" in body

    def test_the_amount_in_words_is_the_payloads_and_uses_indian_numbering(
            self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        words = mixed["totals"]["amount_in_words"]
        assert words in body
        assert words.startswith("Rupees") and words.endswith("Only")
        assert "Million" not in body, "Indian numbering: lakh and crore, never million"

    def test_indian_digit_grouping_never_western(self, tmp_path):
        """A total above a lakh must read ₹1,23,456.00, not ₹123,456.00."""
        payload = make_invoice_payload([{
            "name": "Bulk sugar consignment", "hsn": "1701", "rate_bp": 500,
            "qty_base": 2_600_000, "unit_price_paise": 4800, "basis": 1000,
            "qty_display": "2600 kg"}])
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        payable = payload["totals"]["payable_display"]
        assert payable == format_paise(payload["totals"]["payable_paise"])
        assert re.search(r"₹\d,\d{2},\d{3}\.\d{2}", payable), payable
        assert payable in body

    def test_the_declarations_and_the_rule_46_footer_are_printed(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        for declaration in mixed["declarations"]:
            assert declaration[:40] in body
        assert "Rule 46" in body
        assert "Authorised Signatory" in body


class TestTheCgstSgstSplit:
    def test_each_component_gets_its_own_rate_and_amount_column(self, mixed, tmp_path):
        out = render_invoice(mixed, tmp_path / "inv.pdf")
        body = flat(out)
        assert "CGST" in body and "SGST" in body
        assert "IGST" not in body, "an intra-state invoice must not show an IGST column"
        # half rates, per slab present on the bill
        for line in mixed["lines"]:
            assert half_rate_label(line["gst_rate"]) in body

    def test_the_half_rate_labels_are_exact(self):
        assert half_rate_label("0%") == "0%"
        assert half_rate_label("5%") == "2.5%"
        assert half_rate_label("12%") == "6%"
        assert half_rate_label("18%") == "9%"
        assert half_rate_label("28%") == "14%"
        assert half_rate_label("3%") == "1.5%"
        assert half_rate_label("0.25%") == "0.125%"

    def test_an_inter_state_bill_shows_igst_and_no_cgst_columns(self, tmp_path):
        payload = synthetic_invoice(4, treatment=TaxTreatment.INTER_STATE)
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "IGST" in body
        assert "Inter-state (IGST)" in body
        # "CGST Rules, 2017" appears in the statutory footer on every invoice,
        # so the check is against the columns and the totals block.
        columns_and_totals = body.replace("CGST Rules, 2017", "")
        assert "CGST" not in columns_and_totals and "SGST" not in columns_and_totals
        assert format_paise(payload["totals"]["igst_paise"]) in body


class TestTheHsnSummary:
    def test_every_hsn_row_is_printed_with_its_slab_and_figures(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        assert "HSN / SAC-wise tax summary" in body
        assert mixed["hsn_summary"], "the fixture must have HSN rows to be meaningful"
        for row in mixed["hsn_summary"]:
            assert row["hsn_code"] in body
            assert format_paise_plain(row["taxable_paise"]) in body
            assert format_paise_plain(row["tax_paise"]) in body

    def test_the_summary_is_grouped_by_slab_not_one_row_per_line(self, tmp_path):
        """Thirty lines over eight HSN codes must produce eight summary rows."""
        payload = synthetic_invoice(30)
        assert len(payload["lines"]) == 30
        assert len(payload["hsn_summary"]) == 8
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        for row in payload["hsn_summary"]:
            assert row["hsn_code"] in body

    def test_the_summary_total_row_comes_from_totals_not_from_re_adding(
            self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        totals = mixed["totals"]
        for key in ("taxable_paise", "cgst_paise", "sgst_paise", "tax_total_paise"):
            assert format_paise_plain(totals[key]) in body

    def test_the_payload_summary_reconciles_to_the_payload_totals(self, mixed):
        """Not a rendering assertion — an audit that the payload is self-consistent.

        If it ever failed, the invoice would print a summary table that did not
        add up to its own total, and the bug would be upstream in the tool.
        """
        totals = mixed["totals"]
        rows = mixed["hsn_summary"]
        assert sum(r["taxable_paise"] for r in rows) == totals["taxable_paise"]
        assert sum(r["cgst_paise"] for r in rows) == totals["cgst_paise"]
        assert sum(r["sgst_paise"] for r in rows) == totals["sgst_paise"]
        assert sum(r["tax_paise"] for r in rows) == totals["tax_total_paise"]


class TestTheArithmeticOnThePageIsThePayloads:
    """The renderer prints; it does not compute. Checked to the paisa."""

    @pytest.mark.parametrize("factory", [
        lambda: synthetic_invoice(30),
        lambda: exempt_invoice(),
        lambda: rounding_invoice(),
        lambda: synthetic_invoice(4, treatment=TaxTreatment.INTER_STATE),
    ])
    def test_every_line_figure_appears_exactly_as_the_payload_holds_it(
            self, factory, tmp_path):
        payload = factory()
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        for line in payload["lines"]:
            for key in ("unit_price_paise", "taxable_paise", "cgst_paise",
                        "sgst_paise", "igst_paise", "line_total_paise"):
                if key == "igst_paise" and not line[key]:
                    continue
                assert format_paise_plain(line[key]) in body, (key, line["name"])

    def test_the_plain_formatting_agrees_with_the_payloads_own_display_string(
            self, mixed):
        """The line table drops the ₹ for column density. Same digits, though —
        this pins that ``format_paise_plain`` and the payload's ``*_display``
        can never drift apart."""
        for line in mixed["lines"]:
            assert (format_paise_plain(line["line_total_paise"])
                    == line["line_total_display"].replace("₹", "").replace(",", ""))
            assert (format_paise_plain(line["unit_price_paise"])
                    == line["unit_price_display"].replace("₹", "").replace(",", ""))

    def test_the_totals_block_prints_every_payload_total(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        totals = mixed["totals"]
        for label, key in (("Taxable value", "taxable_paise"),
                           ("CGST", "cgst_paise"),
                           ("SGST", "sgst_paise"),
                           ("Total tax", "tax_total_paise"),
                           ("Grand total", "grand_total_paise"),
                           ("Amount payable", "payable_paise")):
            assert label in body
            assert format_paise(totals[key]) in body, (label, totals[key])
        assert totals["payable_display"] in body

    def test_no_figure_on_the_page_is_absent_from_the_payload(self, mixed, tmp_path):
        """The inverse check: every money-shaped token on the page traces back."""
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        allowed = set()
        for line in mixed["lines"]:
            for key in ("unit_price_paise", "taxable_paise", "cgst_paise",
                        "sgst_paise", "igst_paise", "line_total_paise",
                        "discount_paise"):
                allowed.add(format_paise_plain(line[key]))
        for row in mixed["hsn_summary"]:
            for key in ("taxable_paise", "cgst_paise", "sgst_paise", "igst_paise",
                        "tax_paise"):
                allowed.add(format_paise_plain(row[key]))
        for key, value in mixed["totals"].items():
            if key.endswith("_paise"):
                allowed.add(format_paise_plain(value))
                allowed.add(format_paise(value).replace("₹", ""))
        for pay in mixed["payments"]:
            allowed.add(format_paise_plain(pay["amount_paise"]))
            allowed.add(pay["amount_display"].replace("₹", ""))

        printed = set(re.findall(r"(?<![\d.])(\d{1,3}(?:,\d{2,3})*\.\d{2})(?![\d])",
                                 body))
        # the phone number and the Rule 46 reference are not money; both lack a
        # two-decimal tail, so the pattern above already excludes them.
        unexplained = {token for token in printed
                       if token not in allowed and token.replace(",", "") not in allowed}
        assert not unexplained, (
            f"figures on the page with no payload origin: {sorted(unexplained)}")


class TestRoundOff:
    def test_the_round_off_line_is_visible_and_signed(self, tmp_path):
        payload = rounding_invoice()
        assert payload["totals"]["round_off_paise"] != 0, "fixture must exercise it"
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "Round off" in body
        expected = format_paise(abs(payload["totals"]["round_off_paise"]))
        sign = "+" if payload["totals"]["round_off_paise"] > 0 else "-"
        assert f"{sign}{expected}" in body

    def test_a_zero_round_off_is_still_printed(self, mixed, tmp_path):
        """Silence cannot be told apart from an omission, so 0.00 is stated."""
        assert mixed["totals"]["round_off_paise"] == 0
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        assert "Round off" in body and "₹0.00" in body

    def test_payable_equals_grand_total_plus_round_off_in_the_payload(self, tmp_path):
        payload = rounding_invoice()
        totals = payload["totals"]
        assert (totals["payable_paise"]
                == totals["grand_total_paise"] + totals["round_off_paise"])
        assert totals["payable_paise"] % 100 == 0


class TestQuantitiesSpeakTheShopsLanguage:
    def test_a_packeted_good_is_never_described_in_kilograms(self, tmp_path):
        payload = synthetic_invoice(8)
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "6 packets (70 g each)" in body
        assert "1 packet (5 kg)" in body
        assert "420 g" not in body, "Maggi is sold in packets, not grams"

    def test_a_loose_good_keeps_its_own_unit(self, tmp_path):
        body = flat(render_invoice(synthetic_invoice(8), tmp_path / "inv.pdf"))
        assert "2 kg" in body and "5 kg" in body

    def test_the_quantity_column_is_the_payloads_string_verbatim(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        for line in mixed["lines"]:
            assert line["quantity_display"] in body


class TestTheAwkwardCases:
    def test_a_wholly_exempt_bill_renders_and_says_so(self, tmp_path):
        payload = exempt_invoice()
        assert payload["totals"]["tax_total_paise"] == 0
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "TAX INVOICE" in body
        assert "exempt or nil-rated" in body
        assert "bill of supply" in body, (
            "the correct document for a wholly exempt supply is flagged on its face")
        # the zero columns are printed, not blanked
        assert body.count("0.00") >= 6
        assert "₹0.00" in body

    def test_a_mixed_slab_bill_shows_every_slab_present(self, mixed, tmp_path):
        body = flat(render_invoice(mixed, tmp_path / "inv.pdf"))
        slabs = {line["gst_rate"] for line in mixed["lines"]}
        assert slabs == {"0%", "5%", "12%", "18%"}
        for slab in slabs:
            assert slab in body

    def test_a_long_product_name_wraps_rather_than_overflowing(self, tmp_path):
        payload = synthetic_invoice(3)
        assert payload["lines"][0]["name"] == LONG_NAME
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "Aashirvaad Select Sharbati" in body
        assert "Economy Family Pack" in body, "the tail of the name must survive"

    def test_thirty_lines_paginate_with_the_header_and_columns_repeating(
            self, tmp_path):
        out = render_invoice(synthetic_invoice(30), tmp_path / "inv.pdf")
        sheets = pages(out)
        assert len(sheets) >= 2
        for index, sheet in enumerate(sheets, start=1):
            assert "TAX INVOICE" in sheet, f"header missing on page {index}"
            assert "27XXXXX0000X1Z5" in sheet, f"GSTIN missing on page {index}"
            assert "INV/2026-27/00042" in sheet, f"serial missing on page {index}"
            assert f"Page {index} of {len(sheets)}" in sheet
        assert "Continued on the next page" in sheets[0]
        assert "Continued on the next page" not in sheets[-1]

    def test_a_line_table_that_spans_pages_repeats_its_column_titles(self, tmp_path):
        out = render_invoice(synthetic_invoice(70), tmp_path / "inv.pdf")
        sheets = pages(out)
        assert len(sheets) >= 2
        with_rows = [s for s in sheets if "Description of goods" in s]
        assert len(with_rows) >= 2, (
            "repeatRows must reprint the column titles on every page of the table")
        for sheet in with_rows:
            assert "Taxable" in sheet and "CGST" in sheet and "SGST" in sheet

    def test_a_voided_invoice_is_marked_and_still_prints(self, tmp_path):
        payload = synthetic_invoice(3)
        payload["invoice"]["status"] = "void"
        payload["invoice"]["void_reason"] = "customer returned the whole order"
        body = flat(render_invoice(payload, tmp_path / "inv.pdf"))
        assert "TAX INVOICE (VOID)" in body
        assert "VOIDED" in body
        assert "customer returned the whole order" in body
        assert payload["invoice"]["invoice_no"] in body, (
            "a voided serial stays accounted for")


class TestDeterminism:
    def test_the_same_payload_renders_byte_identical_output(self, tmp_path):
        payload = synthetic_invoice(12)
        first = render_invoice(payload, tmp_path / "a.pdf").read_bytes()
        second = render_invoice(payload, tmp_path / "b.pdf").read_bytes()
        assert first == second, (
            "a clock in the renderer would make the artifact sha256 meaningless")

    def test_two_different_payloads_do_not_render_the_same(self, tmp_path):
        a = render_invoice(synthetic_invoice(12), tmp_path / "a.pdf").read_bytes()
        b = render_invoice(synthetic_invoice(13), tmp_path / "b.pdf").read_bytes()
        assert a != b

    def test_no_renderer_module_imports_a_clock(self):
        """Checked on the AST, not on the text — a docstring may mention the rule."""
        import ast
        import inspect

        from kirana.artifacts import (
            deck_pptx,
            format,
            insights,
            invoice_pdf,
            theme,
            zipdet,
        )
        for module in (invoice_pdf, deck_pptx, insights, format, theme, zipdet):
            tree = ast.parse(inspect.getsource(module))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            assert not imported & {"datetime", "time", "random", "uuid", "sqlite3"}, (
                f"{module.__name__} imports something non-deterministic: "
                f"{sorted(imported & {'datetime', 'time', 'random', 'uuid', 'sqlite3'})}"
            )

    def test_regenerating_from_the_same_bill_gives_the_same_document(self, tmp_path):
        """Idempotency at the renderer's own level: the tool reuses the file, and
        even a forced regenerate produces the identical bytes."""
        payload = invoice_from_db(
            tmp_path, [{"sku_code": "MAGGI-70G", "quantity": "6"}])
        first = render_invoice(payload, tmp_path / "a.pdf").read_bytes()
        second = render_invoice(payload, tmp_path / "b.pdf").read_bytes()
        assert first == second


class TestTemplatesLiveInFiles:
    def test_the_branded_template_is_a_swap_not_a_code_path(self, mixed, tmp_path):
        plain = render_invoice(mixed, tmp_path / "plain.pdf", template="plain")
        branded = render_invoice(mixed, tmp_path / "branded.pdf", template="branded")
        assert plain.read_bytes() != branded.read_bytes(), "the skin must differ"
        # …and the statutory content must not
        assert flat(plain).replace("ORIGINAL FOR RECIPIENT", "") == \
            flat(branded).replace("ORIGINAL FOR RECIPIENT", "")

    def test_an_unknown_template_names_the_ones_that_exist(self, mixed, tmp_path):
        from kirana.artifacts.theme import TemplateNotFound
        with pytest.raises(TemplateNotFound) as exc:
            render_invoice(mixed, tmp_path / "x.pdf", template="chartreuse")
        assert "invoice" in str(exc.value)

    def test_the_column_widths_in_each_template_fill_the_page(self):
        from kirana.artifacts.theme import load_template
        for name in ("plain", "branded"):
            tpl = load_template(name)
            usable = 210.0 - 2 * tpl["page"]["margin_mm"]
            for treatment in ("intra_state", "inter_state"):
                columns = [c for c in tpl["line_columns"]
                           if c.get("treatment", treatment) == treatment]
                total = sum(c["width_mm"] for c in columns)
                assert abs(total - usable) < 0.01, (name, treatment, total)


class TestItRefusesRatherThanMisleads:
    def test_a_payload_of_the_wrong_version_is_refused(self, tmp_path):
        payload = synthetic_invoice(2)
        payload["payload_version"] = "invoice/2"
        with pytest.raises(InvoicePayloadError, match="invoice/1"):
            render_invoice(payload, tmp_path / "x.pdf")

    def test_an_invoice_with_no_lines_is_refused_not_printed_empty(self, tmp_path):
        payload = synthetic_invoice(2)
        payload["lines"] = []
        with pytest.raises(InvoicePayloadError, match="no lines"):
            render_invoice(payload, tmp_path / "x.pdf")

    def test_a_missing_total_is_named_rather_than_defaulted_to_zero(self, tmp_path):
        payload = synthetic_invoice(2)
        del payload["totals"]["round_off_paise"]
        with pytest.raises(InvoicePayloadError, match="round_off_paise"):
            render_invoice(payload, tmp_path / "x.pdf")

    def test_a_missing_line_field_is_named(self, tmp_path):
        payload = synthetic_invoice(2)
        del payload["lines"][0]["hsn_code"]
        with pytest.raises(InvoicePayloadError, match="hsn_code"):
            render_invoice(payload, tmp_path / "x.pdf")

    def test_a_money_field_that_is_not_an_integer_is_refused(self, tmp_path):
        """Floats do not reach a money column in the database; they must not
        reach the page either."""
        payload = synthetic_invoice(2)
        payload["lines"][0]["taxable_paise"] = 271.43
        with pytest.raises(InvoicePayloadError, match="integer paise"):
            render_invoice(payload, tmp_path / "x.pdf")

    def test_the_shop_block_cannot_be_missing(self, tmp_path):
        payload = synthetic_invoice(2)
        del payload["shop"]
        with pytest.raises(InvoicePayloadError, match="shop"):
            render_invoice(payload, tmp_path / "x.pdf")


class TestThePublicSeam:
    def test_render_invoice_pdf_is_the_entry_point_and_returns_the_path(
            self, mixed, tmp_path):
        out = render_invoice_pdf(mixed, tmp_path / "seam.pdf")
        assert out == tmp_path / "seam.pdf"
        assert out.exists() and out.stat().st_size > 5_000
        assert out.read_bytes().startswith(b"%PDF-")

    def test_the_tool_now_produces_a_real_file_end_to_end(self, tmp_path):
        """Through ``dispatch``: the same call the model makes."""
        import json

        from kirana.db import connect
        from kirana.migrate import migrate
        from kirana.seed import seed
        from kirana.tools import ToolContext, dispatch

        db_path = tmp_path / "e2e.db"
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
        call("add_bill_lines", bill_id=str(bill_id),
             lines=[{"sku_code": "MAGGI-70G", "quantity": "6"}])
        call("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])

        first = call("create_invoice_pdf", bill_id=str(bill_id))
        assert first["kind"] == "invoice_pdf"
        assert Path(first["path"]).exists()
        assert first["bytes"] > 5_000
        assert first["invoice_no"].startswith("INV/")

        # "send me that bill again" is a lookup, not a new document
        second = call("create_invoice_pdf", bill_id=str(bill_id))
        assert second["reused_existing"] is True
        assert second["sha256"] == first["sha256"]
        assert second["invoice_no"] == first["invoice_no"], (
            "regenerating must not burn a new invoice number")
        ctx.close()

    def test_a_forced_regenerate_cannot_corrupt_the_issued_document(self, tmp_path):
        """Determinism is what makes ``regenerate`` safe rather than frightening.

        ``create_invoice_pdf(regenerate='true')` currently refuses: it rewrites
        the file and then collides on ``artifacts.idempotency_key``, which is
        UNIQUE per invoice, so the transaction rolls back and the model gets a
        ``CONSTRAINT_VIOLATION``. That is an upstream defect in
        ``kirana.tools.documents`` — the refusal should be a named one, or the
        row should be replaced — and it is not fixed here because this change
        does not own the tool layer. **What this test pins is the part that
        matters:** the bytes on disk after the failed regenerate are identical
        to the bytes that were issued, because the renderer is deterministic. A
        clock-reading renderer would have left a different document behind under
        the same serial and the same recorded sha256.
        """
        import json

        from kirana.db import connect
        from kirana.migrate import migrate
        from kirana.seed import seed
        from kirana.tools import ToolContext, dispatch

        db_path = tmp_path / "regen.db"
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
            return json.loads(dispatch(ctx, tool, args).to_json())

        bill_id = call("open_bill")["data"]["bill"]["bill_id"]
        call("add_bill_lines", bill_id=str(bill_id),
             lines=[{"sku_code": "MAGGI-70G", "quantity": "6"}])
        call("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])
        first = call("create_invoice_pdf", bill_id=str(bill_id))["data"]
        issued = Path(first["path"]).read_bytes()

        forced = call("create_invoice_pdf", bill_id=str(bill_id), regenerate="true")
        assert not forced["ok"]
        assert forced["refusal"]["code"] == "CONSTRAINT_VIOLATION"
        assert Path(first["path"]).read_bytes() == issued, (
            "the document under this serial must not change on a rebuild")
        ctx.close()
