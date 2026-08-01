"""Tool registration, dispatch, and the three things every tool gets for free.

A tool is written as a **plain synchronous function** ``fn(ctx, **args) ->
ToolResult`` and registered with :func:`register`. The registry gives it:

* **a transaction of the right kind** — ``db.transaction()`` (``BEGIN
  IMMEDIATE``) for mutating tools, ``db.read_only()`` for questions. Reports
  therefore cannot hold the write lock while the model thinks, and every guard
  in a mutating tool runs inside the same transaction as the write it protects.
* **idempotency** — see :mod:`kirana.tools.idempotency`. Mutating tools are
  wrapped; read-only tools are not, because re-reading is free.
* **its own schema, enforced** — see :mod:`kirana.tools.validate`. Closed sets
  (``enum``), integer bounds (``minimum``) and unknown keys are checked here,
  before the transaction opens, so a tool body never has to ask whether the
  argument it was handed is one of the values it declared. Until this existed
  the schema was advice to the model: ``mode="add"`` on ``add_bill_lines`` fell
  through to the destructive default with ``ok: true``.

Synchronous, not async, on purpose. SQLite is a synchronous library and these
transactions are sub-millisecond at kirana scale; pushing them onto a thread
pool would multiply connections (the ledger's correctness depends on
per-connection ``BEGIN IMMEDIATE``) to hide latency that does not exist. It also
means the tests drive the same code path the agent does, with no event loop.
The ``async`` wrapper the SDK requires is generated here and does nothing else.

When a write *is* contended, blocking is the correct behaviour: the second
writer queues on ``busy_timeout`` and the two bills serialise. That is hard part
#6, and it is a property of the connection, not of the concurrency model.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..db import read_only
from .common import translate_db_error
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, refuse, to_mcp
from .idempotency import derive_key, run_idempotent, scope_for
from .validate import validate_arguments

__all__ = ["REGISTRY", "ToolSpec", "dispatch", "register", "specs_for_skill"]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    skill: str
    description: str
    schema: dict[str, Any]
    fn: Callable[..., ToolResult]
    mutating: bool
    rules: tuple[str, ...] = field(default=())

    @property
    def qualified(self) -> str:
        return f"mcp__kirana__{self.name}"


REGISTRY: dict[str, ToolSpec] = {}


def register(name: str, *, skill: str, description: str, schema: dict[str, Any],
             mutating: bool, rules: tuple[str, ...] = ()) -> Callable:
    """Declare a tool. ``rules`` names the business rules enforced inside it."""

    def wrap(fn: Callable[..., ToolResult]) -> Callable[..., ToolResult]:
        if name in REGISTRY:  # pragma: no cover
            raise RuntimeError(f"duplicate tool name {name!r}")
        REGISTRY[name] = ToolSpec(name, skill, description, schema, fn, mutating, rules)
        return fn

    return wrap


def specs_for_skill(skill: str) -> list[ToolSpec]:
    return [s for s in REGISTRY.values() if s.skill == skill]


def _missing_required(spec: ToolSpec, args: dict[str, Any]) -> list[str]:
    required = spec.schema.get("required") or []
    return [k for k in required if args.get(k) in (None, "")]


def dispatch(ctx: ToolContext, name: str, args: dict[str, Any] | None = None) -> ToolResult:
    """Run a registered tool. This is the seam the tests and the SDK share."""
    args = dict(args or {})
    spec = REGISTRY.get(name)
    if spec is None:  # pragma: no cover - the SDK never routes an unknown name
        return refuse(name, RefusalCode.INVALID_ARGUMENT, f"unknown tool {name!r}")

    # Popped before anything else sees it, so an invented `idempotency_key`
    # cannot reach the tool function, the schema check or the argument
    # fingerprint even on the paths below that go on to refuse it. It is not in
    # any schema, so the `additionalProperties` check would otherwise reject it
    # with the wrong sentence.
    explicit_key = args.pop("idempotency_key", None)

    missing = _missing_required(spec, args)
    if missing:
        return refuse(
            name, RefusalCode.INVALID_ARGUMENT,
            f"missing required argument(s): {', '.join(missing)}",
            details={"missing": missing, "schema": spec.schema},
            next_steps=["Ask the owner for the missing detail rather than assuming one."],
        )

    # The second schema-derived check, next to its sibling above. Closed sets,
    # integer bounds and unknown keys are enforced here rather than in each tool
    # body because a rule written per tool is only ever true of the tools
    # somebody remembered — see kirana.tools.validate for the four that had the
    # hole. Normalises in place, so the idempotency key below is derived from
    # the canonical form and `mode="Increase"` is not a second call.
    invalid = validate_arguments(name, spec.schema, args)
    if invalid is not None:
        return invalid

    conn = ctx.connection()

    def body(c: sqlite3.Connection) -> ToolResult:
        return spec.fn(ctx, c, **args)

    try:
        if not spec.mutating:
            with read_only(conn):
                return body(conn)

        # Positional keying only applies inside a turn scope. The harness opens
        # one; this makes every other entry point — a CLI, a job, a test driving
        # dispatch — get the same discipline instead of silently falling back to
        # argument-fingerprint keys, which a re-worded re-run defeats. No-op when
        # the harness already owns the scope. See ToolContext.ensure_turn_scope.
        ctx.ensure_turn_scope()

        if explicit_key is not None and scope_for(ctx.turn_key) is not None:
            # Inside a turn, replay protection is the transport's and is already
            # correct; an explicit key here can only be one the model invented,
            # since no tool schema advertises the argument. It is popped above
            # rather than left to the `additionalProperties` check in
            # `validate_arguments`, because "you passed an unknown field" is the
            # wrong sentence for this — the model needs to be told that replay
            # protection is not its job. Refused rather than dropped: dropping
            # would run the call under the right key and teach the model that
            # inventing arguments works. `run_idempotent` refuses the same thing
            # independently — this is the earlier of two guards, not the only
            # one, and it fires before the transaction opens.
            return refuse(
                name, RefusalCode.INVALID_ARGUMENT,
                "That call carried an idempotency key. Replay protection belongs to "
                "the transport, not to a tool argument, so the call was not run and "
                "nothing was changed.",
                details={"tool": name, "rejected_key": str(explicit_key),
                         "turn_key": ctx.turn_key},
                next_steps=[
                    "Call the tool again with its documented arguments only.",
                    "Do not pass an idempotency_key; it is not in any tool's schema.",
                ],
            )

        key = explicit_key or derive_key(ctx.turn_key, name, args)
        ctx.current_idempotency_key = key
        try:
            return run_idempotent(conn, tool_name=name, key=key, args=args, body=body)
        finally:
            ctx.current_idempotency_key = None
    except sqlite3.Error as exc:
        return translate_db_error(name, exc, {"arguments": args})
    except (TypeError, ValueError) as exc:
        return refuse(
            name, RefusalCode.INVALID_ARGUMENT, str(exc),
            details={"arguments": args},
            next_steps=["Re-read the tool's arguments and call it again correctly."],
        )
    except Exception as exc:
        # A bug in a tool must not reach the model as a bare exception string.
        # The transaction has already rolled back (the context managers unwound
        # on the way out), so nothing was applied — but without this the SDK
        # turns the traceback into a JSONRPC error and the model gets an
        # unstructured blob instead of something it knows how to recover from.
        # Logged at exception level because, unlike every other branch here,
        # reaching this one is always a defect on our side rather than the
        # owner's.
        log.exception("tool %s raised %s", name, type(exc).__name__)
        return refuse(
            name, RefusalCode.INTERNAL_ERROR,
            "That did not go through because of a fault in the till software, "
            "so nothing was changed.",
            details={"arguments": args, "error": f"{type(exc).__name__}: {exc}"},
            next_steps=[
                "Tell the owner it failed and that nothing was applied.",
                "Do not retry the same call unchanged; it will fail the same way.",
            ],
        )


# ---------------------------------------------------------------------------
# Claude Agent SDK binding
# ---------------------------------------------------------------------------


def build_kirana_server(ctx: ToolContext, *, name: str = "kirana", version: str = "1.0.0"):
    """Build the in-process MCP server the harness passes to ``ClaudeAgentOptions``.

    In-process matters: the tools share this Python process, this connection
    factory and these transactions with the rest of the application, which is
    what makes "the guard and the write are in the same transaction" literally
    true rather than a claim about an RPC boundary.
    """
    from claude_agent_sdk import create_sdk_mcp_server
    from claude_agent_sdk import tool as sdk_tool

    tools = []
    for spec in REGISTRY.values():
        tools.append(_bind(ctx, spec, sdk_tool))
    return create_sdk_mcp_server(name=name, version=version, tools=tools)


def _bind(ctx: ToolContext, spec: ToolSpec, sdk_tool):
    @sdk_tool(spec.name, spec.description, spec.schema)
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return to_mcp(dispatch(ctx, spec.name, args))

    return handler


def allowed_tools() -> list[str]:
    """The exact ``allowed_tools`` allow-list for ``ClaudeAgentOptions``."""
    return [spec.qualified for spec in REGISTRY.values()]


def tool_manifest() -> str:
    """Human-readable inventory. Used by the docs test to keep TOOLS.md honest."""
    out = []
    for spec in sorted(REGISTRY.values(), key=lambda s: (s.skill, s.name)):
        out.append(json.dumps({
            "skill": spec.skill, "tool": spec.name, "mutating": spec.mutating,
            "rules": list(spec.rules),
        }, ensure_ascii=False))
    return "\n".join(out)
