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
| `tests/test_{money,gst,units,schema}.py` | 286 domain tests, including two multi-threaded concurrency tests |

**Run it: `python -m kirana.migrate --reset --seed`.** That is the documented and
only supported path. `schema.sql` is migration `0001` and is edited **in place**
rather than stacked with follow-up migrations, because it has never shipped —
there is no deployed database whose history has to be preserved. `migrate.py`
records a checksum of the file, so pointing it at a database created from an
older `schema.sql` raises `MigrationError` instead of quietly diverging. Delete
the file and re-run with `--reset --seed`. Once the schema *does* ship, this
stops being true and every change goes in `src/kirana/migrations/NNNN_*.sql`.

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

Reconciliation invariant, checked on every `compute_bill()`:

```
payable == Σ taxable + Σ cgst + Σ sgst + Σ igst + round_off
payable % 100 == 0        (relaxed only for round_to_rupee=False)
```

`BillTax.assert_reconciles()` **raises `ValueError`; it is not an `assert`.**
`python -O` strips assertions, and a tax engine whose only runtime correctness
check disappears under an interpreter flag is not a tax engine — under `-O` a
deliberately corrupted bill previously passed. `tests/test_gst.py::
TestReconciliationIsEnforced::test_it_still_raises_with_assertions_disabled`
runs the check in a subprocess started with `-O`, having first proved that `-O`
really is in effect. `compute_bill(round_to_rupee=False)` also runs the check now
— only the whole-rupee clause is relaxed. It previously skipped it entirely and
returned a total that the `bills` CHECK then rejected with an unrelated message.

### 2.2a The same arithmetic, enforced at rest

`gst.py` computing correctly is necessary and not sufficient: nothing stopped a
caller writing whatever it liked into `bill_items`. A 0%-slab loose-rice line
carrying ₹9.46 of CGST and ₹9.46 of SGST used to be accepted — it satisfies
`taxable + tax = gross` perfectly well — and would then flow into the HSN
summary, the invoice PDF and GSTR-1.

Every money column on a bill line is now derived by a CHECK. Given
`(qty_base, unit_price_paise, price_basis_base_qty, discount_paise, gst_rate_bp,
price_is_tax_inclusive)`, each of `line_value / gross / taxable / cgst / sgst /
igst / cogs` has exactly one legal value. The formulae are the literal SQL
transcription of `gst.compute_line` and `money.div_round_half_up`, using the
integer identity `round_half_up(a, b) == (2a + b) / (2b)` for non-negative
operands:

```sql
line_value_paise = (2*qty_base*unit_price_paise + price_basis_base_qty)
                   / (2*price_basis_base_qty)
gross_paise      = line_value_paise - discount_paise
taxable_paise    = CASE WHEN price_is_tax_inclusive = 1
                     THEN (2*gross_paise*10000 + (10000+gst_rate_bp))
                          / (2*(10000+gst_rate_bp))
                     ELSE gross_paise END
cgst+sgst+igst   = CASE WHEN price_is_tax_inclusive = 1
                     THEN gross_paise - taxable_paise
                     ELSE (2*gross_paise*gst_rate_bp + 10000) / 20000 END
cgst_paise       = (cgst_paise + sgst_paise + 1) / 2      -- odd paisa to CGST
cogs_paise       = (2*qty_base*cost_paise_snapshot + price_basis_base_qty)
                   / (2*price_basis_base_qty)
```

Two consequences worth naming. `cogs_paise` being derived means the below-cost
guard can no longer be walked past by passing `cogs_paise = 0` — which also used
to hide the line from `v_below_cost_sales`, since that view compares the same two
columns. And `CHECK (unit_price_paise <= mrp_paise_snapshot)` means a line cannot
be priced above MRP; `products` carries the same rule against the live price, but
until now nothing stopped a bill line overriding it.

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
CHECK restricts the column to actual slabs `(0, 25, 300, 500, 1200, 1800, 2800)`,
so "7% GST" cannot be stored at all.

That set is **one regime, not a union of two.** It is the pre-22-September-2025
structure, which is the regime the brief describes and the seed follows (D10).
The 40% demerit rate introduced by that rationalisation is deliberately absent:
28% and 40% have never been simultaneously lawful, so a set containing both would
accept a combination that cannot exist. Switching regime is one line in
`gst.GST_SLABS_BP` plus two CHECKs in `schema.sql`.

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
- **`shop_gstin` is a format-valid placeholder** (`27XXXXX0000X1Z5`), not a real
  registration. It is labelled PLACEHOLDER in its own `description` column so an
  invoice cannot be issued on it by accident without someone seeing the label.
  It is deliberately **not** `27AABCU9603R1ZM`, the sample GSTIN that circulates
  in every tutorial: that one belongs to a real registration and would read as a
  copied credential on an invoice. `XXXXX0000X` is unmistakably synthetic while
  still passing the GLOB format CHECK.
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
- A `BEFORE INSERT` trigger refuses a product **born holding stock**. Without it,
  `INSERT INTO products (…, qty_on_hand_base = 500)` created a row that the read
  path reported as 500 g in stock while the oversell guard, which chains off the
  ledger, said there was none. The brief's `new item:` capability makes that
  reachable from a chat message, so it is closed at the schema level.
- `UPDATE` and `DELETE` on `stock_movements` are blocked outright — append-only.
  Corrections are reversing movements.
- `v_stock_drift` recomputes the balance from the ledger and lists any product
  where the cache disagrees. **It should always be empty**, and the test suite
  asserts that after every scenario.

**How the guard works, and why there is no flag table.** The guard does not ask
*who* is writing — it asks *whether the value you are writing is the value the
ledger says*:

```sql
WHEN NEW.qty_on_hand_base <> COALESCE(
       (SELECT SUM(delta_base) FROM stock_movements WHERE product_id = NEW.id), 0)
```

By the time the `AFTER INSERT ON stock_movements` trigger runs its UPDATE, the new
movement row is already inserted, so the `SUM` includes it and the write is
permitted. Every other writer is proposing a number the ledger does not support.

An earlier revision used a one-row `_guard` flag table that the movement trigger
raised around its own UPDATE. That mechanism worked — a `SIGKILL` mid-transaction
left it clean — but the flag table was itself unprotected: three statements could
raise the flag, set the quantity to anything and lower it again. `_guard` is gone.
The cost of the replacement is a `SUM` over one product's movements per stock
change, indexed by `(product_id, id)`; at kirana volumes that is negligible, and
it is deliberately the *same* expression `v_stock_drift` uses, so the guard and
the drift report cannot disagree about what the ledger says.

**The balance chain, and its one blind spot.** Each movement records
`balance_after_base`, and a `BEFORE INSERT` trigger checks it follows from the
*previous* movement for that product. Every link being checked makes the chain
inductively equal to the running sum, at O(log n) per insert instead of a full
`SUM`.

The blind spot: that trigger compares against the movement with the **highest id**
for the product. A writer supplying an explicit lower rowid therefore satisfies
it and still lands the row in the middle of the chain, where its balance no longer
follows from its actual predecessor. `v_stock_drift` does *not* catch that — the
cache still equals `SUM(delta_base)`. `v_stock_chain_break` recomputes the chain
with a window function and does. Like `v_stock_drift` it must always be empty; a
test deliberately breaks it to prove the view fires, which is what makes the
ledger tamper-**evident** and not merely tamper-resistant.

**The oversell guard is `CHECK (balance_after_base >= 0)`** on `stock_movements`,
backed by `CHECK (qty_on_hand_base >= 0)` on `products`. Billing 10 when 6 are in
stock raises a constraint error *inside the statement that finalises the bill* —
see §6, where the sale movements are written by a trigger on that statement — and
SQLite's default `ON CONFLICT ABORT` unwinds the whole trigger program, so the
bill stays a draft. The surrounding `db.transaction()` then unwinds the invoice
serial and the payment rows. **Both halves are needed** and both are tested; the
statement-level abort alone would leave a burned invoice number behind.

### 4.1 The three guardrails, all structural

The brief's §7 names three: *don't sell below cost, don't delete stock, don't
settle a khata that doesn't exist.* All three are constraints, and the first two
share one shape — an **acknowledgement flag that makes the unwanted row
unrepresentable until someone sets it**.

**Selling below cost.** `bill_items` carries `cogs_paise` (the landed cost of the
quantity sold, derived by CHECK from the cost snapshot — see §2.2a) and
`CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)`. The line cannot be
inserted at a loss unless the caller explicitly sets the acknowledgement — the
owner can still clear old stock, but only by saying so. `v_below_cost_sales`
reports what got through, and `v_negative_margin_products` catches the
catalogue-level version. `CHECK (sell_price_paise <= mrp_paise)` on `products` and
`CHECK (unit_price_paise <= mrp_paise_snapshot)` on `bill_items` refuse the
opposite error; selling above MRP is an offence under the Legal Metrology Act.

**Destroying stock.** `CHECK (delta_base > 0 OR movement_type = 'sale' OR
write_off_ack = 1)`. Any outbound movement that is not a sale — damage, expiry, a
negative stocktake adjustment — needs `write_off_ack = 1`. A sale is excluded
because it is acknowledged by the bill. This used to be pure convention ("there
is no delete-stock tool"), which sat oddly next to two structural siblings; it now
matches them. Note there is also no way to *delete* a movement: the append-only
triggers make a correction a reversing row.

**Settling a khata that doesn't exist.** §5.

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

### 5.1 The four — and only four — ways a row gets into the ledger

| # | Case | Shape | Written by |
|---|---|---|---|
| 1 | credit sale | `charge`, `payment_id` and `bill_id` NOT NULL | `trg_payment_khata_charge` only |
| 2 | settlement | `payment`, `payment_id` NOT NULL | `trg_payment_khata_settlement` only |
| 3 | **ad-hoc charge** | `charge`, no payment, no bill, reason **and** idempotency key mandatory | a tool, directly |
| 4 | opening / adjustment | reason mandatory | a tool, directly |

Cases 1 and 2 are created **by triggers on `payments`**, so a credit sale
physically cannot be recorded without the ledger moving, and a settlement always
has a tender row behind it — `CHECK (entry_type <> 'payment' OR payment_id IS NOT
NULL)` means money can never leave the khata without appearing in the day's
cash/UPI split. A partial unique index on `khata_entries(payment_id)` makes a
double-post impossible. `CHECK (bill_id IS NULL OR payment_id IS NOT NULL OR
entry_type = 'adjustment')` means a hand-written `charge` cannot forge a bill
link; the exception is the reversing adjustment a void writes.

**Case 3 is the brief's literal `put ₹500 on Ramesh's credit`, and it previously
had no sanctioned path.** `payments` refuses `mode='khata'` without a `bill_id`
(that combination means "settling khata with khata"), and the docs said "never
insert `khata_entries` directly" while the schema accepted it — unconstrained,
un-reasoned and with no replay protection. Rather than write a prohibition
nothing enforced, the ad-hoc charge is now a **first-class constrained event**:
goods went out on the book with no invoice cut, which is an entirely normal
kirana thing to do. It must carry a reason and its own `idempotency_key` (UNIQUE),
because it is a mutating operation reachable straight from a Telegram message and
a redelivery has to collide at the database. Alternatives considered and why not,
in DECISIONS.md **D16**.

**A closed khata page refuses new credit but always accepts payment.**
`trg_khata_no_charge_to_inactive` blocks `charge` and `opening` for a customer
with `is_active = 0`; settlements are untouched. Deactivating a page means "no
more credit", not "the debt is forgiven", and a customer must be able to pay off
an account that has been closed to further borrowing.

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

**The refusal has to say the right thing, too.** Guard 1 and guard 2 answer
opposite questions, and until recently the wrong one won. SQLite runs the AFTER
INSERT triggers on `payments` — and therefore the settlement check on
`khata_entries` — before the FK violation on `payments.customer_id` surfaces, so
"Ramesh paid ₹300" when there is no Ramesh was refused with *"customer has no
outstanding khata balance to settle"*. A model reading that would tell the owner
"Ramesh has nothing outstanding", which is the opposite of the truth.
`trg_payments_customer_must_exist` is a BEFORE trigger, so it now runs first and
says `"no such customer; open a khata page for them first"`. The FK remains as
the backstop.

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
     AND invoice_no IS NULL AND finalized_at IS NULL AND voided_at IS NULL
     AND fy IS NULL AND tax_treatment IS NULL
     AND total_payable_paise IS NULL AND grand_total_paise IS NULL
     AND total_taxable_paise IS NULL AND round_off_paise IS NULL
     AND total_cgst_paise IS NULL AND total_sgst_paise IS NULL
     AND total_igst_paise IS NULL AND total_discount_paise = 0)
OR
(status IN ('finalized','void')
     AND invoice_no IS NOT NULL AND finalized_at IS NOT NULL
     AND total_payable_paise IS NOT NULL AND grand_total_paise IS NOT NULL
     AND total_taxable_paise IS NOT NULL AND round_off_paise IS NOT NULL
     AND total_cgst_paise IS NOT NULL AND total_sgst_paise IS NOT NULL
     AND total_igst_paise IS NOT NULL
     AND tax_treatment IS NOT NULL AND fy IS NOT NULL)
```

**Every** money column is listed on both sides, which was not previously true.
The draft branch omitted the CGST/SGST/IGST and discount totals, so a draft could
sit there carrying bogus tax that no reader would question. And the finalized
branch omitted the component totals' NOT NULL, which mattered for more than
tidiness: `trg_bills_finalize_totals_reconcile` compares with `<>`, and
`NULL <> x` is `NULL` rather than true, so a NULL component total slipped past the
entire reconciliation check.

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

### 6.1 Finalise: three steps, and the stock step is not one of them

```
1. allocate the invoice number from invoice_sequences (per financial year)
2. insert the payments rows
3. UPDATE bills SET status='finalized', invoice_no=…, totals…
```

All inside one `db.transaction()`. **There is no step 4.** Step 3 fires, in a
single statement: has-items, totals-reconcile, payments-reconcile, closed-day,
legal-transition — *and* `trg_bills_finalize_moves_stock`, which derives the
`sale` movements from `bill_items` and inserts them.

This used to be a four-step convention with the stock step done by the caller,
and nothing tied `bill_items` to `stock_movements`. Three failures were reachable
by a caller that got it wrong, and **`v_stock_drift` catches none of them**,
because in all three the cache and the ledger agree with each other and are wrong
relative to the bill:

| Failure | Then | Now |
|---|---|---|
| (a) skip the stock step | a finalized tax invoice for goods that never left the shelf | unrepresentable — the trigger *is* the step |
| (b) run it twice | stock double-decrements | `ux_stock_movement_bill_sale`, a partial UNIQUE on `(ref_id, product_id)` |
| (c) post the wrong quantity | accepted silently | `trg_stock_movement_sale_matches_bill_line` |

Plus the hole that made the "must be final" trigger opt-in: it only fired when
`ref_type = 'bill'`, so a `sale` movement with `ref_type` NULL and no bill
anywhere walked straight past it and moved real stock.
`CHECK (movement_type NOT IN ('sale','sale_reversal') OR (ref_type = 'bill' AND
ref_id IS NOT NULL))` closes it. Together, these hit hard parts #2 (oversell), #4
(multi-turn bills) and #5 (idempotency) at once.

`UNIQUE (bill_id, product_id)` on `bill_items` guarantees each product appears at
most once on a bill, which is why the trigger can read `products.qty_on_hand_base`
inside its `INSERT … SELECT` without racing the per-row `AFTER INSERT` trigger
that updates it.

**Rollback, precisely.** The oversell `CHECK` fires on a row inserted *by a
trigger*. SQLite's default `ON CONFLICT ABORT` undoes the whole statement
including the trigger program, so the bill stays a `draft`. It does **not** undo
the transaction — the invoice serial drawn in step 1 and the payment rows from
step 2 are unwound by `db.transaction()` catching the exception. Both halves are
required, and both are asserted in
`TestFinalizeMovesStock::test_an_oversell_rolls_the_entire_finalize_back`.

**Voiding is symmetrical.** `UPDATE bills SET status='void', voided_at=…,
void_reason=…` fires `trg_bills_void_returns_stock`, which writes the
`sale_reversal` rows from the same `bill_items`. There is a matching partial
UNIQUE index and the same quantity-matching trigger, and
`trg_stock_movement_reversal_bill_must_be_void` refuses a reversal against a bill
that is not void. The caller writes no movements here either.

`tests/test_schema.py::finalize` and `::void` are the reference implementations.

**A failed finalise leaves the draft alone, on purpose.** It stays editable, it
keeps its lines, and nothing reaps it. **A draft is not a stock reservation** —
the goods are still sellable to whoever walks in next, which is correct for a
counter where the customer standing in front of you wins. So an abandoned draft
costs nothing, and auto-expiring one would silently delete work in progress.
`v_stale_drafts` surfaces them with an age so the owner can be *told* ("you have
a bill open from Tuesday") and decide.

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
result_json, error_json, created_at, lease_expires_at, completed_at)`.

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

Defence in depth: `stock_receipts`, `payments`, `bills`, `day_closures`,
`artifacts` and `khata_entries` each carry their **own** `UNIQUE
idempotency_key`. Even if the central table were bypassed, a redelivered "50
packets of Maggi came in" collides.

### 7.1 `in_progress` has a lease, and a written-down reclaim rule

Under the protocol above an `in_progress` row is never *committed*: it is
inserted and moved to a terminal state inside one transaction, and if that
transaction rolls back the row goes with it. So a **visible** `in_progress` row
means exactly one of two things — a writer is holding the write lock right now, or
a process died mid-transaction and left debris.

The second case used to be unrecoverable. Every replay collided on the primary key
and found nothing to return: a permanently wedged key. Two options were on the
table — drop `'in_progress'` from the enum entirely (since it is unreachable in a
committed state, arguably it should not be storable), or keep it and make it
reclaimable. **Kept**, because the state carries information worth having: it lets
the tool layer distinguish "an identical request is running right now, wait" from
"the last attempt crashed, retry". Deleting it would collapse those two into one.

So it carries a lease. `lease_expires_at` defaults to `now + 300 seconds`, far
longer than any transaction in this system. Past the lease the row is reclaimable:
`DELETE` it and re-insert. `v_idempotency_stale` lists exactly the rows that rule
applies to, so the reclaim is a **query, not a convention**. Anything
`in_progress` that is *not* in that view means a writer is genuinely working.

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

A second test, `test_two_concurrent_finalises_do_not_share_an_invoice_number`,
runs the billing path: two threads cutting five one-line bills each against the
same SKU, asserting ten distinct invoice serials, an exact stock decrement, and
both audit views empty.

`read_only()` is a separate context manager that gives a consistent snapshot
without taking the write lock, so a reporting tool cannot hold the till hostage
while the model thinks.

### 9.1 Transaction *kind*, not just "am I in one"

Both context managers nest, and both used to decide that by looking at
`conn.in_transaction` alone. That made `transaction()` inside `read_only()`
succeed, write nothing, raise nothing and roll back silently — the writes joined
the read snapshot's transaction and `read_only()` rolled it back on exit, while
the caller was told the write had happened. Silent data loss on a path reporting
success is the worst failure mode in the file.

The connection now carries the kind of the outermost block
(`db.Connection.kirana_tx_kind`, a thin `sqlite3.Connection` subclass installed as
the connection factory — `sqlite3.Connection` itself takes neither attributes nor
weak references). Rules:

- write inside write → flattens, commits once
- read inside write → allowed; a mutating tool reads its own uncommitted work
- **write inside read → `TransactionKindError`**
- either inside a transaction this module did not open → `TransactionKindError`,
  because the kind is unknown and cannot be safely joined

### 9.2 One connection per thread *per database path*

`get_connection(path)` used to ignore `path` entirely and hand back whatever
connection the thread had opened first. A tool or test pointed at a second
database silently read the first one. The cache is now keyed by the resolved
absolute path, so two different files are two connections and two spellings of
one file are one connection.

## 10. Every place a constraint enforces a business rule

Every row below was checked against the code, and several were removed or
reworded because the claim was stronger than what was enforced. Where a rule is
enforced by a *convention* rather than a constraint, it says so.

**Stock**

| Rule | Where it is enforced |
|---|---|
| Stock cannot go negative | `CHECK (balance_after_base >= 0)`, `CHECK (qty_on_hand_base >= 0)` |
| Stock only changes via a recorded movement | `trg_products_qty_is_ledger_derived` — compares the proposed value against `SUM(delta_base)`, so there is no flag to forge |
| A new product cannot be born holding stock | `trg_products_qty_starts_at_zero` |
| Stock history cannot be rewritten | `trg_stock_movements_no_update` / `_no_delete` |
| The ledger cannot be forked at insert time | `trg_stock_movement_chain` (balance chain) |
| …and a chain break that gets in is *visible* | `v_stock_chain_break`, must be empty |
| Cache and ledger cannot diverge | `v_stock_drift`, must be empty |
| Destroying stock needs acknowledgement | `CHECK (delta_base > 0 OR movement_type='sale' OR write_off_ack = 1)` |
| An unexplained adjustment is refused | `CHECK (movement_type <> 'adjustment' OR reason <> '')` |

**The bill, and stock moving with it**

| Rule | Where it is enforced |
|---|---|
| Finalising *is* the stock decrement | `trg_bills_finalize_moves_stock` derives the `sale` rows from `bill_items` inside the status flip |
| Voiding *is* the stock return | `trg_bills_void_returns_stock` |
| A sale cannot be posted twice for a bill line | `ux_stock_movement_bill_sale` (partial UNIQUE) |
| A reversal cannot be posted twice | `ux_stock_movement_bill_reversal` |
| A sale must move exactly what the invoice says | `trg_stock_movement_sale_matches_bill_line` |
| A sale must name its bill (no `ref_type` NULL escape) | `CHECK (movement_type NOT IN ('sale','sale_reversal') OR (ref_type='bill' AND ref_id IS NOT NULL))` |
| Stock moves only on finalise | `trg_stock_movement_bill_must_be_final` + draft-only item triggers |
| Stock returns only on void | `trg_stock_movement_reversal_bill_must_be_void` |
| Draft ≠ finalized, structurally | the big `bills` status/NULL CHECK — every money column on both sides |
| A draft carries no tax, no discount, no FY | the draft branch of that CHECK |
| Legal status transitions only | `trg_bills_status_transition` |
| A finalized invoice is immutable | `trg_bills_finalized_immutable` |
| A finalized invoice cannot be deleted | `trg_bills_delete_draft_only` |
| A finalized bill cannot be edited | `trg_bill_items_{insert,update,delete}_draft_only` |
| Cannot finalise an empty bill | `trg_bills_finalize_needs_items` |
| Totals must match the lines | `trg_bills_finalize_totals_reconcile` |
| Money in must match money owed | `trg_bills_finalize_payments_reconcile` |
| No back-dating into a closed day | `trg_bills_no_finalize_into_closed_day` |
| One line per product per bill | `UNIQUE (bill_id, product_id)` |
| Invoice numbers are unique | `UNIQUE (invoice_no)` + `invoice_sequences` drawn under the write lock |

**Money and GST**

| Rule | Where it is enforced |
|---|---|
| Line value follows from qty × price | `CHECK (line_value_paise = (2·qty·price + basis) / (2·basis))` |
| Taxable value is backed out of the MRP correctly | `CHECK` on `taxable_paise`, with the inclusive/exclusive branch |
| Line tax follows from the slab | `CHECK (cgst+sgst+igst = …)` — a 0% line cannot carry tax |
| The odd paisa goes to CGST | `CHECK (igst_paise <> 0 OR cgst_paise = (cgst+sgst+1)/2)` |
| COGS follows from cost × qty | `CHECK (cogs_paise = (2·qty·cost + basis) / (2·basis))` |
| Cannot sell above MRP | `CHECK (sell_price_paise <= mrp_paise)` on `products`, `CHECK (unit_price_paise <= mrp_paise_snapshot)` on `bill_items` |
| Cannot sell below cost unacknowledged | `CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)` |
| Only real GST slabs exist | `CHECK (gst_rate_bp IN (0,25,300,500,1200,1800,2800))` |
| Inclusive lines total the quoted price | `CHECK (taxable + cgst + sgst + igst = gross_paise)` |
| One split only (CGST/SGST xor IGST) | `CHECK ((igst_paise = 0) OR (cgst_paise = 0 AND sgst_paise = 0))` |
| Round-off stays within a rupee | `CHECK (round_off_paise BETWEEN -49 AND 50)` |
| Payable is a whole rupee | `CHECK (total_payable_paise % 100 = 0)` |
| A bill that does not reconcile raises | `BillTax.assert_reconciles()` — `ValueError`, survives `python -O` |

**Units**

| Rule | Where it is enforced |
|---|---|
| Packaged lines are whole packs | `CHECK (qty_base % pack_qty_base = 0)` |
| Loose ⟺ no pack size | `CHECK ((is_loose=1 AND pack_qty_base IS NULL) OR …)` |
| Base unit matches dimension | `CHECK ((dimension='mass' AND base_unit='g') OR …)` |
| Pricing basis matches packaging | `CHECK (is_loose=0 AND basis=pack_qty_base) OR (is_loose=1 AND basis IN (1,1000))` |

**Khata**

| Rule | Where it is enforced |
|---|---|
| Khata is append-only | `trg_khata_no_update` / `trg_khata_no_delete` |
| No stored balance to drift | there is no balance column; a test asserts it |
| A credit sale always posts to the ledger | `trg_payment_khata_charge` |
| A settlement always posts to the ledger | `trg_payment_khata_settlement` |
| A settlement always has a tender row behind it | `CHECK (entry_type <> 'payment' OR payment_id IS NOT NULL)` |
| A hand-written charge cannot forge a bill link | `CHECK (bill_id IS NULL OR payment_id IS NOT NULL OR entry_type='adjustment')` |
| An ad-hoc charge must say why and carry a key | `CHECK (entry_type <> 'charge' OR payment_id IS NOT NULL OR (bill_id IS NULL AND reason <> '' AND idempotency_key IS NOT NULL))` |
| No double-posting from one payment | `UNIQUE INDEX ux_khata_payment` |
| Cannot settle a nonexistent customer | `trg_payments_customer_must_exist` (correct message) + FOREIGN KEY + `foreign_keys=ON` in `db.py` |
| Cannot settle a khata with no balance | `trg_khata_settlement_needs_balance` |
| Cannot silently overpay | `trg_khata_no_silent_overpay` + `overpay_ack` |
| A closed page takes no new credit | `trg_khata_no_charge_to_inactive` (settlement still allowed) |
| Charges are positive, payments negative | `CHECK` on `khata_entries.delta_paise` |
| Adjustments and openings must have a reason | `CHECK` on `khata_entries`; same for `stock_movements` adjustments |
| Payments are immutable | `trg_payments_no_update` / `_no_delete` |
| khata mode requires a customer and a bill | two CHECKs on `payments` |
| One khata page per customer name | `UNIQUE (normalized_name)` |

**Everything else**

| Rule | Where it is enforced |
|---|---|
| A replay collides at the database | `idempotency_keys.key PRIMARY KEY` + 6 per-table UNIQUE keys |
| A wedged `in_progress` key is reclaimable | `lease_expires_at` + `v_idempotency_stale` |
| A `succeeded`/`failed` row carries its payload | two CHECKs on `idempotency_keys` |
| GSTIN on an invoice is well-formed | GLOB CHECK on `owner_prefs` |
| A `sku` preference names a real SKU | `trg_owner_prefs_sku_exists_{insert,update}` |
| A write cannot vanish into a read snapshot | `db.transaction()` raises `TransactionKindError` |
| A migration cannot be edited after it is applied | checksum in `schema_migrations` |
| No float can reach a money or stock column | every table is `STRICT`; see the note in §12 |

**Enforced by convention, not by a constraint** — listed so the table is honest:

- The *reason text* on an adjustment or write-off is mandatory but not
  meaningful; `'x'` satisfies the CHECK. Judging the reason is the model's job.
- `products.cost_paise` is not snapshotted anywhere except onto a bill line, so
  changing it re-bases future margin reporting. That is intended, but nothing
  stops a careless update.
- `owner_prefs` values other than `shop_gstin`, `shop_state_code`,
  `default_payment_mode` and the `sku` type are free text.

## 11. Table list

`schema_migrations`, `owner_prefs`, `products`, `product_aliases`,
`stock_receipts`, `stock_movements`, `customers`, `bills`, `bill_items`,
`payments`, `khata_entries`, `invoice_sequences`, `day_closures`,
`idempotency_keys`, `artifacts`. (There is no `_guard` table any more — §4.)

Views: `v_owner_prefs_effective`, `v_stock_status`, `v_stock_ledger_balance`,
`v_stock_drift`, **`v_stock_chain_break`**, `v_khata_running`, `v_khata_balance`,
`v_bill_hsn_summary`, `v_draft_bill_totals`, **`v_stale_drafts`**,
**`v_idempotency_stale`**, `v_daily_sales`, `v_daily_tender`,
`v_below_cost_sales`, `v_negative_margin_products`, `v_reorder_suggestions`,
`v_sku_sales`.

Three of those are **audit views that must always be empty**: `v_stock_drift`,
`v_stock_chain_break`, and `v_negative_margin_products` (the last one only in a
healthy catalogue). The test suite asserts the first two after every scenario.

## 12. Notes for whoever builds the tools on top

- Never `UPDATE products SET qty_on_hand_base` — insert a `stock_movements` row.
  The database will stop you, but knowing why saves a debugging session.
- **Do not write `stock_movements` rows for a bill.** Finalise and void write
  them from triggers; a caller that also writes them collides on
  `ux_stock_movement_bill_sale`. Finalise is three steps — §6.1. The reference
  implementations are `tests/test_schema.py::finalize` and `::void`.
- Never insert a `khata_entries` row for a credit sale or a settlement; the
  `payments` triggers do it, and the schema now refuses the hand-written
  versions. The one entry a tool *does* write directly is the **ad-hoc charge**
  (§5.1), which must carry a reason and an idempotency key, plus `opening` and
  `adjustment`, which must carry a reason.
- Any outbound stock movement that is not a sale needs `write_off_ack = 1`, which
  should come from an owner confirmation, not a default.
- `bills.finalized_by` is optional; if you set it in the finalise UPDATE it
  becomes the `actor` on the sale movements. Otherwise `owner_id` is used.
- `product_aliases` is deliberately non-unique. `'atta'` resolves to two SKUs.
  Return both and let the model ask; do not pick one.
- `units.AmbiguousUnitError` is a signal to the model, not an error to swallow.
- Wrap every mutation in `db.transaction()`. Wrap every report in
  `db.read_only()`. **Never open a `transaction()` inside a `read_only()`** — it
  raises `TransactionKindError` now, but the fix is to restructure so the write
  is the outer block, not to catch it.

**On floats arriving from JSON tool arguments.** All tables are `STRICT`, so
SQLite's type affinity cannot quietly store `'12.50'` in a `_paise` column. STRICT
does, however, accept a REAL that is losslessly an integer: `12.0` into an
`INTEGER` column is stored as `12`, while `12.5` raises *"cannot store REAL value
in INTEGER column"*. JSON tool arguments arrive as floats, so this is the
behaviour you want — an integral float is the same number and a fractional one is
a bug — but it is worth knowing that the guard is "losslessly integral", not
"is an `int`". Normalise at the tool boundary if you want the failure to carry a
better message than SQLite's.
