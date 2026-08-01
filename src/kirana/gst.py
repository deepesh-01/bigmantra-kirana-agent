"""GST computation for Indian retail. Pure functions, no I/O, no database.

Everything here is integer paise. Every rounding step is explicit and named.

--------------------------------------------------------------------------
THE MRP TRAP
--------------------------------------------------------------------------
In Indian retail an MRP is **maximum retail price, inclusive of all taxes**
(Legal Metrology (Packaged Commodities) Rules, r.2(m) / r.6). The customer hands
over the MRP; the GST is *inside* that number, not added to it. Amul Butter 100g
at MRP ₹62 with a 12% slab is not ₹62 + ₹7.44 = ₹69.44. It is:

    taxable value = 62.00 x 100 / 112 = 55.36
    GST           = 62.00 - 55.36     =  6.64   (CGST 3.32 + SGST 3.32)
    customer pays = 62.00

Getting this backwards inflates every bill by the slab rate. It is the single
most common error in a hand-rolled Indian billing system, so the direction is a
first-class, per-product flag (``products.price_is_tax_inclusive``, default 1)
rather than an assumption, and both directions are implemented and tested.

Back-computation, in integer paise:

    taxable = round_half_up(gross * 10_000, 10_000 + gst_rate_bp)
    tax     = gross - taxable          <-- subtraction, never a second rounding

Deriving ``tax`` by subtraction rather than by rounding ``taxable * rate`` is
deliberate: it guarantees ``taxable + tax == gross`` exactly, so the line total
on the invoice always equals quantity x MRP. If both halves were rounded
independently they would disagree by a paisa on roughly half of all lines, and
the customer would be charged something other than the printed MRP.

--------------------------------------------------------------------------
ROUNDING ORDER (the rule this codebase commits to)
--------------------------------------------------------------------------
1. **Line value.** ``round_half_up(qty_base * unit_price_paise,
   price_basis_base_qty)`` -> whole paise. One rounding, at the line.
2. **Line discount** (if any) subtracted from the rounded line value.
3. **Line tax.** Split the line into taxable value + tax as above -> whole
   paise. Rounded *per line*, never on a running total.
4. **Component split.** CGST/SGST are carved out of the already-rounded line
   tax by integer halving, so ``cgst + sgst == tax`` exactly. When the line tax
   is an odd number of paise the extra paisa goes to **CGST** (``cgst =
   (tax + 1) // 2``). This is a house convention — the law is silent at paisa
   granularity — and it is applied consistently so the two component columns of
   a bill differ by at most ₹0.01 and always re-add to the tax total.
5. **Invoice totals** are plain sums of the per-line rounded figures. No
   re-rounding, so the tax breakup on the invoice adds up column by column.
6. **Round-off.** The grand total is rounded to the nearest rupee, halves up
   (CGST Act s.170 in spirit; universal Indian invoice practice). The difference
   is carried as an explicit ``round_off`` line in ``[-0.49, +0.50]``. It is
   recorded on the bill, never silently absorbed into a tax figure — absorbing
   it would make the GSTR-1 tax total disagree with the invoice.

The reconciliation invariant, asserted in the tests and available at runtime as
:meth:`BillTax.assert_reconciles`:

    payable == sum(taxable) + sum(cgst) + sum(sgst) + sum(igst) + round_off

--------------------------------------------------------------------------
INTRA-STATE vs INTER-STATE
--------------------------------------------------------------------------
Place of supply drives the split, not the product:

    supplier state == place of supply  ->  CGST + SGST, each half the slab
    supplier state != place of supply  ->  IGST at the full slab

A kirana is overwhelmingly intra-state, and the task is intra-state only, but
the shape here (three component columns, a ``TaxTreatment`` chosen from the two
state codes) means adding an inter-state bill is a data change, not a schema
change. ``bill_items`` carries ``cgst_paise``, ``sgst_paise`` *and*
``igst_paise`` with a CHECK that exactly one side is non-zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from .money import div_round_half_up, round_off_component

__all__ = [
    "GST_SLABS_BP",
    "BillTax",
    "LineTax",
    "SlabSummary",
    "TaxLineInput",
    "TaxTreatment",
    "bp_to_percent_str",
    "compute_bill",
    "compute_line",
    "treatment_for",
]

#: Slabs expressed in basis points (1 bp = 0.01%). 5% == 500 bp.
#: Stored as integers because a "rate" that is a float is a rounding bug waiting
#: to happen, and because 2.5% (the CGST half of the 5% slab) is exactly
#: representable as 250 bp but not as a two-decimal percentage in binary float.
#:
#: This is the **pre-22-September-2025** slab structure, which is the regime the
#: brief describes and the regime ``seed.py`` follows (docs/DECISIONS.md D10).
#: The 40% demerit rate introduced by that rationalisation is deliberately
#: absent: the two regimes never coexisted, so a set containing both 28% and 40%
#: would accept a combination that has never been lawful. Switching regime is a
#: one-line change here plus one CHECK in ``schema.sql``.
GST_SLABS_BP: frozenset[int] = frozenset({0, 25, 300, 500, 1200, 1800, 2800})

_BP_DENOMINATOR = 10_000  # 100% == 10_000 bp


class TaxTreatment(StrEnum):
    INTRA_STATE = "intra_state"  # CGST + SGST
    INTER_STATE = "inter_state"  # IGST


def treatment_for(supplier_state_code: str, place_of_supply_state_code: str) -> TaxTreatment:
    """Decide the split from the two state codes.

    State codes are the two-digit GST state codes (``"27"`` = Maharashtra,
    ``"29"`` = Karnataka, ``"07"`` = Delhi ...), i.e. the first two characters
    of a GSTIN.
    """
    a = (supplier_state_code or "").strip()
    b = (place_of_supply_state_code or "").strip()
    if not a or not b:
        raise ValueError("both supplier and place-of-supply state codes are required")
    return TaxTreatment.INTRA_STATE if a == b else TaxTreatment.INTER_STATE


def bp_to_percent_str(bp: int) -> str:
    """``500 -> '5%'``, ``250 -> '2.5%'``, ``0 -> '0%'``."""
    whole, frac = divmod(bp, 100)
    if frac == 0:
        return f"{whole}%"
    return f"{whole}.{frac:02d}".rstrip("0") + "%"


@dataclass(frozen=True, slots=True)
class TaxLineInput:
    """One bill line, before tax.

    ``qty_base``               quantity in the product's canonical base unit
                               (g / ml / pc) — see :mod:`kirana.units`.
    ``unit_price_paise``       price for ``price_basis_base_qty`` base units.
    ``price_basis_base_qty``   e.g. 1000 for a loose item priced per kg, 5000
                               for a 5 kg packaged bag priced per bag.
    ``gst_rate_bp``            slab in basis points.
    ``price_is_tax_inclusive`` True for MRP-style retail pricing (the default).
    ``discount_paise``         absolute discount on the line, applied *before*
                               the tax split so that the tax follows the money
                               actually received (s.15(3) CGST Act: a discount
                               recorded on the invoice reduces transaction
                               value).
    """

    qty_base: int
    unit_price_paise: int
    price_basis_base_qty: int
    gst_rate_bp: int
    price_is_tax_inclusive: bool = True
    discount_paise: int = 0
    hsn_code: str = ""
    description: str = ""
    line_no: int = 0

    def __post_init__(self) -> None:
        for name in ("qty_base", "unit_price_paise", "price_basis_base_qty",
                     "gst_rate_bp", "discount_paise"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"{name} must be an int (got {type(value).__name__})")
        if self.qty_base <= 0:
            raise ValueError("qty_base must be positive")
        if self.price_basis_base_qty <= 0:
            raise ValueError("price_basis_base_qty must be positive")
        if self.unit_price_paise < 0:
            raise ValueError("unit_price_paise cannot be negative")
        if self.discount_paise < 0:
            raise ValueError("discount_paise cannot be negative; use a credit note")
        if self.gst_rate_bp < 0:
            raise ValueError("gst_rate_bp cannot be negative")
        if self.gst_rate_bp not in GST_SLABS_BP:
            raise ValueError(
                f"{self.gst_rate_bp} bp is not a GST slab; "
                f"valid slabs are {sorted(GST_SLABS_BP)} basis points"
            )


@dataclass(frozen=True, slots=True)
class LineTax:
    """The fully-resolved tax position of one line, all in paise."""

    line_no: int
    hsn_code: str
    description: str
    gst_rate_bp: int
    qty_base: int
    unit_price_paise: int
    price_basis_base_qty: int
    price_is_tax_inclusive: bool
    line_value_paise: int   # qty x rate, rounded, before discount
    discount_paise: int
    gross_paise: int        # what the line contributes to the amount payable
    taxable_paise: int      # assessable value for GST
    cgst_paise: int
    sgst_paise: int
    igst_paise: int

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise

    @property
    def line_total_paise(self) -> int:
        """Taxable value plus tax. Equals ``gross_paise`` for inclusive pricing."""
        return self.taxable_paise + self.tax_paise

    def assert_reconciles(self) -> None:
        """Raise :class:`ValueError` if this line does not add up.

        Deliberately **not** an ``assert``: ``python -O`` strips assertions, and a
        tax engine whose only correctness check disappears under an interpreter
        flag is not a tax engine. Same reasoning in :meth:`BillTax.assert_reconciles`.
        """
        if self.price_is_tax_inclusive:
            if self.line_total_paise != self.gross_paise:
                raise ValueError(
                    f"line {self.line_no}: inclusive line must total exactly the price "
                    f"quoted — taxable {self.taxable_paise} + tax {self.tax_paise} "
                    f"!= gross {self.gross_paise}"
                )
        elif self.taxable_paise != self.gross_paise:
            raise ValueError(
                f"line {self.line_no}: exclusive line's taxable value "
                f"{self.taxable_paise} must equal its gross {self.gross_paise}"
            )


def compute_line(line: TaxLineInput, treatment: TaxTreatment) -> LineTax:
    """Compute one line. Steps 1-4 of the rounding order in the module docstring."""
    # 1. line value, one rounding
    line_value = div_round_half_up(line.qty_base * line.unit_price_paise,
                                   line.price_basis_base_qty)
    # 2. discount
    if line.discount_paise > line_value:
        raise ValueError(
            f"discount {line.discount_paise} exceeds line value {line_value}"
        )
    gross = line_value - line.discount_paise

    # 3. split into taxable value and tax
    if line.price_is_tax_inclusive:
        taxable = div_round_half_up(gross * _BP_DENOMINATOR,
                                    _BP_DENOMINATOR + line.gst_rate_bp)
        tax = gross - taxable  # by subtraction: taxable + tax == gross, always
    else:
        taxable = gross
        tax = div_round_half_up(taxable * line.gst_rate_bp, _BP_DENOMINATOR)

    # 4. component split out of the already-rounded line tax
    if treatment is TaxTreatment.INTRA_STATE:
        cgst = (tax + 1) // 2 if tax >= 0 else -((-tax + 1) // 2)
        sgst = tax - cgst
        igst = 0
    else:
        cgst = sgst = 0
        igst = tax

    result = LineTax(
        line_no=line.line_no,
        hsn_code=line.hsn_code,
        description=line.description,
        gst_rate_bp=line.gst_rate_bp,
        qty_base=line.qty_base,
        unit_price_paise=line.unit_price_paise,
        price_basis_base_qty=line.price_basis_base_qty,
        price_is_tax_inclusive=line.price_is_tax_inclusive,
        line_value_paise=line_value,
        discount_paise=line.discount_paise,
        gross_paise=gross,
        taxable_paise=taxable,
        cgst_paise=cgst,
        sgst_paise=sgst,
        igst_paise=igst,
    )
    result.assert_reconciles()
    return result


@dataclass(frozen=True, slots=True)
class SlabSummary:
    """One row of the HSN-wise tax table a GST invoice is required to carry."""

    hsn_code: str
    gst_rate_bp: int
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise


@dataclass(frozen=True, slots=True)
class BillTax:
    """Invoice-level totals. Steps 5-6 of the rounding order."""

    treatment: TaxTreatment
    lines: tuple[LineTax, ...]
    total_taxable_paise: int
    total_cgst_paise: int
    total_sgst_paise: int
    total_igst_paise: int
    total_discount_paise: int
    grand_total_paise: int   # pre round-off
    round_off_paise: int     # in [-49, +50]
    total_payable_paise: int
    slab_summary: tuple[SlabSummary, ...] = field(default=())

    @property
    def total_tax_paise(self) -> int:
        return self.total_cgst_paise + self.total_sgst_paise + self.total_igst_paise

    def assert_reconciles(self, *, require_whole_rupee: bool = True) -> None:
        """Raise :class:`ValueError` unless every invoice identity holds.

        **Not an ``assert``.** ``python -O`` removes assertions, and this was the
        only runtime check standing between a malformed bill and a PDF that goes
        to a customer and a figure that goes into GSTR-1; under ``-O`` a garbage
        bill passed. It now raises, so the check exists in every interpreter
        mode.

        ``require_whole_rupee=False`` is for ``compute_bill(round_to_rupee=False)``
        — a credit note or B2B document issued to the paisa. Everything else is
        checked either way. Note that a bill computed that way can never be
        *finalized*: ``bills`` carries ``CHECK (total_payable_paise % 100 = 0)``.
        """
        def _need(condition: bool, message: str) -> None:
            if not condition:
                raise ValueError(f"bill does not reconcile: {message}")

        _need(self.total_cgst_paise == sum(x.cgst_paise for x in self.lines),
              "total CGST is not the sum of the line CGST figures")
        _need(self.total_sgst_paise == sum(x.sgst_paise for x in self.lines),
              "total SGST is not the sum of the line SGST figures")
        _need(self.total_igst_paise == sum(x.igst_paise for x in self.lines),
              "total IGST is not the sum of the line IGST figures")
        _need(self.total_taxable_paise == sum(x.taxable_paise for x in self.lines),
              "total taxable value is not the sum of the line taxable values")
        _need(self.grand_total_paise == self.total_taxable_paise + self.total_tax_paise,
              f"grand total {self.grand_total_paise} != taxable "
              f"{self.total_taxable_paise} + tax {self.total_tax_paise}")
        _need(self.total_payable_paise == self.grand_total_paise + self.round_off_paise,
              f"payable {self.total_payable_paise} != grand total "
              f"{self.grand_total_paise} + round-off {self.round_off_paise}")
        _need(-49 <= self.round_off_paise <= 50,
              f"round-off {self.round_off_paise} is outside [-49, +50] paise")
        if require_whole_rupee:
            _need(self.total_payable_paise % 100 == 0,
                  f"payable {self.total_payable_paise} paise is not a whole rupee")
        if self.treatment is TaxTreatment.INTRA_STATE:
            _need(self.total_igst_paise == 0, "an intra-state bill cannot carry IGST")
            _need(abs(self.total_cgst_paise - self.total_sgst_paise) <= len(self.lines),
                  "CGST and SGST differ by more than one paisa per line")
        else:
            _need(self.total_cgst_paise == 0 and self.total_sgst_paise == 0,
                  "an inter-state bill cannot carry CGST or SGST")
        # slab summary must re-add to the invoice totals
        _need(sum(s.taxable_paise for s in self.slab_summary) == self.total_taxable_paise,
              "the HSN summary's taxable values do not re-add to the invoice total")
        _need(sum(s.tax_paise for s in self.slab_summary) == self.total_tax_paise,
              "the HSN summary's tax does not re-add to the invoice total")


def compute_bill(
    lines: list[TaxLineInput] | tuple[TaxLineInput, ...],
    treatment: TaxTreatment,
    *,
    round_to_rupee: bool = True,
) -> BillTax:
    """Compute a whole bill from its lines.

    ``round_to_rupee=False`` disables the round-off line (kept as a switch
    because a credit note or a B2B invoice may be issued to the paisa); the
    default for a retail kirana bill is True. The reconciliation check runs
    either way — only the whole-rupee clause is relaxed. Previously the whole
    check was skipped in that mode, so the function happily returned a total
    that ``bills`` then rejected with an unrelated constraint message.
    """
    computed = tuple(compute_line(line, treatment) for line in lines)

    total_taxable = sum(x.taxable_paise for x in computed)
    total_cgst = sum(x.cgst_paise for x in computed)
    total_sgst = sum(x.sgst_paise for x in computed)
    total_igst = sum(x.igst_paise for x in computed)
    total_discount = sum(x.discount_paise for x in computed)
    grand_total = total_taxable + total_cgst + total_sgst + total_igst

    round_off = round_off_component(grand_total) if round_to_rupee else 0

    bill = BillTax(
        treatment=treatment,
        lines=computed,
        total_taxable_paise=total_taxable,
        total_cgst_paise=total_cgst,
        total_sgst_paise=total_sgst,
        total_igst_paise=total_igst,
        total_discount_paise=total_discount,
        grand_total_paise=grand_total,
        round_off_paise=round_off,
        total_payable_paise=grand_total + round_off,
        slab_summary=_slab_summary(computed),
    )
    bill.assert_reconciles(require_whole_rupee=round_to_rupee)
    return bill


def _slab_summary(lines: tuple[LineTax, ...]) -> tuple[SlabSummary, ...]:
    buckets: dict[tuple[str, int], list[int]] = {}
    for line in lines:
        key = (line.hsn_code, line.gst_rate_bp)
        acc = buckets.setdefault(key, [0, 0, 0, 0])
        acc[0] += line.taxable_paise
        acc[1] += line.cgst_paise
        acc[2] += line.sgst_paise
        acc[3] += line.igst_paise
    return tuple(
        SlabSummary(hsn, bp, a[0], a[1], a[2], a[3])
        for (hsn, bp), a in sorted(buckets.items(), key=lambda kv: (kv[0][1], kv[0][0]))
    )
