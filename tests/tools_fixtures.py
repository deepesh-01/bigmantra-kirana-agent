"""Shared fixtures for the tool-layer tests.

Imported explicitly by each ``test_tools_*.py`` (pytest puts ``tests/`` on sys.path),
so the existing ``conftest.py`` is left untouched.

The tests drive :func:`kirana.tools.dispatch` — the *same* entry point the SDK
handler calls — rather than the tool functions directly. That way the tests
exercise the transaction discipline, the required-argument check and the
idempotency wrapper, not just the business logic underneath them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kirana.migrate import migrate
from kirana.seed import seed
from kirana.tools import ToolContext, dispatch


class Agent:
    """A tiny stand-in for the model: call a tool, get the parsed envelope."""

    def __init__(self, ctx: ToolContext):
        self.ctx = ctx
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, tool: str, **args: Any) -> dict[str, Any]:
        self.calls.append((tool, args))
        result = dispatch(self.ctx, tool, args)
        # Round-trip through JSON exactly as the model would receive it, so a
        # value that cannot be serialised fails here rather than in production.
        return json.loads(result.to_json())

    def turn(self, key: str) -> None:
        """Start a new Telegram turn, as the transport would."""
        self.ctx.begin_turn(key)

    def ok(self, tool: str, **args: Any) -> dict[str, Any]:
        out = self(tool, **args)
        assert out["ok"], f"{tool} refused: {out.get('refusal')}"
        return out["data"]

    def refusal(self, tool: str, **args: Any) -> dict[str, Any]:
        out = self(tool, **args)
        assert not out["ok"], f"{tool} unexpectedly succeeded: {out.get('data')}"
        return out["refusal"]


def build_db(path: Path) -> None:
    from kirana.db import connect
    conn = connect(path)
    migrate(conn)
    seed(conn)
    conn.close()


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "tools.db"
    build_db(path)
    return path


@pytest.fixture()
def ctx(db_path: Path, tmp_path: Path) -> ToolContext:
    context = ToolContext(owner_id="7", db_path=db_path, actor="test",
                          artifacts_dir=tmp_path / "artifacts")
    context.begin_turn("tg:7:1000")
    yield context
    context.close()


@pytest.fixture()
def agent(ctx: ToolContext) -> Agent:
    return Agent(ctx)


@pytest.fixture()
def sku(agent: Agent):
    """Resolve a query to exactly one sku_code, asserting it is unambiguous."""

    def resolve(query: str) -> str:
        data = agent.ok("find_products", queries=[query])
        block = data["results"][0]
        assert block["resolution"] == "unique", (query, block["resolution"])
        return block["candidates"][0]["sku_code"]

    return resolve
