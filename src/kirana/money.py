"""Integer-paise money arithmetic, formatting and parsing.

The single hard rule of this module: **money is an ``int`` number of paise**.
``float`` appears nowhere. ``Decimal`` appears only at the parsing boundary
(turning owner-typed text into paise) and is discarded immediately afterwards.

Why paise and not rupees-with-decimals:
  - GST law works to two decimal places (paise). Storing rupees as floats
    reintroduces 0.1 + 0.2 != 0.3 into a tax computation, which is how invoices
    end up off by a paisa and khata balances drift over a few hundred entries.
  - Every rounding decision then has to be *explicit* (see ``div_round_half_up``
    and ``round_off_to_rupee``) rather than implicit in binary floating point.

Rounding convention used throughout the codebase:
  **half away from zero** (commonly written "half-up" in accounting contexts).
  0.5 paise -> 1 paisa, -0.5 paise -> -1 paisa. Banker's rounding is *not* used;
  Indian invoice practice and the CGST Act s.170 round-off both round halves up.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

__all__ = [
    "PAISE_PER_RUPEE",
    "AmountParseError",
    "amount_in_words",
    "div_round_half_up",
    "format_paise",
    "format_paise_plain",
    "indian_group",
    "parse_amount",
    "round_off_component",
    "round_to_nearest_rupee",
    "rupees",
]

PAISE_PER_RUPEE = 100

# Rupee sign, and the ASCII spellings a shopkeeper actually types.
_CURRENCY_PREFIXES = ("₹", "rs.", "rs", "inr", "₨")

_MULTIPLIERS: dict[str, int] = {
    "k": 1_000,
    "thousand": 1_000,
    "hazar": 1_000,
    "hazaar": 1_000,
    "lakh": 100_000,
    "lac": 100_000,
    "lakhs": 100_000,
    "lacs": 100_000,
    "cr": 10_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}

_AMOUNT_RE = re.compile(
    r"^(?P<sign>[-+])?\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<mult>[a-z]*)$",
)


class AmountParseError(ValueError):
    """Raised when owner-typed text cannot be read as a rupee amount."""


# --------------------------------------------------------------------------
# arithmetic
# --------------------------------------------------------------------------


def div_round_half_up(numerator: int, denominator: int) -> int:
    """Integer division rounding halves *away from zero*.

    This is the only rounding primitive used by :mod:`kirana.gst`. It is pure
    integer arithmetic — no float, no Decimal — so the result is exactly
    reproducible on any platform.

    >>> div_round_half_up(5, 10)      # 0.5 -> 1
    1
    >>> div_round_half_up(4, 10)      # 0.4 -> 0
    0
    >>> div_round_half_up(15, 10)     # 1.5 -> 2
    2
    >>> div_round_half_up(-5, 10)     # -0.5 -> -1
    -1
    """
    if not isinstance(numerator, int) or not isinstance(denominator, int):
        raise TypeError("div_round_half_up operates on ints only (no float money)")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator >= 0:
        return (2 * numerator + denominator) // (2 * denominator)
    return -((-2 * numerator + denominator) // (2 * denominator))


def round_to_nearest_rupee(paise: int) -> int:
    """Round a paise amount to the nearest whole rupee, halves away from zero.

    Returns paise (always a multiple of 100). This implements the *round-off*
    contemplated by s.170 of the CGST Act, which requires the tax (and in
    practice the invoice total) to be rounded to the nearest rupee.

    >>> round_to_nearest_rupee(12349)
    12300
    >>> round_to_nearest_rupee(12350)
    12400
    """
    return div_round_half_up(paise, PAISE_PER_RUPEE) * PAISE_PER_RUPEE


def round_off_component(paise: int) -> int:
    """The signed round-off line that appears on the invoice.

    ``payable = grand_total + round_off_component(grand_total)``.
    The result is always in ``[-49, +50]`` paise, which is why
    ``bills.round_off_paise`` carries exactly that CHECK constraint.

    >>> round_off_component(12349)
    -49
    >>> round_off_component(12350)
    50
    """
    return round_to_nearest_rupee(paise) - paise


def rupees(amount: int | str) -> int:
    """Convenience for seed data / tests: whole rupees -> paise.

    Accepts an int number of rupees, or a string like ``"28.50"``.
    """
    if isinstance(amount, int):
        return amount * PAISE_PER_RUPEE
    return parse_amount(amount)


# --------------------------------------------------------------------------
# formatting
# --------------------------------------------------------------------------


def indian_group(digits: str) -> str:
    """Group an integer digit string the Indian way: last 3, then pairs.

    >>> indian_group("1234567")
    '12,34,567'
    >>> indian_group("999")
    '999'
    """
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts: list[str] = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def format_paise(paise: int, *, symbol: bool = True) -> str:
    """Format paise as Indian currency, e.g. ``₹1,234.50``.

    Negative amounts get a leading minus *before* the symbol (``-₹500.00``),
    which is how khata credit balances read most clearly in a chat window.

    >>> format_paise(123450)
    '₹1,234.50'
    >>> format_paise(-50000)
    '-₹500.00'
    >>> format_paise(5, symbol=False)
    '0.05'
    """
    if not isinstance(paise, int):
        raise TypeError("format_paise expects integer paise")
    sign = "-" if paise < 0 else ""
    value = abs(paise)
    whole, frac = divmod(value, PAISE_PER_RUPEE)
    body = f"{indian_group(str(whole))}.{frac:02d}"
    return f"{sign}₹{body}" if symbol else f"{sign}{body}"


def format_paise_plain(paise: int) -> str:
    """Ungrouped two-decimal string, for PDF invoice columns: ``1234.50``."""
    sign = "-" if paise < 0 else ""
    whole, frac = divmod(abs(paise), PAISE_PER_RUPEE)
    return f"{sign}{whole}.{frac:02d}"


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def parse_amount(text: str) -> int:
    """Parse owner-typed money into integer paise.

    Accepts: ``"500"``, ``"₹500"``, ``"Rs 500"``, ``"rs.500"``, ``"INR 1,234.50"``,
    ``"1.5k"``, ``"2 lakh"``, ``"-300"``.

    Deliberately **rejects** more than two decimal places rather than silently
    rounding — ``"12.345"`` is far more likely to be a typo than an intent to
    charge 12.35, and a money parser that quietly rounds is a bug factory.

    >>> parse_amount("₹500")
    50000
    >>> parse_amount("1.5k")
    150000
    >>> parse_amount("1,234.50")
    123450
    """
    if not isinstance(text, str):
        raise AmountParseError("amount must be a string")
    s = text.strip().lower().replace(",", "").replace(" ", " ")
    if not s:
        raise AmountParseError("empty amount")

    # Strip a leading sign before the currency prefix ("-rs 50").
    lead_sign = ""
    if s[0] in "+-":
        lead_sign, s = s[0], s[1:].strip()

    for prefix in _CURRENCY_PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix) :].strip()
            break
    # trailing "rupees" / "rupee" / "/-"
    s = re.sub(r"\s*(rupees|rupee|only)\s*$", "", s)
    s = re.sub(r"\s*/-\s*$", "", s).strip()

    m = _AMOUNT_RE.match(lead_sign + s if lead_sign else s)
    if not m:
        raise AmountParseError(f"cannot read {text!r} as a rupee amount")

    num_text = m.group("num")
    mult_text = m.group("mult") or ""
    if mult_text and mult_text not in _MULTIPLIERS:
        raise AmountParseError(f"unknown amount suffix {mult_text!r} in {text!r}")
    multiplier = _MULTIPLIERS.get(mult_text, 1)

    if multiplier == 1 and "." in num_text and len(num_text.split(".", 1)[1]) > 2:
        raise AmountParseError(
            f"{text!r} has more than two decimal places; money resolves to paise"
        )

    try:
        value = Decimal(num_text) * multiplier * PAISE_PER_RUPEE
    except InvalidOperation as exc:  # pragma: no cover - regex already guards
        raise AmountParseError(f"cannot read {text!r} as a rupee amount") from exc

    if value != value.to_integral_value():
        raise AmountParseError(
            f"{text!r} resolves to a fraction of a paisa; the smallest unit is 1 paisa"
        )

    paise = int(value)
    if m.group("sign") == "-" or lead_sign == "-":
        paise = -paise
    return paise


# --------------------------------------------------------------------------
# amount in words (a GST tax invoice must carry it)
# --------------------------------------------------------------------------

_ONES = [
    "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen",
]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] + (f" {_ONES[ones]}" if ones else "")


def _three_digits(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    parts: list[str] = []
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if rest:
        parts.append(_two_digits(rest))
    return " ".join(parts)


def _indian_words(n: int) -> str:
    """Whole number to words using the Indian numbering system."""
    if n == 0:
        return "Zero"
    parts: list[str] = []
    for divisor, label in ((10_000_000, "Crore"), (100_000, "Lakh"), (1_000, "Thousand")):
        chunk, n = divmod(n, divisor)
        if chunk:
            parts.append(f"{_indian_words(chunk) if chunk > 999 else _three_digits(chunk)} {label}")
    if n:
        parts.append(_three_digits(n))
    return " ".join(parts)


def amount_in_words(paise: int) -> str:
    """Render paise as invoice-legal words.

    A GST tax invoice conventionally carries the total in words. Indian
    numbering (lakh/crore), and paise are spelled out separately.

    >>> amount_in_words(123450)
    'Rupees One Thousand Two Hundred Thirty Four and Fifty Paise Only'
    >>> amount_in_words(28800)
    'Rupees Two Hundred Eighty Eight Only'
    """
    sign = "Minus " if paise < 0 else ""
    whole, frac = divmod(abs(paise), PAISE_PER_RUPEE)
    words = f"Rupees {_indian_words(whole)}"
    if frac:
        words += f" and {_two_digits(frac)} Paise"
    return f"{sign}{words} Only"
