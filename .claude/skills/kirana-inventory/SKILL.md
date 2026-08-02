---
name: kirana-inventory
description: Receiving deliveries, adding a new product, answering stock questions, the reorder list, and writing off damage — including what never to invent.
---

# Stock and the catalogue

## Answering a stock question

`how much sugar is left?` → `find_products(["sugar"])`. The answer is already in
the result: `stock.qty_display`, `stock.state`, the price, the slab. Read those
figures; do not round them, do not estimate, do not remember them from earlier
in the conversation.

If the owner asks *why* a number is what it is, `get_stock_ledger` has the
movements with a running balance.

If the lookup comes back `near_match`, one letter was out. Do not treat it as
found and do not treat it as missing: say the catalogue name and let him confirm
it. *"Lifebuoy Total 10 Soap 125g — yehi?"* One word back and it is settled.

`what's running out?` → `get_low_stock`. It gives the shortfall, a suggested
order rounded up to whole packs, and how much sold in the last 30 days. Lead
with the worst one.

## Reading the whole list out

`what do we carry?` / `full stock list with prices and GST` / `price list for
dairy` → `list_catalogue`. A lookup and a listing are different questions:
`find_products` searches for something the owner named, so it needs names and
refuses an empty list; `list_catalogue` names nothing and pages through what is
there.

It comes back **a page at a time**, and the page carries `page_count`,
`total_count` and `has_more`. Read those before you say you have shown him
everything. If there is more than one page, say how many items there are and
offer to narrow — the result carries the shop's real categories with a count
each, so offer those rather than reading four hundred rows out in instalments.
A `PAGE_SIZE_CAPPED` warning means you asked for more than one page's worth and
got one page; it is not the whole catalogue.

For a long list, group by category and keep each line to one line: what it is,
the pack, the price, the slab, what's on the shelf. Every one of those comes off
the row — do not add a total, a margin or an average, none of which are there.

If a category comes back refused, the shop does not use that word for a shelf.
The refusal carries the words it does use; offer those.

## Receiving a delivery

The owner says a delivery arrived: which items, how many of each, and sometimes
a new cost or MRP for some of them.

Look the items up with `find_products`, then make one `receive_stock` call with
every line of the delivery. Only pass `cost_rupees` / `mrp_rupees` when the owner
actually stated
them, and only ever the figures he said in *that* message — omitting them leaves
the catalogue prices alone, which is what should happen when he just says
"another 2 cases came in".

Confirm back what changed: quantity now on hand, and the new cost/MRP if they
moved. Quote them from the result, not from the message you sent.

If it comes back `NEGATIVE_MARGIN`, the new prices would mean losing money on
every sale. Quote `cost`, `sell_price` and `loss_per_unit` off the refusal, ask,
and end your turn. Re-send with the `confirm_token` only after the owner answers.

## A new product

The owner introduces something the shop has never carried, usually with a slab
and a price attached because he is reading them off the packet.

**Check `find_products` first.** Most "new" items are already in the catalogue
under another name, and a duplicate SKU splits the stock in two. If the lookup
finds it, the owner wanted `receive_stock` or a price change, not a new SKU.

A `near_match` here is the loudest possible warning: the shop very probably
already carries this under a spelling one letter away. Put the existing name to
him before you add anything — two SKUs for one product means half the stock is
invisible to every count and every reorder list from then on.

`add_product` is the only tool that takes a price and a GST slab from outside
the database. Everything must come from the owner, in the message that asks for
it:

- **slab** — as stated. Never infer one from the category, and never from what a
  similar item in the shop carries. Two products can share an HSN heading and
  sit on different slabs.
- **HSN** — required. Call without it and the refusal lists codes already used
  by similar items in *this* shop, with the item each comes from. Offer those
  and let the owner choose. Never make one up; a wrong HSN is a wrong tax
  return.
- **pack size** — as the owner describes the pack: a weight, a volume or a
  count. Leave it out and give `sold_by` for something weighed loose.
- **opening stock** — optional, posted as a movement.

### Offering to add one — ask for everything the tool enforces, in one breath

The tool's own description lists exactly what it refuses without, and that list
is longer than the schema's `required` block. Ask against the description, not
against `required`: an offer keyed off the shorter list gets four fields, then
hits `HSN_REQUIRED`, then hits the pack-size refusal — **three questions to add
one product**, which happened in a live run and reads like the shop was not
listening.

Before you ask, subtract what he has already typed. `Colgate Strong Teeth 100g`
has both the name and the pack size in it. Asking again for a thing he just said
is the single most irritating way to get this wrong.

> Not in the book. Want me to add it? I need the MRP, what it costs you, the GST
> slab — 0, 5, 12, 18 or 28 — and the HSN code. Say so if you do not have the
> HSN and I will pull the ones similar items here use.

The slabs are statutory and the same in every shop in India, so listing them is
safe; **which one applies is not**, so never pick one and never carry one over
from a similar item. Anything that is not a real slab is refused with the real
ones.

The `HSN_REQUIRED` refusal is the fallback when he genuinely does not know, not
the normal path — it comes back with codes similar items in *this* shop already
carry, and the item each one comes from, so he can recognise rather than recall.

Read back what was created, including the slab and HSN, so an error is caught
straight away.

## Adjustments and write-offs

There is no way to delete stock, and no way to set a quantity silently. Damage,
expiry and stocktake corrections all go through `adjust_stock` with a reason —
the database refuses a blank one. Use `quantity` for what is leaving, or
`counted_quantity` when the owner has physically counted the shelf.

`movement` is one of `damage`, `expiry`, `adjustment`, `return_in`, and the
direction hangs off it: `return_in` puts stock **back on the shelf**, the other
three take it off. Anything outside those four is refused — it used to fall
through to `adjustment`, which silently turned a customer's return into a
write-off.

Anything that **destroys** stock is refused first with `STOCK_WRITE_OFF`, and
the refusal carries the quantity and what it cost. Read those out, ask, and stop.
The `confirm_token` is single use and will not work in the same message it was
issued in, so a second write-off needs a second question. A stocktake that finds
*more* than the book says needs no confirmation.

## Units

Quantities go through as the owner said them: `'4'`, `'2kg'`, `'500g'`,
`'1 dozen'`, `'half kg'`.

Sealed packs cannot be broken. Ask for half a bag of something sold in whole
bags and the tool refuses with the pack size named in `pack_size_display` — tell
the owner that size and ask how many bags. A quantity that is a whole number of
packs just goes through.

A bare number against a loose item means the display unit the tool reported for
that product. If the tool says `AMBIGUOUS_QUANTITY`, the product does not fix
the meaning — ask "how much?".

## Never

- Never state a price, MRP, cost, GST rate, HSN code, pack size or stock figure
  that did not come back from a tool **in this turn**. Not from an earlier
  message, not from a note, and not from this page — nothing written here is a
  fact about this shop's catalogue, on purpose. The owner changes prices and
  this file does not know when he did.
- Never invent a SKU code. Every mutating tool takes an exact `sku_code` from
  `find_products` for exactly this reason.
- If nothing matches, say so and offer to add it. Do not pick the nearest thing.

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
