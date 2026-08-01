"""Hard part #4 and the refusal path, seen from the transport.

A bill built over four separate Telegram messages is four separate agent turns.
Nothing in the harness holds it together — no per-chat draft object, no
"current bill" variable, no state machine. The draft is a row in ``bills`` with
``status='draft'``, and each turn finds it by asking a tool. That is why an edit
in message three works after a process restart between messages two and three,
which is what the last test here demonstrates.

The oversell test is about what the *owner* ends up reading. The guard itself is
tested in ``test_tools_billing.py``, inside the transaction, where it lives; the
question here is whether a structured refusal survives the trip out through the
model and the transport as a sentence a shopkeeper can act on.
"""

from __future__ import annotations

from pathlib import Path

from agent_fixtures import runtime_factory

from kirana.db import connect, read_only

# Re-exported so the imported fixture is visible in this module's namespace.
# Same convention as tests/test_tools_*.py with tools_fixtures.
__all__ = ["runtime_factory"]

MAGGI = "MAGGI-70G"


def stock(db: Path, sku: str) -> int:
    conn = connect(db)
    try:
        with read_only(conn):
            return conn.execute(
                "SELECT qty_on_hand_base FROM products WHERE sku_code = ?", (sku,)
            ).fetchone()["qty_on_hand_base"]
    finally:
        conn.close()


def draft_lines(db: Path) -> list[tuple[str, int]]:
    conn = connect(db)
    try:
        with read_only(conn):
            return [
                (r["sku_code"], r["qty_base"])
                for r in conn.execute(
                    "SELECT p.sku_code, i.qty_base FROM bill_items i"
                    " JOIN bills b ON b.id = i.bill_id"
                    " JOIN products p ON p.id = i.product_id"
                    " WHERE b.status='draft' ORDER BY i.line_no"
                )
            ]
    finally:
        conn.close()


def _resolve(turn, query: str) -> tuple[str, str]:
    """sku_code plus the quantity the lookup peeled off the owner's phrasing."""
    found = turn.call("find_products", queries=[query])
    block = found["data"]["results"][0]
    assert block["resolution"] == "unique", block
    return block["candidates"][0]["sku_code"], block.get("quantity_in_query") or "1"


def _current_draft(turn) -> str | None:
    """The bill this chat is building — found by asking, never held in Python.

    Nothing in the harness remembers a "current bill". This is the whole reason a
    multi-turn bill survives a restart.
    """
    out = turn.call("get_draft_bill")
    if not out["ok"]:
        return None
    data = out["data"]
    if "bill" in data:
        return str(data["bill"]["bill_id"])
    drafts = data.get("open_drafts") or []
    return str(drafts[0]["bill_id"]) if drafts else None


async def shopkeeper(turn) -> None:
    """A scripted model that composes the real tools the way the skill file says.

    It does no parsing of its own beyond choosing a branch — the point of the
    test is the harness around it, and the tools it calls are the production
    ones.
    """
    message = turn.message.lower()

    if message.startswith("start a bill"):
        item = message.removeprefix("start a bill:").strip()
        sku, qty = _resolve(turn, item)
        bill_id = str(turn.call("open_bill")["data"]["bill"]["bill_id"])
        out = turn.call("add_bill_lines", bill_id=bill_id,
                        lines=[{"sku_code": sku, "quantity": qty}])
        await turn.say(_describe(out))
        return

    if message.startswith("add "):
        item = message.removeprefix("add ").strip()
        sku, qty = _resolve(turn, item)
        bill_id = _current_draft(turn)
        out = turn.call("add_bill_lines", bill_id=bill_id,
                        lines=[{"sku_code": sku, "quantity": qty}])
        await turn.say(_describe(out))
        return

    if message.startswith("drop "):
        sku, _qty = _resolve(turn, message.removeprefix("drop ").strip())
        bill_id = _current_draft(turn)
        out = turn.call("remove_bill_lines", bill_id=bill_id, sku_codes=[sku])
        await turn.say(_describe(out))
        return

    if message.startswith("done"):
        bill_id = _current_draft(turn)
        mode = "upi" if "upi" in message else "cash"
        out = turn.call("finalize_bill", bill_id=bill_id, payments=[{"mode": mode}])
        if not out["ok"]:
            await turn.say(_refusal_sentence(out))
            return
        data = out["data"]
        await turn.say(f"{data['invoice_no']} — {data['totals']['payable']['display']} "
                       f"on {mode}.")
        return

    await turn.say("Didn't follow that.")


def _describe(out: dict) -> str:
    if not out["ok"]:
        return _refusal_sentence(out)
    bill = out["data"]["bill"]
    items = ", ".join(f"{line['qty_display']} {line['name']}" for line in bill["lines"])
    return f"On the bill: {items or 'nothing'}. " \
           f"Running total {bill['totals']['provisional_payable']['display']}."


def _refusal_sentence(out: dict) -> str:
    """What a model does with a refusal: quote it and ask the question it names."""
    refusal = out["refusal"]
    step = refusal["next_steps"][0] if refusal["next_steps"] else ""
    return f"{refusal['message']} {step}"


async def test_a_bill_builds_across_separate_messages(runtime_factory):
    """Four Telegram messages, four turns, one bill, one decrement at the end."""
    runtime, _ = runtime_factory(shopkeeper)
    db = runtime.config.db_path
    maggi_before = stock(db, MAGGI)

    await runtime.run_turn(chat_id=1, owner_id=7, text="start a bill: 2kg sugar",
                           turn_key="tg:1:1", update_id=1)
    assert draft_lines(db) == [("LOOSE-SUGAR", 2000)]
    assert stock(db, MAGGI) == maggi_before, "a draft must not move stock"

    await runtime.run_turn(chat_id=1, owner_id=7, text="add 4 maggi",
                           turn_key="tg:1:2", update_id=2)
    assert draft_lines(db) == [("LOOSE-SUGAR", 2000), (MAGGI, 280)]

    await runtime.run_turn(chat_id=1, owner_id=7, text="add 1 amul butter",
                           turn_key="tg:1:3", update_id=3)
    assert len(draft_lines(db)) == 3
    assert stock(db, MAGGI) == maggi_before, "still nothing off the shelf"

    # The edit the brief names: "drop the butter".
    await runtime.run_turn(chat_id=1, owner_id=7, text="drop amul butter",
                           turn_key="tg:1:4", update_id=4)
    assert draft_lines(db) == [("LOOSE-SUGAR", 2000), (MAGGI, 280)]

    final = await runtime.run_turn(chat_id=1, owner_id=7, text="done, upi",
                                   turn_key="tg:1:5", update_id=5)
    assert "INV/" in final.text
    assert draft_lines(db) == []
    assert stock(db, MAGGI) == maggi_before - 280, "finalize is what moves stock"


async def test_a_bill_in_progress_survives_a_restart(runtime_factory):
    """The draft is a row, not an object, so a restart mid-bill costs nothing."""
    runtime, _ = runtime_factory(shopkeeper)
    db = runtime.config.db_path
    await runtime.run_turn(chat_id=1, owner_id=7, text="start a bill: 2kg sugar",
                           turn_key="tg:1:1", update_id=1)
    await runtime.aclose()

    restarted, _ = runtime_factory(shopkeeper)
    await restarted.run_turn(chat_id=1, owner_id=7, text="add 4 maggi",
                             turn_key="tg:1:2", update_id=2)
    assert draft_lines(db) == [("LOOSE-SUGAR", 2000), (MAGGI, 280)]


async def test_oversell_refusal_reaches_the_owner_as_a_usable_sentence(runtime_factory):
    """The guard fires in the tool layer; the owner reads a sentence with numbers.

    Nothing in the harness knows what "oversell" means. The refusal's own
    ``message`` and ``next_steps`` are what make the reply actionable, which is
    the reason those fields exist in the envelope contract.
    """
    runtime, _ = runtime_factory(shopkeeper)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    result = await runtime.run_turn(chat_id=1, owner_id=7, text="start a bill: 60 maggi",
                                    turn_key="tg:1:1", update_id=1)

    assert result.ok, "a refusal is a normal answer, not a harness failure"
    text = result.text
    assert "only 50 packets" in text
    assert "60 packets" in text
    assert "ask whether to bill that instead" in text.lower()
    assert stock(db, MAGGI) == before
    assert draft_lines(db) == []

    # And the owner can then take the offer, in the next message.
    await runtime.run_turn(chat_id=1, owner_id=7, text="add 50 maggi",
                           turn_key="tg:1:2", update_id=2)
    assert draft_lines(db) == [(MAGGI, 3500)]
    await runtime.run_turn(chat_id=1, owner_id=7, text="done, cash",
                           turn_key="tg:1:3", update_id=3)
    assert stock(db, MAGGI) == 0


async def test_two_chats_bill_the_same_sku_without_interfering(runtime_factory):
    """Two chats, one shelf: separate contexts, separate drafts, correct total.

    This is the *harness* half of hard part #6 — that one chat's ToolContext,
    connection and draft are not another's. The transaction-level race, with two
    threads colliding on ``BEGIN IMMEDIATE``, is in ``test_tools_concurrency.py``
    where it belongs, and the two-process version is the next test down.
    """
    import asyncio

    runtime, _ = runtime_factory(shopkeeper)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    async def bill(chat: int, owner: int, base: int) -> None:
        await runtime.run_turn(chat_id=chat, owner_id=owner, text="start a bill: 10 maggi",
                               turn_key=f"tg:{chat}:{base}", update_id=base)
        await runtime.run_turn(chat_id=chat, owner_id=owner, text="done, cash",
                               turn_key=f"tg:{chat}:{base + 1}", update_id=base + 1)

    await asyncio.gather(bill(1, 7, 100), bill(2, 8, 200))

    assert stock(db, MAGGI) == before - 2 * 700
    conn = connect(db)
    with read_only(conn):
        invoices = [r["invoice_no"] for r in conn.execute(
            "SELECT invoice_no FROM bills WHERE status='finalized' ORDER BY id")]
    conn.close()
    assert len(invoices) == 2
    assert len(set(invoices)) == 2, "two concurrent finalizes must not share a number"


def test_two_runtimes_racing_one_shelf_cannot_oversell(tmp_path):
    """Two whole harnesses, two event loops, two threads, one database file.

    The deployment-shaped version of the race: a second worker, or an old process
    that has not exited yet, billing the same SKU at the same moment. Between them
    they ask for more Maggi than exists, so exactly one finalize must win and the
    shelf must not go negative. Nothing in the harness arbitrates that — the
    guard is inside the finalize transaction and SQLite serialises the writers.
    """
    import asyncio
    import threading

    from agent_fixtures import build_runtime

    build_runtime(tmp_path, shopkeeper)  # creates and seeds the database
    db = tmp_path / "kirana.db"
    before = stock(db, MAGGI)            # 3500 g == 50 packets
    start = threading.Barrier(2)
    results: dict[int, str] = {}

    def worker(n: int) -> None:
        async def go() -> None:
            runtime, _ = build_runtime(tmp_path, shopkeeper)
            try:
                await runtime.run_turn(chat_id=n, owner_id=n,
                                       text="start a bill: 30 maggi",
                                       turn_key=f"tg:{n}:1", update_id=n * 10 + 1)
                start.wait(timeout=10)
                out = await runtime.run_turn(chat_id=n, owner_id=n, text="done, cash",
                                             turn_key=f"tg:{n}:2", update_id=n * 10 + 2)
                results[n] = out.text
            finally:
                await runtime.aclose()

        asyncio.run(go())

    threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 2
    winners = [text for text in results.values() if "INV/" in text]
    refused = [text for text in results.values() if "INV/" not in text]
    assert len(winners) == 1, results
    assert len(refused) == 1, results
    # The loser is told what happened in the shopkeeper's terms, not "SQLITE_BUSY".
    assert "stock is down to" in refused[0], refused
    assert "no stock moved" in refused[0], refused
    assert stock(db, MAGGI) == before - 30 * 70
    assert stock(db, MAGGI) >= 0
