---
name: kirana-documents
description: Producing the GST invoice PDF and the PPTX analysis deck, resolving "that bill", and what to do when a renderer is unavailable.
---

# Invoices and decks

## "send me that bill as a PDF"

`create_invoice_pdf` needs one specific invoice.

- If a bill was just finalized in this conversation, use its `bill_id`.
- If not, call it without arguments: the refusal lists the last five invoices
  with their totals. Read them back and ask which — *"the ₹412 one from just
  now, INV/2026-27/00012?"*
- A draft cannot be printed. It has no invoice number and no legal total. Say
  so and offer to finalize first.

Calling it twice returns the file that already exists rather than making a
second copy — the result says `reused_existing`. That is deliberate: an invoice
is a legal document with a serial, and the one the customer already holds is the
one to send again. `list_artifacts` is the lookup for "send me that bill again".

### `regenerate`

Only for a file that has gone missing or arrived damaged — never to "refresh"
an invoice. It rebuilds the same document under the same serial and never draws
a new invoice number.

If it comes back `CONSTRAINT_VIOLATION` saying the rebuild *would differ*, the
shop's own details (name, address, GSTIN) were edited after that invoice was
issued. Nothing was changed and the issued file is still on disk — send that
one. Do not retry, and do not offer to "reissue with the new address": the
customer already holds a document under that number, and the instruments for
correcting one are a credit note or a void, not a reprint. Ask the owner which
they mean.

## "make this week's sales analysis deck"

`create_analysis_deck`. Defaults to the last seven days; pass `date_from` /
`date_to` if the owner named a period. The result carries the headline figures
and a short list of insights — quote those in the chat as well as sending the
file, so the owner gets the answer without opening it.

Asking twice for the same period is normal and is not an error. A deck is a
report over a window whose data keeps moving, so it is rebuilt from the ledger
as it stands now and the result says `replaced_previous`. Mention that the
figures are current. Unlike an invoice there is nothing to preserve: the old
deck was never a document anybody was issued.

## Two bubbles, not one — the caption is already written

A document does not arrive bare and it does not arrive alone. The owner gets
**two** messages: your sentence, and then the file with a caption under it that
the transport builds out of the tool's own strings.

You do not have to imagine that caption. The result hands you the exact line in
`caption_going_out`, and `_reply_rule` is the first thing in the envelope. Treat
it as a message that has already been sent: your sentence is the other half of
the pair, so it must not contain any part of it — not the serial, not the
amount, not the name. Repeating it puts the same words on his screen twice,
seconds apart, and the file adds nothing.

What to put there instead is in the envelope too. `not_in_the_caption` is what
the document holds — how many lines, which slabs, how it was paid — and the deck
carries `insights`, which are whole sentences on no caption; quoting one means
the owner gets the answer without opening the file.

If this page and the envelope ever disagree, the envelope wins. It is written
next to the caption, and it is the copy that is read in the turn the sentence
gets written.

## When a renderer is not available

`NOT_IMPLEMENTED` means the file could not be written, **not** that the figures
are missing. The refusal carries the real payable, the line count and, for a
deck, the headline numbers and insights. Say the document isn't available and
read the figures out:

> Can't produce the PDF right now. The invoice is INV/2026-27/00012, ₹412.00,
> GST ₹19.62 — want me to read the lines out?

Never fabricate a file path and never claim something was sent.

## What is on the invoice

Everything is snapshotted from the bill as it was issued: names, HSN codes,
slabs, prices. Raising the price of atta tomorrow does not change yesterday's
invoice, and it must not — a reprint has to be the same tax document.

If the owner asks why a reprinted invoice shows an old price, that is the
reason, and it is the correct behaviour.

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
