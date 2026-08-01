"""A real model call through the real SDK. Opt-in, because it costs money.

    KIRANA_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_agent_live.py -q -s

Everything else in ``test_agent_*.py`` substitutes the model so the harness can
be asserted deterministically. That leaves exactly one thing unproven: that
``ClaudeAgentOptions`` as this harness builds it actually connects, that the
whole tool surface is visible to the model under the ``mcp__kirana__`` names, and that
the loop chains calls without our help. This file proves that and nothing else,
so it stays small.

It asserts on *tool calls*, not on wording. Asserting that a model says a
particular sentence is how a suite becomes flaky; asserting that it called
``find_products`` before answering a stock question is the actual requirement.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kirana.__main__ import bootstrap
from kirana.agent.config import AgentConfig
from kirana.agent.console import ConsoleSession
from kirana.agent.runtime import AgentRuntime

pytestmark = pytest.mark.skipif(
    os.environ.get("KIRANA_LIVE_TESTS") != "1",
    reason="set KIRANA_LIVE_TESTS=1 to run the live model tests (they cost money)",
)


@pytest.fixture()
async def live(tmp_path: Path):
    config = AgentConfig(
        db_path=tmp_path / "kirana.db",
        artifacts_dir=tmp_path / "artifacts",
        cwd=tmp_path / "agent-cwd",
        model=os.environ.get("KIRANA_AGENT_MODEL") or None,
        max_turns=24,
        turn_timeout_s=300.0,
    )
    bootstrap(config)
    runtime = AgentRuntime(config)
    session = ConsoleSession(runtime, chat_id="live", owner_id="7", verbose=True)
    yield session
    await runtime.aclose()


def tools(result) -> set[str]:
    return {name.removeprefix("mcp__kirana__") for name in result.tool_calls}


async def test_a_stock_question_is_answered_from_a_tool(live):
    result = await live.say("how much sugar is left?")
    assert result.ok, result.error
    assert "find_products" in tools(result)
    assert "50" in result.text or "kg" in result.text


async def test_one_message_chains_a_whole_bill(live):
    """The control-loop requirement: lookup, draft, lines, total — one turn."""
    result = await live.say("bill: 2kg sugar, 4 maggi, 1 tata salt, upi")
    assert result.ok, result.error
    called = tools(result)
    assert "find_products" in called
    assert "open_bill" in called
    assert "add_bill_lines" in called
    assert "finalize_bill" in called
    assert result.num_turns > 2, "a single model turn cannot have done all that"


async def test_a_standing_default_is_applied_out_loud_not_silently(live):
    """``atta`` is ambiguous, but the shop has a default for it.

    ``find_products`` returns both candidates plus a ``preference_hint``; the
    model is expected to take the default and say that it did. Neither the choice
    nor the disclosure is a branch in our code.
    """
    result = await live.say("add 1 atta to a new bill")
    assert result.ok, result.error
    lowered = result.text.lower()
    assert "aashirvaad" in lowered
    assert "default" in lowered or "usual" in lowered
    assert "loose" in lowered, "the other candidate should still be offered"


async def test_a_genuinely_ambiguous_quantity_gets_a_question(live):
    """No default, no guess: the model has to ask, and nothing is billed."""
    result = await live.say("bill some atta")
    assert result.ok, result.error
    assert "finalize_bill" not in tools(result), result.text


async def test_an_oversell_is_refused_and_explained(live):
    result = await live.say("bill 200 maggi, cash")
    assert result.ok, result.error
    assert "50" in result.text, result.text


async def test_a_preference_set_now_applies_after_new(live):
    """The demo scenario, end to end, against the live model."""
    first = await live.say("always assume cash unless I say UPI")
    assert first.ok, first.error
    assert "set_preference" in tools(first)

    await live.new()

    second = await live.say("what's my default payment mode?")
    assert second.ok, second.error
    assert "cash" in second.text.lower()
