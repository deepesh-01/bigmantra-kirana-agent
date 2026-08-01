"""The same agent, driven from a terminal.

Not a second implementation and not a debug shortcut: :class:`ConsoleSession`
calls :meth:`AgentRuntime.run_turn` exactly as the Telegram handler does, with
the same claim, the same turn key shape, the same preference injection and the
same artifact collection. The only differences are where the text comes from and
where it goes.

That matters twice. It makes the whole product testable without a bot token —
the harness tests drive this — and it means anything that works here works in
Telegram, because the only untested surface left is python-telegram-bot itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from dataclasses import dataclass, field

from .runtime import AgentRuntime, TurnResult

__all__ = ["ConsoleSession", "ConsoleSink", "run_console"]


@dataclass
class ConsoleSink:
    """Prints assistant text as it lands, and names tools as they are called."""

    verbose: bool = True
    texts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)

    async def on_text(self, text: str) -> None:
        self.texts.append(text)
        if self.verbose:
            print(f"\n{text}\n", flush=True)

    async def on_tool(self, tool_name: str) -> None:
        self.tools.append(tool_name)
        if self.verbose:
            print(f"  · {tool_name.removeprefix('mcp__kirana__')}", flush=True)


class ConsoleSession:
    """A terminal stand-in for one Telegram chat.

    ``turn_key`` is ``console:<chat_id>:<n>``, the same shape the transport
    derives from an update id — so the console exercises the real dedupe path
    rather than bypassing it. Passing an explicit ``turn_key`` to :meth:`say`
    replays a turn, which is what the idempotency test does.
    """

    def __init__(self, runtime: AgentRuntime, *, chat_id: str = "console",
                 owner_id: str = "console-owner", verbose: bool = True) -> None:
        self.runtime = runtime
        self.chat_id = str(chat_id)
        self.owner_id = str(owner_id)
        self.verbose = verbose
        self._n = 0

    def next_turn_key(self) -> str:
        self._n += 1
        return f"console:{self.chat_id}:{self._n}"

    async def say(self, text: str, *, turn_key: str | None = None) -> TurnResult:
        key = turn_key or self.next_turn_key()
        sink = ConsoleSink(verbose=self.verbose)
        result = await self.runtime.run_turn(
            chat_id=self.chat_id,
            owner_id=self.owner_id,
            text=text,
            turn_key=key,
            source="console",
            sink=sink,
        )
        if self.verbose:
            self._report(result)
        return result

    async def new(self) -> bool:
        """``/new``: clear the conversation. Store knowledge is untouched."""
        return await self.runtime.reset_chat(self.chat_id)

    def _report(self, result: TurnResult) -> None:
        if result.deduped:
            print(f"[dedupe] {result.turn_key} not run ({result.dedupe_reason}); "
                  "no model call made", flush=True)
        if result.replay:
            print(f"[replay] {result.turn_key} had already been run; mutating tools "
                  "were locked to their stored results", flush=True)
        if result.superseded:
            print("[superseded] /new landed mid-turn; the session was not written back",
                  flush=True)
        for path in AgentRuntime.artifact_paths(result):
            print(f"[file] {path}", flush=True)
        if result.error:
            print(f"[error] {result.error}", flush=True)
        if result.num_turns:
            cost = f"${result.cost_usd:.4f}" if result.cost_usd is not None else "n/a"
            print(f"[{result.num_turns} model turns · {len(result.tool_calls)} tool calls "
                  f"· {(result.duration_ms or 0) / 1000:.1f}s · {cost}]", flush=True)


async def run_console(runtime: AgentRuntime, *, chat_id: str = "console",
                      owner_id: str = "console-owner") -> int:
    """Read-eval-print against the live agent. ``/new`` and ``/quit`` are handled here."""
    session = ConsoleSession(runtime, chat_id=chat_id, owner_id=owner_id)
    print("kirana console — talk to the shop. /new clears the conversation, "
          "/quit exits.\n", flush=True)
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                line = await loop.run_in_executor(None, lambda: input("> "))
            except (EOFError, KeyboardInterrupt):
                print(flush=True)
                return 0
            line = line.strip()
            if not line:
                continue
            if line in ("/quit", "/exit"):
                return 0
            if line == "/new":
                had = await session.new()
                print("New chat. Conversation cleared"
                      f"{' (session dropped)' if had else ''}. "
                      "Stock, khata, bills and your preferences are unchanged.\n", flush=True)
                continue
            await session.say(line)
    finally:
        with contextlib.suppress(Exception):
            await runtime.aclose()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - thin wrapper
    from .config import AgentConfig, load_dotenv_if_present

    load_dotenv_if_present()
    runtime = AgentRuntime(AgentConfig.from_env())
    try:
        return asyncio.run(run_console(runtime))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
