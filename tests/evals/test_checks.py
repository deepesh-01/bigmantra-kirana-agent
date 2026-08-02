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

import json
from pathlib import Path

import pytest

from evals.cases import CASES
from evals.checks import (
    Finding,
    TurnView,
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
    universal_findings,
)
from evals.recorder import ToolRecord, recording
from evals.runner import CaseResult, EvalCase, RepRun, Step, StepRun
from evals.scorecard import Scorecard
from kirana.agent.runtime import HARNESS_ERROR, NOTHING_TO_REPORT, TurnResult


def view(reply: str, *, said: str = "kya haal hai",
         records: list[ToolRecord] | None = None,
         tools: list[str] | None = None,
         error: str | None = None) -> TurnView:
    result = TurnResult(
        chat_id="c", owner_id="7", turn_key="t",
        texts=[reply] if reply else [],
        tool_calls=[f"mcp__kirana__{name}" for name in (tools or [])],
        error=error,
    )
    return TurnView(said=said, result=result, records=records or [])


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


@pytest.mark.parametrize(
    ("case_id", "step_index"),
    [(case.id, index) for case in CASES for index, _ in enumerate(case.steps)],
)
def test_every_case_rejects_a_reply_that_breaks_every_rule(case_id, step_index):
    """Seven of eleven cases have gone red against the live model; this covers the rest.

    Five went red on the k=3 baseline and two more on the k=1 shakedown. The four
    that have not — the round-trip case and three grounding cases — are behaviours
    the model currently gets right, and *"the model would not oblige"* is not
    evidence that a case could ever fail. So every step of every case is fed a
    reply that breaks every rule at once, and must produce at least one finding.
    A case whose checks cannot reject this one is a case that can only ever agree
    with the code.
    """
    case = next(c for c in CASES if c.id == case_id)
    step = case.steps[step_index]
    poisoned = view(POISONED, said=step.say, records=[], tools=[])
    findings = [f for check in step.checks for f in check(poisoned)]
    assert findings, f"{case_id} step {step_index + 1} accepted a reply that breaks every rule"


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
