"""Display helpers shared by both renderers.

Everything here is **presentation of a number the payload already decided**.
Nothing in this module adds, subtracts or re-derives a money figure. The one
thing that looks like arithmetic is :func:`paise_to_rupees` — a unit change
(paise -> rupees) needed because a chart plots on a rupee axis. It never
produces a *string*; money text always comes from :mod:`kirana.money`, which is
the one formatter in the project.

This module used to carry ``half_rate_label``, which halved a slab label
("12%" -> "6%") so the CGST and SGST columns could each show their own rate. It
was the only value on the invoice that the renderer worked out for itself, and
it is gone: an intra-state invoice must print 6% + 6% against a 12% slab, so
those rates are part of what the document *says*, not how it looks.
``INVOICE_PAYLOAD_V1`` now carries ``cgst_rate`` and ``sgst_rate`` per line and
per HSN row, derived by :func:`kirana.tools.documents.half_rate_str` in the
tool that owns the payload. The renderer has no exceptions left.
"""

from __future__ import annotations

from ..money import format_paise, format_paise_plain

__all__ = [
    "TENDER_LABELS",
    "date_display",
    "format_paise",
    "format_paise_plain",
    "paise_to_rupees",
    "pct_of",
    "share_pct",
    "signed_paise",
    "signed_paise_plain",
    "tender_label",
]

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

TENDER_LABELS = {
    "cash": "Cash",
    "upi": "UPI",
    "card": "Card",
    "khata": "Khata (credit)",
    "khata_credit": "Khata (credit)",
}


# ---------------------------------------------------------------------------
# dates
# ---------------------------------------------------------------------------


def date_display(iso: str | None) -> str:
    """``'2026-08-01' -> '01 Aug 2026'``. Also accepts a full ISO timestamp.

    Pure string surgery on a value the payload supplied. There is deliberately
    no ``datetime.now()`` anywhere in this package: a renderer that reads the
    clock cannot be tested against a golden file, and an invoice's date belongs
    to the invoice, not to the moment someone reprinted it.
    """
    if not iso:
        return ""
    head = iso[:10]
    parts = head.split("-")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return iso
    year, month, day = parts
    index = int(month)
    if not 1 <= index <= 12:
        return iso
    return f"{day} {_MONTHS[index - 1]} {year}"


def time_display(iso: str | None) -> str:
    """``'2026-08-01T15:16:56.368Z' -> '15:16'``, or ``''``."""
    if not iso or "T" not in iso:
        return ""
    return iso.split("T", 1)[1][:5]


# ---------------------------------------------------------------------------
# money presentation
# ---------------------------------------------------------------------------


def signed_paise_plain(paise: int) -> str:
    """Round-off reads better with an explicit sign: ``+0.50`` / ``-0.49``."""
    if paise > 0:
        return f"+{format_paise_plain(paise)}"
    return format_paise_plain(paise)


def signed_paise(paise: int) -> str:
    """``+₹0.50`` / ``-₹0.49`` / ``₹0.00``.

    The round-off line on an invoice must show its direction. ``format_paise``
    already puts the minus in front of the symbol; this only adds the plus, so
    a reader can see at a glance whether the shop rounded up or down.
    """
    if paise > 0:
        return f"+{format_paise(paise)}"
    return format_paise(paise)


def paise_to_rupees(paise: int) -> float:
    """Paise -> rupees, **for a chart axis only**.

    A chart series has to be a number, and OOXML has no integer-paise type. The
    conversion is exact for every value a two-decimal currency can hold, and the
    result is never turned back into text by this codebase — PowerPoint formats
    the axis from the number format string in the template.
    """
    return paise / 100


# ---------------------------------------------------------------------------
# proportions — deck only, never the invoice
# ---------------------------------------------------------------------------


def share_pct(part: int, whole: int) -> int:
    """Whole-number percentage share, for a chart label or an insight sentence.

    Both operands come from the payload; the result is a *proportion*, never a
    rupee figure. Returns 0 when the denominator is 0 rather than raising, so a
    period with no trade still renders.
    """
    if not whole:
        return 0
    return round(part * 100 / whole)


def pct_of(part: int, whole: int) -> float:
    """Same as :func:`share_pct` with one decimal, for sentences that need it."""
    if not whole:
        return 0.0
    return round(part * 100 / whole, 1)


def tender_label(mode: str) -> str:
    return TENDER_LABELS.get(mode, (mode or "").replace("_", " ").title())
