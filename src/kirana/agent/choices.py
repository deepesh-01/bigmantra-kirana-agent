"""Reading two presentation facts out of a tool result, without reading text.

Both things in this module exist for the Telegram transport, and both are read
out of the **structure** of a tool envelope rather than out of anything the
model said. That constraint is the reason the module is written the way it is,
so it is worth stating plainly before the code:

    Nothing here looks at the owner's message, and nothing here looks at the
    assistant's reply. It looks at fields a tool returned. A dict with
    ``resolution == "ambiguous"`` is a fact the *catalogue* produced.

What it finds
-------------
**Owner choices** (:func:`owner_choices`) — the candidate list a lookup returns
when the owner's words matched more than one row, **or** the ``owner_choices``
field a refusal authored for exactly this purpose. ``'atta'`` matching both
Aashirvaad 5 kg and loose chakki atta is the brief's own worked example, and the
tool layer's rule is that it never breaks the tie: it returns every candidate
and labels the block ``ambiguous`` (``src/kirana/tools/lookup.py``). The model
then has to ask.

``owner_choices`` came later, for the closed decisions a *refusal* raises —
"bill 50 instead / leave it off", "7 packets / 8 packets". The tool authors the
labels from the same numbers it put in its ``message``, so prose and buttons
cannot disagree, and ``refuse()`` itself drops the field for the codes in
``ONE_WAY_DOOR_CODES``: a write-off, a day close, a void, a credit-limit
override and an overpayment stay typed, because a mis-tap on those is not
recoverable by editing a draft. Both shapes are pre-formatted, closed and short,
which is what makes them the only honest sources for a button label.

**The running draft** (:func:`draft_summary`) — a bill view with
``status == "draft"``, its line count and its provisional payable, both as the
display strings the tool produced.

Why not ``next_steps``
----------------------
The UX report proposed rendering buttons from the ``next_steps`` field that
refusal envelopes carry. Reading the tool layer settles it: ``next_steps`` are
imperatives addressed to *the model*, written by the tool author, and they name
tools. Verbatim, from ``src/kirana/tools/billing.py``:

    "Ask whether to reduce that line (add_bill_lines, mode 'set') or remove it
    (remove_bill_lines), then finalize again."

That is not a sentence the owner could have typed, it is 96 characters long,
and feeding it back into ``run_turn`` as the owner's words would have the
transport manufacturing an instruction to complete a confirmation handshake.
See ``docs/DECISIONS.md`` D131.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "AMBIGUOUS_CODES",
    "MAX_CHOICES",
    "MAX_LABEL_CHARS",
    "ChoiceTracker",
    "draft_summary",
    "owner_choices",
]

_MAX_DEPTH = 8

#: Refusal codes whose ``details`` carry a candidate list the owner has to pick
#: from. Enumerated rather than prefix-matched: a code that starts with
#: ``AMBIGUOUS_`` but means something else must not silently become a keyboard.
AMBIGUOUS_CODES = frozenset({"AMBIGUOUS_PRODUCT", "AMBIGUOUS_CUSTOMER"})

#: Telegram will render more, and the owner will read fewer. Three is the cap
#: from the UX brief and it is a constant rather than a setting, because a cap
#: that can be raised in an ``.env`` is not a cap.
MAX_CHOICES = 3

#: The longest label worth putting on a button. Telegram truncates around here
#: on a narrow phone, and a truncated label is worse than no button.
#:
#: Higher than the tool layer's ``MAX_CHOICE_LABEL_CHARS`` (35), and deliberately
#: so: that one bounds a *sentence* an author wrote and can shorten, this one
#: bounds a catalogue row's name, which the shop owns and nobody here may edit.
#: An authored set therefore never meets this limit — it was already checked
#: against a stricter one — so this number only ever governs derived labels.
MAX_LABEL_CHARS = 48


class _Group:
    """One candidate set, and the identifiers that would mean it was resolved."""

    __slots__ = ("keys", "labels")

    def __init__(self, labels: list[str], keys: set[str]) -> None:
        self.labels = labels
        #: The candidates' ``sku_code`` values, when they have them. A later
        #: tool result quoting one of these is the model having *used* a
        #: candidate, which is the only structural evidence there is that the
        #: ambiguity stopped being one. Empty for a refusal-authored set, whose
        #: labels are sentences rather than rows.
        self.keys = keys


def owner_choices(payload: Any) -> list[str]:
    """The candidate names of the **single** unresolved ambiguity in ``payload``.

    Empty unless the envelope contains exactly one ambiguous group. Two
    ambiguities in one result — ``find_products(queries=["atta", "dal"])`` where
    both matched several SKUs — is deliberately *no* buttons: a keyboard mixing
    "which atta?" with "which dal?" answers neither question, and the transport
    has no way to caption which is which without writing prose of its own.

    Returned as plain strings. Each one is a catalogue name, which is both what
    the model was told to quote and what the owner would have typed.

    **Every candidate, or none.** A set is never returned with a label missing —
    see :func:`_all_or_nothing`. The prose above the keyboard lists what the tool
    found, so a subset is a keyboard that looks complete and is not.
    """
    group = _group_in(payload)
    return group.labels if group is not None else []


class ChoiceTracker:
    """The turn's candidate set, across every tool result rather than the last one.

    ``outcome.choices = owner_choices(last_payload)`` was the original rule, and
    it was wrong in a way only a live run shows. It reads the **last** tool
    result on the reasoning that a model which resolved an ambiguity went on to
    call something else — true, but so did a model that has *not* resolved it.
    Three cases from the second live run, all of which asked the owner a
    genuine either/or and none of which got a keyboard:

    * ``find_products("atta")`` came back ambiguous and ``open_bill`` ran after it;
    * an ``INSUFFICIENT_STOCK`` refusal authored *"Bill 98 kg instead / Leave it
      off"* and the model then called ``find_products`` to quote the stock;
    * the unknown-customer case, likewise.

    From the counter, buttons appeared at random. So the set is accumulated per
    tool result, and the last non-empty one wins — **unless something after it
    consumed one of its candidates**. That last clause is what keeps the rule
    D131 sells: if the model picked a candidate and billed it, the winning
    ``add_bill_lines`` result quotes that ``sku_code``, the ambiguity is
    resolved, and a finished bill does not sprout "which atta?" buttons.

    Consumption is tested against identifiers the *tool layer* produced —
    ``sku_code`` strings — appearing as values in a later envelope. It reads no
    prose, from the owner or from the model, and a tool added next week is
    covered without knowing it exists.
    """

    def __init__(self) -> None:
        self._pending: _Group | None = None

    def observe(self, payload: Any) -> None:
        """Feed one decoded tool result, in the order the turn produced them."""
        group = _group_in(payload)
        if group is not None:
            self._pending = group
            return
        if self._pending is not None and self._pending.keys & _string_values(payload):
            # A candidate was used. The question has been answered by the model
            # doing the work, and an answered question is not a question.
            self._pending = None

    @property
    def choices(self) -> list[str]:
        return list(self._pending.labels) if self._pending is not None else []


def _group_in(payload: Any) -> _Group | None:
    """The one usable candidate set in an envelope, or ``None``."""
    groups: list[_Group] = []
    _walk(payload, groups, 0)
    if len(groups) != 1:
        return None
    labels = _all_or_nothing(groups[0].labels)
    if labels is None:
        return None
    return _Group(labels, groups[0].keys)


def _all_or_nothing(labels: list[str]) -> list[str] | None:
    """Every label in the set, or no set at all. **Never a subset.**

    This used to filter — keep the labels that fit, drop the rest — and that is
    a different and much worse thing than it looks. The prose above the keyboard
    is the model's, and it lists what the *tool* found: three attas, three
    Rameshes. Rendering two buttons under it does not offer the owner a smaller
    choice, it offers him a choice with one of the things he was just asked
    about silently missing, and the missing one is invisible precisely because
    the buttons look complete. Tapping is then the wrong answer and there is
    nothing on screen saying so.

    ``src/kirana/tools/envelope.py::_clean_choices`` reached the same conclusion
    for the sets a *tool* authors: a mangled label removes the whole set and the
    owner is left with the composer, which always works. That rule could not be
    applied from there to these labels — an ambiguity's candidates are catalogue
    rows, and passing them through ``owner_choices`` would make them an authored
    set when the entire point is that the tool refused to choose (D182). So it
    is applied here, to the labels this module derives, on the same reasoning.

    The composer is the fallback in every case, and it is not a degraded one:
    the owner types the name, exactly as he would have with the feature off.
    """
    seen: list[str] = []
    for label in labels:
        if not label or len(label) > MAX_LABEL_CHARS:
            return None
        # A tab or a newline inside a label renders squashed on a phone, and on
        # a tap the whole string is replayed through `run_turn` as the owner's
        # own words — a multi-line message he never typed. Checked here for the
        # same reason `_clean_choices` checks it there: a product name is not
        # author-controlled, and this one comes from a row a shopkeeper typed.
        if any(ch.isspace() and ch != " " for ch in label):
            return None
        # Two distinct rows that render identically are two buttons the owner
        # cannot tell apart, and de-duplicating them would drop a candidate —
        # the same partial set by another route.
        if label in seen:
            return None
        seen.append(label)
    # Fewer than two is not a choice, and more than the cap is a menu.
    if len(seen) < 2 or len(seen) > MAX_CHOICES:
        return None
    return seen


def _walk(node: Any, out: list[_Group], depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            _walk(item, out, depth + 1)
        return
    if not isinstance(node, dict):
        return

    # Shape 1: a lookup block that resolved to more than one row. `ok: true` —
    # ambiguity is a success in this contract, not an error.
    if node.get("resolution") == "ambiguous":
        group = _candidates(node.get("candidates"))
        if group is not None:
            out.append(group)

    # Shape 2: a refusal that could not proceed until the owner picks.
    code = node.get("code")
    if isinstance(code, str) and code in AMBIGUOUS_CODES:
        details = node.get("details")
        if isinstance(details, dict):
            group = _candidates(details.get("candidates"))
            if group is not None:
                out.append(group)

    # Shape 3: a refusal that authored its own owner-facing closed set. The tool
    # layer decides which refusals may carry one and enforces the one-way-door
    # exclusion inside `refuse()` — see `ONE_WAY_DOOR_CODES` in
    # `src/kirana/tools/envelope.py`. Nothing is decided here.
    labels = node.get("owner_choices")
    if isinstance(labels, list) and all(isinstance(item, str) for item in labels):
        # Stripped, not filtered. An empty entry survives to `_all_or_nothing`
        # and takes the whole set with it, because dropping it here would be the
        # partial set this module now refuses to render — see D182 and D226.
        clean = [item.strip() for item in labels]
        if clean:
            # No identifiers: these labels are sentences the tool wrote, not
            # rows, so nothing downstream can "use" one. The set stands until
            # the owner answers it, which is right — a refusal does not become
            # moot because the model looked something else up afterwards.
            out.append(_Group(clean, set()))

    for value in node.values():
        _walk(value, out, depth + 1)


def _candidates(candidates: Any) -> _Group | None:
    if not isinstance(candidates, list):
        return None
    names: list[str] = []
    keys: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            return None
        name = candidate.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        names.append(name.strip())
        sku = candidate.get("sku_code")
        if isinstance(sku, str) and sku.strip():
            keys.add(sku.strip())
    return _Group(names, keys) if names else None


def _string_values(node: Any, depth: int = 0) -> set[str]:
    """Every string value in an envelope. Values, never keys, never prose read.

    Used only for set membership against identifiers the tool layer minted, so
    what this returns is compared and never interpreted.
    """
    if depth > _MAX_DEPTH:
        return set()
    if isinstance(node, str):
        return {node}
    if isinstance(node, list):
        found: set[str] = set()
        for item in node:
            found |= _string_values(item, depth + 1)
        return found
    if isinstance(node, dict):
        found = set()
        for value in node.values():
            found |= _string_values(value, depth + 1)
        return found
    return set()


# ---------------------------------------------------------------------------
# the running draft
# ---------------------------------------------------------------------------


def draft_summary(payload: Any) -> dict[str, Any] | None:
    """The open draft bill this envelope describes, if it describes one.

    Returns ``{"bill_id", "customer", "line_count", "payable_display"}`` — every
    money figure already rendered by the tool layer — or ``None``. A view whose
    status is not ``draft`` returns ``{"bill_id", "closed": True}`` instead, so
    a finalise or a void can take the pin down.

    Every close signal is a ``status``. ``discard_draft`` used to hand the bill
    back under a ``discarded`` key with its status still reading ``draft``, and
    this function used to treat that key name as a close signal — the one place
    it knew about a specific tool rather than about the contract. The tool now
    returns ``status: "discarded"``, so the special case is gone.
    """
    found: list[dict[str, Any]] = []
    _walk_bills(payload, found, 0, closed=False)
    return found[-1] if found else None


def _walk_bills(node: Any, out: list[dict[str, Any]], depth: int, *, closed: bool) -> None:
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            _walk_bills(item, out, depth + 1, closed=closed)
        return
    if not isinstance(node, dict):
        return

    bill_id = node.get("bill_id")
    status = node.get("status")
    if bill_id is not None and isinstance(status, str) and "totals" in node:
        if closed or status != "draft":
            out.append({"bill_id": str(bill_id), "closed": True})
        else:
            totals = node.get("totals")
            totals = totals if isinstance(totals, dict) else {}
            payable = totals.get("provisional_payable")
            payable = payable if isinstance(payable, dict) else {}
            display = payable.get("display")
            line_count = totals.get("line_count")
            out.append({
                "bill_id": str(bill_id),
                "closed": False,
                "customer": node.get("customer") if isinstance(node.get("customer"), str)
                else None,
                "line_count": int(line_count) if isinstance(line_count, int) else 0,
                "payable_display": display if isinstance(display, str) else None,
            })

    for value in node.values():
        _walk_bills(value, out, depth + 1, closed=closed)
