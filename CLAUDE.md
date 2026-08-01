# BigMantra take-home — Supermarket Ops Agent

Telegram-only conversational agent that runs an Indian kirana store end to end.
Full brief: `docs/TASK_BRIEF.md` (transcribed from `Bigmantra_Hiring_Task.docx.pdf`).

## What is actually being graded

Not a working demo. Three things, in this order:

1. **The skills-and-tools surface you designed** — the brief says so explicitly: *"Deciding what the
   skills are, how thin each tool should be, and how the agent composes them is the thing we're
   evaluating."*
2. **The nine hard parts** (§4 of the brief) — grounding, oversell guard, GST correctness, multi-turn
   bills, idempotency, concurrency, guardrails, real artifacts, cross-session memory.
3. **The README's account of *how*** — they read the reasoning, not just the result.

## Automatic-fail conditions — never cross these

- **No regex/keyword intent router.** The brief calls this "an automatic fail." A large `if/elif`
  over messages means the task was misread. The model orchestrates; tools execute.
- **No business rules in the system prompt.** Oversell guard, GST maths, idempotency and khata rules
  are enforced **where the data changes** — in the tool layer, in transactions. A prompt that "asks"
  the model not to oversell is not a guard.
- **No LangGraph-style node-per-command state machine.** Explicitly named as misreading the task.
- **No web app, admin panel or forms.** Telegram is the entire interface.
- **Never invent a product, price or GST slab.** Everything comes from the DB through a tool.

## Standing decisions

- **Harness:** Claude Agent SDK (justify in the README — the brief asks *why*, not just *which*).
- **Persistence:** SQLite (WAL). Must survive restart. Stock, khata, bills and owner preferences all
  durable. `/new` clears conversation, never store state.
- **Memory:** owner preferences live in the DB, outside the context window, and are loaded per turn.
- **Money:** integer paise everywhere. No floats in monetary maths, ever.
- **Concurrency:** stock mutations go through transactions with the guard inside the transaction, not
  a read-then-write.
- **Idempotency:** every mutating tool call takes an idempotency key derived from the Telegram update
  id; replays return the original result rather than re-applying.

## The agent team

Six subagents in `.claude/agents/`. Spawn them for the work they own rather than doing it inline:

- **kirana-domain-modeler** — schema, GST/HSN slabs, units, khata semantics. The "did they think
  about it" layer.
- **skills-tools-architect** — the capability surface. The single most graded artifact.
- **agent-harness-engineer** — Claude Agent SDK loop, Telegram transport, idempotency, concurrency.
- **artifacts-engineer** — GST invoice PDF and PPTX analysis deck with real charts.
- **adversarial-auditor** — tries to break all nine hard parts. Read-only. Run before every milestone.
- **telegram-ux-critic** — drives the live bot through Telegram Web with the Kimi WebBridge and judges
  the conversation as a shopkeeper experiences it: latency, silences, message shape, attachments, and
  which Telegram affordances would remove friction. Needs the bot actually polling; console mode hides
  everything it exists to evaluate.

Order that works: domain-modeler → skills-tools-architect → harness-engineer → artifacts-engineer,
with adversarial-auditor run at each checkpoint rather than once at the end. telegram-ux-critic comes
last, because it needs a running bot — but run it *before* the recording, not after.

## Working rules

- Verify claims against the code before writing them into the README. Numbers that can't be traced
  don't go in.
- Ambiguity handling must come from the model, not a branch. When testing, check that `add atta`
  actually produces a clarifying question.
- Ask BigMantra questions when genuinely blocked — the brief says *"knowing what to ask is part of
  the signal."* Keep a running list in `docs/QUESTIONS_FOR_BIGMANTRA.md`.

## End-of-session discipline

**Every session ends with this, without being asked:**

1. **Done / Deferred summary** in the final message — what shipped, what's outstanding, what's blocked.
2. **Write or update `session-logs/HANDOFF_<YYYY-MM-DD>.md`** — current state, decisions made and why,
   what the next session should pick up first, and anything that turned out to be wrong.
3. **Record corrections prominently.** If a fact, assumption or design decision turned out to be wrong
   mid-session, write it down explicitly so the next session doesn't repeat it.
4. **Update `docs/DECISIONS.md`** with any architectural call made, including the alternatives rejected
   — this is the raw material for the README's "why" section, and reconstructing it later is lossy.
5. Never leave a deliverable half-described. If something is drafted but unsent or unverified, say so
   in plain words.
