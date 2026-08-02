"""The options handed to the SDK, and the console that drives the same runtime.

The options test is the one that would otherwise only be caught in production, by
someone noticing the shop agent behaving like a coding agent. ``setting_sources``
in particular: leaving it unset lets the CLI load this repository's ``CLAUDE.md``
and the developer's own ``~/.claude`` instructions into a graded take-home, and
nothing about the resulting behaviour would look wrong until you went looking.
"""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path

from agent_fixtures import runtime_factory

from kirana.agent.config import BLOCKED_BUILTINS, DEFAULT_MODEL, AgentConfig
from kirana.agent.console import ConsoleSession
from kirana.agent.runtime import AgentRuntime
from kirana.agent.store import TransportStore
from kirana.tools.registry import REGISTRY, allowed_tools

# Re-exported so the imported fixture is visible in this module's namespace.
__all__ = ["runtime_factory"]

# ---------------------------------------------------------------------------
# what the SDK is actually told
# ---------------------------------------------------------------------------


def build_options(tmp_path: Path, resume: str | None = None, **overrides):
    """The real options object the harness would hand ``ClaudeSDKClient``."""
    from agent_fixtures import build_db

    from kirana.tools import ToolContext

    db = tmp_path / "kirana.db"
    if not db.exists():
        build_db(db)
    config = AgentConfig(db_path=db, artifacts_dir=tmp_path / "artifacts",
                         cwd=tmp_path / "agent-cwd", **overrides)
    runtime = AgentRuntime(config, store=TransportStore(db))
    ctx = ToolContext(owner_id="7", db_path=db, artifacts_dir=tmp_path / "artifacts")
    conversation = runtime._sdk_conversation("1", ctx, resume)
    options = conversation._options_factory(resume)
    runtime.store.close()
    ctx.close()
    return options


def test_setting_sources_is_none(tmp_path):
    """Not a preference. Without this the store agent inherits the repo's CLAUDE.md."""
    assert build_options(tmp_path).setting_sources is None


def test_system_prompt_is_a_plain_string_not_the_claude_code_preset(tmp_path):
    prompt = build_options(tmp_path).system_prompt
    assert isinstance(prompt, str)
    assert "kirana" in prompt.lower()


def test_only_our_tools_are_available(tmp_path):
    options = build_options(tmp_path)
    # Built-ins switched off wholesale…
    assert options.tools == []
    # …and named as disallowed as well.
    assert set(BLOCKED_BUILTINS) <= set(options.disallowed_tools)
    # …and the allow-list is exactly the 27 shop tools, fully qualified.
    assert sorted(options.allowed_tools) == sorted(allowed_tools())
    assert len(options.allowed_tools) == len(REGISTRY)
    assert all(name.startswith("mcp__kirana__") for name in options.allowed_tools)


def test_the_mcp_server_is_in_process_and_exclusive(tmp_path):
    options = build_options(tmp_path)
    assert set(options.mcp_servers) == {"kirana"}
    assert options.mcp_servers["kirana"]["type"] == "sdk"
    assert options.strict_mcp_config is True


def test_nothing_can_block_on_a_permission_prompt(tmp_path):
    options = build_options(tmp_path)
    assert options.permission_mode == "dontAsk"
    assert options.permission_prompt_tool_name is None


def test_model_and_max_turns_come_from_config(tmp_path):
    options = build_options(tmp_path, model="claude-sonnet-4-5", max_turns=9)
    assert options.model == "claude-sonnet-4-5"
    assert options.max_turns == 9


def test_an_unset_model_variable_lands_on_the_model_the_evals_measured(monkeypatch):
    """`AgentConfig()` and `AgentConfig.from_env()` must name the same model.

    They did not. The dataclass default was pinned while ``from_env`` still read
    ``os.environ.get(...) or None``, so a deployment without the variable set
    would have driven the CLI's own default — and the eval suite measured a
    100-point swing on ``document-caption-not-restated`` between two models
    against byte-identical ``src/``. A rate in ``docs/HARNESS.md`` §10 only
    means something if the shipped bot is the bot that was measured.
    """
    monkeypatch.delenv("KIRANA_AGENT_MODEL", raising=False)
    assert AgentConfig.from_env().model == DEFAULT_MODEL
    assert AgentConfig().model == DEFAULT_MODEL

    monkeypatch.setenv("KIRANA_AGENT_MODEL", "claude-opus-5")
    assert AgentConfig.from_env().model == "claude-opus-5"


def test_resume_is_threaded_into_the_options(tmp_path):
    assert build_options(tmp_path, resume="abc-123").resume == "abc-123"
    assert build_options(tmp_path).resume is None


def test_the_cli_runs_outside_this_repository(tmp_path):
    """The shop agent has no reason to see this source tree."""
    options = build_options(tmp_path)
    cwd = Path(options.cwd)
    assert cwd == tmp_path / "agent-cwd"
    repo = Path(__file__).resolve().parents[1]
    assert repo not in cwd.parents and cwd != repo
    assert options.add_dirs == []


def test_config_reads_the_documented_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("KIRANA_DB_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("KIRANA_ARTIFACTS_DIR", str(tmp_path / "art"))
    monkeypatch.setenv("KIRANA_AGENT_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("KIRANA_AGENT_MAX_TURNS", "11")
    monkeypatch.setenv("KIRANA_CLAUDE_CLI_PATH", "/usr/local/bin/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    config = AgentConfig.from_env()
    assert config.db_path == tmp_path / "x.db"
    assert config.artifacts_dir == tmp_path / "art"
    assert config.model == "claude-sonnet-4-5"
    assert config.max_turns == 11
    assert config.cli_path == "/usr/local/bin/claude"
    # The key is forwarded to the CLI subprocess rather than read by us.
    assert config.env["ANTHROPIC_API_KEY"] == "sk-test"


def test_a_nonsense_max_turns_falls_back_instead_of_crashing(monkeypatch):
    monkeypatch.setenv("KIRANA_AGENT_MAX_TURNS", "lots")
    assert AgentConfig.from_env().max_turns == 24


def test_agent_config_is_frozen():
    assert dataclasses.fields(AgentConfig)  # sanity
    config = AgentConfig()
    try:
        config.model = "x"  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        return
    raise AssertionError("AgentConfig should be frozen")


# ---------------------------------------------------------------------------
# the console drives the same runtime
# ---------------------------------------------------------------------------


async def test_console_uses_the_same_turn_path(runtime_factory):
    async def script(turn) -> None:
        out = turn.call("find_products", queries=["sugar"])
        await turn.say(out["data"]["results"][0]["candidates"][0]["name"])

    runtime, recorder = runtime_factory(script)
    # The run id is pinned so the assertions can name a key. In production it is
    # random per process — see `ConsoleSession` for the collision that caused.
    session = ConsoleSession(runtime, chat_id="c1", owner_id="7", verbose=False,
                             run_id="r1")

    first = await session.say("how much sugar")
    assert first.text == "Sugar (loose)"
    assert first.turn_key == "console:c1:r1:1"
    assert "<store_context" in recorder.prompts[-1]

    second = await session.say("and again")
    assert second.turn_key == "console:c1:r1:2"

    # Replaying a turn key goes down the same dedupe path Telegram does.
    replay = await session.say("how much sugar", turn_key="console:c1:r1:1")
    assert replay.deduped
    assert len(recorder.prompts) == 2


async def test_two_console_runs_against_one_database_do_not_dedupe_each_other():
    """The collision the run id closes, in the shape it actually happened.

    Found while verifying the turn log against a copy of the live database: the
    second process's first message matched ``console:console:1`` in
    ``transport_updates`` and was dropped as a redelivery, so the owner's opening
    sentence was answered with nothing.
    """
    first = ConsoleSession(None, chat_id="console")  # type: ignore[arg-type]
    second = ConsoleSession(None, chat_id="console")  # type: ignore[arg-type]
    assert first.run_id != second.run_id
    assert first.next_turn_key() != second.next_turn_key()
    # …and a run is still deterministic within itself, so a deliberate replay
    # can name a key.
    assert first.next_turn_key().endswith(":2")


async def test_console_new_clears_only_the_conversation(runtime_factory):
    async def script(turn) -> None:
        await turn.say(f"history={len(turn.history)}")

    runtime, recorder = runtime_factory(script)
    session = ConsoleSession(runtime, chat_id="c1", owner_id="7", verbose=False)
    await session.say("one")
    await session.say("two")
    assert recorder.turns[-1].history

    await session.new()
    await session.say("three")
    assert recorder.turns[-1].history == []
    # The conversation went; the store context came back, rebuilt from SQLite.
    # It reads as sentences now rather than as a settings listing (D200), so the
    # witness is the behaviour it carries, not a key name.
    assert "Payments are taken as UPI unless you say otherwise." in recorder.prompts[-1]


# ---------------------------------------------------------------------------
# entrypoint bootstrap
# ---------------------------------------------------------------------------


def test_bootstrap_migrates_and_seeds_an_empty_database(tmp_path):
    from kirana.__main__ import bootstrap

    config = AgentConfig(db_path=tmp_path / "new.db", artifacts_dir=tmp_path / "art")
    counts = bootstrap(config)
    assert counts["products"] > 0

    from kirana.db import connect, read_only

    conn = connect(config.db_path)
    with read_only(conn):
        tables = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"products", "bills", "owner_prefs", "transport_updates",
            "agent_sessions"} <= tables


def test_bootstrap_never_reseeds_a_shop_that_has_data(tmp_path):
    """A restart against a real shop's database must not touch the catalogue."""
    from kirana.__main__ import bootstrap
    from kirana.db import connect, read_only

    config = AgentConfig(db_path=tmp_path / "new.db", artifacts_dir=tmp_path / "art")
    bootstrap(config)

    conn = connect(config.db_path)
    with conn:
        conn.execute("UPDATE products SET sell_price_paise = 1 "
                     "WHERE sku_code='TATA-SALT-1KG'")
        conn.execute("UPDATE owner_prefs SET pref_value='Deepesh Kirana' "
                     "WHERE pref_key='shop_name'")
    conn.close()

    bootstrap(config)

    conn = connect(config.db_path)
    with read_only(conn):
        price = conn.execute(
            "SELECT sell_price_paise FROM products WHERE sku_code='TATA-SALT-1KG'"
        ).fetchone()["sell_price_paise"]
        name = conn.execute(
            "SELECT pref_value FROM owner_prefs WHERE pref_key='shop_name'"
        ).fetchone()["pref_value"]
    conn.close()
    assert price == 1, "a restart re-seeded a live shop's catalogue"
    assert name == "Deepesh Kirana", "a restart overwrote the owner's own settings"


def test_check_mode_runs_without_a_token(monkeypatch, tmp_path, capsys):
    from kirana import __main__ as entry
    from kirana.__main__ import main

    # The developer's own .env must not decide what this test sees.
    monkeypatch.setattr(entry, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("KIRANA_DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("KIRANA_ARTIFACTS_DIR", str(tmp_path / "art"))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("KIRANA_OWNER_IDS", "")
    assert main(["--check"]) == 0
    out = capsys.readouterr().out
    assert "NO TOKEN" in out
    assert "OPEN TO EVERYONE" in out


def test_check_reports_the_binary_that_will_actually_be_spawned(monkeypatch, tmp_path,
                                                                capsys):
    """It used to print the first ``claude`` on PATH; the SDK prefers the bundled one.

    Harmless locally, and not harmless in the deployment section of
    ``docs/HARNESS.md``, which turns on *which* binary runs — bundled means no
    Node in the image and a glibc base rather than Alpine.
    """
    from kirana import __main__ as entry
    from kirana.__main__ import main

    monkeypatch.setattr(entry, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("KIRANA_DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("KIRANA_ARTIFACTS_DIR", str(tmp_path / "art"))
    monkeypatch.delenv("KIRANA_CLAUDE_CLI_PATH", raising=False)
    assert main(["--check"]) == 0
    out = capsys.readouterr().out

    # Same answer the SDK's own _find_cli would give, computed the same way.
    import claude_agent_sdk

    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if bundled.is_file():
        assert str(bundled) in out
        assert "bundled in the claude-agent-sdk wheel" in out
    else:  # pragma: no cover - a source install with no platform wheel
        assert "cli_path" in out


def test_an_explicit_cli_path_wins_and_says_so():
    from kirana.agent.config import resolve_cli_path

    assert resolve_cli_path("/opt/claude") == ("/opt/claude", "KIRANA_CLAUDE_CLI_PATH")


def test_the_bundled_binary_is_preferred_over_path(monkeypatch, tmp_path):
    """Pinned, because the preference is the SDK's and could change under us."""
    import shutil

    from kirana.agent.config import resolve_cli_path

    monkeypatch.setattr(shutil, "which", lambda name: "/somewhere/on/path/claude")
    path, how = resolve_cli_path(None)
    import claude_agent_sdk

    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if bundled.is_file():
        assert (path, how) == (str(bundled), "bundled in the claude-agent-sdk wheel")
    else:  # pragma: no cover
        assert (path, how) == ("/somewhere/on/path/claude", "PATH")


# ---------------------------------------------------------------------------
# P17 — pre-warming the client `/new` just threw away
# ---------------------------------------------------------------------------


async def test_prewarm_connects_the_client_before_the_owner_types(runtime_factory):
    """``reset_chat`` closes the CLI subprocess; the next message re-spawns it.

    Measured on this machine, three runs: ``ClaudeSDKClient.connect()`` alone is
    1.0–2.2 s of subprocess spawn and handshake. That is what a pre-warm can buy
    back — not the whole of the 21.5 s post-``/new`` turn, most of which is the
    first query priming context that no connect can do for it.
    """
    runtime, _ = runtime_factory(lambda turn: turn.say("Done."))
    await runtime.run_turn(chat_id=1, owner_id=7, text="hello",
                           turn_key="tg:1:1", update_id=1)
    await runtime.reset_chat(1)
    assert "1" not in runtime._chats

    assert await runtime.prewarm(1, 7) is True
    chat = runtime._chats["1"]
    assert chat.conversation.connected is True
    assert chat.busy is False


async def test_a_message_arriving_during_a_prewarm_spawns_one_cli_and_not_two():
    """The regression P17 could cause, and the reason it needed a test.

    ``/new`` fires the pre-warm and the owner types immediately. Both paths call
    ``AgentRuntime.chat``, which is behind ``_chats_lock``, so they share one
    ``ChatRuntime`` and one ``SdkConversation`` — but ``_ensure_client`` is a
    *second* await, and it used to be a bare ``if self._client is None``. Two
    coroutines both find it ``None``, both spawn a ``claude`` subprocess, and one
    of them is orphaned still running. Driven against the real
    ``SdkConversation`` rather than the scripted double, because the lock being
    tested is production's.
    """
    from kirana.agent.conversation import SdkConversation

    spawns = 0

    class Slow:
        async def disconnect(self) -> None:
            return None

    async def spawn(self):
        nonlocal spawns
        spawns += 1
        await asyncio.sleep(0.05)  # a subprocess is not instant
        return Slow()

    conv = SdkConversation(lambda _resume: None)
    conv._spawn = spawn.__get__(conv, SdkConversation)

    warm = asyncio.create_task(conv.connect())
    await asyncio.sleep(0)  # the owner types while the spawn is in flight
    client = await conv._ensure_client()
    await warm

    assert spawns == 1
    assert client is conv._client
    assert conv.connects == 1


async def test_closing_a_conversation_mid_spawn_does_not_leak_the_subprocess():
    """`/new` twice in a row: the second one closes what the first is connecting."""
    from kirana.agent.conversation import SdkConversation

    disconnected = []

    class Slow:
        async def disconnect(self) -> None:
            disconnected.append(True)

    async def spawn(self):
        await asyncio.sleep(0.05)
        return Slow()

    conv = SdkConversation(lambda _resume: None)
    conv._spawn = spawn.__get__(conv, SdkConversation)

    warm = asyncio.create_task(conv.connect())
    await asyncio.sleep(0)
    await conv.close()
    await warm

    assert disconnected == [True], "the close waited for the spawn and then took it down"
    assert conv._client is None


async def test_a_prewarm_that_cannot_connect_is_swallowed(runtime_factory, caplog):
    """`/new` has already succeeded by then. A failed pre-warm costs nothing."""
    runtime, _ = runtime_factory(lambda turn: turn.say("Done."))
    inner = runtime._conversation_factory

    def factory(chat_id, ctx, resume):
        conversation = inner(chat_id, ctx, resume)

        async def explode() -> None:
            raise RuntimeError("no claude binary")

        conversation.connect = explode
        return conversation

    runtime._conversation_factory = factory
    assert await runtime.prewarm(1, 7) is False
    # And the turn that follows it still runs — the failure was not sticky.
    runtime._conversation_factory = inner
    await runtime._drop_chat("1")
    result = await runtime.run_turn(chat_id=1, owner_id=7, text="hello",
                                    turn_key="tg:1:1", update_id=1)
    assert result.ok
