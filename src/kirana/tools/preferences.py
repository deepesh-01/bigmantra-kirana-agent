"""Skill: preferences — memory that lives outside the context window.

Two tools, because a preference is only two things: something you read and
something you write. What makes this hard part #9 rather than a key-value store
is *where* the state lives: in ``owner_prefs``, in SQLite, read fresh on every
turn. Nothing about it is carried in the conversation, so ``/new`` clears the
chat and the shop still knows its own GSTIN, its default tender and which atta
the owner means.

**The key namespace is closed on purpose.** ``set_preference`` refuses an
unrecognised key and lists the real ones, with one exception: keys beginning
``note_`` accept free text. Without that boundary the model would quietly turn
the preferences table into a scratchpad for conversation state, which is exactly
the failure the "memory outside the context window" requirement is testing —
memory that nobody can enumerate or audit is not memory, it is a leak.

Validation deliberately is *not* duplicated here. A malformed GSTIN is refused
by a GLOB CHECK in the schema and the refusal is translated back into a
sentence, because a validation rule written in two places is a validation rule
that will disagree with itself.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .context import ToolContext
from .envelope import RefusalCode, ToolResult, ok, refuse
from .lookup import product_by_sku
from .registry import register
from .schema import obj, string

__all__: list[str] = []

#: Keys the shop understands, with what each one changes. The description is
#: returned in the refusal for an unknown key, so the model can offer the owner
#: something real instead of inventing a setting.
KNOWN_PREFS: dict[str, str] = {
    "shop_name": "Trading name printed on every invoice.",
    "shop_legal_name": "Registered name as on the GST certificate.",
    "shop_address": "Supplier address block on the invoice.",
    "shop_gstin": "The shop's GSTIN. Must be well-formed; the database refuses "
                  "anything that is not.",
    "shop_state_code": "Two-digit GST state code. Decides CGST+SGST vs IGST.",
    "shop_state_name": "State name printed beside the code.",
    "shop_phone": "Contact line in the invoice footer.",
    "invoice_series": "Prefix of the per-financial-year invoice serial, e.g. 'INV'.",
    "default_payment_mode": "Tender assumed when the owner does not say. "
                            "'always assume UPI unless I say cash'.",
    "default_brand_atta": "Which SKU 'atta' means when unqualified. Must be a real "
                          "sku_code. Flagged at lookup time, never applied silently.",
    "round_off_invoice_total": "Show the round-off line on the invoice. '1' or '0'.",
    "low_stock_alert": "Mention items at or below reorder level after a sale.",
    "language": "Reply language: 'en', 'hi' or 'hinglish'.",
}

#: A ``default_brand_<thing>`` key may be created for any word, since the owner
#: decides what "atta" or "oil" defaults to. The value must still be a real SKU.
_SKU_VALUED_PREFIX = "default_brand_"
_FREE_TEXT_PREFIX = "note_"


@register(
    "get_preferences",
    skill="preferences",
    mutating=False,
    rules=(("preferences are read from the database every turn, not from the "
           "conversation — that is what makes them survive /new"),),
    description=(
        "Read the shop's standing preferences: shop identity and GSTIN for invoices, "
        "default payment mode, default brands, language. These persist across chats. "
        "Read them before assuming a default rather than guessing one."
    ),
    schema=obj({"keys": {"type": "array", "items": {"type": "string"},
                         "description": "Specific keys. Omit for everything."}},
               required=[]),
)
def get_preferences(ctx: ToolContext, conn: sqlite3.Connection, *,
                    keys: list[str] | None = None) -> ToolResult:
    prefs = ctx.prefs()
    if keys:
        prefs = {k: v for k, v in prefs.items() if k in set(keys)}
    described = conn.execute(
        "SELECT pref_key, description FROM owner_prefs WHERE owner_id='*'").fetchall()
    notes = {r["pref_key"]: r["description"] for r in described}
    return ok("get_preferences", {
        "owner_id": ctx.owner_id,
        "preferences": [{"key": k, "value": v,
                         "what_it_does": notes.get(k) or KNOWN_PREFS.get(k)}
                        for k, v in sorted(prefs.items())],
        "_note": ("These live in the database, not in this conversation. Starting a new "
                  "chat does not clear them."),
    })


@register(
    "set_preference",
    skill="preferences",
    mutating=True,
    rules=("the key namespace is closed and enumerated; unknown keys are refused",
           "a default_brand_* value must resolve to a real SKU",
           ("format validation (GSTIN, state code, payment mode) is the schema's, "
           "not duplicated here")),
    description=(
        "Remember a standing preference — 'always assume UPI unless I say cash', "
        "'default atta = Aashirvaad 5kg', the shop's GSTIN. Saved against this owner "
        "and applied in every future chat. Only real preference keys are accepted; an "
        "unknown key is refused with the list of real ones, so do not invent settings."
    ),
    schema=obj(
        {
            "key": string("The preference key. Use get_preferences to see them. "
                          "'default_brand_<word>' is allowed for any word the owner "
                          "wants a default for, and its value must be a sku_code."),
            "value": string("The value, as a string. For default_brand_* keys this is "
                            "an exact sku_code from find_products."),
        },
        required=["key", "value"],
    ),
)
def set_preference(ctx: ToolContext, conn: sqlite3.Connection, *, key: str,
                   value: Any) -> ToolResult:
    tool = "set_preference"
    normalized = str(key or "").strip().lower()
    text = str(value).strip()
    if not normalized:
        return refuse(tool, RefusalCode.INVALID_ARGUMENT, "A preference needs a key.")

    known = normalized in KNOWN_PREFS
    sku_valued = normalized.startswith(_SKU_VALUED_PREFIX)
    free_text = normalized.startswith(_FREE_TEXT_PREFIX)
    if not (known or sku_valued or free_text):
        return refuse(
            tool, RefusalCode.UNKNOWN_PREFERENCE,
            f"{normalized!r} is not a preference the shop knows how to act on. Storing "
            f"it would be a note nothing ever reads.",
            details={"known_keys": [{"key": k, "what_it_does": v}
                                    for k, v in KNOWN_PREFS.items()],
                     "also_allowed": [(f"{_SKU_VALUED_PREFIX}<word> (value must be a "
                                      f"sku_code)"), (f"{_FREE_TEXT_PREFIX}<word> "
                                                    f"(free text the agent can read back)")]},
            next_steps=[("Tell the owner what the shop can actually remember and ask "
                        "which of those they meant.")],
        )

    value_type = "string"
    if sku_valued:
        product = product_by_sku(conn, text)
        if product is None:
            from .lookup import candidate_block
            block = candidate_block(conn, text, ctx.prefs())
            return refuse(
                tool, RefusalCode.UNKNOWN_PRODUCT,
                f"{text!r} is not a SKU code, so '{normalized}' would point at nothing.",
                details={"did_you_mean": block.get("candidates", [])[:5]},
                next_steps=[("Resolve the product with find_products and use its exact "
                            "sku_code.")],
            )
        value_type = "sku"
        text = product["sku_code"]
    elif normalized in ("round_off_invoice_total", "low_stock_alert"):
        truthy = text.lower() in ("1", "true", "yes", "on", "haan")
        text, value_type = ("1" if truthy else "0"), "bool"

    if free_text and len(text) > 500:
        return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                      "A remembered note must be under 500 characters. Preferences are "
                      "settings, not a diary.")

    previous = conn.execute(
        "SELECT pref_value FROM owner_prefs WHERE owner_id=? AND pref_key=?",
        (ctx.owner_id, normalized)).fetchone()
    shop_default = conn.execute(
        "SELECT pref_value FROM owner_prefs WHERE owner_id='*' AND pref_key=?",
        (normalized,)).fetchone()

    conn.execute(
        "INSERT INTO owner_prefs(owner_id, pref_key, pref_value, value_type, description,"
        " updated_at) VALUES (?,?,?,?,?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        " ON CONFLICT(owner_id, pref_key) DO UPDATE SET pref_value=excluded.pref_value,"
        " value_type=excluded.value_type,"
        " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
        (ctx.owner_id, normalized, text, value_type,
         KNOWN_PREFS.get(normalized, "Set by the owner in conversation.")),
    )

    return ok(tool, {
        "key": normalized,
        "value": text,
        "previous_value": previous["pref_value"] if previous else None,
        "shop_default": shop_default["pref_value"] if shop_default else None,
        "applies_to": ctx.owner_id,
        "_note": ("Stored in the database, outside the conversation. It will still "
                  "apply in a brand new chat."),
    })
