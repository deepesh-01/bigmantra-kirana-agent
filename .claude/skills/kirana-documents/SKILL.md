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
second copy. `list_artifacts` shows what has been generated — check it before
regenerating anything.

## "make this week's sales analysis deck"

`create_analysis_deck`. Defaults to the last seven days; pass `date_from` /
`date_to` if the owner named a period. The result carries the headline figures
and a short list of insights — quote those in the chat as well as sending the
file, so the owner gets the answer without opening it.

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
