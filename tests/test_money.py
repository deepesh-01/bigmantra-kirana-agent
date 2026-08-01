"""Money: integer paise, Indian formatting, owner-typed parsing."""

from __future__ import annotations

import pytest

from kirana.money import (
    AmountParseError,
    amount_in_words,
    div_round_half_up,
    format_paise,
    format_paise_plain,
    indian_group,
    parse_amount,
    round_off_component,
    round_to_nearest_rupee,
    rupees,
)


class TestRounding:
    @pytest.mark.parametrize(
        "num,den,expected",
        [
            (0, 10, 0),
            (4, 10, 0),
            (5, 10, 1),      # exact half rounds up
            (6, 10, 1),
            (14, 10, 1),
            (15, 10, 2),     # 1.5 -> 2, not banker's 2 by luck
            (25, 10, 3),     # 2.5 -> 3, where banker's would give 2
            (35, 10, 4),     # 3.5 -> 4, banker's would also give 4
            (-5, 10, -1),    # halves go away from zero
            (-15, 10, -2),
            (-4, 10, 0),
            (1, 3, 0),
            (2, 3, 1),
        ],
    )
    def test_half_up(self, num, den, expected):
        assert div_round_half_up(num, den) == expected

    def test_never_banker_s_rounding(self):
        # the whole point: 2.5 and 3.5 both round up, they do not alternate
        assert div_round_half_up(25, 10) == 3
        assert div_round_half_up(35, 10) == 4

    def test_rejects_floats(self):
        with pytest.raises(TypeError):
            div_round_half_up(5.0, 10)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            format_paise(12.5)  # type: ignore[arg-type]

    def test_rejects_zero_denominator(self):
        with pytest.raises(ValueError):
            div_round_half_up(1, 0)


class TestRupeeRoundOff:
    @pytest.mark.parametrize(
        "paise,rounded,round_off",
        [
            (12300, 12300, 0),
            (12301, 12300, -1),
            (12349, 12300, -49),
            (12350, 12400, 50),    # exactly 50 paise rounds UP
            (12351, 12400, 49),
            (12399, 12400, 1),
            (46500, 46500, 0),
        ],
    )
    def test_round_off(self, paise, rounded, round_off):
        assert round_to_nearest_rupee(paise) == rounded
        assert round_off_component(paise) == round_off
        assert paise + round_off == rounded

    def test_round_off_always_within_invoice_check_constraint(self):
        # bills.round_off_paise CHECK (round_off_paise BETWEEN -49 AND 50)
        for paise in range(0, 1000):
            assert -49 <= round_off_component(paise) <= 50


class TestFormatting:
    @pytest.mark.parametrize(
        "digits,grouped",
        [
            ("1", "1"),
            ("999", "999"),
            ("1000", "1,000"),
            ("12345", "12,345"),
            ("123456", "1,23,456"),
            ("1234567", "12,34,567"),
            ("12345678", "1,23,45,678"),
            ("1234567890", "1,23,45,67,890"),
        ],
    )
    def test_indian_grouping(self, digits, grouped):
        assert indian_group(digits) == grouped

    @pytest.mark.parametrize(
        "paise,text",
        [
            (123450, "₹1,234.50"),
            (0, "₹0.00"),
            (5, "₹0.05"),
            (50, "₹0.50"),
            (100, "₹1.00"),
            (-50000, "-₹500.00"),
            (10000000, "₹1,00,000.00"),
        ],
    )
    def test_format(self, paise, text):
        assert format_paise(paise) == text

    def test_plain_for_pdf_columns(self):
        assert format_paise_plain(123450) == "1234.50"
        assert format_paise_plain(5) == "0.05"

    def test_no_symbol(self):
        assert format_paise(123450, symbol=False) == "1,234.50"


class TestParsing:
    @pytest.mark.parametrize(
        "text,paise",
        [
            ("500", 50000),
            ("₹500", 50000),
            ("Rs 500", 50000),
            ("rs.500", 50000),
            ("RS. 500", 50000),
            ("INR 500", 50000),
            ("1,234.50", 123450),
            ("₹1,234.50", 123450),
            ("0.05", 5),
            ("12.5", 1250),
            ("1.5k", 150000),
            ("2k", 200000),
            ("2 lakh", 20000000),        # 2,00,000 rupees
            ("1 crore", 1000000000),     # 1,00,00,000 rupees
            ("-300", -30000),
            ("500/-", 50000),
            ("500 rupees", 50000),
        ],
    )
    def test_parse(self, text, paise):
        assert parse_amount(text) == paise

    @pytest.mark.parametrize("text", ["", "abc", "₹", "12.345", "5 kg", "1.5x", "--5"])
    def test_rejects_nonsense(self, text):
        with pytest.raises(AmountParseError):
            parse_amount(text)

    def test_rejects_sub_paisa_precision_rather_than_rounding(self):
        # a money parser that silently rounds 12.345 -> 12.35 is a bug factory
        with pytest.raises(AmountParseError, match="two decimal places"):
            parse_amount("12.345")

    def test_round_trip(self):
        for paise in (0, 1, 99, 100, 12345, 999999, 100000000):
            assert parse_amount(format_paise(paise, symbol=False)) == paise

    def test_rupees_helper(self):
        assert rupees(285) == 28500
        assert rupees("28.50") == 2850


class TestAmountInWords:
    @pytest.mark.parametrize(
        "paise,words",
        [
            (0, "Rupees Zero Only"),
            (100, "Rupees One Only"),
            (28800, "Rupees Two Hundred Eighty Eight Only"),
            (46500, "Rupees Four Hundred Sixty Five Only"),
            (123450, "Rupees One Thousand Two Hundred Thirty Four and Fifty Paise Only"),
            (1500000, "Rupees Fifteen Thousand Only"),
            (10000000, "Rupees One Lakh Only"),
            (1000000000, "Rupees One Crore Only"),
            (-50000, "Minus Rupees Five Hundred Only"),
        ],
    )
    def test_words(self, paise, words):
        assert amount_in_words(paise) == words

    def test_uses_indian_numbering_not_western(self):
        # 10,00,000 rupees is "Ten Lakh", never "One Million"
        assert "Lakh" in amount_in_words(100_000 * 100)
        assert "Million" not in amount_in_words(100_000 * 100)
