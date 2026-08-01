"""Sentences derived from the figures, not captions written in advance.

The test for whether a line belongs here is simple: **change the payload and the
sentence must change.** "Here are your sales" is a caption and does not belong on
a slide; "Trade fell 12% between Tuesday and Thursday, and the quietest day did
41% of the busiest" is a reading of the data and does.

Two rules govern the arithmetic in this module, and they are narrower than they
look:

1. **A rupee figure printed on a slide is always a single payload field**, passed
   through :func:`kirana.money.format_paise`. This module never adds two money
   values together and prints the result. If a total is wanted, the payload has
   to carry it.
2. **Proportions are computed here**, from payload operands, because a chart or
   a share sentence cannot exist otherwise — a pie chart *is* a division. A
   percentage is not a second source of truth for a tax figure; it is a reading
   of two figures the ledger already fixed.

Thin data is handled honestly rather than hidden. :class:`DataQuality` counts the
days that actually saw trade, and the deck refuses to draw a trend line through
two points — it says there are two points.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..money import format_paise
from .format import date_display, pct_of, share_pct, tender_label

__all__ = [
    "DataQuality",
    "assess",
    "gst_insights",
    "headline_cards",
    "item_insights",
    "sales_insights",
    "stock_insights",
    "tender_insights",
]


# ---------------------------------------------------------------------------
# how much data is there, really
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DataQuality:
    """What the period actually contains, and what may honestly be said about it."""

    days: int
    trading_days: int
    caveat: str
    can_trend: bool

    @property
    def has_trade(self) -> bool:
        return self.trading_days > 0


def assess(payload: dict[str, Any], labels: dict[str, str]) -> DataQuality:
    daily = payload.get("daily") or []
    days = (payload.get("period") or {}).get("days") or len(daily)
    trading = sum(1 for d in daily if d.get("bill_count"))

    if trading == 0:
        caveat = labels["no_data"]
    elif trading == 1:
        caveat = labels["thin_one_day"]
    elif trading == 2:
        caveat = labels["thin_two_days"]
    elif trading < days:
        caveat = labels["thin_general"].format(n=trading, days=days)
    else:
        caveat = ""
    return DataQuality(days=days, trading_days=trading, caveat=caveat,
                       can_trend=trading >= 3)


def _trading(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in (payload.get("daily") or []) if d.get("bill_count")]


# ---------------------------------------------------------------------------
# headline
# ---------------------------------------------------------------------------


def headline_cards(payload: dict[str, Any]) -> list[tuple[str, str, str]]:
    """``(value, label, footnote)`` triples for the KPI strip. Every value is one
    payload field formatted once — no card is a sum of two others."""
    head = payload.get("headline") or {}
    period = payload.get("period") or {}
    bills = head.get("bill_count", 0)
    margin_bp = head.get("margin_pct_bp", 0)
    return [
        (head.get("total_sales_display", format_paise(head.get("total_sales_paise", 0))),
         "Sales", f"over {period.get('days', 0)} days"),
        (f"{bills:,}", "Bills cut",
         f"averaging {format_paise(head.get('average_bill_paise', 0))}"),
        (format_paise(head.get("gst_collected_paise", 0)), "GST collected",
         "CGST + SGST, payable to the department"),
        (format_paise(head.get("gross_margin_paise", 0)), "Gross margin",
         f"{margin_bp / 100:.1f}% of sales"),
    ]


# ---------------------------------------------------------------------------
# sales
# ---------------------------------------------------------------------------


def sales_insights(payload: dict[str, Any], quality: DataQuality) -> list[str]:
    head = payload.get("headline") or {}
    period = payload.get("period") or {}
    trading = _trading(payload)

    if not trading:
        return [
            (f"No bills were finalized between {date_display(period.get('from'))} and "
            f"{date_display(period.get('to'))}."),
            "There is nothing here to trend, and the deck will not pretend otherwise.",
        ]

    out = [
        (f"{head.get('bill_count', 0)} bills over {quality.trading_days} trading "
        f"{'day' if quality.trading_days == 1 else 'days'} brought in "
        f"{head.get('total_sales_display', '')}, averaging "
        f"{format_paise(head.get('average_bill_paise', 0))} a bill.")
    ]

    best = max(trading, key=lambda d: d["sales_paise"])
    out.append(
        f"Busiest day was {date_display(best['date'])} at "
        f"{format_paise(best['sales_paise'])} across {best['bill_count']} bills."
    )

    if quality.trading_days >= 2:
        first, last = trading[0], trading[-1]
        if first["sales_paise"]:
            change = pct_of(last["sales_paise"] - first["sales_paise"],
                            first["sales_paise"])
            direction = "up" if change >= 0 else "down"
            verb = ("Trade is" if quality.can_trend
                    else "Between the only two trading days, trade was")
            out.append(
                f"{verb} {direction} {abs(change):.1f}% from "
                f"{date_display(first['date'])} to {date_display(last['date'])}."
            )
    if quality.can_trend:
        quiet = min(trading, key=lambda d: d["sales_paise"])
        if quiet["date"] != best["date"] and best["sales_paise"]:
            out.append(
                f"The quietest trading day, {date_display(quiet['date'])}, did "
                f"{share_pct(quiet['sales_paise'], best['sales_paise'])}% of the "
                f"busiest — worth knowing before rostering help."
            )
    if quality.caveat:
        out.append(quality.caveat)
    return out


# ---------------------------------------------------------------------------
# items
# ---------------------------------------------------------------------------


def item_insights(payload: dict[str, Any]) -> list[str]:
    items = payload.get("top_items") or []
    head = payload.get("headline") or {}
    sales = head.get("total_sales_paise", 0)
    margin = head.get("gross_margin_paise", 0)
    if not items:
        return ["Nothing sold in this period, so there is no ranking to show."]

    # Two denominators are in play on this slide — sales and gross margin —
    # and the whole reading depends on telling them apart, so every percentage
    # here says which one it divided by, in the same words each time.
    out: list[str] = []
    leader = items[0]
    if sales:
        out.append(
            f"{leader['name']} led the period at "
            f"{format_paise(leader['revenue_paise'])} — "
            f"{share_pct(leader['revenue_paise'], sales)}% of sales."
        )
        top3 = items[:3]
        out.append(
            f"The top {len(top3)} SKUs are "
            f"{sum(share_pct(i['revenue_paise'], sales) for i in top3)}% of sales; "
            f"the rest of the catalogue shares what is left."
        )

    # the reading that matters: revenue share against margin share
    if sales and margin > 0:
        gaps = [(share_pct(i["revenue_paise"], sales)
                 - share_pct(i["margin_paise"], margin), i) for i in items]
        worst = max(gaps, key=lambda g: g[0])
        best = min(gaps, key=lambda g: g[0])
        if worst[0] >= 2:
            item = worst[1]
            out.append(
                f"{item['name']} is {share_pct(item['revenue_paise'], sales)}% of "
                f"sales but only {share_pct(item['margin_paise'], margin)}% of "
                f"gross margin — it moves volume, it does not carry the shop."
            )
        if best[0] <= -2:
            item = best[1]
            out.append(
                f"{item['name']} punches above its weight: "
                f"{share_pct(item['revenue_paise'], sales)}% of sales and "
                f"{share_pct(item['margin_paise'], margin)}% of gross margin."
            )
    return out


# ---------------------------------------------------------------------------
# GST
# ---------------------------------------------------------------------------


def gst_insights(payload: dict[str, Any]) -> list[str]:
    slabs = payload.get("slabs") or []
    head = payload.get("headline") or {}
    if not slabs:
        return ["No taxable supplies were made in this period."]

    taxable_total = sum(s["taxable_paise"] for s in slabs)      # a denominator
    tax_total = sum(s["tax_paise"] for s in slabs)              # a denominator
    out = [
        (f"{format_paise(head.get('gst_collected_paise', 0))} of GST was collected, "
        f"split half CGST and half SGST because every supply was within "
        f"{payload.get('shop', {}).get('state_name', 'the state')}.")
    ]

    nil = next((s for s in slabs if s["gst_rate"] == "0%"), None)
    if nil and taxable_total:
        out.append(
            f"{share_pct(nil['taxable_paise'], taxable_total)}% of taxable value sat "
            f"in the nil slab — exempt staples carry the basket and collect no tax."
        )

    if tax_total:
        heaviest = max(slabs, key=lambda s: s["tax_paise"])
        out.append(
            f"The {heaviest['gst_rate']} slab is "
            f"{share_pct(heaviest['taxable_paise'], taxable_total)}% of taxable value "
            f"but {share_pct(heaviest['tax_paise'], tax_total)}% of the tax — that is "
            f"where the department's money comes from."
        )
    out.append(
        "This is tax collected on sales, not tax payable: input credit on purchases "
        "is not modelled."
    )
    return out


# ---------------------------------------------------------------------------
# tender and khata
# ---------------------------------------------------------------------------


def tender_insights(payload: dict[str, Any]) -> list[str]:
    tender = payload.get("tender") or {}
    khata = payload.get("khata") or {}
    parts = [(k.replace("_paise", ""), v) for k, v in tender.items() if v]
    total = sum(v for _, v in parts)
    if not total:
        return ["No money changed hands in this period."]

    # Both shares below are over the *same* denominator — every tender mode,
    # credit included — and both say so, because the payload's own insight list
    # on the provenance slide carries a UPI share over cash-and-UPI only. Two
    # true percentages of the same quantity two slides apart read as a
    # contradiction unless each one names the base it divided by.
    top = max(parts, key=lambda p: p[1])
    out = [
        (f"{tender_label(top[0])} was the biggest tender at "
        f"{share_pct(top[1], total)}% of all takings — cash, UPI, card and credit "
        f"together.")
    ]
    digital = tender.get("upi_paise", 0) + tender.get("card_paise", 0)
    if digital:
        out.append(
            f"{share_pct(digital, total)}% of all takings came in digitally (UPI and "
            f"card); the rest is cash and credit that has to be counted or chased."
        )
    if tender.get("khata_paise"):
        out.append(
            f"{format_paise(tender['khata_paise'])} of goods left on the khata this "
            f"period, against {format_paise(khata.get('outstanding_paise', 0))} "
            f"outstanding on the book in total."
        )
    debtors = khata.get("top_debtors") or []
    if debtors:
        out.append(
            f"{debtors[0]['name']} owes the most at "
            f"{format_paise(debtors[0]['balance_paise'])}."
        )
    return out


# ---------------------------------------------------------------------------
# stock
# ---------------------------------------------------------------------------


def stock_insights(payload: dict[str, Any]) -> list[str]:
    stock = payload.get("stock_health") or {}
    ok = stock.get("ok", 0)
    low = stock.get("low", 0)
    out_of = stock.get("out", 0)
    tracked = ok + low + out_of          # a count of SKUs, not money
    reorder = stock.get("reorder_list") or []

    if not tracked:
        return ["No active products are being tracked."]
    if not low and not out_of:
        return [(f"All {tracked} active SKUs are above their reorder level. "
                f"Nothing needs ordering today.")]

    lines = [
        (f"{low + out_of} of {tracked} active SKUs are at or below reorder level "
        f"({share_pct(low + out_of, tracked)}% of the catalogue).")
    ]
    if out_of:
        single = out_of == 1
        lines.append(
            f"{out_of} {'line is' if single else 'lines are'} completely out of stock "
            f"— every hour {'it stays' if single else 'they stay'} out is a sale "
            f"walking to the next shop."
        )
    if reorder:
        names = ", ".join(item["name"] for item in reorder[:3])
        lines.append(f"Order first: {names}.")
    return lines
