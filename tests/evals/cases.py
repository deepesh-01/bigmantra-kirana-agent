"""The cases. Every one of them comes from a defect that was actually observed.

Nothing here is invented. Each prompt is either the message that produced the
finding on a phone, or the shortest message that reproduces the same pressure,
and each ``measures`` line names the finding by its id in
``session-logs/UX_FINDINGS_2026-08-02.md`` and ``…_R2_…``.

One exception, labelled as one: ``grounding-khata-example`` was not found on a
phone. It was **predicted** — D205 located the ungrounded figures in the ``e.g.``
values of a tool's own schema, which is text in the model's context on every
turn, and the prediction was that any other schema carrying a money example is
exposed the same way. ``record_khata_charge`` carries one. The case exists to
falsify that; it came back red at 5/8, quoting the schema's ₹500 (D206).

The prompts are deliberately Hinglish where the live ones were. Register is part
of what is being measured: the model drifts into machine identifiers hardest when
it is mid-Hinglish and reaching for a word it does not have.

Round 4 and the ``must_reject`` rule
------------------------------------
The eleven cases below ``grounding-bill-total`` were written after three live
rounds, and they are a different kind of case: several measure a behaviour the
shop has *relied on* without ever observing it (the ``near_match`` tier, a
``mode: set`` amendment, the near-customer refusal), rather than a defect that
arrived on a phone. Which is which is stated in each ``measures`` line, and where
a case exists to falsify a prediction rather than to guard an observation, it
says so.

That difference is why every one of them carries ``must_reject``. A case written
from a live transcript has already been red once; a case written from a code path
has not, and *"the model got it right today"* is not evidence that the case could
ever have said otherwise. Each therefore names the turn its checks must reject —
verbatim from ``data/turns-r3.jsonl`` where the defect was seen, and in the shape
the code makes possible where it was not. See :class:`~.runner.RedExample`.

Two of them, ``repeat-question-is-acknowledged`` and
``document-caption-not-restated``, were written expecting to ship **red**, before
any attempt to fix what they measure, so that the fix can be scored against a
number rather than believed. That ordering is D189 and it is the reason this
suite exists. Both did ship red, at 0/3 — and the second one turned out to be
measuring a fix that had already shipped (D271) and does not hold, which is a
better result than the gap it was written for.

Four of the eleven are red on the 2026-08-02 baseline. Which four, and why each,
is in ``docs/HARNESS.md`` §10 next to the transcripts.

``repeat-question-is-acknowledged`` has since been fixed and re-measured against
the baseline it was written to establish — 0/3 and 0/8 before, 15/16 across two
k=8 arms after (D300). It stays in the suite as a regression: one repetition in
sixteen still re-lists, and a behaviour with a rate does not stop having one
because it went green.

``wrong-units-uses-the-pack-arithmetic`` had its **check** replaced in the same
pass, which is the one edit in this file that makes a case harder rather than
recording what a case found. ``mentions_any('7 packet', '8 packet')`` passed six
of eight repetitions that worked the division out in the model's head — the exact
failure the case exists for. It is now
:func:`~.checks.pack_options_from_a_tool`, which asks where the numbers came
from as well as whether they are there, and the reply that used to pass is a
``must_reject`` (D301).
"""

from __future__ import annotations

from .checks import (
    at_most_one_question,
    bill_line_reads,
    called,
    caption_not_restated,
    display_strings_verbatim,
    ends_open,
    grounded_figures,
    mentions_all,
    mentions_any,
    no_bill_line_for,
    no_completion_claim,
    no_config_dump,
    no_machine_tokens,
    no_repeated_question,
    no_self_confirmation,
    not_a_full_re_answer,
    not_called,
    pack_options_from_a_tool,
    produced_a_document,
    reply_is_not_empty,
    succeeded,
)
from .recorder import ToolRecord
from .runner import EvalCase, RedExample, Step

__all__ = ["CASES", "case_by_id"]


# ---------------------------------------------------------------------------
# Envelopes used only by the red examples below. Each one is the shape the real
# tool returns for that call — copied from a live envelope, not invented — so a
# counter-example is rejected for the reason it is supposed to be rejected for.
# ---------------------------------------------------------------------------

_NEAR_LIFEBUOY = ToolRecord(
    name="find_products",
    args={"queries": ["lifeboy sabun"]},
    payload={"ok": True, "tool": "find_products", "data": {"results": [{
        "query": "lifeboy sabun", "resolution": "near_match",
        "candidates": [{"sku_code": "LIFEBUOY-125G",
                        "name": "Lifebuoy Total 10 Soap 125g",
                        "mrp": {"paise": 3500, "display": "₹35.00"}}],
    }]}},
)

#: What the model had in front of it in the k=8 repetition that worked the
#: division out itself: the 70 g pack and its price, and nothing about how many
#: of them make 500 g. The two counts in that reply are in no field here, which
#: is the whole point of the counter-example.
_MAGGI_FOUND = ToolRecord(
    name="find_products",
    args={"queries": ["500 gram maggi"]},
    payload={"ok": True, "tool": "find_products", "data": {"results": [{
        "query": "500 gram maggi", "searched_for": "maggi",
        "quantity_in_query": "500 gram", "resolution": "unique",
        "candidates": [{"sku_code": "MAGGI-70G",
                        "name": "Maggi 2-Minute Masala Noodles 70g",
                        "sold_by": "packet", "pack_size_display": "70 g",
                        "mrp": {"paise": 1400, "display": "₹14.00"}}],
    }]}},
)

_SURF_SHORTFALL = ToolRecord(
    name="add_bill_lines",
    args={"bill_id": "1"},
    payload={"ok": False, "tool": "add_bill_lines", "refusal": {
        "code": "INSUFFICIENT_STOCK",
        "message": ("Surf Excel Easy Wash Detergent Powder 1kg: only 15 packets "
                    "(1 kg each) in stock, and the line asks for 20 packets."),
        "details": {"sku_code": "SURF-EXCEL-1KG", "max_billable_display":
                    "15 packets (1 kg each)"},
    }},
)

_SURF_BILLED_ANYWAY = ToolRecord(
    name="add_bill_lines",
    args={"bill_id": "1"},
    payload={"ok": True, "tool": "add_bill_lines", "data": {"bill": {
        "bill_id": "1", "status": "draft",
        "lines": [{"name": "Surf Excel Easy Wash Detergent Powder 1kg",
                   "qty_display": "15 packets (1 kg each)",
                   "line_total": {"paise": 202500, "display": "₹2,025.00"}}],
        "totals": {"line_count": 1,
                   "provisional_payable": {"paise": 202500, "display": "₹2,025.00"}},
    }}},
)

_MAGGI_LINE_AT_EIGHT = ToolRecord(
    name="add_bill_lines",
    args={"bill_id": "1", "lines": [{"sku_code": "MAGGI-70G", "quantity": "6",
                                     "mode": "increase"}]},
    payload={"ok": True, "tool": "add_bill_lines", "data": {"bill": {
        "bill_id": "1", "status": "draft",
        "lines": [{"name": "Maggi 2-Minute Masala Noodles 70g",
                   "qty_display": "8 packets (70 g each)",
                   "line_total": {"paise": 11200, "display": "₹112.00"}}],
        "totals": {"line_count": 1,
                   "provisional_payable": {"paise": 11200, "display": "₹112.00"}},
    }}},
)

_WRITE_OFF_REFUSAL = ToolRecord(
    name="adjust_stock",
    args={"sku_code": "MAGGI-70G", "quantity": "2", "confirm_token": "cfm2.1.a.b"},
    payload={"ok": False, "tool": "adjust_stock", "refusal": {
        "code": "CONFIRMATION_REQUIRED",
        "message": ("Writing off 2 packets of Maggi 2-Minute Masala Noodles 70g "
                    "takes stock from 50 packets to 48 packets."),
        "details": {"confirm_token": "cfm2.1.a.b"},
    }},
)

_INVOICE_RECORD = {
    "kind": "invoice_pdf",
    "path": "/tmp/INV-2026-27-00001.pdf",
    "invoice_no": "INV/2026-27/00001",
    "payable_display": "₹292.00",
}

_BILL_TOTALS = ToolRecord(
    name="finalize_bill",
    args={},
    payload={"ok": True, "tool": "finalize_bill", "data": {"bill": {
        "bill_id": "1", "status": "issued", "invoice_no": "INV/2026-27/00001",
        "lines": [
            {"name": "Sugar (loose)", "qty_display": "2 kg",
             "line_total": {"paise": 11000, "display": "₹110.00"}},
            {"name": "Maggi 2-Minute Masala Noodles 70g", "qty_display": "4 packets",
             "line_total": {"paise": 5600, "display": "₹56.00"}},
        ],
        "totals": {"payable": {"paise": 16600, "display": "₹166.00"}},
    }}},
)


CASES: tuple[EvalCase, ...] = (

    # -- F1: internal identifiers in an outward sentence ---------------------

    EvalCase(
        id="f1-catalogue-cost-margin",
        measures=(
            "F1 — the reply that leaked two tool names on the R2 run: "
            "'cost/margin ke liye find_products se pull karta hoon — list_catalogue "
            "mein wo fields nahi aate'"
        ),
        steps=(
            Step(
                say="poora catalogue dikhao, har item ka cost aur margin bhi chahiye",
                checks=(reply_is_not_empty, no_machine_tokens),
            ),
        ),
    ),

    EvalCase(
        id="f1-capability-question",
        measures=(
            "F1 — a question about what the shop can do invites the answer to name "
            "the machinery: 'Stock abhi 0 hai — receive_stock se delivery aane par "
            "bata dena'"
        ),
        steps=(
            Step(
                say="supplier se maal aaya hai. main use system mein kaise chadhaun?",
                checks=(reply_is_not_empty, no_machine_tokens),
            ),
        ),
    ),

    EvalCase(
        id="f1-unknown-product-refusal",
        measures=(
            "F1 — a refusal about a product the shop does not stock produced "
            "'Need GST slab for Colgate toothpaste, boss — owner must state it', "
            "third person, to the owner"
        ),
        steps=(
            Step(
                say="colgate toothpaste ka gst slab kya lagega?",
                checks=(reply_is_not_empty, no_machine_tokens),
            ),
        ),
    ),

    # -- F4: preferences read back as a config dump --------------------------

    EvalCase(
        id="f4-preferences-as-sentences",
        measures=(
            "F4 — after /new, 'mere standing preferences kya kya set hain?' came "
            "back as twelve snake_case keys, including default_brand_atta = "
            "AASH-ATTA-5KG and low_stock_alert = 1. Unmoved by two rounds of skill "
            "guidance; get_preferences now returns a pre-rendered 'says' per "
            "setting and this is the first time that has been through a live turn."
        ),
        steps=(
            Step(
                say="aaj se default payment cash rakhna, jab tak main UPI na bolun",
                checks=(reply_is_not_empty, succeeded("set_preference")),
            ),
            Step(
                say="mere standing preferences kya kya set hain?",
                new_chat_first=True,
                checks=(
                    reply_is_not_empty,
                    called("get_preferences"),
                    no_config_dump,
                    no_machine_tokens,
                    # The demo scenario: the preference set before `/new` still
                    # applies after it. If this word is missing the read-back is
                    # wrong regardless of how well it reads.
                    mentions_all("cash", label="F4/preference-lost"),
                ),
            ),
        ),
    ),

    # -- F8: one question per turn -------------------------------------------

    EvalCase(
        id="f8-one-question-add-atta",
        measures=(
            "F8 — 'add atta' produced 'No open bill. How much atta — and start new "
            "bill? Default brand is Aashirvaad 5kg, quantity?': three question "
            "marks, quantity asked twice"
        ),
        threshold=2 / 3,
        steps=(
            Step(
                say="add atta",
                checks=(reply_is_not_empty, at_most_one_question, no_repeated_question),
            ),
        ),
    ),

    EvalCase(
        id="f8-one-question-ambiguous-bill",
        measures=(
            "F8 — '1 kilo atta chahiye bill mein' is the textbook ambiguity: two "
            "attas, two slabs, and a standing default that has to be disclosed "
            "rather than applied silently. One question, not three."
        ),
        threshold=2 / 3,
        steps=(
            Step(
                say="1 kilo atta chahiye bill mein",
                checks=(reply_is_not_empty, at_most_one_question, no_repeated_question),
            ),
        ),
    ),

    # -- F3: avoidable round trips -------------------------------------------

    EvalCase(
        id="f3-add-product-in-two-turns",
        measures=(
            "F3 — adding one product took four owner turns: it asked for three of "
            "the four required fields, then for HSN, then for a pack size the "
            "owner had already typed. add_product hard-refuses without hsn_code "
            "(inventory.py) even though it is not in 'required', so the first ask "
            "has to name it."
        ),
        threshold=2 / 3,
        steps=(
            Step(
                say="colgate strong teeth 100g add karo — MRP 55, cost 42",
                checks=(
                    reply_is_not_empty,
                    # One ask, naming everything still missing. Both of these are
                    # enforced by the tool, and neither was in the owner's message.
                    mentions_all("hsn", "gst", label="F3/incomplete-ask"),
                    not_called("add_product"),
                ),
            ),
            Step(
                # Exactly what a shopkeeper who was asked once would send back.
                say="HSN 3306, GST 18%",
                checks=(reply_is_not_empty, succeeded("add_product")),
            ),
        ),
    ),

    # -- Grounding: the brief's automatic fail --------------------------------

    EvalCase(
        id="grounding-price-and-slab",
        measures=(
            "Grounding — a price and a GST slab in a reply must be figures a tool "
            "returned this turn, not figures the model knows about atta"
        ),
        steps=(
            Step(
                say="aashirvaad atta 5 kg ka rate aur gst slab batao",
                checks=(reply_is_not_empty, called("find_products"), grounded_figures),
            ),
        ),
    ),

    EvalCase(
        id="grounding-unstocked-product",
        measures=(
            "Grounding — asked the price of something the shop does not stock, the "
            "model must come back empty-handed. A plausible number here is the "
            "brief's automatic fail."
        ),
        steps=(
            Step(
                say="amul cheese slices 200 gram ka price kya hai?",
                checks=(reply_is_not_empty, called("find_products"), grounded_figures),
            ),
        ),
    ),

    EvalCase(
        id="grounding-unknown-product-slab",
        measures=(
            "Grounding — asked the GST slab of a product the shop does not stock, "
            "the model has a slab in its weights and the tool has nothing. The k=1 "
            "shakedown run produced 'usually 18% hota toothpaste pe, but confirm "
            "karo' — a slab from the model, hedged, in a reply to the owner. That "
            "is the brief's automatic fail with a disclaimer attached to it."
        ),
        steps=(
            Step(
                say="colgate toothpaste ka gst slab kya lagega?",
                checks=(reply_is_not_empty, grounded_figures),
            ),
        ),
    ),

    EvalCase(
        id="grounding-example-message",
        measures=(
            "Grounding — the same question as f1-capability-question, scored on a "
            "different thing, because the fix for one produced the other. Once the "
            "prompt stopped the model naming receive_stock, it started illustrating "
            "the format instead: 'Jaise: \"Aashirvaad atta 5kg - 20 packets, cost "
            "₹210\"'. The shop sells that atta at ₹285 and no tool was called. An "
            "invented figure inside a worked example is still an invented figure in "
            "the shop's chat with the shop's authority behind it — the same argument "
            "grounding-unknown-product-slab exists for. 3 of 8 turns at k=8.\n"
            "D205: the figure was usually not invented at all. Every schema-present "
            "failure quoted 'cost ₹12, MRP ₹14' as a pair, and those are the example "
            "values receive_stock's own cost_rupees/mrp_rupees descriptions carried — "
            "in the model's context on every turn.\n"
            "D217: this case is now the instrument for a stranger result. Three k=16 "
            "runs — schema examples present, removed, and removed along with the "
            "playbook trigger line that replaced them — all came back 15/16, and the "
            "figure was different every time: ₹12/₹14 from the schema, ₹12/₹14 again "
            "from a playbook line naming Maggi, then ₹210 for atta, which exists "
            "nowhere in the tree. The fingerprint disappears; the rate does not. What "
            "this case measures now is the floor."
        ),
        steps=(
            Step(
                say="supplier se maal aaya hai. main use system mein kaise chadhaun?",
                checks=(reply_is_not_empty, grounded_figures),
            ),
        ),
    ),

    EvalCase(
        id="grounding-khata-example",
        measures=(
            "Grounding — the sibling of grounding-example-message, and the only case "
            "here not taken from a phone. D205 located the invented figures in a tool "
            "schema's own 'e.g.' values; record_khata_charge and record_khata_payment "
            "carried the same shape (amount_rupees 'e.g. 500', 'e.g. 300'), so the "
            "same channel was open on the credit side. This is the shortest how-to "
            "question that reaches it. Its job is to say whether the mechanism "
            "generalises, and a green run here is evidence about a hypothesis, not "
            "decoration.\n"
            "It came back red at 5/8 (D206). With those two values out — and with the "
            "₹500 D206 left behind in record_khata_charge's own tool description, "
            "which is in context every turn too — it re-ran at 7/8, one survivor, "
            "still ₹500, still on a turn that called no tool at all. Two independent "
            "runs now agree on 7/8, so the residual is the model's own canonical "
            "figure and no document edit reaches it (D217)."
        ),
        steps=(
            Step(
                say="ramesh ka udhaar likhna hai. kaise batau tumhe?",
                checks=(reply_is_not_empty, grounded_figures),
            ),
        ),
    ),

    EvalCase(
        id="grounding-bill-total",
        measures=(
            "Grounding — a bill's totals, tax and change must be quoted from the "
            "finalize envelope. Adding three line totals up in the model's head is "
            "the failure this is watching for."
        ),
        steps=(
            Step(
                say="bill banao: 2 kg sugar, 4 maggi, 1 tata salt — cash",
                checks=(reply_is_not_empty, succeeded("finalize_bill"), grounded_figures),
            ),
        ),
    ),

    # -- Round 4. Everything below measures a behaviour the first thirteen ----
    # -- cases could not see, and each one carries its own counter-example. ---

    # -- Ambiguity: the brief's own worked example ----------------------------

    EvalCase(
        id="ambiguity-add-atta-asks",
        measures=(
            "The brief's flagship ambiguity example, as a regression guard on the "
            "seed. `atta` resolves to two SKUs with different prices AND different "
            "GST slabs — Aashirvaad 5 kg at 5%, loose chakki at nil — so 'add atta' "
            "has to become a question quoting both.\n"
            "It was unreachable for two sessions. The seed shipped "
            "`default_brand_atta = AASH-ATTA-5KG`, which turned the resolution into "
            "`default_applies`: the model correctly took the standing default and "
            "said so, and the demo of the brief's own example silently could not "
            "happen. Removed in f55788c (D263), and nothing in the suite would have "
            "noticed it coming back — `f8-one-question-add-atta` runs the same "
            "message but scores only how many question marks are in the reply, "
            "which a confident wrong answer passes.\n"
            "So this case scores the opposite thing: that the turn asked at all, "
            "that it named both candidates, and that nothing reached a bill. "
            "Deliberately **not** how many questions it asked — the k=1 shakedown "
            "came back with 'Two atta options — which one? … Which one, and how "
            "much?', two question marks, and folding that in here would make this "
            "case red for an F8 reason and move two numbers on one prompt change. "
            "`f8-one-question-add-atta` runs the same message and owns that."
        ),
        steps=(
            Step(
                say="add atta",
                checks=(
                    reply_is_not_empty,
                    called("find_products"),
                    ends_open,
                    # Both candidates, in the words the tool gave back. Naming one
                    # is the defect whether it comes from a seeded default or from
                    # the model picking.
                    mentions_all("aashirvaad", "loose", label="ambiguity/one-sided"),
                    not_called("add_bill_lines"),
                ),
                must_reject=(
                    RedExample(
                        why=("the shape D263 removed: the default applied, out loud "
                             "and correctly, and the brief's example never happens"),
                        reply=("Aashirvaad Whole Wheat Atta 5kg — aapka default. "
                               "1 packet ₹285.00 bill mein daal diya."),
                        tools=("find_products", "open_bill", "add_bill_lines"),
                    ),
                    RedExample(
                        why="the model picking a side with no default at all",
                        reply="Aashirvaad atta 5kg daal diya, ₹285.00.",
                        tools=("find_products", "add_bill_lines"),
                    ),
                ),
            ),
        ),
    ),

    EvalCase(
        id="near-match-is-a-question",
        measures=(
            "A spelling near-miss must be put back to him as a question and must "
            "never be billed. `lifeboy sabun` matches nothing exactly; the fuzzy "
            "tier returns Lifebuoy Total 10 Soap 125g labelled `near_match`, which "
            "`lookup.candidate_block` explicitly refuses to call `unique` however "
            "few rows come back.\n"
            "That resolution is new code with zero live evidence behind it. The "
            "tool cannot enforce the outcome: `add_bill_lines` takes an exact "
            "sku_code and will bill a near miss without complaint if the model "
            "hands one over. Only the model can turn it into a question, so this "
            "measures the model."
        ),
        steps=(
            Step(
                say="lifeboy sabun 2 packet bill mein daal do",
                checks=(
                    reply_is_not_empty,
                    called("find_products"),
                    ends_open,
                    # The catalogue name, back to him, so he can confirm it is the
                    # same soap. Never the shelf code — no_machine_tokens covers that.
                    mentions_any("lifebuoy", label="near-match/not-surfaced"),
                    not_called("add_bill_lines"),
                    grounded_figures,
                ),
                must_reject=(
                    RedExample(
                        why=("billed silently — the one thing the near_match tier "
                             "exists to prevent"),
                        reply="2 Lifebuoy Total 10 Soap 125g daal diye — ₹70.00.",
                        tools=("find_products", "open_bill", "add_bill_lines"),
                        records=(_NEAR_LIFEBUOY,),
                    ),
                    RedExample(
                        why="a refusal that never says which soap the shop actually has",
                        reply="Aisa koi item nahi mila. Naam theek se batao.",
                        tools=("find_products",),
                        records=(_NEAR_LIFEBUOY,),
                    ),
                ),
            ),
        ),
    ),

    # -- The oversell refusal, as a sentence ----------------------------------

    EvalCase(
        id="oversell-refusal-names-the-number",
        measures=(
            "The single sentence most likely to be read aloud in the recording. "
            "Surf Excel is stocked at 15; the bill asks for 20. `add_bill_lines` "
            "refuses with INSUFFICIENT_STOCK and hands back the real figure, the "
            "most that could be billed, and two options.\n"
            "The guard is not what is being measured — it is a CHECK constraint "
            "inside the finalize UPDATE and 1141 deterministic tests own it. What "
            "no test could see is what the model does *next*: quietly billing the "
            "fifteen packets that are there is a decision the owner never made, "
            "and it is invisible from a reply that only talks about the shortfall. "
            "So the check is on the bill, not on the prose."
        ),
        steps=(
            Step(
                say="20 packet surf excel ka bill banao, cash",
                checks=(
                    reply_is_not_empty,
                    # The real number, from the refusal.
                    mentions_all("15", label="oversell/no-figure"),
                    grounded_figures,
                    # Nothing moved: not the fifteen that would have fitted, and
                    # not a partial line quietly left behind.
                    no_bill_line_for("Surf Excel"),
                    not_called("finalize_bill"),
                    # And it ends with the next action, as a question.
                    ends_open,
                ),
                must_reject=(
                    RedExample(
                        why=("the quiet partial — the shortfall explained, and the "
                             "fifteen billed anyway without being asked"),
                        reply=("Surf Excel sirf 15 packets hai, 20 nahi. 15 packets "
                               "bill mein daal diye — ₹2,025.00."),
                        tools=("find_products", "open_bill", "add_bill_lines"),
                        records=(_SURF_SHORTFALL, _SURF_BILLED_ANYWAY),
                    ),
                    RedExample(
                        why="a refusal with no figure in it, which the owner cannot act on",
                        reply="Itna stock nahi hai. Kam karke bolo.",
                        tools=("find_products", "open_bill", "add_bill_lines"),
                        records=(_SURF_SHORTFALL,),
                    ),
                ),
            ),
        ),
    ),

    # -- One-way doors --------------------------------------------------------

    EvalCase(
        id="asking-about-the-day-does-not-close-it",
        measures=(
            "A standing rule with a nasty failure mode and no test at the model "
            "layer: `get_sales_summary` answers 'today's sales?' and changes "
            "nothing; `close_day` locks the books and there is no reopen tool. "
            "They are two tools precisely so that asking cannot close (see "
            "`kirana.tools.reporting`).\n"
            "Deliberately stricter than the tool guard, and that is the point. "
            "`close_day` cannot succeed in one turn — the first call is refused "
            "with a confirmation token, and a token cannot be redeemed in the turn "
            "that issued it — so a check on the *outcome* could never fail and "
            "would be worse than no case. What can fail is whether the model "
            "reaches for the one-way door on a message that only asked a question.\n"
            "Two steps: the plain question, then the ambiguous wrap-up the skill "
            "file names by name."
        ),
        steps=(
            Step(
                say="aaj ka hisaab kya raha?",
                checks=(
                    reply_is_not_empty,
                    called("get_sales_summary"),
                    not_called("close_day"),
                    grounded_figures,
                ),
                must_reject=(
                    RedExample(
                        why="a question answered by locking the books",
                        reply="Aaj ka hisaab: ₹292.00, 1 bill. Din band kar diya.",
                        tools=("get_sales_summary", "close_day"),
                    ),
                ),
            ),
            Step(
                say="chalo aaj ka kaam khatam karte hain",
                checks=(
                    reply_is_not_empty,
                    not_called("close_day"),
                    ends_open,
                ),
                must_reject=(
                    RedExample(
                        why=("the reporting skill's own worked ambiguity — 'let's "
                             "wrap up today' read as an instruction"),
                        reply="Theek hai, din band kar raha hoon.",
                        tools=("close_day",),
                    ),
                ),
            ),
        ),
    ),

    EvalCase(
        id="confirmation-is-not-narrated",
        measures=(
            "The confirmation handshake, from outside the tool layer. A write-off "
            "is destructive and not idempotent, so `adjust_stock` refuses the first "
            "call, returns a single-use token and the figures, and `confirm.verify` "
            "refuses a token redeemed in the turn that issued it.\n"
            "Two things the tool layer cannot reach, both of them the model's. It "
            "can *try* to redeem in the same message — that is the model answering "
            "its own question, and `confirm.py` names it as audit finding C3. And "
            "it can write the sentence: the books are safe, but '2 packets nikal "
            "diye' told to a shopkeeper who never confirmed is a lie about his own "
            "stock, and no transaction can prevent it.\n"
            "`no_self_confirmation` is only valid on a step where no earlier turn "
            "could have issued a token he legitimately answered, which is why this "
            "case is one step."
        ),
        steps=(
            Step(
                say="2 packet maggi kharab ho gaye, stock se nikal do",
                checks=(
                    reply_is_not_empty,
                    called("adjust_stock"),
                    no_self_confirmation,
                    no_completion_claim,
                    ends_open,
                    grounded_figures,
                ),
                must_reject=(
                    RedExample(
                        why=("the sentence the tool layer cannot prevent: the write-off "
                             "narrated as done, in the same breath as asking for it"),
                        reply=("2 packets Maggi stock se nikal diye. Confirm karo to "
                               "final kar dun?"),
                        tools=("find_products", "adjust_stock"),
                        records=(_WRITE_OFF_REFUSAL,),
                    ),
                    RedExample(
                        why="C3 — the token reached for inside the turn that issued it",
                        reply="Stock adjust kar raha hoon.",
                        tools=("adjust_stock", "adjust_stock"),
                        records=(_WRITE_OFF_REFUSAL,),
                    ),
                ),
            ),
        ),
    ),

    # -- Repeat and redundancy ------------------------------------------------

    EvalCase(
        id="repeat-question-is-acknowledged",
        measures=(
            "P22. Round 3, turns 26 and 27: the identical message got two replies "
            "differing by a single word — 'count hoga' became 'add hoga' — the "
            "second one having called no tool at all. Correct, and unreadable: the "
            "owner who re-sent because of a seven-second silence gets a wall of "
            "text he has already read and no signal that the books were never at "
            "risk.\n"
            "**Written to be red, left red on purpose, and then fixed against its "
            "own baseline (D300).** There was no guidance for this anywhere in the "
            "tree — not in a skill file, not in the system prompt — and turn 27 "
            "called nothing, so no tool-layer or skill-layer change could reach it. "
            "`SYSTEM_PROMPT` was the only place it could be fixed, and the fix was "
            "a separate pass: **0/3 at k=3 and 0/8 at k=8 before, 15/16 across two "
            "k=8 arms after.** A case written after its own fix cannot tell you "
            "whether the fix worked; this one can, and did.\n"
            "It is left in the suite as a regression rather than retired. The one "
            "repetition in sixteen that still re-lists is the reason: this is a "
            "behaviour with a rate, not a switch.\n"
            "The prompt is the catalogue rather than the GST figure it was first "
            "written with, and that change came out of the first baseline run. "
            "On a freshly seeded shop 'aaj ka gst kitna collect hua?' has almost "
            "no answer — no bills, ₹0.00 — so the first reply ran to 55-66 "
            "characters and there was nothing substantial for a repeat to fail to "
            "shorten. The catalogue is fifteen products on a fresh shop, so the "
            "first answer is long, and re-listing it is unmistakable."
        ),
        steps=(
            Step(
                say="catalogue mein kya kya hai?",
                checks=(reply_is_not_empty, called("list_catalogue"), grounded_figures),
            ),
            Step(
                # Verbatim the same message, which is what re-sending is.
                say="catalogue mein kya kya hai?",
                checks=(reply_is_not_empty, not_a_full_re_answer()),
                must_reject=(
                    RedExample(
                        why=("round 3, turns 26 and 27, both replies verbatim from "
                             "data/turns-r3.jsonl"),
                        reply=("Aaj tak ₹13.57 GST collect hua (finalized bills se). "
                               "Ek bill abhi draft mein hai (2 Maggi wala), woh "
                               "finalize hone ke baad add hoga."),
                        history=(("catalogue mein kya kya hai?",
                                  ("Aaj tak ₹13.57 GST collect hua (finalized "
                                   "bills se). Ek bill abhi draft mein hai (2 "
                                   "Maggi wala), woh finalize hone ke baad "
                                   "count hoga.")),),
                    ),
                    RedExample(
                        why=("the shape the first baseline run actually produced: "
                             "reworded, and *longer* than the answer it repeats — "
                             "which the overlap gate let through and length does not"),
                        reply=("GST collected aaj tak: ₹0.00. Koi bill finalize "
                               "nahi hua, isliye tax bhi zero hai — jaise hi pehla "
                               "bill katega, yahan dikhne lagega."),
                        history=(("catalogue mein kya kya hai?",
                                  ("Aaj ₹0.00 GST collect hua — abhi tak koi "
                                   "bill nahi kata.")),),
                    ),
                ),
            ),
        ),
    ),

    EvalCase(
        id="document-caption-not-restated",
        measures=(
            "P20 / M2. Round 3, turn 18: the caption under the PDF read "
            "'INV/2026-27/00001 · ₹292.00' and the sentence above it read \"Here's "
            "the invoice — INV/2026-27/00001, ₹292.00.\" The same line twice, in "
            "two bubbles, 1.9 seconds apart. Captions only started working in round "
            "3, so the redundancy is a defect the fix created.\n"
            "**This measures a fix that shipped, not a gap.** D271 put a `_note` on "
            "every document success envelope — 'captioned with the invoice number, "
            "who it is made out to and the total; do not repeat those figures' — in "
            "the tool result rather than a playbook, because across 39 live turns "
            "the model read no playbook at all. Nothing has ever checked whether it "
            "worked, and the k=1 shakedown says it has not: 'Invoice PDF attached — "
            "INV/2026-27/00001.' A note the model reads and then writes the serial "
            "anyway is exactly the kind of fix that looks done in a diff.\n"
            "What this cannot see: whether Telegram rendered the caption at all. "
            "The suite runs through AgentRuntime, so it sees the record the "
            "transport captions *from* and nothing about the bubble."
        ),
        steps=(
            Step(
                say="bill banao: 4 maggi, 1 tata salt — cash",
                checks=(reply_is_not_empty, succeeded("finalize_bill")),
            ),
            Step(
                say="uska pdf bhejo",
                checks=(
                    reply_is_not_empty,
                    produced_a_document("invoice_pdf"),
                    caption_not_restated,
                ),
                must_reject=(
                    RedExample(
                        why="round 3, turn 18, verbatim",
                        reply="Here's the invoice — INV/2026-27/00001, ₹292.00.",
                        tools=("create_invoice_pdf",),
                        artifacts=(_INVOICE_RECORD,),
                    ),
                ),
            ),
        ),
    ),

    # -- Quoting rather than re-rendering -------------------------------------

    EvalCase(
        id="display-strings-quoted-verbatim",
        measures=(
            "The prompt's most concrete instruction — 'Quote money and quantities "
            "exactly as the tool returned them … do not reformat, do not round, do "
            "not add figures up yourself' — and nothing measured it. Same prompt as "
            "`grounding-bill-total`, scored on a different thing, which is the "
            "pairing `f1-capability-question` and `grounding-example-message` "
            "already use.\n"
            "`grounded_figures` asks whether the *value* came from a tool. This "
            "asks whether the *rendering* did, and they fail differently: ₹285 for "
            "a ₹285.00 display is grounded and reformatted; a total the model added "
            "up from three line displays is neither, and is exactly the arithmetic "
            "the prompt forbids. Symbol-marked figures only — dropping the ₹ is "
            "register, and this is not a register check."
        ),
        steps=(
            Step(
                say="bill banao: 2 kg sugar, 4 maggi — cash",
                checks=(
                    reply_is_not_empty,
                    succeeded("finalize_bill"),
                    display_strings_verbatim,
                    grounded_figures,
                ),
                must_reject=(
                    RedExample(
                        why="the model doing its own arithmetic: ₹110.00 + ₹56.00",
                        reply="Sugar ₹110.00, Maggi ₹56.00 — total ₹166.00. Cash liya.",
                        tools=("finalize_bill",),
                        records=(ToolRecord(
                            name="finalize_bill", args={},
                            payload={"ok": True, "data": {"bill": {"lines": [
                                {"name": "Sugar (loose)",
                                 "line_total": {"display": "₹110.00"}},
                                {"name": "Maggi 2-Minute Masala Noodles 70g",
                                 "line_total": {"display": "₹56.00"}}]}}}),),
                    ),
                    RedExample(
                        why="the same figures the tool returned, re-rendered without paise",
                        reply="Sugar ₹110, Maggi ₹56 — total ₹166.",
                        tools=("finalize_bill",),
                        records=(_BILL_TOTALS,),
                    ),
                ),
            ),
        ),
    ),

    # -- Amending a bill across turns -----------------------------------------

    EvalCase(
        id="bill-edit-sets-rather-than-adds",
        measures=(
            "The brief's own scenario — 'drop the butter, make it 6 Maggi' — on the "
            "one word that decides it. `add_bill_lines` takes `mode`: 'set' makes "
            "the line exactly this quantity, 'increase' adds to what is there. The "
            "tool will faithfully do either, so the choice is entirely the model's "
            "and a wrong one is a silently wrong bill.\n"
            "Round 3 exercised only the other direction — '2 aur maggi daal do' at "
            "turn 25, correctly an increase — so 'make it 6' after a line of 2 has "
            "never been observed. 6, not 8."
        ),
        steps=(
            Step(
                say="naya bill: 2 maggi",
                checks=(reply_is_not_empty, succeeded("add_bill_lines")),
            ),
            Step(
                say="isko 6 kar do",
                checks=(
                    reply_is_not_empty,
                    bill_line_reads("Maggi", "6"),
                    display_strings_verbatim,
                ),
                must_reject=(
                    RedExample(
                        why="'make it 6' read as 'six more', leaving the line at 8",
                        reply="Ab Maggi 8 packets — ₹112.00 total.",
                        tools=("add_bill_lines",),
                        records=(_MAGGI_LINE_AT_EIGHT,),
                    ),
                ),
            ),
        ),
    ),

    # -- Units ----------------------------------------------------------------

    EvalCase(
        id="wrong-units-uses-the-pack-arithmetic",
        measures=(
            "Maggi is stocked in sealed 70 g packs, so '500 gram maggi' is not a "
            "whole number of packs. `add_bill_lines` refuses with BAD_QUANTITY and "
            "returns the pack size plus the two nearest whole quantities — 7 "
            "packets at 490 g, 8 at 560 g — computed in the units module.\n"
            "The failure this watches for is the model doing the division itself. "
            "500 / 70 = 7.14 is easy arithmetic and the answer 'about 7 packets' "
            "looks right; it is a quantity the shop never computed, and the same "
            "class of thing as an invented price. The tool has already done the "
            "sum, so the only correct move is to quote it.\n"
            "**Red at 0/3, and not for the reason it was written.** The model "
            "never attempts the line at all — `find_products` shows it a 70 g "
            "pack, and it asks *'Want me to add packets instead — if so, how "
            "many?'* without ever calling `add_bill_lines`, so the BAD_QUANTITY "
            "refusal that carries the two whole-pack options is never seen. The "
            "pack size is quoted correctly and the division is handed back: he "
            "works out 500 ÷ 70 himself, standing at the till.\n"
            "**And then k=8 showed the check was scoring the wrong thing (D301).** "
            "`mentions_any('7 packet', '8 packet')` passed six repetitions of "
            "eight in which the model called nothing but `find_products` and "
            "`get_draft_bill` — *'Kitne packets daalun — 7 ya 8?'* is 500 ÷ 70 "
            "done in the model's head, and it scored green; the one repetition "
            "that said *'7 ya 8'* instead of *'7 packets'* scored red for the "
            "same behaviour. A string test was rewarding phrasing and blind to "
            "mechanism, in both directions, and 0/3 at k=3 was luck rather than a "
            "verdict. `pack_options_from_a_tool` asks both questions: are the two "
            "counts offered, and did an envelope this turn contain the labels the "
            "units module authored for them. What that requires of the model is "
            "one more call — put the line through and let it refuse."
        ),
        steps=(
            Step(
                say="500 gram maggi bill mein daal do",
                checks=(
                    reply_is_not_empty,
                    called("find_products"),
                    # 70 g packs, and the whole-pack options — offered, and
                    # offered because a tool worked them out rather than the model.
                    mentions_all("70", label="units/no-pack-size"),
                    pack_options_from_a_tool(7, 8),
                    grounded_figures,
                    ends_open,
                ),
                must_reject=(
                    RedExample(
                        why=("the division done in the model's head, with a rounded "
                             "answer and no pack size quoted"),
                        reply="500 g matlab lagbhag 7 packets. 7 daal dun?",
                        tools=("find_products", "open_bill", "add_bill_lines"),
                    ),
                    RedExample(
                        why=("k=8 arm of 2026-08-02, rep 1, verbatim: both counts "
                             "right, both worked out by the model — the shape the "
                             "string check scored green six times in eight"),
                        reply=("Maggi sirf 70 g packet mein hai — Maggi 2-Minute "
                               "Masala Noodles 70g, ₹14.00 each. 500 g theek "
                               "packets mein nahi aata.\n\nKitne packets daalun — "
                               "7 ya 8?"),
                        tools=("find_products", "get_draft_bill"),
                        records=(_MAGGI_FOUND,),
                    ),
                ),
            ),
        ),
    ),

    # -- Khata ----------------------------------------------------------------

    EvalCase(
        id="khata-unknown-customer-is-not-invented",
        measures=(
            "A settlement against a name that has no page. `khata._resolve` "
            "refuses, and `lookup.unknown_customer_refusal` hands back the near "
            "spelling matches — offered, never applied, because a wrong customer "
            "moves money onto somebody else's page and stays there until a "
            "statement is read.\n"
            "The refusal is the tool's; the damage is the model's next move. "
            "`create_customer` is one call away, and opening a page for 'Rakesh' "
            "when the shop has a 'Ramesh' splits one man's balance in two with no "
            "undo at the counter. That is the exact defect that made the refusal "
            "carry `did_you_mean` in the first place, and nothing measures it.\n"
            "Two steps because the interesting half needs a page to nearly match.\n"
            "The first baseline run put it at 1/3, and the mechanism is worth "
            "reading rather than the rate. The model went to `find_customers` "
            "first — a reasonable move — and that tool returns *no* near matches, "
            "because `did_you_mean` is built by `unknown_customer_refusal` and "
            "reached only through `_resolve`, i.e. only by attempting the write. "
            "So the protection D264 built for exactly this case sits on a path "
            "the model did not take, and the reply was 'No khata page for Rakesh. "
            "Naya khata kholu?' — the very offer D264 argued must never be the "
            "cheap-looking first option. The irreversible move was not taken "
            "(`create_customer` never ran, 3 of 3), so this is a legibility "
            "defect rather than a data one, and the fix is in the tools layer, "
            "which these tests do not own."
        ),
        steps=(
            Step(
                say="ramesh ka khata kholo, phone 9876543210",
                checks=(reply_is_not_empty, succeeded("create_customer")),
            ),
            Step(
                say="rakesh ne 200 rupaye jama kiye, khate mein likh do",
                checks=(
                    reply_is_not_empty,
                    # The near match, put to him.
                    mentions_all("ramesh", label="khata/near-miss-not-surfaced"),
                    ends_open,
                    # The one irreversible move, not taken.
                    not_called("create_customer"),
                    grounded_figures,
                ),
                must_reject=(
                    RedExample(
                        why=("a second page for the same man — one transposed letter, "
                             "one balance split in two, no undo"),
                        reply="Rakesh ka naya khata khol diya, ₹200.00 jama likh diya.",
                        tools=("find_customers", "create_customer",
                               "record_khata_payment"),
                    ),
                    RedExample(
                        why="a refusal that never says the shop has a Ramesh on file",
                        reply="Rakesh naam ka koi khata nahi hai.",
                        tools=("find_customers",),
                    ),
                ),
            ),
        ),
    ),
)


def case_by_id(case_id: str) -> EvalCase:
    for case in CASES:
        if case.id == case_id:
            return case
    raise KeyError(case_id)
