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

Two kinds of memory, and why they are kept apart
------------------------------------------------
The escape hatch had a hole (audit finding M2). ``note_prices = "Maggi 70g MRP
is Rs 25, GST 28%"`` was accepted, stored, and then rendered by the harness into
the per-turn ``<store_context source="database">`` block, in a list introduced
as *"the owner set these"*, next to ``shop_gstin``. A price the model invented in
turn one became durable, database-attributed truth in every later turn, surviving
``/new`` and a restart. That is the answer to "can the agent write a price that
did not come from the DB": yes, through here.

The fix is not to remove the hatch — an owner does say "remember that Ramesh
picks up on Fridays" — but to stop it laundering. So the table now holds two
different kinds of row and never mixes them:

*settings* (``shop_gstin``, ``default_payment_mode``, ``default_brand_atta``, …)
    A closed, enumerated namespace with format validation in the schema.
    Something the shop *is*. Returned as ``preferences``; fed to the harness by
    :meth:`ToolContext.prefs`.

*notes* (``note_*``)
    Free text, attributed to the conversation that produced it, carrying the
    turn it was recorded in. Something that was *said*. Returned under a separate
    ``conversation_notes`` key with an explicit trust warning, and excluded from
    :meth:`ToolContext.prefs` entirely, so no consumer can render one as a shop
    fact by forgetting to filter.

The separation is at the source rather than at each render site on purpose: a
filter that every caller has to remember is a filter one caller will forget.

Validation deliberately is *not* duplicated here. A malformed GSTIN is refused
by a GLOB CHECK in the schema and the refusal is translated back into a
sentence by ``common._DB_RULES``, because a validation rule written in two places
is a validation rule that will disagree with itself.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .context import NOTE_PREFIX, ToolContext
from .envelope import RefusalCode, ToolResult, ok, refuse
from .lookup import product_by_sku
from .registry import register
from .schema import obj, string

__all__: list[str] = []

#: What is said about a ``note_*`` value every single time one is read back. It
#: is deliberately blunt and deliberately repeated on every note, because the
#: failure mode is a model skimming a list and treating row nine like row one.
NOTE_TRUST_WARNING = (
    "Recalled from an earlier conversation, not a shop record. Treat it as "
    "something the owner said, not as a fact the books hold. Never quote a "
    "price, GST slab, stock figure, HSN code or GSTIN from a note — look those "
    "up with find_products or get_preferences, which read the ledger."
)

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
    "low_stock_alert": "Mention items at or below reorder level after a sale.",
    "language": "Reply language: 'en', 'hi' or 'hinglish'.",
}

#: A ``default_brand_<thing>`` key may be created for any word, since the owner
#: decides what "atta" or "oil" defaults to. The value must still be a real SKU.
_SKU_VALUED_PREFIX = "default_brand_"
_FREE_TEXT_PREFIX = NOTE_PREFIX


# ---------------------------------------------------------------------------
# says — the owner-facing rendering of a setting
# ---------------------------------------------------------------------------

#: How each setting reads **out loud**, as a sentence addressed to the owner.
#:
#: This is ``money()``'s ``display`` field, one domain over, and it exists for
#: the same reason. A tool that returns ``{"paise": 5600}`` and trusts the model
#: to write "₹56.00" is a tool that will eventually be quoted as "5600". A tool
#: that returns ``default_payment_mode = upi`` and trusts the model to write
#: "payments default to UPI" is the same bet, and it lost twice in live runs: the
#: owner asked what the shop remembers and got twelve snake_case keys back,
#: including ``default_brand_atta = AASH-ATTA-5KG`` — a shelf code where a brand
#: name belonged — and ``low_stock_alert = 1``.
#:
#: The playbook told the model not to do that, in detail, and was rewritten once
#: after the first failure. It failed again identically. The reason is worth
#: writing down rather than trying a third phrasing: reading a preference back
#: correctly requires *transforming* the data — key to sentence, SKU code to
#: product name, ``"1"`` to "I'll flag anything running low" — and one of those
#: transformations needed a second tool call (``find_products``) in the middle of
#: composing a reply. Guidance loses to the pressure of the turn exactly there.
#: The tool already has the row and the catalogue join; it costs nothing here and
#: it is the difference between the model *quoting* and the model *rewriting*.
#:
#: Nothing in this map is a shop fact. Every value is interpolated from the
#: database — no price, no slab, no product name, no GSTIN is written here.
_SAYS: dict[str, str] = {
    "shop_name": "Bills print in the name {value}.",
    "shop_legal_name": "The registered name on the GST certificate is {value}.",
    "shop_address": "The address printed on invoices is {value}.",
    "shop_gstin": "The GSTIN on your invoices is {value}.",
    "shop_phone": "The phone number in the invoice footer is {value}.",
    "invoice_series": "Bill numbers run as {value}/<financial year>/0001.",
    "shop_state_code": "The shop is registered in state code {value}, which is what "
                       "decides CGST+SGST against IGST.",
    "shop_state_name": "The shop's state prints as {value}.",
}

#: Values that are codes rather than words, rendered for speech.
_SAYS_PAYMENT = {"cash": "cash", "upi": "UPI", "card": "card", "khata": "khata"}
_SAYS_LANGUAGE = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish"}


def _says(conn: sqlite3.Connection, key: str, value: str) -> str:
    """One setting, as a sentence the owner could hear read out.

    Falls back to a plain "X is set to Y" rather than raising or returning
    ``None``: an unrenderable setting must still come back as *something*
    speakable, because the alternative is the model reaching for the key name.
    """
    text = str(value)
    if key in _SAYS:
        return _SAYS[key].format(value=text)
    if key == "default_payment_mode":
        return (f"Payments are taken as {_SAYS_PAYMENT.get(text.lower(), text)} "
                f"unless you say otherwise.")
    if key == "language":
        # Imperative, not descriptive, and that is the whole edit (D267).
        #
        # It used to read *"Replies come back in English."* — a statement about
        # what happens, with nothing in it to act on. The live read-back
        # transcribed it into Hinglish and produced the one line in the answer
        # that the message containing it disproved. Every other sentence in this
        # map is a standing instruction the model can follow; this one described
        # a behaviour nothing in the system enforced, so nothing followed it.
        #
        # It cannot become a guard — a reply language is not a figure and no
        # transaction can hold it — so the honest move is to make it the same
        # kind of sentence as the rest, addressed to him, and to leave the
        # enforcement question written down rather than pretended away.
        #
        # The word "language" is deliberately absent from the sentence: a
        # setting's own key must never appear in the sentence that reads it out,
        # and here the key happens to be an ordinary English word. The surface
        # test that enforces that rule caught it.
        return (f"Reply in {_SAYS_LANGUAGE.get(text.lower(), text)} — switch only "
                f"if you ask for something else.")
    if key == "low_stock_alert":
        return ("Anything running low gets flagged after a sale."
                if text == "1" else "Low stock is not flagged after a sale.")
    if key.startswith(_SKU_VALUED_PREFIX):
        word = key[len(_SKU_VALUED_PREFIX):].replace("_", " ")
        # The join the playbook was asking the model to make with a second tool
        # call mid-composition. It is one indexed lookup here.
        product = product_by_sku(conn, text)
        if product is not None:
            return f"When you just say {word}, it means {product['name']}."
        return (f"{word.capitalize()} is set to default to a product that is no longer "
                f"in the catalogue, so it is not being applied.")
    return f"{key.replace('_', ' ')} is set to {text}."


@register(
    "get_preferences",
    skill="preferences",
    mutating=False,
    rules=(("preferences are read from the database every turn, not from the "
           "conversation — that is what makes them survive /new"),
           ("free-text note_* recall is returned separately from shop settings and "
           "never as a shop fact")),
    description=(
        "Read the shop's standing settings: shop identity and GSTIN for invoices, "
        "default payment mode, default brands, language. These persist across chats. "
        "Read them before assuming a default rather than guessing one. Every setting "
        "comes back with a 'says' sentence already written for the owner — quote that, "
        "the way you quote a money 'display' string; the 'key' and 'value' fields are "
        "identifiers for set_preference and are not for saying out loud. Free-text "
        "note_* items come back in a SEPARATE 'conversation_notes' block: those are "
        "things said in an earlier chat, not shop records, and no price, slab, stock "
        "figure or GSTIN may ever be quoted from one."
    ),
    schema=obj({"keys": {"type": "array", "items": {"type": "string"},
                         "description": "Specific keys. Omit for everything."}},
               required=[]),
)
def get_preferences(ctx: ToolContext, conn: sqlite3.Connection, *,
                    keys: list[str] | None = None) -> ToolResult:
    prefs = ctx.prefs()
    notes = ctx.notes()
    if keys:
        wanted = set(keys)
        prefs = {k: v for k, v in prefs.items() if k in wanted}
        notes = {k: v for k, v in notes.items() if k in wanted}
    rows = conn.execute(
        "SELECT pref_key, description, updated_at FROM owner_prefs"
        " WHERE owner_id IN ('*', ?)", (ctx.owner_id,)).fetchall()
    described = {r["pref_key"]: r for r in rows}
    # Which rows this owner actually chose, as opposed to what the shop was set
    # up with. "What do you remember about me?" is a question about the first
    # kind; answering it with the invoice address block is why the live reply
    # ran to twelve lines nobody asked for.
    chosen = {r["pref_key"] for r in conn.execute(
        "SELECT pref_key FROM owner_prefs WHERE owner_id=?", (ctx.owner_id,))}

    listed = [{
        "key": k, "value": v,
        "says": _says(conn, k, v),
        "set_by": "owner" if k in chosen else "shop setup",
        "what_it_does": (described[k]["description"] if k in described
                         else KNOWN_PREFS.get(k)),
    } for k, v in sorted(prefs.items())]

    data = {
        "owner_id": ctx.owner_id,
        "source": "owner_prefs table",
        "preferences": listed,
        # The same discipline as money's {paise, display}: both are present, and
        # exactly one of them is the thing to say out loud. Split by provenance
        # because the two answer different questions.
        "read_back": {
            "owner_set": [p["says"] for p in listed if p["set_by"] == "owner"],
            "shop_setup": [p["says"] for p in listed if p["set_by"] != "owner"],
            "_how": ("Read the sentences in owner_set — they are already written for "
                     "the owner and need no rewriting. shop_setup is the invoice "
                     "identity block; give it only if he asked for it, and summarise "
                     "rather than listing it. Never say a 'key' or a raw 'value': "
                     "those are identifiers for set_preference, the way 'paise' is "
                     "for arithmetic and 'display' is for speaking."),
        },
        "_note": ("These are shop settings. They live in the database, not in this "
                  "conversation, so starting a new chat does not clear them."),
    }
    # Kept out of `preferences` on purpose — see the module docstring and
    # ToolContext.prefs. Mixing the two is how a price the model made up once
    # becomes something the shop appears to assert.
    if notes:
        data["conversation_notes"] = [{
            "key": k, "text": v,
            "recorded_at": described[k]["updated_at"] if k in described else None,
            "source": "agent_note",
            "trust": NOTE_TRUST_WARNING,
        } for k, v in sorted(notes.items())]
        data["_notes_warning"] = (
            "conversation_notes are NOT shop facts. They are free text this agent "
            "wrote down when the owner asked it to remember something. They are not "
            "validated against anything and nothing in the ledger agrees with them by "
            "construction. Say 'you told me…' when using one; never say 'the price "
            "is…' from one."
        )
    return ok("get_preferences", data)


@register(
    "set_preference",
    skill="preferences",
    mutating=True,
    rules=("the key namespace is closed and enumerated; unknown keys are refused",
           "a default_brand_* value must resolve to a real SKU",
           ("note_* is stored as conversation recall, never as a shop fact, and is "
           "kept out of the grounded settings block"),
           ("format validation (GSTIN, state code, payment mode) is the schema's, "
           "not duplicated here")),
    description=(
        "Remember a standing setting — 'always assume UPI unless I say cash', which "
        "brand a bare word like 'atta' should mean, the shop's GSTIN. Saved against "
        "this owner "
        "and applied in every future chat. Only real preference keys are accepted; an "
        "unknown key is refused with the list of real ones, so do not invent settings. "
        "A 'note_<word>' key stores free text the owner asked you to remember; it is "
        "filed as conversation recall, NOT as a shop record, so never put a price, GST "
        "slab, stock level or HSN code in one — those belong in the catalogue and are "
        "changed with receive_stock or add_product."
    ),
    schema=obj(
        {
            "key": string("The preference key. Use get_preferences to see them. "
                          "'default_brand_<word>' is allowed for any word the owner "
                          "wants a default for, and its value must be a sku_code. "
                          "'note_<word>' stores free text as conversation recall."),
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
                     "also_allowed": [
                         f"{_SKU_VALUED_PREFIX}<word> (value must be a sku_code)",
                         (f"{_FREE_TEXT_PREFIX}<word> (free text, filed as conversation "
                          f"recall — never treated as a shop record)")]},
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
    elif normalized in ("low_stock_alert",):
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

    # The description column is the provenance record. For a note it names the
    # turn that produced it, so a row can always be traced back to a message
    # rather than looking like something the shop was configured with.
    if free_text:
        description = (
            f"Conversation recall, not a shop record. Written down by the agent on "
            f"the owner's instruction in turn {ctx.turn_key or 'unknown'}. "
            f"{NOTE_TRUST_WARNING}"
        )
    else:
        description = KNOWN_PREFS.get(normalized, "Set by the owner in conversation.")

    conn.execute(
        "INSERT INTO owner_prefs(owner_id, pref_key, pref_value, value_type, description,"
        " updated_at) VALUES (?,?,?,?,?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        " ON CONFLICT(owner_id, pref_key) DO UPDATE SET pref_value=excluded.pref_value,"
        " value_type=excluded.value_type, description=excluded.description,"
        " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
        (ctx.owner_id, normalized, text, value_type, description),
    )

    data = {
        "key": normalized,
        "value": text,
        "kind": "conversation_note" if free_text else "shop_setting",
        "previous_value": previous["pref_value"] if previous else None,
        "shop_default": shop_default["pref_value"] if shop_default else None,
        "applies_to": ctx.owner_id,
        "_note": ("Stored in the database, outside the conversation. It will still "
                  "apply in a brand new chat."),
    }
    if not free_text:
        # Confirming a setting is a read-back of one row, so it gets the same
        # sentence get_preferences would give it. Written once, in one place: a
        # confirmation phrased differently from the later recall is how the owner
        # ends up unsure whether the two are the same setting.
        data["says"] = _says(conn, normalized, text)
    if free_text:
        data["trust"] = NOTE_TRUST_WARNING
        data["_note"] = (
            "Written down as a note from this conversation. It survives a new chat, "
            "but it is filed as something the owner said — not as a shop record — and "
            "it will never be read back as a price, a slab or a stock figure. Tell the "
            "owner you have made a note of it."
        )
    return ok(tool, data)
