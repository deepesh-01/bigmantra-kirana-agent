"""Hard part #5: Telegram redelivers, and nothing may happen twice.

There are two independent defences and both are tested here, because they fail
differently:

**Transport dedupe** stops a redelivered update before a model call happens. It
is the difference between "the books are still right" and "the owner got two
replies and we paid for two turns".

**Tool-layer idempotency** is what makes it safe when the transport *does* let a
retry through — a crash mid-turn, which is precisely when Telegram redelivers.
The turn key is the same, so every derived idempotency key is the same, so the
stock moves once.

The second is the one that matters under review, so it is tested by deliberately
defeating the first.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from agent_fixtures import Recorder, build_runtime, runtime_factory

from kirana.db import connect, read_only

# Re-exported so the imported fixture is visible in this module's namespace.
# Same convention as tests/test_tools_*.py with tools_fixtures.
__all__ = ["Recorder", "build_runtime", "runtime_factory"]

SUGAR = "LOOSE-SUGAR"


def stock(db: Path, sku: str) -> int:
    conn = connect(db)
    try:
        with read_only(conn):
            row = conn.execute(
                "SELECT qty_on_hand_base FROM products WHERE sku_code = ?", (sku,)
            ).fetchone()
        return row["qty_on_hand_base"]
    finally:
        conn.close()


def bill_count(db: Path) -> int:
    conn = connect(db)
    try:
        with read_only(conn):
            return conn.execute(
                "SELECT COUNT(*) AS n FROM bills WHERE status='finalized'"
            ).fetchone()["n"]
    finally:
        conn.close()


async def sell_two_kg_sugar(turn) -> None:
    """What the model does for "bill 2kg sugar, cash" — four real tool calls."""
    found = turn.call("find_products", queries=["2kg sugar"])
    sku = found["data"]["results"][0]["candidates"][0]["sku_code"]
    draft = turn.call("open_bill")
    bill_id = str(draft["data"]["bill"]["bill_id"])
    turn.call("add_bill_lines", bill_id=bill_id,
              lines=[{"sku_code": sku, "quantity": "2kg"}])
    final = turn.call("finalize_bill", bill_id=bill_id,
                      payments=[{"mode": "cash"}])
    assert final["ok"], final
    await turn.say(f"Billed. {final['data']['totals']['payable']['display']} cash.")


async def test_redelivered_update_never_reaches_the_model(runtime_factory, tmp_path):
    """The same update id twice: one turn, one bill, one decrement, one reply."""
    runtime, recorder = runtime_factory(sell_two_kg_sugar)
    db = runtime.config.db_path
    before = stock(db, SUGAR)

    first = await runtime.run_turn(
        chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
        turn_key="tg:99:5001", source="telegram", update_id=5001,
    )
    assert first.ok and not first.deduped
    assert stock(db, SUGAR) == before - 2000
    assert bill_count(db) == 1

    # Telegram redelivers the identical update.
    second = await runtime.run_turn(
        chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
        turn_key="tg:99:5001", source="telegram", update_id=5001,
    )
    assert second.deduped
    assert second.dedupe_reason == "already_handled"
    assert second.texts == []                    # no second reply to the owner
    assert len(recorder.prompts) == 1            # and no second model call
    assert stock(db, SUGAR) == before - 2000
    assert bill_count(db) == 1


async def test_dedupe_survives_a_process_restart(runtime_factory, tmp_path):
    """The claim is on disk, so a restart does not reopen the window.

    An in-memory set would pass every other test in this file and fail this one,
    which is exactly why it is here.
    """
    runtime, _recorder = runtime_factory(sell_two_kg_sugar)
    db = runtime.config.db_path
    before = stock(db, SUGAR)

    await runtime.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                           turn_key="tg:99:6001", source="telegram", update_id=6001)
    assert stock(db, SUGAR) == before - 2000
    await runtime.aclose()

    # New process, same volume.
    restarted, recorder2 = runtime_factory(sell_two_kg_sugar)
    replay = await restarted.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                                      turn_key="tg:99:6001", source="telegram",
                                      update_id=6001)
    assert replay.deduped
    assert recorder2.prompts == []
    assert stock(db, SUGAR) == before - 2000
    assert bill_count(db) == 1


async def test_a_crashed_turn_reruns_without_double_applying(runtime_factory, tmp_path):
    """Defeat the transport guard on purpose and lean on the tool layer alone.

    This is the case the transport cannot cover: the process died after the
    stock moved but before the claim was marked done. Telegram redelivers, the
    claim is stale, the turn runs again — and because the turn key is unchanged
    every mutating call collides with its own stored result.
    """
    runtime, recorder = runtime_factory(sell_two_kg_sugar)
    db = runtime.config.db_path
    before = stock(db, SUGAR)

    await runtime.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                           turn_key="tg:99:7001", source="telegram", update_id=7001)
    assert stock(db, SUGAR) == before - 2000
    assert bill_count(db) == 1

    # Rewrite the claim to look like debris from a crash ten minutes ago.
    conn = connect(db)
    with conn:
        conn.execute(
            "UPDATE transport_updates SET status='in_progress',"
            " received_at=strftime('%Y-%m-%dT%H:%M:%fZ','now','-30 minutes'),"
            " completed_at=NULL WHERE turn_key='tg:99:7001'"
        )
    conn.close()

    rerun = await runtime.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                                   turn_key="tg:99:7001", source="telegram", update_id=7001)

    assert not rerun.deduped                  # the transport did let it through
    assert len(recorder.prompts) == 2         # the model really did run again
    assert stock(db, SUGAR) == before - 2000  # and the stock did not move again
    assert bill_count(db) == 1                # and there is still one bill

    # Every mutating call in the rerun came back marked as a replay rather than
    # doing work — which is the model's cue to report the original outcome.
    rerun_turn = recorder.turns[-1]
    replays = [r for r in rerun_turn.results if r.get("replayed")]
    assert {"open_bill", "add_bill_lines", "finalize_bill"} <= {r["tool"] for r in replays}


async def test_two_deliveries_in_flight_at_once_produce_one_turn(runtime_factory):
    """A duplicate arriving while the first is still running is dropped, not queued."""
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(turn) -> None:
        started.set()
        await release.wait()
        await sell_two_kg_sugar(turn)

    runtime, recorder = runtime_factory(slow)
    db = runtime.config.db_path
    before = stock(db, SUGAR)

    first = asyncio.create_task(runtime.run_turn(
        chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
        turn_key="tg:99:8001", source="telegram", update_id=8001))
    await started.wait()

    duplicate = await runtime.run_turn(
        chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
        turn_key="tg:99:8001", source="telegram", update_id=8001)
    assert duplicate.deduped
    assert duplicate.dedupe_reason == "in_flight"

    release.set()
    result = await first
    assert result.ok
    assert len(recorder.prompts) == 1
    assert stock(db, SUGAR) == before - 2000


async def test_turn_key_is_the_prefix_of_every_idempotency_key(runtime_factory):
    """One identifier spans both seams — the transport's and the tool layer's."""
    runtime, _ = runtime_factory(sell_two_kg_sugar)
    await runtime.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                           turn_key="tg:99:9001", source="telegram", update_id=9001)

    conn = connect(runtime.config.db_path)
    with read_only(conn):
        keys = [r["key"] for r in conn.execute("SELECT key FROM idempotency_keys")]
    conn.close()
    assert keys, "mutating tools should have recorded keys"
    assert all(k.startswith("tg:99:9001#") for k in keys), keys


@pytest.mark.parametrize("source", ["telegram", "console"])
async def test_claim_is_atomic_for_any_source(runtime_factory, source):
    runtime, _ = runtime_factory(sell_two_kg_sugar)
    key = f"{source}:1:1"
    assert runtime.store.claim(key, source=source, chat_id="1", update_id=None)
    assert not runtime.store.claim(key, source=source, chat_id="1", update_id=None)
