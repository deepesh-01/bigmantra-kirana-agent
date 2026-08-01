# Telegram UX findings — live run 2026-08-02, 02:27–02:54

Source: `telegram-ux-critic` driving @gupta_kirana_bot through Telegram Web against the disposable
`data/kirana-ux.db`. 34 model turns, all seven §3 brief scenarios back to back as one conversation,
plus ambiguity, typo, wrong-unit, contradiction and double-send probes.

**Zero errors, zero warnings, zero timeouts, nothing went silent.**

Every code claim below was re-verified against the source before this file was written. Two apparent
stalls the critic recorded (36.8 s, 250 s) were artefacts of Telegram Web's message-list
virtualisation — the server log shows those turns completing in 5.3 s and 3.6 s. They are not findings.

---

## Latency, measured

| | s |
|---|---|
| p50 | 5.3 |
| p90 | 9.2 |
| max | 14.5 (first message of the session) |
| min | 3.2 |

End-to-end wall clock (send → bubble visible) = model time + 1.5–2.5 s.
Transport-only: `/new` 2.7 s, `/help` 2.0 s.

Typing indicator was continuously visible from ~2.0 s until the reply on **every** model turn
(`typing_interval_s=4.0`, inside Telegram's ~5 s decay). No turn ever looked dead. This is the single
best thing about the run and must not regress.

Two latency facts that drive proposals:

- **The first message of a session is the slowest one a reviewer will ever see** — the SDK spawns the
  bundled `claude` CLI subprocess on first use (+3.1 s).
- **`/new` costs the *next* message 3–4 s** — `reset_chat` disconnects the SDK client, so the CLI
  respawns. Measured 12.0 s and 13.4 s against a 7 s median. That is exactly the §6 recording moment.

---

## Findings

### High

**F1 — Internal reasoning leaked to the owner, in third person, mid-turn.**
Verbatim, first thing on the phone while building a bill:
> *"Owner explicitly said "Aashirvaad atta 5kg" — that's AASH-ATTA-5KG, ₹285.00, matches default too. Building bill now."*

then 6.4 s of nothing, then the bill. Recurred twice more, naming tools:
> *"Need GST slab for Colgate toothpaste, boss — **owner must state it**"*
> *"**No tool here gives full catalogue dump** — `find_products` needs item names, `get_low_stock` only shows what's low."*

Cause, verified: `src/kirana/agent/conversation.py:194` flushes pending assistant text before **every**
`ToolUseBlock` — *"The model said something and is now going to work: that sentence is worth sending
before the tool runs."* True when the sentence is addressed to the owner; false when it is scratchpad.

**F2 — PDF and PPTX arrive as bare files with no caption.**
`src/kirana/telegram/bot.py:229` calls `send_document(chat_id, document=payload, filename=path.name)`
with no `caption=`. Filenames are good (`INV-2026-27-00001.pdf`,
`analysis-2026-07-27_to_2026-08-02.pptx`); the chat-list preview for the whole conversation became
"📎 INV-2026-27-00001.pdf". Scroll back a week and the file bubble carries no total, no customer, no
period.

The data is already in the envelope and is being discarded: `src/kirana/tools/documents.py:501`
returns `invoice_no` and `payable` as siblings of `kind`/`path`; `documents.py:620` returns `period`,
`headline`, `insights`. `src/kirana/agent/artifacts.py:_walk` keeps only
`kind, path, artifact_id, bytes, sha256`.

**F3 — A clarifying question arrived after the owner had already answered it.**
Bot: *"…Tell me pack size, MRP, cost if want add."* → owner sends `colgate 100g, MRP 55, cost 42` →
bot: *"Need GST slab for Colgate toothpaste, boss."* `add_product` requires
`["name", "gst_rate_percent", "mrp_rupees", "cost_rupees"]` (`src/kirana/tools/inventory.py:436`).
The bot asked for three of four. Skill-file fix, not code.

**F4 — Preferences read back as a database dump.** After `/new`:
> *default_brand_atta: AASH-ATTA-5KG / default_payment_mode: cash / invoice_series: INV / language: en / low_stock_alert: 1 / shop_gstin: …*

Twelve raw snake_case keys, a SKU code where a brand name belongs, `low_stock_alert: 1` meaning
nothing to anybody. Not a tool gap — `get_preferences` already returns a `what_it_does` label per key
(`src/kirana/tools/preferences.py:138-142`) and the model dropped it. The scenario *passes*
(`default_payment_mode: cash` survived `/new`); it passes looking like a config file.

### Medium

**F5 — No commands registered with BotFather.** `grep -rn "set_my_commands\|BotCommand" src/ tests/`
returns nothing; the composer has no bot-commands button. `/new` and `/help` work, and `WELCOME`
mentions `/new` in its last line, but a shopkeeper who scrolls past the greeting cannot discover them.

**F6 — There is no way to see the catalogue.** *"show me the full stock list with prices and gst"* is
refused. `find_products` refuses an empty `queries` list (`inventory.py:84-89`), `get_low_stock` only
returns what is low, and no listing tool exists. A genuine hole in the capability surface — and it
produced the worst-worded refusal of the run (F1).

**F7 — One thought split into two bubbles.** *"Maggi stays at 6, adding Tata Salt."* at 6.9 s, the
bill at 9.1 s. Two pings, two bubbles, one thought. Same root cause as F1. Also *"Deck attached"*
arrives 1.5 s **before** the deck.

**F8 — Questions asked two or three ways in one breath.** `add atta` → *"No open bill. How much atta —
and start new bill? Default brand is Aashirvaad 5kg, quantity?"* Three question marks, "quantity"
asked twice. Content right; the owner parses it twice.

**F9 — A resent message is answered twice, in full.** Same GST-breakup request sent 4 s apart → two
identical 413-character tax tables. Correct (different `update_id`, read-only, nothing to dedupe) but
the owner cannot tell from the chat that the books were never at risk.

**F10 — `/new` has no visual boundary.** *"New chat. I have forgotten what we were talking about."* is
an ordinary bubble sitting directly under the previous conversation's PDF.

### Low

**F11 — Register drift.** "boss" ×2, "Finalize karu?", "Bolo kuch aur chahiye toh" alongside clean
English. The Hinglish is arguably correct for a kirana counter — leave it. *"owner must state it"*
addressed **to the owner** is not; same third-person slip as F1.

**F12 — Markdown/chunking never exercised.** Longest bot message 573 chars, median 162. No literal
asterisks. The 3900-char split never fired, so bad-boundary risk is theoretical on this shop's data.

---

## What already works — do not regress it

- **The oversell refusal is the product.** *"Only 100 packets Maggi in stock, can't do 500. Bill still
  has 6 Maggi unchanged. Bill 100 instead, or keep at 6?"* — the number, the reassurance nothing moved,
  the next action, one line.
- **The immutable-invoice refusal explains the mechanism** rather than just saying no: void and reissue,
  new number, the void stays in the records.
- **Typos and Hinglish survive without a lecture.** `kepp at 6 na. also put 1 tata slat` worked.
- **Wrong-unit recovery does the arithmetic.** `500 gram maggi bill karo` → *"…only as 70g packets…
  7 packets (490g, closest) or 8?"*
- **Density where it counts.** `haan open it` did four things in 7.6 s and reported all four in one line.
- **The confirm handshake works across two real turns**, below-cost refusal named the loss, redeemed on
  the next message, no visible seam.
- **Two messages in flight serialise cleanly**, each answer correctly reply-attached (the one case where
  `reply_to` earns its keep: 6.1 s and 11.0 s, correctly paired).

---

## Proposals as accepted for implementation

**P1 — Only send pre-tool text that is addressed to the owner.** `conversation.py:176-195`. Preferred
mechanism: do not flush before a tool call at all; flush on `ResultMessage`, plus a wall-clock release
if the turn has already run past ~8 s. At p50 5.3 s that suppresses narration in almost every turn
while keeping the progress benefit on slow ones. Reads no message content — the no-router property is
untouched. Fixes F1, F7, half of F8.

**P2 — Attach the reply-quote only when it is doing work.** `bot.py:198`. Track the last inbound
`message_id` per chat (transport bookkeeping, not content); pass `reply_to` only when the message being
answered is no longer the newest inbound message in that chat.

**P3 — Document captions.** `artifacts.py:_walk` lifts the sibling keys that are already there
(`invoice_no`, `payable["display"]`, `period`, `headline`); `bot.py:229` passes `caption=`, e.g.
`INV/2026-27/00001 · ₹493.00 · Ramesh`. **The caption may only concatenate pre-formatted `display`
strings — it must never compute or round money.**

**P4 — Make the progress note say what is happening, and edit it in place.** `_Activity`
(`bot.py:95-131`) has the chat; `TelegramSink.on_tool` already receives every tool name. Drop
`progress_after_s` to ~5 s; name the current step from a static `tool_name → phrase` map held in the
transport; keep the first `message_id` and `edit_message_text` on each step instead of posting again.
The map decides no behaviour and reads no message — presentation, not rule. Honest fallback if that
trade is unwanted: generic "Working on it…" at 5 s, edited to "Still on it…" at 15 s.

**P5 — Register `/new` and `/help` with BotFather.** `Application.post_init` → `set_my_commands`, wired
in `build_application` (`bot.py:259`). **These two only — they are transport-level and never reach the
model. Registering `/bill` or `/stock` would be the automatic fail.**

**P6 — Inline buttons on decisions the model itself raised.** Never a button meaning "go to billing" —
that is an intent router with a nicer skin. Only the decision the model raised, in its own words, in
this turn: *"Bill 100 instead, or keep at 6?"*, *"7 packets or 8?"*, *"open a khata page?"*.
**Preferred mechanism: render buttons from the structured `next_steps` field that refusal envelopes
already carry — no new tool.** `callback_data` is an opaque id resolving to the literal sentence the
model wrote; on tap, `CallbackQueryHandler` mints a normal `turn_key = tg:<chat>:<update_id>` and calls
`run_turn` with that sentence as the text, identical to the owner typing it.
**The confirmation guarantee survives because a callback query is a separate update with its own
`update_id`, so the nonce's "redeeming turn_key must differ from the issuing one" rule behaves exactly
as it does for a typed reply.** Constraints: hard cap of three buttons; the free-text composer always
works and is never replaced by a reply-keyboard; buttons only ever appear on a message that already
contains the question in prose, so the chat reads correctly with the buttons stripped; never a button
whose label is a capability name.

**P7 — Pinned running draft.** `pin_chat_message(disable_notification=True)` on the draft bill,
`edit_message_text` on each amendment, unpin on finalise. This is the one proposal whose value is not
certain: pinning emits a service message, the header gains a permanent bar (useful on a phone, clutter
in a recording), and it needs the transport to know which message is "the draft". Build it behind a
config toggle, **default off**, and decide with the second UX round.

**P8 — Close the catalogue-listing gap.** A `list_catalogue` read tool (name, pack, price, slab,
on-hand, reorder level; paged) inside the existing inventory boundary, so F6's refusal becomes
unnecessary. Skill guidance should also forbid naming tools in an outward sentence.

---

## Shop state left behind (all in the disposable `data/kirana-ux.db`)

No `close_day`, no `void_bill`, no write-off, no `adjust_stock`.

- Received 50 packets Maggi @ cost ₹12 / MRP ₹14.
- Customer **Ramesh** created.
- **INV/2026-27/00001** — ₹493.00 on Ramesh's khata (2 kg sugar, 1× Aashirvaad atta 5 kg, 6 Maggi, 1 Tata Salt).
- Khata payment ₹300 → balance **₹193.00**.
- **INV/2026-27/00002** — ₹44.00 cash (2 Maggi at an acknowledged below-cost ₹8.00 override, 1 Tata Salt).
- `default_payment_mode` = `cash` for owner `1089113785`; the shop-wide `'*'` row still reads `upi`, by design.
- Two `/new` resets. Product count unchanged at 15 — the Colgate add was abandoned deliberately, to test F3.
- Artifacts on disk: `data/artifacts/INV-2026-27-00001.pdf`, `data/artifacts/analysis-2026-07-27_to_2026-08-02.pptx`.

Screenshots: `/private/tmp/claude-501/-Users-deepeshz2-Documents-bigmantra-kirana-agent/4b918698-8bab-4a5d-907e-a0af471f7199/scratchpad/shots/`
— `10-bill.png` (narration leak), `20-pdf.png` (bare PDF), `30-gst-double.png` (double-send),
`40-toolnames.png` (tool names + immutable-invoice refusal), `50-new.png` (`/new` boundary),
`60-prefs.png` (pref dump), `70-final.png` (the four-field round trip).
