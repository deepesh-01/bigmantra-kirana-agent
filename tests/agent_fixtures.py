"""Fixtures for the harness tests: a scripted model over the real tool layer.

Why a scripted model rather than the live one
---------------------------------------------
These tests are about the *harness*, and the harness has to be tested for things
a live model call cannot assert deterministically: that a redelivered update
never reaches the model at all, that ``/new`` deletes one row and no others, that
the preference block is rebuilt from SQLite on every single turn. A live call
would make each of those a coin flip on phrasing.

So :class:`ScriptedConversation` stands exactly where ``SdkConversation`` stands
— it is passed to ``AgentRuntime`` through the same ``conversation_factory``
seam — and everything underneath it is real. It calls
:func:`kirana.tools.dispatch`, the same function the SDK's tool handler calls, so
the transactions, the oversell guard and the idempotency wrapper are the
production ones. What is faked is the *choice* of which tool to call; what is
tested is everything around that choice.

The live path is covered separately, opt-in, by ``test_agent_live.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kirana.agent.artifacts import artifact_records, dedupe_records
from kirana.agent.choices import ChoiceTracker, draft_summary
from kirana.agent.config import AgentConfig
from kirana.agent.conversation import ToolCall, TurnOutcome, TurnSink
from kirana.agent.runtime import AgentRuntime
from kirana.agent.store import TransportStore
from kirana.migrate import migrate
from kirana.seed import seed
from kirana.tools import ToolContext, dispatch

__all__ = [
    "Recorder",
    "ScriptedConversation",
    "Turn",
    "build_runtime",
    "runtime_factory",
]


class Turn:
    """What a script gets: the owner's (composed) message and the real tools."""

    def __init__(self, ctx: ToolContext, sink: TurnSink, prompt: str,
                 history: list[str]) -> None:
        self.ctx = ctx
        self.sink = sink
        #: The full text the runtime composed — store context block plus the
        #: owner's words. Scripts assert against this.
        self.prompt = prompt
        #: Everything said in this conversation so far. Empty after ``/new``,
        #: which is the point.
        self.history = history
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: list[dict[str, Any]] = []
        self.texts: list[str] = []

    @property
    def message(self) -> str:
        """The owner's words alone, with the injected context stripped off."""
        _, _, tail = self.prompt.partition("</store_context>")
        return (tail or self.prompt).strip()

    def call(self, tool: str, **args: Any) -> dict[str, Any]:
        """Call a real tool through the real dispatch seam."""
        self.calls.append((tool, args))
        payload = json.loads(dispatch(self.ctx, tool, args).to_json())
        self.results.append(payload)
        return payload

    async def say(self, text: str) -> None:
        self.texts.append(text)
        await self.sink.on_text(text)


class Recorder:
    """Everything the scripted model was asked, across every chat."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.turns: list[Turn] = []

    @property
    def last_prompt(self) -> str:
        return self.prompts[-1]


Script = Callable[[Turn], Any]


class ScriptedConversation:
    """Deterministic stand-in for ``SdkConversation``.

    Holds a ``history`` list so a test can show that ``/new`` really did throw
    the conversation away, in the same breath as showing the preferences did not
    move.
    """

    _counter = 0

    def __init__(self, ctx: ToolContext, script: Script, recorder: Recorder,
                 resume: str | None = None) -> None:
        self.ctx = ctx
        self.script = script
        self.recorder = recorder
        self.history: list[str] = []
        type(self)._counter += 1
        self._session_id = resume or f"scripted-session-{type(self)._counter}"
        self.closed = False
        #: Stands in for the CLI subprocess. ``connects`` counts spawns, which is
        #: what the pre-warm race test asserts is one and not two.
        self.connected = False
        self.connects = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    async def connect(self) -> None:
        """As ``SdkConversation.connect``: idempotent, and a real await.

        The ``sleep(0)`` is the point of the double — it yields, so a turn that
        arrives during a pre-warm really does interleave with it rather than
        being serialised by the test's own single-threaded luck.
        """
        if self.connected:
            return
        self.connects += 1
        await asyncio.sleep(0)
        self.connected = True

    async def send(self, text: str, sink: TurnSink, recorder: Any = None) -> TurnOutcome:
        self.recorder.prompts.append(text)
        turn = Turn(self.ctx, sink, text, list(self.history))
        self.recorder.turns.append(turn)
        # The live list, handed over before the first call, exactly as
        # `SdkConversation.send` does it — so the turn log's tool trace is
        # exercised by every harness test rather than only by a live run.
        calls: list[ToolCall] = []
        if recorder is not None:
            recorder.attach_calls(calls)

        await self.script(turn)

        self.history.append(turn.message)
        self.history.extend(turn.texts)
        for name, _args in turn.calls:
            await sink.on_tool(name)
        # Built from the real envelopes the script's tool calls returned, so
        # `ok` and the refusal `code` are the production values and not a
        # fixture's idea of them.
        for index, (name, _args) in enumerate(turn.calls):
            payload = turn.results[index] if index < len(turn.results) else {}
            refusal = payload.get("refusal") if isinstance(payload, dict) else None
            calls.append(ToolCall(
                name=name,
                started_ms=index,
                duration_ms=1,
                ok=bool(payload.get("ok")) if isinstance(payload, dict) else None,
                code=(str(refusal.get("code")) if isinstance(refusal, dict)
                      and refusal.get("code") else None),
                replayed=bool(payload.get("replayed")) if isinstance(payload, dict)
                else False,
            ))

        draft = None
        # Result by result, then deduplicated once — the same two steps, in the
        # same order, as `SdkConversation.send`. This used to be one call over
        # the whole list, which is a *third* code path that neither production
        # nor the tests exercised: it scraped the caption material correctly
        # where production, on its second pass, wiped it. A fixture that is
        # easier on the code than production hides exactly the defects it is
        # standing in to catch.
        records: list[dict[str, Any]] = []
        tracker = ChoiceTracker()
        for payload in turn.results:
            records.extend(artifact_records(payload))
            tracker.observe(payload)
            found = draft_summary(payload)
            if found is not None:
                draft = found

        return TurnOutcome(
            texts=list(turn.texts),
            tool_calls=[name for name, _ in turn.calls],
            calls=calls,
            # Scraped from the real tool envelopes by the same functions the SDK
            # path uses, so an artifact only reaches the transport if a tool
            # really reported one — and a choice only if a lookup really came
            # back ambiguous *as the last thing the turn did*.
            artifacts=dedupe_records(records),
            choices=tracker.choices,
            draft=draft,
            session_id=self._session_id,
            num_turns=len(turn.calls) + 1,
            cost_usd=0.0,
            duration_ms=1,
        )

    async def close(self) -> None:
        self.closed = True


def build_db(path: Path) -> None:
    from kirana.db import connect

    conn = connect(path)
    migrate(conn)
    seed(conn)
    conn.close()


def build_runtime(tmp_path: Path, script: Script,
                  recorder: Recorder | None = None,
                  turnlog: Any = None) -> tuple[AgentRuntime, Recorder]:
    """A runtime wired to a scripted model and a fresh, seeded database."""
    from kirana.agent.config import TurnLogConfig

    db = tmp_path / "kirana.db"
    if not db.exists():
        build_db(db)
    recorder = recorder or Recorder()
    config = AgentConfig(
        db_path=db,
        artifacts_dir=tmp_path / "artifacts",
        cwd=tmp_path / "agent-cwd",
        turn_timeout_s=30.0,
        turnlog=turnlog or TurnLogConfig(),
    )

    def factory(chat_id: str, ctx: ToolContext, resume: str | None):
        return ScriptedConversation(ctx, script, recorder, resume=resume)

    runtime = AgentRuntime(config, store=TransportStore(db), conversation_factory=factory)
    return runtime, recorder


@pytest.fixture()
async def runtime_factory(tmp_path: Path):
    """``make(script) -> (runtime, recorder)``, cleaned up at the end of the test.

    Several runtimes can be made against the *same* ``tmp_path`` database, which
    is how the restart tests work: close one, open another, and everything that
    survives is by definition on disk.
    """
    built: list[AgentRuntime] = []

    def make(script: Script) -> tuple[AgentRuntime, Recorder]:
        runtime, recorder = build_runtime(tmp_path, script)
        built.append(runtime)
        return runtime, recorder

    yield make

    for runtime in built:
        await runtime.aclose()
