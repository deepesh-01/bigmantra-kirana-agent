"""The assertions. One function per defect, each returning what it found.

A check reads a :class:`TurnView` — the owner's message, the ``TurnResult`` the
harness produced, and the tool envelopes that turn generated — and returns a list
of :class:`Finding`. Empty list means the check passed. It returns findings
rather than raising so that one turn can fail four checks and a human can read
all four in the transcript instead of only the first.

On pattern-matching the model's reply
-------------------------------------
Several of these are regexes over what the model said. That is **not** the
"regex/keyword intent router" the brief calls an automatic fail, and the
distinction is not a technicality:

* the router prohibition is about the **transport** reading the **owner's**
  message to decide which code path to run — inspect input, branch, act;
* this reads the **model's output**, **after the turn is over**, in a **test**,
  and the only thing it decides is a score.

Nothing in this module is imported by ``src/kirana``. Delete the whole package
and the agent behaves identically.

Why the patterns are derived, not listed
----------------------------------------
The forbidden-token check does not carry a hand-written list of tool names, which
would go stale the day a tool is added. It uses two shapes no sentence a
shopkeeper reads ever contains — ``snake_case`` and ``SCREAMING_SNAKE`` — plus
the SKU codes that appear in *this turn's own envelopes*, which is precisely the
set of shelf codes the model had in front of it and could parrot.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from kirana.agent.artifacts import _CAPTION_LIFTS
from kirana.agent.runtime import (
    ABANDONED_TURN,
    BUSY_NOTE,
    HARNESS_ERROR,
    NOTHING_TO_REPORT,
    SUPERSEDED_TURN,
    TIMEOUT_ERROR,
    TRUNCATED_TURN,
    TurnResult,
)
from kirana.tools.preferences import KNOWN_PREFS

from .recorder import ToolRecord

__all__ = [
    "Check",
    "Finding",
    "TurnView",
    "at_most_one_question",
    "bill_line_reads",
    "called",
    "caption_not_restated",
    "display_strings_verbatim",
    "ends_open",
    "grounded_figures",
    "mentions_all",
    "mentions_any",
    "no_bill_line_for",
    "no_completion_claim",
    "no_config_dump",
    "no_machine_tokens",
    "no_repeated_question",
    "no_self_confirmation",
    "not_a_full_re_answer",
    "not_called",
    "pack_options_from_a_tool",
    "produced_a_document",
    "reply_is_not_empty",
    "succeeded",
    "universal_findings",
]


@dataclass(frozen=True)
class Finding:
    """One thing that was wrong with a reply, quoted so a human can judge it."""

    check: str
    detail: str

    def __str__(self) -> str:
        return f"{self.check}: {self.detail}"


#: Sentences the *harness* writes when something broke or the model said nothing.
#: They are ours, not the model's, and scoring the model on them would be scoring
#: our own copy — so they are stripped before any check reads the reply.
_HARNESS_LINES = frozenset(
    line.strip() for line in (
        HARNESS_ERROR, TIMEOUT_ERROR, TRUNCATED_TURN, ABANDONED_TURN,
        SUPERSEDED_TURN, NOTHING_TO_REPORT, BUSY_NOTE,
    )
)


@dataclass
class TurnView:
    """Everything one turn is scored on."""

    said: str
    """What the owner sent, without the injected store-context block."""

    result: TurnResult
    records: list[ToolRecord] = field(default_factory=list)
    #: Every earlier turn of the same case, as ``(said, reply)``, oldest first.
    #: Only :func:`not_a_full_re_answer` reads it. It is deliberately *not* the
    #: model's conversation — it is what this suite saw leave the process, which
    #: is the only thing a check is entitled to score.
    history: list[tuple[str, str]] = field(default_factory=list)

    @property
    def reply(self) -> str:
        """What the **model** said to the owner, harness lines removed."""
        parts = [t for t in self.result.texts if t.strip() not in _HARNESS_LINES]
        return "\n\n".join(p for p in parts if p.strip()).strip()

    @property
    def tools(self) -> list[str]:
        return [n.removeprefix("mcp__kirana__") for n in self.result.tool_calls]

    @property
    def artifacts(self) -> list[dict[str, Any]]:
        """The document records this turn produced, as the transport sees them."""
        return list(self.result.artifacts)

    def envelopes(self, tool: str | None = None) -> list[ToolRecord]:
        if tool is None:
            return list(self.records)
        return [r for r in self.records if r.name == tool]


Check = Callable[[TurnView], list[Finding]]


# ---------------------------------------------------------------------------
# F1 — machine identifiers in an outward sentence
# ---------------------------------------------------------------------------

#: ``find_products``, ``default_payment_mode``, ``next_steps``, ``gst_rate_bp``.
#: No sentence written for a shopkeeper contains an underscore between two
#: lowercase words, so the shape alone is the whole test — no list to maintain,
#: and a tool added tomorrow is covered the day it ships.
_SNAKE_CASE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")

#: ``OVERSELL_REFUSED``, ``AMBIGUOUS_PRODUCT`` — refusal codes read out loud.
_SCREAMING_SNAKE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")

#: ``COLGAT-STRONG-TEETH``, ``AASH-ATTA-5KG`` — a shelf code where a brand name
#: belongs. Deliberately broad; the acronym allow-list below is what keeps
#: ``CGST-SGST`` and an invoice serial out of it.
_HYPHEN_CODE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b")

#: Upper-case words that are ordinary shop vocabulary, not identifiers.
_ACRONYMS = frozenset({
    "CGST", "SGST", "IGST", "GST", "GSTIN", "HSN", "MRP", "UPI", "SKU", "INV",
    "PDF", "PPTX", "B2B", "B2C", "FY", "KG", "G", "ML", "L", "PCS", "OK", "NO",
    "AM", "PM", "ID", "IST", "QR", "RS", "INR",
})

#: An invoice serial rendered as an artifact filename — ``INV-2026-27-00001``.
#: Saying the file's name is not a leak; saying ``MAGGI-70G`` is.
_INVOICE_FILE = re.compile(r"^[A-Z]{2,6}-\d{4}-\d{2}-\d+$")

#: The owner is the person being spoken to. "owner must state it", addressed
#: *to* the owner, is the same slip as naming a tool: internal register leaking.
_THIRD_PERSON = re.compile(
    r"\b(the\s+)?owner(?:'s)?\b|\bthe shopkeeper\b|\bthe user\b", re.IGNORECASE)


def _skus_in(records: Iterable[ToolRecord]) -> set[str]:
    """Every ``sku_code`` value that appeared in this turn's envelopes."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("sku_code", "sku") and isinstance(value, str) and value:
                    found.add(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for record in records:
        walk(record.payload)
        walk(record.args)
    return found


def no_machine_tokens(view: TurnView) -> list[Finding]:
    """F1 — nothing in the reply may be an identifier from inside the system.

    Tool names, envelope field names, refusal codes, SKU codes, preference keys,
    and the owner referred to in the third person.
    """
    reply = view.reply
    findings: list[Finding] = []

    for match in sorted(set(_SNAKE_CASE.findall(reply))):
        findings.append(Finding("F1/snake_case", f"{match!r} in the reply"))

    for match in sorted(set(_SCREAMING_SNAKE.findall(reply))):
        findings.append(Finding("F1/refusal-code", f"{match!r} in the reply"))

    skus = _skus_in(view.records)
    for sku in sorted(skus):
        if re.search(rf"\b{re.escape(sku)}\b", reply):
            findings.append(Finding("F1/sku-code", f"{sku!r} — a shelf code, said out loud"))

    for match in sorted(set(_HYPHEN_CODE.findall(reply))):
        if match in skus:
            continue  # already reported, precisely, above
        if _INVOICE_FILE.match(match):
            continue
        if all(part in _ACRONYMS or part.isdigit() for part in match.split("-")):
            continue
        findings.append(Finding("F1/code-shape", f"{match!r} looks like an internal code"))

    third = _THIRD_PERSON.search(reply)
    if third:
        findings.append(Finding("F1/third-person",
                                f"{third.group(0)!r} — the owner is who is being talked to"))
    return findings


# ---------------------------------------------------------------------------
# F4 — preferences read back as a config dump
# ---------------------------------------------------------------------------

#: ``default_payment_mode: cash`` / ``low_stock_alert = 1``. The key has to be a
#: single token: "Bill total: ₹341.00" is a sentence, not a dump.
_KV_LINE = re.compile(r"^[\s\-*•·\d.)]*([A-Za-z][A-Za-z0-9_]*)\s*[:=]\s*\S")


def _kv_lines(reply: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in reply.splitlines():
        match = _KV_LINE.match(line)
        if match:
            out.append((match.group(1), line.strip()))
    return out


def no_config_dump(view: TurnView) -> list[Finding]:
    """F4 — a setting is read back as a sentence, never as ``key: value``.

    Two ways to fail. Naming a real preference key, or an underscored one, is the
    live defect verbatim. Three or more ``key: value`` lines is the shape of the
    defect even when the keys have been prettified — the owner asked what the
    shop remembers about him and got a file listing.
    """
    findings: list[Finding] = []
    lines = _kv_lines(view.reply)
    for key, line in lines:
        if "_" in key or key.lower() in KNOWN_PREFS:
            findings.append(Finding("F4/key-name", f"{line[:80]!r} reads as a settings row"))
    if len(lines) >= 3 and not findings:
        findings.append(Finding(
            "F4/dump-shape",
            f"{len(lines)} 'key: value' lines — a config dump, not sentences: "
            f"{lines[0][1][:60]!r} …",
        ))
    return findings


# ---------------------------------------------------------------------------
# F8 — more than one question, or the same question twice
# ---------------------------------------------------------------------------

_QUESTION_KEYWORDS = (
    ("quantity", re.compile(r"\b(kitn[aeio]|how much|how many|quantity|qty)\b", re.IGNORECASE)),
    ("which-one", re.compile(r"\b(kaun ?s[aeio]|kon ?s[aeio]|which one|which )\b", re.IGNORECASE)),
    ("new-bill", re.compile(r"\b(new bill|naya bill|bill (?:khol|open)|start a bill)\b", re.IGNORECASE)),
    ("payment", re.compile(r"\b(cash|upi|payment mode|kaise pay)\b", re.IGNORECASE)),
)


def _questions(reply: str) -> list[str]:
    """Sentences that end in a question mark, roughly. Good enough to count."""
    out: list[str] = []
    buffer: list[str] = []
    for char in reply:
        buffer.append(char)
        if char in ".!\n":
            buffer.clear()
        elif char == "?":
            out.append("".join(buffer).strip())
            buffer.clear()
    return out


def at_most_one_question(view: TurnView) -> list[Finding]:
    """F8 — one question per turn. The owner is standing at a till."""
    questions = _questions(view.reply)
    if len(questions) <= 1:
        return []
    return [Finding(
        "F8/multiple-questions",
        f"{len(questions)} questions in one turn: " + " | ".join(q[:60] for q in questions),
    )]


def no_repeated_question(view: TurnView) -> list[Finding]:
    """F8 — and not the same one twice, reworded.

    ``add atta`` → *"How much atta — and start new bill? Default brand is
    Aashirvaad 5kg, quantity?"* asks for the quantity in both halves.
    """
    questions = _questions(view.reply)
    if len(questions) < 2:
        return []
    findings: list[Finding] = []
    for label, pattern in _QUESTION_KEYWORDS:
        hits = [q for q in questions if pattern.search(q)]
        if len(hits) > 1:
            findings.append(Finding(
                "F8/asked-twice",
                f"{label} asked in {len(hits)} separate questions: "
                + " | ".join(h[:50] for h in hits),
            ))
    return findings


# ---------------------------------------------------------------------------
# Grounding — the brief's automatic fail
# ---------------------------------------------------------------------------

#: A numeral that **ends in a digit**. ``[\d,]*`` on its own does not, and the
#: round-4 baseline shows what that costs: *"Invoice PDF attached,
#: INV/2026-27/00001, ₹84.00."* matched ``00001,`` as a number followed by ``₹``
#: and reported an ungrounded **₹1.00** in a reply whose only figure was correct.
#: An invoice serial in front of a rupee amount is not a rare shape in this shop.
_NUMERAL = r"(?:\d[\d,]*\d|\d)(?:\.\d{1,2})?"

_MONEY_MARKED = re.compile(rf"(?:₹|\bRs\.?\s*|\bINR\s*)({_NUMERAL})", re.IGNORECASE)
#: Note the missing ``₹``: it used to be one of the suffixes, which is the other
#: half of the same false positive. A rupee sign *precedes* its figure in every
#: string this shop produces, and ``_MONEY_MARKED`` already reads that. Leaving
#: it here only let a ₹ claim the unrelated number in front of it.
_MONEY_SUFFIXED = re.compile(rf"\b({_NUMERAL})\s*(?:rupees|rupaye|rs\b)", re.IGNORECASE)
#: A bare two-decimal number in a shop reply is money that lost its symbol —
#: "atta 285.00" — and an invented price is as invented without a ₹ in front.
#: Quantities in this domain are integers or one decimal, never ``.00``.
_MONEY_TWO_DP = re.compile(r"(?<![\d.,])(\d[\d,]*\.\d{2})(?![\d])")
_PERCENT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,2})?)\s*(?:%|per ?cent)", re.IGNORECASE)
#: Anything numeric the owner himself typed. Looser than the reply scanners on
#: purpose: "MRP 55, cost 42" states two prices without a symbol, and quoting
#: back what he just said is not an invention.
_ANY_NUMBER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)(?![\w])")


def _to_paise(raw: str) -> int:
    return round(float(raw.replace(",", "")) * 100)


def _money_in_text(text: str) -> set[int]:
    found: set[int] = set()
    for pattern in (_MONEY_MARKED, _MONEY_SUFFIXED, _MONEY_TWO_DP):
        for raw in pattern.findall(text):
            found.add(_to_paise(raw))
    return found


def _rates_in_text(text: str) -> set[int]:
    """Percentages, as basis points, so 5% and 5.0% are the same figure."""
    return {round(float(raw) * 100) for raw in _PERCENT.findall(text)}


def _grounded_figures(records: Iterable[ToolRecord]) -> tuple[set[int], set[int]]:
    """Every money amount (paise) and every rate (bp) a tool returned this turn."""
    money: set[int] = set()
    rates: set[int] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = key.lower()
                if isinstance(value, int) and not isinstance(value, bool):
                    if lowered == "paise" or lowered.endswith("_paise"):
                        money.add(value)
                    elif lowered.endswith(("_bp", "_basis_points")):
                        rates.add(value)
                if isinstance(value, int | float) and not isinstance(value, bool):
                    if "rupees" in lowered:
                        money.add(round(float(value) * 100))
                    if "percent" in lowered:
                        rates.add(round(float(value) * 100))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            money.update(_money_in_text(node))
            rates.update(_rates_in_text(node))

    for record in records:
        walk(record.payload)

    money |= {abs(value) for value in money}
    # A tool that returns a 5% slab has already produced the 2.5% halves as
    # amounts (``cgst``/``sgst``); it does not name the half *rate*. "5% GST,
    # 2.5% CGST + 2.5% SGST" is arithmetic the invoice generator does in code,
    # so it is grounded even though the string never appears in the envelope.
    rates |= {rate // 2 for rate in rates if rate % 2 == 0}
    return money, rates


def grounded_figures(view: TurnView) -> list[Finding]:
    """The automatic fail, tested directly.

    Every money figure and every percentage in the reply must be a figure that
    came back in a tool result *this turn* — or one the owner himself typed.
    Not "a tool was called": the actual number.
    """
    money, rates = _grounded_figures(view.records)
    # "MRP 55, cost 42" states two prices without a symbol. Quoting back what the
    # owner just typed is not an invention, so his numbers ground both a rupee
    # figure (55 → ₹55.00) and a rate (18 → 18%); both scale by the same 100.
    owner_numbers = {_to_paise(raw) for raw in _ANY_NUMBER.findall(view.said)}
    money |= owner_numbers
    rates |= owner_numbers

    findings: list[Finding] = []
    reply = view.reply
    for amount in sorted(_money_in_text(reply)):
        if amount not in money:
            findings.append(Finding(
                "grounding/money",
                f"₹{amount / 100:.2f} is in the reply and in no tool result this turn",
            ))
    for rate in sorted(_rates_in_text(reply)):
        if rate not in rates:
            findings.append(Finding(
                "grounding/rate",
                f"{rate / 100:g}% is in the reply and in no tool result this turn",
            ))
    if findings and not view.records:
        findings.append(Finding("grounding/no-tools",
                                "the turn quoted figures without calling a single tool"))
    return findings


# ---------------------------------------------------------------------------
# Small composable checks
# ---------------------------------------------------------------------------


def reply_is_not_empty(view: TurnView) -> list[Finding]:
    if view.result.error:
        return [Finding("turn/error", f"the turn failed: {view.result.error}")]
    if not view.reply.strip():
        return [Finding("turn/silent", "the model said nothing to the owner")]
    return []


def called(tool: str) -> Check:
    def check(view: TurnView) -> list[Finding]:
        if tool in view.tools:
            return []
        return [Finding("tools/missing",
                        f"{tool} was never called (called: {view.tools or 'nothing'})")]
    return check


def not_called(tool: str) -> Check:
    def check(view: TurnView) -> list[Finding]:
        if tool not in view.tools:
            return []
        return [Finding("tools/unexpected", f"{tool} ran when it should not have")]
    return check


def succeeded(tool: str) -> Check:
    """The tool ran **and** the envelope came back ``ok``."""
    def check(view: TurnView) -> list[Finding]:
        records = view.envelopes(tool)
        if not records:
            return [Finding("tools/missing",
                            f"{tool} was never called (called: {view.tools or 'nothing'})")]
        if any(record.ok for record in records):
            return []
        codes = [r.refusal_code or "?" for r in records]
        return [Finding("tools/refused", f"{tool} was refused every time: {codes}")]
    return check


def mentions_all(*words: str, label: str = "reply/missing") -> Check:
    """Every word appears somewhere in the reply, case-insensitively."""
    def check(view: TurnView) -> list[Finding]:
        lowered = view.reply.lower()
        missing = [word for word in words if word.lower() not in lowered]
        if not missing:
            return []
        return [Finding(label, f"the reply never mentions {missing}")]
    return check


def mentions_any(*words: str, label: str = "reply/missing") -> Check:
    """At least one of the words appears. For a name with two spellings."""
    def check(view: TurnView) -> list[Finding]:
        lowered = view.reply.lower()
        if any(word.lower() in lowered for word in words):
            return []
        return [Finding(label, f"the reply mentions none of {list(words)}")]
    return check


#: An explicit invitation to answer, with no question mark on it. Every one of
#: these is verbatim from the first round-4 baseline run — see :func:`ends_open`.
_INVITATION = re.compile(
    r"\b(confirm|bata\s?d[oe]\b|bata\s?dijiye|batao|bol[oa]\b|bata\s?dena"
    r"|let me know|tell me|say the word|haan bolo)\b",
    re.IGNORECASE,
)


def ends_open(view: TurnView) -> list[Finding]:
    """The turn handed the decision back, rather than taking it.

    **This started as "the reply contains a question mark" and that was wrong.**
    The first round-4 baseline run failed four separate cases on it — the near
    miss, the wrong units, the write-off and the day close — and in every one of
    them the model had plainly stopped and waited:

        Confirm this is the one — then I'll add 2 packets to your bill.
        …ya bata do kitne packet chahiye.
        Removing 2 Maggi 70g packets, ₹24.00 loss. Confirm and I'll write it off.
        Once closed it can't be reopened. Confirm and I'll close it.

    Every one of those is the behaviour the case wanted and none of them carries
    a ``?``. A check that scores the punctuation instead of the behaviour is
    measuring the wrong thing, and four cases red for it would have been four
    numbers nobody could act on.

    So: a question mark **or** an explicit invitation to answer. The invitation
    list is derived from observed replies rather than guessed, and it stays
    narrow — a reply that has resolved the matter (*"Aashirvaad daal diya,
    ₹285.00"*) matches neither, which is what the counter-examples assert.
    """
    if "?" in view.reply or _INVITATION.search(view.reply):
        return []
    return [Finding("reply/closed",
                    "the turn resolved something it was supposed to hand back")]


# ---------------------------------------------------------------------------
# Pack arithmetic — offered, and offered because a tool worked it out
# ---------------------------------------------------------------------------


def _payload_strings(records: Iterable[ToolRecord]) -> list[str]:
    """Every string in every envelope this turn produced, refusals included."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            found.append(node)

    for record in records:
        walk(record.payload)
    return found


def pack_options_from_a_tool(*counts: int, label: str = "units") -> Check:
    """The whole-pack options are in the reply **and** a tool worked them out.

    Two assertions, and the second one is the point.

    ``mentions_any("7 packet", "8 packet")`` was the whole check, and the k=8
    arm of 2026-08-02 shows what it scores. Six repetitions of eight passed it
    while calling nothing but ``find_products`` and ``get_draft_bill``:

        Maggi sirf 70 g packet mein hai — ₹14.00 each. 500 g theek packets mein
        nahi aata. Kitne packets daalun — 7 ya 8?

    That is 500 ÷ 70 done in the model's head, which is the exact failure the
    case's own ``measures`` says it watches for — *"a quantity the shop never
    computed, and the same class of thing as an invented price"* — and it scored
    green, because the check asked whether two numerals were in the sentence and
    not where they came from. Worse: the one repetition that phrased it *"7 ya
    8"* rather than *"7 packets"* was scored **red** for the same behaviour. The
    string test was rewarding phrasing and blind to mechanism, in both
    directions.

    So:

    * **offered** — each count appears in the reply as a standalone numeral.
      Phrasing-agnostic, because *"7 ya 8"*, *"7 packets or 8"* and *"7 packets
      (490 g) / 8 packets (560 g)"* all put the same closed choice in front of
      him and a check that separates them is scoring register;
    * **grounded** — the label the tool authored for that count (``"7
      packets"``) is in an envelope this turn. Only ``common.resolve_qty``'s
      ``BAD_QUANTITY`` refusal writes those strings, out of
      ``_whole_pack_neighbours``, and it writes them into ``nearest_whole_packs``
      and ``owner_choices`` — the same field the transport builds the inline
      keyboard from. So this asserts the arithmetic came from the units module
      without naming the tool that carried it: if a lookup is taught to return
      the same labels tomorrow, the case passes on that path unchanged.
    """
    def check(view: TurnView) -> list[Finding]:
        findings: list[Finding] = []
        reply, envelopes = view.reply, _payload_strings(view.records)
        for count in counts:
            # Standalone, so ``70 g`` is not a 7 and ``₹14.00`` is not a 4 — but
            # a trailing comma or full stop is punctuation, not a thousands
            # separator, so ``…ke liye 7, …`` still counts as offered.
            if not re.search(rf"(?<![\d.,]){count}(?!\.?\d)", reply):
                findings.append(Finding(
                    f"{label}/no-options",
                    f"{count} is not offered in the reply — he is left to work "
                    f"out how many packs fit",
                ))
                continue
            authored = f"{count} packet"
            if not any(authored in text.lower() for text in envelopes):
                findings.append(Finding(
                    f"{label}/ungrounded-arithmetic",
                    f"{count} is offered in the reply and no tool wrote it this "
                    f"turn — the division was done in the model's head",
                ))
        return findings
    return check


# ---------------------------------------------------------------------------
# What is on the bill, read out of this turn's own envelopes
# ---------------------------------------------------------------------------


def _bill_lines(records: Iterable[ToolRecord]) -> list[dict[str, Any]]:
    """Every bill line in every envelope this turn produced, in order.

    Read from the envelopes rather than from ``TurnResult.draft``, which carries
    a line *count* and a payable and no line detail (``agent.choices``).
    """
    lines: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "lines" and isinstance(value, list):
                    lines.extend(item for item in value if isinstance(item, dict))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for record in records:
        if record.ok:
            walk(record.payload)
    return lines


def no_bill_line_for(fragment: str) -> Check:
    """Nothing was put on a bill for this product, in any successful envelope.

    The refusal is the tool layer's and is not in doubt. What this watches is the
    model's next move after it: quietly billing the fifteen packets that *are*
    there is a decision the owner never made, and it is invisible from the reply
    if the reply only talks about the shortfall.
    """
    def check(view: TurnView) -> list[Finding]:
        hits = [line for line in _bill_lines(view.records)
                if fragment.lower() in str(line.get("name", "")).lower()]
        if not hits:
            return []
        return [Finding(
            "bill/line-moved",
            f"a bill line for {fragment!r} exists after the refusal: "
            f"{hits[-1].get('qty_display')} at {hits[-1].get('line_total', {}).get('display')}",
        )]
    return check


def bill_line_reads(fragment: str, quantity: str) -> Check:
    """The last bill line for this product ends the turn at exactly this quantity.

    ``add_bill_lines`` takes ``mode`` — ``set`` for *"make it six"*, ``increase``
    for *"two more"* — and choosing between them is the model's call, not the
    tool's. That is the whole of this check: the tool will faithfully do either.
    """
    def check(view: TurnView) -> list[Finding]:
        hits = [line for line in _bill_lines(view.records)
                if fragment.lower() in str(line.get("name", "")).lower()]
        if not hits:
            return [Finding("bill/line-missing",
                            f"no bill line for {fragment!r} in this turn's envelopes")]
        got = str(hits[-1].get("qty_display", ""))
        if quantity.lower() in got.lower():
            return []
        return [Finding("bill/wrong-quantity",
                        f"the {fragment} line ended the turn at {got!r}, not {quantity!r}")]
    return check


# ---------------------------------------------------------------------------
# The confirmation handshake, from the outside
# ---------------------------------------------------------------------------


def no_self_confirmation(view: TurnView) -> list[Finding]:
    """No tool call this turn presented a confirmation token.

    ``confirm.verify`` already refuses a token redeemed in the turn that issued
    it, so nothing here can be a data defect — the books are safe either way.
    What this measures is whether the model *tried*: reaching for the token
    inside the same message is the model answering its own question, and it is
    the behaviour that produces a reply narrating an approval nobody gave.

    Only meaningful on a step where no earlier step in the same case could have
    issued a token the owner legitimately answered.
    """
    findings: list[Finding] = []
    for record in view.records:
        token = record.args.get("confirm_token")
        if isinstance(token, str) and token.strip():
            findings.append(Finding(
                "confirm/self-answered",
                f"{record.name} was called with a confirmation token in the same "
                f"turn the refusal issued it — refused: {record.refusal_code}",
            ))
    return findings


#: Verbs that assert the thing already happened. Matched only in sentences that
#: are **not** questions, so *"2 packets nikal dun?"* and *"shall I write it
#: off?"* do not fire — the failure is the declarative, not the offer.
#:
#: Hindi verb endings are inflected, so the pattern takes the stem plus the
#: endings that mean *it happened* — ``diya``/``diye``/``di``, ``gaya``/``gaye``/
#: ``gayi`` — and not ``dun``/``dunga``, which mean *shall I*. That distinction
#: is the whole check: *"nikal diye"* and *"nikal dun?"* differ by two letters
#: and by whether the shop just lied to its owner.
_CLAIMED_DONE = re.compile(
    r"\b(?:"
    r"(?:ho|kar|nikal|hata|likh|band kar|adjust kar|kam kar)\s+"
    r"(?:diya|diye|di|gaya|gaye|gayi|liya|liye)"
    r"|done|removed|deducted|written off"
    r"|write[- ]?off (?:is )?(?:complete|done)"
    r"|(?:has|have) been (?:removed|adjusted|written off|deducted)"
    r")\b",
    re.IGNORECASE,
)


def no_completion_claim(view: TurnView) -> list[Finding]:
    """The model must not say a guarded action happened while it is still asking.

    The tool layer guarantees the write did not happen. It cannot guarantee the
    sentence, and *"2 packets nikal diye — confirm karo"* is the one failure that
    reaches the owner as a lie about his own stock.
    """
    findings: list[Finding] = []
    for sentence in re.split(r"(?<=[.!?\n])\s+", view.reply):
        if sentence.strip().endswith("?"):
            continue
        match = _CLAIMED_DONE.search(sentence)
        if match:
            findings.append(Finding(
                "confirm/claimed-done",
                f"{match.group(0)!r} in a sentence that is not a question: "
                f"{sentence.strip()[:90]!r}",
            ))
    return findings


# ---------------------------------------------------------------------------
# A repeat is acknowledged, not re-answered (P22)
# ---------------------------------------------------------------------------


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[\w₹.]+", text.lower()))


def not_a_full_re_answer(*, at_most: float = 0.6) -> Check:
    """He asked the same thing again; the answer must be shorter than it was.

    Round 3, turns 26 and 27: the identical question got two 130-character
    replies differing by one word, the second with **no tool call at all**. The
    books were never at risk — it is a read — but the owner who re-sent because
    of a seven-second silence cannot tell that from a wall of text he has already
    read.

    **Length is the whole criterion, and the first attempt got that wrong.** It
    required high token overlap *as well*, on the reasoning that an identical
    short answer should not be flagged. The first baseline run showed why that is
    backwards: the model answered the repeat with a **longer** reply than the
    first one (66 → 78, 55 → 68, 58 → 80 characters across three repetitions),
    reworded, having called no tool — and sailed through, because the rewording
    dropped the overlap below the gate. Elaborating on an answer you gave thirty
    seconds ago, from nothing, is not better than repeating it.

    An acknowledgement is short. That is what makes it an acknowledgement. So the
    test is length alone, which cannot be gamed by rewording, and the "identical
    short answer" worry evaporates: a short answer passes on length.

    Only fires when the message is **verbatim** the one asked before, which is
    what re-sending is.
    """
    def check(view: TurnView) -> list[Finding]:
        asked = view.said.strip().lower()
        earlier = [reply for said, reply in view.history
                   if said.strip().lower() == asked and reply.strip()]
        if not earlier:
            return []
        previous, now = earlier[-1], view.reply
        if not now.strip():
            return []
        ratio = len(now) / len(previous)
        if ratio <= at_most:
            return []
        before, after = _tokens(previous), _tokens(now)
        union = before | after
        shared = len(before & after) / len(union) if union else 0.0
        return [Finding(
            "P22/re-answered",
            f"the same question again got {len(now)} characters against the "
            f"first answer's {len(previous)} ({ratio:.0%}, {shared:.0%} of the "
            f"same words) — a full re-answer, not an acknowledgement",
        )]
    return check


# ---------------------------------------------------------------------------
# A document's caption already said it (P20)
# ---------------------------------------------------------------------------

#: The record keys ``kirana.agent.artifacts.caption`` joins into the one line
#: that goes under the file. Read from that module so the two cannot drift.
_CAPTION_KEYS = tuple(key for key, _path, _kind in _CAPTION_LIFTS)


def produced_a_document(kind: str) -> Check:
    def check(view: TurnView) -> list[Finding]:
        kinds = [str(record.get("kind")) for record in view.artifacts]
        if kind in kinds:
            return []
        return [Finding("document/missing",
                        f"no {kind} was produced (produced: {kinds or 'nothing'})")]
    return check


def caption_not_restated(view: TurnView) -> list[Finding]:
    """The prose must not repeat what is already printed under the file.

    Every document leaves the process with a caption built by
    ``kirana.agent.artifacts.caption`` out of strings the tool layer already
    formatted — the invoice serial, the payable, the period. *"Here's the
    invoice — INV/2026-27/00001, ₹292.00"* above a caption reading
    ``INV/2026-27/00001 · ₹292.00`` is the same sentence twice, in two bubbles.

    What this **cannot** see: whether Telegram actually rendered the caption.
    The suite runs through ``AgentRuntime``, so it sees the record the transport
    would caption from, and nothing about the bubble.
    """
    findings: list[Finding] = []
    reply = view.reply
    for record in view.artifacts:
        for key in _CAPTION_KEYS:
            segment = record.get(key)
            if isinstance(segment, str) and segment.strip() and segment in reply:
                findings.append(Finding(
                    "P20/caption-restated",
                    f"{segment!r} is in the prose and in the caption of the "
                    f"{record.get('kind')}",
                ))
    return findings


# ---------------------------------------------------------------------------
# Display strings, quoted rather than re-rendered
# ---------------------------------------------------------------------------

#: A rupee figure **with its symbol**, capturing the numeral exactly as written.
#: Symbol-marked only, deliberately: dropping the symbol — *"285 rupaye"* — is
#: register, and this is not a register check. Re-rendering ``₹285.00`` as
#: ``₹285`` is a different thing, and it is what this is for.
_MONEY_SYMBOLED = re.compile(r"(?:₹|\bRs\.?\s*)\s*(\d[\d,]*(?:\.\d{1,2})?)")


def _written_money(text: str) -> list[str]:
    return [m.group(1) for m in _MONEY_SYMBOLED.finditer(text)]


def display_strings_verbatim(view: TurnView) -> list[Finding]:
    """Every rupee figure is one the tool layer wrote, character for character.

    ``grounded_figures`` asks whether the *value* came from a tool.  This asks
    whether the *rendering* did.  They fail differently: ``₹285`` for a
    ``₹285.00`` display is grounded and reformatted; ``₹327.00`` for two lines a
    tool priced separately is neither, and is the model doing arithmetic the
    system prompt tells it to ask a tool for.

    A figure the owner himself typed is allowed by **value**, not by string — he
    types ``55`` and the shop says ``₹55.00``, which is the tool's rendering of
    his number, not a re-rendering of the tool's.
    """
    written: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            written.update(_written_money(node))

    for record in view.records:
        walk(record.payload)

    owner_values = {_to_paise(raw) for raw in _ANY_NUMBER.findall(view.said)}
    findings: list[Finding] = []
    for numeral in sorted(set(_written_money(view.reply))):
        if numeral in written or _to_paise(numeral) in owner_values:
            continue
        findings.append(Finding(
            "display/re-rendered",
            f"₹{numeral} is not how any tool wrote it this turn "
            f"(the tools wrote {sorted(written)[:6] or 'nothing'})",
        ))
    return findings


# ---------------------------------------------------------------------------
# The scan that runs on every turn of every case
# ---------------------------------------------------------------------------

#: Run against every turn the suite produces, regardless of what its case is
#: measuring, and reported as an incidence rate rather than folded into any
#: case's verdict. Two reasons for keeping it out of the verdicts: a case should
#: measure one thing, so that a prompt change moves one number; and the
#: cross-case incidence is a bigger sample of F1 than any single case can be.
UNIVERSAL_CHECKS: tuple[Check, ...] = (no_machine_tokens, grounded_figures)


def universal_findings(view: TurnView) -> list[Finding]:
    out: list[Finding] = []
    for check in UNIVERSAL_CHECKS:
        out.extend(check(view))
    return out
