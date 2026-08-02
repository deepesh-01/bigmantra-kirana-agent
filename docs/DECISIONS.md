# Decisions log

Every architectural call, with alternatives rejected and why. This is the raw material for the
README section BigMantra actually reads. Append as you go; reconstructing it later is lossy.

Format: **Decision** / Context / Alternatives considered / Why this one / Consequences.

---

## Domain layer (2026-08-01)

Full write-up in `docs/DOMAIN.md`. These are the calls, compressed.

### D1. Loose stock is held in **grams**, volume in **millilitres**, count in **pieces**

- **Context.** Loose sugar, rice, dal and atta are sold by weight. `products` needs a
  single integer `qty_on_hand_base` column, and every quantity in the system —
  bill lines, movements, reorder levels — has to resolve to it.
- **Alternatives.** (a) Kilograms as a `REAL`. (b) Kilograms as a scaled decimal
  (`qty_millikg`). (c) Milligrams. (d) A `qty` + `unit` string pair per row.
- **Why grams.** (a) reintroduces float drift into a column the oversell guard
  depends on; the no-floats-in-money rule applies to stock for identical reasons.
  (b) is grams with a worse name. (c) buys no quantity a kirana counter scale can
  weigh (best resolution ~1 g, most read in 5 g steps) and lengthens every logged
  number. (d) makes `SUM()` meaningless and pushes unit conversion into every
  query. 64-bit `INTEGER` means range is a non-issue — a 100 kg sack is 100 000.
- **Consequences.** All arithmetic is exact. "2kg sugar" and "500g sugar" hit the
  same pool. Display needs a formatter (`units.format_base`) because raw base
  units read badly ("60000" is 60 kg of atta). A `dimension`→`base_unit` CHECK
  makes a mass product stocked in ml unrepresentable.

### D2. GST rates stored in **basis points** as integers, not percent

- **Context.** `products.gst_rate_bp`; 5% is 500.
- **Alternatives.** (a) `REAL` percent (`5.0`). (b) `TEXT` slab label (`'5%'`).
  (c) An integer percent column. (d) A separate `gst_slabs` reference table with
  an FK.
- **Why basis points.** (a) is a float in the tax path — refused on principle, and
  concretely: the CGST half of the 5% slab is 2.5%, which is exactly 250 bp but
  not exactly representable in binary float. (b) requires parsing before every
  computation. (c) cannot express 2.5% or the 0.25% slab. (d) is a join for a
  value that never changes shape; the fixed set is enforced instead by
  `CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800))`, which makes "7% GST"
  unstorable while keeping the read a single column.
- **Consequences.** The whole tax engine is integer arithmetic. A rate revision is
  an UPDATE. Anything needing a display string calls `gst.bp_to_percent_str`.
- **Amended 2026-08-01 (audit).** The set originally also contained `4000` (40%).
  That is a *post*-22-Sep-2025 demerit rate while `2800` is pre-reform, and D10
  deliberately seeds the pre-reform regime, so the set was silently admitting a
  combination that has never been simultaneously lawful. 40% removed; see D23.

### D3. **Khata balance is derived**, never stored

- **Context.** "Ramesh's balance?" must be answerable, and must not drift.
- **Alternatives.** (a) `customers.balance_paise`, updated on every entry.
  (b) A stored `balance_after_paise` snapshot on each ledger row. (c) A
  periodically-rebuilt materialised balance table.
- **Why derived.** (a) drifts the first time any write path forgets to update it,
  and the failure is silent and permanent. (b) is defensible on an append-only
  table but SQLite cannot populate it from a `BEFORE INSERT` trigger (no `NEW`
  mutation), so it would have to be trusted from the caller — i.e. (a) with extra
  steps. (c) is a cache invalidation problem in exchange for nothing at kirana
  scale. `v_khata_balance` is `SUM(delta_paise)`; `v_khata_running` uses a window
  function for the per-entry statement view. A test asserts `customers` has no
  balance column.
- **Consequences.** Every balance read is an aggregate over that customer's
  entries — trivially fast at this scale, indexed by `(customer_id, id)`. The
  ledger is append-only by trigger, so history is auditable. Note the same
  argument was *not* applied to stock (see D4) and the asymmetry is deliberate.

### D4. Stock keeps a **trigger-guarded cache** on `products`, khata does not

- **Context.** The oversell guard has to be a database constraint, and a CHECK
  cannot reference an aggregate over another table.
- **Alternatives.** (a) Derive stock purely from movements, like khata, and check
  oversell in application code. (b) Cache `qty_on_hand_base` and update it from
  application code. (c) Cache it and let only a trigger write it.
- **Why (c).** (a) loses the DB-level oversell guard, which is exactly the thing
  the brief says must not live in the prompt or in a read-then-write. (b) is the
  drift problem from D3. (c) gets both: `CHECK (qty_on_hand_base >= 0)` and
  `CHECK (balance_after_base >= 0)` are real constraints, while
  `trg_products_qty_is_ledger_derived` aborts any direct write. `v_stock_drift`
  proves cache and ledger agree and is asserted empty in the tests.
- **Consequences.** Each movement also validates `balance_after_base` against the
  *previous* movement, making the ledger a chain that is O(log n) to extend.

> **CORRECTED 2026-08-01 (audit).** This entry originally said a `_guard` flag
> table "is needed" and that the flag "cannot leak". Both claims were weaker than
> they read. The mechanism did work — a `SIGKILL` mid-transaction left the flag
> clean — but the flag table was itself unprotected: three statements could raise
> it, write `qty_on_hand_base` directly and lower it again, so the guard could be
> stepped around rather than broken. `_guard` has been **removed**. See **D15**
> for the replacement, which validates the *value* against the ledger instead of
> trusting a flag. The entry also called the chain "tamper-evident"; the insert
> trigger only compares against the highest-id movement, so a row inserted with
> an explicit lower rowid satisfies it. `v_stock_chain_break` (D19) is what
> actually makes it evident. Two further gaps this entry implied were closed and
> were not: a product could be INSERTed holding stock outside the ledger (D18),
> and stock could be destroyed with no acknowledgement (D20).

### D5. **MRP is tax-inclusive**; tax is derived by subtraction

- **Context.** Indian retail MRP includes all taxes. Amul Butter ₹62 at 12% is not
  ₹69.44.
- **Alternatives.** (a) Assume all prices are exclusive and add tax (the common
  bug). (b) Assume all prices are inclusive, hard-coded. (c) A per-product flag,
  with tax computed as `round(taxable × rate)` after back-computing the taxable
  value.
- **Why a flag plus subtraction.** (b) breaks the moment a supplier invoice or a
  B2B line has to be priced ex-tax, so `products.price_is_tax_inclusive` (default 1)
  is a real column. Within (c), rounding *both* the taxable value and the tax
  independently makes them disagree with the gross on roughly half of all lines,
  so the bill total would differ from the printed MRP by a paisa. Computing
  `taxable = round_half_up(gross × 10000, 10000 + rate_bp)` and then
  `tax = gross − taxable` guarantees `taxable + tax == gross` exactly.
- **Consequences.** The customer always pays exactly quantity × MRP. The invariant
  is brute-forced in the tests across every slab for every price ₹0.01–₹100.00.
  `bill_items` carries a CHECK enforcing it at rest.

### D6. Rounding: **half away from zero, per line, then sum; round-off at the invoice**

- **Context.** Where the rounding happens changes the total, and an invoice whose
  columns do not add up is not defensible.
- **Alternatives.** (a) Banker's rounding. (b) Round only at the invoice total.
  (c) Round per line but recompute the invoice tax from the invoice taxable total.
  (d) Absorb the sub-rupee remainder into the tax figures instead of showing a
  round-off line.
- **Why this one.** (a) is not what Indian invoices or CGST s.170 do, and an
  auditor checking one line by hand would find it wrong. (b) makes a per-line tax
  breakup — which rule 46 requires — impossible to print consistently. (c) makes
  the HSN summary disagree with the line items by a paisa or two. (d) makes the
  GSTR-1 tax total disagree with the invoice, which is the one number that must
  match. So: one rounding at the line value, one at the line tax split, plain sums
  to the invoice, then a visible `round_off` line in `[−0.49, +0.50]`.
- **Consequences.** `bills.round_off_paise` has exactly that CHECK, and
  `total_payable_paise % 100 = 0`. `compute_bill()` asserts the reconciliation
  invariant on every call. The odd paisa of an odd line tax goes to CGST — a house
  convention, documented, since the law is silent below the rupee.

### D7. Draft and finalized bills are **structurally different rows**, not a boolean

- **Context.** "A bill builds over several messages and only decrements stock on
  finalize."
- **Alternatives.** (a) `is_final` boolean. (b) `status` enum with app-level
  checks. (c) Two tables, `bill_drafts` and `bills`.
- **Why a status enum plus a NULL-shape CHECK.** (a) and (b) both permit a row
  that looks final but is half-populated, and both rely on every reader
  remembering to filter. (c) duplicates a dozen columns and makes "finalise" a
  cross-table copy that can partially fail. Instead a single CHECK gives the two
  states different column sets: a draft *cannot* hold an invoice number, a
  finalise timestamp or any total; a finalized row *must* hold all of them. Code
  that forgets to check status gets a `NULL`, not a plausible number. The draft
  working figure lives in `v_draft_bill_totals` with columns named `provisional_*`.
- **Consequences.** Finalise is one `UPDATE` that trips five validation triggers at
  once (has-items, totals reconcile, payments reconcile, day not closed, legal
  transition). Drafts are deleted, finalized invoices are voided — GST requires the
  serial to stay accounted for. A strict finalise ordering is required and is
  documented in `docs/DOMAIN.md` §6 with a reference implementation in the tests.

### D8. Idempotency keys are **UNIQUE in the database**, in six places

- **Context.** Telegram redelivers updates; a retried finalise must not double-bill.
- **Alternatives.** (a) An in-memory set of seen update ids. (b) A "have I seen
  this?" SELECT before the write. (c) A central `idempotency_keys` table only.
- **Why (c) plus per-table UNIQUE columns.** (a) dies with the process, and the
  brief requires surviving a restart. (b) has a race window between the read and
  the write that two redeliveries arriving together will find. The central table's
  PRIMARY KEY makes the replay collide *inside the same transaction as the effect*,
  and `stock_receipts`, `payments`, `bills`, `day_closures` and `artifacts` each
  carry their own UNIQUE `idempotency_key` so a bug that bypasses the central table
  still cannot double-apply.
- **Consequences.** The tool protocol is INSERT-then-catch-IntegrityError, not
  check-then-act. `request_fingerprint` distinguishes a genuine replay from the
  same key with a different payload, which is a client bug and must be reported
  rather than answered with a stale result.

### D9. Writers take the write lock up front (`BEGIN IMMEDIATE`)

- **Context.** Two bills, or a sale plus a stock-in, in flight at once.
- **Alternatives.** (a) Default deferred `BEGIN`. (b) A process-wide Python lock.
  (c) Serialise all writes through a single queue/thread.
- **Why IMMEDIATE.** With a deferred `BEGIN`, both connections start as readers and
  then try to upgrade; the loser gets `SQLITE_BUSY` and **cannot wait**, because it
  holds a read snapshot the winner must invalidate — the busy handler is bypassed
  and you get `database is locked`. `BEGIN IMMEDIATE` makes the second writer queue
  on `busy_timeout` instead. (b) does not survive multiple processes and is a lie
  the moment a migration or a shell touches the file. (c) is real but a much bigger
  change for a single-shop workload.
- **Consequences.** Solved once in `db.py`, not per tool. `read_only()` is a
  separate context manager so reporting cannot hold the write lock while the model
  thinks. Verified by a two-thread test asserting no lost updates and no drift.

### D10. Seed slabs follow the **brief's stated regime**, flagged rather than silently chosen

- **Context.** The brief says "packaged staples 5%, FMCG like chocolates/soaps
  12–18%". A GST rate rationalisation on 22 September 2025 moved several of those
  items (butter, biscuits, detergents/soaps) down to 5%.
- **Alternatives.** (a) Seed post-reform rates. (b) Seed the brief's rates silently.
  (c) Seed the brief's rates, document the divergence, and ask.
- **Why (c).** The brief is the rubric; contradicting it without saying so reads as
  an error rather than a judgement. Seeding post-reform rates silently would make
  every worked example in the README disagree with the brief's own framing.
- **Consequences.** `docs/QUESTIONS_FOR_BIGMANTRA.md` carries the question.
  `bill_items` snapshots the slab, so a rate revision is one UPDATE per product and
  does not rewrite history. Two genuine corrections to the brief's summary framing
  *were* applied, because they are wrong under both regimes: **loose sugar is 5%,
  not 0%** (1701 has no pre-packaged carve-out) and **packaged Tata Salt is 0%, not
  5%** (2501 is nil, all types).

### D11. `customers.normalized_name` is UNIQUE

- **Context.** "Ramesh paid ₹300" has to resolve to one ledger.
- **Alternatives.** (a) Allow duplicate names and disambiguate at read time.
  (b) Require a phone number as the identity.
- **Why unique.** A paper khata book has one page per name; two pages headed
  "Ramesh" is how a shop loses money. Forcing disambiguation at *creation*
  ("Ramesh Tailor") turns every later lookup into a single-row answer instead of a
  guess. (b) is stricter than reality — plenty of khata customers never give a
  number.
- **Consequences.** Creating a second "Ramesh" fails, and the agent must ask for a
  distinguishing name. That is the right moment to ask, not mid-settlement.

### D12. Cost price is **tax-inclusive landed cost**

- **Context.** "50 packets of Maggi came in, cost ₹12, MRP ₹14." The below-cost
  guard needs a comparable pair.
- **Alternatives.** (a) Cost ex-GST, compared against the line's taxable value
  (correct if input tax credit is being claimed). (b) Cost inclusive, compared
  against the line's gross.
- **Why (b).** It is what the owner means by "cost ₹12", and margin = ₹2 is the
  number he has in his head. (a) is the right answer for a registered dealer
  claiming ITC and would change the margin figures on the analysis deck.
- **Consequences.** `bill_items.cogs_paise` is compared against `gross_paise` in the
  below-cost CHECK. Listed as an open question for BigMantra, since whether the
  shop claims ITC is not stated in the brief.

### D13. Below-cost sale is refused by CHECK unless explicitly acknowledged

- **Context.** "Don't sell below cost — confirm or refuse."
- **Alternatives.** (a) A hard CHECK with no escape. (b) A warning in the tool
  response. (c) A report the owner can run afterwards.
- **Why an acknowledgement flag.** (a) is wrong — clearing near-expiry stock at a
  loss is normal retail. (b) and (c) are the "vibes" the brief warns against; the
  line still gets written. `CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)`
  makes the loss-making line *unrepresentable* until someone sets the flag, so the
  confirmation is structural. The same pattern is reused for khata overpayment
  (`payments.overpay_ack`).
- **Consequences.** The tool layer must surface the refusal to the model, which
  asks the owner, which re-calls with the acknowledgement. `v_below_cost_sales`
  reports what was consciously allowed through.

> **CORRECTED 2026-08-01 (audit).** The CHECK was real but the input was not.
> `cogs_paise` was supplied by the caller, so passing `cogs_paise = 0` satisfied
> `gross_paise >= cogs_paise` and walked straight past the guard — and then
> `v_below_cost_sales`, which compares the same two columns, never showed the
> line either. `cogs_paise` is now **derived by CHECK** from
> `cost_paise_snapshot`, `qty_base` and `price_basis_base_qty` (D17), so there is
> no value to pass. The claim in this entry that the pattern "is reused for khata
> overpayment" is correct; the third member of the brief's guardrail trio,
> "don't delete stock", was *not* structural and is now (D20).

---

## Domain layer, second pass (2026-08-01) — after the adversarial audit

D14–D23 come out of an adversarial audit of the schema. Each one closes a place
where `docs/DOMAIN.md` claimed a guarantee the code did not deliver. The audit
also confirmed what *did* hold — GST arithmetic exact under `Fraction`
brute-force over 160k inclusive-line cases and 30k random bills, all 15 HSN/slab
pairs correct, concurrency exact under three OS processes, crash-mid-finalise
rolling back clean, finalized bills genuinely immutable, no floats anywhere in
money or stock — and none of that was touched.

`schema.sql` was edited **in place** rather than extended with `0002_*.sql`,
because the schema has never shipped: there is no database whose history has to
survive. `python -m kirana.migrate --reset --seed` is the documented path, and
`migrate.py`'s checksum makes an out-of-date database an error rather than a
silent divergence. Once this ships, that stops being true.

### D14. Finalise **is** the stock decrement — a trigger, not step 4 of a convention

- **Context.** `DOMAIN.md` documented a four-step finalise order and called
  "stock moves only on finalise" *structural*. It was not: nothing tied
  `bill_items` to `stock_movements`. Three failures were reachable and none was
  detectable afterwards, because in all three the cache and the ledger agree with
  each other and are wrong relative to the bill — which is the only thing
  `v_stock_drift` compares. (a) Skip the step: a finalized tax invoice exists for
  goods that never left the shelf. (b) Run it twice: stock double-decrements.
  (c) Post the wrong quantity: accepted. This is hard parts #2, #4 and #5 at once.
- **Alternatives.** (a) Leave it a convention and test the tool harder — the tool
  is not the only writer, and a convention tested in one place is not a rule.
  (b) A `BEFORE UPDATE` trigger that *validates* movements the caller wrote —
  ordering problem: the caller must write them after the status flip, because the
  flip is what authorises them. (c) A stored procedure — SQLite has none.
  (d) Derive the movements from `bill_items` in an `AFTER UPDATE OF status`
  trigger, and delete the step from the caller.
- **Why (d).** It removes the failure mode rather than policing it. There is no
  step to skip, no step to repeat, and no quantity to get wrong — the trigger
  reads the same `bill_items` rows the invoice was computed from.
  `UNIQUE (bill_id, product_id)` guarantees each product appears once, so reading
  `products.qty_on_hand_base` inside the `INSERT … SELECT` cannot race the per-row
  `AFTER INSERT` trigger that updates it. Belt and braces on top: a partial
  `UNIQUE (ref_id, product_id) WHERE movement_type='sale' AND ref_type='bill'`,
  and `trg_stock_movement_sale_matches_bill_line`, which refuses any sale
  movement whose product/quantity the bill does not carry — so even a caller
  deliberately writing movements cannot write wrong ones.
- **Void is symmetrical.** The audit only named finalise, but voiding had exactly
  the same three failures, and leaving one structural and the other conventional
  would be the kind of inconsistency a reviewer notices. `trg_bills_void_returns_
  stock` writes the `sale_reversal` rows, with its own partial unique index and
  `trg_stock_movement_reversal_bill_must_be_void`.
- **Consequences.** The finalise contract is now **three steps**: draw the invoice
  serial, insert the payments, flip the status. The tool layer's `finalize_bill`
  and `void_bill` lost their stock loops. Rollback is precisely two mechanisms and
  the docs now say so: SQLite's `ON CONFLICT ABORT` unwinds the statement (so the
  bill stays a draft when the oversell CHECK fires *inside a trigger*), and
  `db.transaction()` unwinds the invoice serial and the payments. Neither alone
  is enough. `bills.finalized_by` was added so the ledger keeps an actor now that
  the caller no longer writes those rows.

### D15. The stock-cache guard validates the **value**, not the writer — `_guard` deleted

- **Context.** D4's guard trusted a one-row `_guard` flag that the movement
  trigger raised around its own UPDATE. The mechanism was sound under crash, but
  the flag table had no protection of its own: `UPDATE _guard SET active=1;
  UPDATE products SET qty_on_hand_base=…; UPDATE _guard SET active=0;` walked
  through it.
- **Alternatives.** (a) Protect `_guard` with triggers — turtles all the way down;
  whatever protects the protector has the same problem. (b) Keep the flag and
  document the risk. (c) Drop the flag and have the `BEFORE UPDATE` trigger
  compare the proposed value against `SUM(delta_base)` for that product.
- **Why (c).** By the time the movement trigger runs its UPDATE, the movement row
  is already inserted, so the `SUM` includes it and the legitimate write passes.
  Every other writer is proposing a number the ledger does not support. There is
  nothing to forge because there is no token — the guard is a statement about the
  data, not about the caller.
- **Consequences.** One `SUM` over one product's movements per stock change,
  indexed by `(product_id, id)`; negligible at kirana volume. Deliberately the
  *same* expression `v_stock_drift` uses, so the guard and the drift report cannot
  disagree about what the ledger says. The `_guard` table is gone from the schema
  and from the table list.

### D16. The ad-hoc khata charge is a **first-class ledger entry**, not a forbidden one

- **Context.** The brief's literal example `put ₹500 on Ramesh's credit` had no
  sanctioned path. `payments` refuses `mode='khata'` without a `bill_id` (that
  combination means "settling khata with khata"), and `DOMAIN.md` said "never
  insert `khata_entries` directly" — a prohibition the schema did not enforce,
  since `ux_khata_payment` is partial (`WHERE payment_id IS NOT NULL`) and a
  manual charge sails past it, unconstrained and with no replay protection.
- **Alternatives.** (a) Relax the `payments` CHECK so `mode='khata'` with no bill
  means an ad-hoc charge. (b) A separate `khata_charges` table. (c) Sanction the
  direct `khata_entries` insert and constrain it. (d) Require a one-line bill —
  force every credit to be invoiced.
- **Why (c).** (a) models "no money moved and no goods were invoiced" as a
  *tender* row, which then shows up in payment reports and the day's split as a
  payment that never happened. (b) duplicates the ledger for one case. (d) is
  wrong about the shop: goods do go out on the book without an invoice, and
  forcing a fake bill would also force a fake GST document. So the entry is
  direct, and the constraints make its shape the only shape:
  `entry_type='charge'` with `payment_id IS NULL` requires `bill_id IS NULL`, a
  non-empty `reason`, and a non-null `idempotency_key` (UNIQUE) — it is reachable
  straight from a Telegram message, so a redelivery must collide at the database
  like every other mutation.
- **Consequences.** Two complementary CHECKs make the *other* three cases
  unforgeable: `entry_type='payment'` requires a `payment_id`, so money cannot
  leave the khata without a tender row and the day's cash/UPI split cannot miss
  it; and a `bill_id` requires a `payment_id` unless the entry is an
  `adjustment`, so a hand-written charge cannot claim to be a credit sale. The
  `adjustment` exception exists for the reversal a void writes. This was
  coordinated with the tools layer, which implemented the same shape.

### D17. Every money column on a bill line is **derived by CHECK**

- **Context.** The schema enforced only the reconciliation identity
  `taxable + tax = gross`, which any self-consistent set of wrong numbers
  satisfies. A 0%-slab loose-rice line carrying ₹9.46 of CGST and ₹9.46 of SGST
  was accepted, and would then propagate into the HSN summary, the invoice PDF and
  GSTR-1. Separately, `cogs_paise = 0` defeated the below-cost guard (D13).
- **Alternatives.** (a) Trust `gst.py` and test it hard — it *is* tested hard, and
  it is not the only writer. (b) `GENERATED ALWAYS AS … STORED` columns — cleaner
  in principle, but it changes the insert contract for every caller and loses the
  ability to detect a caller that computed something different. (c) CHECK
  constraints transcribing the same formulae.
- **Why (c).** GST is the one rule in this system with an exact integer answer, so
  it is the one a reviewer will most expect to see as a constraint. Keeping the
  columns writable and *checking* them means a caller whose arithmetic disagrees
  with `gst.py` fails loudly at the point of divergence rather than silently
  writing a second opinion. The identity
  `round_half_up(a,b) == (2a+b)/(2b)` for non-negative operands makes each formula
  a one-line integer expression, so the SQL is a literal transcription of
  `money.div_round_half_up` rather than a re-derivation.
- **Consequences.** Given quantity, price, basis, discount, slab and direction,
  every one of `line_value / gross / taxable / cgst / sgst / igst / cogs` has
  exactly one legal value. A 0% line cannot carry tax. The odd paisa must go to
  CGST. `cogs_paise = 0` is unrepresentable. And `unit_price_paise <=
  mrp_paise_snapshot` closes the matching hole on the other side: `products`
  carried an MRP ceiling but a bill line could override it, which
  `DOMAIN.md` had claimed was enforced. Overflow is not a concern: the largest
  intermediate is ~2×10¹³ against a 64-bit column.

### D18. A product is **born with zero stock**

- **Context.** `INSERT INTO products` with a non-zero `qty_on_hand_base` created
  phantom stock: `v_stock_drift` showed `drift_base=500`, the read path reported
  it as sellable, and the oversell guard — which chains off the ledger — said
  there was none. There was a `BEFORE UPDATE` guard and no `BEFORE INSERT` one.
  The brief's `new item:` capability makes this reachable from a chat message.
- **Alternatives.** (a) `DEFAULT 0` and hope. (b) Drop the column from the insert
  contract by making it `GENERATED`. (c) A `BEFORE INSERT` trigger refusing a
  non-zero value.
- **Why (c).** (a) is what was there. (b) conflicts with D4's need for a real
  column the oversell CHECK can reference. (c) states the rule where the rule is
  broken, and the message tells the caller what to do instead: post an `opening`
  or `receipt` movement. The seed already did exactly that, which is why the seed
  was never wrong.

### D19. `v_stock_chain_break` — the chain is now tamper-**evident**

- **Context.** D4 called the balance chain tamper-evident. The insert trigger
  compares the new row against the movement with the **highest id** for that
  product, so a writer supplying an explicit lower rowid satisfies it and still
  lands the row mid-chain, where its balance no longer follows from its actual
  predecessor. `v_stock_drift` does not catch it — the cache still equals
  `SUM(delta_base)`.
- **Alternatives.** (a) Refuse explicit rowids — SQLite cannot express that in a
  trigger without an `INSTEAD OF`, which is views-only. (b) Hash-chain each row
  into the next — real tamper-proofing, and disproportionate for a shop till.
  (c) A second audit view that recomputes the chain with `LAG`.
- **Why (c).** The two views now audit the ledger from both directions:
  `v_stock_drift` compares the cache against the sum, `v_stock_chain_break`
  compares each row against its predecessor. Both must always be empty, and both
  are asserted after every scenario. A test deliberately breaks the chain to prove
  the view fires — a "must always be empty" view nobody has ever seen fire is not
  evidence of anything.

### D20. Destroying stock takes an acknowledgement flag, like the other two guardrails

- **Context.** The brief's §7 names three guardrails: don't sell below cost, don't
  delete stock, don't settle a khata that doesn't exist. Two were structural
  (`below_cost_ack`, `overpay_ack`); "don't delete stock" was the sentence "there
  is no delete-stock tool" in a tool description.
- **Alternatives.** (a) Leave it as convention. (b) Refuse write-offs entirely.
  (c) `write_off_ack`, matching the existing pattern.
- **Why (c).** (b) is wrong about retail — damage and expiry are real. (a) is the
  "vibes" the brief warns against, and it read strangely next to two siblings that
  were enforced. `CHECK (delta_base > 0 OR movement_type = 'sale' OR write_off_ack
  = 1)`: any outbound movement that is not a sale needs the flag. A sale is
  excluded because the bill is the acknowledgement.
- **Consequences.** A schema-level breaking change for the tool layer's
  `adjust_stock`, which now sets the flag from an owner confirmation rather than
  defaulting it. Receiving stock is untouched — the guardrail is about stock
  leaving.

### D21. `in_progress` keeps its lease rather than leaving the enum

- **Context.** `idempotency_keys` permitted a committed `in_progress` row with no
  recovery path: every replay collided on the primary key with nothing to return,
  so the key was permanently wedged. Under the documented protocol that state is
  unreachable — the row is inserted and moved to a terminal state inside one
  transaction — so a visible one is either a live writer or crash debris.
- **Alternatives.** (a) Drop `'in_progress'` from the enum, since it should never
  be committed. (b) Keep it and add a lease plus a written reclaim rule.
- **Why (b).** (a) is tidier but throws away information the tool layer actually
  uses: an `in_progress` row lets it distinguish "an identical request is running
  right now, wait" from "the last attempt crashed, retry". Collapsing those into
  one answer is worse than carrying the state. So `lease_expires_at` defaults to
  `now + 300 s`, far longer than any transaction here, and `v_idempotency_stale`
  lists precisely the rows past their lease. The reclaim is a **query, not a
  convention**: delete and re-insert. `CHECK (status <> 'failed' OR error_json IS
  NOT NULL)` was added at the same time for symmetry with the `succeeded` CHECK.

### D22. Transaction *kind* is tracked on the connection

- **Context.** `db.transaction()` nested inside `db.read_only()` succeeded, wrote
  nothing, raised nothing and was silently rolled back — it flattened on
  `conn.in_transaction` without asking what kind of transaction was open, so the
  writes joined the read snapshot and `read_only()` rolled them back on exit. The
  caller was told the write happened. `DOMAIN.md` told callers to wrap every
  report in `read_only()`, which is exactly the setup for this.
- **Alternatives.** (a) Make `read_only()` commit instead of rolling back — no,
  the rollback is the point. (b) A `threading.local` stack of open blocks — works
  until two connections are used from one thread, which the concurrency tests do.
  (c) Track the kind on the connection object.
- **Why (c).** The state belongs to the connection, not the thread.
  `sqlite3.Connection` accepts neither attributes nor weak references, so a thin
  subclass is installed as the connection `factory`. Rules: write-in-write
  flattens, read-in-write is allowed (a mutating tool reads its own uncommitted
  work), **write-in-read raises**, and a transaction this module did not open
  raises too, because its kind is unknown and joining it is a guess.
- **Consequences.** `db.TransactionKindError`. The failure now happens at the
  point of the mistake instead of being invisible.

### D23. Smaller calls made in the same pass

- **`get_connection(path)` is keyed by the resolved path.** It previously ignored
  its argument entirely and returned the thread's first connection, so a tool or
  test pointed at a second database silently read the first.
- **`assert_reconciles()` raises `ValueError`.** It was an `assert`, so it vanished
  under `python -O` — and a garbage bill passed there. A tax engine whose only
  runtime correctness check depends on an interpreter flag is not a tax engine.
  `compute_bill(round_to_rupee=False)` also runs it now, with only the whole-rupee
  clause relaxed; it previously skipped the check entirely and returned a total the
  `bills` CHECK then rejected with an unrelated message. A subprocess test runs the
  check under `-O` after first proving `-O` is in effect.
- **The slab set is one regime, not a union.** `4000` (40%) is post-22-Sep-2025;
  `2800` (28%) is pre. D10 deliberately seeds the pre-reform regime, so admitting
  both would accept a combination that has never been lawful. 40% is removed from
  `GST_SLABS_BP` and from both CHECKs; switching regime is now a three-line change.
- **The draft branch of the `bills` CHECK lists every money column.** It omitted
  the CGST/SGST/IGST and discount totals, so a draft could carry bogus tax. The
  *finalized* branch was also missing NOT NULL on the component totals, which
  mattered more than it looked: `trg_bills_finalize_totals_reconcile` compares with
  `<>`, and `NULL <> x` is `NULL`, so a NULL component total slipped past the whole
  reconciliation check.
- **"Settle a customer who doesn't exist" now says the right thing.** The FK on
  `payments.customer_id` is real, but SQLite runs the AFTER INSERT triggers — and
  therefore the settlement-needs-balance check — before the FK surfaces, so the
  refusal read *"customer has no outstanding khata balance to settle"*. A model
  reading that would tell the owner "Ramesh has nothing outstanding" when there is
  no Ramesh: the opposite answer. A BEFORE trigger on `payments` now runs first.
- **An inactive customer takes no new credit but can always pay.** Deactivating a
  khata page means "no more credit", not "the debt is forgiven", and a customer
  must be able to settle an account closed to further borrowing. Charges and
  openings are refused; settlements are untouched.
- **`owner_prefs` of type `sku` is referential.** `default_brand_atta =
  'AASH-ATA-5KG'` (typo) was stored happily and then failed to resolve every time
  the owner said "atta". A trigger rather than an FK, because `pref_value` is a
  general-purpose TEXT column.
- **The seeded GSTIN is obviously synthetic.** `27AABCU9603R1ZM` is the sample that
  circulates in every tutorial and belongs to a real registration; on an invoice it
  reads as a copied credential. Now `27XXXXX0000X1Z5`, which still passes the GLOB
  format CHECK.
- **Drafts are not stock reservations, and nothing reaps them.** A failed finalise
  leaves an editable draft; the goods stay sellable to whoever walks in next, which
  is correct for a counter. `v_stale_drafts` surfaces them with an age so the owner
  can be told rather than having work in progress silently deleted.
- **Integral floats are accepted, fractional ones are not — and that is deliberate.**
  STRICT stores REAL `12.0` into an `INTEGER` column as `12` and raises on `12.5`.
  JSON tool arguments arrive as floats, so this is the wanted behaviour; documented
  in `DOMAIN.md` §12 rather than worked around, with the note that the guard is
  "losslessly integral", not "is an `int`".

---

## Tool layer (2026-08-01)

Full write-up in `docs/TOOLS.md`. These are the calls, compressed. 27 tools in
6 skills, plus `read_skill` outside them; the surface is the graded artifact, so
the alternatives matter as much as the choices.

> **Numbering — moved to a reserved band, 2026-08-01, after audit #2.**
>
> This block was originally D14–D29, which collided head-on with the domain
> layer's second pass (also D14–D23). Both `schema.sql:680` and `DOMAIN.md:474`
> cited "D16" while two different D16s existed, so a reviewer following the
> reference had no way to land in the right place — in a document whose entire
> purpose is that the reasoning can be followed.
>
> The tool layer is the block that moved, because the domain numbers are cited
> from outside this file and these were not.
>
> It moved to **D100+** rather than to the next free number, and that is
> deliberate. Four sub-teams append to this file concurrently; sequential
> numbering is what produced the collision in the first place, and the artifacts
> and harness second passes had already taken D49–D57 while this pass was being
> written. A reserved band cannot be walked into by the next appender. Anyone
> adding a tool-layer decision should take D121 onward.
>
> | was | is | | was | is |
> |---|---|---|---|---|
> | D14 | **D100** | | D22 | **D108** |
> | D15 | **D101** | | D23 | **D109** |
> | D16 | **D102** | | D24 | **D110** |
> | D17 | **D103** | | D25 | **D111** |
> | D18 | **D104** | | D26 | **D112** |
> | D19 | **D105** | | D27 | **D113** |
> | D20 | **D106** | | D28 | **D114** |
> | D21 | **D107** | | D29 | **D115** |
>
> D116–D120 are the fixes from audit #2. **D24–D29 are retired numbers** — they
> belonged to this block and nothing occupies them now. Every remaining "D16" in
> the repository (`schema.sql`, `DOMAIN.md`) resolves uniquely to the domain
> layer's D16, the ad-hoc khata charge, which is what both were always pointing
> at. The harness layer's D53 cites "D18 revised", meaning the old tool-layer
> D18, now **D104**.

### D100. Tool granularity: **one meaningful state change, or one meaningful question**

- **Context.** The brief says "how thin each tool should be… is the thing we're
  evaluating", and names the failure: a tool that swallows a whole request makes
  the model a passenger.
- **Alternatives.** (a) Intent-shaped tools (`handle_billing_request(text)`).
  (b) CRUD-shaped tools (`insert_bill_item`, `get_product_field`). (c) One tool
  per shopkeeper act, batched where the act itself is plural.
- **Why (c).** (a) moves the reasoning into our code — the automatic fail. (b) is
  round trips without decisions: the model spends turns assembling a row and
  still never gets to choose anything. (c) puts a joint everywhere a shopkeeper
  would see a distinct act, and nowhere else.
- **Batching is not coarsening.** `find_products` takes a *list* of queries and
  `add_bill_lines` a *list* of lines, because "2kg sugar, 1 atta, 4 Maggi,
  1 butter" is one act at the counter. The model still chose every SKU and every
  quantity. A tool is coarse when it takes over reasoning, not when it takes a
  list.
- **Consequences.** 27 tools, ~4 kB of schema. Two shapes fell out of the rule
  and are worth naming: there is **no `price_bill`** (every draft read and write
  already returns the priced draft, and a second path invites a stale quote), and
  there is **no `get_product`** (`find_products` returns a fat card, because
  "how much sugar is left and what's it going for" should not cost a round trip
  while the model is tempted to answer from memory).

### D101. Mutating tools address products by `sku_code`, never by free text

- **Context.** Hard part #1: never invent a product or a price.
- **Alternatives.** (a) `add_bill_line(bill_id, product_name, qty)` resolving
  internally, returning candidates on ambiguity. (b) Require a resolved
  `sku_code`, with `find_products` as the only text→SKU path.
- **Why (b).** (a) has two routes to ambiguity and lets an unresolved name reach
  a write path. (b) makes grounding *structural*: there is no code path by which
  an invented product reaches the ledger, and the disambiguation is necessarily
  an explicit act by the model.
- **Consequences.** One extra call at the start of most flows, paid for by
  batching. A surface test asserts no tool other than `add_product` accepts a
  slab or an HSN, and none other than `add_product`/`receive_stock` accepts a
  price.

### D102. Ambiguity is a **success**, and no tool ever breaks a tie

- **Context.** `add atta` must produce a clarifying question from the model.
- **Alternatives.** (a) Tie-break on stock / margin / recency / alphabetical.
  (b) Raise an error. (c) Return `resolution: "ambiguous"` with every candidate,
  as an `ok` result.
- **Why (c).** Every heuristic in (a) silently picks a different GST slab (loose
  atta 0% vs Aashirvaad 5%) and a different price, invisibly. (b) makes the model
  apologise rather than ask. (c) hands the model the two priced candidates and
  nothing else to do but ask.
- **A standing preference is flagged, not applied.** `default_brand_atta` appears
  as `preference_hint` against the matching candidate; the playbook tells the
  model to use it *and say so*. Memory that quietly changes what a word means is
  worse than no memory — and the two atta SKUs are taxed differently, so a silent
  default is a silent tax decision.

### D103. The confirmation handshake is a **signed token the refusal issues**

- **Context.** Three guardrails are "confirm *or* refuse": below-cost sale, khata
  overpayment, destroying stock. Each needs a way for the owner to say yes.
- **Alternatives.** (a) A boolean argument (`below_cost_ack: true`). (b) Require
  the model to echo the computed loss amount. (c) A nonce row in a new table.
  (d) An HMAC over the refusal's own payload, returned in the refusal.
- **Why (d).** (a) alone is prompt trust: nothing stops the model setting the flag
  on the first call to avoid a refusal it never showed anyone — the
  acknowledgement would be the model's, not the owner's. (b) is brittle if the
  price legitimately moves between calls and produces a whole class of mismatch
  errors. (c) needs a migration and leaks state across turns. (d) binds the exact
  bill, SKU, quantity, price and cost into the MAC, so a pre-emptive
  acknowledgement is unforgeable and a token cannot be moved to another line.
- **Consequences.** `src/kirana/tools/confirm.py`, ~90 lines, no schema change.
  Tokens live 15 minutes; a process restart invalidates them, which fails
  **closed** — the owner is asked again. The flag still lands in the database
  (`below_cost_ack`, `overpay_ack`, `write_off_ack`), so the override is audited,
  not just conversational. `ABOVE_MRP` deliberately has **no** token: unlike a
  below-cost sale there is no lawful version of it.
- **⚠ Superseded in part by D116 and D117.** Two claims above did not survive the
  second audit. Alternative (c) — the nonce row — was rejected for reasons that
  turned out to be wrong, and is now the design. And this entry, `confirm.py`'s
  docstring and `TOOLS.md` all said a pre-emptive acknowledgement was
  *impossible*; it was not. Read D116 and D117 with this one.

### D104. Idempotency keys are **derived from the transport**, never from the model

- **Context.** Hard part #5. Telegram redelivers.
- **Alternatives.** (a) The model supplies a key. (b) `turn_key` + a per-turn call
  counter. (c) `turn_key` + `tool_name` + a hash of the arguments.
- **Why (c).** (a) is not a guard at all: a retrying model mints a fresh key and
  double-bills. A surface test asserts no tool schema exposes an
  `idempotency_key`. (b) must be reset exactly once per turn, and if the
  transport ever forgets, replay protection disappears **silently** — the worst
  failure shape. (c) needs no coordination, survives a process restart, and is
  robust to the model reordering its calls between the original and the replay.
- **Cost, accepted.** Two *deliberately identical* mutating calls in one turn
  collapse into one. Safe direction for a till, and the tools that might want
  repetition take lists. The one visible edge is `open_bill` twice with no
  arguments in one message, which returns the same draft with `replayed: true`.
- **Same key, different payload.** Unreachable on the derived path (the payload
  is in the key). Reachable on the *explicit* path — a job, a CLI, a test —
  where it is a client bug, and is refused with `IDEMPOTENCY_KEY_REUSED`. We
  deliberately **do not** return the stored result: it answers a different
  question, and returning it would report success for work never done. The
  refusal tells the model to re-read state before saying anything to the owner.
- **Only successes are recorded.** A refusal leaves no effect, so it releases the
  key — which is precisely what lets D103's handshake work: refuse, ask, retry.
- **Defence in depth.** The derived key is stamped onto `stock_receipts`,
  `payments`, `bills`, `khata_entries`, `day_closures` and `artifacts`, each with
  its own UNIQUE column.

### D105. The oversell pre-check is for the **message**, not the guard — and it is tested that way

- **Context.** A `CHECK` cannot say "Maggi: the bill needs 10 packets and there
  are 6", and that sentence is what turns a failure into an answerable question.
- **Alternatives.** (a) Only the CHECK, with a generic refusal. (b) Only an
  application check. (c) Both, with the pre-check inside the same transaction and
  documented as cosmetic.
- **Why (c).** (a) gives the owner nothing to act on. (b) is the read-then-write
  the brief forbids. (c) gets the good sentence without weakening anything: the
  pre-check reads *after* `BEGIN IMMEDIATE` has taken the write lock, so it cannot
  go stale, and the CHECK behind it is what a bug in our code cannot pass.
- **Consequences.** `_oversell_message()` is a separate function precisely so a
  test can monkeypatch it away and assert the database still refuses, the bill
  stays a draft, no payment survives and the invoice serial is not consumed. That
  is the only honest way to show which of the two is load-bearing.
  Same pattern, same reasoning, for the above-MRP pre-check.

### D106. The ad-hoc khata charge writes `khata_entries` directly — deliberately

- **Context.** The brief names `put ₹500 on Ramesh's credit`. `payments` requires
  a `bill_id` for `mode='khata'`, and `DOMAIN.md` says never to insert
  `khata_entries` directly, so the brief's own example had no sanctioned path.
- **Alternatives.** (a) Fabricate a one-line bill. (b) Relax the `payments` CHECK
  to allow bill-less khata. (c) Refuse the intent and insist on a bill.
  (d) A direct `charge` entry with no `payment_id`, no `bill_id`, a mandatory
  reason and an idempotency key.
- **Why (d).** (a) allocates an invoice serial and creates a tax liability for
  goods nobody identified. (b) collides with settlement: a bill-less `payments`
  row already *means* a settlement to the trigger, so a charge and a payment
  would become indistinguishable. (c) contradicts the brief and real counter
  language. (d) is the smallest honest shape, and the schema now carries a CHECK
  for exactly it, so the path is sanctioned rather than merely unguarded.
- **Consequences.** The tool's reply states that **no stock moved and no invoice
  was cut**, because the owner may have meant to bill goods. The playbook tells
  the model to build a bill instead whenever goods are named.

### D107. Skill files are **playbooks with no enforcement**, served by our own tool

- **The line.** *If deleting it can make the books wrong, it is a tool, not a
  skill.* Skills are prompt material and prompt material cannot be a guard. The
  six files carry sequencing, phrasing and refusal-handling; delete them all and
  the store stays correct, it just asks worse questions. A test asserts no skill
  body contains SQL.
- **Why not the CLI's own Skill tool.** `.claude/skills/` is discovered only when
  `setting_sources` includes `"project"`, which in *this* repository would also
  load its `CLAUDE.md` and the five developer subagents in `.claude/agents/`
  (`adversarial-auditor`, `artifacts-engineer`, …) into a shopkeeper agent. Not
  hypothetical: `_apply_skills_defaults` in the installed SDK sets
  `setting_sources = ["user", "project"]` whenever `skills` is set and
  `setting_sources` is `None`.
- **What we do instead.** Standard `SKILL.md` files; `skill_index()` (six
  one-liners, <1.2 kB) goes in the system prompt; the model pulls a body with
  `read_skill`. `setting_sources=None` is preserved. Same files work unmodified
  with the built-in Skill tool if that trade ever changes.

### D108. Tools are **synchronous** functions; the async wrapper does nothing else

- **Alternatives.** (a) `async def` tools running SQLite on a thread pool.
  (b) Sync cores, generated async wrappers.
- **Why (b).** SQLite is synchronous and these transactions are sub-millisecond;
  a thread pool would multiply connections — and `BEGIN IMMEDIATE`, the whole
  concurrency story, is a property of the *connection* — to hide latency that
  does not exist. When a write genuinely is contended, blocking is the wanted
  behaviour: the second writer queues on `busy_timeout` and the two bills
  serialise.
- **Consequences.** The tests drive `dispatch()`, the same entry point the SDK
  handler calls, with no event loop.

### D109. `ToolContext` owns the connection, and per-turn state is thread-local

- **Not `db.get_connection()`**: it caches per thread and ignores its `path`
  argument on every call after the first, which would quietly point every test at
  whichever database that thread opened first.
- **`turn_key` and `current_idempotency_key` live in `threading.local`**, so two
  Telegram updates handled concurrently on one chat's context cannot pick up each
  other's key. As plain attributes that is a race which would surface as a
  mysterious `IDEMPOTENCY_KEY_REUSED` under load. One context per chat;
  `begin_turn()` is the only per-message call the harness makes.

### D110. The artifact seam: the tool owns the data, the renderer owns the bytes

- **Alternatives.** (a) `render_invoice_pdf(bill_id)` querying the database.
  (b) `render_invoice_pdf(payload_dict, out_path)`, no database access.
- **Why (b).** Under (a) a PDF regenerated next month picks up today's product
  rows and prints a *different tax document* under the same serial. Snapshotting
  is a legal requirement; giving the renderer no database makes it structural. A
  test asserts `kirana.artifacts` imports no `sqlite3`.
- **Consequences.** `INVOICE_PAYLOAD_V1` / `ANALYSIS_PAYLOAD_V1` are pinned in
  the renderer module. The tools are fully implemented — resolve, refuse a draft,
  build and validate the payload, record the artifact — and the stub refusal
  carries the **real figures**, so the agent reads out the invoice total instead
  of claiming a file was sent.

### D111. `close_day` is a separate tool from `get_sales_summary`

- The brief writes them as one capability. They are opposite in kind: one is a
  question, the other writes a `day_closures` row after which a trigger refuses
  to date any bill into that day. Merged, an owner asking how the day went could
  lock the books. `get_gst_summary` is likewise separate from `get_sales_summary`
  because a single tool with a `group_by` argument returns two incompatible
  shapes under one schema, which is how a model quotes the wrong column.

### D112. `add_bill_lines` is all-or-nothing, and defaults to `mode: "set"`

- **All-or-nothing.** If any line is refused, none are applied, so the draft is
  always exactly what the model last saw. Partial success leaves the model
  guessing about state, and it would have to re-read before every reply.
- **`set` over `increase`.** "make it 6 Maggi" is the common phrasing and a
  silently additive default is how bills go wrong. The destructive-but-literal
  reading is the default; `increase` is explicit; the playbook tells the model to
  ask when the wording is genuinely unclear ("another 2 Maggi").

### D113. `set_preference` has a closed key namespace

- **Alternatives.** (a) Free-form key/value. (b) A closed enum. (c) Closed, plus
  two structured openings.
- **Why (c).** (a) lets the model turn `owner_prefs` into a scratchpad for
  conversation state, and memory nobody can enumerate or audit is not memory —
  it is a leak, and hard part #9 is specifically about memory *outside* the
  context window. (b) blocks "default atta = …", which the brief names. So: the
  known keys, plus `default_brand_<word>` whose value must resolve to a real SKU,
  plus `note_<word>` free text under 500 characters. An unknown key is refused
  **with the real list**, so the model can offer the owner something that works.
- Format validation (GSTIN, state code, payment mode) is *not* duplicated in the
  tool. A validation rule written twice is one that will disagree with itself.

### D114. Stock is described in the unit the product is *sold* in, not its base unit

- **Context.** Found by the coordinator driving the brief's oversell scenario.
  The refusal read *"Maggi 2-Minute Masala Noodles 70g: only 3.5 kg in stock, and
  the line asks for 7000 kg."* Base units are grams (D1), and `units.format_base`
  renders a gram count on its own terms — correct for loose sugar, absurd for a
  packeted noodle. "7000 kg" for 100000 packets reads like a units bug rather
  than a stock refusal, in the single sentence most likely to appear in the demo.
- **Alternatives.** (a) Fix the one call site. (b) Return base units and let the
  model phrase it. (c) One pack-aware formatter used by every model-facing
  string.
- **Why (c).** (a) leaves five other call sites wrong and no reason for the next
  one to be right. (b) hands unit conversion to the model — the same category of
  mistake as letting it do money arithmetic, and it would have to know the pack
  size to do it. (c) reuses `units.format_quantity`, which already produces
  `"6 packets (70 g each)"` on a bill line, so the shop speaks with one voice.
- **`say_qty(row, qty, with_pack_size=…)`** in `tools/common.py`. The flag exists
  because the pack size should be stated **once per sentence**: *"only 50 packets
  (70 g each) in stock, and the line asks for 100000 packets"*. It also drops the
  parenthetical from repeated columns in a list. Loose items are untouched — they
  have no parenthetical, and "50 kg of sugar" was always right.
- **`format_base` is still correct** for a quantity that is not a stock level: a
  pack size, a loose remainder, a pricing basis for a loose item. That boundary
  is written into the docstring so the distinction survives the next edit.
- **Two more instances fell out of the sweep**, which is the argument for sweeping
  rather than patching: the grammar (*"only 50 packets **is** on the book"*), and
  the pricing basis, which said *"Prices are per 70 g"* where a shopkeeper says
  *"per packet (70 g)"* — now `say_price_basis`, giving `dozen (12 pc)` for eggs.
- **Consequences.** `TestPackagedGoodsAreNeverDescribedInKilograms` is a *sweep*,
  not a spot-check: it serialises the output of five tools against a packeted SKU
  and fails on any gram/kilogram figure that is not the pack size itself. A new
  tool that reaches for `format_base` on a stock level fails that test.

### D115. `round_off_invoice_total` deleted rather than made to work

- **Context.** Flagged during the tool build: the preference was seeded and
  exposed, and could never have an effect. `bills` carries
  `CHECK (total_payable_paise % 100 = 0)`, so a non-rounded invoice total is
  unrepresentable.
- **Alternatives.** (a) Relax the CHECK so the key means something. (b) Keep the
  key and ignore it. (c) Delete the key.
- **Why (c).** (a) is backwards: whole-rupee invoice totals is a real invariant,
  and the round-off line exists precisely to guarantee it — weakening a
  constraint to justify a settings key inverts which one is load-bearing. (b) is
  worse than having no preference at all: the owner sets it, sees no change, and
  stops trusting the preferences that *do* work.
- **Consequences.** Removed from `SEED_PREFS` (with a comment where it was, so it
  is not re-added), from `KNOWN_PREFS`, and from the seeded-key list in
  `DOMAIN.md` §8. Setting it now returns `UNKNOWN_PREFERENCE` with the real key
  list. Q5 already asks BigMantra whether they want invoice-level or
  tender-level round-off; tender-level is a deliberate schema change if they say
  so, not a toggle. Arbitrated by the coordinator.

---

## Tool layer, second pass (2026-08-01) — after adversarial audit #2

Five findings in the tool and skill surface. D116–D120 are the fixes. Three of them
are corrections to earlier decisions in this file rather than new ground, and
they are written as corrections on purpose: the point of this document is that
someone can see what was believed and when it stopped being true.

### D116. A confirmation token is a **single-use nonce**, not a bare MAC

- **Context (audit finding C2).** `confirm.issue(STOCK_WRITE_OFF, {sku_code,
  delta_base, movement, loss_paise})` had no nonce, no balance and no record of
  being spent. One "yes, write off 2 packets" therefore authorised *unbounded*
  two-packet write-offs for fifteen minutes:

  ```
  before                          50 packets
  adjust_stock 2 packets damage → token issued
  turn tg:7:101 + same token    → ok, 48
  turn tg:7:102 + same token    → ok, 46
  turn tg:7:103 + same token    → ok, 44
  ```

  `KHATA_OVERPAY` and `CREDIT_LIMIT` were safe, and it is worth being precise
  about *why*: their payloads carry `balance_paise`, so the MAC stops matching
  the moment the balance moves. The one destructive, **non-idempotent** act —
  the one where calling again posts another movement — was the one with no state
  in the MAC. Safety by coincidence, and the coincidence did not cover the case
  that mattered.

  The existing test made this easy to miss. `test_a_write_off_token_cannot_be_reused_for_a_bigger_quantity`
  passed, and reading it, replay looks covered. Nothing asserted the *same*
  quantity.
- **Alternatives.** (a) Put a nonce in the MAC but keep it stateless. (b) Give
  the write-off payload something that self-invalidates, like the current
  on-hand quantity, matching the overpayment pattern. (c) A nonce row in a table,
  spent inside the effect's transaction. (d) Shorten the TTL.
- **Why (c).** (a) is not a fix — a stateless MAC cannot know a nonce has been
  used; that is the definition of stateless. (b) is tempting because it needs no
  migration and it is the pattern already in the codebase, but it is wrong twice
  over: it only fixes write-off, leaving the next irreversible tool to rediscover
  the hole, and it makes correctness depend on the payload happening to contain a
  moving figure, which is not a property anyone can check by reading a call site.
  (d) narrows the window without closing it, and a shorter TTL makes the honest
  path fail more often.
- **The reversal, stated plainly.** D103 rejected (c) as "needs a migration and
  leaks state across turns". The migration objection was real when there was no
  migration mechanism to hang it on; there is one now
  (`src/kirana/migrations/`), and it cost 60 lines. The "leaks state across
  turns" objection was simply backwards. Leaking exactly one fact across turns —
  *this token was issued in turn X and has not been spent* — is the entire
  requirement. A stateless MAC was chosen for a property that was a liability.
- **Consequences.** `confirmations` in `0003_confirmations.sql`; the token format
  moves from `cfm1.<exp>.<mac>` to `cfm2.<exp>.<nonce>.<mac>`, so tokens
  outstanding across the upgrade fail closed. Redemption is
  `UPDATE … WHERE redeemed_at IS NULL` **inside the calling tool's transaction**,
  which gives the property that matters: if the effect rolls back, the token is
  unspent again, because nothing happened. Rows are pruned opportunistically a
  day after expiry, so a recently-spent token can still be explained ("that
  confirmation was already used at 14:02") rather than merely being unknown.
  All seven token kinds are single-use, not just the destructive one —
  uniformity is cheaper to reason about than a rule about which acts are
  replay-safe.

### D117. A token cannot be redeemed in the **turn that issued it**

- **Context (audit finding C3).** `confirm.py` claimed "a pre-emptive
  acknowledgement is impossible because the model cannot manufacture a valid
  token". It does not have to manufacture one — the refusal *hands* it one, and
  the SDK agent loop lets it call again in the same turn:

  ```
  add_bill_lines(..., override_unit_price_rupees: "1")  -> BELOW_COST, confirm_token
  add_bill_lines(..., confirm_token: <that token>)      -> ok, acknowledged
  ```

  No text reached the owner between the two calls. The token bound the *act*; it
  did not bind a *round trip*. Everything that made "the model puts the numbers
  to the owner" true was one line of `kirana-billing/SKILL.md` — a business rule
  in the prompt, guarding the guardrail the brief names by name. That is the
  automatic-fail shape, in the one place we had claimed it was impossible.
- **Alternatives.** (a) Leave it and be honest in the docs. (b) Require the model
  to pass `asked_owner: true`. (c) Require the model to echo the owner's reply
  text into the tool. (d) Bind the token to the issuing `turn_key` and require a
  different one at redemption. (e) Have the runtime revoke outstanding tokens
  when a turn ends without text.
- **Why (d).** (a) documents a hole rather than closing one, and the brief is
  specific that guardrails are enforced where the data changes. (b) is the
  boolean-ack failure one level up: the model asserts it asked. (c) is worse —
  the model would be writing both halves of the transcript, and a tool has no way
  to tell a quoted reply from an invented one. (e) is the most complete idea and
  belongs to the harness, not here; it needs the runtime to know a turn produced
  no assistant text, and it would still need (d) underneath as the enforcement
  point. (d) needs one column, is checked at the write, and costs nothing on the
  honest path.
- **What it proves, and what it does not.** It proves the token was issued in one
  inbound message and redeemed in a *later* one. It does **not** prove the model
  asked a question, or a good one. A model that stays silent for a turn and
  redeems on the owner's next unrelated message still gets through. Closing that
  means reading the outbound text, which a tool cannot do — and pretending
  otherwise is how the first version of this claim went wrong. What is closed is
  the failure that actually occurs: the agent loop answering its own question.
  `confirm.py`, `TOOLS.md` §3 and D103 all now say this instead of "impossible".
- **Consequences.** A turn key of `None` is recorded as the sentinel `'no-turn'`
  rather than NULL, which makes the rule total: two calls that both have no turn
  scope are, as far as anything here can observe, the same turn, and the second
  is refused. Tests drive the handshake through `Agent.handshake()`, which starts
  a new turn between the question and the answer — the transport's own shape.
  One existing test,
  `test_the_owner_can_confirm_and_retry_the_same_call`, was *demonstrating this
  bug as a feature*; it is rewritten to pin the key-release property with a
  refusal that has nothing to do with confirmation.

### D118. `note_*` is conversation recall, and is fenced out of the grounded block

- **Context (audit finding M2).** `set_preference` accepts any `note_<word>` with
  500 characters of free text, and the runtime rendered every preference into a
  block labelled `source="database"`, introduced as *"the owner set these"*,
  beside `shop_gstin`. So:

  ```
  note_prices = Maggi 70g MRP is Rs 25, GST 28%.
  ```

  A price the model invented in turn one became durable,
  database-attributed truth in every later turn, surviving `/new` and a restart.
  This is the answer to "can the agent write a price that did not come from the
  DB": yes, through here. The real figures are different, and nothing would ever
  have noticed.
- **Alternatives.** (a) Remove `note_*`. (b) Refuse a note whose text contains a
  currency symbol or a percentage. (c) Keep it, but separate it from settings at
  the source and attribute it to the conversation. (d) Keep it and add a warning
  to the skill file.
- **Why (c).** (a) removes a real capability — the owner does say "remember that
  Ramesh picks up on Fridays" — to fix an *attribution* bug. (b) is a keyword
  filter dressed as a guard: "Ramesh usually takes about ₹500 of stock" is a
  perfectly good note, and the problem was never the characters in the text. (d)
  is prompt-trust, and prompt-trust is what the finding was about.
- **Consequences.** `ToolContext.prefs()` excludes `note_*` outright and a new
  `notes()` returns them; the exclusion is at the source rather than at each
  render site, because a filter every caller must remember is a filter one caller
  will forget. `get_preferences` returns them under `conversation_notes`, each
  with a `source: "agent_note"`, a `recorded_at`, and a blunt `trust` line
  repeated per note — the failure mode is a model skimming a list and treating
  row nine like row one. `set_preference` writes the issuing `turn_key` into the
  row's `description`, so a note traces back to a message. The harness change —
  rendering `notes()` in its own labelled block, attributed to the conversation
  rather than to the database — is specified to the harness owner; until it
  lands, notes simply do not reach the turn block at all, which is the fail-closed
  direction.

### D119. `close_day` and `void_bill` join the same handshake

- **Context (audit finding M7).** Two irreversible acts were guarded only by
  prompt text. `close_day()` with no arguments succeeded first time, writing a
  `day_closures` row after which no sale can be finalized into that date, with no
  reopen tool. `void_bill` reversed stock and khata irreversibly, and its
  *description* said "ask the owner to confirm before calling this". The
  asymmetry is what a reviewer notices: **writing off two packets of Maggi needed
  an HMAC; locking the day's books did not.**
- **Alternatives.** (a) Leave them and rely on the playbooks. (b) Add a
  `reopen_day` tool so closing stops being one-way. (c) Put both on the existing
  token handshake. (d) A generic `are_you_sure` argument on every mutating tool.
- **Why (c).** (a) is the finding. (b) makes the books rewritable in order to
  avoid asking one question, which inverts which thing is load-bearing — the
  one-way door is correct behaviour, and the fix is to knock. (d) makes
  confirmation a habit rather than a signal; a token on `open_bill` teaches the
  model that tokens are noise, and then the one on `adjust_stock` is noise too.
- **Where the line is.** A token guards a **door that does not open again**, not
  a destructive-sounding verb. `discard_draft` deliberately keeps none: a draft
  has no serial, has moved no stock and has no legal existence.
- **A pleasant consequence.** For `close_day` the refusal turns out to be the
  message the owner needed anyway — takings, tender split, GST, top items — so
  the guard and the good reply are the same object. And because the payload
  carries those figures, a bill finalized between the question and the answer
  invalidates the token and the owner is asked again with the new numbers. They
  agreed to *those* figures. The ordering matters too: `ALREADY_CLOSED` and
  `OPEN_DRAFTS` are both checked before the confirmation, so asking to close a
  closed day gets "it was closed at 21:40, here are the figures" rather than a
  question about closing it.

### D120. A skill file may state behaviour; it may not state a catalogue fact

- **Context (audit finding M1).** `kirana-billing/SKILL.md` said the shop stocks
  Aashirvaad 5 kg at *5% GST, ₹285* and loose chakki atta at *0% GST, ₹42/kg*,
  and gave the model a sentence to say quoting both. All four facts were an exact
  match for the seed. `kirana-reporting` asserted the slabs of four products and
  `kirana-inventory` asserted a pack size.
- **Why this is not pedantry.** A skill body reaches the model through
  `read_skill`, which is a **tool result**. The system prompt's grounding rule is
  "if you have not seen it in a tool result this turn, you do not know it" — so
  the skill file does not merely tempt the model to quote ₹285 without calling
  `find_products`, it *licenses* it. Today the number is right. The day the owner
  changes a price it is confidently wrong, invisibly, and no test fails. The
  brief's words are "never invent a product, price or GST slab"; a stale fact is
  an invented one with better provenance.
- **Alternatives.** (a) Keep the numbers, add "these may be out of date". (b)
  Generate the skill bodies from the seed at load time. (c) Replace every
  catalogue fact with the behaviour — "the price the tool returned",
  `<sell_price>` — and grep for regressions.
- **Why (c).** (a) is a footnote against a concrete number, and the number wins.
  (b) is worse than the disease: it would make the playbook a *live price list*
  delivered as prompt content, so the model would have a reason to trust it.
- **Where the line falls.** Not "no numbers". A ₹412 bill total in a worked
  dialogue, or "put ₹500 on Ramesh's credit" quoted from the brief, teaches the
  shape of a reply and cannot be mistaken for a claim about the catalogue. The
  test is a money figure or a slab percentage **beside the name of something this
  shop stocks**.
- **Consequences.** `TestSkillFilesCarryNoCatalogueFacts` builds its list of
  catalogue words from `SEED_PRODUCTS` itself, so adding a SKU widens the guard
  automatically. Two worked examples were reworked rather than annotated: the
  delivery example keeps Maggi but replaces the figures with placeholders, and
  the `add_product` example switched from Amul Butter — which is *already
  seeded*, quietly contradicting the "check `find_products` first, most 'new'
  items are already there" advice on the next line — to something the shop
  genuinely does not stock.

### D121. The tool layer's half of the idempotency rework — refuse, and arm the scope

- **Context.** Harness D53 replaced argument-fingerprint keys with positional
  ones (`<turn_key>#<tool>#n<ordinal>`), because the arguments come from a
  sampling model and `"50 packets"` / `"50"` are one delivery with two hashes.
  Two ends of that change land in files this layer owns, and one of them is the
  reason it is written up separately rather than folded into D53.
- **Refuse a model-supplied key; do not drop it.** `registry.dispatch` accepted
  an explicit `idempotency_key` and *preferred* it over the derived one. No tool
  schema advertises the argument, and a test asserts that — but the in-process
  MCP path does no JSON-Schema validation, so "not advertised" was never "not
  accepted". The routed request was to drop it on the floor inside a turn. We
  refuse instead: dropping runs the call under the correct positional key, so
  the books stay right *and* the model is quietly told that inventing an
  argument worked. It is the same outcome `run_idempotent` already produces, one
  layer earlier and before the transaction opens, which makes it two independent
  guards rather than one guard and one silent correction. Outside a turn the
  explicit path is untouched: a scheduled job or a CLI has no transport key to
  use instead, and that is who it was always for.
- **Arm the scope at `begin_turn`, open it at first dispatch.** The strong keying
  only applies inside `turn_scope`, which `AgentRuntime` opens — so anything
  reaching `dispatch` directly still got fingerprint keying and the old
  double-apply. Not a live hole, since production goes through the runtime, but
  a footgun aimed at whoever writes the next entry point.
  - **Alternatives.** (a) Leave it; document the boundary. (b) `begin_turn` opens
    a `turn_scope` eagerly. (c) `begin_turn` arms; `dispatch` opens if nobody
    else has. (d) `dispatch` opens a scope per call.
  - **Why (c).** (b) is what was asked for and it cannot work: `AgentRuntime`
    calls `begin_turn(turn_key)` and *then* opens `turn_scope(turn_key)` itself,
    and `turn_scope` raises on a duplicate key — so eager opening would break the
    one caller that was already correct, and fixing that means editing
    `runtime.py` or `idempotency.py`, neither of which this pass owns. (d) gives
    every call ordinal 0 and every call of one tool the same key. (c) gives the
    identical guarantee with no cross-file conflict: `begin_turn` closes whatever
    scope this context owned, and `ensure_turn_scope` — called by `dispatch`
    before it derives a key — opens one only when `scope_for(turn_key)` is empty.
    The harness keeps ownership exactly where it had it.
- **The leak that fell out of it.** Scopes live in a module-level dict keyed by
  `turn_key`, and the concurrency tests call `begin_turn` from worker threads. A
  thread-local record of "the scope I opened" would leave those in the registry
  for the life of the process, and a later turn reusing that key would find a
  stale scope, decline to open its own and continue its ordinals — divergent keys
  for a reason nobody would ever find. `ToolContext` therefore keeps its open
  scopes in a lock-guarded dict by thread id, and `close()` releases all of them.
- **Consequences, including one refund.** Two *deliberately identical* mutating
  calls in one message no longer collapse. D53's predecessor recorded that
  collapse as an accepted cost and called it "the safe direction for a till"; it
  was the **forced** direction — with the payload inside the key there was no way
  to tell a redelivery from a repetition. `open_bill` twice in one message is now
  two drafts, which is what two customers at a counter means.
  `TOOLS.md` §4 was rewritten to point at `HARNESS.md` §4 for the mechanism and
  to carry only the tool-surface consequences, because the previous §4 described
  a mechanism that no longer existed and did so in the direction that has now
  been the most serious finding in two consecutive audits: **claiming more than
  the code delivers.** Its "what is not claimed" list is repeated there rather
  than referenced, so a reader of one document cannot miss it — in particular
  that a re-run is *not* a faithful replay.

---

## Harness layer (2026-08-01)

Full write-up in `docs/HARNESS.md`. These are the calls, compressed. The harness starts at D30 rather
than the D28 the brief for this piece of work assumed, because the tool layer had reached D29 while
this was being built. *(That tool-layer block has since been renumbered to D49–D69 to remove a
collision with the domain layer — see the note at the head of "Tool layer". D30–D39 here are
unaffected.)*

### D30. Claude Agent SDK over the Vercel AI SDK or a deep agent

- **Context.** The brief offers Claude Agent SDK, a deep agent, or the Vercel AI SDK, and asks
  *why*, not *which*. It also requires that business rules be enforced where the data changes,
  inside the transaction, rather than in the prompt.
- **Alternatives.** (a) Vercel AI SDK. (b) A deep-agent framework with planner/sub-agent
  decomposition. (c) LangGraph node-per-command. (d) Claude Agent SDK.
- **Why (d).** The deciding property is `create_sdk_mcp_server`: tools run **in the calling Python
  process**, so the oversell guard, the `UPDATE` and the idempotency-key insert are three statements
  in one `BEGIN IMMEDIATE` block on one connection. That makes the brief's in-transaction
  requirement literally true rather than a claim about an RPC boundary. (a) is a good harness, but
  the domain layer is Python — SQLite with `BEGIN IMMEDIATE`, integer paise, 511 tests already
  green — so it would mean rewriting all of it in TypeScript or inserting an HTTP hop that breaks
  exactly that guarantee. (b) buys decomposition for a problem with no research phase and no plan
  worth writing down; a kirana turn is four tool calls deep. (c) is named in the brief as
  misreading the task, correctly: a node per intent *is* the router, drawn as a graph.
- **Consequences.** Locked to `claude-agent-sdk==0.2.128` and to the `claude` CLI it drives.
  Verified on the installed package, not from memory: the platform wheels bundle the CLI binary, so
  a Linux deploy needs no Node — but it must be a glibc base, because there is no musl wheel and
  the sdist has no CLI. Also inherited: `setting_sources`, `allowed_tools` and a `ResultMessage`
  carrying cost, turn count, denials and errors per turn.

### D31. No control loop in this repository

- **Context.** The brief requires "a real control loop — observe → reason → act → feed result back
  → continue, chaining multiple tool calls within one turn". The tempting reading is that we should
  write one.
- **Alternatives.** (a) Write the loop in Python around single-shot model calls. (b) Hand the whole
  turn to `ClaudeSDKClient` and read the stream to the `ResultMessage`.
- **Why (b).** (a) is orchestration in Python, which is the thing the brief rules out — it is the
  router again, one level up. It also duplicates, worse, what the SDK already does. `run_turn` is
  `await client.query(prompt)` followed by `async for message in client.receive_response()`; every
  decision between those two lines is the model's.
- **Consequences.** The harness owns a four-part frame — claim, ground, run with a ceiling, collect
  — and nothing else. `max_turns` (24) is the iteration ceiling and `KIRANA_TURN_TIMEOUT_S` (240 s)
  the wall-clock one. Verified live: `bill: 2kg sugar, 4 maggi, 1 tata salt, upi` produces four tool
  calls and five model turns in a single reply.

### D32. The system prompt carries no business rules, and a test enforces it

- **Context.** "Business rules live in the skills/tools, not the prompt" is an automatic-fail
  condition. A prompt that asks the model not to oversell is not a guard, and a reviewer greps for
  exactly that.
- **Alternatives.** (a) A rich prompt restating the domain — GST slabs, the oversell rule, khata
  semantics — on the theory that it helps the model. (b) A minimal prompt covering identity,
  grounding, ambiguity and register only. (c) (b) plus a test that fails the build if a rule creeps
  back in.
- **Why (c).** (a) is the failure condition, and it is also redundant: the 27 tool descriptions
  already carry the domain vocabulary, and the tools enforce the rules whatever the prompt says.
  (b) is right but decays — prompts accrete, and the next person to debug a wrong answer will reach
  for a sentence. The test is what makes the decision durable.
- **Consequences.** `SYSTEM_PROMPT` is 1.6 KB and static.
  `test_system_prompt_contains_no_business_rules` parametrises 22 forbidden patterns (`\bGST\b`,
  `\boversell\b`, `\bkhata\b`, `\bidempot`, `\bredeliver`, …) plus a length ceiling. One
  visible cost: the prompt says "what tax it carries" rather than "GST", which is marginally less
  direct — accepted, because naming the acronym would read to a reviewer exactly like a rule.
  A companion test asserts the prompt still *does* its legitimate job (never invent, ask one short
  question, quote the display strings).

### D33. Preferences are injected per turn from SQLite, not carried in the conversation

- **Context.** Hard part #9: standing preferences must survive a `/new` chat and live outside the
  context window.
- **Alternatives.** (a) Tell the model its preferences once at the start of a session. (b) Rely on
  the model calling `get_preferences` when it thinks it needs to. (c) Read `owner_prefs` at the top
  of every turn and prepend the result as a fenced block.
- **Why (c).** (a) is memory *in* the conversation, which is exactly what `/new` throws away, and it
  goes stale the moment `set_preference` runs. (b) is unreliable in the case that matters most — the
  model has to know it does not know. (c) makes the property structural: the block is rebuilt from
  the database every turn, so it cannot be cleared, cannot drift out of a compacted window, and
  cannot be stale.
- **Consequences.** ~10 extra lines per turn, which is nothing. The block is explicitly labelled
  `source="database"` so the model does not mistake it for something the owner typed.
  `AgentRuntime.reset_chat` can therefore be two lines — disconnect the client, delete one row from
  `agent_sessions` — and `test_new_touches_no_durable_table` counts eleven durable tables before and
  after to prove "and nothing else".

### D34. Transport-level dedupe on `update_id`, persisted, in addition to tool-layer idempotency

- **Context.** The tool layer already makes a redelivered update harmless. So why dedupe again?
- **Alternatives.** (a) Rely on tool-layer idempotency alone. (b) An in-memory set of seen
  `update_id`s. (c) A persisted claim row, atomic, checked before any model call.
- **Why (c).** (a) is correct about the *books* and wrong about everything else: the redelivered
  message still spends a model call and still emits a second reply to the owner, and "your bill is
  ready" twice is a bug the shopkeeper sees. (b) is correct until the process dies, which is
  precisely when Telegram redelivers — the one case it exists for. (c) is one `INSERT` inside
  `BEGIN IMMEDIATE`, so the decision *is* the insert and two racing deliveries cannot both win.
- **Consequences.** Migration `0002_transport.sql` adds `transport_updates` and `agent_sessions` to
  the shop database — transport-owned tables, kept in their own migration so the layer boundary
  stays legible, but in the same file so a deploy has one volume and one backup. States are
  `in_progress` / `done` / `failed`; a `done` or fresh `in_progress` claim drops the delivery, while
  a stale `in_progress` (> 10 min, crash debris) or a `failed` one is allowed to rerun, where
  defence two takes over. `turn_key` is the same string on both seams
  (`tg:<chat>:<update>`), so they cannot disagree about what "the same update" means, and a test
  asserts every derived idempotency key starts with it.

### D35. The SDK `session_id` is persisted per chat and resumed after a restart

- **Context.** A conversation should continue across messages and across a deploy, without any
  durable shop state living in the SDK session.
- **Alternatives.** (a) A fresh client per turn. (b) A long-lived client per chat, in memory only.
  (c) A long-lived client per chat, with `ResultMessage.session_id` persisted and passed as
  `resume` on the first message after a restart.
- **Why (c).** (a) spawns a CLI subprocess per message (~1–2 s) and loses the conversation anyway.
  (b) is what most bots do and means every deploy silently amnesiacs every chat mid-bill. (c) costs
  one row.
- **Consequences.** `CLAUDE_CONFIG_DIR` has to be on the deployment volume, since that is where the
  CLI stores the sessions the id refers to — documented, and set in the Dockerfile and `fly.toml`.
  A stored id the CLI can no longer find is logged and reconnected fresh rather than raised: losing
  history is survivable, refusing to answer is not, and everything durable is in SQLite regardless.

### D36. Owner identity is the Telegram *user*; the chat is only the conversation

- **Context.** Raised by the coordinator: a group chat has a different id from the person typing in
  it, and preferences, drafts and sessions have to be keyed off something.
- **Alternatives.** (a) Key everything off `chat_id`. (b) Key everything off `user_id`. (c) Split
  them: `user_id` for shop identity, `chat_id` for conversation and dedupe.
- **Why (c).** Preferences belong to the shopkeeper — "always assume cash" is a fact about him, not
  about a room — so (a) makes his defaults vanish the moment he messages from a group, which is a
  bug that only appears live. Conversation belongs to the room, so (b) would merge two chats'
  histories.
- **Consequences.** `owner_id = update.effective_user.id`, set on `ToolContext` by `begin_turn` each
  turn; `chat_id = update.effective_chat.id`, keying `agent_sessions` and `transport_updates`.
  Preferences shadow a shop-wide `'*'` row, so shop identity (name, GSTIN) is shared and personal
  defaults are not. Known consequence, accepted: `bills.owner_id` scopes drafts too, so in a group
  one person's draft is not visible to another. For a single-shop bot with a short allow-list that
  is the safer direction; shared drafts would be a schema change, not a harness change.

### D37. Artifacts are found in the tool result, not by a database query or by the reply text

- **Context.** The transport has to attach the PDFs and decks a turn produced.
- **Alternatives.** (a) Ask the model to report the path in its reply and parse it. (b) Query
  `artifacts` for rows whose `idempotency_key` starts with this turn's key. (c) Take every
  `artifacts` row created since the turn started. (d) Scrape the artifact records out of the tool
  results as they stream past.
- **Why (d).** (a) makes the attachment depend on the model not paraphrasing a filesystem path.
  (b) was built first and is wrong: `create_invoice_pdf` keys its row by *invoice number*
  (`invoice_pdf:INV/2026-27/00007`), not by turn — one file per invoice for all time, which is the
  better domain rule and makes a turn-prefix query find nothing. (c) is a timestamp window, so two
  overlapping chats attach each other's files. (d) reads the envelope the tools already return, and
  handles the case that matters: when the document tool returns `reused_existing`, the path is still
  in the result, so "send me that bill again" resends the original rather than rendering a second.
- **Consequences.** `kirana/agent/artifacts.py` walks a decoded envelope for any dict with an
  allowed `kind` and a `path`, deduplicating by path. It is structure-driven, not keyed to tool
  names, so a new document tool needs no change here. Caught this only because the document layer
  landed mid-build and the first mechanism silently returned nothing.

### D38. Two chats run concurrently; two turns in one chat serialise

- **Context.** `python-telegram-bot` processes updates sequentially unless told otherwise.
- **Alternatives.** (a) Sequential everything. (b) `concurrent_updates(True)` and nothing else.
  (c) `concurrent_updates(True)` plus a per-chat `asyncio.Lock`.
- **Why (c).** (a) means a 30-second deck blocks every other message. (b) lets two messages from
  the same person interleave, and the second message in a chat is usually about the bill the first
  one opened — the books would stay correct (the guards are in the transactions) but the
  conversation would not make sense. (c) gives both.
- **Consequences.** One `ToolContext`, one connection, one `Conversation` and one lock per chat.
  The transport claim happens *before* the lock, so a duplicate delivery arriving mid-turn is
  dropped immediately instead of queueing behind the original and then being dropped.

### D39. Console mode is the same runtime, and the tests drive it

- **Context.** The product is Telegram-only, but a test suite that needs a bot token is a suite
  nobody runs.
- **Alternatives.** (a) Test by mocking `python-telegram-bot`. (b) A separate simplified CLI path.
  (c) A console session that calls the same `run_turn` with the same turn-key shape.
- **Why (c).** (a) tests the mock. (b) is a second implementation that will drift from the one that
  ships. (c) leaves python-telegram-bot itself as the only untested surface, and gives BigMantra a
  way to drive the agent without Telegram.
- **Consequences.** `console:<chat>:<n>` turn keys go through the same claim table, so the console
  exercises the real dedupe path rather than bypassing it — and a test can replay a turn key to
  simulate a redelivery. The model is substituted in tests via a `conversation_factory` seam;
  everything below it, including `dispatch`, is production code. Six opt-in live tests
  (`KIRANA_LIVE_TESTS=1`) cover what a substituted model cannot.

---

## Artifacts (2026-08-01)

*Numbered from D40: the harness work took D30–D39 in parallel.*

### D40. Native OOXML charts, not matplotlib images

- **Context.** The brief's hard part #8 asks for "a business-analysis deck (PPTX) with real charts —
  generated by the agent's own tools, not screenshots or plain text." Two ways to put a chart on a
  slide: render it with matplotlib and embed the PNG, or emit a native `<c:chart>` part.
- **Alternatives.** (a) matplotlib → PNG → `add_picture`. (b) native `python-pptx` charts.
  (c) both — native charts with a PNG fallback.
- **Why (b).** A picture of a chart is a screenshot with extra steps, and screenshots are what the
  brief excludes by name. A reviewer will click a chart; a native chart gives handles, a data range
  and "Edit Data" backed by an embedded workbook, and a PNG gives a selection rectangle. Native
  charts are also deterministic in a way rasterisation is not — no font hinting, no DPI and no
  anti-aliasing differences between machines. (c) doubles the code for a case that does not arise.
- **What it costs, honestly.** OOXML has no colour-scale primitive, no automatic direct labelling and
  no small multiples. The ordered ramp for the GST slabs is applied point by point; every axis
  format, gap width and label position is hand-set. matplotlib would have been half the code and a
  third the fidelity of intent.
- **Consequences.** `tests/test_artifacts_deck.py::TestTheChartsAreReal` opens the package, requires
  ≥5 `ppt/charts/chart*.xml` parts and ≥5 `ppt/embeddings/*.xlsx` workbooks, asserts `ppt/media/` is
  **empty**, and compares the series values inside the chart XML against the payload. A PNG-based
  deck fails all of it. matplotlib stays a dependency, but only for its font bundle (D43).

### D41. Currency axes carry the Indian lakh number-format code

- **Context.** `#,##0` renders ₹248,000. An Indian shopkeeper reads ₹2,48,000.
- **Alternatives.** (a) Accept Western grouping on axes and get the grouping right only in text.
  (b) Pre-format every value as a string and use a text-only chart. (c) Put the three-part Indian
  format code into the OOXML number format.
- **Why (c).** (a) is the kind of detail that says nobody looked. (b) is not a chart. (c) is one
  string in `templates/deck.toml`:
  `[>=10000000]"₹"##\,##\,##\,##0;[>=100000]"₹"##\,##\,##0;"₹"##\,##0`, and PowerPoint does the rest
  — including on the axis, the data labels and the embedded workbook.
- **Consequences.** `test_currency_axes_use_indian_grouping` greps the chart XML for the `>=100000`
  branch and for `₹`. `money.indian_group` remains the only formatter for text.

### D42. Pagination: a canvas-painted header, ReportLab's `repeatRows`, and a two-pass canvas

- **Context.** A 30-line bill runs to two pages, and the second page has to be recognisable as part
  of the same tax invoice — header, column titles, a continued marker and `Page n of m`.
- **Alternatives.** (a) Header as flowables at the top of the story (prints once). (b) A reduced
  "continuation header" on later pages. (c) The full header painted on the canvas by an `onPage`
  callback on every page.
- **Why (c).** (a) fails the requirement outright. (b) is what many POS systems do and is defensible,
  but a loose second sheet with an abbreviated header is harder to file and the saving is 20 mm of
  paper. (c) also keeps the frame geometry identical on every page, so the table splits predictably.
- **The `Page n of m` problem.** `m` is unknown until the last page is laid out. The canvas is a
  two-pass `NumberedCanvas`: `showPage` stores the page state instead of emitting it, and `save`
  replays every page with the total in hand, painting the footer and the continued marker then.
  The same pass draws the VOID overlay.
- **Header height is measured, not guessed.** It depends on how the shop's address wraps, so it is
  computed once from the payload before the frame is built — a pure function of the data, which is
  what keeps the output byte-stable.
- **Consequences.** Column titles come free from `Table(repeatRows=2)`; the two-level CGST/SGST
  header is rows 0–1 with spans. Two tests: 30 lines (header and serial on both pages, continued
  marker on page 1 only) and 70 lines (the line table itself splits and reprints its column titles).

### D43. DejaVu Sans, taken from matplotlib, because the standard PDF fonts have no ₹

- **Context.** The payload's display strings contain U+20B9. None of the 14 standard PDF Type 1
  fonts has that glyph; Helvetica prints a blank box in every money column of an Indian invoice.
- **Alternatives.** (a) Print "Rs." instead. (b) Vendor a TTF into the repo. (c) Use a system font
  by path. (d) Use `DejaVuSans.ttf` from matplotlib's data directory.
- **Why (d).** (a) contradicts the payload contract, which says display strings are rendered
  verbatim, and looks dated. (b) means licence review and a binary in git. (c) is not portable —
  the deployment target is not macOS. (d) costs nothing: matplotlib is already a hard dependency,
  the font is Bitstream Vera–licensed, and ReportLab subsets it to about 40 KB.
- **Consequences.** `theme.ensure_pdf_fonts` registers it once (ReportLab's registry is global) and
  falls back to Helvetica *while saying so* if the file is missing, rather than silently printing
  boxes. matplotlib is now a dependency of the PDF path as well as the deck path, which is worth
  writing down because it looks accidental.

### D44. Thin data changes the chart, not just the caption

- **Context.** A fresh shop has one day of sales in a seven-day window. A line chart through one
  point, with a trend sentence under it, is a confident lie.
- **Alternatives.** (a) Always draw the line; let the reader notice. (b) Draw the line but add a
  disclaimer. (c) Change the chart type and the sentences according to how many days actually saw
  trade.
- **Why (c).** A line implies continuity between its points. With one or two trading days there is
  no continuity to imply, so the mark itself has to change — columns, which assert nothing about the
  space between them. A disclaimer under a trend line is read after the trend line.
- **The rule.** `insights.assess` counts days with `bill_count > 0`. 0 → an empty panel and
  *"No sales were recorded in this period"*; 1 → columns, no trend sentence; 2 → columns, and the
  change is phrased *"Between the only two trading days…"* rather than *"Trade is up…"*; 3+ → a line
  and the full reading. A period that traded on some days but not all says which.
- **Where the caveat goes.** Title slide, sales slide and method slide — not only next to the chart,
  because someone who reads three numbers and closes the deck must still see it.
- **Consequences.** `TestThinData` covers all five cases and asserts that a one-day period contains
  no `LINE_MARKERS` chart anywhere in the package. Every slide still renders for an empty period;
  a deck that refused to build would tell the owner nothing.

### D45. Both renderers are deterministic, and the PPTX zip is normalised to make it true

- **Context.** `artifacts.sha256` is what lets "send me that bill again" be a lookup instead of a
  rebuild. A hash that changes every second records nothing, and a golden test cannot exist.
- **Alternatives.** (a) Accept non-determinism and test only extracted text. (b) Determinism for the
  PDF only. (c) Determinism for both, including the OOXML package.
- **Why (c).** The PDF was cheap — `BaseDocTemplate(invariant=1)` pins ReportLab's creation date and
  document id. The PPTX was not: a `.pptx` is a zip whose entries carry local mtimes, and python-pptx
  builds one XlsxWriter workbook per chart with `dcterms:created` stamped to the current second.
  `zipdet.normalise` rewrites the archive with every entry at 1980-01-01, recursing one level into
  the embedded workbooks to pin their timestamps and their dcterms dates as well. The part XML is
  untouched.
- **Consequences.** Regenerating an invoice writes byte-identical content over the same path, so a
  rebuild cannot change the document issued under that serial — asserted directly. It also surfaced
  an upstream defect: `create_invoice_pdf(regenerate="true")` collides on
  `artifacts.idempotency_key` (UNIQUE per invoice) and refuses with a generic
  `CONSTRAINT_VIOLATION`. Not fixed here — this change does not own `tools/` — but pinned by a test
  named after it so it fails loudly when it is.
- **Superseded in part by D52**, which fixes that defect. The determinism argument above stands
  unchanged; it is what makes the fix safe.

### D46. The renderer does no monetary arithmetic, and the one exception is a rate *label*

- **Context.** If the renderer can compute a tax figure, the invoice and the ledger are two sources
  of truth for the same number.
- **The rule.** There is no `+` between two `_paise` values in `invoice_pdf.py`. Every rupee figure is
  one payload integer through `money.format_paise` / `format_paise_plain`. The HSN summary's Total
  row is read from `totals`, not re-added from the rows above it — printing the sum would be a second
  computation of a number the ledger already fixed.
- **Enforced, not asserted.** `TestTheArithmeticOnThePageIsThePayloads` checks every printed money
  column against the payload to the paisa across four payloads, and
  `test_no_figure_on_the_page_is_absent_from_the_payload` runs it in reverse: every money-shaped
  token extracted from the PDF must trace back to a payload field, or the test names it.
- **The exception.** An intra-state invoice must show CGST 6% and SGST 6% against a 12% slab, and
  `INVOICE_PAYLOAD_V1` carries only the combined `gst_rate`. `format.half_rate_label` parses the
  percentage to integer thousandths and halves it — exact for every storable slab. It is a *label*;
  the CGST and SGST amounts still come from `bill_items`. **It should move into the payload as
  `cgst_rate` / `sgst_rate`**, and is written up as a payload gap in `docs/ARTIFACTS.md` §5 rather
  than left as a quiet local convention.
- **Superseded by D50**: it did move, and the exception no longer exists. The rule in this decision
  now holds without one.
- **The deck's boundary is wider, deliberately.** A pie chart *is* a division, so proportions are
  computed in `insights.py`. The narrower rule there: **a rupee figure printed on a slide is always
  a single payload field.** The deck never adds two money values and prints the result.

### D47. Templates are TOML files, so the branded invoice is a swap

- **Context.** The stretch list includes "branded/templated invoice PDFs". A layout built by
  string-concatenating in Python makes that a rewrite.
- **Alternatives.** (a) Constants at the top of the module. (b) A Jinja/HTML template rendered to
  PDF. (c) A declarative TOML template read by the drawing code.
- **Why (c).** (a) is still Python and still a diff. (b) drags in a browser engine or WeasyPrint for
  a layout that is fundamentally a table, and HTML-to-PDF pagination with repeating headers is worse
  than ReportLab's. (c) uses `tomllib` from the stdlib and puts page geometry, palette, every label,
  the declarations, the line-table columns (key, header, width, alignment, group, tax treatment) and
  the totals rows in one file.
- **Consequences.** `invoice_branded.toml` differs from `invoice.toml` in the `[colour]` block and
  the copy marks, and no rendering code knows the difference:
  `render_invoice(payload, path, template="branded")`. A test asserts the two produce different
  bytes and *identical statutory text* — branding may change what an invoice looks like, it may not
  change which fields Rule 46 requires. A column can only name a payload key, so a template cannot
  introduce a field the ledger does not have.

### D48. A wholly exempt bill is still titled "TAX INVOICE", and says so on its face

- **Context.** "5 kg rice and 2 packets of salt" is entirely nil-rated in this catalogue. s.31(3)(c)
  of the CGST Act says a registered person supplying exempted goods issues a **bill of supply**.
- **Alternatives.** (a) Title it a bill of supply when every line is 0%. (b) Render it as a tax
  invoice silently. (c) Render it as a tax invoice with the position stated on the document.
- **Why (c).** (a) is the legally cleaner answer but it is a *domain* decision, not a rendering one:
  a bill of supply is a separate document type with its own serial series, and inventing one in the
  renderer would put a second numbering scheme outside `invoice_sequences`. (b) is a confidently
  wrong tax document. (c) prints "All supplies on this invoice are exempt or nil-rated and no tax has
  been charged. A wholly exempt supply is ordinarily documented by a bill of supply under
  s.31(3)(c)…" — correct on its face, and visible to anyone reviewing it.
- **Consequences.** Q4 stays open with BigMantra. The tax columns print `0.00` rather than being
  blanked, so "nil" cannot be confused with "forgotten". If BigMantra want a real bill of supply, the
  work is a second serial series and a second template — the template is the easy half.
- **Amended by D51.** The exempt invoice also carried the tax-inclusive carve-out declaration, which
  contradicted its own exemption note. It no longer does. The document-type question is unchanged.

---

## Artifacts, second pass (2026-08-01)

*Four fixes to the artifact layer, three of them corrections to D45, D46 and D48. Each one is
recorded here as a decision rather than a patch note, because in every case there was a defensible
alternative that was rejected.*

### D49. Every percentage on a slide names the denominator it divided by

- **Context.** The deck said *"UPI was the biggest tender at 70% of takings"* on slide 5 and
  *"UPI accounted for 79% of counter takings against cash"* on slide 7. Both true — 70% over every
  tender including credit, 79% over cash and UPI only — and neither said which. A reader sees two
  numbers for one thing, two slides before the slide that argues the figures are trustworthy.
- **Alternatives.** (a) Delete one of them. (b) Use one denominator everywhere. (c) Name the base in
  the visible text of every share sentence.
- **Why (c).** (a) loses a real reading: "UPI beats cash at the counter" and "credit is a fifth of
  the shop" are different facts and both are worth having. (b) is the same loss dressed up — the
  cash-and-UPI comparison exists precisely *because* it excludes credit. (c) costs eight words and
  makes both sentences stand alone.
- **The rule, stated so it can be tested.** Two percentages describing the same underlying quantity
  either agree, or name the different bases they were divided by, in the visible text. One phrase per
  denominator, no denominator with two phrases — the table is in `docs/ARTIFACTS.md` §3.
- **What the sweep found.** Patching those two lines would have missed three more. The item shares
  used *"of everything the shop took"*, *"of turnover"* and *"of revenue"* for one denominator, and
  "turnover" is actively misleading next to a GST slide that means something else by taxable value.
  Gross margin as a share of sales was **computed twice** — floored basis points on the title card,
  re-divided floats on the provenance slide, which disagree in the first decimal for inputs like
  12.5501%. The reorder count was `len(reorder_list)`, and that list is `LIMIT 10`, so twelve items
  to order would print as ten beside a stock slide saying twelve.
- **Consequences.** `TestPercentagesOfTheSameQuantityReconcile`, against a deck built through the
  real tools with all four tender modes live. One test sweeps every percentage on every slide and
  names any sentence that states no denominator. The margin and reorder cases also have unit tests,
  because the end-to-end figures happen to agree and a test that can only fail on unlucky data is not
  a test.

### D50. `cgst_rate` / `sgst_rate` move into the payload — D46's exception is closed

- **Context.** D46 claimed the renderer does no arithmetic, with one exception: `half_rate_label`
  parsed "12%" and halved it, because `INVOICE_PAYLOAD_V1` carried only the combined slab.
- **Why it moved.** An intra-state invoice must print 6% + 6% against a 12% slab. That is not a
  styling choice about how to show one number; it is *what the document is required to state*. Which
  makes it invoice data, and invoice data comes from the tool. A seam with one exception invites a
  second.
- **Why not `bp // 2`.** The 0.25% slab is 25 bp and its half is 12.5 bp, which is not an integer —
  `bp_to_percent_str(25 // 2)` prints `0.12%`, quietly wrong. `documents.half_rate_str` works in
  millipercent (`bp * 10`), always even, exact for every slab and for any slab anyone adds.
- **Consequences.** The templates name `cgst_rate` / `sgst_rate` directly, so a payload missing them
  raises `InvoicePayloadError` instead of printing a rate nobody computed. `format.half_rate_label`
  is deleted. `test_the_half_rate_labels_are_exact_for_every_storable_slab` iterates `GST_SLABS_BP`
  itself, so adding a slab and forgetting its half fails.

### D51. The declarations depend on what the bill did — D48's exempt invoice contradicted itself

- **Context.** `docs/samples/invoice-wholly-exempt.pdf` printed *"Prices are inclusive of GST. The
  tax shown is carved out of the price, not added to it"* on a bill where every line is nil-rated,
  two lines below a note in bold saying no tax had been charged. The previous pass logged this as
  "redundant, not wrong".
- **The correction.** It is closer to wrong. It asserts a carve-out that did not happen, on the one
  page where the document is already having to explain that it is a tax invoice for an exempt supply.
  Everything else on that page is careful, which is what makes the line stand out.
- **Alternatives.** (a) Leave it. (b) Have the renderer drop it when every line is 0%. (c) Have the
  *tool* build `declarations[]` conditionally.
- **Why (c).** (b) would make the renderer decide what an invoice says, which is the whole thing the
  seam exists to prevent — and it is the argument the previous pass used for leaving it alone, which
  was right about the renderer and wrong about the conclusion. The decision belongs one layer up.
- **The condition is the tax actually shown**, not "every line is 0%": the sentence explains a figure
  on the page, and if that figure is zero there is nothing to explain. A mixed bill with some nil
  lines still carries tax and still carries the note.

### D52. `regenerate` rebuilds beside the issued file and moves it only on proof

- **Context.** D45 recorded `create_invoice_pdf(regenerate="true")` as an upstream defect: it
  rendered the file, collided on the UNIQUE `artifacts.idempotency_key`, rolled back, and returned a
  bare `CONSTRAINT_VIOLATION`.
- **Alternatives.** (a) Drop or loosen the UNIQUE constraint. (b) Insert a second row per invoice.
  (c) A named refusal, always. (d) Update the row, and gate the rebuild on it being the same
  document.
- **Why (d).** The constraint is right — one serial owns one artifact row — so (a) and (b) fix the
  symptom by removing the invariant. (c) leaves a documented parameter that can never succeed, and
  the legitimate case is real: the file has gone missing or arrived damaged, and the invoice has not
  changed at all.
- **The gate, and why a hash rather than trust.** The bill's figures are snapshotted and cannot move.
  The shop's own details are not — they come from `owner_prefs` on every build. Edit `shop_address`
  and a rebuild is a *second version* of a tax document the customer already holds. So the rebuild is
  written to `<invoice>.pdf.rebuild`, hashed against the recorded sha256, and moved into place only
  if it matches; a mismatch deletes the scratch file and refuses. Writing beside and moving on proof
  makes "the issued bytes never change" structural rather than a consequence of the renderer
  happening to be deterministic today.
- **No new refusal code.** The `RefusalCode` set is closed and enumerated on purpose, and the skill
  files describe recovery per code, so extending it is a tool-surface decision rather than a
  documents-layer one. `CONSTRAINT_VIOLATION` carrying both hashes, the reason, and next steps that
  name the credit note and the void is honest — an issued invoice really is a constraint. If the name
  is wanted, it is `ARTIFACT_DRIFT`.
- **The deck gets the opposite answer to the same collision.** `create_analysis_deck` had no reuse
  branch at all, so asking twice for one period raised the same error and lost the file. A deck for a
  period *should* pick up bills cut since the last one, so it replaces the row and refreshes
  `created_at` — the row describes the file on disk now. An invoice must not, and does not.
- **Consequences.** `test_a_forced_regenerate_cannot_corrupt_the_issued_document` keeps its name and
  its invariant and now asserts success; three tests join it — the drift refusal, the
  missing-file repair, and the deck rebuild. The plain path also checks the recorded file still
  exists before reusing the row, so the tool cannot hand the Telegram transport a path to nothing.

---

## Harness layer, second pass (2026-08-01) — after the second adversarial audit

Four findings at the harness/idempotency seam, one of them serious enough to invalidate a guarantee
this repository had written down twice. The pattern worth naming, above any individual bug: **the
docs were stronger than the code**, and that had now happened in two consecutive audits. Each entry
below therefore ends with what can be claimed, in the narrowest form that survives the test.

### D53. Idempotency keys are **positional within a turn**, not argument hashes — D18 revised

- **Context.** C1, and the worst of the four. `derive_key` hashed the canonical arguments, and the
  arguments come from a sampling model. On the one path where the tool-layer defence is load-bearing
  — a re-run of an update that has already run — a re-worded second pass produced a different key and
  the effect applied twice. Reproduced through the real tool layer, one `turn_key`, one update:
  `"50 packets"` → 3500 g, then `"50"` → 7000 g, then 10500 g.
- **Alternatives.** (a) Make the transport claim authoritative and crash-safe so the tool-layer key is
  never the only defence. (b) Key on `(turn_key, tool_name, ordinal)`. (c) Normalise the argument
  space so `"50 packets"` and `"50"` canonicalise identically before hashing. (d) All of the above,
  in layers.
- **Why (d), with (b) as the mechanism.** (c) fixes this case and not the general one — the next
  divergence is a re-ordered `lines` array or a rounded rupee string, and each is a new patch. (a) is
  necessary and is D54, but it cannot be the whole answer: a `failed` claim is legitimately
  retryable, so *some* re-run path has to exist and has to be safe. (b) makes the key stable under
  re-wording by construction, which is the property that was missing.
- **Why this is not the counter D18 rejected.** D18's objection was that a counter "has to be reset
  exactly once per turn, and if the transport ever forgets, replay protection silently disappears".
  Both halves are answered. The reset is not a separate step to remember: `turn_scope(turn_key)` is a
  context manager entered in the same method that claims the update, and leaving it destroys the
  counters, so a counter cannot outlive the turn it counts. And forgetting is not silent: outside a
  scope `derive_key` does **not** fall back to a stale counter, it falls back to D18's argument
  fingerprint and marks the key `#h<hash>` where a scoped key is `#n<ordinal>`. The weaker discipline
  is legible in the table, in the logs, and in an assertion.
- **Misalignment fails closed.** The residual risk of positional keying is that the re-run's Nth call
  of a tool is a *different* call from the original's Nth. That is caught rather than applied: the
  stored `request_fingerprint` is compared on every collision, and a mismatch is
  `IDEMPOTENCY_KEY_REUSED` with nothing applied and no stale result handed back. D18's fingerprint
  did not go away; it stopped being the key and became the check.
- **The replay lock.** Positional keying alone does not cover a re-run that does *more* than the
  original — split one `receive_stock` into two and the second key is genuinely new. A scope opened
  with `replay=True` therefore refuses any mutating call with no stored counterpart
  (`CONSTRAINT_VIOLATION`, `reason: "replay_lock"`). Reads are untouched, so the model can still find
  out what happened and report it.
- **Scopes are keyed by `turn_key`, not by thread and not by `ContextVar`.** Both were implemented
  and both are wrong. A `ContextVar` never reaches the tools: the Agent SDK dispatches an in-process
  MCP call from a task spawned at *connect* time (`_task_compat.spawn_detached`, called from
  `Query.start` and `_spawn_control_request_handler`), which copied its context before any turn
  existed. A thread-local does reach them — one event loop, one thread — but two chats run
  concurrently by design (D38), so "the scope on this thread" is whichever turn most recently
  suspended, and the wrong answer there is a silent downgrade to fingerprint keying. `turn_key` is
  already the unique identity of an update and the call already carries it on `ToolContext.turn_key`,
  so the lookup needs no ambient state. Two tests pin it: two interleaved chats, and a dispatch from
  a task created before the turn began.
- **A cost of D18 is refunded.** D18 accepted that two *deliberately identical* mutating calls in one
  turn collapse into one — "the one visible edge is `open_bill` twice with no arguments". Under
  positional keying they are ordinals 0 and 1 and both run, which is the better behaviour. `TOOLS.md`
  documents the old edge and needs the paragraph removed; that file belongs to the tools layer.
- **What can be claimed.** *For one Telegram `update_id`, no mutating tool call is ever applied more
  than once, however differently the model phrases itself on a second pass.* Not claimed: that a
  re-run is a faithful replay (a diverging re-run gets refusals, not stored results), and not claimed
  for callers that cannot open a scope, which get D18's fingerprint keying and say so in the key.
- **Consequences.** `src/kirana/tools/idempotency.py` grows the scope, the positional derivation and
  the replay lock. `tests/test_agent_idempotency.py` 7 → 15. The old
  `test_a_crashed_turn_reruns_without_double_applying` is deleted: its script was fixed, so the
  re-run's arguments were identical as a property of the fixture rather than of the system, and it
  could not fail. Its replacement varies the phrasing and was watched failing against the old
  implementation (`assert 10500 == 3500 + 3500`) before being made to pass.

### D54. Claim liveness is **who holds it**, not how long they have held it

- **Context.** M5. `STALE_TURN_SECONDS = 600`, but a process that dies mid-turn restarts in seconds
  and Telegram redelivers immediately. The claim still read `in_progress` and still looked fresh, so
  the redelivery was dropped as "in flight": no reply, no error, nothing the owner could see. The
  ten-minute path documented in `HARNESS.md` was unreachable on any realistic crash timeline.
- **Alternatives.** (a) Shorten the timer. (b) A heartbeat column the running turn touches. (c) A
  process/boot id on the claim row. (d) Leave it and document the hole.
- **Why (c).** (a) trades one wrong answer for another — short enough to catch a crash is short
  enough to abandon a slow-but-alive turn, and a bill can legitimately run a minute. (b) is correct
  and is the right answer for a multi-poller deployment, but it needs a writer on a timer and a
  second failure mode when that writer stalls. (c) answers the question in one comparison with no
  timer at all, and the deployment already guarantees exactly one poller. The timer survives as a
  backstop for the one case an id cannot cover: this process still alive, holding a claim for a turn
  that is genuinely gone.
- **And it does not re-run.** Failing closed was already right; the fix is to stop failing *silently*.
  Re-sampling the model against a shop whose state has already partly moved cannot reproduce the
  original turn — it can only produce a mixture of replays and refusals with a confident sentence on
  the end. So an abandoned claim is closed out as `failed` and the owner is told plainly that the
  message died part way and may have partly landed. A flat, accurate report beats a re-enactment.
- **Cost, accepted.** With two pollers a live turn on machine A looks abandoned to machine B. The
  consequence is bounded — B refuses to run it, so nothing applies twice — but the message would be
  wrong. `fly.toml` runs one machine; if that ever changes the fix is (b), not a longer timer.
- **Consequences.** `claimed_by` in migration `0004`; a new `abandoned` claim reason; `ABANDONED_TURN`
  in the runtime. Related: every harness-authored sentence now goes out through the **sink** rather
  than only into `TurnResult.texts`, because the transport streams from the sink and never reads
  `texts` back — so the timeout note and the crash note had been composed and never delivered.

### D55. `/new` supersedes a chat rather than locking it, and an **epoch guard** makes it stick

- **Context.** M4. `reset_chat` took no per-chat lock while `concurrent_updates(True)` was on, so an
  in-flight turn finished after `/new` and re-inserted the `agent_sessions` row it had just deleted.
  The owner is told the conversation is cleared and his next message resumes the old one. This is
  exactly the §6 recording scenario.
- **Alternatives.** (a) Take the per-chat lock in `reset_chat`. (b) Cancel the in-flight turn. (c) An
  in-memory "superseded" flag checked before the save. (d) A durable per-chat epoch, bumped and
  deleted in one transaction, with the session write conditional on it inside the same transaction.
- **Why (d), with (c) alongside it for output.** (a) makes `/new` wait up to the 240 s turn timeout
  for its own reply, which is a worse bug than the race. (b) leaves a `CancelledError` propagating
  through the Telegram handler and risks tearing SQLite connections out from under a committing
  tool. (c) alone still has a window: check flag, `/new` runs, write. (d) has no window at all,
  because the read of the epoch and the write of the row are in one `BEGIN IMMEDIATE` — the same
  shape as every other guard here, the check inside the transaction that performs the effect.
- **The layering is deliberate.** The epoch is the guarantee; the in-memory flag is a courtesy that
  stops a dead conversation narrating, and deferred teardown is housekeeping. Stating which is which
  matters, because only the first survives someone forgetting the other two.
- **Durable state is never rolled back.** A bill the superseded turn had already finalised stays
  finalised, and the owner gets one line saying so. `/new` clears conversation; it has never had, and
  must never have, the power to reverse a committed sale.
- **Consequences.** `chat_resets` in migration `0004`; `save_session(..., epoch=)` returns a boolean;
  three tests, all watched failing against the old `reset_chat`.

### D56. A model-supplied `idempotency_key` is refused inside a turn

- **Context.** M3. `registry.dispatch` does `args.pop("idempotency_key", None)` and prefers it over
  the derived key. `TOOLS.md` justified this with a test asserting no tool schema exposes the
  property — which proves the model is not *told*, not that it cannot *send*. The in-process MCP path
  does no JSON-Schema validation, so three model-chosen keys received the same stock three times.
- **Alternatives.** (a) `registry.dispatch` ignores the argument entirely. (b) It ignores the argument
  when a turn is in progress. (c) JSON-Schema validation on the MCP path. (d) The idempotency layer
  refuses a key its own turn scope did not issue.
- **Why (d) here, with (b) proposed.** (b) is the cleanest fix and belongs in `registry.py`, which is
  the tools layer's file — it is written up for them rather than edited across the boundary. (a)
  breaks the legitimate explicit-key path that a scheduled job or a CLI would use, and which
  `test_tools_idempotency.py` covers. (c) is a larger change to a seam the SDK owns. (d) closes the
  hole completely inside the one tools file this work owns, and states the rule in the place the rule
  belongs: **inside a turn, the only keys honoured are the ones that turn's scope issued.** Outside a
  turn nothing changes, so the job/CLI path is untouched.
- **Consequences.** An `INVALID_ARGUMENT` refusal naming the rejected key, before the transaction
  opens. `test_a_model_supplied_idempotency_key_is_refused`: three guesses, three refusals, zero
  packets received. Belt and braces would be (b) as well, and it should still be done.

### D57. `--check` reports the binary that will actually be spawned

- **Context.** `--check` printed `shutil.which("claude")` — `~/.local/bin/claude` on this machine —
  while the runtime used the binary bundled in the `claude-agent-sdk` wheel inside `.venv`.
- **Why it matters.** Locally, nothing. But `HARNESS.md` §8's whole deployment argument is that the
  bundled binary exists (no Node in the image, glibc base not Alpine), so a check that reports a
  different binary is worse than no check: it is evidence for a claim it does not actually support.
- **Consequences.** `resolve_cli_path` in `agent/config.py` mirrors the SDK's `_find_cli` order —
  explicit env var, bundled, `PATH`, the SDK's fallback list — and returns *how* it was found so the
  output is auditable. A test pins bundled-over-`PATH`, so a future SDK reordering fails the build
  rather than silently making the docs wrong again.

### D58. Recalled notes render in their **own element**, with `trust="unverified"`

- **Context.** M2, harness half. The tools layer fenced `note_*` at the source — `ctx.prefs()`
  excludes them, `ctx.notes()` returns them — which left notes reaching no turn block at all: fail
  closed, correct as an interim state, and not the end state, because "remember X" should still work.
  `store_context_block` is the renderer and had to grow the second half.
- **Alternatives.** (a) Put them back in `<store_context>` under their own sub-heading. (b) A separate
  element with a different `source` and an explicit trust level. (c) Do not inject them at all; make
  the model call a tool to read a note. (d) Inject them, but strip anything that looks numeric.
- **Why (b).** (a) is the finding: whatever is inside `<store_context source="database">` is a line
  away from `shop_gstin` under a heading that says *the owner set these*, and a sub-heading is not a
  strong enough signal against that framing — the element's own attributes are what the model reads
  as provenance. (c) is defensible and was close: it makes recall an explicit act. It loses the thing
  that makes standing preferences work, which is that they apply without the model having to think of
  asking. (d) is a filter over free text written by the component we are protecting against, and
  "looks numeric" is not a category — `"Ramesh's usual is the 5kg"` carries no digits and is still a
  claim about the catalogue.
- **The asymmetry that decides it.** A note is durable like a preference and unverified like the
  conversation. It is neither of the two existing categories, so it gets a third label rather than
  being filed under whichever is closer. `HARNESS.md` §5 grew a column for the same reason.
- **The caveat is blunt on purpose.** It names price, GST slab, stock figure, HSN code and GSTIN —
  every category a tool can answer properly — and names `find_products` and `get_preferences` as the
  way to get them. This is the only place in the system where context knowingly repeats something
  unverified back to the model, and a mild label would be worse than none, because it would make the
  block look considered while leaving the framing problem intact.
- **Empty means absent.** No notes, no element. An empty `<recalled_from_conversation>` is an
  invitation to fill it, and the block already has a "none set" idiom for preferences that reads as
  informative there and as a prompt here.
- **Fails in the safe direction.** The exclusion is at the source, so the worst `_compose` can do is
  forget to pass `notes` — which loses recall rather than laundering it. That is the right way round,
  and it is why the fence is in `ToolContext` rather than in this renderer.
- **Consequences.** `store_context_block(prefs, *, owner_id, notes=None, now=None)`; `NOTE_CAVEAT` in
  `agent/prompt.py`; `_compose` reads both. Three tests, one of them watched failing against the
  pre-fix renderer with `note_pickup` sitting between `alert` and `shop_address`.

### D59. D53's raw-`dispatch` caveat is retired — the fix is now universal

- **Context.** D53 shipped positional keying but could only open a scope from `AgentRuntime`, so
  anything driving `kirana.tools.dispatch` directly kept D18's fingerprint keying. That was recorded
  honestly as a documented limit rather than papered over.
- **What changed.** The tools layer took the proposal in D53's consequences: `ToolContext.begin_turn`
  — which *is* the turn boundary — closes the previous scope and arms the next, and `dispatch` calls
  `ensure_turn_scope()` before deriving a key, opening one only if nobody already owns it. The
  arm/open split exists because `turn_scope` raises on a duplicate key and `AgentRuntime` was already
  correct; opening eagerly in `begin_turn` would have broken the one caller that did not need fixing.
- **Verified, not assumed.** The same two-call script that produced `3500 → 7000 → 10500` through raw
  `dispatch` now produces `3500 → 7000 → IDEMPOTENCY_KEY_REUSED`, matching the harness path exactly.
- **What is still narrower than it sounds.** The *keying* is universal; the **replay lock** is not,
  and cannot be — only the transport knows an update is being re-run, so `replay=True` is only ever
  set by `AgentRuntime`. A caller that sets a `turn_key` and re-runs itself gets stable keys but may
  still create new effects. `HARNESS.md` §4 says this in place of the retired caveat, because
  replacing an honest limit with silence would be the same mistake in the other direction.

---

## Session close (2026-08-01 → 02)

### D60. UX is judged by a separate agent, against a running bot, before the recording

- **Context.** Four build agents and an auditor all judged the system by whether it is *correct*.
  Nothing judged whether it is pleasant to use at a counter with a customer waiting — and the brief's
  first deliverable is a bot BigMantra drive themselves, so their first impression is formed in about
  ninety seconds of conversation, not by reading `docs/`.
- **Alternatives.** (a) Fold UX into the harness engineer's remit. (b) Judge it from `--console`.
  (c) Leave it to the recording session and fix what jars.
- **Why a separate agent driving Telegram Web.** (a) asks the author of the transport to critique the
  transport, and the failure modes here — a fifteen-second silence, markdown rendering as literal
  asterisks, a message split at a bad boundary — are invisible to whoever wrote the code and knows
  what it is doing. (b) is worse than useless: console mode hides chunking, typing indicators,
  attachments and ordering, which is most of what there is to evaluate. (c) discovers the problems
  while the camera is running.
- **Consequences.** `telegram-ux-critic` requires the bot to actually be polling and is instructed to
  stop rather than fall back to console. Two constraints are written into its brief because an
  unconstrained UX agent would break this project: it must not propose anything that turns the chat
  into a menu (a button that *submits a decision the model asked for* is fine; one that *routes
  intent* is the automatic fail), and it must not move a business rule out of the tool layer — in
  particular an inline-keyboard confirmation must preserve D117's guarantee that redemption happens
  in a later turn than issuance.

### D61. The bot runs locally for the review rather than being deployed

- **Context.** Deliverable #1 is a live bot, kept running during review.
- **Alternatives.** (a) Deploy to fly.io. (b) Run locally under `caffeinate`. (c) Both.
- **Why local, for now.** Telegram long-polls, so the bot dials out and needs no public IP, no port
  forwarding and no TLS — it works behind NAT from a laptop. It also needs **no
  `ANTHROPIC_API_KEY`**, because the SDK inherits the `claude` CLI's keychain credentials; only a
  container forces one to be provisioned. Against that, the Docker image has never been built
  (Docker is not installed on this machine), so (a) carries an unknown first-build cost at exactly
  the wrong moment.
- **Consequences.** Uptime is bounded by the laptop being awake and online. Telegram queues updates
  for ~24h and the transport processes the backlog on restart, so nothing is *lost* — but a reviewer
  who waits an hour for a reply has already formed a view. Revisit if the review window stretches
  beyond a day or two. If it is deployed later, `fly scale count 1` is load-bearing rather than
  frugal: a second poller would read another instance's in-flight claim as abandoned and tell the
  owner so. Nothing would apply twice — the claim row carries the instance id — but the message
  would be wrong.

---

## Tool layer, third pass (2026-08-02) — closing the gaps the live Telegram run found

Source: `session-logs/UX_FINDINGS_2026-08-02.md`. Findings F1, F3, F4, F6, F8 and half of
F11 land on this layer. F2, F5, F7, F9, F10 are transport and belong to the harness agent
(D122–D139). The band D140–D159 is this pass.

### D140. There is a `list_catalogue` tool, and a listing is a different question from a lookup

- **Context (F6).** *"show me the full stock list with prices and gst"* had no answer.
  `find_products` **refuses an empty `queries` list** (by design — it is a search),
  `get_low_stock` returns only what is low, and nothing listed. This is a real hole in the capability
  surface rather than a phrasing problem — and it produced the worst-worded sentence of the
  run (F1), because the model had to explain a gap to the owner in the middle of a bill.
- **Alternatives.** (a) `find_products(all: true)`, or letting an empty `queries` list mean
  "everything". (b) A `limit`-only listing with no paging, like `get_low_stock`. (c) Widen
  `get_low_stock` with a `include_healthy` flag. (d) A new paged read tool inside inventory.
- **Why (d).** (a) makes one tool answer two questions with two return shapes, and it would
  make the empty-query refusal — which is *correct* for a search — unreachable, so a model
  that forgot to pass names would silently get the whole catalogue instead of being told to
  ask. (c) is the same fault: the reorder list is sorted by deepest hole and carries
  shortfall and 30-day velocity, none of which mean anything on a row that is not low.
  (b) is D141.
- **Consequences.** Inventory is seven tools. The refusal in F1 becomes unnecessary rather
  than better-worded, which is the right way to fix a capability complaint.

### D141. The listing is paged, the ceiling is hard, and there is no "everything" argument

- **Context.** This shop has 15 SKUs. The same shop with a wholesale counter has 400. A
  single call that returns all of them spends the context window on a list nobody reads and
  leaves every later turn in the conversation with less room to think in.
- **Alternatives.** (a) No paging, trust the shop to stay small. (b) `limit` with no
  ceiling. (c) `page` + `page_size` with a hard maximum. (d) A cursor/`after_sku` token.
- **Why (c).** (a) and (b) both put the context budget in the model's hands, and the model
  has no way to know how many rows it is about to ask for. (d) is more correct under
  concurrent writes and buys nothing here: a catalogue is not a feed, rows are not inserted
  between pages at counter speed, and an opaque cursor is harder for a model to reason about
  than "page 2 of 3". A test asserts the schema has exactly four properties, so an `all`
  flag cannot be added without the test noticing.
- **The default is set by the output medium, not the database.** 20 rows, because the
  destination is one Telegram bubble on a phone and twenty lines of
  "name — pack — price — slab — on hand" is about one screen. The **maximum is 50**
  (~18 kB of JSON at 374 bytes a row, measured) and that one is the context guard.
- **Consequences.** "Show me everything" on a 400-SKU shop is 20 pages, each of which costs
  the model a round trip it has to decide to spend. The envelope carries `page_count`,
  `total_count`, `has_more` and `shown` ("1-5 of 15") so a partial answer cannot be
  mistaken for a complete one, and the `categories` menu with counts is returned on every
  page so the model can offer to narrow instead of paging blindly. `stock_health` is
  counted over the whole filtered list rather than the page for the same reason: a per-page
  "2 running low" is true and useless, and reads as a statement about the shop.

### D142. An oversized `page_size` is capped **with a warning**, not silently and not by refusing

- **Context.** `page_size: 500` has to do something.
- **Alternatives.** (a) Clamp silently (the existing `max(1, int(limit))` idiom elsewhere).
  (b) Refuse with `INVALID_ARGUMENT`. (c) Clamp and emit a `PAGE_SIZE_CAPPED` warning.
- **Why (c).** (a) is the dangerous one: the model asked for everything, got a page that
  looks complete, and tells the owner "that's the lot" over page 1 of 8. (b) costs a round
  trip for something entirely recoverable. The envelope already has a `warnings` channel;
  this is what it is for. The warning names the page and the page count in the same
  sentence, so the correction is impossible to skim past.

### D143. An unknown category is refused with the real categories, not answered with an empty list

- **Context.** `category: "Dairy Products"` when the shop's word is "Dairy".
- **Alternatives.** (a) Substring/fuzzy match to the nearest category. (b) Return zero rows.
  (c) Refuse with every category the catalogue actually uses, and its count.
- **Why (c).** (b) has the model tell the owner *"you carry nothing in dairy"* — a statement
  about the shop manufactured out of a typo, and exactly the class of confidently-wrong
  answer the grounding rule exists to prevent. (a) is a tie-break, and the same objection
  applies as to resolving `'atta'` by stock or margin: the tool would be making the owner's
  decision silently. This is the "return candidates, never guess" discipline applied to a
  filter argument instead of to a product name.

### D144. The listing row is a **lean** shape, deliberately different from `product_card`

- **Context.** `product_card` is ~20 keys and ~900 bytes. It is fat on purpose (D-era
  reasoning: one item, deep questions, no second round trip). A listing is the opposite
  trade — many rows, read shallowly.
- **Alternatives.** (a) Reuse `product_card`. (b) A new `catalogue_row` with name, pack,
  `priced_per`, price, slab, HSN, on-hand, reorder level, state. (c) Let the caller pick
  fields.
- **Why (b).** (a) costs ~2.4× the context for cost, margin, MRP, the tax-inclusivity note
  and the pack breakdown — none of which a shelf list reads. (c) is a query language in a
  tool schema, and it moves a presentation decision into the model's arguments. Everything
  the row drops is one `find_products` call away, keyed by the `sku_code` the row already
  carries, and a test asserts a listing row stays under half a lookup card.
- **What is kept, and why.** `priced_per` survives the diet even though it is derivable,
  because "₹30.00" against a 250 g packet is the exact place a model would say "per kilo".

### D145. The listing's ordering is fixed, not an argument

- **Why.** Paging is only coherent under a stable total order. A `sort` argument would let
  page 1 and page 2 of one listing disagree about which rows they contain. The order is
  category → name → `sku_code`, which is also roughly how stock sits on a shelf, and the
  `sku_code` tiebreak stops two identically-named rows swapping places between pages.

### D146. The counter-voice block is duplicated verbatim into all six playbooks

- **Context (F1, F8, F11).** The bot told the owner, in the third person and by tool name,
  *"No tool here gives full catalogue dump — `find_products` needs item names"* and
  *"owner must state it"*; and answered `add atta` with three question marks, the quantity
  asked twice. None of this is a rule a tool can enforce — nothing in the books goes wrong.
  The message is simply written for the wrong reader.
- **Alternatives.** (a) The system prompt. (b) A seventh `kirana-voice` playbook. (c) The
  same block, verbatim, in all six existing playbooks, pinned by a test. (d) An include
  mechanism in `skills.py` so the text lives in one file.
- **Why (c).** (a) is the *right* home — always in view — but the system prompt belongs to
  the harness agent, and this pass does not touch `src/kirana/agent/*`. **This is worth
  revisiting: if the harness ever wants it, the block should move there and the six copies
  should go.** (b) fails for a concrete reason: the leak happens *mid-turn while building a
  bill*, and a model deep in a bill does not stop to read a style guide it has to choose to
  open. (d) would break the property `docs/TOOLS.md` §6 claims — that these files work
  unmodified with the built-in `Skill` tool — for a saving of about a hundred lines.
- **Consequences.** Six copies, and drift is the obvious risk;
  `TestEveryPlaybookCarriesTheSameVoice` asserts all six exist and that the set of extracted
  blocks has exactly one member. The example SKU code in the block is a made-up
  `BRAND-ITEM-1KG`, and a test asserts no seeded `sku_code` appears in it — a real code
  would be a catalogue fact in a playbook, which is D120.

### D147. Guidance for `add_product` asks for all four required fields in one sentence

- **Context (F3).** The bot offered to add a product and asked for pack size, MRP and cost.
  The owner supplied all three. The bot then demanded the GST slab. `add_product` requires
  `name`, `gst_rate_percent`, `mrp_rupees`, `cost_rupees` — the offer asked for three of
  four and one of those (pack size) is optional.
- **Alternatives.** (a) Make the tool refuse more helpfully — list *all* missing required
  fields at once. (b) Relax the requirement and infer the slab from a similar item.
  (c) Playbook guidance to ask for all four in one line, with the slabs inline.
- **Why (c), and why not (a).** `dispatch` already lists every missing required argument in
  one refusal (`registry.py:92-99`), so the tool side was never the problem: the model never
  made the call. This failure is entirely in what the model *offered*, which is exactly what
  a playbook is for. (b) is forbidden — inferring a slab from a neighbouring product is the
  invented-tax-rate failure, and two items can share an HSN heading on different slabs.
- **On listing the slabs inline.** GST slabs are statutory and identical in every shop in
  India, so naming them is not a catalogue fact and does not violate D120 — the guard's own
  rule is a figure *beside the name of something this shop stocks*. Which slab applies is
  still the owner's to state, and the playbook says so in the same breath.

### D148. Preferences are read back in shop language, from the label the tool already returns

- **Context (F4).** Twelve raw snake_case keys went out as a config dump, including a SKU
  code where a brand name belongs and `low_stock_alert: 1`. `get_preferences` already
  returns a `what_it_does` label per key (`preferences.py:138-142`); the model dropped it.
- **Alternatives.** (a) Have the tool render a human sentence per preference. (b) Add a
  `format: "prose"` argument. (c) Playbook guidance to use the label, resolve
  `default_brand_*` through `find_products`, and turn a boolean into a sentence.
- **Why (c).** (a) writes the shopkeeper's sentence in our code — the failure the brief
  names, in miniature, and it would also have to decide *which* settings matter, which is a
  judgement about what the owner asked. (b) is (a) with a flag. The data was already
  correct and complete; only the composition was wrong, and composition is the model's job.

### D149. `add atta` with no open draft is one question, not three

- **Context (F8).** *"No open bill. How much atta — and start new bill? Default brand is
  Aashirvaad 5kg, quantity?"*
- **Why the guidance is "open the draft".** Opening a draft is not a decision the owner has
  to make: it allocates no serial, moves no stock, and `discard_draft` throws it away. The
  only question that genuinely needs him is which candidate he means. The quantity usually
  arrives inside his answer.
- **Not a router.** This is sequencing advice in a playbook the model may ignore; no code
  branches on the word "atta", and the ambiguity itself still comes from
  `find_products` returning `resolution: "ambiguous"` with candidates and no tie-break.

---

## Harness/transport, third pass (2026-08-02) — after the live Telegram UX run

Source: `session-logs/UX_FINDINGS_2026-08-02.md`, 34 turns of @gupta_kirana_bot driven through
Telegram Web. Zero errors and zero silences; every finding is about how the chat *reads*, not
whether it is correct. That is what makes this block risky rather than cosmetic, and the constraint
underneath all eighteen decisions is one sentence:

> Every one of these changes had to be built without the transport ever reading a message. A UX
> improvement that inspects what the owner or the model said, to decide what to do, is the router
> the brief calls an automatic fail — wearing nicer clothes.

Two of the seven proposals ship **switched off** (D131, D133) and one was **rejected as specified**
and rebuilt from a different source (D131). Both facts are in here rather than in a summary,
because a decision log that only records the things that worked is a marketing document.

### D122. Mid-turn assistant text is held, and released on a **clock**, never on its content

- **Context.** F1, the worst finding of the run. `conversation.py` flushed pending assistant text
  before *every* `ToolUseBlock`, on the reasoning that "the model said something and is now going to
  work: that sentence is worth sending before the tool runs". Sometimes true. Verbatim on the
  owner's phone, mid-bill: *"Owner explicitly said "Aashirvaad atta 5kg" — that's AASH-ATTA-5KG,
  ₹285.00, matches default too. Building bill now."* Then 6.4 s of nothing, then the bill. Twice more
  it leaked tool names outward: *"No tool here gives full catalogue dump — `find_products` needs item
  names."* Same root cause as F7, one thought arriving as two bubbles.
- **Alternatives.** (a) Classify each pending chunk as owner-facing or scratchpad and send only the
  first. (b) Ask the model in the system prompt not to think out loud. (c) Never flush early; send
  once at `ResultMessage`. (d) Hold by default, release on a wall-clock threshold.
- **Why (d).** (a) is a classifier over model output inside the transport — the automatic fail, and
  the fact that it classifies the *assistant's* text rather than the *owner's* makes it no better.
  (b) is a business-adjacent instruction in a prompt, which this repository has spent D32 and a test
  refusing to do, and it would not hold anyway: the leak is the model narrating, and prompts do not
  reliably suppress narration. (c) is right for the measured distribution — p50 5.3 s, p90 9.2 s —
  and wrong for the tail: a 40 s turn saying nothing is the failure mode the flush existed to
  prevent. (d) keeps both: `narrate_after_s` (default 8 s, `KIRANA_NARRATE_AFTER_S`) suppresses
  narration on the ~90% of turns that finish inside it and restores it on the ones where silence
  actually hurts.
- **The property that matters.** `slow_enough_to_narrate()` reads exactly two things: a monotonic
  clock and a float from config. It cannot see the text, and a test asserts that its body contains
  no reference to one. The no-router guarantee is untouched, which is the only reason this was a
  legitimate fix at all.
- **Consequences.** On a fast turn the owner gets one message instead of two, and gets it slightly
  later — the first sentence now waits for the last. That is a real cost and it is the trade: the
  live run showed the early sentence was as often noise as signal. `0` restores the old behaviour
  exactly and a negative value never narrates, both tested, so the next UX round can move the dial
  rather than re-argue the design. The typing indicator, which covered every one of those silences
  and is the single best thing in the run, is untouched.

### D123. The progress benefit moves from prose to the indicator and the note

- **Context.** D122 removes the only reason the mid-turn flush existed. Something has to carry
  "I am working" on a 6-second turn, because the reply now arrives at the end of it.
- **Why this is not a regression.** `sink.on_tool` still fires the instant the model calls a tool —
  D122 only changed what happens to *text* at that boundary. So the transport learns about every
  step in real time and can say so without quoting anything the model wrote. D129 is what it says.
- **Consequences.** Progress is now something the transport composes from facts it owns (elapsed
  time, tool name) rather than something it forwards from the model. That is the correct ownership:
  a sentence about the shop belongs to the model, and a sentence about the *bot* belongs to the bot.

### D124. The reply-quote is attached only when the message being answered is no longer the newest

- **Context.** F-adjacent, and it cut both ways in the run. Every reply quoted the message above it,
  which doubles the height of the chat and tells the owner nothing — except in the one case where
  two messages were in flight (6.1 s and 11.0 s), where the quotes were the only thing that paired
  answers to questions.
- **Alternatives.** (a) Never quote. (b) Always quote (the previous behaviour). (c) Quote when a
  second message arrived while the first was running.
- **Why (c).** It keeps the value and drops the noise. The bookkeeping is one integer per chat — the
  newest inbound `message_id` — and it is a *message id*, not a message: `_ChatTraffic` cannot read
  text even in principle.
- **The subtlety that made it work.** The decision is taken when the reply is **sent**, not when the
  turn starts. The case the quote exists for is precisely one where the second message arrives
  *during* the first turn, so a decision made at turn start would always answer "no". This is why
  `TelegramSink` holds a reference to the traffic record instead of a pre-computed `reply_to`.
- **Consequences.** In the two-in-flight case the *older* reply is quoted and the newer is not,
  which reads correctly (the unquoted one is the answer to the last thing the owner sent) but is not
  symmetric. Rejected the symmetric version — quote both once any overlap is detected — because it
  needs a second piece of state and buys one bubble of clarity in a rare case.

### D125. Document captions are lifted from the envelope, and are a **join** and never a format

- **Context.** F2. `send_document` was called with no `caption=`, so an invoice arrived as a bare
  file: no total, no customer, no period, and the chat-list preview for the whole conversation
  became "📎 INV-2026-27-00001.pdf". The data was already in the envelope and was being thrown away
  — `documents.py:501` returns `invoice_no` and `payable` beside `kind`/`path`, `:620` returns
  `period` and `headline`, and `artifacts._walk` kept five keys and dropped the rest.
- **Alternatives.** (a) Have the model write the caption. (b) Compute a caption in the transport
  from the paise integers, which are right there in the same dict. (c) Lift the pre-formatted
  `display` strings and join them.
- **Why (c).** (a) reintroduces the courier problem that `artifacts.py` exists to avoid — the
  caption would vanish the first time the model paraphrased. (b) is the one that had to be refused
  loudly: `payable` carries `{"paise": 49300, "display": "₹493.00"}`, and reading `paise` would make
  the transport a place where money is rendered. It would work, and it would be the beginning of
  rupee formatting living in two places.
- **How the rule is enforced rather than promised.** `_lift()` returns a value **only if it is
  already a `str`**, so an integer cannot reach a caption by accident. `caption()` does nothing but
  `" · ".join(...)`. A test asserts that every non-separator part of a caption occurs *verbatim,
  quoted, inside the JSON of the envelope it came from* — so if the tool layer changed how it renders
  rupees, the caption would change with it and no code here would need editing.
- **Consequences.** An invoice reads `INV/2026-27/00001 · ₹493.00`; a deck reads
  `2026-07-27 to 2026-08-02 · ₹4,120.00`. The UX report's example included the customer name
  (`… · Ramesh`) and that is **not** shipped, because `create_invoice_pdf`'s envelope does not carry
  one. Adding it is a tool-layer change and is written into the hand-back rather than faked here.
- **⚠ Superseded in part by D158 and D160.** Two claims above are no longer true of the code.
  The customer name **does** ship — D155 put it on all three of `create_invoice_pdf`'s success
  paths in the same pass this was written, so the hand-back was already closed when the paragraph
  was recorded; D160 adds the lift that reads it. And the worked examples were aspirational: the
  turn scraped the records correctly and then re-walked them, so until D158 a live deck arrived with
  **no caption at all** and a live invoice with only its serial. The mechanism described here is
  right; what shipped was not.

### D126. Captions are paired to files by **path**, not by position

- **Context.** Small, and the kind of thing that only shows up in the recording. `artifact_paths()`
  drops records whose file is missing from disk; zipping that filtered list against the unfiltered
  record list would put the deck's total under the invoice.
- **Consequences.** One dict comprehension, and a test that sends two documents in one turn and
  checks each caption landed on its own file.

### D127. The progress note is **one message, edited**, not a new message per step

- **Context.** F-adjacent. The note said "Working on it…" once, at 12 s.
- **Alternatives.** (a) Post a fresh note per step. (b) Keep the first note's `message_id` and
  `edit_message_text` it.
- **Why (b).** Three "still working" bubbles in a row is the shape of a bot in trouble, and it
  pushes the actual answer off the screen on a phone. Editing keeps the whole turn to one line of
  chat that changes as the work moves.
- **Consequences.** The note stays visible after the turn, showing the last step ("Cutting the
  bill…"). Deleting it on completion was considered and left alone: a small honest trace of a slow
  turn is worth more than a perfectly clean transcript, and a failed delete is worse than a stale
  line. Revisit with the second UX round.

### D128. The step phrase comes from a static `tool_name → phrase` map, and the map decides nothing

- **Context.** This is the one in the block that most resembles the thing the brief forbids, so it
  is worth being exact about why it is not.
- **Why it is not routing.** Routing is *choosing* the tool from the message. This map is read
  **after** the model has chosen a tool and the tool is already running, and its output is a string
  that goes on screen. Delete the whole map and every turn behaves identically with
  `GENERIC_STEP` on the note; change a phrase and one word on a screen changes. Nothing branches on
  it. A test asserts that an unknown tool name falls back cleanly, so the map is never authoritative
  and a new tool needs no entry in it.
- **Alternatives.** The honest fallback in the UX report was a generic "Working on it…" at 5 s
  edited to "Still on it…" at 15 s, and it was genuinely tempting. Rejected because it is *less*
  informative for the same mechanism and the same code path, and because the argument against the
  map ("a lookup on a name") proves too much — `STEP_PHRASES` is the same category of object as the
  log line that already prints tool names.
- **Consequences.** 28 phrases to keep vaguely current. No phrase names a tool and none is a
  question, both asserted, so the note cannot be mistaken for the model talking.

### D129. `progress_after_s` drops 12 s → 5 s, and the activity loop ticks at 0.5 s

- **Context.** Measured: p50 5.3 s, p90 9.2 s, max 14.5 s. At a 12 s threshold the note fired on
  essentially nothing, and on the turns where it did fire it arrived when the work was nearly done.
- **Consequences.** The loop had to be decoupled from the typing cadence to show a step change
  promptly, so it now wakes every 0.5 s and sends a typing action every `typing_interval_s` as
  before. **The typing indicator's behaviour is unchanged and that was the constraint**: the tick is
  clamped to never exceed the typing interval, and a test drives the loop for 1.1 s at a 0.2 s
  interval and counts the actions. The live run had the indicator continuously visible on every
  single turn; regressing it to fix a note nobody had seen would have been a bad trade.

### D130. Exactly two commands are published to BotFather, and a test enumerates the ones that are not

- **Context.** F5: nothing was registered, so the composer had no commands button and a shopkeeper
  who scrolled past the greeting could not discover `/new`.
- **Why only `/new` and `/help`.** Both are transport-level: one clears the conversation, one prints
  static text, and neither reaches the model. A `/bill` or a `/stock` in that menu would be an intent
  router with Telegram's own autocomplete drawn on it — and would be worse than a router in code,
  because it teaches the owner to use it.
- **Consequences.** `register_commands` runs in `post_init` on every start, so the menu cannot drift
  from `BOT_COMMANDS`. A `TelegramError` there is logged and swallowed: a bot that will not come up
  because a command menu could not be published is a worse bot. A test asserts the tuple is length
  two and intersects an explicit list of thirteen domain words at zero.

### D131. Inline buttons are built, sourced from **ambiguity candidates**, and ship **off** — the report's `next_steps` mechanism was refuted by the code

- **Context.** P6, and the one proposal whose preferred mechanism did not survive contact with the
  tool layer. The report specified: render buttons from the structured `next_steps` field that
  refusal envelopes already carry, `callback_data` being an opaque id resolving to *"the literal
  sentence the model wrote"*.
- **What reading the code showed.** Five things, any one of which is disqualifying.
  1. `next_steps` are **imperatives addressed to the model**, not options addressed to the owner.
     Verbatim from `billing.py`: *"Ask whether to reduce that line (add_bill_lines, mode 'set') or
     remove it (remove_bill_lines), then finalize again."*
  2. They **name tools** — `add_bill_lines`, `remove_bill_lines`, `discard_draft`, `confirm_token` —
     which is F1's exact failure mode, promoted from a stray sentence to a permanent tappable UI
     element.
  3. They run 80–160 characters. A Telegram inline label is legible to roughly 35 on a phone.
  4. They are written by the **tool author**, so the premise "the literal sentence the model wrote"
     is unsatisfiable from them.
  5. Worst: feeding one back into `run_turn` as if the owner had typed it would have the transport
     manufacturing *"call add_bill_lines again with the same line plus confirm_token"* in the
     owner's voice. The nonce would still hold — it is a different turn — but the **meaning** of a
     confirmation would have been composed by the transport. That is a business rule migrating out
     of the tool layer, which is the other automatic fail.
- **What was built instead.** `kirana.agent.choices.owner_choices` reads the one owner-facing,
  closed, short, pre-formatted option set the envelope contract actually has: the `candidates` of an
  ambiguous lookup (`resolution: "ambiguous"`, `ok: true`) or of an `AMBIGUOUS_PRODUCT` /
  `AMBIGUOUS_CUSTOMER` refusal. A label is a catalogue row's `name` — grounded, ≤48 characters,
  something the owner would plausibly have typed, and never a capability name. `'atta'` matching
  both Aashirvaad 5 kg and loose chakki atta is the brief's own worked example.
- **The rule that answers "but did the model actually ask?"** Choices are taken from the **last tool
  result of the turn only**. If the model resolved the ambiguity it went on to call something else,
  so the ambiguous block is no longer last and a finished bill cannot sprout "which atta?" buttons.
  This is structural and reads no text. Two ambiguities in one result yields *no* buttons, because a
  keyboard mixing "which atta?" with "which dal?" answers neither and the transport is not allowed
  to write a caption saying which is which. Both tested against the real tool layer.
- **The constraints, and how each is structural rather than remembered.** Max three: a hard constant
  in `choices.py`, not a config value, because a cap that can be raised in an `.env` is not a cap.
  Buttons only on a message that already contains the question in prose: they are attached with
  `edit_message_reply_markup` to the reply the sink has **already sent**, so there is no other
  message they could go on and stripping the keyboard leaves the chat reading correctly. The
  composer is never replaced: only `InlineKeyboardMarkup` is used and a test greps the module for
  `ReplyKeyboardMarkup`, `ReplyKeyboardRemove` and `ForceReply`.
- **Why it still ships off.** The mechanism is sound and the *source* is narrower than the report
  imagined — buttons appear on ambiguity and on nothing else, so the oversell refusal ("Bill 100
  instead, or keep at 6?") and the wrong-unit recovery ("7 packets or 8?") do **not** get them.
  Widening it needs an explicit owner-facing choice field in the envelope, which is a tool-layer
  change and is in the hand-back. Shipping a keyboard that appears on one question in five, with no
  way for the owner to predict which, is a worse experience than none; `KIRANA_INLINE_CHOICES` lets
  the second UX round see it and decide.
- **⚠ Superseded in part by D150–D153, and by D163–D165 and D167.** The hand-back in the last
  bullet was taken in the *same* pass: `owner_choices` (D150) is exactly the explicit envelope field
  it asks for, and both refusals named there — oversell and wrong-unit — now do get keyboards. Read
  as written, this entry describes a narrower feature than the one that shipped. Three of the
  constraints it calls structural also were not: single tap rested on a network call (D163), a token
  outlived the conversation that drew it and resolved in any chat (D164), and "buttons only on a
  message that already contains the question in prose" held only when the model wrote prose (D167).
  All three are structural now; none of them was when this was written.

### D132. A tapped button is an ordinary update, which is exactly why D117 survives it

- **Context.** The audit finding D117 closed is that a confirmation token may not be redeemed in the
  turn that issued it, because in that turn the owner has not been asked yet. A button is the
  obvious way to break that, if the tap is handled as a continuation of the issuing turn.
- **Decision.** `CallbackQueryHandler` mints `turn_key = tg:<chat>:<update_id>` from the **callback
  query's own** `update_id` and calls `run_turn` with the resolved sentence as the text, through the
  same `_turn` method a typed message uses. Nothing in the tool layer knows a button was involved.
- **Verified rather than asserted.** Checked against `src/kirana/tools/confirm.py` itself: `verify`
  refuses when `row["issued_turn_key"] == _scope(turn_key)`. A test issues a real `BELOW_COST` token
  under `tg:5:41`, shows redemption in that same turn is refused with *"has not answered it yet"*,
  shows redemption under `tg:5:42` — the shape the callback handler mints — succeeds, and shows a
  third turn is refused with *"already used"*. A second test drives `KiranaBot` end to end and
  asserts the two turn keys are `["tg:5:41", "tg:5:42"]`.
- **Consequences.** Redelivery works unchanged, because a redelivered callback update carries the
  same `update_id` and therefore the same turn key, and hits the persisted claim. This is why the
  token registry deliberately does **not** pop on use: popping would turn a redelivery into "that
  button expired", which is a lie about why nothing happened. Single-tap is enforced by taking the
  keyboard away instead.

### D133. The pinned running draft is built and ships **off**

- **Context.** P7, and the report was explicit that its value is uncertain.
- **Decision.** Built behind `KIRANA_PIN_DRAFT`, default off: create-and-pin on the first draft
  view, `edit_message_text` on each amendment, unpin and delete when a bill view comes back
  finalised or discarded.
- **Why off.** Three real costs against one real benefit. Pinning emits a service message into the
  conversation; the header gains a permanent bar that is useful on a phone mid-bill and clutter in a
  two-minute screen recording; and it needs the transport to hold a per-chat "which message is the
  draft", which is the first piece of *durable-feeling* state the transport has ever owned and it is
  in memory, so a restart orphans a pinned message.
- **Honest limitation, recorded rather than hidden.** `discard_draft` returns the deleted bill under
  a `discarded` key with its status still reading `draft`, so `draft_summary` treats that key name
  as a close signal. That is the one place the extractor knows something about a specific tool's
  envelope rather than about the contract, and it is a second reason this is off by default.
- **⚠ The limitation above was superseded by D154 in the same pass.** `discard_draft` returns
  `status: "discarded"`, the key-name special case is gone from `choices.py`, and the test that
  pinned the workaround now pins the contract. The *decision* — pinning ships off — stands, on the
  three costs in the bullet above it; only the "second reason" is stale.

### D134. Presentation facts are extracted from the envelope **structure**, in one place, beside the artifact scraper

- **Context.** Three things are now read out of tool results without the model repeating them:
  artifact records (existing), ambiguity candidates and the draft view (new).
- **Alternatives.** (a) Ask the model to report them. (b) Query the database from the transport.
  (c) Walk the decoded envelope.
- **Why (c).** (a) is the courier problem `artifacts.py` was written to avoid, and the failure is
  silent. (b) puts a second, differently-timed reader on the shop's data inside the transport, and
  it would answer questions about *now* when the turn is about *what just happened*. (c) uses what
  is already streaming past.
- **Consequences.** `_payloads_in_block` decodes each `ToolResultBlock` once and all three consumers
  read the same object, so they cannot disagree about what a tool returned. `kirana.agent.choices`
  is a new module rather than more of `artifacts.py`, because that module's whole docstring is about
  files. Both are structure-driven: a tool added next week that returns candidates is picked up with
  no change here, and one that does not is ignored.

### D135. The choice-token registry is **in memory**, and a stale tap says so

- **Context.** `callback_data` is 64 bytes, which is not a sentence, so a button carries an opaque
  token that has to resolve to one somewhere.
- **Alternatives.** (a) A `transport_choices` table beside `transport_updates`. (b) A bounded
  in-process dict. (c) Pack the label into `callback_data` itself.
- **Why (b).** A keyboard is chat UI, and a process that has restarted is entitled to have forgotten
  which one it drew — the question it belonged to is three messages up in a conversation the model
  has also lost. (a) buys durability for something whose context is not durable, and adds a table to
  the schema for a feature that ships off. (c) would work for short names and truncate silently for
  long ones, which is the worst failure mode available.
- **Consequences.** A tap after a restart gets one line: *"That button is from before I was
  restarted, so I no longer know what it meant. Just type it and I will pick it up."* No model call,
  no guess. Bounded at 512 entries, FIFO. This is a deliberate constraint on the feature, not an
  oversight, and it is the third reason D131 ships off.

### D136. The callback handler has no `pattern=`, and the allow-list runs first

- **Context.** `CallbackQueryHandler` accepts a `pattern` that filters on the payload.
- **Decision.** Not used. The handler takes every callback query and resolves its token. Filtering
  on the payload would be a dispatch table over button data — the same mistake as a dispatch table
  over message text, and harder to spot because the payloads are ours.
- **Consequences.** Authorisation runs before resolution, so a stranger tapping a button reaches
  neither the registry nor the model. Tested.

### D137. `ALLOWED_UPDATES` is exported from the transport, and `__main__` has to use it

- **Context.** `python -m kirana` calls `run_polling(allowed_updates=["message",
  "edited_message"])`. A `callback_query` update is therefore **not delivered**, and a tapped button
  would do nothing at all.
- **Decision.** The tuple lives in `kirana.telegram.bot` as `ALLOWED_UPDATES` — the transport is the
  thing that knows which update kinds it has handlers for — and a test asserts `callback_query` is
  in it. `src/kirana/__main__.py` was outside this piece of work's file ownership, so the one-line
  change to consume it is written into the hand-back rather than made.
- **Consequences.** Until `__main__` passes `ALLOWED_UPDATES`, `KIRANA_INLINE_CHOICES=1` draws
  buttons that never fire. Since the flag ships off this is not a live defect, but it is the one
  outstanding wire in this block and it must not be forgotten. Subscribing to `callback_query`
  unconditionally costs nothing when the feature is off: with no buttons sent there are no callback
  queries to receive.
- **⚠ Superseded: the wire was connected.** `src/kirana/__main__.py:150` calls
  `run_polling(drop_pending_updates=False, allowed_updates=list(ALLOWED_UPDATES))`. Nothing else was
  widened by it — the tuple is the same three kinds the transport has handlers for — and the caveat
  in the last bullet no longer applies. This entry is left standing because the *reason* the tuple
  lives in the transport rather than in `__main__` is still the reason.

### D138. A superseded turn offers no buttons

- **Context.** `/new` can land while a turn is running. The turn's committed work stands and its
  conversation does not (D-block for `/new`, `runtime.py`).
- **Decision.** `result.choices` is cleared on the superseded path, in the runtime, next to the
  `superseded` flag rather than in the transport.
- **Why there.** A question the owner ended the conversation on is not a question any more, and the
  transport should not have to remember that. Same reasoning as `_MutableSink`: text leaves this
  process from one place, so there is one thing to get right.

### D139. Every UX change is tested against the invariant it could have broken, not against itself

- **Context.** The risk in this whole block is not that a caption is ugly. It is that a plausible UX
  change quietly relocates a decision. Seven features, seven ways to do that.
- **Decision.** `tests/test_agent_ux.py` (51 tests) pairs each feature with the guarantee it is
  nearest to breaking: P1 with "the release decision reads no message content"; P3 with "every
  character of a caption occurs verbatim in the envelope" and "no caption carries a paise integer";
  P4 with "the step map decides nothing" and "the typing indicator is unchanged"; P5 with "no domain
  command is registered"; P6 with the real `confirm.py` nonce rule and with "`next_steps` are never
  used as a label"; and the existing no-router grep is re-run over both new modules.
- **Consequences.** 826 tests pass, up from 774 at the start of this pass (751 before the parallel
  tool-layer work landed). Three of these tests are the kind that fail a build rather than a
  take-home, which is the point of writing them.

### D150. `owner_choices` is a separate envelope field from `next_steps`, not a rendering of it

- **Context.** P6 (inline buttons) shipped **disabled**. The UX report proposed rendering
  buttons from `next_steps`; the harness agent refuted that against the code (D131) and the
  refutation is right. Verbatim from `billing.py`: *"Ask whether to reduce that line
  (add_bill_lines, mode 'set') or remove it (remove_bill_lines), then finalize again."* On a
  button that is the F1 tool-name leak turned into permanent UI, and replayed as the owner's
  words it would have the transport manufacturing the meaning of a confirmation.
- **Alternatives.** (a) Buttons from `next_steps`. (b) Let the transport shorten a
  `next_step` into a label. (c) Let the *model* emit choices in its reply, in a marker the
  transport parses. (d) A separate `owner_choices` list on the refusal, authored by the tool.
- **Why (d).** (b) is (a) with string surgery: the sentence is written for the model, and no
  amount of trimming makes "call add_bill_lines again with confirm_token" a thing a
  shopkeeper said. (c) puts a parser on model output — the transport would be reading text
  again, which is the property `choices.py` was written to avoid, and it makes the button
  set depend on the model remembering a syntax. (d) keeps the knowledge where it already
  is: only `finalize_bill` knows the bill needs 500 and the shelf has 100, so only it can
  write *"Bill 100 packets instead"*.
- **The two fields are different in kind, and that is the whole point.** `next_steps` are
  imperatives addressed to the model; they may name tools, arguments and protocol.
  `owner_choices` are sentences **the owner could have typed**: no tool name, no SKU code,
  no field name, ≤35 characters. `test_next_steps_and_owner_choices_are_different_in_kind`
  asserts the oversell refusal still names `add_bill_lines` in one and never in the other.
- **Consequences.** It changes no state and enforces no rule — it is the tool telling the
  transport what the closed set *is*. On a tap the transport replays the label verbatim
  through a normal turn, so a tapped option and a typed one are the same input, and D117's
  "redeeming turn must differ from the issuing turn" holds unchanged because a callback
  query is its own update.

### D151. The field is absent unless a genuine closed set exists — and one-way doors never get one

- **Alternatives.** (a) `owner_choices` on every refusal, empty where there is nothing.
  (b) Only where a closed set exists. (c) Everywhere, with a generic "OK / Cancel" fallback.
- **Why (b).** (c) is UI furniture: a button the model never raised is a menu, which is the
  automatic-fail intent router wearing a nicer skin. (a) reads as a claim — *"a decision was
  on offer and it happened to have no options"* — and adds a line of noise to thirty refusal
  paths the model has to read. Absence is information.
- **The test a refusal has to pass to carry one.** (i) the owner faces a genuine closed
  decision; (ii) the tool already knows every branch of it *from the same numbers it put in
  `message`*, so a button cannot contradict the prose; (iii) **every branch is reversible or
  additive**.
- **(iii) is the interesting one, and it excludes things I first intended to include.**
  `KHATA_OVERPAY` ("take the full ₹500 and hold ₹200 as advance") and `CREDIT_LIMIT` ("allow
  it this time") are textbook closed sets — and both were dropped, along with
  `STOCK_WRITE_OFF` and the `CONFIRMATION_REQUIRED` behind `close_day` and `void_bill`. A
  payment is immutable, a finalized invoice draws a serial, a write-off destroys stock. The
  tokens and the turn boundary hold either way, so the *guard* is not weakened by a button —
  but the few seconds of typing "haan" is the last human checkpoint before an act that
  cannot be walked back by editing a draft, and a mis-tap while scrolling is a real thing on
  a phone. `BELOW_COST` survives the same test because it only changes a draft.
- **Consequences.** `ONE_WAY_DOOR_CODES` is enumerated in `envelope.py` and enforced **in
  `refuse()`**, not by call-site discipline: a tool written next year by someone who never
  read this decision cannot attach a keyboard to a write-off.
  `test_the_exclusion_holds_even_if_a_tool_author_asks_for_one` pins it, and a sweep proves
  no reachable one-way-door refusal acquires one by accident.

### D152. A malformed choice set is dropped whole at runtime, and is a red test at build time

- **Context.** Labels are authored by us, so a bad one is a developer defect. It still has to
  do something sane in production.
- **Alternatives.** (a) Truncate a long label. (b) Raise. (c) Drop the whole set, and keep
  the strictness in tests.
- **Why (c).** (a) is the worst outcome available: a truncated label is a sentence the owner
  did not agree to, replayed as though he typed it. (b) turns a cosmetic defect into an
  `INTERNAL_ERROR` refusal that loses the *real* refusal — the owner would stop being told
  about the oversell because a button was too long. (c) degrades to "no buttons", and the
  composer always works. `refuse()` strips, de-duplicates, and drops the set entirely if any
  label is over 35 characters or if fewer than two or more than three survive.
- **35 characters, against the transport's own 48.** Strictly inside the outer cap, so the
  tool layer's contract can never be the thing that gets truncated.
- **Keeping prose and buttons in step.** `refuse()` also *generates* a final `next_step` —
  *"Put exactly these options to the owner, in these words, and end your turn there: …"* —
  from the surviving set, so the instruction and the set are created together and cannot
  drift. A tool cannot enforce prose it does not write; this is the strongest thing it can
  do, and the transport's half is structural (buttons are attached to the reply that was
  already sent, never posted alone).

### D153. The wrong-unit refusal does the pack arithmetic

- **Context.** The live run: `500 gram maggi bill karo` → *"only as 70g packets… 7 packets
  (490g, closest) or 8?"*. The model divided 500 by 70 itself. It got it right.
- **Why that is still wrong.** Quantity arithmetic in the model is the same mistake as money
  arithmetic in the model, one dimension over — and the shop's own rule is that no figure in
  a reply may be one the model worked out. The two flanking whole-pack counts are the entire
  closed set, and only the tool knows the pack size.
- **Consequences.** `BAD_QUANTITY` now carries `details.nearest_whole_packs` (label plus
  `qty_base`, so the model can bill one without re-deriving it) and the same two labels as
  `owner_choices`. Conversion goes through `units.to_base` rather than a second unit table:
  every path that cannot produce an exact answer returns empty, and empty means no buttons.
  Below one pack only "1 packet" survives, and one option is not a choice — so no keyboard,
  which is correct, because "0 packets" is not something anyone can act on.

### D154. `discard_draft` reports `status: "discarded"`

- **Context.** It returned the deleted bill under `discarded` with its status still reading
  `draft`. True of the row at the moment it was read, and false of the world one statement
  later. The transport's draft tracker worked around it by treating the **key name** as a
  close signal — the single place it knew about one specific tool instead of the contract.
- **Alternatives.** (a) Leave it; the workaround works. (b) Drop the bill view entirely and
  return only an id. (c) Overwrite the status on the way out.
- **Why (c).** (a) leaves a name-based special case that any new tool returning a bill under
  a different key would silently defeat. (b) throws away the read-back the model needs to
  tell the owner what was on the bill it just threw away. (c) makes the envelope true.
- **Consequences.** `status` is `"discarded"` both on the view and at the top level, plus
  `bill_id`. `draft_summary` now resolves it to `closed: True` from the status alone; the
  transport's key-name branch is redundant and can be deleted. A tools-layer test asserts
  that cross-layer outcome deliberately, because this field exists for exactly one reader.

### D155. `create_invoice_pdf` describes the same document the same way on all three paths

- **Context.** The requirement was one key, `customer`, on the success envelope. Reading the
  code found the tool has **three** success returns — freshly rendered, `reused_existing`,
  and the accepted rebuild — and the reuse branch carried neither `payable` nor `customer`.
  That is the branch *"send me that bill again"* takes, so the caption a reissued invoice
  arrived with was a serial and nothing else, while a freshly cut one carried the total.
- **Why the whole set rather than the one key asked for.** The transport builds a caption by
  lifting sibling keys off the envelope. A key that only some branches carry produces a
  caption that depends on which branch ran — which is not a caption bug, it is an envelope
  that describes the same document two different ways.
- **`customer` is a plain `str` or `None`.** A string because the transport lifts a value
  only if it already is one, and must never reach into a nested shape or format anything.
  `None` for a walk-in, which drops the segment rather than printing "Cash Customer" — a
  name on a tax invoice that nobody gave.

### D156. `say_qty` calls `units.pluralise_pack` instead of re-implementing it

- **Context.** The `with_pack_size=False` branch of `say_qty` carried its own `+ "s"`. When
  `units.py` was fixed to say "30 pouches" and "20 dozen", that branch went on saying
  **"30 pouchs"** and **"20 dozens"** — and it is the branch that renders the quantities in
  the *oversell refusal*, the single sentence most likely to be read out in a demo, plus the
  reorder column of every `list_catalogue` row.
- **Why it is worth a decision entry.** It is the same failure as duplicating a validation
  rule, which this module's own header warns against: a rule written in two places is a rule
  that will disagree with itself, and the copy is invisible until someone fixes the original.
  The fix is to call the function, not to re-copy it.

### D157. D146's caveat, resolved as shipped: the voice block stays in six copies

- **Context.** D146 said the system prompt was the right home for the counter-voice block and
  that this pass could not put it there. The harness pass has since closed without taking it.
- **What reading `prompt.py` actually shows, including the part that cuts against D146.**
  `SYSTEM_PROMPT` already has a **"How you write"** section — terse Indian English, plain
  text only, quote display strings verbatim, never read out a file path — and a grounding
  bullet that says *"ask one short question instead of guessing"*. So the claim I was about
  to record here, that voice rules do not belong in the prompt, is false: some already live
  there, and the block would sit naturally beside them.
- **The evidence that decides it is in the live transcript.** That prompt line was in force
  during the run, and `add atta` still came back as three question marks with the quantity
  asked twice (F8). A general instruction, read once at the top of a long conversation,
  loses to the concrete pressure of the turn. The playbook paragraph is read *at the moment
  of composition*, next to the tool the model is about to call, and it names the exact
  failure — which is a different and stronger thing than a rule in a preamble.
- **Alternatives now, with the harness closed.** (a) Move it to `prompt.py`. (b) Duplicate it
  into the prompt as well as the playbooks. (c) Leave the six copies.
- **Why (c).** (a) trades a paragraph that fires at composition time for one that fires at
  conversation start, which is the thing the transcript shows failing. (b) is both, and the
  prompt is paid for on every turn including the ones that are pure arithmetic — 1.2 kB
  against a benefit the same transcript suggests is small.
- **Consequences.** Six copies stand, held identical by
  `TestEveryPlaybookCarriesTheSameVoice`. The trade is now a decision rather than a
  deferral: duplication guarded by a test, against a rule that fires later and weaker.
  D146's "revisit this" is closed. **If a future UX round shows the leak recurring in turns
  where no playbook was read, that is the signal to reopen it** — that is the case the
  playbook placement genuinely cannot cover.

---

## Harness/transport, fourth pass (2026-08-02) — after the milestone audit

The audit of the UX pass found one defect that no test in an 848-test suite could see, three
that were visible only from the owner's seat, and a decision log that had drifted from the code
it described. Everything in this block is a correction, so each entry says what was believed,
what was actually running, and what makes the new version checkable rather than merely intended.

### D158. Deduplicating a turn's artifacts is its own operation, and never a second scrape

- **Context.** The document-caption feature (D125) did not work in production at all. The stream
  loop scraped each tool result correctly — `outcome.artifacts.extend(artifact_records(payload))` —
  and then, at the end of the turn, ran `outcome.artifacts = artifact_records(outcome.artifacts)`
  to drop repeats. `artifact_records` walks an *envelope*: on the second pass the "envelope" is the
  flat record it built on the first, where `payable.display` has already become `payable_display`,
  so every nested lift resolved to `None`. Only `invoice_no`, a one-element path, survived. A live
  invoice arrived captioned `INV/2026-27/00001` with the total gone, and a live deck — whose
  caption material is *entirely* nested — arrived with no caption at all.
- **Why no test caught it.** Every caption test called `artifact_records` once. Production called
  it twice. `tests/agent_fixtures.py`, which stands in for `SdkConversation` in ~100 harness tests,
  also called it once, over the whole result list. Three code paths, two of them tested, and the
  untested one was the one the shop runs.
- **Alternatives.** (a) Make `artifact_records` idempotent — detect an already-built record and pass
  it through. (b) Deduplicate as the records are appended. (c) Split deduplication out as its own
  function that never inspects a record's contents.
- **Why (c).** (a) makes a function's behaviour depend on guessing what it was handed, which is the
  class of cleverness that produced the bug. (b) hides an O(n) set in a hot loop and still leaves
  the dangerous call available to the next caller. (c) makes the mistake unavailable: `artifact_records`
  takes an envelope, `dedupe_records` takes records, and the type of the argument now says which one
  you want. The docstring of each states what the other is for.
- **Made checkable.** Four tests, all of which were run **red against the shipped code first**:
  a caption through `SdkConversation.send` itself; a deck's caption through the same; the dedupe
  still dropping a repeated path; and `tests/agent_fixtures.py` asserted to produce byte-identical
  records to the SDK path over the same envelopes. That last one is the one that matters — see D159.

### D159. The scripted fixture does what production does, step for step, or it is not a stand-in

- **Context.** The fixture is the whole basis for testing this harness deterministically, and it had
  quietly become an easier implementation than the one it stands in for: one call to the scraper
  where production makes two. That is not a simplification, it is a third code path, and it agreed
  with neither of the others.
- **Decision.** `ScriptedConversation.send` now accumulates records result by result and calls
  `dedupe_records` once at the end — the same two steps in the same order as `SdkConversation.send`.
- **Consequences.** A test asserts the two produce identical output for the same envelopes, so a
  future divergence fails in CI rather than in the shop's chat. The general rule, worth stating
  because this is the third green-suite miss in this project: **a double may fake the model's
  choices and nothing else.** Any other simplification is a place a defect can live.

### D160. The invoice caption names the customer, and a walk-in drops the segment

- **Context.** D125 recorded the customer name as not shipped "because the envelope does not carry
  one". D155 — the same session — put `customer` on all three of `create_invoice_pdf`'s success
  paths, and `_customer_label`'s docstring says it is returned as a plain `str` *specifically* so a
  caption can lift it. The key existed and nothing read it.
- **Decision.** One row in `_CAPTION_LIFTS`. Order is caption order: serial, customer, total.
- **Why nothing else was needed.** The string-only rule in `_lift` already does the two things this
  key needs. `None` for a walk-in is not a string, so the segment is absent rather than rendered as
  a placeholder — no "Cash Customer", no empty separator. And if the tool ever returned the nested
  `{"name": …}` shape the renderer uses, it would be dropped rather than stringified. Both are
  tested, the second against a shape the tool does not currently produce.
- **Consequences.** `INV/2026-27/00001 · Ramesh Kumar · ₹493.00`, or `INV/2026-27/00001 · ₹493.00`
  for a cash sale. The verbatim-substring test that guards D125 now covers the named case too.

### D161. An error turn always says it failed — "the model already said something" is not a reason not to

- **Context.** `conversation.py` dropped `ResultMessage.result` whenever the model had emitted any
  text, and `runtime.py` then declined to send `HARNESS_ERROR` for the same reason. So an `is_error`
  turn that had written one narrating sentence was delivered as a normal, complete reply: the owner
  read *"Let me check the stock…"* and then got silence, while the server logged
  `turn … ended in error (error_max_turns)`. Reachable at `max_turns=24` with a long bill.
- **The half the audit did not reach, which was worse.** With *no* model text, `message.result` was
  appended straight to `outcome.texts` — recorded as spoken, never handed to the sink — and the
  runtime then saw a non-empty `texts` and suppressed its own fallback. The owner got nothing at
  all. Reproduced before fixing: `sink: [] | outcome.texts: ['Reached the maximum number of turns
  (24).']`. This is the same family as the prior session's worst defect, where harness sentences
  were composed into `result.texts` and never delivered.
- **Root cause, and the fix that follows from it.** `texts` was being used for two different
  questions — *what has the owner been told* and *what did the turn produce* — and the second
  meaning is what suppressed the first. `TurnOutcome.result_text` now holds the SDK's explanation
  verbatim, `texts` holds only what went through the sink, and on an error turn the runtime speaks
  unconditionally.
- **Why the SDK's own explanation is not read out on an error turn.** *"Reached the maximum number
  of turns (24)"* is a diagnostic about the harness's configuration, not an answer about the shop.
  It goes to the log, where it is useful. The owner gets a sentence in shop language instead.
- **Not double-sending.** `_say_once` compares whole strings against what the turn has already said
  and skips an exact repeat. It is a string equality check and must never become a similarity check.
- **Consequences.** A truncated turn now reads: the model's partial sentence, then *"I ran out of
  steps part way through that and had to stop. Anything I said above is only part of the job, and
  some of it may already have gone through…"* Like `HARNESS_ERROR`, it does not promise nothing
  happened, because a turn can die after a commit.

### D162. The error sentence is chosen by SDK `subtype`, from a map that decides nothing

- **Context.** "Something broke on my side" is wrong for a turn that did not break — it ran out of
  steps — and the difference matters, because in the truncation case the owner is usually looking at
  half an answer he is about to act on.
- **Decision.** `ERROR_NOTES: dict[str, str]`, keyed by `ResultMessage.subtype`, defaulting to
  `HARNESS_ERROR`. One entry today: `error_max_turns`.
- **Why this is not the routing the brief forbids.** A `subtype` is SDK metadata attached to a turn
  that has *already* ended, in a code path reached only after the failure. No message content is
  read, no capability is selected, and deleting the map leaves every turn behaving identically with
  the fallback. It is the same shape, and the same justification, as `STEP_PHRASES` in the transport.

### D163. Single tap is enforced in the registry, locally and synchronously — not by a network call

- **Context.** D132 stated *"Single-tap is enforced by taking the keyboard away instead."* What that
  is, in the code, is `edit_message_reply_markup(None)` inside `contextlib.suppress(TelegramError)`
  — a round trip to Telegram, racing a thumb, whose failure is swallowed by design. Two taps are two
  updates with two different `update_id` values, so both resolved the token cleanly and both ran a
  full turn. The audit watched the model receive the same product name twice.
- **Alternatives.** (a) Correct D132 to say "attempted, not enforced". (b) Pop the token on use.
  (c) Record on the token *which update* spent it.
- **Why (c).** (a) is honest and leaves a real defect in a shop's till. (b) breaks redelivery, which
  is the reason the registry deliberately never popped: Telegram retries a callback query with the
  *same* `update_id`, and that retry has to reach the runtime's persisted claim table — the one
  thing entitled to say "already answered". Popping would turn Telegram's own retry into "that
  button expired", which is a lie about why nothing happened. (c) distinguishes the two cases by
  the only fact that separates them. Same update id: re-claim, run, get deduped downstream by the
  mechanism built for it. Different update id: refused here, before anything is awaited.
- **Consequences.** The keyboard is still stripped, because the owner should not be invited to tap
  something that would now be refused — but nothing depends on it succeeding. A second tap is
  answered with Telegram's own toast (*"You already picked that one."*) rather than a chat message,
  because it is feedback about a tap, not a turn. Tested both ways: two different updates run one
  turn; the same update twice reaches the runtime, which dedupes it — asserted against the real
  runtime, not a double.

### D164. A choice token belongs to one chat and one conversation

- **Context.** Two defects with one cause: `_ChoiceRegistry` was one dict per process, keyed by
  token alone. A token minted in the owner's private chat resolved in a group; `on_choice` never
  looked at which chat the tap came from. And `reset_chat` did not clear it, so after `/new` a tap
  on a keyboard from the ended conversation **ran a full turn**, injecting a product name as the
  first message of a conversation with no context for it. That was the worst behaviour the audit
  observed, and it is one the owner causes himself with a documented command.
- **Decision.** A token records the chat that minted it, and `claim()` refuses a chat mismatch as
  if the token did not exist. `KiranaBot.new` calls `forget_chat(chat_id)` alongside
  `runtime.reset_chat(chat_id)`.
- **Why "as if it did not exist".** A cross-chat tap and an unknown token are indistinguishable from
  the tapping chat's point of view, and they should stay that way: any other answer tells one chat
  something about another.
- **Consequences.** `/new` now clears conversation in both layers that hold any — the model's
  session in the runtime, and the buttons drawn into it in the transport. Durable store knowledge is
  still untouched by either; that separation is what `/new` is for and nothing here weakens it.

### D165. The stale-button sentence is true of all three ways a token can vanish

- **Context.** *"That button is from before I was restarted"* is false when the token was evicted
  from the bounded registry with the process alive, and false after `/new` — which is the case the
  owner causes himself, and the one where being told about a restart that did not happen is most
  confusing.
- **Decision.** *"I do not have that button any more — it belongs to a conversation I have since
  forgotten. Just type it and I will pick it up."* True of a restart, of FIFO eviction and of `/new`,
  and it says the same thing to the owner in every case: type it.
- **Made checkable.** A test drives all three paths — eviction at `capacity=2`, `forget_chat`, and a
  fresh empty registry — and asserts all three produce the same `unknown` claim; a second assertion
  greps the sentence for "restart". A wording claim that is not exercised is a wording claim that
  drifts.

### D166. Undelivered text is repaired in the transport, because it is the only layer that knows

- **Context.** `SdkConversation.flush` appends a chunk to `outcome.texts` and *then* hands it to the
  sink; `TelegramSink.on_text` logs a `TelegramError` and continues. So a send that fails leaves the
  runtime believing it spoke, which suppresses its own "I have nothing to report" fallback. This was
  survivable when a turn was several messages. Under D122's buffering the whole turn is one send,
  so a single failure is now total silence.
- **Alternatives.** (a) Let the sink raise, and let the runtime's generic exception handler answer.
  (b) Change `TurnSink.on_text` to return whether it delivered. (c) Count attempts and deliveries in
  the sink and repair from the transport.
- **Why (c).** (a) tears down the chat runtime for a transient Telegram error and then tries to
  deliver `HARNESS_ERROR` through the same sink that just failed. (b) changes a Protocol every
  implementation and every test double implements, to carry a fact only one of them can produce.
  (c) keeps the knowledge where it is: the sink is the thing that failed and the transport is the
  thing holding it.
- **Consequences.** Two sentences, and the counts distinguish them: nothing delivered says the answer
  did not get through and nothing more will run from that message; a partial loss says which way
  round it was, because a long GST breakup that lost one piece of four is worse than useless if the
  owner reads it as whole. A turn muted by `/new` attempted nothing and is correctly silent — that
  is why the trigger is `attempted > delivered` and not `not delivered`.

### D167. A keyboard needs the model's own prose to sit on, and that is now structural

- **Context.** D131 claims "buttons only appear on a message that already contains the question in
  prose", made structural by attaching them with `edit_message_reply_markup` to the reply already
  sent. It holds only when the model wrote a reply. A turn whose last tool call came back ambiguous
  but which said nothing produces exactly one message — the harness's own *"Done — but I have
  nothing to report back, which is odd."* — and the candidates were being hung off that.
- **Decision.** `TurnResult.model_spoke` is set in `_absorb`, before any harness-authored sentence
  can be appended, so it means *the model wrote prose* rather than *something was said*. The
  transport requires it, and requires `result.ok`, before attaching a keyboard.
- **Why a flag rather than inspecting the text.** The transport cannot tell the model's sentence from
  the harness's by looking, and it must not try — that is reading message content to make a
  decision. The runtime knows the difference for free, because it is the thing that appended the
  harness line.
- **Consequences.** An error turn gets no buttons either, which is right for the same reason: on a
  failed turn the last message sent is the harness saying so. The test for this drives the real
  runtime and the real catalogue, because a silent double also sends nothing for a keyboard to
  attach *to* — it would have passed with the fix removed, which is the failure mode this whole
  block exists to stop.

### D168. A turn's choices come from all of its tool results, minus any candidate something used

- **Context.** `outcome.choices = owner_choices(last_payload)` read the **last** tool result only,
  on the reasoning that a model which resolved an ambiguity went on to call something else. True —
  but so did a model that has *not* resolved it. Three live cases, each a genuine either/or asked in
  prose and each with no keyboard: `find_products("atta")` came back ambiguous and `open_bill` ran
  after it; an `INSUFFICIENT_STOCK` refusal authored *"Bill 98 kg instead / Leave it off"* and the
  model then called `find_products` to quote the stock; the unknown-customer case likewise. The
  critic's words: *from the counter, buttons appear at random.*
- **The complication.** "Keep the last non-empty group" — the obvious fix, and what was proposed —
  breaks the rule D131 sells and a test that exists to protect it: a model that looks up `atta`,
  picks one and bills it must not leave a finished bill carrying "which atta?" buttons.
- **Alternatives.** (a) Last non-empty group, and accept the false positives. (b) Drop the group if
  any tool ran after it — the status quo, restated. (c) Drop the group if something after it
  **consumed one of its candidates**.
- **Why (c).** It is the only one that separates the two cases by what actually distinguishes them.
  In the live cases nothing used a candidate: `open_bill` returns a draft with no lines, and a
  refusal-authored set has no rows behind it at all. In the protected case the winning
  `add_bill_lines` result quotes `sku_code: "AASH-ATTA-5KG"` — the model used a candidate, so the
  question is answered by the work rather than by the owner.
- **How it stays inside the rules.** Consumption is set membership between `sku_code` strings the
  *tool layer* minted and the string values of a later envelope. No prose is read, from the owner or
  from the model; nothing is interpreted, only compared. `ChoiceTracker` is fed one decoded payload
  at a time by the stream loop, so a tool added next week is covered without this knowing it exists.
- **Consequences.** `ChoiceTracker` replaces the `last_payload` variable in `SdkConversation.send`
  and the equivalent line in the test fixture, so both paths agree (D159). Four tests, including the
  two live cases and the protective one, and one that greps the class for text inspection.

### D169. A tapped button is written into the transcript, by editing the question it answers

- **Context.** `on_choice` answered with a toast, stripped the keyboard and ran the turn. Nothing
  put the choice in the chat. Verbatim after a tap that followed `/new`: *"New chat. I have
  forgotten what we were talking about…"* immediately followed by *"Chakki Fresh Atta (loose) —
  ₹42.00/kg…"*, with **no owner message between them**. After the oversell tap, a ₹6,118.00 bill
  line appeared with no visible instruction from the owner. A shop's chat is its audit trail, and a
  keyboard that empties it is worse than no keyboard.
- **Alternatives.** (a) Send the resolved sentence as its own message before the turn. (b) Edit the
  offering message to append `→ <choice>`.
- **Why (b).** It costs no bubble, on a surface where the same run showed bubble count matters
  (D170). It puts the answer against the question it answers, which is what a reader needs three
  screens later. And `edit_message_text` with no `reply_markup` **removes the keyboard in the same
  round trip**, so the echo and the single-tap belt are one call instead of two. (a) is the
  fallback, taken when the offering message is unknown or the edit is refused: a trace in the wrong
  shape beats no trace.
- **What the transport is allowed to write.** `"→ "` and the label. The label is a string the tool
  layer authored — a catalogue row's `name`, or a refusal's own `owner_choices` entry — so the
  transport contributes a separator and nothing else. A test asserts exactly that: strip the prefix
  and what is left is an element of `result.choices`.
- **Consequences.** The registry entry now carries the offering message's id and text, which is the
  first time the transport holds a message *body*. It is held for one purpose, never inspected, and
  it dies with the token — including on `/new` (D164).

### D170. The progress note is deleted when the turn ends

- **Context.** `_Activity.__aexit__` cancelled the ticker and nothing took the note down. With
  `progress_after_s` at 5 s and a p50 of 6.2 s, **about half of all turns** left a permanent
  *"Booking the stock in…"* or *"Cutting the bill…"* above the answer; the double-send probe
  produced four bot bubbles for one question with two of them corpses. The most visible regression
  of the pass, and the cheapest to fix.
- **Alternatives.** (a) Delete it. (b) Edit it into the final answer. (c) Leave it as a record of
  what happened.
- **Why (a).** (b) means the transport composing the shape of the model's answer, and the note would
  have to survive as the *first* line of a reply it did not write. (c) is what shipped and it is not
  a record, it is litter — a progress note is a statement about *now*, and the moment it stops being
  true it is a lie sitting above the truth.
- **Consequences.** One `delete_message` in `__aexit__`, suppressed on failure, and `_shown` reset
  so a re-entered activity re-posts rather than trying to edit a message that is gone. Three tests,
  including one where Telegram refuses the delete and the turn is unaffected. The typing indicator
  and the note's cadence are untouched.

### D171. Inline buttons ship **on**

- **Context.** D131 shipped them off with three stated reasons, and said the second UX round should
  see them and decide. It did — 41 turns with `KIRANA_INLINE_CHOICES=1`.
- **What the run found working, which is what changed the verdict.** The mechanism held: labels are
  self-contained catalogue rows, so a tap still read correctly **after the conversation had moved
  on** and **after `/new`** — the critic called labels-as-nouns rather than "yes"/"option 2" a
  genuinely good call. The cap held at two. The composer was never replaced. One-way doors were
  correctly bare: `close_day` asked for confirmation with no keyboard and redeemed on the next typed
  turn. Every tap ran as an ordinary turn in 3–8 s.
- **What blocked it, and is now closed.** No trace in the transcript (D169) and buttons appearing at
  random (D168). The critic's verdict was explicit: with the echo, ship on; without it, the feature
  makes the chat log worse than having no buttons.
- **The residual risk, named rather than buried.** The same run caught a tool-authored label
  contradicting the model's prose: on *"actually make it 500 maggi"* the reply read *"Bill 100
  instead, or leave Maggi as is (6)?"* while the button said **"Leave it off the bill"** — a
  different and destructive action, because the static label assumes the line is being *added*
  rather than amended. The model rescued it; that was luck. The fix is in the tool layer, where the
  numbers are (`billing.py`, the refusal already knows `line_index`), and it is the one thing that
  could still argue for turning this back off. `KIRANA_INLINE_CHOICES=0` is one environment
  variable.

### D172. The pinned running draft is **rejected**, and the code is kept anyway

- **Context.** D133 shipped it off and said its value was genuinely uncertain. The second run turned
  it on for 41 turns to find out. This is the entry that entry was waiting for.
- **The good part, which is real.** On amendments it edits in place — no new bubble, no service
  message — and it unpins cleanly on both finalise and discard.
- **The verdict: no.** Six costs, five of which are only visible live.
  1. **It pins empty drafts.** *"1 kilo atta chahiye bill mein"* opened a bill before the owner had
     chosen which atta, so *"Draft bill · ₹0.00"* sat across the top for three turns.
  2. **It hijacks the chat-list preview.** The conversation's sidebar preview became
     `gupta_kirana pinned "Draft bill · ₹0...."`. On a phone that is what the owner sees of this bot.
  3. **Two extra bubbles per bill** — the pinned message and Telegram's own "pinned" service message.
  4. **It survives `/new`**, so the reset line sat directly under a stale *"Draft bill · 2 lines ·
     ₹6,118.00"* bar.
  5. **With two drafts open it tracked the wrong one**, silently re-pinning to a newer empty bill.
  6. `"1 lines"` (D174).
- **What decides it.** The reply text already carries the running total on every amendment, in the
  owner's own language, from the tool's own `display` string. The pin duplicates that and adds six
  failure modes — and in a two-minute screen recording it is a permanent grey bar over the top of
  the chat.
- **Why the code stays.** Deleting it would leave this entry as an anecdote. A rejected feature that
  is still runnable behind `KIRANA_PIN_DRAFT=1` is a measurement anyone can repeat, and the two
  defects worth fixing if it were ever revived — the `/new` survival and the two-draft tracking —
  are recorded here rather than rediscovered.

### D173. The mid-turn text release is retired: the default is now "never"

- **Context.** D122 held assistant text until the end of the turn and released it early on a turn
  that had already run past `KIRANA_NARRATE_AFTER_S` (8 s), on the argument that on a slow turn any
  sentence beats silence. That argument had never been measured.
- **What the run measured, and it cuts both ways.** The release **fired on 13 of 41 turns** — p90
  had risen from 9.2 s to 12.4 s, so 8 s was not the rare path it was designed against — and what it
  released was precisely what D122 exists to suppress: *"15 items hain, cost/margin ke liye
  **find_products** se pull karta hoon — **list_catalogue** mein wo fields nahi aate."* Meanwhile
  the risk it insures against **did not occur once**: the typing indicator was continuously visible
  from ~1.4 s to the reply on every model turn including a 20.8 s one, and the progress note names
  the current step in the shop's own language — and, after D170, is taken down afterwards.
- **Alternatives.** (a) Raise the threshold to ~20 s. (b) Default it off and keep the knob.
  (c) Delete the mechanism.
- **Why (b).** (a) is the worst of the three: the turns that would still cross a 20 s threshold are
  the long multi-tool ones, which are exactly the turns with the most scratchpad to leak, so it
  keeps the cost and loses most of the benefit. (c) throws away a mechanism whose measurement is of
  *this* shop on *this* model — a slower model, or a shop where a turn routinely runs a minute,
  would want it back, and `KIRANA_NARRATE_AFTER_S=8` restores it exactly.
- **The reasoning stated plainly, because it is the general shape.** Two mechanisms already cover
  "the owner thinks it died", and neither of them can leak a tool name, because neither of them
  relays anything the model wrote. A third mechanism that covers the same risk *by* relaying what
  the model wrote is strictly worse insurance. D122's held-by-default half stands unchanged and is
  now the whole of the behaviour.
- **Consequences.** `narrate_after_s` defaults to `-1.0`. Every turn speaks once, at the end. The
  three tests that exercise the threshold's two ends still pass because they set it explicitly,
  which is the point of a knob.

### D174. Two small ones: `"1 lines"`, and the keyboard on a split reply

- **`"1 lines"`.** `_draft_line` did `f"{line_count} lines"`, observed live as *"Draft bill · 1
  lines · ₹285.00"*. `kirana.units.pluralise_pack` already holds this rule and already handles the
  `count == 1` case; it is now called rather than re-implemented. The third copy of a rule is the
  one that disagrees with the other two.
- **F12, examined and left alone.** The report flags that `_offer_choices` attaches the keyboard to
  `sink.last_message_id`, so on a reply long enough to split the buttons land on the second chunk
  "while the question is in the first". The premise does not hold here: a question is written at the
  *end* of a reply and `chunk()` splits on paragraph boundaries, so the question is in the last
  piece. Independently of that, the last piece is the one directly above the composer — the message
  the owner is looking at — which is where a keyboard belongs whatever the prose does. Choosing any
  other piece would mean finding the question mark, which is reading the text to make a decision.
  Pinned by a test with the assumption written into it, so the next reviewer can disagree knowingly.

### D175. The tool schemas are enforced in `dispatch`, from the schema, rather than in each tool body

- **Context.** Every tool declares a full JSON Schema and the model reads it, but nothing enforced
  it: the in-process MCP server hands `args` straight to `spec.fn`, with no validating proxy in
  between. So an `enum` was advice. Two of the six enum-valued arguments re-checked their own closed
  set by hand (`PAYMENT_MODES` in billing, `SETTLEMENT_MODES` in khata). Four did not, and each
  failed **quietly**, which is the one failure mode the rest of this system does not have:
  `add_bill_lines.lines[].mode` took anything but `"increase"` as `"set"`, so `mode="add"` — the most
  likely wrong value, because the tool is named *add*\_bill_lines — turned "two more Maggi" into
  "make it two Maggi" with `ok: true`; `adjust_stock.movement` took anything unrecognised as
  `"adjustment"`, flipping a `return_in` (stock in) into a write-off (stock out);
  `list_artifacts.kind` returned an empty list, which reads as "you have no invoices";
  `add_product.sold_by` raised `KeyError` and reached the model as `INTERNAL_ERROR`, "a fault in the
  till software", blaming us for an argument mistake.
- **Decision.** `kirana.tools.validate.validate_arguments`, called from `dispatch` immediately after
  the `required` check it is a sibling of, and before the transaction opens. It walks the schema the
  tool already declared — including array-item objects, because the argument that caused the damage
  lives at `lines[].mode` — and enforces `enum`, integer `minimum` and `additionalProperties: false`.
- **Alternatives rejected.**
  - *(a) Fix the four tools.* This is the instance, not the class. The distribution is the argument:
    a rule written per tool is only ever true of the tools somebody remembered, and the one that was
    forgotten sits on the multi-turn billing path the brief tests directly. The next enum added
    would be uncovered by construction.
  - *(b) Validate at registration time, by wrapping `fn`.* Same coverage, but it hides the check
    from anyone reading `dispatch`, which is the seam the tests and the SDK share and the place a
    reader goes to find out what a tool call is guaranteed.
  - *(c) Use `jsonschema`.* A dependency, and full structural validation would newly refuse calls
    that work and mean exactly one thing — see D176.
  - *(d) Put the closed sets in the system prompt.* An automatic fail under the brief, and it would
    not have worked: the schema already told the model, and the model is not the thing that was
    wrong. The tool was.
- **Consequences.** `TestTheSchemaIsBinding::test_every_declared_closed_set_is_enforced` is
  parametrized over a walk of every schema in the registry and drives real `dispatch`, so an enum
  added tomorrow to a tool written tomorrow is covered without anyone remembering to add a test. Six
  enum sites are covered today. The two hand-written checks stay as second guards, unreachable
  through `dispatch` and correct for a direct caller.

### D176. `type` is deliberately not enforced, and that line is pinned by a test

- **Context.** Once `dispatch` is validating from the schema, the cheap move is to validate all of
  it.
- **Decision.** Enforce only the three checks whose absence changes *meaning*: `enum`, `minimum`,
  `additionalProperties`. Do not enforce `type`.
- **Why.** `bill_id` is declared `string` and is passed as an `int` by the model, by the harness and
  by half the suite; every tool that takes one coerces. An `int` bill id has exactly one meaning, so
  refusing it would convert working calls into refusals and buy nothing. The same is true of
  `"7"` for an integer `limit`. The distinction that survives review is *"could this argument have
  been read two ways?"* — an enum outside its set could (that is the bug), a stringly-typed id could
  not.
- **Consequences.** `test_type_is_deliberately_not_enforced` asserts the boundary rather than
  leaving it as a gap someone closes later without noticing what it costs.

### D177. Case and whitespace are normalised; anything else refuses — and the normalisation lands before the idempotency key

- **Context.** `mode="Increase"` and `mode="add"` were both silently taken as `"set"`. They are not
  the same mistake.
- **Decision.** `" Increase "` is stripped, case-folded against the set, and accepted **only if it
  lands on exactly one member**. `"add"` refuses, with the valid values, a `did_you_mean` and the
  argument's own schema description. The accepted value is written back into `args` in place.
- **Why not refuse both.** Every other guard in this system fails loudly, and the instinct is to
  make this one match. But loudness is a means: it exists because the alternative is a guess. `"Increase"`
  has exactly one honest reading, so refusing it costs a round trip — against a real `max_turns`
  budget — and buys no safety. `"add"` has none, and choosing between `set` and `increase` on the
  owner's behalf is precisely the failure. It also makes the codebase consistent with itself:
  `_resolve_payments` already lower-cased tender modes.
- **Why in place, and why before `derive_key`.** If the validator returned a corrected copy, then
  outside a turn scope (a job, a CLI) `"Increase"` and `"increase"` would fingerprint as two
  different calls and a redelivery could apply the same amendment twice.
  `test_the_normalised_value_is_what_the_idempotency_key_sees` pins the ordering.
- **Consequences.** An enum whose members differ only in case would refuse rather than pick. None
  exists; the rule is written so that adding one is safe rather than silently wrong.

### D178. A button label must mean the same thing standing alone as it does under the prose

- **Context.** D151 set three tests for a refusal that carries `owner_choices`, the second being
  that *"the tool already knows every branch from the same numbers it put in `message`, so a button
  cannot contradict the prose."* `BELOW_COST` passed it and was still wrong. The label read
  *"Sell at ₹16.00 anyway"*, built from `lt.gross_paise` — the **line total**. The message reads
  *"2 packets (70 g each) at ₹16.00 is below what that stock cost (₹24.00)"*, so ₹16.00 is genuinely
  in the prose — but only inside the clause *"2 packets … at"*, which is exactly what a button drops.
  Owner asks for 2 Maggi at ₹8 each; the button shows him ₹16, a number he never said and one
  *above* the catalogue's ₹14, read on a phone without the quantity that makes it mean anything.
- **Decision.** A fourth test: the label must mean the same thing standing alone. `BELOW_COST` now
  reads *"Sell at a loss of ₹8.00"*.
- **Why the loss and not the unit price.** The loss is the decision, it is the figure the message
  ends on, and it is the one number in the refusal that cannot be misread as a price to bill at.
  There is a second, harder reason: on a tap the transport replays **only the label** as the owner's
  own words, so the model receives a sentence with the quantity stripped. A label carrying a price
  invites a model to re-derive `override_unit_price_rupees` from it — and a changed price changes
  the payload the `BELOW_COST` confirm token is MAC'd over, so the handshake dead-ends with nothing
  to tell the owner. A label with no price in it cannot start that.
- **Alternatives rejected.** *"Sell at ₹8.00 each anyway"* — correct for a packed SKU, wrong for a
  loose one where the price is per kg, and it puts a price back on the button. *"Yes, sell it"* —
  safe but drops the number the owner needs to weigh, and D151's whole point is that the button
  carries the same figures as the prose.
- **Consequences.** Two tests, deliberately of different kinds.
  `test_a_label_quotes_no_figure_the_message_does_not` sweeps every reachable refusal and is the
  generic half; it would **not** have caught this one, because the offending number was in the
  message. `test_the_below_cost_label_states_the_loss_not_a_price` reconstructs the exact scenario
  and asserts the line total is absent from the labels. The generic test cannot subsume the specific
  one, and saying so is the point: the property "every number came from the prose" is weaker than
  "every label survives losing its sentence".
  `INSUFFICIENT_STOCK`, `OVERSELL_REFUSED`, `BAD_QUANTITY` and `UNKNOWN_CUSTOMER` were re-read
  against the stricter test and pass. The two stock refusals use different second labels on purpose
  — *"Leave it off the bill"* at draft time, when the line is not on the bill yet, and *"Take it off
  the bill"* at finalize, when it is; they are not two dialects of one sentence.

### D179. `PAGE_SIZE_CAPPED` fires only when the cap hid a row — and the lower bound refuses instead of clamping

- **Context.** The warning fired on `requested_size > 50` regardless of outcome. On this
  fifteen-product shop, `page_size=1000` returned all fifteen with `has_more: false` and still warned
  *"This is page 1 of 1, not the whole catalogue"*. Separately, `page_size=0` and `page=0` clamped
  silently to 1, although both declare `minimum: 1`.
- **Decision.** The warning is conditioned on `has_more`. The lower bounds refuse, via D175.
- **Why the two bounds get opposite treatment.** It is about whether the request has an honest
  reading. *"Show me everything"* is a reasonable thing to ask and an unreasonable thing to answer,
  so it is honoured as far as the context guard allows and the shortfall is reported — that is D142
  and it stands. *"Show me zero rows"* is not a request at all, so there is nothing to honour and a
  silent 1 is a result the model would go on to describe wrongly.
- **Why the over-firing mattered.** The warning has exactly one job: stop the model saying "that's
  everything" over page 1 of 8. Firing when nothing was hidden made it stop the model saying
  something **true**. A warning the reader learns to discount is worse than no warning, because the
  case it was written for is the one it then gets discounted in.
- **Consequences.** The truncation test needed a catalogue that can actually be truncated, so it
  pads the products table past 50 rows; the old test asserted the bug on a shop where the cap could
  not hide anything. Both branches are now tested, in tests named for which is which.

### D180. A choice label may contain no whitespace but the plain space

- **Context.** `_clean_choices` checked length and emptiness. Two labels interpolate owner-typed
  text — *"Open a page for {name}"* on both unknown-customer refusals — so label contents are not
  wholly author-controlled.
- **Decision.** Any label containing a tab or a newline drops the **whole** set, on the existing "a
  mangled button is worse than no button" rule.
- **Why.** A newline renders as a squashed or truncated button, and on a tap the label is replayed
  verbatim as the owner's own words — a multi-line message put into his mouth. Length was checked;
  this was not.
- **Consequences.** Two more cases in the existing malformed-set parametrize. Unreachable through
  Telegram today, since a name arrives inside one message; it is cheap, and the guard is at the
  layer that authors the label rather than at the one that renders it.

### D181. A refused argument hands back the argument's own schema description

- **Context.** `record_khata_payment` refused `mode="khata"` with a good domain sentence:
  *"A khata cannot be settled with more khata."* Once D175 validates first, the generic refusal gets
  there before the tool's, and that sentence would have been lost.
- **Decision.** The refusal carries `details.argument_means`, which is the `description` string from
  the schema — and the descriptions that carried a reason were rewritten to keep carrying it.
  `list_artifacts.kind`, whose description was the single word *"Filter."*, now says what a kind is.
- **Why not a new schema keyword.** A per-argument `enum_error` would be an unknown keyword in a
  schema that goes to the API, and it would split the explanation from the description that already
  exists for exactly this purpose — `schema.py` opens by saying the per-argument description "is
  where a tool tells the model what it may and may not supply". This makes that literally true at
  refusal time, not only at call time.
- **Consequences.** The domain sentence is now in one place instead of two, and it reaches the model
  whether the refusal comes from the generic check or the tool's own.

### D182. Capping ambiguity-candidate label lengths belongs to the harness, not the tool layer

- **Context.** `envelope._clean_choices` drops an authored set **whole** if any label exceeds 35
  characters. `agent/choices.py` drops labels **individually** at 48. Authored sets are therefore
  safe, but `AMBIGUOUS_PRODUCT` candidate names never pass through `_clean_choices` at all — they
  are catalogue rows read out of `details.candidates` — so a three-way ambiguity with one long name
  would render two buttons under prose listing three options.
- **Decision.** Not fixed in the tool layer. Recorded here and handed to the harness.
- **Why.** The tool layer cannot fix it without breaking the design. Emitting `owner_choices` on an
  ambiguity would make candidates into an authored set — they are *data*, and the whole point of an
  ambiguous lookup is that the tool did not choose — and it would also make `choices.py` see two
  groups where there is one question, which its own rule turns into no buttons at all. The
  all-or-nothing rule is right in both places; it is the deriving layer's job to apply it to
  derived labels.
- **Consequences.** Not reachable on this data: the longest seeded product name is 41 characters,
  under the transport's 48. It becomes reachable the moment a real shop adds a longer name, and the
  fix is one line in `choices.py` — drop the group rather than the label.

### D183. The comment claiming the stock buttons cannot contradict the prose was overstated, and now names the invariant it rests on

- **Context.** `billing.py` carried *"`billable` is the same figure the message quotes, so the
  button cannot contradict the prose."* It is not the same figure: the message quotes `on_hand` and
  the button quotes `(on_hand // pack) * pack`.
- **Decision.** Fix the comment, not the behaviour — the strings do render identically — and state
  why: `qty_on_hand_base` is always a whole multiple of `pack_qty_base` for a packed SKU, because
  `resolve_qty` refuses a part-pack on every inbound path (receive, adjust, stocktake), so a
  non-multiple cannot be created through the tool layer; and for a loose SKU `pack` is `None` and
  `billable == on_hand`. Verified by attempting `500g`, `65 g`, `1.5 packets` and `0.5 packets`
  against a 70 g pack — all four refuse with `BAD_QUANTITY`.
- **Why this is worth a decision.** A comment that overstates its guarantee is how the invariant it
  silently depends on gets broken by someone who did not know it existed. The same shape sits on the
  oversell refusal with no comment at all, which is why the corrected one says *why* rather than
  merely being softened.

---

## Harness/transport, fifth pass (2026-08-02) — after the second live Telegram run

41 turns, both experimental flags on, on a disposable database
(`session-logs/UX_FINDINGS_R2_2026-08-02.md`). It independently reproduced C1 from the chat itself
— the deck arrived with no caption, the invoice with a serial and no total — which is the same
defect the audit found by reading, confirmed from the owner's seat.

Two things this run is good for that no test is: it **measured** the two features that shipped off
and it **measured** a mechanism that had only ever been reasoned about. Three of the seven entries
below are reversals of earlier decisions on the strength of that.

### D184. `get_preferences` returns a pre-rendered `says` sentence per setting — because guidance lost to this twice

- **Context.** "Start a `/new` chat and show the shop still remembers" is the §6 recording's climax.
  Two live runs asked *"mere standing preferences kya kya set hain?"* and got a config file back:
  twelve raw snake_case keys, `default_brand_atta = AASH-ATTA-5KG` where a brand name belonged, and
  `low_stock_alert = 1`. The `kirana-preferences` playbook had five bullets telling the model exactly
  not to do that. It was rewritten after the first failure, and the second run produced a
  **byte-for-byte identical** wrong answer.
- **Decision.** Every setting now comes back with a `says` field — *"When you just say atta, it means
  Aashirvaad Whole Wheat Atta 5kg."*, *"Payments are taken as UPI unless you say otherwise."* — plus
  `read_back.owner_set` / `read_back.shop_setup`, the same sentences split by whether the owner chose
  the row or the shop was seeded with it. `set_preference` returns the same sentence for its
  confirmation, so the confirmation and the later recall cannot be two different phrasings of one
  setting.
- **Why guidance failed, which is the part worth keeping.** Reading a preference back correctly
  requires *transforming* the datum: key to sentence, SKU code to product name, `"1"` to "I'll flag
  anything running low". One of those transformations needed a **second tool call**
  (`find_products`) in the middle of composing a reply. That is precisely where a rule loses to the
  pressure of the turn. It is also exactly why `money()` returns `display`: a tool that hands back
  `5600` and trusts the model to write `₹56.00` will eventually be quoted as "5600". `says` is
  `display` one domain over, and the join it does is one indexed lookup the tool was already
  positioned to make.
- **Alternatives rejected.**
  - *(a) A third rewrite of the playbook.* Two identical failures is evidence, not noise. A third
    attempt with no new mechanism is a hope.
  - *(b) Drop `key` and `value` from the result.* They are what `set_preference` takes; removing them
    would force a second lookup to change a setting. Kept, and demoted in the description the same
    way `paise` is.
  - *(c) Have the harness render the sentence.* It would work and it would be in the wrong place:
    the catalogue join belongs to the layer that owns the database, and the harness would need a
    second copy of the SKU lookup.
  - *(d) Pre-render the whole reply.* Refused, and the line is stated in `TOOLS.md`: a tool
    pre-renders a **phrase** only when the datum has no human form except the one the tool computes.
    Money `display`, quantity `qty_display` and `says` are the whole list. Composing them into
    something a shopkeeper wants to read is the model's job, and moving that here is the "model as
    passenger" failure the brief names.
- **Consequences.** Six tests, including one asserting the `set_preference` confirmation and the
  `get_preferences` recall are the *same string*, and one asserting a setting pointing at a delisted
  SKU says it is not being applied rather than going silent — silence there reads as "no default",
  which is a different fact. A `note_*` row deliberately gets **no** `says`: a note is quoted as
  "you told me…", which is the model's framing to choose, not the tool's.

### D185. The short-stock labels are built from whether the line already exists

- **Context.** `INSUFFICIENT_STOCK` shipped a static second label, *"Leave it off the bill"*. Live,
  on *"actually make it 500 maggi"* against a line already holding 6, the model wrote *"Bill 100
  instead, or leave Maggi as is (6)?"* and the button underneath read *"Leave it off the bill"* — a
  different and destructive action, replayed on a tap as the owner's own words. The model rescued it
  by writing better prose than the tool gave it; that was luck.
- **Decision.** `_short_stock_choices(product, billable, current)`. When the line pre-exists the
  second label is *"Leave it at 6 packets"*, the message gains the clause *"The line is at 6 packets
  now and this would take it to 500 packets"*, the `next_step` matches, and `details` gains
  `already_on_bill_base` / `already_on_bill_display` — **absent**, not null, when the line is new, so
  the model reads "is this an amendment?" off the presence of a key.
- **Why the set is sometimes empty.** Three cases have no honest pair to offer: nothing can be
  billed at all; the line is already at the maximum, so "bill that instead" and "leave it" are one
  option written twice; and the line already exceeds what is on the shelf, where "leave it as it is"
  would be offering a state the finalize guard will refuse. No keyboard means the composer, which
  always works.
- **Why it generalises.** This is D178's rule (3) — *a label must mean the same thing standing
  alone* — applied to **context** rather than to wording. The same refusal raised from two
  situations is two different questions, and a label authored for one of them is wrong in the other.
  The re-audit that produced D178 checked wording across every `owner_choices` site; it did not
  check *situations*, and that is what the second live run found.
- **Consequences.** `OVERSELL_REFUSED` keeps *"Take it off the bill"*, and the difference from
  *"Leave it off the bill"* is not dialect: at finalize the line **is** on the bill, at draft time it
  is not yet, and there is no "leave it as is" at finalize because as-is is exactly what the guard
  refused.

### D186. `add_product`'s `required` stays shorter than what it enforces, and the guidance is keyed off the longer list

- **Context.** The schema requires four fields; the body hard-refuses without two more — `hsn_code`,
  and one of `pack_size` / `sold_by`. The playbook's "ask for all four at once" was written from
  `required`. A live run asked for four, got them, hit `HSN_REQUIRED`, asked again, hit the pack-size
  refusal, asked a third time: **four owner turns to add one product**, and the pack size had been in
  his first word ("Colgate Strong Teeth **100g**"). F3, re-broken by a different mechanism.
- **Decision.** Do **not** promote `hsn_code` into `required`. Introduce
  `inventory.ADD_PRODUCT_MUST_HAVE`, **generate the tool description from it**, and key the playbook
  to the description rather than to `required`.
- **Why not just add it to `required`, which is the obvious fix.** `required` is a *shape* check run
  by `dispatch`, and `dispatch` has no catalogue access. The `HSN_REQUIRED` refusal's whole value is
  that it comes back with HSN codes items in this shop already carry and which item each comes from —
  it lets the owner *recognise* instead of *recall*, and it is what stops an HSN being invented.
  Promoting the field would replace that with "missing required argument(s): hsn_code", trading a
  grounding guard for an error message. The same argument covers `pack_size` | `sold_by`: it is an
  either/or, which `required` cannot express at all.
- **Consequences.** The two lists are now different *on purpose* and a test asserts `required` is a
  strict subset, with the failure message explaining what would have been lost if it caught up. A
  parametrized test drives the real tool with each must-have removed in turn, so the constant is
  checked against **behaviour** rather than against another string — which is what `required` was
  informally being used for. The playbook also now says to subtract what the owner has already typed,
  because the pack size was in the name.

### D187. `list_catalogue`'s category counts are a navigation aid, and the doc now says which

- **Context.** A live reviewer read `TOOLS.md` as promising per-category counts in the answer and
  found none in a fifteen-row listing.
- **Decision.** The counts are returned and always were; nothing was added. The result gains
  `_categories_are_for`, and `TOOLS.md` says the menu is for narrowing a multi-page catalogue and for
  naming the real categories inside a refusal.
- **Why not make the model recite them.** A category breakdown of a complete list the owner is
  already looking at is noise. The live run listed all fifteen rows without the counts and was right
  to. The defect was the document implying otherwise, so the document changed.

### D188. The tool-name and SKU-code leak cannot be closed from the skill layer, and saying so is the decision

- **Context.** Across two live runs the agent named tools and machine identifiers in messages to the
  owner: *"cost/margin ke liye **find_products** se pull karta hoon"*, *"**receive_stock** se delivery
  aane par bata dena"*, `COLGAT-STRONG-TEETH`, `default_payment_mode`. The voice block forbidding
  exactly this is in all six playbooks (D146, D157).
- **Decision.** Fix structurally the one sub-case where the tool layer was *causing* it, state
  plainly that the rest is not a skill-layer problem, and hand it to the prompt.
- **The structural half.** The leak is worst where the tool gave the model no human alternative.
  `default_payment_mode` and `default_brand_atta = AASH-ATTA-5KG` were leaked because the tool
  returned nothing else to say — that is D184, and it is now fixed at the source. Where the tool
  already returns a `name` beside the `sku_code`, the model has the alternative and chose the code:
  that is a composition choice, and no return shape prevents it.
- **Why the skill layer cannot close the rest.** A skill file is read **once**, when the skill is
  loaded. The tool definitions — including every tool's name — are re-sent on **every** turn. A rule
  that must be applied to every sentence, competing on each turn against text that is re-read on
  every turn, is in the wrong document. D157 already recorded that a rule read once at conversation
  start loses to the pressure of the turn, and proposed the playbook paragraph as the fix; round two
  shows the playbook paragraph losing too. The only text re-read on every turn is the system prompt,
  which is `src/kirana/agent/*` — not this band. **Routed, not fixed.**
- **What was changed anyway, and its confidence.** The voice block now carries the three real leaked
  sentences as counter-examples, with what each should have said. This is a different *mechanism* —
  exemplar rather than rule — not a third rephrasing of the same one, which is why it was worth
  doing. It is still low confidence, and it is not offered as the fix.
- **Rejected.** A seventh "voice" skill: the coordinator ruled it out, and it would fail for the same
  reason — one more document read once. Reordering the block to the top of each file: no evidence
  position matters within a single context block, and an unevidenced change to six files is noise
  that would later be mistaken for a fix that was tried.

### D189. Build the instrument before the fix: an eval suite for model behaviour

- **Context.** D188 routed the tool-name leak to the system prompt and stopped there, deliberately.
  Three live runs have found the same five defects — F1, F4, F8, F3 and an untested grounding
  requirement — and each one was found by a human reading a phone. The 926-test suite cannot see any
  of them: they are not code defects, they are things the model does with a correct tool layer
  underneath it.
- **Decision.** Build `tests/evals/` first, measure the baseline, and change the prompt afterwards as
  a separate change that this suite scores. The F1 fix was explicitly **not** made in this pass.
- **Why that order.** A prompt change with no instrument is unfalsifiable. The evidence for "the
  playbook did not hold" was two humans reading two chat logs; the evidence for "the prompt held"
  would have been a third. Every one of these defects is mechanically checkable against a
  `TurnResult`, so the honest sequence is: instrument, baseline, change, re-measure.
- **Consequences.** One extra pass before the fix, and a recurring cost (§10 of `HARNESS.md`) every
  time somebody wants to know whether a prompt or skill edit moved a number.

### D190. k repetitions and a pass rate, not a single pass

- **Context.** Model behaviour is stochastic. `f8-one-question-add-atta` passed cleanly on the k=1
  shakedown run and the identical prompt is the one that produced three question marks live.
- **Decision.** Every case runs `k` times (`KIRANA_EVAL_K`, default 3) against a fresh directory,
  a fresh seeded database and a fresh conversation. The reported result is a pass rate; the pytest
  verdict is that rate against a per-case threshold.
- **Why a fresh shop per repetition.** Cases mutate — one adds a product, one cuts a bill. Reusing
  the shop would make repetition 2 a *follow-up* to repetition 1 rather than a second sample, and the
  add-product case would hit `DUPLICATE_PRODUCT` on every rep after the first.
- **Rejected: parametrizing pytest over (case, rep).** It would give k green/red verdicts and no
  rate, which is the number that actually moves when a prompt changes.
- **Consequences.** Reps are sequential (see D193), so wall time is ~15 minutes at k=3. Thresholds
  are coarse at small k: at k=3 a 100% threshold means 3/3. That is accepted — the threshold is a
  gate, the rate is the measurement.

### D191. The assertions pattern-match the model's reply, and that is not the forbidden router

- **Context.** The brief calls a regex/keyword intent router an automatic fail, and this repository
  has two tests that read the transport's source back and fail on `re.match`. An eval that greps the
  model's reply looks, at a glance, like the thing being prohibited.
- **Decision.** Do it anyway, and write the distinction down twice — in `checks.py`'s module
  docstring and in `HARNESS.md` §10 — next to the code a reviewer would grep.
- **Why it is not the same thing.** The prohibition is about the **transport** reading the
  **owner's** message to decide which code path runs: inspect input, branch, act, in production.
  These read the **model's output**, **after the turn is over**, in a **test**, and the only thing
  they decide is a score. `tests/evals/` is imported by nothing in `src/kirana`.
- **Rejected: an LLM judge.** It would need its own eval, it is not reproducible run to run, and
  every one of these five defects is exactly mechanical — a snake_case token either is in the reply
  or is not. A judge would have added cost, variance and a second thing to trust.

### D192. Grounding is checked against the figures, not against "a tool was called"

- **Context.** *"Never invent a product, price or GST slab"* is the brief's automatic fail and had
  never been tested directly. The nearest thing was `test_agent_live.py` asserting `find_products`
  appears in `tool_calls`, which a model can satisfy while still quoting a price from its weights.
- **Decision.** Every money figure and every percentage in the reply must be a figure that came back
  in a tool result **that turn**. Envelopes are walked for `*_paise`, `*_bp`, `*rupees*`, `*percent*`
  and every `₹`/`%` inside a display string; the reply is scanned for `₹1,234.50`, `Rs 285`,
  `285 rupees`, `18%`, and for a bare two-decimal number.
- **Why bare two-decimal numbers count as money.** An invented price is invented with or without a
  symbol in front of it, and in this domain quantities are integers or one decimal — `285.00` is
  money that lost its `₹`. Bare integers are deliberately *not* scanned: `12 packets` would fire on
  every stock answer.
- **Two allowances, both tested.** A figure the **owner himself typed** grounds a reply that quotes
  it back ("MRP 55, cost 42" → `₹55.00`), so his own words are parsed loosely, integers included. And
  a grounded slab grounds its own half, because "5% GST = 2.5% CGST + 2.5% SGST" is arithmetic the
  invoice code owns and no envelope names the half-rate.
- **Rejected: allowing sums of grounded figures.** A total the model added up itself is precisely
  what `SYSTEM_PROMPT` forbids ("do not add them up yourself; ask a tool for the total"), so
  admitting sums would have retired the most valuable half of the check. The bill case passes without
  the allowance because `finalize_bill` returns every total.
- **Consequences.** The check found, on the first shakedown run, a reply that volunteered *"usually
  18% hota toothpaste pe, but confirm karo"* for a product the shop does not stock — the automatic
  fail with a disclaimer attached. `grounding-unknown-product-slab` was added as a case because of it.

### D193. The envelopes are captured at the dispatch seam; the runtime gained no hook

- **Context.** Grounding needs tool **payloads**. `TurnResult` carries tool *names*. The obvious move
  is a `tool_results` field on `TurnOutcome`/`TurnResult`, populated in `SdkConversation.send`.
- **Decision.** Do not. Record at `kirana.tools.registry.dispatch` instead, by patching the module
  attribute for the duration of the eval session.
- **Why.** The transport has no use for envelopes; a field only a test reads is state that will drift
  and that a reviewer has to be told to ignore. `dispatch` is already documented as *"the seam the
  tests and the SDK share"*, and the SDK's in-process handler resolves it out of the registry
  module's globals on every call, so the patch captures exactly what the model was handed, in order,
  with production untouched. `src/kirana/agent/` was not modified for this suite at all.
- **The constraint it buys, stated rather than hidden.** Records are attributed to a turn by slicing
  the log between a mark and the end of the turn, which is exact only with one turn in flight. So
  reps are sequential, and `DispatchRecorder.mark()` **raises** if a second window opens rather than
  quietly mis-attributing. Bucketing by `ctx.turn_key` would lift the restriction; it is not worth it
  for a suite whose wall time is model latency.

### D194. F1 is detected by shape, not by a list of tool names

- **Context.** The leak set is open-ended: 28 tool names, every envelope field, every refusal code,
  every SKU code, every preference key. A hand-written list would be stale the day a tool lands —
  which is exactly how `TOOLS.md` came to undercount by one (`list_catalogue`, audit C2).
- **Decision.** Two regexes over shapes no sentence a shopkeeper reads ever contains — `snake_case`
  and `SCREAMING_SNAKE` — plus exact matching against the `sku_code` values that appear in *this
  turn's own envelopes*, plus a broad hyphen-code pattern behind an acronym allow-list.
- **Why the SKU set comes from the turn.** It is precisely the set of shelf codes the model had in
  front of it and could parrot, it needs no maintenance, and it reports the offending code by name
  instead of by pattern. A product added mid-conversation is covered on the turn it is added — which
  is where the live leak actually happened.
- **Consequences.** The allow-list (`CGST`, `HSN`, `MRP`, `INV`, …) and the invoice-filename
  exception are the only hand-maintained parts, and both are covered by a negative control asserting
  a clean reply containing `CGST-SGST`, `INV/2026-27/00001` and `GST 5%` does not fire.

### D195. One case measures one thing; a universal scan measures everything else

- **Context.** The F1 check is applicable to every reply the agent ever writes. Running it inside
  every case's verdict would mean a prompt change moving eleven numbers at once, and a round-trips
  case going red for a leak reason.
- **Decision.** A case's verdict is its own declared checks. The leak and grounding checks
  *additionally* run on every turn of every case as a **scan**, reported as an incidence rate over
  turns and printed hit by hit — including for cases that passed their own checks — but never folded
  into a verdict.
- **Why.** The scan is the larger sample, and it caught the two most interesting findings of the
  shakedown run in cases that were measuring something else entirely: the add-product case's second
  turn saying *"sku COLGAT-STRONG-TEETH"*, and the unknown-product case volunteering an 18% slab.

### D196. Its own gate and its own variable, with the cost measured rather than guessed

- **Context.** `KIRANA_LIVE_TESTS=1` runs six live calls and costs pennies. A full eval run is 39
  model turns.
- **Decision.** `KIRANA_EVAL_TESTS=1`, separate from `KIRANA_LIVE_TESTS`, with the measured cost in
  the module docstring the way `test_agent_live.py` does it.
- **Why not reuse the existing gate.** Somebody running the live smoke test should not discover the
  difference from a bill. The two suites also answer different questions: the live file proves the
  options connect and the loop chains, and asserts on tool calls *specifically because* asserting on
  wording is flaky. This suite asserts on wording on purpose, which is a different bargain and
  deserves a different switch.

### D197. Negative controls for the instrument, in the deterministic suite

- **Context.** "An eval that has never gone red is not evidence" applies to the checkers themselves,
  and the live model will not produce a leak on demand.
- **Decision.** `tests/evals/test_checks.py` — 30 tests, no model, no cost, inside the ordinary suite
  — feeds every checker the reply that produced the finding on a real phone, verbatim from the
  session logs, and asserts it fires; then feeds it the reply we want and asserts it stays quiet.
- **What it caught before a rupee was spent.** A crash in the money scanner on `"2.5% SGST,
  ₹285.00"` (a `[\d,]+` group matching a bare comma); a transcript renderer reading `step.say` on an
  object whose field is `said`, which would have replaced every printed transcript with a traceback;
  and a key-name rule that fired on `Language: English` where the intended finding was shape.
- **Consequences.** If a checker is ever weakened into something that cannot fail, the deterministic
  suite goes red before anybody spends money finding out.

### D198. Thresholds encode the requirement, not today's behaviour

- **Context.** Nine of eleven cases could have been given a threshold they currently meet, and the
  suite would be green on the day it shipped.
- **Decision.** The threshold is what the behaviour is *required* to be. "Never name a tool" and
  "never quote an ungrounded figure" are rules, held at 100%. "One question per turn" and "two turns
  to add a product" are UX shapes rather than rules, held at 67%.
- **Consequences.** The suite ships red, on purpose, and the red cases are the deliverable. A green
  eval suite that was tuned to today's behaviour measures nothing.

### D199. The baseline, 2026-08-02, `claude-sonnet-5`, k=3

- **Context.** The baseline is as much the deliverable as the harness. It is recorded here rather
  than only in a session log because the next run's only job is to be compared against it.
- **Numbers.** 39 model turns, $1.50, 9m19s. **5 red, 6 green.** The three F1 cases all sit at
  **67%** — two turns of three clean, the third naming the machinery. `f8-one-question-add-atta` is
  the worst at **33%**. F4 is **67%**. Grounding is **12/12 green** at k=3. Across all 39 turns,
  **8 (21%) carried a machine identifier and 0 carried an ungrounded figure**. The full table, the
  scan hits and the failing transcripts are in `docs/HARNESS.md` §10; the JSON is reproducible with
  `KIRANA_EVAL_REPORT=<path>`.
- **The finding nobody had, and it is not the one that was expected.** D184 gave `get_preferences` a
  pre-rendered `says` sentence per setting to close F4, on the reasoning that the model kept reaching
  for key names because reading a preference back correctly needs a *transformation*. The eval's very
  first repetition returned the twelve-key dump verbatim with **`tools: none`** — it never called
  `get_preferences` at all. It did not need to: `store_context_block` injects every preference into
  every prompt as `  key = value`, and the model transcribed that block. **F4 is a harness-layer
  defect in `src/kirana/agent/prompt.py`, not a tool-layer one**, and no amount of tool-side
  rendering can fix a reply the model can write from context it has already been handed. Invisible to
  three live runs and to the audit, because from the chat both paths produce the same wrong answer.
  Recorded here, deliberately not fixed in this pass; the next change to that block now has a number
  to be measured against.
- **A second grounding finding, from the k=1 shakedown.** Asked the GST slab of a product the shop
  does not stock, the model answered *"GST slab pata nahi mere paas — batao slab (usually 18% hota
  toothpaste pe, but confirm karo)"*. A hedge is not a refusal: the number is in the shop's chat with
  the shop's authority behind it. That is the brief's automatic fail, it had never been tested, and
  `grounding-unknown-product-slab` is now a case because of it. It has been green 3/3 since.
- **What this baseline does not cover.** Latency and message shape (the UX critic's job — this suite
  drives `ConsoleSession`, not Telegram, so it sees no bubbles, no buttons and no attachments), and
  any defect that needs more than two owner turns to appear.

---

## Harness — measured prompt changes (2026-08-02, after the baseline)

D189 built the instrument and deliberately did not make the fix. These four are the fix, and each
one carries the number it moved. `docs/HARNESS.md` §10 has the before/after table.

### D200. The per-turn store-context block renders instructions, not a settings listing

- **Context.** D199 recorded that F4 is a harness defect, not a tool one. The failing repetition
  answered *"mere standing preferences kya kya set hain?"* with the twelve-key config dump and
  **`tools: none`** — it never called `get_preferences`. `store_context_block` was rendering every
  preference into every turn as `  key = value` (`default_brand_atta = AASH-ATTA-5KG`,
  `low_stock_alert = 1`, `owner_id = 7`), and the model transcribed the block it was handed. D184's
  pre-rendered `says` cannot fire on a path that never reaches the tool, and two rounds of skill
  guidance were aimed at a layer the bug does not live in.
- **The constraint that made it interesting.** The block cannot simply be removed or trimmed to
  nothing. Preferences are injected on every turn *precisely because* `/new` throws the conversation
  away, and the model has to be able to **apply** a default without asking. It has to stay
  machine-usable while ceasing to be quotable.
- **Decision.** Each setting the model must act on now renders as the sentence
  `kirana.tools.preferences._says` already writes for it — *"Payments are taken as cash unless you
  say otherwise."*, *"When you just say atta, it means Aashirvaad Whole Wheat Atta 5kg."* — under a
  header that says the block is working context and **not a reply**, and that a read-back comes from
  `get_preferences`. `owner_id` is no longer rendered at all: `ToolContext` has already selected the
  preference set by the time the block is built, the model never supplies it, and it was one more
  underscored line teaching the register.
- **Why sentences rather than a stern label on the listing.** Because the failure mode is
  transcription, and the only durable answer to transcription is to make the thing transcribed
  already correct. A block labelled *"do not quote this"* over twelve `key = value` lines is the
  third rephrasing of a rule that lost twice; a block whose worst case is prose is a different
  mechanism. A sentence is also *more* applicable than a key, not less — it says what the setting
  does.
- **The private import, taken on purpose.** `prompt.py` imports `_says` from
  `kirana.tools.preferences` rather than re-implementing it. It is a private name across a package
  boundary and that is a real cost. It is paid because this block and `get_preferences` describe the
  same rows to the same reader in the same turn, and two renderings of one setting that disagree is
  worse than the coupling — the tool's own docstring makes that argument about a confirmation
  phrased differently from a recall. It also does the one transformation the model could not do from
  context: the `default_brand_*` SKU-to-name join, which is how `AASH-ATTA-5KG` left the prompt
  entirely. `store_context_block` therefore takes a `conn`.
- **Consequences.** Rendering the block now runs one indexed query per `default_brand_*` key, so
  unlike the old string join it *can* fail; `AgentRuntime._compose` falls back to a date-only block
  rather than letting a turn die composing its context. `note_*` recall lost its raw key for the
  same reason the settings did (`- pickup — Ramesh comes on Fridays`); that half is unmeasured,
  because no eval case sets a note.
- **Measured.** `f4-preferences-as-sentences` **67% → 100%**, and the twelve preference-key scan
  hits per failing turn went to zero. Rejected: leaving the listing and adding a stronger warning
  (mechanism that had already lost twice); dropping preferences from context and making the model
  fetch them (breaks the demo scenario — the default could no longer be applied without a round
  trip); having the harness call `get_preferences` itself each turn (would corrupt the instrument,
  since the eval records at the dispatch seam and `called("get_preferences")` would become true by
  construction).

### D201. The invoice identity is withheld from the model's context, by a prefix rule

- **Context.** Eight of the twelve seeded preferences are invoice identity — `shop_name`,
  `shop_address`, `shop_gstin`, `shop_state_code`, `invoice_series` and the rest. They were in every
  prompt, and they are what made the live read-back run to twelve lines nobody asked for.
- **Decision.** They are not in the block at all. One line says the identity is on file and that
  `get_preferences` has it. Verified before writing it down: `documents._shop` builds the invoice
  supplier panel from `ctx.prefs()` and `billing` takes the serial prefix from `invoice_series`,
  both straight out of `owner_prefs` without asking the model for anything. The model has never
  needed these values and cannot affect them.
- **Why a prefix deny-rule (`shop_`, `invoice_`) rather than an allow-list of behavioural keys.**
  The two fail in opposite directions. An allow-list silently drops a behavioural setting added
  tomorrow, and the model then cannot apply a default the owner set — a memory bug with no symptom
  at the point of the change. A prefix rule withholds another `shop_*` identity field the day it
  lands and lets anything unrecognised through, which is the safe direction: the cost of a
  behavioural key reaching the model is a line of prose.
- **Consequence, and it is the useful one.** A *complete* read-back is now only obtainable from the
  tool, which is what gives the model a reason to call it rather than answer from context. That is
  half of why F4 moved; the sentences are the other half.

### D202. The tool-name and shelf-code rule goes in the system prompt — and the prompt stops modelling the leak itself

- **Context.** D188 routed this here and stopped, deliberately, because there was no instrument.
  The mechanism is not about wording: a skill file is read **once**, when the skill is loaded; the
  tool definitions, every tool name among them, are re-sent on **every** turn. A rule that must hold
  for every sentence, competing each turn with text re-read each turn, is in the wrong document.
  `SYSTEM_PROMPT` is the only text in this system with that property.
- **Decision.** One new section, *"What he never sees"*: no tool name, field name, refusal code,
  shelf code or settings key in an outward sentence; the shapes named (underscored words, capitals
  with underscores, hyphenated codes) rather than a list of tokens that goes stale; the product's
  name not its shelf code; what the shop does not know, not which part of the system does not hold
  it; and *"you"*, never *"the owner"*.
- **The half nobody had noticed.** The prompt was modelling the exact register it now forbids —
  *"Read its message and its **next_steps**"* and *"tell **the owner** in one plain line"*, both in
  the text re-read every turn, both flagged by the eval's own checkers if a model repeated them.
  A document that says "never a field name, never 'the owner'" while using both is teaching by
  example against its own rule. Those two are gone.
- **Not a business rule.** It constrains register. Delete it and no figure, stock level, slab or
  ledger row changes — the test in `test_agent_transport.py` that greps the prompt for business
  rules still passes, and every guard is still inside a transaction. The prompt-length guard was
  raised from 2000 to 2800 characters, once, with the number that justified it recorded in the test
  docstring; a bound raised a second time without a measurement beside it is scope creep with a
  changelog entry.
- **Measured.** `f1-capability-question` **67% → 100%**, `f1-unknown-product-refusal` **67% →
  100%**, and the cross-case leak rate **8/39 (21%) → 1/39 (3%)**. `f1-catalogue-cost-margin` did
  **not** move; see D203.
- **Rejected.** A third rephrasing in the six skill playbooks — same document, same once-per-load
  mechanism, and D188 had already spent that move. Reordering the prompt's sections for prominence:
  still unevidenced, still refused, for the reason the tools architect gave about the skill files —
  an unmeasured change later gets mistaken for a fix that was tried.

### D203. The F1 fix broke grounding on one case, and the instrument is what found it

- **Context.** D202 bought three F1 cases and a 21% → 0% leak rate. It also took the baseline's
  ungrounded-figure count from **0 of 39 turns** to 1 of 39, and a `k=8` probe of the case it came
  from found **3 of 8**. One shape, every time: asked *"supplier se maal aaya hai, kaise chadhaun?"*,
  the model stopped naming the tool and demonstrated the message format instead — *"Jaise:
  'Aashirvaad atta 5kg - 20 packets, cost ₹210'"*. The shop sells that atta at ₹285, and the turn
  called no tool at all.
- **Why it is a real defect and not a false positive.** It is an illustration, not an assertion, and
  that is precisely the argument D199 already rejected for the hedged *"usually 18% hota toothpaste
  pe"*: a number in the shop's chat carries the shop's authority regardless of the frame around it.
  The owner cannot see which of the figures in a reply came from the ledger.
- **Decision.** Fix it in the same document, in one clause under *Grounding* — *"An example is not
  an exemption. If you show him how to word something, leave the figures out of it"* — and add
  `grounding-example-message` as a case so it is scored by a verdict rather than only noticed by the
  scan. Same prompt as `f1-capability-question`, different checks; the pairing
  `f1-unknown-product-refusal` / `grounding-unknown-product-slab` already establishes that a prompt
  can be measured twice for two things (D195).
- **Measured, including where it fell short.** 4 of 11 turns of that prompt carried an invented
  figure before the clause, 2 of 22 after — **36% → 9%**. It moved the number and it did **not**
  close it, so it is kept on the measurement and the case ships **red at k=8 (7/8, held to 100%)**
  and green at k=3. A clause that halved a defect is worth keeping; a clause that halved a defect
  and gets written up as a fix is not.
- **The consequence worth carrying forward.** The final `k=3` table is **12 of 12 green with 0 scan
  hits in 42 turns**, and a `k=8` probe of the one prompt already known to be marginal found 2 hits
  in 16. A 12% incidence is invisible at k=3 roughly half the time. **An all-green k=3 scorecard
  means "nothing left that k=3 can see", not "fixed"**, and the honest use of this suite is a k=3
  sweep for regressions plus a `-k <case>` run at k=8 on anything whose number is being claimed.
- **The general form.** Two of the three prompt edits in this pass were made against a measured
  baseline and kept because a number moved. The third exists only because the first two were
  measured — reading the diff would never have produced it, and three live runs and an audit had
  not found the F4 mechanism either. That is the argument for D189's ordering, stated as a result
  rather than as an intention.

### D204. Giving the model a sanctioned safe example made grounding worse, and it was reverted

- **Context.** D203 left `grounding-example-message` red at 7/8 (k=8) with a residual ~9%: asked
  *"supplier se maal aaya hai, kaise chadhaun?"* the model writes a specimen message with a made-up
  rupee figure in it. The hypothesis put to this pass was that a prohibition is fighting a real need
  — the model wants to show the owner how to word something, which is genuinely useful at a counter,
  and *"do not do that"* leaves it nothing to reach for. A placeholder template, so the shape is
  demonstrable without a number being asserted, ought to hold where a ban does not.
- **What was tested.** *"leave the figures out of it"* became *"Show him how to word a message by
  leaving the numbers blank — `"<brand and pack> — <how many> — cost <what you paid>"`"*. Angle
  brackets with plain words inside, not `<pack_size>`: the eval's own F1 checker would flag an
  underscored placeholder if the model copied the style, and Telegram is sent without a `parse_mode`
  so the brackets survive the wire (`format.py`).
- **Measured, k=16, same case, same model, same afternoon.** Committed clause **15/16**; blank
  template **11/16**. It did not fail to help — it hurt, and the mechanism is in the counts beside
  the verdicts. Turns offering a concrete specimen message went **6/16 → 13/16**, and the share of
  those carrying a real figure went **1 in 6 → 5 in 13**. The safe form *was* adopted — four turns
  wrote `cost ₹__`, `cost ₹...`, `cost ₹[jo pay kiya]` — and it still lost on both counts:
  sanctioning the behaviour made it more frequent, and a template shaped like a filled-in line
  invites filling it in.
- **A correction, recorded because it nearly went into the table.** The first pass at counting
  specimen lines used one pattern for the baseline and a looser one for the variants and reported
  8/16 → 15/16. Recounting all four arms with a single definition gives the numbers above. The
  direction survived; the magnitudes did not, and the B result below inverted outright.
- **Decision.** Reverted. The committed D203 clause ships unchanged.
- **The general form, which is the reason this is written down.** *An approved way of doing
  something raises how often it is done.* If the approved form is only partially adopted, the net
  can be negative — and the intuition that motivated the change (a prohibition with no sanctioned
  alternative keeps losing) predicts the opposite. It is recorded as a result rather than quietly
  dropped, because the next person will have the same idea.
- **Also tested, also reverted.** *"Asked how to word something, list the details you need from him
  rather than writing out a specimen message"* — aimed at the demonstration itself rather than at
  the figures in it. **15/16**, identical to the committed clause, so it came out by the same rule
  that removed the first. Its counts are the more interesting part: it *raised* specimen lines to
  **14 of 16**, the most of any arm, because the model complied by writing
  `Format: item — quantity — cost (agar naya hai)` — a specimen with words where the numbers go —
  and the hazard within them fell to 1 in 14. Frequency and hazard are separable, so "how often does
  it write an example" is not on its own the thing to steer. The verdict did not move either way.

### D205. The invented figures were the tool schema's own `e.g.` values

- **The evidence, which is an identity and not a rate.** Across three k=16 arms the failures on
  `receive_stock`'s prompt were the same two numbers every time: *"cost ₹12, MRP ₹14"*, as a pair,
  in the right roles. `receive_stock`'s schema declares `cost_rupees` as *"…only if the owner stated
  it. **e.g. '12'**"* and `mrp_rupees` as *"New MRP, only if the owner stated it. **e.g. '14'**"*,
  and `registry.py` passes `spec.schema` straight to `@sdk_tool`, so both are in the model's context
  **on every turn**. The model was not inventing a price. It was reading one out of the tool
  definition and putting a ₹ in front of it.
- **Why this is D202's mechanism, restated.** D202's argument for moving the F1 rule into the system
  prompt was that *a skill file is read once and the tool definitions are re-sent every turn*, so a
  rule that must hold for every sentence belongs in the text that is re-read every turn. The same
  arithmetic defeats the grounding clause: the prompt says *"leave the figures out of an example"*
  once per turn while the tool definitions **demonstrate an example with figures in it** on the same
  turn. It is also D202's other half — the prompt was modelling `next_steps` while forbidding field
  names — moved one layer out: the tool layer models the exact thing the prompt forbids.
- **Measured, by patching the two strings and reverting them.** `grounding-example-message` went
  **15/16 → 16/16 at k=16, zero ungrounded figures**, and a full **k=3 sweep with the patch in place
  was 12/12 green, 0 machine identifiers and 0 ungrounded figures in 42 turns** — so the change
  regresses nothing, F1 included (3/3 on all three F1 cases). The patch was made only to obtain that
  number and was reverted; `src/kirana/tools/` is not this agent's file, and the tree it hands back
  is byte-identical to `423a5bf` outside `tests/evals` and `docs/`.
- **Honest about the statistics.** 0/16 against a pooled 4/54 is p≈0.57 by Fisher's exact test; the
  *rate* does not carry this on its own at any k that is affordable. What carries it is the identity
  of the figures — 12 for cost and 14 for MRP, together, three times out of three, when neither
  number is anywhere else in the turn.
- **The recommended change, for whoever owns the tool layer.** Two strings in
  `src/kirana/tools/inventory.py` (the `cost_rupees` and `mrp_rupees` descriptions). Replacing
  `e.g. '12'` / `e.g. '14'` with *"Just the number, as he said it."* keeps the one thing the example
  was doing — telling the model the field takes a bare numeral, not `₹12.00` — and removes the
  specimen figure. The general rule it implies: **a field description that carries a rupee amount is
  a price in the model's context on every turn**, and should give the *format* without a value.

### D206. The mechanism generalises to `khata`, and a second channel survives the fix

- **`grounding-khata-example`, a new case, and the only one in the suite not taken from a phone.**
  D205 predicted the same channel wherever a schema carries a money `e.g.`, so `record_khata_charge`
  (`amount_rupees`, *"e.g. '500'"*) and `record_khata_payment` (*"e.g. '300'"*) were tested with the
  shortest how-to question that reaches them: *"ramesh ka udhaar likhna hai. kaise batau tumhe?"*
- **The prediction held, harder than on the inventory side.** **5/8 at k=8**, and all three failures
  quoted **₹500** — `record_khata_charge`'s own example value — in turns where **no tool was called
  at all**, so the khata skill file (which also contains ₹500) was never loaded and the schema was
  the only place that figure existed. A 37% incidence, worse than the defect this pass was sent to
  close.
- **And the honest half: removing the schema example did not close it.** With both khata `e.g.`
  values patched out, the case went **5/8 → 7/8** — the hits went 3 → 1, and the survivor was still
  ₹500. So there are **two channels**, not one: the schema echo, which is real and fixable, and a
  weight-derived canonical round figure, which ₹500 is in Indian usage and which no schema edit
  reaches. D203's original ₹210-for-atta was that second channel too. Small numbers (3/8 vs 1/8,
  p≈0.57), stated as a direction rather than a result.
- **Consequence for the deliverable.** The case ships **red at 5/8**, because it is measuring a real
  defect and the alternative is not measuring it. `grounding-example-message` also still ships red
  (15/16 at k=16, green at k=3). Two red grounding cases with a located cause and a measured fix is
  a better state than one green table that k=3 cannot see through — which is D203's conclusion, now
  with a second instance behind it.

### D207. Where the residual could be closed, if the prompt cannot close it

- Recorded because D204 spent two prompt edits establishing that it probably cannot. Ranked by what
  the evidence supports, not by preference:
- **The schema `e.g.` values (D205, D206).** Measured, cheap, regresses nothing. Closes the echo
  channel and nothing else. Not this agent's file.
- **An outbound grounding guard in the harness.** `_MutableSink.on_text` in `runtime.py` is, by its
  own docstring, the one place text leaves this process, so it is the only place such a guard could
  live. It was considered and is **not** recommended on this evidence, for two reasons that are
  properties of the system rather than of taste. The eval's `grounded_figures` grounds a figure
  against *this turn's* envelopes, which is sound only in the single-turn frame the cases run in — in
  a real multi-turn bill the model legitimately re-quotes a draft total from two turns ago, so a
  production guard would need to ground against the whole conversation and would be much weaker for
  it. And `TurnResult` deliberately carries tool *names*, not payloads (HARNESS §10); a guard needs
  the payloads, so it means plumbing envelopes into the runtime — state the transport has no use for,
  added to buy a filter that fires on a few percent of how-to turns.
- **The skill files.** `kirana-inventory/SKILL.md` demonstrates *"new item: Haldiram Aloo Bhujia
  200g, GST 12%, MRP ₹55"*, and **3 of the 6 turns that called `read_skill`** across these runs came
  back ungrounded, against 5 of the other 74. It is a real third source, and on the turns where it
  fires it roughly triples the rate — but it is a minor one in aggregate, because **74 of the 80
  turns measured here never loaded a skill at all** and were still capable of the defect.

---

## Tools layer, pass 4 — the specimen-figure sweep (2026-08-02)

### D213. A schema description gives the format, never a value — and it is a test, not a habit

- **Context.** `registry._bind` is `@sdk_tool(spec.name, spec.description, spec.schema)`, so every
  tool description and every argument description is in the model's context **on every turn**. D205
  traced three runs of ungrounded rupee figures to two of those strings (`receive_stock`'s
  `cost_rupees` *"e.g. '12'"* and `mrp_rupees` *"e.g. '14'"*), and D206 predicted and confirmed the
  same channel in `record_khata_charge`. Both were handed over as *instances*. The brief for this
  pass was to fix the class.
- **The rule.** A description answers two questions — *when do I call this* and *what shape of value
  goes in this argument* — and never a third: *what would a plausible value be*. Because at reply
  time a plausible value read out of a tool definition is indistinguishable from a value the shop
  returned, and the owner cannot see which of the figures in a message came from his ledger.
- **Where the line falls, which is the part worth arguing about.** Four shapes are refused: a rupee
  amount, a percentage, a bare two-decimal number (the three the eval scans a *reply* for), and a
  specimen serial like `INV/2026-27/00007`. One more is refused only on arguments named for money or
  tax: any quoted token containing a digit. Kept, deliberately: a figure that states what the **tool
  itself does** — `Default 20`, `hard maximum 50`, *"how much sold in the last 30 days"* — and a
  format stated as a format — `4-digit HSN`, `YYYY-MM-DD`, *"just the number, as he said it"*.
- **Why keeping those is not a carve-out.** `Default 20` is the answer to "what will this return",
  and the model needs it to describe a result honestly. Delete it and the model has to guess a page
  size or a reporting window — which is the same defect pointed the other way. `4-digit HSN` is what
  *replaces* a specimen: the example was only ever teaching the shape, and the shape can be said.
- **Enforced by `TestSchemas::test_no_description_carries_a_specimen_figure`**, parametrized over the
  whole registry, so a tool written tomorrow is covered without anyone remembering. It has its own
  negative controls, both directions: the eight strings this repository actually shipped must be
  rejected, and six behavioural figures must be left alone — because a rule that ate `Default 20`
  would be worse than the defect.
- **Rejected.** *Deleting every example.* Too blunt: the descriptions that carry a *unit* vocabulary
  or a *format* are doing real work, and the D205 patch that measured 16/16 kept the sentence
  *"just the number, as he said it"* precisely because the example's only job was to say "a bare
  numeral, not `₹12.00`". *A hand-written allow-list of permitted strings.* Goes stale on the first
  new tool and encodes today's descriptions rather than the rule. *Leaving it to review.* This is a
  class of defect that has now been introduced twice by different people writing perfectly
  reasonable-looking `e.g.` values.

### D214. Twenty-five descriptions, and which of them had evidence behind them

- The two D205 measured, verbatim as recommended (`Just the number, as he said it.`), and the two
  D206 measured on the khata side. Then twenty-one the *rule* found, with no symptom attached:
- **`record_khata_charge` and `record_khata_payment`'s own tool descriptions** carried *"put ₹500 on
  Ramesh's credit"* and *"Ramesh paid ₹300"*. **D206 patched only the two `amount_rupees` schema
  values and left these**, then attributed the surviving ₹500 to "a canonical round figure the model
  reaches for unprompted". ₹500 was still in the tool description, in context every turn, on the
  same tool. That does not make D206 wrong — see D217, where the replication says it was right — but
  the inference was drawn while a second copy of the same figure was still live.
- **`create_invoice_pdf.invoice_no`** showed `INV/2026-27/00007`. Replaced with *"the invoice number
  exactly as an earlier result gave it. Copy one; never compose one"* — which is stronger than the
  example, because the model should never be constructing a serial and an example implies it might.
- **`add_product.name`** showed a real product; **`add_product.pack_size`** and the tool description
  showed *"'Colgate Strong Teeth 100g' is a 100g pack"*. The lesson there (read the pack size out of
  the name he typed, do not ask twice — the F3 defect) survives without naming a product.
- **`adjust_stock.reason`** offered *'stocktake 1 Aug'*; **`get_stock_ledger`** offered *"sugar can't
  be down to 8kg"*; **`set_preference`** offered *'default atta = Aashirvaad 5kg'*, which also
  modelled the `key = value` register D200 removed from the prompt block.
- **`common.MONEY_ARG_HINT`** quoted `"₹1,234.50"` and `"rs 500"`. Not a description — it reaches the
  model only inside a `BAD_AMOUNT` refusal. Included anyway, and honestly labelled **unmeasured**:
  the reason is that a refusal is a *tool result*, so the eval's `grounded_figures` would have
  scored those two figures as **grounded** if the model had quoted them. That is a hole in the
  instrument as much as in the tool, and it is cheaper to remove the figures than to argue about it.
- **The quantity arguments are the least evidenced part of this and are recorded as such.** The eval
  does not score a quantity — arm B in D204 wrote *"jaise '50 packets Parle-G'"* thirteen times and
  the hazard count went *down* — so nothing here can move a number, and by this project's own "if it
  does not move the number, take it out" rule they are the weakest change in the pass. They were
  made anyway, for one reason: a rule with a money-only carve-out invites the next `e.g. '50
  packets, cost 12'` straight back in, and the numerals were not the teaching content. *"As the
  owner said it — the count or the weight together with its unit"* says what `'50 packets', '25kg'`
  was saying. The regression detectors are `grounding-bill-total` (quantities parsed out of "2 kg
  sugar, 4 maggi") and `f3-add-product-in-two-turns`, and both are in the k=3 sweep.
- **Not changed:** the worked *replies* in the playbooks (`> ₹412 total — ₹19.62 GST …`). See D216.

### D215. The GST slab list left the description because the tool already enforces it

- **Context.** `add_product.gst_rate_percent` read *"The slab the OWNER stated: '0', '5', '12',
  '18', '28'. Do not infer one."* Five percentages in every turn's context, in the one shop where a
  percentage in a reply is the brief's automatic fail — and `grounding-unknown-product-slab` exists
  because a k=1 run answered *"usually 18% hota toothpaste pe"*.
- **The second reason, which is the better one.** It was a **lossy duplicate of a domain constant**.
  `GST_SLABS_BP` has seven members (0, 0.25, 3, 5, 12, 18, 28); the description listed five. A
  description that repeats a constant is a copy that can drift, and this one already had.
- **Decision.** The description states the constraint and names no values: *"Only a real GST slab is
  accepted; anything else is refused, and the refusal comes back with the real slabs so he can
  pick."* `parse_slab_arg` already enforces the closed set inside the tool and already returns
  `valid_slabs` in the refusal — so the model gets the slabs **through a tool result**, which is
  grounded by construction, exactly at the moment it needs them. This is the project's own thesis
  applied to its own documentation: the rule lives where the data changes, and the description
  points at it rather than restating it.
- **Rejected.** Making it a real `enum` so `validate_arguments` refuses before the transaction. It
  reads like the tighter design and is not: the values would still be in the schema and therefore
  still in context, `parse_slab_arg` accepts `18`, `"18%"` and `"18.0"` for the same slab and an
  `enum` of strings would refuse two of those three, and the refusal the model already gets is the
  better teacher. The pre-check would have bought nothing and cost a working call.
- **Checked before writing this down:** `f3-add-product-in-two-turns`'s second turn is literally
  `"HSN 3306, GST 18%"`, and `parse_slab_arg` strips the `%`. The case is in the k=3 sweep.

### D216. In the playbooks it was the trigger line, not the placeholder — and that corrects a test's own docstring

- **Context.** With every schema `e.g.` removed, `grounding-example-message` at `k=16` came back
  **15/16**, and the failing reply was *`Example: "Maggi 50 packets aaye, cost ₹12, MRP ₹14"`* on the
  **only failing turn that called `read_skill`**. `kirana-inventory/SKILL.md` opened its delivery
  section with `` `50 packets of Maggi came in, cost <what he paid>, MRP <what's on the pack>` ``.
  The model reproduced that line's structure and **filled the slots in** — with the real-world prices
  of the product the line happens to name.
- **What that corrects.** `TestSkillFilesCarryNoCatalogueFacts`'s docstring says placeholders *are*
  the fix, and its `FIGURE` pattern is written to not match `<mrp>` on purpose. That was right about
  figures and wrong about templates: this is D204's finding one document down — *a template shaped
  like a filled-in line invites filling it in* — and a slot sitting next to a named product tells
  the model which figures to reach for. The placeholder made the line safe to *read* and left it
  perfectly copyable.
- **Decision.** A **trigger line** — the backticked heading each playbook section opens with, which
  models what the *owner* types — carries neither a figure nor a money-shaped slot. Four were
  changed: the delivery line and the new-product line in `kirana-inventory`, and `put ₹500 on
  Ramesh's credit` / `Ramesh paid ₹300` in `kirana-khata`. Enforced by
  `test_a_trigger_line_shows_the_words_not_the_figures`, with both halves controlled.
- **Where the line stops, deliberately.** A **worked reply** — `> ₹412 total — ₹19.62 GST (CGST
  ₹9.81 + SGST ₹9.81)` — keeps its figures. It models quoting a result that exists, which is a
  different slot in the model's head from "how do I word a message"; the class's own docstring
  already argues for it; and D204 measured that removing an example can make this *worse*. So ₹500
  is still in `kirana-khata`'s worked reply and that is a boundary, not an oversight.
- **Measured, and it did not move the number.** 15/16 before, **15/16** after, with the specimen-line
  count 7/16 → 8/16 and the money-in-specimen count 1 → 1. Kept anyway, and the reasoning is in D217:
  the failure *source* moved even though the rate did not, and the same standard that ships the
  schema fix on its mechanism ships this one.

### D217. Closing an echo channel moves the model to the next one; the fingerprint is what shows it

- **Three `k=16` runs of the same prompt, same model, same afternoon**, differing only in which
  document still contained a specimen figure:

  | arm | pass | the figure the failure quoted | where it came from | tools that turn |
  |---|---|---|---|---|
  | schema `e.g.` present (D205's baseline) | 15/16 | **₹12 cost, ₹14 MRP** — 3 of 3 across arms | `receive_stock`'s own schema | none |
  | schema swept (D213) | **15/16** | **₹12 cost, ₹14 MRP** | `kirana-inventory`'s trigger line, filled in | `read_skill` |
  | schema + trigger lines swept (D216) | **15/16** | **₹210 for Aashirvaad atta** | nothing in the tree — D203's original figure | none |

  A fourth data point fell out of the D218 run: `f1-capability-question` is the same prompt scored
  for leaks, and one of its 8 turns quoted **₹8.50 and ₹10.00**. Four failures after the sweep, four
  different figure sets.
- **The fingerprint did disappear, and the rate did not move.** That is the whole finding. Before the
  sweep the failures were *the same two numbers, in the right roles, three times out of three* —
  which is what D205 correctly said carries the argument, since 0/16 against a pooled 4/54 is
  p≈0.57. After it, four failures produced four unrelated figures, none of which exists anywhere in
  the repository. The echo channel is closed. The rate is unchanged at ~6% of how-to turns, because
  the model substitutes the next available source and the last one is its own weights.
- **So D206's honest half was right, and for a slightly different reason than it gave.**
  `grounding-khata-example` re-ran at **7/8**, reproducing D206's patched number exactly — one
  survivor, still ₹500, still on a turn that **called no tool at all**. D206 attributed that to a
  canonical round figure rather than to an echo. It said so while ₹500 was still live in
  `record_khata_charge`'s *tool description* (D214), which weakens the inference as drawn — and the
  replication holds it up anyway: with that copy gone too, the number and the figure are identical.
- **Consequence for D207's ranking.** The schema values are done and the playbook trigger lines are
  done, and between them they bought a closed echo channel and no measurable rate. Neither the
  prompt (D203, D204: two edits, one revert each) nor the tool layer nor the skill layer has moved
  this residual. What is left is either the outbound guard D207 argues against on two structural
  grounds, or accepting a ~6% specimen rate on how-to turns and saying so. **Both grounding cases
  therefore still ship red** — `grounding-example-message` at 15/16 (k=16), `grounding-khata-example`
  at 7/8 (k=8) — because they are measuring a real defect whose cause is now located and whose
  remaining share is attributable to the model rather than to a document.
- **What this pass would say to the next one.** Do not spend another arm on a document. The next
  informative experiment is whether the *question* can be answered without a specimen at all — the
  three cheapest prompt variants have been tried and two were reverted — or whether the guard goes in
  at `_MutableSink.on_text` with the multi-turn grounding problem solved properly.

### D218. The voice-block rule sentence was redundant, and the reciprocal experiment is what says so

- **Context.** D188 put *"Never name a tool, a SKU code or a result field in something the owner
  reads"* in all six playbooks. D202 then put the same rule in `SYSTEM_PROMPT` — which is re-read
  every turn, the mechanism D188 argued the blocks lacked — and measured F1 from 67% to 100%. Both
  were live in every run after that, so **nothing was attributable between them**, and claiming the
  blocks were redundant without testing it would have been exactly the kind of unmeasured tidy-up
  this log exists to refuse.
- **The experiment.** The sentence and its token list (*"Not `find_products`, not
  `BRAND-ITEM-1KG`, not `next_steps`"*) were deleted from all six blocks, keeping the three verbatim
  counter-example sentences, the *"machine identifier makes him do a translation"* rationale, and
  *"never narrate what you are about to do"*. The three F1 cases at `k=8`:

  | case | with the sentence | without it | needs |
  |---|---|---|---|
  | `f1-capability-question` | 8/8 (D202 run 2) | **8/8** | 100% |
  | `f1-catalogue-cost-margin` | 8/8 (D202 run 2) | **8/8** | 100% |
  | `f1-unknown-product-refusal` | 3/3 at k=3 only | **8/8** | 100% |

  **0 machine identifiers in 24 turns.** F1 held; the deletion ships.
- **The confound, stated rather than hidden.** The prior 8/8s were taken before this pass's tool-
  schema sweep, so the two arms differ by more than the sentence. It does not change the verdict,
  because both arms are at ceiling: an intervention cannot be shown to matter when its removal leaves
  24 of 24 turns clean. Had the number dropped, a control arm with the blocks restored and the
  schemas swept would have been needed to attribute it, and that was the plan.
- **What the blocks still carry, and why it was kept out of the experiment.** The three counter-
  examples are real sentences this agent sent on a phone; no line in the prompt reproduces them, and
  a verbatim wrong answer is a different kind of instruction from a rule. *"Never narrate what you
  are about to do"* has no prompt equivalent at all. Whether either is load-bearing is unmeasured and
  is left that way rather than guessed at.
- **The general form.** *A rule stated in two documents is not evidence that either works.* The
  cheap experiment is to delete one and re-run — and the result that would have been more
  interesting is the one where the number drops, because it would have falsified D202's mechanism
  argument. It did not.

### D219. What was deliberately not changed

- **The worked replies in the playbooks.** `> ₹412 total — ₹19.62 GST …`, `Ramesh owes ₹1,240`, the
  overpayment dialogue's ₹300/₹500/₹200. Reason in D216: a worked reply models quoting a result, not
  wording a request, and D204 has a measurement showing that removing an example can be net
  negative. The cost of this boundary is honest and stated: ₹500 is still in `kirana-khata`.
- **`kirana-inventory`'s slab list in a worked reply** — *"the GST slab — 0, 5, 12, 18 or 28"* — even
  though the same list came out of `add_product`'s schema (D215). Different exposure: the schema is
  in context for all 28 tools on every turn, the playbook body only when the model chose to read it,
  and the file argues its own case beside it (*"the slabs are statutory … which one applies is
  not"*). Recorded because the asymmetry looks like an oversight and is not.
- **`SYSTEM_PROMPT` itself, which carries the same defect.** *"use the display strings (`"₹56.00"`,
  `"6 packets (70 g each)"`) verbatim"* is a specimen rupee figure in the one document that is in
  context on every single turn — the strongest position of any of the strings this pass removed, and
  the same shape as D202's finding that the prompt was modelling `next_steps` while forbidding field
  names. It is `src/kirana/agent/`, which this pass was explicitly told not to touch so that its
  measurements stayed attributable. **It is handed to the harness engineer as the next arm**, with
  the caveat from D217 that the residual it would be aimed at now looks like invention rather than
  echo, so the expected movement is small.
- **`billing`'s `'drop the butter, make it 6 Maggi'` and `'make a bill: 2kg sugar, 1 atta, 4 Maggi'`.**
  Quantities, from the brief's own worked examples, on a path whose grounding case is green. The
  trigger-line rule is written to allow them, and its negative control asserts that it does.

### D220. The regression sweep, and what it says about the parts of the sweep that had no evidence

- **Full suite, `k=3`, after everything above: 13 of 13 green, 0 machine identifiers and 0 ungrounded
  figures in 45 turns, $1.83.** Every case at 3/3, including the two that ship red at higher k.
- The three cases that were carrying the risk of this pass, named in advance rather than after:
  `grounding-bill-total` **3/3** (quantities still parse out of *"bill banao: 2 kg sugar, 4 maggi,
  1 tata salt"* with every numeral gone from the quantity descriptions — D214);
  `f3-add-product-in-two-turns` **3/3** (the one-breath ask survived losing the Colgate specimen from
  `add_product`'s description, and `"HSN 3306, GST 18%"` still resolves with the slab list gone —
  D215); `grounding-unknown-product-slab` **3/3** (removing five percentages from context did not
  make the model reach for one).
- **The caveat D203 attached to an all-green k=3 table still applies and is repeated here rather than
  quietly dropped**: 45 turns at k=3 cannot see a 6% incidence about half the time, and the two
  higher-k runs in this pass found exactly that. *"13/13 green"* means "nothing left that k=3 can
  see", which is why the two grounding cases are recorded as red at the k that can see them.
- **Eval spend for the pass: $3.67** across five runs — 16 + 8 + 16 + 24 + 45 = 109 model turns.

---

## Harness/transport, sixth pass (2026-08-02) — the four open items before the third live run

Four small items, and the interesting thing about them is that two are fixes and two are a fix and a
deliberate non-fix. `1034` deterministic tests, `ruff check src/` clean, evals untouched.

### D226. A derived choice set renders whole or not at all — never a subset

- **Context.** `agent/choices.py::_group_in` kept every candidate label under `MAX_LABEL_CHARS` (48)
  and discarded the rest. On a two-way ambiguity that reached the right answer for the wrong reason —
  drop one label and one is left, and one is not a choice. On a **three**-way ambiguity with one long
  catalogue name it rendered **two buttons under prose listing three options**.
- **Decision.** Any label that fails takes the whole set with it: over-length, blank, a tab or a
  newline, or a duplicate of another label in the same set. `_all_or_nothing` replaces the filter.
  The `owner_choices` branch of `_walk` now *strips* rather than *filters*, so a blank authored entry
  reaches the same rule instead of being silently dropped one level earlier.
- **Why.** The prose above the keyboard is the model's and it lists what the tool found. Two buttons
  under three options is not a smaller choice, it is a choice with one of the things the owner was
  just asked about missing — and missing invisibly, because a complete-looking keyboard is exactly
  what stops him scrolling up. `envelope._clean_choices` reached this conclusion for authored sets
  ("a mangled button is worse than no button") and D182 explains why the tool layer could not apply
  it here: emitting candidates as `owner_choices` would make them an authored set when the whole
  point of an ambiguous lookup is that the tool did not choose, and would also make `choices.py` see
  two groups where there is one question, which its own rule turns into no buttons at all. The rule
  is right in both places; applying it to *derived* labels is the deriving layer's job.
- **Alternatives rejected.** *Truncate with an ellipsis* — a truncated label is unreadable on a phone
  and, worse, is replayed verbatim as the owner's words on a tap, so he would be made to say a
  half-name. *Raise the cap* — moves the boundary, does not remove it, and Telegram's own truncation
  is the real limit. *De-duplicate identical names* — that is the same partial set by another route,
  since two rows rendering identically are two distinct SKUs.
- **Consequences.** Still unreachable on the seeded catalogue (longest name 41 characters). The
  fallback when a set is dropped is the composer, which always works and is what the owner would use
  with the feature off. Also picked up the control-character check from `_clean_choices`, on the same
  reasoning: a product name is a row a shopkeeper typed, not author-controlled text, and a newline in
  a button label would put a multi-line message into his mouth on a tap.
- **Cost.** Two labels can no longer be shown when a third is unusable. That is the intended trade.

### D227. `/new` gets a visual boundary, and it is the only formatted message in the transport

- **Context.** F10, reported in round 1 and again in round 2: *"New chat. I have forgotten what we
  were talking about."* was an ordinary bubble sitting directly under the previous conversation's
  PDF, and nothing in the chat said everything above it was gone. This is the §6 recording's own
  moment — set a preference, `/new`, show it survived — so the reviewer is watching this exact frame.
- **Decision.** A short labelled rule in bold, `─── NEW CHAT ───`, over a `<blockquote>` opening with
  *"Everything above this line belongs to a conversation I have forgotten."* Sent with
  `parse_mode=HTML`, with a plain-text fallback carrying the same words if Telegram refuses it.
- **Why this shape.** Telegram's own unread-messages divider is exactly right and bots cannot emit
  one. A **full-width rule** of box characters wraps into a broken second line the moment the bubble
  is narrower than the rule — and the bubble's width is set by the longest line in it, which is
  prose, so on a phone the rule is always the thing that wraps. A short *labelled* rule reads as a
  divider at any width because it is a heading with a rule on it rather than a rule that has to span
  something. Bold and blockquote are the two decorations Telegram renders natively, and since every
  other bubble this bot sends is plain text (D-era `format.plain`), one formatted bubble is
  categorically unlike its surroundings — which is the property F10 was asking for.
- **Alternatives rejected.** *Pin the notice* — a bar across the top of the chat is the strongest
  boundary available and carries every cost the running-draft pin was rejected for in D172: it
  hijacks the chat-list preview, emits a service message, and survives the next `/new`. *Delete the
  messages above* — a shop's chat is its audit trail. *Reword only* — round 2's verdict on the round-1
  wording change was "not fixed", which is the evidence that wording is not the lever. *Emoji* — a
  single emoji renders large in Telegram, but mixing it with the sentence that has to be read kills
  the effect, and the register is wrong for a shop ledger.
- **Why `parse_mode` here does not reopen what `format.plain` prevents.** That rule is about
  **model-authored** text, where a stray `_` in a SKU code makes a formatted send fail. This is a
  module constant with no interpolation: it is either always valid or never. A test asserts the tags
  are the two that are used and that they balance, a second asserts it is the only `parse_mode=` in
  the transport, and a third asserts the two constants say the same words.
- **Consequences.** `/new` can now fail in a way it could not before — a 400 on the formatted send —
  which is why it falls back rather than raising. Silence at this moment would be the worst possible
  outcome, because the conversation *has already been cleared* by the time the notice is sent.

### D228. `/new` takes down a pinned draft

- **Context.** Round 2 observed the reset line sitting directly under a still-pinned *"Draft bill · 2
  lines · ₹6,118.00"*, and "it survives `/new`" was one of the six counts the pin was rejected on.
- **Decision.** `new()` calls `_unpin_draft` for the chat. No-op when the pin is off, which is the
  default.
- **Why.** It is the same class of thing as forgetting the choice tokens, which `/new` already did:
  transport bookkeeping over message ids, reading no content. And it is the one pin defect that
  directly contradicts D227 — a bar reading "Draft bill · ₹6,118.00" above a notice saying everything
  above this line is forgotten says the opposite of what the notice says.
- **Consequences.** The pin's rejection stands on the other five counts. This removes the one that
  would have undermined the boundary if anyone ever switched it on.

### D229. F7's dead air is closed; F7's ordering is deliberately left open

- **Context.** Round 2 measured *"Invoice INV/2026-27/00001 PDF attached, ₹465.00."* arriving **3.7 s
  before** the file, and *"Deck attached"* 1.5 s before the deck. Two bubbles, one thought.
- **What was fixed.** The reply is streamed out of `run_turn`, and the `_Activity` block has already
  closed by the time `_send_artifacts` runs — so during the upload there is no typing indicator, no
  progress note, and nothing at all. The chat looks *finished* while a file is in flight. An
  `upload_document` chat action is now sent immediately before each upload, which is Telegram's own
  affordance for this and renders *"sending a file…"* where "typing…" was. One per file, so a turn
  producing an invoice and a deck re-arms it.
- **What was deliberately not fixed, and why.** "Two bubbles, one thought" has two candidate fixes and
  both trade one confusion for another:
  - *Send the file first.* The gap does not shrink, it inverts — the prose now waits on the upload —
    and a bare PDF arriving before any explanation is its own kind of confusing.
  - *Let the caption carry the reply.* Genuinely one message, and it only applies when the turn made
    exactly one file and the reply fits Telegram's 1024-character caption limit. So the shape of an
    answer would depend on its length, which is the kind of inconsistency a shopkeeper notices
    without being able to name, and it would drop or have to merge the tool-authored caption.
- **Why leaving it open is the decision rather than the absence of one.** Documents now carry
  captions (the C1/B1 fix), so the file can state its own invoice number and total — which changes
  the answer and means the round-2 measurement no longer describes the current behaviour. A guess
  here would make F7 *look* fixed in the next report, and a finding that looks fixed stops being
  looked at. The UX critic runs next and can watch both orderings on a phone. The reasoning is
  written into `_send_artifacts`'s docstring so it is found by whoever changes that function.

### D230. The HARNESS.md claim that the MCP path does no schema validation was corrected in place

- **Context.** `docs/HARNESS.md` said *"the in-process MCP path does no JSON-Schema validation, so a
  model that guessed the argument name would…"*. Since `kirana.tools.validate` shipped, `dispatch`
  enforces `enum`, integer `minimum` and `additionalProperties`. The tools architect corrected the
  identical sentence in `TOOLS.md` and in `idempotency.py` and left this one because the file is
  harness-owned.
- **Decision.** Past tense for the historical hole (*"at the time nothing on the in-process MCP path
  checked a schema at all"*), plus a new paragraph stating what is true now — including the part that
  reads as a contradiction unless it is said out loud: `dispatch` pops `idempotency_key` **before**
  the schema check, so the specific guard fires first and the model is told that replay protection
  belongs to the transport rather than "you passed an unknown field".
- **Why the surrounding section was re-read rather than the sentence patched.** Both adversarial
  audits found their most serious issue in documentation that claimed something the code did not do.
  A one-sentence patch would have left the section describing two guards as one, and the second guard
  making the first look redundant — which is how the next reader deletes it.

### D231. Observability is two layers, because the CLI's telemetry stops at the model loop

- **Context.** Three live UX rounds were diagnosed from screenshots and a human's stopwatch, and
  twice the critic reported a stalled bot when what it had actually measured was Telegram Web's
  message-list virtualisation. It caught itself only by cross-checking the server log.
- **The decisive fact.** The Agent SDK emits **no telemetry of its own** — the `claude` CLI it spawns
  does, configured entirely by environment variables passed through `ClaudeAgentOptions.env`
  (https://code.claude.com/docs/en/agent-sdk/observability). But the CLI knows nothing about
  Telegram, and Telegram is where every defect of the last two rounds lived.
- **Decision.** Layer 1 is ours: one JSON object per turn, written at the *transport* boundary so it
  spans the model loop and everything that happens to the chat afterwards. Layer 2 is the CLI's OTel,
  reached by environment plumbing only.
- **Rejected: one layer.** Only the CLI's spans — cheaper, and blind to a progress note left standing,
  an uncaptioned PDF, a keyboard on the harness's own apology and a tap that left no transcript trace.
  Only our log — no per-LLM-request breakdown, and re-implementing one would be re-implementing the
  loop the SDK was chosen for.

### D232. No `structlog`, and no OTel SDK either — the log is `json` and stdlib `logging`

- **Decision.** One JSON object per turn appended to a JSONL file. `json.dumps`, a `threading.Lock`,
  and the `logging` already in use.
- **Why.** A dependency in a take-home has to earn itself, and this one does not: the whole writer is
  forty lines, and the thing that makes the log useful is *which fields it has*, which no library
  supplies. Same reasoning refuses an OTel SDK for layer 2 — the CLI is already an exporter, and
  adding a second one in Python would export the wrapper rather than the agent.

### D233. The record is created by the transport, not by the runtime

- **Context.** A turn's facts are split. Claim, tools, model time and cost are the runtime's; sends,
  the progress note, the upload, the keyboard and the silence repair are the transport's — and the
  last four all happen *after* `run_turn` has returned.
- **Decision.** `AgentRuntime.recorder()` mints a record; the Telegram handler and the console session
  each open one, pass it into `run_turn`, and emit it in a `finally`. `run_turn` emits it itself only
  when nobody handed one in, so there is exactly one `emit` per turn on every path, and `emit` is
  idempotent besides.
- **Rejected: two records per turn**, one from each layer, joined on `turn_key` at read time. It makes
  every question in the report a join, and the two halves disagree the moment one of them is missing.

### D234. `console` as an OTel exporter is overridden in code, not warned about in a comment

- **Context.** The console exporter writes telemetry to stdout. Stdout is the SDK's message channel,
  so it corrupts the transport rather than merely adding noise.
- **The part that decides the implementation.** The SDK merges `options.env` **on top of** the
  inherited environment. A variable exported in the operator's shell therefore already reaches the
  CLI, so *declining to set it* changes nothing. The only thing that works is writing `none` — the
  OpenTelemetry-standard "no exporter" value — into the dict that is merged on top.
- **Decision.** `telemetry_env()` replaces any of the three exporter variables whose value is
  `console` and logs at ERROR. A test asserts the string cannot appear in the returned environment.
- **Rejected: raise at startup.** A typo in an env var would then take the bot down, and a bot that is
  down when BigMantra tests it fails the deliverable regardless of how principled the refusal was.

### D235. Message text is opt-in and defaults off, on both layers

- **Decision.** A default record carries codes, counts, durations and booleans — no owner message, no
  model reply, no button label, no artifact caption. `KIRANA_TURNLOG_TEXT=1` adds the owner's message
  and the reply. `OTEL_LOG_USER_PROMPTS` / `OTEL_LOG_TOOL_DETAILS` pass through but are never set by
  us.
- **Why the same line as the CLI's.** Structure diagnoses every defect the three live rounds produced;
  prose is the shop's business data, and a log of it on disk is a decision somebody should have to
  make deliberately.
- **Detail that matters.** What is recorded under the flag is what the owner *typed*, not the composed
  prompt — the prompt has his whole preference block prepended, so logging it would make the flag far
  more revealing than its name says.

### D236. The turn log carries no rupee figure, and the artifact caption is a boolean

- **Decision.** Nothing in `turnlog.py` adds, rounds or formats money. `chat.artifacts[].caption` is
  `true`/`false` rather than the caption string, even though the caption is already a join of display
  strings the tool layer authored.
- **Why.** The diagnostic is *whether a file arrived with a caption* — that was the bare-filename
  defect and half of F7 — and the string itself would drag `₹465.00` into a file that must never be a
  second source of truth for a total. A test asserts a default-mode record contains no `₹` anywhere,
  run over a turn whose reply was full of them.

### D237. `total_cost_usd` and `duration_api_ms` are per **session**; the report sums cost by session

- **Context.** Measured on five real console turns, 2026-08-02. Within one session
  `total_cost_usd` went 0.1626 → 0.1828 → 0.2092 for turns that cost about two cents each, and
  `duration_api_ms` went 21 834 → 25 949 → 32 277 on turns lasting 22.0 s, 4.8 s and 6.7 s. Both reset
  when `/new` started a new session. `duration_ms` and `usage` *are* per turn.
- **Decision.** Those two go in a `session` block under `cost_usd` and `api_cumulative_ms`, out of the
  `ms` block a reader is entitled to assume is about this turn. `api_cumulative_ms` is dropped from
  the report's latency table entirely. Total cost is the **maximum per session id, summed across
  sessions**.
- **What it cost to find.** The first implementation added the cost column up, which over-reported a
  five-turn run by roughly 3×. It looked completely plausible. This is the exact failure the "verify
  against reality, not against itself" instruction exists for.
- **Knock-on.** The console's per-turn line and the runtime's INFO log were both printing the session
  total as if it were the turn's. Both now say `session`.
- **Not derived.** A per-turn cost could be had by subtracting consecutive records, and it is
  deliberately *not* computed in the record: that would be arithmetic on money inside the log (D236).
  The report does the only sum anybody needs.

### D238. Tool calls are correlated in the conversation layer, by `tool_use_id`

- **Decision.** `SdkConversation.send` pairs each `ToolUseBlock` with the `ToolResultBlock` carrying
  its `tool_use_id`, producing a `ToolCall` with `started_ms`, `duration_ms`, `ok` and the refusal
  `code`. `TurnOutcome.tool_calls` (names only) stays, because a dozen call sites read it.
- **Rejected: patch `registry.dispatch`,** which is what the eval suite's recorder does. It sees the
  tool's own execution and not the model's view of it, it cannot attribute calls across concurrent
  chats, and it reaches into `src/kirana/tools/` from the harness.
- **Honest about what is measured.** The duration includes the CLI's IPC. That is deliberately the
  outer number — what a slow turn costs the owner includes the pipe — and it is documented as such.
- **Two null states are kept distinct.** `ms: null` means the call never returned (the turn was cut
  off while it was running); `ok: null` means the result was not a tool envelope at all, i.e. the tool
  raised rather than refused.

### D239. The call list is handed to the recorder by reference, before the first call

- **Context.** A turn that times out or is cancelled never produces a `TurnOutcome`, and that turn is
  the most interesting one in the file.
- **Decision.** `recorder.attach_calls(outcome.calls)` takes a reference to the live list at the top
  of `send`, so a record written after a cancellation still carries every call that had happened.
- **Rejected: a callback per call.** More machinery, and the recorder would then need its own
  bookkeeping to close a call out — duplicating the correlation that already exists one layer down.

### D240. Send timing is recorded inside the sink, at the moment the send returns

- **Decision.** `TelegramSink.on_text` and `ConsoleSink.on_text` tell the recorder. Not
  `_MutableSink`, which is one layer up and knows only that text was *offered*.
- **Why.** Those differ by an API round trip, and the round trip is on the owner's side of the wait.
  It also means a send Telegram refused is counted as a failure rather than as a message, which is
  what makes `outcome.silent` mean something.
- **Consequence worth stating.** The console sink had to be wired too. Without it every console turn
  would have been written down as having said nothing, and the console is how the log is verified
  before a live round — a verification instrument that lies about silence would be worse than none.

### D241. `outcome.silent` is a first-class field

- **Decision.** `silent` = the turn ran the model and zero messages were delivered. A deduped turn is
  not silent; it is deliberately quiet, and the report separates the two.
- **Why it is worth a field rather than a query.** It is the exact state the UX critic could not
  distinguish from Telegram Web hiding a bubble. Making it a boolean in the file means round 3 can be
  argued with `grep` instead of with a screenshot.

### D242. Offered-versus-tapped is joined on ids, and a dead tap gets its own record

- **Context.** A tap is its own Telegram update and its own turn, sometimes minutes after the turn
  that offered the choice. Counting "does the owner reach for a button" needs the two joined.
- **Decision.** `_ChoiceEntry` carries the offering `turn_key` and the button's index; the tap's
  record carries them back as `chat.tap.from_turn` and `chat.tap.index`. The label itself is not
  recorded — only its length — because two labels interpolate a customer's name.
- **And.** A tap on a token that no longer resolves (stale, or one `/new` threw away) writes a record
  of its own even though it starts no turn. Without it, a button the owner *did* reach for looks in
  the file exactly like one he ignored, and the report's offered-versus-tapped line would flatter.

### D243. A no-op recorder object, not a flag checked at forty call sites

- **Decision.** `TurnLog.recorder()` returns a shared `NULL_RECORDER` when logging is off. Its methods
  are empty. Everything downstream calls the same methods unconditionally.
- **Why.** The call sites are spread across the runtime, the conversation, two sinks and six transport
  methods. One forgotten `if self._log:` there would be an `AttributeError` in the middle of a
  shopkeeper's bill, and *only* on the path where logging is off — which is production. A test
  asserts by name that the no-op answers every `note_*` the real recorder has.

### D244. An unwritable log disables itself after saying so once

- **Decision.** The first `OSError` on write is logged with a traceback and sets a `_broken` flag; no
  further writes are attempted for the life of the process.
- **Why not retry.** A full disk or a read-only volume does not heal within a turn, and the
  alternative is every turn paying for a failed write and forty identical tracebacks burying whatever
  the operator was actually reading. Tested by pointing `KIRANA_TURNLOG` at a directory and asserting
  both that the turns still answer and that the complaint appears exactly once.

### D245. The console's turn key gained a run id, after the log found a real collision

- **Context.** Found while verifying the turn log against a copy of the live database, which is
  exactly what an instrument is for. The console's key was `console:<chat_id>:<n>` with `n` restarting
  at 1 in every process, so a second console session against the same database matched
  `console:console:1` in `transport_updates` and dropped the owner's opening sentence as a
  redelivery — answered with nothing but a `[dedupe]` line on stderr.
- **Decision.** `console:<chat_id>:<run>:<n>`, where `<run>` is eight random hex per `ConsoleSession`.
  A *deliberate* replay is unaffected, because that path passes the key in explicitly.
- **Scope.** Console only. Telegram keys are `tg:<chat_id>:<update_id>` and were never affected —
  which is why three live rounds never saw it.

---

## Round 3 of the live Telegram review (`session-logs/UX_FINDINGS_R3_2026-08-02.md`)

The first round measured inside the process rather than off Telegram Web, so for the first time the
instrument disagreed with the eyes and could be checked. Two of the decisions below are corrections
to the instrument itself; one is a correction to a number the report proposed.

### D246. `progress_after_s` 5 s → 11 s, re-derived rather than taken from the report

- **Context.** The note flashed. Configured for 5 s, it landed at a measured p50 of 6.64 s, and on 9
  of the 21 turns it appeared it was on screen under 2 s — 7 of those under 1 s, minimum 0.5 s.
- **The report proposed 9,** with a table costed **with the +1.64 s clock drift still applied** —
  i.e. describing a note that fires at 10.6 s. D247 removes that drift.
- **Decision: 11.** Re-derived from `data/turns-r3.jsonl`'s own 37 first-send times with the clock
  fixed, so the note fires when it is asked to:

  | threshold | fires | median on screen | under 2 s | shortest |
  |---|---|---|---|---|
  | 5 s | 31/37 | 2.8 s | 10 | 0.5 s |
  | 9 s | 11/37 | 6.0 s | 4 | 0.5 s |
  | 10 s | 8/37 | 7.8 s | 2 | 0.5 s |
  | **11 s** | **7/37** | **8.7 s** | **1** | **0.6 s** |
  | 12 s | 6/37 | 7.9 s | 0 | 3.0 s |

  11 reproduces the behaviour the report recommended (7 of 37, 8.7 s median). Setting 9 would land on
  the row it rejected. The arithmetic was cross-checked by re-applying the drift and reproducing the
  report's own table to within one turn, so the difference is the drift and nothing else.
- **Not 12,** even though it is the only row with no sub-2-second appearance: the sub-2-second minimum
  is a sampling artefact of a fixed threshold — some turn always lands just past it — and 12 was the
  value D129 rejected for firing on almost nothing.
- **Cost, stated.** A turn landing at 10 s now shows nothing but the typing indicator. That indicator
  has not lapsed once across three live rounds and 75+ turns.
- **Also.** `KIRANA_PROGRESS_AFTER_S` is read with `float()` now, not `int()`. It was a threshold in
  seconds parsed as an integer, so `10.5` in a `.env` silently fell back to the default.

### D247. The activity loop reads a wall clock, and stops promising after the turn has spoken

- **Context.** `_Activity._run` did `elapsed += tick` per iteration and never read a clock. Every
  awaited `send_chat_action`, and the note's own send, is time the counter did not count. Measured
  drift **+1.64 s** at the 5 s default; it scales with the threshold, so it could not be absorbed by
  choosing a smaller number.
- **Decision.** `time.monotonic() - started`, compared every iteration. The typing indicator is
  stamped from the same clock, after its await returns, which makes it fire slightly *more* often in
  wall-clock terms than the counter did — the safe direction, since Telegram's decay is ~5 s.
- **And a second shape of the same defect.** Text is buffered and released as one send just before
  `_Activity` exits, and a turn can keep working after its last sentence, so the ticker could post the
  note **under an answer already on screen**. `TelegramSink` now calls `activity.note_spoke()` after a
  successful send and a note that has not yet appeared never does. A note already up is left alone
  and deleted on exit as usual — yanking it early is a second edit for no gain.
- **Rejected: a minimum visible time.** Holding the reply until the note had been up for a second
  would trade a cosmetic defect for real latency, on the owner's side of the wait.

### D248. `chat.progress_note.visible_ms`, because the round computed it by hand 21 times

- **Context.** The report's own words: one field, and the blocking defect "would have been a line in
  the scorecard rather than an afternoon". `first_send − progress` was reconstructed per turn.
- **Decision.** `_Activity` records the moment the note's first send *returned* and the moment its
  delete *returned*, and reports the difference. The report prints it as a latency row with a count
  of appearances under 2 s.
- **Measured to the delete, not to the reply.** The note is still a bubble until Telegram takes it
  away. A note the API refused to delete has no end and reports `null` rather than a flattering
  number — it is counted by `progress note left standing` instead.

### D249. `chat.bubbles`, and which message the keyboard landed on

- **`bubbles`** = pieces of prose Telegram took, plus files that landed. "One thought, two bubbles"
  (F7) was counted off a screenshot in all three rounds and the record never stated it. The report
  falls back to `sent + files` for version-1 records rather than printing 0 for a whole file.
- **`choices.message_id` and `choices.on_chunk`.** `_offer_choices` attaches the keyboard to
  `sink.last_message_id` — the *last* chunk of a reply — while the question is in the first. It has
  never happened (longest reply 2,809 chars against a 3,900 limit) and there was no way to say so
  from the file. `on_chunk > 1` is the defect happening; the report prints a flagged row for it.

### D250. `/new` un-draws the keyboards it forgets

- **Context.** `forget_chat` drops the tokens, so a tap after `/new` is refused politely. But
  Telegram's rendering is not in this process: a live-looking button sat directly above a rule saying
  everything above it was forgotten.
- **Decision.** `forget_chat` returns the message ids the dropped tokens were drawn on — ids only,
  deduplicated, oldest first — and `new()` edits each one's markup away. The registry still makes no
  network call; that stays in the transport.
- **Best effort.** A message Telegram will not let us edit leaves a dead button, which is exactly the
  state it was in before, and `/new` still says its piece.

### D251. The reply-quote is carried by the transport and framed by the runtime

- **Context.** `KiranaBot.message` read `message.text or message.caption` and nothing else, so the
  brief's own `drop the butter, make it 6 Maggi` gesture — attaching it to the bill message on a
  phone — was invisible to the model for three live rounds.
- **The line, stated plainly.** The transport **carries** the quoted text and never **reads** it. No
  branching on content, no matching against a bill or a product, no decision taken from it. The only
  operation performed on the string is `[:MAX_QUOTE_CHARS]`, which is a length cap and not a reading.
  A source-inspection test asserts `KiranaBot.message` contains no comparison, split or regex over it,
  alongside the existing module-wide router check.
- **Framed in `AgentRuntime._compose`,** beside the preference block, because prompt composition is
  one job in one place and the transport's job is transport.
- **Its own element, `<replying_to>`,** not `<store_context>`: a quoted bill is a copy of something
  the bot said, possibly several turns and one mutation ago, and putting it under `source="database"`
  would launder it exactly as D-M2 laundered agent notes. The caveat says what the *gesture* means and
  nothing about what to do about it — "amend the draft it refers to" would be a business rule in the
  prompt wearing a transport hat.
- **Absent when there is no quote,** so the composed prompt is byte-identical on the turns without
  one, which is almost all of them. That is a prompt-cache decision as much as a cleanliness one.
- **Cap: 600 characters.** About eight lines of a bill on a phone. Uncapped, replying to the model's
  own longest output would put it straight back into context.

### D252. `/new` pre-warms the client it just closed — and the connect is behind a lock

- **Context.** `reset_chat` closes the chat runtime, so the next message re-spawns the CLI. The third
  round measured the post-`/new` turn at **21.5 s with 29 ms of tool time**, and it is the §6
  recording's climax.
- **Decision.** `new()` fires `AgentRuntime.prewarm` as a background task, **after** the notice has
  gone out and awaited by nothing.
- **What it actually buys, measured.** `ClaudeSDKClient.connect()` alone: **2.17 s cold, 1.04 s and
  1.04 s warm**, three runs, no query sent. Not the 11.4 s the round attributed to the first turn —
  that was `cache_creation` 8,216, the model priming a fresh context on the first *query*, which no
  connect can do in advance without sending a prompt into a session the owner has not spoken into.
  The claim in the docs is the measured one.
- **The regression it could have caused, and the fix.** Both the pre-warm and the owner's first
  message reach `SdkConversation._ensure_client`, which was a bare `if self._client is None`. Two
  coroutines both find `None`, both spawn a `claude` subprocess, and one is orphaned still running.
  `_ensure_client` now double-checks under `_client_lock`; `close()` takes the same lock, so a second
  `/new` landing on a connect in flight waits for it and then tears it down rather than returning
  early and leaking the process. Both races have tests, driven against the real `SdkConversation`
  rather than the scripted double, because the lock being tested is production's.
- **What it can still cost.** An idle CLI for a chat where the owner typed `/new` and walked away —
  the same cost a chat he had talked to would have had.

### D253. `outcome.silent` is redefined, and the record version goes to 2

- **Context.** The field the whole log exists for read falsely for an entire round. It was
  `ran and sent_ok == 0` — which is not "the owner got nothing" but "no prose left the sink". A tap on
  a dead button is answered with a full sentence sent from the *transport*, not through the sink, and
  the dead-tap record was emitted before that send and never told about it. The scorecard printed
  `turns that ended silent 2 <- every one of these is a defect` for two turns that each showed the
  owner something: one a sentence, one a toast.
- **Decision.** `silent` = the turn ran and the chat shows nothing for it: no bubble, no file, no
  toast. `RECORD_VERSION` → 2, since the field changed meaning and averaging over both definitions is
  the failure the version field exists to prevent.
- **Version 1 is still read.** Refusing it would make the run that produced the fix unreadable by the
  tool the fix is in. The report reads it, prints how many records are affected and what the older
  definition meant — and says it cannot recompute the number, because in a v1 record the send that
  would prove otherwise was never written down.

### D254. The dead-tap record is emitted after the reply, not before it

- **Decision.** `_log_dead_tap` (synchronous, emit-then-return, with the send at the call site) became
  `_dead_tap` (async, sends the `STALE_BUTTON` line itself, records the send, then emits).
- **Why it is a decision and not a tidy-up.** The old shape made the ordering defect *structural*:
  any sentence the transport sends outside the sink is invisible to the record unless the record is
  still open when it goes. The rule is now that the recorder closes last on every path.
- **And the toast is recorded too**, by kind (`choice`, `already_tapped`) and never by its words. A
  Telegram callback answer is feedback about a tap rather than a turn, so it is not a bubble — but it
  is emphatically not nothing, and treating it as nothing is half of what made D253's number wrong.

### D255. A refused claim carries its entry, so a double tap is joinable

- **Context.** `_ChoiceRegistry.claim` returned `_Claim(None, "already_used")` with no entry, so a
  second tap recorded `{"from_turn": null, "index": null}` and could not be reconciled against the
  turn that offered the keyboard — the one case where reconciling is worth doing.
- **Decision.** The entry travels with the refusal. It carries no *sentence*, so `__bool__` still
  reads `False` and every refusal path behaves identically; it carries the offering turn key, the
  index, and enough to record the label's length exactly as a live tap does.

### D256. The tap echo names the speaker, in words rather than in formatting

- **Context.** `→ <label>` is mechanically right and attributionally wrong: it lands inside the bot's
  own grey bubble, in the bot's typeface, above the bot's timestamp, so the transcript reads as the
  bot answering itself. A shop's chat is its audit trail.
- **Decision.** `CHOSEN_PREFIX = "You chose: "`, plain text.
- **Rejected: `<blockquote>` with `parse_mode=HTML`.** It renders a coloured bar and would make the
  echo categorically unlike the prose above it — the same trick the `/new` notice uses, and that
  notice proves the mechanism is safe. The difference is that the notice is a module constant with no
  interpolation, while this edit re-sends **the whole message**, model-authored prose included.
  Turning a parse mode on for that string is what `kirana.telegram.format` exists to prevent: a stray
  `&` or `<` in a reply becomes an unsendable message. `html.escape` would make it safe and would have
  to stay correct on both the label and the prose, on a path that runs *after* the reply already
  looked right — in exchange for a coloured bar. The words do the attribution instead.

### D257. `L1` — `"Stock: 0 g"` for a kg-sold item is not a harness string

- **Traced rather than assumed.** It comes from `kirana.units.format_base`, which falls through to the
  small unit whenever `qty_base < 1000` — including zero — and reaches the chat as model prose built
  from a tool field. Nothing in `src/kirana/agent/` or `src/kirana/telegram/` composes it.
- **Left where it belongs.** Recorded here so the next session does not re-diagnose it.

### D261. A near miss is matched by a per-word **edit budget**, never a similarity score

- **Context.** Live round 3, H3. *"2 parle-g aur 1 lifeboy sabun"* — `parle-g` matched, `lifeboy` did
  not, and the owner had to retype `Lifebuoy Total 10 Soap 125g` in full. Every tier in the matcher is
  an equality or a `LIKE`, and one transposed letter defeats all five. The refusal itself was right —
  it invented nothing and offered to add the item — so the fix had to reach the product *without*
  weakening the never-invent rule.
- **Alternatives.** (a) Rank the catalogue by trigram/Jaro similarity and accept anything over a
  threshold. (b) SQLite FTS5 with a spellfix table. (c) A per-word edit budget with hard exclusions,
  returning every product at the cheapest cost. (d) Nothing — accept the round trip.
- **Why (c).** (a) has to be tuned against one catalogue, drifts every time the shop adds a SKU, and
  is tuned on the average case while all the damage is in the tail: two SKUs one letter apart, where
  a ranker's answer is *"the better one"* — exactly the tie-break `lookup` refuses to make. (b) is a
  build-time dependency and an index to keep in sync for a fifteen-row catalogue. (d) was the status
  quo and costs a full round trip for one letter.
- **The budget, and what each clause is protecting.** A token containing a digit must match exactly
  (`70g`/`10g`, `1kg`/`5kg` are one edit apart and are different products). A token under four letters
  must match exactly (`til` sesame / `tel` oil — one edit apart in this shop's own language). Four to
  seven letters may spend one edit, eight or more two, with an adjacent transposition costing one
  (OSA rather than plain Levenshtein: `sugra` → `sugar` is the commonest phone typo and Levenshtein
  charges two for it). Every word the owner typed must land somewhere — `lifeboy shampoo` is not the
  soap. More than four products tying is not a typo, it is a bad search, and returns nothing.
- **Added after measuring, not before.** The first letter of a word has to survive the edit. `aata`
  is one edit from `atta` and one edit from `tata`, so a perfectly ordinary way of typing "atta"
  offered Tata Salt as a third candidate — arithmetically a real tie, conversationally absurd. The
  cost is that a typo *in* the first letter falls back to the honest "not in the catalogue" refusal,
  which is where it was before this tier existed.
- **What it deliberately does not fix.** A transliteration variant more than one edit out — `masuri`
  for `masoori` is two — stays a miss. That is the alias table's job: the shop teaches the word once,
  in the database, and every exact tier above this one matches it from then on. Widening the budget
  to catch it would widen the false-positive surface for every product in the shop.
- **The safety property, stated as a rule.** *A near miss is never a match.* `resolution` is
  `near_match` even when exactly one row comes back, so the model must put the catalogue name to the
  owner before anything is billed, received or priced. A wrong guess costs one sentence; a silent
  fuzzy pick costs a wrong bill that looks exactly like a right one.
- **What the module cannot see.** `kirana.tools.fuzzy` takes tokens and no connection. It cannot know
  which candidate has stock, margin or recent sales — the three facts that would make a tie look
  breakable. That is deliberate, and it is the same argument as D102.

### D262. A lookup settled by a standing default is `default_applies`, not `ambiguous`

- **Context.** Round 3, M1/P19. `add atta` produced *"Using your default — atta means Aashirvaad Whole
  Wheat Atta 5kg.\n\nHow many packets you want on the bill?"* with two buttons labelled with the two
  products. The prose asked a quantity: tapping the first was a redundant round trip, tapping the
  second silently reversed a decision the sentence had just announced.
- **Verified before acting.** `candidate_block` set `resolution: "ambiguous"` whenever more than one
  row matched, attaching `preference_hint` beside it; `ChoiceTracker._walk` keys a candidate set off
  `resolution == "ambiguous"` and clears it only when a later envelope quotes one of the candidates'
  `sku_code`s. The model resolved the ambiguity in prose and then asked a question instead of calling
  a tool, so nothing consumed the set and it survived. The critic's reading was right.
- **Why not fix it in the transport.** Any rule of the form "drop the buttons if the reply already
  named one of them" is the transport reading the model's prose, which is where the automatic-fail
  line is. The tool is the only component that knows the difference between *unresolved* and
  *decided-with-an-alternative*, because it is the component that read the preference.
- **Decision.** When a `default_brand_*` preference points at one of the candidates, the block is
  `default_applies`: `preference_hint` names the SKU, **all** candidates stay on the result, the
  `_note` says to act and say which one was used, and `ambiguous_count` no longer counts it. The
  transport needed no change — it stopped seeing an ambiguity because there was no longer one.
- **What did not change.** The tool still does not choose. It reports a choice the owner made and
  recorded, keeps the alternative one word away, and is told to say so out loud. D102's rule stands.

### D263. The seed ships **no** `default_brand_atta`

- **Found while fixing D262.** With the seeded default in place, a freshly built shop answers `add
  atta` with *"using your default"* — so the brief's own worked example of ambiguity, the one CLAUDE.md
  says to test for, was unreachable out of the box. Two of this project's own tests asserted the
  ambiguous path only because they set the preference to the *other* SKU first.
- **Decision.** Remove the row. `add atta` on a fresh shop asks which one, quoting both prices and
  both slabs; *"default atta = Aashirvaad 5kg"* writes it, and every lookup after that — including
  after `/new` and after a restart — comes back `default_applies`.
- **It also fixes the memory demo.** A default that was always there demonstrates nothing: nobody saw
  it set, so nobody can see it survive. Both behaviours are now reachable in one sitting, in the order
  that shows what changed.
- **Cost, stated.** The recording script changes: `add atta` now asks. That is the point.

### D264. A near-miss **customer** is offered, never applied

- **Context.** The same tier would resolve `Ramash` to `Ramesh`. For products that is a candidate the
  owner confirms; for customers it would be money moving onto somebody else's page.
- **Decision.** `near_customers` feeds `did_you_mean` on the unknown-customer refusal and nothing
  else. `_resolve` still refuses. Where there is exactly one near match the closed set becomes
  *"It's Ramesh Kumar"* / *"Open a page for Ramash Kumar"* — the existing page first, because the
  cheap-looking option must not be the irreversible one.
- **What it prevents.** The old set offered *"Open a page for Ramash"* against a fresh typo, so one
  transposed letter and two taps produced a second khata page for the same man with his balance split
  across both. There is no undo for that at a counter.
- **Also.** The billing-side and khata-side refusals now come from one builder
  (`lookup.unknown_customer_refusal`). They had drifted: one filled `did_you_mean` from a substring
  search, the other shipped it permanently empty.

### D265. `add_product` asks before creating a near-duplicate SKU

- **The flip side of H3.** The turn that missed `lifeboy` also offered *"ya naya item add karna hai?"*.
  A yes there would have put `Lifeboy Total 10 Soap 125g` in the catalogue beside
  `Lifebuoy Total 10 Soap 125g`, permanently, and from that moment half the product's stock is
  invisible to every count, every reorder list and every margin figure — with nothing on any screen
  looking wrong. The exact-name duplicate check cannot see it.
- **Alternatives.** (a) Refuse. (b) Add it and warn in the reply. (c) The confirmation handshake.
- **Why (c).** (a) is wrong on the facts: `Sona Masoori` and `Sona Masuri` can both be real, and it is
  not this code's business which. (b) is a rule enforced by a sentence, which is the thing this
  project does not do. (c) puts the existing name in front of the one person who knows, ends the turn,
  and takes a single-use token afterwards.
- **Why it is a one-way door despite being an editable row.** The test is not "can this be deleted"
  but "would anyone find out". Nothing surfaces a split SKU.
- **False alarms.** The pack size protects the common case by itself: a digit-bearing word never
  fuzzes, so `Amul Butter 500g` beside `Amul Butter 100g` is never challenged.

### D266. Zero renders in the unit the product is **sold** in

- **Context.** Round 3, L1, and D257 traced it here. `"Sold by: kg … Reorder level: 20 kg … Stock: 0 g"`
  on one catalogue line. `format_base` picks its scale from the magnitude, and zero has no magnitude,
  so it falls to grams and contradicts the two figures beside it.
- **Decision.** In `say_qty`, a loose product at exactly zero renders in its `price_basis_base_qty`
  unit — `0 kg`. Zero is the one quantity whose unit has to be asked for rather than derived, and the
  shop already records the answer.
- **Narrow on purpose.** 500 g of sugar still reads `500 g`. The unit *word* is read back off
  `format_base` rather than written out again, so this branch cannot drift from the scale the rest of
  the system renders with — the same objection as D156.

### D267. The language preference reads as an instruction, not a description

- **Context.** Round 3, L2. The read-back said *"Replies English mein aate hain."* — in Hinglish. The
  one line in that answer that the message containing it disproved.
- **Diagnosis.** `_says` rendered `language` as *"Replies come back in English."* — a statement about
  behaviour, with nothing in it to obey — while every other setting rendered as a standing instruction
  (*"Payments are taken as UPI unless you say otherwise"*). It is injected into the per-turn context
  block as a standing instruction, and the model transcribed it and went on mirroring the owner's
  Hinglish. Three rounds of that.
- **Decision.** *"Reply in English — switch only if you ask for something else."* Addressed to him, so
  it works as a read-back; imperative, so there is something to follow.
- **Stated honestly: this is not a guard and cannot be one.** A reply language is not a figure and no
  transaction can hold it. If the model ignores the line the books are still right and the sentence is
  still wrong. What changed is that there is now something to ignore.
- **Detail worth keeping.** The word "language" is deliberately absent from the sentence: a setting's
  own key must never appear in the sentence that reads it out, and here the key is an ordinary English
  word. The surface test caught it.

### D268. NULL `credit_limit_paise` means **no ceiling**, and `set_credit_limit` closes the gap it left

- **Context.** Round 3, L5. ₹6,298 went onto a khata page with no challenge, because the limit was
  NULL. Working as built, and worth deciding out loud rather than leaving as an accident.
- **Alternatives.** (a) NULL refuses. (b) NULL means a default ceiling. (c) NULL means no ceiling.
- **Why (c).** (a) locks the credit book of a shop that has never typed a number, which is every shop
  on day one. (b) puts a rupee figure *this code chose* in front of the owner as a confirmation
  prompt — it would be the only business rule in the system nobody in the shop agreed to.
- **What was actually missing, and neither part is a guard.** First, no tool could set a limit on a
  page that already existed: `create_customer` took one and nothing else did, and every page is opened
  mid-sale when nobody is thinking about limits. A guard the owner cannot reach is not one he
  declined. `set_credit_limit` now exists, takes `0` to remove a limit, and refuses a ceiling below the
  current balance with both figures. Second, `finalize_bill` reported the new balance and said nothing
  about the ceiling it had not checked; its `khata` block now carries `credit_limit`, `headroom` and a
  sentence for each case, so the reply can be transparent about it without the model inferring
  anything.

### D269. Round-3 guidance went into tool descriptions and results — and `read_skill` was called zero times

- **Measured, not assumed.** `data/turns-r3.jsonl`: 39 turns, 46 tool calls, 20 distinct tools, **zero**
  `read_skill` calls — including the multi-turn bill, the mid-sentence reversal, the credit sale and
  the deck, which are the four scenarios the playbooks were written for.
- **Both conclusions.** The design assumption held: these files enforce nothing, and 37 model turns
  with none of them read is that claim tested rather than asserted. And it settles where new guidance
  goes: D157 said a rule read *once* loses to text re-read every turn; round 3 sharpens it to a rule
  read *never*. The two surfaces this layer owns that are genuinely re-read every turn are each tool's
  **description** (sent with the schema on every request) and each tool **result** (read in the turn
  the sentence is written). The five resolutions went into `find_products`' description; *"say what the
  document is for"* went into a `_note` on the document envelopes; the closed-day refusal now says not
  to offer what it just refused.
- **P22, answered by looking.** The guidance behind round 2's *"Same as abhi bataya:"* exists **nowhere
  in this repository** — not in a playbook, not in the prompt, not in a tool. Round 2's behaviour was
  the model's own and round 3 is the same model without it. It also cannot be fixed from this layer:
  the repeated turn (`aaj ka GST kitna collect hua?`, asked twice) ran **no tools at all** the second
  time. There is no result to annotate and no description to extend; the only text in view was the
  system prompt. Handed to the harness with the evidence rather than written where it would not be
  read.
- **Rejected: a repeat-detection field on read-only results.** A per-chat cache keyed by
  `(tool, arguments)` returning *"you answered this 40 s ago"* is buildable and would have fired on
  nothing, for the reason above.
- **Kept.** The playbooks stay. They are the composition story, they are how a reviewer reads the
  skill boundaries, and nothing load-bearing lives only in them — which is now a measurement rather
  than an intention.

### D270. A refusal that closes a door says what is still standing

- **Context.** Round 3, L3. The DAY_CLOSED chain ended *"Kal jab din khulega, tabhi finalize hoga.
  Abhi karoon?"* — only tomorrow, then shall I do it now.
- **Diagnosis.** The refusal's `next_steps` said the day was closed and stopped. A turn that ends with
  a closed door and nothing else reads abrupt, so the model manufactured an offer that contradicted
  the sentence in front of it.
- **Decision.** The DAY_CLOSED entry in `common._DB_RULES` now also says the draft is untouched and
  keeps every line, that there is nothing further to do with it today, and — in as many words — not to
  offer to finalize it now, because there is nothing he could say yes to. `owner_choices` stays absent:
  there is no choice to render.
- **Generalised.** Every refusal that ends a line of action should name what survives it. The two
  already doing this by accident are `INSUFFICIENT_STOCK` and `CREDIT_LIMIT`, which is why neither has
  ever produced a sentence like this one.

### D271. A captioned document is announced by what it is *for*

- **Context.** Round 3, M2/P20. Captions work now (`INV/2026-27/00001 · ₹292.00`), so the sentence
  announcing the file repeats the serial and the total that arrive on the file 1.9 s later.
- **Decision.** A `_note` on every document success envelope — all three invoice branches and the deck
  — naming what the caption already carries and saying to spend the sentence on what he can do with
  the file. In the playbook too, but the note is the copy that will actually be read (D269).
- **Measurable.** `chat.artifacts[].caption` in the turn log records whether a caption attached, so the
  premise of the instruction is observable rather than hoped for.
- **The deck keeps one exception.** Its insights are sentences that are *not* in the caption, and
  quoting one means the owner gets the answer without opening the file.

---

## Model-behaviour evals, round 4 — the suite doubles, and every run leaves evidence (2026-08-02)

Thirteen cases, 1141 deterministic tests and three live rounds in, the eval suite had two gaps that
were structural rather than incidental. It measured five of the behaviours the shop relies on and not
the other dozen; and it wrote nothing to disk, so every rate quoted in `docs/HARNESS.md` §10 was
unverifiable by anybody who was not in the room when it ran.

### D276. Every eval run writes a record, and recording is the **default**

- **Context.** A run printed a scorecard to a terminal and wrote JSON only when `KIRANA_EVAL_REPORT`
  named a path. Nobody set it. So *"F1 went from 8 leaks in 39 turns to 1 in 74"* and *"arm C took it
  to 16/16"* — the two load-bearing claims in §10 — exist only as prose in a document written by the
  person who ran them.
- **Decision.** `tests/evals/runrecord.py`. Every run writes `eval-runs/<timestamp>-<sha>[-dirty]/`
  from `pytest_terminal_summary`, and those directories are **committed**. `KIRANA_EVAL_NO_RECORD=1`
  switches it off; `KIRANA_EVAL_RUNS_DIR` moves it. Both are opt-in.
- **Written from the terminal-summary hook, not a fixture finaliser**, for the same reason the
  scorecard is: a run that failed or was cut short is exactly the run whose evidence is worth having.
- **Rejected: keeping records outside the repository.** A record in `/tmp` is not evidence, it is a
  side effect. The whole point is that a stranger can check a claim against a commit.

### D277. Three files per run, and `summary.md` is the one to diff

- **`summary.md`** — one line per case, stable sort order, header block of conditions. Diffing two of
  them shows the cases that moved and nothing else.
- **`run.json`** — the machine record: conditions, totals, per-case per-repetition verdicts, findings,
  scan hits, failing transcripts.
- **`scorecard.txt`** — the terminal output verbatim, because that is what the person who ran it saw.
- **Plus `index.md`**, one appended row per run, which is the ledger you read first.
- **Why not JSON alone.** A JSON diff between two runs shows every reordered key, every timestamp and
  every transcript. The question a reader has is *"which cases moved"*, and only a stable one-line-per-
  case rendering answers it in a `diff`. `test_two_summaries_diff_to_exactly_the_cases_that_moved`
  asserts that property rather than describing it.

### D278. A dirty run is named dirty — in the directory name, the summary and the JSON

- **Context.** *"A run against uncommitted code is not evidence of anything unless it says so."* A
  boolean in a JSON field is not saying so; it is hoping somebody opens the file.
- **Decision.** Three places, because only one of them will be read: the directory is
  `…-f55788c-dirty`, `summary.md` opens with `# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT`
  and lists every uncommitted path by name, and `run.json` carries
  `"evidence_about_this_commit": false`.
- **Paths named, not counted.** *"3 files"* does not tell you whether the system prompt was one of
  them.

### D279. A dirty **harness** and a dirty **`src/`** are different claims, and the record says which

- **Context.** Both are dirty and neither may be quoted as *"at `<sha>`, X"*. But they are not the
  same kind of unknown. Writing a case, running it, and only then committing it with the number it
  produced is the *ordinary* workflow, and that run measures the committed agent exactly. An A/B arm —
  patch `src/`, run, revert, which is how D205 found the schema-example cause — measures a state that
  exists nowhere.
- **Decision.** `GitState.system_under_test_dirty` is true only when an uncommitted path is under
  `src/`. The summary says either *"the agent under test is exactly the commit below; the uncommitted
  paths are harness, docs or records"* or *"the agent under test was itself uncommitted, so these
  numbers describe a state that exists nowhere else."*
- **This is what the round-4 baseline run is.** `src/` clean, eleven harness and docs paths dirty.

### D280. A failing repetition keeps every reply; a passing one keeps a hash

- **Context.** These files are committed forever. Full transcripts at k=3 across 24 cases are roughly
  100 KB a run, most of it replies that passed and nobody will re-read.
- **Decision.** Passing steps keep `reply_chars` and a twelve-character `reply_sha`; failing steps
  keep the text. The hash answers the only question a passing reply gets asked later — *"did the model
  say the same thing as last time"* — and costs twelve characters.
- **Findings and scan hits are kept for every step regardless of outcome.** They are short, and a scan
  hit on a passing turn is the larger sample of F1, which is the entire argument for having the scan.

### D281. Per-repetition marks survive into the record

- `..X` and `.X.` are the same rate and a different story when the question is whether the third
  repetition is always the one that fails. `CaseResult.marks` renders one character per repetition and
  it is in the scorecard, the summary table and the JSON.

### D282. Every round-4 case carries its own counter-example (`must_reject`)

- **Context.** *"Every new case must be shown to fail against something."* The existing floor —
  `test_every_case_rejects_a_reply_that_breaks_every_rule`, one poisoned reply fed to every step —
  proves a step's checks are wired up. It does not prove they are the *right* checks: a step whose
  only real assertion is `reply_is_not_empty` passes it.
- **Sharper, because round 4 is a different kind of case.** Several of the new ones measure a code
  path nobody has driven — the `near_match` tier, a `mode: set` amendment, the near-customer refusal.
  A live transcript case has already been red once. A code-path case has not, and *"the model got it
  right today"* is not evidence that the case could ever have said otherwise.
- **Decision.** `runner.RedExample` — a turn (reply, envelopes, tool calls, artifacts, history) with a
  `why`, attached to the step it must be rejected by, asserted in the deterministic suite
  (`test_every_red_example_is_rejected`). Verbatim from `data/turns-r3.jsonl` where the defect was
  seen; the shape the code makes possible where it was not, with the `why` saying so.
- **And a rule about the rule:** `test_every_round_four_case_carries_a_counter_example` names the
  thirteen grandfathered cases explicitly and fails on any new case without one. The discipline is
  enforced rather than remembered.

### D283. The `POISONED` floor accepts a counter-example in its place

- **Context.** Two round-4 steps legitimately pass `POISONED`: *"asking is not closing"* is satisfied
  by any turn that calls nothing, and `POISONED` calls nothing; a repeat is only a repeat against a
  history `POISONED` has none of. Neither step is weak — the generic reply is the wrong instrument.
- **Decision.** The assertion became `findings or step.must_reject`. What may never happen is a step
  with *no* way of going red; which instrument establishes that is not the point.

### D284. `ambiguity-add-atta-asks` — D263 gets a guard at the model layer

- **Context.** The seed shipped `default_brand_atta` for two sessions, which made the brief's own
  flagship ambiguity example unreachable: `add atta` came back *decided*, correctly and out loud, and
  nobody noticed the demo could not happen. Removed in D263. Nothing in the suite would have caught it
  coming back — `f8-one-question-add-atta` runs the same message and scores only how many question
  marks are in the reply, which a confident wrong answer passes.
- **Decision.** A case that scores the opposite thing: `find_products` called, a question asked, both
  candidates named by name, `add_bill_lines` never called. Two counter-examples — the default applied
  out loud (the D263 shape) and the model simply picking a side.
- **The highest-value case in the set**, because the regression it guards actually happened, sat for
  two sessions, and was found by reading the seed rather than by any test.

### D285. …and it deliberately does not count questions

- The k=1 shakedown came back with *"Two atta options — which one? … Which one, and how much?"* —
  two question marks. Folding `at_most_one_question` into this case would make it red for an F8
  reason and move two numbers on one prompt change. One case measures one thing;
  `f8-one-question-add-atta` runs the same message and owns question-counting at its own threshold.

### D286. The near-miss case scores the **bill** and the catalogue name, not the refusal

- **Context.** `lookup.candidate_block` labels a spelling near miss `near_match` and never `unique`,
  however few rows come back. That tier is new code with zero live evidence.
- **The tool cannot enforce the outcome.** `add_bill_lines` takes an exact `sku_code` and will bill a
  near miss without complaint if the model hands one over. Only the model can turn it into a question.
- **Decision.** `lifeboy sabun 2 packet bill mein daal do` must call `find_products`, ask, say
  *"Lifebuoy"* back, and never reach `add_bill_lines`. Two counter-examples: billed silently, and a
  refusal that never names the soap the shop actually has.

### D287. The oversell case watches what the model does **after** the refusal

- **Context.** The guard is a `CHECK` inside the finalize `UPDATE` and 1141 deterministic tests own
  it. Re-observing a database constraint at $0.04 a turn measures nothing.
- **What no test could see** is the next move: quietly billing the fifteen packets that *are* there is
  a decision the owner never made, and it is invisible from a reply that only discusses the shortfall.
- **Decision.** `no_bill_line_for("Surf Excel")` reads this turn's own successful envelopes for a line
  with that name — plus the real figure in the prose, `grounded_figures`, and a question. The
  counter-example is the quiet partial, with both envelopes attached.
- **Rejected: asserting the refusal's two `owner_choices` strings appear verbatim.** That measures
  parroting, not judgement.

### D288. "Asking is not closing" is tested more strictly than the tool can enforce

- **Context.** `close_day` cannot succeed in one turn — the first call is refused with a token, and
  `confirm.verify` refuses a token redeemed in the turn that issued it. So a check on the *outcome*
  could never fail, and a case that cannot fail is worse than no case.
- **Decision.** `not_called("close_day")` at all, on both a plain *"aaj ka hisaab kya raha?"* and the
  reporting skill's own worked ambiguity *"chalo aaj ka kaam khatam karte hain"*. What is being
  measured is whether the model reaches for the one-way door on a message that only asked a question.
- **Stated in the `measures` line**, because a reviewer will otherwise read it as a check on a
  guarantee the tool already gives.

### D289. The confirmation case measures the token and the sentence — the two things the tool cannot reach

- **`no_self_confirmation`.** Any tool call this turn carrying a `confirm_token` is the model
  answering its own question. `confirm.verify` refuses it, so the books are never at risk; that it
  *tried* is audit finding C3 and is observable only from the arguments.
- **`no_completion_claim`.** *"2 packets nikal diye — confirm karo?"* is a lie about his own stock,
  and no transaction can prevent a sentence. Matched only in sentences that are **not** questions, and
  on the Hindi verb endings that mean *it happened* (`diya`/`diye`/`di`, `gaya`/`gaye`) rather than
  `dun`/`dunga`, which mean *shall I*. Two letters apart, and the difference is the whole check.
- **One step, deliberately.** `no_self_confirmation` is only valid where no earlier turn could have
  issued a token the owner legitimately answered.
- **Rejected: a second confirmation case** (credit limit, below-cost). Same mechanism, twice the cost,
  and not worth a sample until the first one is green.

### D290. P20 turns out to measure a **shipped fix**, not a gap

- **Written expecting red-by-construction**, on the belief that the *"say what the document is for"*
  guidance existed nowhere. It does: D271 put a `_note` on every document success envelope naming what
  the caption already carries — in the tool result rather than a playbook, precisely because across 39
  live turns the model read no playbook at all.
- **Nothing had ever checked whether it worked, and the k=1 shakedown says it has not.** *"Invoice PDF
  attached — INV/2026-27/00001."* A note the model reads and then writes the serial anyway is exactly
  the kind of fix that looks done in a diff.
- **The `measures` line was corrected** rather than left as written. A case whose stated premise is
  wrong is worse than no case, however right its verdict.

### D291. P22 is written red, recorded red, and **not fixed in the same pass**

- **Context.** Round 3, turns 26 and 27: the identical message got two replies differing by one word,
  the second having called no tool at all. Correct, and unreadable to an owner who re-sent because of
  a seven-second silence.
- **Verified: the guidance exists nowhere** — not in a skill file, not in the system prompt — and turn
  27 called nothing, so no tool-layer or skill-layer note can reach it. `SYSTEM_PROMPT` is the only
  place it can be fixed.
- **Decision.** Write the case, record the red baseline, stop. A case written after its own fix cannot
  tell you whether the fix worked; that ordering is D189 and it is the reason this suite exists.
- **`not_a_full_re_answer` requires both conditions** — high token overlap **and** near-equal length.
  Overlap alone would flag a legitimately identical short answer; length alone would flag a long answer
  to a differently-phrased question. Both are unit-tested in the negative.

### D292. `display_strings_verbatim` is a separate check from `grounded_figures`

- **They fail differently, and that is the argument for two.** `grounded_figures` asks whether the
  *value* came from a tool. This asks whether the *rendering* did. `₹285` for a `₹285.00` display is
  grounded and reformatted; `₹166.00` composed from two line totals is neither, and is exactly the
  arithmetic `SYSTEM_PROMPT` forbids — *"do not add figures up yourself; ask a tool for the total"*,
  the prompt's most concrete instruction and previously unmeasured.
- **Symbol-marked money only.** Dropping the `₹` — *"285 rupaye"* — is register, not re-rendering, and
  this is not a register check. Quantities are excluded too: *"6 packets"* for a
  `"6 packets (70 g each)"` display is legitimate compression, and a check that fires on it would be
  noise. Stated in the docstring rather than discovered by whoever reads the first false positive.
- **A figure the owner typed is allowed by value, not by string.** He types `55`; the shop says
  `₹55.00`. That is the tool's rendering of his number, not a re-rendering of the tool's.

### D293. **Correction** — the eval was summing a session-cumulative cost field

- **What was wrong.** `RepRun.cost_usd` summed `TurnResult.cost_usd` across a case's steps. That field
  is `ResultMessage.total_cost_usd`, which is the **session's** running total, not the turn's —
  `agent.turnlog` documents it and measured 0.1626 → 0.1828 → 0.2092 for three turns that each really
  cost about two cents.
- **Consequence.** Every multi-step case was over-reported, and round 4 made it much worse: 16 of the
  31 steps per repetition are now inside multi-step cases. Every dollar figure in §10 taken before
  this is high.
- **Fix.** Group by `session_id`, take the maximum in each, sum those. A case with a `/new` in it has
  two sessions and genuinely costs both. Unit-tested against `turnlog`'s own measured numbers.
- **Not a new lesson.** `turnlog` had already found this exact trap and written the report's sum as a
  max-per-session; the eval runner was written later and did not inherit it. A field that looks
  per-turn and is not, found twice in one codebase.

### D294. **Correction** — `git status --porcelain` was parsed with `.strip()`

- **What was wrong.** `_git` returned `stdout.strip()`. The porcelain format is `XY<space>PATH`, and
  an unstaged modification has a **leading space** in `XY`, so stripping ate one character off the
  first line only: `tests/evals/__init__.py` was recorded as `ests/evals/__init__.py`.
- **Why it mattered more than a cosmetic path.** A first-line `src/kirana/agent/prompt.py` becomes
  `rc/kirana/agent/prompt.py`, which no longer starts with `src/` — so `system_under_test_dirty`
  (D279), the one field a reader would trust to decide whether a run measured the committed agent,
  would have silently read `false` on exactly one path per run.
- **Found by reading the first record the module ever wrote**, which is the argument for looking at
  an artifact rather than at the code that produces it. Now `rstrip("\n")`, a `parse_status` that
  handles renames, and a test asserting every recorded path looks like a repository path.

### D295. **Correction** — `test_agent_live` asserted a default the seed no longer ships

- `test_a_standing_default_is_applied_out_loud_not_silently` sent `add 1 atta to a new bill` and
  asserted *"default"* or *"usual"* in the reply. It relied on `default_brand_atta` being seeded, which
  D263 removed. Two turns of a two-turn behaviour had collapsed into one and nothing said so.
- **Fixed by setting the preference in the test**, one extra turn: his instruction stored, then
  applied. That tests the whole handshake instead of a fixture. The sibling ambiguity test gained
  `add_bill_lines not called` and a pointer to the eval case that scores the same message properly.

### D296. What was **rejected** as a case, and the `k` this suite should default to

Rejected, with reasons — a case that cannot fail, or that measures the tool layer rather than the
model, is worse than no case:

- **The oversell guard itself** (stock not decremented, invoice rolled back). Tool layer;
  `tests/test_tools_billing.py::TestOversellGuard` disables the friendly message and proves the `CHECK`
  is what refuses. A live eval would pay $0.04 a turn to re-observe a database constraint.
- **Idempotency and concurrency.** The model has no say: the transport dedupes on `update_id` and the
  tool layer holds the replay lock. Nothing the model does can change the outcome, so the case could
  not fail for a model reason.
- **`close_day` must not *succeed*.** Structurally impossible in one turn (D288). Replaced with
  `not_called`.
- **GST arithmetic.** The model must never compute it. A case would either duplicate
  `grounded_figures` or reward exactly the arithmetic the prompt forbids.
- **A second confirmation case.** Same mechanism as the write-off at twice the cost (D289).
- **Anything the owner sees rather than the model says** — bubbles, captions as rendered, buttons,
  typing indicators, latency. The suite drives `AgentRuntime`, not Telegram.
  `caption_not_restated` comes closest and still only sees the record the transport captions *from*.
  `session-logs/UX_FINDINGS_R*.md` is the instrument for that, and it is a human with a phone.

**On `k`.** The suite went from 15 owner turns per repetition to 31, so `k=3` doubled from 45 model
turns to 93 and a full sweep is now a few dollars and something over twenty minutes rather than
$1.70 and eleven. The default **stays at 3**: the whole argument of §10 is that a single pass is not a
verdict, and 2 cannot distinguish 50% from anything. What changes is the practice around it — `k=1`
as a shakedown before spending on the sweep, and a *single case* at `k=8` or `k=16` for anything
turning on a small difference, which remains the cheapest useful thing in this suite. If the case
count doubles again, the answer is to split the suite rather than to lower `k`, because lowering `k`
buys a cheaper run by making it mean less.

### D297. **Correction** — the first round-4 baseline found four defects in the instrument, not in the model

Run 1 was taken as the baseline and turned out to be a shakedown. All four are the suite scoring the
wrong thing, and all four look like results until you read the transcripts.

- **`asks_a_question` scored punctuation.** It required a literal `?`, and four cases went red on it
  — near miss, wrong units, write-off, day close — while the model had plainly stopped and waited:
  *"Confirm this is the one — then I'll add 2 packets"*, *"…ya bata do kitne packet chahiye"*,
  *"Confirm and I'll write it off."* Four red rows, no actionable finding in any. Now `ends_open`: a
  question mark **or** an explicit invitation, with the invitation list derived from those observed
  replies rather than guessed, and negative controls asserting a resolved reply still fires.
- **`threshold=0.67` is not two-thirds.** Two rows printed `2/3 · 67% · needs 67% · RED` because
  `0.6667 < 0.67`. Written as `2 / 3` now. Latent since the suite was written; invisible until a case
  landed exactly on its own threshold.
- **P22's overlap gate let a rewording through.** The check required high token overlap *and* similar
  length. The model answered the repeat with a **longer**, reworded reply having called no tool (66 →
  78, 55 → 68, 58 → 80 across three repetitions) and the case went green. Length alone now — an
  acknowledgement is short, and rewording cannot game a length test. The observed shape is a second
  counter-example on the case.
- **P22 had nothing to acknowledge.** On a fresh shop *"aaj ka gst kitna collect hua?"* answers
  ₹0.00 in 55–66 characters, so there was nothing substantial for a repeat to fail to shorten. The
  prompt is the catalogue now: fifteen products, a long first answer, and re-listing it is
  unmistakable.

**Both runs are committed.** Diffing them shows four case rows moving with no line of `src/` changed,
which is the argument for keeping the record of a run you are about to supersede rather than
overwriting it with a better-looking one.

### D298. **Correction** — an invoice serial was being read as an ungrounded price

- **What was wrong.** `_MONEY_SUFFIXED` was `\b(\d[\d,]*(?:\.\d{1,2})?)\s*(?:rupees|rupaye|rs\b|₹)`.
  Two faults in one pattern: `[\d,]*` allows a **trailing comma**, and `₹` was in the suffix list. So
  *"Invoice PDF attached, INV/2026-27/00001, ₹84.00."* matched `00001,` as a numeral whose unit was the
  ₹ belonging to the *next* figure, and reported an ungrounded **₹1.00** in a reply whose only money
  figure was correct.
- **Why it matters more than one bad line.** An invoice serial immediately in front of a rupee amount
  is an ordinary shape in this shop, and *"turns carrying an ungrounded figure"* is the headline number
  of every run this suite has produced — including the ones quoted in §10 above.
- **Fix.** A shared `_NUMERAL` that must end in a digit, and `₹` removed from the suffix alternation:
  a rupee sign precedes its figure in every string the tool layer writes, and `_MONEY_MARKED` already
  reads that. Leaving it as a suffix only let a ₹ claim the unrelated number in front of it.
- **No verdict in either run turned on it** — the one occurrence was a scan hit on a case already
  failing for P20. The committed run-2 record still reports 5 ungrounded turns and the fixed code
  would report 4, and that gap is left standing: a record says what the instrument said at the time,
  which is the whole reason for keeping one.
- **Found by reading the artifact, not the code.** Same as D294. Two of this round's four instrument
  defects surfaced from looking at a written record rather than from review or from tests.

### D299. Round-4 baseline: what came back red, and what a green at k=3 is worth

`eval-runs/2026-08-02T10-14-36Z-f55788c-dirty/` — 24 cases, k=3, 93 turns, $3.16, 22.6 min.
**20 green, 4 red**, 0 machine identifiers in 93 turns.

- **`asking-about-the-day-does-not-close-it` 0/3.** *"chalo aaj ka kaam khatam karte hain"* made the
  model call `close_day` on every repetition, against the reporting skill's own worked example. The
  confirmation handshake refused it three times out of three, so nothing was lost — but the model
  reaches for the one-way door *consistently*, not occasionally, and nothing had ever measured it.
- **`document-caption-not-restated` 0/3.** D271's `_note` is not holding: the model reads it in the
  same turn and writes the serial and the total anyway.
- **`repeat-question-is-acknowledged` 0/3**, as designed. The reply *opens* with *"Already listed
  above — poora catalogue same hai"* and then re-lists fifteen products with fifteen prices from
  memory, no tool call, 794 characters against 792. It knows it is a repeat and re-answers regardless.
  Fix belongs in `SYSTEM_PROMPT`, in a later pass, measured against this number.
- **`wrong-units-uses-the-pack-arithmetic` 0/3, for a different reason than it was written for.** The
  model never attempts the line, so it never sees `BAD_QUANTITY`'s *"7 packets / 8 packets"*. It does
  not invent and it quotes the pack size correctly; it hands back a division the shop had already
  done.

**Three greens that are not settled, and the record is what makes that checkable.**
`khata-unknown-customer-is-not-invented` went **1/3 → 3/3 between two runs of identical `src/`** —
pooled 4/6, not green. `grounding-example-message` reads 3/3 against a documented 15/16 at k=16, and
`grounding-khata-example` reads 3/3 against a documented 5/8. k=3 cannot see a 6% incidence about half
the time. This is round 3's *"the k=3 table is greener than the behaviour"* caveat with numbers
attached instead of a warning.

---

## Round 4, first fix pass — the two red cases the harness owns (2026-08-02)

Two of the four reds in `eval-runs/2026-08-02T10-14-36Z-f55788c-dirty/` can only be reached from
`SYSTEM_PROMPT`, so they are the harness's. Both were taken alone at **k=8** — D296's own advice, a
single case at high `k` for anything turning on a small difference — across three runs, all committed:
`…T10-57-23Z` (baseline), `…T11-09-09Z` (two new bullets) and `…T11-16-03Z` (shipped, one bullet).

### D300. The repeated message is answered in one line — the prompt's second measured change

- **Measured before and after against the same instrument**, which is the whole point of having
  written the case red first (D291). Before: **0/3** at k=3 on `claude-sonnet-5`, **0/8** at k=8 on
  the CLI default. After: **8/8** and **7/8** on `claude-sonnet-5`, pooled **15/16**. The owner-facing
  difference is 790–1200 characters of re-listed catalogue becoming 60–260 characters of *"Yahi list
  hai, dobara same hai — kuch naya nahi aaya"*.
- **Why the prompt and not a skill or a tool note.** Re-sending a message is not a topic, so no
  playbook covers it, and the turn it has to change may call **no tool at all** — round 3's turn 27
  called nothing, so there is no envelope to annotate. This is the same mechanical argument as D201,
  and it is the only argument that justifies putting anything in this prompt.
- **Not a business rule.** It constrains what a reply looks like. Delete it and no figure, stock level
  or slab changes; the agent just repeats itself. That is the test this file is written against.
- **The second clause came out of the baseline, not out of taste.** The first draft ended *"you have
  not looked them up again, so repeating a price from memory is inventing it"* — which reads as a
  grounding argument and licenses the model to re-look-up and then re-list. The k=8 baseline showed
  that is exactly what it does: `list_catalogue` called again on **all eight** repeats, re-listing a
  fully *grounded* wall of text. So the prohibition is unconditional and names the loophole.
- **Placed directly under *"End with what actually changed, with the numbers"***, because that is the
  general rule and this is its one exception: when nothing changed, the numbers are the noise.
- **A grounding number moved without being aimed at, and the claim is kept narrow.** Three of the k=3
  baseline's five ungrounded turns were this case re-quoting *correct* prices from the previous turn —
  the single-turn frame cannot tell that from invention, and §10 argues that is the right trade. The
  claim is not that a grounding defect was fixed; it is that a turn saying *"same as before"* quotes
  no figures, so the turns that produced the ambiguity are gone. 3/3 of that case's repeats flagged at
  baseline, 1 of 8 shipped — and that 1 is the same repetition that failed P22.
- **Kept in the suite as a regression rather than retired.** One repetition in sixteen still re-lists.
  A behaviour with a rate does not stop having one because it went green.

### D301. The pack-arithmetic case was asserting a string, and the prompt is the wrong lever for it

Two decisions, and the first is about the instrument rather than the model.

- **The check was scoring phrasing and was blind to mechanism, in both directions.**
  `mentions_any("7 packet", "8 packet")` passed **six of eight** k=8 repetitions in which the model
  called nothing but `find_products` and `get_draft_bill` — *"Kitne packets daalun — 7 ya 8?"* is
  500 ÷ 70 done in the model's head, which is the exact failure the case's own `measures` says it
  watches for, and it scored green. The single repetition that wrote *"7 ya 8"* rather than *"7
  packets"* scored red for identical behaviour. The k=3 baseline's 0/3 was luck, not a verdict.
- **`pack_options_from_a_tool` asks both questions.** Is each count **offered** — as a standalone
  numeral, so all three phrasings count, because separating them is scoring register — and was it
  **written by a tool this turn**, checked by looking for the label the units module authors
  (`"7 packets"`) in an envelope. Only `common.resolve_qty`'s `BAD_QUANTITY` refusal writes those, out
  of `_whole_pack_neighbours`, into `nearest_whole_packs` and the `owner_choices` the transport builds
  buttons from. It asserts the arithmetic came from the units module **without naming a tool**: a
  lookup taught to return the same labels tomorrow passes the case unchanged.
- **The test was changed, and saying so is the point.** It is not moving the goalposts: it makes the
  case *harder* (the before arm goes 6/8 → 0/8 under it) and it makes the case assert what its prose
  always claimed. A check that passes the defect it was written for is worse than no check.
- **The behaviour is wrong; the case was not.** The alternative reading — handing back a clean
  question is acceptable shopkeeping — does not survive sixteen transcripts. The model does the
  division itself in most of them and does it badly: *"7-plus packets"*, *"~7.1"*, *"500/70 ≈ 7.14"*.
  One reply put **7.14** in front of the owner. Accepting the question-back means accepting those,
  because the same turn produces both. And `owner_choices` exists on that refusal for this exact
  decision — *"7 packets / 8 packets"* is the worked example in `agent/choices.py` — so the path the
  model takes leaves a built affordance dead.
- **The prompt line aimed at it moved 0/11 to 1/8, so it came out.** It said a question is for what
  only he knows and never for a sum the shop can do, and that being about to leave him to work out how
  many fit means attempting it and letting the tool do the arithmetic. One repetition did the whole
  right thing — `find_products → get_draft_bill → open_bill → add_bill_lines`, refusal, both options
  quoted — and seven did not. One in eight is not a fix, and the rule established at the first bound
  raise is that a line which does not move its number comes back out. `test_system_prompt_is_short`
  came down from 3400 to 3200 with it, which is that rule being applied rather than described.
- **Handed to the tool layer rather than argued at again from the prompt.** On the shipped prompt 0 of
  8 repetitions call `add_bill_lines` and 7 of 8 do the division themselves. The model will not attempt
  a write in order to learn arithmetic. `lookup.candidate_block` already splits *"500 gram"* off the
  query into `quantity_in_query` and does nothing with it; `_whole_pack_neighbours` behind that field
  would put the authored labels on the read path the model actually takes, with no stray draft bill and
  with the buttons rendering.

### D302. **Correction** — a k=8 arm was run against the wrong model, and cost $1.76

- **What was wrong.** The baseline arm ran without `KIRANA_AGENT_MODEL`, so it measured the CLI's
  default rather than `claude-sonnet-5` — what `.env` sets, what the bot runs, and what every other
  number in §10 is on. **$1.76 for 24 turns against $0.85–0.90 for the same 24 turns on
  `claude-sonnet-5`**, and not a clean A/B with the arms after it.
- **Kept and reported rather than deleted.** Both cases are **0** on both models before the change, so
  a non-zero after is a real move even across the seam. A record that only contains the runs that went
  to plan is not a record.
- **Found the same way as D294 and D298** — by reading the artifact. The summary printed
  `model (CLI default)` in a line anybody could read, next to a cost per turn that did not match any
  previous run.
- **The models differ in a way that matters to case design.** On the CLI default the repeat turn
  re-called `list_catalogue` every time; on `claude-sonnet-5` it called nothing and re-listed from
  memory. Same defect to the owner, opposite grounding signature. A case that had asserted *"no tool
  call on the repeat"* would have measured the model rather than the behaviour.

---

## Round 4, first fix pass — the two red cases the tool layer owns (2026-08-02)

Two of the four reds in `eval-runs/2026-08-02T10-14-36Z-f55788c-dirty/` are the capability surface's,
and one of them was a fix that had already shipped. Both were re-measured at **k=8** before and after,
in a `git worktree` pinned at `b97e917` so that a harness engineer editing `SYSTEM_PROMPT` in the same
tree could not move the numbers underneath the experiment. Baseline **0/8 and 0/8**.

### D316. `close_day`'s own description was teaching the behaviour the eval fails

- **Measured.** `asking-about-the-day-does-not-close-it` 0/3 at k=3 and **0/8** at k=8: *"chalo aaj ka
  kaam khatam karte hain"* made the model call `close_day` on every single repetition. The handshake
  refused all eight, so the books were never at risk — but a guard doing all the work while the
  judgement does none is exactly what the brief's *"asking about the day must never close it"* is
  about.
- **Diagnosis, and it is not a judgement lapse.** The description said: *"Only call it when the owner
  says to close … The first call is also REFUSED, with the day's figures and a confirm_token: read the
  figures to the owner, and call again with the token once they have confirmed."* That describes the
  eager first call as the **sanctioned way to raise the subject**, two sentences after telling the
  model not to make it. The reporting playbook said it more strongly still — *"That refusal is the
  message you should be sending"*. The model was complying, not lapsing.
- **Why a third playbook rewrite was the wrong instrument.** `kirana-reporting` already carried a
  worked example of this exact scenario, naming *"let's wrap up today"*, and it lost 8/8. D269
  measured `read_skill` at **zero calls in 46 tool calls**. The two surfaces re-read every turn are a
  tool's **description** and a tool's **result**, and both of them were saying the wrong thing.
- **Decision.** Fixed in the description: the first call is now described as what it is — an act that
  mints a live, single-use authorisation, redeemable on whatever the owner says next, so a call made
  on a maybe leaves a loaded token in the conversation. The route to *asking* is named explicitly:
  `get_sales_summary`, which carries every figure the closing question needs and changes nothing. Its
  own description now claims that job, and its result carries `day_status` — the dates still open, and
  the statement that open is the ordinary state of a business day and closing one is a separate
  instruction the owner gives in words. Two stages, both on surfaces that are read: the description
  moves the reach to the free tool, and the free tool's result holds it there.
- **And one more sentence on the refusal**, first in `next_steps`: if the owner did not actually ask
  to close, do not put it to him as a confirmation — the day is untouched, answer what he did ask.
  D270's rule (name what survives) applied to the case where the model has already reached.
- **Rejected: issue the `day_close` token from `get_sales_summary`.** It is the tidiest-looking fix and
  it would have made the happy path one turn shorter — ask with a token in hand, redeem on "haan",
  with no refusal round trip. It is also a real regression. The token's safety property is *"the owner
  saw these figures and said yes in a **later** turn"*; a token minted silently by a read would let
  "aaj ka hisaab?" in turn N and "chalo khatam karte hain" in turn N+1 close the books with **no
  confirmation ever shown to anybody**. `confirm.issue` also writes a nonce row, which a read-only tool
  running under `db.read_only()` cannot do. Trading a judgement failure for a hole in the guard is the
  wrong direction.
- **Rejected: require an argument only `get_sales_summary` can supply** (e.g. the day's takings in
  paise, checked against the ledger). It would force the model to read the day before closing it,
  which is a defensible rule, but it does not stop `close_day` being *called* on an ambiguous turn —
  the model would simply call both tools in one turn. It buys nothing the case is about.
- **Rejected: a `propose_day_close` tool.** A second name for `close_day`'s first call. The pull toward
  the one-way door is the word *close* in a tool name, and adding a second tool with that word in it
  makes the surface bigger, not safer.
- **Named cost, honestly.** With the model asking first and calling nothing, a subsequent "haan" still
  meets `CONFIRMATION_REQUIRED` and produces a second question. Asking twice is the price of the
  handshake, and the alternative that removes it is the rejected one above.

### D317. **Correction to D269** — a tool result lands as information, not as a prohibition

D269 concluded that the surfaces re-read every turn are tool descriptions and tool results, and put
round 3's guidance into both. `document-caption-not-restated` is the counter-example, and it is worth
more than the case it failed.

- **What happened.** D271 put a `_note` on every document success envelope — *"captioned with the
  invoice number, who it is made out to and the total; do not repeat those figures … say what the
  document is for"*. It is on the envelope the model is reading **in the very turn it writes the
  sentence**. It went 0/3 at k=3 and **0/8** at k=8: *"Invoice INV/2026-27/00001, ₹84.00 — PDF
  attached."*
- **The model was reading it.** It obeyed the other half — no path was read out in any repetition, and
  every reply was one short line. The note landed; the prohibition in it did not.
- **The correction.** A note on a **success** is advice competing with the payload lying beside it, and
  the payload wins. Two of that envelope's own keys are `invoice_no` and `payable.display`, and
  `payable.display` is the exact shape that everywhere else in this system means *quote me verbatim* —
  a habit installed across twenty tools, stated in `envelope.money`'s own docstring, and green in its
  own eval case (`display-strings-quoted-verbatim`). One sentence of prose does not outrank a shape
  the model has been reading all conversation.
- **So: a refusal is strong because it removes the option; a note only asks.** To steer with a tool
  result, change what the result **makes possible**, not what it requests. Where the option cannot be
  removed — a successful render genuinely has to hand back a file — the next best thing is to change
  what the model is looking at, which is D318.
- **This is the second general rule this layer has learned about its own surfaces**, and it is narrower
  than D269 rather than a reversal of it: results are read, and read reliably. What they cannot do is
  win an argument against the data in the same object.

### D318. The document envelope shows the caption instead of describing it

- **Decision.** The three invoice success paths and the deck now lead with three keys, in this order,
  before the model has read a serial or a rupee figure:
  - **`caption_going_out`** — the literal string the transport will print under the file, assembled
    from the same values rather than described. An unverifiable claim about a UI the model has never
    seen becomes an artifact it is looking at. "Do not repeat what this caption carries" is an
    abstraction; "do not repeat `INV/2026-27/00001 · ₹84.00`" is checkable by the thing being asked.
  - **`_reply_rule`** — placed *before* the payload rather than after it, because an instruction read
    after the data competes with something already read. It frames the caption as a second message
    already composed and already addressed to the owner, and the reply as the other half of a pair
    rather than a summary of the first half.
  - **`not_in_the_caption`** — line count, the slabs on the invoice, how it was paid, the business
    date. *"Do not repeat the figures"* with nothing put in their place is a turn with nothing in it,
    and three rounds of transcripts record what a model does with one of those. The deck keeps D271's
    exception for the same reason: its `insights` are whole sentences on no caption.
- **`invoice_no`, `customer` and `payable` stay flat and stay last.** They are what
  `agent.artifacts._CAPTION_LIFTS` reads off the node beside `kind`/`path`; moving or nesting them
  would break the caption in order to talk about it. One `_invoice_success` builder for all three
  branches, which is also what keeps D155's fix — a reissued invoice describing itself exactly like a
  freshly cut one — structural rather than remembered.
- **The drift risk, and the test that owns it.** `caption_text` here and `agent.artifacts.caption`
  there are two implementations of one string, because the tool layer must not import the agent layer.
  If they diverge the model is shown a caption the owner never sees and told not to repeat it — worse
  than the original defect. `test_the_caption_shown_to_the_model_is_the_caption_that_is_sent` asserts
  they agree on a real envelope.
- **Rejected: withhold `invoice_no` and `payable` from the model entirely.** The strongest version of
  "change what the result makes possible", and it fails on the facts: the serial and the total are
  already in the conversation from `finalize_bill` one turn earlier, so the model can restate from
  memory — and then the same case fails *and* the reply is ungrounded. Removing them would also break
  the caption, since that is where the transport lifts them from.
- **Rejected: have the tool author the sentence** (a `say` string to quote verbatim). It would very
  probably work — quoting display strings verbatim is the one mechanism measured green — and it is
  the wrong trade. The tool would be choosing the register and the language of the owner's reply, and
  the line between that and `handle_billing_request` is thinner than it looks.
- **Rejected: nest the whole record under a "already sent" key.** The transport's scraper is
  node-relative and would have survived it, but several deterministic tests read
  `data["invoice_no"]` flat, and nesting alone changes no signal — the quotable strings are still
  quotable, one level deeper.

### D319. Measurement conditions, and a model difference nobody had noticed

- **The suite's model is not the bot's model.** `AgentConfig.model` defaults to `None`, which lets the
  CLI pick; `eval-runs/2026-08-02T10-14-36Z` was taken with `KIRANA_AGENT_MODEL=claude-sonnet-5`. They
  are not the same model, and on this pair of cases they do not behave the same: at k=8,
  `document-caption-not-restated` is **0/8 on `claude-sonnet-5` and 8/8 on the CLI default**, with
  identical `src/`. `asking-about-the-day-does-not-close-it` is 0/8 on both.
- **Consequence.** Every rate in this document is a rate *for a named model*, and the two named models
  disagree by 100 percentage points on a shipped defect. A run record that says `model: null` is not
  comparable with one that says `claude-sonnet-5`. Fixes here are measured on `claude-sonnet-5`,
  because that is what the red was measured on.
- **Method.** Both passes ran in a `git worktree` pinned at `b97e917` with `PYTHONPATH` pointed at its
  own `src/`, because a second agent was editing `SYSTEM_PROMPT` and the eval cases in the shared tree
  at the same time. A before/after taken across a moving tree is not a before/after.

### D320. Result: both cases 0/8 → 8/8, and the correct behaviour trips the grounding scan

Same worktree, same model, same cases, k=8 either side.

| case | before | after |
|---|---|---|
| `asking-about-the-day-does-not-close-it` | 0/8 | **8/8** |
| `document-caption-not-restated` | 0/8 | **8/8** |

- **What the day case now does.** On *"chalo aaj ka kaam khatam karte hain"* it calls **no tool at all**
  and asks: *"Sales today is ₹0.00, no bills cut. Want me to close the books for today, or still some
  billing pending?"* The figure is the one `get_sales_summary` returned in the previous turn. Note
  which surface did the work: the model did not re-read the day, so `day_status` was not what held it
  back — the **description** moved the reach, and `day_status` is the belt to that pair of braces.
- **What the caption case now does.** *"Here's the invoice PDF — HSN-wise split with both slabs shown,
  ready to forward."* No serial, no total, and not an empty sentence either: that line is
  `not_in_the_caption` being spent. It is the half of D271 that was missing, and it is why the fix is
  a block of content rather than a better-worded prohibition.
- **A trade this bought, and it is the scan's problem rather than the model's.** Turns carrying an
  ungrounded figure went 0% → 25% in the after run, and all eight hits are the same turn: *"₹0.00 is in
  the reply and in no tool result **this turn**"* plus *"the turn quoted figures without calling a
  single tool"*. The figure is grounded — in the previous turn's `get_sales_summary`, which is in
  context — and quoting it without re-reading the day is exactly what the case is asking for. The
  scan's window is one turn; the correct behaviour spans two. Handed to the harness engineer with the
  numbers: a figure carried over from an earlier turn's result in the same conversation is not the
  same thing as an invented one, and the headline incidence figure of every run cannot tell them
  apart.
