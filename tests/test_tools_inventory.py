"""Inventory tools: grounding, ambiguity, receiving, the new-product path.

Every test here is about one of two things: a figure the model must not invent,
or a decision the model must not make on its own.
"""

from __future__ import annotations

import pytest
from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


def _stock_more_than_one_page(ctx) -> None:
    """Pad the catalogue past the 50-row ceiling.

    The seeded shop has fifteen products, so nothing the page-size cap does to
    it can actually hide a row. Any test about *truncation* has to create a
    catalogue that can be truncated, or it is really a test about a warning
    firing on a page that was already complete — which is the bug.
    """
    conn = ctx.connection()
    template = conn.execute("SELECT * FROM products WHERE sku_code='MAGGI-70G'").fetchone()
    every_column = template.keys()  # sqlite3.Row, not a dict
    columns = [k for k in every_column if k != "id"]
    for n in range(60):
        values = []
        for col in columns:
            if col == "sku_code":
                values.append(f"PAD-{n:03d}")
            elif col == "name":
                values.append(f"Padding Item {n:03d}")
            elif col == "normalized_name":
                values.append(f"padding item {n:03d}")
            elif col == "qty_on_hand_base":
                # the schema refuses a product that starts with stock it never
                # received; padding rows exist to be counted, not sold
                values.append(0)
            else:
                values.append(template[col])
        conn.execute(f"INSERT INTO products({','.join(columns)}) "
                     f"VALUES ({','.join('?' * len(columns))})", values)
    conn.commit()


class TestFindProducts:
    def test_atta_comes_back_ambiguous_with_both_candidates(self, agent):
        """The brief's worked example. The tool must NOT pick one.

        Run against a **freshly seeded shop**, which is the point: the seed
        deliberately ships no ``default_brand_atta``, because a shop that already
        knows the answer never asks the question the brief asks for (D263).
        """
        data = agent.ok("find_products", queries=["atta"])
        block = data["results"][0]
        assert block["resolution"] == "ambiguous"
        skus = {c["sku_code"] for c in block["candidates"]}
        assert skus == {"AASH-ATTA-5KG", "LOOSE-ATTA"}
        # and the two differ in exactly the way that makes guessing dangerous
        slabs = {c["sku_code"]: c["gst_rate"] for c in block["candidates"]}
        assert slabs == {"AASH-ATTA-5KG": "5%", "LOOSE-ATTA": "0%"}
        assert data["ambiguous_count"] == 1

    def test_a_preference_settles_a_lookup_without_collapsing_the_list(self, agent):
        """A default decides *which*; it never deletes the alternative.

        Round 3 changed the first half of this (D262). The result used to stay
        ``ambiguous`` with a hint attached, which was honest about the catalogue
        and wrong about the conversation: the owner had already answered this
        question, once, in a previous session, and the transport — which reads
        the *structure* of the result, not the reply — went on rendering the two
        products as a choice under a sentence that had just named the one being
        used. Tapping the second silently reversed it.

        The second half is unchanged and is the part that must never move: both
        candidates are still on the result, so "no, the loose one" costs nothing.
        """
        agent.ok("set_preference", key="default_brand_atta", value="LOOSE-ATTA")
        block = agent.ok("find_products", queries=["atta"])["results"][0]
        assert block["resolution"] == "default_applies"
        assert {c["sku_code"] for c in block["candidates"]} == {
            "AASH-ATTA-5KG", "LOOSE-ATTA"}, "a preference must not collapse the list"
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


class TestListCatalogue:
    """F6 from the live UX run: "show me the full stock list with prices and gst".

    Before this tool the only answers were ``find_products`` (which refuses an
    empty query list) and ``get_low_stock`` (which only shows what is low), so
    the model told the owner, in third person and by tool name, that it could
    not do it. The listing is read-only and paged; the tests below are about the
    two things a listing can get wrong — claiming to be complete when it is not,
    and answering a typo with an empty shop.
    """

    def test_the_whole_shelf_list_comes_back_with_price_slab_and_stock(self, agent):
        data = agent.ok("list_catalogue")
        assert data["total_count"] == 15
        assert data["has_more"] is False
        assert data["shown"] == "1-15 of 15"
        row = next(i for i in data["items"] if i["sku_code"] == "MAGGI-70G")
        # every figure the owner asked for, quotable as it stands
        assert row["sell_price"] == {"paise": 1400, "display": "₹14.00"}
        assert row["gst_rate"] == "12%"
        assert row["pack_size_display"] == "70 g"
        assert row["on_hand_display"] == "50 packets (70 g each)"
        assert row["reorder_level_display"] == "15 packets"

    def test_a_loose_item_lists_in_kilograms_not_packets(self, agent):
        row = next(i for i in agent.ok("list_catalogue")["items"]
                   if i["sku_code"] == "LOOSE-SUGAR")
        assert row["pack_size_display"] is None
        assert row["priced_per"] == "1 kg"
        assert "kg" in row["on_hand_display"]

    def test_the_order_is_stable_so_paging_cannot_repeat_or_skip(self, agent):
        whole = [i["sku_code"] for i in agent.ok("list_catalogue")["items"]]
        paged: list[str] = []
        for page in (1, 2, 3, 4):
            data = agent.ok("list_catalogue", page=page, page_size=4)
            paged += [i["sku_code"] for i in data["items"]]
            assert data["page_count"] == 4
        assert paged == whole
        assert len(set(paged)) == len(paged)

    def test_a_partial_page_says_so_and_says_how_many_are_left(self, agent):
        data = agent.ok("list_catalogue", page_size=5)
        assert data["has_more"] is True
        assert data["page_count"] == 3
        assert data["shown"] == "1-5 of 15"
        assert "narrow by category" in data["_note"]

    def test_the_low_and_out_counts_cover_the_whole_list_not_the_page(self, agent, sku):
        """"3 running low" is a sentence about the shop, not about page 1 of 3."""
        code = sku("sugar")  # sorts last, so it is not on page 1
        agent.handshake("adjust_stock", sku_code=code, counted_quantity="1kg",
                        reason="stocktake")
        page_one = agent.ok("list_catalogue", page_size=5)
        assert all(i["state"] == "ok" for i in page_one["items"])
        assert page_one["stock_health"]["low"] == 1
        assert page_one["stock_health"]["out"] == 0
        assert "not just this page" in page_one["stock_health"]["_scope"]

    def test_an_oversized_page_is_capped_loudly_not_silently(self, agent, ctx):
        """Silent capping is how "that's everything" gets said over page 1 of 8."""
        _stock_more_than_one_page(ctx)
        out = agent("list_catalogue", page_size=5000)
        assert out["ok"]
        assert out["data"]["page_size"] == 50
        assert out["data"]["has_more"] is True
        assert out["warnings"][0]["code"] == "PAGE_SIZE_CAPPED"
        assert "not the whole catalogue" in out["warnings"][0]["message"]

    def test_the_cap_warning_does_not_fire_when_the_cap_hid_nothing(self, agent):
        """The warning exists to stop an overclaim; here there is none to stop.

        Fifteen products, ``page_size=1000``: capped to 50, but all fifteen came
        back and ``has_more`` is false, so "that's the whole catalogue" is *true*.
        The warning used to fire anyway and tell the model the opposite — a
        warning that stops the model saying something true is how the reader
        learns to discount it, and then it is not there for the case it was
        written for.
        """
        out = agent("list_catalogue", page_size=1000)
        assert out["ok"]
        assert out["data"]["page_size"] == 50
        assert out["data"]["has_more"] is False
        assert out["data"]["shown"] == "1-15 of 15"
        assert "warnings" not in out

    @pytest.mark.parametrize("bad", [0, -5])
    def test_a_page_size_below_one_is_refused_rather_than_clamped(self, agent, bad):
        """The other half of D142: "capped with a warning, not silently".

        ``page_size=0`` used to become 1 with no warning, so the model asked for
        one thing, got another, and had nothing telling it so — the same silent
        reinterpretation as ``mode="add"``. The schema said ``minimum: 1`` all
        along; it just was not enforced anywhere.
        """
        r = agent.refusal("list_catalogue", page_size=bad)
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"] == {**r["details"], "argument": "page_size", "minimum": 1}
        assert "at least 1" in r["message"]

    def test_a_page_below_one_is_refused_too(self, agent):
        r = agent.refusal("list_catalogue", page=0)
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["argument"] == "page"

    def test_there_is_no_argument_that_returns_everything(self):
        from kirana.tools import REGISTRY
        props = REGISTRY["list_catalogue"].schema["properties"]
        assert set(props) == {"page", "page_size", "category", "include_inactive"}
        assert props["page_size"]["type"] == "integer"

    def test_a_page_past_the_end_is_refused_rather_than_read_as_an_empty_shop(
            self, agent):
        r = agent.refusal("list_catalogue", page=9)
        assert r["code"] == "INVALID_ARGUMENT"
        assert r["details"]["page_count"] == 1
        assert r["details"]["total_count"] == 15
        assert any("empty" in step for step in r["next_steps"])

    def test_a_category_narrows_and_the_menu_is_still_offered(self, agent):
        data = agent.ok("list_catalogue", category="dairy")
        assert data["filter"]["category"] == "Dairy"
        assert {i["sku_code"] for i in data["items"]} == {"AMUL-BUTTER-100G",
                                                          "AMUL-TAAZA-500ML"}
        assert data["total_count"] == 2
        # the menu is over the whole catalogue, so the model can offer another
        assert {c["category"] for c in data["categories"]} > {"Dairy"}
        assert sum(c["count"] for c in data["categories"]) == 15

    def test_an_unknown_category_returns_the_real_ones_instead_of_nothing(self, agent):
        r = agent.refusal("list_catalogue", category="Dairy Products")
        assert r["code"] == "INVALID_ARGUMENT"
        names = {c["category"] for c in r["details"]["available_categories"]}
        assert "Dairy" in names
        assert r["next_steps"]

    def test_a_delisted_product_is_out_of_the_list_unless_asked_for(self, agent, ctx):
        conn = ctx.connection()
        conn.execute("UPDATE products SET is_active = 0 WHERE sku_code = 'MAGGI-70G'")
        conn.commit()
        assert agent.ok("list_catalogue")["total_count"] == 14
        with_inactive = agent.ok("list_catalogue", include_inactive=True)
        assert with_inactive["total_count"] == 15
        row = next(i for i in with_inactive["items"] if i["sku_code"] == "MAGGI-70G")
        assert row["is_active"] is False

    def test_the_listing_is_read_only_and_carries_no_price_arguments(self):
        from kirana.tools import REGISTRY
        spec = REGISTRY["list_catalogue"]
        assert spec.mutating is False
        assert spec.skill == "inventory"
        for banned in ("mrp_rupees", "cost_rupees", "gst_rate_percent", "sku_code"):
            assert banned not in spec.schema["properties"]

    def test_a_listing_row_is_leaner_than_a_lookup_card(self, agent):
        """The two shapes are a deliberate trade, and the trade must stay true."""
        import json
        row = agent.ok("list_catalogue")["items"][0]
        card = agent.ok("find_products", queries=[row["sku_code"]]
                        )["results"][0]["candidates"][0]
        assert len(json.dumps(row)) < len(json.dumps(card)) / 2
        # and everything the row drops is reachable by the sku_code it keeps
        assert card["sku_code"] == row["sku_code"]
        assert "cost" in card and "cost" not in row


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
