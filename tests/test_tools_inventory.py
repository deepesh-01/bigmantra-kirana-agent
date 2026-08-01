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
        first = agent.refusal("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets",
            "cost_rupees": "20", "mrp_rupees": "14"}])
        assert first["code"] == "NEGATIVE_MARGIN"
        assert first["details"]["loss_per_unit"]["display"] == "₹6.00"
        token = first["details"]["confirm_token"]

        # the owner says yes: the same call plus the token goes through
        data = agent.ok("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets", "cost_rupees": "20",
            "mrp_rupees": "14", "confirm_token": token}])
        assert data["lines"][0]["margin_per_unit"]["paise"] == -600

    def test_a_token_cannot_be_moved_to_a_different_price(self, agent, sku):
        code = sku("maggi")
        token = agent.refusal("receive_stock", lines=[{
            "sku_code": code, "quantity": "10 packets", "cost_rupees": "20",
            "mrp_rupees": "14"}])["details"]["confirm_token"]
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
        first = agent.refusal("adjust_stock", sku_code=code, quantity="3 packets",
                              movement="damage", reason="crushed in transit")
        assert first["code"] == "STOCK_WRITE_OFF"
        assert first["details"]["value_at_cost"]["display"] == "₹36.00"
        # nothing moved
        assert ctx.connection().execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (code,)
        ).fetchone()[0] == 3500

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
        token = agent.refusal("adjust_stock", sku_code=code, quantity="3 packets",
                              movement="damage", reason="crushed"
                              )["details"]["confirm_token"]
        r = agent.refusal("adjust_stock", sku_code=code, quantity="30 packets",
                          movement="damage", reason="crushed", confirm_token=token)
        assert r["code"] == "STOCK_WRITE_OFF"
        assert "does not match this request" in r["details"]["token_check"]

    def test_an_adjustment_cannot_take_stock_negative(self, agent, sku):
        r = agent.refusal("adjust_stock", sku_code=sku("maggi"),
                          quantity="100 packets", movement="damage", reason="flood")
        assert r["code"] == "INSUFFICIENT_STOCK"
        assert "3.5 kg" in r["message"]

    def test_a_stocktake_posts_the_difference(self, agent, sku):
        code = sku("sugar")
        first = agent.refusal("adjust_stock", sku_code=code, counted_quantity="45kg",
                              reason="stocktake 1 Aug")
        assert first["code"] == "STOCK_WRITE_OFF"
        data = agent.ok("adjust_stock", sku_code=code, counted_quantity="45kg",
                        reason="stocktake 1 Aug",
                        confirm_token=first["details"]["confirm_token"])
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


class TestLowStock:
    def test_the_reorder_list_suggests_whole_packs(self, agent, sku):
        code = sku("maggi")
        token = agent.refusal("adjust_stock", sku_code=code,
                              counted_quantity="5 packets", reason="stocktake"
                              )["details"]["confirm_token"]
        agent.ok("adjust_stock", sku_code=code, counted_quantity="5 packets",
                 reason="stocktake", confirm_token=token)
        data = agent.ok("get_low_stock")
        item = next(i for i in data["items"] if i["sku_code"] == "MAGGI-70G")
        assert item["state"] == "low"
        assert item["on_hand_display"] == "350 g"
        assert item["suggested_order_base"] % 70 == 0
