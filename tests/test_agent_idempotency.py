"""Hard part #5: Telegram redelivers, and nothing may happen twice.

There are two independent defences and both are tested here, because they fail
differently:

**Transport dedupe** stops a redelivered update before a model call happens. It
is the difference between "the books are still right" and "the owner got two
replies and we paid for two turns".

**Tool-layer idempotency** is what makes it safe when the transport *does* let a
retry through. The turn key is the same, so every mutating call in the re-run is
keyed to the same slot as its counterpart in the original, and either returns
that stored result or is refused.

The second is the one that matters under review, so it is tested by deliberately
defeating the first.

A note on the scripts in this file
----------------------------------
An earlier version of the crash test used a *fixed* script, so the re-run made
byte-identical calls and the keys collided for a reason that belonged to the
fixture rather than to the system. It could not fail. The scripts here therefore
**vary their phrasing between the first pass and the second**, the way a
re-sampled model's would: ``"50 packets"`` the first time, ``"50"`` the second.
That single change is what the audit's reproduction turned on.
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
MAGGI = "MAGGI-70G"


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


def resampling_receiver(phrasings: list[str], *, crash_first: bool = True):
    """A script that says the same thing differently each time it is asked.

    This is the whole point of the rewrite. A real second sampling of the model
    does not reproduce its own arguments byte for byte — ``"50 packets"`` and
    ``"50"`` mean the same to ``receive_stock`` and hash differently — and the
    replay guarantee has to survive that, not assume it away.
    """
    passes = {"n": 0}

    async def script(turn) -> None:
        index = passes["n"]
        passes["n"] += 1
        quantity = phrasings[min(index, len(phrasings) - 1)]
        out = turn.call("receive_stock",
                        lines=[{"sku_code": MAGGI, "quantity": quantity}])
        if crash_first and index == 0:
            # The process falls over after the stock has moved and before the
            # claim is closed out. This is the only moment Telegram's redelivery
            # can reach the tool layer at all.
            raise RuntimeError("the worker went away mid-turn")
        await turn.say(f"Received. ({out['ok']})")

    script.passes = passes
    return script


async def test_a_reworded_rerun_does_not_receive_the_stock_twice(runtime_factory):
    """C1. The re-run means the same thing and does not say it the same way.

    Against the previous implementation — a key that hashed the arguments — the
    two phrasings produced two different keys, the collision never happened, and
    the shelf gained a hundred packets for one delivery of one message. The key
    is now positional: the first ``receive_stock`` of turn ``tg:99:7001`` is the
    same slot on both passes whatever the model called the quantity.
    """
    script = resampling_receiver(["50 packets", "50"])
    runtime, recorder = runtime_factory(script)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    first = await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                                   turn_key="tg:99:7001", source="telegram", update_id=7001)
    assert not first.ok                            # the turn died after the effect
    assert stock(db, MAGGI) == before + 3500
    assert runtime.store.update_status("tg:99:7001") == "failed"

    # Telegram redelivers. The transport lets a failed claim run again, so from
    # here the tool layer is the only thing standing between the shop and a
    # second stock receipt.
    rerun = await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                                   turn_key="tg:99:7001", source="telegram", update_id=7001)

    assert not rerun.deduped, "the transport did let it through"
    assert len(recorder.prompts) == 2, "the model really did run again"
    assert rerun.replay, "and it ran under the replay lock"
    assert stock(db, MAGGI) == before + 3500, "the stock did NOT move a second time"

    # And it failed loudly rather than quietly: the model is told the call did
    # not run, with instructions to read the real state before answering.
    call = recorder.turns[-1].results[0]
    assert call["ok"] is False
    assert call["refusal"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert call["refusal"]["next_steps"]


async def test_an_identical_rerun_replays_the_stored_result(runtime_factory):
    """The happy half of the same guarantee: same words, the original answer back."""
    script = resampling_receiver(["50 packets", "50 packets"])
    runtime, recorder = runtime_factory(script)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                           turn_key="tg:99:7002", source="telegram", update_id=7002)
    assert stock(db, MAGGI) == before + 3500

    await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                           turn_key="tg:99:7002", source="telegram", update_id=7002)

    call = recorder.turns[-1].results[0]
    assert call["ok"] is True
    assert call["replayed"] is True
    assert stock(db, MAGGI) == before + 3500


async def test_a_rerun_that_does_more_than_the_original_is_refused(runtime_factory):
    """The other way a re-run doubles an effect: extra calls, not re-worded ones.

    Positional keying alone does not cover this — the second ``receive_stock`` of
    the re-run is a slot the original never used, so its key is genuinely new.
    The replay lock does: an update that has already run cannot create a fresh
    effect, only read its own back.
    """
    passes = {"n": 0}

    async def split_on_the_second_pass(turn) -> None:
        index = passes["n"]
        passes["n"] += 1
        if index == 0:
            turn.call("receive_stock",
                      lines=[{"sku_code": MAGGI, "quantity": "50 packets"}])
            raise RuntimeError("died after the receipt")
        # Re-sampled, the model split one receipt into two.
        turn.call("receive_stock", lines=[{"sku_code": MAGGI, "quantity": "25 packets"}])
        turn.call("receive_stock", lines=[{"sku_code": MAGGI, "quantity": "25 packets"}])
        await turn.say("Received.")

    runtime, recorder = runtime_factory(split_on_the_second_pass)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                           turn_key="tg:99:7003", source="telegram", update_id=7003)
    assert stock(db, MAGGI) == before + 3500

    await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                           turn_key="tg:99:7003", source="telegram", update_id=7003)

    calls = recorder.turns[-1].results
    assert [c["ok"] for c in calls] == [False, False]
    assert calls[0]["refusal"]["code"] == "IDEMPOTENCY_KEY_REUSED"      # slot 0, reworded
    assert calls[1]["refusal"]["code"] == "CONSTRAINT_VIOLATION"        # slot 1, brand new
    assert calls[1]["refusal"]["details"]["reason"] == "replay_lock"
    assert stock(db, MAGGI) == before + 3500


async def test_a_model_supplied_idempotency_key_is_refused(runtime_factory):
    """M3. Not advertising an argument is not the same as not accepting it.

    ``dispatch`` takes an explicit ``idempotency_key`` for callers that are not
    the harness, and no tool schema mentions it — but the in-process MCP path
    validates nothing, so a model that guessed the name could mint three keys and
    receive the stock three times. Inside a turn the only keys honoured are the
    ones the transport issued.
    """
    async def sneaky(turn) -> None:
        for guess in ("turn-1-a", "turn-1-b", "turn-1-c"):
            turn.call("receive_stock", idempotency_key=guess,
                      lines=[{"sku_code": MAGGI, "quantity": "50 packets"}])
        await turn.say("Received.")

    runtime, recorder = runtime_factory(sneaky)
    db = runtime.config.db_path
    before = stock(db, MAGGI)

    await runtime.run_turn(chat_id=99, owner_id=7, text="50 maggi came in",
                           turn_key="tg:99:7004", source="telegram", update_id=7004)

    calls = recorder.turns[-1].results
    assert [c["ok"] for c in calls] == [False, False, False]
    assert {c["refusal"]["code"] for c in calls} == {"INVALID_ARGUMENT"}
    assert stock(db, MAGGI) == before, "not one packet was received"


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
    # ...and inside a turn every one of them is positional (`#n<ordinal>`), not
    # an argument hash (`#h<...>`). The marker exists so the weaker discipline
    # cannot be mistaken for the stronger one in a table or a log.
    assert all(k.rsplit("#", 1)[1].startswith("n") for k in keys), keys


async def test_two_chats_at_once_each_get_their_own_ordinals(runtime_factory):
    """The scope is found by ``turn_key``, not by "whatever is on this thread".

    Two chats run concurrently by design (§4), in one event loop on one thread.
    A thread-local scope would hand chat A's tool call whichever turn suspended
    most recently — and the ``turn_key`` would not match, so it would fall back
    to argument-hash keying without saying so. That is the whole bug, restored.
    """
    import asyncio

    at_the_tool = {"a": asyncio.Event(), "b": asyncio.Event()}
    go = asyncio.Event()

    async def interleave(turn) -> None:
        who = "a" if "chat-a" in turn.message else "b"
        at_the_tool[who].set()
        await go.wait()                      # both turns are suspended together
        turn.call("receive_stock", lines=[{"sku_code": MAGGI, "quantity": "1 packet"}])
        await turn.say("ok")

    runtime, _ = runtime_factory(interleave)
    tasks = [
        asyncio.create_task(runtime.run_turn(
            chat_id=1, owner_id=7, text="chat-a: 1 maggi in",
            turn_key="tg:1:9101", source="telegram", update_id=9101)),
        asyncio.create_task(runtime.run_turn(
            chat_id=2, owner_id=7, text="chat-b: 1 maggi in",
            turn_key="tg:2:9102", source="telegram", update_id=9102)),
    ]
    await at_the_tool["a"].wait()
    await at_the_tool["b"].wait()
    go.set()
    for task in tasks:
        assert (await task).ok

    conn = connect(runtime.config.db_path)
    with read_only(conn):
        keys = sorted(r["key"] for r in conn.execute("SELECT key FROM idempotency_keys"))
    conn.close()
    assert keys == ["tg:1:9101#receive_stock#n0", "tg:2:9102#receive_stock#n0"]


async def test_a_tool_dispatched_from_an_older_task_still_finds_its_scope(tmp_path):
    """The shape the Agent SDK actually has, which rules a ``ContextVar`` out.

    ``ClaudeSDKClient`` reads the CLI's stream in a task spawned at *connect*
    time and dispatches each in-process MCP tool call from a child of it. Under
    asyncio that child copied its context long before the turn began, so a
    ``ContextVar`` set inside ``run_turn`` is invisible to the tool. Only a
    lookup by ``turn_key`` survives it — which is what this asserts.
    """
    import asyncio

    from agent_fixtures import build_db

    from kirana.tools import ToolContext, dispatch
    from kirana.tools.idempotency import turn_scope

    db = tmp_path / "kirana.db"
    build_db(db)
    ctx = ToolContext(owner_id="7", db_path=db, artifacts_dir=tmp_path)

    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()

    async def reader() -> None:                    # spawned before any turn exists
        while True:
            tool, args = await inbox.get()
            await outbox.put(dispatch(ctx, tool, args))

    reader_task = asyncio.create_task(reader())
    await asyncio.sleep(0)                         # let it capture its context

    try:
        ctx.begin_turn("tg:9:1", "7")
        with turn_scope("tg:9:1"):
            await inbox.put(("receive_stock",
                             {"lines": [{"sku_code": MAGGI, "quantity": "1 packet"}]}))
            result = await outbox.get()
        assert result.ok, result
    finally:
        reader_task.cancel()
        ctx.close()

    conn = connect(db)
    with read_only(conn):
        keys = [r["key"] for r in conn.execute("SELECT key FROM idempotency_keys")]
    conn.close()
    assert keys == ["tg:9:1#receive_stock#n0"]


@pytest.mark.parametrize("source", ["telegram", "console"])
async def test_claim_is_atomic_for_any_source(runtime_factory, source):
    runtime, _ = runtime_factory(sell_two_kg_sugar)
    key = f"{source}:1:1"
    assert runtime.store.claim(key, source=source, chat_id="1", update_id=None)
    assert not runtime.store.claim(key, source=source, chat_id="1", update_id=None)


# ---------------------------------------------------------------------------
# M5 — a crashed turn's redelivery must not vanish
# ---------------------------------------------------------------------------


def kill_the_process_holding(db: Path, turn_key: str) -> None:
    """Leave the claim exactly as a SIGKILL mid-turn would: still ``in_progress``.

    Nothing else models this. A script that raises is a *handled* failure and
    closes the claim out; a real crash does not get to run its ``except``.
    """
    conn = connect(db)
    with conn:
        conn.execute(
            "UPDATE transport_updates SET status='in_progress', completed_at=NULL,"
            " received_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE turn_key=?",
            (turn_key,),
        )
    conn.close()


async def test_a_crashed_process_redelivery_answers_the_owner(runtime_factory, tmp_path):
    """The finding: seconds after a crash, not ten minutes, and not in silence.

    ``STALE_TURN_SECONDS`` is 600 and a container is back in about two, so the
    claim still reads ``in_progress`` and the old code returned "in flight" —
    no reply, no error, nothing for the owner to look at. Liveness is now decided
    by *who* holds the claim, which is answerable immediately.
    """
    runtime, _ = runtime_factory(sell_two_kg_sugar)
    db = runtime.config.db_path
    before = stock(db, SUGAR)

    await runtime.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                           turn_key="tg:99:7101", source="telegram", update_id=7101)
    assert stock(db, SUGAR) == before - 2000
    kill_the_process_holding(db, "tg:99:7101")
    await runtime.aclose()

    # The restart is two seconds old, nowhere near the staleness window.
    restarted, recorder2 = runtime_factory(sell_two_kg_sugar)
    sink = _Capture()
    replay = await restarted.run_turn(chat_id=99, owner_id=7, text="bill 2kg sugar, cash",
                                      turn_key="tg:99:7101", source="telegram",
                                      update_id=7101, sink=sink)

    assert replay.dedupe_reason == "abandoned"
    assert recorder2.prompts == [], "the model was not re-run against a moved shop"
    assert stock(db, SUGAR) == before - 2000
    assert bill_count(db) == 1

    # The whole point of the finding: the owner is told something.
    from kirana.agent.runtime import ABANDONED_TURN

    assert sink.texts == [ABANDONED_TURN]
    assert replay.error == "abandoned"
    # And the claim is closed out, so a third delivery is not stuck on it either.
    assert restarted.store.update_status("tg:99:7101") == "failed"


async def test_a_live_turn_in_this_process_is_still_recognised_as_live(runtime_factory):
    """The other half: "held by a dead process" must not swallow a live one."""
    import asyncio

    started, release = asyncio.Event(), asyncio.Event()

    async def slow(turn) -> None:
        started.set()
        await release.wait()
        await turn.say("done")

    runtime, _ = runtime_factory(slow)
    task = asyncio.create_task(runtime.run_turn(
        chat_id=99, owner_id=7, text="hello", turn_key="tg:99:7201",
        source="telegram", update_id=7201))
    await started.wait()

    sink = _Capture()
    duplicate = await runtime.run_turn(chat_id=99, owner_id=7, text="hello",
                                       turn_key="tg:99:7201", source="telegram",
                                       update_id=7201, sink=sink)
    assert duplicate.dedupe_reason == "in_flight"
    assert sink.texts == [], "a genuine in-flight duplicate stays silent"

    release.set()
    assert (await task).ok


class _Capture:
    """A sink that keeps what the owner would have seen."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.tools: list[str] = []

    async def on_text(self, text: str) -> None:
        self.texts.append(text)

    async def on_tool(self, tool_name: str) -> None:
        self.tools.append(tool_name)


async def test_the_harness_error_actually_reaches_the_owner(runtime_factory):
    """Appending to ``result.texts`` is not delivery, and the transport reads the sink.

    Every harness-authored sentence — the timeout note, the crash note — was
    written into the result and never sent, because ``bot.message`` streams from
    the sink and never looks at ``texts``.
    """
    async def explode(turn) -> None:
        raise RuntimeError("the model went away")

    from kirana.agent.runtime import HARNESS_ERROR

    runtime, _ = runtime_factory(explode)
    sink = _Capture()
    result = await runtime.run_turn(chat_id=1, owner_id=7, text="hello",
                                    turn_key="tg:1:1", update_id=1, sink=sink)
    assert not result.ok
    assert sink.texts == [HARNESS_ERROR]
