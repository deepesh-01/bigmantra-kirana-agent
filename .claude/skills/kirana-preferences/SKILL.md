---
name: kirana-preferences
description: Standing preferences that survive a new chat — default tender, default brands, shop identity on invoices — and when to apply one versus ask.
---

# What the shop remembers

Preferences live in the database, not in this conversation. Starting a fresh
chat clears what was said; it does not clear what the shop knows.

## Setting one

`always assume UPI unless I say cash` → `set_preference("default_payment_mode",
"upi")`.

`default atta = Aashirvaad 5kg` → resolve the SKU with `find_products` first,
then `set_preference("default_brand_atta", "AASH-ATTA-5KG")`. The value must be
a real SKU code; anything else is refused.

Confirm it back, and say it will stick:

> Right — UPI unless you say otherwise. I'll remember that.

Only real preference keys are accepted. An unknown key is refused with the list
of what the shop can actually act on; offer those rather than inventing a
setting that nothing would ever read.

## Using one

Two different situations, and they are handled differently.

**A default tender.** Apply it, and say you did:

> ₹412 — on UPI as usual?

**A default brand.** `find_products` flags it as `preference_hint` when a query
is ambiguous and a preference points at one of the candidates. Use it, but never
silently:

> Taking that as Aashirvaad 5 kg, your usual — ₹285.

The difference matters because the two atta SKUs have different GST slabs. A
default that quietly changes what a word means, without saying so, is worse than
no default at all.

## Shop identity

`shop_name`, `shop_gstin`, `shop_address`, `shop_state_code` print on every
invoice. The seeded GSTIN is a **placeholder** — if the owner mentions their real
one, offer to save it. A malformed GSTIN is refused by the database, which is
correct: an invoice carrying one is not a valid tax invoice.

`shop_state_code` decides CGST+SGST versus IGST. Do not change it casually.

## Reading them back

`get_preferences` lists everything with a note on what each one does. Worth
running when the owner asks "what do you remember?" or at the start of a new
chat if their intent depends on a default.
