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
                   f"{'default_payment_mode' in turn.prompt}")


async def test_preferences_are_injected_on_every_turn(runtime_factory):
    runtime, recorder = runtime_factory(script)
    for n in range(1, 4):
        await runtime.run_turn(chat_id=1, owner_id=7, text="what's up?",
                               turn_key=f"tg:1:{n}", update_id=n)
    assert len(recorder.prompts) == 3
    for prompt in recorder.prompts:
        assert "<store_context" in prompt
        assert "default_payment_mode = upi" in prompt
        assert "shop_name = Shree Ganesh Kirana Stores" in prompt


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
    assert "default_payment_mode = cash" in last.prompt   # the preference is not
    assert "shop_gstin = 27XXXXX0000X1Z5" in last.prompt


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
    assert "default_payment_mode = cash" in recorder2.prompts[-1]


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
    assert "default_payment_mode = cash" in recorder.prompts[-1]
    assert "owner_id = 7" in recorder.prompts[-1]

    # A different person in the same chat gets the shop-wide default back.
    await runtime.run_turn(chat_id=1, owner_id=8, text="and me?",
                           turn_key="tg:1:3", update_id=3)
    assert "default_payment_mode = upi" in recorder.prompts[-1]


def test_store_context_block_is_labelled_as_database_not_conversation():
    block = store_context_block({"default_payment_mode": "upi"}, owner_id="7")
    assert block.startswith("<store_context")
    assert 'source="database"' in block
    assert "survive a /new chat" in block
    assert "default_payment_mode = upi" in block
