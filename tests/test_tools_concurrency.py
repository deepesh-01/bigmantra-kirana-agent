"""Hard part #6: two bills, or a sale and a stock-in, in flight at once.

These are real threads with real, separate SQLite connections against one
database file — which is the unit SQLite locks on. The domain suite covers the
same ground across OS processes; what is tested *here* is that the tool layer
does not undo it: no read-then-write across transaction boundaries, no shared
mutable turn state, no lost update, no ``database is locked``.

Every test finishes by asserting ``v_stock_drift`` is empty. If the cached
quantity and the ledger ever disagree, the oversell guard is standing on sand.
"""

from __future__ import annotations

import threading
from pathlib import Path

from tools_fixtures import build_db

from kirana.tools import ToolContext, dispatch


def make_ctx(path: Path, turn: str) -> ToolContext:
    ctx = ToolContext(owner_id="7", db_path=path, actor="test")
    ctx.begin_turn(turn)
    return ctx


def run(fns) -> list[BaseException]:
    """Run callables simultaneously, released together by a barrier."""
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(fns))

    def wrapper(fn):
        def inner():
            try:
                barrier.wait(timeout=10)
                fn()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        return inner

    threads = [threading.Thread(target=wrapper(f)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a writer never finished"
    return errors


def drift(path: Path) -> int:
    from kirana.db import connect
    conn = connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM v_stock_drift").fetchone()[0]
    finally:
        conn.close()


def stock(path: Path, sku: str) -> int:
    from kirana.db import connect
    conn = connect(path)
    try:
        return conn.execute("SELECT qty_on_hand_base FROM products WHERE sku_code=?",
                            (sku,)).fetchone()[0]
    finally:
        conn.close()


_draft_seq = iter(range(1, 10_000))


def build_draft(ctx: ToolContext, sku: str, qty: str) -> int:
    # A fresh turn key per draft. Two identical `open_bill` calls inside one
    # turn are, by design, a redelivery and collapse to one bill — see
    # test_tools_idempotency.py. Setting up N distinct drafts is N messages.
    ctx.begin_turn(f"tg:7:setup:{next(_draft_seq)}")
    out = dispatch(ctx, "open_bill", {})
    assert out.ok, out.refusal
    bill_id = out.data["bill"]["bill_id"]
    out = dispatch(ctx, "add_bill_lines",
                   {"bill_id": str(bill_id),
                    "lines": [{"sku_code": sku, "quantity": qty}]})
    assert out.ok, out.refusal
    return bill_id


class TestTwoBillsAtOnce:
    def test_only_one_can_take_the_last_of_the_stock(self, tmp_path):
        """50 packets exist. Two counters each try to bill all 50, at the same time."""
        path = tmp_path / "race.db"
        build_db(path)

        setup = make_ctx(path, "tg:7:setup")
        first = build_draft(setup, "MAGGI-70G", "50")
        second = build_draft(setup, "MAGGI-70G", "50")
        setup.close()

        results: dict[str, object] = {}

        def finalize(name: str, bill_id: int):
            def go():
                ctx = make_ctx(path, f"tg:7:{name}")
                try:
                    results[name] = dispatch(ctx, "finalize_bill", {
                        "bill_id": str(bill_id), "payments": [{"mode": "cash"}]})
                finally:
                    ctx.close()
            return go

        errors = run([finalize("a", first), finalize("b", second)])
        assert not errors, errors

        outcomes = sorted(bool(r.ok) for r in results.values())
        assert outcomes == [False, True], "exactly one bill may take the last 50"

        refused = next(r for r in results.values() if not r.ok)
        assert refused.refusal.code == "OVERSELL_REFUSED"

        assert stock(path, "MAGGI-70G") == 0
        assert drift(path) == 0

        from kirana.db import connect
        conn = connect(path)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM bills WHERE status='finalized'").fetchone()[0] == 1
            # the refused bill kept nothing: no payment, no movement
            assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM stock_movements WHERE movement_type='sale'"
            ).fetchone()[0] == 1
            # and only one invoice number was consumed
            assert conn.execute(
                "SELECT next_seq FROM invoice_sequences").fetchone()[0] == 2
        finally:
            conn.close()

    def test_both_succeed_when_there_is_enough_and_nothing_is_lost(self, tmp_path):
        path = tmp_path / "race2.db"
        build_db(path)
        setup = make_ctx(path, "tg:7:setup")
        bills = [build_draft(setup, "MAGGI-70G", "10") for _ in range(4)]
        setup.close()

        results: list[object] = []
        lock = threading.Lock()

        def finalize(i: int, bill_id: int):
            def go():
                ctx = make_ctx(path, f"tg:7:f{i}")
                try:
                    out = dispatch(ctx, "finalize_bill", {
                        "bill_id": str(bill_id), "payments": [{"mode": "upi"}]})
                    with lock:
                        results.append(out)
                finally:
                    ctx.close()
            return go

        errors = run([finalize(i, b) for i, b in enumerate(bills)])
        assert not errors, errors
        assert all(r.ok for r in results), [r.refusal for r in results if not r.ok]

        assert stock(path, "MAGGI-70G") == 3500 - 4 * 700
        assert drift(path) == 0

        invoices = {r.data["invoice_no"] for r in results}
        assert len(invoices) == 4, "two concurrent finalises drew the same serial"

    def test_a_sale_racing_a_stock_in_loses_nothing(self, tmp_path):
        """The classic lost update: read 3500, both write, one increment vanishes."""
        path = tmp_path / "race3.db"
        build_db(path)
        setup = make_ctx(path, "tg:7:setup")
        bill_id = build_draft(setup, "MAGGI-70G", "10")
        setup.close()

        out: dict[str, object] = {}

        def sell():
            ctx = make_ctx(path, "tg:7:sell")
            try:
                out["sale"] = dispatch(ctx, "finalize_bill", {
                    "bill_id": str(bill_id), "payments": [{"mode": "cash"}]})
            finally:
                ctx.close()

        def receive():
            ctx = make_ctx(path, "tg:7:recv")
            try:
                out["receipt"] = dispatch(ctx, "receive_stock", {
                    "lines": [{"sku_code": "MAGGI-70G", "quantity": "20 packets"}]})
            finally:
                ctx.close()

        errors = run([sell, receive])
        assert not errors, errors
        assert out["sale"].ok and out["receipt"].ok
        assert stock(path, "MAGGI-70G") == 3500 - 700 + 1400
        assert drift(path) == 0

    def test_ten_writers_never_hit_database_is_locked(self, tmp_path):
        """BEGIN IMMEDIATE means the loser queues on busy_timeout, not fails."""
        path = tmp_path / "race4.db"
        build_db(path)

        def churn(i: int):
            def go():
                ctx = make_ctx(path, f"tg:7:churn{i}")
                try:
                    for n in range(5):
                        ctx.begin_turn(f"tg:7:churn{i}:{n}")
                        out = dispatch(ctx, "receive_stock", {
                            "lines": [{"sku_code": "LOOSE-SUGAR",
                                       "quantity": f"{n + 1}kg"}]})
                        assert out.ok, out.refusal
                finally:
                    ctx.close()
            return go

        errors = run([churn(i) for i in range(10)])
        assert not errors, errors
        # 10 threads x (1+2+3+4+5) kg on top of the 50 kg opening
        assert stock(path, "LOOSE-SUGAR") == 50_000 + 10 * 15_000
        assert drift(path) == 0


class TestTurnStateIsThreadLocal:
    def test_two_concurrent_turns_on_one_context_do_not_swap_keys(self, tmp_path):
        """One ToolContext per chat; two updates arriving together must not cross."""
        path = tmp_path / "turns.db"
        build_db(path)
        ctx = ToolContext(owner_id="7", db_path=path, actor="test")

        seen: dict[str, str | None] = {}
        gate = threading.Barrier(2)

        def worker(name: str):
            def go():
                ctx.begin_turn(f"tg:7:{name}")
                gate.wait(timeout=10)      # force interleaving
                seen[name] = ctx.turn_key
            return go

        errors = run([worker("a"), worker("b")])
        assert not errors, errors
        assert seen == {"a": "tg:7:a", "b": "tg:7:b"}
        ctx.close()
