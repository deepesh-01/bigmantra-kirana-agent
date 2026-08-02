# Supermarket Ops Agent

A Telegram-only conversational agent that runs an Indian kirana store — receiving stock, cutting
bills, running khata credit, closing the day, and producing GST invoices and analysis decks.

**Bot:** [@gupta_kirana_bot](https://t.me/gupta_kirana_bot) · **Harness:** Claude Agent SDK ·
**Store:** SQLite (WAL) · **926 tests**

```bash
uv venv --python 3.12 && uv pip install -e . && cp .env.example .env   # add TELEGRAM_BOT_TOKEN
python -m kirana --console    # talk to the shop in a terminal
python -m kirana              # poll Telegram
```

> **Deployment status, plainly:** the bot is registered and starts with one command, but it is not
> currently hosted anywhere. `Dockerfile`, `fly.toml` and a persistent-volume layout are committed
> and the image is host-agnostic; the image itself has not been built, because Docker was not
> available on the machine this was written on. `docs/HARNESS.md` §8 says exactly what is and is not
> verified.

---

## Why the Claude Agent SDK

The brief asks *why*, not just *which*. Three reasons, in order of weight.

**Tools run in the same process as the database.** `create_sdk_mcp_server` registers Python
functions as in-process MCP tools — no subprocess, no serialisation boundary. So a tool and the
transaction it guards are literally the same call stack: the oversell check and the `UPDATE` are
inside one `BEGIN IMMEDIATE`. With an out-of-process tool server, "enforced in the tool layer" would
have meant "enforced in a service the model talks to over a socket", and the guard would sit on the
wrong side of a network boundary from the data.

**The control loop is not ours to write.** The brief asks for observe → reason → act → feed back,
chaining multiple tool calls per turn. The SDK already runs exactly that loop inside the CLI
subprocess. Writing our own wrapper around it would have been re-implementing the thing we were
asked to demonstrate, and every line of it would have been a place to accidentally smuggle in
control flow that belongs to the model.

**Session identity is a first-class primitive.** `ResultMessage.session_id` plus `resume=` gives
conversation continuity across process restarts for free, which makes the session-versus-durable
distinction (hard part 9) a design choice rather than a thing to build.

The cost is honest: the SDK shells out to the `claude` CLI, so the deployment story is "get that
binary into the image" rather than "pip install". The manylinux wheel bundles it, which is why the
image is glibc-based.

## How a turn works

> The control loop is not in this repository. `ClaudeSDKClient` runs observe → reason → call a tool
> → feed the result back → continue inside the CLI subprocess; `AgentRuntime._run_claimed` sends one
> message and reads the stream until the `ResultMessage` (`agent/runtime.py:357` →
> `agent/conversation.py:248`), and everything between those two points belongs to the model.

`telegram/bot.py` mints `turn_key = tg:<chat>:<update_id>` and hands the raw text over. **Nothing in
the transport reads the message** — it branches only on `/start`, `/help`, `/new` and the owner
allow-list. That is what makes "no intent router" true rather than merely intended, and it is
checkable in about a minute.

Before the model sees anything, the runtime reads `owner_prefs` from the database and prepends it as
a fenced `<store_context>` block. Preferences are re-read every turn from outside the context
window, which is why `/new` cannot lose them.

## Skills and tools

**27 tools across 6 skills** — inventory, billing, khata, reporting, documents, preferences — plus
one tool outside them, `read_skill`, which lets the model pull a skill file in on demand: 28
registered, 16 of them mutating.
Full rationale in `docs/TOOLS.md`; the shape of the decision:

- **`find_products` is the only text→SKU path, and it returns candidates rather than a decision.**
  `add atta` comes back `resolution: "ambiguous"` with both SKUs. The clarifying question the brief
  asks for is therefore forced by the *data*, not requested by the prompt.
- **Mutating tools take `sku_code` only.** A price or a slab can never arrive from the model for an
  existing SKU. `add_product` is the single door they enter through, and it looks different on
  purpose.
- **Refusals are a designed surface.** Every refusal carries a code, the numbers involved, and
  `next_steps`. The model reads them and they become the shopkeeper's reply, so
  *"only 50 packets (70 g each) in stock, and the line asks for 100000 packets"* is the product, not
  an error string.
- **Reading is separated from searching.** `find_products` takes names and refuses an empty list;
  `list_catalogue` pages the shelf. Merging them into one tool with an `all: true` flag would have
  made that refusal unreachable, so a model that forgot to pass names would get the whole catalogue
  instead of being told to ask. The listing pages at 20 with a hard cap of 50 and no "everything"
  argument, because a kirana with 15 SKUs today has 400 later.

**Skills are playbooks; tools are capabilities.** A skill file says how to recover from a refusal
and how to phrase a question. It deliberately contains **no catalogue facts** — an earlier draft
hardcoded this shop's atta prices and slabs, which was correct on the day and would have gone
invisibly wrong the day a price changed. A test now greps the skill files against the seed's own
noun set, so a new SKU widens the check automatically.

## The nine hard parts

| # | | Where it actually lives |
|---|---|---|
| 1 | Grounding | Tools accept `sku_code`, never a price; skill files carry no catalogue facts; agent notes render in a separate `trust="unverified"` block, never as shop data |
| 2 | Oversell | `CHECK (qty_on_hand_base >= 0)` fired from inside the finalize trigger. A test disables the tool's own pre-check and asserts the DB still refuses, the bill stays a draft, and **the invoice serial is not consumed** |
| 3 | GST | `kirana/gst.py`, integer paise. MRP is tax-inclusive, so `taxable = round_half_up(gross × 10000, 10000 + rate_bp)` and `tax = gross − taxable` **by subtraction** — that is what makes `taxable + tax == gross` exactly, so the customer pays the printed MRP. Every money column on `bill_items` is derived by CHECK |
| 4 | Multi-turn bills | Draft and finalized are structurally different rows: a draft *cannot* hold an invoice number or a total. Stock moves only in the finalize trigger |
| 5 | Idempotency | Two defences: the transport claims `update_id` atomically before any model call, and tool keys are positional within a turn (`<turn_key>#<tool>#n<ordinal>`) so a model that rephrases itself cannot create a second effect |
| 6 | Concurrency | `BEGIN IMMEDIATE` per connection. Verified with two chats racing the last item and with 8 threads on one SKU: exact arithmetic, no drift, zero lock errors |
| 7 | Guardrails | HMAC confirmation tokens — single-use, nonce-backed, and redeemable only in a *different* turn than they were issued, so the handshake cannot complete without a round trip |
| 8 | Artifacts | Rule-46 PDF with the CGST/SGST split and an HSN summary; PPTX with 6 native charts. Renderers compute nothing — payload in, bytes out |
| 9 | Memory | Preferences live in `owner_prefs` and are re-read every turn. `/new` deletes one row from `agent_sessions`; a test counts eleven durable tables before and after |

Enforcement is in the schema wherever a schema can hold it: **19 tables, 33 triggers, 17 views**.
`qty_on_hand_base` cannot be written directly — a trigger validates any proposed value against
`SUM(delta_base)` from the movement ledger, so the guard and the audit view cannot disagree.

## What I would want a reviewer to know

Two adversarial audits were run against this code, and both found their most serious problem in the
same place: **documentation claiming more than the code delivered.** Audit 1 found that "stock moves
only on finalise" was convention, not constraint — a `sale` movement with `ref_type` unset bypassed
it entirely. Audit 2 found the replay guarantee did not survive the model rewording itself, and that
the test which appeared to prove it used a fixed script, so it was structurally incapable of
failing.

Both are fixed and both fixes are verified by reproduction, not by test count. The reason this
section exists is that the same failure mode is the one this README is most at risk of, so: where
something is narrower than it sounds, `docs/` says so. The replay guarantee is *"no mutating call is
applied twice, however the model rephrases itself"* — it is **not** a faithful replay, and a
diverging second pass gets refused rather than answered from cache.

**27 open questions** for BigMantra are in `docs/QUESTIONS_FOR_BIGMANTRA.md` — the GST rate regime
(the brief describes pre-22-September-2025 slabs), composition scheme versus regular registrant,
whether input tax credit is claimed (it changes every margin on the deck), and whether a wholly
exempt bill should be a bill of supply rather than a tax invoice.

Two corrections to the brief's own GST framing were applied and are defensible under either regime:
**loose sugar is 5%, not 0%** (HSN 1701 has no pre-packaged carve-out) and **packaged Tata Salt is
0%, not 5%** (HSN 2501 is nil for all types). Loose atta and Aashirvaad atta share HSN 1101 at
*different* slabs, which is exactly why the slab lives on the SKU and is never derived from the HSN.

## Reading order

`docs/DECISIONS.md` — every architectural call with the alternatives rejected · `docs/DOMAIN.md` —
schema, GST, units · `docs/TOOLS.md` — the capability surface · `docs/HARNESS.md` — control loop and
deployment · `docs/ARTIFACTS.md` — invoice anatomy · `docs/samples/` — a real invoice and deck.
