"""Hard part #9: two layers of memory, and only one of them is a conversation.

The demo scenario the brief asks for is one sentence long — set a preference,
start a ``/new`` chat, show it still applies — and it is easy to pass by
accident and hard to pass by construction. These tests go after the
construction:

* ``/new`` deletes exactly one row from exactly one table.
* The preference block is rebuilt from SQLite on **every** turn, not carried in
  the conversation, so it cannot be lost by clearing one, compacting one, or
  restarting the process.
* A preference set in turn N is visible in the injected context of turn N+1,
  after ``/new``, and after a restart.
"""

from __future__ import annotations

from pathlib import Path

from agent_fixtures import runtime_factory

from kirana.agent.prompt import store_context_block
from kirana.db import connect, read_only

# Re-exported so the imported fixture is visible in this module's namespace.
__all__ = ["runtime_factory"]


def rows(db: Path, sql: str) -> list[dict]:
    conn = connect(db)
    try:
        with read_only(conn):
            return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


async def script(turn) -> None:
    """The model: set a preference when told to, otherwise read the context back."""
    message = turn.message.lower()
    if message.startswith("always "):
        # In the live agent the model picks the key; here the point under test is
        # what the *harness* does with it afterwards, so the choice is fixed.
        out = turn.call("set_preference", key="default_payment_mode", value="cash")
        assert out["ok"], out
        await turn.say("Noted — cash by default from now on.")
        return
    await turn.say(f"history={len(turn.history)} prompt-has-prefs="
                   f"{'Payments are taken as' in turn.prompt}")


async def test_preferences_are_injected_on_every_turn(runtime_factory):
    runtime, recorder = runtime_factory(script)
    for n in range(1, 4):
        await runtime.run_turn(chat_id=1, owner_id=7, text="what's up?",
                               turn_key=f"tg:1:{n}", update_id=n)
    assert len(recorder.prompts) == 3
    for prompt in recorder.prompts:
        assert "<store_context" in prompt
        # The setting, as the sentence it is now rendered as rather than as
        # `default_payment_mode = upi`. D200: the listing was the F4 defect.
        assert "Payments are taken as UPI unless you say otherwise." in prompt
        # And the invoice identity is deliberately *not* here. The tools read it
        # out of `owner_prefs` themselves; it was eight quotable lines the model
        # never needed.
        assert "Shree Ganesh Kirana Stores" not in prompt
        assert "shop_name" not in prompt


async def test_new_clears_the_conversation_and_keeps_everything_else(runtime_factory):
    """The demo scenario, asserted rather than demonstrated."""
    runtime, recorder = runtime_factory(script)
    db = runtime.config.db_path

    await runtime.run_turn(chat_id=1, owner_id=7, text="always cash unless I say UPI",
                           turn_key="tg:1:1", update_id=1)
    assert rows(db, "SELECT pref_value FROM owner_prefs WHERE owner_id='7'"
                    " AND pref_key='default_payment_mode'")[0]["pref_value"] == "cash"

    await runtime.run_turn(chat_id=1, owner_id=7, text="anything?",
                           turn_key="tg:1:2", update_id=2)
    assert "history=2" in recorder.turns[-1].texts[0]     # the conversation has history
    assert rows(db, "SELECT * FROM agent_sessions")       # and a persisted session id

    # /new
    cleared = await runtime.reset_chat(1)
    assert cleared
    assert rows(db, "SELECT * FROM agent_sessions") == []

    await runtime.run_turn(chat_id=1, owner_id=7, text="and now?",
                           turn_key="tg:1:3", update_id=3)

    last = recorder.turns[-1]
    assert last.history == []                             # conversation is gone
    assert "Payments are taken as cash" in last.prompt    # the preference is not
    # Durable knowledge the model does not need is durable *and* absent from its
    # context: the GSTIN is on file, the invoice tool reads it, and it is not a
    # string the model can read out (D200).
    assert "27XXXXX0000X1Z5" not in last.prompt
    assert "invoice identity" in last.prompt


async def test_new_touches_no_durable_table(runtime_factory):
    """Named explicitly, because "and nothing else" is the whole claim."""
    runtime, _ = runtime_factory(script)
    db = runtime.config.db_path
    tables = ("products", "owner_prefs", "bills", "bill_items", "customers",
              "khata_entries", "stock_movements", "payments", "artifacts",
              "idempotency_keys", "day_closures")

    await runtime.run_turn(chat_id=1, owner_id=7, text="always cash",
                           turn_key="tg:1:1", update_id=1)
    before = {t: rows(db, f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in tables}

    await runtime.reset_chat(1)

    after = {t: rows(db, f"SELECT COUNT(*) AS n FROM {t}")[0]["n"] for t in tables}
    assert before == after


async def test_preferences_survive_a_restart(runtime_factory):
    runtime, _ = runtime_factory(script)
    db = runtime.config.db_path
    await runtime.run_turn(chat_id=1, owner_id=7, text="always cash",
                           turn_key="tg:1:1", update_id=1)
    await runtime.aclose()

    restarted, recorder2 = runtime_factory(script)
    assert restarted.config.db_path == db
    await restarted.run_turn(chat_id=1, owner_id=7, text="still there?",
                             turn_key="tg:1:2", update_id=2)
    assert "Payments are taken as cash" in recorder2.prompts[-1]


async def test_session_id_is_persisted_and_resumed(runtime_factory):
    """Conversation continuity is a stored id, not a process-lifetime object."""
    runtime, _ = runtime_factory(script)
    db = runtime.config.db_path
    result = await runtime.run_turn(chat_id=1, owner_id=7, text="hello",
                                    turn_key="tg:1:1", update_id=1)
    stored = rows(db, "SELECT chat_id, session_id, turns FROM agent_sessions")
    assert stored[0]["session_id"] == result.session_id
    assert stored[0]["turns"] == 1

    await runtime.aclose()
    restarted, _ = runtime_factory(script)
    chat = await restarted.chat("1", "7")
    # The new process picked the id back off disk and would hand it to
    # ClaudeAgentOptions(resume=...).
    assert chat.conversation.session_id == stored[0]["session_id"]


async def test_owner_identity_is_the_user_not_the_chat(runtime_factory):
    """The same shopkeeper in a group chat keeps his own defaults.

    ``owner_id`` scopes preferences and drafts; ``chat_id`` scopes the
    conversation. Getting these the wrong way round is the bug where a
    preference "disappears" the moment the owner messages from a group.
    """
    runtime, recorder = runtime_factory(script)
    await runtime.run_turn(chat_id=1, owner_id=7, text="always cash",
                           turn_key="tg:1:1", update_id=1)

    # Same person, completely different chat.
    await runtime.run_turn(chat_id=-100200300, owner_id=7, text="what now?",
                           turn_key="tg:-100200300:2", update_id=2)
    assert "Payments are taken as cash" in recorder.prompts[-1]
    # The owner id itself is no longer rendered. It selects the preference set in
    # `ToolContext` before the block is built, the model never supplies it, and
    # `owner_id = 7` was one more underscored line teaching the register the
    # prompt now forbids (D200).
    assert "owner_id" not in recorder.prompts[-1]

    # A different person in the same chat gets the shop-wide default back.
    await runtime.run_turn(chat_id=1, owner_id=8, text="and me?",
                           turn_key="tg:1:3", update_id=3)
    assert "Payments are taken as UPI" in recorder.prompts[-1]


# ---------------------------------------------------------------------------
# M4 — `/new` sent while a turn is still running
# ---------------------------------------------------------------------------


class _Capture:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def on_text(self, text: str) -> None:
        self.texts.append(text)

    async def on_tool(self, tool_name: str) -> None:
        return None


async def test_new_is_not_undone_by_a_turn_that_was_already_running(runtime_factory):
    """The §6 recording scenario, with the timing the reviewer will actually hit.

    ``reset_chat`` takes no lock and ``concurrent_updates(True)`` is on, so a
    turn started a moment before `/new` finishes a moment after it and writes its
    session id back — re-inserting the row `/new` just deleted. The owner is told
    the conversation was cleared and his next message resumes the old one. The
    turn timeout is 240 s, so the window is the width of a whole turn.

    Durable state was never the exposed half; the conversation was.
    """
    import asyncio

    started, release = asyncio.Event(), asyncio.Event()

    async def slow(turn) -> None:
        started.set()
        await release.wait()
        await turn.say("Billed, ₹412.00 cash.")

    runtime, _ = runtime_factory(slow)
    db = runtime.config.db_path

    # One completed turn first, so `/new` has something to clear — exactly the
    # shape of the reproduction.
    release.set()
    await runtime.run_turn(chat_id=1, owner_id=7, text="hello",
                           turn_key="tg:1:1", update_id=1)
    first_session = rows(db, "SELECT session_id FROM agent_sessions")[0]["session_id"]
    assert first_session

    # Now a turn that is still running when `/new` lands.
    started.clear()
    release.clear()
    sink = _Capture()
    inflight = asyncio.create_task(runtime.run_turn(
        chat_id=1, owner_id=7, text="bill 2kg sugar", turn_key="tg:1:2",
        update_id=2, sink=sink))
    await started.wait()

    cleared = await runtime.reset_chat(1)
    assert cleared
    assert rows(db, "SELECT * FROM agent_sessions") == []

    release.set()
    result = await inflight

    # The row `/new` deleted stays deleted.
    assert rows(db, "SELECT * FROM agent_sessions") == []
    assert result.superseded
    # And the orphan stopped narrating into a conversation the owner had ended —
    # one honest line instead of the rest of its reply.
    from kirana.agent.runtime import SUPERSEDED_TURN

    assert sink.texts == [SUPERSEDED_TURN]

    # The next message therefore starts a genuinely fresh conversation.
    async def report(turn) -> None:
        await turn.say(f"history={len(turn.history)}")

    runtime2, recorder2 = runtime_factory(report)
    await runtime2.run_turn(chat_id=1, owner_id=7, text="and now?",
                            turn_key="tg:1:3", update_id=3)
    assert recorder2.turns[-1].history == []


async def test_new_during_a_turn_keeps_the_work_that_turn_had_already_done(
        runtime_factory):
    """`/new` clears conversation. It does not roll back a bill mid-flight."""
    import asyncio

    started, release = asyncio.Event(), asyncio.Event()

    async def bill_then_wait(turn) -> None:
        found = turn.call("find_products", queries=["2kg sugar"])
        sku = found["data"]["results"][0]["candidates"][0]["sku_code"]
        bill_id = str(turn.call("open_bill")["data"]["bill"]["bill_id"])
        turn.call("add_bill_lines", bill_id=bill_id,
                  lines=[{"sku_code": sku, "quantity": "2kg"}])
        out = turn.call("finalize_bill", bill_id=bill_id, payments=[{"mode": "cash"}])
        assert out["ok"], out
        started.set()
        await release.wait()
        await turn.say("Billed.")

    runtime, _ = runtime_factory(bill_then_wait)
    db = runtime.config.db_path

    task = asyncio.create_task(runtime.run_turn(
        chat_id=1, owner_id=7, text="bill 2kg sugar, cash", turn_key="tg:1:1",
        update_id=1))
    await started.wait()
    await runtime.reset_chat(1)
    release.set()
    await task

    assert rows(db, "SELECT COUNT(*) AS n FROM bills WHERE status='finalized'")[0]["n"] == 1
    assert rows(db, "SELECT * FROM agent_sessions") == []


async def test_the_epoch_guard_is_what_holds_not_the_ordering(runtime_factory):
    """Stated at the seam, because the in-memory flag is a courtesy and this is not.

    ``save_session`` reads the epoch and writes the row inside one
    ``BEGIN IMMEDIATE``. A write carrying a stale epoch is refused there, whether
    or not anything upstream remembered to check a flag first.
    """
    runtime, _ = runtime_factory(script)
    store = runtime.store
    assert store.chat_epoch("42") == 0

    assert store.save_session("42", "session-a", "7", epoch=0) is True
    store.clear_session("42")
    assert store.chat_epoch("42") == 1

    # A turn that started under epoch 0 finishing after the reset.
    assert store.save_session("42", "session-a", "7", epoch=0) is False
    assert store.get_session("42") is None

    # A turn that started after it is written normally.
    assert store.save_session("42", "session-b", "7", epoch=1) is True
    assert store.get_session("42") == "session-b"


def test_store_context_block_is_labelled_as_database_not_conversation():
    block = store_context_block({"default_payment_mode": "upi"}, conn=None)
    assert block.startswith("<store_context")
    assert 'source="database"' in block
    assert "survive a /new chat" in block
    assert "Payments are taken as UPI unless you say otherwise." in block


def test_the_block_carries_no_settings_listing_to_read_out():
    """D200 — the F4 defect was the *shape* of this block, not the tool behind it.

    The failing repetition answered "what preferences are set?" from context with
    ``tools: none``: it had been handed twelve ``key = value`` lines and read them
    out. So the listing is gone. Every setting the model must act on is a
    sentence, the invoice identity is not here at all, and the block says where a
    read-back actually comes from.
    """
    block = store_context_block(
        {"default_payment_mode": "cash", "low_stock_alert": "1", "language": "hinglish",
         "shop_name": "Shree Ganesh Kirana Stores", "shop_gstin": "27XXXXX0000X1Z5",
         "invoice_series": "INV"},
        conn=None,
    )
    for key in ("default_payment_mode", "low_stock_alert", "language",
                "shop_name", "shop_gstin", "invoice_series"):
        assert key not in block, f"{key!r} is still a quotable token in the block"
    assert "27XXXXX0000X1Z5" not in block
    assert "Shree Ganesh Kirana Stores" not in block

    # What survives is behaviour the model has to apply, in sentences.
    assert "Payments are taken as cash unless you say otherwise." in block
    assert "Anything running low gets flagged after a sale." in block
    # D267: this line used to read "Replies come back in Hinglish." — a
    # description of behaviour, in a block introduced as standing instructions
    # to act on. There was nothing in it to act on, and the live read-back
    # announced an English setting in Hinglish. It is an instruction now.
    assert "Reply in Hinglish — switch only if you ask for something else." in block

    # No `key = value` row anywhere inside the element — the shape itself is the
    # thing being prevented, and a prettified dump is still a dump.
    for line in store_context_element(block).splitlines():
        assert " = " not in line, line

    # And a complete read-back is only obtainable from the tool, which is what
    # makes `get_preferences` get called at all.
    assert "get_preferences" in block


def test_a_default_brand_reaches_the_model_as_a_name_not_a_shelf_code(tmp_path):
    """``default_brand_atta = AASH-ATTA-5KG`` was a shelf code in every prompt.

    It is the one setting whose read-back needs a catalogue join, which is why
    the block takes a connection. The model can still *apply* the default — it
    knows which product 'atta' means — without holding the code that the F1 scan
    kept catching in replies.
    """
    from kirana.__main__ import bootstrap
    from kirana.agent.config import AgentConfig

    config = AgentConfig(db_path=tmp_path / "kirana.db",
                         artifacts_dir=tmp_path / "artifacts", cwd=tmp_path / "cwd")
    bootstrap(config)
    conn = connect(config.db_path)
    try:
        block = store_context_block({"default_brand_atta": "AASH-ATTA-5KG"}, conn=conn)
    finally:
        conn.close()
    assert "AASH-ATTA-5KG" not in block
    assert "When you just say atta, it means" in block
    assert "Aashirvaad" in block


# ---------------------------------------------------------------------------
# M2 — recall is durable, but it is not a shop fact
# ---------------------------------------------------------------------------


def store_context_element(block: str) -> str:
    """Just the ``<store_context>…</store_context>`` element, exclusive of the rest."""
    start = block.index("<store_context")
    end = block.index("</store_context>") + len("</store_context>")
    return block[start:end]


def test_a_note_can_never_appear_inside_the_store_context_element():
    """The finding. ``store_context`` asserts *"the owner set these"* about its
    contents, a line away from ``shop_gstin``. A ``note_*`` key is free text the
    model wrote down, so a price it invented in turn 1 would come back in turn 9
    with the database's authority behind it — durable, laundered, and surviving
    both ``/new`` and a restart.
    """
    block = store_context_block(
        {"default_payment_mode": "upi"},
        conn=None,
        notes={"note_prices": "sugar is ₹45/kg", "note_pickup": "Ramesh comes on Fridays"},
    )
    settings = store_context_element(block)
    assert "Payments are taken as UPI unless you say otherwise." in settings
    for leaked in ("note_prices", "note_pickup", "sugar is ₹45/kg", "Ramesh"):
        assert leaked not in settings, f"{leaked!r} is inside the database-attributed element"

    # It is a separate element, with a different source and an explicit trust
    # level — not a sub-heading inside the first one.
    recalled = block.split("</store_context>", 1)[1]
    assert '<recalled_from_conversation source="agent_notes" trust="unverified">' in recalled
    assert 'source="database"' not in recalled
    # The `note_` prefix and the underscores are storage detail, and an
    # underscored token in front of every recalled line is the same shape the
    # settings listing was just removed for (D200). The word and the text stay.
    assert "- pickup — Ramesh comes on Fridays" in recalled
    assert "- prices — sugar is ₹45/kg" in recalled
    assert recalled.rstrip().endswith("</recalled_from_conversation>")

    # And the caveat names the things a tool must be asked for instead.
    for word in ("price", "GST slab", "stock figure", "HSN", "GSTIN", "find_products"):
        assert word in recalled


def test_the_recall_element_is_absent_entirely_when_there_are_no_notes():
    """An empty ``<recalled_from_conversation>`` is an invitation to fill it."""
    for notes in (None, {}):
        block = store_context_block({"shop_name": "Shree Ganesh"}, conn=None, notes=notes)
        assert "recalled_from_conversation" not in block
        assert "agent_notes" not in block
        assert block.rstrip().endswith("</store_context>")


async def test_a_note_set_in_one_turn_is_recalled_in_the_next_but_not_as_a_setting(
        runtime_factory):
    """End to end through the runtime, because the split has to survive `_compose`."""
    async def remember_then_report(turn) -> None:
        if "remember" in turn.message:
            out = turn.call("set_preference", key="note_pickup",
                            value="Ramesh comes on Fridays")
            assert out["ok"], out
            await turn.say("Noted.")
            return
        await turn.say("ok")

    runtime, recorder = runtime_factory(remember_then_report)
    await runtime.run_turn(chat_id=1, owner_id=7, text="remember Ramesh comes on Fridays",
                           turn_key="tg:1:1", update_id=1)
    await runtime.run_turn(chat_id=1, owner_id=7, text="anything?",
                           turn_key="tg:1:2", update_id=2)

    prompt = recorder.prompts[-1]
    assert "Ramesh comes on Fridays" in prompt, "the note is recalled at all"
    assert "note_pickup" not in store_context_element(prompt)
    assert 'trust="unverified"' in prompt
    # The settings the owner really did configure are still where they were.
    assert "Payments are taken as UPI" in store_context_element(prompt)
