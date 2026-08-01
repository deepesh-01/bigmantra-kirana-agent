"""A tiny DSL for JSON Schemas, because the descriptions are part of the design.

The Claude Agent SDK accepts either a ``{name: type}`` shorthand or a full JSON
Schema. We use the full form throughout, for one reason: **the per-argument
description is where a tool tells the model what it may and may not supply.**

"``override_unit_price_rupees`` — only when the owner has *stated* a price. Leave
this out for a normal sale; the price then comes from the catalogue" is a
grounding control expressed in the schema, right next to the argument, where the
model reads it at call time. The shorthand has nowhere to put that.
"""

from __future__ import annotations

from typing import Any

__all__ = ["arr", "boolean", "integer", "obj", "string"]


def obj(properties: dict[str, Any], required: list[str] | None = None,
        *, additional: bool = False) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": additional,
    }


def string(description: str, *, enum: list[str] | None = None,
           default: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "string", "description": description}
    if enum:
        out["enum"] = enum
    if default is not None:
        out["default"] = default
    return out


def integer(description: str, *, minimum: int | None = None,
            default: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "integer", "description": description}
    if minimum is not None:
        out["minimum"] = minimum
    if default is not None:
        out["default"] = default
    return out


def boolean(description: str, *, default: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        out["default"] = default
    return out


def arr(description: str, items: dict[str, Any], *,
        min_items: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "array", "description": description, "items": items}
    if min_items is not None:
        out["minItems"] = min_items
    return out
