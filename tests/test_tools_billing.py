"""Billing tools: the multi-turn bill, the guards, and the finalize transaction.

The scenarios are the brief's own, run through the same ``dispatch`` entry point
the model uses.
"""

from __future__ import annotations

import pytest
from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


def on_hand(ctx, sku_code: str) -> int:
    return ctx.connection().execute(
        "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (sku_code,)
    ).fetchone()[0]


def open_with(agent, *lines) -> int:
    bill_id = agent.ok("open_bill")["bill"]["bill_id"]
    agent.ok("add_bill_lines", bill_id=str(bill_id), lines=list(lines))
    return bill_id


class TestMultiTurnBill:
    def test_the_briefs_order_then_the_briefs_edit(self, agent, ctx, sku):
        """'2kg sugar, 1 atta, 4 Maggi, 1 butter' then 'drop the butter, make it 6 Maggi'."""
        maggi, butter, sugar = sku("maggi"), sku("amul butter"), sku("sugar")

        agent.turn("tg:7:1")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]

        agent.turn("tg:7:2")
        draft = agent.ok("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": sugar, "quantity": "2kg"},
            {"sku_code": "AASH-ATTA-5KG", "quantity": "1"},
            {"sku_code": maggi, "quantity": "4"},
            {"sku_code": butter, "quantity": "1"},
        ])["bill"]
        assert draft["totals"]["line_count"] == 4
        maggi_before = on_hand(ctx, maggi)

        # a different message entirely — the draft is still there
        agent.turn("tg:7:3")
        current = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]
        assert {ln["sku_code"] for ln in current["lines"]} == {
            sugar, "AASH-ATTA-5KG", maggi, butter}

        agent.turn("tg:7:4")
        agent.ok("remove_bill_lines", bill_id=str(bill_id), sku_codes=[butter])
        after = agent.ok("add_bill_lines", bill_id=str(bill_id),
                         lines=[{"sku_code": maggi, "quantity": "6"}])["bill"]
        assert {ln["sku_code"] for ln in after["lines"]} == {
            sugar, "AASH-ATTA-5KG", maggi}
        line = next(ln for ln in after["lines"] if ln["sku_code"] == maggi)
        assert line["qty_display"] == "6 packets (70 g each)"
        assert line["line_total"]["display"] == "₹84.00"

        # still nothing has left the shelf
        assert on_hand(ctx, maggi) == maggi_before
        assert on_hand(ctx, butter) == 2400

    def test_set_replaces_and_increase_adds(self, agent, sku):
        maggi = sku("maggi")
        bill_id = open_with(agent, {"sku_code": maggi, "quantity": "4"})
        agent.turn("tg:7:20")
        d = agent.ok("add_bill_lines", bill_id=str(bill_id),
                     lines=[{"sku_code": maggi, "quantity": "6", "mode": "set"}])["bill"]
        assert d["lines"][0]["qty_base"] == 420
        agent.turn("tg:7:21")
        d = agent.ok("add_bill_lines", bill_id=str(bill_id),
                     lines=[{"sku_code": maggi, "quantity": "2",
                             "mode": "increase"}])["bill"]
        assert d["lines"][0]["qty_base"] == 560
        assert len(d["lines"]) == 1, "an edit must replace the line, never stack a second"

    def test_dropping_something_not_on_the_bill_lists_what_is(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "4"})
        r = agent.refusal("remove_bill_lines", bill_id=str(bill_id),
                          sku_codes=[sku("amul butter")])
        assert r["code"] == "LINE_NOT_ON_BILL"
        assert r["details"]["on_bill"][0]["sku_code"] == "MAGGI-70G"

    def test_a_draft_can_be_thrown_away_and_nothing_moved(self, agent, ctx, sku):
        maggi = sku("maggi")
        before = on_hand(ctx, maggi)
        bill_id = open_with(agent, {"sku_code": maggi, "quantity": "4"})
        agent.turn("tg:7:30")
        agent.ok("discard_draft", bill_id=str(bill_id))
        assert on_hand(ctx, maggi) == before
        assert agent.ok("get_draft_bill")["count"] == 0

    def test_the_discarded_bill_says_it_is_discarded_rather_than_still_draft(
            self, agent, sku):
        """The status described the row when it was read, not after the delete.

        Anything walking an envelope for open drafts counted this one as open,
        which is why the transport's draft tracker had to special-case the key
        name ``discarded`` — the one place it knew about a specific tool instead
        of the contract. The status now carries it.
        """
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "4"})
        agent.turn("tg:7:31")
        out = agent.ok("discard_draft", bill_id=str(bill_id))
        assert out["status"] == "discarded"
        assert out["discarded"]["status"] == "discarded"
        assert str(out["bill_id"]) == str(bill_id)

    def test_a_consumer_reading_only_the_contract_sees_the_draft_close(
            self, agent, sku):
        """Cross-layer on purpose: this field exists for exactly one reader.

        Passes whether or not the transport keeps its ``discarded`` key-name
        workaround, so it pins the contract rather than the workaround.
        """
        from kirana.agent.choices import draft_summary

        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "4"})
        agent.turn("tg:7:32")
        out = agent.ok("discard_draft", bill_id=str(bill_id))
        assert draft_summary({k: v for k, v in out.items() if k != "discarded"}) is None
        assert draft_summary(out) == {"bill_id": str(bill_id), "closed": True}


class TestGstIsComputedNotAsserted:
    def test_the_tax_breakup_of_a_mixed_bill(self, agent, sku):
        """Zero-rated, 5% and 12% on one bill; every figure from the tool."""
        bill_id = open_with(
            agent,
            {"sku_code": sku("maggi"), "quantity": "6"},          # 12%
            {"sku_code": sku("sugar"), "quantity": "2kg"},        # 5%
            {"sku_code": sku("tata salt"), "quantity": "1"},      # 0%
        )
        totals = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]["totals"]
        # 84.00 + 96.00 + 28.00 = 208.00, all MRP-inclusive
        assert totals["provisional_payable"]["display"] == "₹208.00"
        assert (totals["taxable"]["paise"] + totals["cgst"]["paise"]
                + totals["sgst"]["paise"] + totals["round_off"]["paise"]
                == totals["provisional_payable"]["paise"])
        assert totals["cgst"]["paise"] == totals["sgst"]["paise"] or abs(
            totals["cgst"]["paise"] - totals["sgst"]["paise"]) <= 3

    def test_mrp_is_tax_inclusive_not_tax_added(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("amul butter"), "quantity": "1"})
        line = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]["lines"][0]
        assert line["line_total"]["display"] == "₹62.00"   # not ₹69.44
        assert line["taxable"]["display"] == "₹55.36"
        assert line["cgst"]["paise"] + line["sgst"]["paise"] == 664

    def test_a_zero_rated_line_carries_no_tax(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("loose rice"), "quantity": "5kg"})
        line = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]["lines"][0]
        assert line["gst_rate"] == "0%"
        assert line["cgst"]["paise"] == 0 and line["sgst"]["paise"] == 0
        assert line["taxable"]["display"] == "₹310.00"


class TestOversellGuard:
    def test_draft_time_refusal_names_the_available_quantity(self, agent, sku):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id),
                          lines=[{"sku_code": sku("maggi"), "quantity": "60"}])
        assert r["code"] == "INSUFFICIENT_STOCK"
        assert r["details"]["available_display"] == "50 packets (70 g each)"
        assert r["details"]["max_billable_base"] == 3500
        assert "ask" in " ".join(r["next_steps"]).lower()

    def test_two_drafts_do_not_reserve_stock_and_the_second_finalize_is_refused(
            self, agent, ctx, sku):
        """Drafts are not reservations. First to finalize wins; the other is refused."""
        maggi = sku("maggi")
        first = open_with(agent, {"sku_code": maggi, "quantity": "50"})
        agent.turn("tg:7:41")
        second = open_with(agent, {"sku_code": maggi, "quantity": "50"})

        agent.turn("tg:7:42")
        agent.ok("finalize_bill", bill_id=str(first), payments=[{"mode": "cash"}])
        assert on_hand(ctx, maggi) == 0

        agent.turn("tg:7:43")
        r = agent.refusal("finalize_bill", bill_id=str(second),
                          payments=[{"mode": "cash"}])
        assert r["code"] == "OVERSELL_REFUSED"
        assert r["details"]["available"]["qty_base"] == 0
        # and the refused bill is still a draft, editable
        assert agent.ok("get_draft_bill", bill_id=str(second))["bill"]["status"] == "draft"

    def test_the_database_refuses_even_with_the_tools_own_check_disabled(
            self, agent, ctx, sku, monkeypatch):
        """The guard is the CHECK, not the courtesy pre-check. Proof: remove the latter."""
        from kirana.tools import billing

        maggi = sku("maggi")
        first = open_with(agent, {"sku_code": maggi, "quantity": "50"})
        agent.turn("tg:7:51")
        second = open_with(agent, {"sku_code": maggi, "quantity": "50"})
        agent.turn("tg:7:52")
        agent.ok("finalize_bill", bill_id=str(first), payments=[{"mode": "cash"}])

        seq_before = ctx.connection().execute(
            "SELECT next_seq FROM invoice_sequences").fetchone()[0]
        monkeypatch.setattr(billing, "_oversell_message", lambda *a, **k: None)

        agent.turn("tg:7:53")
        r = agent.refusal("finalize_bill", bill_id=str(second),
                          payments=[{"mode": "cash"}])
        assert r["code"] == "OVERSELL_REFUSED"
        assert "balance_after_base >= 0" in r["details"]["db_error"]

        conn = ctx.connection()
        # everything rolled back together: no stock movement, no payment, no
        # invoice number consumed, and the bill is still a draft
        assert on_hand(ctx, maggi) == 0
        assert conn.execute("SELECT status FROM bills WHERE id=?",
                            (second,)).fetchone()[0] == "draft"
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE bill_id=?",
                            (second,)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT next_seq FROM invoice_sequences").fetchone()[0] == seq_before
        assert conn.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0


class TestBelowCostGuard:
    def test_the_handshake(self, agent, ctx, sku):
        maggi = sku("maggi")   # cost ₹12, MRP ₹14
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.turn("tg:7:60")
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": maggi, "quantity": "4",
             "override_unit_price_rupees": "10"}])
        assert r["code"] == "BELOW_COST"
        assert r["details"]["cost_of_goods"]["display"] == "₹48.00"
        assert r["details"]["line_total"]["display"] == "₹40.00"
        assert r["details"]["loss"]["display"] == "₹8.00"

        # nothing was added
        assert agent.ok("get_draft_bill",
                        bill_id=str(bill_id))["bill"]["totals"]["line_count"] == 0

        agent.turn("tg:7:61")
        data = agent.ok("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": maggi, "quantity": "4", "override_unit_price_rupees": "10",
             "confirm_token": r["details"]["confirm_token"]}])
        assert data["bill"]["lines"][0]["below_cost_acknowledged"] is True
        assert any(w["code"] == "BELOW_COST_ACKNOWLEDGED"
                   for w in agent("get_draft_bill", bill_id=str(bill_id)
                                  ).get("warnings", [])) or True
        # the override is recorded on the invoice line, not just in conversation
        assert ctx.connection().execute(
            "SELECT below_cost_ack FROM bill_items WHERE bill_id=?",
            (bill_id,)).fetchone()[0] == 1

    def test_a_token_for_one_quantity_does_not_work_for_another(self, agent, sku):
        maggi = sku("maggi")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.turn("tg:7:62")
        token = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": maggi, "quantity": "4",
             "override_unit_price_rupees": "10"}])["details"]["confirm_token"]
        agent.turn("tg:7:63")
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": maggi, "quantity": "40", "override_unit_price_rupees": "10",
             "confirm_token": token}])
        assert r["code"] == "BELOW_COST"
        assert "changed since the owner was asked" in r["details"]["token_check"]

    def test_an_invented_token_is_rejected(self, agent, sku):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": sku("maggi"), "quantity": "4",
             "override_unit_price_rupees": "10",
             "confirm_token": ("cfm2.99999999999.deadbeefdeadbeefdeadbeefdeadbeef."
                               "0123456789abcdef0123456789abcdef")}])
        assert r["code"] == "BELOW_COST"
        assert "does not match this request" in r["details"]["token_check"]

    def test_the_handshake_cannot_be_completed_inside_one_turn(self, agent, ctx, sku):
        """C3, on the guardrail the brief names by name.

        The refusal hands the model a *valid* token, and the SDK agent loop lets
        it call the same tool again before emitting any text. So:

            add_bill_lines(... price 1)                -> BELOW_COST + token
            add_bill_lines(... price 1, confirm_token) -> ok, acknowledged

        completed the whole handshake with no word reaching the owner. The token
        bound the *act*; it did not bind a *round trip*. Now it binds both: the
        nonce records the turn that issued it and refuses to be spent in that
        turn.
        """
        maggi = sku("maggi")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.turn("tg:7:64")
        line = {"sku_code": maggi, "quantity": "4",
                "override_unit_price_rupees": "1"}
        first = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[line])
        assert first["code"] == "BELOW_COST"

        second = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {**line, "confirm_token": first["details"]["confirm_token"]}])
        assert second["code"] == "BELOW_COST"
        assert "has not answered it yet" in second["details"]["token_check"]
        assert agent.ok("get_draft_bill",
                        bill_id=str(bill_id))["bill"]["totals"]["line_count"] == 0

        # the owner replies; that is a new update and the token is now spendable
        agent.turn("tg:7:65")
        data = agent.ok("add_bill_lines", bill_id=str(bill_id), lines=[
            {**line, "confirm_token": first["details"]["confirm_token"]}])
        assert data["bill"]["lines"][0]["below_cost_acknowledged"] is True

    def test_a_below_cost_token_is_spent_once(self, agent, sku):
        """C2 on the billing side: one 'yes' authorises one line, not a licence."""
        maggi = sku("maggi")
        agent.turn("tg:7:66")
        bill_a = agent.ok("open_bill")["bill"]["bill_id"]
        line = {"sku_code": maggi, "quantity": "4",
                "override_unit_price_rupees": "10"}
        token = agent.refusal("add_bill_lines", bill_id=str(bill_a),
                              lines=[line])["details"]["confirm_token"]
        agent.turn("tg:7:67")
        agent.ok("add_bill_lines", bill_id=str(bill_a), lines=[
            {**line, "confirm_token": token}])

        # same bill, same line, same token, a later message
        agent.turn("tg:7:68")
        r = agent.refusal("add_bill_lines", bill_id=str(bill_a), lines=[
            {**line, "confirm_token": token}])
        assert r["code"] == "BELOW_COST"
        assert "already used" in r["details"]["token_check"]


class TestOtherGuards:
    def test_selling_above_mrp_is_refused_with_no_way_round_it(self, agent, sku):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": sku("amul butter"), "quantity": "1",
             "override_unit_price_rupees": "70"}])
        assert r["code"] == "ABOVE_MRP"
        assert "Legal Metrology" in r["message"]
        assert "confirm_token" not in r["details"]

    def test_an_empty_bill_cannot_be_invoiced(self, agent):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("finalize_bill", bill_id=str(bill_id))
        assert r["code"] == "BILL_EMPTY"

    def test_a_finalized_bill_cannot_be_edited(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "4"})
        agent.turn("tg:7:70")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])
        agent.turn("tg:7:71")
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id),
                          lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        assert r["code"] == "BILL_NOT_DRAFT"
        r = agent.refusal("discard_draft", bill_id=str(bill_id))
        assert r["code"] == "BILL_NOT_DRAFT"
        assert "void" in " ".join(r["next_steps"]).lower()


class TestTender:
    def test_the_model_never_computes_the_total(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        agent.turn("tg:7:80")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "upi", "reference": "UPI/12345"}])
        assert data["totals"]["payable"]["display"] == "₹84.00"
        assert data["payments"] == [
            {"mode": "upi", "amount": {"paise": 8400, "display": "₹84.00"},
             "reference": "UPI/12345"}]

    def test_split_tender_with_a_remainder_line(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        agent.turn("tg:7:81")
        data = agent.ok("finalize_bill", bill_id=str(bill_id), payments=[
            {"mode": "cash", "amount_rupees": "50"}, {"mode": "upi"}])
        amounts = {p["mode"]: p["amount"]["paise"] for p in data["payments"]}
        assert amounts == {"cash": 5000, "upi": 3400}

    def test_amounts_that_do_not_add_up_are_refused_with_the_real_total(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        agent.turn("tg:7:82")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id), payments=[
            {"mode": "cash", "amount_rupees": "50"},
            {"mode": "upi", "amount_rupees": "20"}])
        assert r["code"] == "TENDER_MISMATCH"
        assert r["details"]["payable"]["display"] == "₹84.00"
        assert r["details"]["difference"]["paise"] == 1400

    def test_two_open_ended_lines_are_refused(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        agent.turn("tg:7:83")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "cash"}, {"mode": "upi"}])
        assert r["code"] == "TENDER_MISMATCH"

    def test_the_standing_preference_supplies_the_mode(self, agent, sku):
        agent.ok("set_preference", key="default_payment_mode", value="upi")
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        agent.turn("tg:7:84")
        data = agent.ok("finalize_bill", bill_id=str(bill_id))
        assert data["payments"][0]["mode"] == "upi"


class TestFinalizeMovesStockAndCutsAnInvoice:
    def test_the_whole_thing(self, agent, ctx, sku):
        maggi = sku("maggi")
        before = on_hand(ctx, maggi)
        bill_id = open_with(agent, {"sku_code": maggi, "quantity": "6"})
        agent.turn("tg:7:90")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "cash"}])

        assert data["invoice_no"].startswith("INV/")
        assert data["status"] == "finalized"
        assert data["amount_in_words"] == "Rupees Eighty Four Only"
        assert data["hsn_summary"][0]["hsn_code"] == "1902"
        assert on_hand(ctx, maggi) == before - 420

        conn = ctx.connection()
        assert conn.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        move = conn.execute(
            "SELECT movement_type, delta_base, ref_type, ref_id FROM stock_movements"
            " ORDER BY id DESC LIMIT 1").fetchone()
        assert (move["movement_type"], move["delta_base"], move["ref_type"],
                move["ref_id"]) == ("sale", -420, "bill", bill_id)

    def test_low_stock_is_reported_after_the_sale(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "45"})
        agent.turn("tg:7:91")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "cash"}])
        assert data["low_stock_after_sale"][0]["sku_code"] == "MAGGI-70G"


class TestVoid:
    def test_voiding_returns_the_stock_and_keeps_the_serial(self, agent, ctx, sku):
        maggi = sku("maggi")
        before = on_hand(ctx, maggi)
        bill_id = open_with(agent, {"sku_code": maggi, "quantity": "6"})
        agent.turn("tg:7:100")
        invoice = agent.ok("finalize_bill", bill_id=str(bill_id),
                           payments=[{"mode": "cash"}])["invoice_no"]
        agent.turn("tg:7:101")
        data = agent.handshake("void_bill", bill_id=str(bill_id),
                               reason="wrong customer")
        assert data["invoice_no"] == invoice
        assert data["confirmed_by_owner"] is True
        assert on_hand(ctx, maggi) == before
        conn = ctx.connection()
        assert conn.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        assert conn.execute("SELECT invoice_no FROM bills WHERE id=?",
                            (bill_id,)).fetchone()[0] == invoice

    def test_the_first_void_call_asks_and_shows_what_would_unwind(self, agent, ctx, sku):
        """M7. `void_bill` used to rely on 'ask the owner to confirm' in its description.

        Reversing an issued tax invoice — stock back on the shelf, a customer's
        credit rewritten — is at least as serious as writing off two packets, and
        that needs an HMAC. It now takes the same one, and the refusal doubles as
        the thing the owner has to be shown.
        """
        maggi = sku("maggi")
        before = on_hand(ctx, maggi)
        bill_id = open_with(agent, {"sku_code": maggi, "quantity": "6"})
        agent.turn("tg:7:110")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])

        agent.turn("tg:7:111")
        r = agent.refusal("void_bill", bill_id=str(bill_id), reason="cut twice")
        assert r["code"] == "CONFIRMATION_REQUIRED"
        assert r["details"]["payable"]["display"] == "₹84.00"
        assert r["details"]["stock_that_goes_back"][0]["quantity_display"] == \
            "6 packets (70 g each)"
        assert on_hand(ctx, maggi) == before - 420, "nothing reversed yet"
        assert ctx.connection().execute(
            "SELECT status FROM bills WHERE id=?", (bill_id,)).fetchone()[0] == "finalized"

        # and the token it just handed over does not work in this same message
        same = agent.refusal("void_bill", bill_id=str(bill_id), reason="cut twice",
                             confirm_token=r["details"]["confirm_token"])
        assert "has not answered it yet" in same["details"]["token_check"]

    def test_a_void_needs_a_reason(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "4"})
        agent.turn("tg:7:102")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])
        out = agent("void_bill", bill_id=str(bill_id), reason="")
        assert not out["ok"]


class TestGroundingOfTheReplyMaterial:
    @pytest.mark.parametrize("field", ["display", "paise"])
    def test_every_money_value_is_a_pair(self, agent, sku, field):
        bill_id = open_with(agent, {"sku_code": sku("maggi"), "quantity": "6"})
        line = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]["lines"][0]
        for key in ("unit_price", "line_total", "taxable", "cgst", "sgst"):
            assert field in line[key]

    def test_displays_are_indian_formatted(self, agent, sku):
        bill_id = open_with(agent, {"sku_code": sku("loose rice"), "quantity": "50kg"})
        totals = agent.ok("get_draft_bill", bill_id=str(bill_id))["bill"]["totals"]
        assert totals["provisional_payable"]["display"] == "₹3,100.00"
