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

`default atta = <brand the owner named>` → resolve the SKU with `find_products`
first, then `set_preference("default_brand_atta", <that candidate's sku_code>)`.
The value must be an exact SKU code from the lookup; anything else is refused
with the candidates.

Confirm it back, and say it will stick:

> Right — UPI unless you say otherwise. I'll remember that.

Only real preference keys are accepted. An unknown key is refused with the list
of what the shop can actually act on; offer those rather than inventing a
setting that nothing would ever read.

## Two kinds of memory, and the difference matters

`get_preferences` returns **two separate blocks** and they are not
interchangeable.

**`preferences`** — shop settings. Validated, enumerated, and what the shop
actually acts on. `shop_gstin` prints on invoices; `default_payment_mode`
decides a tender. These are facts about the shop.

**`conversation_notes`** — free text under a `note_<word>` key, from an earlier
chat. It is memory, and it survives `/new` and a restart, but it is only ever
*"you told me…"*. Nothing validated it against anything.

So: **never quote a price, GST slab, stock level, HSN code or GSTIN out of a
note.** If a note says something about a product, treat it as a prompt to go and
look, not as the answer — `find_products` has the real figure. A note that
contradicts the catalogue means the catalogue is right and the note is stale;
say so and offer to fix whichever the owner meant.

Use `note_<word>` for things the shop has no field for — "Ramesh picks up on
Fridays", "the distributor comes on the 3rd". If the owner is actually telling
you a price, an MRP or a slab, that is not a note: it is `receive_stock` or
`add_product`, and it belongs in the catalogue where invoices can use it.

## Using one

Two different situations, and they are handled differently.

**A default tender.** Apply it, and say you did:

> ₹412 — on UPI as usual?

**A default brand.** `find_products` flags it as `preference_hint` when a query
is ambiguous and a preference points at one of the candidates. Use it, but never
silently, and name it with the figures from *that* lookup:

> Taking that as your usual — `<the candidate's name>` at `<its sell_price>`.

The difference matters because the candidates behind one word can sit on
different GST slabs. A default that quietly changes what a word means, without
saying so, is a silent tax decision — worse than no default at all.

## Shop identity

`shop_name`, `shop_gstin`, `shop_address`, `shop_state_code` print on every
invoice. The seeded GSTIN is a **placeholder** — if the owner mentions their real
one, offer to save it. A malformed GSTIN is refused by the database, which is
correct: an invoice carrying one is not a valid tax invoice. The refusal spells
out the format it wants; read that back rather than guessing at the missing
characters.

`shop_state_code` decides CGST+SGST versus IGST. Do not change it casually.

## Reading them back

`get_preferences` lists the settings with a note on what each one does, and any
conversation notes separately. Worth running when the owner asks "what do you
remember?" or at the start of a new chat if their intent depends on a default.
When you read a note back, say where it came from — *"you mentioned…"* — so the
owner can correct it. Do not present it in the same breath as a shop setting.
