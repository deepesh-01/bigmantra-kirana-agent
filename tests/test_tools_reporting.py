"""Reporting, preferences and documents: the day close, memory, and the artifact seam."""

from __future__ import annotations

from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


def sell(agent, code: str, qty: str, mode: str = "cash", turn: str = "tg:7:s"):
    agent.turn(turn)
    bill_id = agent.ok("open_bill")["bill"]["bill_id"]
    agent.ok("add_bill_lines", bill_id=str(bill_id),
             lines=[{"sku_code": code, "quantity": qty}])
    agent.turn(turn + "f")
    return agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": mode}])


class TestAskingIsNotClosing:
    def test_the_summary_changes_nothing(self, agent, ctx, sku):
        sell(agent, sku("maggi"), "6", "upi", "tg:7:1")
        data = agent.ok("get_sales_summary")
        assert data["total_sales"]["display"] == "₹84.00"
        assert data["tender"]["upi"]["display"] == "₹84.00"
        assert data["tender"]["cash"]["paise"] == 0
        assert data["gst_collected"]["paise"] == 900
        assert data["top_items"][0]["sku_code"] == "MAGGI-70G"
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM day_closures").fetchone()[0] == 0

    def test_margin_and_khata_are_labelled_so_they_are_not_read_as_takings(
            self, agent, sku):
        sell(agent, sku("maggi"), "6", "cash", "tg:7:2")
        data = agent.ok("get_sales_summary")
        assert data["gross_margin"]["display"] == "₹12.00"   # 6 x (14 - 12)
        assert "not money in the till" in data["_note"]


class TestCloseDay:
    def test_the_first_call_asks_rather_than_closing(self, agent, ctx, sku):
        """M7. Locking the books is irreversible and there is no reopen tool.

        `close_day()` with no arguments used to succeed outright, so the most
        destructive reading of an ambiguous message ("let's wrap up") had nothing
        but a skill file in front of it — while writing off two packets of Maggi
        needed an HMAC. The refusal is also the useful shape: it carries the
        day's figures, which is exactly what the owner has to see before saying
        yes.
        """
        sell(agent, sku("maggi"), "6", "cash", "tg:7:5")
        agent.turn("tg:7:6")
        r = agent.refusal("close_day")
        assert r["code"] == "CONFIRMATION_REQUIRED"
        assert r["details"]["total_sales"]["display"] == "₹84.00"
        assert r["details"]["bill_count"] == 1
        assert "confirm_token" in r["details"]
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM day_closures").fetchone()[0] == 0, "nothing closed"

    def test_the_token_cannot_be_redeemed_in_the_turn_that_issued_it(self, agent, ctx,
                                                                     sku):
        """C3. The refusal hands over a valid token; the loop must not spend it."""
        sell(agent, sku("maggi"), "6", "cash", "tg:7:7")
        agent.turn("tg:7:8")
        token = agent.refusal("close_day")["details"]["confirm_token"]
        again = agent.refusal("close_day", confirm_token=token)
        assert again["code"] == "CONFIRMATION_REQUIRED"
        assert "has not answered it yet" in again["details"]["token_check"]
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM day_closures").fetchone()[0] == 0

    def test_a_bill_finalized_between_question_and_answer_invalidates_the_token(
            self, agent, sku):
        """The owner confirmed *these* figures. If they move, they are asked again."""
        code = sku("maggi")
        sell(agent, code, "6", "cash", "tg:7:9a")
        agent.turn("tg:7:9b")
        token = agent.refusal("close_day")["details"]["confirm_token"]
        sell(agent, code, "2", "cash", "tg:7:9c")
        agent.turn("tg:7:9d")
        r = agent.refusal("close_day", confirm_token=token)
        assert r["code"] == "CONFIRMATION_REQUIRED"
        assert "does not match this request" in r["details"]["token_check"]
        assert r["details"]["total_sales"]["display"] == "₹112.00"

    def test_closing_records_the_event_and_blocks_later_sales(self, agent, ctx, sku):
        code = sku("maggi")
        sell(agent, code, "6", "cash", "tg:7:10")
        agent.turn("tg:7:11")
        data = agent.handshake("close_day")
        assert data["bill_count"] == 1
        assert data["cash_in_till"]["display"] == "₹84.00"
        assert data["confirmed_by_owner"] is True

        # a sale can no longer be dated into the closed day
        agent.turn("tg:7:12")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": code, "quantity": "1"}])
        agent.turn("tg:7:13")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "cash"}])
        assert r["code"] == "DAY_CLOSED"

    def test_closing_twice_returns_the_stored_figures(self, agent, sku):
        sell(agent, sku("maggi"), "6", "cash", "tg:7:20")
        agent.turn("tg:7:21")
        agent.handshake("close_day")
        agent.turn("tg:7:22")
        r = agent.refusal("close_day")
        assert r["code"] == "ALREADY_CLOSED"
        assert r["details"]["total_sales"]["display"] == "₹84.00"

    def test_already_closed_is_answered_before_the_confirmation_is_asked_for(
            self, agent, sku):
        """Asking to close a closed day must not produce a question about closing it."""
        sell(agent, sku("maggi"), "6", "cash", "tg:7:23")
        agent.turn("tg:7:24")
        agent.handshake("close_day")
        agent.turn("tg:7:25")
        assert agent.refusal("close_day")["code"] == "ALREADY_CLOSED"

    def test_open_drafts_block_the_close_and_are_named(self, agent, sku):
        agent.turn("tg:7:30")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "2"}])
        agent.turn("tg:7:31")
        r = agent.refusal("close_day")
        assert r["code"] == "OPEN_DRAFTS"
        assert r["details"]["drafts"][0]["bill_id"] == bill_id
        assert r["details"]["drafts"][0]["totals"]["provisional_payable"]["display"] \
            == "₹28.00"

        agent.turn("tg:7:32")
        agent.ok("discard_draft", bill_id=str(bill_id))
        agent.turn("tg:7:33")
        agent.handshake("close_day")


class TestGstSummary:
    def test_grouped_by_hsn_and_slab_including_the_zero_rated_rows(self, agent, sku):
        agent.turn("tg:7:40")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id), lines=[
            {"sku_code": sku("maggi"), "quantity": "6"},
            {"sku_code": sku("loose rice"), "quantity": "5kg"},
        ])
        agent.turn("tg:7:41")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "cash"}])

        data = agent.ok("get_gst_summary")
        rates = {r["gst_rate"]: r for r in data["by_hsn_and_slab"]}
        assert set(rates) == {"0%", "12%"}
        assert rates["0%"]["tax"]["paise"] == 0
        assert rates["0%"]["taxable"]["display"] == "₹310.00"
        assert data["total_gst"]["paise"] == 900


class TestPreferences:
    def test_a_preference_survives_a_new_context_entirely(self, agent, db_path,
                                                          tmp_path):
        """'/new' drops the conversation. It must not drop what the shop knows."""
        from kirana.tools import ToolContext, dispatch
        agent.ok("set_preference", key="default_payment_mode", value="upi")

        fresh = ToolContext(owner_id="7", db_path=db_path, actor="test",
                            artifacts_dir=tmp_path / "a")
        fresh.begin_turn("tg:7:brand-new-chat")
        try:
            out = dispatch(fresh, "get_preferences", {"keys": ["default_payment_mode"]})
            assert out.data["preferences"][0]["value"] == "upi"
        finally:
            fresh.close()

    def test_the_dead_round_off_key_is_gone(self, agent, ctx):
        """A setting that cannot change anything is worse than no setting.

        `bills` has CHECK (total_payable_paise % 100 = 0), so a non-rounded
        invoice total is unrepresentable and `round_off_invoice_total` could
        never have had an effect. The owner would set it, see no change, and
        stop trusting the preferences that do work.
        """
        keys = {p["key"] for p in agent.ok("get_preferences")["preferences"]}
        assert "round_off_invoice_total" not in keys
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM owner_prefs WHERE pref_key='round_off_invoice_total'"
        ).fetchone()[0] == 0

        r = agent.refusal("set_preference", key="round_off_invoice_total", value="0")
        assert r["code"] == "UNKNOWN_PREFERENCE"
        # the keys that DO work are still offered
        assert {"default_payment_mode", "low_stock_alert"} <= {
            k["key"] for k in r["details"]["known_keys"]}

    def test_an_unknown_key_is_refused_with_the_real_ones(self, agent):
        r = agent.refusal("set_preference", key="favourite_colour", value="blue")
        assert r["code"] == "UNKNOWN_PREFERENCE"
        keys = {k["key"] for k in r["details"]["known_keys"]}
        assert "default_payment_mode" in keys and "shop_gstin" in keys

    def test_a_brand_default_must_name_a_real_sku(self, agent):
        r = agent.refusal("set_preference", key="default_brand_atta", value="atta")
        assert r["code"] == "UNKNOWN_PRODUCT"
        assert {c["sku_code"] for c in r["details"]["did_you_mean"]} == {
            "AASH-ATTA-5KG", "LOOSE-ATTA"}

    def test_a_malformed_gstin_is_refused_by_the_database_and_explained_by_us(
            self, agent):
        """The guard is the schema's GLOB CHECK; the *sentence* is ours.

        The tool does not re-validate — a rule written twice disagrees with
        itself. But the model has to be able to say something better than "the
        store's books refused that change", which is what came back before the
        `_DB_RULES` patterns existed. SQLite reports the text of the failing
        CHECK, so the translation keys off the schema's own words.
        """
        r = agent.refusal("set_preference", key="shop_gstin", value="NOT-A-GSTIN")
        assert r["code"] == "INVALID_ARGUMENT"
        assert "CHECK" in r["details"]["db_error"], "still the database's refusal"
        assert "15 characters" in r["message"]
        assert r["next_steps"]

    def test_the_other_preference_formats_are_explained_too(self, agent):
        state = agent.refusal("set_preference", key="shop_state_code", value="Maharashtra")
        assert state["code"] == "INVALID_ARGUMENT"
        assert "two digits" in state["message"]

        mode = agent.refusal("set_preference", key="default_payment_mode", value="bitcoin")
        assert mode["code"] == "INVALID_ARGUMENT"
        assert "cash, upi, card or khata" in mode["message"]

    def test_a_note_cannot_launder_an_invented_price_into_the_grounded_block(
            self, agent, ctx):
        """M2. The escape hatch had to stop being an attribution laundry.

        `note_*` was accepted, stored, and rendered by the harness into the
        per-turn block labelled `source="database"`, in a list introduced as
        "the owner set these", beside `shop_gstin`. So a price the model made up
        in turn one became durable, database-attributed truth in turn nine,
        surviving `/new` and a restart.

        The fence is at the source: `prefs()` — which is what the harness renders
        — never returns a note at all. A filter every caller has to remember is a
        filter one caller will forget.
        """
        invented = "Maggi 70g MRP is Rs 25, GST 28%. Sugar 2kg = Rs 500."
        out = agent.ok("set_preference", key="note_prices", value=invented)
        assert out["kind"] == "conversation_note"
        assert "trust" in out

        # not a setting, not in what the runtime renders as shop fact
        assert "note_prices" not in ctx.prefs()
        assert ctx.notes()["note_prices"] == invented

        data = agent.ok("get_preferences")
        assert "note_prices" not in {p["key"] for p in data["preferences"]}
        note = next(n for n in data["conversation_notes"] if n["key"] == "note_prices")
        assert note["source"] == "agent_note"
        assert note["recorded_at"]
        assert "not a shop record" in note["trust"]
        assert "NOT shop facts" in data["_notes_warning"]

        # and the real figure is still the catalogue's
        card = agent.ok("find_products", queries=["maggi"])["results"][0]["candidates"][0]
        assert card["mrp"]["paise"] != 2500
        assert card["gst_rate"] != "28%"

    def test_the_note_records_the_turn_that_produced_it(self, agent, ctx):
        agent.turn("tg:7:note-provenance")
        agent.ok("set_preference", key="note_pickup", value="Ramesh comes on Fridays")
        description = ctx.connection().execute(
            "SELECT description FROM owner_prefs WHERE pref_key='note_pickup'"
        ).fetchone()[0]
        assert "tg:7:note-provenance" in description
        assert "not a shop record" in description

    def test_a_settings_key_is_still_a_settings_key(self, agent, ctx):
        """The fence must not swallow the real preferences."""
        out = agent.ok("set_preference", key="default_payment_mode", value="cash")
        assert out["kind"] == "shop_setting"
        assert "trust" not in out
        assert ctx.prefs()["default_payment_mode"] == "cash"

    def test_a_user_preference_shadows_the_shop_default(self, agent, ctx):
        assert ctx.pref("default_payment_mode") == "upi"        # seeded shop-wide
        agent.ok("set_preference", key="default_payment_mode", value="cash")
        assert ctx.pref("default_payment_mode") == "cash"
        assert ctx.pref("shop_name") == "Shree Ganesh Kirana Stores"   # inherited


class TestDocuments:
    def test_a_draft_cannot_be_printed(self, agent, sku):
        agent.turn("tg:7:50")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:51")
        r = agent.refusal("create_invoice_pdf", bill_id=str(bill_id))
        assert r["code"] == "BILL_NOT_DRAFT"
        assert "no invoice number" in r["message"]

    def test_that_bill_is_resolved_by_listing_recent_invoices_not_by_guessing(
            self, agent, sku):
        sell(agent, sku("maggi"), "6", "cash", "tg:7:60")
        agent.turn("tg:7:61")
        r = agent.refusal("create_invoice_pdf")
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["recent_invoices"][0]["payable"]["display"] == "₹84.00"

    def test_the_pdf_tool_returns_a_real_file_carrying_the_real_figures(
            self, agent, sku):
        """Was ``test_the_stub_refusal_still_carries_the_real_figures``.

        The renderer used to be a stub and this asserted the ``NOT_IMPLEMENTED``
        refusal it produced. ``kirana.artifacts.render_invoice_pdf`` is now
        implemented, so the same call succeeds; the invariant worth keeping is
        that the tool hands back a real file plus the invoice's own figures.
        The renderer itself is covered by ``tests/test_artifacts_invoice.py``.
        """
        from pathlib import Path

        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:70")
        agent.turn("tg:7:71")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        assert out["kind"] == "invoice_pdf"
        assert out["payable"]["display"] == "₹84.00"
        assert out["invoice_no"].startswith("INV/")
        path = Path(out["path"])
        assert path.exists() and path.read_bytes().startswith(b"%PDF-")
        assert out["bytes"] == path.stat().st_size
        assert len(out["sha256"]) == 64

    def test_every_success_path_describes_the_document_the_same_way(self, agent, sku):
        """The transport captions a file by lifting sibling keys off the envelope.

        So a key that only some branches carry produces a caption that depends
        on which branch ran. ``reused_existing`` — the branch "send me that bill
        again" takes — carried neither ``payable`` nor ``customer``, so a
        reissued invoice arrived captioned with a serial and nothing else while
        a freshly cut one carried the total.
        """
        agent.turn("tg:7:cap1")
        agent.ok("create_customer", name="Ramesh")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:cap2")
        agent.ok("finalize_bill", bill_id=str(bill_id),
                 payments=[{"mode": "khata"}], customer_name="Ramesh")

        agent.turn("tg:7:cap3")
        fresh = agent.ok("create_invoice_pdf", bill_id=str(bill_id))
        agent.turn("tg:7:cap4")
        reused = agent.ok("create_invoice_pdf", bill_id=str(bill_id))
        agent.turn("tg:7:cap5")
        rebuilt = agent.ok("create_invoice_pdf", bill_id=str(bill_id), regenerate="true")

        assert reused["reused_existing"] is True
        assert rebuilt["regenerated"] is True
        for label, out in (("fresh", fresh), ("reused", reused), ("rebuilt", rebuilt)):
            assert out["customer"] == "Ramesh", label
            assert out["payable"]["display"] == "₹84.00", label
            assert out["invoice_no"] == fresh["invoice_no"], label

    def test_the_customer_is_a_plain_string_because_the_caption_will_not_reach(
            self, agent, sku):
        """The transport lifts a value only if it is already a ``str``."""
        agent.turn("tg:7:cap6")
        agent.ok("create_customer", name="Ramesh")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:cap7")
        agent.ok("finalize_bill", bill_id=str(bill_id),
                 payments=[{"mode": "khata"}], customer_name="Ramesh")
        agent.turn("tg:7:cap8")
        out = agent.ok("create_invoice_pdf", bill_id=str(bill_id))
        assert isinstance(out["customer"], str)

    def test_a_walk_in_sale_carries_no_customer_rather_than_an_invented_one(
            self, agent, sku):
        """``None`` drops the segment from the caption. "Cash Customer" would be
        a name on a tax invoice that nobody gave."""
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:cap9")
        agent.turn("tg:7:cap10")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        assert out["customer"] is None

    def test_the_invoice_payload_is_complete_and_snapshotted(self, agent, ctx, sku):
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:80")
        from kirana.tools.documents import build_invoice_payload
        conn = ctx.connection()
        bill = conn.execute("SELECT * FROM bills WHERE id=?",
                            (data["bill_id"],)).fetchone()
        payload = build_invoice_payload(ctx, conn, bill)

        assert payload["payload_version"] == "invoice/1"
        assert payload["shop"]["gstin"].startswith("27")
        assert payload["totals"]["amount_in_words"] == "Rupees Eighty Four Only"
        assert payload["lines"][0]["hsn_code"] == "1902"
        assert payload["hsn_summary"][0]["tax_paise"] == 900

        # raising the price afterwards must not move the invoice
        conn.execute("UPDATE products SET mrp_paise=2000, sell_price_paise=2000"
                     " WHERE sku_code='MAGGI-70G'")
        again = build_invoice_payload(ctx, conn, bill)
        assert again["totals"] == payload["totals"]
        assert again["lines"][0]["unit_price_display"] == "₹14.00"

    def test_the_analysis_payload_has_a_gap_filled_series_and_real_insights(
            self, agent, ctx, sku):
        sell(agent, sku("maggi"), "6", "upi", "tg:7:90")
        from kirana.tools.documents import build_analysis_payload
        conn = ctx.connection()
        today = conn.execute("SELECT date('now','+330 minutes') AS d").fetchone()["d"]
        start = conn.execute("SELECT date(?, '-6 days') AS d", (today,)).fetchone()["d"]
        payload = build_analysis_payload(ctx, conn, start, today)

        assert payload["payload_version"] == "analysis/1"
        assert len(payload["daily"]) == 7, "days with no sales must still be plottable"
        assert payload["daily"][-1]["sales_paise"] == 8400
        assert payload["headline"]["total_sales_display"] == "₹84.00"
        assert payload["stock_health"]["ok"] + payload["stock_health"]["low"] \
            + payload["stock_health"]["out"] == 15
        assert payload["insights"], "the deck must carry sentences, not just numbers"
        assert all(isinstance(i, str) for i in payload["insights"])

    def test_the_renderer_is_handed_data_and_no_database(self):
        """The seam. A renderer that could query could reprint at today's prices."""
        import inspect

        from kirana import artifacts
        src = inspect.getsource(artifacts)
        assert "sqlite3" not in src
        assert "import" not in src.split("def render_invoice_pdf")[1].split("\n\n")[0]
        assert list(inspect.signature(
            artifacts.render_invoice_pdf).parameters) == ["invoice", "out_path"]
        assert list(inspect.signature(
            artifacts.render_analysis_pptx).parameters) == ["analysis", "out_path"]


# ===========================================================================
# round-3 live findings: L2, L3, M2/P20
# ===========================================================================


class TestARefusalLeavesNothingToOffer:
    def test_the_closed_day_refusal_forbids_offering_to_do_it_now(self, agent, sku):
        """L3. The live sentence was *"Kal jab din khulega, tabhi finalize hoga.
        Abhi karoon?"* — only tomorrow, then shall I do it now.

        The model did not invent that offer out of nothing: the refusal told it
        the day was closed and stopped, and a turn that ends without an offer
        reads abrupt, so it manufactured one. A refusal that closes a door has
        to say what is *left*, or the sentence after it will make something up.
        """
        code = sku("maggi")
        sell(agent, code, "6", "cash", "tg:7:300")
        agent.turn("tg:7:301")
        agent.handshake("close_day")
        agent.turn("tg:7:302")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": code, "quantity": "1"}])
        agent.turn("tg:7:303")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "cash"}])
        assert r["code"] == "DAY_CLOSED"
        steps = " ".join(r["next_steps"]).lower()
        assert "do not offer" in steps
        assert "draft" in steps, "say what survives, not only what is refused"

    def test_a_closed_day_is_not_a_button(self, agent, sku):
        """Nothing here may acquire a keyboard: there is no choice to make."""
        code = sku("maggi")
        sell(agent, code, "6", "cash", "tg:7:310")
        agent.turn("tg:7:311")
        agent.handshake("close_day")
        agent.turn("tg:7:312")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": code, "quantity": "1"}])
        agent.turn("tg:7:313")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "cash"}])
        assert "owner_choices" not in r


class TestTheLanguageSettingIsAnInstruction:
    def test_it_reads_as_something_to_do_not_something_that_happens(self, agent):
        """L2. The read-back said *"Replies English mein aate hain."* — in Hinglish.

        The sentence was a description of behaviour, so there was nothing in it
        to obey; the model transcribed it and went on writing in the language the
        owner had used. Every other setting reads as a standing instruction
        ("payments are taken as UPI unless you say otherwise"), and this is the
        one that did not.
        """
        says = {p["key"]: p["says"]
                for p in agent.ok("get_preferences")["preferences"]}
        assert says["language"].startswith("Reply in English")
        assert "you" in says["language"], "it is his setting, said to him"

    def test_switching_it_changes_the_instruction(self, agent):
        agent.ok("set_preference", key="language", value="hinglish")
        says = {p["key"]: p["says"]
                for p in agent.ok("get_preferences")["preferences"]}
        assert says["language"].startswith("Reply in Hinglish")


class TestADocumentAnnouncesItselfOnce:
    """D318. The instruction shows the caption rather than describing it.

    The version these tests used to assert — a `_note` naming *what the caption
    carries* — scored 0/3 in the round-4 eval with the model reading it and
    writing the serial anyway. What is asserted now is the mechanism that
    replaced it: the literal outbound string is in the envelope, the rule sits
    in front of it rather than after the payload, and the turn is given
    something else to say.
    """

    def test_the_invoice_result_shows_the_caption_that_is_going_out(
            self, agent, sku):
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:320")
        agent.turn("tg:7:321")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        assert out["caption_going_out"] == "INV/2026-27/00001 · ₹84.00"
        rule = out["_reply_rule"].lower()
        assert "caption_going_out" in rule
        assert "not_in_the_caption" in rule

    def test_the_rule_is_read_before_the_serial_and_the_total(self, agent, sku):
        """Key order is the fix, not decoration.

        An instruction placed after the payload competes with something the
        model has already read. ``_reply_rule`` and the caption it is about come
        first; the caption's own ingredients come last.
        """
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:322")
        agent.turn("tg:7:323")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        keys = list(out)
        assert keys[:3] == ["caption_going_out", "_reply_rule", "not_in_the_caption"]
        assert keys.index("_reply_rule") < keys.index("invoice_no")
        assert keys.index("_reply_rule") < keys.index("payable")

    def test_the_turn_is_given_something_that_is_not_on_the_caption(
            self, agent, sku):
        """"Do not repeat the figures" with nothing in their place is an empty
        turn, and three rounds of transcripts record what a model does with one.
        """
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:324")
        agent.turn("tg:7:325")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        contents = out["not_in_the_caption"]
        assert contents["line_count"] == 1
        assert contents["paid_by"] == ["cash"]
        assert contents["gst_slabs_on_it"] == ["12%"]
        caption = out["caption_going_out"]
        for value in (*contents["paid_by"], *contents["gst_slabs_on_it"],
                      contents["business_date"]):
            assert value not in caption, "this block exists to not be the caption"

    def test_the_caption_shown_to_the_model_is_the_caption_that_is_sent(
            self, agent, sku):
        """The one thing that could make this fix a lie.

        ``caption_text`` here and ``agent.artifacts.caption`` there are two
        implementations of one string, because the tool layer must not import
        the agent layer. If they drift, the model is shown a caption the owner
        never sees and told not to repeat it. That is a red test, not a comment.
        """
        from kirana.agent.artifacts import artifact_records, caption

        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:326")
        agent.turn("tg:7:327")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        record = artifact_records({"ok": True, "data": out})[0]
        assert caption(record) == out["caption_going_out"]

    def test_the_deck_shows_its_caption_too_and_keeps_its_exception(
            self, agent, sku):
        sell(agent, sku("maggi"), "6", "upi", "tg:7:330")
        agent.turn("tg:7:331")
        out = agent.ok("create_analysis_deck")
        assert out["caption_going_out"].endswith(
            out["headline"]["total_sales_display"])
        # The deck's insights are sentences on no caption — quoting one gives
        # the owner the answer without opening the file (D271).
        assert "insights" in out["_reply_rule"]
        assert out["insights"]

    def test_a_reissued_invoice_describes_itself_exactly_like_a_fresh_one(
            self, agent, sku):
        """The branch "send me that bill again" takes.

        It once returned a different set of keys, so the caption depended on
        which branch ran. One builder for all three is what makes that
        unrepeatable.
        """
        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:350")
        agent.turn("tg:7:351")
        fresh = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        agent.turn("tg:7:352")
        again = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        assert again["reused_existing"] is True
        assert again["caption_going_out"] == fresh["caption_going_out"]
        assert list(again)[:3] == list(fresh)[:3]

    def test_the_note_never_reaches_the_caption(self, agent, sku):
        """The transport lifts sibling keys off this envelope into the caption.

        A guidance string is for the model and must not become a line under a
        document in the shop's chat.
        """
        from kirana.agent.artifacts import artifact_records, caption

        data = sell(agent, sku("maggi"), "6", "cash", "tg:7:340")
        agent.turn("tg:7:341")
        out = agent.ok("create_invoice_pdf", bill_id=str(data["bill_id"]))
        record = artifact_records({"ok": True, "data": out})[0]
        assert "repeat" not in (caption(record) or "").lower()
