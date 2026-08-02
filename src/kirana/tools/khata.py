"""Skill: khata — the credit book. Five tools.

Khata is a separate skill from billing even though a credit *sale* is finalized
by ``finalize_bill``. The line is drawn at what the owner is doing: billing is
"a customer is at the counter and goods are leaving"; khata is "the book". They
share one row type (``payments``) and nothing else — a khata question never
touches stock, and a bill never opens a customer page.

**Opening a page is a deliberate act.** ``create_customer`` exists precisely so
that no other tool creates one as a side effect. "Ramesh paid ₹300" when there
is no Ramesh must produce a question, not a new page — a khata book with a
misspelled duplicate page is how a shop loses money, which is also why
``customers.normalized_name`` is UNIQUE.

**Two failures that look the same and are not.** Settling for a customer who
does not exist, and settling for a customer who exists and owes nothing, are
different sentences to a shopkeeper ("who's Ramesh?" vs "Ramesh is clear"). The
database cannot tell them apart usefully — the settlement trigger fires before
the foreign key resolves, so an unknown customer id is reported as "no
outstanding balance". So these tools **resolve the customer first** and return
``UNKNOWN_CUSTOMER`` with near-matches, or ``KHATA_NO_BALANCE`` with the actual
balance. That distinction is hard part #7 and it is made here, in the tool, on
purpose.

**The ad-hoc charge.** The brief names ``put ₹500 on Ramesh's credit`` — a
credit charge with no bill behind it. There is no sanctioned path for it through
``payments``, which requires a ``bill_id`` for ``mode='khata'``, and rightly so:
a bill-less khata payment already means *settlement* to the trigger, so
overloading it would make a charge and a settlement indistinguishable.
:func:`record_khata_charge` therefore writes the ``khata_entries`` row directly,
as an entry with no ``payment_id`` and no ``bill_id`` and a **mandatory reason**.
The alternatives, and the constraint the schema still needs, are written up in
``docs/TOOLS.md``. What is *not* acceptable is fabricating a one-line bill for
goods nobody identified: that would put an invoice serial and a tax liability
against a figure the owner just said out loud.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..money import format_paise
from . import confirm
from .common import normalize_name, parse_money_arg
from .context import ToolContext
from .envelope import RefusalCode, ToolResult, money, ok, refuse
from .inventory import _retool
from .lookup import customer_by_name, find_customer_candidates, unknown_customer_refusal
from .registry import register
from .schema import integer, obj, string

__all__: list[str] = []

SETTLEMENT_MODES = ("cash", "upi", "card")


def _balance(conn: sqlite3.Connection, customer_id: int) -> int:
    row = conn.execute(
        "SELECT balance_paise FROM v_khata_balance WHERE customer_id=?", (customer_id,)
    ).fetchone()
    return row["balance_paise"] if row else 0


def _resolve(tool: str, conn: sqlite3.Connection, name: str) -> sqlite3.Row | ToolResult:
    """Exactly one customer, or a refusal that says which of the two things went wrong."""
    if not (name or "").strip():
        return refuse(tool, RefusalCode.UNKNOWN_CUSTOMER, "No customer name was given.",
                      next_steps=["Ask the owner whose khata this is."])
    exact = customer_by_name(conn, name)
    if exact is not None:
        return exact
    near = find_customer_candidates(conn, name)
    if len(near) == 1:
        row = conn.execute("SELECT * FROM customers WHERE id=?",
                           (near[0]["customer_id"],)).fetchone()
        return row
    if len(near) > 1:
        return refuse(
            tool, RefusalCode.AMBIGUOUS_CUSTOMER,
            f"{len(near)} khata pages match {name!r}.",
            details={"candidates": [{"name": c["name"], "phone": c["phone"],
                                     "balance": money(c["balance_paise"])} for c in near]},
            next_steps=["Read the names and balances back and ask the owner which one.",
                        "Do not pick one."],
        )
    # Built by `lookup.unknown_customer_refusal` rather than here, so this
    # refusal and the billing-side one cannot drift: the owner meets one
    # question, not two dialects of it. It is also where the near-miss names go
    # — a mistyped letter must reach the page that exists rather than offering
    # to open a second one for the same man.
    parts = unknown_customer_refusal(tool, conn, name)
    return refuse(
        tool, RefusalCode.UNKNOWN_CUSTOMER,
        f"There is no khata page for {name!r}. Note this is different from having "
        f"nothing outstanding — there is no page at all.",
        **parts,
    )


# ===========================================================================

@register(
    "find_customers",
    skill="khata",
    mutating=False,
    rules=("balances are derived from the ledger; there is no stored balance to drift",),
    description=(
        "Look up khata customers by name or phone and get their outstanding balance. "
        "With no query it lists everyone who currently owes money — 'who owes me?'. If "
        "more than one name matches, ask the owner which; do not choose."
    ),
    schema=obj({"query": string("A name or phone as the owner said it. Omit to list "
                                "everyone with a balance.")}, required=[]),
)
def find_customers(ctx: ToolContext, conn: sqlite3.Connection, *,
                   query: str | None = None) -> ToolResult:
    if query:
        rows = find_customer_candidates(conn, query)
        resolution = "unique" if len(rows) == 1 else ("ambiguous" if rows else "none")
    else:
        rows = conn.execute(
            "SELECT * FROM v_khata_balance WHERE balance_paise <> 0"
            " ORDER BY balance_paise DESC").fetchall()
        resolution = "list"
    total = sum(r["balance_paise"] for r in rows)
    return ok("find_customers", {
        "resolution": resolution,
        "customers": [{
            "name": r["name"], "phone": r["phone"],
            "balance": money(r["balance_paise"]),
            "owes_the_shop": r["balance_paise"] > 0,
            "credit_limit": money(r["credit_limit_paise"]) if r["credit_limit_paise"]
            else None,
            "entries": r["entry_count"],
            "last_activity": r["last_activity_at"],
        } for r in rows],
        "total_outstanding": money(total),
        "_note": ("A positive balance means the customer owes the shop. A negative "
                  "balance is an advance the shop is holding."),
    })


@register(
    "create_customer",
    skill="khata",
    mutating=True,
    rules=(("one khata page per name (UNIQUE normalized_name) — no other tool creates "
           "a customer as a side effect"),
           "an opening balance is posted as an 'opening' ledger entry, never a column"),
    description=(
        "Open a new khata page. Do this only when the owner has confirmed the person is "
        "new — no other tool creates a customer, so a misspelled name becomes a second "
        "page and the shop loses track of the money. If the name already exists this is "
        "refused and the existing page is returned."
    ),
    schema=obj(
        {
            "name": string("The name as the owner says it. Ask for a distinguishing "
                           "name ('Ramesh Tailor') if a plain first name already exists."),
            "phone": string("Digits only, if the owner gave one."),
            "opening_balance_rupees": string(
                "Only if carrying a balance over from the paper book."),
            "credit_limit_rupees": string("Only if the owner set one."),
            "note": string("Anything worth remembering about them."),
        },
        required=["name"],
    ),
)
def create_customer(ctx: ToolContext, conn: sqlite3.Connection, *, name: str,
                    phone: str | None = None, opening_balance_rupees: Any = None,
                    credit_limit_rupees: Any = None, note: str | None = None) -> ToolResult:
    tool = "create_customer"
    if not (name or "").strip():
        return refuse(tool, RefusalCode.INVALID_ARGUMENT, "A khata page needs a name.")
    existing = customer_by_name(conn, name)
    if existing is not None:
        return refuse(
            tool, RefusalCode.DUPLICATE_CUSTOMER,
            f"There is already a khata page for {existing['name']}.",
            details={"existing": {"name": existing["name"], "phone": existing["phone"],
                                  "balance": money(_balance(conn, existing["id"]))}},
            next_steps=["Ask the owner whether this is the same person.",
                        ("If it is a different person, ask for a distinguishing name "
                        "such as 'Ramesh Tailor'.")],
        )

    opening = 0
    if opening_balance_rupees not in (None, ""):
        parsed = parse_money_arg(opening_balance_rupees, "opening_balance_rupees")
        if isinstance(parsed, ToolResult):
            return _retool(parsed, tool)
        opening = parsed
    limit = None
    if credit_limit_rupees not in (None, ""):
        parsed = parse_money_arg(credit_limit_rupees, "credit_limit_rupees")
        if isinstance(parsed, ToolResult):
            return _retool(parsed, tool)
        limit = parsed

    conn.execute(
        "INSERT INTO customers(name, normalized_name, phone, credit_limit_paise, note)"
        " VALUES (?,?,?,?,?)",
        (name.strip(), normalize_name(name), (phone or "").strip() or None, limit, note),
    )
    customer_id = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    if opening:
        conn.execute(
            "INSERT INTO khata_entries(customer_id, entry_type, delta_paise, reason, actor)"
            " VALUES (?, 'opening', ?, ?, ?)",
            (customer_id, opening, "carried over from the paper khata book", ctx.actor),
        )

    return ok(tool, {
        "customer": {"name": name.strip(), "phone": phone,
                     "balance": money(_balance(conn, customer_id)),
                     "credit_limit": money(limit) if limit else None},
        "_note": "A khata balance is the sum of the ledger; there is no stored figure "
                 "to fall out of date.",
    })


@register(
    "record_khata_charge",
    skill="khata",
    mutating=True,
    rules=("the only sanctioned direct write to khata_entries: a charge with no bill",
           "a reason is mandatory — an unexplained charge is unarguable later",
           "the customer must already exist",
           "no stock moves; the reply must say so"),
    description=(
        "Put an amount on a customer's credit with no bill behind it — 'put this much "
        "on Ramesh's credit'. Use this only when the owner states a lump sum. If they "
        "are listing goods, build a bill and finalize it with mode 'khata' instead, so the "
        "stock moves and the sale is taxed. NOTHING IS DECREMENTED FROM STOCK here; say "
        "that in the reply."
    ),
    schema=obj(
        {
            "customer_name": string("Whose page. Must already exist."),
            "amount_rupees": string(
                "The amount going on credit. Just the number, as he said it."),
            "reason": string("What it is for, in the owner's words. Mandatory."),
        },
        required=["customer_name", "amount_rupees", "reason"],
    ),
)
def record_khata_charge(ctx: ToolContext, conn: sqlite3.Connection, *,
                        customer_name: str, amount_rupees: Any,
                        reason: str) -> ToolResult:
    tool = "record_khata_charge"
    customer = _resolve(tool, conn, customer_name)
    if isinstance(customer, ToolResult):
        return customer
    if not (reason or "").strip():
        return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                      "A credit charge with no bill behind it must say what it is for.",
                      next_steps=["Ask the owner what the ₹ amount was for."])
    amount = parse_money_arg(amount_rupees, "amount_rupees")
    if isinstance(amount, ToolResult):
        return _retool(amount, tool)
    if amount <= 0:
        return refuse(tool, RefusalCode.BAD_AMOUNT,
                      "A charge must be a positive amount.",
                      details={"given": amount_rupees},
                      next_steps=["If the customer paid, use record_khata_payment."])

    before = _balance(conn, customer["id"])
    # The one sanctioned direct write to khata_entries. The schema now backs it:
    # a 'charge' with no payment_id must have no bill_id, a non-empty reason and
    # an idempotency key — so a redelivered "put ₹500 on Ramesh's credit"
    # collides on the row itself, not only in the central replay table.
    conn.execute(
        "INSERT INTO khata_entries(customer_id, entry_type, delta_paise, reason, actor,"
        " idempotency_key) VALUES (?, 'charge', ?, ?, ?, ?)",
        (customer["id"], amount, reason.strip(), ctx.actor,
         ctx.current_idempotency_key or f"charge:{customer['id']}:{amount}:{reason[:40]}"),
    )
    after = _balance(conn, customer["id"])
    return ok(tool, {
        "customer": customer["name"],
        "charged": money(amount),
        "reason": reason.strip(),
        "balance_before": money(before),
        "balance_now": money(after),
        "_note": ("Recorded on the khata only. No stock was decremented and no tax "
                  "invoice was issued — say so, in case the owner meant to bill goods."),
    })


@register(
    "record_khata_payment",
    skill="khata",
    mutating=True,
    rules=(("an unknown customer and a customer with nothing outstanding are different "
           "refusals, resolved here because the database cannot tell them apart"),
           ("a payment larger than the balance needs a confirmation token; it then "
           "becomes a recorded advance"),
           "the ledger entry is written by a trigger on payments, not by this tool",
           "idempotent: a redelivered 'Ramesh paid 300' does not credit twice"),
    description=(
        "Record a customer settling their khata — 'Ramesh paid, put it against his "
        "khata'. The ledger entry is posted by the database from the payment, so the "
        "book cannot be missed. "
        "Refused if there is no such customer, and separately if that customer owes "
        "nothing. Paying more than is owed is refused until confirmed, then recorded as "
        "an advance."
    ),
    schema=obj(
        {
            "customer_name": string("Who paid."),
            "amount_rupees": string("How much he paid. Just the number, as he said it."),
            # The sentence matters as much as the list. A refused enum hands the
            # description back to the model in `argument_means`, so the reason
            # 'khata' is missing travels with the refusal instead of leaving it
            # reading as a typo.
            "mode": string("How they paid. A khata cannot be settled with more khata — "
                           "that would be a fresh sale on credit, not a payment.",
                           enum=list(SETTLEMENT_MODES), default="cash"),
            "reference": string("UPI reference or card last four, if given."),
            "confirm_token": string(
                "Only when re-sending after a KHATA_OVERPAY refusal."),
        },
        required=["customer_name", "amount_rupees"],
    ),
)
def record_khata_payment(ctx: ToolContext, conn: sqlite3.Connection, *,
                         customer_name: str, amount_rupees: Any, mode: str = "cash",
                         reference: str | None = None,
                         confirm_token: str | None = None) -> ToolResult:
    tool = "record_khata_payment"
    customer = _resolve(tool, conn, customer_name)
    if isinstance(customer, ToolResult):
        return customer
    if mode not in SETTLEMENT_MODES:
        return refuse(tool, RefusalCode.INVALID_ARGUMENT,
                      f"{mode!r} is not a way to settle a khata.",
                      details={"valid": list(SETTLEMENT_MODES)},
                      next_steps=["A khata cannot be settled with more khata."])
    amount = parse_money_arg(amount_rupees, "amount_rupees")
    if isinstance(amount, ToolResult):
        return _retool(amount, tool)
    if amount <= 0:
        return refuse(tool, RefusalCode.BAD_AMOUNT, "A payment must be positive.",
                      details={"given": amount_rupees})

    balance = _balance(conn, customer["id"])
    if balance <= 0:
        return refuse(
            tool, RefusalCode.KHATA_NO_BALANCE,
            f"{customer['name']} has nothing outstanding"
            + (f" — the shop is holding an advance of {format_paise(-balance)}."
               if balance < 0 else ".")
            + " There is no khata to settle.",
            details={"customer": customer["name"], "balance": money(balance)},
            next_steps=[
                "Tell the owner the page is clear — this is NOT 'no such customer'.",
                ("If the customer is paying in advance, that is an overpayment and "
                "needs the owner's confirmation."),
            ],
        )

    overpay_ack = 0
    if amount > balance:
        payload = {"customer_id": customer["id"], "amount_paise": amount,
                   "balance_paise": balance}
        valid, why = confirm.verify(confirm_token, confirm.ConfirmKind.KHATA_OVERPAY,
                                    payload, conn=conn, turn_key=ctx.turn_key)
        if not valid:
            return refuse(
                tool, RefusalCode.KHATA_OVERPAY,
                f"{customer['name']} owes {format_paise(balance)} but is paying "
                f"{format_paise(amount)} — {format_paise(amount - balance)} more than "
                f"the balance.",
                details={"customer": customer["name"], "balance": money(balance),
                         "offered": money(amount),
                         "excess": money(amount - balance),
                         "confirm_token": confirm.issue(
                             confirm.ConfirmKind.KHATA_OVERPAY, payload,
                             conn=conn, turn_key=ctx.turn_key, actor=ctx.actor),
                         "token_check": why},
                next_steps=[
                    (f"Tell the owner the balance is {format_paise(balance)} and ask "
                    f"whether to take the full amount and hold "
                    f"{format_paise(amount - balance)} as an advance, or take only "
                    f"the balance."),
                    "End your turn on that question; do not answer it yourself.",
                    "If they want the balance only, call again with that amount.",
                    ("If they want the advance, call again with confirm_token after "
                    "they have answered."),
                ],
            )
        overpay_ack = 1

    conn.execute(
        "INSERT INTO payments(bill_id, customer_id, mode, amount_paise, reference,"
        " overpay_ack, idempotency_key) VALUES (NULL, ?, ?, ?, ?, ?, ?)",
        (customer["id"], mode, amount, reference, overpay_ack,
         ctx.current_idempotency_key),
    )
    after = _balance(conn, customer["id"])
    return ok(tool, {
        "customer": customer["name"],
        "paid": money(amount),
        "mode": mode,
        "reference": reference,
        "balance_before": money(balance),
        "balance_now": money(after),
        "settled_in_full": after <= 0,
        "advance_held": money(-after) if after < 0 else None,
    })


@register(
    "set_credit_limit",
    skill="khata",
    mutating=True,
    rules=("a limit is a number the owner states; the shop never invents or assumes one",
           "clearing a limit is explicit, and NULL means no ceiling rather than zero",
           "a limit below what is already owed is refused with both figures"),
    description=(
        "Set or clear the credit ceiling on a khata page — 'Ramesh ka limit 5000 kar do'. "
        "A page with no limit has no ceiling: credit sales go through and the shop is "
        "told the balance, nothing more. Only the owner decides the number; never "
        "suggest one and never set one because a balance looks high. Pass 0 to remove a "
        "limit, which is not the same as setting it to zero."
    ),
    schema=obj(
        {
            "customer_name": string("Whose page. Must already exist."),
            "limit_rupees": string("The ceiling the owner stated, in rupees. 0 removes "
                                   "the limit entirely."),
        },
        required=["customer_name", "limit_rupees"],
    ),
)
def set_credit_limit(ctx: ToolContext, conn: sqlite3.Connection, *,
                     customer_name: str, limit_rupees: Any) -> ToolResult:
    """The missing half of the credit-limit design (D268).

    ``create_customer`` accepted a limit and nothing else could change one, so
    every page opened without a number kept "no ceiling" permanently — and every
    page in the shop is opened mid-sale, when nobody is thinking about limits.
    A guard the owner cannot reach is not a guard he has declined; it is one he
    was never offered.
    """
    tool = "set_credit_limit"
    customer = _resolve(tool, conn, customer_name)
    if isinstance(customer, ToolResult):
        return customer
    limit = parse_money_arg(limit_rupees, "limit_rupees")
    if isinstance(limit, ToolResult):
        return _retool(limit, tool)
    if limit < 0:
        return refuse(tool, RefusalCode.BAD_AMOUNT,
                      "A credit limit cannot be negative.",
                      details={"given": limit_rupees},
                      next_steps=[("Ask the owner for the ceiling in rupees, or 0 "
                                   "to take the limit off.")])
    before = customer["credit_limit_paise"]
    balance = _balance(conn, customer["id"])
    if limit and balance > limit:
        # Setting a ceiling underneath an existing balance would mean the page is
        # over its limit the moment it is set, and every later sale would ask the
        # owner to confirm something he has no way to fix except by collecting.
        # Refused with both figures so he can pick a number that means something.
        return refuse(
            tool, RefusalCode.BAD_AMOUNT,
            f"{customer['name']} already owes {format_paise(balance)}, which is more "
            f"than a limit of {format_paise(limit)}.",
            details={"customer": customer["name"], "balance": money(balance),
                     "limit": money(limit)},
            next_steps=[("Tell the owner the current balance and ask for a ceiling "
                        "above it, or whether he wants the balance settled first.")],
        )
    conn.execute("UPDATE customers SET credit_limit_paise=? WHERE id=?",
                 (limit or None, customer["id"]))
    return ok(tool, {
        "customer": customer["name"],
        "credit_limit": money(limit) if limit else None,
        "previous_limit": money(before) if before else None,
        "balance": money(balance),
        "headroom": money(limit - balance) if limit else None,
        "_note": (f"{customer['name']} now has no limit: credit sales go through and "
                  f"you are told the balance." if not limit else
                  f"Above {format_paise(limit)} a credit sale is refused until you "
                  f"confirm it. It is a checkpoint, not a wall."),
    })


@register(
    "get_khata_statement",
    skill="khata",
    mutating=False,
    rules=("the running balance is a window function over the ledger, not a stored value",),
    description=(
        "A customer's khata page: current balance plus the recent entries with the "
        "running balance after each. Answers 'Ramesh's balance?' and 'what has Ramesh "
        "taken this month?'."
    ),
    schema=obj(
        {
            "customer_name": string("Whose page."),
            "limit": integer("How many recent entries. Default 20.", minimum=1,
                             default=20),
        },
        required=["customer_name"],
    ),
)
def get_khata_statement(ctx: ToolContext, conn: sqlite3.Connection, *,
                        customer_name: str, limit: int = 20) -> ToolResult:
    tool = "get_khata_statement"
    customer = _resolve(tool, conn, customer_name)
    if isinstance(customer, ToolResult):
        return customer
    rows = conn.execute(
        "SELECT * FROM v_khata_running WHERE customer_id=? ORDER BY id DESC LIMIT ?",
        (customer["id"], max(1, int(limit))),
    ).fetchall()
    balance = _balance(conn, customer["id"])
    return ok(tool, {
        "customer": customer["name"],
        "phone": customer["phone"],
        "balance": money(balance),
        "owes_the_shop": balance > 0,
        "credit_limit": money(customer["credit_limit_paise"])
        if customer["credit_limit_paise"] else None,
        "entries": [{
            "type": r["entry_type"],
            "amount": money(abs(r["delta_paise"])),
            "direction": "charge" if r["delta_paise"] > 0 else "payment",
            "balance_after": money(r["balance_after_paise"]),
            "reason": r["reason"],
            "bill_id": r["bill_id"],
            "date": r["business_date"],
        } for r in rows],
        "_note": "Entries are newest first. The ledger is append-only; a correction is "
                 "a new adjustment entry, never an edit.",
    })
