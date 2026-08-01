"""Units: parsing, canonicalisation to integer base units, loose vs packaged."""

from __future__ import annotations

from decimal import Decimal

import pytest

from kirana.units import (
    AmbiguousUnitError,
    Dimension,
    ProductUnitSpec,
    UnitError,
    UnitKind,
    canonical_unit_name,
    format_base,
    format_quantity,
    parse_quantity,
    resolve_quantity,
    to_base,
)

# Specs mirroring real seed rows.
SUGAR = ProductUnitSpec(Dimension.MASS, True, None, "kg", 1000, "Sugar (loose)")
RICE = ProductUnitSpec(Dimension.MASS, True, None, "kg", 1000, "Sona Masoori Rice (loose)")
ATTA_5KG = ProductUnitSpec(Dimension.MASS, False, 5000, "packet", 5000,
                           "Aashirvaad Whole Wheat Atta 5kg")
SALT_1KG = ProductUnitSpec(Dimension.MASS, False, 1000, "packet", 1000, "Tata Salt 1kg")
MAGGI = ProductUnitSpec(Dimension.MASS, False, 70, "packet", 70, "Maggi 70g")
OIL_1L = ProductUnitSpec(Dimension.VOLUME, False, 1000, "pouch", 1000, "Fortune Sunflower Oil 1L")
MILK_500 = ProductUnitSpec(Dimension.VOLUME, False, 500, "pouch", 500, "Amul Taaza 500ml")
EGGS = ProductUnitSpec(Dimension.COUNT, False, 12, "dozen", 12, "Farm Fresh Eggs")
SOAP = ProductUnitSpec(Dimension.COUNT, False, 1, "bar", 1, "Lifebuoy Soap")


class TestParsing:
    @pytest.mark.parametrize(
        "text,value,unit",
        [
            ("2kg", Decimal(2), "kg"),
            ("2 kg", Decimal(2), "kg"),
            ("2 KG", Decimal(2), "kg"),
            ("2kgs", Decimal(2), "kg"),
            ("500g", Decimal(500), "g"),
            ("500 gm", Decimal(500), "g"),
            ("1.5 litre", Decimal("1.5"), "l"),
            ("250ml", Decimal(250), "ml"),
            ("1 ltr", Decimal(1), "l"),
            ("4 packets", Decimal(4), "packet"),
            ("1 pkt", Decimal(1), "packet"),
            ("2 pouches", Decimal(2), "packet"),
            ("1 dozen", Decimal(1), "dozen"),
            ("3 pcs", Decimal(3), "pc"),
            ("half kg", Decimal("0.5"), "kg"),
            ("pav kg", Decimal("0.25"), "kg"),
            ("1/2 kg", Decimal("0.5"), "kg"),
        ],
    )
    def test_parse(self, text, value, unit):
        parsed = parse_quantity(text)
        assert parsed.value == value
        assert parsed.unit is not None and parsed.unit.canonical == unit

    def test_bare_number_has_no_unit(self):
        parsed = parse_quantity("4")
        assert parsed.unit is None
        assert parsed.kind is UnitKind.BARE

    @pytest.mark.parametrize("text", ["", "   ", "kg", "-2kg", "0 kg", "2 furlongs", "abc"])
    def test_rejects_nonsense(self, text):
        with pytest.raises(UnitError):
            parse_quantity(text)

    def test_canonical_unit_name(self):
        assert canonical_unit_name("kilograms") == "kg"
        assert canonical_unit_name("LITRES") == "l"
        assert canonical_unit_name("furlong") is None


class TestLooseResolution:
    def test_two_kg_sugar_is_two_thousand_grams(self):
        r = resolve_quantity("2kg", SUGAR)
        assert r.qty_base == 2000
        assert r.dimension is Dimension.MASS
        assert r.packs is None

    def test_five_hundred_g_sugar_resolves_to_the_same_pool(self):
        assert resolve_quantity("500g", SUGAR).qty_base == 500
        assert resolve_quantity("0.5kg", SUGAR).qty_base == 500
        assert resolve_quantity("half kg", SUGAR).qty_base == 500

    def test_bare_number_on_a_loose_item_means_the_display_unit(self):
        # "2 sugar" from a shopkeeper means 2 kg, because sugar is priced per kg
        assert resolve_quantity("2", SUGAR).qty_base == 2000

    def test_sub_gram_quantity_is_refused_not_rounded(self):
        with pytest.raises(UnitError, match="whole base unit"):
            resolve_quantity("0.0005 kg", SUGAR)   # 0.5 g

    def test_volume_unit_on_a_mass_item_is_refused(self):
        with pytest.raises(UnitError, match="mass"):
            resolve_quantity("2 litre", SUGAR)

    def test_piece_unit_on_a_loose_weight_item_is_refused(self):
        with pytest.raises(UnitError, match="sold by weight"):
            resolve_quantity("3 pieces", RICE)

    def test_packet_on_a_loose_item_is_refused_with_a_useful_message(self):
        with pytest.raises(UnitError, match="loose"):
            resolve_quantity("2 packets", SUGAR)


class TestPackagedResolution:
    def test_bare_number_means_packs(self):
        assert resolve_quantity("4", MAGGI).qty_base == 280
        assert resolve_quantity("4", MAGGI).packs == 4

    def test_packet_unit_means_packs(self):
        r = resolve_quantity("2 packets", ATTA_5KG)
        assert r.qty_base == 10000
        assert r.packs == 2

    def test_exact_multiple_of_pack_size_is_accepted(self):
        """'2kg Tata Salt' against 1kg packs is genuinely 2 packs. Accept it."""
        r = resolve_quantity("2kg", SALT_1KG)
        assert r.qty_base == 2000
        assert r.packs == 2

    def test_non_multiple_of_pack_size_is_refused_naming_the_pack(self):
        with pytest.raises(UnitError, match="5 kg packs"):
            resolve_quantity("1.5kg", ATTA_5KG)

    def test_less_than_one_pack_is_refused(self):
        with pytest.raises(UnitError):
            resolve_quantity("2kg", ATTA_5KG)     # 2000 g, pack is 5000 g

    def test_volume_packs(self):
        assert resolve_quantity("2 litre", OIL_1L).packs == 2
        assert resolve_quantity("1.5 litre", MILK_500).packs == 3
        with pytest.raises(UnitError):
            resolve_quantity("1.2 litre", MILK_500)

    def test_dozen_resolves_through_pieces(self):
        r = resolve_quantity("1 dozen", EGGS)
        assert r.qty_base == 12
        assert r.packs == 1
        assert resolve_quantity("2 dozen", EGGS).qty_base == 24

    def test_pieces_on_a_dozen_pack_must_divide_evenly(self):
        assert resolve_quantity("24 pc", EGGS).packs == 2
        with pytest.raises(UnitError, match="12 pc packs"):
            resolve_quantity("6 pc", EGGS)

    def test_individually_packed_count_item(self):
        assert resolve_quantity("3", SOAP).qty_base == 3
        assert resolve_quantity("3 pcs", SOAP).qty_base == 3
        assert resolve_quantity("1 dozen", SOAP).qty_base == 12

    def test_mass_unit_on_a_count_item_is_refused(self):
        with pytest.raises(UnitError):
            resolve_quantity("2kg", EGGS)


class TestSpecValidation:
    def test_loose_with_a_pack_size_is_invalid(self):
        with pytest.raises(ValueError):
            ProductUnitSpec(Dimension.MASS, True, 1000, "kg", 1000, "bad")

    def test_packaged_without_a_pack_size_is_invalid(self):
        with pytest.raises(ValueError):
            ProductUnitSpec(Dimension.MASS, False, None, "packet", 1000, "bad")

    def test_base_unit_follows_the_dimension(self):
        assert SUGAR.base_unit == "g"
        assert OIL_1L.base_unit == "ml"
        assert EGGS.base_unit == "pc"


class TestFormatting:
    @pytest.mark.parametrize(
        "qty,dim,text",
        [
            (2000, Dimension.MASS, "2 kg"),
            (500, Dimension.MASS, "500 g"),
            (1500, Dimension.MASS, "1.5 kg"),
            (1250, Dimension.MASS, "1.25 kg"),
            (1000, Dimension.VOLUME, "1 l"),
            (250, Dimension.VOLUME, "250 ml"),
            (12, Dimension.COUNT, "12 pc"),
        ],
    )
    def test_format_base(self, qty, dim, text):
        assert format_base(qty, dim) == text

    def test_packaged_display_always_shows_the_pack_size(self):
        # "2 atta" is exactly the ambiguity that causes wrong bills
        assert format_quantity(10000, ATTA_5KG) == "2 packets (5 kg each)"
        assert format_quantity(5000, ATTA_5KG) == "1 packet (5 kg)"
        assert format_quantity(420, MAGGI) == "6 packets (70 g each)"

    def test_loose_display(self):
        assert format_quantity(2000, SUGAR) == "2 kg"
        assert format_quantity(750, SUGAR) == "750 g"

    def test_resolved_quantity_carries_its_display(self):
        assert resolve_quantity("6", MAGGI).display == "6 packets (70 g each)"
        assert resolve_quantity("2kg", SUGAR).display == "2 kg"


class TestToBase:
    def test_direct_conversion(self):
        assert to_base(2, "kg", Dimension.MASS) == 2000
        assert to_base("1.5", "litre", Dimension.VOLUME) == 1500
        assert to_base(1, "dozen", Dimension.COUNT) == 12

    def test_packet_has_no_meaning_without_a_product(self):
        with pytest.raises(UnitError, match="pack size"):
            to_base(2, "packet", Dimension.MASS)

    def test_dimension_mismatch(self):
        with pytest.raises(UnitError):
            to_base(2, "kg", Dimension.VOLUME)


class TestAmbiguityIsSurfacedNotGuessed:
    def test_bare_number_on_a_loose_item_with_an_unusable_display_unit(self):
        weird = ProductUnitSpec(Dimension.MASS, True, None, "bunch", 1000, "Coriander")
        with pytest.raises(AmbiguousUnitError, match="how much"):
            resolve_quantity("2", weird)

    def test_ambiguous_error_is_a_unit_error(self):
        assert issubclass(AmbiguousUnitError, UnitError)
