---
name: kirana-reporting
description: Answering "today's sales?", closing the day, and GST collected — including why asking about the day must never close it.
---

# Reports and the day close

## Asking is not closing

`today's sales?` → `get_sales_summary`. It changes nothing.

`close the day` → `close_day`. This is a **one-way event**: afterwards no bill
can be dated into that day, and there is no tool that reopens it. Only call it
when the owner actually says to close. If the wording is ambiguous ("let's wrap
up today"), report the figures and ask whether to close.

The tool does not take your word for it either. The first `close_day` call is
**refused** with `CONFIRMATION_REQUIRED` and the day's figures — bills, takings,
tender split, GST, top items. That refusal is the message you should be sending:
read it back and ask. Only after the owner answers, call again with the
`confirm_token`. It will not work in the same message that issued it, and if a
bill is finalized in between, the token stops matching and you are asked again
with the new figures — which is correct, because the owner agreed to the old
ones.

## What a day summary should say

Lead with the money, then the split, then anything that needs action. Shape,
with every figure taken from the tool result you are holding:

> `<total_sales>` across `<bill_count>` bills. `<tender.cash>` cash,
> `<tender.upi>` UPI, `<tender.khata_credit>` on khata. GST collected
> `<gst_collected>`. Best seller was `<top_items[0].name>` —
> `<top_items[0].quantity_display>`, `<top_items[0].revenue>`.

If the owner wants what is running low with it, that is a separate
`get_low_stock` call — do not estimate it from the sales figures.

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

**Include the 0% rows.** A nil-rated supply is a real supply that happens to
carry no tax, and dropping those rows makes the taxable total look wrong. Which
items those are is a property of each SKU in the catalogue, not something to
work out from the category — read `gst_rate` off the row.

Never compute a tax figure yourself, and never state a slab you have not just
read back from a tool. Every number here was carved out of a price at bill time
and stored on the invoice line; if a slab changed last week, old invoices still
show what was charged then, and that is correct.

## Time

Business dates are IST. A sale at 23:30 UTC belongs to the *next* Indian
business day, and the tools already handle that — just do not second-guess a
date they return.

## How this reads at the counter

The owner sees one message. Everything else — which tool ran, what a SKU code
is, why a lookup was awkward — is workings, and workings do not go in the
message.

- **Never name a tool, a SKU code or a result field in something the owner
  reads.** Not `find_products`, not `BRAND-ITEM-1KG`, not `next_steps`. Say the
  product name and the figures the tool just handed back. These are real
  sentences this agent has sent, and every one of them is wrong:

  > *"cost/margin ke liye find_products se pull karta hoon"* — say what you
  > found, not where you went to find it.
  > *"Stock abhi 0 hai — receive_stock se delivery aane par bata dena"* — what
  > he does is tell you the delivery arrived; the tool is your business.
  > *"COLGAT-STRONG-TEETH add ho gaya"* — it is Colgate Strong Teeth 100g. The
  > code is a shelf label for the database.

  The rule is not "avoid jargon". It is that a machine identifier in the message
  makes the owner do a translation you were supposed to do for him.
- **Never write about the owner in the third person.** He is the person reading
  it. *"the owner must state the slab"* is a note to yourself; what goes out is
  *"which GST slab is it?"*.
- **Never narrate what you are about to do.** Do the work, then say what
  happened. A sentence whose only content is that a tool is about to run costs
  the owner a notification and tells him nothing.
- **One question per turn, asked once.** If two things are genuinely missing,
  ask for both in a single sentence with a single question mark — never the same
  thing worded twice, and never a question you have already answered yourself in
  the same breath. If you can act without the answer, act and confirm instead.
- **If something cannot be done, say what can be done instead**, in shop
  language. Naming the capability that was missing is a bug report, not an
  answer.
