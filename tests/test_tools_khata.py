"""Khata tools: the credit book, and the refusals that have to be distinguishable."""

from __future__ import annotations

from tools_fixtures import agent, ctx, db_path, sku

__all__ = ["agent", "ctx", "db_path", "sku"]


def ramesh(agent, **kw):
    return agent.ok("create_customer", name="Ramesh", **kw)


class TestOpeningAPage:
    def test_a_page_is_opened_deliberately_and_only_here(self, agent):
        data = ramesh(agent)
        assert data["customer"]["balance"]["paise"] == 0

    def test_a_duplicate_name_is_refused_with_the_existing_page(self, agent):
        ramesh(agent)
        agent.turn("tg:7:2")
        r = agent.refusal("create_customer", name="ramesh")
        assert r["code"] == "DUPLICATE_CUSTOMER"
        assert r["details"]["existing"]["name"] == "Ramesh"
        assert "Ramesh Tailor" in " ".join(r["next_steps"])

    def test_an_opening_balance_lands_in_the_ledger(self, agent):
        agent.ok("create_customer", name="Suresh", opening_balance_rupees="₹1,250")
        data = agent.ok("get_khata_statement", customer_name="Suresh")
        assert data["balance"]["display"] == "₹1,250.00"
        assert data["entries"][0]["type"] == "opening"


class TestTheTwoRefusalsThatMustNotBeConfused:
    def test_no_such_customer(self, agent):
        r = agent.refusal("record_khata_payment", customer_name="Ramesh",
                          amount_rupees="300")
        assert r["code"] == "UNKNOWN_CUSTOMER"
        assert "no khata page" in r["message"]
        assert "different from having nothing outstanding" in r["message"]
        assert "create_customer" in " ".join(r["next_steps"])

    def test_customer_exists_but_owes_nothing(self, agent):
        ramesh(agent)
        agent.turn("tg:7:2")
        r = agent.refusal("record_khata_payment", customer_name="Ramesh",
                          amount_rupees="300")
        assert r["code"] == "KHATA_NO_BALANCE"
        assert "nothing outstanding" in r["message"]
        assert "NOT 'no such customer'" in " ".join(r["next_steps"])

    def test_they_are_different_codes(self, agent):
        """If these ever collapse, the agent starts lying about who paid."""
        unknown = agent.refusal("record_khata_payment", customer_name="Nobody",
                                amount_rupees="1")["code"]
        ramesh(agent)
        agent.turn("tg:7:3")
        clear = agent.refusal("record_khata_payment", customer_name="Ramesh",
                              amount_rupees="1")["code"]
        assert unknown != clear


class TestAdHocCharge:
    def test_the_briefs_example(self, agent):
        ramesh(agent)
        agent.turn("tg:7:10")
        data = agent.ok("record_khata_charge", customer_name="Ramesh",
                        amount_rupees="500", reason="groceries taken on Tuesday")
        assert data["balance_now"]["display"] == "₹500.00"
        assert "No stock was decremented" in data["_note"]

    def test_a_charge_without_a_reason_is_refused(self, agent):
        ramesh(agent)
        agent.turn("tg:7:11")
        out = agent("record_khata_charge", customer_name="Ramesh",
                    amount_rupees="500", reason="")
        assert not out["ok"]
        assert out["refusal"]["code"] == "INVALID_ARGUMENT"

    def test_it_carries_its_own_idempotency_key_in_the_ledger(self, agent, ctx):
        ramesh(agent)
        agent.turn("tg:7:12")
        agent.ok("record_khata_charge", customer_name="Ramesh", amount_rupees="500",
                 reason="groceries")
        row = ctx.connection().execute(
            "SELECT entry_type, bill_id, payment_id, idempotency_key FROM khata_entries"
            " ORDER BY id DESC LIMIT 1").fetchone()
        assert row["entry_type"] == "charge"
        assert row["bill_id"] is None and row["payment_id"] is None
        assert row["idempotency_key"].startswith("tg:7:12#record_khata_charge#")

    def test_an_unknown_customer_is_refused_before_anything_is_written(self, agent, ctx):
        agent.refusal("record_khata_charge", customer_name="Ghost",
                      amount_rupees="500", reason="x")
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM khata_entries").fetchone()[0] == 0


class TestSettlement:
    def test_the_briefs_cycle(self, agent, sku):
        """Credit sale, then 'Ramesh paid ₹300', then the balance."""
        ramesh(agent)
        agent.turn("tg:7:20")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:21")
        sale = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "khata"}], customer_name="Ramesh")
        assert sale["khata"]["balance_now"]["display"] == "₹84.00"

        agent.turn("tg:7:22")
        paid = agent.ok("record_khata_payment", customer_name="Ramesh",
                        amount_rupees="30", mode="cash")
        assert paid["balance_now"]["display"] == "₹54.00"
        assert paid["settled_in_full"] is False

        agent.turn("tg:7:23")
        statement = agent.ok("get_khata_statement", customer_name="Ramesh")
        assert statement["balance"]["display"] == "₹54.00"
        assert [e["direction"] for e in statement["entries"]] == ["payment", "charge"]

    def test_overpayment_needs_the_owners_say_so(self, agent, sku):
        ramesh(agent)
        agent.turn("tg:7:30")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:31")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "khata"}],
                 customer_name="Ramesh")

        agent.turn("tg:7:32")
        r = agent.refusal("record_khata_payment", customer_name="Ramesh",
                          amount_rupees="100")
        assert r["code"] == "KHATA_OVERPAY"
        assert r["details"]["excess"]["display"] == "₹16.00"

        agent.turn("tg:7:33")
        data = agent.ok("record_khata_payment", customer_name="Ramesh",
                        amount_rupees="100",
                        confirm_token=r["details"]["confirm_token"])
        assert data["advance_held"]["display"] == "₹16.00"
        assert data["balance_now"]["paise"] == -1600

    def test_a_khata_cannot_be_settled_with_more_khata(self, agent):
        ramesh(agent)
        agent.turn("tg:7:40")
        r = agent.refusal("record_khata_payment", customer_name="Ramesh",
                          amount_rupees="100", mode="khata")
        assert r["code"] == "INVALID_ARGUMENT"

    def test_the_settlement_is_posted_by_the_database_not_the_tool(self, agent, ctx, sku):
        ramesh(agent)
        agent.turn("tg:7:50")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:51")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "khata"}],
                 customer_name="Ramesh")
        agent.turn("tg:7:52")
        agent.ok("record_khata_payment", customer_name="Ramesh", amount_rupees="30")
        row = ctx.connection().execute(
            "SELECT entry_type, payment_id FROM khata_entries ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row["entry_type"] == "payment"
        assert row["payment_id"] is not None, "the trigger, not the tool, wrote this"


class TestCreditSaleGuards:
    def test_a_khata_sale_with_no_named_customer_is_refused(self, agent, sku):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:60")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "khata"}])
        assert r["code"] == "UNKNOWN_CUSTOMER"
        assert "whose khata" in " ".join(r["next_steps"]).lower()

    def test_a_khata_sale_to_an_unknown_customer_is_refused_and_nothing_is_billed(
            self, agent, ctx, sku):
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:61")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "khata"}], customer_name="Ramesh")
        assert r["code"] == "UNKNOWN_CUSTOMER"
        conn = ctx.connection()
        assert conn.execute("SELECT status FROM bills WHERE id=?",
                            (bill_id,)).fetchone()[0] == "draft"
        assert conn.execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == 3500

    def test_a_credit_limit_is_a_confirmation_not_a_wall(self, agent, sku):
        agent.ok("create_customer", name="Ramesh", credit_limit_rupees="50")
        agent.turn("tg:7:70")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:71")
        r = agent.refusal("finalize_bill", bill_id=str(bill_id),
                          payments=[{"mode": "khata"}], customer_name="Ramesh")
        assert r["code"] == "CREDIT_LIMIT"
        assert r["details"]["after_sale"]["display"] == "₹84.00"
        agent.turn("tg:7:72")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "khata"}], customer_name="Ramesh",
                        confirm_token=r["details"]["confirm_token"])
        assert data["khata"]["balance_now"]["display"] == "₹84.00"


class TestLookup:
    def test_two_matching_names_are_returned_not_chosen_between(self, agent):
        agent.ok("create_customer", name="Ramesh Tailor")
        agent.turn("tg:7:80")
        agent.ok("create_customer", name="Ramesh Kirana")
        agent.turn("tg:7:81")
        r = agent.refusal("get_khata_statement", customer_name="Ramesh")
        assert r["code"] == "AMBIGUOUS_CUSTOMER"
        assert len(r["details"]["candidates"]) == 2
        assert "Do not pick one." in r["next_steps"]

    def test_who_owes_me(self, agent, sku):
        ramesh(agent)
        agent.turn("tg:7:90")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:91")
        agent.ok("finalize_bill", bill_id=str(bill_id), payments=[{"mode": "khata"}],
                 customer_name="Ramesh")
        data = agent.ok("find_customers")
        assert data["total_outstanding"]["display"] == "₹84.00"
        assert data["customers"][0]["owes_the_shop"] is True


class TestCreditWithNoLimit:
    """L5. ₹6,298 went onto a fresh khata page with no challenge at all.

    That is the design working: ``credit_limit_paise`` is NULL, and NULL means
    *the owner has not set one*, which cannot mean "refuse" — a shopkeeper who
    has never typed a number would find his own credit book locked. Nor may the
    tool invent a threshold: a rupee figure this code chose would be a business
    rule the shop never agreed to, arriving as a confirmation prompt (D268).

    What was missing is not a guard, it is *visibility*. The result said the new
    balance and stayed silent about the fact that nothing had checked it.
    """

    def test_a_credit_sale_with_no_limit_says_nothing_capped_it(self, agent, sku):
        agent.ok("create_customer", name="Ramesh")
        agent.turn("tg:7:200")
        bill_id = agent.ok("open_bill", customer_name="Ramesh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:201")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "khata"}], customer_name="Ramesh")
        khata = data["khata"]
        assert khata["credit_limit"] is None
        assert khata["balance_now"]["display"] == "₹84.00"
        assert "no credit limit" in khata["_note"].lower()
        assert "set_credit_limit" in khata["_note"], "say what would change it"

    def test_a_sale_under_an_existing_limit_reports_the_headroom(self, agent, sku):
        agent.ok("create_customer", name="Suresh", credit_limit_rupees="500")
        agent.turn("tg:7:210")
        bill_id = agent.ok("open_bill", customer_name="Suresh")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": sku("maggi"), "quantity": "6"}])
        agent.turn("tg:7:211")
        data = agent.ok("finalize_bill", bill_id=str(bill_id),
                        payments=[{"mode": "khata"}], customer_name="Suresh")
        khata = data["khata"]
        assert khata["credit_limit"]["display"] == "₹500.00"
        assert khata["headroom"]["display"] == "₹416.00"

    def test_a_limit_can_be_set_on_a_page_that_already_exists(self, agent):
        """Without this, NULL is permanent for every customer already on the
        books: ``create_customer`` was the only tool that took a limit."""
        agent.ok("create_customer", name="Ramesh")
        agent.turn("tg:7:220")
        data = agent.ok("set_credit_limit", customer_name="Ramesh",
                        limit_rupees="2000")
        assert data["credit_limit"]["display"] == "₹2,000.00"
        assert data["previous_limit"] is None
        agent.turn("tg:7:221")
        shown = agent.ok("get_khata_statement", customer_name="Ramesh")
        assert shown["credit_limit"]["display"] == "₹2,000.00"

    def test_removing_a_limit_is_explicit_and_says_what_it_now_means(self, agent):
        agent.ok("create_customer", name="Ramesh", credit_limit_rupees="2000")
        agent.turn("tg:7:230")
        data = agent.ok("set_credit_limit", customer_name="Ramesh", limit_rupees="0")
        assert data["credit_limit"] is None
        assert data["previous_limit"]["display"] == "₹2,000.00"
        assert "no limit" in data["_note"].lower()

    def test_a_limit_below_what_is_already_owed_is_refused_with_both_figures(
            self, agent, sku):
        agent.ok("create_customer", name="Ramesh")
        agent.turn("tg:7:240")
        agent.ok("record_khata_charge", customer_name="Ramesh",
                 amount_rupees="500", reason="pichhle hafte ka udhaar")
        agent.turn("tg:7:241")
        r = agent.refusal("set_credit_limit", customer_name="Ramesh",
                          limit_rupees="200")
        assert r["code"] == "BAD_AMOUNT"
        assert r["details"]["balance"]["display"] == "₹500.00"
        assert r["details"]["limit"]["display"] == "₹200.00"
