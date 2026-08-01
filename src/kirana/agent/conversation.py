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

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .artifacts import artifact_records, records_in_text

__all__ = ["Conversation", "SdkConversation", "TurnOutcome", "TurnSink"]

log = logging.getLogger(__name__)


def _artifacts_in_block(block: Any) -> list[dict[str, Any]]:
    """Artifact records inside one ``ToolResultBlock``, whichever shape it has."""
    content = block.content
    if isinstance(content, str):
        return records_in_text(content)
    if isinstance(content, list):
        found: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                found.extend(records_in_text(str(item.get("text", ""))))
            else:
                found.extend(artifact_records(item))
        return found
    return []


@dataclass
class TurnOutcome:
    """Everything one owner message produced, from the model's side.

    Deliberately includes the diagnostics ``ResultMessage`` carries — a turn that
    cost four rupees, ran nineteen model turns and hit two permission denials is
    a turn worth being able to explain after the fact.
    """

    texts: list[str] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    #: Artifact records scraped out of the tool results. See
    #: :mod:`kirana.agent.artifacts` for why they come from there.
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    session_id: str | None = None
    num_turns: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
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
    part of a minute. Buffering everything until the end is what makes a bot look
    hung, so the runtime pushes each finished piece of assistant text through
    here the moment the model moves on to its next tool call.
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

    async def send(self, text: str, sink: TurnSink) -> TurnOutcome: ...

    async def close(self) -> None: ...


class SdkConversation:
    """``ClaudeSDKClient``, connected lazily and kept alive for the chat.

    Connecting spawns the ``claude`` CLI subprocess, which costs a second or two,
    so the client is created on the first message and held. If this process
    restarts, the next message reconnects with ``resume=<stored session id>`` and
    the owner's conversation carries on where it left off.
    """

    def __init__(
        self,
        options_factory: Callable[[str | None], Any],
        *,
        resume: str | None = None,
        label: str = "chat",
    ) -> None:
        self._options_factory = options_factory
        self._resume = resume
        self._label = label
        self._client: Any = None
        self._session_id: str | None = resume

    @property
    def session_id(self) -> str | None:
        return self._session_id

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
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

        self._client = client
        return client

    async def send(self, text: str, sink: TurnSink) -> TurnOutcome:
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

        async def flush() -> None:
            if not pending:
                return
            chunk = "\n\n".join(part for part in pending if part.strip()).strip()
            pending.clear()
            if chunk:
                outcome.texts.append(chunk)
                await sink.on_text(chunk)

        await client.query(text)

        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        pending.append(block.text)
                    elif isinstance(block, ToolUseBlock):
                        # The model said something and is now going to work:
                        # that sentence is worth sending before the tool runs.
                        await flush()
                        outcome.tool_calls.append(block.name)
                        await sink.on_tool(block.name)
            elif isinstance(message, UserMessage):
                # Tool results come back through the stream as user content.
                # Any artifact record in one is a file the transport should send.
                for block in message.content if isinstance(message.content, list) else []:
                    if isinstance(block, ToolResultBlock):
                        outcome.artifacts.extend(_artifacts_in_block(block))
            elif isinstance(message, ResultMessage):
                await flush()
                self._session_id = message.session_id or self._session_id
                outcome.session_id = self._session_id
                outcome.num_turns = message.num_turns
                outcome.cost_usd = message.total_cost_usd
                outcome.duration_ms = message.duration_ms
                outcome.is_error = bool(message.is_error)
                outcome.stop_reason = message.stop_reason
                outcome.subtype = message.subtype
                outcome.permission_denials = list(message.permission_denials or [])
                outcome.errors = list(message.errors or [])
                if message.result and not outcome.texts:
                    # Some terminal subtypes (budget exhausted, max turns) carry
                    # their explanation only on the result field.
                    outcome.texts.append(str(message.result))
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
        outcome.artifacts = artifact_records(outcome.artifacts)
        return outcome

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # pragma: no cover - shutdown is best effort
            log.debug("%s: disconnect failed", self._label, exc_info=True)
