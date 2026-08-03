# Supermarket Ops Agent

A Telegram-only conversational agent that runs an Indian kirana store — receiving stock, cutting
bills, running khata credit, closing the day, and producing GST invoices and analysis decks.

**Bot:** [@gupta_kirana_bot](https://t.me/gupta_kirana_bot) · **Harness:** Claude Agent SDK ·
**Model:** `claude-sonnet-5`, pinned · **Store:** SQLite (WAL) · **1,229 tests + 24 model-behaviour evals**

```bash
uv venv --python 3.12 && uv pip install -e . && cp .env.example .env   # add TELEGRAM_BOT_TOKEN
python -m kirana --check      # migrates, seeds 15 products, prints the resolved config
python -m kirana --console    # talk to the shop in a terminal
python -m kirana              # poll Telegram

uv pip install -e . --group dev && pytest -q   # the 1,229 tests, ~30s, no API calls
```

The database is not in the repository — the first run creates and seeds it. Test tooling lives in a
PEP 735 dependency group, so it needs `--group dev`; the bot itself does not.

> **Deployment status, plainly:** the bot is **live during review** — message
> [@gupta_kirana_bot](https://t.me/gupta_kirana_bot) and drive the scenarios yourself. It runs as a
> `launchd` job on a dedicated always-on Mac rather than in a container: Telegram long-polls, so the
> process dials out and needs no public IP, no port forwarding and no TLS. `Dockerfile`, `fly.toml`
> and a volume layout are committed and host-agnostic, but **the image has never been built** — the
> hosted instance is not running it. `docs/HARNESS.md` §8 says what is and is not verified.
>
> It is **open to anyone with the handle**, so reviewers share one shop: you may see bills someone
> else cut. If anyone runs `close the day`, the books lock until tomorrow — that is the guard working,
> not a fault.
>
> **The chat is empty; the shop is not.** The conversation from the recording was cleared, but every
> bill, khata entry and stock movement from it is still there — ask `today's sales?` or
> `Ramesh's balance?` and you are reading the video's transactions back out of SQLite. That is hard
> part 9 in one gesture: the conversation is disposable, the books are not.

---

## Why the Claude Agent SDK

**Tools run in the same process as the database.** `create_sdk_mcp_server` registers Python functions
as in-process MCP tools, so a tool and the transaction it guards are the same call stack: the
oversell check and the `UPDATE` sit inside one `BEGIN IMMEDIATE`. Out-of-process, "enforced in the
tool layer" would have meant "enforced in a service the model reaches over a socket" — the guard on
the wrong side of a network boundary from the data.

**The control loop is not ours to write.** The SDK already runs observe → reason → act → feed back
inside the CLI subprocess. Wrapping it would have re-implemented the thing being demonstrated, and
every line would have been somewhere to smuggle in control flow that belongs to the model.
`session_id` + `resume=` then gives continuity across restarts for free, which makes
session-versus-durable memory a design choice rather than a build.

The cost, honestly: the SDK shells out to the `claude` CLI, so deployment is "get that binary into
the image" rather than `pip install`. The manylinux wheel bundles it, hence a glibc base.

## How a turn works

```mermaid
sequenceDiagram
    autonumber
    participant O as Owner (Telegram)
    participant T as transport<br/>telegram/bot.py
    participant R as AgentRuntime
    participant C as claude CLI<br/>(the loop)
    participant K as tools + SQLite

    O->>T: "make it 6 Maggi"
    T->>T: turn_key = tg:chat:update_id<br/>claim it atomically
    Note over T: branches only on /start /help /new,<br/>a tapped button, and the allow-list —<br/>never on what the message says
    T->>R: raw text, unread
    R->>R: prepend store_context<br/>read from owner_prefs this turn
    R->>C: one message

    loop until ResultMessage
        C->>K: tool call
        K->>K: validate args, idempotency key,<br/>BEGIN IMMEDIATE, guard + write
        K-->>C: envelope: ok, or a refusal<br/>with code, numbers, next_steps
    end

    C-->>R: ResultMessage
    R-->>T: reply, artifacts, owner_choices
    T->>O: one message, captioned file,<br/>buttons if a closed choice remains
```

**Nothing in the transport reads the message.** That is what makes "no intent router" checkable
rather than merely intended. The `<store_context>` block is re-read from the database every turn,
from outside the context window — which is why `/new` cannot lose it.

## Skills and tools

**29 registered: 28 across 6 skills** — inventory, billing, khata, reporting, documents, preferences —
**plus `read_skill`. 17 mutate.** Rationale in `docs/TOOLS.md`; the shape of the decision:

- **`find_products` is the only text→SKU path, and returns candidates rather than a decision.**
  `add atta` comes back ambiguous with both SKUs, so the clarifying question is forced by the *data*,
  not requested by the prompt. A near miss (`lifeboy`) resolves as `near_match` even with exactly one
  candidate — always a question, never an answer.
- **Mutating tools take `sku_code` only**, so a price or slab can never arrive from the model for an
  existing SKU. `add_product` is the single door they enter through.
- **Refusals are a designed surface** — a code, the numbers, `next_steps`, and where a genuine closed
  choice exists, `owner_choices` short enough to become buttons. One-way doors (write-off, day close,
  void, credit limit, overpayment) are excluded *inside* `refuse()`, so a tool written next year
  cannot put a keyboard on one.
- **Reading is separated from searching.** `find_products` refuses an empty query; `list_catalogue`
  pages the shelf. One tool with an `all: true` flag would have made that refusal unreachable.

**Skills are playbooks; tools are capabilities.** A playbook carries **no catalogue facts** — an
earlier draft hardcoded this shop's atta prices, correct that day and invisibly wrong the day a price
changed. A test greps them against the seed's noun set, so a new SKU widens the check automatically.

## The nine hard parts

| # | | Where it actually lives |
|---|---|---|
| 1 | Grounding | Tools accept `sku_code`, never a price; skill files carry no catalogue facts; agent notes render in a separate `trust="unverified"` block |
| 2 | Oversell | `CHECK (qty_on_hand_base >= 0)` fired inside the finalize trigger. A test disables the tool's own pre-check and asserts the DB still refuses, the bill stays a draft, and **the invoice serial is not consumed** |
| 3 | GST | Integer paise. MRP is tax-inclusive, so `taxable` is derived and `tax = gross − taxable` **by subtraction** — which is what makes `taxable + tax == gross` exactly, so the customer pays the printed MRP |
| 4 | Multi-turn bills | Draft and finalized are structurally different rows: a draft *cannot* hold an invoice number or a total. Stock moves only in the finalize trigger |
| 5 | Idempotency | The transport claims `update_id` before any model call, and tool keys are positional within a turn, so a model that rephrases itself cannot create a second effect |
| 6 | Concurrency | `BEGIN IMMEDIATE` per connection. Two chats racing the last item, 8 threads on one SKU: exact arithmetic, zero lock errors |
| 7 | Guardrails | HMAC confirmation tokens — single-use, nonce-backed, redeemable only in a *different* turn than issued. A tapped button is its own Telegram update, so it obeys the same rule |
| 8 | Artifacts | Rule-46 PDF with CGST/SGST split and HSN summary; PPTX with 6 native charts. Renderers compute nothing — payload in, bytes out |
| 9 | Memory | Preferences live in `owner_prefs`, re-read every turn. `/new` deletes one row from `agent_sessions`; a test names eleven durable tables and counts them before and after |

Enforcement sits as far down as it will go. Each layer can only *ask* the layer above it to behave;
only the bottom one can refuse:

```mermaid
flowchart TD
    P["system prompt<br/><i>register and grounding habits only</i>"]
    S["skill playbooks<br/><i>sequencing and phrasing</i>"]
    T["tool layer — dispatch<br/><i>schema, idempotency key, confirmation token</i>"]
    X["inside BEGIN IMMEDIATE<br/><i>read, guard and write in one transaction</i>"]
    D["SQLite schema<br/><i>19 tables · 33 triggers · 17 views</i>"]

    P -. "asks" .-> S
    S -. "asks" .-> T
    T --> X
    X --> D
    D --> G["CHECK qty_on_hand_base >= 0<br/>stock moves only in the finalize trigger<br/>totals derived, never asserted"]

    classDef advice fill:#fff,stroke:#bbb,stroke-dasharray:4 3,color:#666
    classDef binding fill:#f6f8fa,stroke:#444,color:#111
    class P,S advice
    class T,X,D,G binding
```

**Delete every dotted box and the books stay correct** — the agent just gets ruder. That is the test
this design is written against. `qty_on_hand_base` cannot even be written directly: a trigger
validates any proposed value against `SUM(delta_base)` from the ledger, so the guard and the audit
view cannot disagree.

## How the model's *behaviour* is checked

Unit tests cannot see whether the model names a tool at the shopkeeper or invents a price.
`tests/evals/` runs 24 cases against the real model, each `k` times, and reports a **pass rate** — an
eval that runs once and goes green proves nothing. Every run writes `eval-runs/<timestamp>-<sha>/`
with the git SHA and whether the tree was dirty, because a rate nobody can re-check is a claim, not
evidence. Three live Telegram runs are in `session-logs/`.

The sharpest findings came from there, and all three were mislocated before being measured: the
tool-name leak survived two rounds of skill-file guidance and only moved in the system prompt (a
skill file is read once; tool definitions are re-sent every turn); a "config dump" blamed on the tool
layer was the prompt handing the model twelve `key = value` lines to transcribe; and invented rupee
figures traced to `e.g. '12'` in a *tool schema description*, which every turn carries.

## What I would want a reviewer to know

Both adversarial audits found their worst problem in the same place: **documentation claiming more
than the code delivered.** So, plainly:

- **The replay guarantee is narrower than it sounds.** No mutating call applies twice however the
  model rephrases itself — but it is not a faithful replay; a diverging second pass is refused rather
  than answered from cache.
- **`read_skill` was called zero times in 46 tool calls** across a full live run. Nothing
  load-bearing lives only in a playbook, but the honest reading is that the tool descriptions and
  refusals became self-describing enough that the model never feels the gap. The skills' value was
  largely at design time, in forcing those decisions.
- **Grounding's remaining gap** is the model reaching for a canonical round figure unprompted.
  Removing every specimen figure from what it reads each turn closed the echo channel, not the
  invention channel. Measured, not assumed.

**27 open questions** are in `docs/QUESTIONS_FOR_BIGMANTRA.md` — the GST rate regime (the brief
describes pre-22-September-2025 slabs), composition versus regular registration, whether input tax
credit is claimed (it changes every margin on the deck), and whether a wholly exempt bill should be a
bill of supply rather than a tax invoice.

Two corrections to the brief's own GST framing, defensible under either regime: **loose sugar is 5%,
not 0%** (HSN 1701 has no pre-packaged carve-out) and **packaged Tata Salt is 0%, not 5%** (HSN 2501
is nil for all types). Loose and branded atta share HSN 1101 at *different* slabs — which is exactly
why the slab lives on the SKU and is never derived from the HSN.

## How this was built

Worth saying, because the documents read as if several people wrote them: they did. The work was
split across specialised agents under a coordinator — a domain modeller, a tools architect, a harness
engineer, an artifacts engineer, a read-only adversarial auditor, and a UX critic that drove the live
bot through Telegram and judged it as a shopkeeper would. Their briefs are in `.claude/agents/`, and
`CLAUDE.md` is the standing instruction they all worked from.

So `docs/DECISIONS.md` names who decided what, and where one of them overruled another. That is
deliberate: several of the sharpest corrections in this repository came from one agent refusing
another's conclusion — the tool-name leak was misdiagnosed twice before it was measured, the button
mechanism the UX report proposed was refuted against the code, and a fix I asked for was reverted
because the number it was meant to move did not move. Keeping the attribution keeps the reasoning
checkable.

## Reading order

`docs/DECISIONS.md` — every architectural call with the alternatives rejected · `docs/DOMAIN.md` —
schema, GST, units · `docs/TOOLS.md` — the capability surface · `docs/HARNESS.md` — control loop,
evals, deployment · `docs/ARTIFACTS.md` — invoice anatomy · `docs/samples/` — a real invoice and deck
· `session-logs/` — the live runs and what they found · `.claude/agents/` — who built which part.
