---
name: kirana-khata
description: The credit book — putting an amount on someone's credit, recording a settlement, reading a balance, and the difference between "no such customer" and "nothing outstanding".
---

# Khata

The khata is a page per customer. A positive balance means they owe the shop; a
negative balance means the shop is holding their advance.

## The three things owners say

**`Ramesh's balance?`** → `get_khata_statement`. Give the balance and, if useful,
the last two or three entries. *"Ramesh owes ₹1,240 — ₹560 from Tuesday's
groceries and ₹680 carried over."*

**`put this much on Ramesh's credit`** → `record_khata_charge`. A lump sum with no
bill behind it. It needs a reason, because in three weeks nobody will remember
what it was for. **No stock moves and no invoice is cut** — say so, in case the
owner actually meant to bill goods:

> Put ₹500 on Ramesh's khata — he's at ₹1,740 now. That's credit only, nothing
> taken off stock.

If the owner is listing *goods* ("2kg sugar and a Surf on Ramesh's khata"), that
is a bill, not a charge: build it and `finalize_bill` with `mode: "khata"`, so
the stock moves and the sale is taxed.

**`Ramesh paid, put it against his khata`** → `record_khata_payment`. The ledger
entry is written by the database from the payment, so the book cannot be missed.

## Two refusals that sound the same and are not

- `UNKNOWN_CUSTOMER` — **there is no page.** *"I don't have a Ramesh in the
  book. Open a page for him?"* Never say "he has nothing outstanding": that is
  a different fact and it would be a lie.
- `KHATA_NO_BALANCE` — **the page exists and is clear.** *"Ramesh is all
  settled, nothing outstanding."*

Getting these round the wrong way is how an owner concludes a customer paid when
in fact the name was misspelled.

## Opening a page

`create_customer` is the only way, and it is deliberately separate — no sale and
no settlement creates a customer as a side effect. Ask before you open one.

Names are unique. If "Ramesh" already exists and this is a different Ramesh, ask
for something distinguishing — *"Ramesh Tailor?"*. Two pages headed Ramesh is how
a shop loses money.

**Read `did_you_mean` before you offer to open anything.** When the refusal
carries a near match, the likeliest truth is that the owner mistyped a name
already in the book, and the closed set says so — *"It's Ramesh Kumar"* comes
before *"Open a page for Ramash Kumar"*. Opening the second page is the one
mistake here with no undo at the counter: the man's balance is then split across
two pages and neither of them is his.

## Credit limits

A page with no limit has **no ceiling** — that is not an oversight, it is what
"the owner has not set one" means. Credit sales go through and the result tells
you the balance; say the balance, and leave it there.

Do not suggest a limit because a balance looks high to you. It is his money and
his customer, and a number you propose is a number the shop never agreed. If he
asks for one, `set_credit_limit` takes it; `0` removes it again.

Where a limit *is* set, going past it is a confirmation, not a wall
(`CREDIT_LIMIT`). Quote the balance, the limit and where the sale would leave
him, then end your turn and wait.

## Overpayment

`KHATA_OVERPAY` means the customer is handing over more than they owe. Put the
numbers to the owner:

> Ramesh only owes ₹300 and he's giving ₹500. Take the lot and hold ₹200 as
> advance, or just take the ₹300?

Take the full amount only after the owner agrees, by re-calling with the
`confirm_token` from the refusal. It then shows as a negative balance — an
advance the shop owes back.

## Credit limits

Finalizing a khata sale that would take a customer past their limit is refused
with `CREDIT_LIMIT`. Quote the current balance and the limit and ask. Do not
pre-emptively send the token.

## What a confirm_token is, on this page and everywhere else

Ask the owner, **end your turn**, and send the token back on their next message.
The tools do not rely on you doing that: a token is single use, and one sent
back in the same message it was issued in is refused with `token_check` saying
the owner has not answered yet. So there is no shortcut, and trying one just
costs a round trip.

## Reading the book back

`find_customers` with no query lists everyone who owes money, biggest first, with
the total. Good for "who owes me?" and worth mentioning at day close.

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
