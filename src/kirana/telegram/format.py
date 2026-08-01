"""Making agent text fit Telegram.

Two jobs, both shape and neither meaning. Nothing here reads what the text
*says*.

**Length.** Telegram rejects a ``sendMessage`` body over 4096 UTF-16 code units.
A GST breakup for a twelve-line bill plus a credit statement will exceed that,
and the failure mode is an exception in the handler and silence for the owner.
Splitting prefers the largest boundary that works — blank line, then newline,
then space, then a hard cut — so a tax table is not sliced through the middle of
a row when a paragraph break was available.

**Emphasis markers.** Messages are sent as plain text, because a ``parse_mode``
would make any stray ``_`` in a SKU code an unsendable-message error. A model
that reaches for ``**₹412.00**`` out of habit would then have the asterisks show
up literally in the shop's chat. The system prompt asks for plain text; this
strips the markers anyway, because a cosmetic instruction in a prompt is not
something to rely on in a recording.
"""

from __future__ import annotations

import re

__all__ = ["TELEGRAM_MAX_CHARS", "chunk", "plain"]

#: Telegram's documented limit. Left slightly under it — the API counts UTF-16
#: code units, so an emoji or a ₹ sign costs more than ``len()`` suggests, and a
#: reply that is exactly at the limit in Python characters can still be rejected.
TELEGRAM_MAX_CHARS = 3900

_SEPARATORS = ("\n\n", "\n", " ")

#: ``**bold**`` / ``__bold__`` around a non-empty run on a single line.
_EMPHASIS = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
#: A leading ``## `` heading marker. The words stay; the hashes go.
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)


def plain(text: str) -> str:
    """Drop markdown emphasis that Telegram would render as literal characters."""
    if not text:
        return ""
    previous = None
    while previous != text:  # ``**a *b* c**`` needs more than one pass
        previous = text
        text = _EMPHASIS.sub(r"\2", text)
    return _HEADING.sub("", text)


def chunk(text: str, limit: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """Split ``text`` into pieces that Telegram will accept, in order."""
    text = plain(text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    out: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = -1
        for separator in _SEPARATORS:
            cut = window.rfind(separator)
            if cut > limit // 4:  # a boundary near the very start is not worth using
                cut += len(separator)
                break
            cut = -1
        if cut <= 0:
            cut = limit
        piece = remaining[:cut].strip()
        if piece:
            out.append(piece)
        remaining = remaining[cut:].lstrip()
    if remaining.strip():
        out.append(remaining.strip())
    return out
