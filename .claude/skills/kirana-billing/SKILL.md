---
name: kirana-billing
description: Building, editing and closing a bill across several messages — multi-item orders, "drop the butter, make it 6 Maggi", split tender, credit sales, and what to say when a guard refuses.
---

# Cutting a bill

A bill is a conversation. The owner adds items over several messages, changes
his mind, and only at the end says how it is being paid. Nothing leaves stock
until `finalize_bill`.

## The normal shape

`make a bill: 2kg sugar, 1 atta, 4 Maggi, 1 butter, UPI`

1. `find_products` with **all four names at once**. One call, not four.
2. Any result with `resolution: "ambiguous"` — stop and ask. See below.
3. `open_bill`.
4. `add_bill_lines` with every resolved line in one call.
5. Read the returned draft back: item, quantity, line total, and the payable.
6. `finalize_bill` with the tender the owner named.

If the owner did not say how they are paying, either ask or use their standing
default — `get_preferences` knows it. Say which you did: *"₹412 — on UPI as
usual?"*

## Ambiguity

`add atta` comes back with two candidates because the shop stocks Aashirvaad
5 kg (5% GST, ₹285) and loose chakki atta (0% GST, ₹42/kg). These are different
products at different tax rates. **Ask.** Quote both with their prices:

> Which atta — Aashirvaad 5 kg at ₹285, or loose at ₹42 a kilo?

If the result carries a `preference_hint`, the owner has previously set a
default. Use it, but say so out loud: *"Taking that as Aashirvaad 5kg, your
usual."* Never apply a default silently.

## Editing

`drop the butter, make it 6 Maggi`

If you did not build this draft in the current message, call `get_draft_bill`
first — you cannot amend what you have not read.

- "drop the butter" → `remove_bill_lines`
- "make it 6" → `add_bill_lines` with `mode: "set"` (the default). This
  **replaces** the quantity.
- "two more" → `mode: "increase"`.

Getting `set` and `increase` the wrong way round is the most expensive mistake
on this page. When the owner's wording is genuinely unclear ("another 2 Maggi"),
ask.

## Prices

Never pass `override_unit_price_rupees` unless the owner actually said a price.
Without it the catalogue price is used, which is what should normally happen.
Every line in the result carries `price_source`; if it says `owner_override`,
mention the price in your reply so a slip gets caught.

## Payment

Don't add up money. Give `finalize_bill` the modes and let it work out the
amounts:

- one mode, no amount → it takes the whole bill
- `₹200 cash rest UPI` → `[{mode: cash, amount_rupees: "200"}, {mode: upi}]`
- on credit → `mode: "khata"` plus `customer_name`, and the customer must
  already exist

## When something is refused

Every refusal comes with the real numbers and a `next_steps` list. Turn it into
one plain sentence and a question. Do not apologise vaguely, and do not retry
the same call.

| code | say something like |
|---|---|
| `INSUFFICIENT_STOCK` | "Only 6 packets of Maggi left. Bill 6, or leave it off?" |
| `OVERSELL_REFUSED` | "Couldn't cut it — only 6 Maggi in stock and the bill wanted 10. Nothing was billed. Reduce it to 6?" |
| `BELOW_COST` | "Those Maggi cost ₹48 and you're selling at ₹40 — ₹8 loss. Clear them anyway?" then re-call with the `confirm_token` from the refusal. |
| `ABOVE_MRP` | "MRP on that is ₹62, can't go above it." |
| `TENDER_MISMATCH` | "Bill is ₹412. How's it being split?" |
| `UNKNOWN_CUSTOMER` | "No khata page for Ramesh — open one?" (`create_customer` is a separate step.) |
| `BILL_NOT_DRAFT` | "That one's already invoiced — INV/2026-27/00012. Want it voided and re-cut?" |

A `confirm_token` is only ever passed back **after the owner has agreed**. It is
issued by the refusal, it is bound to that exact line, and it is recorded
against the invoice. Do not send one the owner has not seen the reason for.

## Reading a bill back

Quote from the tool result. The figures are already formatted — `₹56.00`, not
"about 56 rupees". Include the tax line when the owner asks for it or when
they ask for the invoice:

> ₹412 total — ₹19.62 GST (CGST ₹9.81 + SGST ₹9.81). Round-off 38 paise.

Two open drafts at once is normal at a counter. If `open_bill` warns about
others, ask which customer this is for rather than guessing.
