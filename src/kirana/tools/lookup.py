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
The preferred candidate is flagged (``preference_hint``), **every** candidate
stays on the result, and the resolution reads ``default_applies`` rather than
``ambiguous``: he answered this question in an earlier sitting, so it is no
longer open. Applying it is still the model's call and the model is still
expected to say which one it used out loud — memory that silently changes what
a word means is worse than no memory — but a result that goes on describing an
open question is how two product buttons ended up under a sentence that had
already named the product (D262). The shop ships with no brand default so that
the first ``add atta`` genuinely asks (D263).

Five resolutions, and the two that arrived last are the two that used to be
reported as something they were not:

``unique``
    one row, from an exact tier. Act on it.
``ambiguous``
    several rows, nothing to settle it. Ask, quoting the candidates.
``default_applies``
    several rows and his own standing default names one. Act, and say so.
``near_match``
    nothing matched exactly; these are the nearest spellings
    (:mod:`kirana.tools.fuzzy`). **Never** ``unique``, however few rows came
    back — a near miss is a question the tool cannot answer, so the model has to
    put the catalogue name to him before anything is billed.
``none``
    not in the catalogue. Ask what it is called, or offer to add it.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..units import UnitError, parse_quantity
from .common import normalize_name, product_card
from .envelope import money
from .fuzzy import best_matches

__all__ = [
    "CANDIDATE_LIMIT",
    "customer_by_name",
    "find_customer_candidates",
    "find_product_candidates",
    "near_customers",
    "product_by_sku",
    "split_quantity_prefix",
    "unknown_customer_refusal",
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
    word-prefix, substring, and — only when all five have failed — a spelling
    near miss (:mod:`kirana.tools.fuzzy`). Only one tier's hits are returned:
    mixing a substring match into an exact-alias result would bury the answer
    and make an unambiguous query look ambiguous, and letting a near miss stand
    beside an exact hit would do something worse, since the caller can no longer
    tell which rows were spelled correctly.

    The last tier is the only one that can be wrong, which is why it is reported
    under its own ``match_kind`` and never merged into the others.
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

    near_ids = _near_ids(conn, norm, include_inactive=include_inactive)
    if near_ids:
        return _rows(conn, near_ids), "near"

    return [], "none"


def _near_ids(conn: sqlite3.Connection, norm: str, *,
              include_inactive: bool) -> list[int]:
    """The spelling-near-miss tier. Runs only when every exact tier has failed.

    One query builds ``(id, every word that names this product)`` — catalogue
    name, brand and aliases — and :func:`kirana.tools.fuzzy.best_matches` spends
    a per-word edit budget against it. The rules, and the reason each one exists,
    are in that module: this function contributes only the vocabulary.

    Ordered by name so a tie reaches the owner in a stable order rather than in
    insertion order, which would make "which one is first" depend on the day the
    shop happened to add a SKU.
    """
    words = norm.split()
    if not words:
        return []
    active = "" if include_inactive else " WHERE p.is_active = 1"
    rows = conn.execute(
        "SELECT p.id AS id, p.normalized_name AS nn, COALESCE(p.brand,'') AS brand,"
        " COALESCE(group_concat(a.alias, ' '), '') AS aliases"
        " FROM products p LEFT JOIN product_aliases a ON a.product_id = p.id"
        f"{active} GROUP BY p.id ORDER BY p.name"
    ).fetchall()
    vocabulary = [
        (r["id"], frozenset(normalize_name(f"{r['nn']} {r['brand']} {r['aliases']}").split()))
        for r in rows
    ]
    return best_matches(words, vocabulary)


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
    if kind == "near":
        # A spelling near-miss is never a match, however few rows came back.
        # `unique` would let the model bill it without asking, which is the one
        # thing the tier is not allowed to buy. See `kirana.tools.fuzzy`.
        block["resolution"] = "near_match"
        block["_note"] = (
            "Nothing matched exactly. These are the closest catalogue entries, on "
            "spelling alone — treat them as a question, not a find. Say the full "
            "catalogue name back and let him confirm it before anything is billed, "
            "received or priced. If none of them is right, the item is not in the "
            "catalogue: ask what it is called, or offer to add it."
        )
    elif len(rows) > 1:
        hint = preference_hint(prefs, normalize_name(item_text), rows)
        if hint:
            block["preference_hint"] = hint
            # Not ambiguous — decided, with an alternative. He set this default
            # himself, and re-asking a question he has already answered is what
            # made round 3 put two product buttons under a sentence that had
            # already announced which product was being used (P19).
            block["resolution"] = "default_applies"
            block["_note"] = (
                "More than one SKU matches, but his standing default settles it — "
                "that is a decision he has already made, so act on it rather than "
                "asking again. Say out loud which one you used, in the words the "
                "hint gives you. The other candidates are here only so you can "
                "name the alternative if he says that is not what he meant."
            )
        else:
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


def unknown_customer_refusal(tool: str, conn: sqlite3.Connection, name: str, *,
                             khata_amount_display: Any = None) -> dict[str, Any]:
    """The parts of a "no such khata page" refusal, built once for both callers.

    ``billing._unknown_customer`` and ``khata._resolve`` used to build this
    separately and drifted: one filled ``did_you_mean`` from a substring search,
    the other shipped it permanently empty, and both offered the same closed set
    — *"Open a page for <exactly what he typed>"*. One transposed letter in a
    regular customer's name therefore led, in two taps, to a second page for the
    same man with his balance split across the two.

    Returns the ``details``, ``next_steps`` and ``owner_choices`` a refusal
    needs; the sentence stays with each caller, because the billing one has a
    sale in flight and the khata one does not.
    """
    near = near_customers(conn, name)
    details: dict[str, Any] = {
        "name_given": name,
        "did_you_mean": [{"name": c["name"], "phone": c["phone"],
                          "balance": money(c["balance_paise"])} for c in near[:5]],
    }
    if khata_amount_display is not None:
        details["khata_amount"] = khata_amount_display
    if len(near) == 1:
        # One near miss: the likely truth is that this is that person, so the
        # first option is his existing page and the new page is the second.
        # Never the other way round — the cheap-looking option must not be the
        # irreversible one.
        choices = [f"It's {near[0]['name']}", f"Open a page for {name}"]
        steps = [
            (f"Say the near match back — {near[0]['name']} — and ask whether that is "
             f"who he means. Do not assume it."),
            ("Only if he says it is somebody new, call create_customer. Opening a "
             "second page for a name already on the books splits one man's balance "
             "in two."),
        ]
    else:
        # Nothing close, or several: no authored set. Several near names on
        # buttons reads as "pick one of these" when the honest answer may be
        # that none of them is him.
        choices = ([f"Open a page for {name}", "That's the wrong name"]
                   if not near else [])
        steps = [
            "Ask the owner to confirm the name.",
            ("Opening a khata page is a separate, deliberate step — call "
             "create_customer only after the owner confirms."),
        ]
        if near:
            steps.insert(0, "Read the near matches back and ask which of them he means.")
    return {"details": details, "next_steps": steps, "owner_choices": choices}


def customer_by_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM customers WHERE normalized_name = ?", (normalize_name(name),)
    ).fetchone()


def near_customers(conn: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """Khata pages whose name is a spelling near miss for ``query``.

    **Offered, never applied**, and that asymmetry with products is deliberate.
    A wrong product on a bill is one line the owner can see and the invoice can
    be voided; a wrong customer moves money onto somebody else's page and stays
    there until a statement is read. So this feeds the ``did_you_mean`` field of
    the unknown-customer refusal and nothing else — ``_resolve`` in
    :mod:`kirana.tools.khata` still refuses.

    It exists because the refusal's own closed set used to be *"Open a page for
    Ramash"*, which turns one mistyped letter into a second khata page for the
    same man, silently splitting his balance in two. There is no undo for that
    at the counter.
    """
    words = normalize_name(query).split()
    if not words:
        return []
    rows = conn.execute(
        "SELECT id, normalized_name FROM customers ORDER BY name").fetchall()
    ids = best_matches(words, [(r["id"], frozenset(r["normalized_name"].split()))
                               for r in rows])
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return list(conn.execute(
        f"SELECT * FROM v_khata_balance WHERE customer_id IN ({marks}) ORDER BY name",
        ids))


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
