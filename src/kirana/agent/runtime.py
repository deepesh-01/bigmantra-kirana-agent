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
   never becomes a second turn.
2. **Ground it.** ``ToolContext.begin_turn`` puts the turn key and the owner id
   where the tools will find them, and the owner's standing preferences are read
   out of ``owner_prefs`` and prepended as fenced context.
3. **Run it**, with a wall-clock ceiling and a sink that emits text as it lands.
4. **Collect what came out.** Assistant text, and any artifact records the
   document tools put in their results (see :mod:`kirana.agent.artifacts`).

State per chat: one :class:`~kirana.tools.context.ToolContext`, one in-process
MCP server bound to it, one :class:`~kirana.agent.conversation.Conversation`, one
lock. Two chats therefore run concurrently and two turns in one chat serialise —
which is the behaviour a shop wants, since the second message in a chat is
usually about the bill the first one opened.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..tools import ToolContext
from ..tools.registry import allowed_tools, build_kirana_server
from ..tools.skills import skill_index
from .artifacts import existing_paths
from .config import BLOCKED_BUILTINS, AgentConfig
from .conversation import Conversation, NullSink, SdkConversation, TurnOutcome, TurnSink
from .prompt import build_system_prompt, store_context_block
from .store import TransportStore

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
    session_id: str | None = None
    num_turns: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
    #: True when the transport recognised a redelivery and never called the model.
    deduped: bool = False
    dedupe_reason: str | None = None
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

    async def close(self) -> None:
        await self.conversation.close()
        self.ctx.close()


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
                # No built-in tools at all. The shop agent has 27 tools and none
                # of them touch a filesystem, a shell or the network.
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
                stderr=lambda line: log.debug("cli[%s]: %s", chat_id, line.rstrip()),
            )

        return SdkConversation(options_factory, resume=resume, label=f"chat {chat_id}")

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
        sink: TurnSink | None = None,
    ) -> TurnResult:
        chat_id, owner_id = str(chat_id), str(owner_id)
        sink = sink or NullSink()
        result = TurnResult(chat_id=chat_id, owner_id=owner_id, turn_key=turn_key)

        claim = self.store.claim(turn_key, source=source, chat_id=chat_id,
                                 owner_id=owner_id, update_id=update_id)
        if not claim:
            # Redelivered. Not an error, not a reply, and above all not a model
            # call: the owner already has the answer to this message.
            log.info("chat %s: dropping redelivered update %s (%s)",
                     chat_id, turn_key, claim.reason)
            result.deduped = True
            result.dedupe_reason = claim.reason
            return result

        runtime = await self.chat(chat_id, owner_id)

        async with runtime.lock:
            # Ambient state the model is never allowed to supply: which shopkeeper
            # is talking, and the idempotency scope every mutating tool call in
            # this turn will be keyed under.
            runtime.ctx.begin_turn(turn_key, owner_id)

            prompt = self._compose(runtime.ctx, owner_id, text)
            try:
                outcome = await asyncio.wait_for(
                    runtime.conversation.send(prompt, sink),
                    timeout=self.config.turn_timeout_s,
                )
            except TimeoutError:
                log.error("chat %s: turn %s timed out after %ss",
                          chat_id, turn_key, self.config.turn_timeout_s)
                await self._drop_chat(chat_id)
                result.error = "timeout"
                result.texts.append(TIMEOUT_ERROR)
                self.store.finish(turn_key, status="failed", note="timeout")
                return result
            except asyncio.CancelledError:
                self.store.finish(turn_key, status="failed", note="cancelled")
                raise
            except Exception as exc:
                log.exception("chat %s: turn %s failed", chat_id, turn_key)
                await self._drop_chat(chat_id)
                result.error = f"{type(exc).__name__}: {exc}"
                result.texts.append(HARNESS_ERROR)
                self.store.finish(turn_key, status="failed", note=result.error)
                return result

            self._absorb(result, outcome)
            self.store.save_session(chat_id, outcome.session_id, owner_id)

            if outcome.is_error:
                log.error("chat %s: turn %s ended in error (%s, stop=%s) errors=%r",
                          chat_id, turn_key, outcome.subtype, outcome.stop_reason,
                          outcome.errors)
                if not result.texts:
                    result.texts.append(HARNESS_ERROR)
                result.error = outcome.subtype or "sdk_error"
                self.store.finish(turn_key, status="failed", note=result.error)
                return result

            if outcome.permission_denials:
                # An allow-list miss is a harness bug, not a tool refusal, and it
                # is silent from the owner's side unless it is logged loudly.
                log.warning("chat %s: %d permission denial(s): %r", chat_id,
                            len(outcome.permission_denials), outcome.permission_denials)

            if not result.texts:
                result.texts.append(
                    "Done — but I have nothing to report back, which is odd. "
                    "Ask me to read the current state."
                )

            log.info(
                "chat %s: turn %s ok — %d model turns, %d tool calls %s, %.1fs, $%s",
                chat_id, turn_key, outcome.num_turns, len(outcome.tool_calls),
                sorted(set(outcome.tool_calls)),
                (outcome.duration_ms or 0) / 1000.0, outcome.cost_usd,
            )
            self.store.finish(turn_key, status="done",
                              note=",".join(outcome.tool_calls)[:500] or None)
            return result

    def _compose(self, ctx: ToolContext, owner_id: str, text: str) -> str:
        """Grounded facts first, the owner's words last and verbatim.

        The preferences in this block came out of SQLite a millisecond ago. They
        are not something the model was told once and has to keep remembering,
        which is why ``/new`` cannot lose them.
        """
        try:
            prefs = ctx.prefs()
        except Exception:
            log.exception("owner %s: could not read preferences", owner_id)
            prefs = {}
        return f"{store_context_block(prefs, owner_id=owner_id)}\n\n{text}"

    @staticmethod
    def _absorb(result: TurnResult, outcome: TurnOutcome) -> None:
        result.texts.extend(outcome.texts)
        result.tool_calls = outcome.tool_calls
        result.artifacts = outcome.artifacts
        result.session_id = outcome.session_id
        result.num_turns = outcome.num_turns
        result.cost_usd = outcome.cost_usd
        result.duration_ms = outcome.duration_ms
        result.permission_denials = outcome.permission_denials
        result.errors = outcome.errors

    # -- /new --------------------------------------------------------------

    async def reset_chat(self, chat_id: str | int) -> bool:
        """Drop the conversation for a chat. Durable store knowledge is untouched.

        Two things happen and nothing else: the live SDK client is disconnected,
        and one row is deleted from ``agent_sessions``. The ``ToolContext`` — and
        therefore the owner id and the database — is rebuilt on the next message.
        """
        chat_id = str(chat_id)
        await self._drop_chat(chat_id)
        return self.store.clear_session(chat_id)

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
