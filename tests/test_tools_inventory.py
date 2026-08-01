"""Inventory tools: grounding, ambiguity, receiving, the new-product path.

Every test here is about one of two things: a figure the model must not invent,
or a decision the model must not make on its own.
"""

from __future__ import annotations

from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


class TestFindProducts:
    def test_atta_comes_back_ambiguous_with_both_candidates(self, agent):
        """The brief's worked example. The tool must NOT pick one."""
        data = agent.ok("find_products", queries=["atta"])
        block = data["results"][0]
        assert block["resolution"] == "ambiguous"
        skus = {c["sku_code"] for c in block["candidates"]}
        assert skus == {"AASH-ATTA-5KG", "LOOSE-ATTA"}
        # and the two differ in exactly the way that makes guessing dangerous
        slabs = {c["sku_code"]: c["gst_rate"] for c in block["candidates"]}
        assert slabs == {"AASH-ATTA-5KG": "5%", "LOOSE-ATTA": "0%"}
        assert data["ambiguous_count"] == 1

    def test_a_preference_flags_a_candidate_but_does_not_resolve_it(self, agent):
        agent.ok("set_preference", key="default_brand_atta", value="LOOSE-ATTA")
        block = agent.ok("find_products", queries=["atta"])["results"][0]
        assert block["resolution"] == "ambiguous", "a preference must not collapse the list"
        assert block["preference_hint"]["sku_code"] == "LOOSE-ATTA"
        assert "default" in block["preference_hint"]["why"]

    def test_every_quotable_figure_is_present_so_nothing_is_paraphrased(self, agent):
        card = agent.ok("find_products", queries=["maggi"])["results"][0]["candidates"][0]
        assert card["sell_price"] == {"paise": 1400, "display": "₹14.00"}
        assert card["gst_rate"] == "12%"
        assert card["hsn_code"] == "1902"
        assert card["stock"]["qty_display"] == "50 packets (70 g each)"

    def test_a_leading_quantity_is_peeled_and_handed_back(self, agent):
        block = agent.ok("find_products", queries=["2kg sugar"])["results"][0]
        assert block["resolution"] == "unique"
        assert block["quantity_in_query"] == "2kg"
        assert block["candidates"][0]["sku_code"] == "LOOSE-SUGAR"

    def test_no_match_says_so_rather_than_offering_the_nearest_thing(self, agent):
        data = agent.ok("find_products", queries=["quinoa"])
        assert data["results"][0]["resolution"] == "none"
        assert data["results"][0]["candidates"] == []
        assert data["unmatched"] == ["quinoa"]

    def test_a_whole_order_resolves_in_one_call(self, agent):
        data = agent.ok("find_products",
                        queries=["2kg sugar", "atta", "4 maggi", "amul butter"])
        assert len(data["results"]) == 4
        assert data["ambiguous_count"] == 1  # only atta


class TestUnknownSku:
    def test_a_mutating_tool_refuses_a_sku_that_does_not_exist(self, agent):
        r = agent.refusal("receive_stock",
                          lines=[{"sku_code": "MADE-UP", "quantity": "10"}])
        assert r["code"] == "UNKNOWN_PRODUCT"
        assert "find_products" in " ".join(r["next_steps"])


class TestReceiveStock:
    def test_the_briefs_example(self, agent, sku):
        code = sku("maggi")
        data = agent.ok("receive_stock", lines=[{
            "sku_code": code, "quantity": "50 packets",
            "cost_rupees": "12", "mrp_rupees": "14",
        }], supplier="Nestle DB")
        line = data["lines"][0]
        assert line["stock_now"]["qty_base"] == 70 * 100  # 50 opening + 50 received
        assert line["cost"] == {"paise": 1200, "display": "₹12.00"}
        assert line["mrp"] == {"paise": 1400, "display": "₹14.00"}
        assert line["margin_per_unit"]["paise"] == 200

    def test_prices_are_left_alone_when_the_owner_did_not_state_them(self, agent, sku):
        code = sku("maggi")
        before = agent.ok("find_products", queries=[code])["results"][0]["candidates"][0]
        data = agent.ok("receive_stock",
                        lines=[{"sku_code": code, "quantity": "10 packets"}])
        assert data["lines"][0]["prices_updated"] is None
        assert data["lines"][0]["cost"] == before["cost"]

    def test_a_shelf_price_above_mrp_is_refused(self, agent, sku):
        r = agent.refusal("receive_stock", lines=[{
            "sku_code": sku("maggi"), "quantity": "10 packets",
            "mrp_rupees": "14", "sell_price_rupees": "16"}])
        assert r["code"] == "ABOVE_MRP"
        assert "Legal Metrology" in r["message"]

    def test_a_permanent_loss_needs_the_owner_to_confirm(self, agent, sku):
        code = sku("maggi")
        agent.turn("tg:7:pl1")
        first = agent.refusal("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets",
            "cost_rupees": "20", "mrp_rupees": "14"}])
        assert first["code"] == "NEGATIVE_MARGIN"
        assert first["details"]["loss_per_unit"]["display"] == "₹6.00"
        token = first["details"]["confirm_token"]

        # the owner answers, which is a new Telegram update
        agent.turn("tg:7:pl2")
        data = agent.ok("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets", "cost_rupees": "20",
            "mrp_rupees": "14", "confirm_token": token}])
        assert data["lines"][0]["margin_per_unit"]["paise"] == -600

    def test_a_token_cannot_be_moved_to_a_different_price(self, agent, sku):
        code = sku("maggi")
        agent.turn("tg:7:mv1")
        token = agent.refusal("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets", "cost_rupees": "20",
            "mrp_rupees": "14"}])["details"]["confirm_token"]
        agent.turn("tg:7:mv2")
        r = agent.refusal("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets", "cost_rupees": "30",
            "mrp_rupees": "14", "confirm_token": token}])
        assert r["code"] == "NEGATIVE_MARGIN"
        assert "does not match this request" in r["details"]["token_check"]

    def test_a_bad_pack_quantity_is_refused_naming_the_pack_size(self, agent, sku):
        r = agent.refusal("receive_stock",
                          lines=[{"sku_code": sku("aashirvaad atta"),
                                  "quantity": "1.5kg"}])
        assert r["code"] == "BAD_QUANTITY"
        assert "5 kg" in r["message"]

    def test_nothing_is_applied_when_a_later_line_is_refused(self, agent, sku):
        maggi = sku("maggi")
        before = agent.ok("find_products", queries=[maggi]
                          )["results"][0]["candidates"][0]["stock"]["qty_base"]
        agent.refusal("receive_stock", lines=[
            {"sku_code": maggi, "quantity": "10 packets"},
            {"sku_code": "NOT-A-SKU", "quantity": "5"},
        ])
        after = agent.ok("find_products", queries=[maggi]
                         )["results"][0]["candidates"][0]["stock"]["qty_base"]
        assert after == before


class TestAddProduct:
    def test_hsn_is_required_and_the_suggestions_are_real_catalogue_codes(self, agent):
        r = agent.refusal("add_product", name="Amul Cheese Slices 200g",
                          gst_rate_percent="12", mrp_rupees="130", cost_rupees="112",
                          pack_size="200g", brand="Amul")
        assert r["code"] == "HSN_REQUIRED"
        codes = {s["hsn_code"] for s in r["details"]["suggestions"]}
        assert codes, "the refusal must offer something the owner can choose from"
        # every suggestion is in use by a real SKU in this shop
        for s in r["details"]["suggestions"]:
            assert s["used_by"]

    def test_a_slab_that_is_not_a_slab_is_refused(self, agent):
        r = agent.refusal("add_product", name="Weird Item", gst_rate_percent="7",
                          mrp_rupees="10", cost_rupees="8", hsn_code="1234",
                          pack_size="100g")
        assert r["code"] == "NOT_A_GST_SLAB"
        assert "12%" in r["details"]["valid_slabs"]

    def test_the_briefs_new_item_example(self, agent):
        data = agent.ok("add_product", name="Amul Butter 500g", brand="Amul",
                        category="Dairy", gst_rate_percent="12", mrp_rupees="290",
                        cost_rupees="262", hsn_code="0405", pack_size="500g",
                        opening_quantity="6 packets", reorder_level="2 packets",
                        aliases=["big butter", "amul butter 500"])
        product = data["product"]
        assert product["gst_rate"] == "12%"
        assert product["hsn_code"] == "0405"
        assert product["mrp"]["display"] == "₹290.00"
        assert product["stock"]["qty_base"] == 3000
        # the alias is searchable straight away
        block = agent.ok("find_products", queries=["big butter"])["results"][0]
        assert block["candidates"][0]["sku_code"] == product["sku_code"]

    def test_opening_stock_arrives_through_the_ledger_not_a_column(self, agent, ctx):
        data = agent.ok("add_product", name="Test Ghee 1L", gst_rate_percent="12",
                        mrp_rupees="600", cost_rupees="540", hsn_code="0405",
                        pack_size="1l", opening_quantity="3")
        conn = ctx.connection()
        assert conn.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        moves = conn.execute(
            "SELECT movement_type FROM stock_movements WHERE product_id="
            "(SELECT id FROM products WHERE sku_code=?)",
            (data["product"]["sku_code"],)).fetchall()
        assert [m[0] for m in moves] == ["opening"]

    def test_a_duplicate_name_is_refused_with_the_existing_product(self, agent):
        r = agent.refusal("add_product", name="Maggi 2-Minute Masala Noodles 70g",
                          gst_rate_percent="12", mrp_rupees="14", cost_rupees="12",
                          hsn_code="1902", pack_size="70g")
        assert r["code"] == "DUPLICATE_PRODUCT"
        assert r["details"]["existing"]["sku_code"] == "MAGGI-70G"

    def test_a_loose_item_needs_to_say_how_it_is_sold(self, agent):
        r = agent.refusal("add_product", name="Loose Poha", gst_rate_percent="0",
                          mrp_rupees="60", cost_rupees="50", hsn_code="1904")
        assert r["code"] == "INVALID_ARGUMENT"
        assert "sold_by" in r["message"]


class TestAdjustStock:
    def test_there_is_no_way_to_delete_stock(self):
        from kirana.tools import REGISTRY
        names = " ".join(REGISTRY)
        assert "delete" not in names
        assert "set_stock" not in names

    def test_destroying_stock_is_refused_until_the_owner_confirms(self, agent, sku, ctx):
        code = sku("maggi")
        agent.turn("tg:7:wo1")
        first = agent.refusal("adjust_stock", sku_code=code, quantity="3 packets",
                              movement="damage", reason="crushed in transit")
        assert first["code"] == "STOCK_WRITE_OFF"
        assert first["details"]["value_at_cost"]["display"] == "₹36.00"
        # nothing moved
        assert ctx.connection().execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (code,)
        ).fetchone()[0] == 3500

        agent.turn("tg:7:wo2")
        data = agent.ok("adjust_stock", sku_code=code, quantity="3 packets",
                        movement="damage", reason="crushed in transit",
                        confirm_token=first["details"]["confirm_token"])
        assert data["stock"]["qty_base"] == 70 * 47
        assert data["value_written_off"]["paise"] == 3600
        assert data["write_off_acknowledged"] is True
        row = ctx.connection().execute(
            "SELECT movement_type, reason, write_off_ack FROM stock_movements"
            " ORDER BY id DESC LIMIT 1").fetchone()
        assert (row["movement_type"], row["reason"], row["write_off_ack"]) == (
            "damage", "crushed in transit", 1)

    def test_a_write_off_token_cannot_be_reused_for_a_bigger_quantity(self, agent, sku):
        code = sku("maggi")
        agent.turn("tg:7:wo3")
        token = agent.refusal("adjust_stock", sku_code=code, quantity="3 packets",
                              movement="damage", reason="crushed"
                              )["details"]["confirm_token"]
        agent.turn("tg:7:wo4")
        r = agent.refusal("adjust_stock", sku_code=code, quantity="30 packets",
                          movement="damage", reason="crushed", confirm_token=token)
        assert r["code"] == "STOCK_WRITE_OFF"
        assert "does not match this request" in r["details"]["token_check"]

    def test_a_write_off_token_cannot_be_reused_for_the_SAME_quantity(self, agent, sku,
                                                                      ctx):
        """C2. The audit's finding, and the one the old design got wrong.

        A write-off token used to be a bare MAC over {sku, delta, movement,
        loss}: no nonce, no balance, never recorded as spent. Binding the
        quantity stopped it authorising a *bigger* write-off, and the suite
        tested that — but nothing stopped it authorising the same two packets
        again, and again, every turn for fifteen minutes. `adjust_stock` is the
        one destructive, non-idempotent act in the system, so that was an
        unbounded destruction of stock from a single "yes".

        Note what makes this the dangerous one: the overpayment and credit-limit
        payloads carry `balance_paise`, so they self-invalidate the instant the
        balance moves. Write-off had no such state. Safety by coincidence.
        """
        code = sku("maggi")
        args = {"sku_code": code, "quantity": "2 packets", "movement": "damage",
                "reason": "crushed in transit"}
        agent.turn("tg:7:100")
        token = agent.refusal("adjust_stock", **args)["details"]["confirm_token"]

        agent.turn("tg:7:101")
        first = agent.ok("adjust_stock", confirm_token=token, **args)
        assert first["stock"]["qty_base"] == 3500 - 140

        # Telegram delivers the next message; the model still holds the token.
        agent.turn("tg:7:102")
        second = agent.refusal("adjust_stock", confirm_token=token, **args)
        assert second["code"] == "STOCK_WRITE_OFF"
        assert "already used" in second["details"]["token_check"]

        agent.turn("tg:7:103")
        third = agent.refusal("adjust_stock", confirm_token=token, **args)
        assert third["code"] == "STOCK_WRITE_OFF"

        assert ctx.connection().execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (code,)
        ).fetchone()[0] == 3500 - 140, "one yes, one write-off"
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM stock_movements WHERE movement_type='damage'"
        ).fetchone()[0] == 1

    def test_a_write_off_token_cannot_be_spent_in_the_turn_that_issued_it(
            self, agent, sku, ctx):
        """C3. The refusal hands over a valid token and the SDK loop can re-call.

        Nothing the model can *say* is visible from inside a tool, so the tool
        insists on the next best observable thing: a round trip. The token
        records the turn that issued it and refuses redemption in that same
        turn, which is the only way an owner's answer can have arrived. Before
        this, the whole of "the model puts the numbers to the owner" was a
        sentence in `kirana-billing/SKILL.md` — a business rule in the prompt,
        guarding a guardrail.
        """
        code = sku("maggi")
        args = {"sku_code": code, "quantity": "2 packets", "movement": "damage",
                "reason": "water damage"}
        agent.turn("tg:7:200")
        token = agent.refusal("adjust_stock", **args)["details"]["confirm_token"]

        # same turn, no word to the owner in between
        same_turn = agent.refusal("adjust_stock", confirm_token=token, **args)
        assert same_turn["code"] == "STOCK_WRITE_OFF"
        assert "has not answered it yet" in same_turn["details"]["token_check"]
        assert ctx.connection().execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (code,)
        ).fetchone()[0] == 3500, "nothing destroyed"

        # the owner answers: a new update, a new turn, and now it goes through
        agent.turn("tg:7:201")
        assert agent.ok("adjust_stock", confirm_token=token,
                        **args)["stock"]["qty_base"] == 3500 - 140

    def test_an_adjustment_cannot_take_stock_negative(self, agent, sku):
        r = agent.refusal("adjust_stock", sku_code=sku("maggi"),
                          quantity="100 packets", movement="damage", reason="flood")
        assert r["code"] == "INSUFFICIENT_STOCK"
        assert r["message"] == (
            "Maggi 2-Minute Masala Noodles 70g: only 50 packets (70 g each) on the "
            "book, so 100 packets cannot be written off.")

    def test_a_stocktake_posts_the_difference(self, agent, sku):
        code = sku("sugar")
        data = agent.handshake("adjust_stock", sku_code=code, counted_quantity="45kg",
                               reason="stocktake 1 Aug")
        assert data["stock"]["qty_base"] == 45_000
        assert data["delta_display"] == "-5 kg"

    def test_a_stocktake_that_finds_more_needs_no_confirmation(self, agent, sku):
        data = agent.ok("adjust_stock", sku_code=sku("sugar"), counted_quantity="55kg",
                        reason="stocktake found an extra sack")
        assert data["delta_display"] == "+5 kg"
        assert data["write_off_acknowledged"] is False

    def test_a_reason_is_not_optional(self, agent, sku):
        out = agent("adjust_stock", sku_code=sku("maggi"), quantity="1 packet",
                    reason="")
        assert not out["ok"]
        assert out["refusal"]["code"] == "INVALID_ARGUMENT"


class TestPackagedGoodsAreNeverDescribedInKilograms:
    """A packeted item must be counted in packets, everywhere the model reads.

    The defect this pins: stock levels were rendered with ``units.format_base``,
    which is correct for loose goods and wrong for packaged ones. The oversell
    refusal read *"only 3.5 kg in stock, and the line asks for 7000 kg"* for
    Maggi — a sentence no shopkeeper would say, in the single refusal most
    likely to be demonstrated. Loose goods must keep kg/g.
    """

    def test_no_stock_figure_for_a_packeted_item_is_rendered_in_kilograms(
            self, agent, sku):
        """Sweep, not spot-check: no gram/kilo unit may appear against Maggi."""
        import json
        import re

        maggi = sku("maggi")
        agent.turn("tg:7:sweep1")
        blobs = [
            json.dumps(agent("find_products", queries=["maggi"]), ensure_ascii=False),
            json.dumps(agent("get_stock_ledger", sku_code=maggi), ensure_ascii=False),
            json.dumps(agent("adjust_stock", sku_code=maggi, quantity="500 packets",
                             movement="damage", reason="flood"), ensure_ascii=False),
            json.dumps(agent("adjust_stock", sku_code=maggi, quantity="3 packets",
                             movement="damage", reason="crushed"), ensure_ascii=False),
        ]
        agent.turn("tg:7:sweep2")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        blobs.append(json.dumps(
            agent("add_bill_lines", bill_id=str(bill_id),
                  lines=[{"sku_code": maggi, "quantity": "100000"}]),
            ensure_ascii=False))

        # The pack size itself is the one legitimate gram figure: "(70 g each)",
        # "packet (70 g)" as a pricing basis, and the 70g inside the SKU's name.
        allowed = re.compile(r"70 g each|packet \(70 g\)|\"70g\"|Noodles 70g|70 g\"")
        for blob in blobs:
            for hit in re.finditer(r"[\d.]+\s?(?:kg|g)\b", blob):
                window = blob[max(0, hit.start() - 12):hit.end() + 12]
                assert allowed.search(window), (
                    f"packeted goods described by weight: ...{window}...")

    def test_the_oversell_refusal_reads_like_a_shopkeeper(self, agent, sku):
        agent.turn("tg:7:os")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id),
                          lines=[{"sku_code": sku("maggi"), "quantity": "100000"}])
        assert r["message"] == (
            "Maggi 2-Minute Masala Noodles 70g: only 50 packets (70 g each) in stock, "
            "and the line asks for 100000 packets.")
        assert r["details"]["requested_display"] == "100000 packets (70 g each)"
        assert r["details"]["max_billable_display"] == "50 packets (70 g each)"

    def test_the_finalize_oversell_refusal_too(self, agent, sku):
        maggi = sku("maggi")
        agent.turn("tg:7:f1")
        first = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(first),
                 lines=[{"sku_code": maggi, "quantity": "50"}])
        agent.turn("tg:7:f2")
        second = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(second),
                 lines=[{"sku_code": maggi, "quantity": "50"}])
        agent.turn("tg:7:f3")
        agent.ok("finalize_bill", bill_id=str(first), payments=[{"mode": "cash"}])
        agent.turn("tg:7:f4")
        r = agent.refusal("finalize_bill", bill_id=str(second),
                          payments=[{"mode": "cash"}])
        assert r["message"] == (
            "Maggi 2-Minute Masala Noodles 70g: the bill needs 50 packets (70 g each) "
            "and stock is down to 0 packets. Nothing was invoiced and no stock moved.")

    def test_a_loose_item_keeps_kilograms(self, agent, sku):
        agent.turn("tg:7:loose")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id),
                          lines=[{"sku_code": sku("sugar"), "quantity": "200kg"}])
        assert r["message"] == (
            "Sugar (loose): only 50 kg in stock, and the line asks for 200 kg.")
        assert "packet" not in r["message"]

    def test_the_pack_size_is_stated_once_per_sentence_not_twice(self, agent, sku):
        agent.turn("tg:7:once")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        message = agent.refusal(
            "add_bill_lines", bill_id=str(bill_id),
            lines=[{"sku_code": sku("maggi"), "quantity": "999"}])["message"]
        assert message.count("70 g each") == 1

    def test_the_two_renderings_agree_on_everything_but_the_pack_size(self, agent, ctx):
        from kirana.tools.common import say_qty
        row = ctx.connection().execute(
            "SELECT * FROM products WHERE sku_code='MAGGI-70G'").fetchone()
        full, short = say_qty(row, 420), say_qty(row, 420, with_pack_size=False)
        assert full == "6 packets (70 g each)"
        assert short == "6 packets"
        assert full.startswith(short)

    def test_the_pricing_basis_names_the_pack_not_its_weight(self, agent):
        """'Prices are per 70 g' is true and is not how a packet is quoted."""
        cards = {c["sku_code"]: c for c in agent.ok(
            "find_products", queries=["maggi", "sugar", "eggs", "amul butter"]
        )["results"] for c in [c["candidates"][0]]}
        assert cards["MAGGI-70G"]["priced_per"] == "packet (70 g)"
        assert cards["AMUL-BUTTER-100G"]["priced_per"] == "pack (100 g)"
        assert cards["EGGS-DOZEN"]["priced_per"] == "dozen (12 pc)"
        assert cards["LOOSE-SUGAR"]["priced_per"] == "1 kg", "loose stays per kg"

    def test_singular_and_plural_both_read(self, agent, ctx):
        from kirana.tools.common import say_qty
        row = ctx.connection().execute(
            "SELECT * FROM products WHERE sku_code='MAGGI-70G'").fetchone()
        assert say_qty(row, 70, with_pack_size=False) == "1 packet"
        assert say_qty(row, 140, with_pack_size=False) == "2 packets"
        assert say_qty(row, 0, with_pack_size=False) == "0 packets"


class TestLowStock:
    def test_the_reorder_list_suggests_whole_packs(self, agent, sku):
        code = sku("maggi")
        agent.handshake("adjust_stock", sku_code=code, counted_quantity="5 packets",
                        reason="stocktake")
        data = agent.ok("get_low_stock")
        item = next(i for i in data["items"] if i["sku_code"] == "MAGGI-70G")
        assert item["state"] == "low"
        assert item["on_hand_display"] == "5 packets (70 g each)"
        assert item["reorder_level_display"] == "15 packets"
        assert item["suggested_order_base"] % 70 == 0
        assert item["suggested_order_display"] == "10 packets"

    def test_a_loose_item_is_still_reported_in_kilograms(self, agent, sku):
        code = sku("sugar")
        agent.handshake("adjust_stock", sku_code=code, counted_quantity="5kg",
                        reason="stocktake")
        item = next(i for i in agent.ok("get_low_stock")["items"]
                    if i["sku_code"] == "LOOSE-SUGAR")
        assert item["on_hand_display"] == "5 kg"
        assert item["reorder_level_display"] == "10 kg"
