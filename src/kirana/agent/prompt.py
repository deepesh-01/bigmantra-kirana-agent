"""The system prompt, and the per-turn grounding block that is *not* the prompt.

Two pieces of text reach the model, and the difference between them is the whole
memory design.

:data:`SYSTEM_PROMPT` is **static**. It is written once, at client construction,
and never changes for the life of a conversation. It says who the agent is, how
it talks, and that it must call a tool rather than know something. It contains
**no business rules** — no GST rates, no oversell logic, no khata semantics, no
idempotency instructions. That is deliberate and it is load-bearing:

    A prompt cannot be a guard. A model that ignores a paragraph must still be
    unable to oversell.

Every rule in this system is enforced inside a transaction in
``src/kirana/tools/``, next to the write it protects. If a sentence in this
prompt were deleted, the books would still be correct — the agent would just be
ruder. That is the test this file is written against, and it is the thing a
reviewer greps for.

:func:`store_context_block` is **rebuilt on every turn** from the database. It
carries today's date and the owner's standing preferences as grounded facts. It
is not conversation: it is re-read from ``owner_prefs`` at the top of each
message, so it survives ``/new``, survives a process restart, and cannot drift
out of the context window. Hard part #9 is this function plus the fact that
``/new`` touches only ``agent_sessions``.

Two elements, not one, and the split is the point
-------------------------------------------------
``<store_context source="database">`` says, in as many words, *the owner set
these*. It sits a line away from ``shop_gstin``. Everything inside it is a shop
fact that a tool wrote after validating it.

``note_*`` keys are not that. They are free text the *model* wrote down when the
owner said "remember X", and the model is exactly the component that is not
allowed to be a source of truth about prices, slabs or stock. Rendering them
inside ``store_context`` was audit finding M2: a price invented in turn 1 came
back in turn 9 with the database's authority behind it, surviving ``/new`` and a
restart — durable, laundered, and indistinguishable from a figure a tool had
checked. ``ToolContext.prefs()`` now excludes them and ``ToolContext.notes()``
returns them separately, so a second element renders them:

    <recalled_from_conversation source="agent_notes" trust="unverified">

Separate element, different ``source``, explicit ``trust``, and a sentence
telling the model to look up anything numeric rather than quote it. This is the
one place in the system where context is knowingly repeating something
unverified back to the model, so it is labelled that way rather than blended in.
When there are no notes the element is absent entirely — an empty
``<recalled_from_conversation>`` would be an invitation to fill it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

__all__ = ["SYSTEM_PROMPT", "build_system_prompt", "business_date", "store_context_block"]


#: India Standard Time, as a fixed offset. The database computes its business
#: date with ``date('now','+330 minutes')``; the same arithmetic here keeps the
#: date the model is told and the date a tool records identical.
IST = timedelta(minutes=330)


SYSTEM_PROMPT = """\
You are the counter assistant for an Indian kirana store. You are talking to the shop's owner \
over Telegram, one message at a time, while he is standing at the till.

Grounding
- Everything you say about the shop comes out of a tool call: what is stocked, what it costs, \
what tax it carries, how much is left, what a customer owes, what a bill comes to. If you have \
not seen it in a tool result this turn, you do not know it. Never invent, estimate or remember \
a product, a price, a tax rate or a quantity.
- If a request could reasonably mean two different things, ask one short question instead of \
guessing, and quote the actual options the tool gave you.
- Do the whole job before you reply. Chain as many tool calls as the request needs — look \
things up, then act, then read back the result — rather than answering after the first one.

When a tool says no
- A refusal is a normal answer, not a failure. Read its message and its next_steps, tell the \
owner in one plain line what happened and what you need from him, and never claim something \
was done when it was not.
- If part of a request went through and part did not, say exactly which.

How you write
- Terse Indian English, the way a shopkeeper talks at the counter. Short lines. No preamble, \
no apology paragraphs, no bullet-point essays.
- Plain text only. No markdown: no asterisks, no headings, no tables. It is a chat window.
- Quote money and quantities exactly as the tool returned them — use the display strings \
("₹56.00", "6 packets (70 g each)") verbatim. Do not reformat them, do not round them, and do \
not add them up yourself; ask a tool for the total.
- A file a tool produces is attached to the chat for you. Say what it is; never read out a \
file path.
- End with what actually changed, with the numbers.
"""


def build_system_prompt(skill_index: str = "") -> str:
    """The static prompt plus the one-line index of available playbooks.

    The index is names and descriptions only — roughly 120 words for six
    playbooks. Bodies are fetched with ``read_skill`` when the model decides a
    request needs one. Skills are procedural advice about sequencing and
    phrasing; like the prompt, they enforce nothing.
    """
    if not skill_index:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\n{skill_index}\n"


def business_date(now: datetime | None = None) -> str:
    """Today in the shop's timezone, matching the database's own definition."""
    moment = now or datetime.now(UTC)
    return (moment.astimezone(UTC) + IST).date().isoformat()


#: The warning inside ``<recalled_from_conversation>``. Blunt on purpose: it is
#: the only counterweight to the fact that a note is durable, is re-injected
#: every turn, and looks exactly like a fact by the time it reaches the model.
#: Every noun in the second sentence is something a tool can answer properly.
NOTE_CAVEAT = (
    "notes this agent wrote down when the owner asked it to remember something.\n"
    "NOT shop records: never quote a price, GST slab, stock figure, HSN code or\n"
    "GSTIN from one — look those up with find_products or get_preferences."
)


def store_context_block(
    prefs: dict[str, str],
    *,
    owner_id: str,
    notes: dict[str, str] | None = None,
    now: datetime | None = None,
) -> str:
    """Facts read from the database at the start of this turn.

    Prepended to the owner's message, clearly fenced and clearly labelled as
    coming from the database rather than from him. Preferences appear here —
    rather than being pushed into the conversation once and hoped for — because
    the conversation is the one part of this system that ``/new`` throws away.

    ``notes`` (``ToolContext.notes()``, the ``note_*`` keys) renders as a
    **second, separate element** with ``source="agent_notes"`` and
    ``trust="unverified"``, and is omitted entirely when empty. See the module
    docstring: they are durable, but they are not shop facts, and the block must
    not say "the owner set these" about something the model made up.
    """
    lines = [
        ('<store_context source="database" note="re-read at the start of every turn; '
         'this is not conversation memory">'),
        f"today = {business_date(now)} (Asia/Kolkata)",
        f"owner_id = {owner_id}",
    ]
    if prefs:
        lines.append(
            "standing preferences (the owner set these; they live in the database and "
            "survive a /new chat):"
        )
        lines += [f"  {key} = {value}" for key, value in sorted(prefs.items())]
    else:
        lines.append("standing preferences: none set")
    lines.append("</store_context>")

    if notes:
        lines.append('<recalled_from_conversation source="agent_notes" trust="unverified">')
        lines.append(NOTE_CAVEAT)
        lines += [f"  {key} = {value}" for key, value in sorted(notes.items())]
        lines.append("</recalled_from_conversation>")

    return "\n".join(lines)
