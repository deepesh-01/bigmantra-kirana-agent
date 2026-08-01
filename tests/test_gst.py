"""GST engine: MRP back-computation, per-line rounding, CGST/SGST split, round-off.

The numbers in here were worked by hand from the tariff, not copied out of the
implementation. If the implementation changes, these should fail.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from kirana.gst import (
    GST_SLABS_BP,
    BillTax,
    TaxLineInput,
    TaxTreatment,
    bp_to_percent_str,
    compute_bill,
    compute_line,
    treatment_for,
)

SRC = Path(__file__).resolve().parents[1] / "src"

INTRA = TaxTreatment.INTRA_STATE
INTER = TaxTreatment.INTER_STATE


def line(**kw) -> TaxLineInput:
    base = dict(
        qty_base=1,
        unit_price_paise=10000,
        price_basis_base_qty=1,
        gst_rate_bp=1800,
        price_is_tax_inclusive=True,
    )
    base.update(kw)
    return TaxLineInput(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The MRP trap
# ---------------------------------------------------------------------------


class TestMrpIsTaxInclusive:
    def test_amul_butter_worked_by_hand(self):
        """Amul Butter 100g, MRP ₹62, HSN 0405, 12%.

        Wrong answer (adding tax on top):  62.00 + 7.44 = 69.44
        Right answer (MRP includes tax):   62.00 / 1.12 = 55.357... -> 55.36 taxable
                                           tax = 62.00 - 55.36 = 6.64
        """
        r = compute_line(
            line(qty_base=100, unit_price_paise=6200, price_basis_base_qty=100,
                 gst_rate_bp=1200),
            INTRA,
        )
        assert r.gross_paise == 6200
        assert r.taxable_paise == 5536       # 6200 * 10000 / 11200 = 5535.71 -> 5536
        assert r.cgst_paise + r.sgst_paise == 664
        assert r.cgst_paise == 332 and r.sgst_paise == 332
        # the customer pays exactly the printed MRP
        assert r.line_total_paise == 6200

    def test_exclusive_pricing_adds_tax_on_top(self):
        r = compute_line(line(unit_price_paise=6200, gst_rate_bp=1200,
                              price_is_tax_inclusive=False), INTRA)
        assert r.taxable_paise == 6200
        assert r.cgst_paise + r.sgst_paise == 744
        assert r.line_total_paise == 6944

    def test_inclusive_and_exclusive_differ_by_the_slab(self):
        incl = compute_line(line(unit_price_paise=10000, gst_rate_bp=1800), INTRA)
        excl = compute_line(line(unit_price_paise=10000, gst_rate_bp=1800,
                                 price_is_tax_inclusive=False), INTRA)
        assert incl.line_total_paise == 10000
        assert excl.line_total_paise == 11800
        assert incl.taxable_paise == 8475   # 10000/1.18 = 8474.57 -> 8475

    def test_taxable_plus_tax_always_equals_gross_for_inclusive(self):
        """The invariant that makes 'the customer pays the MRP' true.

        Brute force across every price from ₹0.01 to ₹100.00 and every slab.
        """
        for rate in sorted(GST_SLABS_BP):
            for paise in range(1, 10001):
                r = compute_line(
                    line(unit_price_paise=paise, gst_rate_bp=rate), INTRA
                )
                assert r.taxable_paise + r.tax_paise == paise, (rate, paise)

    def test_zero_slab_is_a_no_op_either_direction(self):
        for inclusive in (True, False):
            r = compute_line(line(unit_price_paise=6200, gst_rate_bp=0,
                                  price_is_tax_inclusive=inclusive), INTRA)
            assert r.taxable_paise == 6200
            assert r.tax_paise == 0


# ---------------------------------------------------------------------------
# Per-line rounding, then sum. Never the other way round.
# ---------------------------------------------------------------------------


class TestLineValueRounding:
    def test_loose_sugar_two_kg(self):
        """2 kg loose sugar at ₹48/kg, HSN 1701, 5% inclusive."""
        r = compute_line(
            line(qty_base=2000, unit_price_paise=4800, price_basis_base_qty=1000,
                 gst_rate_bp=500),
            INTRA,
        )
        assert r.line_value_paise == 9600
        assert r.taxable_paise == 9143      # 9600*10000/10500 = 9142.857 -> 9143
        assert r.tax_paise == 457
        assert r.cgst_paise == 229 and r.sgst_paise == 228  # odd paisa to CGST

    def test_fractional_loose_quantity_rounds_once_at_the_line(self):
        """250 g of toor dal at ₹168/kg = ₹42.00 exactly."""
        r = compute_line(
            line(qty_base=250, unit_price_paise=16800, price_basis_base_qty=1000,
                 gst_rate_bp=0),
            INTRA,
        )
        assert r.line_value_paise == 4200

    def test_line_value_rounds_half_up(self):
        """333 g at ₹62/kg = 20.646 -> ₹20.65 (2065 paise)."""
        r = compute_line(
            line(qty_base=333, unit_price_paise=6200, price_basis_base_qty=1000,
                 gst_rate_bp=0),
            INTRA,
        )
        assert r.line_value_paise == 2065

    def test_packaged_multiple(self):
        """6 Maggi 70g at ₹14 each = ₹84, 12% inclusive."""
        r = compute_line(
            line(qty_base=420, unit_price_paise=1400, price_basis_base_qty=70,
                 gst_rate_bp=1200),
            INTRA,
        )
        assert r.line_value_paise == 8400
        assert r.taxable_paise == 7500      # 8400/1.12 = 7500 exactly
        assert r.tax_paise == 900
        assert r.cgst_paise == 450 and r.sgst_paise == 450


class TestOddPaisaSplit:
    def test_odd_tax_gives_the_extra_paisa_to_cgst(self):
        r = compute_line(
            line(qty_base=2000, unit_price_paise=4800, price_basis_base_qty=1000,
                 gst_rate_bp=500),
            INTRA,
        )
        assert r.tax_paise % 2 == 1
        assert r.cgst_paise - r.sgst_paise == 1

    def test_components_always_readd_to_the_tax(self):
        for paise in range(1, 3000):
            for rate in (500, 1200, 1800, 2800):
                r = compute_line(line(unit_price_paise=paise, gst_rate_bp=rate), INTRA)
                assert r.cgst_paise + r.sgst_paise == r.tax_paise
                assert abs(r.cgst_paise - r.sgst_paise) <= 1


# ---------------------------------------------------------------------------
# Intra vs inter state
# ---------------------------------------------------------------------------


class TestTreatment:
    def test_same_state_is_cgst_sgst(self):
        assert treatment_for("27", "27") is INTRA

    def test_different_state_is_igst(self):
        assert treatment_for("27", "29") is INTER

    def test_igst_carries_the_whole_slab(self):
        r = compute_line(line(unit_price_paise=6200, gst_rate_bp=1200), INTER)
        assert r.cgst_paise == 0 and r.sgst_paise == 0
        assert r.igst_paise == 664
        assert r.taxable_paise + r.igst_paise == 6200

    def test_the_two_treatments_collect_identical_tax(self):
        """CGST+SGST and IGST must never differ - only the destination differs."""
        for paise in range(1, 2000):
            a = compute_line(line(unit_price_paise=paise, gst_rate_bp=1800), INTRA)
            b = compute_line(line(unit_price_paise=paise, gst_rate_bp=1800), INTER)
            assert a.tax_paise == b.tax_paise
            assert a.taxable_paise == b.taxable_paise

    def test_missing_state_code_is_an_error_not_a_guess(self):
        with pytest.raises(ValueError):
            treatment_for("27", "")


# ---------------------------------------------------------------------------
# Whole-bill totals and the round-off line
# ---------------------------------------------------------------------------


class TestBillTotals:
    def brief_cart(self) -> list[TaxLineInput]:
        """'make a bill: 2kg sugar, 1 Aashirvaad atta 5kg, 6 Maggi' - the brief's example."""
        return [
            TaxLineInput(2000, 4800, 1000, 500, True, 0, "1701", "Sugar (loose)", 1),
            TaxLineInput(5000, 28500, 5000, 500, True, 0, "1101", "Aashirvaad Atta 5kg", 2),
            TaxLineInput(420, 1400, 70, 1200, True, 0, "1902", "Maggi 70g", 3),
        ]

    def test_worked_end_to_end(self):
        bill = compute_bill(self.brief_cart(), INTRA)
        # gross = 96.00 + 285.00 + 84.00 = 465.00
        assert bill.grand_total_paise == 46500
        assert bill.total_taxable_paise == 9143 + 27143 + 7500
        assert bill.total_cgst_paise + bill.total_sgst_paise == 457 + 1357 + 900
        assert bill.round_off_paise == 0
        assert bill.total_payable_paise == 46500
        bill.assert_reconciles()

    def test_totals_are_sums_of_rounded_lines_not_a_re_rounding(self):
        bill = compute_bill(self.brief_cart(), INTRA)
        assert bill.total_taxable_paise == sum(x.taxable_paise for x in bill.lines)
        assert bill.total_cgst_paise == sum(x.cgst_paise for x in bill.lines)

    def test_round_off_line_appears_and_reconciles(self):
        """A cart whose gross is not a whole rupee must carry a round-off line."""
        lines = [
            TaxLineInput(333, 6200, 1000, 0, True, 0, "1006", "Rice loose", 1),   # ₹20.65
            TaxLineInput(100, 6200, 100, 1200, True, 0, "0405", "Butter 100g", 2),  # ₹62.00
        ]
        bill = compute_bill(lines, INTRA)
        assert bill.grand_total_paise == 2065 + 6200        # 8265 = ₹82.65
        assert bill.round_off_paise == 35                    # -> ₹83.00
        assert bill.total_payable_paise == 8300
        bill.assert_reconciles()

    def test_round_off_down(self):
        lines = [TaxLineInput(1, 8240, 1, 0, True, 0, "1006", "x", 1)]  # ₹82.40
        bill = compute_bill(lines, INTRA)
        assert bill.round_off_paise == -40
        assert bill.total_payable_paise == 8200

    def test_exact_half_rupee_rounds_up(self):
        lines = [TaxLineInput(1, 8250, 1, 0, True, 0, "1006", "x", 1)]  # ₹82.50
        bill = compute_bill(lines, INTRA)
        assert bill.round_off_paise == 50
        assert bill.total_payable_paise == 8300

    def test_payable_is_always_a_whole_rupee(self):
        for paise in range(1, 2000):
            bill = compute_bill(
                [TaxLineInput(1, paise, 1, 1800, True, 0, "1905", "x", 1)], INTRA
            )
            assert bill.total_payable_paise % 100 == 0
            bill.assert_reconciles()

    def test_round_off_can_be_disabled_for_a_paisa_exact_document(self):
        lines = [TaxLineInput(333, 6200, 1000, 0, True, 0, "1006", "Rice", 1)]
        bill = compute_bill(lines, INTRA, round_to_rupee=False)
        assert bill.round_off_paise == 0
        assert bill.total_payable_paise == 2065

    def test_zero_rated_bill(self):
        """5 kg loose rice + 2 Tata Salt: an entirely 0% kirana bill is normal."""
        lines = [
            TaxLineInput(5000, 6200, 1000, 0, True, 0, "1006", "Rice loose", 1),
            TaxLineInput(2000, 2800, 1000, 0, True, 0, "2501", "Tata Salt 1kg", 2),
        ]
        bill = compute_bill(lines, INTRA)
        assert bill.total_tax_paise == 0
        assert bill.total_payable_paise == 36600
        bill.assert_reconciles()


class TestSlabSummary:
    def test_groups_by_hsn_and_rate(self):
        lines = [
            TaxLineInput(2000, 4800, 1000, 500, True, 0, "1701", "Sugar", 1),
            TaxLineInput(5000, 28500, 5000, 500, True, 0, "1101", "Aashirvaad", 2),
            TaxLineInput(2000, 4200, 1000, 0, True, 0, "1101", "Loose atta", 3),
            TaxLineInput(420, 1400, 70, 1200, True, 0, "1902", "Maggi", 4),
        ]
        bill = compute_bill(lines, INTRA)
        keys = [(s.hsn_code, s.gst_rate_bp) for s in bill.slab_summary]
        # same HSN 1101 at two different slabs must stay two rows
        assert ("1101", 0) in keys and ("1101", 500) in keys
        assert len(keys) == 4
        assert sum(s.taxable_paise for s in bill.slab_summary) == bill.total_taxable_paise
        bill.assert_reconciles()

    def test_sorted_by_rate_then_hsn(self):
        lines = [
            TaxLineInput(1, 1000, 1, 1800, True, 0, "3401", "Soap", 1),
            TaxLineInput(1, 1000, 1, 0, True, 0, "1006", "Rice", 2),
            TaxLineInput(1, 1000, 1, 500, True, 0, "1701", "Sugar", 3),
        ]
        bill = compute_bill(lines, INTRA)
        assert [s.gst_rate_bp for s in bill.slab_summary] == [0, 500, 1800]


class TestDiscounts:
    def test_discount_reduces_taxable_value(self):
        """s.15(3) CGST Act: a discount shown on the invoice reduces the value."""
        full = compute_line(line(unit_price_paise=10000, gst_rate_bp=1800), INTRA)
        cut = compute_line(
            line(unit_price_paise=10000, gst_rate_bp=1800, discount_paise=1000), INTRA
        )
        assert cut.gross_paise == 9000
        assert cut.taxable_paise < full.taxable_paise
        assert cut.taxable_paise + cut.tax_paise == 9000

    def test_discount_cannot_exceed_the_line(self):
        with pytest.raises(ValueError):
            compute_line(line(unit_price_paise=1000, discount_paise=2000), INTRA)


class TestInputValidation:
    def test_rejects_a_rate_that_is_not_a_slab(self):
        with pytest.raises(ValueError, match="not a GST slab"):
            TaxLineInput(1, 100, 1, 700)      # 7% does not exist

    def test_rejects_float_money(self):
        with pytest.raises(TypeError):
            TaxLineInput(1, 100.5, 1, 500)    # type: ignore[arg-type]

    def test_rejects_zero_quantity(self):
        with pytest.raises(ValueError):
            TaxLineInput(0, 100, 1, 500)

    def test_rejects_negative_discount(self):
        with pytest.raises(ValueError):
            TaxLineInput(1, 100, 1, 500, discount_paise=-1)

    @pytest.mark.parametrize("bp,text", [(0, "0%"), (500, "5%"), (250, "2.5%"),
                                         (1200, "12%"), (2800, "28%")])
    def test_percent_rendering(self, bp, text):
        assert bp_to_percent_str(bp) == text


# ---------------------------------------------------------------------------
# Reconciliation must be a real check, not an assertion
# ---------------------------------------------------------------------------


class TestReconciliationIsEnforced:
    """`assert` statements vanish under `python -O`. A tax engine's only runtime
    correctness check must not depend on an interpreter flag."""

    def _garbage(self) -> BillTax:
        good = compute_bill(
            [TaxLineInput(280, 1400, 70, 1200, True, 0, "1902", "Maggi", 1)], INTRA)
        return replace(good, total_cgst_paise=good.total_cgst_paise + 500)

    def test_a_bad_bill_raises_value_error_not_assertion_error(self):
        with pytest.raises(ValueError, match="does not reconcile"):
            self._garbage().assert_reconciles()

    def test_it_still_raises_with_assertions_disabled(self):
        """Run the same check in a subprocess started with -O."""
        source = (
            f"import sys; sys.path.insert(0, {str(SRC)!r})\n"
            "from dataclasses import replace\n"
            "from kirana.gst import TaxLineInput, TaxTreatment, compute_bill\n"
            "good = compute_bill([TaxLineInput(280,1400,70,1200,True,0,'1902','Maggi',1)],"
            " TaxTreatment.INTRA_STATE)\n"
            "bad = replace(good, total_cgst_paise=good.total_cgst_paise + 500)\n"
            "assert False, 'assertions are enabled — this subprocess is not running -O'\n"
        )
        # prove -O really is in effect: the bare `assert False` above must NOT fire
        run = subprocess.run([sys.executable, "-O", "-c", source],
                             capture_output=True, text=True, check=False)
        assert run.returncode == 0, run.stderr

        checked = source.replace(
            "assert False, 'assertions are enabled — this subprocess is not running -O'\n",
            "try:\n"
            "    bad.assert_reconciles()\n"
            "except ValueError as exc:\n"
            "    print('RAISED', exc)\n"
            "else:\n"
            "    print('ACCEPTED')\n",
        )
        run = subprocess.run([sys.executable, "-O", "-c", checked],
                             capture_output=True, text=True, check=False)
        assert run.returncode == 0, run.stderr
        assert run.stdout.startswith("RAISED"), run.stdout

    def test_a_paisa_exact_document_is_still_checked(self):
        """`round_to_rupee=False` used to skip the whole check and return a total
        that the `bills` CHECK then rejected with an unrelated message."""
        bill = compute_bill(
            [TaxLineInput(333, 6200, 1000, 0, True, 0, "1006", "Rice", 1)],
            INTRA, round_to_rupee=False)
        bill.assert_reconciles(require_whole_rupee=False)
        assert bill.total_payable_paise % 100 != 0
        with pytest.raises(ValueError, match="not a whole rupee"):
            bill.assert_reconciles()

    def test_a_bad_line_raises_too(self):
        good = compute_line(
            TaxLineInput(280, 1400, 70, 1200, True, 0, "1902", "Maggi", 1), INTRA)
        with pytest.raises(ValueError, match="must total exactly the price quoted"):
            replace(good, cgst_paise=good.cgst_paise + 1).assert_reconciles()


class TestSlabSet:
    def test_the_slab_set_is_one_regime_not_a_union_of_two(self):
        """40% is post-22-Sep-2025; 28% is pre. They never coexisted, and the seed
        follows the pre-reform regime (DECISIONS.md D10), so 40% is not storable."""
        assert 4000 not in GST_SLABS_BP
        assert sorted(GST_SLABS_BP) == [0, 25, 300, 500, 1200, 1800, 2800]
        with pytest.raises(ValueError, match="not a GST slab"):
            TaxLineInput(1, 100, 1, 4000)
