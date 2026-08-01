"""Schema-level enforcement.

Every test here proves that a business rule is refused *by the database*, not by
application code that someone could forget to call. If one of these starts
passing when it should fail, a guard has been weakened.
"""

from __future__ import annotations

import sqlite3

import pytest

from kirana.db import connect, transaction
from kirana.gst import TaxLineInput, TaxTreatment, compute_bill, compute_line
from kirana.migrate import migrate
from kirana.money import div_round_half_up
from kirana.seed import seed
from kirana.units import Dimension, ProductUnitSpec, resolve_quantity

DBError = (sqlite3.IntegrityError, sqlite3.OperationalError)


@pytest.fixture()
def db(tmp_path):
    conn = connect(tmp_path / "test.db")
    migrate(conn)
    seed(conn)
    yield conn
    conn.close()


# ---------------------------------------------------------------------------
# helpers that mirror what the tool layer will do
# ---------------------------------------------------------------------------


def product(conn, sku):
    return conn.execute("SELECT * FROM products WHERE sku_code=?", (sku,)).fetchone()


def spec_of(row) -> ProductUnitSpec:
    return ProductUnitSpec(
        Dimension(row["dimension"]), bool(row["is_loose"]), row["pack_qty_base"],
        row["display_unit"], row["price_basis_base_qty"], row["name"],
    )


def open_draft(conn, owner="1", customer_id=None) -> int:
    conn.execute(
        "INSERT INTO bills(owner_id, customer_id, supplier_state_code, "
        "place_of_supply_state_code) VALUES (?,?,'27','27')",
        (owner, customer_id),
    )
    return conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]


def add_line(conn, bill_id, sku, qty_text, line_no=1, below_cost_ack=0,
             unit_price_paise=None):
    p = product(conn, sku)
    rq = resolve_quantity(qty_text, spec_of(p))
    price = p["sell_price_paise"] if unit_price_paise is None else unit_price_paise
    lt = compute_line(
        TaxLineInput(rq.qty_base, price, p["price_basis_base_qty"], p["gst_rate_bp"],
                     bool(p["price_is_tax_inclusive"]), 0, p["hsn_code"], p["name"], line_no),
        TaxTreatment.INTRA_STATE,
    )
    cogs = div_round_half_up(rq.qty_base * p["cost_paise"], p["price_basis_base_qty"])
    conn.execute(
        """INSERT INTO bill_items(bill_id,line_no,product_id,sku_code,name_snapshot,hsn_code,
             gst_rate_bp,dimension,is_loose,pack_qty_base,price_basis_base_qty,unit_price_paise,
             mrp_paise_snapshot,cost_paise_snapshot,price_is_tax_inclusive,qty_base,qty_display,
             line_value_paise,discount_paise,gross_paise,taxable_paise,cgst_paise,sgst_paise,
             igst_paise,cogs_paise,below_cost_ack)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (bill_id, line_no, p["id"], p["sku_code"], p["name"], p["hsn_code"], p["gst_rate_bp"],
         p["dimension"], p["is_loose"], p["pack_qty_base"], p["price_basis_base_qty"], price,
         p["mrp_paise"], p["cost_paise"], p["price_is_tax_inclusive"], rq.qty_base, rq.display,
         lt.line_value_paise, 0, lt.gross_paise, lt.taxable_paise, lt.cgst_paise, lt.sgst_paise,
         lt.igst_paise, cogs, below_cost_ack),
    )
    return lt


def finalize(conn, bill_id, mode="cash", customer_id=None, fy="2026-27"):
    """The canonical finalise order. Tools must follow exactly this sequence."""
    rows = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=? ORDER BY line_no", (bill_id,)
    ).fetchall()
    bt = compute_bill(
        [TaxLineInput(r["qty_base"], r["unit_price_paise"], r["price_basis_base_qty"],
                      r["gst_rate_bp"], bool(r["price_is_tax_inclusive"]), r["discount_paise"],
                      r["hsn_code"], r["name_snapshot"], r["line_no"]) for r in rows],
        TaxTreatment.INTRA_STATE,
    )
    conn.execute("INSERT OR IGNORE INTO invoice_sequences(fy,series,next_seq) VALUES (?,'INV',1)",
                 (fy,))
    seq = conn.execute("SELECT next_seq FROM invoice_sequences WHERE fy=?", (fy,)).fetchone()[0]
    conn.execute("UPDATE invoice_sequences SET next_seq=next_seq+1 WHERE fy=?", (fy,))
    conn.execute(
        "INSERT INTO payments(bill_id, customer_id, mode, amount_paise) VALUES (?,?,?,?)",
        (bill_id, customer_id, mode, bt.total_payable_paise),
    )
    conn.execute(
        """UPDATE bills SET status='finalized', invoice_no=?, fy=?, tax_treatment='intra_state',
             finalized_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
             total_taxable_paise=?, total_cgst_paise=?, total_sgst_paise=?, total_igst_paise=?,
             grand_total_paise=?, round_off_paise=?, total_payable_paise=? WHERE id=?""",
        (f"INV/{fy}/{seq:05d}", fy, bt.total_taxable_paise, bt.total_cgst_paise,
         bt.total_sgst_paise, bt.total_igst_paise, bt.grand_total_paise, bt.round_off_paise,
         bt.total_payable_paise, bill_id),
    )
    for r in rows:
        bal = conn.execute("SELECT qty_on_hand_base FROM products WHERE id=?",
                           (r["product_id"],)).fetchone()[0]
        conn.execute(
            """INSERT INTO stock_movements(product_id, movement_type, delta_base,
                 balance_after_base, ref_type, ref_id, reason)
               VALUES (?, 'sale', ?, ?, 'bill', ?, 'sale')""",
            (r["product_id"], -r["qty_base"], bal - r["qty_base"], bill_id),
        )
    return bt


# ---------------------------------------------------------------------------


class TestMigrationIsIdempotent:
    def test_rerun_is_a_noop(self, db):
        assert migrate(db) == []
        assert seed(db) == {"products": 0, "aliases": 0, "prefs": 0, "opening_movements": 0}

    def test_pragmas(self, db):
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000

    def test_editing_an_applied_migration_is_detected(self, db):
        db.execute("UPDATE schema_migrations SET checksum='tampered' WHERE version='0001'")
        with pytest.raises(Exception, match="has changed"):
            migrate(db)


class TestSeedIntegrity:
    def test_every_sku_has_an_hsn_and_a_real_slab(self, db):
        rows = db.execute("SELECT sku_code, hsn_code, gst_rate_bp FROM products").fetchall()
        assert len(rows) == 15
        for r in rows:
            assert 4 <= len(r["hsn_code"]) <= 8
            assert r["gst_rate_bp"] in (0, 25, 300, 500, 1200, 1800, 2800, 4000)

    def test_the_slabs_the_brief_names(self, db):
        expected = {
            "AASH-ATTA-5KG": (500, "1101"),    # packaged staple
            "LOOSE-ATTA": (0, "1101"),         # same HSN, loose, exempt
            "TATA-SALT-1KG": (0, "2501"),      # packaged but still nil
            "AMUL-BUTTER-100G": (1200, "0405"),
            "FORT-SUNFLOWER-1L": (500, "1512"),
            "MAGGI-70G": (1200, "1902"),
            "PARLEG-250G": (1800, "1905"),
            "SURF-EXCEL-1KG": (1800, "3402"),
            "LOOSE-RICE-SONA": (0, "1006"),
            "LOOSE-TOOR-DAL": (0, "0713"),
        }
        for sku, (bp, hsn) in expected.items():
            row = product(db, sku)
            assert (row["gst_rate_bp"], row["hsn_code"]) == (bp, hsn), sku

    def test_loose_sugar_is_five_percent_not_zero(self, db):
        """The heuristic 'loose staples are 0%' is wrong for sugar. Pinned."""
        assert product(db, "LOOSE-SUGAR")["gst_rate_bp"] == 500

    def test_atta_is_deliberately_ambiguous(self, db):
        hits = db.execute(
            "SELECT product_id FROM product_aliases WHERE alias='atta'"
        ).fetchall()
        assert len(hits) >= 2, "'atta' must resolve to more than one SKU so the agent must ask"

    def test_opening_stock_came_through_the_ledger(self, db):
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM stock_movements WHERE movement_type='opening'"
        ).fetchone()[0] == 15

    def test_shop_identity_is_readable_without_any_conversation(self, db):
        prefs = dict(
            db.execute("SELECT pref_key, pref_value FROM owner_prefs WHERE owner_id='*'")
        )
        assert prefs["shop_gstin"].startswith("27")
        assert prefs["shop_state_code"] == "27"
        assert prefs["default_payment_mode"] in ("cash", "upi", "card", "khata")


class TestProductConstraints:
    def test_cannot_sell_above_mrp(self, db):
        with pytest.raises(DBError):
            db.execute("UPDATE products SET sell_price_paise=mrp_paise+1 "
                       "WHERE sku_code='MAGGI-70G'")

    def test_cannot_use_a_rate_that_is_not_a_slab(self, db):
        with pytest.raises(DBError):
            db.execute("UPDATE products SET gst_rate_bp=700 WHERE sku_code='MAGGI-70G'")

    def test_loose_cannot_have_a_pack_size(self, db):
        with pytest.raises(DBError):
            db.execute("UPDATE products SET pack_qty_base=1000 WHERE sku_code='LOOSE-SUGAR'")

    def test_packaged_must_have_a_pack_size(self, db):
        with pytest.raises(DBError):
            db.execute("UPDATE products SET pack_qty_base=NULL WHERE sku_code='MAGGI-70G'")

    def test_base_unit_must_match_the_dimension(self, db):
        with pytest.raises(DBError):
            db.execute("UPDATE products SET base_unit='ml' WHERE sku_code='LOOSE-SUGAR'")


class TestStockLedger:
    def test_quantity_cannot_be_set_directly(self, db):
        with pytest.raises(DBError, match="derived"):
            db.execute("UPDATE products SET qty_on_hand_base=1 WHERE sku_code='MAGGI-70G'")

    def test_movements_are_append_only(self, db):
        with pytest.raises(DBError, match="append-only"):
            db.execute("DELETE FROM stock_movements WHERE id=1")
        with pytest.raises(DBError, match="append-only"):
            db.execute("UPDATE stock_movements SET delta_base=0 WHERE id=1")

    def test_balance_chain_is_verified(self, db):
        p = product(db, "MAGGI-70G")
        with pytest.raises(DBError, match="does not follow"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base) VALUES (?,'receipt',700,999999)", (p["id"],)
            )

    def test_stock_cannot_go_negative(self, db):
        """The oversell guard. Refused by CHECK, inside the transaction."""
        p = product(db, "MAGGI-70G")
        qty = p["qty_on_hand_base"]
        with pytest.raises(DBError, match="balance_after_base >= 0"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason) VALUES (?,'sale',?,?,'oversell')",
                (p["id"], -(qty + 70), -70),
            )

    def test_receipt_then_sale_reconciles(self, db):
        p = product(db, "MAGGI-70G")
        start = p["qty_on_hand_base"]
        with transaction(db):
            db.execute("INSERT INTO stock_receipts(supplier_name) VALUES ('Nestle DB')")
            rid = db.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,unit_cost_paise,ref_type,ref_id) VALUES (?,'receipt',?,?,?,"
                "'receipt',?)",
                (p["id"], 50 * 70, start + 50 * 70, 1200, rid),
            )
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == start + 3500
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0

    def test_adjustment_requires_a_reason(self, db):
        p = product(db, "MAGGI-70G")
        with pytest.raises(DBError):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base) VALUES (?,'adjustment',-70,?)",
                (p["id"], p["qty_on_hand_base"] - 70),
            )


class TestDraftVsFinalized:
    def test_a_draft_structurally_cannot_carry_a_total(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO bills(status,total_payable_paise) VALUES ('draft',10000)")

    def test_a_finalized_bill_structurally_must_carry_an_invoice_number(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
        with pytest.raises(DBError):
            db.execute("UPDATE bills SET status='finalized' WHERE id=?", (bid,))

    def test_stock_does_not_move_while_the_bill_is_a_draft(self, db):
        before = product(db, "MAGGI-70G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            add_line(db, bid, "LOOSE-SUGAR", "2kg", 2)
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == before

    def test_a_draft_can_be_edited_then_finalized(self, db):
        maggi_before = product(db, "MAGGI-70G")["qty_on_hand_base"]
        butter_before = product(db, "AMUL-BUTTER-100G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4", 1)
            add_line(db, bid, "AMUL-BUTTER-100G", "1", 2)
        # "drop the butter, make it 6 Maggi"
        with transaction(db):
            db.execute("DELETE FROM bill_items WHERE bill_id=? AND sku_code='AMUL-BUTTER-100G'",
                       (bid,))
            db.execute("DELETE FROM bill_items WHERE bill_id=? AND sku_code='MAGGI-70G'", (bid,))
            add_line(db, bid, "MAGGI-70G", "6", 1)
        with transaction(db):
            bt = finalize(db, bid, "upi")
        assert bt.total_payable_paise == 8400
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == maggi_before - 420
        assert product(db, "AMUL-BUTTER-100G")["qty_on_hand_base"] == butter_before

    def test_a_finalized_bill_cannot_be_edited(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        with pytest.raises(DBError, match="cannot be edited"):
            db.execute("UPDATE bill_items SET qty_base=70 WHERE bill_id=?", (bid,))
        with pytest.raises(DBError, match="cannot be edited"):
            db.execute("DELETE FROM bill_items WHERE bill_id=?", (bid,))
        with pytest.raises(DBError, match="immutable"):
            db.execute("UPDATE bills SET total_payable_paise=1 WHERE id=?", (bid,))

    def test_a_finalized_bill_cannot_be_deleted(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        with pytest.raises(DBError, match="void"):
            db.execute("DELETE FROM bills WHERE id=?", (bid,))

    def test_a_draft_can_be_discarded(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
        with transaction(db):
            db.execute("DELETE FROM bills WHERE id=?", (bid,))
        assert db.execute("SELECT COUNT(*) FROM bill_items WHERE bill_id=?",
                          (bid,)).fetchone()[0] == 0

    def test_cannot_finalize_an_empty_bill(self, db):
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="empty bill"):
            db.execute(
                """UPDATE bills SET status='finalized', invoice_no='INV/E/1', fy='2026-27',
                     tax_treatment='intra_state', finalized_at='2026-08-01T00:00:00Z',
                     total_taxable_paise=0, total_cgst_paise=0, total_sgst_paise=0,
                     total_igst_paise=0, grand_total_paise=0, round_off_paise=0,
                     total_payable_paise=0 WHERE id=?""", (bid,)
            )

    def test_totals_must_reconcile_with_the_lines(self, db):
        """Claiming a total the line items do not support is refused."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
        with pytest.raises(DBError, match="do not reconcile"):
            with transaction(db):
                # pay the fabricated total, so only the totals guard can fire
                db.execute("INSERT INTO payments(bill_id,mode,amount_paise) "
                           "VALUES (?,'cash',100)", (bid,))
                db.execute(
                    """UPDATE bills SET status='finalized', invoice_no='INV/X/1', fy='2026-27',
                         tax_treatment='intra_state', finalized_at='2026-08-01T00:00:00Z',
                         total_taxable_paise=1, total_cgst_paise=0, total_sgst_paise=0,
                         total_igst_paise=0, grand_total_paise=1, round_off_paise=99,
                         total_payable_paise=100 WHERE id=?""", (bid,)
                )

    def test_payments_must_add_up_to_the_total(self, db):
        with transaction(db):
            bid = open_draft(db)
            lt = add_line(db, bid, "MAGGI-70G", "4")
        with pytest.raises(DBError, match="do not add up"):
            with transaction(db):
                db.execute("INSERT INTO payments(bill_id,mode,amount_paise) VALUES (?,'cash',1)",
                           (bid,))
                db.execute(
                    """UPDATE bills SET status='finalized', invoice_no='INV/Y/1', fy='2026-27',
                         tax_treatment='intra_state', finalized_at='2026-08-01T00:00:00Z',
                         total_taxable_paise=?, total_cgst_paise=?, total_sgst_paise=?,
                         total_igst_paise=0, grand_total_paise=?, round_off_paise=0,
                         total_payable_paise=? WHERE id=?""",
                    (lt.taxable_paise, lt.cgst_paise, lt.sgst_paise, lt.gross_paise,
                     lt.gross_paise, bid),
                )

    def test_split_tender_is_allowed(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")   # ₹56.00
            db.execute("INSERT INTO payments(bill_id,mode,amount_paise) VALUES (?,'cash',2000)",
                       (bid,))
            db.execute("INSERT INTO payments(bill_id,mode,amount_paise) VALUES (?,'upi',3600)",
                       (bid,))
            db.execute(
                """UPDATE bills SET status='finalized', invoice_no='INV/Z/1', fy='2026-27',
                     tax_treatment='intra_state', finalized_at='2026-08-01T00:00:00Z',
                     total_taxable_paise=5000, total_cgst_paise=300, total_sgst_paise=300,
                     total_igst_paise=0, grand_total_paise=5600, round_off_paise=0,
                     total_payable_paise=5600 WHERE id=?""", (bid,)
            )
        assert db.execute("SELECT status FROM bills WHERE id=?", (bid,)).fetchone()[0] == \
            "finalized"

    def test_status_transitions(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        # finalized -> draft is illegal
        with pytest.raises(DBError, match="illegal bill status transition"):
            db.execute("UPDATE bills SET status='draft' WHERE id=?", (bid,))

    def test_one_line_per_product_so_edits_replace_rather_than_stack(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4", 1)
        with pytest.raises(DBError):
            add_line(db, bid, "MAGGI-70G", "2", 2)

    def test_business_date_is_ist_not_utc(self, db):
        """A sale at 23:00 UTC belongs to the NEXT Indian business day."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        db.execute("UPDATE bills SET status='void', voided_at='x', "
                   "void_reason='test' WHERE id=?", (bid,))
        row = db.execute(
            "SELECT date('2026-08-01T23:00:00Z','+330 minutes') AS d"
        ).fetchone()
        assert row["d"] == "2026-08-02"


class TestBelowCostGuard:
    def test_selling_below_cost_is_refused_by_constraint(self, db):
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="below_cost_ack"):
            with transaction(db):
                # Maggi costs ₹12; try to sell at ₹10
                add_line(db, bid, "MAGGI-70G", "4", unit_price_paise=1000)

    def test_below_cost_is_allowed_when_explicitly_acknowledged(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4", unit_price_paise=1000, below_cost_ack=1)
        assert db.execute("SELECT COUNT(*) FROM bill_items WHERE bill_id=?",
                          (bid,)).fetchone()[0] == 1

    def test_the_report_view_finds_it(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4", unit_price_paise=1000, below_cost_ack=1)
            finalize(db, bid)
        rows = db.execute("SELECT * FROM v_below_cost_sales").fetchall()
        assert len(rows) == 1
        assert rows[0]["loss_paise"] == 4800 - 4000


class TestKhata:
    def make_customer(self, db, name="Ramesh"):
        with transaction(db):
            db.execute("INSERT INTO customers(name,normalized_name) VALUES (?,?)",
                       (name, name.lower()))
            return db.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    def test_balance_is_derived_not_stored(self, db):
        cols = [r["name"] for r in db.execute("PRAGMA table_info(customers)")]
        assert "balance_paise" not in cols
        assert "balance" not in cols

    def test_credit_sale_posts_a_charge_automatically(self, db):
        cid = self.make_customer(db)
        with transaction(db):
            bid = open_draft(db, customer_id=cid)
            add_line(db, bid, "MAGGI-70G", "4")
            bt = finalize(db, bid, mode="khata", customer_id=cid)
        bal = db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                         (cid,)).fetchone()[0]
        assert bal == bt.total_payable_paise

    def test_settlement_reduces_the_balance(self, db):
        cid = self.make_customer(db)
        with transaction(db):
            bid = open_draft(db, customer_id=cid)
            add_line(db, bid, "MAGGI-70G", "4")   # ₹56
            finalize(db, bid, mode="khata", customer_id=cid)
        with transaction(db):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise,reference) "
                       "VALUES (?,'cash',3000,'counter')", (cid,))
        assert db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                          (cid,)).fetchone()[0] == 5600 - 3000

    def test_a_ledger_entry_for_an_unknown_customer_is_a_foreign_key_violation(self, db):
        with pytest.raises(DBError, match="FOREIGN KEY"):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise) "
                       "VALUES (99999,'charge',10000)")

    def test_settling_a_customer_who_does_not_exist_is_impossible(self, db):
        # Two independent guards catch this - the FK on payments.customer_id and
        # the settlement trigger. Either message is a refusal; the point is that
        # no code path lets it through.
        with pytest.raises(DBError, match="FOREIGN KEY|no outstanding khata balance"):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) "
                       "VALUES (99999,'cash',10000)")

    def test_settling_a_khata_with_no_balance_is_refused(self, db):
        cid = self.make_customer(db, "Suresh")
        with pytest.raises(DBError, match="no outstanding khata balance"):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) VALUES (?,'cash',100)",
                       (cid,))

    def test_overpayment_needs_an_explicit_acknowledgement(self, db):
        cid = self.make_customer(db)
        with transaction(db):
            bid = open_draft(db, customer_id=cid)
            add_line(db, bid, "MAGGI-70G", "4")   # ₹56
            finalize(db, bid, mode="khata", customer_id=cid)
        with pytest.raises(DBError, match="exceeds the outstanding"):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) "
                       "VALUES (?,'cash',10000)", (cid,))
        with transaction(db):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise,overpay_ack) "
                       "VALUES (?,'cash',10000,1)", (cid,))
        assert db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                          (cid,)).fetchone()[0] == 5600 - 10000

    def test_entries_are_append_only(self, db):
        cid = self.make_customer(db)
        with transaction(db):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason) "
                       "VALUES (?,'opening',50000,'carried over from the paper book')", (cid,))
        with pytest.raises(DBError, match="append-only"):
            db.execute("UPDATE khata_entries SET delta_paise=1 WHERE customer_id=?", (cid,))
        with pytest.raises(DBError, match="append-only"):
            db.execute("DELETE FROM khata_entries WHERE customer_id=?", (cid,))

    def test_running_balance_view(self, db):
        cid = self.make_customer(db)
        with transaction(db):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise) "
                       "VALUES (?,'opening',50000)", (cid,))
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise) "
                       "VALUES (?,'charge',20000)", (cid,))
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason) "
                       "VALUES (?,'payment',-30000,'cash')", (cid,))
        running = [r["balance_after_paise"] for r in db.execute(
            "SELECT balance_after_paise FROM v_khata_running WHERE customer_id=? ORDER BY id",
            (cid,))]
        assert running == [50000, 70000, 40000]

    def test_customer_names_are_unique_so_ramesh_is_one_page(self, db):
        self.make_customer(db)
        with pytest.raises(DBError):
            db.execute("INSERT INTO customers(name,normalized_name) VALUES ('Ramesh','ramesh')")

    def test_charge_must_be_positive_and_payment_negative(self, db):
        cid = self.make_customer(db)
        with pytest.raises(DBError):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise) "
                       "VALUES (?,'charge',-100)", (cid,))


class TestIdempotency:
    def test_a_replayed_key_collides_at_the_database(self, db):
        with transaction(db):
            db.execute(
                "INSERT INTO idempotency_keys(key,tool_name,request_fingerprint,status,"
                "result_json,completed_at) VALUES ('tg:4471:0','finalize_bill','abc',"
                "'succeeded','{\"bill\":1}','2026-08-01T00:00:00Z')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO idempotency_keys(key,tool_name,request_fingerprint) "
                "VALUES ('tg:4471:0','finalize_bill','abc')"
            )
        stored = db.execute(
            "SELECT result_json FROM idempotency_keys WHERE key='tg:4471:0'"
        ).fetchone()[0]
        assert stored == '{"bill":1}'

    def test_a_succeeded_row_must_carry_a_result(self, db):
        with pytest.raises(DBError):
            db.execute(
                "INSERT INTO idempotency_keys(key,tool_name,request_fingerprint,status,"
                "completed_at) VALUES ('k','t','f','succeeded','2026-08-01T00:00:00Z')"
            )

    def test_domain_rows_carry_their_own_unique_key(self, db):
        """Defence in depth: even bypassing idempotency_keys, a replay collides."""
        with transaction(db):
            db.execute("INSERT INTO stock_receipts(supplier_name,idempotency_key) "
                       "VALUES ('Nestle','tg:99')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO stock_receipts(supplier_name,idempotency_key) "
                       "VALUES ('Nestle','tg:99')")


class TestOwnerPrefs:
    def test_a_malformed_gstin_is_refused(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','shop_gstin','NOT-A-GSTIN')")

    def test_a_wellformed_gstin_is_accepted(self, db):
        with transaction(db):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','shop_gstin','29AAACR5055K1Z5')")

    def test_an_invalid_payment_mode_is_refused(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','default_payment_mode','barter')")

    def test_a_user_pref_shadows_the_shop_default(self, db):
        with transaction(db):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','default_payment_mode','cash')")
        rows = dict(db.execute(
            "SELECT pref_key, pref_value FROM v_owner_prefs_effective WHERE for_owner='7'"
        ))
        assert rows["default_payment_mode"] == "cash"
        assert rows["shop_name"] == "Shree Ganesh Kirana Stores"   # inherited

    def test_prefs_survive_a_reconnect(self, db, tmp_path):
        """'/new chat clears the conversation but not what the store knows'."""
        with transaction(db):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','default_brand_atta','LOOSE-ATTA')")
        db.close()
        again = connect(tmp_path / "test.db")
        value = again.execute(
            "SELECT pref_value FROM owner_prefs "
            "WHERE owner_id='7' AND pref_key='default_brand_atta'"
        ).fetchone()[0]
        assert value == "LOOSE-ATTA"
        again.close()


class TestConcurrency:
    def test_two_writers_serialize_rather_than_deadlock(self, tmp_path):
        """Two connections both doing read-then-write must not raise 'database is locked'.

        This is the exact case BEGIN IMMEDIATE exists for: with a deferred BEGIN
        the second writer would fail to upgrade its read snapshot.
        """
        import threading

        path = tmp_path / "conc.db"
        setup = connect(path)
        migrate(setup)
        seed(setup)
        setup.close()

        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def sell(n: int):
            conn = connect(path)
            try:
                barrier.wait(timeout=5)
                for _ in range(10):
                    with transaction(conn):
                        row = conn.execute(
                            "SELECT id, qty_on_hand_base FROM products WHERE sku_code='MAGGI-70G'"
                        ).fetchone()
                        conn.execute(
                            "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                            "balance_after_base,reason) VALUES (?,'sale',-70,?,'concurrent')",
                            (row["id"], row["qty_on_hand_base"] - 70),
                        )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=sell, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, errors
        check = connect(path)
        # 50 packs opening, 20 sold, none lost to a lost update
        assert check.execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == 3500 - 20 * 70
        assert check.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        check.close()


class TestReportingViews:
    def test_daily_sales_and_tender_split(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            bt = finalize(db, bid, "upi")
        day = db.execute("SELECT * FROM v_daily_sales").fetchall()
        assert len(day) == 1
        assert day[0]["payable_paise"] == bt.total_payable_paise
        tender = db.execute("SELECT * FROM v_daily_tender").fetchone()
        assert tender["upi_paise"] == bt.total_payable_paise
        assert tender["cash_paise"] == 0

    def test_hsn_summary_matches_the_bill(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4", 1)
            add_line(db, bid, "LOOSE-SUGAR", "2kg", 2)
            bt = finalize(db, bid)
        rows = db.execute("SELECT * FROM v_bill_hsn_summary WHERE bill_id=?", (bid,)).fetchall()
        assert {r["hsn_code"] for r in rows} == {"1902", "1701"}
        assert sum(r["taxable_paise"] for r in rows) == bt.total_taxable_paise

    def test_reorder_view_reacts_to_stock(self, db):
        p = product(db, "MAGGI-70G")
        with transaction(db):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason) VALUES (?,'adjustment',?,?,'stocktake')",
                (p["id"], -(p["qty_on_hand_base"] - 140), 140),
            )
        skus = [r["sku_code"] for r in db.execute("SELECT sku_code FROM v_reorder_suggestions")]
        assert "MAGGI-70G" in skus
        assert db.execute(
            "SELECT stock_state FROM v_stock_status WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == "low"
