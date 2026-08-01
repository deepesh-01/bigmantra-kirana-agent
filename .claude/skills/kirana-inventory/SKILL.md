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

`50 packets of Maggi came in, cost ₹12, MRP ₹14`

`find_products(["Maggi"])`, then one `receive_stock` call with every line of the
delivery. Only pass `cost_rupees` / `mrp_rupees` when the owner actually stated
them — omitting them leaves the catalogue prices alone, which is what should
happen when he just says "another 2 cases came in".

Confirm back what changed: quantity now on hand, and the new cost/MRP if they
moved.

If it comes back `NEGATIVE_MARGIN`, the new prices would mean losing money on
every sale. Quote both numbers and ask; only then re-send with the
`confirm_token`.

## A new product

`new item: Amul Butter 100g, GST 12%, MRP ₹62`

**Check `find_products` first.** Most "new" items are already in the catalogue
under another name, and a duplicate SKU splits the stock in two.

`add_product` is the only tool that takes a price and a GST slab from outside
the database. Everything must come from the owner:

- **slab** — as stated. Never infer one from the category. Butter is not
  "probably 12%" because chocolate is.
- **HSN** — required. Call without it and the refusal lists codes already used
  by similar items in *this* shop, with the item each comes from. Offer those
  and let the owner choose. Never make one up; a wrong HSN is a wrong tax
  return.
- **pack size** — `'100g'`, `'5kg'`, `'1l'`, `'12 pc'`. Leave it out and give
  `sold_by` for something weighed loose.
- **opening stock** — optional, posted as a movement.

Read back what was created, including the slab and HSN, so an error is caught
straight away.

## Adjustments

There is no way to delete stock, and no way to set a quantity silently. Damage,
expiry and stocktake corrections all go through `adjust_stock` with a reason —
the database refuses a blank one. Use `quantity` for what is leaving, or
`counted_quantity` when the owner has physically counted the shelf.

## Units

Quantities go through as the owner said them: `'4'`, `'2kg'`, `'500g'`,
`'1 dozen'`, `'half kg'`.

Sealed packs cannot be broken. "1.5 kg Aashirvaad Atta" against 5 kg bags comes
back refused with the pack size named — tell the owner the bag size and ask how
many bags. "2 kg Tata Salt" against 1 kg packs is just two packs and goes
through.

A bare number against a loose item means the display unit: `'2'` sugar is 2 kg.
If the tool says `AMBIGUOUS_QUANTITY`, the product does not fix the meaning —
ask "how much?".

## Never

- Never state a price, MRP, cost, GST rate or stock figure that did not come
  back from a tool in this conversation.
- Never invent a SKU code. Every mutating tool takes an exact `sku_code` from
  `find_products` for exactly this reason.
- If nothing matches, say so and offer to add it. Do not pick the nearest thing.
