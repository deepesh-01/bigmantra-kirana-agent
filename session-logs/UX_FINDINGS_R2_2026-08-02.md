# Telegram UX findings — round 2, 2026-08-02

Second live pass, after P1–P8 shipped. 41 model turns, all seven §3 scenarios plus every round-1
probe, on a fresh disposable `data/kirana-ux2.db`. **Both experimental features were ON for this run
only** — inline choice buttons (`KIRANA_INLINE_CHOICES=1`) and the pinned draft (`KIRANA_PIN_DRAFT=1`);
both ship off by default and this run was to decide whether that changes.

Zero errors and zero warnings in the server log. Nothing went silent.

Round-1 report: `UX_FINDINGS_2026-08-02.md`. Audit run in parallel: `AUDIT_2026-08-02.md`.

---

## Latency: round 1 vs round 2

| | round 1 | round 2 | |
|---|---|---|---|
| p50 | 5.3 s | **6.2 s** | +0.9 |
| p90 | 9.2 s | **12.4 s** | +3.2 |
| max | 14.5 s | **20.8 s** | +6.3 |
| min | 3.2 s | 2.5 s | |
| n | 34 | 41 | |

**It got slower, not faster.** 31/41 turns ≥ 5 s (the progress-note threshold); **13/41 ≥ 8 s**, which
is the `KIRANA_NARRATE_AFTER_S` release threshold — so P1's wall-clock escape hatch is not a rare
path. Max 20.8 s was the full-detail catalogue; 14.7 s was the first message after `/new`, confirming
round 1's CLI-respawn finding.

**The typing indicator never lapsed** — sampled at 0.7 s, continuously present from ~1.4 s to the
reply on every model turn including the 20.8 s one. `/new` and `/help` show no typing and answer in
2.2 s without touching the model. Still the best thing about the transport.

---

## The three to fix first

**1. The progress note is never taken down.** `_Activity.__aexit__` (`src/kirana/telegram/bot.py:355`)
cancels the ticker and nothing deletes the note. **About half of all turns** now leave a permanent
dead bubble above the answer — *"Booking the stock in…"*, *"Cutting the bill…"*. The double-send probe
produced four bot bubbles for one question, two of them corpses. Most visible regression versus round
1, and the first thing a reviewer sees. (`r2-04-double-send.png`)

**2. F4 is not fixed at all.** After `/new`, *"mere standing preferences kya kya set hain?"* returned a
byte-for-byte repeat of round 1: twelve raw snake_case keys, `default_brand_atta = AASH-ATTA-5KG`,
`low_stock_alert = 1`. This is the §6 recording's climax — "start a `/new` chat and show it's
remembered" — rendering as a config file. Skill guidance alone did not move it. (`r2-05-prefs-new.png`)

**3. A tapped button leaves no trace in the transcript.** `on_choice` answers with a toast, strips the
keyboard and runs the turn; nothing echoes the chosen sentence into the chat. After `/new` the
transcript reads:

> **Bot:** "New chat. I have forgotten what we were talking about…"
> **Bot:** "Chakki Fresh Atta (loose) — ₹42.00/kg, GST nil (loose, not packaged), 60 kg in stock."

with no owner message between them. After the oversell tap, a ₹6,118.00 bill line appeared with no
visible instruction from the owner. For a shop, an unreadable audit trail. (`r2-10-tap-after-new.png`)

---

## F1–F12 verdicts

| | verdict | evidence |
|---|---|---|
| **F1** reasoning / tool names leak | **partly** | Two live mechanisms. (a) P1's 8 s release fired on the 20.8 s catalogue turn: *"15 items hain, cost/margin ke liye **find_products** se pull karta hoon — **list_catalogue** mein wo fields nahi aate."* 13/41 turns crossed 8 s. (b) Independent of P1, a *final answer* named a tool on a 5.8 s turn: *"Stock abhi 0 hai — **receive_stock** se delivery aane par bata dena"*. Skill guidance is not holding. |
| **F2** bare documents | **partly; neutralised in the live path** | PDF caption read `INV/2026-27/00001` — no total, no customer. **PPTX arrived with no caption at all.** Cause is B1 below. |
| **F3** question after the owner answered | **partly, then re-broken** | First ask is now good (bulleted, four fields). Then it asked for HSN, then for pack size — which the owner gave in his first word ("Colgate Strong Teeth **100g**"). Adding one product took **four owner turns**. |
| **F4** preference dump | **not fixed** | Identical to round 1. |
| **F5** BotFather commands | **fixed** | `getMyCommands` returns exactly `new` and `help`; `/` autocompletes both with descriptions. **Caveat: it did not appear until the page was reloaded** — an open client caches bot info. Reload before recording. |
| **F6** no catalogue listing | **fixed, well** | 15 rows, one per line, scannable. Abuse refused cleanly, naming the real categories and the real cap. P8 promised per-category counts; there are none. |
| **F7** one thought, two bubbles | **fixed for text; recurs for documents and notes** | Every text reply was one bubble. But *"Invoice … PDF attached, ₹465.00."* landed **3.7 s before** the file, and the progress note now sits permanently above every slow answer. |
| **F8** three questions in one breath | **partly** | `add atta` → *"Two atta: … No open bill either — want new bill? And how much atta, and which one?"* Three question marks; buttons answer one. Elsewhere now single-question. |
| **F9** resent message answered twice | **fixed as UX** | Second reply opened *"Same as abhi bataya: aaj total sales ₹617.00…"* and was shorter. |
| **F10** `/new` has no boundary | **not fixed, worse with the pin on** | The reset line sat directly under a still-pinned *"Draft bill · 2 lines · ₹6,118.00"* bar. |
| **F11** register drift | **partly** | Less "boss". Hinglish still heavy — correct for a counter, leave it. Still leaking machine identifiers outward: `default_payment_mode`, `default_brand_atta`, `receive_stock`, `find_products`, `list_catalogue`, `COLGAT-STRONG-TEETH`. |
| **F12** chunking never exercised | **still unexercised** | Longest message 1,905 chars, one bubble. Latent risk: `_offer_choices` attaches the keyboard to `sink.last_message_id`, so on a split reply the buttons land on the *second* chunk while the question is in the first. |

---

## Code-verified bugs

**B1 — the caption data is destroyed by a second normalisation pass.** `src/kirana/agent/conversation.py:300`
runs `artifact_records()` over records `artifact_records()` already flattened; the second pass re-lifts
from nested paths that no longer exist. Only `invoice_no` survives, because its record key equals its
lift path.

```
deck    | 1 pass: 2026-07-27 to 2026-08-02 · ₹617.00 | 2 passes: None
invoice | 1 pass: INV/2026-27/00001 · ₹465.00        | 2 passes: INV/2026-27/00001
```

Independently confirmed as C1 in `AUDIT_2026-08-02.md`. Separately, `_CAPTION_LIFTS` has no entry for
`customer`, so P3's promised `· Ramesh` cannot appear even once this is fixed.

**B2 — `"1 lines"` in the pinned draft.** `KiranaBot._draft_line` (`bot.py:614`) does
`f"{line_count} lines"`. Observed live: *"Draft bill · 1 lines · ₹285.00"*. The pluralisation fix that
got "30 pouches" right missed this string.

**B3 — the add_product ask is derived from the wrong list.** `required=["name","gst_rate_percent",
"mrp_rupees","cost_rupees"]` (`src/kirana/tools/inventory.py:638`), but the body hard-refuses at
`if not hsn_code:` (`:684`). The "ask all four at once" guidance was written from `required`, which
understates what the tool enforces — hence F3's extra round trips.

---

## Buttons — verdict: **do not ship on** in this state

**Worked.** The catalogue-ambiguity pair and the oversell pair rendered cleanly, capped at two, composer
untouched. Every tap ran as a normal turn in ~3–8 s. Tapping removed the keyboard, so a question cannot
be answered twice — verified, both tapped messages returned `[]` afterwards. A tap **after the
conversation moved on** and a tap **after `/new`** both worked, because the labels are self-contained
sentences: labels as nouns rather than "yes"/"option 2" is a genuinely good call. One-way doors are
correctly bare — `close_day` asked for confirmation with no keyboard and redeemed on the next typed turn.

**Failed.**

- **No echo** — the transcript reads as the bot talking to itself. Fatal as-is.
- **They appear only if the *last* tool result carries them.** `outcome.choices = owner_choices(last_payload)`
  (`conversation.py:301`) reads one payload. Live: *"1 kilo atta chahiye bill mein"* raised a textbook
  ambiguity but got no buttons because `open_bill` ran after `find_products`; *"1000 maggi bill karo"*
  asked the canonical button sentence with no buttons because the model checked with `find_products`
  first; *"put ₹500 on Ramesh's credit"* likewise. From the counter, buttons appear at random.
- **A tool-authored label contradicted the model's prose.** On *"actually make it 500 maggi"* the bot
  wrote *"Bill 100 instead, or leave Maggi as is (6)?"* while the button said **"Leave it off the
  bill"** — a different, destructive action. The comment at `src/kirana/tools/billing.py:388` asserts
  the button cannot contradict the prose; it did, because the static label assumes the line is being
  *added*, not *amended*. The model rescued it; that was luck.
- **Buttons on an already-answered question.** *"atta ka bhaav kya hai?"* listed both prices, then
  asked *"Kaunsa bhaav chahiye?"* with two buttons — tapping buys a redundant round trip.

---

## Pin — verdict: **straight no**

The good part is real: on amendments it edits in place with no new bubble and no service message, and
it unpins cleanly on finalise and discard. The costs outweigh it:

- **It pins empty drafts** — *"1 kilo atta chahiye bill mein"* opened a bill before the owner had chosen
  which atta, so *"Draft bill · ₹0.00"* sat across the top for three turns. (`r2-08-zero-pin.png`)
- **It hijacks the chat-list preview** — the conversation's sidebar preview became
  `gupta_kirana pinned "Draft bill · ₹0...."`. On a phone that is what the owner sees of this bot.
- **Two extra bubbles per new bill** — the pinned message plus Telegram's "pinned" service message.
- **It survives `/new`.**
- **With two drafts open it tracks the wrong one** — it silently re-pinned to a newer empty bill at ₹0.00.
- `"1 lines"` (B2).
- In a screen recording it is a permanent grey bar over the top of the chat for most of the runtime.

The reply text already carries the running total on every amendment, in the owner's own language. The
pin duplicates that and adds six failure modes.

---

## What already works

- **The oversell refusal is still the product**, including the all-or-nothing variant explaining itself:
  *"Rice mein sirf 98 kg stock hai, 200 kg nahi milega. Poora bill hi ruk gaya isliye (all-or-nothing),
  atta bhi nahi chadha."*
- **Wrong units get the arithmetic done in the tool**: *"500 gram = roughly 7 packets (7×70g=490g)…"*
- **A typo plus a mid-sentence reversal in one message survived without a lecture** —
  *"8 packets. nahi ruko, maggi chhodo — 2 kilo rice aur 1 tata slat ka bill banao, cash"* was handled
  in one turn.
- **`list_catalogue` closed F6 properly**, and its refusals name real categories and the real cap.
- **Reply-quoting (P2) now earns its keep** — in the double-send probe the first answer quoted and the
  second did not. No gratuitous quotes in 41 turns.
- **The day close reads like a shopkeeper's day-end**, with cash/UPI split and khata called out
  separately. Asking about the day did not close it.

---

## Proposals

**P9 — take the progress note down.** `delete_message(self._note_id)` in `_Activity.__aexit__`, or edit
the note into the final answer. Highest value per line available.

**P10 — echo the tapped sentence.** In `on_choice`, before running the turn, either send the resolved
sentence as a message or `edit_message_text` the offering message to append *"→ Bill 98 kg instead"*
(no new bubble). **Precondition for shipping buttons on.**

**P11 — collect choices from every tool result in the turn, not just the last.** Accumulate
`owner_choices(payload)` per `ToolResultBlock` and keep the last non-empty group; the "exactly one
ambiguous group" rule still applies within a payload.

**P12 — make the oversell label context-neutral.** The refusal already knows `line_index`; when the
line pre-exists, author `Leave it at {say_qty(existing)}` instead of `Leave it off the bill`.
`src/kirana/tools/billing.py:390`, stays in the tool layer where the numbers are.

**P13 — put the caption fix back on its feet.** Make `artifact_records` idempotent, or drop the
re-normalisation at `conversation.py:300` and dedupe where records are appended. Then add `customer`
to `_CAPTION_LIFTS`.

**P14 — ask for `hsn_code` in the first breath**, keyed off what `add_product` actually enforces
(`inventory.py:684`), not off `required` — and re-use the pack size the owner already typed.

**P15 — read preferences back as sentences (F4).** The data is already there. Skill guidance must say
never to print a key name — *"Default payment is UPI"*, *"Default atta is Aashirvaad 5 kg"* — and to
skip anything the owner did not set. **If a second attempt at guidance still drifts, the honest fallback
is for `get_preferences` to return a pre-rendered owner-facing line per key, the way money returns
`display`.**

---

## Shop state left behind (`data/kirana-ux2.db`, disposable)

- Maggi received, 50 packets @ cost ₹12 / MRP ₹14.
- **INV/2026-27/00001** ₹465.00 UPI; **INV/2026-27/00002** ₹152.00 cash.
- Customer **Ramesh**: ₹500 charged, ₹300 paid, balance **₹200.00**.
- New product **Colgate Strong Teeth 100g** (`COLGAT-STRONG-TEETH`, HSN 3306, 18%, cost ₹42, MRP ₹55,
  stock 0). Product count 15 → 16.
- Two drafts opened and discarded; no stock moved.
- **`close_day` was run** for 2026-08-02 — 2 bills, ₹617.00, GST ₹27.14, cash ₹152.00, UPI ₹465.00.
  **The day is now locked; further bills for 2026-08-02 will be refused. Recreate the DB from
  `data/kirana.db` before the next run.**
- No void, no write-off, no `adjust_stock`.

Screenshots: `/private/tmp/claude-501/-Users-deepeshz2-Documents-bigmantra-kirana-agent/4b918698-8bab-4a5d-907e-a0af471f7199/scratchpad/shots/`
— `r2-01-buttons.png`, `r2-02-after-tap.png`, `r2-03-pin.png`, `r2-04-double-send.png`,
`r2-05-prefs-new.png`, `r2-07-commands.png`, `r2-08-zero-pin.png`, `r2-09-stale-tap.png`,
`r2-10-tap-after-new.png`, `r2-11-add-product.png`.
