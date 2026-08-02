"""One JSON object per turn, appended to a file. Layer 1 of the observability.

Why this exists at all, given that the CLI already exports OpenTelemetry: **the
CLI knows nothing about Telegram.** Its spans cover the model loop — a prompt in,
some tool calls, a response out — and every defect the three live UX rounds found
lived on the other side of that boundary. A progress note left standing above the
answer, a PDF that arrived four seconds after the sentence announcing it, a
keyboard attached to the harness's own apology, a tap that left no trace in the
transcript: none of those are visible from inside the model loop. They are facts
about what left this process and in what order.

So there are two layers and only one of them is ours to write. Layer 2 is
environment plumbing into the CLI (:func:`kirana.agent.config.telemetry_env`).
Layer 1 is this: a record per turn, structured, greppable, with no dependency
beyond ``json`` and the stdlib logging already in use.

Four rules it is built to
-------------------------

1. **Logging must never break a turn.** Every method below is wrapped so that a
   failure is swallowed and logged. A shop does not go down because an
   instrument did.
2. **Message text is opt-in.** The default record carries codes, counts and
   durations and no prose at all — not the owner's words, not the model's, not
   even an artifact caption (which would carry a rupee figure). ``include_text``
   adds the owner's message and the model's reply, for a diagnostic run against a
   disposable shop. The CLI's own ``OTEL_LOG_USER_PROMPTS`` draws the line in the
   same place.
3. **It is not a second source of truth for money.** Nothing here adds, rounds or
   formats a figure. The only rupee string that can reach a record is one copied
   verbatim out of a tool envelope, and by rule 2 that only happens with text
   logging on. A test asserts a default-mode record contains no ``₹``.
4. **Off unless configured.** With no ``KIRANA_TURNLOG`` set,
   :meth:`TurnLog.recorder` hands back :data:`NULL_RECORDER`, whose methods are
   empty. A normal run pays for a handful of attribute lookups per turn.

The shape of a record is documented in ``docs/HARNESS.md`` §12, and
``python -m kirana --turnlog-report <file>`` turns a file of them into a
scorecard.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

from .config import TurnLogConfig

__all__ = [
    "NULL_RECORDER",
    "READABLE_VERSIONS",
    "RECORD_VERSION",
    "NullTurnRecorder",
    "TurnLog",
    "TurnRecorder",
]

log = logging.getLogger(__name__)

#: Bumped when a field changes meaning, so a mixed file can still be read. The
#: report script refuses a version it does not know rather than averaging over
#: two different definitions of ``ms.first_send``.
#:
#: **2** — ``outcome.silent`` changed meaning. In version 1 it was "no prose left
#: the sink", which called a dead tap silent even when the transport had answered
#: it with a sentence; it is now "the chat shows nothing for this turn", counting
#: files and Telegram toasts as well as prose. New in 2: ``chat.bubbles``,
#: ``chat.toasts``, ``chat.progress_note.visible_ms``, ``chat.choices.message_id``
#: and ``chat.choices.on_chunk``. The report reads version 1 files still — the
#: third UX round is one — and says out loud which definition it is printing.
RECORD_VERSION = 2

#: Versions the report can read. A version-1 file predates the ``silent`` fix, so
#: it is read and flagged rather than silently mixed in.
READABLE_VERSIONS = (1, 2)

#: Token keys copied out of ``ResultMessage.usage``, and what they are called in
#: the record. These **are** per turn — measured, not assumed; see the note on
#: :class:`TurnRecorder` about the two fields that are not. ``cache_read`` is the
#: one that matters most on a long session: if it is near zero across a run,
#: prompt caching is broken and that costs more than anything here saves.
_USAGE_KEYS = (
    ("input_tokens", "input"),
    ("output_tokens", "output"),
    ("cache_read_input_tokens", "cache_read"),
    ("cache_creation_input_tokens", "cache_creation"),
)


def _ms(seconds: float) -> int:
    return round(seconds * 1000.0)


class NullTurnRecorder:
    """The recorder when logging is off. Every method is a no-op.

    Written as a real class rather than as ``if self._log:`` at forty call sites,
    because the call sites are spread across the runtime, the conversation, the
    two sinks and six transport methods, and one forgotten guard there would be
    an ``AttributeError`` in the middle of a shopkeeper's bill.
    """

    enabled = False

    def note_queue_ms(self, ms: int | None) -> None: ...
    def note_claim(self, reason: str, *, fresh: bool, replay: bool) -> None: ...
    def attach_calls(self, calls: list[Any]) -> None: ...
    def note_outcome(self, outcome: Any) -> None: ...
    def note_sent(self, *, ok: bool, quoted: bool = False,
                  message_id: int | None = None) -> None: ...
    def note_progress_note(self, *, shown: bool, steps: int, deleted: bool,
                           visible_ms: int | None = None) -> None: ...
    def note_progress_shown(self) -> None: ...
    def note_choices(self, *, offered: int, attached: bool,
                     message_id: int | None = None) -> None: ...
    def note_tap(self, *, from_turn: str | None, index: int | None,
                 label: str | None, reason: str) -> None: ...
    def note_toast(self, kind: str) -> None: ...
    def note_artifact(self, *, kind: str | None, size: int | None, caption: bool,
                      upload_ms: int | None, ok: bool) -> None: ...
    def note_telegram_error(self, exc: BaseException, *, where: str) -> None: ...
    def note_repair(self, kind: str) -> None: ...
    def note_result(self, result: Any) -> None: ...
    def note_owner_text(self, text: str) -> None: ...
    def emit(self) -> None: ...


#: One shared instance. It holds no state, so sharing it is safe.
NULL_RECORDER = NullTurnRecorder()


def _guard(method: Any) -> Any:
    """Rule 1, applied once. A recorder that raises is a recorder that lies."""

    def wrapper(self: TurnRecorder, *args: Any, **kwargs: Any) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception:
            log.exception("turn log: %s failed for %s", method.__name__, self.turn_key)

    wrapper.__name__ = method.__name__
    wrapper.__doc__ = method.__doc__
    return wrapper


class TurnRecorder(NullTurnRecorder):
    """One turn's record, filled in as the turn happens and written once.

    Created at whichever boundary the turn entered by — the Telegram handler, or
    the console session — and passed down into :meth:`AgentRuntime.run_turn`, so
    a single record spans both layers. The transport half knows what the owner
    saw; the runtime half knows what the model did; neither can see the other's
    facts, which is exactly why the last three rounds were diagnosed by holding a
    screenshot next to a server log.

    **Two of ``ResultMessage``'s numbers are per *session*, not per turn**, and
    that was found by reading five real console turns rather than by reading the
    SDK. ``total_cost_usd`` and ``duration_api_ms`` both climb monotonically
    across a session and reset when ``/new`` starts a new one — measured on
    2026-08-02 as 0.1626 → 0.1828 → 0.2092 for three turns whose real costs were
    roughly two cents each, and 21.8 s → 25.9 s → 32.3 s of "API time" on turns
    that took 22.0 s, 4.8 s and 6.7 s in total. ``duration_ms`` and ``usage`` are
    genuinely per turn.

    So those two live in a ``session`` block under names that say what they are,
    and the report sums cost as the maximum per session id rather than by adding
    the column up — which would have over-reported a five-turn run by 3×. A field
    that looks per-turn and is not is exactly the plausible-looking log this
    whole exercise exists to avoid.
    """

    enabled = True

    def __init__(self, sink: TurnLog, *, turn_key: str, chat_id: str, owner_id: str,
                 update_id: int | None, source: str, trigger: str,
                 instance: str | None = None) -> None:
        self._sink = sink
        self._started = time.monotonic()
        self._emitted = False
        self.turn_key = turn_key

        self._identity: dict[str, Any] = {
            "turn_key": turn_key,
            "chat_id": chat_id,
            "owner_id": owner_id,
            "update_id": update_id,
            "source": source,
            #: ``message`` (typed), ``callback`` (a tapped button) or ``console``.
            #: The distinction is worth a field of its own: a tap and a typed
            #: message run the identical turn, and the whole point of the button
            #: experiment is whether the owner reaches for one.
            "trigger": trigger,
            "instance": instance,
        }
        self._queue_ms: int | None = None
        self._claim: dict[str, Any] = {}
        self._calls: list[Any] = []
        self._model: dict[str, Any] = {}
        self._usage: dict[str, int] = {}
        self._cost_usd: float | None = None
        self._outcome: dict[str, Any] = {}

        self._first_send: float | None = None
        self._last_send: float | None = None
        self._progress_at: float | None = None
        self._sent_ok = 0
        self._sent_failed = 0
        self._quoted = False
        self._progress: dict[str, Any] = {"shown": False, "steps": 0, "deleted": False,
                                          "visible_ms": None}
        self._choices: dict[str, Any] = {}
        self._tap: dict[str, Any] = {}
        #: Every message id this turn put in the chat, in order. Ids, never text.
        #: Held so the record can say *which* of them the choice keyboard landed
        #: on — the fact that decides whether a split reply put the buttons on a
        #: chunk that does not contain the question they answer.
        self._message_ids: list[int] = []
        #: Telegram's own callback-answer popups. Not messages, and not nothing:
        #: a tap refused with a toast has told the owner something, and ``silent``
        #: used to print that turn as a defect.
        self._toasts: list[str] = []
        self._artifacts: list[dict[str, Any]] = []
        self._tg_errors: list[str] = []
        self._repairs: list[str] = []
        self._owner_text: str | None = None
        self._reply_texts: list[str] = []

    # -- the runtime's half -------------------------------------------------

    @_guard
    def note_queue_ms(self, ms: int | None) -> None:
        """Telegram's own timestamp on the message → this handler starting.

        Second-resolution, because that is all ``Message.date`` carries, and
        ``None`` for a tapped button because a callback query has no date of its
        own. Recorded anyway: it is the only number in the file that separates
        "the bot was slow" from "the poll was slow", and the critic's two
        false stall reports were both about which of those had happened.
        """
        self._queue_ms = ms

    @_guard
    def note_claim(self, reason: str, *, fresh: bool, replay: bool) -> None:
        self._claim = {
            "ms": _ms(time.monotonic() - self._started),
            "reason": reason,
            "fresh": fresh,
            "replay": replay,
        }

    @_guard
    def attach_calls(self, calls: list[Any]) -> None:
        """Hold the *live* list the conversation is appending to.

        A reference, not a copy, and taken before the first tool call. That is
        what makes a turn which timed out or was cancelled still carry its tool
        trace: there is no ``TurnOutcome`` on that path, and the calls that had
        already happened are precisely what a person needs in order to know how
        far it got.
        """
        self._calls = calls

    @_guard
    def note_outcome(self, outcome: Any) -> None:
        self._model = {
            "ms": getattr(outcome, "duration_ms", None),
            # Session-cumulative. Named accordingly and kept out of `ms`, which
            # is the block a reader is entitled to assume is about this turn.
            "api_cumulative_ms": getattr(outcome, "duration_api_ms", None),
            "num_turns": getattr(outcome, "num_turns", 0),
            "session_id": getattr(outcome, "session_id", None),
            "subtype": getattr(outcome, "subtype", None),
            "stop_reason": getattr(outcome, "stop_reason", None),
            "is_error": bool(getattr(outcome, "is_error", False)),
            "permission_denials": len(getattr(outcome, "permission_denials", ()) or ()),
        }
        self._cost_usd = getattr(outcome, "cost_usd", None)
        usage = getattr(outcome, "usage", None)
        if isinstance(usage, dict):
            for key, name in _USAGE_KEYS:
                value = usage.get(key)
                if isinstance(value, int):
                    self._usage[name] = value
        for text in getattr(outcome, "texts", ()) or ():
            self._reply_texts.append(str(text))

    @_guard
    def note_result(self, result: Any) -> None:
        """The finished :class:`~kirana.agent.runtime.TurnResult`.

        ``error`` here is the SDK ``subtype`` on an SDK failure and one of the
        harness's own words (``timeout``, ``abandoned``) otherwise — the code,
        never the sentence the owner was shown.
        """
        self._outcome = {
            "ok": bool(getattr(result, "ok", True)),
            "error": getattr(result, "error", None),
            "deduped": bool(getattr(result, "deduped", False)),
            "dedupe_reason": getattr(result, "dedupe_reason", None),
            "replay": bool(getattr(result, "replay", False)),
            "superseded": bool(getattr(result, "superseded", False)),
            "model_spoke": bool(getattr(result, "model_spoke", False)),
        }

    @_guard
    def note_owner_text(self, text: str) -> None:
        self._owner_text = text

    # -- the transport's half ----------------------------------------------

    @_guard
    def note_sent(self, *, ok: bool, quoted: bool = False,
                  message_id: int | None = None) -> None:
        """One piece of prose handed to the chat, and whether it landed.

        Called from inside the sink, at the moment the send returns — so
        ``first_send`` is when the owner's phone could first have shown
        something, not when this process decided to speak. Those differ by an
        API round trip, and the round trip is on the owner's side of the wait.

        Also called by the transport for the sentences the *sink* never sees —
        the stale-button reply above all. That one was the whole of defect I1:
        the record was written before the send and never told about it, so a tap
        that put a full sentence on the owner's screen was counted as silence.
        """
        now = time.monotonic()
        if ok:
            self._sent_ok += 1
            if self._first_send is None:
                self._first_send = now
            self._last_send = now
            self._quoted = self._quoted or quoted
            if isinstance(message_id, int):
                self._message_ids.append(message_id)
        else:
            self._sent_failed += 1

    @_guard
    def note_toast(self, kind: str) -> None:
        """A Telegram callback-answer popup. The *kind*, never the words.

        ``choice`` is the chosen sentence echoed back on a live tap;
        ``already_tapped`` is the refusal on a second tap of the same button.
        Both are feedback about a tap rather than a turn, which is why they are
        toasts and not bubbles — and why they are counted separately from
        ``chat.sent`` while still being enough to make a turn not silent.
        """
        self._toasts.append(kind)

    @_guard
    def note_progress_shown(self) -> None:
        """The first moment the progress note was on screen.

        Separate from :meth:`note_progress_note`, which reports the whole note
        at the end of the turn, because *when* it appeared is the number that
        answers "how long did the chat look dead" — and on this bot the note
        beats the reply to the screen on any turn slower than five seconds. The
        report derives ``first_visible`` from the earlier of this and the first
        send, and that is the latency figure a shopkeeper actually experiences.
        """
        if self._progress_at is None:
            self._progress_at = time.monotonic()

    @_guard
    def note_progress_note(self, *, shown: bool, steps: int, deleted: bool,
                           visible_ms: int | None = None) -> None:
        """The note, at the end of the turn it described.

        ``visible_ms`` is the field the third UX round wanted and did not have.
        It was reconstructed by hand as ``first_send − progress`` for twenty-one
        turns in order to decide whether the note was helping or strobing, and
        the answer — nine of those under 2 s, seven under 1 s, the shortest 0.5 s
        — was the round's blocking defect. It is one subtraction and
        :class:`~kirana.telegram.bot._Activity` already holds both ends of it.
        """
        self._progress = {"shown": shown, "steps": steps, "deleted": deleted,
                          "visible_ms": visible_ms}

    @_guard
    def note_choices(self, *, offered: int, attached: bool,
                     message_id: int | None = None) -> None:
        """Buttons offered, and which message they were drawn on.

        The message id is the missing half. ``_offer_choices`` attaches the
        keyboard to the *last* piece of the reply, and a reply long enough to be
        split puts the question in the first piece and the buttons on the second.
        It has not happened — the longest reply of the third run was 2,809
        characters against a 3,900 limit — and without this field there is no way
        to say so from the file rather than from a screenshot.
        """
        self._choices = {"offered": offered, "attached": attached,
                         "message_id": message_id}

    @_guard
    def note_tap(self, *, from_turn: str | None, index: int | None,
                 label: str | None, reason: str) -> None:
        """A tapped button, on the turn the tap started.

        ``from_turn`` is the ``turn_key`` of the turn that *offered* it, which is
        what lets offered-versus-tapped be counted across a whole file without
        reading a single label. The label itself is a catalogue row the tool
        layer authored — but two of them interpolate a customer's name, so it
        goes in only under ``include_text`` like everything else that is prose.
        """
        self._tap = {"from_turn": from_turn, "index": index, "reason": reason}
        if label:
            self._tap["label_chars"] = len(label)
        self._tap["_label"] = label

    @_guard
    def note_artifact(self, *, kind: str | None, size: int | None, caption: bool,
                      upload_ms: int | None, ok: bool) -> None:
        """One file put in the chat. ``caption`` is a boolean on purpose.

        The caption's *content* is a join of display strings out of a tool
        envelope, rupees included. Whether it was there is the diagnostic — F7
        and the bare-filename defect were both "no caption" — and the string
        itself would drag money into a file that must not be a source of it.
        """
        self._artifacts.append({
            "kind": kind,
            "bytes": size,
            "caption": caption,
            "upload_ms": upload_ms,
            "sent": ok,
        })

    @_guard
    def note_telegram_error(self, exc: BaseException, *, where: str) -> None:
        """The exception *type* and where it happened. Never the message.

        A Telegram error message can quote the text it refused to send.
        """
        self._tg_errors.append(f"{where}:{type(exc).__name__}")

    @_guard
    def note_repair(self, kind: str) -> None:
        """One of the harness's own corrective sends fired. See ``_repair_silence``."""
        self._repairs.append(kind)

    # -- writing ------------------------------------------------------------

    def record(self) -> dict[str, Any]:
        """The record as it will be written. Public so a test can read it."""
        total = _ms(time.monotonic() - self._started)
        ran = not self._outcome.get("deduped", False)
        calls = [_call_json(call) for call in list(self._calls)]
        codes = [call["code"] for call in calls if call.get("code")]
        # Everything this turn left standing in the chat: pieces of prose that
        # Telegram took, plus files that landed. Nothing in the record stated
        # this, so "how many bubbles did one thought cost" — F7, three rounds
        # running — was counted off a screenshot every time.
        files = sum(1 for artifact in self._artifacts if artifact.get("sent"))
        bubbles = self._sent_ok + files

        record: dict[str, Any] = {
            "v": RECORD_VERSION,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"),
            **self._identity,
            "ms": {
                "queue": self._queue_ms,
                "claim": self._claim.get("ms"),
                # The progress note, then the first real message. On this bot
                # the note usually wins, so the two together are what "the chat
                # looked dead for N seconds" actually means.
                "progress": (None if self._progress_at is None
                             else _ms(self._progress_at - self._started)),
                "first_send": (None if self._first_send is None
                               else _ms(self._first_send - self._started)),
                "last_send": (None if self._last_send is None
                              else _ms(self._last_send - self._started)),
                "total": total,
                "model": self._model.get("ms"),
            },
            "claim": self._claim,
            "outcome": {
                **self._outcome,
                "num_turns": self._model.get("num_turns", 0),
                "subtype": self._model.get("subtype"),
                "stop_reason": self._model.get("stop_reason"),
                "permission_denials": self._model.get("permission_denials", 0),
                # The one field this file exists for, and it read falsely for a
                # whole round. It was `ran and sent_ok == 0`, which is not "the
                # owner got nothing" but "no prose left the sink" — so a tap on
                # a dead button, answered with a full sentence sent from the
                # transport rather than through the sink, was printed under
                # `turns that ended silent <- every one of these is a defect`.
                # A turn is silent when the chat shows nothing for it: no
                # bubble, no file, and not even a toast.
                "silent": bool(ran and bubbles == 0 and not self._toasts),
            },
            "tools": {
                "n": len(calls),
                "calls": calls,
                "refusals": codes,
                "unreturned": sum(1 for call in calls if call.get("ms") is None),
            },
            "chat": {
                "sent": self._sent_ok,
                "failed": self._sent_failed,
                # Prose plus files: what the turn actually left on screen.
                "bubbles": bubbles,
                "quoted": self._quoted,
                "progress_note": self._progress,
                "choices": self._choices_json(),
                "tap": {k: v for k, v in self._tap.items() if not k.startswith("_")}
                       or None,
                "toasts": self._toasts,
                "artifacts": self._artifacts,
                "repairs": self._repairs,
                "telegram_errors": self._tg_errors,
            },
            # Tokens only, and they really are this turn's.
            "cost": dict(self._usage),
            # The two running totals, under names that cannot be mistaken for
            # per-turn figures. See the class docstring for the measurement.
            "session": {
                "id": self._model.get("session_id"),
                "cost_usd": self._cost_usd,
                "api_cumulative_ms": self._model.get("api_cumulative_ms"),
            },
        }
        if self._sink.include_text:
            record["text"] = {
                "owner": self._owner_text,
                "reply": "\n\n".join(self._reply_texts) or None,
                "tapped": self._tap.get("_label"),
            }
        return record

    def _choices_json(self) -> dict[str, Any] | None:
        """The keyboard, and which piece of the reply it landed on.

        ``on_chunk`` is 1 when the buttons are on the first message the turn
        sent, 2 when they are on the second, and so on — ``null`` when the id is
        not one this turn sent, which is itself worth seeing. A value greater
        than 1 is the split-reply defect happening.
        """
        if not self._choices:
            return None
        out = dict(self._choices)
        message_id = out.get("message_id")
        out["on_chunk"] = (self._message_ids.index(message_id) + 1
                           if message_id in self._message_ids else None)
        return out

    def emit(self) -> None:
        """Write the record. Idempotent, and never raises."""
        if self._emitted:
            return
        self._emitted = True
        try:
            self._sink.write(self.record())
        except Exception:
            log.exception("turn log: could not build the record for %s", self.turn_key)


def _call_json(call: Any) -> dict[str, Any]:
    """One :class:`~kirana.agent.conversation.ToolCall`, as it goes in the file.

    The ``mcp__kirana__`` prefix is dropped: it is the same nineteen characters
    on every line of every record and it is the transport's name for a tool, not
    the tool's.
    """
    name = str(getattr(call, "name", "?")).removeprefix("mcp__kirana__")
    out: dict[str, Any] = {
        "name": name,
        "at": getattr(call, "started_ms", None),
        "ms": getattr(call, "duration_ms", None),
        "ok": getattr(call, "ok", None),
    }
    code = getattr(call, "code", None)
    if code:
        out["code"] = code
    if getattr(call, "replayed", False):
        out["replayed"] = True
    return out


class TurnLog:
    """The file. Appends one line per turn, and refuses to fail loudly.

    Opened and closed per write rather than held: a diagnostic run writes a
    handful of lines a minute, and a file handle that is not held means
    ``tail -f`` behaves, the file can be truncated between rounds, and a crash
    cannot lose a buffered record.
    """

    def __init__(self, config: TurnLogConfig | None = None) -> None:
        self.config = config or TurnLogConfig()
        self._lock = threading.Lock()
        self._broken = False
        if self.config.enabled:
            log.info("turn log -> %s (message text %s)", self.config.path,
                     "INCLUDED" if self.config.include_text else "excluded")

    @property
    def enabled(self) -> bool:
        return self.config.enabled and not self._broken

    @property
    def include_text(self) -> bool:
        return self.config.include_text

    def recorder(self, **identity: Any) -> NullTurnRecorder:
        """A recorder for one turn, or the shared no-op when logging is off."""
        if not self.enabled:
            return NULL_RECORDER
        try:
            return TurnRecorder(self, **identity)
        except Exception:
            log.exception("turn log: could not open a record")
            return NULL_RECORDER

    def write(self, record: dict[str, Any]) -> None:
        path = self.config.path
        if path is None or self._broken:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
        except Exception:
            log.exception("turn log: a record would not encode")
            return
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                # A full disk or a read-only volume. Said once, then the log
                # switches itself off — a turn must not pay for a retry per
                # message, and forty identical tracebacks help nobody.
                self._broken = True
                log.exception("turn log: %s is not writable; disabling the turn log",
                              path)
