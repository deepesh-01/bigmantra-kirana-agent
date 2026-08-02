"""Telegram long-polling transport.

**The only text this module inspects is Telegram command syntax.** ``/start``,
``/new`` and ``/help`` are matched by python-telegram-bot's own
``CommandHandler``, and each does a transport-level thing — greet, clear the
conversation, explain itself. Every other message, without exception and without
being looked at, is handed to :meth:`AgentRuntime.run_turn`. There is no keyword
match, no regex over the body, no classifier and no dispatch table deciding which
capability a message wants. The model decides, because it is the only thing here
that can.

Grep this file for ``if`` over message content and you will find the allow-list
check and nothing else.

What the transport genuinely owns
---------------------------------
* **Who is allowed to talk.** Rejected before a model call, not after one.
* **Which delivery of an update is real.** The claim happens in the runtime, but
  the identity — ``tg:<chat_id>:<update_id>`` — is minted here, because
  ``update_id`` is a transport fact.
* **Making a slow turn legible.** Typing indicator, and a progress note that
  names the current step and is edited in place rather than re-posted.
* **Quoting, or not quoting, the message being answered.** Bookkeeping over
  message *ids*, never over message *text*.
* **Getting bytes out.** 4096-character splitting, and PDFs and decks as
  documents with a caption built from strings the tool layer already formatted.

Two of the things here are experiments and ship switched off — inline choice
buttons and the pinned running draft. Both are described where they are defined
and in ``docs/DECISIONS.md`` D131 and D133.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import secrets
import time
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..agent.artifacts import caption
from ..agent.choices import MAX_CHOICES
from ..agent.config import TelegramConfig
from ..agent.runtime import AgentRuntime, TurnResult
from ..agent.turnlog import NULL_RECORDER, NullTurnRecorder
from ..units import pluralise_pack
from .format import chunk

__all__ = ["ALLOWED_UPDATES", "BOT_COMMANDS", "KiranaBot", "build_application"]

log = logging.getLogger(__name__)


WELCOME = (
    "Kirana counter, ready.\n\n"
    "Just talk normally — “50 packets Maggi came in, cost ₹12, MRP ₹14”, "
    "“bill: 2kg sugar, 4 Maggi, UPI”, “how much sugar left?”, "
    "“Ramesh paid ₹300”, “today's sales”, “send that bill as PDF”.\n\n"
    "/new starts a fresh conversation. Your stock, khata, bills and standing "
    "preferences are not touched by it."
)

#: The reset notice, and the **only** message in this bot that is not plain text.
#:
#: The UX review reported twice that ``/new`` has no visual boundary: the notice
#: was an ordinary bubble sitting directly under the previous conversation's
#: PDF, and nothing on screen said that everything above it was gone. This is the
#: §6 recording's own moment — set a preference, ``/new``, show it survived — so
#: the boundary has to be legible at a glance on a phone, not read.
#:
#: What Telegram actually offers, and what was rejected:
#:
#: * Its own unread-messages divider is a full-width rule with centred text and
#:   is exactly right. Bots cannot emit one.
#: * **Pinning** the notice would put a bar across the top of the chat — and
#:   hijack the chat-list preview, add a service message, and survive the next
#:   ``/new``. The running-draft pin was measured and rejected on those grounds
#:   (D172); the same costs apply here.
#: * A **full-width rule of box characters** wraps into a broken second line as
#:   soon as the bubble is narrower than the rule, and the bubble's width is set
#:   by the longest line in it, which is prose. So the rule is *short and
#:   labelled* — ``─── NEW CHAT ───`` reads as a divider at any width, because it
#:   is a heading with a rule on it rather than a rule that must span something.
#: * **HTML** gives the two decorations Telegram renders natively: bold, and a
#:   blockquote's coloured vertical bar down the left. Every other bubble in this
#:   chat is plain text (see :mod:`kirana.telegram.format`), so a bold heading
#:   over a quoted block is *categorically* unlike anything around it.
#:
#: Using ``parse_mode`` here does not reopen what ``format.plain`` exists to
#: prevent. That rule is about **model-authored** text, where a stray ``_`` in a
#: SKU code becomes an unsendable message. This string is a module constant with
#: no interpolation: it is either always valid or never, and a test asserts the
#: tags are the two that are used and that they balance. ``new()`` still falls
#: back to :data:`NEW_CHAT` if Telegram refuses the formatted send, because
#: silence at this moment is the one outcome worse than a plain bubble.
NEW_CHAT_HTML = (
    "<b>─── NEW CHAT ───</b>\n"
    "<blockquote>Everything above this line belongs to a conversation I have "
    "forgotten.\n\nYour stock, khata, bills and standing preferences are all "
    "still there — those live in the shop's books, not in the conversation."
    "</blockquote>"
)

#: The same words with the decoration taken off, for the fallback path. Kept as
#: its own constant rather than derived by stripping tags, because a regex over
#: the formatted string is one more thing that can go wrong on the path whose
#: entire job is to work when the other one did not.
NEW_CHAT = (
    "─── NEW CHAT ───\n"
    "Everything above this line belongs to a conversation I have forgotten.\n\n"
    "Your stock, khata, bills and standing preferences are all still there — "
    "those live in the shop's books, not in the conversation."
)

NOT_OWNER = "This bot is not open to you."

#: The two commands registered with BotFather, and **only** these two. Both are
#: transport-level: one clears the conversation, one prints static text, and
#: neither reaches the model. A ``/bill`` or a ``/stock`` in this tuple would be
#: an intent router with Telegram's own autocomplete drawn on it — the brief
#: calls that an automatic fail, and a test asserts the tuple stays this size.
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("new", "Start a fresh conversation — your books are untouched"),
    ("help", "What this bot is and how to talk to it"),
)

#: The update kinds the poller subscribes to. ``callback_query`` is here so a
#: tapped choice button is delivered; it costs nothing when the feature is off,
#: because with no buttons sent there are no callback queries to receive.
ALLOWED_UPDATES = ("message", "edited_message", "callback_query")


# ---------------------------------------------------------------------------
# the progress note
# ---------------------------------------------------------------------------

#: What the owner is told the bot is doing, keyed by the tool it is doing it
#: with. **This map decides nothing.** It is read after the model has already
#: chosen a tool and the tool is already running; changing a phrase changes a
#: word on screen and nothing else, and deleting the whole map leaves every turn
#: behaving identically with :data:`GENERIC_STEP` on the note. It is presentation
#: for work already under way, which is why a lookup on a tool name is not the
#: routing the brief forbids: routing is *choosing* the tool, and that choice
#: happened inside the model several hundred milliseconds ago.
#:
#: A tool that is not in here is not a bug and needs no entry.
STEP_PHRASES: dict[str, str] = {
    "find_products": "Looking that up in the catalogue…",
    "list_catalogue": "Reading the catalogue…",
    "get_stock_ledger": "Checking the stock ledger…",
    "get_low_stock": "Checking what is running low…",
    "receive_stock": "Booking the stock in…",
    "add_product": "Adding it to the catalogue…",
    "adjust_stock": "Adjusting stock…",
    "open_bill": "Starting a bill…",
    "get_draft_bill": "Reading the draft bill…",
    "add_bill_lines": "Putting it on the bill…",
    "remove_bill_lines": "Taking it off the bill…",
    "discard_draft": "Throwing the draft away…",
    "finalize_bill": "Cutting the bill…",
    "void_bill": "Voiding the invoice…",
    "create_invoice_pdf": "Making the invoice PDF…",
    "create_analysis_deck": "Building the deck…",
    "list_artifacts": "Finding the file…",
    "find_customers": "Looking up the khata page…",
    "create_customer": "Opening a khata page…",
    "record_khata_charge": "Writing it on the khata…",
    "record_khata_payment": "Recording the payment…",
    "get_khata_statement": "Reading the khata…",
    "get_preferences": "Checking your standing preferences…",
    "set_preference": "Saving that preference…",
    "get_sales_summary": "Adding up the day…",
    "get_gst_summary": "Working out the tax summary…",
    "close_day": "Closing the day…",
    "read_skill": "Checking how this is done…",
}

#: The note for a tool with no phrase, and the note before any tool has been
#: called at all. The honest fallback if the map above were ever judged to be
#: over the line: delete the map, keep this.
GENERIC_STEP = "Working on it…"

#: Three different things put a tap here — this process restarted, the token
#: aged out of the bounded registry, or `/new` threw the conversation away — and
#: the owner cannot tell them apart, so the sentence must be true of all three.
#: It used to say *"from before I was restarted"*, which was false in two cases
#: out of three and, worse, false in the one the owner causes himself.
STALE_BUTTON = (
    "I do not have that button any more — it belongs to a conversation I have "
    "since forgotten. Just type it and I will pick it up."
)

#: The second tap on a keyboard that is on its way out. Delivered as Telegram's
#: own toast rather than as a message: it is feedback about a tap, not a turn.
ALREADY_TAPPED = "You already picked that one."

#: What marks a tapped choice in the transcript, and it **names the speaker**.
#:
#: It was ``"→ "``. Mechanically that worked — the tap landed in the transcript,
#: in the message that asked the question, and the keyboard went with it — but
#: the appended line sits inside the bot's own grey bubble, in the bot's
#: typeface, above the bot's timestamp. A reviewer scrolling the chat reads a bot
#: that asked a question and then answered itself, which is the opposite of what
#: the echo exists for: a shop's chat is its audit trail, and a line that does
#: not say who chose is not an audit trail.
#:
#: **Plain text, deliberately, and the alternative was real.** Telegram renders
#: ``<blockquote>`` as a coloured bar down the left, which would make the echo
#: categorically unlike the prose above it — the same trick the ``/new`` notice
#: uses. The cost is not the tags. It is that the edit re-sends *the whole
#: message*, model-authored prose included, and switching a parse mode on for
#: that string is precisely what :mod:`kirana.telegram.format` exists to prevent:
#: a stray ``&`` or ``<`` in a reply becomes an unsendable message. ``html.escape``
#: would make it safe, and it would have to be correct on both the label and the
#: prose, on a path that runs *after* the reply already looked right — and it
#: buys a coloured bar. The words do the attribution instead.
CHOSEN_PREFIX = "You chose: "

#: How much of a quoted message the transport carries into the turn (P21).
#:
#: A cap and nothing else — the first N characters, taken without being read.
#: 600 is about eight lines of a bill on a phone, which is the whole of the
#: gesture this exists for: the owner points at a draft and says "make it 6".
#: A quote can be a 2,809-character catalogue dump, and an uncapped one would put
#: the model's own longest output back into its context every time he replied to
#: it.
MAX_QUOTE_CHARS = 600

#: Every send of the turn's reply failed. The runtime believes it spoke, because
#: it hands text to a sink and the sink is what failed, so the correction has to
#: come from here — the only place that knows a message did not leave.
NOTHING_DELIVERED = (
    "I had an answer for that but Telegram would not take it. Nothing further will run "
    "from that message — ask me to read the current state back."
)

#: A long reply is split into 4096-character pieces and one of them was lost.
PART_UNDELIVERED = (
    "Part of that reply did not get through. Ask me to read it back rather than going "
    "on what you can see."
)


def _step_phrase(tool_name: str) -> str:
    """Presentation for a tool call that is already happening."""
    return STEP_PHRASES.get(tool_name.removeprefix("mcp__kirana__"), GENERIC_STEP)


def _quoted_text(quoted: Any) -> str | None:
    """The text of the message the owner attached his reply to, capped.

    ``Message.text or Message.caption`` — the same two fields the handler already
    reads off the owner's own message, for the same reason: a photo's words are
    in ``caption`` and a text message's are in ``text``. Nothing here inspects
    either one. The only operation performed on the string is ``[:N]``, which is
    a length cap and not a reading of it.

    ``None`` for anything that is not a message with words in it — a sticker, a
    service message, a message python-telegram-bot handed back without a body.
    """
    if quoted is None:
        return None
    body = getattr(quoted, "text", None) or getattr(quoted, "caption", None) or ""
    body = body.strip()
    return body[:MAX_QUOTE_CHARS] if body else None


def _queue_ms(sent_at: Any) -> int | None:
    """How long the owner's message sat between Telegram and this handler.

    ``Message.date`` is Telegram's own timestamp, at **second** resolution, so
    this number is coarse and can even come out slightly negative on a clock
    that is a little ahead. It is recorded anyway, and clamped at zero, because
    it is the only field that separates "the bot was slow" from "the poll was
    slow" — and mistaking the second for the first is precisely what happened
    twice in the last UX round. ``None`` for a tapped button: a callback query
    has no date of its own.
    """
    if not isinstance(sent_at, datetime):
        return None
    try:
        when = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC)
        return max(0, int((datetime.now(UTC) - when).total_seconds() * 1000))
    except (TypeError, ValueError, OverflowError):  # pragma: no cover - a hostile date
        return None


# ---------------------------------------------------------------------------
# transport bookkeeping
# ---------------------------------------------------------------------------


class _ChatTraffic:
    """Which inbound message is the newest one in a chat. Ids only, never text.

    The reply-quote exists to disambiguate, and it only disambiguates when there
    is something to disambiguate. In a one-at-a-time conversation — which is
    almost every conversation at a counter — every reply quoting the message
    directly above it doubles the height of the chat and tells the owner nothing
    he did not already know.

    So the quote is attached when, *at the moment the reply is sent*, the message
    being answered is no longer the newest one the owner has sent. Evaluated
    late on purpose: a second message can arrive while the first turn is still
    running, and it is exactly that case the quote is for.
    """

    def __init__(self) -> None:
        self.newest_inbound_id: int | None = None
        #: The pinned running-draft message, when that experiment is switched on.
        self.pinned_message_id: int | None = None
        self.pinned_bill_id: str | None = None

    def note_inbound(self, message_id: int | None) -> None:
        if message_id is not None:
            self.newest_inbound_id = message_id

    def should_quote(self, message_id: int | None) -> bool:
        if message_id is None:
            return False
        return self.newest_inbound_id != message_id


class _ChoiceEntry:
    """One minted token: what it says, whose chat it belongs to, who spent it."""

    __slots__ = ("chat_id", "index", "message_id", "message_text", "sentence",
                 "turn_key", "used_by")

    def __init__(self, sentence: str, chat_id: int, message_id: int | None = None,
                 message_text: str | None = None, turn_key: str | None = None,
                 index: int | None = None) -> None:
        self.sentence = sentence
        self.chat_id = chat_id
        #: The turn that offered this button, and its position in the keyboard.
        #: Recorded so the turn log can join offered-to-tapped across two turns
        #: without carrying either label. It is the only way to count "how often
        #: does the owner actually reach for a button" from a file of records —
        #: a tap is its own Telegram update and its own turn, several minutes
        #: after the turn that offered the choice.
        self.turn_key = turn_key
        self.index = index
        #: The reply the keyboard was drawn onto, and its text. Held so a tap
        #: can be written into the transcript by editing that message rather
        #: than by adding a bubble — see :meth:`KiranaBot._echo_choice`.
        self.message_id = message_id
        self.message_text = message_text
        #: The ``update_id`` of the callback query that claimed this token, or
        #: ``None``. An id rather than a boolean, which is the whole trick — see
        #: :meth:`_ChoiceRegistry.claim`.
        self.used_by: int | None = None


class _Claim:
    """The answer to "may this tap run?", and why not when it may not."""

    __slots__ = ("entry", "fresh", "reason", "sentence")

    def __init__(self, sentence: str | None, reason: str,
                 entry: _ChoiceEntry | None = None, fresh: bool = False) -> None:
        self.sentence = sentence
        self.reason = reason
        self.entry = entry
        #: Whether this delivery is the one that *spent* the token, as opposed
        #: to Telegram re-delivering the update that already did. Both are
        #: allowed through — the runtime's claim table is what recognises a
        #: redelivery — but anything with a side effect outside that table, the
        #: transcript echo above all, must happen once.
        self.fresh = fresh

    def __bool__(self) -> bool:
        return self.sentence is not None


class _ChoiceRegistry:
    """Opaque ids for the sentences behind inline buttons.

    Telegram allows 64 bytes of ``callback_data``, which is not a sentence, so
    the button carries a token and the token resolves here. Deliberately **not**
    persisted: a button is a piece of chat UI, and a process that has restarted
    is entitled to have forgotten which keyboard it drew. A tap on a stale
    button says so in one line and asks the owner to type it, which is a worse
    outcome than a database table and a much smaller one than a transport that
    can resurrect a choice whose context is gone.

    Three things it does that a plain ``dict`` did not, each of which was a real
    observed failure:

    **Single tap is enforced here, not on the network.** It used to rest on
    ``edit_message_reply_markup(None)`` — a round trip, wrapped in
    ``suppress(TelegramError)``, racing the owner's thumb. Two taps are two
    updates with two different ``update_id`` values, so both claimed cleanly and
    both ran a full turn. The claim below is local, synchronous and happens
    before anything else can.

    **A redelivery is still not a second tap.** The token is *not* popped on
    use; it records the ``update_id`` that spent it. The same update arriving
    again re-claims successfully and reaches the runtime's persisted claim
    table, which is the one thing entitled to say "already answered". A
    *different* update is refused. Popping would have turned Telegram's own
    retry into "that button expired", which is a lie about why nothing happened.

    **A token resolves in the chat that minted it and nowhere else.** One
    registry serves the process; the owner's phone and a group both go through
    it. Without the check, a token minted in one chat answered a question in
    another.
    """

    def __init__(self, capacity: int = 512) -> None:
        self._entries: OrderedDict[str, _ChoiceEntry] = OrderedDict()
        self._capacity = capacity

    def add(self, sentence: str, *, chat_id: int, message_id: int | None = None,
            message_text: str | None = None, turn_key: str | None = None,
            index: int | None = None) -> str:
        token = secrets.token_urlsafe(9)
        self._entries[token] = _ChoiceEntry(sentence, int(chat_id), message_id,
                                            message_text, turn_key, index)
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)
        return token

    def claim(self, token: str | None, *, chat_id: int, update_id: int) -> _Claim:
        """Spend a token for one callback update. See the class docstring."""
        entry = self._entries.get(token) if token else None
        if entry is None or entry.chat_id != int(chat_id):
            # A token this process never minted, one that has aged out, one from
            # a conversation `/new` ended — and one minted in a different chat,
            # which from here is indistinguishable from not existing and should
            # stay that way.
            return _Claim(None, "unknown")
        if entry.used_by is not None and entry.used_by != int(update_id):
            # The entry travels with the refusal. It carries no sentence — the
            # refusal is still a refusal, and ``__bool__`` still reads ``False``
            # — but it is what lets the record say *which* button was tapped
            # twice. Without it a double tap wrote `{"from_turn": null,
            # "index": null}`, which cannot be joined back to the turn that
            # offered the keyboard, so offered-versus-tapped could not be
            # reconciled for exactly the case worth reconciling.
            return _Claim(None, "already_used", entry)
        fresh = entry.used_by is None
        entry.used_by = int(update_id)
        return _Claim(entry.sentence, "ok", entry, fresh=fresh)

    def forget_chat(self, chat_id: int) -> list[int]:
        """Drop every token minted for one chat. Called by ``/new``.

        A button is part of the conversation it was drawn into. Leaving the
        tokens alive across `/new` meant a tap on a keyboard three messages up
        ran a full turn that injected a product name as the *first* message of a
        conversation with no context for it — which is exactly what the audit
        watched happen.

        Returns the **message ids** those tokens were drawn on, oldest first and
        without duplicates, because forgetting a token does not un-draw a button.
        Telegram's rendering is not in this process: after ``/new`` the third
        live run had a live-looking keyboard sitting directly above a rule
        reading *"everything above this line belongs to a conversation I have
        forgotten"*. Ids only, and nothing is done with them here — the transport
        edits them away, because that is a network call and this class does none.
        """
        chat_id = int(chat_id)
        drawn_on: list[int] = []
        for token in [t for t, e in self._entries.items() if e.chat_id == chat_id]:
            message_id = self._entries[token].message_id
            if message_id is not None and message_id not in drawn_on:
                drawn_on.append(message_id)
            del self._entries[token]
        return drawn_on


class TelegramSink:
    """Pushes assistant text to the chat, and keeps two facts the handler needs.

    ``last_message_id`` is the message a choice keyboard would be attached to —
    the reply that already contains the question in prose. ``tools`` is the
    step trace, forwarded to the progress note.

    It also counts what actually left the process. The loop records a chunk in
    ``TurnOutcome.texts`` *before* handing it here, so a send that fails leaves
    the runtime believing it spoke and suppressing its own fallback. That was
    survivable when a turn was several messages; under the buffering that
    releases a turn as one send, a single failure is total silence. The runtime
    cannot see it — the sink is the thing that failed — so the count is kept
    here and read by :meth:`KiranaBot._turn`.
    """

    def __init__(self, bot: Any, chat_id: int, message_id: int | None = None,
                 traffic: _ChatTraffic | None = None,
                 activity: _Activity | None = None,
                 recorder: NullTurnRecorder = NULL_RECORDER) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._message_id = message_id
        self._traffic = traffic
        self._activity = activity
        #: The turn record. Told at the moment a send *returns*, which is the
        #: earliest instant the owner's phone could have shown anything — as
        #: opposed to the moment this process decided to speak, which is what a
        #: log written one layer up would have measured.
        self._recorder = recorder
        self._quoted = False
        self.tools: list[str] = []
        self.last_message_id: int | None = None
        #: The text of that message. Kept so a tapped button can be written
        #: into the transcript by editing the question it answers.
        self.last_text: str | None = None
        #: Pieces handed to Telegram, and pieces Telegram took.
        self.attempted = 0
        self.delivered = 0

    def _reply_to(self) -> int | None:
        """Whether this piece quotes the owner's message. See :class:`_ChatTraffic`."""
        if self._quoted or self._message_id is None or self._traffic is None:
            return None
        if not self._traffic.should_quote(self._message_id):
            return None
        return self._message_id

    @property
    def lost(self) -> int:
        """Pieces the owner will never see."""
        return self.attempted - self.delivered

    async def on_text(self, text: str) -> None:
        for piece in chunk(text):
            reply_to = self._reply_to()
            self.attempted += 1
            try:
                sent = await self._bot.send_message(
                    chat_id=self._chat_id, text=piece,
                    reply_to_message_id=reply_to,
                    allow_sending_without_reply=True,
                )
            except TelegramError as exc:
                log.exception("chat %s: could not send a reply chunk", self._chat_id)
                self._recorder.note_sent(ok=False)
                self._recorder.note_telegram_error(exc, where="reply")
                continue
            self.delivered += 1
            if self._activity is not None:
                # The note must not appear under an answer that has landed.
                self._activity.note_spoke()
            self.last_message_id = getattr(sent, "message_id", None)
            self.last_text = piece
            self._recorder.note_sent(ok=True, quoted=reply_to is not None,
                                     message_id=self.last_message_id)
            if reply_to is not None:
                self._quoted = True  # only the first piece quotes the owner

    async def on_tool(self, tool_name: str) -> None:
        self.tools.append(tool_name)
        if self._activity is not None:
            self._activity.note_tool(tool_name)


class _Activity:
    """Typing indicator, plus a progress note that says what is happening.

    Telegram clears "typing…" after about five seconds, so it has to be re-sent;
    the live run had it continuously visible on every turn and that must not
    regress, which is why the send cadence below is unchanged even though the
    loop now ticks faster.

    The note itself is one message, posted once the turn passes
    ``progress_after_s``, **edited** as the model moves from one tool to the
    next, and **deleted when the turn ends**. Posting a fresh note per step was
    the alternative and it is worse: three "still working" bubbles in a row is
    the shape of a bot in trouble.

    That deletion was missing in the first version and it was the most visible
    regression of the second live run: about half of all turns crossed the
    threshold, so *"Booking the stock in…"* and *"Cutting the bill…"* were left
    sitting permanently above the answer, and a double-send produced four
    bubbles for one question with two of them corpses. A progress note is a
    statement about *now*; the moment it stops being true it is litter.

    **The clock is read, not counted, and that was the third run's blocker.**
    :meth:`_run` used to do ``elapsed += tick`` once per iteration, which is only
    the truth if nothing in the iteration takes any time — and every iteration
    awaits a ``send_chat_action``, some of them await the note's own send, and
    the note is what the number is for. Measured drift at the 5 s default was
    **+1.64 s**, so the note landed at a p50 of 6.64 s and, on nine of the
    twenty-one turns it appeared, was on screen for under two seconds before the
    reply pushed it aside. A bubble that pings, pulls the eye and is gone is
    worse than no bubble. :data:`time.monotonic` is the fix and it is the whole
    fix; the threshold that goes with it is argued in
    :attr:`~kirana.agent.config.TelegramConfig.progress_after_s`.
    """

    #: How often the loop wakes. Small enough that a step change shows up
    #: promptly, and decoupled from how often a typing action is actually sent.
    TICK_S = 0.5

    def __init__(self, bot: Any, chat_id: int, config: TelegramConfig,
                 recorder: NullTurnRecorder = NULL_RECORDER) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._config = config
        self._recorder = recorder
        self._task: asyncio.Task | None = None
        self._phrase = GENERIC_STEP
        self._shown: str | None = None
        self._note_id: int | None = None
        #: How many distinct phrases the note showed, and whether taking it down
        #: worked. Both are recorded because the second live run's most visible
        #: regression was a note left standing above the answer — a defect that
        #: is invisible in any log of what the *model* did.
        self._steps = 0
        self._appeared = False
        self._deleted = False
        #: When the note first reached the screen, and when it left it. The
        #: subtraction of the two is what the third UX round reconstructed by
        #: hand for twenty-one turns to find out whether the note helped.
        self._shown_at: float | None = None
        self._gone_at: float | None = None
        #: Whether the turn has already put a real message on the owner's phone.
        self._spoke = False

    def note_tool(self, tool_name: str) -> None:
        """Record the step. Synchronous, so it never adds latency to the turn."""
        self._phrase = _step_phrase(tool_name)

    def note_spoke(self) -> None:
        """The turn has said something. Nothing more may be promised after that.

        Text is buffered and released as one send just before this context
        manager exits, and a turn can go on working after its last sentence — a
        tool call after the answer is ordinary. So the ticker can cross the
        threshold with the reply *already on screen*, and what the owner then
        sees is his answer, "Cutting the bill…" underneath it, and that
        disappearing again a moment later. A progress note is a statement about
        now; once the turn has spoken there is nothing left to promise.

        A note that is already up is left alone rather than pulled early — it is
        deleted on exit like any other, and yanking it mid-turn would be a
        second edit for no gain.
        """
        self._spoke = True

    async def _show(self) -> None:
        if self._spoke and self._note_id is None:
            return
        if self._phrase == self._shown:
            return
        phrase = self._phrase
        try:
            if self._note_id is None:
                sent = await self._bot.send_message(self._chat_id, phrase)
                self._note_id = getattr(sent, "message_id", None)
            else:
                await self._bot.edit_message_text(
                    chat_id=self._chat_id, message_id=self._note_id, text=phrase)
        except TelegramError as exc:
            log.debug("chat %s: could not update the progress note", self._chat_id,
                      exc_info=True)
            self._recorder.note_telegram_error(exc, where="progress")
            return
        self._shown = phrase
        if not self._appeared:
            self._shown_at = time.monotonic()
            self._recorder.note_progress_shown()
        self._appeared = True
        self._steps += 1

    async def _run(self) -> None:
        started = time.monotonic()
        last_typing: float | None = None
        # Never coarser than the typing cadence: the indicator's timing is the
        # one thing in this class that was already right.
        tick = self.TICK_S
        if 0 < self._config.typing_interval_s < tick:
            tick = self._config.typing_interval_s
        while True:
            now = time.monotonic()
            if last_typing is None or now - last_typing >= self._config.typing_interval_s:
                with contextlib.suppress(TelegramError):
                    await self._bot.send_chat_action(self._chat_id, ChatAction.TYPING)
                # Stamped *after* the await, so a slow round trip delays the next
                # indicator rather than stacking them up. Telegram's own decay is
                # about five seconds and the interval is four.
                last_typing = time.monotonic()
            # Read every iteration and compared against the turn's start. The
            # counter this replaced could not see any of the awaits above it.
            if time.monotonic() - started >= self._config.progress_after_s:
                await self._show()
            await asyncio.sleep(tick)

    async def _clear(self) -> None:
        """Take the note down. Best effort — a note that outlives its turn is
        litter, but failing to delete one must not fail the turn."""
        note_id, self._note_id = self._note_id, None
        self._shown = None
        if note_id is None:
            return
        try:
            await self._bot.delete_message(chat_id=self._chat_id, message_id=note_id)
        except TelegramError as exc:
            log.debug("chat %s: could not delete the progress note", self._chat_id,
                      exc_info=True)
            self._recorder.note_telegram_error(exc, where="progress_delete")
            return
        self._gone_at = time.monotonic()
        self._deleted = True

    @property
    def visible_ms(self) -> int | None:
        """How long the note was on the owner's screen. ``None`` if it never was.

        Measured to the delete *returning*, not to the reply being sent: the note
        is still a bubble in the chat until Telegram takes it away, and a note
        the API refused to delete is still up. A note that failed to delete
        therefore has no end and reports ``None`` rather than a flattering
        number — it is counted by ``progress note left standing`` instead.
        """
        if self._shown_at is None or self._gone_at is None:
            return None
        return max(0, int((self._gone_at - self._shown_at) * 1000))

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._clear()
        self._recorder.note_progress_note(shown=self._appeared, steps=self._steps,
                                          deleted=self._deleted,
                                          visible_ms=self.visible_ms)


class KiranaBot:
    """Handlers. Holds the runtime and the allow-list, and nothing about the shop."""

    def __init__(self, runtime: AgentRuntime, config: TelegramConfig) -> None:
        self.runtime = runtime
        self.config = config
        self._traffic: dict[int, _ChatTraffic] = {}
        self._choices = _ChoiceRegistry()
        #: Background pre-warms. Held only so the event loop keeps a strong
        #: reference — a bare ``create_task`` can be garbage-collected mid-flight
        #: — and discarded on completion.
        self._background: set[asyncio.Task] = set()

    def traffic(self, chat_id: int) -> _ChatTraffic:
        existing = self._traffic.get(chat_id)
        if existing is None:
            existing = self._traffic[chat_id] = _ChatTraffic()
        return existing

    # -- authorisation -----------------------------------------------------

    async def _authorised(self, update: Update) -> tuple[bool, str | None]:
        """The Telegram *user* id, or a refusal.

        Identity is the user, not the chat. A group chat has its own id and the
        owner's preferences are his, so keying anything durable off the chat id
        would make his defaults vanish the moment he messaged from a group —
        which is exactly the bug that shows up live during a review. The chat id
        scopes the *conversation*; the user id scopes the *shop*.
        """
        user = update.effective_user
        user_id = str(user.id) if user else None
        if self.config.is_owner(user_id):
            return True, user_id
        log.warning("refused chat %s from user %s (%s)",
                    update.effective_chat.id if update.effective_chat else "?",
                    user_id, user.username if user else "?")
        if update.effective_message is not None:
            with contextlib.suppress(TelegramError):
                await update.effective_message.reply_text(NOT_OWNER)
        return False, user_id

    # -- commands (transport-level only) -----------------------------------

    async def start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, _owner = await self._authorised(update)
        if not allowed or update.effective_message is None:
            return
        await update.effective_message.reply_text(WELCOME)

    async def new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, owner_id = await self._authorised(update)
        if not allowed or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id
        await self.runtime.reset_chat(chat_id)
        # The transport's own half of "forget the conversation". A keyboard from
        # the ended conversation is part of it: `reset_chat` clears the model's
        # session, this clears the buttons that were drawn into it, and the loop
        # below takes them off the screen as well as out of the registry.
        for message_id in self._choices.forget_chat(chat_id):
            with contextlib.suppress(TelegramError):
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=message_id, reply_markup=None)
        # And so is a pinned draft. "It survives `/new`" was one of the six
        # counts the pin was rejected on, and it is the one that contradicts the
        # boundary this command is supposed to draw: a bar reading "Draft bill ·
        # 2 lines · ₹6,118.00" sitting above the reset notice says the opposite
        # of what the notice says. No-op when the pin is off, which is default.
        await self._unpin_draft(context.bot, chat_id, self.traffic(chat_id))
        if update.effective_message is not None:
            try:
                await update.effective_message.reply_text(
                    NEW_CHAT_HTML, parse_mode=ParseMode.HTML)
            except TelegramError:
                # Never leave `/new` silent. The conversation *has* been cleared
                # by this point, so an owner who saw nothing would be told
                # nothing about a reset that already happened.
                log.warning("chat %s: /new notice fell back to plain text", chat_id,
                            exc_info=True)
                with contextlib.suppress(TelegramError):
                    await update.effective_message.reply_text(NEW_CHAT)
        # Last, and in the background. `reset_chat` closed the CLI subprocess, so
        # without this the owner's next message pays a second or two to spawn a
        # new one on top of the priming a fresh session costs anyway — and the
        # §6 demo's whole point is the message straight after `/new`. Fired after
        # the notice so a slow spawn cannot delay the one thing this command
        # owes him, and detached so it cannot fail it either.
        self._prewarm(chat_id, owner_id or str(chat_id))

    def _prewarm(self, chat_id: int, owner_id: str) -> asyncio.Task | None:
        """Ask the runtime to spawn the CLI, without waiting for it.

        **The one change in this round that could make things worse**, so what it
        can and cannot do is worth being exact about. It cannot delay ``/new``:
        it is fired after the notice has been sent and nothing awaits it. It
        cannot fail ``/new``: :meth:`AgentRuntime.prewarm` swallows and logs. And
        it cannot race the owner's first message into two CLI subprocesses,
        because both paths go through ``AgentRuntime.chat`` under ``_chats_lock``
        and then through ``SdkConversation._ensure_client`` under its own lock —
        the second arrival waits for the first and takes its client.

        What it can still do is spawn a subprocess the owner never uses, if he
        types ``/new`` and then walks away. That costs one idle CLI per chat
        until the next ``/new`` or shutdown, which is what a chat that had been
        talked to would have cost anyway.
        """
        prewarm = getattr(self.runtime, "prewarm", None)
        if prewarm is None:  # pragma: no cover - a runtime double without it
            return None
        task = asyncio.create_task(prewarm(chat_id, owner_id))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # -- everything else ---------------------------------------------------

    async def message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, owner_id = await self._authorised(update)
        if not allowed:
            return

        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None or not (message.text or message.caption):
            return

        text = message.text or message.caption or ""
        # The message he attached his to, if he attached it to one. Taken the
        # same way ``text`` is taken — read off the update, capped, handed over —
        # and **not looked at**: nothing here branches on what it says, matches
        # it against anything, or decides anything from it. Whether "make it 6"
        # means the Maggi line or the butter line is the model's problem, and it
        # is a problem the model cannot solve at all if the transport keeps the
        # gesture to itself, which is what it did for three live rounds.
        quoted = getattr(message, "reply_to_message", None)
        quoted_text = _quoted_text(quoted)
        traffic = self.traffic(chat.id)
        traffic.note_inbound(message.message_id)
        await self._turn(
            context.bot, chat.id,
            owner_id=owner_id or str(chat.id),
            text=text,
            update_id=update.update_id,
            reply_to_message_id=message.message_id,
            trigger="message",
            sent_at=message.date,
            quoted_text=quoted_text,
        )

    async def on_choice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A tapped inline button. Becomes an ordinary turn, in an ordinary way.

        The whole point of this handler is that it is boring. It resolves the
        token to the sentence the owner chose and calls :meth:`_turn` with it,
        with a turn key minted from *this* update — ``tg:<chat>:<update_id>`` for
        the callback query, which is a different update from the message that
        offered the button. Everything downstream therefore behaves exactly as it
        does for a typed reply, including the one that matters: a confirmation
        token issued by the earlier turn is being redeemed in a later one, so the
        different-turn rule in ``src/kirana/tools/confirm.py`` is satisfied by
        the same mechanism and not by an exception carved out for buttons.
        """
        allowed, owner_id = await self._authorised(update)
        query = update.callback_query
        chat = update.effective_chat
        if query is None or chat is None:
            return

        # Claimed before anything is awaited, and never for a stranger. The
        # claim — not the keyboard edit below — is what makes a double tap run
        # once; see :class:`_ChoiceRegistry`.
        claim = (self._choices.claim(query.data, chat_id=chat.id,
                                     update_id=update.update_id)
                 if allowed else _Claim(None, "unknown"))
        # What Telegram's own popup says, and therefore what the owner saw even
        # on a tap that runs nothing. A tap with no toast and no message is the
        # only genuinely silent outcome here.
        toast = claim.sentence or (ALREADY_TAPPED
                                   if claim.reason == "already_used" else None)
        try:
            # Answer first: Telegram spins the button for ~15 s otherwise, and a
            # turn can outlast that.
            await query.answer(text=toast)
        except TelegramError:
            log.debug("chat %s: could not answer the callback query", chat.id,
                      exc_info=True)
            toast = None
        if not allowed:
            return
        # `choice` or `already_tapped` — the kind, never the words. See
        # `TurnRecorder.note_toast`.
        toast_kind = None if toast is None else (
            "already_tapped" if claim.reason == "already_used" else "choice")
        # Write the choice into the transcript *before* the turn runs, and take
        # the keyboard away in the same breath where possible.
        echoed = await self._echo_choice(context.bot, chat.id, claim)
        if not echoed:
            # Belt to the claim's braces: the keyboard goes away so the owner is
            # not invited to tap something that would now be refused. Best
            # effort, and nothing depends on it succeeding any more.
            with contextlib.suppress(TelegramError):
                await query.edit_message_reply_markup(reply_markup=None)
        if claim.reason == "already_used":
            # The toast said so. A chat message here would be a second bubble
            # about a tap that changed nothing.
            log.info("chat %s: second tap on a spent button, update %s",
                     chat.id, update.update_id)
            await self._dead_tap(context.bot, chat.id, update.update_id, owner_id,
                                 claim, toast=toast_kind, tell_him=False)
            return
        if not claim:
            # A tap that ran nothing is still a tap, and it is a UX defect
            # rather than a non-event: the owner reached for a button and got a
            # sentence asking him to type it instead. Recorded as its own turn
            # record so "offered versus tapped" can be counted honestly.
            await self._dead_tap(context.bot, chat.id, update.update_id, owner_id,
                                 claim, toast=toast_kind, tell_him=True)
            return

        entry = claim.entry
        await self._turn(
            context.bot, chat.id,
            owner_id=owner_id or str(chat.id),
            text=claim.sentence or "",
            update_id=update.update_id,
            reply_to_message_id=None,
            trigger="callback",
            tap=(entry.turn_key if entry else None,
                 entry.index if entry else None,
                 claim.sentence),
            toast=toast_kind,
        )

    async def _dead_tap(self, bot: Any, chat_id: int, update_id: int,
                        owner_id: str | None, claim: _Claim, *,
                        toast: str | None, tell_him: bool) -> None:
        """A tap that started no turn — stale token, or a second tap on a spent one.

        Written as a record of its own so the report's offered-versus-tapped
        line is not quietly flattering: without this, a button the owner tapped
        after ``/new`` looks in the file exactly like a button he ignored.

        **The record is emitted after the reply, not before it, and that was
        defect I1.** This used to be a synchronous ``_log_dead_tap`` that emitted
        immediately and returned, and the ``STALE_BUTTON`` send happened at the
        call site afterwards — so the record said ``sent: 0`` for a turn that put
        a full sentence on the owner's screen, and the scorecard's one headline
        number, ``turns that ended silent``, printed it as a defect. The send now
        happens here, is recorded here, and the record closes after it.
        """
        recorder = self.runtime.recorder(
            turn_key=f"tg:{chat_id}:{update_id}", chat_id=str(chat_id),
            owner_id=owner_id or str(chat_id), update_id=update_id,
            source="telegram", trigger="callback")
        entry = claim.entry
        recorder.note_tap(from_turn=entry.turn_key if entry else None,
                          index=entry.index if entry else None,
                          # The claim carries no sentence when it refused, but
                          # the entry does — so a double tap still records how
                          # long the label was, exactly as a live tap does.
                          label=claim.sentence or (entry.sentence if entry else None),
                          reason=claim.reason)
        if toast is not None:
            recorder.note_toast(toast)
        if tell_him:
            try:
                sent = await bot.send_message(chat_id, STALE_BUTTON)
            except TelegramError as exc:
                log.warning("chat %s: could not tell the owner his button is gone",
                            chat_id, exc_info=True)
                recorder.note_sent(ok=False)
                recorder.note_telegram_error(exc, where="stale_button")
            else:
                recorder.note_sent(ok=True, message_id=getattr(sent, "message_id", None))
        recorder.emit()

    async def _echo_choice(self, bot: Any, chat_id: int, claim: _Claim) -> bool:
        """Put the tapped sentence in the chat, where a typed one would have been.

        Without this the transcript is the bot talking to itself. Verbatim from
        the second live run, after a tap that followed ``/new``::

            Bot: "New chat. I have forgotten what we were talking about…"
            Bot: "Chakki Fresh Atta (loose) — ₹42.00/kg, GST nil, 60 kg in stock."

        — with no owner message between them. Worse, a tap on the oversell
        keyboard put a ₹6,118.00 line on a bill with no visible instruction from
        the owner. A shop's chat is its audit trail; a keyboard that empties it
        is worse than no keyboard, which is why this is the precondition for
        buttons shipping on at all.

        Preferred form is an **edit of the question**, appending ``You chose:
        <choice>``, because it costs no new bubble, it puts the answer against
        the question it answers, and passing no ``reply_markup`` removes the
        keyboard in the same round trip. Falls back to a message of its own when
        the offering message is not known or the edit is refused — a trace in the
        wrong shape beats no trace.

        The wording, and why it is not decoration, is on :data:`CHOSEN_PREFIX`:
        the line lands inside the bot's own bubble whatever it says, so it has to
        name the speaker in words rather than in formatting.

        Runs **once per token**, not once per delivery. A redelivered callback
        query re-claims successfully on purpose, so that the runtime's claim
        table is what recognises it — but the edit it would repeat produces
        byte-identical text, Telegram answers "message is not modified", and the
        fallback below would then post the echo a second time as a bubble. A
        redelivery must be invisible in the chat.

        Returns whether the keyboard was already removed by the edit.
        """
        if not claim.sentence or not claim.fresh:
            return False
        entry = claim.entry
        line = f"{CHOSEN_PREFIX}{claim.sentence}"
        if entry is not None and entry.message_id is not None and entry.message_text:
            try:
                await bot.edit_message_text(chat_id=chat_id,
                                            message_id=entry.message_id,
                                            text=f"{entry.message_text}\n\n{line}")
            except TelegramError:
                log.debug("chat %s: could not append the choice to its question",
                          chat_id, exc_info=True)
            else:
                return True
        with contextlib.suppress(TelegramError):
            await bot.send_message(chat_id, line)
        return False

    async def _turn(self, bot: Any, chat_id: int, *, owner_id: str, text: str,
                    update_id: int, reply_to_message_id: int | None,
                    trigger: str = "message",
                    sent_at: Any = None,
                    tap: tuple[str | None, int | None, str | None] | None = None,
                    toast: str | None = None,
                    quoted_text: str | None = None,
                    ) -> TurnResult:
        """One turn, from either kind of update. No inspection of ``text``."""
        # The idempotency scope for the whole turn. Minted here because
        # update_id is a transport fact; consumed by every mutating tool call
        # through ToolContext.turn_key.
        turn_key = f"tg:{chat_id}:{update_id}"
        traffic = self.traffic(chat_id)
        # Opened here and emitted at the end of this method, so one record spans
        # the model loop *and* everything that happens to the chat afterwards —
        # the artifact upload, the keyboard, the silence repair. Those all run
        # after `run_turn` has returned, which is why the runtime cannot own it.
        recorder = self.runtime.recorder(
            turn_key=turn_key, chat_id=str(chat_id), owner_id=owner_id,
            update_id=update_id, source="telegram", trigger=trigger)
        if tap is not None:
            from_turn, index, label = tap
            recorder.note_tap(from_turn=from_turn, index=index, label=label, reason="ok")
        if toast is not None:
            recorder.note_toast(toast)
        recorder.note_queue_ms(_queue_ms(sent_at))

        try:
            async with _Activity(bot, chat_id, self.config, recorder) as activity:
                sink = TelegramSink(bot, chat_id, message_id=reply_to_message_id,
                                    traffic=traffic, activity=activity,
                                    recorder=recorder)
                result = await self.runtime.run_turn(
                    chat_id=chat_id,
                    owner_id=owner_id,
                    text=text,
                    turn_key=turn_key,
                    source="telegram",
                    update_id=update_id,
                    quoted_text=quoted_text,
                    sink=sink,
                    recorder=recorder,
                )

            if result.deduped:
                # Telegram redelivered a message. Two shapes, and they are not
                # the same: one we already answered (say nothing — the owner has
                # the original reply, and a second would be a lie about work that
                # did not happen twice), and one whose turn died with the process
                # that was running it. The runtime has already put a sentence
                # about the second through the sink; either way there is nothing
                # more to attach.
                log.info("chat %s: no reply generated for %s (%s)",
                         chat_id, turn_key, result.dedupe_reason)
                return result

            await self._repair_silence(bot, chat_id, sink, recorder)
            await self._send_artifacts(bot, chat_id, result, recorder)
            await self._offer_choices(bot, chat_id, result, sink, recorder)
            await self._update_pinned_draft(bot, chat_id, result, traffic)
            return result
        finally:
            recorder.emit()

    # -- what leaves the process ------------------------------------------

    @staticmethod
    async def _repair_silence(bot: Any, chat_id: int, sink: TelegramSink,
                              recorder: NullTurnRecorder = NULL_RECORDER) -> None:
        """Say something when the reply itself could not be sent.

        Counted rather than inferred, and deliberately quiet in the two cases
        that look similar and are not: a turn that was *muted* by ``/new``
        attempted nothing, and a turn the model answered normally lost nothing.
        Only a piece that was handed to Telegram and refused gets a sentence.
        """
        if sink.lost <= 0:
            return
        log.error("chat %s: %d of %d reply piece(s) never left the process",
                  chat_id, sink.lost, sink.attempted)
        partial = bool(sink.delivered)
        note = PART_UNDELIVERED if partial else NOTHING_DELIVERED
        recorder.note_repair("part_undelivered" if partial else "nothing_delivered")
        with contextlib.suppress(TelegramError):
            await bot.send_message(chat_id, note)

    async def _send_artifacts(self, bot: Any, chat_id: int, result: TurnResult,
                              recorder: NullTurnRecorder = NULL_RECORDER) -> None:
        """Put the generated files in the chat, after the reply that announces them.

        **The measured gap.** The second live run timed *"Invoice
        INV/2026-27/00001 PDF attached, ₹465.00."* landing **3.7 s before** the
        file, and *"Deck attached"* 1.5 s before the deck (F7). The cause is
        here: the reply is streamed out of ``run_turn``, the ``_Activity`` block
        has already closed by the time this runs, and the upload takes seconds
        during which the chat looks **finished**. The owner is told a file is
        attached and then nothing happens.

        So an ``upload_document`` action is sent before each file. That is
        Telegram's own affordance for exactly this — the client renders
        *"sending a file…"* where "typing…" was — and it costs one API call. It
        does not close F7; it removes the part of F7 that is a bug rather than a
        judgement call, namely that the chat goes dead between the two.

        **What is deliberately left open.** F7's actual complaint is "two
        bubbles, one thought", and the two candidate fixes both have a real cost
        that only a live run can weigh:

        * *Send the file first.* The gap does not shrink, it inverts — the prose
          now waits on the upload — and a bare PDF arriving before any
          explanation is its own kind of confusing.
        * *Let the caption do the talking*, sending the model's reply as the
          document's caption so there is literally one message. Genuinely one
          bubble, and it applies only when the turn made exactly one file and
          the reply is under Telegram's 1024-character caption limit — so the
          shape of an answer would change depending on how long it is, which is
          the sort of inconsistency a shopkeeper notices without being able to
          name.

        Guessing between those and shipping it would make F7 *look* fixed. The
        UX critic can watch both and say. D229.
        """
        # Keyed by path rather than zipped by position: ``artifact_paths`` drops
        # records whose file is missing, and a positional pairing would then put
        # the deck's caption under the invoice.
        records = {str(record.get("path")): record for record in result.artifacts}
        for path in AgentRuntime.artifact_paths(result):
            record = records.get(str(path), {})
            text = caption(record)
            # From the read through to the send returning. This is the number
            # behind F7 — the owner was told a file was attached and then waited
            # 3.7 s for it — and it was measured by a human with a stopwatch
            # twice. It is now in the file.
            started = time.monotonic()
            try:
                # Read off the event loop: a deck with charts is a few hundred
                # kilobytes, and blocking the loop stalls every other chat.
                payload = await asyncio.to_thread(Path(path).read_bytes)
                # Sent after the read and immediately before the upload, because
                # the upload is where the seconds go and a chat action lapses
                # after about five of them. One per file, so a turn that makes
                # an invoice and a deck re-arms it for the second.
                with contextlib.suppress(TelegramError):
                    await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
                # The caption is a join of strings the tool layer already
                # rendered — an invoice serial, a money `display`, a period
                # label. Nothing here computes, rounds or formats a figure; see
                # kirana.agent.artifacts.caption.
                await bot.send_document(chat_id=chat_id, document=payload,
                                        filename=path.name,
                                        caption=text)
            except (TelegramError, OSError) as exc:
                log.exception("chat %s: could not send %s", chat_id, path)
                recorder.note_artifact(kind=record.get("kind"), size=record.get("bytes"),
                                       caption=bool(text), ok=False,
                                       upload_ms=int((time.monotonic() - started) * 1000))
                recorder.note_telegram_error(exc, where="artifact")
                with contextlib.suppress(TelegramError):
                    await bot.send_message(
                        chat_id,
                        f"The file {html.escape(path.name)} was generated but Telegram "
                        "would not take it. It is saved on the shop's disk.",
                    )
            else:
                recorder.note_artifact(kind=record.get("kind"), size=record.get("bytes"),
                                       caption=bool(text), ok=True,
                                       upload_ms=int((time.monotonic() - started) * 1000))

    async def _offer_choices(self, bot: Any, chat_id: int, result: TurnResult,
                             sink: TelegramSink,
                             recorder: NullTurnRecorder = NULL_RECORDER) -> None:
        """Attach the candidates of an unresolved ambiguity as buttons.

        Attached to the reply that has **already been sent**, with
        ``edit_message_reply_markup``, rather than posted as a message of its
        own. That is what makes the constraint "buttons only ever appear on a
        message that already contains the question in prose" structural: there is
        no other message they can go on, and strip the keyboard and the chat
        still reads correctly.

        The half of that constraint which was *not* structural: the message the
        keyboard lands on is only the question if the model wrote one. A turn
        whose last tool call came back ambiguous but which said nothing produced
        one message — the harness's own *"Done — but I have nothing to report
        back, which is odd."* — and the candidates were hung off that. So
        ``model_spoke`` is checked, and an error turn is excluded outright,
        because on an error turn the last message sent is the harness saying so.

        Nothing here composes a sentence, and no label is a capability name — a
        label is a catalogue row's ``name``, which is both what the model was
        told to quote and what the owner would have typed.
        """
        if not self.config.inline_choices:
            return
        if result.superseded or not result.choices or sink.last_message_id is None:
            return
        if not result.ok or not result.model_spoke:
            log.debug("chat %s: candidates but no model prose to attach them to", chat_id)
            return
        labels = result.choices[:MAX_CHOICES]
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=self._choices.add(
                label, chat_id=chat_id, message_id=sink.last_message_id,
                message_text=sink.last_text, turn_key=result.turn_key, index=index))]
            for index, label in enumerate(labels)
        ])
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=sink.last_message_id, reply_markup=keyboard)
        except TelegramError as exc:
            # The composer still works and the question is still in the reply.
            log.debug("chat %s: could not attach choice buttons", chat_id, exc_info=True)
            recorder.note_telegram_error(exc, where="choices")
            recorder.note_choices(offered=len(labels), attached=False,
                                  message_id=sink.last_message_id)
            return
        recorder.note_choices(offered=len(labels), attached=True,
                              message_id=sink.last_message_id)

    async def _update_pinned_draft(self, bot: Any, chat_id: int, result: TurnResult,
                                   traffic: _ChatTraffic) -> None:
        """Keep a running draft pinned to the top of the chat. Off by default.

        Value genuinely uncertain: pinning emits a service message into the
        conversation and adds a permanent header bar, which is useful on a phone
        mid-bill and clutter in a two-minute screen recording. Built so the next
        UX round has something to judge rather than a paragraph to imagine.
        """
        if not self.config.pin_draft or result.draft is None:
            return
        draft = result.draft
        bill_id = str(draft.get("bill_id") or "")

        if draft.get("closed"):
            await self._unpin_draft(bot, chat_id, traffic)
            return

        text = self._draft_line(draft)
        if text is None:
            return
        try:
            if traffic.pinned_message_id is not None and traffic.pinned_bill_id == bill_id:
                await bot.edit_message_text(chat_id=chat_id,
                                            message_id=traffic.pinned_message_id, text=text)
                return
            await self._unpin_draft(bot, chat_id, traffic)
            sent = await bot.send_message(chat_id, text)
            message_id = getattr(sent, "message_id", None)
            await bot.pin_chat_message(chat_id=chat_id, message_id=message_id,
                                       disable_notification=True)
            traffic.pinned_message_id = message_id
            traffic.pinned_bill_id = bill_id
        except TelegramError:
            log.debug("chat %s: could not pin the running draft", chat_id, exc_info=True)

    @staticmethod
    def _draft_line(draft: dict) -> str | None:
        """The pinned line. ``payable_display`` verbatim; no money is computed."""
        payable = draft.get("payable_display")
        if not isinstance(payable, str) or not payable:
            return None
        parts = ["Draft bill"]
        customer = draft.get("customer")
        if isinstance(customer, str) and customer:
            parts.append(customer)
        line_count = draft.get("line_count")
        if isinstance(line_count, int) and line_count > 0:
            # Observed live as "Draft bill · 1 lines · ₹285.00". The rule for
            # this already exists in `kirana.units`, and the third copy of a
            # rule is the one that disagrees with the other two — so it is
            # called, not re-implemented.
            parts.append(f"{line_count} {pluralise_pack('line', line_count)}")
        parts.append(payable)
        return " · ".join(parts)

    async def _unpin_draft(self, bot: Any, chat_id: int, traffic: _ChatTraffic) -> None:
        message_id = traffic.pinned_message_id
        traffic.pinned_message_id = None
        traffic.pinned_bill_id = None
        if message_id is None:
            return
        with contextlib.suppress(TelegramError):
            await bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
        with contextlib.suppress(TelegramError):
            await bot.delete_message(chat_id=chat_id, message_id=message_id)

    # -- last line of defence ---------------------------------------------

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Anything that escaped a handler. The process keeps polling regardless."""
        log.exception("unhandled error while processing %r", update,
                      exc_info=context.error)
        chat_id = None
        if isinstance(update, Update) and update.effective_chat is not None:
            chat_id = update.effective_chat.id
        if chat_id is None:
            return
        with contextlib.suppress(TelegramError):
            await context.bot.send_message(
                chat_id,
                "Something went wrong on my side and I could not finish that. "
                "I am still running — ask me to check the current state before retrying.",
            )


async def register_commands(application: Application) -> None:
    """``post_init``: tell BotFather about the two transport commands.

    Done on every start rather than once by hand, so the menu can never drift
    from :data:`BOT_COMMANDS`. A network failure here is logged and swallowed —
    a bot that will not come up because the command menu could not be published
    is a worse bot.
    """
    try:
        await application.bot.set_my_commands(
            [BotCommand(name, description) for name, description in BOT_COMMANDS])
    except TelegramError:
        log.warning("could not publish the command menu", exc_info=True)


def build_application(runtime: AgentRuntime, config: TelegramConfig) -> Application:
    """Wire the handlers. Three commands, one catch-all, one error handler."""
    if not config.token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Get one from @BotFather and put it in .env, "
            "or run `python -m kirana --console` to drive the same agent from a terminal."
        )

    bot = KiranaBot(runtime, config)

    async def _shutdown(_: Application) -> None:
        await runtime.aclose()

    app = (
        Application.builder()
        .token(config.token)
        # Two chats — or the owner and his son at two tills — must not queue
        # behind one another. Turns within a *single* chat still serialise, on a
        # per-chat lock in the runtime, because the second message in a chat is
        # usually about the bill the first one opened.
        .concurrent_updates(True)
        .post_init(register_commands)
        .post_shutdown(_shutdown)
        .build()
    )

    app.add_handler(CommandHandler(["start", "help"], bot.start))
    app.add_handler(CommandHandler("new", bot.new))
    # Everything that is not one of those three commands. No inspection, no
    # routing: straight to the model with the tools attached.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
    # Deliberately unfiltered: the handler takes every callback query and
    # resolves its opaque token. Matching on the payload would be a router over
    # button data, which is the same mistake as a router over message text.
    app.add_handler(CallbackQueryHandler(bot.on_choice))
    app.add_error_handler(bot.on_error)
    return app
