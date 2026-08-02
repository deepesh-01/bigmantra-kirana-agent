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

Confirm it back, and say it will stick. The result carries the same `says`
sentence the recall will use later, so use it and the two cannot drift:

> Right — payments are taken as UPI unless you say otherwise. I'll remember that.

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

**A default brand.** When a query would have matched several SKUs and a standing
default points at one of them, `find_products` comes back
`resolution: "default_applies"` with a `preference_hint`. That is not an open
question — he settled it in an earlier sitting — so use it, and name it with the
figures from *that* lookup:

> Taking that as your usual — `<the candidate's name>` at `<its sell_price>`.

Never silently, and never followed by "or the other one?". The remaining
candidates are on the result so you can switch the moment he says so, not so
you can re-ask. Announcing which one you used and then offering the alternative
in the same breath is two answers to a question he already closed.

The difference matters because the candidates behind one word can sit on
different GST slabs. A default that quietly changes what a word means, without
saying so, is a silent tax decision — worse than no default at all.

Setting one is one sentence — *"default atta = Aashirvaad 5kg"* — and the shop
ships with none, so the first `add atta` genuinely asks. After that it does not,
including in a new chat and after a restart, which is the whole point.

## Shop identity

`shop_name`, `shop_gstin`, `shop_address`, `shop_state_code` print on every
invoice. The seeded GSTIN is a **placeholder** — if the owner mentions their real
one, offer to save it. A malformed GSTIN is refused by the database, which is
correct: an invoice carrying one is not a valid tax invoice. The refusal spells
out the format it wants; read that back rather than guessing at the missing
characters.

`shop_state_code` decides CGST+SGST versus IGST. Do not change it casually.

## Reading them back

Worth running when the owner asks "what do you remember?", or at the start of a
new chat if what he wants depends on a default.

**The sentences are already written. Quote them.** Every setting comes back with
a **`says`** field — *"When you just say atta, it means Aashirvaad Whole Wheat
Atta 5kg"*, *"Payments are taken as UPI unless you say otherwise"* — and
`read_back.owner_set` is the same sentences, already filtered to the ones the
owner himself chose and in the order to say them.

`says` is to `key` what a money `display` is to `paise`. You do not add up
`paise` and you do not print a `key`: both are identifiers for the next tool
call. `default_brand_atta = AASH-ATTA-5KG` is a database row, not an answer, and
a reply built out of one makes the owner translate his own shop back out of it.

- **`read_back.owner_set` is the answer to "what do you remember?"** Say those
  lines. Nothing needs rewriting and nothing needs a second lookup — the product
  name behind a `default_brand_*` code is already resolved inside the sentence.
- **`read_back.shop_setup` is the invoice identity block** — name, address,
  GSTIN, state. Give it only if he asked for it, and in summary. Twelve lines of
  settings answers a question nobody asked.
- **Conversation notes come last and separately**, in his own framing —
  *"you also mentioned…"* — so he can correct one. Never in the same breath as a
  shop setting.

If a setting ever comes back without a `says` line, describe what it *does* from
`what_it_does` and never fall back to printing the key.

## How this reads at the counter

The owner sees one message. Everything else — which tool ran, what a SKU code
is, why a lookup was awkward — is workings, and workings do not go in the
message.

- **These are real sentences this agent has sent, and every one of them is
  wrong:**

  > *"cost/margin ke liye find_products se pull karta hoon"* — say what you
  > found, not where you went to find it.
  > *"Stock abhi 0 hai — receive_stock se delivery aane par bata dena"* — what
  > he does is tell you the delivery arrived; the tool is your business.
  > *"COLGAT-STRONG-TEETH add ho gaya"* — it is Colgate Strong Teeth 100g. The
  > code is a shelf label for the database.

  What is wrong with them is not jargon. A machine identifier in the message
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
