# Telegram UX findings — round 3, 2026-08-02

Third live pass, on shipped defaults, and the first one measured **inside the process** rather than
off Telegram Web's virtualised message list. 39 turn records, 37 model turns, fresh
`data/kirana-ux3.db`. Zero errors, zero warnings, zero tracebacks in the server log.

Turn log: `data/turns-r3.jsonl` · scorecard: `python -m kirana --turnlog-report data/turns-r3.jsonl`

Prior rounds: `UX_FINDINGS_2026-08-02.md`, `UX_FINDINGS_R2_2026-08-02.md`.

---

## Verdict: ready to record, after one change (P16)

Ninety seconds of this bot are good and a reviewer will form the right impression from them — the
oversell refusal with buttons matching the prose word for word, the DAY_CLOSED refusal, a typo plus a
mid-sentence reversal plus a tender change handled in one turn, `48 kg sugar left.` in four words.

**The blocker is the progress note, which now flashes.** It is configured for 5 s, lands at a measured
p50 of 6.64 s, and on **9 of the 21 turns it appeared it was on screen under 2 s — 7 of those under
1 s**, minimum **0.5 s**. On a phone that is a bubble that pings, pulls the eye and is gone. Round 2's
defect was a note left standing; round 3 replaced it with a note that strobes. It will happen on
roughly a quarter of the turns in a four-minute recording.

**Also non-negotiable: reload Telegram Web before recording.** F5's caveat reproduced exactly — the
command menu did not exist for the already-open client and appeared on the first reload.

---

## Latency, three rounds

| | round 1 | round 2 | **round 3** |
|---|---|---|---|
| first message on screen — p50 | 5.3 s | 6.2 s | **7.2 s** |
| — p90 | 9.2 s | 12.4 s | **17.0 s** |
| — max | 14.5 s | 20.8 s | **26.8 s** |
| *anything* on screen — p50 | — | — | **6.4 s** |
| bubbles per model turn | 1–2 | 1–2 | **1.0** |
| median tool time per turn | — | — | **33 ms** |
| measurement | DOM stopwatch | stopwatch + server log | **turn log** |

Slower for the third round running. Some p90/max growth is deliberate probes (a 2,809-char catalogue
dump), but not the p50: the median turn takes 7.2 s to produce its first prose, and essentially all of
it is model time.

**The two numbers the stopwatch could never produce:** Telegram queue → handler **p50 692 ms** (the
poll is not the problem), and tool time **p50 33 ms** (the tools are not the problem). On the 19.8 s
credit-sale turn, four tool calls totalled 96 ms.

Eyes and log disagreed exactly once: a 121 s "silence" on turn 1 that was the critic's own send-button
selector failing to click. **The log being empty is what proved the message never left the browser.**

---

## F1–F12, round 2 → round 3

| | round 2 | **round 3** | evidence |
|---|---|---|---|
| **F1** tool names / SKU codes leak | partly | **fixed** | All 37 replies grepped for 28 tool names, 6 preference keys and SKU-shaped identifiers: **zero hits**. |
| **F2** bare documents | partly | **fixed** | `files sent without a caption 0`. PDF `INV/2026-27/00001 · ₹292.00`; deck `2026-07-27 to 2026-08-02 · ₹292.00` (round 2: *no caption at all*). |
| **F3** question after the owner answered | partly | **not exercised** | The add-product probe was correctly refused as already-in-catalogue, so P14's `hsn_code` fix went untested. |
| **F4** preference dump | **not fixed** | **fixed** | No key names, no SKU code, `low_stock_alert` now a sentence, shop identity offered rather than dumped. |
| **F5** BotFather commands | fixed (needs reload) | **fixed; caveat confirmed** | Appeared only after the page reload. |
| **F6** no catalogue listing | fixed | **fixed, and pages** | *"Page 2 of 5 (item 4-6 of 15)"*. |
| **F7** one thought, two bubbles | fixed for text | **fixed for text; still two for docs** | `sends per turn: [1]` on all 37. Files still land 1.9 s after the sentence announcing them. |
| **F8** three questions in one breath | partly | **partly** | Two questions now, but two genuinely different missing facts. No triple-asks. |
| **F9** resent message answered twice | fixed as UX | **regressed** | See M4. |
| **F10** `/new` has no boundary | not fixed | **fixed** | Bold rule over a blockquote, categorically distinct. Residue in M5. |
| **F11** register drift | partly | **fixed for identifiers** | Zero machine identifiers in 37 replies. Hinglish unchanged and correct. |
| **F12** chunking never exercised | unexercised | **still unexercised** | Max 2,809 chars against a 3,900 limit, after a deliberate attempt to force it. |

---

## High

**H1 — the progress note flashes.** Code-verified cause: `_Activity._run`
(`src/kirana/telegram/bot.py:574-591`) does `elapsed += tick` per iteration and **never reads a wall
clock**, so every awaited `send_chat_action` and the note's own send push it later than
`progress_after_s`. Measured drift **+1.64 s** at the 5 s default. Threshold sensitivity computed
against this run's own 37 first-send times, with the drift applied:

| `progress_after_s` | fires at | shows on | median on screen | min |
|---|---|---|---|---|
| 5 (shipped) | 6.6 s | **20/37** | 3.0 s | **0.1 s** |
| 8 | 9.6 s | 10/37 | 5.8 s | 0.0 s |
| **9** | 10.6 s | **7/37** | **8.7 s** | **0.6 s** |
| 10 | 11.6 s | 6/37 | 8.2 s | 3.0 s |

**H2 — the post-`/new` turn is 21.5 s with 29 ms of tool time.** `reset_chat` pops and closes the chat
runtime (`runtime.py:645-652`), so the next message respawns the CLI and re-primes context: 11.4 s
before the first tool call, `cache_creation` 8,216. Session ids confirm it — first turn of each
session is 16.5 s and 18.3 s against 5–10 s for every other turn. **This is the §6 recording's climax.**

**H3 — a one-letter typo on a product name costs a full round trip.** *"1 lifeboy sabun"* →
*"Lifebuoy sabun catalogue mein nahi mila"*, and the owner has to retype the full product name. The
catalogue holds `Lifebuoy Total 10 Soap 125g`. `find_products` matched a hyphenated brand-with-typo
(`parle-g`) and missed a single-letter transposition. The refusal is honest and invents nothing — the
fix belongs in the matcher, not the transport.

## Medium

**M1 — buttons attach to a question they do not answer.** `add atta` → *"Using your default — atta
means Aashirvaad Whole Wheat Atta 5kg.\n\nHow many packets you want on the bill?"* with two buttons
labelled with the two **products**. The prose asks a quantity; tapping the first is a redundant round
trip, tapping the second silently reverses a decision the prose just announced. P11's ChoiceTracker
now collects choices across every tool result, so ambiguity choices survive into turns where the model
has already resolved the ambiguity in prose. Round 2: buttons at random. Round 3: buttons where the
question has moved on.

**M2 — the announcement and the caption say the same thing twice.** Now that captions work, the
sentence announcing the file is redundant.

**M3 — the owner's own reply-quote is discarded.** Code-verified: `KiranaBot.message` reads
`message.text or message.caption` and nothing else (`bot.py:710`); `reply_to_message` is never read
anywhere in the transport. So attaching *"make it 6"* to a specific bill message — the most natural
gesture on a phone, and the brief's own `drop the butter, make it 6 Maggi` scenario — is invisible to
the model.

**M4 — a resent message gets two near-identical full answers.** Round 2's *"Same as abhi bataya:"*
improvement did not hold. Correct behaviour (read-only, different `update_id`), but the owner who
resent because of a 7 s silence cannot tell the books were never at risk.

**M5 — a stale keyboard survives `/new` visually.** The registry is forgotten but Telegram's rendering
is not, so a live-looking button sits directly above a divider saying everything above it is forgotten.

## Low

**L1 — `"Stock: 0 g (out of stock)"` for a kg-sold item.** Same family as round 2's `"1 lines"`.

**L2 — the preference read-back says its language preference is English, in Hinglish.**

**L3 — a chained answer ends in a self-contradicting offer.** DAY_CLOSED: *"Kal jab din khulega, tabhi
finalize hoga. Abhi karoon?"*

**L4 — F12 still unexercised.** Longest reply 2,809 chars against `TELEGRAM_MAX_CHARS = 3900`, after a
deliberate attempt to force a split. The round-2 latent risk stands: `_offer_choices` attaches the
keyboard to `sink.last_message_id`, so a split reply puts the buttons on the second chunk while the
question is in the first.

**L5 — ₹6,298 went onto a khata with no credit challenge**, because `credit_limit_paise` is NULL for
that customer. Working as built; worth deciding whether NULL should mean unlimited.

---

## The four never-seen-by-a-human changes

- **Progress note** — taking it down works perfectly (21 shown, **0 left standing**, including through
  a double-send) and it is genuinely informative on slow turns (3 distinct phrases over 12.5 s on the
  credit sale). Only the threshold is wrong.
- **Tap echo** — mechanically right, attributionally wrong. The appended `→ <label>` lands **inside the
  bot's own grey bubble**, in the bot's typeface, above the bot's timestamp, so the transcript reads as
  the bot answering itself. Round 2's fatal "no trace at all" is fixed; what shipped is a trace
  attributed to the wrong speaker. Everything else is right: single tap enforced, tap after `/new`
  refused with a usable sentence, a tap contradicting the prose absorbed without a lecture in 3.0 s.
- **`/new` boundary** — fixed and it looks right. 2.5 s, no model.
- **Captions** — fixed, and now redundant with the announcing sentence (M2).

## The silence, judged

**It reads as working, not dead — but the typing indicator is doing all the work.** It was continuously
present on every model turn including the 26.8 s one. Retiring narration was right: **every model turn
delivered exactly one message.** Where the model narrated mid-turn it got glued into the single reply
and reads only slightly oddly (*"Checking stock levels now… Nothing running low."* — present tense for
finished work), which is a much smaller cost than two bubbles.

---

## Judging the instrument

It changed how the round was run — the critic stopped taking DOM timings after turn 3. Three fields
earned their place immediately: `ms.progress` separate from `ms.first_send` (without both side by side
the flash would have been called "a brief note" rather than measured at 0.5 s), `tools[].at` (which
proved the 21.5 s turn was 29 ms of tool and 21.4 s of model), and `chat.progress_note.deleted`.

**I1 — `outcome.silent` is true for every dead tap, and the report labels it "a defect".**
`silent = ran and sent_ok == 0`, and `_log_dead_tap` (`bot.py:795-811`) emits the record **before** the
`STALE_BUTTON` send that follows it, and is never told about that send. So the run's headline —
`turns that ended silent 2 <- every one of these is a defect` — **is wrong for both**. One showed a full
sentence, the other a toast. This is the one metric the file exists for, and it reads falsely.

**I2 — a second tap records nothing about which button was tapped.** `_ChoiceRegistry.claim` returns a
`_Claim` with no `entry` on `already_used`, so offered-versus-tapped cannot be reconciled for a double
tap.

**The field wanted and missing: `chat.progress_note.visible_ms`.** `first_send − progress` was computed
by hand for 21 turns, and it is the single number that decides whether the note helps. One field, and
H1 would have been a line in the scorecard rather than an afternoon. Also wanted: the number of
**bubbles** the turn left on screen (prose sends plus files), and which message id the keyboard landed
on, without which L4's split-reply risk stays unverifiable from the log.

---

## Proposals

**P16 — raise `progress_after_s` to 9 and make `_Activity._run` read a wall clock.** One env default
plus replacing `elapsed += tick` with `time.monotonic() - started`. Fires on 7/37 turns instead of 20,
median 8.7 s on screen instead of 3.0 s. Cost: a turn landing at 9 s shows nothing but the typing
indicator — the right trade, since the indicator has never lapsed in three rounds.

**P17 — pre-warm the SDK client immediately after `/new`.** Removes ~11 s from the recording's climax.
Fire a background task after the NEW CHAT notice that re-creates the chat runtime and connects without
sending a prompt. The one proposal that could regress something if the connect and the first real turn
interleave badly; `_chats_lock` and the `busy` flag are where to hang it, and it needs a test that
resets and immediately sends.

**P18 — attribute the tap echo to the owner.** Keep the edit-in-place; change `CHOSEN_PREFIX` from
`"→ "` to something that names the speaker. `parse_mode=HTML` is proven safe on a module constant by
the `/new` notice, so a `<blockquote>You chose: …</blockquote>` renders distinctly — but interpolating
a tool-authored label into HTML needs escaping, which is the real cost, and plain
*"You chose: …"* is the honest fallback.

**P19 — drop choices the model has already resolved in prose.** Cannot be a keyword check on the reply
without becoming a router, so the honest version is in the tool layer: `find_products` should not carry
`owner_choices` when it resolved the ambiguity through a stored preference — at that point it is not
ambiguous, it is decided-with-an-alternative.

**P20 — when a file carries a caption, do not also announce it in prose.** Skill-file instruction, not
code: *say what the document is for, not what it is*. `chat.artifacts[].caption` already measures the
failure case.

**P21 — pass the owner's reply-quote through to the model.** **The proposal most at risk of the
automatic fail, and the line is sharp: the transport must not *read* the quoted text, only *carry* it.**
No branching, no matching, no inspection — concatenate and hand over, exactly as it does with
`message.text` today. Needs a length cap.

**P22 — acknowledge a repeat instead of re-answering in full.** Not a transport change. Re-check
whether the guidance that produced round 2's *"Same as abhi bataya:"* lives in a file read every turn
or one read once — `docs/TOOLS.md` §3's own argument applies directly.

**P23 — clear the keyboard from the last offering message on `/new`.** `_ChoiceRegistry` already knows
the offering `message_id`, and `new()` already calls `forget_chat` and `_unpin_draft`.

**Not proposed, with reasons.** A "Next page" button on `list_catalogue` — that is navigation, the
closest thing in this chat to an intent router; type "next". A button on `close_day` — a one-way door
should cost a sentence. A button on the khata *"open one for him?"* — no closed candidate set exists
for a tool to author, so the label would have to come from the model, which is the one place P6
deliberately did not go.

---

## Two things for round 4's driver

- **Synthetic `el.click()` on an inline keyboard button does not produce a Telegram callback.** Every
  tap in this report was dispatched via `Input.dispatchMouseEvent` through the `cdp` escape hatch.
- The live send button is `Button send main-button` with `aria-label="Send Message"`, and the
  WebBridge `click` does not take a comma-separated selector list.

## Shop state left behind (`data/kirana-ux3.db`, disposable)

Three invoices (₹292.00 cash, ₹6,298.00 on Ramesh's khata, ₹56.00 cash); rice stock now **0**; Ramesh
balance **₹6,498.00** with `credit_limit_paise` NULL; one draft left open deliberately (₹98.00,
blocked by the closed day); **`close_day` run for 2026-08-02**, so the day is locked — recreate from
`data/kirana.db` before round 4. Two `/new` resets, no `add_product` succeeded, no void, no write-off,
no `adjust_stock`, preferences untouched.
