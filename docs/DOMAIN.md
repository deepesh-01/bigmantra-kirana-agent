# Domain model

The substrate the tools and the agent stand on. Files:

| File | What it is |
|---|---|
| `src/kirana/db.py` | Connection factory, WAL, `BEGIN IMMEDIATE` transaction context manager |
| `src/kirana/schema.sql` | Migration 0001 — tables, constraints, triggers, views |
| `src/kirana/migrate.py` | Idempotent, checksummed migration runner |
| `src/kirana/money.py` | Integer paise arithmetic, Indian formatting/parsing, amount-in-words |
| `src/kirana/gst.py` | Tax engine. Pure functions, no I/O |
| `src/kirana/units.py` | Unit parsing and canonicalisation; loose vs packaged |
| `src/kirana/seed.py` | 15 real SKUs with HSN codes, slabs and opening stock |
| `tests/test_{money,gst,units,schema}.py` | 236 assertions, including a two-thread concurrency test |

Run it: `python -m kirana.migrate --reset --seed`

---

## 1. Money

**Integer paise, everywhere. No `float` in any monetary path.** `Decimal` appears
only inside `parse_amount()` to read owner-typed text and is discarded on the way
out. Column names end `_paise` so a float column would be visibly wrong.

The single rounding primitive is `money.div_round_half_up(numerator, denominator)`
— pure integer, **halves away from zero**. Not banker's rounding: Indian invoice
practice and the CGST Act s.170 round-off both take halves up, and alternating
rounding on a tax line is indefensible to an auditor who checks one line by hand.

`format_paise` produces Indian digit grouping (`₹12,34,567.50`, last three digits
then pairs). `amount_in_words` uses lakh/crore, because a tax invoice carries the
total in words and "One Million" on an Indian invoice is wrong.

## 2. GST

### 2.1 The MRP trap

An Indian MRP is **inclusive of all taxes** (Legal Metrology (Packaged
Commodities) Rules). The customer hands over the MRP; the GST is *inside* it.

Amul Butter 100g, MRP ₹62, 12% slab:

```
WRONG   62.00 + 12%  = ₹69.44   <- inflates every bill by the slab
RIGHT   62.00 ÷ 1.12 = ₹55.36   taxable value
        62.00 − 55.36 = ₹6.64   GST  (CGST ₹3.32 + SGST ₹3.32)
        customer pays  ₹62.00
```

In integer paise:

```
taxable = round_half_up(gross × 10_000, 10_000 + gst_rate_bp)
tax     = gross − taxable          ← subtraction, never a second rounding
```

Deriving the tax by **subtraction** guarantees `taxable + tax == gross` exactly,
so the line total always equals quantity × MRP. If both halves were rounded
independently they would disagree by a paisa on roughly half of all lines and the
customer would be charged something other than the printed price. This invariant
is brute-forced in `tests/test_gst.py` across every slab for every price from
₹0.01 to ₹100.00.

Direction is a **per-product flag**, `products.price_is_tax_inclusive` (default 1),
not an assumption — a B2B purchase invoice quotes ex-tax, and the same engine has
to handle it.

### 2.2 Rounding order

This is the order the codebase commits to. It matches how a real Indian invoice
is put together.

1. **Line value** — `round_half_up(qty_base × unit_price_paise, price_basis_base_qty)`.
   One rounding, at the line.
2. **Line discount** subtracted from the rounded line value (s.15(3) CGST Act: a
   discount shown on the invoice reduces transaction value, so it reduces tax).
3. **Line tax** — split into taxable value + tax as above. Rounded **per line**,
   never on a running total.
4. **Component split** — CGST/SGST are carved out of the already-rounded line tax
   by integer halving, so `cgst + sgst == tax` exactly. When the line tax is an
   odd number of paise the extra paisa goes to **CGST** (`cgst = (tax + 1) // 2`).
   *This is a house convention* — the law is silent at paisa granularity — applied
   consistently, so the two component columns of a bill differ by at most ₹0.01
   and always re-add to the tax total.
5. **Invoice totals** are plain sums of the per-line rounded figures. No
   re-rounding, so the tax breakup adds up column by column.
6. **Round-off** — the grand total is rounded to the nearest rupee, halves up. The
   difference is carried as an explicit `round_off` line in `[−0.49, +0.50]` and
   stored on `bills.round_off_paise` (with exactly that CHECK constraint). It is
   never absorbed into a tax figure; absorbing it would make the GSTR-1 tax total
   disagree with the invoice.

Reconciliation invariant, asserted on every `compute_bill()`:

```
payable == Σ taxable + Σ cgst + Σ sgst + Σ igst + round_off
payable % 100 == 0
```

### 2.3 Intra-state vs inter-state

Place of supply decides, not the product:

```
supplier_state_code == place_of_supply_state_code  →  CGST + SGST, each half the slab
supplier_state_code != place_of_supply_state_code  →  IGST at the full slab
```

The task is intra-state only. It is nevertheless modelled with **three component
columns** (`cgst_paise`, `sgst_paise`, `igst_paise`) on `bill_items` and `bills`,
a `tax_treatment` column, and a CHECK that exactly one side is non-zero. Adding an
inter-state bill is therefore a data change, not a schema change. `gst.treatment_for()`
already returns the right treatment from two state codes and
`TestTreatment::test_the_two_treatments_collect_identical_tax` pins that both
paths collect the same rupees.

### 2.4 Rates stored in basis points

`gst_rate_bp INTEGER`, `5% == 500`. Reasons: a rate that is a float is a rounding
bug waiting to happen; and 2.5% — the CGST half of the 5% slab — is exactly
representable as 250 bp but not as a two-decimal percentage in binary float. A
CHECK restricts the column to actual slabs `(0, 25, 300, 500, 1200, 1800, 2800, 4000)`,
so "7% GST" cannot be stored at all.

### 2.5 HSN codes, and what we could not verify

Every SKU carries an HSN code and a `gst_rate_note` in the database explaining the
classification. Nothing was invented to look plausible.

| SKU | HSN | Slab | Confidence |
|---|---|---|---|
| Aashirvaad Atta 5kg | 1101 | 5% | High. Wheat flour; *pre-packaged and labelled* is 5% (Sch I 59A, from 18-Jul-2022) |
| Loose atta | 1101 | 0% | High. Same heading, not pre-packaged/labelled → nil |
| Tata Salt 1kg | 2501 | **0%** | High. "Salt, all types" is nil (Notif. 2/2017 S.No 108), *even packaged* |
| Amul Butter 100g | 0405 | 12% | High for the pre-Sep-2025 regime (see caveat) |
| Fortune Sunflower Oil 1L | 1512 | 5% | High at 4-digit. 8-digit sub-heading (refined vs crude) not modelled |
| Maggi 70g | 1902 | 12% | High. Instant noodles 12%; note *seviyan* under the same heading is 5% |
| Parle-G 250g | 1905 | 18% | High for the pre-Sep-2025 regime. Biscuits uniform 18% since Nov 2017 |
| Surf Excel 1kg | 3402 | 18% | High. Washing preparations |
| Lifebuoy soap 125g | 3401 | 18% | High. Soap is a *different* heading from detergent |
| Cadbury Dairy Milk 50g | 1806 | 18% | High |
| Amul Taaza milk 500ml | 0401 | 0% | High. Fresh/pasteurised milk nil; UHT sat at 5% pre-2025 |
| Eggs (dozen) | 0407 | 0% | High. Birds' eggs in shell, fresh |
| Loose sugar | 1701 | **5%** | High — see below |
| Loose rice | 1006 | 0% | High. Not pre-packaged/labelled → nil |
| Loose toor dal | 0713 | 0% | High. Not pre-packaged/labelled → nil |

**Two things worth calling out because they contradict the brief's summary framing:**

1. **"Loose staples are 0%" is wrong for sugar.** Sugar (1701) is 5% whether it is
   loose or packaged. The exemption for rice / atta / pulses hangs on the
   *pre-packaged and labelled* test; sugar is taxable in its own right and has no
   such carve-out. (Jaggery/gur is separately nil.) The seed data is deliberately
   correct rather than deliberately tidy.
2. **"Packaged staples are 5%" is wrong for salt.** Tata Salt in a branded 1 kg
   pack is 0%. Salt was explicitly left in the exempt list when the July 2022
   pre-packaged rule pulled other staples into 5%.

A third point falls out of the pairing: **Aashirvaad Atta and loose atta share HSN
1101 but sit at different slabs.** The slab is a property of the SKU's packaging
status, not of the HSN. That is why `gst_rate_bp` lives on `products` and is
snapshotted onto `bill_items`, and is never derived from the HSN code.

**What we could not verify:**

- **8-digit HSN sub-headings.** We model 4-digit headings. This is correct for the
  shop: 4-digit HSN is the requirement below the ₹5 crore turnover threshold. An
  8-digit code would look more precise and be less honest.
- **MRPs and cost prices are plausible, not verified.** They are street prices
  from memory, realistic to within a few rupees, and are flagged as such in the
  module docstring of `seed.py`. The two figures the brief itself supplies
  (Maggi cost ₹12 / MRP ₹14; Amul Butter 100g MRP ₹62) are used verbatim.
- **`shop_gstin` is a format-valid placeholder** (`27AABCU9603R1ZM`), not a real
  registration. It is labelled PLACEHOLDER in its own `description` column so an
  invoice cannot be issued on it by accident without someone seeing the label.
- **Rate-regime caveat.** A GST rate rationalisation took effect on
  22 September 2025 which moved several of these items — notably butter, biscuits
  and detergents/soaps — down to 5%. The brief describes the *pre*-reform slabs
  ("packaged staples 5%, FMCG like chocolates/soaps 12–18%"), so the seed follows
  the brief. This divergence is a question for BigMantra rather than a silent
  choice. Because `bill_items` snapshots the slab at bill time, a rate revision is
  a one-row UPDATE per product and does not rewrite history.

## 3. Units

### 3.1 Canonical base units

Every product declares a `dimension` and is stocked in the integer base unit for
that dimension. A CHECK constraint ties the two together, so a mass product
cannot be stocked in ml.

| dimension | base unit |
|---|---|
| `mass` | gram (`g`) |
| `volume` | millilitre (`ml`) |
| `count` | piece (`pc`) |

**Stock for loose items is held in grams, not kilograms.** In order:

1. **Integers only.** The no-floats rule applies to stock for the same reason it
   applies to money. In kilograms, 250 g of sugar needs a float or a scaled
   decimal, and a float stock column drifts exactly the way a float money column
   does. In grams every quantity is an `int`.
2. **Resolution beats the hardware.** A kirana counter scale resolves to 1 g at
   best; most read in 5 g steps. Grams are finer than anything the owner can
   actually weigh out, so no legitimate sale is unrepresentable.
3. **Range is a non-issue.** SQLite `INTEGER` is 64-bit. A 100 kg sack is 100 000 g.

Milligrams were considered and rejected: they buy no expressible quantity and make
every logged number three digits longer.

### 3.2 Pricing basis is separate from the base unit

`price_basis_base_qty` is how many base units a price refers to. One formula
prices both loose and packaged goods:

```
line_value = round_half_up(qty_base × unit_price_paise, price_basis_base_qty)
```

| SKU | base unit | `pack_qty_base` | `price_basis_base_qty` | reads as |
|---|---|---|---|---|
| Loose sugar | g | NULL | 1000 | ₹48 per kg |
| Aashirvaad Atta 5kg | g | 5000 | 5000 | ₹285 per 5 kg bag |
| Maggi 70g | g | 70 | 70 | ₹14 per packet |
| Eggs | pc | 12 | 12 | ₹90 per dozen |

Eggs are the case that proves the two are separate concepts: stocked in pieces,
priced per dozen.

A CHECK enforces `is_loose = 0 → price_basis_base_qty = pack_qty_base` and
`is_loose = 1 → price_basis_base_qty IN (1, 1000)`.

### 3.3 Loose vs packaged, and the resolution rules

`is_loose = 1` ⟺ `pack_qty_base IS NULL`. Not both, not neither — a CHECK.

The rules in `units.resolve_quantity()`, all tested:

| request | loose product | packaged product |
|---|---|---|
| `2 kg` | 2000 g (dimension must match) | 2000 g **iff** an exact multiple of the pack size, else refused *naming the pack size* |
| `4 packet` | refused: "sold by kg, not in packets" | 4 × `pack_qty_base` |
| `4 pc` / `1 dozen` | only if the dimension is `count` | pieces; must divide evenly into packs |
| `4` (bare) | 4 × the product's display unit (kg) | 4 packs |

**On the "2 kg of a packaged item" question the brief flags:** the rule is
*accept exact multiples, refuse the rest with the pack size named*. "2 kg Tata
Salt" against 1 kg packs is genuinely two packs and a shopkeeper would not blink;
"1.5 kg Aashirvaad Atta 5kg" is refused with `"sold in sealed 5 kg packs — 1.5 kg
is not a whole number of packs"`, because three-tenths of a sealed bag does not
exist. Sub-gram quantities are refused rather than rounded.

Bare numbers do not guess: for a loose item the display unit fixes the meaning,
and where it cannot (`display_unit = 'bunch'`) the code raises `AmbiguousUnitError`
so the **model** asks the clarifying question rather than a branch guessing.

`format_quantity` always shows the pack size for a packaged item —
`"6 packets (70 g each)"` — because "2 atta" is exactly the ambiguity that causes
wrong bills.

## 4. Stock: a ledger, not a column

`stock_movements` is the source of truth. `products.qty_on_hand_base` is a
**materialised cache** of it, and the schema makes that structural:

- A `BEFORE UPDATE OF qty_on_hand_base` trigger **aborts any direct write**:
  `"products.qty_on_hand_base is derived; insert a stock_movements row instead"`.
- The only writer permitted is the `AFTER INSERT ON stock_movements` trigger,
  which raises a guard flag in the `_guard` table around its own UPDATE. (SQLite
  has no session variables and a trigger body's UPDATE does fire other tables'
  triggers, so a flag row is the mechanism. It is set and cleared inside one
  statement inside one `IMMEDIATE` transaction, so it cannot leak; a rollback
  restores it, and only one writer holds the write lock at a time.)
- `UPDATE` and `DELETE` on `stock_movements` are blocked outright — append-only.
  Corrections are reversing movements.
- `v_stock_drift` recomputes the balance from the ledger and lists any product
  where the cache disagrees. **It should always be empty**, and the test suite
  asserts that after every scenario.

**The balance chain.** Each movement records `balance_after_base`, and a
`BEFORE INSERT` trigger checks it follows from the *previous* movement for that
product. Every link being checked makes the chain inductively equal to the running
sum, at O(log n) per insert instead of a full `SUM`, and it makes tampering with a
historical row detectable.

**The oversell guard is `CHECK (balance_after_base >= 0)`** on `stock_movements`,
backed by `CHECK (qty_on_hand_base >= 0)` on `products`. Billing 10 when 6 are in
stock raises a constraint error *inside the finalise transaction*, which rolls the
whole bill back. It is refused by the database, not by the prompt and not by a
read-then-write in application code.

**Selling below cost** is caught by a constraint, not a query. `bill_items` carries
`cogs_paise` (the landed cost of the quantity sold, snapshotted) and
`CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)`. The line cannot be
inserted at a loss unless the caller explicitly sets the acknowledgement — the
owner can still clear old stock, but only by saying so. `v_below_cost_sales`
reports what got through, and `v_negative_margin_products` catches the catalogue-
level version. `CHECK (sell_price_paise <= mrp_paise)` refuses the opposite error;
selling above MRP is an offence under the Legal Metrology Act.

**Cost is defined as tax-inclusive landed cost** — what the owner actually paid the
distributor, which is what he means by "cost ₹12". Margin is therefore
`gross − cost`, comparing like with like for a shop that is not claiming input tax
credit. This is flagged as a question for BigMantra (§7).

## 5. Khata: a ledger, not a balance

There is **no balance column anywhere.** `customers` has no `balance_paise`, and a
test asserts that it does not.

`khata_entries` is append-only (`UPDATE` and `DELETE` blocked by trigger). Sign
convention: `delta_paise > 0` means the customer owes the shop more.

| `entry_type` | sign | meaning |
|---|---|---|
| `opening` | + | carried over from the paper book |
| `charge` | + | goods taken on credit |
| `payment` | − | customer settles |
| `adjustment` | ± | write-off or correction — **reason mandatory** |

Balances are derived:
- `v_khata_balance` — `SUM(delta_paise)` per customer.
- `v_khata_running` — per-entry running balance via a window function, which is
  what a khata *statement* needs.

**Entries are created by triggers on `payments`**, so a credit sale physically
cannot be recorded without the ledger moving:
- `mode = 'khata'` on a bill → posts a `charge`.
- a bill-less payment from a named customer → posts a `payment` (settlement).
A partial unique index on `khata_entries(payment_id)` makes a double-post
impossible even if a tool tried.

**"Settling a khata that doesn't exist is impossible at the schema level."** Three
independent guards:
1. `payments.customer_id` and `khata_entries.customer_id` are real FOREIGN KEYs,
   and `db.py` turns `foreign_keys=ON` on **every** connection (SQLite defaults it
   off, per connection, every time — without that line the FK is decorative).
2. `trg_khata_settlement_needs_balance` refuses a settlement when the customer's
   outstanding balance is ≤ 0. Existing customer, nothing owed → refused.
3. `trg_khata_no_silent_overpay` refuses a payment larger than the outstanding
   balance unless `payments.overpay_ack = 1`. Overpayment then becomes a
   *recorded advance* (negative balance = the shop owes the customer), which is
   real, rather than a silent accident.

CHECKs on `payments` make the impossible combinations unrepresentable: khata mode
without a customer, "settling khata with khata", or a payment attached to nothing.

`customers.normalized_name` is **UNIQUE** on purpose. A khata book has one page
per name; two pages headed "Ramesh" is how a shop loses money. Forcing the owner
to disambiguate at creation ("Ramesh Tailor") makes "Ramesh's balance?" a
single-row answer instead of a guess.

## 6. Bills: draft and finalized are structurally different

Not a boolean. The `bills` CHECK constraint gives the two states **different column
sets**:

```sql
(status = 'draft'
     AND invoice_no IS NULL AND finalized_at IS NULL
     AND total_payable_paise IS NULL AND grand_total_paise IS NULL
     AND total_taxable_paise IS NULL AND round_off_paise IS NULL)
OR
(status IN ('finalized','void')
     AND invoice_no IS NOT NULL AND finalized_at IS NOT NULL
     AND total_payable_paise IS NOT NULL AND grand_total_paise IS NOT NULL
     AND total_taxable_paise IS NOT NULL AND round_off_paise IS NOT NULL
     AND tax_treatment IS NOT NULL AND fy IS NOT NULL)
```

Consequences that matter:

- **There is no such thing as "the total of a draft bill."** Code that forgets to
  check status gets a `NULL`, not a plausible-looking number. A draft's working
  figure comes from `v_draft_bill_totals`, whose columns are named
  `provisional_*` so nobody mistakes one for an invoice total.
- **A finalized row cannot exist without an invoice number**, and the NOT NULL
  columns of an invoice cannot be populated except by going through finalise. An
  `is_final` boolean would have permitted a half-finalised row.
- `business_date` is a **generated column**: `date(finalized_at, '+330 minutes')`.
  IST, so "today's sales" for a shop in Pune does not roll over at 05:30 local
  time. It is NULL for drafts, which is correct — a draft has no sale date.

**Lifecycle.** `draft → finalized → void`. A draft is *deleted*, never voided; a
finalized invoice is *voided*, never deleted (GST requires the serial to remain
accounted for). Both directions are enforced by triggers, along with
`trg_bills_finalized_immutable`, which freezes every monetary column and the
invoice number once the bill is finalized.

**Editing.** `bill_items` can only be inserted, updated or deleted while the parent
bill is `draft` (three triggers). `UNIQUE (bill_id, product_id)` means "make it 6
Maggi" *replaces* the line rather than appending a second one — otherwise the
oversell check would see two half-quantities and the invoice would show the item
twice.

**Stock moves only on finalise, and only on finalise.** Two triggers make that
structural rather than conventional: items are editable only on a draft, and
`trg_stock_movement_bill_must_be_final` refuses a `sale` movement whose
`ref_type='bill'` points at a bill that is not `finalized`.

**Finalise must run in this order**, all inside one `transaction()`:

1. allocate the invoice number from `invoice_sequences` (per financial year)
2. insert the `payments` rows
3. `UPDATE bills SET status='finalized', invoice_no=…, totals…`
   — this fires, in one statement: has-items, totals-reconcile,
     payments-reconcile, closed-day and legal-transition checks
4. insert the `sale` rows into `stock_movements`
   — this fires the balance chain and the oversell guard

Any failure at any step rolls the entire thing back, invoice number included.
`tests/test_schema.py::finalize` is the reference implementation of that order.

**Snapshotting.** `bill_items` copies name, HSN, slab, unit price, MRP, pack size
and cost at bill time. When the owner raises the price of atta tomorrow,
yesterday's invoice must still reprint identically — a PDF regenerated from live
product rows would be a *different tax document*, which is not allowed.

**Invoice numbering.** `invoice_sequences(fy, series, next_seq)`. Rule 46(b) of the
CGST Rules requires a unique, consecutive serial of at most 16 characters, per
financial year series. Format `INV/2026-27/00001`. Indian FY runs 1 April –
31 March. The counter is drawn inside the finalise transaction, which is precisely
why writers take the write lock up front — two concurrent finalises must not draw
the same number.

## 7. Idempotency

`idempotency_keys(key PRIMARY KEY, tool_name, request_fingerprint, status,
result_json, error_json, created_at, completed_at)`.

The protocol: the tool layer does
`INSERT … (key, tool_name, fingerprint, 'in_progress')` **inside the same
transaction as the effect it protects**. A redelivered Telegram update hits the
PRIMARY KEY and raises `IntegrityError`; the handler then SELECTs the stored result
and returns it verbatim. **The collision happens in the database**, not in an
application-level "have I seen this before?" check that has a window between the
read and the write.

`request_fingerprint` catches the nastier case: the same key arriving with a
*different* payload. That is a client bug, not a replay, and must be reported
rather than silently answered with the old result.

Defence in depth: `stock_receipts`, `payments`, `bills`, `day_closures` and
`artifacts` each carry their **own** `UNIQUE idempotency_key`. Even if the central
table were bypassed, a redelivered "50 packets of Maggi came in" collides.

## 8. Owner preferences — memory outside the context window

`owner_prefs(owner_id, pref_key, pref_value, value_type, description, updated_at)`,
a first-class table rather than a JSON blob, so a preference is an indexed
single-row lookup on every turn and a tool can enumerate what the shop knows.

`owner_id = '*'` holds shop-wide defaults; a Telegram user id may override.
`v_owner_prefs_effective` resolves the shadowing. Seeded keys:

`shop_name`, `shop_legal_name`, `shop_address`, `shop_gstin`, `shop_state_code`,
`shop_state_name`, `shop_phone`, `invoice_series`, `default_payment_mode`,
`default_brand_atta`, `round_off_invoice_total`, `low_stock_alert`, `language`.

Validation lives in CHECK constraints, not in code that might not run:

- `shop_gstin` must match the real GSTIN shape via GLOB — 2-digit state code,
  10-char PAN, 1 entity digit, `Z`, 1 checksum char. An invoice carrying a
  malformed GSTIN is not a valid tax invoice, so the database refuses to store one.
- `shop_state_code` must be two digits (it drives the CGST/SGST vs IGST decision).
- `default_payment_mode` must be one of the four real modes.

## 9. Concurrency

`db.py` opens every connection with `journal_mode=WAL`, `foreign_keys=ON`,
`busy_timeout=10000`, `synchronous=NORMAL`, `recursive_triggers=OFF`, and
`isolation_level=None` so that *this module*, not the driver's implicit-BEGIN
heuristics, decides when a transaction starts and what kind it is.

**Writers use `BEGIN IMMEDIATE`.** SQLite's default `BEGIN` is deferred: the
transaction starts as a reader and tries to upgrade on first write. If two
connections both read and then both try to upgrade, one gets `SQLITE_BUSY` and
**cannot wait**, because it already holds a read snapshot the other writer needs
to invalidate; the busy handler is bypassed and you get `database is locked`.
`BEGIN IMMEDIATE` takes the write lock at the start, so the second writer *queues*
on `busy_timeout` instead of failing. Two concurrent bill finalisations serialise.

This is solved once, here, rather than in each tool.
`TestConcurrency::test_two_writers_serialize_rather_than_deadlock` runs two threads
doing ten read-then-write stock decrements each against the same SKU and asserts
that no update is lost and that `v_stock_drift` is empty.

`read_only()` is a separate context manager that gives a consistent snapshot
without taking the write lock, so a reporting tool cannot hold the till hostage
while the model thinks.

## 10. Every place a constraint enforces a business rule

| Rule | Where it is enforced |
|---|---|
| Stock cannot go negative | `CHECK (balance_after_base >= 0)`, `CHECK (qty_on_hand_base >= 0)` |
| Stock only changes via a recorded movement | `trg_products_qty_is_ledger_derived` + `_guard` |
| Stock history cannot be rewritten | `trg_stock_movements_no_update` / `_no_delete` |
| The ledger cannot be silently forked | `trg_stock_movement_chain` (balance chain) |
| Stock moves only on finalise | `trg_stock_movement_bill_must_be_final` + draft-only item triggers |
| Cannot sell above MRP | `CHECK (sell_price_paise <= mrp_paise)` |
| Cannot sell below cost unacknowledged | `CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)` |
| Only real GST slabs exist | `CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800,4000))` |
| Inclusive lines must total the quoted price | `CHECK (taxable + cgst + sgst + igst = gross_paise)` |
| One split only (CGST/SGST xor IGST) | `CHECK ((igst_paise = 0) OR (cgst_paise = 0 AND sgst_paise = 0))` |
| Round-off stays within a rupee | `CHECK (round_off_paise BETWEEN -49 AND 50)` |
| Payable is a whole rupee | `CHECK (total_payable_paise % 100 = 0)` |
| Packaged lines are whole packs | `CHECK (qty_base % pack_qty_base = 0)` |
| Loose ⟺ no pack size | `CHECK ((is_loose=1 AND pack_qty_base IS NULL) OR …)` |
| Base unit matches dimension | `CHECK ((dimension='mass' AND base_unit='g') OR …)` |
| Draft ≠ finalized, structurally | the big `bills` status/NULL CHECK |
| Legal status transitions only | `trg_bills_status_transition` |
| A finalized invoice is immutable | `trg_bills_finalized_immutable` |
| A finalized invoice cannot be deleted | `trg_bills_delete_draft_only` |
| A finalized bill cannot be edited | `trg_bill_items_{insert,update,delete}_draft_only` |
| Cannot finalise an empty bill | `trg_bills_finalize_needs_items` |
| Totals must match the lines | `trg_bills_finalize_totals_reconcile` |
| Money in must match money owed | `trg_bills_finalize_payments_reconcile` |
| No back-dating into a closed day | `trg_bills_no_finalize_into_closed_day` |
| One line per product per bill | `UNIQUE (bill_id, product_id)` |
| Invoice numbers are unique | `UNIQUE (invoice_no)` + `invoice_sequences` |
| Khata is append-only | `trg_khata_no_update` / `trg_khata_no_delete` |
| A credit sale always posts to the ledger | `trg_payment_khata_charge` |
| A settlement always posts to the ledger | `trg_payment_khata_settlement` |
| No double-posting from one payment | `UNIQUE INDEX ux_khata_payment` |
| Cannot settle a nonexistent customer | FOREIGN KEY + `foreign_keys=ON` in `db.py` |
| Cannot settle a khata with no balance | `trg_khata_settlement_needs_balance` |
| Cannot silently overpay | `trg_khata_no_silent_overpay` + `overpay_ack` |
| Charges are positive, payments negative | `CHECK` on `khata_entries.delta_paise` |
| Adjustments must have a reason | `CHECK` on `khata_entries` and `stock_movements` |
| Payments are immutable | `trg_payments_no_update` / `_no_delete` |
| khata mode requires a customer and a bill | two CHECKs on `payments` |
| One khata page per customer name | `UNIQUE (normalized_name)` |
| A replay collides at the database | `idempotency_keys.key PRIMARY KEY` + 5 per-table UNIQUE keys |
| GSTIN on an invoice is well-formed | GLOB CHECK on `owner_prefs` |
| A migration cannot be edited after it is applied | checksum in `schema_migrations` |

## 11. Table list

`schema_migrations`, `_guard`, `owner_prefs`, `products`, `product_aliases`,
`stock_receipts`, `stock_movements`, `customers`, `bills`, `bill_items`,
`payments`, `khata_entries`, `invoice_sequences`, `day_closures`,
`idempotency_keys`, `artifacts`.

Views: `v_owner_prefs_effective`, `v_stock_status`, `v_stock_ledger_balance`,
`v_stock_drift`, `v_khata_running`, `v_khata_balance`, `v_bill_hsn_summary`,
`v_draft_bill_totals`, `v_daily_sales`, `v_daily_tender`, `v_below_cost_sales`,
`v_negative_margin_products`, `v_reorder_suggestions`, `v_sku_sales`.

All tables are `STRICT`, so SQLite's type affinity cannot quietly store `'12.50'`
in a `_paise` column.

## 12. Notes for whoever builds the tools on top

- Never `UPDATE products SET qty_on_hand_base` — insert a `stock_movements` row.
  The database will stop you, but knowing why saves a debugging session.
- Never insert a `khata_entries` row for a credit sale or a settlement; the
  `payments` triggers do it. Manual insertion will trip `ux_khata_payment`.
- Follow the finalise order in §6. The reference implementation is
  `tests/test_schema.py::finalize`.
- `product_aliases` is deliberately non-unique. `'atta'` resolves to two SKUs.
  Return both and let the model ask; do not pick one.
- `units.AmbiguousUnitError` is a signal to the model, not an error to swallow.
- Wrap every mutation in `db.transaction()`. Wrap every report in `db.read_only()`.
