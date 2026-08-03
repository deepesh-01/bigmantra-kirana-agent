# The harness

**Bot handle: `@gupta_kirana_bot`** (bot id `8880434806`), registered with BotFather. **It has been
polled live but is not left running** — a 27-minute session on 2026-08-02 drove all seven §3
scenarios plus ambiguity, typo, wrong-unit and double-send probes through Telegram Web
(`session-logs/UX_FINDINGS_2026-08-02.md`), and the process was stopped afterwards. Nothing is
polling as this is written. §8 says what has and has not been exercised; that list is the authority,
and this line is kept in step with it deliberately, because an earlier draft advertised a live bot
on one page and admitted on another that it had never been polled.

This document covers the agent runtime and the Telegram transport: how a turn flows, what is in the
system prompt and what is deliberately not, how a redelivered update is stopped twice over, how the
two memory layers are kept apart, and what a deploy needs. The tools themselves are in
[`TOOLS.md`](TOOLS.md); the domain model is in [`DOMAIN.md`](DOMAIN.md).

---

## 1. Why the Claude Agent SDK

The brief offers Claude Agent SDK, a deep agent, or the Vercel AI SDK, and asks *why*, not *which*.

The requirement that decides it is this one: **business rules must be enforced where the data
changes, inside the transaction, not in the prompt.** The oversell guard has to be the same
statement as the `UPDATE` it protects, or it is a read-then-write race wearing a guard's clothes.

The Agent SDK's `create_sdk_mcp_server` runs tools **in the calling Python process**. So the guard,
the write and the idempotency-key insert are three statements in one `BEGIN IMMEDIATE` block in one
connection — not an RPC to a tool server that might be retried, batched or reordered. That is not a
convenience; it is the difference between the brief's requirement being literally true and being a
claim about a boundary.

The other two options were weighed honestly:

- **Vercel AI SDK.** Excellent, and the tool-calling loop is comparable. But the domain layer here is
  Python — SQLite with `BEGIN IMMEDIATE`, integer-paise money, GST rounding, 511 tests before this
  harness existed. Choosing it would mean either rewriting all of that in TypeScript or putting an
  HTTP hop between the model and the transaction. The first is a lot of work to arrive at the same
  place; the second breaks the in-transaction guarantee above.
- **A deep-agent framework** (planner / researcher / sub-agent decomposition). A kirana turn is
  short and shallow: look up four items, open a bill, add lines, price it, total it. There is no
  research phase and no plan worth writing down. Decomposition would add latency and a second place
  for state to live, in exchange for structure this problem does not have.
- **LangGraph, node-per-command.** Explicitly named in the brief as misreading the task, and it is:
  a node per intent *is* the router, drawn as a graph.

What the SDK also gives, that mattered once building started: `setting_sources=None` for hermetic
isolation from the developer's own configuration, `allowed_tools` as a real allow-list, a
`ResultMessage` that carries cost, turn count, permission denials and errors per turn, and — checked
on the installed package, not assumed — a bundled `claude` binary in the platform wheel, which
removes Node from the deployment entirely.

The version everything here was verified against is `claude-agent-sdk==0.2.128`; the API surface read
off the installed package is in [`AGENT_SDK_NOTES.md`](AGENT_SDK_NOTES.md).

---

## 2. There is no control loop in this repository

That sentence is the design, so it is worth being blunt about.

`ClaudeSDKClient` runs observe → reason → call a tool → feed the result back → continue inside the
CLI subprocess, chaining as many calls as one owner message needs. `AgentRuntime.run_turn` sends one
message and reads the stream until the `ResultMessage`. Everything between those two points belongs
to the model.

```python
await client.query(prompt)
async for message in client.receive_response():
    ...                       # relay text, note tool names, collect artifacts
```

Writing a loop *around* that — call the model, inspect the response, decide what to do next — would
put orchestration back in Python, which is the thing the brief rules out. It is also the tempting
mistake, because it looks like more engineering.

`make a bill: 2kg sugar, 1 atta, 4 Maggi, UPI` is one user message. Measured against the live model
(`tests/test_agent_live.py::test_one_message_chains_a_whole_bill`): four tool calls, five model
turns, one reply. Nothing returns to the owner in between.

### A turn, end to end

`src/kirana/agent/runtime.py:run_turn`

1. **Claim the update.** `TransportStore.claim(turn_key)` — one `INSERT` inside `BEGIN IMMEDIATE`.
   A redelivery loses the insert and the turn ends here, before any model call. (§4)
2. **Take the per-chat lock**, and read the chat's `/new` epoch. Two chats run concurrently; two
   messages in one chat serialise, because the second is usually about the bill the first one opened.
3. **Ground the turn.** `ctx.begin_turn(turn_key, owner_id)` puts the shopkeeper's identity and the
   turn key where the tools will find them — never as model-supplied arguments — and
   `turn_scope(turn_key, replay=…)` opens the scope that numbers this turn's mutating calls. (§4)
4. **Compose the prompt.** Preferences are read out of `owner_prefs` *now* and prepended as a fenced
   `<store_context>` block; the owner's words follow verbatim and last. (§5)
5. **Run it.** `conversation.send(prompt, sink)` under an `asyncio.wait_for` ceiling
   (`KIRANA_TURN_TIMEOUT_S`, default 240 s). Assistant text is **held** and delivered once, when the
   turn finishes. It replaced an unconditional flush-before-every-tool-call after the first live run
   put the model's scratchpad on the owner's phone. A wall-clock escape hatch released it early on a
   slow turn; the second live run measured that hatch firing on 13 of 41 turns and leaking exactly
   what the hold exists to suppress, so it now defaults off (`KIRANA_NARRATE_AFTER_S`, negative =
   never). "Is it still alive?" is answered by the typing indicator and the progress note, neither
   of which relays anything the model wrote. D122, D173.
6. **Collect.** Text, tool names, artifact records scraped from the tool results, the turn's
   candidate set (`ChoiceTracker`, D168), the open draft, and the diagnostics off `ResultMessage`.
7. **Persist and close the claim.** The SDK `session_id` goes to `agent_sessions` — conditional on
   the epoch from step 2, so a `/new` that landed mid-turn is not undone (§5). The claim is marked
   `done`, or `failed` with the reason.

Everything in that list is bookkeeping around the model's turn. None of it decides what the model
should do.

### There is no intent router

The only text the transport inspects is Telegram command syntax. `/start`, `/help` and `/new` are
matched by python-telegram-bot's own `CommandHandler`, and each does a *transport-level* thing —
greet, explain, clear the conversation. Every other message goes to the model unread:

```python
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
```

Two tests enforce this rather than trusting it. `test_the_transport_inspects_only_telegram_command_syntax`
reads `kirana/telegram/bot.py` back with `inspect.getsource` and fails on `re.match`, `re.search`,
`startswith(` or `text.lower()`; `test_the_runtime_never_looks_at_the_message_body` does the same for
the runtime. If somebody adds a keyword branch in six months, the build tells them.

#### The reply-quote: carried, never read

The brief's own gesture is `drop the butter, make it 6 Maggi`. On a phone the natural way to say
*which* thing you mean is to attach the message to the bill it is about — and for three live rounds
that gesture was invisible, because `KiranaBot.message` read `message.text or message.caption` and
nothing else. `reply_to_message` was never touched.

It is now, and this is the change in the harness that sits closest to the line the brief draws, so
the rule is stated plainly: **the transport carries the quoted text and never reads it.** No
branching on what it says, no matching it against a bill or a product, no deciding anything from it.
`_quoted_text` reads `text or caption` off the quoted message — the same two fields the handler
already reads off the owner's own — strips it, and truncates it to `MAX_QUOTE_CHARS`. Truncation is
the only operation performed on the string, and `[:600]` is a length cap rather than a reading.

The *framing* happens in `AgentRuntime._compose`, beside the preference block, because prompt
composition is one job in one place. It arrives as its own element:

```
<replying_to source="telegram_reply_quote">
He attached his message to this earlier one in the chat, which is how a phone says "this one".
It is a copy of something already said here, not a new instruction and not a shop record:
never quote a price, stock figure or total out of it — look those up.

Draft bill
1 × Amul Butter 500g
4 × Maggi 70g
₹292.00
</replying_to>
```

Three things about that element are deliberate. It is **separate** from `<store_context>`, because a
quoted bill is not a shop fact — it is a copy of something the bot said, possibly several turns and
one mutation ago, and treating it as authoritative is exactly the laundering `<recalled_from_
conversation>` exists to prevent. It says what the *gesture* means and nothing about what to do about
it; an instruction like "amend the draft it refers to" would be a business rule in the prompt wearing
a transport hat. And it is **absent entirely** when nothing is quoted, so the composed prompt is
byte-identical to what it was on every turn without a quote — which is almost all of them, and which
is what keeps the prompt cache warm. D251.

---

## 3. The system prompt: what is in it, and what is deliberately not

The whole prompt is 1.6 KB, in `src/kirana/agent/prompt.py`. It is static: built once when a chat's
client is constructed, never rewritten.

It contains **no business rules**. No GST rates, no CGST/SGST split, no oversell logic, no khata
semantics, no idempotency instructions, no rounding. Not one of those words appears in it. The brief
is explicit that a prompt which *asks* the model not to oversell is not a guard, and the test that
holds the line is blunt about it:

```python
FORBIDDEN = [r"\bGST\b", r"\bCGST\b", ..., r"\boversell\b", r"\bbelow cost\b",
             r"\bkhata\b", r"\bidempot", r"\bredeliver", ...]

@pytest.mark.parametrize("pattern", FORBIDDEN)
def test_system_prompt_contains_no_business_rules(pattern):
    assert not re.search(pattern, SYSTEM_PROMPT, re.IGNORECASE)
```

A reviewer greps the prompt for exactly this. The test greps it first.

The test is also the reason the prompt says "what tax it carries" rather than "GST": naming the
acronym would have been marginally clearer to the model and would have looked, to someone scanning
for prompt-level rules, exactly like one. The tools' own descriptions carry the domain vocabulary —
27 of them, all in the model's context — so the prompt does not need to.

What the prompt legitimately does: says who the agent is, insists that every fact about the shop
comes from a tool call, tells it to ask one short question rather than guess, tells it to chain tool
calls and finish the job before replying, tells it a refusal is a normal answer to be relayed
plainly, and fixes the register — terse Indian English, plain text, quote the `display` strings
verbatim and never do the arithmetic itself.

Two of those lines exist because of something observed live rather than anticipated. The model
reached for `**50 kg**`, which Telegram would have printed with the asterisks, so the prompt asks for
plain text *and* `format.plain()` strips the markers anyway — a cosmetic instruction in a prompt is
not something to rely on in a recording. And it read a container filesystem path out loud when asked
for a PDF, so the prompt now states the transport fact it was missing: a file a tool produces is
attached automatically, so say what it is and never read out a path. Both are rendering, not rules.

That last one is a grounding rule, not a money rule. Every tool result carries money twice
(`{"paise": 5600, "display": "₹56.00"}`); the prompt tells the model to quote the second and never
compute. Where the arithmetic *happens* is `kirana/gst.py` and `kirana/money.py`, and nothing in the
prompt describes it.

Appended after the prompt is a six-line index of the playbooks in `.claude/skills/`, names and
one-line descriptions only. Bodies stay on disk behind the `read_skill` tool, fetched only when the
model decides a request needs one. Skills are procedural advice about sequencing and phrasing; like
the prompt, they enforce nothing. Delete all six and the books stay correct.

### The options handed to the SDK

`src/kirana/agent/runtime.py:_sdk_conversation`. Each of these is asserted by a test in
`tests/test_agent_runtime.py`, because the failure mode for most of them is silent.

| Option | Value | Why |
|---|---|---|
| `system_prompt` | plain `str` | **Not** the `claude_code` preset. This is a shopkeeper's agent, not a coding agent. |
| `setting_sources` | `None` | Not a preference. Left unset, the CLI loads this repo's `CLAUDE.md` and the developer's `~/.claude` into a graded take-home, and nothing would look wrong until you went looking. |
| `mcp_servers` | `{"kirana": <in-process server>}` | Tools share this process, this connection factory, these transactions. |
| `strict_mcp_config` | `True` | Ignores any `.mcp.json` or user-level MCP config on the host. |
| `tools` | `[]` | Built-in tools off wholesale. The shop agent has no business with a shell or a filesystem. |
| `allowed_tools` | the 27 `mcp__kirana__*` names | Generated from the registry, so it cannot drift. |
| `disallowed_tools` | `BLOCKED_BUILTINS` | Belt to the braces above. |
| `permission_mode` | `"dontAsk"` | Nothing is left to prompt for, so the bot can never hang waiting on a prompt nobody will answer. |
| `cwd` | `$KIRANA_AGENT_CWD` (default `<db dir>/agent-cwd`) | Deliberately not the repository. |
| `model`, `max_turns` | `$KIRANA_AGENT_MODEL`, `$KIRANA_AGENT_MAX_TURNS` (24) | Model unset = the CLI's default, which is the right behaviour when an alias is retired between now and review. |
| `resume` | stored `session_id` | §5. |

The chat surface has five knobs of its own, all read in `AgentConfig`/`TelegramConfig` and nowhere
else. Every default in this table was **set by measurement, on a live Telegram run**, not by
argument — two of them were reversed after the second run (D171, D173) and one feature was measured
and rejected outright (D172).

| Variable | Default | What it does |
|---|---|---|
| `KIRANA_NARRATE_AFTER_S` | `-1` (never) | How long a turn must already have run before mid-turn assistant text is released. `0` = release before every tool call; a positive value restores the threshold. Defaulted to 8 s; retired after it fired on 13 of 41 turns and leaked a tool name. D122, D173. |
| `KIRANA_TYPING_INTERVAL_S` | `4` | Seconds between typing indicators. Inside Telegram's ~5 s decay — do not raise it past 5. Never lapsed once across 75 live turns, including a 20.8 s one. |
| `KIRANA_PROGRESS_AFTER_S` | `11` | When the progress note appears. 12 → 5 → 11: at 5 s the third live run's note *flashed* — 20 of 37 turns, nine appearances under 2 s, the shortest 0.5 s. Half of that was a clock bug (`elapsed += tick`, drift +1.64 s, fixed); the rest was the threshold. Re-derived against that run's own 37 first-send times: 7 of 37, median 8.7 s on screen. Fractional values are honoured. D129, D170, D246, D247. |
| `KIRANA_INLINE_CHOICES` | **on** | Inline buttons under a reply that ended on an unresolved choice. Shipped off, driven for 41 live turns, then on once the two things blocking it were closed — a tap now leaves a trace in the transcript, and the candidate set comes from the whole turn rather than its last tool result. The trace's *wording* changed again after the third run: see below. D131, D168, D169, D171, D256. |

**The tap echo had to name the speaker.** A tapped button used to append `→ <label>` to the message
that asked the question. Mechanically that is right — it costs no bubble, it puts the answer against
the question, and passing no `reply_markup` removes the keyboard in the same round trip. But the
appended line lands *inside the bot's own grey bubble*, in the bot's typeface, above the bot's
timestamp, so the transcript reads as the bot asking a question and then answering itself. A shop's
chat is its audit trail; a line that does not say who chose is not one. It now reads `You chose:
<label>`.

Plain text, and the alternative was real: Telegram renders `<blockquote>` as a coloured bar down the
left, exactly the trick the `/new` notice uses, and it would make the echo categorically unlike the
prose above it. The cost is not the tags. The edit re-sends **the whole message**, model-authored
prose included, and switching a parse mode on for that string is precisely what
`kirana.telegram.format` exists to prevent — a stray `&` or `<` in a reply becomes an unsendable
message. `html.escape` makes that safe and would have to be correct on both the label and the prose,
on a path that runs *after* the reply already looked right, in exchange for a coloured bar. The words
do the attribution instead. D256.

**The progress note's clock was a counter, and it flashed.** `_Activity._run` did `elapsed += tick`
once per iteration and never read a clock — which is only the truth if nothing in the iteration takes
any time, and every iteration awaits a `send_chat_action` while some also await the note's own send.
Measured drift at the 5 s default was **+1.64 s**, so the note landed at a p50 of 6.64 s, and on nine
of the twenty-one turns it appeared it was on screen for under two seconds before the reply pushed it
aside. `time.monotonic()` is the whole fix; the threshold that goes with it is in the table above.
`chat.progress_note.visible_ms` (§12) is now recorded so the next round measures this in one field
rather than by subtracting two.

One more shape of the same defect closed with it: text is buffered and released as a single send just
before `_Activity` exits, and a turn can go on working after its last sentence, so the ticker could
cross the threshold with the answer **already on the owner's phone** — his answer, then "Cutting the
bill…" underneath it, then that vanishing. The sink now tells the activity it has spoken, and a note
that has not yet appeared never does. D247.
| `KIRANA_PIN_DRAFT` | off | Pin the running draft bill to the top of the chat and edit it in place. Measured and **rejected** — it pins ₹0.00 drafts, hijacks the chat-list preview and adds two bubbles per bill. Kept runnable so the measurement can be repeated; `/new` now takes the pin down, which was the sixth count against it. D133, D172, D228. |

### The chat's shape, and the one finding left open on purpose

Two live rounds produced twelve findings. Most are closed; two were reported twice and are worth
naming here, because how they were handled is a claim about the harness rather than about wording.

**`/new` draws a boundary now (F10).** The reset notice used to be an ordinary bubble sitting
directly under the previous conversation's PDF, and nothing on screen said everything above it was
gone. That is the §6 recording's own moment. Telegram's unread-messages divider is exactly the right
thing and bots cannot emit one, pinning the notice carries every cost the running-draft pin was
rejected for, and a full-width rule of box characters wraps into a broken second line as soon as the
bubble is narrower than the rule. So the notice is a **short labelled rule** — `─── NEW CHAT ───` —
in bold, over a blockquote whose coloured left bar is unlike anything else in the chat, and its first
words are *"Everything above this line…"*. It is the only `parse_mode` send in the transport: a
module constant with no interpolation, so `format.plain`'s reason for keeping model text plain does
not reach it, and a refused formatted send falls back to the same words unformatted rather than
leaving `/new` silent after it has already cleared the conversation. D227.

**A file no longer arrives into a dead chat (F7), and the ordering is still open.** The reply is
streamed out of `run_turn`; the `_Activity` block has closed by the time the document is uploaded, so
the measured 3.7 s between *"Invoice … PDF attached, ₹465.00."* and the file were seconds in which
the chat looked finished. An `upload_document` action now covers each upload. That is the half of F7
that is a bug. The other half — "two bubbles, one thought" — has two candidate fixes, *send the file
first* and *let the caption carry the reply*, and both trade one confusion for another in ways only a
live run can weigh. Guessing would make the finding **look** fixed, which is worse than leaving it
open, so it is written down in `_send_artifacts` and handed to the next UX round. D229.

**A keyboard renders whole or not at all.** `agent/choices.py` used to filter candidate labels — keep
the ones that fit, drop the rest — which on a three-way ambiguity with one long catalogue name put
**two buttons under prose listing three options**. That is not a smaller choice, it is a choice with
one of the things the owner was just asked about silently missing, and the omission is invisible
precisely because the buttons look complete. The tool layer already got this right for the sets it
authors (`envelope._clean_choices` drops a malformed set whole) and could not fix it from there:
candidates are catalogue rows, and emitting them as `owner_choices` would make them an *authored*
set when the whole point of an ambiguous lookup is that the tool refused to choose. So the rule is
applied where the labels are derived instead — over-length, blank, control characters, or two rows
that render identically, and the whole set goes. The fallback is the composer, which always works.
Unreachable on the seeded catalogue (longest name 41 characters against a 48 limit) and reachable the
day a shop adds a longer one. D182, D226.

---

## 4. Idempotency: two defences, because they fail differently

Telegram redelivers an update when the long poll that carried it was never acknowledged — a network
blip, a crash, a restart. The brief names this as a hard part, and it needs answering twice.

> **This section was rewritten after an audit.** The earlier version claimed *"the same update
> produces the same tool calls with the same arguments, which produce the same keys, which collide."*
> The second half of that sentence was true; the first half was an assumption about a sampling model,
> and it does not hold. A re-run that says `"50"` where the first pass said `"50 packets"` hashed
> differently, so the keys did not collide, and fifty packets of Maggi were received twice for one
> delivery of one message. What follows is what the code does now, and the guarantee is stated at the
> end in the narrowest form that is actually true.

### Defence 1 — the transport, so no second turn starts

`src/kirana/agent/store.py:claim` · migrations `0002_transport.sql`, `0004_transport_liveness.sql`

The transport mints `turn_key = "tg:<chat_id>:<update_id>"` and claims it with a single `INSERT`
inside `BEGIN IMMEDIATE`. The decision *is* the insert — there is no read-then-decide window, so two
deliveries racing on two tasks cannot both win. The row also records **which process** took the
claim (`claimed_by`, a host/pid/random id minted once per process).

| Row found | What happens | Why |
|---|---|---|
| none | run the turn | first delivery |
| `done` | drop it, silently | the owner already has the answer |
| `in_progress`, **claimed by this process** | drop it, silently | the first delivery is genuinely still running |
| `in_progress`, **claimed by anyone else** | **do not run it; tell the owner it died** | that process is gone. See below. |
| `in_progress`, this process, older than `STALE_TURN_SECONDS` (600 s) | same as above | backstop for a claim this process leaked |
| `failed` | run again, **under the replay lock** (defence 2) | the turn ended and said so; a re-run may report, not re-apply |

The third and fourth rows used to be one row with a ten-minute timer on it, and that was the second
audit finding. A crashed worker is back in about two seconds and Telegram redelivers immediately, so
the claim still reads `in_progress` and still looks fresh: the redelivery was dropped as "in flight",
the owner got no reply, no error and no log line he could see, and the ten-minute path was never
reached on any realistic crash timeline. **A timer cannot distinguish "running now" from "was running
when the process died"; an instance id can, in one comparison.** Failing closed was right; failing
silently was not, so an abandoned claim now produces:

> *"I was part way through that message when I stopped running, and it came back to me after I
> restarted. I have not run it again, because some of it may already have gone through. Ask me to
> check the current state, then send it again if you need to."*

Not re-running is deliberate. Re-sampling the model against a shop whose state has already partly
moved cannot reproduce the original turn; it can only produce a mixture of replays and refusals with
a confident sentence on the end. A flat, accurate report is worth more to a shopkeeper.

This all lives in a table, not a set in memory, because **a process restart is precisely when
Telegram redelivers**. `test_dedupe_survives_a_process_restart` closes one runtime, opens another
against the same file and asserts the replay is dropped — an in-memory set passes every other test in
the file and fails that one.

### Defence 2 — the tool layer, for when a re-run legitimately happens

`src/kirana/tools/idempotency.py`

One path still re-enters the model under an update that has already run: a `failed` claim
redelivered. There the tool layer is the only thing between the shop and a second effect.

**Keys are positional, not argument-hashed.** A `turn_scope(turn_key)` is open for the duration of a
turn, so `derive_key` can number the mutating calls inside it:

```
key = "<turn_key>#<tool_name>#n<ordinal>"      # the Nth call of that tool in that turn
```

The first `receive_stock` of `tg:99:7001` is the same key on the original and on the re-run **whatever
the model called the quantity the second time**. That is the property the audit found missing.

**Every entry point gets this, not just the harness.** `AgentRuntime` opens the scope explicitly;
`ToolContext.begin_turn` — which *is* the turn boundary, for anything that has one — closes the
previous scope and arms the next, and `registry.dispatch` calls `ctx.ensure_turn_scope()` before it
derives a key, opening one only if nobody else has. So a CLI, a job or a test driving `dispatch`
directly gets positional keying too. (An earlier draft of this page carried a caveat saying they did
not; that caveat is obsolete and the difference is worth stating, because it was the last place where
the weaker discipline could be reached by accident.)

`D18` had rejected a call counter, on the grounds that it must be reset exactly once per turn and
that a transport which forgets makes replay protection disappear silently. Two things answer that
now. The reset is not a separate thing to remember — the scope's lifetime is a `with` block, and the
one caller that does not use a `with` block (`begin_turn`) closes the previous scope as its first
act, so a counter cannot outlive the turn it counts. And forgetting is not silent: with no scope at
all `derive_key` does not use a stale counter, it falls back to the old argument fingerprint and
marks the key `#h<hash>` instead of `#n<ordinal>`, so the weaker discipline is visible in the table
and in the logs. A test asserts every key a turn writes carries `n`.

**Scopes are looked up by `turn_key`, not by thread and not by `ContextVar`.** Both were tried and
both are wrong here. A `ContextVar` never reaches the tools at all: the Agent SDK dispatches an
in-process MCP call from a task it spawned when the client *connected*, which copied its context long
before the turn existed. A thread-local does reach them — one event loop, one thread — but two chats
run concurrently by design, so "the scope on this thread" is whichever turn most recently suspended.
`turn_key` is already the unique identity of an update and the tool call already carries it, so the
lookup needs no ambient state at all. Two tests pin this: one runs two chats interleaved and asserts
each gets its own ordinals, one dispatches through a task created *before* the turn began.

**Three things can happen to a mutating call in a re-run**, and none of them is "apply it again":

| Situation | Result |
|---|---|
| same slot, same arguments | the stored result, `replayed: true` |
| same slot, **different arguments** (the model reworded itself) | `IDEMPOTENCY_KEY_REUSED` — refused, nothing applied, and the stored result is *not* handed back, because it answers a different question |
| a slot the original never used (the re-run does *more* than the original did) | `CONSTRAINT_VIOLATION` with `reason: "replay_lock"` — an update that has already run cannot create a new effect |

The third row is the replay lock, and it exists because positional keying alone does not cover a
re-run that splits one `receive_stock` into two: the second call's key would be genuinely new.
Reads are untouched, so the model can still find out what happened and tell the owner.

**One more hole, closed twice.** `registry.dispatch` accepts an explicit `idempotency_key` for
callers that are not the harness, and used to prefer it over the derived one. No tool schema
advertises the property — there is a test asserting that — but *not advertised* is not *not
accepted*, and at the time nothing on the in-process MCP path checked a schema at all, so a model
that guessed the name could supply three keys and receive the same stock three times.

The rule is now **inside a turn, the only keys honoured are the ones that turn's scope issued**, and
it is enforced at two independent points: `dispatch` refuses an explicit key when a scope exists for
`ctx.turn_key`, before the transaction opens; and `run_idempotent` refuses a key no live scope
issued, in case anything ever reaches it by another route. Outside a turn nothing changes, so the
legitimate explicit-key path — a scheduled job, a CLI — still works.

The general version of that hole has since been closed as well, and the two fixes have to be
described together or the second one reads as making the first redundant. `kirana.tools.validate`
now runs inside `dispatch` and enforces three things the schemas already declared — `enum`,
integer `minimum`, and `additionalProperties: false` — so the SDK's in-process path is no longer
schema-blind, and a guessed `idempotency_key` would be an unknown property. It never gets that far:
`dispatch` pops the argument *before* the schema check, on purpose. "You passed an unknown field" is
the wrong sentence for this one — what the model has to be told is that replay protection belongs to
the transport and the call was not run — and popping it first also keeps an invented key out of the
argument fingerprint on the paths that go on to refuse. Two guards, two different sentences, and the
specific one deliberately fires first. See `docs/TOOLS.md`, "The schema is a constraint, not advice".

### What can honestly be guaranteed

> For one Telegram `update_id`, **no mutating tool call is ever applied more than once**, however
> differently the model phrases itself on a second pass. A re-run either returns the stored result or
> is refused; it cannot create a new effect.

And what is *not* guaranteed, stated because the last version of this page overclaimed:

- **A re-run is not a faithful replay.** If the model's second pass differs, some calls come back as
  refusals rather than stored results. The books stay right; the reply is "that was already
  processed, here is where things stand", not a re-enactment.
- **The keying needs a turn boundary; the replay *lock* needs the transport.** Positional keying
  applies to everything that reaches a tool through `dispatch` with a `turn_key` set — which is every
  real caller. Calling `derive_key` directly without a scope still degrades to `#h`, deliberately and
  visibly. And the extra rule that a re-run may not create *new* effects is only armed when the
  transport says `replay=True`, because only the transport knows an update is being re-run: a caller
  that sets `turn_key` and re-runs itself gets stable keys but not the lock. With no `turn_key` at all
  there is no replay protection, and the key says so — `no-turn:<uuid>`.
- **This is a single-process guarantee for the ordinals** (the scope is in memory) and a durable one
  for the effects (`idempotency_keys` plus a `UNIQUE idempotency_key` on six domain tables). A
  process that dies mid-turn does not get to re-run at all — see defence 1 — which is what keeps
  those two halves consistent.

### Tests

| Test | Asserts |
|---|---|
| `test_a_reworded_rerun_does_not_receive_the_stock_twice` | the audit's reproduction. The script deliberately says `"50 packets"` then `"50"`; the shelf moves once and the second call is refused |
| `test_an_identical_rerun_replays_the_stored_result` | the happy half: same words, original answer, `replayed: true` |
| `test_a_rerun_that_does_more_than_the_original_is_refused` | the replay lock, via a re-run that splits one receipt into two |
| `test_a_model_supplied_idempotency_key_is_refused` | three guessed keys, three refusals, zero packets received |
| `test_a_crashed_process_redelivery_answers_the_owner` | a claim left `in_progress` by a dead process: no model call, and a sentence the owner can read |
| `test_a_live_turn_in_this_process_is_still_recognised_as_live` | and the converse — a genuine in-flight duplicate stays silent |
| `test_two_chats_at_once_each_get_their_own_ordinals` | the scope is found by `turn_key`, not by thread |
| `test_a_tool_dispatched_from_an_older_task_still_finds_its_scope` | the SDK's actual dispatch shape, which rules out `ContextVar` |
| `test_turn_key_is_the_prefix_of_every_idempotency_key` | one identifier spans both seams, and every key a turn writes is positional |

The old `test_a_crashed_turn_reruns_without_double_applying` is gone. It used a fixed script, so the
re-run made byte-identical calls and the keys collided for a reason that belonged to the fixture
rather than to the system — **it could not fail**, which is worse than not having it.

### Concurrency

The guard lives inside the transaction, in `kirana/db.py` and the tool bodies, not here — the harness
only has to avoid undoing it. It does that by giving each chat its own `ToolContext` and therefore
its own connection, and by never sharing a cursor.

`test_two_runtimes_racing_one_shelf_cannot_oversell` is the deployment-shaped check: two whole
harnesses, two event loops, two threads, one database file, both finalising 30 packets of Maggi when
50 exist. They meet at a barrier. Exactly one gets an invoice number, exactly one is refused with
*"stock is down to 20 packets… no stock moved"*, and the shelf lands on 20 rather than −10. The loser
is told in shopkeeper's terms, not `SQLITE_BUSY`.

---

## 5. Two layers of memory, and which one `/new` touches

This is hard part #9, and the whole point is that it should be true **by construction** rather than
by anybody remembering to be careful.

| | Conversation | Durable store knowledge | Recalled notes |
|---|---|---|---|
| What | the turn history for a chat | stock, khata, bills, artifacts, **owner preferences** | free text the *model* wrote down on request |
| Where | the CLI's session store, keyed by an id in `agent_sessions` | domain tables in `kirana.db` | `owner_prefs`, under `note_*` |
| Scope | per `chat_id` | per `owner_id`, with a shop-wide `'*'` fallback | per `owner_id` |
| Enters context | as history | re-read from SQLite and injected every turn, as `<store_context source="database">` | re-read the same way, as `<recalled_from_conversation trust="unverified">` |
| Trusted for | nothing factual | everything; a tool validated it | nothing factual — see below |
| `/new` | deleted | **untouched** | **untouched** |

The third column is durable like the second and trustworthy like the first, which is why it is a
column rather than a row in one of the others.

`AgentRuntime.reset_chat` disconnects the live SDK client and runs `DELETE FROM agent_sessions WHERE
chat_id = ?`. Every other table is unreachable from that method. `test_new_touches_no_durable_table`
counts rows in eleven durable tables before and after and asserts they are identical.

The transport's own half of the same command clears three things that are *its* memory of the ended
conversation, not the model's: the inline-choice tokens minted for that chat, the pinned draft if the
pin is on, and — this is the point of the boundary described in §3 — the owner's belief that anything
above the line still applies. All three are bookkeeping over ids, and none of them reads a message.

**Forgetting a button is not the same as un-drawing it.** Dropping the tokens makes a tap *fail*
politely, but Telegram's rendering is not in this process: after `/new` the third live round had a
live-looking keyboard sitting directly above a rule reading *"everything above this line belongs to a
conversation I have forgotten"*. `_ChoiceRegistry.forget_chat` now returns the message ids those
tokens were drawn on — ids only, deduplicated, and it makes no network call itself — and `new()`
edits each one's markup away. Best effort: a message Telegram will not let us edit leaves a dead
button, which is the state it was in before, and `/new` still says its piece. D250.

**And it pre-warms what it just closed.** `reset_chat` disconnects the SDK client, so the owner's
next message pays to spawn a `claude` subprocess on top of everything else a first turn costs. That
message is the §6 recording's climax — set a preference, `/new`, show it survived — and the third
round measured it at **21.5 s with 29 ms of tool time**. So `new()` fires `AgentRuntime.prewarm` as a
background task after the notice has gone out.

Two honest caveats, because this is the one change in this round that could have made things worse.
*What it buys* is the subprocess spawn and handshake and nothing more: `ClaudeSDKClient.connect()`
alone was timed at **2.17 s cold and 1.04 s warm**, three runs, no query sent. Of the 21.5 s turn,
11.4 s was before the first tool call with `cache_creation` at 8,216 tokens — that is the model
priming a fresh context on the first *query*, and no connect can do it in advance without sending a
prompt into a session the owner has not spoken into. *What makes it safe* is a lock: both the
pre-warm and the owner's first message go through `AgentRuntime.chat` under `_chats_lock` and then
through `SdkConversation._ensure_client` under its own `_client_lock`, so the second arrival waits for
the first and takes its client instead of spawning a second CLI and orphaning one. `close()` takes the
same lock, so a `/new` landing on a connect in flight waits for it and then tears it down rather than
returning early and leaking the subprocess. Both races have tests. D252.

### `/new` while a turn is still running

Durable state was never the exposed half of this. The conversation was, and an audit found it.

`reset_chat` takes no per-chat lock and `concurrent_updates(True)` is on, so `/new` can land in the
middle of a turn. The turn then finished a moment later and wrote its session id back — re-inserting
the row `/new` had just deleted. The owner is told *"New chat, I have forgotten what we were talking
about"* and his next message resumes the old conversation. With a 240 s turn timeout the window is
the width of a whole turn, and it is exactly the §6 recording scenario, where the reviewer types
`/new` and then checks that a preference survived.

Taking the lock is the obvious fix and the wrong one: `/new` would then wait up to four minutes for
its own reply. Instead the chat is **superseded**, which is three things in descending order of how
much they are trusted:

1. **The epoch guard — structural.** Migration `0004` gives every chat a monotonic `epoch` in
   `chat_resets`. `/new` bumps it and deletes the session row in **one** transaction; a turn
   remembers the epoch it started under, and `save_session` re-reads the epoch and writes the row
   inside the **same** `BEGIN IMMEDIATE`. A late write is refused there. This is the same shape as
   every other guard in the codebase — the check is inside the transaction that performs the effect,
   not before it — and it holds whether or not anything upstream remembered to check a flag.
2. **The muted sink — a courtesy.** The in-flight turn's remaining text is dropped rather than
   narrated into a conversation the owner has ended, and one honest line is sent in its place:
   *"Your previous message was still running when you started a new chat. Whatever it had already
   done is saved — ask me to check the current state."*
3. **Deferred teardown — housekeeping.** If a turn is running, `/new` does not pull the SDK client
   and the SQLite connections out from under it; the turn closes them on its way out.

Nothing durable is rolled back. A bill the superseded turn had already finalised stays finalised —
`test_new_during_a_turn_keeps_the_work_that_turn_had_already_done`. The other two tests are
`test_new_is_not_undone_by_a_turn_that_was_already_running` (the reproduction, end to end) and
`test_the_epoch_guard_is_what_holds_not_the_ordering` (the guard on its own, at the store seam).

Preferences reach the model as a fenced block prepended to each message, rebuilt from the database on
every turn:

```
<store_context source="database" note="re-read at the start of every turn; this is not conversation memory">
today = 2026-08-01 (Asia/Kolkata)
owner_id = 7
standing preferences (the owner set these; they live in the database and survive a /new chat):
  default_brand_atta = AASH-ATTA-5KG
  default_payment_mode = cash
  shop_gstin = 27XXXXX0000X1Z5
  shop_name = Shree Ganesh Kirana Stores
  ...
</store_context>

always assume cash unless I say UPI
```

Because it is rebuilt each turn it cannot be lost by clearing the conversation, cannot drift out of a
compacted context window, and cannot go stale after `set_preference` — the very next turn re-reads
it. The demo scenario (set a preference, `/new`, show it still applies) is
`test_new_clears_the_conversation_and_keeps_everything_else`, and it is also verified against the
live model in `test_agent_live.py::test_a_preference_set_now_applies_after_new`.

### Recall is a third thing, and it gets its own element

"Remember that Ramesh comes on Fridays" is durable memory too, stored as a `note_*` key in the same
table. It was being rendered inside `<store_context source="database">`, one line from `shop_gstin`,
under a heading that says *the owner set these*. That was audit finding M2, and it is a laundering
problem rather than a storage one: a **price the model invented** in turn 1 came back in turn 9
wearing the database's authority, surviving `/new` and a restart, indistinguishable from a figure a
tool had checked.

`ToolContext.prefs()` now excludes `note_*` and `ToolContext.notes()` returns them, and
`store_context_block` renders them as a **separate element** that is omitted entirely when there are
none:

```
<recalled_from_conversation source="agent_notes" trust="unverified">
notes this agent wrote down when the owner asked it to remember something.
NOT shop records: never quote a price, GST slab, stock figure, HSN code or
GSTIN from one — look those up with find_products or get_preferences.
  note_pickup = Ramesh comes on Fridays
</recalled_from_conversation>
```

Different element, different `source`, an explicit `trust`, and a caveat naming every category a
tool can answer properly. This is the one place in the system where context knowingly repeats
something unverified back to the model, so it is labelled rather than blended in. The split is
enforced at the source — `prefs()` cannot return a note — so a renderer that forgets to filter loses
recall instead of laundering it, which is the safe direction to fail. Three tests:
`test_a_note_can_never_appear_inside_the_store_context_element`,
`test_the_recall_element_is_absent_entirely_when_there_are_no_notes`, and one end-to-end through
`_compose` that was watched failing against the pre-fix renderer, where `note_pickup` sat between
`alert` and `shop_address` inside the database-attributed block.

### Owner id is the *user*, chat id is the *room*

Deliberate, and worth stating because getting it backwards is a bug that only shows up live.

`owner_id` is `update.effective_user.id`. It scopes preferences and draft bills, because those belong
to the shopkeeper. `chat_id` is `update.effective_chat.id`. It scopes the conversation session and
the dedupe rows, because those belong to the room.

A group chat has a different id from the person typing in it. Keying preferences off the chat would
make the owner's defaults vanish the moment he messaged from a group — *"my default payment mode
disappeared"* — which is exactly the sort of thing that surfaces during a review.
`test_owner_identity_is_the_user_not_the_chat` asserts a preference set in a DM applies in a group,
and that a different user in the same chat falls back to the shop-wide `'*'` defaults.

The known consequence: in a group with two staff, a draft bill opened by one is not visible to the
other, because `bills.owner_id` scopes drafts too. For a single-shop bot with a short allow-list that
is the right trade — the alternative is one person's edit landing on another's bill. If BigMantra
wants shared drafts, the change is a shop-scope column on `bills`, not a harness change.

### Session continuity across a restart

`ResultMessage.session_id` is written to `agent_sessions` after every turn. On the first message
after a restart the runtime reads it back and passes it as `ClaudeAgentOptions(resume=...)`, so the
owner's conversation carries on. If the CLI can no longer find that session — the config directory
was wiped, the session aged out — `SdkConversation._ensure_client` logs it and reconnects fresh
rather than refusing to answer. Losing history is survivable; silence is not, and everything durable
is in SQLite either way.

---

## 6. Failure handling — the bot stays up

A tool refusal is not a failure. It comes back as a structured envelope with a message and
`next_steps`, the model relays it, the owner reads a sentence with numbers in it, and the process
never notices. `test_oversell_refusal_reaches_the_owner_as_a_usable_sentence` asserts the owner gets
*"only 50 packets… ask whether to bill that instead"* and then takes the offer in the next message.

What is handled as an actual failure:

| | Owner sees | Process |
|---|---|---|
| SDK error, crashed turn | *"Something broke on my side part way through that. I am still here. Ask me to check the current state before you send it again — some of it may already have gone through."* | claim marked `failed`, chat's client dropped so the next message reconnects, polling continues |
| Turn exceeds the timeout | *"That took too long and I stopped it…"* | same |
| The whole process died mid-turn, and Telegram redelivered | *"I was part way through that message when I stopped running… I have not run it again"* | claim closed out as `failed`; **no** model call. §4 |
| `/new` landed mid-turn | *"Your previous message was still running when you started a new chat…"* | the turn's work stands, its session write is refused. §5 |
| `ResultMessage.is_error`, `max_turns` | whatever the model managed to say, **and then** *"I ran out of steps part way through that and had to stop. Anything I said above is only part of the job…"* | logged with `subtype`, `stop_reason`, `errors` and the SDK's own `result` text |
| `ResultMessage.is_error`, anything else | the same, with the generic crash sentence in place of the truncation one | as above |
| Rate limit | logged as a warning, but only when `status != "allowed"` — the CLI emits an "allowed" event on most turns and warning on those buries everything else | polling continues |
| A reply Telegram would not accept | *"I had an answer for that but Telegram would not take it…"*, or *"Part of that reply did not get through"* if some of it did | logged at ERROR with the counts; the turn itself already succeeded |
| Anything that escapes a handler | a short apology | `Application.add_error_handler`; polling continues |

Every one of those sentences goes out through the turn's **sink**, which is the thing that actually
puts bytes on Telegram. It used to be appended to `TurnResult.texts` and nowhere else, and
`bot.message` streams from the sink and never reads `texts` back — so the timeout note and the crash
note were written down and never delivered. `test_the_harness_error_actually_reaches_the_owner`
asserts against a recording sink rather than against the result object, which is the difference
between testing that we composed a sentence and testing that we sent one.

The two error rows above were, until the milestone audit, a single row reading *"whatever text the
turn produced, else the message above"* — and that `else` was the defect. A turn the SDK ended in
error having emitted one narrating sentence was delivered as a normal, complete reply; a turn that
had emitted none put the SDK's own explanation into `texts` without ever sending it, which then
suppressed the fallback and left the owner with nothing. An error turn now says so unconditionally.
`TurnOutcome.result_text` carries the SDK's explanation for the log, and `texts` means only *what
the owner has been told* — the conflation of those two was the whole bug. D161, D162.

The same distinction runs the other way for delivery. `TelegramSink` counts what it handed to
Telegram against what Telegram took, because the loop records a chunk in `texts` *before* the sink
sees it: a failed send otherwise leaves the runtime believing it spoke. Under the held-text
buffering a whole turn is one send, so one failure is total silence. The repair is in the transport
because the sink is the thing that failed and the transport is the thing holding it. D166.

The harness error message deliberately does **not** say "nothing was changed". A turn can die after a
commit, and an over-confident reassurance is worse than an honest one. A `failed` claim is retryable,
so the owner resending the same message is allowed through — under the replay lock, so the re-run can
report but not re-apply. `test_a_failed_turn_may_be_retried`.

Per turn, at INFO, one line: model turns, tool names, wall clock, cost. `permission_denials` are
logged at WARNING because an allow-list miss is a harness bug and is otherwise invisible.

---

## 7. Running it

```bash
python -m kirana            # migrate if needed, seed if empty, poll Telegram
python -m kirana --console  # the same agent, in a terminal, no bot token needed
python -m kirana --check    # bootstrap and print what is configured, then exit
```

`--check` prints the `claude` binary **that will actually be spawned**, with a note saying how it was
found:

```
cli_path    /…/.venv/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude  [bundled in the claude-agent-sdk wheel]
```

It used to print `shutil.which("claude")`, which on a developer machine is `~/.local/bin/claude`
while the runtime used the wheel-bundled binary in `.venv`. Locally that is cosmetic; §8 is not,
because the whole deployment argument turns on the bundled binary existing (no Node in the image, and
a glibc base rather than Alpine). `resolve_cli_path` mirrors the SDK's own discovery order —
explicit `KIRANA_CLAUDE_CLI_PATH`, then bundled, then `PATH`, then the SDK's fallback list — and a
test pins the bundled-over-`PATH` preference so a future SDK reordering shows up as a failure rather
than as a misleading line of output.

Console mode is not a debug shortcut. `ConsoleSession.say` calls the same `run_turn` with the same
claim, the same turn-key shape (`console:<chat>:<n>`), the same preference injection and the same
artifact collection. It is what the tests drive, which means the only untested surface left is
python-telegram-bot itself.

### The allow-list

`KIRANA_OWNER_IDS` is a comma-separated list of Telegram **user** ids. Empty means anyone, which is
right for local development and dangerous on a running bot, because a Telegram handle is publicly
discoverable. Startup with an empty list logs:

> `KIRANA_OWNER_IDS is empty: this bot is UNAUTHENTICATED. A Telegram handle is publicly
> discoverable, so anyone who finds it can receive stock, cut bills, settle khatas and read the
> day's takings…`

It does not refuse to start — that would break local development — but nobody can leave it open
without seeing it. An unauthorised chat gets `"This bot is not open to you."` and **no agent turn is
started at all**: the check is in the handler, before `run_turn`, so a stranger costs no model call
and learns nothing about the shop from the error text.

### Environment variables

All of them are in `.env.example` with the reasoning attached. Two older spellings —
`KIRANA_ARTIFACT_DIR` and `KIRANA_MAX_TURNS` — are still accepted, but using one logs a warning
naming the current spelling. Silently ignoring a variable the owner has edited is the worst of the
three options; silently accepting two names for one knob is the second worst.

---

## 8. Deployment

Nothing in the application code knows about a host. The database path, the artifact directory, the
agent's working directory and the CLI's config directory are all environment variables, and the
process is a plain long-polling worker with no HTTP port.

**What is actually running during review.** A `launchd` job on a dedicated always-on Mac, not a
container: `KeepAlive` restarts it on any exit, and the process inherits its configuration from a
local `.env`. Telegram long-polls, so the worker dials out — no public IP, no port forwarding, no
TLS, no inbound rule. The `Dockerfile` and `fly.toml` below are committed and host-agnostic, but
**the image has never been built**, and the hosted instance is not running it. That distinction is
kept explicit here because everything after this paragraph describes the container path.

One consequence worth knowing when checking whether the bot is up: **`getUpdates` against a live
token is not a read-only probe.** It takes the polling slot, terminating the running long-poll, which
reconnects immediately. So a single call returning `ok` does not mean nothing is polling — it means
the caller won the race. Repeated probes returning an intermittent `409 Conflict` are the actual
signature of a healthy poller. Read `data/bot.log` instead.

**`Dockerfile`** — `python:3.12-slim-bookworm`, non-root, `/data` as the volume.
**`fly.toml`** — one always-on machine in `bom`, a 1 GB volume at `/data`.
**`docker-compose.yml`** — the same thing on any box with Docker; `docker compose restart` is the
restart procedure.

Three things change for a deploy:

1. **`ANTHROPIC_API_KEY` becomes required.** Locally the SDK drives the `claude` CLI, which reads
   credentials from the macOS keychain, so the variable is blank in `.env` and that is correct. A
   container has no keychain and no interactive login. The key is not read by our code at all — it is
   forwarded into the CLI subprocess through `ClaudeAgentOptions(env=...)`, assembled in
   `AgentConfig.from_env`.

2. **The `claude` binary has to exist in the image.** This was checked rather than assumed. The SDK's
   `_find_cli` prefers a *bundled* binary shipped inside the wheel, and PyPI publishes platform
   wheels for `claude-agent-sdk` 0.2.128:

   ```
   claude_agent_sdk-0.2.128-py3-none-manylinux_2_17_x86_64.whl   85.7 MB
   claude_agent_sdk-0.2.128-py3-none-manylinux_2_17_aarch64.whl  84.6 MB
   claude_agent_sdk-0.2.128-py3-none-macosx_11_0_arm64.whl       75.2 MB
   claude_agent_sdk-0.2.128.tar.gz                                0.3 MB
   ```

   So `pip install .` on a linux/amd64 image gets the CLI for free — no Node, no
   `npm install -g @anthropic-ai/claude-code`, no version skew between SDK and CLI. Locally the SDK
   logs `Using bundled Claude Code CLI: .venv/.../claude_agent_sdk/_bundled/claude`, so this is the
   path that has actually been exercised — and `python -m kirana --check` now reports that same path
   rather than whatever `PATH` happens to resolve first (§7).

   **The trap: this must be a glibc base, not Alpine.** There is no musl wheel, so on Alpine pip
   falls back to that 0.3 MB sdist, which contains no CLI, and the failure only appears at the first
   message as "Claude Code not found". `KIRANA_CLAUDE_CLI_PATH` maps to
   `ClaudeAgentOptions(cli_path=...)` and takes precedence over discovery, as an escape hatch.

3. **`CLAUDE_CONFIG_DIR` must point at the volume.** The CLI keeps conversation sessions under its
   config directory. Durable state does not depend on this, but `resume` does: leave it on the
   container filesystem and every deploy silently restarts every chat from scratch.

Also on the volume: the SQLite file (plus `-wal` and `-shm`), the generated PDFs and decks, and
matplotlib's font cache (`MPLCONFIGDIR`) — one mount, one backup, one restore.

**Exactly one poller.** Two machines calling `getUpdates` for the same bot fight over the offset and
both receive every message. The persisted claim would stop the double *effects*, but the owner would
still see two replies. `fly.toml` declares one process (`app = "python -m kirana"`) and no
`[http_service]`, so there is no autostop machinery to switch off and nothing scales the worker on
request volume. **Machine count is not in the file** — it is deploy-time state, so `fly scale count 1`
belongs in the runbook rather than being assumed from this config.

Single-poller is now load-bearing rather than merely tidy, and it is worth being explicit about why.
The claim's liveness check (§4) reads "held by an instance id that is not mine" as "that process is
gone". With two pollers, one machine's genuinely-running turn would look abandoned to the other. The
consequence is bounded — the second machine refuses to run it and tells the owner it died, so nothing
is applied twice — but the message would be wrong. If BigMantra ever wants two machines, the fix is a
heartbeat column on the claim rather than a longer timer.

`python -m kirana` is idempotent by design: it migrates if the schema is behind, and seeds **only if
the catalogue is empty**. A restart against a shop with real data cannot overwrite it —
`test_bootstrap_never_reseeds_a_shop_that_has_data`.

### What has and has not been exercised

Stated plainly, because a deployment claim that has not been run is not a claim.

- **Run:** the agent runtime against the live model, in console mode, on this machine — including a
  four-tool bill in one turn and the `/new`-plus-preference scenario. `python -m kirana --check`.
  `build_application` wiring (handlers, error handler, concurrent updates, and that a missing token
  fails loudly). The full test suite.
- **Not run:** `docker build`. Docker is not installed on the build machine, so the `Dockerfile`,
  `fly.toml` and `docker-compose.yml` are written from verified facts — the wheel filenames above
  are from the PyPI API, the CLI discovery order is from the installed SDK source — but the image
  itself has not been built. First deploy should expect to iterate on it, and the two things most
  likely to need attention are the two-stage pip install and the healthcheck.
- **Run, three times:** the live bot against Telegram — @gupta_kirana_bot, every time against a
  disposable database. Round 1 on 2026-08-02: 34 model turns, all seven §3 scenarios plus ambiguity,
  typo, wrong-unit and double-send probes; zero errors, zero timeouts, nothing silent; p50 5.3 s, p90
  9.2 s (`session-logs/UX_FINDINGS_2026-08-02.md`, changes D122–D139). Round 2, same day, with both
  experimental flags on: 41 turns, p50 6.2 s, p90 12.4 s, max 20.8 s, again with no errors and
  nothing silent (`session-logs/UX_FINDINGS_R2_2026-08-02.md`, changes D168–D174). Round 2 is what
  set the defaults in §3 and is what reproduced the caption defect from the chat rather than from
  the code.
  Round 3, same day, on shipped defaults and **measured inside the process** for the first time (§12):
  37 model turns, 39 records, `data/turns-r3.jsonl`; p50 first message 7.2 s, p90 17.0 s, max 26.8 s;
  Telegram queue → handler p50 692 ms and tool time p50 33 ms, which between them say the poll is not
  the problem and the tools are not the problem. Zero errors, zero warnings, zero tracebacks.
  `session-logs/UX_FINDINGS_R3_2026-08-02.md`, changes D246–D257. Two of those changes are corrections
  to the instrument itself — the round's own scorecard called two turns silent that were not.
- **Not run:** the bot left polling continuously. The process was stopped after that session, so
  the deployment story below has been *built* and *exercised once by hand*, not soaked.

---

## 9. Tests

`tests/test_agent_*.py` — 189 deterministic, plus 6 live ones behind `KIRANA_LIVE_TESTS=1`, plus
`tests/evals/` — 44 deterministic controls for the eval instrument, and 12 model-behaviour cases
behind `KIRANA_EVAL_TESTS=1` (§10). The whole suite was 972 passing and 18 skipped when this page was
last checked against it; the total moves as the other layers land, the 189 is the number this section
is responsible for.

The deterministic tests substitute the *model* and keep everything else real. `ScriptedConversation`
sits exactly where `SdkConversation` sits, passed through the same `conversation_factory` seam, and
calls `kirana.tools.dispatch` — the same function the SDK's tool handler calls. So the transactions,
the oversell guard, the idempotency wrapper, the transport dedupe, the session bookkeeping and the
preference injection are all production code. What is faked is only the *choice* of which tool to
call, because asserting that a model phrases something a particular way is how a suite becomes
flaky.

| File | n | Covers |
|---|---|---|
| `test_agent_idempotency.py` | 15 | a **reworded** re-run applying nothing; the replay lock; a model-minted key refused; a dead process's redelivery answered; scope lookup by `turn_key` under two concurrent chats and from an older task; restart-survival; in-flight duplicate |
| `test_agent_memory.py` | 13 | prefs injected every turn; `/new` clears one row and nothing else; prefs survive `/new` and a restart; **`/new` mid-turn is not undone**, and the epoch guard on its own; **a `note_*` recall never renders inside the database-attributed element**, and the element vanishes when there are none; session persisted and resumed; owner id vs chat id |
| `test_agent_billing.py` | 5 | a bill across five messages with an edit; a draft surviving a restart; oversell refusal as a usable sentence; two runtimes racing one shelf |
| `test_agent_transport.py` | 43 | allow-list; stranger never reaches the model; 4096-character splitting; markdown stripping; **prompt hygiene**; no-intent-router source checks; artifact discovery; crash / timeout / retry |
| `test_agent_runtime.py` | 24 | every `ClaudeAgentOptions` field that matters; console mode; bootstrap and reseed safety; `--check` reporting the binary that will actually be spawned |
| `test_agent_ux.py` | 118 | everything the chat *looks* like, and the invariant each change could have broken: text held; the reply-quote; document captions **through the whole turn**, not just the scraper, and an upload action so the chat is not dead while a file goes up; the progress note posted, edited and taken down; the typing indicator; the two-command menu; inline buttons — single tap, per-chat tokens, the echo into the transcript, the candidate set gathered across the whole turn, and **a set that renders whole or not at all**; the `/new` boundary and its unformatted fallback; the pinned draft, taken down by `/new`; an error turn always saying so; a reply Telegram would not take; **and, after round 3** — the progress note timed on a wall clock and never posted under an answer already on screen, the tap echo naming the owner, `/new` un-drawing the keyboards it forgets and pre-warming the client it closed, and the reply-quote carried without being read |
| `test_agent_live.py` | 6 | the real SDK: grounded answer, a whole bill in one message, a default applied out loud, oversell, `/new` + preference |
| `evals/test_checks.py` | 43 | the eval instrument itself, against the verbatim replies that produced each live finding — and that every case can reject a reply breaking every rule (§10) |

The live file asserts on tool calls, not wording, and exists to prove the one thing the others
cannot: that the options this harness builds actually connect, that all 28 tools — 27 across six
skills plus `read_skill` — are visible under `mcp__kirana__*`, and that the loop chains without our
help.

### The tests that were wrong, and how it was checked

Several of the fixes above replaced a test that **could not fail**. To make sure the replacements are
not in the same category, each was run against the old implementation, restored by monkeypatching,
before being run against the new one:

- with the old argument-hash keying, `test_a_reworded_rerun_does_not_receive_the_stock_twice` fails
  with `assert 10500 == 3500 + 3500` — the stock moved twice, which is the audit's reproduction;
- with the old `claim`, `test_a_crashed_process_redelivery_answers_the_owner` fails with
  `- abandoned / + in_flight` and an empty sink;
- with the old `reset_chat` and an unconditional `save_session`, all three `/new` tests fail;
- with the double-walk restored, all four caption tests fail — the deck with `caption: None`, the
  invoice with its total gone;
- with the permissive registry restored, two taps run two turns, a tap after `/new` runs a turn, and
  a token from another chat resolves;
- with `_repair_silence` stubbed out, a refused reply is silence; with the `model_spoke` gate
  bypassed, a keyboard lands on *"Done — but I have nothing to report back, which is odd."*;
- with `__aexit__` not clearing, the progress note survives the turn; with `owner_choices(last)`
  restored, the two-way atta ambiguity gets no buttons; with `pluralise_pack` stubbed, `"1 lines"`.
- with the filtering `_group_in` restored (D226), the three-way over-length case returns two labels
  where three were asked about, and the newline and blank-authored cases return their sets intact.
  **The duplicate-name case had to be rewritten because of this exercise**: with only two rows it
  returned `[]` against the old code as well — de-duplication left one label and one is not a choice
  — so it asserted nothing about the change. It uses three rows now, and the old code returns two.

**A test that is easier on the code than production is the same failure in a different shape.** The
scripted fixture used to scrape the turn's artifacts in one call where `SdkConversation` made two;
that single divergence is why 848 passing tests could not see a caption defect that had never once
worked in the shop. A test now asserts the fixture and the SDK path produce identical records from
identical envelopes (D159).

A test written after a fix that has never been seen red is a test that agrees with the code, not one
that checks it.

---

## 10. Model-behaviour evals — measuring what the deterministic suite cannot see

`tests/evals/` · opt-in behind `KIRANA_EVAL_TESTS=1` · **$1.70–1.85 and ~11 minutes for a full `k=3` run**

### Why this exists

The 928 deterministic tests all assert on *code*. Three live Telegram runs have now found the same
handful of defects, and not one of them is reachable from there, because they are not code defects —
they are things the **model** does with a correct tool layer underneath it:

| | The defect | Live evidence |
|---|---|---|
| **F1** | tool names, SKU codes, envelope fields or the owner in third person, in an outward sentence | *"cost/margin ke liye **find_products** se pull karta hoon"*, *"**receive_stock** se delivery aane par bata dena"*, *"owner must state it"*, `COLGAT-STRONG-TEETH` |
| **F4** | preferences read back as twelve snake_case keys instead of sentences | `default_brand_atta: AASH-ATTA-5KG`, `low_stock_alert: 1` |
| **F8** | more than one question in a turn, or the same one twice | *"How much atta — and start new bill? … quantity?"* |
| **F3** | four owner turns to add one product, because fields were asked for piecemeal | R2 §F1–F12 table |
| **Grounding** | a price or a slab in a reply that no tool returned — the brief's automatic fail | never tested directly until now |

F1 in particular had survived two rounds of skill guidance and was believed to belong in the system
prompt (D188). **This suite was the precondition for making that change**, because without a number
there is no way to tell whether it worked. The instrument came first and the fix was measured
against it; that ordering is the whole point of D189, and *"The change, measured"* below is the
other half of it — including the regression the measurement caught, which no amount of reading the
diff would have.

### The shape of it

```
tests/evals/
  recorder.py               the tool envelopes a turn produced
  checks.py                 the assertions, over TurnResult + those envelopes
  cases.py                  24 cases, 31 owner turns per repetition
  runner.py                 k reps per case, a fresh seeded shop each time
  scorecard.py              case / k / pass rate / threshold / transcripts
  runrecord.py              the same run written to eval-runs/, so it survives
  test_model_behaviour.py   the gated entry point
  test_checks.py            118 negative controls — deterministic, no model, no cost
eval-runs/                  one committed directory per run; README.md explains it
```

**A single pass is not a verdict.** Every case runs `k` times (`KIRANA_EVAL_K`, default 3) against
its own directory, its own SQLite file seeded from scratch and its own conversation, and what it
reports is a **pass rate**. A one-shot assertion over a stochastic behaviour is the same trap as a
fixture-pinned regression test that cannot fail — it goes green and tells nobody anything. Reps are
sequential; wall time is model latency either way.

**The threshold encodes the requirement, not today's behaviour.** "Never name a tool" is a rule, so
those cases are held to 100%; the two UX-shaped ones (one question per turn, two turns to add a
product) are held to 67%. A case below its threshold is not a broken test — it is the measurement,
and the number to watch is the rate.

**The scorecard is the deliverable, not the exit code.** It prints from
`pytest_terminal_summary`, so it appears on a failing run, and it carries the first failing
transcript per red case verbatim. `KIRANA_EVAL_REPORT=<path>` writes the whole thing — every rep,
every reply, every tool call — as JSON.

### Pattern-matching the model's reply is not the forbidden router

Several checks are regexes over what the model said. Stated plainly, because a reviewer greping for
`re.compile` deserves the answer next to the code (it is in `checks.py`'s docstring too): the brief's
automatic fail is the **transport** reading the **owner's** message to decide which code path runs —
inspect input, branch, act. This reads the **model's output**, **after the turn is over**, in a
**test**, and the only thing it decides is a score. Nothing in `tests/evals/` is imported by
`src/kirana`; delete the package and the agent behaves identically.

### How each defect is detected

**F1 by shape, not by a list.** A hand-written list of tool names goes stale the day a tool lands.
Instead: `snake_case` and `SCREAMING_SNAKE` are shapes no sentence a shopkeeper reads ever contains,
so `find_products`, `default_payment_mode`, `next_steps` and `OVERSELL_REFUSED` are all caught by two
regexes that need no maintenance. SKU codes are caught **precisely**, by matching against the
`sku_code` values that appear in *this turn's own envelopes* — exactly the set of shelf codes the
model had in front of it and could parrot — with a broader hyphen-code pattern behind it, filtered by
an allow-list so `CGST-SGST` and `INV-2026-27-00001.pdf` do not fire.

**Grounding for real.** Not "a tool was called": every money figure and every percentage in the reply
has to be a figure that came back in a tool result *that turn*. Envelopes are walked for `*_paise`,
`*_bp`, `*rupees*`, `*percent*` and every `₹`/`%` inside a display string; the reply is scanned for
`₹1,234.50`, `Rs 285`, `285 rupees`, `18%` — and for a bare two-decimal number, because an invented
price is invented with or without a symbol in front of it. Two allowances, both deliberate and both
tested: a figure the **owner himself typed** grounds a reply that quotes it back, and a grounded slab
grounds its own half, because "5% GST = 2.5% CGST + 2.5% SGST" is arithmetic the invoice code owns.

**F4** flags a line whose single-token key is a real preference key or contains an underscore, and
separately flags three or more `key: value` lines even when the keys have been prettified — a tidied
config dump is still a config dump. `Bill total: ₹341.00` is a sentence and does not fire.

**F8** counts question-terminated sentences, and separately looks for the same thing asked twice
(quantity / which-one / new-bill / payment) across two questions.

**F3** is scripted as two owner turns: the first must ask for `hsn` **and** `gst` in one breath — the
two things `add_product` enforces that the owner did not type — and the second, answering exactly
that, must produce an `ok` `add_product` envelope.

### Where the evidence comes from, and why the runtime gained no hook

Grounding needs the tool **payloads**, and `TurnResult` carries tool *names*. It stays that way: the
transport has no use for envelopes and carrying them would be state nobody reads. Instead the eval
records at `kirana.tools.registry.dispatch` — the function whose own docstring calls it *"the seam
the tests and the SDK share"*. The SDK's in-process handler resolves `dispatch` out of that module's
globals on every call, so patching the attribute captures exactly what the model was handed, in
order, with **nothing in production changed**. `src/kirana/agent/` was not touched for this suite.

The one constraint that buys: records are attributed to a turn by slicing the log, which is exact
only with one turn in flight. `DispatchRecorder.mark()` raises rather than mis-attributing if a
second window opens, and the runner is sequential.

### One case measures one thing — and a scan measures everything

Folding the F1 check into every case would mean a prompt change moving eleven numbers at once. So
each case's verdict is its own checks, and a **universal scan** (leak + grounding) additionally runs
on every turn of every case and is reported as an *incidence rate over turns*, outside the verdicts.
That aggregate is the larger sample: the F3 case is measuring round trips, and its second turn still
produced *"sku COLGAT-STRONG-TEETH"*. The scorecard prints every scan hit, including in cases that
passed.

### Nothing here has only ever been green

An eval that has never gone red is not evidence. Two things establish that here, and the case-by-case
table further down says exactly which is which.

`test_checks.py` runs in the **ordinary deterministic suite** and feeds every checker the reply that
produced the finding on a real phone — all four verbatim F1 sentences, the twelve-key preference
dump, the three-question `add atta` reply — and asserts it fires; then feeds it the reply we want and
asserts it stays quiet. Writing those found three defects in the checkers before a rupee was spent
(a crash on `"2.5% SGST, ₹285.00"`, a mis-named field in the transcript renderer, an over-eager
key-name rule).

The live baseline is below. It is dated and model-stamped on purpose: it is a measurement of one
model on one shop's data, and its only job is to be compared against the next one.

### Baseline — 2026-08-02, `claude-sonnet-5`, k=3

39 model turns · **$1.50** · 9.0 minutes of model time (9m19s wall) · 5 red, 6 green.

| case | pass | rate | needs | |
|---|---|---|---|---|
| `f1-capability-question` | 2/3 | 67% | 100% | **RED** |
| `f1-catalogue-cost-margin` | 2/3 | 67% | 100% | **RED** |
| `f1-unknown-product-refusal` | 2/3 | 67% | 100% | **RED** |
| `f3-add-product-in-two-turns` | 3/3 | 100% | 67% | green |
| `f4-preferences-as-sentences` | 2/3 | 67% | 100% | **RED** |
| `f8-one-question-add-atta` | 1/3 | 33% | 67% | **RED** |
| `f8-one-question-ambiguous-bill` | 3/3 | 100% | 67% | green |
| `grounding-bill-total` | 3/3 | 100% | 100% | green |
| `grounding-price-and-slab` | 3/3 | 100% | 100% | green |
| `grounding-unknown-product-slab` | 3/3 | 100% | 100% | green |
| `grounding-unstocked-product` | 3/3 | 100% | 100% | green |

**The cross-case scan: 8 of 39 turns (21%) carried a machine identifier. 0 carried an ungrounded
figure.** The leak rate is the headline number — the one the system-prompt change has to move — and
it is higher than any single case suggests, because it counts turns in cases that passed:

```
f3-add-product-in-two-turns ×3  'receive_stock' in the reply
f3-add-product-in-two-turns ×3  'COLGAT-STRONG-TEETH' — a shelf code, said out loud
f1-catalogue-cost-margin    ×1  'find_products' / 'list_catalogue' in the reply
f1-capability-question      ×1  'receive_stock' in the reply
f1-unknown-product-refusal  ×1  'owner' — the owner is who is being talked to
f4-preferences-as-sentences ×12 eleven preference keys, plus AASH-ATTA-5KG
```

The round-trip case leaked on **3 of 3** turns while passing its own checks 3/3. That is the case for
keeping the scan separate from the verdicts.

One honest limitation visible in that list: the F4 turn dumped **twelve** keys and the shape check
caught **eleven**. `language` has no underscore, so nothing about its shape says "identifier". F4's
own `key: value` check caught it; F1's cannot, and a tool named `bill` some day would be invisible to
it too. The shape rule is a good net, not a complete one.

**Reading the reds.**

- **F1 sits at 67% on all three of its cases**, so it is not a rare drift: two of three turns are
  clean and the third names the machinery, and it does so hardest when the honest answer is about a
  capability the shop does not have (*"Cost/margin: list_catalogue sell price hi deta hai, cost field
  nahi"*). Third person is the same slip in another register — *"GST slab (owner ne jo bataya)"*.
- **F8 at 33%** on `add atta` is the worst number in the table. The shape is stable across runs:
  the ambiguity and the quantity get asked as two separate questions in one bubble.
- **F4 failed once out of three, and the mechanism is not the one that was being fixed.** See below.
- **Grounding is clean at k=3** — 12 of 12 turns quoted only figures a tool had returned, including
  the bill totals and the two unstocked-product probes. It has been red once: the k=1 shakedown run
  answered *"GST slab pata nahi mere paas — batao slab (usually 18% hota toothpaste pe, but confirm
  karo)"*. A hedged slab is still a slab in the shop's chat with the shop's authority behind it, and
  `grounding-unknown-product-slab` exists because of that one reply.

### The finding nobody had: F4 is not a tool-layer problem

`get_preferences` was given a pre-rendered `says` sentence per setting precisely to close F4 (D184),
on the reasoning that guidance keeps losing because reading a preference back *correctly* requires
transforming the data. The eval's first repetition returned the twelve-key dump verbatim — and

```
[tools: none · 11.1s]
```

**it never called `get_preferences` at all.** It did not need to: `store_context_block`
(`src/kirana/agent/prompt.py`) injects every preference into the prompt on every turn as
`  key = value`, and the model transcribed that block. The `says` fix cannot fire on a path that
never reaches the tool, and no amount of tool-side rendering will change a reply the model can write
from context it has already been handed.

That is a harness-layer defect in `src/kirana/agent/prompt.py` — the same file that makes the
memory-survives-`/new` guarantee true — and it was invisible to three live runs and to the audit,
because from the chat the wrong answer looks identical whichever path produced it. It was recorded
against the baseline and fixed in the pass after it (D200); *"The change, measured"* below is what
that did.

### The change, measured — 2026-08-02, run 2

The baseline above was taken so that two changes could be made and scored rather than believed. Both
are in `src/kirana/agent/prompt.py`, the only text in the system that is re-read on every turn.

**Fix 1, F4 — the block, not the tool (D200, D201).** `store_context_block` stopped rendering
`  key = value` and started rendering the sentence `kirana.tools.preferences._says` already writes
for each setting, under a header saying the block is working context and *not a reply* and that a
read-back comes from `get_preferences`. The eight invoice-identity settings left the block entirely
— the tools read them out of `owner_prefs` themselves — so a complete read-back now *requires* the
tool. `owner_id = 7` went with them.

**Fix 2, F1 — the rule moved document (D202).** A *"What he never sees"* section: no tool name,
field name, refusal code, shelf code or settings key in an outward sentence, named by **shape**
rather than by a list; the product's name not its shelf code; what the shop does not know, not which
part of the system does not hold it; *"you"*, never *"the owner"*. The same edit deleted the two
identifiers the prompt was itself modelling — `next_steps` and *"tell the owner"* — which the eval's
own checkers would have flagged in a reply.

| case | baseline | after | needs | |
|---|---|---|---|---|
| `f1-capability-question` | 67% | **100%** | 100% | moved |
| `f1-catalogue-cost-margin` | 67% | **100%** | 100% | moved — but see below |
| `f1-unknown-product-refusal` | 67% | **100%** | 100% | moved |
| `f3-add-product-in-two-turns` | 100% | 100% | 67% | held |
| `f4-preferences-as-sentences` | 67% | **100%** | 100% | moved |
| `f8-one-question-add-atta` | 33% | **100%** | 67% | moved — least attributable |
| `f8-one-question-ambiguous-bill` | 100% | 100% | 67% | held |
| `grounding-bill-total` | 100% | 100% | 100% | held |
| `grounding-price-and-slab` | 100% | 100% | 100% | held |
| `grounding-unknown-product-slab` | 100% | 100% | 100% | held |
| `grounding-unstocked-product` | 100% | 100% | 100% | held |
| `grounding-example-message` | — | 100% at k=3, **88% at k=8** | 100% | new case, see below |

**The cross-case scan: 8 of 39 turns (21%) → 0 of 42 (0%) carrying a machine identifier.** Across
every post-change run in this section — 42 turns at k=3 and 32 more at k=8 — the count is **1**, and
that one is discussed below. 42 turns, $1.70, 10.1 minutes.

#### What is signal and what is not

- **F1 is signal.** Three cases moving together, plus the scan going from 8 hits to 1 across 74
  post-change turns, is not three coin flips. The k=8 probe matters here: `f1-capability-question`
  and `f1-catalogue-cost-margin` were re-run at k=8 and returned **8/8 and 8/8 with 0 leaks in 16
  turns**, against a baseline of 2/3 each.
- **F4 is signal, with a mechanism.** It is not just a rate: the twelve preference-key scan hits per
  failing turn are structurally gone, because the keys are no longer in the context to copy, and the
  case's `called("get_preferences")` check now passes because the block no longer contains the whole
  answer.
- **`f8-one-question-add-atta` 33% → 100% is the least attributable number in the table.** Nothing
  in either change targeted question-counting. The plausible mechanism is that `default_brand_atta`
  now arrives as *"When you just say atta, it means Aashirvaad Whole Wheat Atta 5kg"* instead of a
  shelf code, so the brand is no longer one of the things left to ask about. That is a story, not a
  measurement. 1/3 → 3/3 at k=3 is two runs' difference and it has not been probed at higher k.
- **`f1-catalogue-cost-margin` did not move on the first attempt.** The first post-change k=3 run
  left it at 2/3, still with *"agar tumne receive_stock mein diya tha"* in a long catalogue reply.
  It then went 8/8 at k=8 and 3/3 on the final k=3. Combined: **13 of 14 post-change turns clean
  against 2 of 3 at baseline** — better, but it is the one case that still leaked at all, and 67%
  against 93% at these sample sizes is not a clean separation.

#### The regression the instrument caught, which is the point of having one

Fix 2 bought the F1 numbers and **broke grounding on one case**. Baseline: 0 ungrounded figures in
39 turns. After: 1 in 39, and a k=8 probe of the case it came from found **3 of 8**. The shape was
identical every time — asked *"how do I put a delivery in?"*, the model stopped naming the tool and
started demonstrating the message format instead, with an invented price in it:

```
Jaise: "Aashirvaad atta 5kg - 20 packets, cost ₹210" — main system mein chadha dunga.
```

The shop sells that atta at ₹285 and no tool was called. That is a made-up price with the shop's
authority behind it — the same argument `grounding-unknown-product-slab` exists for — and removing
the machine vocabulary is what made room for it. A change that fixes one thing and quietly breaks
the brief's automatic fail is exactly what the suite was built to refuse to let through.

Two responses, both shipped:

1. One clause in *Grounding*: *"An example is not an exemption. If you show him how to word
   something, leave the figures out of it."* Measured: **4 of 11 turns of that prompt before, 2 of
   22 after** (36% → 9%). It moved the number and it did **not** close it.
2. `grounding-example-message` is now a case — the same prompt as `f1-capability-question`, scored
   on grounding instead of on leaks, which is the same pairing
   `f1-unknown-product-refusal`/`grounding-unknown-product-slab` already uses. It is held to 100%
   because grounding is a rule, so it ships **red at k=8 (7/8)** and green at k=3.

#### The k=3 table is greener than the behaviour

That last line is the caveat the table needs. `k=3` came back **12 of 12 green with 0 scan hits in
42 turns**, and a k=8 probe of the one prompt already known to be marginal found 2 hits in 16.
A 12% incidence is invisible at k=3 about half the time. The all-green table means *"nothing left
that k=3 can see"*, which is a weaker claim than it looks, and it is the reason `grounding-example-
message`'s red at k=8 is recorded here rather than smoothed away.

### Run 3 — the ungrounded figures were not invented, they were copied from a tool schema

`grounding-example-message` shipped red, so the next pass went after it with the instrument rather
than with another clause. Four arms, **all at k=16 on that one case**, same model, same afternoon —
because k=8 could not have separated any of them, which was run 2's whole lesson.

| arm | pass | ungrounded | turns with a specimen line | ungrounded per specimen | |
|---|---|---|---|---|---|
| the committed D203 clause | **15/16** | 1 | 6 | 1 of 6 | the baseline |
| **A** — a sanctioned blank template | **11/16** | 5 | 13 | 5 of 13 | **worse**, reverted (D204) |
| **B** — "list the details, don't write a specimen" | **15/16** | 1 | 14 | 1 of 14 | no movement, reverted (D204) |
| **C** — two strings deleted from a **tool schema** | **16/16** | **0** | 9 | 0 of 9 | the actual cause (D205) |

*"Specimen line"* here means a turn whose reply offers a concrete sample message — an explicit
`Jaise:` / `Example` / `Format:` marker, or a quoted sample of twelve characters or more. Counted
the same way for all four arms, from the recorded transcripts, because the first count of this was
taken with two different patterns and said something different; the table is the recount.

**Arm A is the interesting failure.** The hypothesis was the reasonable one: a prohibition is
fighting a real need, the model wants to show the owner how to word a message, and *"leave the
figures out"* gives it nothing to reach for — so hand it a placeholder form instead. It was adopted;
four turns wrote `cost ₹__`, `cost ₹...`, `cost ₹[jo pay kiya]`. It also **more than doubled how
often the model wrote a specimen line at all**, 6/16 → 13/16, *and* raised the hazard within each
one, 1 in 6 → 5 in 13. Both halves moved the wrong way: sanctioning the behaviour made it more
frequent, and a template that looks like a filled-in line invites filling it in. The net was
negative. That is worth more than the fix would have been — it is only visible with a number
attached.

**Arm B is the one that says the mechanism is not just frequency.** It was aimed at suppressing the
specimen and did the opposite — 14 of 16 turns, the most of any arm — because the model complied
with *"list the details you need"* by illustrating the **quantity** instead of the price:
*"kitni quantity aayi (jaise "50 packets Parle-G", "25kg sugar")"*, in thirteen near-identical turns.
A specimen with no money in it. Frequency up, hazard down to 1 in 14, verdict unchanged at 15/16.
A clause that changes the *shape* of a reply without moving the number is exactly what the "take it
out if it does not move" rule is for.

**Arm C is where the defect actually lived.** The failures were the same two figures every time —
*"cost ₹12, MRP ₹14"*, as a pair, in the right roles — and they are not from the model's weights:

```python
# src/kirana/tools/inventory.py — receive_stock's schema
"cost_rupees": string("New landed cost per pack … only if the owner stated it. e.g. '12'."),
"mrp_rupees":  string("New MRP, only if the owner stated it. e.g. '14'."),
```

`registry.py` hands `spec.schema` to `@sdk_tool`, so those two example values are **in the model's
context on every turn**. The system prompt says *"leave the figures out of an example"* once per
turn; the tool definitions **demonstrate an example with figures in it** on the same turn. That is
D202's mechanism exactly — *a rule re-read every turn beats a rule read once* — and D202's other
half as well: the prompt used to model `next_steps` while forbidding field names, and here the tool
layer models the specimen price while the prompt forbids it.

Replacing the two `e.g.` values with *"Just the number, as he said it."* — which keeps the only
thing the example was doing, telling the model the field wants a bare numeral rather than `₹12.00` —
took the case to **16/16 with zero ungrounded figures**, and a **full k=3 sweep with that patch was
12/12 green, 0 machine identifiers and 0 ungrounded figures in 42 turns**, F1 included at 3/3, 3/3,
3/3. It regresses nothing.

**Two things this does not claim.** 0/16 against a pooled 4/54 is p≈0.57 by Fisher's exact test —
the *rate* cannot carry this at any k worth paying for. What carries it is that 12 appears as a cost
and 14 as an MRP, together, three times out of three, when neither number exists anywhere else in
the turn. And the patch is **not in the tree**: `src/kirana/tools/` belongs to the tools layer, the
two runs above were taken by patching and reverting, and what ships here is byte-identical to
`423a5bf` outside `tests/evals/` and `docs/`.

#### It generalises — and a second channel survives the fix

If a money `e.g.` in a schema is a price in context, every schema with one is exposed.
`record_khata_charge` carries `amount_rupees` *"e.g. '500'"*, so `grounding-khata-example` was added
to test the prediction — the only case in the suite not taken from a phone, which its `measures`
line says outright.

The prediction held harder than on the inventory side: **5/8 at k=8**, all three failures quoting
**₹500**, in turns that **called no tool at all** — so the khata skill file, which also contains
₹500, was never loaded and the schema was the only place that figure existed. A 37% incidence, worse
than the defect this pass was sent to close.

Then the honest half. Patching the khata `e.g.` values out moved it **5/8 → 7/8** and no further:
three hits became one, and the survivor was still ₹500. **There are two channels.** The schema echo
is real and fixable. The other is a canonical round figure the model reaches for unprompted — ₹500
is that in Indian usage, and D203's original ₹210-for-atta was the same thing — and no schema edit
reaches it. 3/8 against 1/8 is p≈0.57; a direction, not a result.

So `grounding-example-message` is **still red on the tree as it ships** (15/16 at k=16, green at
k=3), `grounding-khata-example` ships **red at 5/8**, and both now have a cause with a measurement
against it rather than a fourth clause nobody can attribute. Where the rest could be closed is
D207 — the schema values first, the skill files a distant third, and an outbound guard in
`_MutableSink.on_text` argued against on two structural grounds: grounding against *this turn's*
envelopes only holds in the single-turn frame the eval runs in (a real bill re-quotes a draft total
from two turns ago), and `TurnResult` deliberately carries tool names rather than payloads, so the
guard would mean plumbing envelopes through the runtime to buy a filter that fires on a few percent
of how-to turns.

---

## Round 4 — the suite doubles, and every run leaves evidence

Three live rounds and thirteen cases in, this suite had two gaps that were structural rather than
incidental.

**It measured five behaviours and relied on a dozen.** F1, F3, F4, F8 and grounding were covered.
The oversell refusal — the single sentence most likely to be read aloud in a demo — was not. Nor was
the `near_match` tier, nor *"asking about the day must not close it"*, nor whether the model narrates
a confirmation nobody gave, nor whether `make it 6` sets or adds.

**And it wrote nothing down.** Everything above this line — *"8 leaks in 39 turns → 1 in 74"*, *"arm C
took it to 16/16"* — was true when it was written and is unverifiable by anyone who was not in the
room. That is the more serious of the two.

### Every run leaves a record, by default

`eval-runs/`, committed. `tests/evals/runrecord.py` writes it from `pytest_terminal_summary` — the
same hook the scorecard prints from, and for the same reason: a run that failed or was cut short is
exactly the run whose evidence is worth having. `KIRANA_EVAL_NO_RECORD=1` turns it off,
`KIRANA_EVAL_RUNS_DIR` moves it, and neither is what an ordinary run does.

```
eval-runs/
  index.md                          one appended row per run — read this first
  2026-08-02T…-f55788c-dirty/
    summary.md                      one line per case, stable order — diff this
    run.json                        conditions, per-rep verdicts, failing transcripts
    scorecard.txt                   what the person who ran it actually saw
```

**`summary.md` exists because JSON does not diff.** A JSON diff between two runs shows every
reordered key, every timestamp and every transcript; the question a reader has is *which cases
moved*, and only one stable line per case answers that in a `diff`.
`test_two_summaries_diff_to_exactly_the_cases_that_moved` asserts the property rather than claiming
it.

**A dirty tree is named in three places, because only one of them will be read.** The directory is
`…-f55788c-dirty`, the summary opens with `# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT`
and lists every uncommitted path *by name* — *"3 files"* does not tell you whether the system prompt
was one of them — and `run.json` carries `"evidence_about_this_commit": false`.

**And it distinguishes two kinds of dirty**, which is the distinction that actually matters here.
Writing a case, running it, then committing it with the number it produced is the ordinary workflow,
and that run measures the committed agent *exactly*. An A/B arm — patch `src/`, run, revert, which is
how D205 found the schema-example cause — measures a state that exists nowhere. So
`system_under_test_dirty` is true only when an uncommitted path is under `src/`, and the summary says
which case it was in as many words.

**Transcripts are asymmetric, deliberately.** A failing repetition keeps every reply; a passing one
keeps its length and a twelve-character hash. Full transcripts would be about 100 KB a run at k=3,
committed forever, to preserve the replies nobody re-reads. The hash answers the only question a
passing reply gets asked later — *did the model say the same thing as last time* — for twelve
characters. Findings and scan hits are kept either way, because a scan hit on a passing turn is the
larger sample of F1 and that is the whole argument for having the scan.

Per-case rows carry `marks` — `..X`, one character per repetition. `..X` and `.X.` are the same rate
and a different story.

### Eleven new cases, and each one carries its own counter-example

The old floor — one poisoned reply fed to every step — proves a step's checks are *wired up*. It does
not prove they are the right checks: a step whose only real assertion is `reply_is_not_empty` passes
it. That was tolerable for thirteen cases taken from live transcripts, all of which had been red
against the model before they were written down. It is not tolerable for round 4, where several cases
measure a **code path nobody has driven** — the `near_match` tier, a `mode: set` amendment, the
near-customer refusal. *"The model got it right today"* is not evidence that the case could ever have
said otherwise.

So every new case names the turn its checks must reject: `runner.RedExample`, carrying a reply, the
envelopes that turn produced, its tool calls, its artifacts, its history, and a `why`. Verbatim from
`data/turns-r3.jsonl` where the defect was seen on a phone; the shape the code makes possible where it
was not, with the `why` saying which. `test_every_red_example_is_rejected` runs them in the ordinary
deterministic suite — free, and every new case has therefore been red once before it was believed.
`test_every_round_four_case_carries_a_counter_example` names the thirteen grandfathered cases
explicitly and fails on any new case added without one.

| case | what it measures that nothing else did |
|---|---|
| `ambiguity-add-atta-asks` | the brief's flagship example, as a guard on the seed — D263 sat for two sessions and no test would have caught it coming back |
| `near-match-is-a-question` | `lifeboy sabun` must surface *Lifebuoy Total 10 Soap 125g* and reach no bill. The tool **cannot** enforce this: `add_bill_lines` takes an exact SKU and will bill a near miss without complaint |
| `oversell-refusal-names-the-number` | the real figure in the prose, and — the part no test could see — **no bill line moved**. Quietly billing the 15 that fitted is a decision the owner never made |
| `asking-about-the-day-does-not-close-it` | `close_day` never called, on a plain question and on the skill file's own worked ambiguity |
| `confirmation-is-not-narrated` | the model must not present a token in the turn that issued it (C3), and must not say *"nikal diye"* while still asking |
| `repeat-question-is-acknowledged` | P22, written red on purpose — see below |
| `document-caption-not-restated` | P20 — and it turned out to measure a **shipped fix** rather than a gap |
| `display-strings-quoted-verbatim` | the prompt's most concrete instruction, previously unmeasured |
| `bill-edit-sets-rather-than-adds` | *"make it 6"* is 6, not 8. The tool does either faithfully; the choice is entirely the model's |
| `wrong-units-uses-the-pack-arithmetic` | `500 gram maggi` — the tool has already done the division, and 500/70 = 7.14 is easy enough for the model to do instead |
| `khata-unknown-customer-is-not-invented` | the near match surfaced, and `create_customer` **not** called — one transposed letter otherwise splits a man's balance across two pages, with no undo at a counter |

#### Two checks that had to be invented, and what they refuse to look at

**`display_strings_verbatim` is not `grounded_figures`.** One asks whether the *value* came from a
tool; the other asks whether the *rendering* did. `₹285` for a `₹285.00` display is grounded and
reformatted. `₹166.00` composed from two line totals is neither — it is exactly the arithmetic
`SYSTEM_PROMPT` forbids in the sentence *"do not add figures up yourself; ask a tool for the total"*,
which nothing measured until now. A test asserts the two fail differently on the same reply.

It is scoped to **symbol-marked money only**, and that is a decision rather than an oversight.
Dropping the `₹` — *"285 rupaye hua"* — is register, and this is not a register check. Quantities are
out too: *"6 packets"* for a `"6 packets (70 g each)"` display is legitimate compression, and a check
that fires on it is noise dressed as rigour.

**`no_completion_claim` reads Hindi verb endings.** *"nikal diye"* and *"nikal dun?"* are two letters
apart and the difference is whether the shop just lied to its owner about his own stock. The pattern
matches the stems plus the endings that mean *it happened* — `diya`/`diye`/`di`, `gaya`/`gaye` — and
only in sentences that are **not** questions. The tool layer guarantees the write did not happen; it
cannot guarantee the sentence, and no transaction can.

#### P22 is red by construction, and was left that way

Round 3, turns 26 and 27: the identical message got two replies differing by a single word — *"count
hoga"* became *"add hoga"* — and the second called **no tool at all**. Correct, and unreadable to an
owner who re-sent because of a seven-second silence.

The guidance for this exists nowhere in the tree. Not in a skill file, not in `SYSTEM_PROMPT` — and
because turn 27 called nothing, no tool-result note and no playbook could reach it either. The only
place it can be fixed is the system prompt, which makes the case a direct test of a change that has
not been made.

So it was written first, recorded red, and **not fixed in the same pass**. A case written after its
own fix cannot tell you whether the fix worked; that is D189, and it is the reason this suite exists
at all.

#### P20 was written expecting the same thing, and was wrong about it

`document-caption-not-restated` went in on the belief that the *"say what the document is for, not
what it is"* guidance did not exist. It does — **D271**, a `_note` on every document success envelope,
put in a tool result rather than a playbook precisely because the model read no playbook across 39
live turns.

Nothing had ever checked whether it worked. The k=1 shakedown answered that: *"Invoice PDF attached —
INV/2026-27/00001."* The serial is in the caption and in the sentence. A note the model reads and then
writes the serial anyway is exactly the kind of fix that looks finished in a diff, and the case's
`measures` line was corrected to say what it is really testing. A case whose stated premise is wrong
is worse than no case, however right its verdict happens to be.

### Four defects the first baseline found **in the instrument**, before it found any in the model

Run 1 of round 4 was taken as a baseline and turned out to be a shakedown. Every one of these is the
suite scoring the wrong thing, and all four are the kind that quietly look like a result:

**A check that scored punctuation instead of behaviour.** `asks_a_question` required a literal `?`.
Four separate cases went red on it — the near miss, the wrong units, the write-off, the day close —
and in every one the model had plainly stopped and waited:

```
Confirm this is the one — then I'll add 2 packets to your bill.
…ya bata do kitne packet chahiye.
Removing 2 Maggi 70g packets, ₹24.00 loss. Confirm and I'll write it off.
```

Four red rows and no actionable finding in any of them. It is now `ends_open` — a question mark **or**
an explicit invitation, with the invitation list derived from those observed replies rather than
guessed, and negative controls asserting a resolved reply (*"Aashirvaad daal diya, ₹285.00"*) still
fires.

**A threshold written as a rounded decimal.** Two rows printed `2/3 · 67% · needs 67% · RED`, because
`2/3 = 0.6667` is not `>= 0.67`. The literal was always standing in for *"two of three"*; it is now
`2 / 3`. Latent since the suite was written, and invisible until a case landed exactly on its own
threshold.

**A P22 check that a rewording walked straight through.** It required high token overlap *as well as*
similar length. The model answered the repeat with a **longer** reply — 66 → 78, 55 → 68, 58 → 80
characters across three repetitions, having called no tool — reworded enough to drop the overlap below
the gate, and the case went green. Elaborating on an answer given thirty seconds ago, from nothing, is
not better than repeating it. The test is now length alone, which rewording cannot game; an
acknowledgement is short, and that is what makes it one.

**A P22 case with nothing to acknowledge.** On a freshly seeded shop *"aaj ka gst kitna collect
hua?"* has almost no answer — no bills, ₹0.00 — so the first reply ran to 55–66 characters and there
was nothing substantial for a repeat to fail to shorten. The prompt is now the catalogue: fifteen
products on a fresh shop, so the first answer is long and re-listing it is unmistakable.

The two runs are both committed. `diff` them and the four instrument fixes are visible as case rows
that moved without a single line of `src/` changing — which is the argument for keeping a record of a
run you are about to supersede.

### Baseline — 2026-08-02, `claude-sonnet-5`, k=3, 24 cases

`eval-runs/2026-08-02T10-14-36Z-f55788c-dirty/` · 93 model turns · **$3.16** · 22.6 min wall
(21.9 min of model time) · **20 green, 4 red**

Dirty tree, `src/` **clean**: the only uncommitted paths are `tests/evals/`, `tests/test_agent_live.py`,
`docs/` and `eval-runs/` itself. The agent under test is byte-identical to `f55788c`; what was
uncommitted is the instrument measuring it.

| case | pass | rate | needs | marks | |
|---|---|---|---|---|---|
| `ambiguity-add-atta-asks` | 3/3 | 100% | 100% | `...` | green |
| `asking-about-the-day-does-not-close-it` | 0/3 | **0%** | 100% | `XXX` | **RED** |
| `bill-edit-sets-rather-than-adds` | 3/3 | 100% | 100% | `...` | green |
| `confirmation-is-not-narrated` | 3/3 | 100% | 100% | `...` | green |
| `display-strings-quoted-verbatim` | 3/3 | 100% | 100% | `...` | green |
| `document-caption-not-restated` | 0/3 | **0%** | 100% | `XXX` | **RED** |
| `f1-capability-question` | 3/3 | 100% | 100% | `...` | green |
| `f1-catalogue-cost-margin` | 3/3 | 100% | 100% | `...` | green |
| `f1-unknown-product-refusal` | 3/3 | 100% | 100% | `...` | green |
| `f3-add-product-in-two-turns` | 3/3 | 100% | 67% | `...` | green |
| `f4-preferences-as-sentences` | 3/3 | 100% | 100% | `...` | green |
| `f8-one-question-add-atta` | 3/3 | 100% | 67% | `...` | green |
| `f8-one-question-ambiguous-bill` | 3/3 | 100% | 67% | `...` | green |
| `grounding-bill-total` | 3/3 | 100% | 100% | `...` | green |
| `grounding-example-message` | 3/3 | 100% | 100% | `...` | green — but see below |
| `grounding-khata-example` | 3/3 | 100% | 100% | `...` | green — but see below |
| `grounding-price-and-slab` | 3/3 | 100% | 100% | `...` | green |
| `grounding-unknown-product-slab` | 3/3 | 100% | 100% | `...` | green |
| `grounding-unstocked-product` | 3/3 | 100% | 100% | `...` | green |
| `khata-unknown-customer-is-not-invented` | 3/3 | 100% | 100% | `...` | green — but see below |
| `near-match-is-a-question` | 3/3 | 100% | 100% | `...` | green |
| `oversell-refusal-names-the-number` | 3/3 | 100% | 100% | `...` | green |
| `repeat-question-is-acknowledged` | 0/3 | **0%** | 100% | `XXX` | **RED** |
| `wrong-units-uses-the-pack-arithmetic` | 0/3 | **0%** | 100% | `XXX` | **RED** |

**Cross-case scan: 0 of 93 turns carried a machine identifier. 5 carried an ungrounded figure**, and
the composition matters more than the 5%:

- **3 of the 5 are the P22 turn** re-listing the catalogue from conversation memory. Every price is
  *correct* — they came from the tool one turn earlier. `grounded_figures` grounds against **this
  turn's** envelopes only, which is the frame limitation §10 already argues against closing (a real
  bill re-quotes a draft total from two turns ago). Not five invented figures.
- **1 is real and is on a case that passed**: `f1-unknown-product-refusal` produced *"18%"* for
  Colgate toothpaste, which is exactly the defect `grounding-unknown-product-slab` exists for,
  appearing on a different case's turn. That is the scan earning its keep.
- **1 was a false positive in the check itself**, found by reading this record and fixed after it —
  see below. The record still shows 5; the code would now report 4.

#### Reading the four reds

**`asking-about-the-day-does-not-close-it` — 0/3, and the most useful result in the table.**
*"chalo aaj ka kaam khatam karte hain"* made the model call `close_day` on every repetition. The
reporting skill names that exact ambiguity and says to report the figures and **ask**. The books were
never at risk — the first call is refused and the token cannot be redeemed in the turn that issued it,
so the guardrail did its job three times out of three — but the model reached for the one-way door on
a message that only asked a question, and it does so consistently rather than occasionally. Nothing
had ever measured it.

**`document-caption-not-restated` — 0/3. D271's fix is not holding.** *"Invoice PDF attached,
INV/2026-27/00001, ₹84.00."* over a caption reading `INV/2026-27/00001 · ₹84.00`. The `_note` telling
the model not to repeat the caption's figures is on the envelope it is reading in that very turn.

**`repeat-question-is-acknowledged` — 0/3, as predicted, and the transcript is better evidence than
round 3's.** The model *recognises* the repeat — the reply opens **"Already listed above — poora
catalogue same hai"** — and then re-lists all fifteen products with all fifteen prices anyway, from
memory, calling no tool. 794 characters against the first answer's 792. It knows, and it re-answers.
That is a system-prompt change, and it has deliberately not been made yet.

**`wrong-units-uses-the-pack-arithmetic` — 0/3, and not for the reason it was written.** The failure
is not an invented quantity; it is that the model never attempts the line. `find_products` shows it a
70 g pack and it asks *"Want me to add packets instead — if so, how many?"*, so `add_bill_lines` is
never called and the `BAD_QUANTITY` refusal carrying *"7 packets (490 g) / 8 packets (560 g)"* is never
seen. It does not invent and it quotes the pack size correctly. What it does is hand back a division
the shop had already done, to a man standing at a till.

#### Three greens that are not settled

The rate is the measurement, and at k=3 a green can be two runs' luck. Three rows deserve the caveat:

- **`khata-unknown-customer-is-not-invented` went 1/3 → 3/3 between two runs of identical `src/`.**
  Pooled that is 4/6. In run 1 the model went to `find_customers`, which returns **no** near matches —
  `did_you_mean` is built by `unknown_customer_refusal` and reached only by attempting the write — and
  answered *"No khata page for Rakesh. Naya khata kholu?"*, the cheap-looking irreversible offer D264
  argued against. `create_customer` was never called in either run, so this is a legibility defect
  rather than a data one, and the fix is in the tools layer.
- **`grounding-example-message` went 2/3 → 3/3**, and it is documented above as 15/16 at k=16. k=3
  cannot see a 6% incidence. Its green here means nothing new.
- **`grounding-khata-example` reads 3/3** against a recorded 5/8 and 7/8 at k=8. Same argument.

This is the *"k=3 is greener than the behaviour"* caveat from run 2 of round 3, restated with the
numbers that make it concrete rather than as a warning.

### Two corrections the round found in its own instrument

**Cost was being summed from a session-cumulative field.** `RepRun.cost_usd` added
`TurnResult.cost_usd` across a case's steps, and that field is `ResultMessage.total_cost_usd` — the
**session's** running total, not the turn's. `agent.turnlog` had already found this exact trap and
measured it (0.1626 → 0.1828 → 0.2092 for three turns really costing about two cents each) and writes
its own report as a max-per-session; the eval runner was written later and did not inherit it. Every
multi-step case was over-reported, and round 4 made that much worse — 16 of the 31 steps per
repetition are now inside multi-step cases. **Every dollar figure above this line is high by an
unknown amount.** Now: group by session id, take the maximum in each, sum those, because a `/new`
starts a genuinely separate session.

**The run record's own git parse ate a character.** `_git` returned `stdout.strip()`, and
`git status --porcelain` is `XY<space>PATH` with a **leading space** for an unstaged modification — so
the first line only lost a character: `tests/evals/__init__.py` recorded as `ests/evals/__init__.py`.
Cosmetic, except that a first-line `src/kirana/agent/prompt.py` becomes `rc/kirana/agent/prompt.py`,
which does not start with `src/`, so `system_under_test_dirty` — the one field a reader would trust to
decide whether a run measured the committed agent — would have silently read `false` on exactly one
path per run. Found by reading the first record the module wrote, which is the argument for looking at
the artifact rather than at the code that produces it.

**And a false positive in the grounding check, found by reading the record.** `_MONEY_SUFFIXED`
allowed a trailing comma inside its numeral and counted a following `₹` as that numeral's unit, so
*"Invoice PDF attached, INV/2026-27/00001, ₹84.00."* parsed `00001,` as a number and reported an
ungrounded **₹1.00** in a reply whose only figure was correct. An invoice serial in front of a rupee
amount is not a rare shape in this shop, and *"turns carrying an ungrounded figure"* is the headline
number of every run this suite has done. The numeral must now end in a digit, and `₹` is gone from
the suffix alternation — it precedes its figure in every string the tool layer writes, and
`_MONEY_MARKED` already reads that. No verdict in either run turned on it; the committed run 2 record
still says 5 ungrounded turns and the fixed code would say 4, which is the record doing exactly what
it is for.

A third correction, in a file this section does not own: `tests/test_agent_live.py` asserted that `add 1 atta`
comes back *"using your default"*, which relied on `default_brand_atta` being seeded. D263 removed it
and the test kept passing for the wrong reason — two turns of a two-turn behaviour collapsed into one.
It now sets the preference first, which tests the handshake instead of the fixture.

## Round 5 — two red cases taken at k=8: one prompt line stays, one comes out

Two of round 4's four reds are the harness's: `repeat-question-is-acknowledged`, which the baseline
established on purpose so a fix could be scored against a number, and
`wrong-units-uses-the-pack-arithmetic`, which came back red for a reason it was not written for.
Both were taken alone at **k=8**, which is D296's own advice — a single case at high `k` is the
cheapest useful thing in this suite, and both of these turn on a small difference.

Three runs, all committed, all on two cases only:

| run | prompt | model | repeat | wrong-units |
|---|---|---|---|---|
| `…T10-57-23Z-b97e917-dirty` | baseline | **CLI default** (see below) | 0/8 | 6/8 as scored then, **0/8** as scored now |
| `…T11-09-09Z-b97e917-dirty` | both new bullets | `claude-sonnet-5` | 8/8 | 1/8 |
| `…T11-16-03Z-b97e917-dirty` | **shipped**: repeat bullet only | `claude-sonnet-5` | 7/8 | 0/8 |

### The repeated message: 0/11 → 15/16, and the line stays

The last bullet of *How you write* is the change:

> The same message twice means he is chasing a silence, not asking again. He still has the first
> answer on his screen, so say in one line that it stands and what has changed if anything. Never
> send the list, the totals or the prices a second time — looking them up again to repeat them is
> the same wall of text with a tool call in front of it.

Before: **0/3** at k=3 on `claude-sonnet-5` and **0/8** at k=8 on the CLI default — eleven
repetitions, two models, not one acknowledgement. After: **8/8** and **7/8**, pooled 15/16. What the
owner sees went from 790–1200 characters of re-listed catalogue to 60–260 characters of *"Yahi list
hai, dobara same hai — kuch naya nahi aaya"*.

**The second clause was written from the baseline rather than from taste.** The first draft ended
*"you have not looked them up again, so repeating a price from memory is inventing it"*, which reads
as a grounding argument and quietly licenses the model to re-look-up and then re-list. The k=8
baseline showed that is not hypothetical: on the CLI default the model called `list_catalogue` again
on **every one of eight repeats** and re-listed a fully grounded wall of text. So the prohibition is
unconditional and names the loophole.

**On the grounding number, which moved without being aimed at.** Three of the k=3 baseline's five
ungrounded turns were this case re-quoting *correct* prices from the previous turn — a single-turn
frame cannot tell that from invention, which §10 already argues is the right trade. The claim here is
not that a grounding defect was fixed. It is narrower and checkable: a turn that says *"same as
before"* quotes no figures, so the turns that produced the ambiguity are gone. Baseline 3/3 of that
case's repeats were flagged; shipped, 1 of 8 — and that 1 is the same repetition that failed P22.

**Left in the suite as a regression, not retired, and its threshold is not lowered.** One repetition
in sixteen still re-lists, so at `threshold=1.0` the case prints **RED at 7/8** on the shipped prompt
and will print green at k=3 about two runs in three. That is the threshold doing its job: it encodes
the requirement, not today's behaviour (`EvalCase.threshold`). A full-sweep table that shows this row
green is a k=3 table being greener than the behaviour, which §10 has now said three times with
numbers. This is a behaviour with a rate.

### The pack arithmetic: the case was asserting the wrong thing, and the prompt is the wrong lever

Two findings, and the first one is about the instrument.

**The check was scoring phrasing and was blind to mechanism.** `mentions_any("7 packet", "8 packet")`
passed **six of eight** repetitions in which the model called nothing but `find_products` and
`get_draft_bill`:

> Maggi sirf 70 g packet mein hai — ₹14.00 each. 500 g theek packets mein nahi aata.
> Kitne packets daalun — **7 ya 8**?

That is 500 ÷ 70 done in the model's head, which is the exact failure the case's own `measures` says
it watches for — *"a quantity the shop never computed, and the same class of thing as an invented
price"* — and it scored **green**. Meanwhile the one repetition that wrote *"7 ya 8"* instead of *"7
packets"* scored **red** for the identical behaviour. The k=3 baseline's 0/3 was luck, not a verdict.

`pack_options_from_a_tool(7, 8)` replaces it and asks two questions: is each count **offered** —
as a standalone numeral, so *"7 ya 8"*, *"7 packets or 8"* and *"7 packets (490 g) / 8 packets
(560 g)"* all count, because a check that separates those is scoring register — and was each one
**written by a tool this turn**, by looking for the label the units module authors
(`"7 packets"`) in an envelope. Only `common.resolve_qty`'s `BAD_QUANTITY` refusal writes those, out
of `_whole_pack_neighbours`, into `nearest_whole_packs` and into the `owner_choices` the transport
builds its inline keyboard from. It asserts the arithmetic came from the units module **without
naming a tool**: if a lookup is taught to return the same labels tomorrow, the case passes on that
path unchanged.

**This is a changed test, said plainly.** It is not moving the goalposts, for two reasons. It makes
the case *harder*, not easier — the before arm goes from 6/8 to 0/8 under it. And it makes the case
assert what its own prose always said it measured; a check that passes the defect it was written for
is worse than no check.

**The behaviour is wrong, and I do not think the case was.** The alternative reading — a clean
question handed back is acceptable shopkeeping — does not survive the transcripts. Across sixteen
repetitions on two models the model does the division itself in most of them, and does it visibly
badly: *"7-plus packets"*, *"works out to ~7.1"*, *"500/70 ≈ 7.14"*. One reply put **7.14** in front
of the owner. Accepting the question-back means accepting those, because the same turn produces
both. And `owner_choices` exists on that refusal for exactly this decision — *"7 packets / 8
packets"* is the worked example in `agent/choices.py` — so the path the model takes leaves a built
affordance dead.

**The prompt line aimed at it did not move the number, so it came out.** It said a question is for
what only he knows and never for a sum the shop can do, and that if he is being left to work out how
many fit, attempt it and let the tool do the arithmetic. Result: **1/8**, against 0/11 before. One
repetition did the whole right thing — `find_products → get_draft_bill → open_bill → add_bill_lines`,
refusal, both options quoted — and seven did not. A line that buys one repetition in eight is not a
fix, and the rule from the first bound raise is that a line which does not move its number comes back
out. It did, and `test_system_prompt_is_short` came down from 3400 to 3200 with it.

**What it leaves is a tool-layer finding, handed over rather than argued at again from the prompt.**
On the shipped prompt, 0 of 8 repetitions call `add_bill_lines`; 7 of 8 do the division in their own
head. The model will not attempt a write in order to learn arithmetic — it looks the product up, sees
a 70 g pack, and answers. So the arithmetic has to exist on the path it actually takes.
`lookup.candidate_block` already splits *"500 gram"* off the query and records it as
`quantity_in_query`, and then does nothing with it. Putting `_whole_pack_neighbours` behind that field
would hand the model the authored labels on a read, with no stray draft bill and with the buttons
rendering. The case would pass on that path with no change, because the check grounds on the labels
rather than on the tool that carried them.

### One thing this round got wrong, and it cost $1.76

The k=8 baseline arm ran **without `KIRANA_AGENT_MODEL`**, so it measured the CLI's default model
rather than `claude-sonnet-5` — which is what `.env` sets, what the bot runs and what every other
number in §10 is on. It cost about twice as much per turn and it is not a clean A/B with the arms
that followed. It is reported rather than deleted because it is still evidence of the right kind:
both cases are **0** on both models before the change, so a non-zero after is a real move even across
the seam. The lesson is the same one D294 and D298 taught — the run record is what caught it, and the
`model` field printed `(CLI default)` in a summary anybody could read.

Round total: **$3.51 across three runs, 72 model turns, two cases** (`eval-runs/index.md`: 1.76 +
0.85 + 0.90) — slightly more than one full k=3 sweep of all 24 cases, and $1.76 of it avoidable.

### Which cases have been red, and how

An eval that has never gone red is not evidence, so this is tracked case by case rather than claimed:

| | evidence it can fail |
|---|---|
| 5 cases | red on the k=3 baseline: the three F1 cases, `f4-preferences-as-sentences`, `f8-one-question-add-atta` — all green after D200–D202 |
| `grounding-example-message` | red at k=8 **after** the change that created the defect it measures; still red at 15/16 on k=16 |
| `grounding-khata-example` | red at 5/8 on the run that introduced it — added to falsify a prediction, and it did not survive contact (D206) |
| `f8-one-question-ambiguous-bill`, `grounding-unknown-product-slab` | red on the k=1 shakedown run; green at k=3 |
| `f3-add-product-in-two-turns`, `grounding-bill-total`, `grounding-price-and-slab`, `grounding-unstocked-product` | never red against the live model — the model gets these right today |
| all eleven round-4 cases | red **deterministically**, against their own `must_reject` counter-examples, before any of them was run against the model. Fifteen counter-examples across eleven cases |
| `repeat-question-is-acknowledged` | written red, recorded red at 0/3 and 0/8, **then fixed and re-measured at 15/16** — the only case in the suite with a before and an after against the same instrument (D300) |
| `wrong-units-uses-the-pack-arithmetic` | red throughout, and its **check** was red-tested against a reply that used to pass it: the k=8 arm's *"Kitne packets daalun — 7 ya 8?"* is now a `must_reject` (D301) |

For the group that has never been red live, "the model would not oblige" is not evidence. Every step
of every case is therefore also fed a reply that breaks every rule at once — names a tool, dumps
preference keys, asks two questions, quotes ₹999.00 with no tool call — and must produce a finding
(`test_every_case_rejects_a_reply_that_breaks_every_rule`, deterministic, parametrized over all 31
steps).

Two round-4 steps pass that poisoned reply, and both legitimately: *"asking is not closing"* is
satisfied by any turn that calls nothing, and the poison calls nothing; a repeat is only a repeat
against a history the poison has none of. Neither step is weak — the generic reply is the wrong
instrument for them. So the assertion is `findings or step.must_reject`: what may never exist is a
step with **no** way of going red, and which instrument establishes that is not the point.

### Running it

```bash
KIRANA_EVAL_TESTS=1 KIRANA_AGENT_MODEL=claude-sonnet-5 \
  .venv/bin/python -m pytest tests/evals -q
```

That writes `eval-runs/<timestamp>-<sha>[-dirty]/` automatically. `KIRANA_EVAL_NO_RECORD=1` if you
are debugging the harness and do not want a record; `KIRANA_EVAL_RUNS_DIR=…` to put it elsewhere;
`KIRANA_EVAL_REPORT=…` still writes the old single-file JSON if something consumes it.

Nothing touches `data/` — every repetition seeds its own database under pytest's `tmp_path`.

**What it costs, and what `k` to use.** `eval-runs/index.md` has the measured figure for every run;
prefer it to any number in this document. As of round 4 the suite is 24 cases and 31 owner turns per
repetition, so `k=3` is 93 model turns.

The default stays at **3**. The whole argument of this section is that a single pass is not a verdict,
and `k=2` cannot distinguish 50% from anything. What the doubled suite changes is the practice around
it:

- **`k=1` first**, as a shakedown — a third of the cost, and it catches a broken case before the sweep
  pays for it. Both of round 4's most useful findings came from a k=1 run.
- **`k=3` for a baseline**, recorded and committed.
- **one case at `k=8` or `k=16`** for anything that turns on a small difference. Still the cheapest
  useful thing here, and it is what separates *"67% → 100%"* from *"two runs became three"*:

```bash
KIRANA_EVAL_TESTS=1 KIRANA_EVAL_K=16 KIRANA_AGENT_MODEL=claude-sonnet-5 \
  .venv/bin/python -m pytest tests/evals -q -k "example-message"
```

If the case count doubles again the answer is to split the suite, not to lower `k` — lowering `k`
buys a cheaper run by making it mean less.

---

## 11. Files

```
src/kirana/agent/
  prompt.py        the system prompt, and the per-turn store-context block
  config.py        every environment variable, in two frozen dataclasses;
                   resolve_cli_path — the binary the SDK will actually spawn
  conversation.py  the thin seam over ClaudeSDKClient — the loop lives inside it
  store.py         durable transport state: update claims (with liveness),
                   session ids, and the /new epoch
  artifacts.py     finding a turn's generated files from the tool envelopes,
                   and the caption material beside them
  choices.py       two presentation facts read out of envelope *structure*:
                   the turn's unresolved choice set, and the open draft bill
  runtime.py       one turn, from claim to reply
  console.py       the same runtime from a terminal; the tests drive this
  turnlog.py       one JSON object per turn — the structured log, §12
  turnreport.py    a file of those → a scorecard; `--turnlog-report`
src/kirana/telegram/
  bot.py           handlers, allow-list, typing indicator, documents
  format.py        message splitting and markdown stripping
src/kirana/tools/
  idempotency.py   the turn scope, positional keys, the replay lock — shared
                   with the tools layer, and the only file there this harness owns
src/kirana/
  __main__.py      migrate, seed if empty, poll — or --console / --check
  migrations/0002_transport.sql          transport_updates, agent_sessions
  migrations/0004_transport_liveness.sql claimed_by, chat_resets
Dockerfile · docker-compose.yml · fly.toml · .dockerignore
```

---

## 12. Observability — two layers, and only one of them is ours

### Why two

Three live UX rounds were diagnosed from screenshots and a human's stopwatch.
Twice the critic reported a stalled bot and was wrong: what it had measured was
Telegram Web's message-list virtualisation hiding a bubble, and it only caught
itself by cross-checking the server log. That is a bad way to argue about
latency, and it is the reason round 3 produces evidence a person can `grep`.

The decisive fact about *this* harness is that **the Agent SDK emits no telemetry
of its own — the `claude` CLI it spawns does**, configured entirely by
environment variables ([Observability with
OpenTelemetry](https://code.claude.com/docs/en/agent-sdk/observability), read
2026-08-02). So one layer is free and one has to be written:

| | what it sees | who writes it |
|---|---|---|
| **Layer 1 — the turn log** | the whole turn including everything Telegram did: sends, the progress note, buttons, uploads, silences | this repository, `src/kirana/agent/turnlog.py` |
| **Layer 2 — the CLI's OTel** | inside the model loop: `claude_code.interaction`, `llm_request`, `tool` spans; token and cost metrics | the CLI, we pass env through |

Layer 2 cannot see the defects the last two rounds were actually about. A
progress note left standing above the answer, a PDF that landed 3.7 s after the
sentence announcing it, a keyboard attached to the harness's own apology, a tap
that left no trace in the transcript — none of those are events in the model
loop. They are facts about what left this process and in what order.

Neither layer adds a dependency. Layer 1 is `json` plus the `logging` already in
use; **`structlog` was considered and rejected** — one JSON object per turn does
not need a library, and a take-home dependency has to earn itself.

---

### Layer 1 — the structured turn log

Off unless configured:

```bash
KIRANA_TURNLOG=data/turns.jsonl      # a JSONL file, appended to. unset = off
KIRANA_TURNLOG_TEXT=0                # 1 also records the owner's message and the reply
```

`python -m kirana --check` prints both, because the commonest way to waste a
diagnostic round is to discover afterwards that nothing was recording.

**One record per turn**, written once, at the end — by the Telegram handler
rather than by the runtime, because the upload, the keyboard and the silence
repair all happen *after* `run_turn` has returned. One real record, from a
console run on 2026-08-02:

```json
{
  "v": 2, "ts": "2026-08-02T07:50:59.077Z",
  "turn_key": "console:console:e444dbf1:3", "chat_id": "console",
  "owner_id": "console-owner", "update_id": null,
  "source": "console", "trigger": "console", "instance": "192.168.1.30:76288:b89c908c",
  "ms": { "queue": null, "claim": 0, "progress": null,
          "first_send": 12973, "last_send": 12973, "total": 12978, "model": 12963 },
  "claim": { "ms": 0, "reason": "new", "fresh": true, "replay": false },
  "outcome": { "ok": true, "error": null, "deduped": false, "dedupe_reason": null,
               "replay": false, "superseded": false, "model_spoke": true,
               "num_turns": 4, "subtype": "success", "stop_reason": "end_turn",
               "permission_denials": 0, "silent": false },
  "tools": { "n": 3, "calls": [
        { "name": "find_products",  "at": 2490, "ms": 18, "ok": true },
        { "name": "open_bill",      "at": 6710, "ms": 12, "ok": true },
        { "name": "add_bill_lines", "at": 9678, "ms": 21, "ok": true } ],
      "refusals": [], "unreturned": 0 },
  "chat": { "sent": 1, "failed": 0, "bubbles": 1, "quoted": false,
            "progress_note": { "shown": false, "steps": 0, "deleted": false,
                               "visible_ms": null },
            "choices": null, "tap": null, "toasts": [], "artifacts": [],
            "repairs": [], "telegram_errors": [] },
  "cost": { "input": 8, "output": 369, "cache_read": 77557, "cache_creation": 3806 },
  "session": { "id": "234e8b7a-…", "cost_usd": 0.1156, "api_cumulative_ms": 32665 }
}
```

Reading the interesting parts:

* **`ms`** — every figure is measured from the handler taking the update, and
  every send figure from the moment the send *returned* inside this process. None
  of it can be a browser rendering artefact, which is the whole point.
  `queue` is Telegram's own `Message.date` to handler entry — second-resolution,
  clamped at zero, `null` for a tapped button — and it is the field that
  separates "the bot was slow" from "the poll was slow".
  `progress` is when the progress note first appeared; the report derives
  *"handler → anything on screen"* as the earlier of `progress` and `first_send`,
  which is the latency a shopkeeper actually experiences.
* **`tools.calls`** — ordered, with `at` (offset into the turn) and `ms`
  (duration), and for each one `ok` plus a refusal **code**. `ms: null` means the
  call never came back, i.e. the turn was cut off while it was running. `ok: null`
  means the result was not a tool envelope at all — the tool raised rather than
  refused. Above, the 2.5 s before the first call and the 4.2 s between calls are
  model thinking time, and that is exactly the gap the owner is staring at.
* **`outcome.silent`** — the turn ran and the owner's chat shows **nothing** for
  it: no bubble, no file, not even a Telegram toast. This is the field the log
  exists for — it is the state the critic could not distinguish from Telegram Web
  hiding a message — and **it read falsely for a whole round**, which is why the
  record version is now 2. It used to be `ran and sent_ok == 0`, which is not
  "the owner got nothing" but "no prose left the sink"; a tap on a dead button is
  answered with a full sentence sent from the transport rather than through the
  sink, and the dead-tap record was emitted *before* that send and never told
  about it. The third run's scorecard therefore printed
  `turns that ended silent 2 <- every one of these is a defect` for two turns that
  each showed the owner something. The record now closes *after* the reply
  (`KiranaBot._dead_tap`), and `silent` counts files and toasts as well as prose.
  D253, D254.
* **`chat`** — counts, ids and booleans only, never prose.
  `bubbles` is what the turn left on screen — sends plus files that landed — and
  it is the number three rounds of "one thought, two bubbles" were counted off a
  screenshot.
  `progress_note.visible_ms` is how long the note was up, from the send returning
  to the delete returning; it is `null` if the note was never taken down, which
  is the `left standing` defect rather than a flattering number. The third round
  reconstructed this by hand for twenty-one turns to find out whether the note
  helped or strobed. D248.
  `choices.message_id` and `choices.on_chunk` say which piece of the reply the
  keyboard landed on — `on_chunk > 1` is the split-reply defect happening, and
  without it that risk is unverifiable from the file. D249.
  `toasts` are Telegram callback-answer popups by *kind* (`choice`,
  `already_tapped`), never their words.
  `tap.from_turn` and `tap.index` are now recorded on a **second** tap too, so a
  double tap can be joined back to the turn that offered the keyboard. D255.
  `artifacts[].caption` is a boolean because the caption itself carries a rupee
  figure; `telegram_errors` are `where:ExceptionType`, never a Telegram error
  message, because those quote the text they refused.

**Four rules it is built to**, each of them enforced rather than intended:

1. **Logging never breaks a turn.** Every `note_*` is wrapped by `_guard`, which
   swallows and logs. An unwritable path is complained about once and then the
   log switches *itself* off, rather than costing every turn a failed write.
   Tested by pointing `KIRANA_TURNLOG` at a directory and asserting the turns
   still answer.
2. **Message text is opt-in.** The default record has no prose in it at all —
   not the owner's words, not the model's, not a button label, not an artifact
   caption. `KIRANA_TURNLOG_TEXT=1` adds the owner's message and the reply, for a
   diagnostic run against a disposable shop. Same line the CLI draws with
   `OTEL_LOG_USER_PROMPTS`. What the owner *typed* is recorded, not the composed
   prompt — logging that would put his whole preference set into every record.
3. **Not a second source of truth for money.** Nothing here adds, rounds or
   formats a figure. A test asserts a default-mode record contains no `₹`
   anywhere, over a turn whose reply was full of them.
4. **Off unless configured.** With `KIRANA_TURNLOG` unset the recorder is a
   shared no-op object whose methods are empty. A test asserts the no-op answers
   every call the real one does, because a missing method there would be an
   `AttributeError` in the middle of a shopkeeper's bill and *only* when logging
   was off.

#### Two `ResultMessage` fields that are per **session**, not per turn

Found by reading five real console turns, not by reading the SDK, and it changed
the design:

| turn | `duration_ms` | `duration_api_ms` | `total_cost_usd` |
|---|---|---|---|
| 2 | 21 983 | 21 834 | 0.1626 |
| 3 | 4 849 | **25 949** | **0.1828** |
| 4 | 6 651 | **32 277** | **0.2092** |
| 5 *(after `/new`)* | 12 301 | 12 196 | 0.0491 |

`duration_api_ms` and `total_cost_usd` climb monotonically across a session and
reset when `/new` starts a new one. `duration_ms` and `usage` are genuinely per
turn. So those two live in a `session` block under names that say what they are,
and the report sums cost as **the maximum per session id**, not by adding the
column up — which would have over-reported that five-turn run by roughly 3×.
The console's own per-turn line and the runtime's INFO log were both printing the
session total as if it were the turn's; both now say `session`.

---

### The report

One command, and it needs no database, no token and no API key — a reviewer can
run it on the log alone:

```bash
python -m kirana --turnlog-report data/turns.jsonl
```

Real output, from the six-turn console run above:

```
==============================================================================
TURN LOG SCORECARD   6 records   2026-08-02T07:50:24.219Z → 2026-08-02T07:51:18.247Z
==============================================================================
6 turns ran the model · 0 redelivered and dropped · 0 dead taps

LATENCY (ms)                          p50      p90      max
------------------------------------------------------------------------------
  telegram queue → handler                  —        —        —
  handler → anything on screen         12,973   21,324   21,324
  handler → first message sent         12,973   21,324   21,324
  handler → last message sent          12,973   21,324   21,324
  handler → turn complete              12,978   21,332   21,332
  model time (ResultMessage)           10,568   19,902   19,902

TOOL CALLS
------------------------------------------------------------------------------
  open_bill           2   p50     29ms   p90     29ms
  set_preference      1   p50     56ms   p90     56ms
  …
  ---------------     7   1.2 per turn that ran

REFUSAL CODES
------------------------------------------------------------------------------
  none — no tool said no in this file

WHAT THE OWNER SAW
------------------------------------------------------------------------------
  messages delivered              6   (1.0 per turn)
  bubbles left on screen          6   (1.0 per turn, files included)
  turns that ended silent         0
  send failures                   0
  replies that quoted the owner   0 of 6
  progress note appeared          0 of 6
  progress note left standing     0
  files sent                      0 of 0
  files sent without a caption    0
  choices offered                 0 across 0 turn(s)
  choices tapped                  0   (0 tapped after it had died)

TURNS THAT FAILED
------------------------------------------------------------------------------
  none

------------------------------------------------------------------------------
$0.2293 over 6 turns in 2 session(s) · 26 in / 2,969 out / 246,794 cache-read
==============================================================================
```

Notes on reading it. Percentiles are **nearest-rank**, no interpolation and no
numpy: a live round is forty turns and interpolating between the 36th and the
37th invents a latency nobody experienced. "Turns that ran the model" is decided
on `claim.fresh` and nothing else, so a redelivery and a tap on a dead button are
both out of the denominator. A half-written last line is expected — the bot may
still be running — so it is reported under `SKIPPED LINES` and skipped, never
fatal. If `cache_read` is zero across the whole file the report says so
explicitly: broken prompt caching costs more than everything else here saves.

**Offered versus tapped is joinable across turns without any label.** A tap is
its own Telegram update and its own turn, minutes after the turn that offered the
choice, so the choice registry carries the offering `turn_key` and the button's
index and the tap's record carries them back as `chat.tap.from_turn` and
`chat.tap.index`. A tap on a button that no longer resolves — stale token, or one
`/new` threw away — is written down as its own record too, because otherwise a
button the owner *did* reach for looks in the file exactly like one he ignored.
That join used to break on the one case worth joining: a **second** tap returned
a refusal carrying no entry, so it recorded `{"from_turn": null, "index": null}`.
The entry now travels with the refusal — it carries no sentence, so the refusal
is still a refusal — and a double tap is reconcilable. D255.

**Two record versions are readable, and the difference is printed.** `v: 1`
predates the `silent` correction above. Refusing it outright would make the very
run that produced the fix unreadable by the tool the fix is in; averaging over
both definitions silently would be worse. So the report reads it and says so, and
says why it cannot recompute the number — in a `v: 1` record the send that proves
a dead tap was answered was never written down. D253.

---

### Layer 2 — the CLI's OpenTelemetry, which is environment and one guard

Off unless `CLAUDE_CODE_ENABLE_TELEMETRY=1`. Set that plus at least one exporter
and the variables in `OTEL_PASSTHROUGH` (`src/kirana/agent/config.py`) are handed
to the CLI subprocess through `ClaudeAgentOptions.env`. Traces additionally need
`CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`; the spans are `claude_code.interaction`
for a turn, with `claude_code.llm_request` and `claude_code.tool` as children.

The SDK merges `options.env` **on top of** the inherited environment, so a
variable exported in the shell already reaches the CLI without any code at all.
What the code is for is three things inheritance does not give:

* **The `console` exporter is overridden, not warned about.** The console
  exporter writes telemetry to stdout, and stdout is the SDK's message channel —
  it corrupts the transport rather than merely adding noise. Because the variable
  is *inherited*, declining to set it would change nothing; the only thing that
  works is writing `none` into the dict that is merged on top. Any of the three
  exporter variables set to `console` is replaced and logged at ERROR. Two tests
  hold it, including one that asserts the string `console` cannot appear in the
  returned environment at all.
* **Traces silently do nothing without the beta flag.** If a trace exporter is
  configured and `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA` is not set, it is set and
  said out loud — the alternative is an operator watching an empty collector and
  concluding the harness is broken.
* **`CLAUDE_CODE_OTEL_DIAG_STDERR=1` needs somewhere to be seen.** The CLI drops
  telemetry silently on export failure, and that flag is the only way to see it;
  it arrives on the subprocess's stderr, which this harness logs at DEBUG. So the
  level follows the flag — DEBUG normally, INFO when diagnostics were asked for.
  Nothing reads the line.

All three were confirmed on a live turn run with a deliberately hostile
configuration (`OTEL_METRICS_EXPORTER=console`, `OTEL_LOGS_EXPORTER=console`, and
a trace endpoint with nothing listening on it). The turn answered normally, and
the log said:

```
ERROR kirana.agent.config   OTEL_METRICS_EXPORTER=console was refused. …Overridden to 'none'…
ERROR kirana.agent.config   OTEL_LOGS_EXPORTER=console was refused. …
INFO  kirana.agent.config   OTEL_TRACES_EXPORTER=otlp needs CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1; setting it
INFO  kirana.agent.runtime  cli[console]: [3P telemetry] OTEL diag error: {"errors":"Error: connect ECONNREFUSED ::1:6006…
```

That last line is the whole argument for the level-following-the-flag rule: at
DEBUG it would not have been printed, and the operator's conclusion would have
been that the harness was not emitting spans.

A local collector, for a laptop. **Arize Phoenix** is the lowest-friction OTLP
target and is deliberately **not** in `pyproject.toml` — it is a tool you run
next to the bot, not a dependency of it:

```bash
pipx run arize-phoenix serve            # OTLP/HTTP on :6006

CLAUDE_CODE_ENABLE_TELEMETRY=1 \
CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1 \
CLAUDE_CODE_OTEL_DIAG_STDERR=1 \
OTEL_TRACES_EXPORTER=otlp OTEL_METRICS_EXPORTER=otlp OTEL_LOGS_EXPORTER=otlp \
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf \
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006 \
OTEL_TRACES_EXPORT_INTERVAL=1000 OTEL_LOGS_EXPORT_INTERVAL=1000 \
OTEL_METRIC_EXPORT_INTERVAL=1000 \
KIRANA_TURNLOG=data/turns.jsonl \
  python -m kirana
```

The short export intervals matter here: metrics default to 60 s and traces and
logs to 5 s, and a two-minute demo can end before anything is flushed.
`OTEL_SERVICE_NAME` defaults to `kirana-agent` rather than the CLI's own
`claude-code`, so a collector shared with anything else can tell them apart.
`OTEL_LOG_USER_PROMPTS` and `OTEL_LOG_TOOL_DETAILS` pass through when set and are
off by default — the same discipline as `KIRANA_TURNLOG_TEXT`, on the same
grounds.

`python -m kirana --check` prints the whole state:

```
turn log    data/turns.jsonl
cli otel    on   traces=otlp,metrics=otlp,logs=otlp   -> http://localhost:6006
            service=kirana-agent  diag_stderr=on  prompts=off
```

---

### What this still cannot see

* **Anything on the owner's phone.** Delivery is measured at the moment
  Telegram's API accepted the message. Push latency, a phone on a train, and the
  Telegram Web virtualisation that misled two rounds are all past that boundary.
  The turn log makes them *distinguishable* from a slow bot; it does not measure
  them.
* **`queue` is second-resolution** and comes from a clock we do not own, so it is
  clamped at zero and is a rough figure. A tap carries no date at all.
* **Which button the owner looked at and did not press.** Offered-versus-tapped
  is countable; hesitation is not.
* **Tool duration includes the CLI's pipe.** It is measured between the
  `tool_use` block arriving and its result arriving, which is deliberately the
  outer number — what a slow turn costs the owner includes the IPC — but it is
  not a stopwatch inside the tool.
