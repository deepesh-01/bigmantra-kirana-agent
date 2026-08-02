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
2. Any result with `resolution: "ambiguous"` — stop and ask. See below. Any
   result with `resolution: "near_match"` — stop and confirm the name. Also
   below.
3. `open_bill`.
4. `add_bill_lines` with every resolved line in one call.
5. Read the returned draft back: item, quantity, line total, and the payable.
6. `finalize_bill` with the tender the owner named.

If the owner did not say how they are paying, either ask or use their standing
default — `get_preferences` knows it. Say which you did: *"₹412 — on UPI as
usual?"*

## Ambiguity

`add atta` comes back `resolution: "ambiguous"` with more than one candidate,
because the shop stocks atta in more than one form and they are **not the same
product**: different pack, different price, and often a different GST slab. So
you cannot pick. **Ask**, and quote each candidate using the `name`,
`sell_price` and `priced_per` that came back in this call:

> Which atta — <first candidate's name at its price>, or <the other one at
> its price>?

Read those figures off the tool result. Do not carry a price over from an
earlier message and do not fill one in from memory; the owner changes prices,
and a number you did not just look up is a number you are guessing at.

### When it is not a question

Two resolutions look like ambiguity and are not.

`default_applies` means the owner set a standing default and it points at one of
the candidates. He answered this question already, in another sitting; asking it
again is asking him to repeat himself. Use the one the `preference_hint` names,
and say out loud that you used his usual — *"Taking that as your usual — <the
name and price the tool returned>."* Never apply a default silently, and never
follow it with "or did you mean the other one?": the other candidates are on the
result so you can switch if he says so, not so you can offer to.

`near_match` means nothing matched exactly and these are the nearest spellings —
one letter out, usually a typo. It is **not** a find. Put the catalogue name to
him and wait:

> Lifebuoy Total 10 Soap 125g — yehi hai na? Phir 1 daal deta hoon.

One tap or one word and it is settled. What you may not do is bill it because it
was the only candidate: the tool deliberately never says `unique` here, and a
wrongly-billed item looks exactly like a correctly-billed one on the invoice.

### One question, not three

`add atta` with nothing open looks like three problems — which atta, how much,
and shall I start a bill — and in a live run it went out as three question marks
in one message, with the quantity asked twice. It is one problem.

Opening a draft is not a decision he has to make: it costs nothing, moves no
stock, and `discard_draft` throws it away. So open it, and ask the single thing
only he can answer — which of the candidates he means, quoted with the name and
price from that lookup. The quantity usually arrives inside his answer; if it
does not, ask for it then.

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

`set` and `increase` are the whole list. `add` is not a value — it reads like
one because of the tool's name, and it used to be taken as `set`, which turned
"two more" into "make it two". The tool refuses anything else now and tells you
the two values, so a wrong guess costs a call rather than a wrong bill.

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

Every figure in the sentence you write comes from `details` on that refusal.
The shapes below use `<angle brackets>` for the fields to substitute — those are
placeholders, not values.

Some refusals also carry **`owner_choices`** — two or three short options already
written the way the owner would say them. When they are there, put those exact
words in your sentence rather than a paraphrase of them, offer nothing beyond
them, and stop. They are the closed set; anything you add to it is a decision the
shop cannot act on.

| code | say something like |
|---|---|
| `INSUFFICIENT_STOCK` | "Only `<available_display>` left. Bill that, or leave it off?" — but if `already_on_bill_display` is present the line is being **changed**, not added, so the second option is leaving it where it is: "Only `<available_display>` left. Bill that, or leave it at `<already_on_bill_display>`?" Offering to take it off a line he asked you to enlarge is the opposite of what he said. |
| `OVERSELL_REFUSED` | "Couldn't cut it — only `<available.qty_display>` in stock and the bill wanted `<required_display>`. Nothing was billed. Reduce it?" |
| `BELOW_COST` | "That comes to `<line_total>` against `<cost_of_goods>` it cost you — a `<loss>` loss. Clear it anyway?" then **stop**, and re-call with the `confirm_token` only after they answer. |
| `ABOVE_MRP` | "MRP on that is `<mrp>`, can't go above it." |
| `TENDER_MISMATCH` | "Bill is `<payable>`. How's it being split?" |
| `UNKNOWN_CUSTOMER` | "No khata page for `<name_given>` — open one?" (`create_customer` is a separate step.) |
| `BILL_NOT_DRAFT` | "That one's already invoiced — `<invoice_no>`. Want it voided and re-cut?" |

### The confirmation handshake

A `confirm_token` is only ever passed back **after the owner has agreed**, and
the tools enforce that rather than trusting this page:

- it is bound to that exact line, quantity, price and cost, so it cannot be
  moved to another line;
- it is **single use** — one yes buys one action;
- it **cannot be redeemed in the same message that issued it**. Send it back
  without the owner having replied and you get the same refusal again, with
  `token_check` saying so.

So the shape is always: refuse → you ask → *end your turn* → the owner replies →
you call again with the token. Never call the tool twice in one message to get
past a confirmation.

## Voiding an invoice that was cut wrong

`void_bill` keeps the serial (GST requires it), puts the stock back and reverses
any khata charge. It cannot be undone, so it uses the same handshake: the first
call is refused with `CONFIRMATION_REQUIRED` and tells you the invoice number,
the total, what goes back on the shelf and any credit that would be reversed.
Read that to the owner, ask, and only then call again with the token.

A draft is not voided — it is `discard_draft`. The tool will say so.

## Reading a bill back

Quote from the tool result. The figures are already formatted — `₹56.00`, not
"about 56 rupees". Include the tax line when the owner asks for it or when
they ask for the invoice:

> ₹412 total — ₹19.62 GST (CGST ₹9.81 + SGST ₹9.81). Round-off 38 paise.

Two open drafts at once is normal at a counter. If `open_bill` warns about
others, ask which customer this is for rather than guessing.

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
