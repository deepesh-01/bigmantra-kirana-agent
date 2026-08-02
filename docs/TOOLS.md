# The capability surface

28 tools: 27 across 6 skills, plus `read_skill` outside them. This document says what each one is, **why it is that
size**, and **what it refuses**. The reasoning is the deliverable; the code is
in `src/kirana/tools/`.

Two sentences that govern everything below:

> **A tool is one meaningful state change or one meaningful question, with the
> business rule enforced inside it.** The model decides the sequence.
>
> **Tools refuse with structured, explainable errors; the model turns refusals
> into human sentences and clarifying questions.** Never the reverse.

---

## 1. How thin, and where the joints are

The failure the brief names is a tool like `handle_billing_request(text)` — the
model becomes a passenger and the reasoning moves into our code. The opposite
failure, `get_column(table, id, name)`, drowns the model in round trips. The
question is where the joints go.

We put them where a **shopkeeper** would see a distinct act:

| joint | why it is a joint |
|---|---|
| resolving words → SKUs | it can be *ambiguous*, and only the model can ask |
| opening a draft | it creates durable state that outlives the message |
| putting things on the draft | it is where price, tax and the below-cost guard land |
| finalizing | it is the one transaction that moves money and stock |
| the khata | a different book entirely; it never touches stock |
| closing the day | irreversible, and distinct from *asking* about the day |

Three deliberate consequences:

**Batching is not coarsening.** `find_products` takes a *list* of queries and
`add_bill_lines` takes a *list* of lines, because "2kg sugar, 1 atta, 4 Maggi,
1 butter" is one act at the counter. The model still chose every SKU and every
quantity; only the round trips collapsed. A tool is coarse when it *takes over
reasoning*, not when it takes a list.

**Mutating tools address products by `sku_code`, never by free text.** You
cannot bill "atta". You must have called `find_products` and chosen. That single
rule is most of the grounding story: there is no code path by which an invented
product reaches the ledger.

**There is no `price_bill` tool.** Every draft read and every draft write
returns the fully priced draft with the per-line tax breakup. A separate pricing
call would be a third path to the same numbers and an invitation to quote a
stale one.

## 2. Skills, and why the boundaries fall there

A **skill** here is a playbook: a short procedural note in
`.claude/skills/kirana-*/SKILL.md` telling the model how to compose tools for a
recurring situation. A **tool** is an executable capability with a rule inside
it. The test that separates them:

> **If deleting it can make the books wrong, it is a tool, not a skill.**

Skills are prompt material, and prompt material cannot be a guard. Delete all
six playbooks and the store stays correct — it just asks worse questions. A test
(`test_tools_surface.py::TestSkillFiles::test_a_skill_carries_no_enforcement`)
holds that line.

There is a second rule, and it took an audit to find:

> **A skill file may state behaviour. It may not state a fact about the
> catalogue.**

A skill body reaches the model through `read_skill`, which is a *tool result* —
and the system prompt's grounding rule is "if you have not seen it in a tool
result this turn, you do not know it". So a price written into a playbook is a
price the model is licensed to quote without ever calling `find_products`. The
billing playbook carried four such facts, all of them exact matches for the seed
and all correct on the day they were written; the day the owner changes a price
they become confidently wrong and nothing fails.
`TestSkillFilesCarryNoCatalogueFacts` now greps every playbook for a money
figure or a slab percentage sitting next to a word the real catalogue answers
to. See D120.

| skill | tools | boundary |
|---|---|---|
| **inventory** | `find_products` `get_stock_ledger` `get_low_stock` `list_catalogue` `receive_stock` `add_product` `adjust_stock` | the catalogue and the stock ledger |
| **billing** | `open_bill` `get_draft_bill` `add_bill_lines` `remove_bill_lines` `discard_draft` `finalize_bill` `void_bill` | one transaction with one customer |
| **khata** | `find_customers` `create_customer` `record_khata_charge` `record_khata_payment` `get_khata_statement` | the credit book; never touches stock |
| **reporting** | `get_sales_summary` `get_gst_summary` `close_day` | reading the day, and ending it |
| **documents** | `create_invoice_pdf` `create_analysis_deck` `list_artifacts` | data assembly; rendering is a separate package |
| **preferences** | `get_preferences` `set_preference` | memory outside the context window |
| **meta** | `read_skill` | progressive disclosure of the playbooks |

### Why is `finalize_bill` in billing when it moves stock?

Because the invoice write and the stock decrement **must be one transaction**,
and two tool calls are two transactions with a window between them. If billing
called an inventory `decrement_stock` tool, an oversell would have to be caught
after the invoice serial was already allocated, or the serial would have to be
allocated after the stock moved — both of which leave a state the books cannot
explain.

It is actually stronger than that. The stock movements are not written by the
tool at all: `trg_bills_finalize_moves_stock` derives them from `bill_items`
inside the same `UPDATE` that flips the status. So `finalize_bill` is three
steps — allocate the serial, insert the payments, flip the status — and there is
no fourth step a caller can forget, repeat, or size wrongly. The oversell
`CHECK` fires *inside that UPDATE*, unwinding the statement, and the surrounding
`BEGIN IMMEDIATE` transaction unwinds the serial and the payments with it.

### Why is `close_day` not part of `get_sales_summary`?

The brief writes them as one capability: *"Daily close: `today's sales?` /
`close the day`"*. They are opposite in kind. One is a question; the other
writes a `day_closures` row after which a trigger refuses to date any bill into
that day. Merging them would let an owner lock the books by asking how the day
went. Splitting them makes the model choose, which is exactly the sort of
decision it should be making.

### Why is the ad-hoc khata charge in khata and not billing?

`put ₹500 on Ramesh's credit` names no goods. Fabricating a one-line bill for it
would allocate an invoice serial and create a tax liability against a number the
owner just said out loud. It is a ledger entry, and it says so in the reply:
*"credit only, nothing taken off stock."*

---

## 3. Where each business rule is enforced

Nothing in this table is enforced in a prompt. The "enforced at" column is the
innermost thing that says no; the tool's job is to turn that into a sentence.

| rule | enforced at | tool refusal |
|---|---|---|
| stock cannot go negative | `CHECK (balance_after_base >= 0)`, inside the finalize `UPDATE` | `OVERSELL_REFUSED` |
| stock only moves via the ledger | `trg_products_qty_is_ledger_derived` | `CONSTRAINT_VIOLATION` |
| stock moves only on finalize | `trg_bills_finalize_moves_stock` + draft-only item triggers | — (structural) |
| stock cannot be deleted | no such tool; `CHECK (delta_base > 0 OR movement_type='sale' OR write_off_ack=1)` | `STOCK_WRITE_OFF` |
| below-cost sale | `CHECK (gross_paise >= cogs_paise OR below_cost_ack = 1)` | `BELOW_COST` |
| `cogs_paise` cannot be faked | `CHECK (cogs_paise = round(qty × cost_snapshot / basis))` | `CONSTRAINT_VIOLATION` |
| above-MRP sale | `CHECK (unit_price_paise <= mrp_paise_snapshot)`; tool pre-check for the message | `ABOVE_MRP` |
| GST maths | `kirana.gst.compute_line/compute_bill`, re-derived by CHECKs at rest | `CONSTRAINT_VIOLATION` |
| tender must equal the bill | `trg_bills_finalize_payments_reconcile` + `_resolve_payments` | `TENDER_MISMATCH` |
| unknown customer | resolved in the tool (see below) | `UNKNOWN_CUSTOMER` |
| khata with nothing outstanding | `trg_khata_settlement_needs_balance` | `KHATA_NO_BALANCE` |
| silent overpayment | `trg_khata_no_silent_overpay` + `overpay_ack` | `KHATA_OVERPAY` |
| credit limit | `finalize_bill`, against `customers.credit_limit_paise` | `CREDIT_LIMIT` |
| one khata page per name | `UNIQUE (customers.normalized_name)` | `DUPLICATE_CUSTOMER` |
| no sale into a closed day | `trg_bills_no_finalize_into_closed_day` | `DAY_CLOSED` |
| a finalized invoice is immutable | `trg_bills_finalized_immutable`, `trg_bill_items_*_draft_only` | `BILL_NOT_DRAFT` |
| a real GST slab only | `CHECK (gst_rate_bp IN (…))` + `parse_slab_arg` | `NOT_A_GST_SLAB` |
| replay does not re-apply | `idempotency_keys.key PRIMARY KEY`, inside the effect's transaction | replay, or `IDEMPOTENCY_KEY_REUSED` |
| two writers do not corrupt stock | `BEGIN IMMEDIATE` in `db.py` | `BUSY` if the queue times out |
| one "yes" authorises one act | `confirmations.nonce` spent by `UPDATE … WHERE redeemed_at IS NULL`, in the effect's transaction | the guard's own code, with `token_check` saying "already used" |
| the owner is asked before an override | the issuing `turn_key` on the nonce row must differ from the redeeming one | the guard's own code, with `token_check` saying "has not answered it yet" |
| the day's books are locked deliberately | `close_day` + a `day_close` token bound to the day's figures | `CONFIRMATION_REQUIRED` |
| an issued invoice is unwound deliberately | `void_bill` + a `void_invoice` token bound to the payable and khata | `CONFIRMATION_REQUIRED` |
| a remembered note is never a shop fact | `ToolContext.prefs()` excludes `note_*`; only `notes()` returns them | — (structural) |
| a GSTIN on an invoice is well-formed | `CHECK (pref_value GLOB …)` on `owner_prefs` | `INVALID_ARGUMENT`, translated from the CHECK's own text |
| an argument outside its declared closed set | `validate_arguments`, in `dispatch`, before the transaction opens | `INVALID_ARGUMENT` naming the valid values |

### The schema is a constraint, not advice

Every tool declares a JSON Schema, and for most of this project's life that
schema was **read by the model and enforced by nobody**. The in-process MCP
server hands `args` straight through; there is no validating proxy between the
model and `spec.fn`. So an `enum` was a comment, and each tool either re-checked
its own closed set by hand or fell through to a default.

Four of the six enum-valued arguments did not re-check, and each failed
*quietly*, which is the one failure mode this system is otherwise free of:

| argument | declared | what an unrecognised value did |
|---|---|---|
| `add_bill_lines.lines[].mode` | `set` / `increase` | became `set`. `mode="add"` — the most likely wrong value, because the tool is called *add*\_bill_lines — turned "two more Maggi" into "make it two Maggi", with `ok: true` |
| `adjust_stock.movement` | `damage` / `expiry` / `adjustment` / `return_in` | became `adjustment`, flipping a `return_in` (stock **in**) into a write-off (stock **out**) |
| `list_artifacts.kind` | four artifact kinds | returned `{"artifacts": [], "count": 0}` — a false statement about the shop, which the model relays as "you have no invoices" |
| `add_product.sold_by` | `kg` / `l` / `piece` | raised `KeyError` and reached the model as `INTERNAL_ERROR`, "a fault in the till software", blaming us for an argument mistake |

`kirana.tools.validate.validate_arguments` runs in `dispatch`, next to the
`required` check it is a sibling of, and enforces three things from the schema
the tool already declared:

* **`enum`** — outside the set, the tool would have to guess, and guessing is
  the failure.
* **`minimum`** on integers — `list_catalogue(page_size=0)` used to clamp to 1
  silently, so the model asked for one thing, got another, and had nothing
  telling it so.
* **`additionalProperties: false`** — an unknown key is nearly always a
  near-miss on a real one (`"Mode"` for `"mode"`), and dropping it silently
  re-creates the same defect through a typo.

**Why in `dispatch` rather than in each tool.** Two tools already validated
their own closed sets by hand; four did not. That distribution *is* the
argument. A rule written per tool is only ever true of the tools somebody
remembered, and the audit that found this found it in the tool on the multi-turn
billing path the brief tests directly. Enforcing from the schema covers every
enum **by construction**, including ones not written yet — and
`TestTheSchemaIsBinding::test_every_declared_closed_set_is_enforced` is
parametrized over a walk of every schema in the registry, so an enum added
tomorrow to a tool written tomorrow is covered without anyone remembering to add
a test.

**What it deliberately is not.** It is not a JSON Schema validator and must not
become one. `type` is not enforced: `bill_id` is declared `string` and passed as
an `int` by the model, the harness and half the suite, and every tool that takes
one coerces. Refusing those would turn working calls into refusals and gain
nothing, because an `int` bill id has exactly one meaning. Only the checks whose
absence changes *meaning* are enforced.

**Normalisation vs refusal.** Whitespace and letter case are normalised;
anything else refuses. `"Increase"` resolves to exactly one member of the set —
nothing is being guessed, so a round trip buys no safety — and the normalised
value is written back into `args` *before* the idempotency key is derived, so
`"Increase"` and `"increase"` are one call rather than two. `"add"` resolves to
none of them, and there is no honest way to choose between `set` and `increase`,
so the tool says so and the model calls again. Case-folding applies only when it
lands on a single member.

### A description says what shape goes in, never what a value would be

`registry._bind` is `@sdk_tool(spec.name, spec.description, spec.schema)`. Every
one of these strings is therefore in the model's context **on every turn**, next
to the system prompt and re-sent with it. That is the same arithmetic D202 used
to move the tool-name rule out of the skill files and into the prompt — *a rule
read once loses to text re-read every turn* — and it cuts both ways: a schema
that demonstrates a value is demonstrating it every turn.

It was not hypothetical. `receive_stock` used to declare:

```python
"cost_rupees": string("New landed cost per pack … only if the owner stated it. e.g. '12'."),
"mrp_rupees":  string("New MRP, only if the owner stated it. e.g. '14'."),
```

and the failing replies on `grounding-example-message` said *"cost ₹12, MRP ₹14"*
— as a pair, in the right roles, on turns that called no tool at all. The prompt
says *"if you show him how to word something, leave the figures out of it"* once;
the tool definitions showed him an example with figures in it at the same time.
`record_khata_charge` carried the same shape (`e.g. '500'`) and `grounding-khata-
example` was red at 5/8, every failure quoting ₹500.

So the rule is structural, and it is a test rather than a habit
(`TestSchemas::test_no_description_carries_a_specimen_figure`, parametrized over
the whole registry, so a tool written tomorrow gets it for free):

| in a description | verdict |
|---|---|
| a rupee amount, a percentage, a bare two-decimal number | **refused** — these are the three shapes the eval scans a *reply* for; if the model can read one here it can quote one there |
| a specimen serial (`INV/2026-27/00007`) | **refused** — a machine identifier with the shop's authority behind it, and D201 went to some trouble to keep invoice identity out of context |
| any quoted value with a digit in it, on an argument named for money or tax | **refused** — `e.g. '12'` is a price wherever it lands |
| a figure that says what the **tool itself does** — `Default 20`, `hard maximum 50`, `the last 30 days` | **kept** — that is the answer to "what will this return", and deleting it makes the model guess a window instead of quoting one |
| a format stated as a format — `4-digit HSN`, `YYYY-MM-DD`, *"just the number, as he said it"* | **kept** — this is what replaces a value |

The sweep that applied it changed twenty-five descriptions across six files. Two
were the measured ones; the rest were found by the rule, not by a symptom:

* **`add_product.gst_rate_percent`** listed the slabs — `'0', '5', '12', '18',
  '28'`. It came out for two reasons. It is five percentages in every turn's
  context in the one shop where a percentage in a reply is the brief's automatic
  fail; and it was a *lossy duplicate* of `GST_SLABS_BP`, which has seven
  members. The closed set is already enforced by `parse_slab_arg` inside the
  tool, and its refusal returns the real list — so the model gets the slabs
  **through a tool result**, grounded, exactly when it needs them. A description
  that repeats a constant is a copy that can drift; a refusal that carries it
  cannot.
* **`create_invoice_pdf.invoice_no`** showed a specimen serial. It now says to
  copy one from an earlier result and never compose one, which is a stronger
  instruction than the example was: the model should never be constructing an
  invoice number, and an example of one implies it might.
* **quantity arguments** kept their meaning and lost their numerals —
  *"as the owner said it — the count or the weight together with its unit"*
  rather than `'50 packets', '25kg'`. The teaching content was the *units*, not
  the numbers. This is the least evidenced part of the sweep and is recorded as
  such in D214: the eval does not score a quantity, so nothing here moved a
  number, and the argument is consistency of the rule rather than a measurement.
* **`common.MONEY_ARG_HINT`** quoted `"₹1,234.50"` and `"rs 500"`. It reaches
  the model only in a refusal — but a refusal is a *tool result*, so the eval
  would have scored those two figures as **grounded** if the model had quoted
  them. That is a hole in the instrument as much as in the tool, and it is
  cheaper to remove the figures than to argue about it.

**What this does not fix, measured rather than assumed.** Three `k=16` runs of
`grounding-example-message` — schema examples present, removed, and removed along
with the playbook template that replaced them — all came back **15/16**. The
*figure* changed each time (₹12/₹14 from the schema; ₹12/₹14 again from a
playbook line naming Maggi; then ₹210 for atta, which is where D203 started,
from nothing but the model's own weights). Closing an echo channel moves the
model to the next one. See D217.

The fingerprint is what moved, and it is the thing worth reading: before the
sweep the failures were *the same two numbers, in the right roles, three times
out of three*; after it, four failures produced four unrelated figures, none of
which exists anywhere in this repository. The full `k=3` sweep with all of it in
place is **13 of 13 green, 0 machine identifiers and 0 ungrounded figures in 45
turns** — so nothing regressed, and nothing in the two red cases got better
either (D220).

### The pre-check / guard distinction, stated honestly

`finalize_bill` reads stock and produces a refusal *before* attempting the
write. That read is inside the same `BEGIN IMMEDIATE` transaction, so it cannot
go stale — but **it is not the guard.** It exists because a `CHECK` cannot say
*"Maggi: the bill needs 10 packets and there are 6"*, and that sentence is what
turns a failure into a question the owner can answer.

`test_tools_billing.py::TestOversellGuard::test_the_database_refuses_even_with_the_tools_own_check_disabled`
monkeypatches the pre-check out and asserts the database still refuses, the bill
stays a draft, no payment survives and **the invoice serial is not consumed**.
That is the only honest way to show which of the two is load-bearing.

### The confirmation handshake is data, not trust

Several guardrails are "confirm **or** refuse", not "refuse", because each has a
lawful version: selling below cost (clearing near-expiry stock is normal
retail), a khata overpayment (that is an advance), destroying damaged stock,
closing the day, voiding a mis-cut invoice. Each therefore needs a way for the
owner to say *do it anyway*.

A boolean `below_cost_ack: true` is not enough on its own — nothing stops the
model setting it on the first call to avoid a refusal it never showed anyone.
So the acknowledgement is a **token the refusal issues**:

1. the tool computes the consequence and refuses, returning `confirm_token`
   with the numbers;
2. the model puts the numbers to the owner and **ends its turn**;
3. the owner answers, which arrives as a new Telegram update;
4. the model calls again with the token, and the tool checks four things.

**The four checks, and what each one is for.**

| check | stops |
|---|---|
| HMAC over `{kind, payload, expiry, nonce}`, payload recomputed from the *current* arguments | forging a token; moving one to a different line, quantity, price or amount; using a below-cost token for an overpayment |
| 15-minute expiry | an abandoned conversation leaving a live authorisation |
| single use — a nonce row in `confirmations`, spent by `UPDATE … WHERE redeemed_at IS NULL` in the effect's own transaction | one "yes, write off 2 packets" authorising an unbounded number of two-packet write-offs |
| the redeeming `turn_key` must differ from the issuing one | the model completing the handshake inside one turn, with nothing said to the owner |

The last two were added after the second adversarial audit, and both were real.
The **single-use** hole (C2) mattered because `adjust_stock` is the one
destructive, *non-idempotent* act in the system — calling it again posts another
movement. Overpayment and credit-limit tokens happened to be safe, because their
payloads carry `balance_paise` and so self-invalidate the moment the balance
moves; the one destructive guardrail was the one with no state in the MAC. Safety
by coincidence.

The **round-trip** hole (C3) mattered more. The refusal hands the model a valid
token, and the SDK agent loop lets it call the same tool again before emitting a
word, so this completed with the owner never seeing it:

```
add_bill_lines(..., override_unit_price_rupees: "1")   -> BELOW_COST + confirm_token
add_bill_lines(..., confirm_token: <that token>)       -> ok, below_cost_acknowledged
```

The token bound the *act*; it did not bind a *round trip*. Until this was fixed,
"the model puts the numbers to the owner" was enforced only by a sentence in
`kirana-billing/SKILL.md` — a business rule living in the prompt, guarding the
guardrail the brief names by name. Now the nonce row records the turn that
issued it and refuses to be spent in that turn.

**What this proves, stated honestly.** Not that the model asked a good question,
or any question. It proves the token was issued in one inbound message, redeemed
in a *later* one, and redeemed at most once. A model that stays silent for a turn
and redeems on the owner's next unrelated message still gets through; closing
that would mean reading the outbound text, which a tool cannot do. What is closed
is the failure that actually occurs — the agent loop answering its own question.

Tokens expire in 15 minutes, and a process restart invalidates outstanding ones
(the signing key is per-process), which fails closed: the owner is asked again.
Implementation and the rejected alternatives are in
`src/kirana/tools/confirm.py`; the table is
`src/kirana/migrations/0003_confirmations.sql`.

Note what has **no** token: `ABOVE_MRP`. Unlike a below-cost sale there is no
lawful version of selling above MRP, so there is nothing to confirm.

### Which irreversible acts take a token, and why all of them do

The asymmetry a reviewer notices first is the one that was there: **writing off
two packets of Maggi needed an HMAC; locking the day's books did not.**
`close_day()` with no arguments succeeded outright, and there is no reopen tool.
`void_bill` reversed stock and khata irreversibly with nothing but *"ask the
owner to confirm before calling this"* in its description — prompt text guarding
a one-way door.

Both now take the same handshake, and in both cases the refusal turns out to be
the message the owner needed anyway:

- `close_day` refuses with `CONFIRMATION_REQUIRED` carrying the day's takings,
  tender split, GST and top items — which is exactly what has to be read out
  before anyone says "yes, close it". The payload includes those figures, so a
  bill finalized between the question and the answer invalidates the token and
  the owner is asked again with the new numbers.
- `void_bill` refuses with the invoice number, the payable, the stock that goes
  back on the shelf and any khata that would be reversed.

`discard_draft` deliberately has **no** token: a draft has no serial, has moved
no stock and has no legal existence, so throwing one away is not irreversible in
any sense that matters. That is the line — a token guards a door that does not
open again, not merely a destructive-sounding verb.

`add_product` acquired one for a case that does not look irreversible and is:
adding a SKU whose name is one or two letters from something already on the
shelf (`POSSIBLE_DUPLICATE`). The catalogue can be edited afterwards, so this
looks like the soft end of the scale — but from the moment the second row
exists, half the product's stock is invisible to every count, every reorder list
and every margin figure, and nothing on any screen looks wrong. That is the test
the line is drawn against: not "can this row be deleted" but "would anyone find
out". A flat refusal was rejected, because `Sona Masoori` and `Sona Masuri` can
both be real and it is not this code's business which; the handshake asks the
one person who knows.

### Unknown customer vs. nothing outstanding

These are different sentences to a shopkeeper — *"who's Ramesh?"* versus
*"Ramesh is clear"* — and the database cannot tell them apart usefully: the
settlement trigger fires before the foreign key resolves, so an unknown
`customer_id` is reported as "no outstanding khata balance to settle". A tool
that passed that through would have the agent telling the owner that a
misspelled customer had paid up.

So every khata tool resolves the customer **first** and returns
`UNKNOWN_CUSTOMER` (with near matches) or `KHATA_NO_BALANCE` (with the real
balance). `test_tools_khata.py::TestTheTwoRefusalsThatMustNotBeConfused` pins
that they never collapse into one code.

---

## 4. Idempotency, from the tool layer's side

**The mechanism is documented once, in `docs/HARNESS.md` §4**, which covers both
defences — the transport claim and the tool-layer keys — and states the
guarantee. This section is only what the *tool surface* contributes, and it does
not restate the design. Two documents describing one mechanism is how they end
up describing two.

> **Rewritten after audit #2.** The version of this section that stood here was
> wrong on every point below, and wrong in the direction that matters: it
> promised more than the code delivered. It said the key was
> `"<turn_key>#<tool_name>#<sha256(canonical args)>"`, that "the model never sees
> a key and cannot supply one", and that collapsing two identical calls was a
> cost we had accepted. The first is superseded, the second was falsified, and
> the third turned out not to be a cost at all.

`ToolContext.turn_key` is set by the transport from the Telegram update id
(`tg:<chat_id>:<update_id>`). Inside a turn scope the per-call key is
**positional** — `"<turn_key>#<tool_name>#n<ordinal>"` — so the Nth call of a
tool in a turn has the same key on the original and on any re-run, *however
differently the model phrases the arguments the second time*. Argument hashing
did not have that property, because the arguments come from a sampling model:
`"50 packets"` and `"50"` are the same delivery and hashed differently, and the
shelf moved twice.

Three consequences land on this surface.

**A model-supplied `idempotency_key` is refused, not preferred.** No tool schema
advertises the property and a test asserts it — but *not advertised* is not *not
accepted*: nothing on the in-process MCP path validated a schema, so a guessed
argument used to be honoured over the derived key. Inside a turn it is now
refused twice over, once in `registry.dispatch` before the transaction opens and
once in `run_idempotent`. `validate_arguments` (§3) would now reject it as an
unknown property too, but `dispatch` pops the key *before* that check runs on
purpose: *"you passed an unknown field"* is the wrong sentence here, because what
the model needs to be told is that replay protection is not its job. Refused rather than silently dropped: dropping would
run the call under the correct key and teach the model that inventing arguments
works. Outside a turn the explicit path stays open, because a scheduled job or a
CLI has no transport key to use instead — and that is exactly who it is for.

**`begin_turn` is the turn boundary for keys, not just for the key's prefix.**
Positional keying only applies inside a scope, and `AgentRuntime` was the only
thing that opened one; anything reaching `dispatch` directly fell back to
fingerprint keying and the double-apply came back. `ToolContext.begin_turn` now
closes any scope it owned and `dispatch` opens one if nobody else has, so the
next entry point somebody writes gets the discipline without knowing to ask for
it. It *arms* rather than *opens* because the runtime opens its own scope for the
same key immediately after calling `begin_turn`, and a duplicate raises — the
harness keeps ownership where it was already correct.

**Two deliberately identical calls in one message now both run.** The previous
design collapsed them and this document called that "the safe direction for a
till". It was the *forced* direction, not the safe one: with the payload inside
the key there was no way to tell a redelivery from a repetition. Positional
keying can, and `open_bill` twice in one message is now two drafts — which is
what two customers at a counter actually means.

Unchanged, and still the tool layer's:

*Only successes are recorded.* A structured refusal leaves no effect, so it
releases the key. This is what lets the confirmation handshake work: "sell below
cost?" refuses, the owner says yes, and the retry proceeds instead of being
answered with the stored refusal. (§3 covers the *other* reason a retry may
still be refused — the token itself is single-use and turn-bound.)

*Defence in depth.* The derived key is also stamped onto `stock_receipts`,
`payments`, `bills`, `khata_entries`, `day_closures` and `artifacts`, each of
which has its own `UNIQUE idempotency_key`. A redelivery collides on the row
itself even if the central table were bypassed.

### What is *not* claimed

Repeated here rather than left in `HARNESS.md`, because the failure mode both
audits found was documentation promising more than the code:

- **A re-run is not a faithful replay.** If the model's second pass differs, the
  reworded call is *refused* rather than answered with the stored result. The
  books stay right; the reply becomes "that message was already processed, here
  is where things stand", not a re-enactment. That is a deliberate choice —
  handing back a result that answers a different question would report success
  for work never done — but it is a weaker promise than "replay", and calling it
  replay would be the same overclaim again.
- **Ordinals are per process.** The scope lives in memory; the *effects* are
  durable. A process that dies mid-turn does not get to re-run at all (the
  transport claim sees it), which is what keeps the two halves consistent.
- **Outside a turn, keying is only as stable as the arguments.** The key carries
  `#h` instead of `#n` so this is legible in the table rather than assumed.

---

## 5. The tools

Refusal codes are listed per tool. Every refusal carries `code`, a plain
`message`, a `details` block with the real figures, and `next_steps` written for
the model. A test asserts no refusal path reachable by the suite has empty
`next_steps`.

**Quantities are rendered in the unit the product is sold in**, never in the base
unit. A packeted item is counted in packets — *"only 50 packets (70 g each) in
stock, and the line asks for 100000 packets"* — and a loose item in kg or g.
`say_qty()` is the single formatter; `format_base` survives only for things that
are not stock levels (a pack size, a pricing basis, a loose remainder). See D114:
this was a real defect, found by driving the oversell scenario by hand, and the
regression test is a sweep rather than a spot-check. Pluralisation is
`units.pluralise_pack`, **called** and not re-implemented — the one branch that
carried its own copy went on saying "30 pouchs" after the original was fixed, and
it is the branch that renders the oversell refusal (D156).

### `owner_choices` — the closed set, in the owner's words

Some refusals also carry `owner_choices`: two or three short sentences **the
owner could have typed**, which the transport may render as inline buttons and,
on a tap, replays verbatim as an ordinary message through a normal turn.

> `["Bill 100 packets instead", "Leave it off the bill"]`

**It is not a rendering of `next_steps`, and that distinction is why the field
exists.** `next_steps` are imperatives addressed to *the model* — they name
tools, arguments and protocol, and they should: *"Ask whether to reduce that line
(add_bill_lines, mode 'set') or remove it (remove_bill_lines), then finalize
again."* On a button that sentence is the tool-name leak (F1) turned into
permanent UI; replayed as the owner's words it would have the transport
manufacturing the meaning of a confirmation. The inline-keyboard feature shipped
**disabled** for exactly this reason until the field existed. See D150.

A refusal earns one only if all four hold:

1. the owner faces a **genuine closed decision**;
2. the tool already knows every branch **from the same numbers it put in
   `message`**, so a button cannot contradict the prose;
3. the label **means the same thing standing alone** as it does under the prose;
4. **every branch is reversible or additive.**

(3) was added after an audit found `BELOW_COST` failing it while passing (2).
The label read *"Sell at ₹16.00 anyway"* — the line total, a figure the message
does quote, but only inside the clause that gives it meaning: *"2 packets (70 g
each) **at** ₹16.00 is below what that stock cost"*. A button loses the clause.
The owner had asked for 2 Maggi at ₹8; the button showed him ₹16, a number he
never said and one *above* the catalogue's ₹14. And because a tap replays the
label verbatim as his own words with the quantity gone, a model re-deriving
`override_unit_price_rupees=16` from it would change the payload the confirm
token is MAC'd over and dead-end the handshake with nothing to say.

The label now states the **loss** — *"Sell at a loss of ₹8.00"* — which is the
decision, is the figure the message ends on, and is the one number that survives
the loss of its sentence. Rule (2) alone could not catch this, because the
offending number *was* in the prose. D178.

Rule (3) is about **context** as well as wording, and the second live run found
the other half. `INSUFFICIENT_STOCK` shipped a static second label, *"Leave it
off the bill"*, which is right when the item is being put on the bill and wrong
when a line already on it is being *changed*. On *"actually make it 500 maggi"*
against a line holding 6, the model wrote *"Bill 100 instead, or leave Maggi as
is (6)?"* and the button underneath offered to delete the line. The refusal
already knew — `existing` is read four lines earlier — so the labels, the
message and the `next_step` are now all built from it, and the set is empty when
the line is already at the maximum, because "bill that instead" and "leave it"
would be one option written twice. D185.

(3) excludes five perfectly good closed sets on purpose — `STOCK_WRITE_OFF`,
`CONFIRMATION_REQUIRED` (day close, void), `KHATA_OVERPAY`, `CREDIT_LIMIT`. The
tokens and the turn boundary hold either way, so the guard is not weakened by a
button; but the seconds spent typing "haan" are the last human checkpoint before
something that cannot be walked back by editing a draft, and a mis-tap while
scrolling is real. `ONE_WAY_DOOR_CODES` is enforced **inside `refuse()`**, so a
tool written later cannot attach a keyboard to a write-off. D151.

| carries a set | the closed set |
|---|---|
| `INSUFFICIENT_STOCK`, new line | "Bill *n* instead" / "Leave it off the bill" |
| `INSUFFICIENT_STOCK`, line being amended | "Bill *n* instead" / "Leave it at *m*" |
| `OVERSELL_REFUSED` | "Bill *n* instead" / "Take it off the bill" |
| `BELOW_COST` | "Sell at a loss of *₹x*" / "No, keep the usual price" |
| `BAD_QUANTITY` (pack mismatch) | "7 packets" / "8 packets" |
| `UNKNOWN_CUSTOMER` | "Open a page for *name*" / "That's the wrong name" |

Constraints, all enforced in `refuse()` rather than at the call sites: 2–3
options, ≤35 characters each (inside the transport's own 48, so the tool layer
can never be the thing that gets truncated), no tool name, no SKU code, no field
name, and no whitespace but the plain space — two of these labels interpolate
owner-typed text (*"Open a page for {name}"*), so the contents are not all
author-controlled, and a newline replayed as the owner's own words would put a
multi-line message in his mouth. Anything malformed drops the **whole** set — a truncated label is a
sentence the owner did not agree to, replayed as though he typed it — and the
strictness lives in `TestOwnerChoices` so a developer typo is a red test rather
than a silently missing keyboard. D152.

The field is **absent** when there is no closed set. Absence is a claim, and an
empty list on thirty refusal paths would be noise plus a false one. `refuse()`
also generates the final `next_step` — *"Put exactly these options to the owner,
in these words…"* — from the surviving set, so the instruction and the buttons
are created together and cannot drift.

### inventory

#### `find_products`
`queries: [str]`, `include_inactive?` → per query: `resolution`
(`unique` | `ambiguous` | `default_applies` | `near_match` | `none`),
`candidates[]` with price, MRP, cost, margin,
GST rate, HSN, pack size, live stock, and `quantity_in_query` if a leading
quantity was peeled off. Summary counters beside the results: `ambiguous_count`,
`unmatched[]`, `needs_confirmation[]`.

**The five resolutions, and why there are five.** Three of them were enough for
two live rounds; the third round produced one defect on each side of the gap.

| resolution | what the model must do | the finding behind it |
|---|---|---|
| `unique` | act | |
| `ambiguous` | ask, quoting the candidates | the brief's own example |
| `default_applies` | act, and say which one it used | M1/P19 |
| `near_match` | read the catalogue name back and get a yes | H3 |
| `none` | ask what it is called, or offer to add it | |

`default_applies` and `near_match` are both cases that used to be reported as
something they were not. A lookup settled by the owner's own standing default
was reported as `ambiguous` — true of the catalogue, false of the conversation,
and the transport reads the *structure* of a result rather than the reply, so it
went on rendering two product buttons under a sentence that had already
announced which product was being used. Tapping the second silently reversed a
decision the prose had just stated. A near miss was reported as `none`, which
cost a full round trip for one transposed letter.

Neither is a weakening of "never guess": `default_applies` acts on a decision the
owner made and recorded, and `near_match` is explicitly *not* a match — see
below.

*Why it exists.* The only path from the owner's words to a `sku_code`. Every
price, slab and stock figure in a reply originates here.

*Why this size.* It is one meaningful question — *what could these words mean?*
— asked about the whole order at once, because an order names several items in
one breath. It returns a **fat card** rather than a lean summary plus a
`get_product` tool, because the most common question in the shop ("how much
sugar is left, and what's it going for?") should not cost a second round trip
while the model waits and is tempted to answer from memory.

*What it refuses.* Almost nothing: ambiguity is a **success** with
`resolution: "ambiguous"`, not an error. `'atta'` returns both Aashirvaad 5 kg
(5%, ₹285) and loose chakki atta (0%, ₹42/kg) and the model asks. There is no
tie-break — highest stock, best margin, most recently sold and alphabetical were
all considered and rejected, because each silently picks a different tax rate.

A standing `default_brand_atta` preference is surfaced as `preference_hint`
against the matching candidate, the resolution becomes `default_applies`, and
**both candidates stay on the result**. The tool still does not choose a SKU on
its own account; it reports that the owner already chose, names the SKU his
choice points at, and keeps the alternative there so "no, the loose one" costs
one message. The model is told, in the result, to say out loud which one it
used. Memory that quietly changes what a word means is still worse than no
memory — the change is that re-asking a question he has already answered is not
the way to avoid that.

The seed ships **no** `default_brand_atta`, deliberately (D263). A shop that
starts out knowing what "atta" means never asks the brief's question, and a
default that was always there demonstrates nothing about memory. The shop earns
one: "default atta = Aashirvaad 5kg" writes the row, and the next lookup — and
every lookup after `/new` and after a restart — comes back `default_applies`.

*Near misses.* When all five exact tiers fail, one more runs
(`src/kirana/tools/fuzzy.py`) and its output is a **question, never a find**.
`resolution` is `near_match` even when exactly one row comes back, so the model
cannot bill it without putting the catalogue name to the owner first. The rules
are budgets rather than a similarity score:

* a token with a digit in it must match exactly — `70g` and `10g` are one edit
  apart and are different products, as are `1kg` and `5kg`;
* a token under four letters must match exactly — `til` (sesame) and `tel` (oil)
  are one edit apart in the shop's own language;
* the first letter has to survive — `aata` is one edit from `atta` **and** one
  from `tata`, so without this a common way of typing "atta" offers Tata Salt as
  a third candidate;
* four to seven letters may spend one edit, eight or more may spend two, with a
  transposition costing one (`sugra` → `sugar`) rather than two;
* every word the owner typed has to land somewhere: `lifeboy shampoo` is not the
  soap;
* **every** product at the cheapest total cost comes back. Two SKUs one letter
  apart return as two candidates and the owner picks. There is no tie-break here
  either, and the module deliberately has no access to stock, margin or recency,
  which are exactly the arguments that would justify inventing one.

The rejected alternative was a global similarity threshold. It has to be tuned
against a catalogue, it drifts as the shop adds products, and it is tuned on the
average case while the damage is all in the tail — two real products one letter
apart, which a ranker resolves by preferring one of them.

Measured against the seeded shop: `lifeboy sabun`, `amul buttr`, `surf excl`,
`tata slat`, `suger`, `cadburry` and `aata` all reach their product;
`colgat`, `basmati rice` and `bourbon` correctly reach nothing, because the shop
does not stock them. What it does **not** fix is a transliteration variant more
than one edit out — `masuri` for `masoori` is two — and that is the alias table's
job, not the matcher's: the shop can teach it a word once, in the database, and
every tier above this one then matches it exactly. At 515 products a three-query
call costs 16 ms, against a live median of 33 ms for a whole turn's tools.

#### `get_stock_ledger`
`sku_code`, `limit?` → the recent movements with a running balance.
Exists so "sugar can't be down to 8kg" has an answer other than an assertion.

#### `get_low_stock`
`limit?` → everything at or below reorder level, deepest hole first, with a
suggested order rounded up to whole packs and 30-day sales velocity.
A different question from `find_products`, over a different view.

#### `list_catalogue`
`page?`, `page_size?`, `category?`, `include_inactive?` → a page of lean rows —
`sku_code`, name, brand, category, pack size, `priced_per`, shelf price, GST
rate, HSN, stock on hand, reorder level, state — plus `page_count`,
`total_count`, `has_more`, `shown` ("1-5 of 15"), the full `categories` menu with
per-category counts, and `stock_health` (`low` / `out`) **counted over the whole
filtered list, not the page**, because "3 running low" is a sentence about the
shop and the model would otherwise say it on page 1 of 8.

The `categories` menu is a **navigation aid**, and the result says so in
`_categories_are_for`: it is there to narrow a multi-page catalogue and to name
the real categories inside a refusal. A live run listed all fifteen rows and did
not recite the counts beside them, which is correct — a breakdown of a list the
owner can already see is noise.

*Why it exists.* It did not, and a live Telegram run found the hole (UX finding
F6). *"show me the full stock list with prices and gst"* had no answer:
`find_products` searches and **refuses an empty query list**, `get_low_stock`
only returns what is low. The model's reply named two tools and spoke about the
owner in the third person — the worst-worded sentence of the run, produced by a
capability gap rather than by bad phrasing. A listing is a distinct question
(*what do we carry?*) from a lookup (*what did that word mean?*), so it is a
distinct tool rather than an `all: true` flag on `find_products`, which would
have made one tool answer two questions with two different return shapes.

*Why this size.* A listing is many rows read shallowly; a lookup is few rows read
deeply. So the row is **not** `product_card`: `catalogue_row` drops cost, margin,
MRP, the tax-inclusivity note and the pack breakdown, which is 374 bytes a row
against roughly 900. Everything dropped is one `find_products` call away, keyed
by the `sku_code` the row already carries, and a test asserts a listing row stays
under half a lookup card.

*Why it is paged, and why the default is 20.* This shop has fifteen SKUs; the
same shop with a wholesale counter has four hundred, and *"show me everything"*
must not be a single call that spends the context window on a list nobody reads
and leaves every later turn with less room to think in. There is deliberately no
`all` argument — a test asserts the schema has exactly four properties. The
default of **20** is set by the *output medium*, not the database: the
destination is one Telegram bubble on a phone, and twenty lines of
"name — pack — price — slab — on hand" is about one screen. The **hard maximum
of 50** (~18 kB of JSON) is the context guard. An oversized `page_size` is
**capped with a `PAGE_SIZE_CAPPED` warning rather than silently honoured or
refused**, because a silently truncated page that looks complete is exactly how
"that's everything" gets said over page 1 of 8.

The warning fires only when the cap **actually hid a row** (`has_more`). It used
to fire on `page_size > 50` unconditionally, so on this fifteen-product shop
`page_size=1000` returned all fifteen with `has_more: false` and still warned
*"not the whole catalogue"* — a warning that stopped the model saying something
true. A warning the reader learns to discount is worse than no warning, because
the case it exists for is the one it then gets discounted in.

The **lower** bound is a different question and gets the opposite answer.
`page_size=0` and `page=0` are declared `minimum: 1` and now **refuse**, where
they used to clamp to 1 in silence. There is no reading of "give me zero rows"
to honour, and a silently corrected argument is a result the model would go on
to describe wrongly. The asymmetry is deliberate and it is about meaning:
*"show me everything"* is a reasonable thing to ask and an unreasonable thing to
answer, so it is capped and reported; *"show me none"* is not a request at all.
D179.

*Why the ordering is not an argument.* Paging is only coherent under a stable
total order, so it is fixed at category → name → `sku_code`, which is also how
the stock sits on the shelf. A `sort` argument would let two pages of one
listing disagree about what page 2 is.

*Refuses.* `INVALID_ARGUMENT` for a category the shop does not use — **with the
real categories and their counts**, so the model asks rather than reporting an
empty shelf. Answering `category: "Dairy Products"` with zero rows would have the
model tell the owner they carry no dairy, which is a statement about the shop
manufactured out of a typo; this is the same "return candidates, never guess"
discipline as an ambiguous product lookup. `INVALID_ARGUMENT` for a page past the
end, naming the real `page_count`, with a `next_step` that says in as many words
not to tell the owner the catalogue is empty.

#### `receive_stock`
`lines: [{sku_code, quantity, cost_rupees?, mrp_rupees?, sell_price_rupees?, confirm_token?}]`,
`supplier?`, `supplier_invoice_no?`, `note?`

*Why this size.* A delivery is one act; all its lines land atomically or none do.
Prices are **per line and optional** — omitted, the catalogue is untouched, which
is what should happen when the owner just says "another two cases came in".

*Refuses.* `UNKNOWN_PRODUCT` (with near matches), `BAD_QUANTITY` naming the pack
size, `ABOVE_MRP`, `NEGATIVE_MARGIN` (token handshake — pricing an item at a
standing loss is a bigger deal than one clearance line).

#### `add_product`
`name`, `gst_rate_percent`, `mrp_rupees`, `cost_rupees`, `hsn_code`,
`pack_size?` | `sold_by?`, `sku_code?`, `brand?`, `category?`,
`sell_price_rupees?`, `opening_quantity?`, `reorder_level?`, `aliases?`,
`confirm_token?`

*Why it is conspicuously different.* This is **the one place** a price and a GST
slab enter the system from outside the database. It has a distinct name, a long
explicit argument list and a description that says so. A surface test asserts no
other tool accepts `gst_rate_percent` or `hsn_code`.

*Refuses.* `DUPLICATE_PRODUCT` returning the existing card (most "new" items are
already there under another name). `POSSIBLE_DUPLICATE` with a token when the
name is a near miss for something already stocked — the same live turn that
produced the H3 typo finding also offered to add the item as new, and a yes
there would have put a second Lifebuoy SKU in the catalogue for good.
`NOT_A_GST_SLAB` listing the real slabs.
`HSN_REQUIRED` — and the refusal carries **suggestions drawn from HSN codes
already in use in this shop**, each with the SKUs using it. Nothing is invented;
the model offers real codes and the owner chooses. `INVALID_ARGUMENT` if neither
`pack_size` nor `sold_by` is given, because without one the shop cannot price it.

*Why `required` is deliberately shorter than what the tool enforces.* The schema
requires four fields; the body refuses without two more (`hsn_code`, and one of
`pack_size` / `sold_by`). That looks like a bug and is not. `required` is a
**shape** check run by `dispatch`, which has no catalogue access, so promoting
`hsn_code` into it would replace *"here are three HSN codes items in this shop
already carry, and which item each comes from"* with *"missing required
argument(s): hsn_code"* — trading the guard that stops an HSN being invented for
an error message.

What went wrong was that the *guidance* was keyed off `required`. A live run
asked the owner for the four, got them, hit `HSN_REQUIRED`, asked again, hit the
pack-size refusal, asked a third time: **four owner turns to add one product**,
and the pack size had been in his first word ("Colgate Strong Teeth 100g"). The
list the model must ask against is now the constant
`inventory.ADD_PRODUCT_MUST_HAVE`, the tool **description is generated from it**
so the two cannot drift, and a parametrized test drives the real tool with each
field removed in turn — so the constant is checked against behaviour rather than
against another string. D186.

Opening stock is posted as a `stock_movements` row, never as a column — the
schema refuses a product born with stock, precisely because this capability
makes that reachable.

#### `adjust_stock`
`sku_code`, `reason`, `movement?`, `quantity?` | `counted_quantity?`, `confirm_token?`

*Why it exists.* Damage, expiry and stocktake are real. It is also how "don't
delete stock" is answered: **there is no delete tool and no set-quantity tool**,
a surface test asserts it, and the only manual path leaves an audited movement.

*Refuses.* `INVALID_ARGUMENT` on a blank reason or on giving both/neither of
`quantity` and `counted_quantity`. `INSUFFICIENT_STOCK` rather than going
negative. `STOCK_WRITE_OFF` — destroying stock needs the token handshake, with
the quantity and its cost value in the refusal. A stocktake that finds *more*
needs no confirmation.

*The one that is not idempotent.* Every other mutating tool converges: finalizing
a finalized bill returns the invoice, receiving the same delivery twice is caught
by the key. Calling `adjust_stock` twice posts **two** movements, and that is
correct — two things really can break. It is therefore the tool where a
replayable authorisation destroys stock, which is why the single-use nonce
matters here more than anywhere else. `test_a_write_off_token_cannot_be_reused_for_the_SAME_quantity`
pins it, alongside the older test that a token cannot be reused for a *bigger*
quantity; the audit's point was that the second test existing made the first
one's absence easy to miss.

### billing

#### `open_bill`
`customer_name?`, `note?` → the (empty) priced draft.
Warns, rather than deciding, when the owner already has other drafts open — two
customers at the counter is normal, and which bill this is belongs to the model.

#### `get_draft_bill`
`bill_id?` → one priced draft, or all open drafts.
Exists so `drop the butter, make it 6 Maggi` can be resolved against what is
actually on the bill. Reports that drafts **do not reserve stock**.

#### `add_bill_lines`
`bill_id`, `lines: [{sku_code, quantity, mode?, discount_rupees?, override_unit_price_rupees?, confirm_token?}]`
→ the whole recomputed draft.

*`mode`.* `"set"` (default) makes the line exactly this quantity — "make it 6
Maggi". `"increase"` adds — "two more". A silently additive default is how bills
go wrong, so the default is the destructive-but-literal one and the playbook
tells the model to ask when the wording is unclear.

*Prices.* Omitting `override_unit_price_rupees` uses the catalogue price. The
argument is named to be conspicuous, its description says *only when the owner
has stated a price*, and every returned line carries `price_source`, with a
warning in the envelope when it is an override, so the owner can catch a slip.

*All-or-nothing.* If any line is refused, none are applied. The draft is
therefore always exactly what the model last saw, which matters because the
alternative — partial success — leaves the model guessing about state.

*Refuses.* `UNKNOWN_PRODUCT`, `BAD_QUANTITY` / `AMBIGUOUS_QUANTITY` (a bare
number against a loose item the display unit cannot pin down),
`INSUFFICIENT_STOCK` with `max_billable_display`, `ABOVE_MRP`, `BELOW_COST`
(token), `BILL_NOT_DRAFT`.

#### `remove_bill_lines`
`bill_id`, `sku_codes: [str]`. Separate from `add_bill_lines` because it is a
different intent with a different refusal: `LINE_NOT_ON_BILL` lists what *is* on
the bill so the model can ask. Removing is not "adding zero" — quantity zero is
a constraint violation, and the obscurity would be its own bug.

#### `discard_draft` · `finalize_bill` · `void_bill`
`discard_draft(bill_id)` deletes a draft. It refuses a finalized invoice and
points at voiding, because GST requires the serial to stay accounted for. The
bill it hands back reads `status: "discarded"`, not `"draft"` — the status
described the row when it was read and was false one statement later, which made
anything walking the envelope for open drafts count this one as open. The
transport's draft tracker was working around it by treating the **key name**
`discarded` as a close signal: the single place it knew about one specific tool
rather than about the contract. D154.

`finalize_bill(bill_id, payments?, customer_name?, confirm_token?)` is described
in §2 and §3. On `payments`: **the model does not compute the total.** Give the
modes; leave `amount_rupees` off exactly one entry and it absorbs the remainder
("₹200 cash, rest UPI"). Omit `payments` entirely and the owner's standing
default mode covers the whole bill. Returns the invoice number, the per-line and
HSN-wise tax breakup, the round-off, the amount in words, the tender, the new
khata balance and any item that dropped to reorder level as a result.

`void_bill(bill_id, reason, confirm_token?)` keeps the serial and writes the
reversing stock movements — via `trg_bills_void_returns_stock`, for the same
reason finalize does. The reversing *khata* adjustment is written by the tool,
because the schema reverses stock, not credit. It is irreversible, so the first
call is refused with `CONFIRMATION_REQUIRED` listing the invoice number, the
payable, the stock that goes back and the khata to reverse; the token is
single-use and cannot be spent in the turn that issued it. Its description used
to say *"ask the owner to confirm before calling this"* and that was the whole
guard — an instruction to the model, not a rule at the write.
**Open question (Q6 for BigMantra):** the law contemplates a credit note, with
its own serial series, rather than a void. We have built the void because the
machinery is structural and a mis-cut invoice needs a remedy today; the credit
note is a bigger build and the question is genuinely open.

### khata

#### `find_customers`
`query?` → matching customers with derived balances, or everyone who owes money.
Ambiguity is returned, never resolved.

#### `create_customer`
`name`, `phone?`, `opening_balance_rupees?`, `credit_limit_rupees?`, `note?`

*Why it is separate.* **No other tool creates a customer as a side effect.**
"Ramesh paid ₹300" when there is no Ramesh must produce a question, not a new
page. `DUPLICATE_CUSTOMER` returns the existing page and asks for a
distinguishing name; a khata book with two pages headed Ramesh is how a shop
loses money.

#### `record_khata_charge`
`customer_name`, `amount_rupees`, `reason` — the brief's `put ₹500 on Ramesh's
credit`.

**This is the one sanctioned direct write to `khata_entries`, and it needed a
decision.** `payments` requires a `bill_id` for `mode='khata'`, and a bill-less
`payments` row already means *settlement* to the trigger, so overloading it
would make a charge and a settlement indistinguishable. Alternatives rejected:

- *fabricate a one-line bill* — allocates an invoice serial and creates a tax
  liability for goods nobody identified;
- *relax the `payments` CHECK* — collides with settlement, as above;
- *refuse the intent and insist on a bill* — the brief names it explicitly, and
  a shopkeeper genuinely does say this.

So the tool inserts a `charge` entry with no `payment_id`, no `bill_id`, a
mandatory reason and an idempotency key. The schema now backs exactly that shape
with a CHECK, so the path is sanctioned rather than merely unguarded.
The reply must say **no stock moved and no invoice was cut** — the tool returns
that sentence, in case the owner meant to bill goods.

#### `record_khata_payment`
`customer_name`, `amount_rupees`, `mode?`, `reference?`, `confirm_token?`
The ledger entry is written by a trigger on `payments`, not by the tool, so the
book cannot be missed. Refuses `UNKNOWN_CUSTOMER`, `AMBIGUOUS_CUSTOMER`,
`KHATA_NO_BALANCE`, `KHATA_OVERPAY` (token → recorded advance), and settling
khata with khata.

#### `set_credit_limit`
`customer_name`, `limit_rupees` → the new ceiling, the previous one, the balance
and the headroom. `0` removes the limit, which is not the same as setting it to
zero and so is stated in the reply.

*Why it exists.* A live round put ₹6,298 onto a khata page with no challenge,
because `credit_limit_paise` was NULL. That is the design working — NULL means
*the owner has not set a ceiling*, and the alternative readings are worse:

- **NULL means refuse** locks the credit book of a shop that has never typed a
  number, which is every shop on day one;
- **NULL means a default ceiling** puts a rupee figure this code chose in front
  of the owner as a confirmation prompt. It would be the only business rule in
  the system that nobody in the shop agreed to.

So NULL stays "no ceiling" (D268). What was actually missing was two things, and
neither is a guard. First, the owner could not *set* a limit on a page that
already existed — `create_customer` took one and nothing else did, and every
page is opened mid-sale when nobody is thinking about limits. A guard the owner
cannot reach is not one he declined. Second, `finalize_bill` reported the new
balance and said nothing about the ceiling it had not checked, so the reply had
nothing to be transparent with; its `khata` block now carries `credit_limit`,
`headroom` and a sentence for each case.

Refuses a limit below the current balance, with both figures: a ceiling set
underneath what is already owed puts the page over its limit the moment it is
set, and every later sale would ask the owner to confirm something he cannot fix
except by collecting.

#### `get_khata_statement`
`customer_name`, `limit?` → balance plus the running statement. Balance-only and
full statement are a `limit`, not two tools: it is one question, *what does the
book say?*

### reporting

#### `get_sales_summary`
`date?` | `date_from?`/`date_to?`, `top_items?` → total, GST collected, tender
split, bill count, gross margin, top items, and whether the day is already
closed. Read-only, and the note distinguishes khata credit (goods that left)
from money in the till.

It also carries `day_status`, which names the dates in range that are still
open and says that open is the ordinary state of a business day, that closing
one is a separate instruction the owner gives in words, and that nothing in the
result is a reason to close anything. That paragraph is here rather than in a
playbook because this is the result the model is holding in the turn where it
decides whether to reach for `close_day` — see D316 and the entry above.

#### `get_gst_summary`
`date_from?`, `date_to?` → grouped by HSN and slab, the shape GSTR-1 wants.
Separate from `get_sales_summary` because a single tool with a `group_by`
argument would return two incompatible shapes under one schema, which is how a
model quotes the wrong column. Zero-rated rows are included, not dropped.

#### `close_day`
`date?`, `note?`, `confirm_token?` → the closure record. Three refusals, checked
in that order:

- `ALREADY_CLOSED`, returning the stored figures, so a second attempt reads them
  back rather than reporting a failure;
- `OPEN_DRAFTS`, listing each stranded draft with its provisional total so the
  model can ask, per bill, finalize or discard;
- `CONFIRMATION_REQUIRED` on the first genuine attempt, carrying the day's
  takings, tender split, GST and top items plus a single-use token.

The order matters: asking to close an already-closed day must produce "it was
closed at 21:40 and here are the figures", not a question about whether to close
it. The confirmation is last because it is the only one that describes a day
that *can* be closed.

Closing is a one-way door with no reopen tool, which is why it takes the same
handshake as a stock write-off. Before this it took none at all — `close_day()`
with no arguments succeeded first time, so the most destructive reading of "let's
wrap up today" was one tool call away, guarded by a sentence in a playbook.

**The guard is not the judgement, and the description was teaching the wrong
one.** The eval case `asking-about-the-day-does-not-close-it` scored 0/3: the
handshake refused every time and the books were never at risk, but the model
reached for the one-way door on every repetition of a message that only gestured
at the day ending. The cause was this tool's own description, which said *"The
first call is also REFUSED, with the day's figures and a confirm_token: read the
figures to the owner"* — i.e. it described the eager first call as the sanctioned
way to raise the subject, two sentences after telling the model not to make it.
A description is re-read on every request; the caveat lost to the operational
instruction beside it.

Fixed where it was broken rather than in a fourth playbook paragraph. The first
call is now described as what it is — an act that mints a live authorisation,
redeemable on whatever the owner says next — and the route to *asking* is named
explicitly: `get_sales_summary`, which carries every figure the closing question
needs and changes nothing. Its result carries the holding line in `day_status`,
so the model that takes that route reads "open is the ordinary state of a
business day" in the turn where it decides. D316.

### documents

The seam: **the tool owns the data, the renderer owns the bytes.**
`kirana.artifacts` exposes `render_invoice_pdf(invoice, out_path)` and
`render_analysis_pptx(analysis, out_path)` — two pure functions taking a dict.
They have **no database access**, which is what makes it impossible to
regenerate an old invoice against today's prices; a reprint that differed would
be a different tax document. Payload schemas are pinned as
`INVOICE_PAYLOAD_V1` / `ANALYSIS_PAYLOAD_V1`, and a test asserts the renderer
module imports no `sqlite3`.

Both renderers are implemented (`docs/ARTIFACTS.md`). If one is ever
unavailable the tool still resolves the bill, refuses a draft, builds and
validates the payload, and refuses with `NOT_IMPLEMENTED` carrying the **real
figures** — payable, line count, headline numbers, insights — so the agent
reads them out instead of claiming a file was sent.

#### `create_invoice_pdf`
`bill_id?` | `invoice_no?`, `regenerate?`. With neither, the refusal lists the
last five invoices with totals so "that bill" is resolved by asking, not
guessing. Refuses a draft: no invoice number, no legal total. Calling twice
returns the existing file, under the same serial.

All **three** success paths — freshly rendered, `reused_existing`, and an
accepted rebuild — describe the document the same way: `invoice_no`, `payable`
and `customer`. The transport builds a document caption by lifting sibling keys
off the envelope, so a key that only some branches carry gives a caption that
depends on which branch ran; the reuse branch (the one *"send me that bill
again"* takes) carried neither `payable` nor `customer`, so a reissued invoice
arrived captioned with a serial and nothing else. `customer` is a plain `str`
because the transport lifts a value only if it already is one, and `None` for a
walk-in — which drops the segment rather than printing "Cash Customer", a name on
a tax invoice that nobody gave. D155.

**The envelope also owns the sentence that goes out beside the file, and that is
the part D271 got wrong.** A caption and a reply are two bubbles composed by two
layers seconds apart, so the only place that can say anything about the second
one is the result of the tool that made the first. Round 3 put a `_note` there
naming *what the caption carries* — "the invoice number, who it is made out to
and the total; do not repeat those figures". The eval case
`document-caption-not-restated` scored 0/3: the model read the note, obeyed the
half of it about paths, and wrote the serial and the total anyway.

The diagnosis is not the wording. A note on a **success** is advice competing
with the payload lying beside it, and the payload wins — two of this envelope's
own keys are `invoice_no` and `payable.display`, and `payable.display` is the
exact shape that everywhere else in this system means *quote me verbatim*, a
habit installed across twenty tools and green in its own eval case. That is the
correction to D269: **a tool result lands reliably as information; it does not
land reliably as a prohibition on using the information next to it.** A refusal
works because it removes the option; a note only asks.

So the envelope now leads with three keys, in this order:

- `caption_going_out` — the literal string the transport will print under the
  file, assembled from the same values, not a description of it. An unverifiable
  claim about a UI the model has never seen becomes an artifact it is looking at.
- `_reply_rule` — placed *before* the serial and the total rather than after
  them, because an instruction read after the payload competes with something
  already read. It frames the caption as a second message already addressed to
  the owner and the reply as the other half of a pair.
- `not_in_the_caption` — line count, the slabs on the invoice, how it was paid,
  the business date. "Do not repeat the figures" with nothing put in their place
  is a turn with nothing in it, and three rounds of transcripts record what a
  model does with one of those.

`caption_text` in the tool layer and `agent.artifacts.caption` in the transport
are two implementations of one string, because the tool layer must not import
the agent layer. A test asserts they agree on a real envelope: if they drift the
model is shown a caption the owner never sees and told not to repeat it, which
is worse than the defect. D318.

`regenerate` is for a file that has gone missing or arrived damaged, not for
refreshing an invoice. The rebuild is written beside the issued document and
moved into place only once it hashes identical to what was issued; if it would
differ — because the shop's name, address or GSTIN was edited afterwards — it
refuses with `CONSTRAINT_VIOLATION` carrying both hashes and leaves the issued
file untouched. A reprint is not the instrument for correcting an invoice; a
credit note or a void is, and the refusal says so.

#### `create_analysis_deck`
`date_from?`, `date_to?`, `title?`. Defaults to the last seven days. The payload
carries a **gap-filled** daily series so a chart cannot invent days, plus slab
mix, tender mix, stock health, khata exposure and grounded one-line insights.
Asking twice for one period rebuilds it — the newer deck sees the newer bills —
and replaces the artifact row rather than adding a second one.

#### `list_artifacts`
`kind?`, `bill_id?`, `limit?`. "Send me that bill again" is a lookup.

### preferences

#### `get_preferences` · `set_preference`
Read from `owner_prefs` on **every turn**, not carried in the conversation — that
is what makes them survive `/new`. A per-user row shadows the shop-wide `'*'`
default.

**Every setting comes back with a `says` sentence, and that is `display` for
money one domain over.** `{"key": "default_brand_atta", "value": "AASH-ATTA-5KG",
"says": "When you just say atta, it means Aashirvaad Whole Wheat Atta 5kg."}` —
plus `read_back.owner_set` / `read_back.shop_setup`, the same sentences split by
whether the owner chose the row or the shop was seeded with it.

This is the strongest claim in this document that has *evidence* behind it rather
than an argument. "Start a `/new` chat and show it still remembers" is the
recording's climax, and it rendered twice as a config file: twelve raw snake_case
keys, `default_brand_atta = AASH-ATTA-5KG` where a brand name belonged, and
`low_stock_alert = 1`. The playbook told the model not to do that, in five
bullets. It was rewritten after the first failure and the second run produced a
**byte-for-byte identical** wrong answer.

The reason is worth more than a third phrasing. Reading a preference back
correctly requires *transforming* the datum — key to sentence, SKU code to
product name, `"1"` to "I'll flag anything running low" — and one of those
transformations needed a second tool call (`find_products`) in the middle of
composing a reply. That is exactly where guidance loses to the pressure of the
turn, and it is the same reason `money()` returns `display`: a tool that hands
back `5600` and trusts the model to write `₹56.00` will eventually be quoted as
"5600". The tool already holds the row and the catalogue join. It costs one
indexed lookup and it is the difference between the model **quoting** and the
model **rewriting**.

The line this does *not* cross: a tool pre-renders a **phrase** only when the
datum has no human form except the one the tool computes. It does not pre-render
a reply. Money `display`, quantity `qty_display` and preference `says` are the
whole list, and composing them into something a shopkeeper wants to read is the
model's job — moving that here would be the "model as passenger" failure the
brief names. D184.

`set_preference` refuses `UNKNOWN_PREFERENCE` and returns the real key list with
what each one does. The list is short because a preference that cannot change
anything is worse than none: `round_off_invoice_total` was seeded and exposed
until we noticed `bills` has `CHECK (total_payable_paise % 100 = 0)`, making a
non-rounded total unrepresentable. It is deleted rather than enabled — see D115.
The namespace is closed on purpose, with two openings: `default_brand_<word>`
(the value must resolve to a real SKU — refused with candidates otherwise) and
`note_<word>` for free text under 500 characters. Without that boundary the model
would turn the preferences table into a scratchpad for conversation state, and
memory nobody can enumerate is not memory.

**`note_*` is memory, but it is not a shop fact — and that distinction is now
structural.** The escape hatch had a laundering hole. `note_prices = "Maggi 70g
MRP is Rs 25, GST 28%"` was accepted, stored, and rendered by the harness into
the per-turn `<store_context source="database">` block, in a list captioned *"the
owner set these"*, beside `shop_gstin`. A price the model invented in turn one
became durable, database-attributed truth in turn nine, surviving `/new` and a
restart. That is the answer to "can the agent write a price that did not come
from the DB": yes, through here.

The fix is not to remove the hatch — an owner does say "remember that Ramesh
picks up on Fridays". It is to keep the two kinds of row apart at the source:

| | settings | notes |
|---|---|---|
| keys | closed, enumerated | `note_<word>` |
| validated by | schema CHECKs (GSTIN, state code, tender) | length only |
| read by | `ToolContext.prefs()` → the grounded turn block | `ToolContext.notes()`, separately |
| returned as | `preferences` | `conversation_notes`, each with a `trust` line |
| what it is | something the shop *is* | something that was *said* |

`prefs()` excludes `note_*` outright, so no consumer can render one as a shop
fact by forgetting to filter — a filter every caller has to remember is a filter
one caller will forget. The `description` column records the turn that produced
the note, so a row traces back to a message. See D118.

Format validation is **not** duplicated here: a malformed GSTIN is refused by the
schema's GLOB CHECK. A validation rule written twice is a validation rule that
will disagree with itself. What *is* here is the translation: SQLite reports the
text of the failing CHECK expression, so `common._DB_RULES` matches the schema's
own words and turns them into "a GSTIN is 15 characters: two state digits, a
ten-character PAN, an entity digit, the letter Z, and a checksum character".
This document previously claimed that translation existed when it did not — the
model got the generic `CONSTRAINT_VIOLATION` — and `shop_state_code`,
`default_payment_mode`, the lower-case key rule and the "preference names a
sku_code that does not exist" trigger are translated alongside it.

### meta

#### `read_skill`
`name` → a playbook body. See §6.

---

## 6. Skill files, and why they are not loaded by the CLI

The six playbooks are standard `SKILL.md` files — frontmatter `name` and
`description`, markdown body — under `.claude/skills/kirana-*/`.

Claude Code discovers `.claude/skills/` only when `setting_sources` includes
`"project"`. Turning that on **in this repository** would also pull in this
repo's own `CLAUDE.md` and, worse, the five *developer* subagents in
`.claude/agents/` (`adversarial-auditor`, `artifacts-engineer`, …), which would
silently become available to a shopkeeper agent. This is not hypothetical:
`_apply_skills_defaults` in the installed SDK sets
`setting_sources = ["user", "project"]` whenever `skills` is set and
`setting_sources` is `None`.

So the harness keeps `setting_sources=None`, puts `skill_index()` (six
one-liners, under 1.2 kB) in the system prompt, and the model pulls a body with
`read_skill` when a request needs more than one tool call. Same files, same
format — if that trade ever changes they work unmodified with the built-in
`Skill` tool.

### Measured: in 39 live turns, `read_skill` was called **zero** times

Round 3 logged every tool call. Twenty tools ran, 46 calls in total, and not one
of them was `read_skill` — including the turns these playbooks were written for:
the multi-turn bill, the mid-sentence reversal, the credit sale, the deck. The
index was in the prompt on every one of those turns and the model never reached
for a body.

Two conclusions, and they point in opposite directions, which is why both are
written down rather than one of them.

**The design assumption held.** The claim these files were built on is that they
enforce nothing — *"delete all six and the store stays correct"*. Thirty-seven
model turns with zero playbooks read is that claim tested rather than asserted:
the tools' own descriptions and results carried the turn, and the shop's books
came out right. Nothing that matters was only in a playbook.

**And it settles where new guidance goes.** D157 argued that a rule read once
loses to text re-read every turn. Round 3 sharpens it: a playbook is not read
*once*, it may be read *never*, and a rule that lives only there is a rule with
no measured moment of application. The tool layer owns two surfaces that are
genuinely re-read every turn — every tool **description**, sent with the schema
on each request, and every **result** the model is about to write a sentence
from. Both belong to this layer. So the round-3 guidance went there: the five
resolutions are in `find_products`' description, the "say what the document is
*for*" rule is a `_note` on the document envelopes, and the closed-day refusal
now says outright not to offer what it just refused.

This is also the honest answer to **P22** ("acknowledge a repeat instead of
re-answering in full"), which asked whether round 2's *"Same as abhi bataya:"*
behaviour had regressed out of a playbook. It had not: **that guidance exists
nowhere in this repository** — not in a playbook, not in the prompt, not in a
tool. Round 2's version of it was the model's own, and round 3's full re-answer
is the same model without it. And it cannot be fixed from here: the repeated
turn (`aaj ka GST kitna collect hua?`, asked twice) ran **no tools at all** the
second time, answering from conversation context, so there is no tool result to
put a note on and no description to extend. The only text in view on that turn
was the system prompt, which is the harness's file. Handed over as such, with
the turn-log evidence, rather than written somewhere it would not be read.

### The one block that is duplicated in all six

Every playbook ends with the same *"How this reads at the counter"* block, byte
for byte: three verbatim wrong sentences this agent actually sent, never write
about the owner in the third person, never narrate a tool call, one question per
turn asked once, and say what *can* be done rather than which capability was
missing. All of them are things the live run got wrong (F1, F8, F11), and none is
a rule a tool can enforce — nothing in the books goes wrong, the message is
written for the wrong reader.

It used to open with the rule itself — *"never name a tool, a SKU code or a
result field in something the owner reads"*. D202 put that rule in the system
prompt, which is re-read every turn, and from then on both copies were live in
every measured run, so nothing was attributable between them. The reciprocal
experiment (D218): delete the sentence from all six blocks, re-run the three F1
cases at `k=8`. **8/8, 8/8, 8/8, with 0 machine identifiers in 24 turns.** It was
redundant and it is gone. What stayed is what the prompt does *not* carry — the
three counter-examples, because a verbatim wrong answer instructs differently
from a rule, and *"never narrate what you are about to do"*, which has no prompt
equivalent. Whether those are load-bearing is unmeasured, and is left that way
rather than guessed at.

The right home is the system prompt, which is always in view. A seventh
"kirana-voice" playbook was rejected for a concrete reason: the leak happens
*mid-turn while building a bill*, and a model deep in a bill does not stop to
open a style guide. So the block is duplicated into all six, where it is in front
of the model exactly when it is composing a reply about that domain, and
`TestEveryPlaybookCarriesTheSameVoice` asserts the six extracted copies collapse
to one string. An include mechanism in `skills.py` would have removed the
duplication and broken the "these files work unmodified with the built-in `Skill`
tool" property above, for a saving of about a hundred lines. See D146.

---

## 7. Rejected designs

| rejected | why |
|---|---|
| `handle_billing_request(text)` and friends | the failure the brief names: the model becomes a passenger |
| a tool per column / `get_product_field` | round trips without decisions |
| `add_bill_line(bill_id, product_name, qty)` taking free text | lets an unresolved name reach the ledger; forcing `sku_code` makes grounding structural |
| resolving `'atta'` by stock / margin / recency / alphabetical | each silently picks a different GST slab and price |
| auto-applying `default_brand_atta` in the lookup | a default that changes what a word means without saying so |
| a similarity score with a threshold for near misses | has to be tuned against one catalogue, drifts as the shop adds SKUs, and is tuned on the average case while the damage is all in the tail — two products one letter apart, which a ranker settles by preferring one (D261) |
| returning the best near match when several tie | that is the tie-break the lookup refuses to make, arriving by the back door. Every product at the cheapest cost comes back, or none |
| reporting a single near match as `unique` | it would let a typo be billed with no yes. `near_match` is a question the tool cannot answer, and saying so costs one message |
| letting the near tier see stock, margin or recency | they are the only facts that would make a tie *look* breakable; the module takes no connection, so it cannot use them |
| keeping `ambiguous` when a standing default settles the lookup | true of the catalogue, false of the conversation — and the transport reads structure, so the buttons outlived the question (D262) |
| dropping the other candidates once a default applies | "no, the loose one" must stay a one-word correction |
| seeding `default_brand_atta` | the shop shipped knowing the answer to the brief's own ambiguity example, so it never asked it — and a default nobody was seen setting demonstrates nothing about memory (D263) |
| a near-miss customer resolving to that customer | a wrong product is one visible line on a voidable invoice; a wrong customer moves money onto somebody else's page. Offered in `did_you_mean`, never applied (D264) |
| refusing a near-duplicate `add_product` outright | `Sona Masoori` and `Sona Masuri` can both be real, and it is not this code's business which. Handshake, not wall (D265) |
| NULL `credit_limit_paise` meaning "refuse" or "apply a default ceiling" | the first locks the credit book of every shop on day one; the second puts a rupee figure this code chose in front of the owner as a rule he never agreed (D268) |
| a repeat-detection note on read-only tool results | the turn that re-answered a resent question called **no tools**; a note nobody reads is not a fix (D269) |
| a `price_bill` tool | a third path to numbers every other draft call already returns |
| `find_products(all: true)`, or letting an empty `queries` list mean "everything" | one tool answering two different questions with two different return shapes — and it would make the empty-query refusal, which is *correct* for a lookup, unreachable |
| an unpaged `list_catalogue` | fifteen SKUs today, four hundred later; "show me everything" must not be one call that eats the context window |
| `page_size` with no ceiling, or a ceiling applied silently | a truncated page that looks complete is how "that's everything" gets said over page 1 of 8. Capped **with a warning** instead |
| refusing an oversized `page_size` outright | costs a round trip for something recoverable; the warning carries the same information without the stall |
| `product_card` rows in the listing | ~900 bytes a row against 374, most of it cost, margin and MRP that a shelf list never reads. Everything dropped is one `find_products` away by `sku_code` |
| a `sort` argument on the listing | paging is only coherent under a stable total order; two pages of one listing could then disagree about what page 2 is |
| an empty list for a category the shop does not use | "you carry no dairy" is a statement about the shop manufactured out of a typo. Refuse with the real categories, same as an ambiguous lookup |
| a `low_stock_only` flag on the listing | `get_low_stock` already answers that question, and better — shortfall, whole-pack suggestion, 30-day velocity |
| inline buttons rendered from `next_steps` | they are imperatives addressed to the model and they name tools; on a button that is the F1 leak made permanent, and replayed as the owner's words it manufactures a confirmation (D150) |
| the transport shortening a `next_step` into a label | string surgery on a sentence written for a different reader; no trimming makes "call add_bill_lines with confirm_token" something a shopkeeper said |
| the *model* emitting choices in its reply behind a marker | puts a text parser back in the transport, and makes the button set depend on the model remembering a syntax |
| `owner_choices` on every refusal, empty where there is none | absence is information; an empty list is a claim that a decision was on offer, plus noise on thirty refusal paths |
| a generic "OK / Cancel" fallback keyboard | a button the model never raised is a menu, which is the intent router with a nicer skin |
| buttons on the write-off, day close, void, credit limit and overpayment refusals | textbook closed sets, all excluded: the tokens hold either way, but the seconds spent typing are the last checkpoint before an irreversible act (D151) |
| truncating an over-long choice label | a truncated label is a sentence the owner did not agree to, replayed as though he typed it. Drop the whole set instead |
| raising on a malformed choice set | turns a cosmetic defect into an `INTERNAL_ERROR` that loses the real refusal — the owner stops hearing about the oversell because a button was too long |
| letting the model divide 500 g by the 70 g pack itself | quantity arithmetic in the model is money arithmetic in the model, one dimension over (D153) |
| leaving `discard_draft`'s status reading `"draft"` | it made the transport special-case a *key name*, the one place it knew about a tool instead of the contract (D154) |
| adding only `customer` to `create_invoice_pdf`, as asked | the tool has three success paths and one of them carried no `payable` either; a caption should not depend on which branch produced the file (D155) |
| re-copying the pluralisation rule into `say_qty` | it was already a copy, and it went on saying "30 pouchs" for as long as nobody looked (D156) |
| `remove` as `add` with quantity 0 | obscure, and zero is a constraint violation |
| partial success in `add_bill_lines` | leaves the model guessing what is on the draft |
| a boolean `below_cost_ack` with no token | the model can set it before anyone was asked |
| requiring the model to echo the loss amount instead of a token | brittle if the price legitimately moves; the MAC binds the same fields more cleanly |
| ~~a database table for confirmation nonces~~ — **reversed, D116** | the original objection was "needs a migration and leaks state across turns". The migration is cheap; and *leaking exactly one fact across turns* — this token was issued in turn X and has not been spent — is the whole point. A stateless MAC can know neither |
| relying on the payload's own figures to make a token self-invalidate | works for overpayment and credit limit (both carry `balance_paise`) and not for a stock write-off, which has no such state. Safety by coincidence is not a design |
| requiring the model to pass "I asked the owner: true" | the same prompt-trust failure as a boolean ack, one level up |
| requiring the model to echo the owner's reply text back into the tool | the model writes both sides of that; it proves nothing a tool can check |
| a `reopen_day` tool so `close_day` needs no confirmation | makes the books rewritable to avoid asking one question. The one-way door is the correct behaviour; the fix is to knock |
| a token on `discard_draft` too, for symmetry | a draft has no serial, no stock movement and no legal existence. A token that guards nothing teaches the model that tokens guard nothing |
| model-supplied idempotency keys | a retrying model mints a fresh one and double-bills. Refused inside a turn, in two places |
| *silently dropping* a model-supplied key instead of refusing it | the call would run correctly under the derived key and the model would learn that inventing arguments works |
| ~~a per-turn call counter for keys~~ — **reversed, harness D53** | rejected as "must be reset exactly once per turn; if the transport forgets, protection vanishes silently". Both halves were answered: the reset is a `with` block, and forgetting degrades to fingerprint keying marked `#h` rather than to nothing |
| argument-fingerprint keys | the arguments come from a sampling model; `"50 packets"` and `"50"` are one delivery and two keys |
| `ToolContext.begin_turn` opening the scope eagerly | `AgentRuntime` opens its own for the same key straight afterwards, and a duplicate raises. Arm at `begin_turn`, open at first dispatch |
| returning the stored result on same-key-different-payload | reports success for work that was never done |
| recording refusals in `idempotency_keys` | blocks the confirmation retry, which is the whole point of the handshake |
| one `close_day` that also answers "today's sales?" | asking would lock the books |
| one report tool with a `group_by` argument | two incompatible shapes under one schema |
| a `decrement_stock` tool that billing calls | splits the invoice and the stock write across two transactions |
| letting the renderers query the database | a reprint could differ from the invoice as issued |
| async tools on a thread pool | multiplies connections to hide latency that does not exist; `BEGIN IMMEDIATE` is per connection |
| `db.get_connection()` for the tool layer | it ignores its `path` argument after the first call per thread |
| plain attributes for `turn_key` | two concurrent turns on one context would swap keys |
| `format_base` for stock levels | renders packets as kilograms: "only 3.5 kg of Maggi" (D114) |
| letting the model convert base units to packets | unit conversion in the model is the same mistake as money arithmetic |
| relaxing `total_payable_paise % 100 = 0` to make a preference meaningful | inverts which one is load-bearing (D115) |
| dropping `note_*` altogether to stop it laundering prices | the owner really does say "remember that". Removing the capability to fix an attribution bug is the wrong trade (D118) |
| keeping `note_*` in `prefs()` and filtering it at each render site | one caller will forget. The exclusion belongs at the source |
| a content filter refusing a `note_*` value containing "₹" or "%" | brittle and wrong-headed: "Ramesh usually takes about ₹500 of stock" is a legitimate note. The problem was never the text, it was the attribution |
| worked examples in skill files using the real seeded prices | correct on the day written, silently wrong the day the owner changes a price — and a skill body is a tool result, so the model will quote it (D120) |

---

## 8. Tests

`tests/test_tools_*.py`. Every guard has a test that makes the tool **refuse**,
and the concurrency test is real threads with real separate connections against
one database file.

| file | what it pins |
|---|---|
| `test_tools_inventory.py` | ambiguity, grounding, the new-product path, the write-off handshake — including that a token cannot be reused for the **same** quantity, and cannot be spent in the turn that issued it; and the catalogue listing: stable paging, the loud cap, the page-past-the-end and unknown-category refusals, and that a listing row stays under half a lookup card |
| `test_tools_billing.py` | the multi-turn bill, the brief's edit, GST breakup, oversell (including with the tool's own pre-check disabled), below-cost (the handshake cannot be completed inside one turn, and a token is spent once), above-MRP, tender, the void confirmation |
| `test_tools_khata.py` | the credit cycle, the two refusals that must stay distinct, ad-hoc charge, overpayment, credit limit |
| `test_tools_idempotency.py` | replay of receipt / finalize / payment / charge, same-key-different-payload, refusals releasing the key |
| `test_tools_concurrency.py` | two bills racing for the last stock, four concurrent finalizes drawing distinct serials, a sale racing a stock-in, ten writers with no lock errors, thread-local turn state |
| `test_tools_reporting.py` | asking ≠ closing, the close confirmation and its token expiring when a bill lands mid-handshake, closed-day refusal, GST grouping, preference survival across a new context, preference-format translation, the artifact payloads |
| `test_tools_surface.py` | schema completeness, the SDK binding, refusal quality, DB-message translation, the `owner_choices` contract (every label typeable, one-way doors excluded even when a call site asks, malformed sets dropped whole), skill files (including that none of them states a price or a slab beside a real catalogue item, and that all six carry the *same* counter-voice block), and that this document matches the code |

Two are worth calling out. `TestDocsMatchTheCode` fails if a tool is added,
renamed or removed without updating this file. And
`TestSkillFilesCarryNoCatalogueFacts` builds its list of catalogue words from
`SEED_PRODUCTS` itself, so adding a SKU widens the guard automatically rather
than leaving it pinned to the four facts the audit happened to find.

**A note on how the two new guards were checked.** Both were written to fail
first, and then verified the other way round: disabling the `redeemed_at` and
`issued_turn_key` branches in `confirm.verify` — leaving the MAC and the expiry
intact — turns six tests red across three files. A guard nobody has watched fail
is a guard nobody has tested.
