"""Finding the files a turn produced, without asking the model to tell us.

The document tools return an artifact record — ``kind``, ``path``, ``sha256``,
``bytes`` — inside their normal success envelope. This module scrapes those
records out of the tool results as they stream past, so the transport can attach
the PDF without the model having to repeat a filesystem path in its reply. Asking
the model for the path would be asking it to be a courier for a string it has no
business handling, and the first time it paraphrased one the attachment would
vanish.

Two earlier approaches were tried and rejected:

* **Filter ``artifacts`` by the turn's idempotency-key prefix.** Clean, until you
  read the document tools: they key an invoice PDF by *invoice number*
  (``invoice_pdf:INV/2026-27/00007``), not by turn, so that one file exists once
  for all time however many turns ask for it. That is the better domain rule, and
  it makes a turn-prefix query find nothing.
* **Take every ``artifacts`` row created since the turn began.** A timestamp
  window catches another chat's deck when two turns overlap, which is exactly the
  case a shop with two tills produces.

Reading the envelope has neither problem, and it handles the case that matters
most for a redelivery: when ``create_invoice_pdf`` returns ``reused_existing``
because the file is already on disk, the record — and therefore the path — is
still in the result, so the owner gets the original invoice resent rather than a
second one generated.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

__all__ = [
    "ARTIFACT_KINDS",
    "artifact_records",
    "caption",
    "dedupe_records",
    "records_in_text",
]

#: The ``kind`` values the ``artifacts`` table allows. Kept as data rather than
#: as a check against a list of tool names, so a new document tool is picked up
#: without this module knowing it exists.
ARTIFACT_KINDS = frozenset({"invoice_pdf", "analysis_pptx", "report_pdf", "csv"})

_MAX_DEPTH = 8

#: Keys that sit **beside** ``kind``/``path`` in a document tool's success
#: envelope, and the record key each becomes. Every one of them is a string the
#: tool layer already formatted — an invoice serial, a ``money()`` display
#: string, a period label. Nothing here is a number, and nothing here is
#: arithmetic: see :func:`caption`.
#:
#: ``create_invoice_pdf`` returns ``invoice_no`` and ``payable``
#: (``src/kirana/tools/documents.py:501``); ``create_analysis_deck`` returns
#: ``period`` and ``headline`` (``:620``). They were being discarded, which is
#: why a PDF arrived in the shop's chat as a bare filename with no total on it.
#: Order is caption order. Serial, then who it was made out to, then the total.
_CAPTION_LIFTS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    # (record key, path into the envelope node, — )
    ("invoice_no", ("invoice_no",), "str"),
    # A walk-in sale has no customer, and `create_invoice_pdf` returns ``None``
    # there rather than "Cash Customer". ``_lift`` drops a non-string, so the
    # segment simply is not in the caption — no placeholder, no empty separator.
    ("customer", ("customer",), "str"),
    ("payable_display", ("payable", "display"), "str"),
    ("period_label", ("period", "label"), "str"),
    ("total_sales_display", ("headline", "total_sales_display"), "str"),
)

#: What separates two caption parts. A separator, not a format.
CAPTION_SEPARATOR = " · "


def _lift(node: dict[str, Any], path: tuple[str, ...]) -> str | None:
    """Follow ``path`` through ``node`` and return it only if it is a string.

    The string check is the whole guard. ``payable`` also carries ``paise``, and
    an integer that reached a caption would be a number this layer had chosen to
    render — which is the tool layer's job and nobody else's. Refusing anything
    that is not already a string makes that impossible rather than unlikely.
    """
    cursor: Any = node
    for step in path:
        if not isinstance(cursor, dict):
            return None
        cursor = cursor.get(step)
    return cursor.strip() if isinstance(cursor, str) and cursor.strip() else None


def caption(record: dict[str, Any]) -> str | None:
    """The one line that goes under a document in the chat, or ``None``.

    **This function does no arithmetic and no formatting.** It selects
    already-formatted strings out of the record and joins them with a
    separator. ``₹493.00`` appears in a caption because ``money()`` in
    ``src/kirana/tools/envelope.py`` produced exactly those characters; if the
    tool layer changed how it renders rupees, the caption would change with it
    and nothing here would need editing. A test asserts that every non-separator
    character of a caption occurs verbatim in the envelope it came from.
    """
    parts = [record.get(key) for key, _path, _ in _CAPTION_LIFTS]
    kept = [part for part in parts if isinstance(part, str) and part]
    return CAPTION_SEPARATOR.join(kept) if kept else None


def artifact_records(payload: Any, _depth: int = 0) -> list[dict[str, Any]]:
    """Every artifact record reachable in **one** decoded tool-result envelope.

    Order is preserved and duplicates are dropped by path: a turn that renders an
    invoice and then lists artifacts must not attach the same PDF twice.

    This takes an *envelope*, never a list of records this module already built.
    Feeding its own output back in is not a no-op — see :func:`dedupe_records`,
    which is what a caller with records in hand wants.
    """
    return dedupe_records(_records_in(payload))


def dedupe_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop repeats by path, in order, **without re-reading them as envelopes**.

    A turn accumulates records tool result by tool result, so the whole turn has
    to be deduplicated once at the end. Doing that by calling
    :func:`artifact_records` over the accumulated list looks equivalent and is
    not: a flat record has ``payable_display`` where the envelope had
    ``payable.display``, so a second walk rebuilds every record with every
    nested caption key resolved to ``None``. The deck lost its caption
    completely and the invoice kept only its serial — in production only, since
    the tests called the scraper once. The fix is that deduplication is its own
    operation and never touches a record's contents.
    """
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for record in records:
        path = record.get("path")
        if not isinstance(path, str) or path in seen:
            continue
        seen.add(path)
        unique.append(record)
    return unique


def _records_in(payload: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    _walk(payload, found, 0)
    return found


def _walk(node: Any, out: list[dict[str, Any]], depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            _walk(item, out, depth + 1)
        return
    if not isinstance(node, dict):
        return
    kind, path = node.get("kind"), node.get("path")
    if isinstance(kind, str) and kind in ARTIFACT_KINDS and isinstance(path, str) and path:
        record = {
            "kind": kind,
            "path": path,
            "artifact_id": node.get("artifact_id"),
            "bytes": node.get("bytes"),
            "sha256": node.get("sha256"),
        }
        # The caption material, from the same dict the record came out of. It is
        # lifted here rather than looked up later because "beside kind and path"
        # is the only thing that ties an invoice number to *this* file: a turn
        # that renders two documents must not put the second one's total under
        # the first one.
        for key, lift_path, _ in _CAPTION_LIFTS:
            record[key] = _lift(node, lift_path)
        out.append(record)
    for value in node.values():
        _walk(value, out, depth + 1)


def records_in_text(text: str) -> list[dict[str, Any]]:
    """Same, for a tool result that is still a JSON string on the wire."""
    try:
        return artifact_records(json.loads(text))
    except (TypeError, ValueError):
        return []


def existing_paths(records: list[dict[str, Any]]) -> list[Path]:
    """The subset that is actually on disk, in order."""
    out: list[Path] = []
    for record in records:
        path = Path(record["path"])
        if path.is_file():
            out.append(path)
    return out
