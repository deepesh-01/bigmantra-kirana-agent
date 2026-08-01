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

__all__ = ["ARTIFACT_KINDS", "artifact_records", "records_in_text"]

#: The ``kind`` values the ``artifacts`` table allows. Kept as data rather than
#: as a check against a list of tool names, so a new document tool is picked up
#: without this module knowing it exists.
ARTIFACT_KINDS = frozenset({"invoice_pdf", "analysis_pptx", "report_pdf", "csv"})

_MAX_DEPTH = 8


def artifact_records(payload: Any, _depth: int = 0) -> list[dict[str, Any]]:
    """Every artifact record reachable in a decoded tool-result envelope.

    Order is preserved and duplicates are dropped by path: a turn that renders an
    invoice and then lists artifacts must not attach the same PDF twice.
    """
    found: list[dict[str, Any]] = []
    _walk(payload, found, 0)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for record in found:
        path = record["path"]
        if path in seen:
            continue
        seen.add(path)
        unique.append(record)
    return unique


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
        out.append({
            "kind": kind,
            "path": path,
            "artifact_id": node.get("artifact_id"),
            "bytes": node.get("bytes"),
            "sha256": node.get("sha256"),
        })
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
