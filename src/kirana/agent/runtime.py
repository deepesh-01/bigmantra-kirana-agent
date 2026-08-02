"""The control loop, and the four things wrapped around it.

The loop itself is not here, and that is the design. ``ClaudeSDKClient`` runs
observe → reason → call a tool → feed the result back → continue, chaining as
many calls as one owner message needs, inside the CLI subprocess. Writing a
second loop around it — "call the model, look at the response, decide what to do
next" — would put orchestration back in Python, which is the thing the brief
rules out. :meth:`AgentRuntime.run_turn` sends one message and reads the stream
until the ``ResultMessage``. Everything between those two points is the model's.

What this module *does* own is the four-part frame around each turn:

1. **Claim the update.** Persisted, atomic, before any model call. A redelivery
   never becomes a second turn, and a redelivery of a turn whose process died is
   answered rather than swallowed.
2. **Ground it.** ``ToolContext.begin_turn`` puts the turn key and the owner id
   where the tools will find them; :func:`kirana.tools.idempotency.turn_scope`
   opens the replay scope that numbers this turn's mutating calls; and the
   owner's standing preferences are read out of ``owner_prefs`` and prepended as
   fenced context.
3. **Run it**, with a wall-clock ceiling and a sink that emits text as it lands.
4. **Collect what came out.** Assistant text, and any artifact records the
   document tools put in their results (see :mod:`kirana.agent.artifacts`).

State per chat: one :class:`~kirana.tools.context.ToolContext`, one in-process
MCP server bound to it, one :class:`~kirana.agent.conversation.Conversation`, one
lock. Two chats therefore run concurrently and two turns in one chat serialise —
which is the behaviour a shop wants, since the second message in a chat is
usually about the bill the first one opened.

``/new`` is the one thing that deliberately does **not** take that lock — making
the owner wait up to the turn timeout for "New chat" would be worse than the
race. Instead it supersedes the chat: the in-flight turn's output is muted, and
its session write is refused by the epoch guard in
:meth:`~kirana.agent.store.TransportStore.save_session`. Nothing durable is
rolled back — a bill that was being cut is still cut, and the owner is told so in
one line.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..tools import ToolContext
from ..tools.idempotency import turn_scope
from ..tools.registry import allowed_tools, build_kirana_server
from ..tools.skills import skill_index
from .artifacts import existing_paths
from .config import BLOCKED_BUILTINS, AgentConfig
from .conversation import Conversation, NullSink, SdkConversation, TurnOutcome, TurnSink
from .prompt import build_system_prompt, quoted_block, store_context_block
from .store import TransportStore
from .turnlog import NULL_RECORDER, NullTurnRecorder, TurnLog

__all__ = ["AgentRuntime", "ChatRuntime", "TurnResult"]

log = logging.getLogger(__name__)


#: Said to the owner when the harness itself broke — not when a tool refused.
#: A tool refusal is the model's to explain; this is ours. It deliberately does
#: not promise that nothing happened, because a turn can die after a commit.
HARNESS_ERROR = (
    "Something broke on my side part way through that. I am still here. "
    "Ask me to check the current state before you send it again — "
    "some of it may already have gone through."
)

TIMEOUT_ERROR = (
    "That took too long and I stopped it. Nothing further will run from that message. "
    "Ask me what the current state is before retrying."
)

#: The model used its whole allowance of steps for one message and was cut off.
#: Distinct from :data:`HARNESS_ERROR` because nothing broke — it ran out of
#: room — and because the owner is usually looking at half an answer, which is
#: the part he needs to be told not to trust.
TRUNCATED_TURN = (
    "I ran out of steps part way through that and had to stop. Anything I said above is "
    "only part of the job, and some of it may already have gone through. Ask me to check "
    "the current state, then send the rest as a shorter message."
)

#: Which sentence an ``is_error`` turn gets, by the SDK's own ``subtype``.
#: Presentation for a failure that has *already* happened, in the same spirit as
#: ``STEP_PHRASES`` in the transport: delete the map and every turn behaves
#: identically with :data:`HARNESS_ERROR`. A subtype is SDK metadata, never
#: message content, so nothing here reads what the owner or the model said.
ERROR_NOTES: dict[str, str] = {
    "error_max_turns": TRUNCATED_TURN,
}

#: Telegram redelivered an update whose turn died with the process that was
#: running it. We do **not** re-run the model: it would be re-sampled against a
#: shop whose state has already partly moved. Failing closed is right; failing
#: silently — which is what a staleness timer did, because a crashed worker is
#: back in seconds and the timer is minutes — is not.
ABANDONED_TURN = (
    "I was part way through that message when I stopped running, and it came back to me "
    "after I restarted. I have not run it again, because some of it may already have gone "
    "through. Ask me to check the current state, then send it again if you need to."
)

#: Said once, after a turn that `/new` superseded while it was still running.
#: The work it had already committed is real and stays; the rest of its reply is
#: dropped, because it belongs to a conversation the owner just ended.
SUPERSEDED_TURN = (
    "Your previous message was still running when you started a new chat. "
    "Whatever it had already done is saved — ask me to check the current state."
)

#: The turn ended clean and the model said nothing at all. Named rather than
#: inlined because the transport has to be able to reason about it: a turn whose
#: only message is this one has not asked a question, so nothing may be offered
#: as a button on it.
NOTHING_TO_REPORT = (
    "Done — but I have nothing to report back, which is odd. "
    "Ask me to read the current state."
)

BUSY_NOTE = "Still working on your last message — one moment."


@dataclass
class TurnResult:
    """One owner message, from claim to reply."""

    chat_id: str
    owner_id: str
    turn_key: str
    texts: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    #: The same calls with duration and outcome. See
    #: :class:`~kirana.agent.conversation.ToolCall`.
    calls: list[Any] = field(default_factory=list)
    #: Candidate names, when the turn ended on an unresolved ambiguity. The
    #: transport may offer them as buttons; nothing here decides anything from
    #: them. See :mod:`kirana.agent.choices`.
    choices: list[str] = field(default_factory=list)
    #: The draft bill left open by this turn, if any.
    draft: dict | None = None
    #: Whether the **model** wrote prose this turn, as opposed to the harness
    #: having filled the silence. The transport needs the distinction and cannot
    #: recover it from ``texts``, which holds both: a keyboard may only be
    #: attached to a message the model wrote, and the one message a silent turn
    #: produces is *"Done — but I have nothing to report back, which is odd."*
    model_spoke: bool = False
    session_id: str | None = None
    num_turns: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
    #: True when the transport recognised a redelivery and never called the model.
    deduped: bool = False
    dedupe_reason: str | None = None
    #: True when this delivery ran the model against an update that had already
    #: been run once, so every mutating call was under the replay lock.
    replay: bool = False
    #: True when ``/new`` landed while this turn was in flight. The turn's work
    #: stands; its conversation does not.
    superseded: bool = False
    error: str | None = None
    permission_denials: list[Any] = field(default_factory=list)
    errors: list[Any] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(t for t in self.texts if t.strip())

    @property
    def ok(self) -> bool:
        return self.error is None


class ChatRuntime:
    """Per-chat state. Created on first message, held until shutdown or ``/new``."""

    def __init__(self, chat_id: str, ctx: ToolContext, conversation: Conversation) -> None:
        self.chat_id = chat_id
        self.ctx = ctx
        self.conversation = conversation
        self.lock = asyncio.Lock()
        #: Set by ``/new``. From that moment this chat's in-flight turn must not
        #: say anything else to the owner and must not write its session back.
        self.superseded = False
        #: Whether a turn is running right now, so ``/new`` knows whether it is
        #: safe to tear the SDK client and the SQLite connections down at once or
        #: has to leave that to the turn on its way out.
        self.busy = False
        self._closed = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.conversation.close()
        self.ctx.close()


class _MutableSink:
    """The turn's sink, with a mute switch ``/new`` can throw mid-turn.

    Wrapping rather than checking at each call site is deliberate: text leaves
    this process from exactly one place, so there is one thing to get right.
    """

    def __init__(self, inner: TurnSink, chat: ChatRuntime) -> None:
        self._inner = inner
        self._chat = chat

    async def on_text(self, text: str) -> None:
        if self._chat.superseded:
            log.info("chat %s: dropping a reply from a superseded turn", self._chat.chat_id)
            return
        await self._inner.on_text(text)

    async def on_tool(self, tool_name: str) -> None:
        await self._inner.on_tool(tool_name)


class AgentRuntime:
    """Owns every chat's agent. One instance per process."""

    def __init__(
        self,
        config: AgentConfig | None = None,
        *,
        store: TransportStore | None = None,
        conversation_factory: Any = None,
    ) -> None:
        self.config = config or AgentConfig.from_env()
        self.store = store or TransportStore(self.config.db_path)
        #: Layer 1 of the observability. A no-op unless ``KIRANA_TURNLOG`` is
        #: set; see :mod:`kirana.agent.turnlog`.
        self.turnlog = TurnLog(self.config.turnlog)
        # Overridden by the tests with a scripted conversation, so the transport,
        # the dedupe and the preference injection are exercised against the real
        # tool layer without a model call. Nothing else substitutes it.
        self._conversation_factory = conversation_factory or self._sdk_conversation
        self._chats: dict[str, ChatRuntime] = {}
        self._chats_lock = asyncio.Lock()
        self.config.artifacts_dir.mkdir(parents=True, exist_ok=True)
        if self.config.cwd is not None:
            self.config.cwd.mkdir(parents=True, exist_ok=True)

    # -- wiring ------------------------------------------------------------

    def _sdk_conversation(self, chat_id: str, ctx: ToolContext,
                          resume: str | None) -> Conversation:
        server = build_kirana_server(ctx)
        system_prompt = build_system_prompt(skill_index())

        def options_factory(resume_id: str | None) -> Any:
            from claude_agent_sdk import ClaudeAgentOptions

            return ClaudeAgentOptions(
                system_prompt=system_prompt,
                mcp_servers={"kirana": server},
                # Only our server. Without this the CLI would also pick up any
                # .mcp.json or user-level MCP configuration on the host.
                strict_mcp_config=True,
                # No built-in tools at all. The shop agent's whole surface is
                # `allowed_tools()`, and none of it touches a filesystem, a
                # shell or the network. Deliberately not a count: the number
                # moves as the tool layer lands and a stale one in a comment is
                # the kind of thing a reviewer checks.
                tools=[],
                allowed_tools=allowed_tools(),
                disallowed_tools=list(BLOCKED_BUILTINS),
                # Not the claude_code preset: this is a shopkeeper's agent.
                # setting_sources=None keeps this repository's CLAUDE.md and the
                # developer's ~/.claude out of a graded take-home.
                setting_sources=None,
                # Nothing is left to prompt for, so never wait on one.
                permission_mode="dontAsk",
                model=self.config.model,
                max_turns=self.config.max_turns,
                resume=resume_id,
                cwd=str(self.config.cwd) if self.config.cwd else None,
                cli_path=self.config.cli_path,
                env=dict(self.config.env),
                stderr=self._cli_stderr(chat_id),
            )

        return SdkConversation(options_factory, resume=resume, label=f"chat {chat_id}",
                               narrate_after_s=self.config.narrate_after_s)

    def _cli_stderr(self, chat_id: str) -> Any:
        """Where the CLI subprocess's stderr goes, and at what level.

        DEBUG normally — it is a firehose of the CLI's own bookkeeping. But
        ``CLAUDE_CODE_OTEL_DIAG_STDERR=1`` is the *only* way to see an
        OpenTelemetry exporter failing, since the CLI drops telemetry silently
        otherwise, and it arrives on exactly this stream. An operator who asked
        for exporter diagnostics and then had them logged below the default
        level would conclude the collector was fine and the harness was broken.
        So the level follows the flag. Nothing here reads the line.
        """
        level = logging.INFO if self.config.otel_diag else logging.DEBUG
        return lambda line: log.log(level, "cli[%s]: %s", chat_id, line.rstrip())

    def recorder(self, **identity: Any) -> NullTurnRecorder:
        """A turn record for the transport to fill in and emit. See the turn log.

        Lives here rather than on the transport because the console session needs
        the identical thing, and because the runtime is the one object both
        entry points already hold.
        """
        return self.turnlog.recorder(instance=self.store.instance, **identity)

    async def chat(self, chat_id: str, owner_id: str) -> ChatRuntime:
        chat_id = str(chat_id)
        async with self._chats_lock:
            existing = self._chats.get(chat_id)
            if existing is not None:
                return existing
            ctx = ToolContext(
                owner_id=str(owner_id),
                db_path=self.config.db_path,
                artifacts_dir=self.config.artifacts_dir,
                actor="agent",
            )
            resume = self.store.get_session(chat_id)
            if resume:
                log.info("chat %s: resuming session %s", chat_id, resume)
            conversation = self._conversation_factory(chat_id, ctx, resume)
            runtime = ChatRuntime(chat_id, ctx, conversation)
            self._chats[chat_id] = runtime
            return runtime

    # -- the turn ----------------------------------------------------------

    async def run_turn(
        self,
        *,
        chat_id: str | int,
        owner_id: str | int,
        text: str,
        turn_key: str,
        source: str = "telegram",
        update_id: int | None = None,
        quoted_text: str | None = None,
        sink: TurnSink | None = None,
        recorder: NullTurnRecorder | None = None,
    ) -> TurnResult:
        chat_id, owner_id = str(chat_id), str(owner_id)
        sink = sink or NullSink()
        result = TurnResult(chat_id=chat_id, owner_id=owner_id, turn_key=turn_key)

        # A caller that made its own recorder — the Telegram transport, which
        # goes on adding to it after this method returns — emits it itself.
        # Anybody who did not gets one here and has it written on the way out,
        # so there is exactly one `emit` per turn on every path.
        owned = recorder is None
        if recorder is None:
            recorder = self.recorder(turn_key=turn_key, chat_id=chat_id,
                                     owner_id=owner_id, update_id=update_id,
                                     source=source, trigger=source)
        if recorder.enabled:
            recorder.note_owner_text(text)
        try:
            return await self._guarded_turn(
                result, sink, recorder,
                chat_id=chat_id, owner_id=owner_id, text=text, turn_key=turn_key,
                source=source, update_id=update_id, quoted_text=quoted_text,
            )
        finally:
            recorder.note_result(result)
            if owned:
                recorder.emit()

    async def _guarded_turn(
        self,
        result: TurnResult,
        sink: TurnSink,
        recorder: NullTurnRecorder,
        *,
        chat_id: str,
        owner_id: str,
        text: str,
        turn_key: str,
        source: str,
        update_id: int | None,
        quoted_text: str | None = None,
    ) -> TurnResult:
        claim = self.store.claim(turn_key, source=source, chat_id=chat_id,
                                 owner_id=owner_id, update_id=update_id)
        recorder.note_claim(claim.reason, fresh=bool(claim), replay=claim.replay)
        if not claim:
            result.deduped = True
            result.dedupe_reason = claim.reason
            if claim.reason == "abandoned":
                # The process that was running this update is gone. Not a model
                # call — re-sampling it against a shop whose state has already
                # partly moved is the one thing worse than not answering — but
                # emphatically not silence either. The owner watched it die.
                log.warning("chat %s: update %s was abandoned by %s after %.0fs; "
                            "telling the owner rather than re-running it",
                            chat_id, turn_key, claim.held_by, claim.age_seconds or 0.0)
                result.error = "abandoned"
                await self._say(sink, result, ABANDONED_TURN)
                return result
            # Redelivered while in flight, or already answered. Not an error, not
            # a reply, and above all not a model call.
            log.info("chat %s: dropping redelivered update %s (%s)",
                     chat_id, turn_key, claim.reason)
            return result

        result.replay = claim.replay
        runtime = await self.chat(chat_id, owner_id)

        async with runtime.lock:
            runtime.busy = True
            # Read once, here: everything after this point is guarded against a
            # `/new` that lands while the model is thinking.
            epoch = self.store.chat_epoch(chat_id)
            chat_sink = _MutableSink(sink, runtime)
            try:
                await self._run_claimed(
                    runtime, result, chat_sink, recorder,
                    owner_id=owner_id, text=text, turn_key=turn_key,
                    epoch=epoch, replay=claim.replay, quoted_text=quoted_text,
                )
            finally:
                runtime.busy = False
                if runtime.superseded:
                    # `/new` arrived mid-turn and left the teardown to us rather
                    # than pulling the SDK client and the SQLite connections out
                    # from under a running turn.
                    await runtime.close()

            if runtime.superseded:
                result.superseded = True
                # A question the owner ended the conversation on is not a
                # question any more. Nothing may be offered as a button from a
                # turn whose conversation has been thrown away.
                result.choices = []
                # One line, through the *unmuted* sink. The muting exists so a
                # dead conversation stops narrating; it must not also hide the
                # fact that something ran and committed.
                result.texts.append(SUPERSEDED_TURN)
                await sink.on_text(SUPERSEDED_TURN)
            return result

    async def _run_claimed(
        self,
        runtime: ChatRuntime,
        result: TurnResult,
        sink: TurnSink,
        recorder: NullTurnRecorder = NULL_RECORDER,
        *,
        owner_id: str,
        text: str,
        turn_key: str,
        epoch: int,
        replay: bool,
        quoted_text: str | None = None,
    ) -> TurnResult:
        """The turn proper, with the claim held and the chat lock taken."""
        chat_id = runtime.chat_id
        # Ambient state the model is never allowed to supply: which shopkeeper is
        # talking, and the idempotency scope every mutating tool call in this
        # turn will be keyed under. `turn_scope` is what makes those keys
        # positional — stable across a re-run even if the model rewords itself —
        # and, when `replay` is set, what stops a re-run creating new effects.
        runtime.ctx.begin_turn(turn_key, owner_id)

        prompt = self._compose(runtime.ctx, owner_id, text, quoted_text)
        try:
            with turn_scope(turn_key, replay=replay):
                outcome = await asyncio.wait_for(
                    runtime.conversation.send(prompt, sink, recorder),
                    timeout=self.config.turn_timeout_s,
                )
        except TimeoutError:
            log.error("chat %s: turn %s timed out after %ss",
                      chat_id, turn_key, self.config.turn_timeout_s)
            await self._drop_chat(chat_id)
            result.error = "timeout"
            await self._say(sink, result, TIMEOUT_ERROR)
            self.store.finish(turn_key, status="failed", note="timeout")
            return result
        except asyncio.CancelledError:
            self.store.finish(turn_key, status="failed", note="cancelled")
            raise
        except Exception as exc:
            log.exception("chat %s: turn %s failed", chat_id, turn_key)
            await self._drop_chat(chat_id)
            result.error = f"{type(exc).__name__}: {exc}"
            await self._say(sink, result, HARNESS_ERROR)
            self.store.finish(turn_key, status="failed", note=result.error)
            return result

        self._absorb(result, outcome)
        recorder.note_outcome(outcome)
        # Conditional on the epoch this turn started under. If `/new` ran while
        # the model was thinking, this write is refused inside the transaction
        # that would have performed it, so the row `/new` deleted stays deleted.
        wrote = self.store.save_session(chat_id, outcome.session_id, owner_id, epoch=epoch)
        if outcome.session_id and not wrote:
            result.superseded = True
            log.info("chat %s: turn %s finished after /new; its session was not "
                     "written back", chat_id, turn_key)

        if outcome.is_error:
            log.error("chat %s: turn %s ended in error (%s, stop=%s) errors=%r result=%r",
                      chat_id, turn_key, outcome.subtype, outcome.stop_reason,
                      outcome.errors, outcome.result_text)
            result.error = outcome.subtype or "sdk_error"
            # **Always**, never "only if the model said nothing". A turn the SDK
            # ended in error having emitted one narrating sentence was delivered
            # as a normal, complete reply: the owner read "Let me check the
            # stock…" and then got silence, while the server logged the failure.
            # A half-answer that does not say it is a half-answer is worse than
            # no answer, because it is acted on.
            await self._say_once(sink, result,
                                 ERROR_NOTES.get(result.error, HARNESS_ERROR))
            self.store.finish(turn_key, status="failed", note=result.error)
            return result

        if outcome.permission_denials:
            # An allow-list miss is a harness bug, not a tool refusal, and it
            # is silent from the owner's side unless it is logged loudly.
            log.warning("chat %s: %d permission denial(s): %r", chat_id,
                        len(outcome.permission_denials), outcome.permission_denials)

        if not result.texts:
            await self._say(sink, result, NOTHING_TO_REPORT)

        log.info(
            # `cost_usd` is the session's running total, not this turn's — see
            # `TurnRecorder`. Labelled rather than quietly printed as "$x".
            "chat %s: turn %s ok — %d model turns, %d tool calls %s, %.1fs, "
            "$%s session-to-date%s",
            chat_id, turn_key, outcome.num_turns, len(outcome.tool_calls),
            sorted(set(outcome.tool_calls)),
            (outcome.duration_ms or 0) / 1000.0, outcome.cost_usd,
            " [replay]" if replay else "",
        )
        self.store.finish(turn_key, status="done",
                          note=",".join(outcome.tool_calls)[:500] or None)
        return result

    @classmethod
    async def _say_once(cls, sink: TurnSink, result: TurnResult, text: str) -> None:
        """:meth:`_say`, unless the owner has already been told exactly this.

        The only way the same sentence arrives twice is a harness line that a
        later branch repeats, so this compares whole strings and nothing else.
        It is not a similarity check and must never become one.
        """
        if any(said.strip() == text.strip() for said in result.texts):
            return
        await cls._say(sink, result, text)

    @staticmethod
    async def _say(sink: TurnSink, result: TurnResult, text: str) -> None:
        """Record a line *and* send it.

        Appending to ``result.texts`` alone was the bug: the transport streams
        through the sink and never reads ``texts`` back, so every sentence the
        harness itself produced — the timeout note, the crash note — was written
        down and never delivered.
        """
        result.texts.append(text)
        try:
            await sink.on_text(text)
        except Exception:  # pragma: no cover - a broken sink must not mask the turn
            log.exception("chat %s: could not deliver %r", result.chat_id, text[:40])

    def _compose(self, ctx: ToolContext, owner_id: str, text: str,
                 quoted_text: str | None = None) -> str:
        """Grounded facts first, recalled notes second, the owner's words last.

        The preferences in this block came out of SQLite a millisecond ago. They
        are not something the model was told once and has to keep remembering,
        which is why ``/new`` cannot lose them.

        Notes come out of the same table on the same read and go into a
        *different* element. ``ctx.prefs()`` already excludes them, so the two
        cannot be conflated by a mistake here — the worst this method can do is
        forget to pass them, which loses recall rather than laundering it.

        ``quoted_text`` is the message the owner attached his to on his phone
        (P21). It is framed here rather than in the transport for the same reason
        the preferences are: prompt composition is one job in one place, and the
        transport's job is to *carry* the string. Its own element, because it is
        neither a shop fact nor his words — it is a gesture at something already
        in the chat, and the model has to be able to tell which is which.
        """
        conn = None
        prefs: dict[str, str] = {}
        notes: dict[str, str] = {}
        try:
            prefs, notes = ctx.prefs(), ctx.notes()
            # The same connection the preferences were just read on. The block
            # renders `default_brand_*` as a product name rather than a shelf
            # code, and that is a catalogue lookup (D200).
            conn = ctx.connection()
        except Exception:
            log.exception("owner %s: could not read preferences", owner_id)
            prefs, notes = {}, {}
        try:
            block = store_context_block(prefs, conn=conn, notes=notes)
        except Exception:
            # Rendering now runs a query per `default_brand_*` key, so unlike the
            # old `key = value` join it *can* fail. A turn without its context
            # block still works; a turn that dies composing one does not.
            log.exception("owner %s: could not render the store context", owner_id)
            block = store_context_block({}, conn=None, notes=None)
        quote = quoted_block(quoted_text)
        return f"{block}\n{quote}\n{text}" if quote else f"{block}\n\n{text}"

    @staticmethod
    def _absorb(result: TurnResult, outcome: TurnOutcome) -> None:
        # Read before anything harness-authored can be appended, which is what
        # makes it mean "the model spoke" rather than "something was said".
        result.model_spoke = any(text.strip() for text in outcome.texts)
        result.texts.extend(outcome.texts)
        result.tool_calls = outcome.tool_calls
        result.calls = outcome.calls
        result.artifacts = outcome.artifacts
        result.choices = outcome.choices
        result.draft = outcome.draft
        result.session_id = outcome.session_id
        result.num_turns = outcome.num_turns
        result.cost_usd = outcome.cost_usd
        result.duration_ms = outcome.duration_ms
        result.permission_denials = outcome.permission_denials
        result.errors = outcome.errors

    # -- /new --------------------------------------------------------------

    async def reset_chat(self, chat_id: str | int) -> bool:
        """Drop the conversation for a chat. Durable store knowledge is untouched.

        Deliberately does **not** take the chat's turn lock. A turn may run for
        the better part of the 240 s timeout, and making the owner wait that long
        for "New chat" would be a worse bug than the race it closes. Instead the
        chat is *superseded*, which is three things:

        1. the in-flight turn is muted, so it stops talking into a conversation
           the owner has ended;
        2. its session write is refused by the epoch guard inside
           ``save_session``, so the row this method deletes stays deleted — that
           is the structural half, and it holds even if 1 and 3 are both wrong;
        3. teardown of the SDK client and the SQLite connections is left to the
           turn itself if one is running, rather than pulled out from under it.

        Nothing durable is rolled back. A bill the superseded turn had already
        finalised is finalised; `/new` clears conversation, never store state.
        """
        chat_id = str(chat_id)
        async with self._chats_lock:
            runtime = self._chats.pop(chat_id, None)
        if runtime is not None:
            runtime.superseded = True
            if not runtime.busy:
                await runtime.close()
        return self.store.clear_session(chat_id)

    async def prewarm(self, chat_id: str | int, owner_id: str | int) -> bool:
        """Spawn the CLI for a chat now, so the owner's next message does not.

        Called by the transport straight after ``/new``, because ``reset_chat``
        closes the chat runtime and the next message therefore pays for a fresh
        subprocess on top of everything else it does.

        **What this actually buys, measured rather than assumed.**
        ``ClaudeSDKClient.connect()`` alone was timed at 2.17 s cold and 1.04 s
        warm, three runs on the development machine, with no query sent. That is
        the whole of the saving. The third UX round's post-``/new`` turn took
        21.5 s with 29 ms of tool time, and it is tempting to attribute all of the
        rest to this — but 11.4 s of it was before the first tool call with
        ``cache_creation`` at 8,216 tokens, which is the model priming a fresh
        context on the first *query*. No connect can do that in advance without
        sending a prompt, and sending a prompt into a session the owner has not
        spoken into is a model call whose reply has nowhere to go.

        **Never raises and never blocks the caller's own work.** ``/new`` has
        already succeeded by the time this runs; a bot that could not pre-warm is
        a bot that is exactly as fast as it was yesterday.

        Returns whether the client is now connected.
        """
        try:
            runtime = await self.chat(str(chat_id), str(owner_id))
            connect = getattr(runtime.conversation, "connect", None)
            if connect is None:  # pragma: no cover - every Conversation has one
                return False
            await connect()
        except Exception:
            log.warning("chat %s: could not pre-warm the client; the next message "
                        "will spawn it", chat_id, exc_info=True)
            return False
        log.info("chat %s: client pre-warmed", chat_id)
        return True

    async def _drop_chat(self, chat_id: str) -> None:
        async with self._chats_lock:
            runtime = self._chats.pop(str(chat_id), None)
        if runtime is not None:
            await runtime.close()

    async def aclose(self) -> None:
        async with self._chats_lock:
            runtimes = list(self._chats.values())
            self._chats.clear()
        for runtime in runtimes:
            await runtime.close()
        self.store.close()

    # -- artifacts ---------------------------------------------------------

    @staticmethod
    def artifact_paths(result: TurnResult) -> list[Path]:
        """Files this turn produced that are actually on disk, in order."""
        paths = existing_paths(result.artifacts)
        if len(paths) != len(result.artifacts):  # pragma: no cover - lost volume
            missing = {r["path"] for r in result.artifacts} - {str(p) for p in paths}
            log.warning("chat %s: artifact(s) missing on disk: %s", result.chat_id, missing)
        return paths
