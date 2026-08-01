"""Resolution: owner's words -> rows. Returns candidates, never a decision.

``product_aliases`` is deliberately non-unique, so ``'atta'`` resolves to both
Aashirvaad 5 kg and loose chakki atta. That is the brief's worked example of
ambiguity, and the rule here is absolute: **this module never breaks a tie.**
It returns every candidate at the best matching tier and labels the result
``ambiguous``; the clarifying question is composed by the model, from the
candidate list, in the owner's language.

Tie-breaking heuristics that were considered and rejected: highest stock,
highest margin, most recently sold, alphabetical. Every one of them silently
picks a SKU with a different GST slab (0% loose atta vs 5% packaged) and a
different price, and the owner would never see the choice being made.

The one thing that *may* resolve an ambiguity is a standing owner preference —
``default_brand_atta = AASH-ATTA-5KG``, set by "default atta = Aashirvaad 5kg".
Even then this module only *flags* the preferred candidate
(``preference_hint``); applying it is the model's call, and the model is
expected to say out loud that it used the default. Memory that silently changes
what a word means, without saying so, is worse than no memory.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..units import UnitError, parse_quantity
from .common import normalize_name, product_card

__all__ = [
    "CANDIDATE_LIMIT",
    "customer_by_name",
    "find_customer_candidates",
    "find_product_candidates",
    "product_by_sku",
    "split_quantity_prefix",
]

CANDIDATE_LIMIT = 8


def split_quantity_prefix(text: str) -> tuple[str | None, str]:
    """Peel a leading quantity off a phrase: ``'2kg sugar' -> ('2kg', 'sugar')``.

    Owners type the amount and the item together. The model is expected to split
    them, but being lenient here costs three lines and removes a whole class of
    "no match for '2kg sugar'" dead ends. The peeled quantity is handed back so
    the model can reuse it verbatim rather than re-reading it from the message.
    """
    raw = (text or "").strip()
    m = re.match(
        r"^\s*((?:\d+(?:\.\d+)?|\d+\s*/\s*\d+|half|aadha|adha|quarter|pav)"
        r"\s*(?:kg|kgs|g|gm|gms|gram|grams|ml|l|lt|ltr|litre|liter|pc|pcs|piece|pieces|"
        r"dozen|doz|packet|packets|pkt|pack|packs|bottle|bottles|box|boxes)?)\s+(\S.*)$",
        raw, re.IGNORECASE,
    )
    if not m:
        return None, raw
    qty_text, rest = m.group(1).strip(), m.group(2).strip()
    try:
        parse_quantity(qty_text)
    except UnitError:
        return None, raw
    if not rest:
        return None, raw
    return qty_text, rest


def product_by_sku(conn: sqlite3.Connection, sku_code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM products WHERE sku_code = ? COLLATE NOCASE", (sku_code or "",)
    ).fetchone()


def _rows(conn: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT * FROM products WHERE id IN ({marks})", ids
    ).fetchall()
    order = {pid: i for i, pid in enumerate(ids)}
    return sorted(rows, key=lambda r: order[r["id"]])


def find_product_candidates(
    conn: sqlite3.Connection, query: str, *, include_inactive: bool = False,
) -> tuple[list[sqlite3.Row], str]:
    """Return ``(candidates, match_kind)`` from the **best tier that matched**.

    Tiers, strongest first: exact SKU code, exact catalogue name, exact alias,
    word-prefix, substring. Only one tier's hits are returned — mixing a
    substring match into an exact-alias result would bury the answer and make an
    unambiguous query look ambiguous.
    """
    q = (query or "").strip()
    if not q:
        return [], "empty"
    norm = normalize_name(q)
    active = "" if include_inactive else " AND is_active = 1"

    exact_sku = conn.execute(
        f"SELECT * FROM products WHERE sku_code = ? COLLATE NOCASE{active}", (q,)
    ).fetchall()
    if exact_sku:
        return list(exact_sku), "sku_code"

    exact_name = conn.execute(
        f"SELECT * FROM products WHERE normalized_name = ?{active} ORDER BY name", (norm,)
    ).fetchall()
    if exact_name:
        return list(exact_name), "name"

    alias_ids = [r["product_id"] for r in conn.execute(
        "SELECT a.product_id FROM product_aliases a JOIN products p ON p.id = a.product_id"
        f" WHERE a.alias = ?{' AND p.is_active = 1' if not include_inactive else ''}"
        " ORDER BY p.name",
        (norm,),
    ).fetchall()]
    if alias_ids:
        return _rows(conn, alias_ids), "alias"

    prefix_ids = [r["id"] for r in conn.execute(
        "SELECT DISTINCT p.id, p.name FROM products p"
        " LEFT JOIN product_aliases a ON a.product_id = p.id"
        f" WHERE (p.normalized_name LIKE ? OR a.alias LIKE ?){active.replace('is_active', 'p.is_active')}"
        " ORDER BY p.name LIMIT ?",
        (f"{norm}%", f"{norm}%", CANDIDATE_LIMIT),
    ).fetchall()]
    if prefix_ids:
        return _rows(conn, prefix_ids), "prefix"

    sub_ids = [r["id"] for r in conn.execute(
        "SELECT DISTINCT p.id, p.name FROM products p"
        " LEFT JOIN product_aliases a ON a.product_id = p.id"
        f" WHERE (p.normalized_name LIKE ? OR a.alias LIKE ?){active.replace('is_active', 'p.is_active')}"
        " ORDER BY p.name LIMIT ?",
        (f"%{norm}%", f"%{norm}%", CANDIDATE_LIMIT),
    ).fetchall()]
    if sub_ids:
        return _rows(conn, sub_ids), "substring"

    return [], "none"


def preference_hint(prefs: dict[str, str], query_norm: str,
                    candidates: list[sqlite3.Row]) -> dict[str, Any] | None:
    """Which candidate a standing ``default_brand_*`` preference points at.

    Flagged, never applied. See the module docstring.
    """
    for key, value in prefs.items():
        if not key.startswith("default_brand_"):
            continue
        token = key[len("default_brand_"):]
        if token and token in query_norm.split():
            for row in candidates:
                if row["sku_code"].lower() == (value or "").lower():
                    return {
                        "pref_key": key,
                        "sku_code": row["sku_code"],
                        "name": row["name"],
                        "why": (
                            f"The owner has previously set {key} = {value}. Say that you "
                            f"are using their default rather than applying it silently."
                        ),
                    }
    return None


def candidate_block(conn: sqlite3.Connection, query: str, prefs: dict[str, str], *,
                    include_inactive: bool = False) -> dict[str, Any]:
    """One query's worth of resolution, in the shape a reply can quote."""
    qty_text, item_text = split_quantity_prefix(query)
    rows, kind = find_product_candidates(conn, item_text,
                                         include_inactive=include_inactive)
    if not rows and qty_text:
        # "1 dozen eggs" peeled wrongly; retry with the whole phrase.
        rows, kind = find_product_candidates(conn, query,
                                             include_inactive=include_inactive)
        if rows:
            qty_text, item_text = None, query
    block: dict[str, Any] = {
        "query": query,
        "searched_for": item_text,
        "quantity_in_query": qty_text,
        "match_kind": kind,
        "resolution": "unique" if len(rows) == 1 else ("ambiguous" if rows else "none"),
        "candidates": [product_card(r) for r in rows[:CANDIDATE_LIMIT]],
    }
    if len(rows) > 1:
        hint = preference_hint(prefs, normalize_name(item_text), rows)
        if hint:
            block["preference_hint"] = hint
        block["_note"] = (
            "More than one SKU matches. Ask the owner which one — do not pick. "
            "The candidates differ in price and in GST slab."
        )
    elif not rows:
        block["_note"] = (
            "Nothing in the catalogue matches. Do not invent a product: either ask "
            "the owner what it is called, or offer to add it with add_product."
        )
    return block


# ---------------------------------------------------------------------------
# customers
# ---------------------------------------------------------------------------


def customer_by_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM customers WHERE normalized_name = ?", (normalize_name(name),)
    ).fetchone()


def find_customer_candidates(conn: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    norm = normalize_name(query)
    if not norm:
        return []
    exact = conn.execute(
        "SELECT * FROM v_khata_balance WHERE lower(name) = ? OR phone = ?",
        (query.strip().lower(), query.strip()),
    ).fetchall()
    if exact:
        return list(exact)
    return list(conn.execute(
        "SELECT b.* FROM v_khata_balance b JOIN customers c ON c.id = b.customer_id"
        " WHERE c.normalized_name LIKE ? ORDER BY c.name LIMIT ?",
        (f"%{norm}%", CANDIDATE_LIMIT),
    ).fetchall())
