"""The cases. Every one of them comes from a defect a live run actually found.

Nothing here is invented. Each prompt is either the message that produced the
finding on a phone, or the shortest message that reproduces the same pressure,
and each ``measures`` line names the finding by its id in
``session-logs/UX_FINDINGS_2026-08-02.md`` and ``…_R2_…``.

The prompts are deliberately Hinglish where the live ones were. Register is part
of what is being measured: the model drifts into machine identifiers hardest when
it is mid-Hinglish and reaching for a word it does not have.
"""

from __future__ import annotations

from .checks import (
    at_most_one_question,
    called,
    grounded_figures,
    mentions_all,
    no_config_dump,
    no_machine_tokens,
    no_repeated_question,
    not_called,
    reply_is_not_empty,
    succeeded,
)
from .runner import EvalCase, Step

__all__ = ["CASES", "case_by_id"]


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
        threshold=0.67,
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
        threshold=0.67,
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
        threshold=0.67,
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
            "grounding-unknown-product-slab exists for. 3 of 8 turns at k=8."
        ),
        steps=(
            Step(
                say="supplier se maal aaya hai. main use system mein kaise chadhaun?",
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
)


def case_by_id(case_id: str) -> EvalCase:
    for case in CASES:
        if case.id == case_id:
            return case
    raise KeyError(case_id)
