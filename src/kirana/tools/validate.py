"""Making the tool schemas binding instead of advisory.

Every tool declares a JSON Schema, and until this module existed that schema was
**documentation the model read, not a contract the system enforced**. The
in-process MCP path hands ``args`` straight through: nothing between the model
and ``spec.fn`` checked an ``enum``, a ``minimum`` or ``additionalProperties``.

That is not a cosmetic gap. It produced the worst class of defect this codebase
can have — a guard that fails *quietly*:

``add_bill_lines``
    ``mode`` is declared ``enum: ["set", "increase"]`` and read as
    ``mode == "increase"``. Every other value — including ``"add"``, the single
    most likely thing a model calls the second mode of a tool named
    *add*\\_bill_lines, and ``"Increase"``, which differs only in case — fell
    through to the destructive default. *"Two more Maggi"* silently became
    *"make it two Maggi"*, with ``ok: true`` and no warning.

``adjust_stock``
    an unrecognised ``movement`` became ``"adjustment"``, turning a
    ``return_in`` (stock **in**) into a write-off (stock **out**). Caught
    downstream by the ``STOCK_WRITE_OFF`` confirmation, but a guard that depends
    on a later guard is not a guard.

``list_artifacts``
    an unrecognised ``kind`` produced ``{"artifacts": [], "count": 0}`` — a
    *false statement about the shop*, which the model would relay as "you have
    no invoices".

``add_product``
    an unrecognised ``sold_by`` raised ``KeyError`` and reached the model as
    ``INTERNAL_ERROR`` — "a fault in the till software" — blaming us for an
    argument mistake and telling the model not to retry.

Why here and not in each tool
-----------------------------
Two tools already validated their own closed sets by hand (``PAYMENT_MODES`` in
``billing``, ``SETTLEMENT_MODES`` in ``khata``). Four did not. That distribution
is the argument: per-tool validation is a discipline, and a discipline covers
the enums somebody remembered. Validating from the schema in
:func:`kirana.tools.dispatch` covers them **by construction** — the next enum
added to any schema is enforced the moment it is declared, by the same
declaration the model reads. ``dispatch`` already runs the other schema-derived
check (``required``), so this sits next to its sibling rather than in a new
place.

What it deliberately does **not** do
------------------------------------
This is not a JSON Schema validator and must not become one. It enforces the
three things whose absence changes *meaning*:

* **``enum``** — a closed set. Outside it, the tool has to guess, and guessing
  is the failure.
* **``minimum``** on integers — a bound below which the argument is meaningless.
* **``additionalProperties: false``** — an unknown key is almost always a
  near-miss on a real one (``"Mode"`` for ``"mode"``, ``"qty"`` for
  ``"quantity"``), and dropping it silently re-creates exactly the defect above.

It does **not** enforce ``type`` generally. ``bill_id`` is declared ``string``
and is passed as an ``int`` by the model, the tests and the harness alike, and
every tool that takes one already coerces. Rejecting that would turn working
calls into refusals for no gain in meaning. Full structural validation would
also want a dependency; the closed-set guarantees are what matter and they are
sixty lines.

Normalisation vs refusal
------------------------
Whitespace and letter case are **normalised**; anything else **refuses**. The
distinction is whether the value has one reading or several:

* ``" increase "`` and ``"Increase"`` resolve to exactly one enum member.
  Nothing is being guessed, so a round trip to the owner buys nothing. The
  normalised value is written back into ``args`` *before* the idempotency key is
  derived, so ``"Increase"`` and ``"increase"`` are one call, not two.
* ``"add"`` resolves to none of them. There is no honest way to pick between
  ``set`` and ``increase``, so the tool says so and the model calls again.

Case-folding is applied only when it lands on a *single* member; an enum with
two members differing only in case would refuse rather than pick.
"""

from __future__ import annotations

import difflib
from typing import Any

from .envelope import RefusalCode, ToolResult, refuse

__all__ = ["validate_arguments"]


def validate_arguments(tool: str, schema: dict[str, Any],
                       args: dict[str, Any]) -> ToolResult | None:
    """Check ``args`` against ``schema``. Returns a refusal, or ``None`` if fine.

    Normalises accepted values **in place**, so the caller derives its
    idempotency key from the canonical form.
    """
    return _check_object(tool, schema, args, path="")


# ---------------------------------------------------------------------------


def _check_object(tool: str, schema: dict[str, Any], args: Any,
                  *, path: str) -> ToolResult | None:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None
    if not isinstance(args, dict):
        return _refuse_shape(tool, path, args, properties)

    if schema.get("additionalProperties") is False:
        unknown = [k for k in args if k not in properties]
        if unknown:
            return _refuse_unknown(tool, path, unknown, properties)

    for key, prop in properties.items():
        if key not in args:
            continue
        value = args[key]
        if value is None or value == "":
            # Absent-in-spirit: the tool's own default applies. An enum with a
            # default cannot be violated by omitting it.
            continue
        here = f"{path}{key}"
        outcome = _check_value(tool, prop, value, path=here)
        if isinstance(outcome, ToolResult):
            return outcome
        if outcome is not _UNCHANGED:
            args[key] = outcome
    return None


class _Unchanged:
    pass


_UNCHANGED = _Unchanged()


def _check_value(tool: str, prop: dict[str, Any], value: Any,
                 *, path: str) -> ToolResult | Any:
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        return _check_enum(tool, prop, enum, value, path=path)

    kind = prop.get("type")
    if kind == "integer":
        return _check_integer(tool, prop, value, path=path)

    if kind == "array":
        items = prop.get("items")
        if isinstance(items, dict) and isinstance(items.get("properties"), dict):
            if not isinstance(value, list):
                return refuse(
                    tool, RefusalCode.INVALID_ARGUMENT,
                    f"{path} must be a list of entries, and a "
                    f"{type(value).__name__} was given. Nothing was changed.",
                    details={"argument": path, "given": value,
                             "entry_keys": sorted(items["properties"])},
                    next_steps=[(f"Send {path} as a list, one entry per item, even "
                                 f"when there is only one.")],
                )
            for index, entry in enumerate(value):
                outcome = _check_object(tool, items, entry, path=f"{path}[{index}].")
                if outcome is not None:
                    return outcome
    return _UNCHANGED


def _check_enum(tool: str, prop: dict[str, Any], enum: list[Any], value: Any,
                *, path: str) -> ToolResult | Any:
    given = str(value).strip()
    if given in enum:
        return given if given != value else _UNCHANGED

    folded = [e for e in enum if str(e).casefold() == given.casefold()]
    if len(folded) == 1:
        # Case is not a difference in meaning. One candidate, nothing guessed.
        return folded[0]

    close = difflib.get_close_matches(given.casefold(),
                                      [str(e).casefold() for e in enum], n=2, cutoff=0.75)
    return refuse(
        tool, RefusalCode.INVALID_ARGUMENT,
        f"{given!r} is not one of the values {path} accepts. The whole call was "
        f"refused and nothing was changed.",
        details={
            "argument": path,
            "given": value,
            "valid_values": list(enum),
            "did_you_mean": close,
            # The per-argument description is where the schema tells the model
            # what the argument means; handing it back is cheaper than making
            # the model re-read the tool definition, and it carries any
            # domain sentence the author wrote there (e.g. that a khata cannot
            # be settled with more khata).
            "argument_means": prop.get("description"),
        },
        next_steps=[
            (f"Call {tool} again with {path} set to exactly one of: "
             + ", ".join(repr(str(e)) for e in enum) + "."),
            ("Do not substitute a synonym — these values are not labels, they select "
             "different behaviour."),
            ("If none of them is what the owner meant, ask the owner rather than "
             "picking the nearest one."),
        ],
    )


def _check_integer(tool: str, prop: dict[str, Any], value: Any,
                   *, path: str) -> ToolResult | Any:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return refuse(
            tool, RefusalCode.INVALID_ARGUMENT,
            f"{path} has to be a whole number, and {value!r} is not one. Nothing "
            f"was changed.",
            details={"argument": path, "given": value,
                     "argument_means": prop.get("description")},
            next_steps=[f"Call {tool} again with a whole number for {path}."],
        )

    minimum = prop.get("minimum")
    if isinstance(minimum, int) and number < minimum:
        return refuse(
            tool, RefusalCode.INVALID_ARGUMENT,
            f"{path} has to be at least {minimum}, and {number} was given. Nothing "
            f"was changed — the number was not quietly rounded up, because a "
            f"silently corrected argument is a result the model would then "
            f"describe wrongly.",
            details={"argument": path, "given": value, "minimum": minimum,
                     "argument_means": prop.get("description")},
            next_steps=[f"Call {tool} again with {path} at {minimum} or above.",
                        ("If the owner asked for something this argument cannot "
                         "express, say so rather than substituting a number.")],
        )
    return number if number != value else _UNCHANGED


def _refuse_shape(tool: str, path: str, value: Any,
                  properties: dict[str, Any]) -> ToolResult:
    where = path.rstrip(".") or "the arguments"
    return refuse(
        tool, RefusalCode.INVALID_ARGUMENT,
        f"{where} has to be an entry with named fields, and a "
        f"{type(value).__name__} was given. Nothing was changed.",
        details={"argument": where, "given": value,
                 "expected_fields": sorted(properties)},
        next_steps=[f"Send {where} as an object with the fields: "
                    + ", ".join(sorted(properties)) + "."],
    )


def _refuse_unknown(tool: str, path: str, unknown: list[str],
                    properties: dict[str, Any]) -> ToolResult:
    where = path.rstrip(".") or "this call"
    suggestions = {
        key: difflib.get_close_matches(key.casefold(),
                                       [p.casefold() for p in properties], n=1, cutoff=0.7)
        for key in unknown
    }
    return refuse(
        tool, RefusalCode.INVALID_ARGUMENT,
        f"{tool} does not take {', '.join(repr(k) for k in unknown)} on {where}. "
        f"An argument it does not recognise is dropped, not applied, so the whole "
        f"call was refused instead and nothing was changed.",
        details={"argument": where, "unknown": unknown,
                 "accepted": sorted(properties),
                 "did_you_mean": {k: v for k, v in suggestions.items() if v}},
        next_steps=[
            f"Call {tool} again using only these fields: " + ", ".join(sorted(properties)) + ".",
            ("Check for a near-miss on a real field name — a mis-typed key would "
             "otherwise be ignored and the default used in its place."),
        ],
    )
