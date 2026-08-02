"""The seam between "a conversation with a model" and everything around it.

The runtime above this module does not import ``claude_agent_sdk``. It talks to
a :class:`Conversation`: send text, get back an outcome. There is exactly one
production implementation, :class:`SdkConversation`, and the tests substitute a
scripted one so the transport, the dedupe, the session bookkeeping and the
preference injection can be exercised deterministically against the *real* tool
layer without a model call.

That is the only reason the seam exists. It is emphatically **not** a place to
put orchestration: :class:`SdkConversation` hands the whole turn to
``ClaudeSDKClient`` and does nothing but relay messages back. Observe → reason →
act → feed the result back → continue happens inside the SDK, which is the point
of choosing it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .artifacts import artifact_records, dedupe_records
from .choices import ChoiceTracker, draft_summary

__all__ = ["Conversation", "SdkConversation", "ToolCall", "TurnOutcome", "TurnSink"]

log = logging.getLogger(__name__)


@dataclass
class ToolCall:
    """One tool call as the *model* experienced it, result included.

    ``TurnOutcome.tool_calls`` has only ever carried names, which answers "what
    did it do" and not "how long did it take" or "did it come back a no". Both of
    those were reconstructed by hand from the server log in every UX round so
    far, and the second one — the refusal **code** — is the single most useful
    fact about a turn that went sideways.

    ``duration_ms`` is measured between the ``tool_use`` block arriving on the
    stream and its matching ``tool_result`` arriving. That is tool execution plus
    the CLI's own IPC, not a stopwatch inside the tool, and it is deliberately
    the outer number: what a slow turn costs the owner includes the pipe.

    A call with ``duration_ms is None`` never came back — the turn timed out or
    was cancelled while it was running. That is a real state and it is left
    visible rather than defaulted to zero.
    """

    name: str
    #: Milliseconds from the start of the turn to this call being issued.
    started_ms: int
    duration_ms: int | None = None
    #: ``True``/``False`` from the envelope's ``ok``; ``None`` when no envelope
    #: could be read, which means the tool raised rather than refused.
    ok: bool | None = None
    #: ``refusal.code`` — the code, never the message.
    code: str | None = None
    #: The envelope said this was the stored result of an earlier identical call.
    replayed: bool = False


def _call_outcome(payloads: list[Any]) -> tuple[bool | None, str | None, bool]:
    """``(ok, refusal code, replayed)`` from the envelopes in one tool result.

    A tool returns exactly one envelope, so the first decodable dict wins.
    Anything else — a raised exception rendered as prose, an empty block —
    yields ``(None, None, False)``, which reads in the log as "came back, but
    not as an envelope" and is distinguishable from both a success and a refusal.
    """
    for payload in payloads:
        if not isinstance(payload, dict) or "ok" not in payload:
            continue
        refusal = payload.get("refusal")
        code = refusal.get("code") if isinstance(refusal, dict) else None
        return bool(payload.get("ok")), (str(code) if code else None), \
            bool(payload.get("replayed"))
    return None, None, False


def _decode(item: Any) -> Any:
    """A tool result as data, whether it arrived as JSON text or as a dict."""
    if isinstance(item, str):
        try:
            return json.loads(item)
        except (TypeError, ValueError):
            return None
    return item


def _payloads_in_block(block: Any) -> list[Any]:
    """The decoded envelopes inside one ``ToolResultBlock``, whichever shape it has.

    Decoding happens once and everything downstream — artifacts, ambiguity
    candidates, the draft view — reads the same decoded object, so the three
    cannot disagree about what a tool returned.
    """
    content = block.content
    if isinstance(content, str):
        decoded = _decode(content)
        return [decoded] if decoded is not None else []
    if not isinstance(content, list):
        return []
    out: list[Any] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            decoded = _decode(str(item.get("text", "")))
        else:
            decoded = item
        if decoded is not None:
            out.append(decoded)
    return out


@dataclass
class TurnOutcome:
    """Everything one owner message produced, from the model's side.

    Deliberately includes the diagnostics ``ResultMessage`` carries — a turn that
    cost four rupees, ran nineteen model turns and hit two permission denials is
    a turn worth being able to explain after the fact.
    """

    texts: list[str] = field(default_factory=list)
    #: ``ResultMessage.result`` verbatim, whether or not it was said to the
    #: owner. Kept separate from :attr:`texts` because those two answer
    #: different questions: ``texts`` is *what the owner has been told*, and on
    #: an error turn this is an SDK diagnostic that the runtime deliberately
    #: does not read out. Conflating them is what made a truncated turn look
    #: like a complete one — see :class:`~kirana.agent.runtime.AgentRuntime`.
    result_text: str | None = None
    tool_calls: list[str] = field(default_factory=list)
    #: The same calls with their timing and their result. Kept alongside
    #: ``tool_calls`` rather than replacing it because a dozen call sites and
    #: tests read the plain list of names, and because the two answer different
    #: questions — see :class:`ToolCall`.
    calls: list[ToolCall] = field(default_factory=list)
    #: Artifact records scraped out of the tool results. See
    #: :mod:`kirana.agent.artifacts` for why they come from there.
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    #: Candidate names from the one ambiguity the turn ended on, if it ended on
    #: one. Read out of the **last** tool result only: if the model resolved the
    #: ambiguity it went on to call something else, so the ambiguous block is no
    #: longer last. See :mod:`kirana.agent.choices`.
    choices: list[str] = field(default_factory=list)
    #: The draft bill this turn left open, or a ``closed`` marker, or ``None``.
    draft: dict[str, Any] | None = None
    session_id: str | None = None
    num_turns: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
    #: ``ResultMessage.duration_api_ms`` — how much of ``duration_ms`` was spent
    #: waiting on the Anthropic API rather than running tools. The difference
    #: between the two is the part of a slow turn this repository can fix.
    duration_api_ms: int | None = None
    #: ``ResultMessage.usage`` verbatim. Read for token counts by the turn log;
    #: nothing else in the harness looks at it.
    usage: dict[str, Any] | None = None
    is_error: bool = False
    stop_reason: str | None = None
    subtype: str | None = None
    permission_denials: list[Any] = field(default_factory=list)
    errors: list[Any] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(t for t in self.texts if t.strip())


class TurnSink(Protocol):
    """Where a turn's output goes as it is produced, rather than at the end.

    A bill for five items takes several tool calls and can run for the better
    part of a minute. On a turn that long, buffering everything until the end is
    what makes a bot look hung — so text is released here as soon as the turn
    passes ``narrate_after_s``.

    On a turn *shorter* than that, which the live run measured as most of them,
    the opposite is true: releasing at every tool boundary put the model's
    scratchpad on the owner's phone and split one thought across two bubbles.
    So the release is on the clock, and :meth:`on_tool` — which fires either way
    — is what keeps a fast turn legible, through the typing indicator and the
    progress note rather than through prose.
    """

    async def on_text(self, text: str) -> None: ...

    async def on_tool(self, tool_name: str) -> None: ...


class NullSink:
    async def on_text(self, text: str) -> None:
        return None

    async def on_tool(self, tool_name: str) -> None:
        return None


class Conversation(Protocol):
    """One chat's ongoing exchange with the model."""

    @property
    def session_id(self) -> str | None: ...

    async def connect(self) -> None: ...

    async def send(self, text: str, sink: TurnSink,
                   recorder: Any = None) -> TurnOutcome: ...

    async def close(self) -> None: ...


class SdkConversation:
    """``ClaudeSDKClient``, connected lazily and kept alive for the chat.

    Connecting spawns the ``claude`` CLI subprocess, which costs a second or two,
    so the client is created on the first message and held. If this process
    restarts, the next message reconnects with ``resume=<stored session id>`` and
    the owner's conversation carries on where it left off.

    **Connecting is behind a lock**, and that is not defensive tidiness — it is
    what makes :meth:`~kirana.agent.runtime.AgentRuntime.prewarm` safe. Since
    ``/new`` closes the client, the next message pays the spawn again, so the
    transport fires a background connect the moment it prints the reset notice.
    If the owner types immediately, two coroutines reach :meth:`_ensure_client`
    with ``_client`` still ``None``, and without the lock both would spawn a CLI:
    one gets used, the other is orphaned with its subprocess still running. The
    lock makes the second one wait for the first and take its client.
    """

    def __init__(
        self,
        options_factory: Callable[[str | None], Any],
        *,
        resume: str | None = None,
        label: str = "chat",
        narrate_after_s: float = 8.0,
    ) -> None:
        self._options_factory = options_factory
        self._resume = resume
        self._label = label
        self._client: Any = None
        self._session_id: str | None = resume
        #: See :attr:`kirana.agent.config.AgentConfig.narrate_after_s`.
        self._narrate_after_s = narrate_after_s
        #: Held across the whole of connect **and** close, so a disconnect can
        #: never land in the middle of a spawn.
        self._client_lock = asyncio.Lock()
        #: How many CLI subprocesses this conversation has spawned. Read by the
        #: test that drives a pre-warm and a real turn into each other.
        self.connects = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def connect(self) -> None:
        """Spawn the CLI now rather than on the owner's next message.

        Deliberately does **not** send a prompt. A prompt would be a real model
        call against a session the owner has not spoken into, and its reply would
        have nowhere to go.
        """
        await self._ensure_client()

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            # Re-checked inside the lock: whoever held it may have been another
            # caller doing exactly this.
            if self._client is not None:
                return self._client
            self.connects += 1
            self._client = await self._spawn()
            return self._client

    async def _spawn(self) -> Any:
        from claude_agent_sdk import ClaudeSDKClient

        try:
            client = ClaudeSDKClient(options=self._options_factory(self._resume))
            await client.connect()
        except Exception:
            if self._resume is None:
                raise
            # A stored session id that the CLI can no longer find — the config
            # directory was wiped, or the session aged out. Losing the history is
            # survivable; refusing to answer the owner is not. Durable state is
            # in SQLite either way, so a fresh session is a cosmetic loss.
            log.warning("%s: could not resume session %s; starting fresh",
                        self._label, self._resume, exc_info=True)
            self._resume = None
            self._session_id = None
            client = ClaudeSDKClient(options=self._options_factory(None))
            await client.connect()
        return client

    async def send(self, text: str, sink: TurnSink,
                   recorder: Any = None) -> TurnOutcome:
        from claude_agent_sdk import (
            AssistantMessage,
            RateLimitEvent,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        client = await self._ensure_client()
        outcome = TurnOutcome(session_id=self._session_id)
        pending: list[str] = []
        started = time.monotonic()
        #: Every tool result of the turn is offered to this, in order. See
        #: :class:`~kirana.agent.choices.ChoiceTracker` for why the last result
        #: alone was the wrong place to look.
        tracker = ChoiceTracker()
        #: ``tool_use_id`` → the record it will complete. The id is the only
        #: thing tying a result back to its call: results arrive in their own
        #: messages and a turn can have several calls open at once.
        open_calls: dict[str, ToolCall] = {}
        # Handed over *before* the first call, and by reference. The recorder
        # reads it at the end — including at the end of a turn that timed out,
        # where no `TurnOutcome` is ever produced. See `TurnRecorder.attach_calls`.
        if recorder is not None:
            recorder.attach_calls(outcome.calls)

        async def flush() -> None:
            if not pending:
                return
            chunk = "\n\n".join(part for part in pending if part.strip()).strip()
            pending.clear()
            if chunk:
                outcome.texts.append(chunk)
                await sink.on_text(chunk)

        def slow_enough_to_narrate() -> bool:
            """Whether held text should be released now, on the clock alone.

            This is the whole of P1 and it is deliberately this small. It reads
            no message, inspects no tool name and consults no model output. The
            only input is how long the owner has already been waiting.
            """
            if self._narrate_after_s < 0:
                return False
            return (time.monotonic() - started) >= self._narrate_after_s

        await client.query(text)

        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        pending.append(block.text)
                    elif isinstance(block, ToolUseBlock):
                        # Held, not sent. Text written between two tool calls is
                        # as often the model thinking out loud about SKU codes as
                        # it is a sentence for the owner, and the live run put
                        # both on the shopkeeper's phone. Nothing here may tell
                        # them apart — that would mean reading the text — so the
                        # default is to hold everything until the turn is done
                        # and say it once. A turn that has already run long
                        # enough to feel dead releases instead, because then any
                        # sentence beats silence.
                        if slow_enough_to_narrate():
                            await flush()
                        outcome.tool_calls.append(block.name)
                        call = ToolCall(name=block.name,
                                        started_ms=int((time.monotonic() - started) * 1000))
                        outcome.calls.append(call)
                        open_calls[block.id] = call
                        await sink.on_tool(block.name)
            elif isinstance(message, UserMessage):
                # Tool results come back through the stream as user content.
                # Any artifact record in one is a file the transport should send.
                for block in message.content if isinstance(message.content, list) else []:
                    if isinstance(block, ToolResultBlock):
                        payloads = _payloads_in_block(block)
                        call = open_calls.pop(block.tool_use_id, None)
                        if call is not None:
                            call.duration_ms = (
                                int((time.monotonic() - started) * 1000) - call.started_ms)
                            call.ok, call.code, call.replayed = _call_outcome(payloads)
                        for payload in payloads:
                            outcome.artifacts.extend(artifact_records(payload))
                            draft = draft_summary(payload)
                            if draft is not None:
                                outcome.draft = draft
                            tracker.observe(payload)
            elif isinstance(message, ResultMessage):
                self._session_id = message.session_id or self._session_id
                outcome.session_id = self._session_id
                outcome.num_turns = message.num_turns
                outcome.cost_usd = message.total_cost_usd
                outcome.duration_ms = message.duration_ms
                outcome.duration_api_ms = getattr(message, "duration_api_ms", None)
                usage = getattr(message, "usage", None)
                outcome.usage = dict(usage) if isinstance(usage, dict) else None
                outcome.is_error = bool(message.is_error)
                outcome.stop_reason = message.stop_reason
                outcome.subtype = message.subtype
                outcome.permission_denials = list(message.permission_denials or [])
                outcome.errors = list(message.errors or [])
                outcome.result_text = str(message.result) if message.result else None
                if outcome.result_text and not pending and not outcome.texts \
                        and not outcome.is_error:
                    # A clean turn whose final answer arrived only on the result
                    # field. It is queued rather than appended, so it goes out
                    # through `flush` like every other sentence: appending it
                    # straight to `outcome.texts` recorded it as spoken without
                    # ever sending it, and the runtime then saw a non-empty
                    # `texts` and suppressed its own fallback. Silence, twice
                    # over.
                    #
                    # An *error* turn is deliberately excluded. What lands here
                    # then is an SDK diagnostic — "Reached the maximum number of
                    # turns" — and the runtime has a sentence of its own for
                    # that, in the shop's language. Two would be one too many.
                    pending.append(outcome.result_text)
                await flush()
            elif isinstance(message, RateLimitEvent):
                # The CLI emits one of these on most turns with status
                # "allowed"; only a real limit is worth waking anybody for.
                info = message.rate_limit_info
                status = getattr(info, "status", None)
                if status and status != "allowed":
                    log.warning("%s: rate limited (%s, resets_at=%s)", self._label,
                                status, getattr(info, "resets_at", None))
                else:
                    log.debug("%s: rate limit info %r", self._label, info)
            elif isinstance(message, SystemMessage):
                log.debug("%s: system %s %r", self._label, message.subtype, message.data)

        await flush()
        # Deduplicate, do **not** re-scrape. `artifact_records` reads an
        # envelope; these are records it already built, and walking them again
        # rebuilds each one from a shape that no longer has the nested caption
        # material in it. See `dedupe_records`.
        outcome.artifacts = dedupe_records(outcome.artifacts)
        outcome.choices = tracker.choices
        return outcome

    async def close(self) -> None:
        # The same lock the spawn takes. `/new` closes a chat that a background
        # pre-warm may still be connecting; without this, the disconnect would
        # run against `_client is None`, return, and the spawn would then finish
        # and leave a live CLI subprocess with nothing pointing at it.
        async with self._client_lock:
            client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # pragma: no cover - shutdown is best effort
            log.debug("%s: disconnect failed", self._label, exc_info=True)
