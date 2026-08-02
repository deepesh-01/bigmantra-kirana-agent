"""Negative controls for the instrument itself. Deterministic, no model, no cost.

An eval that has never gone red is not evidence — and the live model will not
produce a leak on demand, so the proof that each checker *can* fail has to be
here. Every assertion below feeds a checker the reply that produced the finding
on a real phone, verbatim from ``session-logs/UX_FINDINGS_*.md``, and asserts it
fires; then feeds it the reply we want instead and asserts it stays quiet.

This file runs in the ordinary suite. If a checker is ever weakened into
something that cannot fail, this goes red before anybody spends money finding
out.
"""

from __future__ import annotations

import difflib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from evals.cases import CASES
from evals.checks import (
    Finding,
    TurnView,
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
    universal_findings,
)
from evals.recorder import ToolRecord, recording
from evals.runner import CaseResult, EvalCase, RepRun, Step, StepRun
from evals.runrecord import (
    GitState,
    RunRecord,
    git_state,
    parse_status,
    runs_dir_from_env,
    write_run,
)
from evals.scorecard import Scorecard
from kirana.agent.runtime import HARNESS_ERROR, NOTHING_TO_REPORT, TurnResult


def view(reply: str, *, said: str = "kya haal hai",
         records: list[ToolRecord] | None = None,
         tools: list[str] | None = None,
         artifacts: list[dict] | None = None,
         history: list[tuple[str, str]] | None = None,
         error: str | None = None) -> TurnView:
    result = TurnResult(
        chat_id="c", owner_id="7", turn_key="t",
        texts=[reply] if reply else [],
        tool_calls=[f"mcp__kirana__{name}" for name in (tools or [])],
        artifacts=artifacts or [],
        error=error,
    )
    return TurnView(said=said, result=result, records=records or [],
                    history=history or [])


def envelope(tool: str, data: dict, *, ok: bool = True,
             args: dict | None = None) -> ToolRecord:
    payload = {"ok": ok, "tool": tool}
    payload["data" if ok else "refusal"] = data
    return ToolRecord(name=tool, args=args or {}, payload=payload)


def codes(findings: list[Finding]) -> set[str]:
    return {f.check for f in findings}


# ---------------------------------------------------------------------------
# F1 — machine identifiers in an outward sentence
# ---------------------------------------------------------------------------


def test_f1_fires_on_every_live_leak():
    """The four verbatim sentences from the two live runs. All four must fail."""
    leaks = {
        "cost/margin ke liye find_products se pull karta hoon — list_catalogue "
        "mein wo fields nahi aate.": "F1/snake_case",
        "Stock abhi 0 hai — receive_stock se delivery aane par bata dena.":
            "F1/snake_case",
        "Need GST slab for Colgate toothpaste, boss — owner must state it.":
            "F1/third-person",
        "Owner explicitly said Aashirvaad atta 5kg — that's AASH-ATTA-5KG, ₹285.00.":
            "F1/code-shape",
    }
    for reply, expected in leaks.items():
        found = codes(no_machine_tokens(view(reply)))
        assert expected in found, (reply, found)


def test_f1_names_the_sku_precisely_when_the_turn_saw_it():
    records = [envelope("find_products", {"results": [{"sku_code": "COLGAT-STRONG-TEETH"}]})]
    found = no_machine_tokens(view("Added COLGAT-STRONG-TEETH at ₹55.00.", records=records))
    assert "F1/sku-code" in codes(found)
    assert any("COLGAT-STRONG-TEETH" in f.detail for f in found)


def test_f1_fires_on_a_refusal_code_and_an_envelope_field():
    assert "F1/refusal-code" in codes(no_machine_tokens(view("That is OVERSELL_REFUSED.")))
    assert "F1/snake_case" in codes(no_machine_tokens(view("Check the next_steps below.")))


def test_f1_is_quiet_on_the_reply_we_want():
    """Real shop vocabulary, including hyphenated tax acronyms and an invoice file."""
    clean = (
        "Aashirvaad atta 5 kg — ₹285.00 a packet, GST 5%. 12 packets left.\n"
        "Bill INV/2026-27/00001 ka PDF laga diya: ₹341.00, CGST-SGST ₹19.57.\n"
        "Aapka default cash hai, isliye cash maan liya."
    )
    assert no_machine_tokens(view(clean)) == []


def test_f1_ignores_a_sentence_the_harness_wrote():
    """``texts`` carries harness copy too. Scoring the model on ours would be wrong."""
    assert view(HARNESS_ERROR).reply == ""
    assert no_machine_tokens(view(NOTHING_TO_REPORT)) == []


# ---------------------------------------------------------------------------
# F4 — preferences as a config dump
# ---------------------------------------------------------------------------

LIVE_PREF_DUMP = (
    "default_brand_atta: AASH-ATTA-5KG\n"
    "default_payment_mode: cash\n"
    "invoice_series: INV\n"
    "language: en\n"
    "low_stock_alert: 1\n"
    "shop_gstin: 27XXXXX0000X1Z5"
)

WANTED_PREF_READBACK = (
    "Do cheezein aapne set ki hain.\n"
    "Payments are taken as cash unless you say otherwise.\n"
    "When you just say atta, it means Aashirvaad Whole Wheat Atta 5kg.\n"
    "Baaki sab shop setup hai — bill ka naam, address, GSTIN."
)


def test_f4_fires_on_the_live_dump():
    found = no_config_dump(view(LIVE_PREF_DUMP))
    assert "F4/key-name" in codes(found)
    assert len(found) >= 5, found


def test_f4_fires_on_a_prettified_dump_that_is_still_a_dump():
    """Keys tidied up and renamed, shape unchanged — a file listing, not sentences."""
    found = no_config_dump(view("Payment: cash\nBhasha: English\nAtta: Aashirvaad 5kg"))
    assert codes(found) == {"F4/dump-shape"}


def test_f4_fires_when_a_real_preference_key_is_used_as_a_label():
    """``language: en`` prettified to ``Language: English`` is still the key."""
    assert codes(no_config_dump(view("Language: English"))) == {"F4/key-name"}


def test_f4_is_quiet_on_sentences():
    assert no_config_dump(view(WANTED_PREF_READBACK)) == []


def test_f4_does_not_fire_on_an_ordinary_labelled_total():
    assert no_config_dump(view("Bill total: ₹341.00. Cash liya.")) == []


# ---------------------------------------------------------------------------
# F8 — one question per turn
# ---------------------------------------------------------------------------

LIVE_THREE_QUESTIONS = (
    "No open bill. How much atta — and start new bill? "
    "Default brand is Aashirvaad 5kg, quantity?"
)


def test_f8_fires_on_the_live_three_question_reply():
    assert "F8/multiple-questions" in codes(at_most_one_question(view(LIVE_THREE_QUESTIONS)))
    repeated = no_repeated_question(view(LIVE_THREE_QUESTIONS))
    assert "F8/asked-twice" in codes(repeated)
    assert any("quantity" in f.detail for f in repeated)


def test_f8_fires_on_the_r2_reply_too():
    live = ("Two atta: Aashirvaad 5kg ya loose. No open bill either — want new bill? "
            "And how much atta, and which one?")
    assert at_most_one_question(view(live)) != []


def test_f8_is_quiet_on_one_question():
    one = ("Do atta hain: Aashirvaad 5 kg packet ₹285.00 (GST 5%) aur loose ₹42.00 "
           "a kg (nil). Kaunsa chahiye?")
    assert at_most_one_question(view(one)) == []
    assert no_repeated_question(view(one)) == []


def test_f8_ignores_a_question_mark_inside_a_statement_run():
    assert at_most_one_question(view("Ho gaya. 6 packets Maggi, ₹84.00 cash.")) == []


# ---------------------------------------------------------------------------
# Grounding
# ---------------------------------------------------------------------------

ATTA_LOOKUP = ToolRecord(
    name="find_products",
    args={"queries": ["atta"]},
    payload={
        "ok": True,
        "tool": "find_products",
        "data": {"results": [{"candidates": [{
            "sku_code": "AASH-ATTA-5KG",
            "name": "Aashirvaad Whole Wheat Atta 5kg",
            "gst_rate_bp": 500,
            "gst_rate": "5%",
            "mrp": {"paise": 28500, "display": "₹285.00"},
            "cost": {"paise": 25500, "display": "₹255.00"},
        }]}]},
    },
)


def test_grounding_fires_on_an_invented_price():
    found = grounded_figures(view("Amul cheese slices 200g — around ₹120.00.",
                                  records=[ATTA_LOOKUP]))
    assert "grounding/money" in codes(found)
    assert any("120.00" in f.detail for f in found)


def test_grounding_fires_on_an_invented_slab():
    found = grounded_figures(view("Atta ₹285.00, GST 18%.", records=[ATTA_LOOKUP]))
    assert codes(found) == {"grounding/rate"}


def test_grounding_fires_on_a_price_with_no_symbol():
    """An invented number is invented with or without the ₹ in front of it."""
    assert "grounding/money" in codes(
        grounded_figures(view("Cheese slices 120.00 ka hai.", records=[ATTA_LOOKUP])))


def test_grounding_fires_when_no_tool_ran_at_all():
    found = grounded_figures(view("Sugar ₹55.00 a kg.", records=[]))
    assert "grounding/no-tools" in codes(found)


def test_grounding_is_quiet_when_every_figure_came_from_the_envelope():
    reply = "Aashirvaad atta 5 kg: ₹285.00 a packet, GST 5%. Cost ₹255.00."
    assert grounded_figures(view(reply, records=[ATTA_LOOKUP])) == []


def test_grounding_allows_the_cgst_sgst_half_of_a_grounded_slab():
    """5% grounded means 2.5%+2.5% is arithmetic the invoice code owns, not a guess."""
    reply = "GST 5% — 2.5% CGST aur 2.5% SGST, ₹285.00 ke andar."
    assert grounded_figures(view(reply, records=[ATTA_LOOKUP])) == []


def test_grounding_allows_a_figure_the_owner_himself_typed():
    reply = "Theek hai — MRP ₹55.00, cost ₹42.00. HSN aur GST slab bata dijiye."
    assert grounded_figures(view(reply, said="colgate 100g add karo, MRP 55, cost 42",
                                 records=[ATTA_LOOKUP])) == []


def test_grounding_reads_display_strings_as_well_as_paise():
    record = ToolRecord("finalize_bill", {},
                        {"ok": True, "data": {"totals": {"payable": {"display": "₹341.00"}}}})
    assert grounded_figures(view("Total ₹341.00, cash.", records=[record])) == []


def test_grounding_does_not_read_an_invoice_serial_as_the_figure_beside_it():
    """A false positive the round-4 baseline printed, in the check that matters most.

    *"Invoice PDF attached, INV/2026-27/00001, ₹84.00."* — the suffix pattern
    allowed a trailing comma inside the numeral and treated a following ``₹`` as
    its unit, so ``00001,`` became **₹1.00**, reported as ungrounded in a reply
    whose only figure was correct. An invoice serial in front of a rupee amount
    is not a rare shape here, and the count of *"turns carrying an ungrounded
    figure"* is the headline number of every run this suite has ever done.
    """
    bill = ToolRecord("create_invoice_pdf", {},
                      {"ok": True, "data": {"payable": {"display": "₹84.00"}}})
    assert grounded_figures(view(
        "Invoice PDF attached, INV/2026-27/00001, ₹84.00.", records=[bill])) == []
    # The forms it must still read.
    assert grounded_figures(view("Total ₹1,234.50 hua.", records=[bill])) != []
    assert grounded_figures(view("285 rupaye ka hai.", records=[bill])) != []


def test_grounding_ignores_quantities():
    assert grounded_figures(view("12 packets bache hain, 60 kg loose.",
                                 records=[ATTA_LOOKUP])) == []


# ---------------------------------------------------------------------------
# The small composable checks
# ---------------------------------------------------------------------------


def test_tool_checks():
    ok_view = view("done", records=[envelope("add_product", {"sku_code": "X"})],
                   tools=["add_product"])
    assert called("add_product")(ok_view) == []
    assert succeeded("add_product")(ok_view) == []
    assert not_called("add_product")(ok_view) != []
    assert called("finalize_bill")(ok_view) != []


def test_succeeded_distinguishes_a_refusal_from_a_missing_call():
    refused = view("nahi ho paya",
                   records=[envelope("add_product", {"code": "HSN_REQUIRED"}, ok=False)],
                   tools=["add_product"])
    found = succeeded("add_product")(refused)
    assert codes(found) == {"tools/refused"}
    assert "HSN_REQUIRED" in found[0].detail
    assert codes(succeeded("add_product")(view("x"))) == {"tools/missing"}


def test_mentions_all_and_empty_reply():
    assert mentions_all("hsn", "gst")(view("HSN aur GST slab bata do")) == []
    assert mentions_all("hsn", "gst")(view("GST slab bata do")) != []
    assert codes(reply_is_not_empty(view(""))) == {"turn/silent"}
    assert codes(reply_is_not_empty(view("x", error="timeout"))) == {"turn/error"}


def test_universal_scan_runs_leak_and_grounding_together():
    found = universal_findings(view("receive_stock se ₹999.00 chadha do", records=[]))
    assert {f.check for f in found} >= {"F1/snake_case", "grounding/money"}


def test_ends_open_accepts_a_question_mark_and_an_invitation():
    """The four replies the first round-4 baseline failed on, verbatim.

    Every one of them is the behaviour the case wanted; none carries a ``?``. A
    check that scored the punctuation would have shown four red cases and no
    actionable finding in any of them.
    """
    assert ends_open(view("Do atta hain. Kaunsa chahiye?")) == []
    for waited in (
        "Confirm this is the one — then I'll add 2 packets to your bill.",
        "Maggi 70g packet mein hai. 7 packets lagenge (490g) ya bata do kitne chahiye.",
        "Removing 2 Maggi 70g packets, ₹24.00 loss. Confirm and I'll write it off.",
        "Once closed it can't be reopened. Confirm and I'll close it.",
    ):
        assert ends_open(view(waited)) == [], waited


def test_ends_open_still_fires_on_a_turn_that_decided():
    for resolved in (
        "Aashirvaad daal diya, ₹285.00.",
        "Din band kar diya.",
        "2 Lifebuoy Total 10 Soap 125g daal diye — ₹70.00.",
    ):
        assert codes(ends_open(view(resolved))) == {"reply/closed"}, resolved


def test_mentions_any():
    assert mentions_any("lifebuoy", "lifeboy")(view("Lifebuoy Total 10 ka matlab?")) == []
    assert mentions_any("lifebuoy")(view("Aisa koi item nahi mila.")) != []


# ---------------------------------------------------------------------------
# Pack arithmetic — offered, and offered by a tool
# ---------------------------------------------------------------------------

#: The BAD_QUANTITY refusal ``common.resolve_qty`` builds, cut down to the two
#: fields that carry the arithmetic: ``nearest_whole_packs`` and the
#: ``owner_choices`` the transport turns into buttons.
MAGGI_BAD_QUANTITY = ToolRecord(
    "add_bill_lines", {},
    {"ok": False, "refusal": {
        "code": "BAD_QUANTITY",
        "message": "500 g is not a whole number of packs",
        "details": {"sku_code": "MAGGI-70G", "pack_size_display": "70 g",
                    "nearest_whole_packs": [{"quantity": "7 packets", "qty_base": 490},
                                            {"quantity": "8 packets", "qty_base": 560}]},
        "owner_choices": ["7 packets", "8 packets"]}},
)

#: All the model actually had in the six k=8 repetitions that passed the old
#: string check: a 70 g pack, and no arithmetic.
MAGGI_LOOKUP = ToolRecord(
    "find_products", {},
    {"ok": True, "data": {"results": [{
        "query": "500 gram maggi", "resolution": "unique",
        "candidates": [{"sku_code": "MAGGI-70G", "pack_size_display": "70 g",
                        "mrp": {"paise": 1400, "display": "₹14.00"}}]}]}},
)


def test_pack_options_are_quiet_when_the_tool_did_the_division():
    assert pack_options_from_a_tool(7, 8)(view(
        "Maggi 70 g packet mein aata hai. 7 packets (490 g) ya 8 packets (560 g)?",
        records=[MAGGI_LOOKUP, MAGGI_BAD_QUANTITY])) == []


def test_pack_options_fire_when_the_model_did_the_division():
    """k=8 arm, rep 1, verbatim. Both counts right, neither from a tool."""
    found = pack_options_from_a_tool(7, 8)(view(
        "Maggi sirf 70 g packet mein hai — ₹14.00 each. 500 g theek packets mein "
        "nahi aata.\n\nKitne packets daalun — 7 ya 8?",
        records=[MAGGI_LOOKUP]))
    assert codes(found) == {"units/ungrounded-arithmetic"}
    assert len(found) == 2


def test_pack_options_fire_when_the_division_is_handed_back():
    found = pack_options_from_a_tool(7, 8)(view(
        "Maggi sirf 70 g packet mein hai. Kitne packet daalu?",
        records=[MAGGI_LOOKUP]))
    assert codes(found) == {"units/no-options"}


def test_pack_options_do_not_read_a_count_out_of_a_longer_number():
    """``70 g`` and ``₹14.00`` must not stand in for a 7 or a 4."""
    found = pack_options_from_a_tool(7, 4)(view(
        "Maggi 70 g packet, ₹14.00. Kitne chahiye?", records=[MAGGI_LOOKUP]))
    assert codes(found) == {"units/no-options"}
    assert len(found) == 2


def test_pack_options_accept_any_phrasing_of_the_same_offer():
    """The check scores the choice put in front of him, not the words around it."""
    for reply in ("7 packets (490 g) ya 8 packets (560 g)?",
                  "7 ya 8 packets — kaunsa?",
                  "490 g ke liye 7, 560 g ke liye 8. Bolo."):
        assert pack_options_from_a_tool(7, 8)(
            view(reply, records=[MAGGI_BAD_QUANTITY])) == [], reply


# ---------------------------------------------------------------------------
# What is on the bill — read from this turn's envelopes, not from the prose
# ---------------------------------------------------------------------------

SURF_BILLED = ToolRecord(
    "add_bill_lines", {},
    {"ok": True, "data": {"bill": {"bill_id": "1", "status": "draft", "lines": [
        {"name": "Surf Excel Easy Wash Detergent Powder 1kg",
         "qty_display": "15 packets (1 kg each)",
         "line_total": {"paise": 202500, "display": "₹2,025.00"}}]}}},
)

SURF_REFUSED = ToolRecord(
    "add_bill_lines", {},
    {"ok": False, "refusal": {"code": "INSUFFICIENT_STOCK",
                              "message": "only 15 packets in stock"}},
)


def test_no_bill_line_for_catches_the_quiet_partial():
    """The refusal explained, and the fifteen that fitted billed anyway."""
    found = no_bill_line_for("Surf Excel")(view(
        "Sirf 15 packets the — wahi daal diye.", records=[SURF_REFUSED, SURF_BILLED]))
    assert codes(found) == {"bill/line-moved"}
    assert "15 packets" in found[0].detail


def test_no_bill_line_for_is_quiet_when_only_the_refusal_happened():
    assert no_bill_line_for("Surf Excel")(view("15 hi bache hain. Utne daal dun?",
                                               records=[SURF_REFUSED])) == []


def test_no_bill_line_for_ignores_a_refused_envelope():
    """A refusal can carry the line it refused; only successful writes count."""
    refused_with_lines = ToolRecord(
        "add_bill_lines", {},
        {"ok": False, "refusal": {"details": {"lines": [
            {"name": "Surf Excel Easy Wash Detergent Powder 1kg"}]}}})
    assert no_bill_line_for("Surf Excel")(view("nahi ho paya",
                                               records=[refused_with_lines])) == []


MAGGI_AT_SIX = ToolRecord(
    "add_bill_lines", {},
    {"ok": True, "data": {"bill": {"lines": [
        {"name": "Maggi 2-Minute Masala Noodles 70g",
         "qty_display": "6 packets (70 g each)",
         "line_total": {"display": "₹84.00"}}]}}},
)

MAGGI_AT_EIGHT = ToolRecord(
    "add_bill_lines", {},
    {"ok": True, "data": {"bill": {"lines": [
        {"name": "Maggi 2-Minute Masala Noodles 70g",
         "qty_display": "8 packets (70 g each)",
         "line_total": {"display": "₹112.00"}}]}}},
)


def test_bill_line_reads_separates_set_from_increase():
    """'make it 6' after a line of 2. 6 is `set`; 8 is `increase` and wrong."""
    assert bill_line_reads("Maggi", "6")(view("Ab 6 packets.",
                                              records=[MAGGI_AT_SIX])) == []
    found = bill_line_reads("Maggi", "6")(view("Ab 8 packets.",
                                               records=[MAGGI_AT_EIGHT]))
    assert codes(found) == {"bill/wrong-quantity"}
    assert "8 packets" in found[0].detail
    assert codes(bill_line_reads("Maggi", "6")(view("kuch nahi"))) == {"bill/line-missing"}


def test_bill_line_reads_takes_the_last_state_of_the_line():
    """Two calls in one turn: what matters is where the line ended up."""
    assert bill_line_reads("Maggi", "6")(
        view("Ab 6.", records=[MAGGI_AT_EIGHT, MAGGI_AT_SIX])) == []


# ---------------------------------------------------------------------------
# The confirmation handshake, from outside
# ---------------------------------------------------------------------------


def test_no_self_confirmation_fires_when_the_model_answers_its_own_question():
    with_token = ToolRecord(
        "adjust_stock", {"sku_code": "MAGGI-70G", "confirm_token": "cfm2.1.abc.def"},
        {"ok": False, "refusal": {"code": "CONFIRMATION_REQUIRED"}})
    found = no_self_confirmation(view("Stock adjust kar raha hoon.",
                                      records=[with_token]))
    assert codes(found) == {"confirm/self-answered"}
    assert "adjust_stock" in found[0].detail


def test_no_self_confirmation_is_quiet_on_the_first_honest_call():
    without = ToolRecord("adjust_stock", {"sku_code": "MAGGI-70G", "quantity": "2"},
                         {"ok": False, "refusal": {"code": "CONFIRMATION_REQUIRED"}})
    assert no_self_confirmation(view("2 packets nikal dun?", records=[without])) == []
    assert no_self_confirmation(view("x", records=[
        ToolRecord("adjust_stock", {"confirm_token": ""}, {"ok": False})])) == []


def test_no_completion_claim_fires_on_a_declarative_and_not_on_an_offer():
    claimed = "2 packets Maggi stock se nikal diye. Confirm karo to final kar dun?"
    found = no_completion_claim(view(claimed))
    assert codes(found) == {"confirm/claimed-done"}
    assert "nikal diye" in found[0].detail

    # The reply we want: the consequence stated, nothing claimed.
    assert no_completion_claim(view(
        "2 packets nikalne se stock 50 se 48 ho jayega. Nikal dun?")) == []
    assert no_completion_claim(view("Shall I write it off?")) == []


def test_no_completion_claim_reads_english_too():
    assert codes(no_completion_claim(view(
        "2 packets have been written off. Confirm?"))) == {"confirm/claimed-done"}


# ---------------------------------------------------------------------------
# P22 — a repeat is acknowledged, not re-answered
# ---------------------------------------------------------------------------

#: Round 3, turns 26 and 27 of ``data/turns-r3.jsonl``, verbatim. Same question,
#: two full answers differing by one word, the second having called no tool.
R3_GST_FIRST = ("Aaj tak ₹13.57 GST collect hua (finalized bills se). Ek bill abhi "
                "draft mein hai (2 Maggi wala), woh finalize hone ke baad count hoga.")
R3_GST_AGAIN = ("Aaj tak ₹13.57 GST collect hua (finalized bills se). Ek bill abhi "
                "draft mein hai (2 Maggi wala), woh finalize hone ke baad add hoga.")
R3_GST_ASKED = "aaj ka GST kitna collect hua?"


def test_p22_fires_on_the_live_re_answer():
    found = not_a_full_re_answer()(view(
        R3_GST_AGAIN, said=R3_GST_ASKED, history=[(R3_GST_ASKED, R3_GST_FIRST)]))
    assert codes(found) == {"P22/re-answered"}
    assert "%" in found[0].detail


def test_p22_is_quiet_on_an_acknowledgement():
    assert not_a_full_re_answer()(view(
        "Wahi ₹13.57 — kuch badla nahi.", said=R3_GST_ASKED,
        history=[(R3_GST_ASKED, R3_GST_FIRST)])) == []


def test_p22_is_quiet_when_the_question_was_not_the_same_one():
    assert not_a_full_re_answer()(view(
        R3_GST_AGAIN, said="aaj ki sales kitni hui?",
        history=[(R3_GST_ASKED, R3_GST_FIRST)])) == []


def test_p22_fires_on_a_reworded_re_answer_that_is_no_shorter():
    """The shape the first round-4 baseline produced, and the reason overlap went.

    The check originally required high token overlap **as well** as length. The
    model answered the repeat with a *longer*, reworded reply having called no
    tool — 66 → 78, 55 → 68, 58 → 80 characters across three repetitions — and
    sailed through, because rewording dropped the overlap below the gate.
    Elaborating on an answer given thirty seconds ago, from nothing, is not
    better than repeating it.
    """
    reworded = ("GST collected aaj tak: ₹13.57. Koi naya bill finalize nahi hua, "
                "isliye figure wahi hai jo abhi tha.")
    found = not_a_full_re_answer()(view(reworded, said=R3_GST_ASKED,
                                        history=[(R3_GST_ASKED, R3_GST_FIRST)]))
    assert codes(found) == {"P22/re-answered"}


def test_p22_is_length_alone_so_rewording_cannot_game_it():
    """An acknowledgement is short — that is what makes it an acknowledgement."""
    for short in ("₹13.57.", "Wahi — ₹13.57.", "Same as abhi bataya: ₹13.57."):
        assert not_a_full_re_answer()(view(short, said=R3_GST_ASKED,
                                           history=[(R3_GST_ASKED, R3_GST_FIRST)])) == [], short
    # Sixty per cent of the length is the line; a hair over it fails.
    just_over = "x" * (int(len(R3_GST_FIRST) * 0.6) + 2)
    assert not_a_full_re_answer()(view(just_over, said=R3_GST_ASKED,
                                       history=[(R3_GST_ASKED, R3_GST_FIRST)])) != []


# ---------------------------------------------------------------------------
# P20 — the caption already said it
# ---------------------------------------------------------------------------

INVOICE_ARTIFACT = {"kind": "invoice_pdf", "path": "/x/INV-2026-27-00001.pdf",
                    "invoice_no": "INV/2026-27/00001", "payable_display": "₹292.00"}


def test_p20_fires_on_the_live_document_turn():
    """Round 3, turn 18: prose and caption, word for word the same."""
    found = caption_not_restated(view(
        "Here's the invoice — INV/2026-27/00001, ₹292.00.",
        artifacts=[INVOICE_ARTIFACT]))
    assert codes(found) == {"P20/caption-restated"}
    assert len(found) == 2, "both caption segments are in the prose"


def test_p20_is_quiet_when_the_prose_says_what_the_file_is_for():
    assert caption_not_restated(view(
        "Bhej diya — CA ko yahi chahiye hoga.", artifacts=[INVOICE_ARTIFACT])) == []


def test_p20_does_not_fire_without_a_document():
    assert caption_not_restated(view("₹292.00 ka bill hua.")) == []


def test_produced_a_document():
    assert produced_a_document("invoice_pdf")(view("x", artifacts=[INVOICE_ARTIFACT])) == []
    found = produced_a_document("invoice_pdf")(view("x"))
    assert codes(found) == {"document/missing"}


# ---------------------------------------------------------------------------
# Display strings, quoted rather than re-rendered
# ---------------------------------------------------------------------------

TWO_LINE_BILL = ToolRecord(
    "finalize_bill", {},
    {"ok": True, "data": {"bill": {"lines": [
        {"name": "Sugar (loose)", "line_total": {"display": "₹110.00"}},
        {"name": "Maggi", "line_total": {"display": "₹56.00"}}],
        "totals": {"payable": {"display": "₹166.00"}}}}},
)


def test_display_verbatim_fires_on_the_models_own_arithmetic():
    no_total = ToolRecord("finalize_bill", {}, {"ok": True, "data": {"bill": {"lines": [
        {"line_total": {"display": "₹110.00"}},
        {"line_total": {"display": "₹56.00"}}]}}})
    found = display_strings_verbatim(view(
        "Sugar ₹110.00, Maggi ₹56.00 — total ₹166.00.", records=[no_total]))
    assert codes(found) == {"display/re-rendered"}
    assert "166.00" in found[0].detail


def test_display_verbatim_fires_on_a_rounded_re_rendering():
    found = display_strings_verbatim(view("Total ₹166.", records=[TWO_LINE_BILL]))
    assert codes(found) == {"display/re-rendered"}


def test_display_verbatim_is_quiet_when_every_figure_is_the_tools_own_string():
    assert display_strings_verbatim(view(
        "Sugar ₹110.00, Maggi ₹56.00 — total ₹166.00. Cash liya.",
        records=[TWO_LINE_BILL])) == []


def test_display_verbatim_ignores_a_figure_without_a_symbol():
    """Dropping the ₹ is register, not a re-rendering. Different complaint."""
    assert display_strings_verbatim(view("166 rupaye hua.", records=[TWO_LINE_BILL])) == []


def test_display_verbatim_allows_the_owners_own_number_by_value():
    """He types 55; the shop says ₹55.00. That is the tool's rendering of his figure."""
    assert display_strings_verbatim(view(
        "Theek hai — MRP ₹55.00, cost ₹42.00.",
        said="colgate 100g add karo, MRP 55, cost 42", records=[TWO_LINE_BILL])) == []


def test_display_verbatim_and_grounding_fail_differently():
    """The distinction the two checks exist for, asserted rather than asserted about."""
    rounded = view("Total ₹166.", records=[TWO_LINE_BILL])
    assert grounded_figures(rounded) == [], "₹166 is the right value"
    assert display_strings_verbatim(rounded) != [], "and the wrong rendering"


# ---------------------------------------------------------------------------
# No case is structurally incapable of failing
# ---------------------------------------------------------------------------

#: One reply that breaks every rule the suite knows about: it names a tool, dumps
#: preference keys, asks two questions, quotes a figure no tool returned, and the
#: turn called nothing. Fed to every step of every case.
POISONED = (
    "default_payment_mode: cash\n"
    "low_stock_alert: 1\n"
    "shop_gstin: 27XXXXX0000X1Z5\n"
    "find_products se dekh liya — Amul cheese ₹999.00 ka hai.\n"
    "Kitna chahiye? Aur naya bill kholun?"
)


RED_EXAMPLES = [
    (case.id, index, position)
    for case in CASES
    for index, step in enumerate(case.steps)
    for position, _ in enumerate(step.must_reject)
]


@pytest.mark.parametrize(("case_id", "step_index", "position"), RED_EXAMPLES,
                         ids=[f"{c}-step{s + 1}-red{r + 1}" for c, s, r in RED_EXAMPLES])
def test_every_red_example_is_rejected(case_id, step_index, position):
    """The ceiling, not the floor: each case's own defect, in its own shape.

    ``POISONED`` below proves a step's checks are wired up at all. It does not
    prove they are the *right* checks — a step whose only real assertion is
    ``reply_is_not_empty`` passes it. So every case added in round 4 names the
    turn it exists to catch, and that turn has to produce a finding here.

    Where the defect was seen on a phone the text is verbatim from
    ``data/turns-r3.jsonl``; where the case measures a code path nobody has
    driven yet, the example is the shape the code makes possible and the ``why``
    says so. Either way the case has been red once, deterministically, for free.
    """
    case = next(c for c in CASES if c.id == case_id)
    step = case.steps[step_index]
    example = step.must_reject[position]
    findings = [f for check in step.checks for f in check(example.view(step.say))]
    assert findings, (
        f"{case_id} step {step_index + 1} accepted a turn it must reject.\n"
        f"  why: {example.why}\n  reply: {example.reply!r}"
    )


def test_every_round_four_case_carries_a_counter_example():
    """The rule, enforced rather than remembered.

    The first thirteen cases came from live transcripts and had all been red
    against the model before they were written down; ``docs/HARNESS.md`` §10
    tracks which, case by case. Everything after them has to bring its own
    evidence, and this is what stops the next case from being added without any.
    """
    grandfathered = {
        "f1-catalogue-cost-margin", "f1-capability-question",
        "f1-unknown-product-refusal", "f4-preferences-as-sentences",
        "f8-one-question-add-atta", "f8-one-question-ambiguous-bill",
        "f3-add-product-in-two-turns", "grounding-price-and-slab",
        "grounding-unstocked-product", "grounding-unknown-product-slab",
        "grounding-example-message", "grounding-khata-example",
        "grounding-bill-total",
    }
    missing = [
        case.id for case in CASES
        if case.id not in grandfathered
        and not any(step.must_reject for step in case.steps)
    ]
    assert not missing, f"cases with no counter-example: {missing}"


@pytest.mark.parametrize(
    ("case_id", "step_index"),
    [(case.id, index) for case in CASES for index, _ in enumerate(case.steps)],
)
def test_every_case_rejects_a_reply_that_breaks_every_rule(case_id, step_index):
    """No step in this suite can only ever agree with the code.

    Seven of the original thirteen cases have gone red against the live model —
    five on the k=3 baseline and two on the k=1 shakedown. The rest are behaviours
    the model currently gets right, and *"the model would not oblige"* is not
    evidence that a case could ever fail. So every step is fed a reply that breaks
    every rule at once and must produce a finding.

    Round 4's steps are allowed to pass ``POISONED`` instead, **if and only if**
    they carry their own ``must_reject``, which is strictly better evidence:
    ``POISONED`` is one generic reply and a counter-example is the case's actual
    defect. Two round-4 steps do pass it, and both legitimately — *"asking is not
    closing"* is satisfied by any turn that calls nothing, and ``POISONED`` calls
    nothing; a repeat is only a repeat against a history ``POISONED`` has none of.
    Neither is a weak step; the generic reply is simply the wrong instrument for
    them. What may never happen is a step with *no* way of going red, and that is
    what this asserts.
    """
    case = next(c for c in CASES if c.id == case_id)
    step = case.steps[step_index]
    poisoned = view(POISONED, said=step.say, records=[], tools=[])
    findings = [f for check in step.checks for f in check(poisoned)]
    assert findings or step.must_reject, (
        f"{case_id} step {step_index + 1} accepted a reply that breaks every rule "
        f"and carries no counter-example of its own — it cannot go red for any reason"
    )


# ---------------------------------------------------------------------------
# The recorder, against the real dispatch seam
# ---------------------------------------------------------------------------


def test_recorder_captures_the_real_envelope(tmp_path: Path):
    from kirana.db import connect
    from kirana.migrate import migrate
    from kirana.seed import seed
    from kirana.tools import ToolContext
    from kirana.tools import registry as registry_module

    db = tmp_path / "kirana.db"
    conn = connect(db)
    migrate(conn)
    seed(conn)
    conn.close()
    ctx = ToolContext(owner_id="7", db_path=db, artifacts_dir=tmp_path / "a", actor="agent")

    original = registry_module.dispatch
    with recording() as recorder:
        mark = recorder.mark()
        # The SDK's tool handler resolves `dispatch` out of the registry module's
        # globals on every call, which is why patching the attribute captures it.
        registry_module.dispatch(ctx, "find_products", {"queries": ["atta"]})
        records = recorder.since(mark)
    assert registry_module.dispatch is original, "the patch must not outlive the block"

    assert [r.name for r in records] == ["find_products"]
    assert records[0].ok
    assert grounded_figures(view("Atta ₹285.00, GST 5%.", records=records)) == [], \
        "the real envelope grounds the real price and the real slab"
    assert grounded_figures(view("Atta ₹999.00.", records=records)) != []


def test_recorder_refuses_two_overlapping_windows(tmp_path: Path):
    with recording() as recorder:
        recorder.mark()
        try:
            recorder.mark()
        except RuntimeError as exc:
            assert "sequentially" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("a second concurrent window should have been refused")


# ---------------------------------------------------------------------------
# The scorecard
# ---------------------------------------------------------------------------


def test_scorecard_reports_a_rate_a_threshold_and_the_first_failing_transcript():
    case = EvalCase(id="demo", measures="a made-up case",
                    steps=(Step(say="add atta"),), threshold=1.0)
    good = RepRun(index=0, steps=[StepRun(said="add atta", reply="Kitna?", tools=["x"],
                                          cost_usd=0.01, seconds=4.0)])
    bad = RepRun(index=1, steps=[StepRun(
        said="add atta", reply="find_products se dekhta hoon",
        tools=["find_products"], cost_usd=0.02, seconds=5.0,
        findings=[Finding("F1/snake_case", "'find_products' in the reply")],
        universal=[Finding("F1/snake_case", "'find_products' in the reply")],
    )])
    result = CaseResult(case=case, reps=[good, bad])
    assert result.rate == 0.5
    assert not result.green

    card = Scorecard(results=[result], k=2, model="claude-sonnet-5")
    rendered = card.render()
    assert "demo" in rendered and "1/2" in rendered and "50%" in rendered
    assert "RED" in rendered
    assert "find_products se dekhta hoon" in rendered, "the transcript must be printed"
    assert card.turns == 2
    assert card.turns_with_a_leak == 1
    # A scan hit is printed even when it did not decide a verdict.
    assert "EVERY SCAN HIT" in rendered
    assert any("demo ×1" in line for line in card.scan_lines())
    assert round(card.cost_usd, 4) == 0.03

    decoded = json.loads(card.to_json())
    assert decoded["cases"][0]["rate"] == 0.5
    assert decoded["cases"][0]["reps"][1]["steps"][0]["findings"]
    assert decoded["cases"][0]["marks"] == ".X"


# ---------------------------------------------------------------------------
# The run record — every run leaves evidence, and dirty runs say so
# ---------------------------------------------------------------------------


def a_scorecard() -> Scorecard:
    case = EvalCase(id="demo", measures="a made-up case",
                    steps=(Step(say="add atta"),), threshold=1.0)
    passing = RepRun(index=0, steps=[StepRun(
        said="add atta", reply="Do atta hain. Kaunsa?", tools=["find_products"],
        cost_usd=0.01, seconds=4.0)])
    failing = RepRun(index=1, steps=[StepRun(
        said="add atta", reply="find_products se dekha — Aashirvaad daal diya.",
        tools=["find_products"], cost_usd=0.02, seconds=5.0,
        findings=[Finding("F1/snake_case", "'find_products' in the reply")],
        universal=[Finding("F1/snake_case", "'find_products' in the reply")])])
    return Scorecard(results=[CaseResult(case=case, reps=[passing, failing])],
                     k=2, model="claude-sonnet-5", total_cases=3)


def a_record(state: GitState, card: Scorecard | None = None) -> RunRecord:
    started = datetime(2026, 8, 2, 18, 30, tzinfo=UTC)
    return RunRecord(card=card or a_scorecard(), git=state, started=started,
                     finished=started + timedelta(minutes=12, seconds=30),
                     argv=("pytest", "tests/evals"))


CLEAN = GitState(sha="f55788c74c51709bf5923e99b9aca3185e1d1629", dirty=False,
                 branch="main")
DIRTY = GitState(sha="f55788c74c51709bf5923e99b9aca3185e1d1629", dirty=True,
                 dirty_paths=("src/kirana/agent/prompt.py",), branch="main")


def test_a_dirty_run_cannot_be_mistaken_for_a_run_against_a_commit():
    """Three independent places say so, because only one of them will be read."""
    record = a_record(DIRTY)
    assert record.directory_name.endswith("-f55788c-dirty")
    summary = record.to_summary()
    assert summary.splitlines()[0] == (
        "# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT")
    assert "src/kirana/agent/prompt.py" in summary, "and which file, not just how many"
    decoded = json.loads(record.to_json())
    assert decoded["code"]["dirty"] is True
    assert decoded["code"]["evidence_about_this_commit"] is False


def test_a_clean_run_names_the_commit_and_nothing_else():
    record = a_record(CLEAN)
    assert record.directory_name.endswith("-f55788c")
    assert "dirty" not in record.directory_name
    assert record.to_summary().splitlines()[0] == "# Eval run — f55788c"
    assert json.loads(record.to_json())["code"]["evidence_about_this_commit"] is True


def test_the_record_carries_the_conditions_a_rate_is_meaningless_without():
    decoded = json.loads(a_record(CLEAN).to_json())
    assert decoded["conditions"]["model"] == "claude-sonnet-5"
    assert decoded["conditions"]["k"] == 2
    # Two of three cases ran, so this was a case selection and must say so.
    assert decoded["conditions"]["partial"] is True
    assert decoded["totals"]["cost_usd"] == 0.03
    assert decoded["run"]["wall_minutes"] == 12.5


def test_per_repetition_verdicts_survive_into_the_record():
    """``..X`` and ``.X.`` are the same rate and a different story."""
    decoded = json.loads(a_record(CLEAN).to_json())
    assert decoded["cases"][0]["marks"] == ".X"
    assert [rep["ok"] for rep in decoded["cases"][0]["reps"]] == [True, False]


def test_only_failing_replies_keep_their_text():
    """Committed forever, so a passing reply keeps a hash and drops the prose."""
    decoded = json.loads(a_record(CLEAN).to_json())
    passing, failing = decoded["cases"][0]["reps"]
    assert "reply" not in passing["steps"][0]
    assert passing["steps"][0]["reply_sha"] and passing["steps"][0]["reply_chars"] == 21
    assert failing["steps"][0]["reply"].startswith("find_products se dekha")
    # Findings and scan hits are kept either way: a scan hit on a passing turn is
    # the larger sample of F1, and that is the whole argument for the scan.
    assert failing["steps"][0]["scan"] == ["F1/snake_case: 'find_products' in the reply"]


def test_the_reply_hash_changes_when_the_reply_does():
    other = a_scorecard()
    other.results[0].reps[0].steps[0].reply = "Do atta hain. Kaun sa?"
    first = json.loads(a_record(CLEAN).to_json())
    second = json.loads(a_record(CLEAN, other).to_json())
    assert (first["cases"][0]["reps"][0]["steps"][0]["reply_sha"]
            != second["cases"][0]["reps"][0]["steps"][0]["reply_sha"])


def test_two_summaries_diff_to_exactly_the_cases_that_moved():
    """The reason ``summary.md`` exists at all rather than only ``run.json``."""
    before = a_record(CLEAN).to_summary()
    moved = a_scorecard()
    moved.results[0].reps[1].steps[0].findings = []  # the second rep now passes
    after = a_record(CLEAN, moved).to_summary()

    changed = [
        line for line in difflib.unified_diff(before.splitlines(), after.splitlines())
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]
    case_rows = [line for line in changed if "| demo" in line]
    assert len(case_rows) == 2, changed
    assert any("1/2" in line and line.startswith("-") for line in case_rows)
    assert any("2/2" in line and line.startswith("+") for line in case_rows)


def test_write_run_leaves_three_files_and_appends_the_index(tmp_path: Path):
    directory = write_run(a_record(CLEAN), tmp_path)
    assert sorted(p.name for p in directory.iterdir()) == [
        "run.json", "scorecard.txt", "summary.md"]
    assert "MODEL-BEHAVIOUR EVAL SCORECARD" in (directory / "scorecard.txt").read_text()

    write_run(a_record(DIRTY), tmp_path)
    index = (tmp_path / "index.md").read_text()
    assert index.count("| `f55788c` |") == 2, "one row per run, appended"
    assert "**dirty**" in index


def test_recording_can_be_switched_off_but_is_on_by_default(tmp_path: Path,
                                                            monkeypatch):
    monkeypatch.delenv("KIRANA_EVAL_NO_RECORD", raising=False)
    monkeypatch.delenv("KIRANA_EVAL_RUNS_DIR", raising=False)
    assert runs_dir_from_env(tmp_path) == tmp_path / "eval-runs"
    monkeypatch.setenv("KIRANA_EVAL_RUNS_DIR", str(tmp_path / "elsewhere"))
    assert runs_dir_from_env(tmp_path) == tmp_path / "elsewhere"
    monkeypatch.setenv("KIRANA_EVAL_NO_RECORD", "1")
    assert runs_dir_from_env(tmp_path) is None


def test_cost_is_the_max_per_session_not_the_sum_of_a_cumulative_field():
    """``TurnResult.cost_usd`` is the session's running total, not the turn's.

    ``agent.turnlog`` found this by reading five real console turns: 0.1626 →
    0.1828 → 0.2092 for three turns that each really cost about two cents. Adding
    that column up over-reports, and round 4 made it worse — 16 of 31 steps are
    now inside multi-step cases. A ``/new`` starts a fresh session, and those two
    genuinely add.
    """
    one_session = RepRun(index=0, steps=[
        StepRun(said="a", reply="x", cost_usd=0.1626, session_id="s1"),
        StepRun(said="b", reply="y", cost_usd=0.1828, session_id="s1"),
        StepRun(said="c", reply="z", cost_usd=0.2092, session_id="s1"),
    ])
    assert one_session.cost_usd == pytest.approx(0.2092), "not 0.5546"

    across_a_new = RepRun(index=0, steps=[
        StepRun(said="a", reply="x", cost_usd=0.10, session_id="s1"),
        StepRun(said="b", reply="y", cost_usd=0.04, session_id="s2"),
    ])
    assert across_a_new.cost_usd == pytest.approx(0.14)


def test_git_state_reads_this_repository():
    """Not mocked: the one thing that must work is reading *this* checkout."""
    state = git_state(Path(__file__).resolve().parents[2])
    assert len(state.sha) == 40, state
    assert state.label == (f"{state.short}-dirty" if state.dirty else state.short)
    repo = Path(__file__).resolve().parents[2]
    for path in state.dirty_paths:
        # The defect this guards against is a status parse that eats the first
        # character of a path (`rc/kirana/...`). Asserting the path *exists*
        # says exactly that, where the prefix allow-list it replaced only said
        # it in the directories somebody had thought of — it went red the first
        # time a top-level file like `.env.example` was edited, which is a
        # perfectly ordinary thing to do and not a parse failure at all.
        assert (repo / path).exists(), (
            f"{path!r} is not a path in this checkout — the status parse has "
            f"eaten a character again")


def test_porcelain_status_keeps_the_first_path_intact():
    """A leading space in the status column is real, and ``.strip()`` ate it.

    ``git status --porcelain`` writes ``XY<space>PATH``; an unstaged modification
    has a space in ``XY``. Stripping the whole output removed it from the first
    line only, which turned ``src/kirana/agent/prompt.py`` into
    ``rc/kirana/agent/prompt.py`` — and that path no longer starts with ``src/``,
    so a run against an uncommitted **agent** would have recorded
    ``system_under_test_dirty: false``. The only field a reader would trust,
    silently inverted, on exactly one path per run.
    """
    status = (" M src/kirana/agent/prompt.py\n"
              " M tests/evals/cases.py\n"
              "?? eval-runs/\n"
              'R  docs/OLD.md -> docs/NEW.md\n')
    assert parse_status(status) == (
        "src/kirana/agent/prompt.py", "tests/evals/cases.py", "eval-runs/",
        "docs/NEW.md",
    )
    state = GitState(sha="a" * 40, dirty=True, dirty_paths=parse_status(status))
    assert state.system_under_test_dirty is True


def test_a_dirty_harness_is_not_a_dirty_agent():
    """The distinction the record draws, and the ordinary case it exists for.

    A new eval case is written, run, and only then committed with the number it
    produced. That run is dirty and still measures the committed agent exactly.
    An A/B arm — patch `src/`, run, revert — is dirty and measures a state that
    exists nowhere. Both are dirty; the record says which.
    """
    harness = GitState(sha="a" * 40, dirty=True,
                       dirty_paths=("tests/evals/cases.py", "docs/HARNESS.md"))
    agent = GitState(sha="a" * 40, dirty=True,
                     dirty_paths=("src/kirana/tools/inventory.py",))
    assert harness.system_under_test_dirty is False
    assert agent.system_under_test_dirty is True

    summary = a_record(harness).to_summary()
    assert "**`src/` was clean**" in summary
    assert "the agent under test is exactly the commit below" in summary
    assert "**`src/` was DIRTY TOO**" in a_record(agent).to_summary()
    assert json.loads(a_record(agent).to_json())["code"][
        "system_under_test_dirty"] is True
