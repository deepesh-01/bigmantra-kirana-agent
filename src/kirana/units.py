"""Unit parsing and canonicalisation for a kirana catalogue.

A unit is a *modelling problem*, not a string on a product row. "2kg sugar" and
"500g sugar" have to resolve to the same stock pool; "4 Maggi" and "1 dozen eggs"
have to resolve to counts; and "1.5kg Aashirvaad Atta 5kg" has to be *refused*
rather than silently turned into 0.3 of a packet.

Canonical base units
--------------------
Every product declares a **dimension** and is stocked in the integer base unit
for that dimension:

    mass    -> gram (g)
    volume  -> millilitre (ml)
    count   -> piece (pc)

**Stock for loose items is held in grams, not kilograms.** Reasons, in order of
weight:

1. Integers only. The project rule is no floats in money; the same argument
   applies to stock. If loose stock were held in kg it would have to be a float
   or a scaled decimal to express 250 g, and a float stock column drifts exactly
   the way a float money column does. Grams make every quantity an int.
2. Resolution matches the shop. A kirana counter scale resolves to 1 g at best
   (most read in 5 g steps). Grams are finer than any quantity the owner can
   actually weigh out, so no legitimate sale is unrepresentable.
3. Range is a non-issue. SQLite INTEGER is 64-bit; a 100 kg sack of rice is
   100 000 g, and the entire annual throughput of a kirana does not come close
   to overflowing.

Milligrams were considered and rejected: they buy no expressible quantity a shop
can weigh, and they make every displayed number three digits longer in logs.

Prices are quoted per ``price_basis_base_qty`` base units. A loose item priced
"₹48 per kg" has ``price_basis_base_qty = 1000``. A packaged 5 kg atta bag at
₹285 per bag has ``price_basis_base_qty = 5000``. One formula prices both:

    line_value = round_half_up(qty_base * unit_price_paise, price_basis_base_qty)

Loose vs packaged
-----------------
``is_loose = 1``  -> no pack; sold by weight/volume (or individually for count).
``is_loose = 0``  -> ``pack_qty_base`` is NOT NULL; the sellable atom is one pack.

The rule for a measure-unit request against a *packaged* product is explicit
(see :func:`resolve_quantity`): the requested mass/volume must be an exact
multiple of the pack size. "2 kg Tata Salt" against 1 kg packs is 2 packs and is
accepted, because that is genuinely what a customer means. "1.5 kg Aashirvaad
Atta 5kg" is rejected with the pack size named, because there is no such thing
as three-tenths of a sealed bag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum

__all__ = [
    "BASE_UNIT",
    "AmbiguousUnitError",
    "Dimension",
    "ParsedQuantity",
    "ProductUnitSpec",
    "ResolvedQuantity",
    "UnitError",
    "UnitKind",
    "UnitToken",
    "canonical_unit_name",
    "format_quantity",
    "parse_quantity",
    "resolve_quantity",
    "to_base",
]


class Dimension(StrEnum):
    MASS = "mass"
    VOLUME = "volume"
    COUNT = "count"


class UnitKind(StrEnum):
    """How a unit token relates to the product it is applied to."""

    MEASURE = "measure"  # g / kg / ml / l  -> a physical amount
    PIECE = "piece"      # pc / nos / dozen -> a count of individual items
    PACK = "pack"        # packet / pouch / bottle -> a count of *packs*
    BARE = "bare"        # no unit given at all


BASE_UNIT: dict[Dimension, str] = {
    Dimension.MASS: "g",
    Dimension.VOLUME: "ml",
    Dimension.COUNT: "pc",
}


@dataclass(frozen=True, slots=True)
class UnitToken:
    canonical: str
    kind: UnitKind
    dimension: Dimension | None
    factor: int  # base units per token, for MEASURE/PIECE


# Aliases the owner actually types, including common Indian shorthand.
_UNIT_TABLE: dict[str, UnitToken] = {}


def _register(canonical: str, kind: UnitKind, dim: Dimension | None, factor: int, *aliases: str):
    tok = UnitToken(canonical, kind, dim, factor)
    for name in (canonical, *aliases):
        _UNIT_TABLE[name] = tok


_register("g", UnitKind.MEASURE, Dimension.MASS, 1, "gm", "gms", "gram", "grams", "grm")
_register("kg", UnitKind.MEASURE, Dimension.MASS, 1000, "kgs", "kilo", "kilos", "kilogram",
          "kilograms", "kilo gram", "kilogramme")
_register("ml", UnitKind.MEASURE, Dimension.VOLUME, 1, "mls", "millilitre", "millilitres",
          "milliliter", "milliliters")
_register("l", UnitKind.MEASURE, Dimension.VOLUME, 1000, "lt", "ltr", "ltrs", "litre", "litres",
          "liter", "liters")

_register("pc", UnitKind.PIECE, Dimension.COUNT, 1, "pcs", "piece", "pieces", "nos", "no",
          "unit", "units", "item", "items")
_register("dozen", UnitKind.PIECE, Dimension.COUNT, 12, "doz", "dz", "dozens")

_register("packet", UnitKind.PACK, None, 1, "packets", "pkt", "pkts", "pack", "packs", "pkg",
          "pouch", "pouches", "bottle", "bottles", "tin", "tins", "box", "boxes", "jar", "jars",
          "sachet", "sachets", "bag", "bags", "can", "cans", "tetra", "strip", "strips")

_QTY_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+)?|\d*\.\d+|\d+\s*/\s*\d+)\s*(?P<unit>[a-zA-Z][a-zA-Z\s.]*)?\s*$"
)

# "half kg", "quarter kg", "aadha kilo" — real counter language.
_WORD_QUANTITIES: dict[str, Decimal] = {
    "half": Decimal("0.5"),
    "aadha": Decimal("0.5"),
    "adha": Decimal("0.5"),
    "quarter": Decimal("0.25"),
    "pav": Decimal("0.25"),
    "one": Decimal(1),
    "two": Decimal(2),
    "three": Decimal(3),
    "four": Decimal(4),
    "five": Decimal(5),
    "six": Decimal(6),
    "ten": Decimal(10),
}


class UnitError(ValueError):
    """A quantity cannot be expressed against this product."""


class AmbiguousUnitError(UnitError):
    """A quantity is readable but the product does not fix its meaning.

    Raised so the *agent* can ask the clarifying question rather than a branch
    in the tool guessing. See ``docs/DOMAIN.md``.
    """


@dataclass(frozen=True, slots=True)
class ParsedQuantity:
    """A quantity as typed, before it meets a product."""

    value: Decimal
    unit: UnitToken | None
    raw: str

    @property
    def kind(self) -> UnitKind:
        return self.unit.kind if self.unit else UnitKind.BARE


@dataclass(frozen=True, slots=True)
class ProductUnitSpec:
    """The unit-relevant slice of a product row.

    Built from a ``products`` row; kept as a separate dataclass so
    :func:`resolve_quantity` stays a pure function testable without a database.
    """

    dimension: Dimension
    is_loose: bool
    pack_qty_base: int | None
    display_unit: str
    price_basis_base_qty: int
    name: str = ""

    def __post_init__(self) -> None:
        if self.is_loose and self.pack_qty_base is not None:
            raise ValueError("a loose product cannot have a pack size")
        if not self.is_loose and not self.pack_qty_base:
            raise ValueError("a packaged product must declare pack_qty_base")

    @property
    def base_unit(self) -> str:
        return BASE_UNIT[self.dimension]


@dataclass(frozen=True, slots=True)
class ResolvedQuantity:
    """A quantity pinned to a product, in canonical integer base units."""

    qty_base: int
    dimension: Dimension
    packs: int | None  # whole packs, for packaged products
    display: str

    def __post_init__(self) -> None:
        if self.qty_base <= 0:
            raise UnitError("quantity must be positive")


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def canonical_unit_name(text: str) -> str | None:
    tok = _UNIT_TABLE.get(_normalise_unit(text))
    return tok.canonical if tok else None


def _normalise_unit(text: str) -> str:
    return re.sub(r"[\s.]+", "", text.strip().lower())


def parse_quantity(text: str) -> ParsedQuantity:
    """Parse a quantity phrase. Product-independent.

    >>> parse_quantity("2kg").unit.canonical
    'kg'
    >>> parse_quantity("500 g").value
    Decimal('500')
    >>> parse_quantity("4").kind
    <UnitKind.BARE: 'bare'>
    >>> parse_quantity("half kg").value
    Decimal('0.5')
    """
    if not isinstance(text, str) or not text.strip():
        raise UnitError("empty quantity")
    s = text.strip().lower()

    # word quantities: "half kg", "pav kilo"
    first, _, rest = s.partition(" ")
    if first in _WORD_QUANTITIES:
        value = _WORD_QUANTITIES[first]
        unit = _UNIT_TABLE.get(_normalise_unit(rest)) if rest.strip() else None
        if rest.strip() and unit is None:
            raise UnitError(f"unknown unit {rest.strip()!r} in {text!r}")
        return ParsedQuantity(value, unit, text)

    m = _QTY_RE.match(s)
    if not m:
        raise UnitError(f"cannot read {text!r} as a quantity")

    num_text = m.group("num")
    try:
        if "/" in num_text:
            num, den = (p.strip() for p in num_text.split("/"))
            value = Decimal(num) / Decimal(den)
        else:
            value = Decimal(num_text)
    except (InvalidOperation, ZeroDivisionError) as exc:
        raise UnitError(f"cannot read {text!r} as a quantity") from exc

    if value <= 0:
        raise UnitError("quantity must be positive")

    unit_text = m.group("unit")
    unit: UnitToken | None = None
    if unit_text:
        unit = _UNIT_TABLE.get(_normalise_unit(unit_text))
        if unit is None:
            raise UnitError(f"unknown unit {unit_text.strip()!r} in {text!r}")

    return ParsedQuantity(value, unit, text)


def _exact_int(value: Decimal, factor: int, what: str) -> int:
    scaled = value * factor
    if scaled != scaled.to_integral_value():
        raise UnitError(
            f"{what} does not land on a whole base unit "
            f"({value} x {factor} = {scaled}); the smallest stock unit is 1"
        )
    return int(scaled)


# --------------------------------------------------------------------------
# resolution against a product
# --------------------------------------------------------------------------


def resolve_quantity(parsed: ParsedQuantity | str, spec: ProductUnitSpec) -> ResolvedQuantity:
    """Turn a parsed quantity into integer base units for a specific product.

    The rules, all explicit and all tested:

    ==================  ==============================  ==============================
    request             loose product                   packaged product
    ==================  ==============================  ==============================
    ``2 kg``            2000 g, if dimension is mass    2000 g **iff** an exact
                                                        multiple of pack size, else
                                                        refused naming the pack size
    ``4 packet``        refused (sold loose by weight)  4 x pack_qty_base
    ``4 pc`` / ``dozen``only if dimension is count      n pieces, must divide evenly
                                                        into packs
    ``4`` (bare)        4 x the product's display unit  4 packs
    ==================  ==============================  ==============================
    """
    if isinstance(parsed, str):
        parsed = parse_quantity(parsed)

    kind = parsed.kind

    if kind is UnitKind.MEASURE:
        assert parsed.unit is not None
        if parsed.unit.dimension is not spec.dimension:
            raise UnitError(
                f"{spec.name or 'this item'} is measured in "
                f"{spec.dimension.value} ({spec.base_unit}); "
                f"{parsed.unit.canonical!r} is a {parsed.unit.dimension.value} unit"
            )
        qty_base = _exact_int(parsed.value, parsed.unit.factor, parsed.raw)
        return _finalise(qty_base, spec, from_measure=True)

    if kind is UnitKind.PIECE:
        assert parsed.unit is not None
        if spec.dimension is not Dimension.COUNT:
            raise UnitError(
                f"{spec.name or 'this item'} is sold by "
                f"{'weight' if spec.dimension is Dimension.MASS else 'volume'}, "
                f"not by {parsed.unit.canonical}"
            )
        qty_base = _exact_int(parsed.value, parsed.unit.factor, parsed.raw)
        return _finalise(qty_base, spec, from_measure=True)

    if kind is UnitKind.PACK:
        if spec.is_loose:
            raise UnitError(
                f"{spec.name or 'this item'} is loose — it is sold by "
                f"{spec.display_unit}, not in packets"
            )
        assert spec.pack_qty_base is not None
        packs = _exact_int(parsed.value, 1, parsed.raw)
        return _finalise(packs * spec.pack_qty_base, spec, from_measure=False)

    # BARE: no unit given. Meaning is fixed by the product, not guessed.
    if spec.is_loose:
        display = _UNIT_TABLE.get(_normalise_unit(spec.display_unit))
        if display is None or display.dimension is not spec.dimension:
            raise AmbiguousUnitError(
                f"{parsed.raw!r} has no unit and {spec.name or 'this item'} is loose — "
                f"how much? (e.g. '2 kg', '500 g')"
            )
        qty_base = _exact_int(parsed.value, display.factor, parsed.raw)
        return _finalise(qty_base, spec, from_measure=True)

    assert spec.pack_qty_base is not None
    packs = _exact_int(parsed.value, 1, parsed.raw)
    return _finalise(packs * spec.pack_qty_base, spec, from_measure=False)


def _finalise(qty_base: int, spec: ProductUnitSpec, *, from_measure: bool) -> ResolvedQuantity:
    if qty_base <= 0:
        raise UnitError("quantity must be positive")

    packs: int | None = None
    if not spec.is_loose:
        assert spec.pack_qty_base is not None
        packs, remainder = divmod(qty_base, spec.pack_qty_base)
        if remainder:
            pack_display = format_base(spec.pack_qty_base, spec.dimension)
            raise UnitError(
                f"{spec.name or 'this item'} is sold in sealed "
                f"{pack_display} packs — "
                f"{format_base(qty_base, spec.dimension)} is not a whole number of packs"
            )
        if from_measure and packs == 0:
            raise UnitError("quantity is smaller than one pack")

    return ResolvedQuantity(
        qty_base=qty_base,
        dimension=spec.dimension,
        packs=packs,
        display=format_quantity(qty_base, spec),
    )


def to_base(value: Decimal | int | str, unit: str, dimension: Dimension) -> int:
    """Direct conversion helper for callers that already know the dimension.

    >>> to_base(2, "kg", Dimension.MASS)
    2000
    """
    tok = _UNIT_TABLE.get(_normalise_unit(unit))
    if tok is None:
        raise UnitError(f"unknown unit {unit!r}")
    if tok.kind is UnitKind.PACK:
        raise UnitError("'packet' is only meaningful relative to a product's pack size")
    if tok.dimension is not dimension:
        raise UnitError(f"{unit!r} is not a {dimension.value} unit")
    return _exact_int(Decimal(str(value)), tok.factor, f"{value} {unit}")


# --------------------------------------------------------------------------
# display
# --------------------------------------------------------------------------


def format_base(qty_base: int, dimension: Dimension) -> str:
    """Human-readable rendering of a base-unit quantity, picking a sane scale.

    >>> format_base(2000, Dimension.MASS)
    '2 kg'
    >>> format_base(500, Dimension.MASS)
    '500 g'
    """
    if dimension is Dimension.COUNT:
        return f"{qty_base} pc"
    big, small = ("kg", "g") if dimension is Dimension.MASS else ("l", "ml")
    if qty_base >= 1000:
        whole, rem = divmod(qty_base, 1000)
        if rem == 0:
            return f"{whole} {big}"
        return f"{whole}.{rem:03d}".rstrip("0") + f" {big}"
    return f"{qty_base} {small}"


#: Pack nouns that do not take a plural ``s`` when counted. "2 dozen eggs", not
#: "2 dozens" — the counting noun stays singular in the phrase a shopkeeper says.
_INVARIANT_PLURALS = frozenset({"dozen", "gross"})


def pluralise_pack(noun: str, count: int) -> str:
    """Pluralise a pack noun the way the owner says it.

    A bare ``+ "s"`` produced ``"30 pouchs"`` and ``"20 dozens"`` on every row of
    a stock list. Sibilant endings take ``es``; a handful of counting nouns take
    nothing at all.

    >>> pluralise_pack("pouch", 30)
    'pouches'
    >>> pluralise_pack("dozen", 20)
    'dozen'
    >>> pluralise_pack("packet", 1)
    'packet'
    """
    if count == 1 or noun.endswith("s") or noun in _INVARIANT_PLURALS:
        return noun
    if noun.endswith(("ch", "sh", "x", "z")):
        return noun + "es"
    return noun + "s"


def format_quantity(qty_base: int, spec: ProductUnitSpec) -> str:
    """Render a quantity the way the owner would say it back.

    Loose: ``'2 kg'``. Packaged: ``'2 packet (5 kg each)'`` — the pack size is
    always shown, because "2 atta" is exactly the ambiguity that causes wrong
    bills.
    """
    if spec.is_loose:
        return format_base(qty_base, spec.dimension)
    assert spec.pack_qty_base is not None
    packs, remainder = divmod(qty_base, spec.pack_qty_base)
    noun = spec.display_unit if spec.display_unit else "packet"
    each = format_base(spec.pack_qty_base, spec.dimension)
    text = f"{packs} {pluralise_pack(noun, packs)}"
    if spec.dimension is not Dimension.COUNT or spec.pack_qty_base != 1:
        text += f" ({each} each)" if packs != 1 else f" ({each})"
    if remainder:
        text += f" + {format_base(remainder, spec.dimension)} loose"
    return text
