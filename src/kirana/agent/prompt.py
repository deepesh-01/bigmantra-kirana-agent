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

*What he never sees* is in the prompt for a reason (D201)
---------------------------------------------------------
The leak the last three live runs kept finding — ``find_products`` and
``receive_stock`` in a sentence to the owner, ``COLGAT-STRONG-TEETH`` where a
brand name belonged, "owner must state it" addressed *to* the owner — has been
argued at from the skill layer twice and did not move (D157, D188). The reason is
mechanical rather than about wording: **a skill file is read once, when the skill
is loaded; the tool definitions, every tool name among them, are re-sent on every
turn.** A rule that must hold for every sentence, competing on each turn with
text that is re-read on each turn, is in the wrong document. This prompt is the
only text in the system with that property, so the rule lives here.

Two things it is *not*. It is not a business rule — it constrains register, and
deleting it cannot change a figure, a stock level or a slab. And it is not a
third rephrasing offered on faith: it went in against a measured baseline
(``docs/HARNESS.md`` §10) and was kept because the number moved.

The same edit removed the two identifiers the prompt itself was modelling —
``next_steps`` and *"tell the owner"* — because a document that says "never a
field name, never 'the owner'" while using both is teaching by example against
its own rule.

*The same message twice* is here for the same mechanical reason (D300)
----------------------------------------------------------------------
The last bullet of *How you write* is the second line in this prompt to be added
against a measured baseline, and it is here rather than in a skill file for the
argument above: the owner re-sending a message is not a topic, so no playbook
covers it, and the turn it has to change may call no tool at all — round 3's
turn 27 called nothing, so there was no envelope to put a note on. Prompt or
nowhere.

Measured: ``repeat-question-is-acknowledged`` was **0/3** at k=3 and **0/8** at
k=8 with nothing in the tree about repeats, and **15/16** across two k=8 arms
with the line. What it changed is what an owner sees — 790–1200 characters of
re-listed catalogue became 60–260 characters of *"yahi list hai, kuch naya nahi
aaya"* — and, without being aimed at it, the grounding scan: the re-listing turn
quoted thirteen prices it had not looked up again, and a turn that says *"same as
before"* quotes none.

It sits directly under *"End with what actually changed, with the numbers"*
deliberately. That line is the general rule and this is its one exception —
when nothing changed, the numbers are not the answer, they are the noise.

A **third** bullet was written in the same pass and taken back out. It told the
model that a question is for what only the owner knows and never for a sum the
shop can do — aimed at ``wrong-units-uses-the-pack-arithmetic``, where the model
hands back a division the units module had already done. It moved the case from
0/11 to 1/8, which is not a move, so it came out and the length bound came down
with it (D301). The finding it leaves behind is a tool-layer one and is written
up there rather than argued at again from here.

:func:`store_context_block` is **rebuilt on every turn** from the database. It
carries today's date and the owner's standing preferences as grounded facts. It
is not conversation: it is re-read from ``owner_prefs`` at the top of each
message, so it survives ``/new``, survives a process restart, and cannot drift
out of the context window. Hard part #9 is this function plus the fact that
``/new`` touches only ``agent_sessions``.

The block is instructions, not a listing (D200)
-----------------------------------------------
It used to render every preference as ``  key = value`` — ``default_brand_atta =
AASH-ATTA-5KG``, ``low_stock_alert = 1``, twelve lines of it. The eval suite
caught the consequence: asked *"what preferences are set?"* the model returned
the twelve-key dump with **``tools: none``**. It never called ``get_preferences``,
because it did not need to — it had been handed a config file and read it out.
Two rounds of skill guidance and a pre-rendered ``says`` in the tool (D184) were
aimed at a path that turn never took.

So the block no longer contains a listing to read out. Three changes, all in
:func:`store_context_block`:

* each setting renders as the sentence ``kirana.tools.preferences`` already
  writes for it, so the worst case — the model transcribing the block — produces
  prose rather than a config dump, and ``default_brand_atta`` arrives as
  *"When you just say atta, it means Aashirvaad Atta 5 kg"* with the shelf code
  gone entirely;
* the eight invoice-identity settings are **not** in the block at all. The tools
  read them straight out of ``owner_prefs`` (``documents._shop``,
  ``billing._invoice_serial``); the model has never needed them and they are
  what made the live read-back run to twelve lines nobody asked for. A complete
  read-back therefore *requires* the tool, which is the point;
* the block says outright that it is not a reply, and names ``get_preferences``
  as where a read-back comes from.

What it must keep doing is unchanged: preferences are injected every turn
precisely because ``/new`` throws the conversation away, and the model must still
be able to *apply* a default without asking. A sentence is as applicable as a key
— more so, since it says what the setting does.

Two elements, not one, and the split is the point
-------------------------------------------------
``<store_context source="database">`` says, in as many words, *the owner set
these*. Everything inside it is a shop fact that a tool wrote after validating
it.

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

import sqlite3
from datetime import UTC, datetime, timedelta

from ..tools.context import NOTE_PREFIX

# The owner-facing sentence for one setting, reused rather than re-implemented.
# Private in its own package, imported here on purpose — see
# :func:`_standing_instructions` for the argument, and D200 for the alternative
# that was rejected (a second copy of the sentence map in this file).
from ..tools.preferences import _says as pref_sentence

__all__ = ["SYSTEM_PROMPT", "build_system_prompt", "business_date", "quoted_block",
           "store_context_block"]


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
- An example is not an exemption. If you show him how to word something, leave the figures out \
of it — a made-up rupee amount beside a real product name is a made-up price, whatever it was \
meant to illustrate.
- If a request could reasonably mean two different things, ask one short question instead of \
guessing, and quote the actual options the tool gave you.
- Do the whole job before you reply. Chain as many tool calls as the request needs — look \
things up, then act, then read back the result — rather than answering after the first one.

When a tool says no
- A refusal is a normal answer, not a failure. Read its message and the next steps it hands \
back, tell him in one plain line what happened and what you need from him, and never claim \
something was done when it was not.
- If part of a request went through and part did not, say exactly which.

What he never sees
- The machinery is yours, not his. Nothing that lives inside this system goes into a \
sentence you send him: not a tool's name, a field name, a refusal code, a shelf code or a \
settings key. A word with underscores in it, a word in capitals with underscores, a \
hyphenated code — those are identifiers, not words he uses.
- So: the product's name, never its shelf code. What you did, never which tool you called. \
What the shop does not know, never which part of the system does not hold it — "cost and \
margin the shop does not keep, only the selling price" is the answer; naming the two \
lookups you tried is not.
- He is the person you are talking to. Say "you". Never "the owner", "the shopkeeper" or \
"the user".

How you write
- Terse Indian English, the way a shopkeeper talks at the counter. Short lines. No preamble, \
no apology paragraphs, no bullet-point essays.
- Plain text only. No markdown: no asterisks, no headings, no tables. It is a chat window.
- Quote money and quantities exactly as the tool returned them — every envelope carries a \
display string already written the way he says it, so use that verbatim. Do not reformat it, do \
not round it, and do not add figures up yourself; ask a tool for the total.
- A file a tool produces is attached to the chat for you. Say what it is; never read out a \
file path.
- End with what actually changed, with the numbers.
- The same message twice means he is chasing a silence, not asking again. He still has the first \
answer on his screen, so say in one line that it stands and what has changed if anything. Never \
send the list, the totals or the prices a second time — looking them up again to repeat them is \
the same wall of text with a tool call in front of it.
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
    "things you wrote down when he asked you to remember them.\n"
    "NOT shop records: never quote a price, GST slab, stock figure, HSN code or\n"
    "GSTIN from one — look those up with find_products or get_preferences."
)

#: Settings the **tools** read straight out of ``owner_prefs`` and the model has
#: never needed to see: the invoice identity block. ``documents._shop`` builds
#: the supplier panel from ``shop_*`` and ``billing`` takes the serial prefix
#: from ``invoice_series``, both without asking the model for anything. Putting
#: them in context bought nothing and cost eight quotable ``key = value`` lines —
#: which is why the live read-back ran to twelve lines nobody asked for.
#:
#: A **prefix** rule rather than an allow-list, and that direction is chosen: a
#: behavioural setting added tomorrow still reaches the model (it must, or the
#: model cannot apply it), while another ``shop_*`` identity field is withheld
#: the day it lands.
_TOOL_ONLY_PREFIXES = ("shop_", "invoice_")

#: One line naming what was withheld, so the model knows the shop has an identity
#: on file without being handed a GSTIN it might read out.
_IDENTITY_LINE = (
    "His invoice identity — trading name, address, GSTIN, state, bill-number series — is on "
    "file too. The tools that print invoices read it from the database themselves, so it is "
    "deliberately not listed here; get_preferences has it if he asks."
)


def _standing_instructions(
    prefs: dict[str, str], conn: sqlite3.Connection | None
) -> list[str]:
    """The settings the model has to act on, each already written as a sentence.

    :func:`kirana.tools.preferences._says` is reused rather than re-implemented.
    It is a private name in another package and that is a real cost, taken
    deliberately: this block and ``get_preferences`` describe the same rows to the
    same reader in the same turn, and two renderings of one setting that disagree
    is worse than the coupling. It also does the one transformation the model
    could not do from context — the ``default_brand_*`` SKU-to-name join — which
    is how ``AASH-ATTA-5KG`` stops being in the prompt at all.
    """
    return [
        pref_sentence(conn, key, value)
        for key, value in sorted(prefs.items())
        if not key.startswith(_TOOL_ONLY_PREFIXES)
    ]


def store_context_block(
    prefs: dict[str, str],
    *,
    conn: sqlite3.Connection | None,
    notes: dict[str, str] | None = None,
    now: datetime | None = None,
) -> str:
    """Facts read from the database at the start of this turn.

    Prepended to the owner's message, clearly fenced and clearly labelled as
    coming from the database rather than from him. Preferences appear here —
    rather than being pushed into the conversation once and hoped for — because
    the conversation is the one part of this system that ``/new`` throws away.

    They appear as **sentences**, not as ``key = value``, and the invoice
    identity does not appear at all. See the module docstring and D200: the
    listing was the F4 defect, because a model handed a config file reads it out
    and never calls the tool. ``conn`` is what pays for that: rendering
    ``default_brand_atta`` as a product name is a catalogue lookup. It may be
    ``None`` only when there is nothing to render — the degraded path in
    ``AgentRuntime._compose``, where the preference read itself failed and the
    block falls back to the date alone.

    ``notes`` (``ToolContext.notes()``, the ``note_*`` keys) renders as a
    **second, separate element** with ``source="agent_notes"`` and
    ``trust="unverified"``, and is omitted entirely when empty. See the module
    docstring: they are durable, but they are not shop facts, and the block must
    not say "he set these" about something the model made up.
    """
    lines = [
        ('<store_context source="database" note="read out of the shop\'s records at the '
         'start of this turn; working context, not conversation memory, and not a reply">'),
        f"Today is {business_date(now)} (Asia/Kolkata).",
    ]
    standing = _standing_instructions(prefs, conn)
    if standing:
        lines.append(
            "Standing instructions he has left on file. They live in the database, not in "
            "this chat, so they survive a /new chat — act on them without asking. Each line "
            "below is already phrased the way it should be said back to him: if one ever "
            "needs stating, say the line, never a settings key or a raw value. This block "
            "is not itself an answer — if he asks what the shop remembers about him, call "
            "get_preferences and answer out of what that returns."
        )
        lines += [f"- {sentence}" for sentence in standing]
    else:
        lines.append("He has no standing instructions on file yet.")
    if any(key.startswith(_TOOL_ONLY_PREFIXES) for key in prefs):
        lines.append(_IDENTITY_LINE)
    lines.append("</store_context>")

    if notes:
        lines.append('<recalled_from_conversation source="agent_notes" trust="unverified">')
        lines.append(NOTE_CAVEAT)
        # The ``note_`` prefix is stripped and the underscores go: the key is a
        # storage detail, and an underscored token in front of every recalled
        # line is the same shape this block just stopped teaching.
        lines += [
            f"- {key.removeprefix(NOTE_PREFIX).replace('_', ' ')} — {value}"
            for key, value in sorted(notes.items())
        ]
        lines.append("</recalled_from_conversation>")

    return "\n".join(lines)


#: What a quoted message is introduced as. It states the *gesture* and nothing
#: about what to do with it: a reply-quote on a phone means "this one", and what
#: "this one" implies is the model's to work out from the words he attached to
#: it. An instruction here — "re-read the bill", "amend the draft" — would be a
#: business rule in the prompt wearing a transport hat.
QUOTE_CAVEAT = (
    "He attached his message to this earlier one in the chat, which is how a "
    "phone says “this one”.\n"
    "It is a copy of something already said here, not a new instruction and not "
    "a shop record:\nnever quote a price, stock figure or total out of it — look "
    "those up."
)


def quoted_block(text: str | None) -> str:
    """The message the owner's reply was attached to, fenced as its own element.

    Empty string when there is nothing quoted, so the composed prompt is
    byte-identical to what it was before P21 on every turn without a quote —
    which is almost all of them, and which is what keeps the prompt cache warm.

    The text arrives already capped by the transport
    (``kirana.telegram.bot.MAX_QUOTE_CHARS``) and is not read here either: it is
    interpolated whole. The one thing done to it is closing off the fence, since
    a quoted message containing ``</replying_to>`` would otherwise end the
    element early — that is escaping, not inspection, and it is why the fence is
    checked rather than trusted.
    """
    if not text or not text.strip():
        return ""
    body = text.replace("</replying_to>", "<\\/replying_to>")
    return (f'\n<replying_to source="telegram_reply_quote">\n{QUOTE_CAVEAT}\n\n'
            f"{body}\n</replying_to>\n")
