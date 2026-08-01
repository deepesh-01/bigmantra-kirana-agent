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

`what's running out?` → `get_low_stock`. It gives the shortfall, a suggested
order rounded up to whole packs, and how much sold in the last 30 days. Lead
with the worst one.

## Receiving a delivery

`50 packets of Maggi came in, cost <what he paid>, MRP <what's on the pack>`

`find_products(["Maggi"])`, then one `receive_stock` call with every line of the
delivery. Only pass `cost_rupees` / `mrp_rupees` when the owner actually stated
them, and only ever the figures he said in *that* message — omitting them leaves
the catalogue prices alone, which is what should happen when he just says
"another 2 cases came in".

Confirm back what changed: quantity now on hand, and the new cost/MRP if they
moved. Quote them from the result, not from the message you sent.

If it comes back `NEGATIVE_MARGIN`, the new prices would mean losing money on
every sale. Quote `cost`, `sell_price` and `loss_per_unit` off the refusal, ask,
and end your turn. Re-send with the `confirm_token` only after the owner answers.

## A new product

`new item: Haldiram Aloo Bhujia 200g, GST 12%, MRP ₹55`

**Check `find_products` first.** Most "new" items are already in the catalogue
under another name, and a duplicate SKU splits the stock in two. The example
above is something this shop does not stock — that is the point of the tool. If
the lookup finds it, the owner wanted `receive_stock` or a price change, not a
new SKU.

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

Read back what was created, including the slab and HSN, so an error is caught
straight away.

## Adjustments and write-offs

There is no way to delete stock, and no way to set a quantity silently. Damage,
expiry and stocktake corrections all go through `adjust_stock` with a reason —
the database refuses a blank one. Use `quantity` for what is leaving, or
`counted_quantity` when the owner has physically counted the shelf.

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
