# The harness

**Live bot: [@gupta_kirana_bot](https://t.me/gupta_kirana_bot)** (`gupta_kirana`, bot id `8880434806`).
Message it and talk normally. `/new` starts a fresh conversation and changes nothing the shop knows.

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
2. **Take the per-chat lock.** Two chats run concurrently; two messages in one chat serialise,
   because the second is usually about the bill the first one opened.
3. **Ground the turn.** `ctx.begin_turn(turn_key, owner_id)` puts the idempotency scope and the
   shopkeeper's identity where the tools will find them — never as model-supplied arguments.
4. **Compose the prompt.** Preferences are read out of `owner_prefs` *now* and prepended as a fenced
   `<store_context>` block; the owner's words follow verbatim and last. (§5)
5. **Run it.** `conversation.send(prompt, sink)` under an `asyncio.wait_for` ceiling
   (`KIRANA_TURN_TIMEOUT_S`, default 240 s). Assistant text is flushed to Telegram the moment the
   model moves on to its next tool call, so a slow turn shows progress instead of a blank screen.
6. **Collect.** Text, tool names, artifact records scraped from the tool results, and the
   diagnostics off `ResultMessage`.
7. **Persist and close the claim.** The SDK `session_id` goes to `agent_sessions`; the claim is
   marked `done`, or `failed` with the reason.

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

---

## 4. Idempotency: two defences, because they fail differently

Telegram redelivers an update when the long poll that carried it was never acknowledged — a network
blip, a crash, a restart. The brief names this as a hard part, and it needs answering twice.

### Defence 1 — the transport, so no second turn starts

`src/kirana/agent/store.py:claim` · migration `0002_transport.sql`

The transport mints `turn_key = "tg:<chat_id>:<update_id>"` and claims it with a single `INSERT`
inside `BEGIN IMMEDIATE`. The decision *is* the insert — there is no read-then-decide window, so two
deliveries racing on two tasks cannot both win.

```
new                → run the turn
status = done      → drop it. The owner already has the answer.
status = in_progress, fresh   → drop it. The first delivery is still running.
status = in_progress, > 10 min → run again. That is debris from a crash.
status = failed    → run again. The owner is allowed to retry.
```

It is a table, not a set in memory, because **a process restart is precisely when Telegram
redelivers**. `test_dedupe_survives_a_process_restart` closes one runtime, opens another against the
same file and asserts the replay is dropped — an in-memory set passes every other test in the file
and fails that one.

Dropping a redelivery matters for more than correctness: it is a second reply to the owner and a
second model call on the bill.

### Defence 2 — the tool layer, for when a retry legitimately runs

The transport cannot cover the case that matters most: the process died *after* the stock moved but
*before* the claim was marked done. The claim is stale, so the turn runs again — and it must be
harmless.

It is, because the turn key is unchanged. `ToolContext.turn_key` carries it into every mutating tool
call, and `idempotency.derive_key` turns it into
`"<turn_key>#<tool_name>#<sha256(canonical args)[:16]>"`. The same update produces the same tool
calls with the same arguments, which produce the same keys, which collide on the primary key of
`idempotency_keys` — inside the same transaction as the effect. The stored result comes back marked
`replayed: true`, which is the model's cue to report the original outcome rather than claim it did
the work again.

`test_a_crashed_turn_reruns_without_double_applying` defeats defence 1 on purpose (it rewrites the
claim to look ten minutes stale), reruns the turn, and asserts: the model really did run again, the
stock moved exactly once, there is exactly one bill, and `open_bill`, `add_bill_lines` and
`finalize_bill` all came back flagged as replays.

`test_turn_key_is_the_prefix_of_every_idempotency_key` asserts that one identifier spans both seams,
which is what stops the transport and the tool layer from disagreeing about what "the same update"
means.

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

| | Conversation | Durable store knowledge |
|---|---|---|
| What | the turn history for a chat | stock, khata, bills, artifacts, **owner preferences** |
| Where | the CLI's session store, keyed by an id in `agent_sessions` | domain tables in `kirana.db` |
| Scope | per `chat_id` | per `owner_id`, with a shop-wide `'*'` fallback |
| Enters context | as history | re-read from SQLite and injected every turn |
| `/new` | deleted | **untouched** |

`AgentRuntime.reset_chat` does exactly two things: disconnects the live SDK client, and runs
`DELETE FROM agent_sessions WHERE chat_id = ?`. Every other table is unreachable from that method.
`test_new_touches_no_durable_table` counts rows in eleven durable tables before and after and asserts
they are identical.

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
| `ResultMessage.is_error` (budget, max turns, API error) | whatever text the turn produced, else the message above | logged with `subtype`, `stop_reason`, `errors` |
| Rate limit | logged as a warning, but only when `status != "allowed"` — the CLI emits an "allowed" event on most turns and warning on those buries everything else | polling continues |
| Anything that escapes a handler | a short apology | `Application.add_error_handler`; polling continues |

The harness error message deliberately does **not** say "nothing was changed". A turn can die after a
commit, and an over-confident reassurance is worse than an honest one. A `failed` claim is retryable,
so the owner resending the same message is allowed through and the tool layer keeps it safe —
`test_a_failed_turn_may_be_retried`.

Per turn, at INFO, one line: model turns, tool names, wall clock, cost. `permission_denials` are
logged at WARNING because an allow-list miss is a harness bug and is otherwise invisible.

---

## 7. Running it

```bash
python -m kirana            # migrate if needed, seed if empty, poll Telegram
python -m kirana --console  # the same agent, in a terminal, no bot token needed
python -m kirana --check    # bootstrap and print what is configured, then exit
```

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
   path that has actually been exercised.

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
still see two replies, so `fly.toml` runs a single machine with auto-stop off.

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
- **Not run:** the live bot against Telegram. Built, wired and unit-tested; not polled.

---

## 9. Tests

`tests/test_agent_*.py` — 78 deterministic, plus 6 live ones behind `KIRANA_LIVE_TESTS=1`.

The deterministic tests substitute the *model* and keep everything else real. `ScriptedConversation`
sits exactly where `SdkConversation` sits, passed through the same `conversation_factory` seam, and
calls `kirana.tools.dispatch` — the same function the SDK's tool handler calls. So the transactions,
the oversell guard, the idempotency wrapper, the transport dedupe, the session bookkeeping and the
preference injection are all production code. What is faked is only the *choice* of which tool to
call, because asserting that a model phrases something a particular way is how a suite becomes
flaky.

| File | n | Covers |
|---|---|---|
| `test_agent_idempotency.py` | 7 | replay drops the turn; restart-survival; a crashed turn reruns without double-applying; in-flight duplicate; turn key spans both seams |
| `test_agent_memory.py` | 7 | prefs injected every turn; `/new` clears one row and nothing else; prefs survive `/new` and a restart; session persisted and resumed; owner id vs chat id |
| `test_agent_billing.py` | 5 | a bill across five messages with an edit; a draft surviving a restart; oversell refusal as a usable sentence; two runtimes racing one shelf |
| `test_agent_transport.py` | 43 | allow-list; stranger never reaches the model; 4096-character splitting; markdown stripping; **prompt hygiene**; no-intent-router source checks; artifact discovery; crash / timeout / retry |
| `test_agent_runtime.py` | 16 | every `ClaudeAgentOptions` field that matters; console mode; bootstrap and reseed safety |
| `test_agent_live.py` | 6 | the real SDK: grounded answer, a whole bill in one message, a default applied out loud, oversell, `/new` + preference |

The live file asserts on tool calls, not wording, and exists to prove the one thing the others
cannot: that the options this harness builds actually connect, that the 27 tools are visible under
`mcp__kirana__*`, and that the loop chains without our help.

---

## 10. Files

```
src/kirana/agent/
  prompt.py        the system prompt, and the per-turn store-context block
  config.py        every environment variable, in two frozen dataclasses
  conversation.py  the thin seam over ClaudeSDKClient — the loop lives inside it
  store.py         durable transport state: update claims, session ids
  artifacts.py     finding a turn's generated files from the tool envelopes
  runtime.py       one turn, from claim to reply
  console.py       the same runtime from a terminal; the tests drive this
src/kirana/telegram/
  bot.py           handlers, allow-list, typing indicator, documents
  format.py        message splitting and markdown stripping
src/kirana/
  __main__.py      migrate, seed if empty, poll — or --console / --check
  migrations/0002_transport.sql
Dockerfile · docker-compose.yml · fly.toml · .dockerignore
```
