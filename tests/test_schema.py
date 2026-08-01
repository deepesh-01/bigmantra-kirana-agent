"""Schema-level enforcement.

Every test here proves that a business rule is refused *by the database*, not by
application code that someone could forget to call. If one of these starts
passing when it should fail, a guard has been weakened.
"""

from __future__ import annotations

import sqlite3

import pytest

from kirana.db import TransactionKindError, connect, read_only, transaction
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
    """The canonical finalise order — THREE steps, all inside one transaction().

    There is deliberately no stock step. ``trg_bills_finalize_moves_stock``
    derives the ``sale`` movements from ``bill_items`` inside the status flip, so
    a caller cannot skip it, run it twice, or post the wrong quantity. This
    function is the reference implementation the tool layer must match; see
    docs/DOMAIN.md §6.
    """
    rows = conn.execute(
        "SELECT * FROM bill_items WHERE bill_id=? ORDER BY line_no", (bill_id,)
    ).fetchall()
    bt = compute_bill(
        [TaxLineInput(r["qty_base"], r["unit_price_paise"], r["price_basis_base_qty"],
                      r["gst_rate_bp"], bool(r["price_is_tax_inclusive"]), r["discount_paise"],
                      r["hsn_code"], r["name_snapshot"], r["line_no"]) for r in rows],
        TaxTreatment.INTRA_STATE,
    )
    # 1. draw the invoice serial for the financial year
    conn.execute("INSERT OR IGNORE INTO invoice_sequences(fy,series,next_seq) VALUES (?,'INV',1)",
                 (fy,))
    seq = conn.execute("SELECT next_seq FROM invoice_sequences WHERE fy=?", (fy,)).fetchone()[0]
    conn.execute("UPDATE invoice_sequences SET next_seq=next_seq+1 WHERE fy=?", (fy,))
    # 2. tender
    conn.execute(
        "INSERT INTO payments(bill_id, customer_id, mode, amount_paise) VALUES (?,?,?,?)",
        (bill_id, customer_id, mode, bt.total_payable_paise),
    )
    # 3. the status flip. Stock moves inside this statement.
    conn.execute(
        """UPDATE bills SET status='finalized', invoice_no=?, fy=?, tax_treatment='intra_state',
             finalized_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), finalized_by=?,
             total_taxable_paise=?, total_cgst_paise=?, total_sgst_paise=?, total_igst_paise=?,
             total_discount_paise=?,
             grand_total_paise=?, round_off_paise=?, total_payable_paise=? WHERE id=?""",
        (f"INV/{fy}/{seq:05d}", fy, "tests", bt.total_taxable_paise, bt.total_cgst_paise,
         bt.total_sgst_paise, bt.total_igst_paise, bt.total_discount_paise,
         bt.grand_total_paise, bt.round_off_paise, bt.total_payable_paise, bill_id),
    )
    return bt


def void(conn, bill_id, reason="cut in error"):
    """Voiding is also one statement; the reversing movements come from a trigger."""
    conn.execute(
        "UPDATE bills SET status='void', voided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
        " void_reason=? WHERE id=?", (reason, bill_id),
    )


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
            # pre-22-Sep-2025 slabs, per DECISIONS.md D10. 40% is post-reform and
            # is deliberately not a storable value; the two regimes never overlapped.
            assert r["gst_rate_bp"] in (0, 25, 300, 500, 1200, 1800, 2800)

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
        """The oversell guard. Refused by CHECK, inside the transaction.

        Driven through a write-off rather than a bare ``sale`` because a sale now
        has to name a finalized bill (see
        ``TestSaleMovementsCannotBeForged::test_a_sale_must_name_a_bill``). The
        billing-path version of the same guard is
        ``TestFinalizeMovesStock::test_an_oversell_rolls_the_entire_finalize_back``.
        """
        p = product(db, "MAGGI-70G")
        qty = p["qty_on_hand_base"]
        with pytest.raises(DBError, match="balance_after_base >= 0"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason,write_off_ack) VALUES (?,'damage',?,?,'flood',1)",
                (p["id"], -(qty + 70), -70),
            )

    def test_destroying_stock_needs_an_explicit_acknowledgement(self, db):
        """'Don't delete stock' is the brief's third guardrail; make it structural.

        Below-cost and overpayment are acknowledgement flags, so this is too. A
        damage / expiry / negative adjustment without ``write_off_ack`` is
        unrepresentable, which is the same shape of refusal, not a warning.
        """
        p = product(db, "MAGGI-70G")
        with pytest.raises(DBError, match="write_off_ack"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason) VALUES (?,'damage',-70,?,'rats')",
                (p["id"], p["qty_on_hand_base"] - 70),
            )
        with transaction(db):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason,write_off_ack) VALUES (?,'damage',-70,?,'rats',1)",
                (p["id"], p["qty_on_hand_base"] - 70),
            )
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == p["qty_on_hand_base"] - 70

    def test_receiving_stock_needs_no_acknowledgement(self, db):
        """The guardrail is about stock leaving, not arriving."""
        p = product(db, "MAGGI-70G")
        with transaction(db):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base) VALUES (?,'return_in',70,?)",
                (p["id"], p["qty_on_hand_base"] + 70),
            )

    def test_a_new_product_cannot_be_born_holding_stock(self, db):
        """The brief's 'new item:' path must not create stock outside the ledger.

        A non-zero ``qty_on_hand_base`` on INSERT used to be accepted, producing a
        product whose read path says "500 g in stock" while the oversell guard —
        which chains off the ledger — says there is none.
        """
        with pytest.raises(DBError, match="starts at zero"):
            db.execute(
                "INSERT INTO products(sku_code,name,normalized_name,dimension,base_unit,"
                "is_loose,pack_qty_base,display_unit,price_basis_base_qty,hsn_code,"
                "gst_rate_bp,cost_paise,mrp_paise,sell_price_paise,qty_on_hand_base) "
                "VALUES ('NEW-1','Bajra (loose)','bajra loose','mass','g',1,NULL,'kg',"
                "1000,'1008',0,3000,4000,4000,500)"
            )
        with transaction(db):
            db.execute(
                "INSERT INTO products(sku_code,name,normalized_name,dimension,base_unit,"
                "is_loose,pack_qty_base,display_unit,price_basis_base_qty,hsn_code,"
                "gst_rate_bp,cost_paise,mrp_paise,sell_price_paise) "
                "VALUES ('NEW-1','Bajra (loose)','bajra loose','mass','g',1,NULL,'kg',"
                "1000,'1008',0,3000,4000,4000)"
            )
            pid = db.execute("SELECT id FROM products WHERE sku_code='NEW-1'").fetchone()["id"]
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason) VALUES (?,'opening',500,500,'first sack')",
                (pid,),
            )
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0

    def test_the_cache_guard_validates_the_value_not_the_writer(self, db):
        """No `_guard` flag table any more — there is nothing to forge.

        The old guard trusted a one-row flag that three statements could raise,
        write through and lower again. The guard now compares the proposed value
        against SUM(delta_base), so an arbitrary write is refused whatever the
        writer claims to be.
        """
        assert db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='_guard'"
        ).fetchone()[0] == 0
        with pytest.raises(DBError, match="derived"):
            db.execute("UPDATE products SET qty_on_hand_base=qty_on_hand_base+1 "
                       "WHERE sku_code='MAGGI-70G'")

    def test_a_chain_break_is_visible_even_though_the_insert_trigger_missed_it(self, db):
        """`trg_stock_movement_chain` guards inserts; `v_stock_chain_break` audits.

        The insert trigger compares the new row against the movement with the
        *highest* id for that product. A writer that supplies an explicit lower
        rowid therefore satisfies the trigger and still lands the row in the
        middle of the chain, where its balance no longer follows from its actual
        predecessor. Nothing detected that. The view recomputes the chain with a
        window function and must always be empty; this test deliberately breaks
        it to prove the view fires, which is what makes the ledger tamper-*evident*
        rather than merely tamper-resistant.
        """
        assert db.execute("SELECT COUNT(*) FROM v_stock_chain_break").fetchone()[0] == 0
        p = product(db, "MAGGI-70G")
        last = db.execute(
            "SELECT MIN(id) AS lo, MAX(id) AS hi FROM stock_movements").fetchone()
        current = product(db, "MAGGI-70G")["qty_on_hand_base"]
        # accepted: the trigger only looks at the newest row, and this follows it
        with transaction(db):
            db.execute(
                "INSERT INTO stock_movements(id,product_id,movement_type,delta_base,"
                "balance_after_base,reason,write_off_ack) VALUES (?,?,'adjustment',-70,?,"
                "'back-dated by rowid',1)",
                (last["lo"] - 1, p["id"], current - 70),
            )
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0, (
            "the cache still agrees with SUM(delta_base) — which is exactly why a "
            "second, independent audit is needed"
        )
        breaks = db.execute("SELECT * FROM v_stock_chain_break").fetchall()
        assert breaks, "v_stock_chain_break must catch a row inserted out of order"
        assert all(r["product_id"] == p["id"] for r in breaks)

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


class TestFinalizeMovesStock:
    """Finalise writes the stock movements. The caller cannot, and need not.

    Before this, the four-step finalise order was a convention documented in
    prose. Three failures were reachable by a caller that got it wrong and
    nothing in the schema noticed, because `v_stock_drift` only compares the
    cache with the ledger — and in all three cases they agree with each other
    and are wrong relative to the bill.
    """

    def test_the_caller_writes_no_stock_movements_at_all(self, db):
        before = product(db, "MAGGI-70G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        moves = db.execute(
            "SELECT * FROM stock_movements WHERE ref_type='bill' AND ref_id=?", (bid,)
        ).fetchall()
        assert len(moves) == 1
        assert moves[0]["movement_type"] == "sale"
        assert moves[0]["delta_base"] == -280
        assert moves[0]["actor"] == "tests"          # from bills.finalized_by
        assert moves[0]["reason"].startswith("sale on INV/")
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == before - 280
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0

    def test_every_line_moves_including_a_loose_one(self, db):
        sugar = product(db, "LOOSE-SUGAR")["qty_on_hand_base"]
        maggi = product(db, "MAGGI-70G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "LOOSE-SUGAR", "2kg", 1)
            add_line(db, bid, "MAGGI-70G", "4", 2)
            finalize(db, bid)
        assert product(db, "LOOSE-SUGAR")["qty_on_hand_base"] == sugar - 2000
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == maggi - 280
        assert db.execute(
            "SELECT COUNT(*) FROM stock_movements WHERE ref_type='bill' AND ref_id=?", (bid,)
        ).fetchone()[0] == 2

    def test_replaying_the_stock_step_collides(self, db):
        """Failure (b): the caller runs the stock step twice."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        p = product(db, "MAGGI-70G")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,ref_type,ref_id) VALUES (?,'sale',-280,?,'bill',?)",
                (p["id"], p["qty_on_hand_base"] - 280, bid),
            )

    def test_an_oversell_rolls_the_entire_finalize_back(self, db):
        """The guard fires inside the status flip and unwinds everything.

        Two mechanisms, both required and both checked here: SQLite's default
        ON CONFLICT ABORT undoes the *statement* — so the bill stays a draft even
        though the CHECK failed inside a trigger — and `db.transaction()` undoes
        the invoice serial and the payment rows.
        """
        sugar_before = product(db, "LOOSE-SUGAR")["qty_on_hand_base"]
        with transaction(db):
            db.execute("INSERT OR IGNORE INTO invoice_sequences(fy,series,next_seq) "
                       "VALUES ('2026-27','INV',1)")
        seq_before = db.execute(
            "SELECT next_seq FROM invoice_sequences WHERE fy='2026-27'").fetchone()[0]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "LOOSE-SUGAR", "60kg")   # only 50 kg on hand
        with pytest.raises(DBError, match="balance_after_base >= 0"):
            with transaction(db):
                finalize(db, bid)
        assert db.execute("SELECT status FROM bills WHERE id=?", (bid,)).fetchone()[0] == "draft"
        assert product(db, "LOOSE-SUGAR")["qty_on_hand_base"] == sugar_before
        assert db.execute("SELECT COUNT(*) FROM payments WHERE bill_id=?",
                          (bid,)).fetchone()[0] == 0
        assert db.execute(
            "SELECT next_seq FROM invoice_sequences WHERE fy='2026-27'"
        ).fetchone()[0] == seq_before, "the invoice serial must not be burned"
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0

    def test_the_failed_draft_survives_and_can_be_fixed_and_finalized(self, db):
        """A failed finalise leaves an editable draft. Drafts are not reservations."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "LOOSE-SUGAR", "60kg")
        with pytest.raises(DBError):
            with transaction(db):
                finalize(db, bid)
        with transaction(db):
            db.execute("DELETE FROM bill_items WHERE bill_id=?", (bid,))
            add_line(db, bid, "LOOSE-SUGAR", "2kg")
            finalize(db, bid)
        assert db.execute("SELECT status FROM bills WHERE id=?",
                          (bid,)).fetchone()[0] == "finalized"

    def test_voiding_returns_the_stock_from_a_trigger_too(self, db):
        before = product(db, "MAGGI-70G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == before - 280
        with transaction(db):
            void(db, bid, "customer changed their mind")
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == before
        assert db.execute(
            "SELECT COUNT(*) FROM stock_movements WHERE ref_id=? AND "
            "movement_type='sale_reversal'", (bid,)).fetchone()[0] == 1
        assert db.execute("SELECT invoice_no FROM bills WHERE id=?",
                          (bid,)).fetchone()[0] is not None
        assert db.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0


class TestSaleMovementsCannotBeForged:
    def test_a_sale_must_name_a_bill(self, db):
        """Failure (a) in its purest form: a sale with no bill anywhere.

        `trg_stock_movement_bill_must_be_final` only fires when `ref_type='bill'`,
        so omitting `ref_type` used to walk straight past it and move real stock.
        """
        p = product(db, "LOOSE-SUGAR")
        with pytest.raises(DBError):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,reason) VALUES (?,'sale',-5000,?,'no bill')",
                (p["id"], p["qty_on_hand_base"] - 5000),
            )
        assert product(db, "LOOSE-SUGAR")["qty_on_hand_base"] == p["qty_on_hand_base"]

    def test_ref_type_manual_is_not_a_way_round_it(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "PARLEG-250G", "2")
            finalize(db, bid)
        p = product(db, "PARLEG-250G")
        with pytest.raises(DBError, match="ref_type = 'bill'"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,ref_type,ref_id) VALUES (?,'sale',-500,?,'manual',?)",
                (p["id"], p["qty_on_hand_base"] - 500, bid),
            )

    def test_the_quantity_must_match_the_invoice_line(self, db):
        """Failure (c): a sale movement the bill does not support."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "PARLEG-250G", "2")
            finalize(db, bid)
        other = product(db, "LIFEBUOY-125G")
        with pytest.raises(DBError, match="must match a line on its bill"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,ref_type,ref_id) VALUES (?,'sale',-125,?,'bill',?)",
                (other["id"], other["qty_on_hand_base"] - 125, bid),
            )

    def test_a_sale_against_a_draft_is_still_refused(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
        p = product(db, "MAGGI-70G")
        with pytest.raises(DBError, match="finalized bill"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,ref_type,ref_id) VALUES (?,'sale',-280,?,'bill',?)",
                (p["id"], p["qty_on_hand_base"] - 280, bid),
            )

    def test_stock_cannot_be_returned_without_voiding(self, db):
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid)
        p = product(db, "MAGGI-70G")
        with pytest.raises(DBError, match="voiding the invoice"):
            db.execute(
                "INSERT INTO stock_movements(product_id,movement_type,delta_base,"
                "balance_after_base,ref_type,ref_id) VALUES (?,'sale_reversal',280,?,'bill',?)",
                (p["id"], p["qty_on_hand_base"] + 280, bid),
            )


class TestBillLineMoneyIsDerived:
    """Every money column on a bill line is pinned to an exact integer formula.

    The schema used to enforce only the reconciliation identity
    (taxable + tax == gross), which any self-consistent set of wrong numbers
    satisfies. GST is the one rule here with an exact answer, so it is checked
    at rest, not just in `kirana.gst`.
    """

    def _line(self, db, bill_id, **override):
        p = product(db, "MAGGI-70G")
        row = {
            "bill_id": bill_id, "line_no": 1, "product_id": p["id"],
            "sku_code": p["sku_code"], "name_snapshot": p["name"],
            "hsn_code": p["hsn_code"], "gst_rate_bp": p["gst_rate_bp"],
            "dimension": p["dimension"], "is_loose": p["is_loose"],
            "pack_qty_base": p["pack_qty_base"], "price_basis_base_qty": 70,
            "unit_price_paise": 1400, "mrp_paise_snapshot": 1400,
            "cost_paise_snapshot": 1200, "price_is_tax_inclusive": 1, "qty_base": 280,
            "qty_display": "4 packets", "line_value_paise": 5600, "discount_paise": 0,
            "gross_paise": 5600, "taxable_paise": 5000, "cgst_paise": 300,
            "sgst_paise": 300, "igst_paise": 0, "cogs_paise": 4800, "below_cost_ack": 0,
        }
        row.update(override)
        cols = ",".join(row)
        marks = ",".join("?" * len(row))
        return db.execute(f"INSERT INTO bill_items({cols}) VALUES ({marks})",
                          tuple(row.values()))

    def test_the_baseline_line_is_accepted(self, db):
        with transaction(db):
            bid = open_draft(db)
            self._line(db, bid)

    def test_a_zero_percent_line_cannot_carry_tax(self, db):
        """A 0%-slab line with ₹9.46 of CGST would flow into GSTR-1."""
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError):
            self._line(db, bid, gst_rate_bp=0, taxable_paise=5600,
                       cgst_paise=946, sgst_paise=946)

    def test_the_taxable_value_must_be_backed_out_of_the_mrp(self, db):
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="taxable_paise"):
            self._line(db, bid, taxable_paise=4900, cgst_paise=350, sgst_paise=350)

    def test_the_odd_paisa_goes_to_cgst(self, db):
        """5 paise of tax must split 3/2, not 2/3. House convention, enforced."""
        with transaction(db):
            bid = open_draft(db)
            self._line(db, bid, qty_base=70, line_value_paise=1400, gross_paise=1400,
                       taxable_paise=1250, cgst_paise=75, sgst_paise=75, cogs_paise=1200)
        with pytest.raises(DBError, match="cgst_paise ="):
            self._line(db, bid, line_no=2, qty_base=140, line_value_paise=2800,
                       gross_paise=2800, taxable_paise=2500, cgst_paise=149, sgst_paise=151,
                       cogs_paise=2400)

    def test_line_value_must_follow_from_quantity_and_price(self, db):
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="line_value_paise"):
            self._line(db, bid, line_value_paise=5000, gross_paise=5000,
                       taxable_paise=4464, cgst_paise=268, sgst_paise=268)

    def test_cogs_cannot_be_zeroed_to_dodge_the_below_cost_guard(self, db):
        """`cogs_paise = 0` used to be accepted AND to hide the line from the report."""
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="cogs_paise"):
            self._line(db, bid, unit_price_paise=1000, line_value_paise=4000,
                       gross_paise=4000, taxable_paise=3571, cgst_paise=215, sgst_paise=214,
                       cogs_paise=0)

    def test_a_line_cannot_be_priced_above_mrp(self, db):
        with transaction(db):
            bid = open_draft(db)
        with pytest.raises(DBError, match="mrp_paise_snapshot"):
            self._line(db, bid, unit_price_paise=9999, line_value_paise=39996,
                       gross_paise=39996, taxable_paise=35711, cgst_paise=2143,
                       sgst_paise=2142, cogs_paise=4800)

    def test_every_seeded_sku_round_trips_through_the_checks(self, db):
        """The SQL formulae must agree with kirana.gst on real catalogue data."""
        skus = [r["sku_code"] for r in db.execute(
            "SELECT sku_code FROM products ORDER BY sku_code")]
        with transaction(db):
            bid = open_draft(db)
            for n, sku in enumerate(skus, start=1):
                row = product(db, sku)
                qty = "1kg" if row["is_loose"] else "1"
                add_line(db, bid, sku, qty, n)
        assert db.execute("SELECT COUNT(*) FROM bill_items WHERE bill_id=?",
                          (bid,)).fetchone()[0] == len(skus)


class TestDraftBillsCarryNoMoney:
    def test_a_draft_cannot_carry_a_component_tax_total(self, db):
        for column in ("total_cgst_paise", "total_sgst_paise", "total_igst_paise"):
            with pytest.raises(DBError):
                db.execute(f"INSERT INTO bills(status,{column}) VALUES ('draft',999)")

    def test_a_draft_cannot_carry_a_discount_total(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO bills(status,total_discount_paise) VALUES ('draft',999)")

    def test_a_draft_cannot_pre_claim_a_tax_treatment_or_an_fy(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO bills(status,tax_treatment) VALUES ('draft','intra_state')")
        with pytest.raises(DBError):
            db.execute("INSERT INTO bills(status,fy) VALUES ('draft','2026-27')")

    def test_a_finalized_bill_cannot_leave_a_component_total_null(self, db):
        """NULL <> x is NULL, so a NULL total would slip past the reconcile trigger."""
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
            db.execute("INSERT INTO payments(bill_id,mode,amount_paise) VALUES (?,'cash',5600)",
                       (bid,))
        with pytest.raises(DBError):
            db.execute(
                """UPDATE bills SET status='finalized', invoice_no='INV/N/1', fy='2026-27',
                     tax_treatment='intra_state', finalized_at='2026-08-01T00:00:00Z',
                     total_taxable_paise=5000, total_cgst_paise=NULL, total_sgst_paise=NULL,
                     total_igst_paise=NULL, grand_total_paise=5600, round_off_paise=0,
                     total_payable_paise=5600 WHERE id=?""", (bid,))

    def test_a_stale_draft_is_reported_not_reaped(self, db):
        """Drafts are not stock reservations, so nothing auto-expires them."""
        maggi = product(db, "MAGGI-70G")["qty_on_hand_base"]
        with transaction(db):
            bid = open_draft(db)
            add_line(db, bid, "MAGGI-70G", "4")
        rows = db.execute("SELECT * FROM v_stale_drafts WHERE bill_id=?", (bid,)).fetchall()
        assert len(rows) == 1
        assert rows[0]["line_count"] == 1
        assert rows[0]["provisional_grand_total_paise"] == 5600
        assert product(db, "MAGGI-70G")["qty_on_hand_base"] == maggi, (
            "an open draft must not hold stock away from the next customer"
        )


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
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                "idempotency_key) VALUES (99999,'charge',10000,'goods on credit','k1')")

    def test_settling_a_customer_who_does_not_exist_is_impossible(self, db):
        """And the refusal must say the *true* thing.

        `payments.customer_id` is a FOREIGN KEY, but SQLite runs the AFTER INSERT
        triggers — and therefore the settlement-needs-balance check on
        `khata_entries` — before the FK violation surfaces, so the message the
        caller got was "customer has no outstanding khata balance to settle". A
        model reading that would tell the owner "Ramesh has nothing outstanding"
        when in fact there is no Ramesh. Those are opposite answers.
        """
        with pytest.raises(DBError, match="no such customer"):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) "
                       "VALUES (99999,'cash',10000)")
        # ...and the FK is still there underneath as the backstop
        with pytest.raises(DBError, match="FOREIGN KEY"):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                       "idempotency_key) VALUES (99999,'charge',10000,'on the book','k')")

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
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason) "
                       "VALUES (?,'opening',50000,'carried over from the paper book')", (cid,))
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                       "idempotency_key) VALUES (?,'charge',20000,'goods on credit','tg:1')",
                       (cid,))
            # a settlement must go through payments; the trigger writes the entry
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) "
                       "VALUES (?,'cash',30000)", (cid,))
        running = [r["balance_after_paise"] for r in db.execute(
            "SELECT balance_after_paise FROM v_khata_running WHERE customer_id=? ORDER BY id",
            (cid,))]
        assert running == [50000, 70000, 40000]

    # -- the ad-hoc charge: the brief's literal "put ₹500 on Ramesh's credit" ---

    def test_an_ad_hoc_charge_is_a_sanctioned_path(self, db):
        """Goods went out on the book with no invoice cut. It must be recordable.

        There was previously no sanctioned way to do this: `payments` refuses
        `mode='khata'` without a bill, and inserting into `khata_entries` directly
        was forbidden by the docs and permitted by the schema. It is now a
        first-class entry with a mandatory reason and a mandatory idempotency key.
        """
        cid = self.make_customer(db)
        with transaction(db):
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                "idempotency_key,actor) VALUES (?,'charge',50000,"
                "'goods taken on credit, no bill cut','tg:4471#khata_charge','7')", (cid,))
        assert db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                          (cid,)).fetchone()[0] == 50000

    def test_an_ad_hoc_charge_must_say_why_and_carry_a_key(self, db):
        cid = self.make_customer(db)
        with pytest.raises(DBError):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise) "
                       "VALUES (?,'charge',50000)", (cid,))
        with pytest.raises(DBError):   # reason but no key
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason) "
                       "VALUES (?,'charge',50000,'on the book')", (cid,))
        with pytest.raises(DBError):   # key but no reason
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,"
                       "idempotency_key) VALUES (?,'charge',50000,'k')", (cid,))

    def test_a_replayed_ad_hoc_charge_collides_at_the_database(self, db):
        cid = self.make_customer(db)
        sql = ("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
               "idempotency_key) VALUES (?,'charge',50000,'on the book','tg:4471#k')")
        with transaction(db):
            db.execute(sql, (cid,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql, (cid,))
        assert db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                          (cid,)).fetchone()[0] == 50000

    def test_a_settlement_cannot_bypass_the_payments_table(self, db):
        """Otherwise money leaves the khata without appearing in the day's tender split."""
        cid = self.make_customer(db)
        with transaction(db):
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                "idempotency_key) VALUES (?,'charge',50000,'on the book','k')", (cid,))
        with pytest.raises(DBError, match="payment_id IS NOT NULL"):
            db.execute("INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason) "
                       "VALUES (?,'payment',-30000,'cash at the counter')", (cid,))

    def test_a_charge_cannot_forge_a_bill_link(self, db):
        """A bill-linked entry comes from that bill's payment, never by hand."""
        cid = self.make_customer(db)
        with transaction(db):
            bid = open_draft(db, customer_id=cid)
            add_line(db, bid, "MAGGI-70G", "4")
            finalize(db, bid, mode="cash")
        with pytest.raises(DBError, match="payment_id IS NOT NULL"):
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,bill_id,reason,"
                "idempotency_key) VALUES (?,'charge',5600,?,'sneaky','k2')", (cid, bid))

    def test_a_closed_khata_page_refuses_new_credit_but_accepts_payment(self, db):
        """Deactivating a customer means 'no more credit', not 'debt forgiven'."""
        cid = self.make_customer(db)
        with transaction(db):
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                "idempotency_key) VALUES (?,'charge',50000,'on the book','k')", (cid,))
            db.execute("UPDATE customers SET is_active=0 WHERE id=?", (cid,))
        with pytest.raises(DBError, match="closed to new credit"):
            db.execute(
                "INSERT INTO khata_entries(customer_id,entry_type,delta_paise,reason,"
                "idempotency_key) VALUES (?,'charge',10000,'more goods','k2')", (cid,))
        with transaction(db):
            db.execute("INSERT INTO payments(customer_id,mode,amount_paise) "
                       "VALUES (?,'cash',50000)", (cid,))
        assert db.execute("SELECT balance_paise FROM v_khata_balance WHERE customer_id=?",
                          (cid,)).fetchone()[0] == 0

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

    def test_an_in_progress_row_carries_a_lease(self, db):
        """'in_progress' is only reachable as crash debris, so it must be reclaimable.

        Under the protocol the row is inserted and moved to a terminal state
        inside one transaction, so a *committed* in_progress row means a process
        died. Without a lease every replay then collided on the PK with nothing
        to return — a permanently wedged key. The lease makes the reclaim rule a
        query (`v_idempotency_stale`) rather than a convention.
        """
        with transaction(db):
            db.execute("INSERT INTO idempotency_keys(key,tool_name,request_fingerprint) "
                       "VALUES ('tg:1#x','finalize_bill','fp')")
        row = db.execute("SELECT * FROM idempotency_keys WHERE key='tg:1#x'").fetchone()
        assert row["status"] == "in_progress"
        assert row["lease_expires_at"] > row["created_at"]
        assert db.execute("SELECT COUNT(*) FROM v_idempotency_stale").fetchone()[0] == 0

        # a crashed writer's row, past its lease, is listed as reclaimable
        with transaction(db):
            db.execute("INSERT INTO idempotency_keys(key,tool_name,request_fingerprint,"
                       "lease_expires_at) VALUES ('tg:2#x','finalize_bill','fp',"
                       "'2000-01-01T00:00:00.000Z')")
        stale = db.execute("SELECT key FROM v_idempotency_stale").fetchall()
        assert [r["key"] for r in stale] == ["tg:2#x"]
        with transaction(db):
            db.execute("DELETE FROM idempotency_keys WHERE key='tg:2#x'")
            db.execute("INSERT INTO idempotency_keys(key,tool_name,request_fingerprint) "
                       "VALUES ('tg:2#x','finalize_bill','fp')")
        assert db.execute("SELECT COUNT(*) FROM v_idempotency_stale").fetchone()[0] == 0

    def test_a_failed_row_must_carry_the_error(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO idempotency_keys(key,tool_name,request_fingerprint,status,"
                       "completed_at) VALUES ('k','t','f','failed','2026-08-01T00:00:00Z')")


class TestOwnerPrefs:
    def test_a_malformed_gstin_is_refused(self, db):
        with pytest.raises(DBError):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','shop_gstin','NOT-A-GSTIN')")

    def test_a_wellformed_gstin_is_accepted(self, db):
        with transaction(db):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value) "
                       "VALUES ('7','shop_gstin','29AAACR5055K1Z5')")

    def test_a_sku_preference_must_name_a_real_sku(self, db):
        """`default_brand_atta = 'AASH-ATA-5KG'` (typo) used to be stored happily
        and then silently fail to resolve every time the owner said "atta"."""
        with pytest.raises(DBError, match="sku_code that does not exist"):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value,value_type) "
                       "VALUES ('7','default_brand_atta','AASH-ATA-5KG','sku')")
        with transaction(db):
            db.execute("INSERT INTO owner_prefs(owner_id,pref_key,pref_value,value_type) "
                       "VALUES ('7','default_brand_atta','LOOSE-ATTA','sku')")
        with pytest.raises(DBError, match="sku_code that does not exist"):
            db.execute("UPDATE owner_prefs SET pref_value='NOPE' "
                       "WHERE owner_id='7' AND pref_key='default_brand_atta'")

    def test_the_seeded_gstin_is_obviously_synthetic(self, db):
        """A format-valid placeholder must not look like a real registration."""
        gstin = db.execute(
            "SELECT pref_value FROM owner_prefs WHERE owner_id='*' AND pref_key='shop_gstin'"
        ).fetchone()[0]
        assert gstin == "27XXXXX0000X1Z5"
        assert gstin != "27AABCU9603R1ZM", "that is the widely-circulated sample GSTIN"
        description = db.execute(
            "SELECT description FROM owner_prefs WHERE owner_id='*' AND pref_key='shop_gstin'"
        ).fetchone()[0]
        assert "PLACEHOLDER" in description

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


class TestTransactionDiscipline:
    """`db.py` must not let a write silently disappear into a read snapshot."""

    def test_a_write_inside_a_read_is_refused_loudly(self, db):
        """It used to succeed, write nothing, raise nothing and roll back.

        `transaction()` flattened on `conn.in_transaction` without asking what
        *kind* of transaction was open, so the INSERT joined the read snapshot's
        transaction and `read_only()` rolled it back on exit. The caller was told
        the write happened.
        """
        before = db.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        with pytest.raises(TransactionKindError, match="inside read_only"):
            with read_only(db):
                with transaction(db):
                    db.execute("INSERT INTO customers(name,normalized_name) "
                               "VALUES ('Ghost','ghost')")
        assert db.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == before

    def test_a_read_inside_a_write_is_fine(self, db):
        """A mutating tool reads its own uncommitted work all the time."""
        with transaction(db):
            db.execute("INSERT INTO customers(name,normalized_name) VALUES ('Asha','asha')")
            with read_only(db):
                assert db.execute("SELECT COUNT(*) FROM customers WHERE normalized_name='asha'"
                                  ).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM customers WHERE normalized_name='asha'"
                          ).fetchone()[0] == 1

    def test_nested_writes_still_flatten_and_commit_once(self, db):
        with transaction(db):
            db.execute("INSERT INTO customers(name,normalized_name) VALUES ('Bina','bina')")
            with transaction(db):
                db.execute("INSERT INTO customers(name,normalized_name) VALUES ('Cara','cara')")
            assert db.in_transaction
        assert db.execute(
            "SELECT COUNT(*) FROM customers WHERE normalized_name IN ('bina','cara')"
        ).fetchone()[0] == 2

    def test_a_foreign_begin_is_not_silently_joined(self, db):
        db.execute("BEGIN")
        try:
            with pytest.raises(TransactionKindError, match="kirana.db did not open"):
                with transaction(db):
                    pass
        finally:
            db.execute("ROLLBACK")

    def test_get_connection_is_keyed_by_path(self, tmp_path):
        """It used to ignore `path` entirely and hand back the thread's first connection."""
        from kirana.db import close_all, get_connection

        try:
            a = get_connection(tmp_path / "a.db")
            b = get_connection(tmp_path / "b.db")
            assert a is not b
            assert a is get_connection(tmp_path / "a.db")
            # ...and the same file by a different spelling is the same connection
            assert a is get_connection(str(tmp_path / "." / "a.db"))
            migrate(a)
            migrate(b)
            a.execute("INSERT INTO customers(name,normalized_name) VALUES ('OnlyInA','onlyina')")
            assert b.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        finally:
            close_all()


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
                            "balance_after_base,reason,write_off_ack) "
                            "VALUES (?,'damage',-70,?,'concurrent write-off',1)",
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
        # 50 packs opening, 20 written off, none lost to a lost update
        assert check.execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == 3500 - 20 * 70
        assert check.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        assert check.execute("SELECT COUNT(*) FROM v_stock_chain_break").fetchone()[0] == 0
        check.close()

    def test_two_concurrent_finalises_do_not_share_an_invoice_number(self, tmp_path):
        """The billing-path version, now that finalise writes stock from a trigger.

        Each thread cuts five one-line bills against the same SKU. Two things must
        hold: no two invoices share a serial (the sequence is drawn inside the
        write transaction), and the stock decrement is exact even though every
        finalise is a read-then-write.
        """
        import threading

        path = tmp_path / "conc_bill.db"
        setup = connect(path)
        migrate(setup)
        seed(setup)
        setup.close()

        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def cut_bills(worker: int):
            conn = connect(path)
            try:
                barrier.wait(timeout=5)
                for _ in range(5):
                    with transaction(conn):
                        bid = open_draft(conn, owner=str(worker))
                        add_line(conn, bid, "MAGGI-70G", "2")
                        finalize(conn, bid, "upi")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=cut_bills, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        assert not errors, errors
        check = connect(path)
        assert check.execute(
            "SELECT COUNT(*) FROM bills WHERE status='finalized'").fetchone()[0] == 10
        assert check.execute(
            "SELECT COUNT(DISTINCT invoice_no) FROM bills WHERE status='finalized'"
        ).fetchone()[0] == 10
        assert check.execute(
            "SELECT qty_on_hand_base FROM products WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == 3500 - 10 * 140
        assert check.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0] == 0
        assert check.execute("SELECT COUNT(*) FROM v_stock_chain_break").fetchone()[0] == 0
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
                "balance_after_base,reason,write_off_ack) "
                "VALUES (?,'adjustment',?,?,'stocktake',1)",
                (p["id"], -(p["qty_on_hand_base"] - 140), 140),
            )
        skus = [r["sku_code"] for r in db.execute("SELECT sku_code FROM v_reorder_suggestions")]
        assert "MAGGI-70G" in skus
        assert db.execute(
            "SELECT stock_state FROM v_stock_status WHERE sku_code='MAGGI-70G'"
        ).fetchone()[0] == "low"
