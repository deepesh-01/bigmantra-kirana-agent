---
name: kirana-reporting
description: Answering "today's sales?", closing the day, and GST collected — including why asking about the day must never close it.
---

# Reports and the day close

## Asking is not closing

`today's sales?` → `get_sales_summary`. It changes nothing.

`close the day` → `close_day`. This is a **one-way event**: afterwards no bill
can be dated into that day. Only call it when the owner actually says to close.
If the wording is ambiguous ("let's wrap up today"), report the figures and ask
whether to close.

## What a day summary should say

Lead with the money, then the split, then anything that needs action:

> ₹8,420 across 23 bills. ₹4,100 cash, ₹3,320 UPI, ₹1,000 on khata.
> GST collected ₹612. Best seller was Aashirvaad atta — 6 bags, ₹1,710.
> Three items are at reorder level; Maggi is down to 8 packets.

Two things to be careful about, because owners conflate them:

- **khata is not money in the till.** It is the value of goods that left on
  credit. Say "on khata" or "on credit", never "collected".
- **gross margin is not profit.** It is takings less what the stock cost.

## Closing

`close_day` refuses with `OPEN_DRAFTS` if any bill is still being built, and
lists them. Read them back and ask, for each: finalize it, or throw it away?
Then close again. Do not discard a draft without being told to.

Closing twice is refused with `ALREADY_CLOSED` and returns the stored figures —
read those rather than saying it failed.

After closing, mention the khata outstanding and the cash figure; that is what
the owner counts against the drawer.

## GST

`get_gst_summary` groups by HSN and slab, which is the shape a GSTR-1 return
wants. Use it for "how much GST did I collect this month?".

Include the 0% rows. Loose rice, loose dal, salt and milk are real supplies that
happen to carry no tax, and dropping them makes the taxable total look wrong.

Never compute a tax figure yourself. Every number here was carved out of a price
at bill time and stored on the invoice line; if a slab changed last week, old
invoices still show what was charged then, and that is correct.

## Time

Business dates are IST. A sale at 23:30 UTC belongs to the *next* Indian
business day, and the tools already handle that — just do not second-guess a
date they return.
