# Questions for BigMantra

The brief says: "Ping us with questions — knowing *what* to ask is part of the signal."
So these are graded. Ask sharp ones that show domain thinking, not clarifications the brief answers.

## Open

### From the domain model (2026-08-01)

**Q1 — Which GST rate regime should the seed data reflect?**
The brief says "packaged staples 5%, FMCG like chocolates/soaps 12–18%", which
describes the pre-22-September-2025 slabs. The rationalisation that took effect on
that date moved several of the named SKUs down — butter, biscuits and
detergents/soaps in particular. We have seeded to the brief's stated regime
(Amul Butter 12%, Parle-G 18%, Surf Excel 18%) and made the slab a per-SKU column
snapshotted onto each bill line, so a revision is one UPDATE and does not rewrite
history. **Should the demo show the current statutory rates instead?** Getting this
wrong in either direction looks like carelessness, so we would rather ask.

**Q2 — Is the shop a regular GST registrant or under the composition scheme?**
It changes the output materially. A composition dealer (turnover under ₹1.5 cr,
1% for a trader) **cannot collect GST from customers, cannot issue a tax invoice,
and must issue a *bill of supply* carrying the words "composition taxable person,
not eligible to collect tax on supplies"**. If the shop is under composition, the
PDF we generate should be a bill of supply with no CGST/SGST columns at all, and
"GST collected" on the analysis deck becomes "GST payable out of turnover". We
have built for a regular registrant issuing tax invoices, which we think matches
the brief's "a bill must show the tax breakup".

**Q3 — Does the shop claim input tax credit?**
This decides what "cost price" means, and therefore every margin number on the
analysis deck. We have taken the owner's "cost ₹12" at face value as
**tax-inclusive landed cost**, so margin = selling price − cost, both inclusive.
A dealer claiming ITC would want cost net of GST compared against the taxable
value, which produces different margins on the same transactions. Which one do you
want the deck to show?

**Q4 — Should a loose, exempt sale carry an HSN code on the printed bill?**
Rule 46 requires HSN on a tax invoice, and the 4-digit requirement applies below
₹5 cr turnover — but for a wholly exempt supply (loose rice, loose dal, salt) many
kirana bills print nothing at all, and strictly the document should then be a bill
of supply rather than a tax invoice. We store an HSN for every SKU including the
exempt ones, and currently print it. **Should a bill that is entirely 0%-rated be
issued as a bill of supply instead of a tax invoice?** In this catalogue that is a
realistic case: "5 kg rice and 2 packets of salt" is a completely zero-rated bill.

**Q5 — Round-off: on the invoice, or in the tender?**
We round the invoice grand total to the nearest rupee and carry the difference as
an explicit round-off line in [−₹0.49, +₹0.50], which is what a printed Indian
invoice does and keeps the tax figures untouched. The alternative some POS systems
use is to leave the invoice exact to the paisa and round only the cash tendered,
which keeps GSTR-1 clean but makes the printed total disagree with what was paid.
**Which behaviour do you expect to see in the demo?** Relatedly: should the
round-off apply to UPI/card tenders at all, where the exact paisa *can* be
collected?

**Q6 — What should happen to stock and to the khata when a finalized bill is voided?**
Our schema allows `finalized → void` and keeps the invoice number allocated (GST
requires the serial to remain accounted for). But a void needs to write reversing
stock movements, and if the bill was on credit, a reversing khata entry. **Is a
void the right model, or do you expect a credit note (which is what the law
actually contemplates for a supply already reported)?** A credit note is a separate
document with its own serial series, which is a bigger build.

**Q7 — Weighing tolerance on loose items.**
We hold loose stock in grams and refuse quantities that do not land on a whole
gram. Real counter scales read in 5 g steps and real sacks lose a little to
spillage and moisture, so the ledger and the physical sack *will* diverge over a
month. We model corrections as explicit `adjustment` movements with a mandatory
reason. **Do you want a periodic stocktake/reconciliation flow in scope, or is a
manual adjustment enough for this exercise?**

**Q8 — Multiple simultaneous draft bills.**
The brief's concurrency requirement implies two bills can be in flight. We allow
any number of open drafts per owner rather than constraining to one, which means
"add 2 more Maggi" is ambiguous if two drafts are open and the agent has to ask
which. **Is a single open draft per chat the expected model?** One draft would make
the flow simpler but would break the two-concurrent-bills scenario.

**Q9 — Is there ever an inter-state sale?**
We have modelled CGST/SGST *and* IGST columns with a `place_of_supply` on the bill,
because a kirana occasionally bills a customer registered in another state and
retrofitting IGST later would reshape the schema. The task is intra-state only, so
this is dead code today. **Worth demonstrating, or noise?**

**Q10 — What is `put ₹500 on Ramesh's credit`, exactly?**
Taken literally it is goods leaving on the book with no invoice cut, so we model it
as a first-class `charge` entry in the khata ledger: no bill, no tender row,
mandatory reason, its own idempotency key. **But that means ₹500 of stock walks out
untracked** — no `bill_items`, so no stock decrement, no GST, no HSN line. The
alternatives were (a) require a one-line bill, which forces a GST document for
something the owner did not invoice, or (b) treat it as an opening-balance style
adjustment. **Which do you mean — a pure ledger entry, or a bill that happens to be
paid on credit?** If it is the latter the example message is misleading, because
"put ₹500 on his credit" names an amount, not goods.

**Q11 — Should a write-off need confirmation, or just a reason?**
The brief's guardrail list says *"don't delete stock — confirm or refuse"*, so we
made damage / expiry / negative stocktake require an explicit acknowledgement flag
at the schema level, the same shape as the below-cost and overpayment guards. That
means every stocktake correction costs an extra confirmation turn. **Is a mandatory
reason enough for a routine stocktake, with the confirmation reserved for
damage/expiry?** We chose the stricter reading because two of the three guardrails
were already structural and the third being convention read as an oversight.

**Q12 — Which GST regime should the demo be in?**
Raised in Q1 for the *rates*; the same question applies to the *slab set*. We
restricted the storable slabs to the pre-22-Sep-2025 structure
(0 / 0.25 / 3 / 5 / 12 / 18 / 28) and deliberately excluded the post-reform 40%
demerit rate, because 28% and 40% have never been simultaneously lawful and a set
containing both would accept a combination that cannot exist. **If you would rather
see the current regime, it is a three-line change** — one constant and two CHECKs —
plus re-slabbing butter, biscuits and detergent in the seed.

### From the tool layer (2026-08-01)

**Q13 — Should a bare "put ₹500 on Ramesh's credit" ever move stock or raise a tax invoice?**
The brief names this intent literally, and it has no goods attached to it. We
record it as a khata `charge` entry with a mandatory reason, and the agent says
out loud that nothing was decremented and no invoice was cut. The alternative
reading is that the owner has *just handed over goods* and expects the shop to
work out which — which we will not guess at. **Is "credit only, no stock
movement, no invoice" the behaviour you want to see?** If the intent is really a
credit sale, the owner has to name the items and we build a bill.

**Q14 — How much should the agent volunteer when a guardrail is only *nearly* triggered?**
Our refusals are precise: below cost, above MRP, past a credit limit. But a sale
at 2% margin, or a customer at 95% of their credit limit, passes silently. A
shopkeeper's assistant arguably ought to mention both. We have not built
threshold warnings because they are a judgement call that belongs to the owner,
not to us — **is a "thin margin" nudge in scope, and if so at what threshold?**

**Q15 — Do you want an audit trail of *who* acknowledged an override?**
Below-cost sales, khata overpayments and stock write-offs all require an explicit
confirmation, and the flag is stored on the row. What is *not* stored is the
sentence the owner actually typed to approve it. For a dispute three months later
("I never said to sell those at a loss") the flag alone is thin. **Should the
owner's approving message be persisted against the override?** That is a privacy
and retention decision as much as a technical one, so we would rather ask.

**Q16 — Two customers at the counter: one draft per chat, or many?**
Related to Q8. We allow any number of open drafts and make the agent ask which
bill an item belongs to when there is more than one. It also refuses to close the
day while a draft is open, listing them. **Is that the flow you expect, or should
a second "make a bill" implicitly park or replace the first?**

**Q17 — Should a low-margin or zero-stock SKU be delisted automatically?**
We never deactivate a product on our own; `is_active` is only ever set by a
person. That means a discontinued line stays in `find_products` forever and keeps
showing up as "out of stock". **Do you want an explicit delist capability in
scope?** We left it out because "remove this product" is one keystroke away from
"delete stock", which the brief forbids, and we would rather have the boundary
somewhere obvious.

### From the harness (2026-08-01)

**Q18 — Who exactly is allowed to run the shop from Telegram, and is a group chat in scope?**
We treat the Telegram **user** id as the shop's identity and the **chat** id as the
conversation, so the owner keeps his standing preferences when he messages from a
group rather than a DM. The consequence is that a draft bill is scoped to the
person who opened it: in a group, the owner's son cannot add a line to the
owner's half-finished bill. For one shopkeeper that is the safe direction. **Do
you expect two staff at two tills to share one bill in progress?** If so it is a
shop-scope column on `bills`, which we would rather decide now than retrofit.

**Q19 — Should a redelivered message ever get a second reply?**
Telegram redelivers on network trouble. We drop the duplicate silently: the owner
already has the answer, and re-sending it would imply work happened twice. The
alternative reading is that the *first* reply may never have arrived — the crash
that caused the redelivery could have happened between the effect and the send.
We chose silence because a duplicate "₹412 billed, UPI" is worse at a counter
than a missing one the owner can ask about. **Would you rather the bot re-sent
the stored reply, marked as a repeat?**

**Q20 — What is the acceptable per-message cost, and should the bot say when it is thinking?**
Measured over a full live Telegram session on `claude-sonnet-5` — 37 model turns,
instrumented per turn rather than estimated: **$1.75 in total, so about $0.047 a
message**, call it ₹4. Latency p50 **7.2 s** to the first word, p90 19 s. Prompt
caching is already doing most of the work (cache reads p50 85k tokens a turn
against 4 tokens of fresh input), so the remaining spend is output, and output
length is the *only* thing that moves latency: tool execution is p50 **33 ms**,
and the slowest turns are simply the longest replies at roughly 110 tokens a
second. We show a typing indicator throughout and, past 11 seconds, one line
naming the current step. For a shop cutting sixty bills a day, at three or four
messages a bill, that is roughly **$10–12 a day**. **Is there a per-message or
per-day budget we should design to?** A cheaper model for lookups, a hard
`max_budget_usd`, and shorter default replies are the levers; which to reach for
depends on whether you care more about latency or spend.

**Q21 — How long should a conversation live before it is worth starting fresh?**
We persist the conversation session per chat indefinitely and only `/new` clears
it. A shopkeeper who never types `/new` accumulates a very long context, which
gets slower and more expensive and eventually compacts — measured, the context
reached **184k cached tokens** inside a single twenty-turn session. But `/new` is
not free either, and this surprised us: the **first turn after a reset is the
slowest turn in the run** — 16.5 s and 18.3 s of model time on two resets,
against 5–10 s for everything around them — because the CLI subprocess respawns
and re-primes the whole context. So resetting often trades a slowly-worsening
cost for a reliably bad turn at a moment the owner did not choose. Durable state
is unaffected either way — the books are in SQLite. **Would you want an automatic
fresh conversation at, say, each day's close?** It pairs naturally with
`close_day`, when the owner is not mid-sale and a slow turn costs nothing, which
is the one moment where the trade is clearly worth taking.


### From the artifacts layer (2026-08-01)

*Numbered Q15+ because the tool-layer block above reuses Q10–Q14; the duplication is worth fixing
when someone next tidies this file.*

**Q22 — Which copy marking do you expect on a counter sale?**
Rule 48(1) prescribes triplicate for a supply of goods — ORIGINAL FOR RECIPIENT / DUPLICATE FOR
TRANSPORTER / TRIPLICATE FOR SUPPLIER. In practice a kirana hands over one slip and the triplicate
rule bites on consignments moving under a delivery challan. We print a single copy marked
**ORIGINAL FOR RECIPIENT** on the default template, and all three marks on the branded one, so you
can see both. **Is one marked copy what you expect for over-the-counter retail?** This is the
compliance point on the invoice we are least sure of.

**Q23 — Is a printed "Authorised Signatory" block enough, or do you want a real DSC?**
Rule 46(q) requires a signature or digital signature, with a proviso for a document issued in
accordance with the IT Act. We print `For <shop> / Authorised Signatory` and state that the invoice
is computer-generated. **Do you consider that to satisfy the proviso, or should the demo show a
digitally signed PDF?** Signing is a different build — a key, a certificate and a signature
appearance — and it would change the "deterministic bytes" property the artifact hashes rely on.

**Q24 — Should the invoice's rate column be tax-inclusive or ex-tax?**
Our prices are MRP and MRP is inclusive, so the Rate column shows ₹62.00 for Amul Butter while the
Taxable value column shows ₹55.36. The arithmetic is right and a declaration explains it, but the
two columns visibly do not multiply out, and a reader who expects an ex-tax rate column will do a
double-take. The alternative is to print an ex-tax rate (₹55.36 × 1 = ₹55.36) and let the Total
column carry the MRP. **Which reads better to a shopkeeper's customers?** We chose inclusive because
that is the number on the packet and the number the customer hands over.

**Q25 — What should the analysis deck do when there is one day of data?**
A fresh shop's first week has one trading day. We refuse to draw a trend line through one point:
the chart becomes columns and the deck says *"Only one trading day in this period. There is no trend
to read."* on the title slide, the sales slide and the method slide. The alternative is to draw the
line anyway and let the reader judge. **Is honest-and-empty the right default for a demo**, or would
you rather we widened the default period until there is enough data to plot?

**Q26 — Should regenerating an invoice PDF be allowed at all?**
Today "send me that bill again" returns the file that was issued, which we think is right — the
serial is not redrawn and the bytes are identical because the renderer is deterministic. The tool
also exposes `regenerate=true`, which currently cannot succeed (it collides on the artifact's unique
key). **Is there a case where the owner should be able to force a rebuild** — a template change, a
corrected shop address — and if so, should the reissued document be marked as a duplicate?

**Q27 — Margin on the deck: gross, or after the tax you owe?**
Related to Q3. The deck's "Gross margin" is selling price less tax-inclusive landed cost, and a
footnote says input tax credit is not modelled. For a shop that *is* claiming ITC, that overstates
both cost and revenue by the tax inside each. **Do you want the deck to show a net-of-tax margin**,
which is the number an accountant would use, or the number the owner has in his head?

## Asked

- (date, question, answer)
