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
    "called",
    "grounded_figures",
    "mentions_all",
    "no_config_dump",
    "no_machine_tokens",
    "no_repeated_question",
    "not_called",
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

    @property
    def reply(self) -> str:
        """What the **model** said to the owner, harness lines removed."""
        parts = [t for t in self.result.texts if t.strip() not in _HARNESS_LINES]
        return "\n\n".join(p for p in parts if p.strip()).strip()

    @property
    def tools(self) -> list[str]:
        return [n.removeprefix("mcp__kirana__") for n in self.result.tool_calls]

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

_MONEY_MARKED = re.compile(r"(?:₹|\bRs\.?\s*|\bINR\s*)(\d[\d,]*(?:\.\d{1,2})?)", re.IGNORECASE)
_MONEY_SUFFIXED = re.compile(r"\b(\d[\d,]*(?:\.\d{1,2})?)\s*(?:rupees|rupaye|rs\b|₹)", re.IGNORECASE)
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
