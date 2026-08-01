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
