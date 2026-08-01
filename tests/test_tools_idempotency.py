"""Hard part #5: Telegram redelivers updates.

The rule under test: **a replay returns the original stored result and applies
nothing.** Not "applies it again but harmlessly" — the stock, the invoice serial
and the khata must all be exactly where the first attempt left them.
"""

from __future__ import annotations

import sqlite3

import pytest
from tools_fixtures import agent, ctx, db_path, sku

from kirana.tools.idempotency import derive_key, fingerprint

__all__ = ["agent", "ctx", "db_path", "sku"]


def on_hand(ctx, code: str) -> int:
    return ctx.connection().execute(
        "SELECT qty_on_hand_base FROM products WHERE sku_code=?", (code,)).fetchone()[0]


class TestTheKeyItself:
    def test_the_model_cannot_supply_one(self):
        """Not in any schema. A model-minted key is not replay protection."""
        from kirana.tools import REGISTRY
        for spec in REGISTRY.values():
            assert "idempotency_key" not in spec.schema["properties"], spec.name

    def test_the_key_is_derived_from_the_telegram_update_id(self):
        key = derive_key("tg:7:4471", "finalize_bill", {"bill_id": "3"})
        assert key.startswith("tg:7:4471#finalize_bill#")

    def test_the_same_update_replayed_derives_the_same_key(self):
        a = derive_key("tg:7:4471", "receive_stock", {"lines": [{"sku_code": "X"}]})
        b = derive_key("tg:7:4471", "receive_stock", {"lines": [{"sku_code": "X"}]})
        assert a == b

    def test_different_calls_in_one_turn_get_different_keys(self):
        """One message can legitimately cause several distinct mutations."""
        a = derive_key("tg:7:4471", "receive_stock", {"lines": [{"sku_code": "X"}]})
        b = derive_key("tg:7:4471", "receive_stock", {"lines": [{"sku_code": "Y"}]})
        c = derive_key("tg:7:4471", "open_bill", {})
        assert len({a, b, c}) == 3

    def test_no_turn_key_means_no_replay_protection_and_that_is_visible(self):
        a = derive_key(None, "open_bill", {})
        b = derive_key(None, "open_bill", {})
        assert a != b and a.startswith("no-turn:")


class TestReplay:
    def test_a_redelivered_stock_receipt_does_not_double_receive(self, agent, ctx, sku):
        code = sku("maggi")
        before = on_hand(ctx, code)
        agent.turn("tg:7:4471")
        first = agent("receive_stock",
                      lines=[{"sku_code": code, "quantity": "50 packets"}])
        assert first["ok"] and "replayed" not in first
        assert on_hand(ctx, code) == before + 3500

        # Telegram sends the very same update again
        agent.turn("tg:7:4471")
        second = agent("receive_stock",
                       lines=[{"sku_code": code, "quantity": "50 packets"}])
        assert second["replayed"] is True
        assert second["data"] == first["data"], "the ORIGINAL result, verbatim"
        assert on_hand(ctx, code) == before + 3500, "nothing applied twice"
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM stock_receipts").fetchone()[0] == 1

    def test_a_redelivered_finalize_does_not_cut_a_second_invoice(self, agent, ctx, sku):
        code = sku("maggi")
        before = on_hand(ctx, code)
        agent.turn("tg:7:1")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": code, "quantity": "6"}])

        agent.turn("tg:7:2")
        first = agent("finalize_bill", bill_id=str(bill_id),
                      payments=[{"mode": "cash"}])
        agent.turn("tg:7:2")
        second = agent("finalize_bill", bill_id=str(bill_id),
                       payments=[{"mode": "cash"}])

        assert second["replayed"] is True
        assert second["data"]["invoice_no"] == first["data"]["invoice_no"]
        assert on_hand(ctx, code) == before - 420
        conn = ctx.connection()
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE bill_id=?",
                            (bill_id,)).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM stock_movements WHERE ref_type='bill' AND ref_id=?",
            (bill_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT next_seq FROM invoice_sequences").fetchone()[0] == 2

    def test_a_second_finalize_in_a_new_turn_is_still_safe(self, agent, ctx, sku):
        """Defence in depth: a *different* key must not double-bill either."""
        code = sku("maggi")
        agent.turn("tg:7:1")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        agent.ok("add_bill_lines", bill_id=str(bill_id),
                 lines=[{"sku_code": code, "quantity": "6"}])
        agent.turn("tg:7:2")
        first = agent.ok("finalize_bill", bill_id=str(bill_id),
                         payments=[{"mode": "cash"}])
        agent.turn("tg:7:99")
        again = agent.ok("finalize_bill", bill_id=str(bill_id),
                         payments=[{"mode": "cash"}])
        assert again["already_finalized"] is True
        assert again["bill"]["invoice_no"] == first["invoice_no"]
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM stock_movements WHERE ref_id=? AND ref_type='bill'",
            (bill_id,)).fetchone()[0] == 1

    def test_a_redelivered_khata_payment_does_not_credit_twice(self, agent, ctx, sku):
        agent.ok("create_customer", name="Ramesh", opening_balance_rupees="500")
        agent.turn("tg:7:10")
        first = agent("record_khata_payment", customer_name="Ramesh",
                      amount_rupees="300")
        agent.turn("tg:7:10")
        second = agent("record_khata_payment", customer_name="Ramesh",
                       amount_rupees="300")
        assert second["replayed"] is True
        assert agent.ok("get_khata_statement",
                        customer_name="Ramesh")["balance"]["display"] == "₹200.00"
        assert first["data"]["balance_now"] == second["data"]["balance_now"]

    def test_a_redelivered_ad_hoc_charge_collides_on_the_ledger_row_too(
            self, agent, ctx, sku):
        agent.ok("create_customer", name="Ramesh")
        agent.turn("tg:7:11")
        agent.ok("record_khata_charge", customer_name="Ramesh", amount_rupees="500",
                 reason="groceries")
        conn = ctx.connection()
        key = conn.execute(
            "SELECT idempotency_key FROM khata_entries ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        # even bypassing the central table entirely, the row itself collides
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO khata_entries(customer_id, entry_type, delta_paise, reason,"
                " idempotency_key) VALUES (1,'charge',50000,'again',?)", (key,))


class TestRefusalsDoNotBurnTheKey:
    def test_the_identical_call_can_be_retried_after_a_refusal(self, agent, sku):
        """A refusal has no effect, so it must not be remembered as one.

        The key is ``turn_key # tool # hash(args)``, so this needs the *same*
        arguments in the *same* turn — otherwise the retry has a different key
        and the test proves nothing. What changes between the two calls is the
        world, not the call: the customer did not exist, then did.

        This used to be written with the below-cost handshake (refuse, then the
        same call plus the token, in one turn). That was demonstrating audit
        finding C3 as though it were a feature: the model answering its own
        question with nothing sent to the owner. The token handshake now refuses
        that, so the key-release property is pinned with a refusal that has
        nothing to do with confirmation.
        """
        agent.turn("tg:7:20")
        assert agent.refusal("record_khata_payment", customer_name="Ramesh",
                             amount_rupees="100")["code"] == "UNKNOWN_CUSTOMER"

        agent.ok("create_customer", name="Ramesh", opening_balance_rupees="500")

        # byte-identical call, same turn, therefore the same idempotency key
        data = agent.ok("record_khata_payment", customer_name="Ramesh",
                        amount_rupees="100")
        assert data["balance_now"]["display"] == "₹400.00"
        assert "replayed" not in data

    def test_a_confirmation_retry_is_not_blocked_by_the_key(self, agent, sku):
        """The handshake still has to be able to complete across two turns."""
        code = sku("maggi")
        agent.turn("tg:7:20a")
        bill_id = agent.ok("open_bill")["bill"]["bill_id"]
        line = {"sku_code": code, "quantity": "4", "override_unit_price_rupees": "10"}
        r = agent.refusal("add_bill_lines", bill_id=str(bill_id), lines=[line])
        agent.turn("tg:7:20b")
        data = agent.ok("add_bill_lines", bill_id=str(bill_id), lines=[
            {**line, "confirm_token": r["details"]["confirm_token"]}])
        assert data["bill"]["lines"][0]["below_cost_acknowledged"] is True

    def test_a_refused_key_is_released(self, agent, ctx, sku):
        agent.turn("tg:7:21")
        agent.refusal("receive_stock", lines=[{"sku_code": "NOPE", "quantity": "1"}])
        assert ctx.connection().execute(
            "SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0


class TestSameKeyDifferentPayload:
    """The nastier case. Only reachable on the explicit-key path, and refused there.

    On the derived path the payload fingerprint is *inside* the key, so a
    different payload is a different key by construction. An explicit key comes
    from a scheduled job, a CLI or a test — and reusing one for a different
    request is a client bug, not a redelivery. We refuse and return nothing,
    because the stored result answers a different question and handing it back
    would report success for work that was never done.
    """

    def test_it_is_refused_and_nothing_is_applied(self, agent, ctx, sku):
        code = sku("maggi")
        before = on_hand(ctx, code)
        agent.ok("receive_stock", idempotency_key="job:nightly:1",
                 lines=[{"sku_code": code, "quantity": "10 packets"}])
        assert on_hand(ctx, code) == before + 700

        out = agent("receive_stock", idempotency_key="job:nightly:1",
                    lines=[{"sku_code": code, "quantity": "99 packets"}])
        assert out["ok"] is False
        assert out["refusal"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert out["refusal"]["details"]["originally_used_by"] == "receive_stock"
        assert (out["refusal"]["details"]["original_fingerprint"]
                != out["refusal"]["details"]["this_fingerprint"])
        assert on_hand(ctx, code) == before + 700, "the second payload was not applied"
        assert "data" not in out, "and no stale result was passed off as this one"

    def test_the_same_key_for_a_different_tool_is_also_refused(self, agent, sku):
        agent.ok("receive_stock", idempotency_key="k1",
                 lines=[{"sku_code": sku("maggi"), "quantity": "1 packet"}])
        out = agent("open_bill", idempotency_key="k1")
        assert out["refusal"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    def test_an_identical_explicit_replay_still_returns_the_original(self, agent, sku):
        args = {"lines": [{"sku_code": sku("maggi"), "quantity": "10 packets"}]}
        first = agent("receive_stock", idempotency_key="k2", **args)
        second = agent("receive_stock", idempotency_key="k2", **args)
        assert second["replayed"] is True
        assert second["data"] == first["data"]

    def test_the_fingerprint_ignores_key_ordering_but_not_values(self):
        a = fingerprint("t", {"x": 1, "y": 2})
        b = fingerprint("t", {"y": 2, "x": 1})
        c = fingerprint("t", {"x": 1, "y": 3})
        assert a == b != c


class TestReadOnlyToolsAreNotWrapped:
    def test_asking_twice_is_free_and_not_a_replay(self, agent):
        agent.turn("tg:7:30")
        first = agent("find_products", queries=["maggi"])
        second = agent("find_products", queries=["maggi"])
        assert "replayed" not in first and "replayed" not in second
        assert first["data"] == second["data"]
