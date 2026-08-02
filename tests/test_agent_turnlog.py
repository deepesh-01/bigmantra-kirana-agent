"""The turn log, the OTel plumbing, and the report — checked against real turns.

The failure mode this file exists against is not "the code throws". It is a log
that looks plausible and is missing the thing you needed, or worse, one that is
quietly wrong about it. So the tests here are mostly of the form *make the defect
happen for real, then assert the record says so*: a genuine oversell refusal
through the real tool layer, a genuine redelivery through the real claim table, a
send that Telegram genuinely refuses.

Three rules from ``kirana.agent.turnlog`` are asserted directly rather than being
left to review — logging never breaks a turn, text is opt-in, and no rupee figure
reaches a default-mode record.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from agent_fixtures import build_runtime

from kirana.agent.config import (
    CONSOLE_EXPORTER_REFUSED,
    AgentConfig,
    TurnLogConfig,
    telemetry_env,
)
from kirana.agent.turnlog import (
    NULL_RECORDER,
    RECORD_VERSION,
    TurnLog,
    TurnRecorder,
)
from kirana.agent.turnreport import TurnReport, read_records, render


def read_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


async def run(tmp_path: Path, script, *, text: bool = False, turns=("hello",)):
    """Drive real turns through the real runtime with the log switched on."""
    log_path = tmp_path / "turns.jsonl"
    runtime, recorder = build_runtime(
        tmp_path, script, turnlog=TurnLogConfig(path=log_path, include_text=text))
    try:
        from kirana.agent.console import ConsoleSession

        session = ConsoleSession(runtime, verbose=False)
        results = [await session.say(said) for said in turns]
    finally:
        await runtime.aclose()
    return read_lines(log_path), results, recorder


# ---------------------------------------------------------------------------
# rule 4 — off unless configured
# ---------------------------------------------------------------------------


def test_no_configuration_means_no_recorder_and_no_file(tmp_path):
    """The normal case. Nothing is created and nothing is measured."""
    log = TurnLog(TurnLogConfig())
    assert log.enabled is False
    assert log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=None,
                        source="console", trigger="console") is NULL_RECORDER
    assert list(tmp_path.iterdir()) == []


def test_the_null_recorder_answers_every_call_the_real_one_does():
    """A missed method would be an AttributeError mid-bill, only when logging is off.

    Compared by name rather than by hand: the real recorder is the one that grows
    a method, and the no-op has to grow it in the same commit.
    """
    real = {name for name in vars(TurnRecorder) if name.startswith("note_")}
    null = {name for name in vars(type(NULL_RECORDER)) if name.startswith("note_")}
    assert real <= null, f"the no-op recorder is missing {sorted(real - null)}"


# ---------------------------------------------------------------------------
# a real turn, and what its record says
# ---------------------------------------------------------------------------


async def test_one_turn_writes_one_record_with_the_shape_the_report_reads(tmp_path):
    async def script(turn):
        turn.call("find_products", queries=["sugar"])
        await turn.say("Sugar is ₹56.00 a kilo.")

    records, results, _ = await run(tmp_path, script)

    assert len(records) == 1
    record = records[0]
    assert record["v"] == RECORD_VERSION
    assert record["turn_key"] == results[0].turn_key
    assert record["source"] == "console" and record["trigger"] == "console"
    assert record["claim"]["fresh"] is True and record["claim"]["reason"] == "new"
    assert record["outcome"]["ok"] is True
    assert record["outcome"]["silent"] is False
    # The sink counted a real send, so first_send is a number and not None.
    assert record["chat"]["sent"] == 1
    assert isinstance(record["ms"]["first_send"], int)
    assert record["ms"]["last_send"] >= record["ms"]["first_send"]
    assert record["ms"]["total"] >= record["ms"]["last_send"]
    # And the tool call carries its own name, unprefixed, with an outcome.
    assert [call["name"] for call in record["tools"]["calls"]] == ["find_products"]
    assert record["tools"]["calls"][0]["ok"] is True
    assert record["tools"]["calls"][0].get("code") is None


async def test_a_refusal_is_recorded_by_its_code_not_its_sentence(tmp_path):
    """The oversell guard, fired for real, then read back out of the file.

    This is the whole point of the tool half of the record. ``INSUFFICIENT_STOCK``
    in a file is greppable; *"only 6 packets in stock"* is a sentence somebody
    has to read and interpret.
    """
    async def script(turn):
        found = turn.call("find_products", queries=["maggi"])
        sku = found["data"]["results"][0]["candidates"][0]["sku_code"]
        bill_id = str(turn.call("open_bill")["data"]["bill"]["bill_id"])
        turn.call("add_bill_lines", bill_id=bill_id,
                  lines=[{"sku_code": sku, "quantity": "100000"}])
        await turn.say("That is more than I have.")

    records, _, _ = await run(tmp_path, script)
    calls = records[0]["tools"]["calls"]
    codes = records[0]["tools"]["refusals"]

    assert codes, "a refusal happened and the record does not say so"
    assert "INSUFFICIENT_STOCK" in codes
    refused = [call for call in calls if call.get("code")]
    assert refused[0]["ok"] is False
    assert refused[0]["name"] == "add_bill_lines"
    # The code, never the sentence: the refusal message names a quantity and a
    # product, and none of that is in the record.
    blob = json.dumps(records[0]).lower()
    assert "packet" not in blob and "100000" not in blob


async def test_an_artifact_records_its_upload_and_whether_it_carried_a_caption(tmp_path):
    """Through the Telegram transport, because upload time is a transport fact."""
    from test_agent_ux import FakeBot, FakeUpdate, make_bot

    async def script(turn):
        found = turn.call("find_products", queries=["4 maggi"])
        sku = found["data"]["results"][0]["candidates"][0]["sku_code"]
        bill_id = str(turn.call("open_bill")["data"]["bill"]["bill_id"])
        turn.call("add_bill_lines", bill_id=bill_id,
                  lines=[{"sku_code": sku, "quantity": "4"}])
        turn.call("finalize_bill", bill_id=bill_id, payments=[{"mode": "cash"}])
        out = turn.call("create_invoice_pdf", bill_id=bill_id)
        assert out["ok"], out
        await turn.say("Bill cut, PDF attached.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script,
                               turnlog=TurnLogConfig(path=log_path))
    try:
        bot, _ = make_bot(runtime=runtime)
        fake = FakeBot()
        await bot.message(FakeUpdate(1, text="bill 2 maggi cash"),
                          type("C", (), {"bot": fake})())
    finally:
        await runtime.aclose()

    record = read_lines(log_path)[0]
    artifacts = record["chat"]["artifacts"]
    assert len(artifacts) == 1
    assert artifacts[0]["kind"] == "invoice_pdf"
    assert artifacts[0]["sent"] is True
    assert artifacts[0]["caption"] is True
    assert isinstance(artifacts[0]["upload_ms"], int)
    # A boolean, not the caption itself — the caption carries a rupee figure.
    assert artifacts[0]["caption"] is True
    assert "₹" not in json.dumps(record)


async def test_a_redelivered_update_is_a_record_that_says_it_never_ran(tmp_path):
    """The claim table decided it; the file has to agree, or the report over-counts."""
    async def script(turn):
        turn.call("find_products", queries=["sugar"])
        await turn.say("Sugar.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        from kirana.agent.console import ConsoleSession

        session = ConsoleSession(runtime, verbose=False)
        await session.say("how much sugar", turn_key="console:console:r:1")
        await session.say("how much sugar", turn_key="console:console:r:1")
    finally:
        await runtime.aclose()

    first, second = read_lines(log_path)
    assert first["claim"]["fresh"] is True
    assert second["claim"]["fresh"] is False
    assert second["outcome"]["deduped"] is True
    assert second["tools"]["n"] == 0
    # And the report counts one turn, not two.
    assert len(TurnReport(read_lines(log_path)).ran) == 1


async def test_a_silent_turn_is_marked_silent(tmp_path):
    """A turn that ran and delivered nothing.

    Constructed by muting the sink rather than by making the model say nothing,
    because the harness fills a real silence with a sentence of its own — so the
    only way the owner genuinely receives nothing is a delivery failure.
    """
    from kirana.agent.turnlog import TurnLog as _TurnLog

    log = _TurnLog(TurnLogConfig(path=tmp_path / "t.jsonl"))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=1,
                            source="telegram", trigger="message")
    recorder.note_claim("new", fresh=True, replay=False)
    recorder.note_sent(ok=False)
    recorder.emit()

    record = read_lines(tmp_path / "t.jsonl")[0]
    assert record["outcome"]["silent"] is True
    assert record["chat"]["failed"] == 1
    assert "turns that ended silent         1" in render(tmp_path / "t.jsonl")


# ---------------------------------------------------------------------------
# rule 2 and rule 3 — text is opt-in, money is not ours
# ---------------------------------------------------------------------------


async def test_a_default_record_carries_no_prose_and_no_rupee_figure(tmp_path):
    async def script(turn):
        turn.call("find_products", queries=["sugar"])
        await turn.say("Sugar is ₹56.00 a kilo, 40 kg left.")

    records, _, _ = await run(tmp_path, script, turns=("kitna sugar bacha hai",))
    blob = json.dumps(records[0], ensure_ascii=False)

    assert "text" not in records[0]
    assert "₹" not in blob, "a rupee figure reached a default-mode record"
    assert "kitna sugar" not in blob
    assert "40 kg left" not in blob


async def test_the_text_flag_adds_both_sides_and_nothing_else(tmp_path):
    async def script(turn):
        await turn.say("Sugar is ₹56.00 a kilo.")

    records, _, _ = await run(tmp_path, script, text=True,
                              turns=("kitna sugar bacha hai",))

    assert records[0]["text"]["owner"] == "kitna sugar bacha hai"
    assert records[0]["text"]["reply"] == "Sugar is ₹56.00 a kilo."


def test_the_owner_text_recorded_is_his_words_not_the_composed_prompt(tmp_path):
    """The runtime prepends a store-context block to every prompt.

    Logging *that* would put the owner's whole preference set into every record
    and make the text flag far more revealing than it says it is.
    """
    log = TurnLog(TurnLogConfig(path=tmp_path / "t.jsonl", include_text=True))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=None,
                            source="console", trigger="console")
    recorder.note_owner_text("2kg sugar")
    recorder.emit()
    assert read_lines(tmp_path / "t.jsonl")[0]["text"]["owner"] == "2kg sugar"


# ---------------------------------------------------------------------------
# rule 1 — logging never breaks a turn
# ---------------------------------------------------------------------------


async def test_an_unwritable_log_does_not_fail_the_turn(tmp_path, caplog):
    """The path is a directory. Every write fails; every turn still answers."""
    blocked = tmp_path / "blocked.jsonl"
    blocked.mkdir()

    async def script(turn):
        await turn.say("Still here.")

    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=blocked))
    try:
        from kirana.agent.console import ConsoleSession

        session = ConsoleSession(runtime, verbose=False)
        first = await session.say("hello")
        second = await session.say("hello again")
    finally:
        await runtime.aclose()

    assert first.ok and second.ok
    assert "Still here." in first.text
    # Said once, then the log switches itself off rather than retrying per turn.
    assert sum(1 for r in caplog.records if "not writable" in r.getMessage()) == 1


async def test_a_recorder_method_that_raises_is_swallowed(tmp_path, caplog):
    """Every ``note_*`` is wrapped. A broken one must not reach the turn."""
    log = TurnLog(TurnLogConfig(path=tmp_path / "t.jsonl"))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=None,
                            source="console", trigger="console")
    # An object whose attribute access explodes, handed in where an outcome goes.
    class Hostile:
        def __getattr__(self, name):
            raise RuntimeError("boom")

    recorder.note_outcome(Hostile())
    recorder.emit()
    assert read_lines(tmp_path / "t.jsonl")
    assert any("note_outcome failed" in r.getMessage() for r in caplog.records)


def test_emit_is_idempotent(tmp_path):
    """The transport emits in a ``finally``; a second call must not double-count."""
    log = TurnLog(TurnLogConfig(path=tmp_path / "t.jsonl"))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=None,
                            source="console", trigger="console")
    recorder.emit()
    recorder.emit()
    assert len(read_lines(tmp_path / "t.jsonl")) == 1


async def test_the_transport_writes_exactly_one_record_per_update(tmp_path):
    """Two emitters exist — the runtime's and the transport's — and only one fires."""
    from test_agent_ux import FakeBot, FakeUpdate, make_bot

    async def script(turn):
        await turn.say("Done.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        bot, _ = make_bot(runtime=runtime)
        fake = FakeBot()
        context = type("C", (), {"bot": fake})()
        await bot.message(FakeUpdate(1, text="hello"), context)
        await bot.message(FakeUpdate(2, text="again"), context)
    finally:
        await runtime.aclose()

    records = read_lines(log_path)
    assert len(records) == 2
    assert [r["turn_key"] for r in records] == ["tg:5:1", "tg:5:2"]
    assert all(r["trigger"] == "message" for r in records)


# ---------------------------------------------------------------------------
# the transport's own facts
# ---------------------------------------------------------------------------


async def test_a_tap_records_the_turn_that_offered_the_button(tmp_path):
    """Offered-versus-tapped is joinable across two turns without any label."""
    from test_agent_ux import FakeBot, FakeCallbackUpdate, make_bot

    from kirana.agent.config import TelegramConfig

    async def script(turn):
        turn.call("find_products", queries=["atta"])
        await turn.say("Which atta?")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                                typing_interval_s=30.0, progress_after_s=999.0)
        bot, _ = make_bot(config=config, runtime=runtime)
        fake = FakeBot()
        context = type("C", (), {"bot": fake})()
        from test_agent_ux import FakeUpdate

        await bot.message(FakeUpdate(1, text="add atta"), context)
        token = next(iter(bot._choices._entries))
        await bot.on_choice(FakeCallbackUpdate(2, data=token), context)
    finally:
        await runtime.aclose()

    offered, tapped = read_lines(log_path)
    assert offered["chat"]["choices"]["offered"] >= 2
    assert offered["chat"]["choices"]["attached"] is True
    assert tapped["trigger"] == "callback"
    assert tapped["chat"]["tap"]["from_turn"] == offered["turn_key"]
    assert tapped["chat"]["tap"]["index"] == 0
    assert tapped["chat"]["tap"]["reason"] == "ok"
    # The label is not in the record — only its length.
    assert isinstance(tapped["chat"]["tap"]["label_chars"], int)


async def test_a_tap_on_a_dead_button_is_still_written_down(tmp_path):
    """Otherwise a button tapped after ``/new`` looks exactly like one ignored."""
    from test_agent_ux import FakeBot, FakeCallbackUpdate, make_bot

    async def script(turn):
        await turn.say("Done.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        bot, _ = make_bot(runtime=runtime)
        await bot.on_choice(FakeCallbackUpdate(9, data="not-a-token"),
                            type("C", (), {"bot": FakeBot()})())
    finally:
        await runtime.aclose()

    record = read_lines(log_path)[0]
    assert record["chat"]["tap"]["reason"] == "unknown"
    assert "claim" not in record or not record["claim"]
    assert record["tools"]["n"] == 0
    assert TurnReport(read_lines(log_path)).dead_taps


async def test_a_send_telegram_refuses_is_counted_and_named_by_exception_type(tmp_path):
    from test_agent_ux import FakeContext, FakeUpdate, RefusingBot, make_bot

    async def script(turn):
        await turn.say("This will not get through.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        bot, _ = make_bot(runtime=runtime)
        await bot.message(FakeUpdate(1, text="hello"), FakeContext(RefusingBot()))
    finally:
        await runtime.aclose()

    record = read_lines(log_path)[0]
    assert record["chat"]["failed"] >= 1
    assert any(entry.startswith("reply:") for entry in record["chat"]["telegram_errors"])
    assert record["chat"]["repairs"], "the silence repair fired and was not recorded"


# ---------------------------------------------------------------------------
# layer 2 — the CLI's telemetry, which is environment and a guard
# ---------------------------------------------------------------------------


def test_telemetry_is_empty_unless_enabled():
    assert telemetry_env({}) == {}
    assert telemetry_env({"OTEL_METRICS_EXPORTER": "otlp"}) == {}


def test_the_console_exporter_is_overridden_not_merely_warned_about(caplog):
    """Stdout is the SDK's message channel. ``console`` would corrupt it.

    The variable is *inherited* by the subprocess, so declining to set it would
    change nothing — the returned dict has to override it.
    """
    env = telemetry_env({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": "console",
        "OTEL_LOGS_EXPORTER": "CONSOLE",
        "OTEL_TRACES_EXPORTER": "otlp",
    })
    assert env["OTEL_METRICS_EXPORTER"] == "none"
    assert env["OTEL_LOGS_EXPORTER"] == "none"
    assert env["OTEL_TRACES_EXPORTER"] == "otlp"
    said = [r.getMessage() for r in caplog.records]
    assert any(CONSOLE_EXPORTER_REFUSED.split("%s")[0] in m or "console" in m
               for m in said)


def test_no_exporter_variable_can_leave_this_function_saying_console():
    """Belt to the braces above, over every signal at once."""
    env = telemetry_env({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": "console",
        "OTEL_LOGS_EXPORTER": "console",
        "OTEL_TRACES_EXPORTER": "console",
    })
    assert "console" not in json.dumps(env).lower()


def test_traces_switch_on_the_beta_flag_they_require():
    env = telemetry_env({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
    })
    assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"


def test_metrics_alone_do_not_switch_on_the_trace_beta():
    env = telemetry_env({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": "otlp",
    })
    assert "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" not in env


def test_the_service_name_defaults_to_this_shop_not_claude_code():
    env = telemetry_env({"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                         "OTEL_METRICS_EXPORTER": "otlp"})
    assert env["OTEL_SERVICE_NAME"] == "kirana-agent"
    named = telemetry_env({"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                           "OTEL_METRICS_EXPORTER": "otlp",
                           "OTEL_SERVICE_NAME": "mine"})
    assert named["OTEL_SERVICE_NAME"] == "mine"


def test_content_variables_pass_through_only_when_set():
    off = telemetry_env({"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                         "OTEL_LOGS_EXPORTER": "otlp"})
    assert "OTEL_LOG_USER_PROMPTS" not in off
    on = telemetry_env({"CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                        "OTEL_LOGS_EXPORTER": "otlp",
                        "OTEL_LOG_USER_PROMPTS": "1"})
    assert on["OTEL_LOG_USER_PROMPTS"] == "1"


def test_the_diag_flag_raises_the_level_the_cli_stderr_is_logged_at(tmp_path):
    """``CLAUDE_CODE_OTEL_DIAG_STDERR`` is the only way to see an exporter fail.

    It arrives on the subprocess's stderr, which the harness logs at DEBUG — so
    without this the operator would have asked for diagnostics and got nothing
    on a normal INFO run.
    """
    import logging

    from agent_fixtures import build_db

    from kirana.agent.runtime import AgentRuntime
    from kirana.agent.store import TransportStore

    db = tmp_path / "kirana.db"
    build_db(db)
    quiet = AgentRuntime(AgentConfig(db_path=db, artifacts_dir=tmp_path / "a",
                                     cwd=tmp_path / "c"),
                         store=TransportStore(db))
    loud = AgentRuntime(
        AgentConfig(db_path=db, artifacts_dir=tmp_path / "a", cwd=tmp_path / "c",
                    env={"CLAUDE_CODE_OTEL_DIAG_STDERR": "1"}),
        store=TransportStore(db))
    assert quiet.config.otel_diag is False
    assert loud.config.otel_diag is True

    seen: list[int] = []
    runtime_log = logging.getLogger("kirana.agent.runtime")
    original = runtime_log.log
    try:
        runtime_log.log = lambda level, *a, **k: seen.append(level)  # type: ignore[method-assign]
        quiet._cli_stderr("1")("a line")
        loud._cli_stderr("1")("a line")
    finally:
        runtime_log.log = original  # type: ignore[method-assign]
        quiet.store.close()
        loud.store.close()
    assert seen == [logging.DEBUG, logging.INFO]


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------


def write_log(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def synthetic(**overrides: Any) -> dict[str, Any]:
    record = {
        "v": RECORD_VERSION, "ts": "2026-08-02T10:00:00.000Z", "turn_key": "tg:1:1",
        "chat_id": "1", "owner_id": "7", "update_id": 1,
        "source": "telegram", "trigger": "message", "instance": "h:1:a",
        "ms": {"queue": 200, "claim": 2, "first_send": 4000, "last_send": 4200,
               "total": 4300, "model": 3900, "model_api": 3500},
        "claim": {"ms": 2, "reason": "new", "fresh": True, "replay": False},
        "outcome": {"ok": True, "error": None, "deduped": False, "silent": False,
                    "num_turns": 3, "subtype": "success", "stop_reason": None},
        "tools": {"n": 1, "calls": [{"name": "find_products", "at": 10, "ms": 30,
                                     "ok": True}], "refusals": []},
        "chat": {"sent": 1, "failed": 0, "bubbles": 1, "quoted": False,
                 "progress_note": {"shown": False, "steps": 0, "deleted": False,
                                   "visible_ms": None},
                 "choices": None, "tap": None, "toasts": [], "artifacts": [],
                 "repairs": [], "telegram_errors": []},
        "cost": {"input": 100, "output": 200, "cache_read": 9000},
        "session": {"id": "s1", "cost_usd": 0.02, "api_cumulative_ms": 3500},
    }
    record.update(overrides)
    return record


def test_the_report_reads_a_file_and_prints_the_lines_a_person_greps(tmp_path):
    path = write_log(tmp_path / "t.jsonl", [synthetic(), synthetic(turn_key="tg:1:2")])
    out = render(path)

    assert "TURN LOG SCORECARD   2 records" in out
    assert "2 turns ran the model" in out
    assert "handler → first message sent" in out
    assert "find_products" in out


def test_cost_is_summed_over_sessions_not_over_turns(tmp_path):
    """``total_cost_usd`` is the session's running total, measured on a live run.

    Three turns of one session at 0.16 → 0.18 → 0.21 cost twenty-one cents in
    total, not fifty-five. Adding the column up was the obvious implementation
    and it over-reported by 3×.
    """
    path = write_log(tmp_path / "t.jsonl", [
        synthetic(session={"id": "s1", "cost_usd": 0.1626}),
        synthetic(turn_key="tg:1:2", session={"id": "s1", "cost_usd": 0.1828}),
        synthetic(turn_key="tg:1:3", session={"id": "s1", "cost_usd": 0.2092}),
        # `/new` starts a second session, whose total is additive.
        synthetic(turn_key="tg:1:4", session={"id": "s2", "cost_usd": 0.0491}),
    ])
    report = TurnReport(*read_records(path))
    assert report.cost_usd() == pytest.approx(0.2092 + 0.0491)
    assert "$0.2583 over 4 turns in 2 session(s)" in render(path)


def test_a_record_carries_no_per_turn_cost_because_there_is_not_one(tmp_path):
    """Deriving one would mean subtracting two rupee-adjacent figures here.

    Rule 3: this file is not a source of truth for money. The session total is
    copied through and the report does the only arithmetic anybody needs.
    """
    log = TurnLog(TurnLogConfig(path=tmp_path / "t.jsonl"))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=None,
                            source="console", trigger="console")
    recorder.emit()
    record = read_lines(tmp_path / "t.jsonl")[0]
    assert "usd" not in record["cost"]
    assert set(record["session"]) == {"id", "cost_usd", "api_cumulative_ms"}


def test_the_report_survives_a_half_written_last_line(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(synthetic()) + "\n{\"v\": 1, \"turn", encoding="utf-8")
    records, problems = read_records(path)
    assert len(records) == 1
    assert problems and "not JSON" in problems[0]
    assert "SKIPPED LINES" in render(path)


def test_the_report_refuses_a_record_version_it_does_not_know(tmp_path):
    path = write_log(tmp_path / "t.jsonl", [synthetic(v=RECORD_VERSION + 1)])
    records, problems = read_records(path)
    assert records == []
    assert f"version {RECORD_VERSION + 1}" in problems[0]


def test_the_report_reads_the_older_records_and_says_which_they_are(tmp_path):
    """Version 1 predates the ``silent`` correction, and ``turns-r3.jsonl`` is one.

    Refusing it outright would make the run that produced the fix unreadable by
    the tool the fix is in; reading it silently would average two definitions of
    the file's headline number. So it is read, and the difference is printed.
    """
    path = write_log(tmp_path / "t.jsonl", [synthetic(v=1), synthetic(turn_key="tg:1:2")])
    records, problems = read_records(path)
    assert len(records) == 2 and not problems
    out = render(path)
    assert "1 of these records predate the `silent` correction" in out


def test_the_report_counts_the_defects_by_name(tmp_path):
    path = write_log(tmp_path / "t.jsonl", [
        synthetic(),
        synthetic(turn_key="tg:1:2",
                  outcome={"ok": True, "deduped": False, "silent": True, "error": None},
                  chat={**synthetic()["chat"], "sent": 0}),
        synthetic(turn_key="tg:1:3",
                  chat={**synthetic()["chat"],
                        "artifacts": [{"kind": "invoice_pdf", "bytes": 1, "caption": False,
                                       "upload_ms": 2100, "sent": True}],
                        "progress_note": {"shown": True, "steps": 2, "deleted": False}}),
        synthetic(turn_key="tg:1:4",
                  outcome={"ok": False, "error": "error_max_turns", "deduped": False,
                           "silent": False, "stop_reason": "max_turns"},
                  tools={"n": 1, "calls": [{"name": "add_bill_lines", "at": 1, "ms": 8,
                                            "ok": False, "code": "OVERSELL_REFUSED"}],
                         "refusals": ["OVERSELL_REFUSED"]}),
    ])
    out = render(path)

    assert "turns that ended silent         1" in out
    assert "files sent without a caption    1" in out
    assert "progress note left standing     1" in out
    assert "OVERSELL_REFUSED" in out
    assert "error_max_turns" in out
    assert "artifact upload" in out


def test_the_report_says_when_prompt_caching_is_dead(tmp_path):
    path = write_log(tmp_path / "t.jsonl", [
        synthetic(cost={"input": 100, "output": 20, "cache_read": 0})])
    assert "cache_read is zero" in render(path)


def test_the_visible_latency_is_the_earlier_of_the_note_and_the_reply(tmp_path):
    """The number that means "the chat looked dead for N ms".

    Neither column answers it alone: on a slow turn the progress note is what
    the owner sees first, and on a fast turn the note never fires at all.
    """
    slow = synthetic()
    slow["ms"] = {**slow["ms"], "progress": 5000, "first_send": 18000}
    fast = synthetic(turn_key="tg:1:2")
    fast["ms"] = {**fast["ms"], "progress": None, "first_send": 2200}
    report = TurnReport([slow, fast])
    assert sorted(report._first_visible()) == [2200, 5000]
    assert "handler → anything on screen" in render(write_log(tmp_path / "t.jsonl",
                                                              [slow, fast]))


def test_the_report_is_one_command_from_the_cli(tmp_path, capsys):
    from kirana.__main__ import main

    path = write_log(tmp_path / "t.jsonl", [synthetic()])
    assert main(["--turnlog-report", str(path)]) == 0
    assert "TURN LOG SCORECARD" in capsys.readouterr().out


def test_the_cli_report_says_so_when_the_file_is_missing(tmp_path, capsys):
    from kirana.__main__ import main

    assert main(["--turnlog-report", str(tmp_path / "nope.jsonl")]) == 2
    assert "no such turn log" in capsys.readouterr().err


def test_percentiles_are_nearest_rank_and_never_interpolate():
    from kirana.agent.turnreport import _percentile

    values = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert _percentile(values, 0.5) in values
    assert _percentile(values, 0.9) in values
    assert _percentile([], 0.5) is None
    assert _percentile([7], 0.9) == 7


# ---------------------------------------------------------------------------
# I1 / I2 — the headline metric read falsely, and a double tap recorded nothing
# ---------------------------------------------------------------------------


async def tap_run(tmp_path: Path, *, taps: int = 1, data: str | None = None,
                  text: bool = False):
    """An offering turn, then ``taps`` taps on its first button. Records back."""
    from test_agent_ux import FakeBot, FakeCallbackUpdate, FakeUpdate, make_bot

    from kirana.agent.config import TelegramConfig

    async def script(turn):
        turn.call("find_products", queries=["atta"])
        await turn.say("Which atta did you mean?")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(
        tmp_path, script, turnlog=TurnLogConfig(path=log_path, include_text=text))
    try:
        config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                                typing_interval_s=30.0, progress_after_s=999.0)
        bot, _ = make_bot(config=config, runtime=runtime)
        fake = FakeBot()
        context = type("C", (), {"bot": fake})()
        await bot.message(FakeUpdate(1, text="add atta"), context)
        token = data if data is not None else next(iter(bot._choices._entries))
        for index in range(taps):
            await bot.on_choice(FakeCallbackUpdate(2 + index, data=token), context)
    finally:
        await runtime.aclose()
    return read_lines(log_path), fake


async def test_a_dead_tap_that_answered_the_owner_is_not_recorded_as_silent(tmp_path):
    """I1. The one number this file exists for, and it was wrong for both cases.

    ``silent`` was ``ran and sent_ok == 0``, and the dead-tap record was emitted
    *before* the ``STALE_BUTTON`` send that follows it — and was never told about
    that send. So a tap that put a full sentence on the owner's screen was
    printed under ``turns that ended silent <- every one of these is a defect``.
    """
    records, _fake = await tap_run(tmp_path, data="not-a-token")
    dead = records[-1]

    assert dead["chat"]["tap"]["reason"] == "unknown"
    assert dead["chat"]["sent"] == 1, "the STALE_BUTTON send is not in the record"
    assert dead["chat"]["bubbles"] == 1
    assert dead["outcome"]["silent"] is False
    assert "turns that ended silent         0" in render(tmp_path / "turns.jsonl")


async def test_a_second_tap_answered_by_a_toast_is_not_silent_either(tmp_path):
    """The other half. Telegram's own toast is not a message, and it is not nothing."""
    records, _ = await tap_run(tmp_path, taps=2)
    second = records[-1]

    assert second["chat"]["tap"]["reason"] == "already_used"
    assert second["chat"]["sent"] == 0, "a second bubble would be litter"
    assert second["chat"]["toasts"] == ["already_tapped"]
    assert second["outcome"]["silent"] is False


async def test_a_second_tap_says_which_button_was_tapped(tmp_path):
    """I2. ``claim`` returned no entry on ``already_used``, so the record was blank.

    ``{"from_turn": null, "index": null}`` cannot be joined back to the turn that
    offered the keyboard, which is exactly the reconciliation a double tap is
    worth counting for.
    """
    records, _ = await tap_run(tmp_path, taps=2)
    offered, first, second = records

    assert second["chat"]["tap"]["from_turn"] == offered["turn_key"]
    assert second["chat"]["tap"]["index"] == 0
    assert second["chat"]["tap"]["index"] == first["chat"]["tap"]["index"]
    assert isinstance(second["chat"]["tap"]["label_chars"], int)


async def test_a_successful_tap_records_its_toast_too(tmp_path):
    """``query.answer`` shows the chosen sentence as a toast before the turn runs."""
    records, _ = await tap_run(tmp_path)
    assert records[-1]["chat"]["toasts"] == ["choice"]


# ---------------------------------------------------------------------------
# the three fields the critic computed by hand
# ---------------------------------------------------------------------------


async def test_the_note_reports_how_long_it_was_on_screen(tmp_path):
    """``first_send − progress``, done once here instead of by hand per turn."""
    from test_agent_ux import FakeBot, FakeUpdate, make_bot

    from kirana.agent.config import TelegramConfig

    async def script(turn):
        await asyncio.sleep(0.4)
        await turn.say("Done.")

    log_path = tmp_path / "turns.jsonl"
    runtime, _ = build_runtime(tmp_path, script, turnlog=TurnLogConfig(path=log_path))
    try:
        config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                                typing_interval_s=30.0, progress_after_s=0.0)
        bot, _ = make_bot(config=config, runtime=runtime)
        await bot.message(FakeUpdate(1, text="hello"),
                          type("C", (), {"bot": FakeBot()})())
    finally:
        await runtime.aclose()

    note = read_lines(log_path)[0]["chat"]["progress_note"]
    assert note["shown"] is True
    assert isinstance(note["visible_ms"], int) and note["visible_ms"] >= 200


async def test_a_turn_counts_the_bubbles_it_left_on_screen(tmp_path):
    """Prose sends plus files. Nothing in the record stated this."""
    from test_agent_ux import invoice_envelope

    log_path = tmp_path / "turns.jsonl"
    log = TurnLog(TurnLogConfig(path=log_path))
    recorder = log.recorder(turn_key="t", chat_id="1", owner_id="7", update_id=1,
                            source="telegram", trigger="message")
    recorder.note_claim("new", fresh=True, replay=False)
    recorder.note_sent(ok=True, message_id=11)
    recorder.note_artifact(kind="invoice_pdf", size=1, caption=True, upload_ms=5, ok=True)
    recorder.note_artifact(kind="deck", size=1, caption=True, upload_ms=5, ok=False)
    recorder.emit()
    assert invoice_envelope  # the import is the fixture's, not this assertion's

    record = read_lines(log_path)[0]
    assert record["chat"]["sent"] == 1
    assert record["chat"]["bubbles"] == 2, "one sentence and one file that landed"
    assert "bubbles left on screen" in render(log_path)


async def test_the_record_says_which_message_the_keyboard_landed_on(tmp_path):
    """Without it, the split-reply risk cannot be checked from the file.

    ``_offer_choices`` attaches the keyboard to ``sink.last_message_id`` — the
    *last* chunk of the reply — while the question that the buttons answer is in
    the first. The longest reply of the third run was 2,809 characters against a
    3,900 limit, so it has never happened; ``on_chunk`` is what would say so.
    """
    records, _ = await tap_run(tmp_path)
    choices = records[0]["chat"]["choices"]

    assert choices["attached"] is True
    assert isinstance(choices["message_id"], int)
    assert choices["on_chunk"] == 1, "the keyboard is on the only chunk of the reply"
