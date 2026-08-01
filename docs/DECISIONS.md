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
  `CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800,4000))`, which makes "7% GST"
  unstorable while keeping the read a single column.
- **Consequences.** The whole tax engine is integer arithmetic. A rate revision is
  an UPDATE. Anything needing a display string calls `gst.bp_to_percent_str`.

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
- **Consequences.** A `_guard` flag table is needed, because SQLite has no session
  variables and a trigger body's UPDATE *does* fire other tables' triggers
  (verified — `recursive_triggers` only governs self-recursion). The flag is set
  and cleared inside one statement inside one `IMMEDIATE` transaction, so it
  cannot leak across connections. Each movement also validates
  `balance_after_base` against the *previous* movement, making the ledger a chain
  that is O(log n) to extend and tamper-evident.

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
