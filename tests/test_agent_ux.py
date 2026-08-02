"""The transport- and loop-side UX work from the live Telegram run of 2026-08-02.

Seven changes came out of that run (`session-logs/UX_FINDINGS_2026-08-02.md`).
Every one of them touches how the shop's chat *looks*, and none of them is
allowed to touch what the shop's chat *decides*. That tension is what these
tests are actually about, so each group states the invariant it is protecting:

* **P1** text is held until the turn ends — on the clock, never on the content.
* **P2** the reply-quote appears only when it disambiguates something.
* **P3** a document arrives with a caption made of strings the tool layer
  already formatted, and of nothing else.
* **P4** the progress note names the current step and is edited, not re-posted —
  and the typing indicator, which was the best thing about the live run, is
  unchanged.
* **P5** two commands are published to BotFather, both transport-level.
* **P6** an inline button is a sentence the owner could have typed, arriving as
  its own Telegram update — which is what keeps the confirmation handshake's
  "redeemed in a later turn than it was issued" rule true for a tap.
* **P7** the pinned draft is built and switched off.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from agent_fixtures import runtime_factory
from telegram.error import TelegramError

from kirana.agent.artifacts import CAPTION_SEPARATOR, artifact_records, caption
from kirana.agent.choices import (
    MAX_CHOICES,
    MAX_LABEL_CHARS,
    draft_summary,
    owner_choices,
)
from kirana.agent.config import AgentConfig, TelegramConfig
from kirana.agent.conversation import SdkConversation

__all__ = ["runtime_factory"]


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class Sent:
    """What a fake ``send_message`` hands back: something with a message id."""

    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class FakeBot:
    """Every Telegram call the transport makes, recorded rather than performed."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.actions: list[str] = []
        self.edits: list[dict[str, Any]] = []
        self.markups: list[dict[str, Any]] = []
        self.pins: list[dict[str, Any]] = []
        self.unpins: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.commands: list[Any] = []
        self.sent_ids: list[int] = []
        self._next_id = 1000

    def _mint(self) -> Sent:
        self._next_id += 1
        return Sent(self._next_id)

    async def send_message(self, chat_id: int, text: str | None = None, **kw: Any) -> Sent:
        self.messages.append({"chat_id": chat_id, "text": text or kw.get("text"), **kw})
        sent = self._mint()
        self.sent_ids.append(sent.message_id)
        return sent

    async def send_chat_action(self, chat_id: int, action: str) -> bool:
        self.actions.append(str(action))
        return True

    async def send_document(self, **kw: Any) -> Sent:
        self.documents.append(kw)
        return self._mint()

    async def edit_message_text(self, **kw: Any) -> Sent:
        self.edits.append(kw)
        return self._mint()

    async def edit_message_reply_markup(self, **kw: Any) -> Sent:
        self.markups.append(kw)
        return self._mint()

    async def pin_chat_message(self, **kw: Any) -> bool:
        self.pins.append(kw)
        return True

    async def unpin_chat_message(self, **kw: Any) -> bool:
        self.unpins.append(kw)
        return True

    async def delete_message(self, **kw: Any) -> bool:
        self.deletes.append(kw)
        return True

    async def set_my_commands(self, commands: Any) -> bool:
        self.commands = list(commands)
        return True

    @property
    def texts(self) -> list[str]:
        return [m["text"] for m in self.messages]


class FakeMessage:
    def __init__(self, text: str, message_id: int, *,
                 reject_parse_mode: bool = False,
                 date: datetime | None = None,
                 reply_to_message: Any = None) -> None:
        self.text = text
        self.caption = None
        self.message_id = message_id
        #: The message this one was attached to on the owner's phone. Telegram
        #: puts the whole quoted ``Message`` here; the transport reads its text
        #: and nothing else about it.
        self.reply_to_message = reply_to_message
        #: Telegram's own timestamp on the message. Real ones always carry one;
        #: the turn log reads it to separate poll latency from bot latency.
        self.date = date or datetime.now(UTC)
        self.replies: list[str] = []
        self.reply_kwargs: list[dict[str, Any]] = []
        #: Simulates Telegram refusing a formatted send — the only way the
        #: `/new` notice can fail differently from a plain one.
        self._reject_parse_mode = reject_parse_mode

    async def reply_text(self, text: str, **kw: Any) -> None:
        if self._reject_parse_mode and kw.get("parse_mode"):
            from telegram.error import BadRequest

            raise BadRequest("can't parse entities")
        self.replies.append(text)
        self.reply_kwargs.append(kw)


class FakeUpdate:
    def __init__(self, update_id: int, chat_id: int = 5, user_id: int = 7,
                 text: str = "hello", message_id: int | None = None,
                 reject_parse_mode: bool = False,
                 quoting: str | None = None) -> None:
        self.update_id = update_id
        self.effective_user = type("U", (), {"id": user_id, "username": "owner"})()
        self.effective_chat = type("C", (), {"id": chat_id})()
        self.effective_message = FakeMessage(
            text, message_id or update_id,
            reject_parse_mode=reject_parse_mode,
            reply_to_message=(FakeMessage(quoting, 0) if quoting is not None else None))
        self.callback_query = None


class FakeCallbackQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answers: list[str | None] = []
        self.markup_cleared = 0

    async def answer(self, text: str | None = None, **_: Any) -> None:
        self.answers.append(text)

    async def edit_message_reply_markup(self, **_: Any) -> None:
        self.markup_cleared += 1


class FakeCallbackUpdate:
    def __init__(self, update_id: int, data: str, chat_id: int = 5,
                 user_id: int = 7) -> None:
        self.update_id = update_id
        self.effective_user = type("U", (), {"id": user_id, "username": "owner"})()
        self.effective_chat = type("C", (), {"id": chat_id})()
        self.effective_message = FakeMessage("(the bot's own reply)", 1)
        self.callback_query = FakeCallbackQuery(data)


class FakeContext:
    def __init__(self, bot: FakeBot) -> None:
        self.bot = bot


class RecordingRuntime:
    """Stands in for ``AgentRuntime``. Records the turn, replies through the sink."""

    def __init__(self, reply: str = "Done.", *, turnlog: Any = None,
                 **result_fields: Any) -> None:
        from kirana.agent.turnlog import TurnLog

        self.calls: list[dict[str, Any]] = []
        self.prewarmed: list[tuple[str, str]] = []
        self.reply = reply
        self.result_fields = result_fields
        #: A disabled log by default, so every existing transport test runs the
        #: no-op recorder path — which is the path production takes unless
        #: KIRANA_TURNLOG is set, and therefore the one that must not break.
        self.turnlog = turnlog if turnlog is not None else TurnLog()

    def recorder(self, **identity: Any):
        return self.turnlog.recorder(**identity)

    async def run_turn(self, **kwargs: Any):
        from kirana.agent.runtime import TurnResult

        self.calls.append(kwargs)
        sink = kwargs["sink"]
        recorder = kwargs.get("recorder")
        if self.reply:
            await sink.on_text(self.reply)
        result = TurnResult(chat_id=str(kwargs["chat_id"]),
                            owner_id=str(kwargs["owner_id"]),
                            turn_key=kwargs["turn_key"],
                            # As the real runtime sets it: true when the *model*
                            # wrote prose, which here is when this double did.
                            model_spoke=bool(self.reply))
        for key, value in self.result_fields.items():
            setattr(result, key, value)
        if recorder is not None:
            # Mirrors the real runtime's `finally`. Without it a record from a
            # transport test would have no claim and no outcome, and the report
            # would count the turn as never having run.
            recorder.note_claim("new", fresh=not result.deduped, replay=result.replay)
            recorder.note_result(result)
        return result

    async def reset_chat(self, chat_id: Any) -> bool:  # pragma: no cover
        return True

    async def prewarm(self, chat_id: Any, owner_id: Any) -> bool:
        self.prewarmed.append((str(chat_id), str(owner_id)))
        return True

    @property
    def turn_keys(self) -> list[str]:
        return [call["turn_key"] for call in self.calls]


def make_bot(config: TelegramConfig | None = None, runtime: Any = None):
    from kirana.telegram.bot import KiranaBot

    runtime = runtime or RecordingRuntime()
    config = config or TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                                      typing_interval_s=30.0, progress_after_s=999.0)
    return KiranaBot(runtime, config), runtime


# ===========================================================================
# P1 — assistant text is held, and released on the clock
# ===========================================================================


class FakeSdkClient:
    """A scripted ``ClaudeSDKClient``: yields a fixed message list, with a delay."""

    def __init__(self, messages: list[Any], gap_s: float = 0.0) -> None:
        self._messages = messages
        self._gap_s = gap_s
        self.queries: list[str] = []

    async def query(self, text: str) -> None:
        self.queries.append(text)

    async def receive_response(self):
        for message in self._messages:
            if self._gap_s:
                await asyncio.sleep(self._gap_s)
            yield message

    async def disconnect(self) -> None:
        return None


class CollectingSink:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.tools: list[str] = []

    async def on_text(self, text: str) -> None:
        self.texts.append(text)

    async def on_tool(self, tool_name: str) -> None:
        self.tools.append(tool_name)


def sdk_messages(tool_result: Any = None):
    """The message stream of a turn that thinks out loud, then calls a tool."""
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    body = json.dumps(tool_result if tool_result is not None else {"ok": True, "data": {}})
    return [
        AssistantMessage(
            content=[
                TextBlock("Owner said Aashirvaad atta 5kg — that's AASH-ATTA-5KG, "
                          "matches the default too. Building bill now."),
                ToolUseBlock(id="t1", name="mcp__kirana__find_products", input={}),
            ],
            model="test",
        ),
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content=body)]),
        AssistantMessage(content=[TextBlock("Bill ready: ₹493.00.")], model="test"),
        ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                      num_turns=2, session_id="s1", total_cost_usd=0.0),
    ]


def conversation(narrate_after_s: float, client: FakeSdkClient) -> SdkConversation:
    conv = SdkConversation(lambda _resume: None, narrate_after_s=narrate_after_s)
    conv._client = client
    return conv


async def test_scratchpad_before_a_tool_call_is_held_until_the_turn_ends():
    """F1, the worst finding of the live run, reproduced and then fixed.

    Verbatim on the owner's phone, mid-bill:

        "Owner explicitly said "Aashirvaad atta 5kg" — that's AASH-ATTA-5KG,
         ₹285.00, matches default too. Building bill now."

    …then 6.4 s of silence, then the bill. On a turn that finishes inside the
    threshold the owner now gets one message, at the end, containing both
    thoughts. The transport still never reads either of them.
    """
    sink = CollectingSink()
    conv = conversation(8.0, FakeSdkClient(sdk_messages()))
    outcome = await conv.send("bill 1 atta", sink)

    assert len(sink.texts) == 1, sink.texts
    assert sink.texts[0].startswith("Owner said Aashirvaad")
    assert "Bill ready: ₹493.00." in sink.texts[0]
    # The tool call itself is still announced the instant it happens — that is
    # what drives the typing indicator and the progress note.
    assert sink.tools == ["mcp__kirana__find_products"]
    assert outcome.texts == sink.texts


async def test_a_slow_turn_still_speaks_before_its_tool_call():
    """The release is on the clock, so a turn that is already dragging narrates."""
    sink = CollectingSink()
    conv = conversation(0.05, FakeSdkClient(sdk_messages(), gap_s=0.08))
    await conv.send("bill 1 atta", sink)

    assert len(sink.texts) == 2, sink.texts
    assert sink.texts[0].startswith("Owner said Aashirvaad")
    assert sink.texts[1] == "Bill ready: ₹493.00."


async def test_zero_restores_the_old_behaviour_and_a_negative_value_never_narrates():
    """The knob is a threshold, and both of its ends mean something."""
    always = CollectingSink()
    await conversation(0.0, FakeSdkClient(sdk_messages())).send("x", always)
    assert len(always.texts) == 2

    never = CollectingSink()
    await conversation(-1.0, FakeSdkClient(sdk_messages(), gap_s=0.05)).send("x", never)
    assert len(never.texts) == 1


def test_the_mid_turn_release_is_off_by_default_and_still_configurable(monkeypatch):
    """Round 2 retired the escape hatch; the mechanism stays behind the knob.

    It fired on 13 of 41 turns — p90 had risen to 12.4 s — and what it released
    was exactly what P1 exists to suppress: *"cost/margin ke liye
    **find_products** se pull karta hoon"*. The risk it insured against did not
    occur once: the typing indicator was continuously visible on every turn
    including a 20.8 s one, and the progress note names the step in the shop's
    own language and is now taken down at the end of the turn. Two mechanisms
    already cover "the owner thinks it died", and neither can leak a tool name.
    """
    assert AgentConfig().narrate_after_s < 0
    assert AgentConfig.from_env().narrate_after_s < 0
    monkeypatch.setenv("KIRANA_NARRATE_AFTER_S", "3")
    assert AgentConfig.from_env().narrate_after_s == 3.0


def test_the_release_decision_reads_no_message_content():
    """The automatic-fail check, applied to the one function that could break it."""
    source = inspect.getsource(SdkConversation.send)
    marker = "def slow_enough_to_narrate"
    body = source[source.index(marker):source.index("await client.query")]
    for banned in ("block.text", "pending", "text", "lower()"):
        assert banned not in body.split('"""')[0] + body.split('"""')[-1], banned


# ===========================================================================
# P2 — the reply-quote, only when it disambiguates
# ===========================================================================


async def test_the_newest_message_is_answered_without_a_quote():
    """One message, one reply, directly underneath it. Quoting it says nothing."""
    bot, _runtime = make_bot()
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="how much sugar left"), FakeContext(fake))

    assert fake.messages[0]["reply_to_message_id"] is None


async def test_an_overtaken_message_is_answered_with_a_quote():
    """Two in flight is the case the quote exists for, and the live run hit it.

    The decision is taken when the reply is *sent*, not when the turn starts, so
    a message that was the newest when it arrived and is not by the time it is
    answered still gets quoted.
    """
    from kirana.telegram.bot import KiranaBot

    fake = FakeBot()
    released = asyncio.Event()

    class SlowRuntime(RecordingRuntime):
        async def run_turn(self, **kwargs):
            await released.wait()
            return await super().run_turn(**kwargs)

    runtime = SlowRuntime(reply="2 kg sugar left.")
    config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                            typing_interval_s=30.0, progress_after_s=999.0)
    bot = KiranaBot(runtime, config)

    first = asyncio.create_task(
        bot.message(FakeUpdate(1, text="sugar?", message_id=11), FakeContext(fake)))
    await asyncio.sleep(0.05)
    # The owner types again before the first answer lands.
    bot.traffic(5).note_inbound(12)
    released.set()
    await first

    assert fake.messages[0]["reply_to_message_id"] == 11


async def test_only_the_first_chunk_of_a_long_reply_quotes():
    class OvertakenRuntime(RecordingRuntime):
        async def run_turn(self, **kwargs):
            # A newer message arrives while this turn is still running, so the
            # reply does need the quote — but only once.
            bot.traffic(5).note_inbound(12)
            return await super().run_turn(**kwargs)

    bot, _ = make_bot(runtime=OvertakenRuntime(reply="x" * 9000))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="gst breakup", message_id=11), FakeContext(fake))

    quoted = [m["reply_to_message_id"] for m in fake.messages]
    assert quoted[0] == 11
    assert set(quoted[1:]) == {None}
    assert len(quoted) > 1


def test_the_quote_decision_uses_ids_only():
    from kirana.telegram.bot import _ChatTraffic

    traffic = _ChatTraffic()
    traffic.note_inbound(11)
    assert not traffic.should_quote(11)
    traffic.note_inbound(12)
    assert traffic.should_quote(11)
    assert not traffic.should_quote(12)
    assert not traffic.should_quote(None)


# ===========================================================================
# P3 — document captions, built only from strings the tool layer formatted
# ===========================================================================


def invoice_envelope(customer: str | None = None) -> dict[str, Any]:
    """The real shape of ``create_invoice_pdf``'s success — ``documents.py:509``.

    ``customer`` defaults to ``None``, which is what the tool returns for a
    walk-in sale: a plain string or nothing, never ``"Cash Customer"``.
    """
    return {
        "ok": True, "tool": "create_invoice_pdf",
        "data": {
            "artifact_id": 4, "kind": "invoice_pdf",
            "path": "/data/artifacts/INV-2026-27-00001.pdf",
            "bytes": 47006, "sha256": "abc",
            "invoice_no": "INV/2026-27/00001",
            "payable": {"paise": 49300, "display": "₹493.00"},
            "customer": customer,
        },
    }


def deck_envelope() -> dict[str, Any]:
    """The real shape of ``create_analysis_deck``'s success — documents.py:620."""
    return {
        "ok": True, "tool": "create_analysis_deck",
        "data": {
            "artifact_id": 5, "kind": "analysis_pptx",
            "path": "/data/artifacts/analysis-2026-07-27_to_2026-08-02.pptx",
            "bytes": 312000, "sha256": "def",
            "period": {"from": "2026-07-27", "to": "2026-08-02", "days": 7,
                       "label": "2026-07-27 to 2026-08-02"},
            "headline": {"total_sales_paise": 412000,
                         "total_sales_display": "₹4,120.00",
                         "bill_count": 9},
            "insights": ["Maggi is the top seller."],
        },
    }


def test_the_caption_material_is_lifted_from_beside_the_artifact_record():
    record = artifact_records(invoice_envelope())[0]
    assert record["invoice_no"] == "INV/2026-27/00001"
    assert record["payable_display"] == "₹493.00"
    assert caption(record) == "INV/2026-27/00001 · ₹493.00"

    deck = artifact_records(deck_envelope())[0]
    assert deck["period_label"] == "2026-07-27 to 2026-08-02"
    assert deck["total_sales_display"] == "₹4,120.00"
    assert caption(deck) == "2026-07-27 to 2026-08-02 · ₹4,120.00"


@pytest.mark.parametrize("envelope", [invoice_envelope(), invoice_envelope("Ramesh Kumar"),
                                      deck_envelope()])
def test_every_character_of_a_caption_came_out_of_the_envelope(envelope):
    """The hard rule of P3, as an assertion rather than as a promise.

    Money reaches a caption only because ``money()`` in the tool layer produced
    those exact characters. Nothing in the transport formats, rounds or adds up
    a figure, so every caption part must appear verbatim in the envelope it was
    built from.
    """
    record = artifact_records(envelope)[0]
    text = caption(record)
    assert text
    raw = json.dumps(envelope, ensure_ascii=False)
    for part in text.split(CAPTION_SEPARATOR):
        assert f'"{part}"' in raw, part


def test_the_invoice_caption_names_who_it_was_made_out_to():
    """D125 said this was not shipped because the envelope did not carry it.

    It does, on all three of `create_invoice_pdf`'s success paths, and
    `_customer_label`'s docstring says it is a plain `str` *specifically* so a
    caption can lift it. The key existed and nothing read it.
    """
    record = artifact_records(invoice_envelope("Ramesh Kumar"))[0]
    assert record["customer"] == "Ramesh Kumar"
    assert caption(record) == "INV/2026-27/00001 · Ramesh Kumar · ₹493.00"


def test_a_walk_in_sale_drops_the_segment_rather_than_printing_a_placeholder():
    """`None` is the honest answer for a cash sale, and it reads as absence."""
    record = artifact_records(invoice_envelope())[0]
    assert record["customer"] is None
    text = caption(record)
    assert text == "INV/2026-27/00001 · ₹493.00"
    assert CAPTION_SEPARATOR * 2 not in text
    assert "None" not in text


def test_a_customer_that_is_not_already_a_string_never_reaches_a_caption():
    """The string-only rule is the whole guard, and it applies to this key too."""
    nested = invoice_envelope()
    nested["data"]["customer"] = {"name": "Ramesh Kumar", "phone": "9000000001"}
    record = artifact_records(nested)[0]
    assert record["customer"] is None
    assert caption(record) == "INV/2026-27/00001 · ₹493.00"


def test_a_caption_never_carries_a_paise_integer():
    """``payable`` also carries ``paise``; a caption that read it would be us
    choosing how to render money, which is the tool layer's job."""
    record = artifact_records(invoice_envelope())[0]
    assert "49300" not in (caption(record) or "")
    assert all(not isinstance(record[key], int)
               for key in ("invoice_no", "customer", "payable_display",
                           "period_label", "total_sales_display"))


def test_an_artifact_with_nothing_to_say_has_no_caption():
    bare = {"ok": True, "data": {"kind": "csv", "path": "/tmp/x.csv"}}
    assert caption(artifact_records(bare)[0]) is None


async def test_two_documents_in_one_turn_keep_their_own_captions(tmp_path):
    """Positional pairing would put the deck's total under the invoice."""
    from kirana.agent.runtime import TurnResult

    pdf = tmp_path / "INV-2026-27-00001.pdf"
    pptx = tmp_path / "analysis-2026-07-27_to_2026-08-02.pptx"
    pdf.write_bytes(b"%PDF-1.4 x")
    pptx.write_bytes(b"PK deck")

    records = artifact_records([invoice_envelope(), deck_envelope()])
    for record in records:
        record["path"] = str(pdf if record["kind"] == "invoice_pdf" else pptx)

    bot, _ = make_bot()
    fake = FakeBot()
    result = TurnResult(chat_id="5", owner_id="7", turn_key="tg:5:1", artifacts=records)
    await bot._send_artifacts(fake, 5, result)

    captions = {doc["filename"]: doc["caption"] for doc in fake.documents}
    assert captions[pdf.name] == "INV/2026-27/00001 · ₹493.00"
    assert captions[pptx.name] == "2026-07-27 to 2026-08-02 · ₹4,120.00"
    # F7/D229: one upload action per file, so the second one re-arms it.
    assert fake.actions.count("upload_document") == 2


async def test_the_chat_does_not_go_dead_while_a_file_uploads(tmp_path):
    """F7, the half of it that is a bug rather than a judgement call.

    Measured live: the reply saying *"Invoice … PDF attached, ₹465.00."* landed
    **3.7 s before** the file. `_Activity` has already exited by then — typing
    stops when `run_turn` returns — so for those seconds the chat looks
    finished while an upload is in flight. Telegram's own affordance for this
    renders *"sending a file…"* where "typing…" was.

    What this does **not** assert is the ordering. Whether the file should lead
    and the prose follow, or the prose become the caption, is left for the UX
    critic to watch rather than guessed at here — see `_send_artifacts`.
    """
    from kirana.agent.runtime import TurnResult

    pdf = tmp_path / "INV-2026-27-00001.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    records = artifact_records([invoice_envelope()])
    records[0]["path"] = str(pdf)

    bot, _ = make_bot()
    fake = FakeBot()
    await bot._send_artifacts(fake, 5, TurnResult(
        chat_id="5", owner_id="7", turn_key="tg:5:1", artifacts=records))

    assert fake.actions == ["upload_document"]
    assert len(fake.documents) == 1


async def test_a_caption_survives_the_whole_turn_and_not_only_the_scraper():
    """C1. The scraper was right and the turn threw its work away.

    Every caption test above calls ``artifact_records`` **once**. Production
    called it twice — once per tool result as the stream arrived, and once more
    over the accumulated records to deduplicate them — and the second pass
    re-ran ``_lift`` against the already-flat record, where ``("payable",
    "display")`` resolves to ``None``. The deck lost its caption entirely and
    the invoice kept only its serial. Nothing in the suite could see it, because
    nothing in the suite ran the second pass.

    So this test goes through ``SdkConversation.send`` itself, which is the only
    place both passes happen.
    """
    sink = CollectingSink()
    conv = conversation(8.0, FakeSdkClient(sdk_messages(invoice_envelope())))
    outcome = await conv.send("send me that bill as a pdf", sink)

    assert len(outcome.artifacts) == 1
    assert caption(outcome.artifacts[0]) == "INV/2026-27/00001 · ₹493.00"


async def test_the_deck_reaches_the_transport_with_its_period_and_total():
    """The same defect on the artifact the recording is most likely to show.

    A deck's caption material is *only* nested — ``period.label`` and
    ``headline.total_sales_display`` — so the second pass left it with no
    caption at all rather than a partial one.
    """
    sink = CollectingSink()
    conv = conversation(8.0, FakeSdkClient(sdk_messages(deck_envelope())))
    outcome = await conv.send("build me the analysis deck", sink)

    assert caption(outcome.artifacts[0]) == "2026-07-27 to 2026-08-02 · ₹4,120.00"


async def test_deduplicating_a_turns_artifacts_still_drops_a_repeated_file():
    """The dedupe the second pass was there for, kept — without the second walk.

    A turn that renders an invoice and then lists artifacts sees the same path
    twice and must attach the file once.
    """
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    listing = {"ok": True, "tool": "list_artifacts",
               "data": {"artifacts": [invoice_envelope()["data"]]}}
    messages = [
        AssistantMessage(content=[ToolUseBlock(id="t1", name="mcp__kirana__create_invoice_pdf",
                                               input={})], model="test"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t1",
                                             content=json.dumps(invoice_envelope()))]),
        AssistantMessage(content=[ToolUseBlock(id="t2", name="mcp__kirana__list_artifacts",
                                               input={})], model="test"),
        UserMessage(content=[ToolResultBlock(tool_use_id="t2", content=json.dumps(listing))]),
        AssistantMessage(content=[TextBlock("Invoice attached.")], model="test"),
        ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                      num_turns=3, session_id="s1", total_cost_usd=0.0),
    ]
    outcome = await conversation(8.0, FakeSdkClient(messages)).send("pdf it",
                                                                   CollectingSink())

    assert [record["path"] for record in outcome.artifacts] == [
        "/data/artifacts/INV-2026-27-00001.pdf"]
    assert caption(outcome.artifacts[0]) == "INV/2026-27/00001 · ₹493.00"


async def test_the_scripted_fixture_collects_artifacts_the_way_production_does():
    """The reason 848 tests could not see C1, as an assertion.

    ``tests/agent_fixtures.py`` stood in for ``SdkConversation`` everywhere and
    scraped the turn's results in **one** call where production made two. A
    fixture that is easier on the code than production is not a stand-in; it is
    a second implementation that agrees with nothing. This pins the two together
    on the same envelopes, so a future divergence fails here rather than in the
    shop's chat.
    """
    from agent_fixtures import Recorder, ScriptedConversation

    envelopes = [invoice_envelope(), deck_envelope()]

    async def script(turn) -> None:
        turn.results.extend(envelopes)
        await turn.say("Both attached.")

    scripted = await ScriptedConversation(None, script, Recorder()).send(
        "bill and deck", CollectingSink())

    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        TextBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    messages: list[Any] = []
    for index, envelope in enumerate(envelopes):
        messages.append(AssistantMessage(
            content=[ToolUseBlock(id=f"t{index}", name="mcp__kirana__x", input={})],
            model="test"))
        messages.append(UserMessage(content=[
            ToolResultBlock(tool_use_id=f"t{index}", content=json.dumps(envelope))]))
    messages.append(AssistantMessage(content=[TextBlock("Both attached.")], model="test"))
    messages.append(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                  is_error=False, num_turns=3, session_id="s1",
                                  total_cost_usd=0.0))
    produced = await conversation(8.0, FakeSdkClient(messages)).send("bill and deck",
                                                                    CollectingSink())

    assert scripted.artifacts == produced.artifacts
    assert [caption(record) for record in produced.artifacts] == [
        "INV/2026-27/00001 · ₹493.00", "2026-07-27 to 2026-08-02 · ₹4,120.00"]


async def test_a_document_is_sent_with_a_caption_through_the_handler(tmp_path):

    pdf = tmp_path / "INV-2026-27-00001.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    record = artifact_records(invoice_envelope())[0]
    record["path"] = str(pdf)

    bot, _ = make_bot(runtime=RecordingRuntime(reply="Invoice attached.",
                                               artifacts=[record]))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="pdf it"), FakeContext(fake))

    assert len(fake.documents) == 1
    assert fake.documents[0]["caption"] == "INV/2026-27/00001 · ₹493.00"
    assert fake.documents[0]["filename"] == pdf.name


# ===========================================================================
# P4 — the progress note
# ===========================================================================


def activity(bot: FakeBot, *, typing: float = 30.0, after: float = 0.0):
    from kirana.telegram.bot import _Activity

    return _Activity(bot, 5, TelegramConfig(token="x", typing_interval_s=typing,
                                            progress_after_s=after))


async def test_the_progress_note_names_the_step_and_is_edited_in_place():
    """Three steps, one bubble. Re-posting was three "still working" messages."""
    from kirana.telegram.bot import GENERIC_STEP

    fake = FakeBot()
    async with activity(fake) as act:
        await asyncio.sleep(0.1)
        act.note_tool("mcp__kirana__open_bill")
        await asyncio.sleep(0.7)
        act.note_tool("mcp__kirana__finalize_bill")
        await asyncio.sleep(0.7)

    assert fake.texts == [GENERIC_STEP]
    assert [edit["text"] for edit in fake.edits] == ["Starting a bill…", "Cutting the bill…"]
    note_id = fake.edits[0]["message_id"]
    assert {edit["message_id"] for edit in fake.edits} == {note_id}
    # …and taken down when the turn ends. See the next test.
    assert [d["message_id"] for d in fake.deletes] == [note_id]


async def test_the_note_stays_silent_on_a_fast_turn():
    fake = FakeBot()
    async with activity(fake, after=60.0) as act:
        act.note_tool("mcp__kirana__find_products")
        await asyncio.sleep(0.3)
    assert fake.messages == []
    assert fake.edits == []
    assert fake.deletes == []


async def test_the_progress_note_does_not_outlive_the_turn_it_describes():
    """P9. The most visible regression of the second live run.

    `__aexit__` cancelled the ticker and nothing deleted the note, so on about
    half of all turns *"Booking the stock in…"* or *"Cutting the bill…"* stayed
    above the answer forever; the double-send probe produced four bot bubbles
    for one question, two of them corpses. A progress note is a statement about
    *now* — the moment it stops being true it is litter.
    """
    fake = FakeBot()
    async with activity(fake) as act:
        act.note_tool("mcp__kirana__receive_stock")
        await asyncio.sleep(0.2)
    posted = {m["chat_id"]: None for m in fake.messages}
    assert posted, "the note was posted"
    assert [d["message_id"] for d in fake.deletes] == [fake.sent_ids[0]]


async def test_a_progress_note_telegram_will_not_delete_does_not_fail_the_turn():
    class Stubborn(FakeBot):
        async def delete_message(self, **kw: Any) -> bool:
            raise TelegramError("Bad Request: message can't be deleted")

    fake = Stubborn()
    async with activity(fake) as act:
        act.note_tool("mcp__kirana__close_day")
        await asyncio.sleep(0.2)
    assert fake.texts == ["Closing the day…"]


async def test_the_typing_indicator_is_unchanged():
    """The single best thing about the live run. It must not regress."""
    fake = FakeBot()
    async with activity(fake, typing=0.2, after=999.0):
        await asyncio.sleep(1.1)
    assert len(fake.actions) >= 4
    assert set(fake.actions) == {"typing"}


def test_the_step_map_decides_nothing():
    """A tool with no phrase behaves identically and says the generic thing."""
    from kirana.telegram.bot import GENERIC_STEP, STEP_PHRASES, _step_phrase

    assert _step_phrase("mcp__kirana__finalize_bill") == "Cutting the bill…"
    assert _step_phrase("mcp__kirana__a_tool_invented_next_week") == GENERIC_STEP
    assert _step_phrase("") == GENERIC_STEP
    # Presentation only: no phrase names a tool, and none of them is a question.
    for name, phrase in STEP_PHRASES.items():
        assert name not in phrase
        assert "?" not in phrase


def test_every_registered_tool_has_a_phrase_or_falls_back_cleanly():
    from kirana.telegram.bot import GENERIC_STEP, _step_phrase
    from kirana.tools.registry import allowed_tools

    for name in allowed_tools():
        phrase = _step_phrase(name)
        assert phrase and (phrase == GENERIC_STEP or phrase.endswith("…"))


# The threshold moved again after the third live run; it is asserted, with its
# derivation, in `test_the_progress_threshold_is_derived_from_the_third_run_not_
# the_second` at the end of this file.


# ===========================================================================
# P5 — the command menu
# ===========================================================================

#: Anything a shopkeeper does with the shop. A slash command for one of these
#: would be Telegram's autocomplete drawing an intent router.
DOMAIN_COMMANDS = ("bill", "stock", "khata", "sales", "gst", "invoice", "pdf",
                   "deck", "report", "product", "customer", "price", "close")


async def test_only_new_and_help_are_published_to_botfather():
    from kirana.telegram.bot import BOT_COMMANDS, register_commands

    fake = FakeBot()
    app = type("A", (), {"bot": fake})()
    await register_commands(app)

    assert [c.command for c in fake.commands] == ["new", "help"]
    assert [name for name, _ in BOT_COMMANDS] == ["new", "help"]
    assert all(c.description for c in fake.commands)


def test_no_domain_command_is_registered():
    """The automatic-fail check, on the command menu."""
    from kirana.telegram.bot import BOT_COMMANDS

    names = {name for name, _ in BOT_COMMANDS}
    assert not names & set(DOMAIN_COMMANDS)
    assert len(BOT_COMMANDS) == 2


def test_the_command_menu_is_wired_from_build_application():
    from kirana.telegram import bot as bot_module

    source = inspect.getsource(bot_module.build_application)
    assert ".post_init(register_commands)" in source


# ===========================================================================
# P6 — inline choice buttons
# ===========================================================================


def ambiguous_envelope() -> dict[str, Any]:
    """``find_products(["atta"])`` — the brief's own worked example of ambiguity."""
    return {
        "ok": True, "tool": "find_products",
        "data": {"results": [{
            "query": "atta", "searched_for": "atta", "match_kind": "alias",
            "resolution": "ambiguous",
            "candidates": [
                {"sku_code": "AASH-ATTA-5KG", "name": "Aashirvaad Atta 5kg",
                 "mrp": {"paise": 28500, "display": "₹285.00"}},
                {"sku_code": "LOOSE-ATTA", "name": "Chakki Atta (loose)",
                 "mrp": {"paise": 4200, "display": "₹42.00"}},
            ],
            "_note": "More than one SKU matches. Ask the owner which one — do not pick.",
        }]},
    }


def ambiguous_customer_refusal() -> dict[str, Any]:
    return {
        "ok": False, "tool": "record_khata_payment",
        "refusal": {
            "code": "AMBIGUOUS_CUSTOMER", "message": "2 khata pages match 'ramesh'.",
            "details": {"candidates": [
                {"name": "Ramesh Kumar", "phone": "9000000001",
                 "balance": {"paise": 19300, "display": "₹193.00"}},
                {"name": "Ramesh Patel", "phone": "9000000002",
                 "balance": {"paise": 0, "display": "₹0.00"}},
            ]},
            "next_steps": ["Read the names and balances back and ask the owner which one.",
                           "Do not pick one."],
        },
    }


def test_choices_are_the_candidate_names_of_one_unresolved_ambiguity():
    assert owner_choices(ambiguous_envelope()) == [
        "Aashirvaad Atta 5kg", "Chakki Atta (loose)"]
    assert owner_choices(ambiguous_customer_refusal()) == [
        "Ramesh Kumar", "Ramesh Patel"]


def test_two_ambiguities_in_one_result_offer_no_buttons():
    """A keyboard mixing "which atta?" with "which dal?" answers neither."""
    both = {"ok": True, "data": {"results": [
        ambiguous_envelope()["data"]["results"][0],
        {"resolution": "ambiguous", "candidates": [
            {"name": "Toor Dal (loose)"}, {"name": "Tata Toor Dal 1kg"}]},
    ]}}
    assert owner_choices(both) == []


def test_a_resolved_lookup_offers_no_buttons():
    unique = {"ok": True, "data": {"results": [
        {"resolution": "unique", "candidates": [{"name": "Tata Salt 1kg"}]}]}}
    assert owner_choices(unique) == []
    assert owner_choices({"ok": True, "data": {}}) == []
    assert owner_choices(None) == []


def test_more_than_three_candidates_is_a_menu_and_is_refused():
    many = {"resolution": "ambiguous",
            "candidates": [{"name": f"Atta variant {n}"} for n in range(6)]}
    assert owner_choices(many) == []
    assert MAX_CHOICES == 3


def test_a_label_that_would_be_truncated_takes_the_whole_set_with_it():
    """D226. The bug is the three-way case, and it needs three candidates to show.

    Two candidates hid it: drop one over-length label and one is left, and one
    is not a choice, so the old filtering code reached the right answer for the
    wrong reason. With three, filtering rendered **two buttons under prose
    listing three options** — a choice with one of the things the owner was just
    asked about silently missing.
    """
    long_name = "A" * 80
    two = {"resolution": "ambiguous",
           "candidates": [{"name": long_name}, {"name": "Short one"}]}
    assert owner_choices(two) == []

    three = {"resolution": "ambiguous", "candidates": [
        {"sku_code": "A", "name": "Aashirvaad Atta 5kg"},
        {"sku_code": "B", "name": "Chakki Atta (loose)"},
        {"sku_code": "C", "name": "A" * 60},
    ]}
    assert owner_choices(three) == []


def test_a_label_with_a_newline_in_it_takes_the_whole_set_with_it():
    """On a tap the label is replayed as the owner's words. Never multi-line."""
    payload = {"resolution": "ambiguous", "candidates": [
        {"name": "Aashirvaad Atta 5kg"},
        {"name": "Chakki Atta\n(loose)"},
        {"name": "Pillsbury Atta 5kg"},
    ]}
    assert owner_choices(payload) == []


def test_two_candidates_with_the_same_name_offer_no_buttons():
    """De-duplicating would drop a candidate: the same partial set by another route.

    Three rows, not two. With two, the old de-duplicating code also returned
    ``[]`` — one label is not a choice — so a two-row case **could not fail**
    against it and would assert nothing about the change.
    """
    payload = {"resolution": "ambiguous", "candidates": [
        {"sku_code": "OLD-ATTA", "name": "Chakki Atta (loose)"},
        {"sku_code": "NEW-ATTA", "name": "Chakki Atta (loose)"},
        {"sku_code": "AASH-ATTA-5KG", "name": "Aashirvaad Atta 5kg"},
    ]}
    assert owner_choices(payload) == []


def test_an_authored_set_with_a_blank_option_offers_no_buttons():
    """The same rule on the other shape: stripped, never filtered."""
    payload = {"ok": False, "refusal": {
        "code": "INSUFFICIENT_STOCK",
        "owner_choices": ["Bill 98 kg instead", "   ", "Leave it off the bill"]}}
    assert owner_choices(payload) == []


def test_the_all_or_nothing_rule_matches_the_tool_layer_it_was_taken_from():
    """D182: the rule is the tool layer's; only the labels it applies to differ.

    Pinned as a test because the two limits are different numbers on purpose and
    the harness one being *looser* reads like a mistake until you know why: the
    tool layer bounds a sentence its author can shorten, the harness bounds a
    catalogue row's name that nobody here may edit. What must not diverge is the
    behaviour when a label fails — whole set, both sides.
    """
    from kirana.tools.envelope import MAX_CHOICE_LABEL_CHARS, MAX_OWNER_CHOICES

    assert MAX_LABEL_CHARS > MAX_CHOICE_LABEL_CHARS
    assert MAX_CHOICES == MAX_OWNER_CHOICES


def test_no_button_label_is_ever_a_capability_name():
    """A label is a catalogue row's name. It can never be "go to billing"."""
    labels = owner_choices(ambiguous_envelope())
    from kirana.tools.registry import allowed_tools

    tools = {name.removeprefix("mcp__kirana__") for name in allowed_tools()}
    for label in labels:
        assert label.lower().replace(" ", "_") not in tools


def test_next_steps_are_never_used_as_a_label():
    """The UX report's preferred source, refuted by reading the tool layer.

    ``next_steps`` are imperatives addressed to the model, written by the tool
    author, naming tools. They are not sentences the owner could have typed, and
    feeding one back as if he had would have the transport manufacturing an
    instruction to complete a confirmation handshake.
    """
    steps = ambiguous_customer_refusal()["refusal"]["next_steps"]
    labels = owner_choices(ambiguous_customer_refusal())
    assert not set(labels) & set(steps)
    assert all("add_bill_lines" not in label for label in labels)


async def test_buttons_ship_on_and_the_pin_does_not():
    """Two verdicts from the second live run, as the two defaults they became.

    Buttons were measured over 41 turns and blocked on exactly two defects —
    no trace in the transcript, and a keyboard that appeared only when the last
    tool result happened to carry one. Both are closed (D168, D169), so the
    thing that was being judged is now the thing that ships. The pin was
    measured on the same run and rejected on six counts (D172); its code stays,
    its default does not change.
    """
    assert TelegramConfig(token="x").inline_choices is True
    assert TelegramConfig(token="x").pin_draft is False

    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                                     typing_interval_s=30.0, progress_after_s=999.0),
                      RecordingRuntime(reply="Which atta?",
                                       choices=["Aashirvaad Atta 5kg",
                                                "Chakki Atta (loose)"]))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))
    assert len(fake.markups) == 1
    assert fake.pins == []


async def test_buttons_can_still_be_switched_off():
    config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                            typing_interval_s=30.0, progress_after_s=999.0,
                            inline_choices=False)
    bot, _ = make_bot(config, RecordingRuntime(reply="Which atta?",
                                               choices=["Aashirvaad Atta 5kg",
                                                        "Chakki Atta (loose)"]))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))
    assert fake.markups == []


def choices_config() -> TelegramConfig:
    return TelegramConfig(token="x", owner_ids=frozenset({"7"}), typing_interval_s=30.0,
                          progress_after_s=999.0, inline_choices=True)


async def test_buttons_attach_to_the_reply_that_already_asked_the_question():
    """Never a message of their own: strip the keyboard and the chat still reads."""
    runtime = RecordingRuntime(reply="Two attas — Aashirvaad 5kg ₹285.00, or loose "
                                     "chakki atta ₹42.00 a kg. Which one?",
                               choices=["Aashirvaad Atta 5kg", "Chakki Atta (loose)"])
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))

    assert len(fake.messages) == 1               # the question, in prose
    assert len(fake.markups) == 1                # the keyboard, edited onto it
    markup = fake.markups[0]
    assert markup["message_id"] == fake.sent_ids[-1]  # the reply just sent
    labels = [b.text for row in markup["reply_markup"].inline_keyboard for b in row]
    assert labels == ["Aashirvaad Atta 5kg", "Chakki Atta (loose)"]
    # The question is in the prose too, so the buttons are an accelerator.
    assert "Which one?" in fake.messages[0]["text"]


async def test_a_tapped_button_becomes_an_ordinary_turn():
    runtime = RecordingRuntime(reply="Which atta?",
                               choices=["Aashirvaad Atta 5kg", "Chakki Atta (loose)"])
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(41, text="add atta"), FakeContext(fake))

    token = fake.markups[0]["reply_markup"].inline_keyboard[0][0].callback_data
    tap = FakeCallbackUpdate(42, token)
    await bot.on_choice(tap, FakeContext(fake))

    assert runtime.calls[-1]["text"] == "Aashirvaad Atta 5kg"
    assert runtime.calls[-1]["source"] == "telegram"
    assert tap.callback_query.answers == ["Aashirvaad Atta 5kg"]
    # The keyboard goes away with the echo edit rather than in a second call:
    # `edit_message_text` with no `reply_markup` removes it, so the question is
    # answered in the transcript and untappable in one round trip.
    assert tap.callback_query.markup_cleared == 0
    assert "reply_markup" not in fake.edits[-1]
    assert fake.edits[-1]["message_id"] == fake.markups[0]["message_id"]


async def test_a_callback_turn_key_differs_from_the_turn_that_offered_the_button():
    """The load-bearing fact behind D117 surviving a button. See the next test."""
    runtime = RecordingRuntime(reply="Which atta?",
                               choices=["Aashirvaad Atta 5kg", "Chakki Atta (loose)"])
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(41, chat_id=5, text="add atta"), FakeContext(fake))
    token = fake.markups[0]["reply_markup"].inline_keyboard[0][0].callback_data
    await bot.on_choice(FakeCallbackUpdate(42, token, chat_id=5), FakeContext(fake))

    assert runtime.turn_keys == ["tg:5:41", "tg:5:42"]
    assert runtime.turn_keys[0] != runtime.turn_keys[1]


def test_the_confirmation_nonce_rule_holds_for_a_tapped_button(tmp_path):
    """Checked against ``src/kirana/tools/confirm.py`` itself, not against prose.

    D117: a confirmation token may not be redeemed in the turn that issued it,
    because that turn is the one where the owner has not yet been asked. A
    callback query is a separate Telegram update with its own ``update_id``, so
    the turn key the transport mints for a tap differs from the one that issued
    the token — exactly as it does when the owner types the answer. Nothing in
    the tool layer knows a button was involved, and that is the point.
    """
    from kirana.db import connect, transaction
    from kirana.migrate import migrate
    from kirana.tools import confirm

    conn = connect(tmp_path / "confirm.db")
    migrate(conn)

    payload = {"sku_code": "MAGGI-70G", "quantity": 4, "price_paise": 800}
    issuing = "tg:5:41"       # the message that drew the refusal and the buttons
    tapped = "tg:5:42"        # the callback query — a different update entirely

    with transaction(conn):
        token = confirm.issue(confirm.ConfirmKind.BELOW_COST, payload,
                              conn=conn, turn_key=issuing, actor="agent")

    # Same turn: still refused. A button changes nothing about this.
    with transaction(conn):
        same_turn, why = confirm.verify(token, confirm.ConfirmKind.BELOW_COST, payload,
                                        conn=conn, turn_key=issuing)
    assert not same_turn
    assert "has not answered it yet" in why

    # The tap: a later turn, so it redeems.
    with transaction(conn):
        ok_now, why = confirm.verify(token, confirm.ConfirmKind.BELOW_COST, payload,
                                     conn=conn, turn_key=tapped)
    assert ok_now, why

    # And single use survives too: tapping a second time redeems nothing.
    with transaction(conn):
        again, why = confirm.verify(token, confirm.ConfirmKind.BELOW_COST, payload,
                                    conn=conn, turn_key="tg:5:43")
    assert not again
    assert "already used" in why
    conn.close()


async def test_a_button_from_before_a_restart_says_so_instead_of_guessing():
    """The registry is in memory on purpose — a chat keyboard is not shop state."""
    from kirana.telegram.bot import STALE_BUTTON

    runtime = RecordingRuntime()
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.on_choice(FakeCallbackUpdate(9, "a-token-this-process-never-minted"),
                        FakeContext(fake))

    assert runtime.calls == []
    assert fake.texts == [STALE_BUTTON]


async def test_a_stranger_tapping_a_button_never_reaches_the_model():
    from kirana.telegram.bot import KiranaBot

    runtime = RecordingRuntime()
    bot = KiranaBot(runtime, TelegramConfig(token="x", owner_ids=frozenset({"7"})))
    token = bot._choices.add("Aashirvaad Atta 5kg", chat_id=5)
    fake = FakeBot()
    await bot.on_choice(FakeCallbackUpdate(9, token, user_id=999), FakeContext(fake))

    assert runtime.calls == []
    assert fake.texts == []


async def test_a_superseded_turn_offers_no_buttons():
    """`/new` landed mid-turn: the question belongs to a conversation that is over."""
    runtime = RecordingRuntime(reply="Which atta?", choices=["A", "B"], superseded=True)
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))
    assert fake.markups == []


async def test_the_composer_is_never_replaced_by_a_keyboard():
    """Only inline keyboards, never a ``ReplyKeyboardMarkup``. Typing always works."""
    from kirana.telegram import bot as bot_module

    source = inspect.getsource(bot_module)
    assert "ReplyKeyboardMarkup" not in source
    assert "ReplyKeyboardRemove" not in source
    assert "ForceReply" not in source


async def test_ambiguity_from_the_real_tool_layer_produces_the_labels(runtime_factory):
    """End to end through the real catalogue: 'atta' is genuinely ambiguous."""
    async def ask(turn) -> None:
        found = turn.call("find_products", queries=["atta"])
        blocks = found["data"]["results"]
        if blocks[0]["resolution"] != "ambiguous":
            pytest.skip("the seeded catalogue no longer makes 'atta' ambiguous")
        await turn.say("Which atta — Aashirvaad 5kg, or the loose chakki atta?")

    runtime, _ = runtime_factory(ask)
    result = await runtime.run_turn(chat_id=5, owner_id=7, text="add atta",
                                    turn_key="tg:5:41", update_id=41)
    assert 2 <= len(result.choices) <= MAX_CHOICES
    assert all(isinstance(label, str) and label for label in result.choices)


async def test_a_turn_that_moved_on_from_the_ambiguity_offers_nothing(runtime_factory):
    """The 'last tool result' rule, doing the job it exists for.

    If the model resolved the ambiguity it went on to call something else, so
    the ambiguous block is no longer the last thing the turn did — and a
    finished bill must not carry "which atta?" buttons.
    """
    async def resolve_and_bill(turn) -> None:
        found = turn.call("find_products", queries=["atta"])
        sku = found["data"]["results"][0]["candidates"][0]["sku_code"]
        bill_id = str(turn.call("open_bill")["data"]["bill"]["bill_id"])
        turn.call("add_bill_lines", bill_id=bill_id,
                  lines=[{"sku_code": sku, "quantity": "1"}])
        await turn.say("Using your default Aashirvaad 5kg. On the bill.")

    runtime, _ = runtime_factory(resolve_and_bill)
    result = await runtime.run_turn(chat_id=5, owner_id=7, text="add atta",
                                    turn_key="tg:5:41", update_id=41)
    assert result.choices == []


# ===========================================================================
# P7 — the pinned running draft
# ===========================================================================


def draft_envelope(payable: str = "₹493.00", lines: int = 4,
                   status: str = "draft") -> dict[str, Any]:
    return {"ok": True, "tool": "get_draft_bill", "data": {"bill": {
        "bill_id": 12, "status": status, "customer": "Ramesh",
        "lines": [], "totals": {"line_count": lines,
                                "provisional_payable": {"paise": 49300,
                                                        "display": payable}},
    }}}


def test_the_draft_summary_is_read_out_of_the_envelope():
    draft = draft_summary(draft_envelope())
    assert draft == {"bill_id": "12", "closed": False, "customer": "Ramesh",
                     "line_count": 4, "payable_display": "₹493.00"}


def test_a_finalized_or_discarded_bill_reads_as_closed():
    assert draft_summary(draft_envelope(status="finalized"))["closed"] is True
    # The shape `discard_draft` actually returns: the deleted bill under a
    # `discarded` key, with its own status overwritten. This test used to build
    # that bill with `status: "draft"` and pass because the walker treated the
    # *key name* as a close signal — a fixture that pinned the workaround rather
    # than the contract. The tool now says `discarded` in the status, so the
    # close signal is a status like every other one.
    bill = {**draft_envelope()["data"]["bill"], "status": "discarded"}
    discarded = {"ok": True, "data": {"discarded": bill, "status": "discarded"}}
    assert draft_summary(discarded)["closed"] is True


def test_the_pinned_line_quotes_the_tool_and_computes_nothing():
    from kirana.telegram.bot import KiranaBot

    line = KiranaBot._draft_line(draft_summary(draft_envelope()))
    assert line == "Draft bill · Ramesh · 4 lines · ₹493.00"
    assert "49300" not in line
    # No payable, no pin: the transport will not invent a total.
    assert KiranaBot._draft_line({"bill_id": "12", "closed": False}) is None


async def test_the_pinned_draft_is_off_by_default():
    bot, _ = make_bot(runtime=RecordingRuntime(draft=draft_summary(draft_envelope())))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="2kg sugar on a bill"), FakeContext(fake))
    assert fake.pins == []
    assert TelegramConfig(token="x").pin_draft is False


def pin_config() -> TelegramConfig:
    return TelegramConfig(token="x", owner_ids=frozenset({"7"}), typing_interval_s=30.0,
                          progress_after_s=999.0, pin_draft=True)


async def test_the_pinned_draft_is_created_edited_then_taken_down():
    runtime = RecordingRuntime(draft=draft_summary(draft_envelope()))
    bot, _ = make_bot(pin_config(), runtime)
    fake = FakeBot()

    await bot.message(FakeUpdate(1, text="2kg sugar"), FakeContext(fake))
    assert len(fake.pins) == 1
    assert fake.pins[0]["disable_notification"] is True
    pinned_id = fake.pins[0]["message_id"]

    runtime.result_fields["draft"] = draft_summary(draft_envelope("₹537.00", lines=5))
    await bot.message(FakeUpdate(2, text="and a tata salt"), FakeContext(fake))
    assert len(fake.pins) == 1                       # not re-pinned
    assert fake.edits[-1]["message_id"] == pinned_id
    assert fake.edits[-1]["text"].endswith("₹537.00")

    runtime.result_fields["draft"] = draft_summary(draft_envelope(status="finalized"))
    await bot.message(FakeUpdate(3, text="upi, done"), FakeContext(fake))
    assert fake.unpins[-1]["message_id"] == pinned_id
    assert fake.deletes[-1]["message_id"] == pinned_id


# ===========================================================================
# the milestone audit of 2026-08-02 — what the seven changes above got wrong
# ===========================================================================


class ErrorConversation:
    """A turn the SDK ended in error, having already said part of an answer.

    Reachable for real at ``max_turns=24`` with a long bill: the model narrates,
    calls tools, runs out of steps and the stream ends ``is_error`` with the
    explanation on ``ResultMessage.result``.
    """

    def __init__(self, texts: list[str], subtype: str = "error_max_turns",
                 result_text: str | None = None) -> None:
        self.texts = texts
        self.subtype = subtype
        self.result_text = result_text

    @property
    def session_id(self) -> str | None:
        return "s1"

    async def send(self, text: str, sink: Any, recorder: Any = None):
        from kirana.agent.conversation import TurnOutcome

        outcome = TurnOutcome(session_id="s1", is_error=True, subtype=self.subtype,
                              result_text=self.result_text, num_turns=24)
        for piece in self.texts:
            # Exactly as `SdkConversation.flush` does it: recorded, then sent.
            outcome.texts.append(piece)
            await sink.on_text(piece)
        return outcome

    async def close(self) -> None:
        return None


def error_runtime(tmp_path, conversation: Any):
    """An ``AgentRuntime`` whose conversation ends the turn in error."""
    from agent_fixtures import build_db

    from kirana.agent.runtime import AgentRuntime
    from kirana.agent.store import TransportStore

    db = tmp_path / "kirana.db"
    if not db.exists():
        build_db(db)
    config = AgentConfig(db_path=db, artifacts_dir=tmp_path / "artifacts",
                         cwd=tmp_path / "agent-cwd", turn_timeout_s=30.0)
    return AgentRuntime(config, store=TransportStore(db),
                        conversation_factory=lambda _c, _ctx, _r: conversation)


async def test_a_truncated_turn_says_so_even_though_it_already_spoke(tmp_path):
    """M3. One narrating sentence used to buy a failed turn a clean bill of health.

    ``if not result.texts`` meant the harness only spoke when the model had not,
    so an ``is_error`` turn that had emitted *"Let me check the stock…"* was
    delivered as a normal, complete reply. Server-side the failure was logged;
    on the phone it read as an answer. A half-answer that does not say it is a
    half-answer is worse than none, because it gets acted on.
    """
    from kirana.agent.runtime import TRUNCATED_TURN

    runtime = error_runtime(tmp_path, ErrorConversation(
        ["Let me check the stock…"],
        result_text="Reached the maximum number of turns (24)."))
    sink = CollectingSink()
    result = await runtime.run_turn(chat_id=5, owner_id=7, text="bill 9 things",
                                    turn_key="tg:5:1", update_id=1, sink=sink)

    assert sink.texts == ["Let me check the stock…", TRUNCATED_TURN]
    assert result.error == "error_max_turns"
    assert not result.ok
    await runtime.aclose()


async def test_a_silent_error_turn_is_not_left_to_the_sdk_diagnostic(tmp_path):
    """The half the audit did not reach, and it was the worse half.

    With no model text, ``ResultMessage.result`` was appended straight to
    ``outcome.texts`` — recorded as spoken, never handed to the sink — and the
    runtime then saw a non-empty ``texts`` and suppressed its own fallback. The
    owner got nothing at all, and *"Reached the maximum number of turns (24)"*
    would not have been an answer even if it had been delivered.
    """
    from kirana.agent.runtime import TRUNCATED_TURN

    runtime = error_runtime(tmp_path, ErrorConversation(
        [], result_text="Reached the maximum number of turns (24)."))
    sink = CollectingSink()
    await runtime.run_turn(chat_id=5, owner_id=7, text="bill 9 things",
                           turn_key="tg:5:1", update_id=1, sink=sink)

    assert sink.texts == [TRUNCATED_TURN]
    assert not any("maximum number of turns" in said for said in sink.texts)
    await runtime.aclose()


async def test_an_unrecognised_error_subtype_still_reaches_the_owner(tmp_path):
    """The map is presentation; the guarantee is that *something* is said."""
    from kirana.agent.runtime import HARNESS_ERROR

    runtime = error_runtime(tmp_path, ErrorConversation(
        ["Adding it now."], subtype="error_invented_next_week"))
    sink = CollectingSink()
    await runtime.run_turn(chat_id=5, owner_id=7, text="add 2 maggi",
                           turn_key="tg:5:1", update_id=1, sink=sink)

    assert sink.texts == ["Adding it now.", HARNESS_ERROR]
    await runtime.aclose()


async def test_the_same_harness_sentence_is_never_sent_twice():
    """"Always say so" must not become "say so again"."""
    from kirana.agent.runtime import HARNESS_ERROR, AgentRuntime, TurnResult

    sink = CollectingSink()
    result = TurnResult(chat_id="5", owner_id="7", turn_key="tg:5:1")
    await AgentRuntime._say_once(sink, result, HARNESS_ERROR)
    await AgentRuntime._say_once(sink, result, HARNESS_ERROR)

    assert sink.texts == [HARNESS_ERROR]
    assert result.texts == [HARNESS_ERROR]


async def test_a_final_answer_that_arrived_only_on_the_result_field_is_delivered():
    """The clean-turn side of the same bookkeeping bug, at the seam."""
    from claude_agent_sdk import ResultMessage

    messages = [ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                              is_error=False, num_turns=1, session_id="s1",
                              total_cost_usd=0.0, result="₹412.00 across 9 bills.")]
    sink = CollectingSink()
    outcome = await conversation(8.0, FakeSdkClient(messages)).send("today?", sink)

    assert sink.texts == ["₹412.00 across 9 bills."]
    assert outcome.texts == sink.texts
    assert outcome.result_text == "₹412.00 across 9 bills."


async def test_an_error_turns_diagnostic_is_kept_for_the_log_and_not_for_the_owner():
    """``result_text`` is a diagnostic; ``texts`` is what the owner was told."""
    from claude_agent_sdk import ResultMessage

    messages = [ResultMessage(subtype="error_max_turns", duration_ms=1, duration_api_ms=1,
                              is_error=True, num_turns=24, session_id="s1",
                              total_cost_usd=0.0, result="Reached max turns.")]
    sink = CollectingSink()
    outcome = await conversation(8.0, FakeSdkClient(messages)).send("bill", sink)

    assert sink.texts == []
    assert outcome.texts == []
    assert outcome.result_text == "Reached max turns."


# --- M4: the second tap ----------------------------------------------------


async def offer_a_button(bot, fake, *, update_id: int = 41, chat_id: int = 5) -> str:
    runtime = bot.runtime
    runtime.result_fields.setdefault("choices", ["Aashirvaad Atta 5kg",
                                                 "Chakki Atta (loose)"])
    await bot.message(FakeUpdate(update_id, chat_id=chat_id, text="add atta"),
                      FakeContext(fake))
    return fake.markups[-1]["reply_markup"].inline_keyboard[0][0].callback_data


async def test_a_second_tap_on_the_same_button_does_not_run_a_second_turn():
    """M4. Single tap was a network call wrapped in ``suppress(TelegramError)``.

    Two taps are two updates with two different ``update_id`` values, so both
    resolved the token cleanly and both ran a full turn — the model saw the
    product name twice. ``edit_message_reply_markup`` is a race against a thumb;
    the claim is local and synchronous, and it is what decides.
    """
    from kirana.telegram.bot import ALREADY_TAPPED

    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake)

    first = FakeCallbackUpdate(42, token)
    second = FakeCallbackUpdate(43, token)
    await bot.on_choice(first, FakeContext(fake))
    await bot.on_choice(second, FakeContext(fake))

    replayed = [call["text"] for call in runtime.calls]
    assert replayed == ["add atta", "Aashirvaad Atta 5kg"]
    assert second.callback_query.answers == [ALREADY_TAPPED]
    # And it is not silent about it: the owner's second tap is acknowledged in
    # the toast, without a second bubble in the chat about a tap that did nothing.
    assert fake.texts.count(ALREADY_TAPPED) == 0


async def test_telegram_redelivering_the_same_tap_is_not_a_second_tap():
    """The reason the token records *which* update spent it rather than a flag.

    A redelivered callback query carries the same ``update_id``, so it must
    reach the runtime's persisted claim table — the only thing entitled to say
    "already answered" — instead of being turned into "that button expired",
    which would be a lie about why nothing happened.
    """
    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake)

    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))
    edits_after_first = len(fake.edits)
    messages_after_first = len(fake.messages)
    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))

    # Both reached `run_turn` with the same turn key; the runtime deduped there.
    assert [call["turn_key"] for call in runtime.calls] == ["tg:5:41", "tg:5:42", "tg:5:42"]
    # And the redelivery is invisible in the chat: the transcript echo is a
    # side effect outside the claim table, so it happens once per token. A
    # repeat edit would produce identical text, Telegram would answer "message
    # is not modified", and the fallback would post the echo as a bubble.
    assert len(fake.edits) == edits_after_first
    assert len(fake.messages) == messages_after_first + 1   # the turn's reply only
    assert fake.texts.count("That button is from before I was restarted, so I no "
                            "longer know what it meant. Just type it and I will "
                            "pick it up.") == 0


async def test_a_redelivered_tap_really_is_deduped_by_the_runtime(runtime_factory):
    """The claim above, against the real runtime rather than a double."""
    from kirana.telegram.bot import KiranaBot

    async def ask(turn) -> None:
        await turn.say("On the bill.")

    runtime, recorder = runtime_factory(ask)
    bot = KiranaBot(runtime, choices_config())
    token = bot._choices.add("Aashirvaad Atta 5kg", chat_id=5)
    fake = FakeBot()

    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))
    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))

    assert len(recorder.turns) == 1, "a redelivered tap reached the model twice"


# --- the registry is per chat, and `/new` empties it -----------------------


async def test_a_button_from_before_new_no_longer_runs_a_turn():
    """The worst behaviour the audit observed, and it observed it live.

    After `/new`, tapping a button from the ended conversation ran a full turn
    that injected a product name as the *first* message of a conversation with
    no context for it — the model's reasonable response to which is to ask what
    the owner means, about something the owner did not say.
    """
    from kirana.telegram.bot import STALE_BUTTON

    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake)

    await bot.new(FakeUpdate(50, text="/new"), FakeContext(fake))
    before = len(runtime.calls)
    await bot.on_choice(FakeCallbackUpdate(51, token), FakeContext(fake))

    assert len(runtime.calls) == before, "a tap from an ended conversation ran a turn"
    assert fake.texts[-1] == STALE_BUTTON


async def test_a_token_minted_in_one_chat_does_not_resolve_in_another():
    """One registry serves the process; the owner's phone and a group share it."""
    from kirana.telegram.bot import STALE_BUTTON

    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake, chat_id=5)

    before = len(runtime.calls)
    await bot.on_choice(FakeCallbackUpdate(60, token, chat_id=6), FakeContext(fake))

    assert len(runtime.calls) == before
    assert fake.texts[-1] == STALE_BUTTON
    # And the token is untouched in the chat that owns it.
    claim = bot._choices.claim(token, chat_id=5, update_id=61)
    assert claim.sentence == "Aashirvaad Atta 5kg"


def test_the_stale_button_sentence_is_true_of_every_way_a_token_can_vanish():
    """It used to say "from before I was restarted", which is false twice over.

    A restart, an eviction from the bounded registry, and `/new` all land in the
    same place, and the owner cannot tell them apart. Only the third is anything
    he did.
    """
    from kirana.telegram.bot import STALE_BUTTON, _ChoiceRegistry

    assert "restart" not in STALE_BUTTON.lower()

    registry = _ChoiceRegistry(capacity=2)
    kept = registry.add("Chakki Atta (loose)", chat_id=5)
    registry.add("Tata Salt 1kg", chat_id=5)
    registry.add("Maggi 70g", chat_id=5)          # evicts the first, FIFO
    assert registry.claim(kept, chat_id=5, update_id=1).reason == "unknown"

    fresh = _ChoiceRegistry()
    token = fresh.add("Chakki Atta (loose)", chat_id=5)
    fresh.forget_chat(5)
    assert fresh.claim(token, chat_id=5, update_id=1).reason == "unknown"
    # A restart is the empty registry, which is the same answer again.
    assert _ChoiceRegistry().claim(token, chat_id=5, update_id=1).reason == "unknown"


# --- buttons need prose to sit on ------------------------------------------


async def test_a_silent_turn_gets_no_buttons_however_ambiguous_it_ended(runtime_factory):
    """The stated guarantee, made structural instead of merely usual.

    "Buttons only appear on a message that already contains the question in
    prose" held only because the model normally writes one. When it does not,
    the one message the turn produces is the harness's own *"Done — but I have
    nothing to report back, which is odd."* — and the candidates were being hung
    off that.

    Driven through the real runtime and the real catalogue, because a double
    that stays silent also sends nothing for a keyboard to attach *to*, and a
    test that passes for that reason would pass with the fix removed.
    """
    from kirana.agent.runtime import NOTHING_TO_REPORT
    from kirana.telegram.bot import KiranaBot

    async def look_and_say_nothing(turn) -> None:
        found = turn.call("find_products", queries=["atta"])
        if found["data"]["results"][0]["resolution"] != "ambiguous":
            pytest.skip("the seeded catalogue no longer makes 'atta' ambiguous")

    runtime, _ = runtime_factory(look_and_say_nothing)
    bot = KiranaBot(runtime, choices_config())
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))

    # The turn really did end on an unresolved ambiguity, and the harness really
    # did put a message in the chat for a keyboard to land on.
    assert fake.texts == [NOTHING_TO_REPORT]
    assert fake.markups == []


async def test_an_error_turn_gets_no_buttons_either():
    """On a failed turn the last message sent is the harness saying so."""
    runtime = RecordingRuntime(reply="Which atta?", choices=["A one", "B two"],
                               error="error_max_turns")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))

    assert fake.markups == []


async def test_the_runtime_marks_whether_the_model_itself_spoke(runtime_factory):
    """``model_spoke`` against the real runtime, both ways round."""
    async def silent(turn) -> None:
        turn.call("find_products", queries=["atta"])

    runtime, _ = runtime_factory(silent)
    quiet = await runtime.run_turn(chat_id=5, owner_id=7, text="add atta",
                                   turn_key="tg:5:1", update_id=1)
    assert quiet.model_spoke is False
    assert quiet.texts, "the harness still fills the silence"

    async def talkative(turn) -> None:
        await turn.say("Which atta?")

    # A fresh update id: `update_id` is unique per bot across every chat, and
    # the claim table enforces exactly that.
    runtime2, _ = runtime_factory(talkative)
    spoken = await runtime2.run_turn(chat_id=6, owner_id=7, text="add atta",
                                     turn_key="tg:6:2", update_id=2)
    assert spoken.model_spoke is True


# --- a reply Telegram would not take ---------------------------------------


class RefusingBot(FakeBot):
    """Telegram refusing the reply itself, and taking everything else."""

    def __init__(self, refuse_first: int = 99) -> None:
        super().__init__()
        self._refuse_first = refuse_first
        self._seen = 0

    async def send_message(self, chat_id: int, text: str | None = None, **kw: Any):
        # Only the turn's own reply is refused. The repair note is sent by a
        # later call and has to be able to get through.
        if kw.get("reply_to_message_id", "absent") != "absent" \
                and self._seen < self._refuse_first:
            self._seen += 1
            raise TelegramError("Bad Request: message text is empty")
        return await super().send_message(chat_id, text, **kw)


async def test_a_reply_telegram_would_not_take_is_not_reported_as_spoken():
    """The turn is recorded as having spoken before the sink is even called.

    ``outcome.texts.append(chunk)`` happens in the loop, ``sink.on_text(chunk)``
    after it, and the sink swallowed the error. Under the buffering that
    releases a whole turn as one send, one failure is total silence — and the
    runtime's own fallback is suppressed, because from where it sits the turn
    said plenty.
    """
    from kirana.telegram.bot import NOTHING_DELIVERED

    bot, _ = make_bot(runtime=RecordingRuntime(reply="2 kg sugar left."))
    fake = RefusingBot()
    await bot.message(FakeUpdate(1, text="sugar?"), FakeContext(fake))

    assert fake.texts == [NOTHING_DELIVERED]


async def test_losing_one_piece_of_a_long_reply_says_which_way_round_it_was():
    from kirana.telegram.bot import PART_UNDELIVERED

    bot, _ = make_bot(runtime=RecordingRuntime(reply="x" * 9000))
    fake = RefusingBot(refuse_first=1)
    await bot.message(FakeUpdate(1, text="gst breakup"), FakeContext(fake))

    assert fake.texts[-1] == PART_UNDELIVERED
    assert len(fake.texts) > 1        # the pieces that did get through


async def test_a_turn_that_was_delivered_says_nothing_extra():
    bot, _ = make_bot(runtime=RecordingRuntime(reply="2 kg sugar left."))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="sugar?"), FakeContext(fake))

    assert fake.texts == ["2 kg sugar left."]


async def test_a_muted_turn_is_not_mistaken_for_an_undelivered_one():
    """`/new` mid-turn attempts nothing, which is not the same as failing."""
    runtime = RecordingRuntime(reply="", superseded=True)
    bot, _ = make_bot(runtime=runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))

    assert fake.texts == []


# ===========================================================================
# the second live run — P9 to P11 and B2
# ===========================================================================


async def test_a_tap_is_written_into_the_transcript_by_editing_the_question():
    """P10. Without this the chat reads as the bot talking to itself.

    Verbatim from the run, after a tap that followed `/new`: two consecutive
    bot messages with no owner message between them. After the oversell tap, a
    ₹6,118.00 bill line with no visible instruction from the owner. A shop's
    chat is its audit trail.

    The echo is an *edit of the question*, so it costs no new bubble, it puts
    the answer against the question it answers, and — passing no
    ``reply_markup`` — it removes the keyboard in the same round trip.
    """
    from kirana.telegram.bot import CHOSEN_PREFIX

    runtime = RecordingRuntime(reply="Two attas — Aashirvaad 5kg, or loose. Which one?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake)

    before = len(fake.messages)
    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))

    edit = fake.edits[-1]
    assert edit["message_id"] == fake.markups[0]["message_id"]
    assert edit["text"] == ("Two attas — Aashirvaad 5kg, or loose. Which one?\n\n"
                            f"{CHOSEN_PREFIX}Aashirvaad Atta 5kg")
    # The only new bubble is the turn's own reply; the echo cost none.
    assert len(fake.messages) - before == 1
    assert not any(CHOSEN_PREFIX in (text or "") for text in fake.texts)


async def test_the_echo_adds_nothing_the_tool_layer_did_not_write():
    """A separator and a label. The transport composes no sentence of its own."""
    from kirana.telegram.bot import CHOSEN_PREFIX

    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    token = await offer_a_button(bot, fake)
    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))

    added = fake.edits[-1]["text"].removeprefix("Which atta?").strip()
    assert added == f"{CHOSEN_PREFIX}Aashirvaad Atta 5kg"
    assert added.removeprefix(CHOSEN_PREFIX) in runtime.result_fields["choices"]


async def test_a_question_that_cannot_be_edited_still_leaves_a_trace():
    """A trace in the wrong shape beats no trace."""
    from kirana.telegram.bot import CHOSEN_PREFIX

    class NoEdits(FakeBot):
        async def edit_message_text(self, **kw: Any):
            raise TelegramError("Bad Request: message to edit not found")

    runtime = RecordingRuntime(reply="Which atta?")
    bot, _ = make_bot(choices_config(), runtime)
    fake = NoEdits()
    token = await offer_a_button(bot, fake)
    tap = FakeCallbackUpdate(42, token)
    before = len(fake.texts)
    await bot.on_choice(tap, FakeContext(fake))

    # The echo arrives as its own bubble, and before the turn's reply.
    assert fake.texts[before] == f"{CHOSEN_PREFIX}Aashirvaad Atta 5kg"
    # And since the edit did not take the keyboard away, the fallback does.
    assert tap.callback_query.markup_cleared == 1


async def test_a_token_with_no_question_behind_it_echoes_as_a_message():
    """`add()` without an offering message — the shape the tests mint directly."""
    from kirana.telegram.bot import CHOSEN_PREFIX, KiranaBot

    runtime = RecordingRuntime(reply="On it.")
    bot = KiranaBot(runtime, choices_config())
    token = bot._choices.add("Chakki Atta (loose)", chat_id=5)
    fake = FakeBot()
    await bot.on_choice(FakeCallbackUpdate(42, token), FakeContext(fake))

    assert fake.texts[0] == f"{CHOSEN_PREFIX}Chakki Atta (loose)"
    assert runtime.calls[-1]["text"] == "Chakki Atta (loose)"


# --- P11: choices come from the whole turn, not from its last tool result ---


async def test_buttons_survive_a_tool_call_after_the_ambiguity(runtime_factory):
    """P11, and the live case that showed it: ``open_bill`` ran after the lookup.

    *"1 kilo atta chahiye bill mein"* raised a textbook two-way ambiguity, the
    model opened a bill and then asked which atta — and got no keyboard, because
    `owner_choices` was asked of the last tool result only. From the counter,
    buttons appeared at random.
    """
    async def look_then_open(turn) -> None:
        found = turn.call("find_products", queries=["atta"])
        if found["data"]["results"][0]["resolution"] != "ambiguous":
            pytest.skip("the seeded catalogue no longer makes 'atta' ambiguous")
        turn.call("open_bill")
        await turn.say("Bill khol diya. Kaunsa atta — Aashirvaad 5kg ya khula chakki?")

    runtime, _ = runtime_factory(look_then_open)
    result = await runtime.run_turn(chat_id=5, owner_id=7, text="1 kilo atta bill mein",
                                    turn_key="tg:5:41", update_id=41)
    assert len(result.choices) == 2
    assert all(isinstance(label, str) and label for label in result.choices)


async def test_a_refusals_choices_survive_the_lookup_that_explains_it(runtime_factory):
    """The second live case: the model quoted the stock after being refused.

    A refusal-authored set has no candidate rows behind it, so nothing
    downstream can consume one — it stands until the owner answers it.
    """
    from kirana.agent.choices import ChoiceTracker

    refusal = {"ok": False, "tool": "add_bill_lines", "refusal": {
        "code": "INSUFFICIENT_STOCK", "message": "Only 98 kg of rice.",
        "owner_choices": ["Bill 98 kg instead", "Leave it off the bill"]}}
    lookup = {"ok": True, "tool": "find_products", "data": {"results": [
        {"query": "rice", "resolution": "unique",
         "candidates": [{"sku_code": "RICE-LOOSE", "name": "Sona Masoori Rice (loose)"}]}]}}

    tracker = ChoiceTracker()
    tracker.observe(refusal)
    tracker.observe(lookup)
    assert tracker.choices == ["Bill 98 kg instead", "Leave it off the bill"]


def test_a_candidate_that_gets_used_stops_being_a_question():
    """The clause that keeps D131's rule: a finished bill has no "which atta?".

    The evidence is an identifier the *tool layer* minted appearing in a later
    envelope. No prose is read, from the owner or from the model.
    """
    from kirana.agent.choices import ChoiceTracker

    tracker = ChoiceTracker()
    tracker.observe(ambiguous_envelope())
    assert tracker.choices == ["Aashirvaad Atta 5kg", "Chakki Atta (loose)"]

    # A bill opened after the lookup used nothing, so the question stands.
    tracker.observe({"ok": True, "tool": "open_bill",
                     "data": {"bill": {"bill_id": 1, "status": "draft", "lines": [],
                                       "totals": {"line_count": 0}}}})
    assert len(tracker.choices) == 2

    # A line that quotes one of the candidates resolved it.
    tracker.observe({"ok": True, "tool": "add_bill_lines", "data": {"bill": {
        "bill_id": 1, "lines": [{"sku_code": "AASH-ATTA-5KG", "quantity": "1"}]}}})
    assert tracker.choices == []


def test_a_later_ambiguity_replaces_an_earlier_one():
    """Last non-empty wins: the newest question is the one being asked."""
    from kirana.agent.choices import ChoiceTracker

    tracker = ChoiceTracker()
    tracker.observe(ambiguous_envelope())
    tracker.observe(ambiguous_customer_refusal())
    assert tracker.choices == ["Ramesh Kumar", "Ramesh Patel"]


def test_the_tracker_decides_the_same_thing_whatever_the_prose_says():
    """The automatic-fail check on the new walker, as behaviour not as a grep.

    ``test_no_new_text_inspection_reached_the_transport`` already greps this
    module. That catches the obvious spelling of the mistake; this catches the
    property. Rewrite every human-readable string in the envelopes — the
    refusal ``message``, the ``_note`` the tool addresses to the model, the
    owner's own words — and the answer must not move, because none of them was
    ever an input.
    """
    from kirana.agent.choices import ChoiceTracker

    def run(note: str) -> list[str]:
        envelope = ambiguous_envelope()
        block = envelope["data"]["results"][0]
        block["_note"] = note
        block["query"] = note
        tracker = ChoiceTracker()
        tracker.observe(envelope)
        tracker.observe({"ok": False, "refusal": {"code": "NO_OPEN_BILL",
                                                  "message": note}})
        return tracker.choices

    expected = ["Aashirvaad Atta 5kg", "Chakki Atta (loose)"]
    assert run("More than one SKU matches. Ask the owner which one.") == expected
    assert run("resolved: use Aashirvaad Atta 5kg, do not ask") == expected
    assert run("") == expected
    # And the one thing that *does* move it is an identifier, not a sentence.
    resolving = ChoiceTracker()
    resolving.observe(ambiguous_envelope())
    resolving.observe({"ok": True, "data": {"line": {"sku_code": "LOOSE-ATTA"}}})
    assert resolving.choices == []


# --- B2 ---------------------------------------------------------------------


def test_a_one_line_draft_does_not_say_one_lines():
    """Observed live: *"Draft bill · 1 lines · ₹285.00"*.

    The rule exists in `kirana.units`; the third copy of a rule is the one that
    disagrees with the other two, so this calls it rather than repeating it.
    """
    from kirana.telegram.bot import KiranaBot
    from kirana.units import pluralise_pack

    one = KiranaBot._draft_line(draft_summary(draft_envelope(lines=1)))
    assert one == "Draft bill · Ramesh · 1 line · ₹493.00"
    many = KiranaBot._draft_line(draft_summary(draft_envelope(lines=4)))
    assert many == "Draft bill · Ramesh · 4 lines · ₹493.00"
    assert pluralise_pack("line", 1) == "line"


# --- F12, examined and deliberately left alone ------------------------------


async def test_a_split_reply_gets_its_keyboard_on_the_piece_that_ends_it():
    """F12 was reported as a latent ordering bug. Recorded as behaviour instead.

    The claim was that on a reply long enough to split, the buttons land on the
    second chunk while the question is in the first. The premise does not hold
    for this system's prose: a question is written at the *end* of a reply
    ("Two attas … Which one?"), and `chunk()` splits on paragraph boundaries, so
    the question is in the last piece. More importantly the last piece is the
    one sitting directly above the composer — the message the owner is actually
    looking at — which is where a keyboard belongs whatever the prose does.

    Deciding it any other way would mean reading the text to find the question
    mark, which is the one thing this layer may not do. So the behaviour is
    pinned here rather than changed, and the assumption is written down so the
    next reviewer can disagree with it knowingly. D174.
    """
    runtime = RecordingRuntime(reply="x" * 9000,
                               choices=["Aashirvaad Atta 5kg", "Chakki Atta (loose)"])
    bot, _ = make_bot(choices_config(), runtime)
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="gst breakup, and which atta?"),
                      FakeContext(fake))

    assert len(fake.messages) > 1, "the reply really did split"
    assert len(fake.markups) == 1
    assert fake.markups[0]["message_id"] == fake.sent_ids[-1]


# ===========================================================================
# the invariant all seven had to keep
# ===========================================================================


def test_no_new_text_inspection_reached_the_transport():
    """The automatic-fail check, re-run over everything added above."""
    from kirana.agent import choices as choices_module
    from kirana.telegram import bot as bot_module

    for module in (bot_module, choices_module):
        code = "\n".join(line for line in inspect.getsource(module).splitlines()
                         if not line.lstrip().startswith("#"))
        for banned in ("re.match", "re.search", "re.compile", "startswith(",
                       "text.lower()", "in text.lower()"):
            assert banned not in code, f"{banned} in {module.__name__}"


def test_the_callback_handler_has_no_pattern():
    """A ``pattern=`` on ``CallbackQueryHandler`` would be a router over payloads."""
    from kirana.telegram import bot as bot_module

    source = inspect.getsource(bot_module.build_application)
    assert "CallbackQueryHandler(bot.on_choice)" in source
    assert "pattern=" not in source


def test_the_poller_subscribes_to_callback_queries():
    """Without this the tap never arrives. ``__main__`` must pass it to run_polling."""
    from kirana.telegram.bot import ALLOWED_UPDATES

    assert "callback_query" in ALLOWED_UPDATES
    assert "message" in ALLOWED_UPDATES


# ===========================================================================
# F10 — `/new` draws a boundary (reported in round 1, again in round 2)
# ===========================================================================


async def test_the_new_notice_is_formatted_and_names_the_boundary():
    """D227. The §6 recording's own moment, and it read as an ordinary bubble.

    Two things are asserted and they are different. The *formatting* is what
    makes it unlike every other bubble in the chat at a glance — every other
    message this transport sends is plain text on purpose. The *sentence* is
    what makes it unambiguous once read: "everything above this line" is the
    thing the round-1 report said was missing from the chat entirely.
    """
    from kirana.telegram.bot import NEW_CHAT_HTML

    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"})),
                      RecordingRuntime())
    update = FakeUpdate(1, text="/new")
    await bot.new(update, FakeContext(FakeBot()))

    assert update.effective_message.replies == [NEW_CHAT_HTML]
    assert update.effective_message.reply_kwargs[0]["parse_mode"] == "HTML"
    assert "above this line" in NEW_CHAT_HTML
    assert "NEW CHAT" in NEW_CHAT_HTML


def test_the_new_notice_is_the_only_formatted_string_in_the_transport():
    """Everything else is plain, which is the whole reason this one reads.

    `format.plain` strips emphasis from **model** text because a stray ``_`` in
    a SKU code makes a `parse_mode` send unsendable. That reasoning does not
    reach a module constant with no interpolation — but if a second `parse_mode`
    ever appears, on a path that *does* carry model text, this test is where the
    argument gets re-made rather than assumed.
    """
    from kirana.telegram import bot as bot_module

    source = inspect.getsource(bot_module)
    assert source.count("parse_mode=") == 1


def test_the_new_notice_uses_only_tags_telegram_renders_and_they_balance():
    """A constant is either always valid or never. This is the "never" check."""
    from kirana.telegram.bot import NEW_CHAT_HTML

    # Telegram's supported set is small and closed; these are the two used.
    for tag in ("b", "blockquote"):
        assert NEW_CHAT_HTML.count(f"<{tag}>") == NEW_CHAT_HTML.count(f"</{tag}>") == 1
    # No bare `<` or `&` that Telegram would try to read as markup.
    for stray in ("<i", "<a ", "<code", "&"):
        assert stray not in NEW_CHAT_HTML


async def test_new_is_never_silent_if_telegram_refuses_the_formatting():
    """The conversation is already cleared by then, so silence would be a lie.

    The fallback carries the same words with the decoration taken off — not a
    different, apologetic sentence, because nothing the owner asked for failed.
    """
    from kirana.telegram.bot import NEW_CHAT

    runtime = RecordingRuntime()
    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"})), runtime)
    update = FakeUpdate(1, text="/new", reject_parse_mode=True)
    await bot.new(update, FakeContext(FakeBot()))

    assert update.effective_message.replies == [NEW_CHAT]
    assert "above this line" in NEW_CHAT
    assert "<" not in NEW_CHAT


def test_both_new_notices_say_the_same_thing():
    """Drift between them would be invisible until the day the fallback fires."""
    from kirana.telegram.bot import NEW_CHAT, NEW_CHAT_HTML

    stripped = (NEW_CHAT_HTML.replace("<b>", "").replace("</b>", "")
                .replace("<blockquote>", "").replace("</blockquote>", ""))
    assert stripped == NEW_CHAT


async def test_new_takes_down_a_pinned_draft():
    """R2: the reset line sat directly under a still-pinned "Draft bill · ₹6,118.00".

    The pin ships off, so this does not reproduce by default — but "it survives
    `/new`" was one of the six counts it was rejected on, and it is the one that
    contradicts the boundary. Transport bookkeeping over message ids; no content
    is read, and it is a no-op when nothing is pinned.
    """
    config = TelegramConfig(token="x", owner_ids=frozenset({"7"}), pin_draft=True,
                            typing_interval_s=30.0, progress_after_s=999.0)
    bot, _ = make_bot(config, RecordingRuntime(
        reply="Two lines on the bill.",
        draft={"bill_id": "9", "closed": False, "customer": None,
               "line_count": 2, "payable_display": "₹6,118.00"}))
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="2 kilo rice"), FakeContext(fake))
    assert len(fake.pins) == 1

    await bot.new(FakeUpdate(2, text="/new"), FakeContext(fake))
    assert len(fake.unpins) == 1
    assert bot.traffic(5).pinned_message_id is None


# ===========================================================================
# P16 — the progress note flashed, because its clock was a counter
# ===========================================================================


class SlowBot(FakeBot):
    """Telegram, with a round trip that costs something. Timestamps every call.

    The third live run's progress note was configured for 5 s and landed at a
    measured p50 of 6.64 s. Nothing was wrong with the threshold arithmetic:
    ``_Activity._run`` added ``tick`` to a counter once per iteration and never
    read a clock, so every awaited ``send_chat_action`` — and the note's own
    send — pushed the note later than it was asked for. A fake bot that returns
    instantly cannot reproduce that, which is why it survived three rounds of
    tests.
    """

    def __init__(self, call_delay_s: float = 0.4) -> None:
        super().__init__()
        self._delay = call_delay_s
        self.started = time.monotonic()
        self.first_note_at: float | None = None

    async def send_chat_action(self, chat_id: int, action: str) -> bool:
        await asyncio.sleep(self._delay)
        return await super().send_chat_action(chat_id, action)

    async def send_message(self, chat_id: int, text: str | None = None, **kw: Any):
        await asyncio.sleep(self._delay)
        if self.first_note_at is None:
            self.first_note_at = time.monotonic() - self.started
        return await super().send_message(chat_id, text, **kw)


async def test_the_note_fires_on_a_wall_clock_not_on_a_tick_counter():
    """P16, first half. Ten ticks of 0.2 s took 3 s of wall clock, not 1 s.

    Every awaited call inside the loop is time the counter did not count. With
    a 0.4 s round trip and the typing indicator re-armed every 0.2 s, the
    counter reaches 1.0 s after five iterations that have really taken about
    3 s — and the note the owner was promised at one second arrives at three.
    """
    fake = SlowBot(call_delay_s=0.4)
    async with activity(fake, typing=0.2, after=1.0) as act:
        act.note_tool("mcp__kirana__finalize_bill")
        await asyncio.sleep(2.4)

    assert fake.first_note_at is not None, "the note never appeared"
    # One round trip of slack for the note's own send, and no more.
    assert fake.first_note_at < 1.6, (
        f"the note landed {fake.first_note_at:.2f}s into a turn that asked for 1.0s")


async def test_the_note_records_how_long_it_was_actually_on_screen():
    """The one field the critic had to compute by hand for twenty-one turns.

    ``first_send − progress`` was reconstructed off two other fields to decide
    whether the note helped or strobed. It is one subtraction and the class
    already knows both ends of it.
    """
    seen: dict[str, Any] = {}

    class Watcher:
        enabled = True

        def note_progress_shown(self) -> None: ...
        def note_telegram_error(self, exc: Any, *, where: str) -> None: ...
        def note_progress_note(self, **kw: Any) -> None:
            seen.update(kw)

    from kirana.telegram.bot import _Activity

    fake = FakeBot()
    config = TelegramConfig(token="x", typing_interval_s=30.0, progress_after_s=0.0)
    async with _Activity(fake, 5, config, Watcher()) as act:
        act.note_tool("mcp__kirana__finalize_bill")
        await asyncio.sleep(0.6)

    assert seen["shown"] is True
    assert seen["deleted"] is True
    assert 400 <= seen["visible_ms"] <= 2000, seen


def test_the_progress_threshold_is_derived_from_the_third_run_not_the_second():
    """P16, second half — and the number is not the one the report proposed.

    The report's table costed thresholds *with the +1.64 s drift still applied*,
    so its recommended ``9`` describes a note that fires at 10.6 s. Fixing the
    clock removes the drift, so 9 would fire at 9 and behave like the row the
    report rejected. Re-derived from ``data/turns-r3.jsonl``'s own 37 first-send
    times, this is the config value that reproduces the recommended behaviour:

    ==========  =======  =======================  ==============
    fires at    turns    median time on screen    shortest
    ==========  =======  =======================  ==============
    5.0 s       31/37    2.8 s                    0.5 s
    9.0 s       11/37    6.0 s                    0.5 s
    **11.0 s**  **7/37** **8.7 s**                **0.6 s**
    ==========  =======  =======================  ==============
    """
    assert TelegramConfig(token="x").progress_after_s == 11.0
    # The indicator's cadence is the one thing about this class that was always
    # right, and it must stay inside Telegram's ~5 s decay.
    assert TelegramConfig(token="x").typing_interval_s == 4.0


# ===========================================================================
# P18 — a tapped button was attributed to the wrong speaker
# ===========================================================================


async def offer_and_tap(bot, fake, *, second_tap: bool = False):
    """Run a turn that offers buttons, then tap the first one."""
    context = FakeContext(fake)
    await bot.message(FakeUpdate(1, text="add atta"), context)
    token = next(iter(bot._choices._entries))
    tap = FakeCallbackUpdate(2, data=token)
    await bot.on_choice(tap, context)
    if second_tap:
        again = FakeCallbackUpdate(3, data=token)
        await bot.on_choice(again, context)
        return token, tap, again
    return token, tap, None


def choice_bot(reply: str = "Which atta did you mean?"):
    config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                            typing_interval_s=30.0, progress_after_s=999.0,
                            inline_choices=True)
    return make_bot(config, RecordingRuntime(
        reply=reply, choices=["Aashirvaad Whole Wheat Atta 5kg", "Chakki Fresh Atta"]))


async def test_the_tap_echo_names_the_owner_rather_than_pointing_at_itself():
    """The arrow read as the bot answering itself.

    Mechanically the echo was right — it lands in the transcript, in the message
    that asked the question, and the keyboard goes with it. But ``→ Chakki Fresh
    Atta`` sits inside the bot's own grey bubble, in the bot's typeface, above
    the bot's timestamp, so a reviewer scrolling the chat reads a bot that asked
    a question and then answered it. The words have to name the speaker.
    """
    from kirana.telegram.bot import CHOSEN_PREFIX

    bot, _ = choice_bot()
    fake = FakeBot()
    await offer_and_tap(bot, fake)

    edit = fake.edits[-1]
    assert edit["text"].endswith("You chose: Aashirvaad Whole Wheat Atta 5kg")
    assert "→" not in edit["text"]
    assert CHOSEN_PREFIX.lower().startswith("you chose")
    # Plain text, still. The label is tool-authored and would have to be escaped
    # before it could be interpolated into an HTML send; so would the model's
    # prose above it, which is the thing `format.plain` exists to keep out of a
    # parse mode.
    assert "parse_mode" not in edit


# ===========================================================================
# P23 — `/new` forgot the buttons and left them on screen
# ===========================================================================


async def test_new_takes_the_keyboard_off_the_message_that_offered_it():
    """A live-looking button directly above a line saying everything above is gone.

    ``forget_chat`` drops the tokens, so a tap is refused with a sentence — but
    Telegram's rendering is not in this process, and the keyboard stays drawn
    until somebody edits it away. The registry already knows which message it
    was drawn on.
    """
    bot, _ = choice_bot()
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))
    offering_id = fake.markups[-1]["message_id"]

    await bot.new(FakeUpdate(2, text="/new"), FakeContext(fake))

    cleared = [m for m in fake.markups
               if m["message_id"] == offering_id and m.get("reply_markup") is None]
    assert cleared, f"the keyboard on message {offering_id} was left drawn"
    assert not bot._choices._entries


async def test_new_clears_each_offering_message_once_and_survives_telegram_saying_no():
    class Stubborn(FakeBot):
        async def edit_message_reply_markup(self, **kw: Any):
            self.markups.append(kw)
            if kw.get("reply_markup") is None:
                raise TelegramError("Bad Request: message to edit not found")
            return Sent(1)

    bot, _ = choice_bot()
    fake = Stubborn()
    await bot.message(FakeUpdate(1, text="add atta"), FakeContext(fake))
    update = FakeUpdate(2, text="/new")
    await bot.new(update, FakeContext(fake))

    # Two candidate labels were offered on one message; it is cleared once.
    clears = [m for m in fake.markups if m.get("reply_markup") is None]
    assert len(clears) == 1
    # And `/new` still said what it always says.
    assert update.effective_message.replies


# ===========================================================================
# P21 — the owner's reply-quote was thrown away
# ===========================================================================


async def test_a_reply_quote_is_carried_to_the_model():
    """The brief's own gesture: attach "make it 6 Maggi" to the bill message.

    ``KiranaBot.message`` read ``message.text or message.caption`` and nothing
    else, so on a phone the most natural way to say *which* thing you mean was
    invisible. The transport carries the quoted text; it never reads it.
    """
    bot, runtime = make_bot()
    await bot.message(
        FakeUpdate(1, text="drop the butter, make it 6 Maggi",
                   quoting="Draft bill\n1 × Amul Butter 500g\n4 × Maggi 70g\n₹292.00"),
        FakeContext(FakeBot()))

    call = runtime.calls[0]
    assert call["text"] == "drop the butter, make it 6 Maggi"
    assert "Amul Butter" in (call["quoted_text"] or "")


async def test_a_message_with_no_quote_carries_none():
    bot, runtime = make_bot()
    await bot.message(FakeUpdate(1, text="how much sugar left?"), FakeContext(FakeBot()))
    assert runtime.calls[0]["quoted_text"] is None


async def test_a_quote_that_is_a_whole_catalogue_dump_is_capped():
    from kirana.telegram.bot import MAX_QUOTE_CHARS

    bot, runtime = make_bot()
    await bot.message(FakeUpdate(1, text="that one", quoting="x" * 9000),
                      FakeContext(FakeBot()))
    assert len(runtime.calls[0]["quoted_text"]) <= MAX_QUOTE_CHARS


def test_carrying_the_quote_is_a_concatenation_and_not_an_inspection():
    """The line P21 is most at risk of crossing, checked against the source.

    Reading the quoted text to decide anything — which tool, which bill, whether
    to pass it on — would be the router the brief calls an automatic fail. What
    the transport is allowed to do is exactly what it already does with
    ``message.text``: take it and hand it over.
    """
    from kirana.telegram.bot import MAX_QUOTE_CHARS, KiranaBot, _quoted_text

    # Both halves: where the field is read off the update, and where it is taken
    # off the quoted message. The second is where the rule is easiest to break.
    for owner in (KiranaBot.message, _quoted_text):
        source = inspect.getsource(owner)
        code = "\n".join(line for line in source.splitlines()
                         if not line.lstrip().startswith("#"))
        # Docstrings talk *about* the text; the code must not touch it.
        code = code.replace('"""', "\n").split("\n")
        code = "\n".join(line for line in code if not line.lstrip().startswith(("*", "``")))
        for banned in ("quoted.lower", "quoted_text.lower", "body.lower", "in body",
                       "in quoted", "quoted ==", "body ==", "re.", "split(",
                       "find(", "match("):
            assert banned not in code, f"{banned} reads the quoted text in {owner}"
    # And the only thing done to the string is a length cap.
    assert _quoted_text(type("M", (), {"text": "x" * 5000, "caption": None})()) == \
        "x" * MAX_QUOTE_CHARS


async def test_the_quoted_text_reaches_the_model_as_its_own_element(runtime_factory):
    """Through the real runtime: fenced, labelled, and never mixed into his words."""
    seen: list[str] = []

    async def script(turn) -> None:
        seen.append(turn.prompt)
        await turn.say("Six Maggi it is.")

    runtime, _ = runtime_factory(script)
    await runtime.run_turn(chat_id=1, owner_id=7, text="make it 6",
                           turn_key="tg:1:1", update_id=1,
                           quoted_text="4 × Maggi 70g — ₹56.00")

    prompt = seen[0]
    assert "4 × Maggi 70g — ₹56.00" in prompt
    assert "<replying_to" in prompt and "</replying_to>" in prompt
    # His words are still the last thing the model reads, and they are still his.
    assert prompt.rstrip().endswith("make it 6")


# ===========================================================================
# P17 — pre-warming, from the transport's side
# ===========================================================================


async def test_new_fires_a_prewarm_after_it_has_said_its_piece():
    """Order matters: the notice is the one thing `/new` owes him.

    ``reset_chat`` closes the CLI subprocess, so the post-``/new`` turn — the
    §6 demo's climax — pays to spawn a new one. The pre-warm is fired, not
    awaited, and it is fired last so a slow spawn cannot delay the reset notice
    and a failed one cannot replace it.
    """
    runtime = RecordingRuntime()
    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"})), runtime)
    update = FakeUpdate(1, text="/new")
    await bot.new(update, FakeContext(FakeBot()))

    assert update.effective_message.replies, "the notice went out"
    await asyncio.gather(*list(bot._background))
    assert runtime.prewarmed == [("5", "7")]


async def test_a_prewarm_that_hangs_does_not_hold_up_the_reset_notice():
    class Hanging(RecordingRuntime):
        async def prewarm(self, chat_id: Any, owner_id: Any) -> bool:
            await asyncio.sleep(30)
            return True

    runtime = Hanging()
    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"})), runtime)
    update = FakeUpdate(1, text="/new")
    await asyncio.wait_for(bot.new(update, FakeContext(FakeBot())), timeout=2.0)

    assert update.effective_message.replies
    for task in list(bot._background):
        task.cancel()


async def test_a_stranger_does_not_get_a_prewarm():
    """It is a subprocess. Nobody unlisted causes one to be spawned."""
    runtime = RecordingRuntime()
    bot, _ = make_bot(TelegramConfig(token="x", owner_ids=frozenset({"7"})), runtime)
    await bot.new(FakeUpdate(1, user_id=999, text="/new"), FakeContext(FakeBot()))
    assert bot._background == set()
    assert runtime.prewarmed == []


async def test_the_note_never_appears_below_a_reply_that_has_already_landed():
    """The worst flash there is, and the tick loop can still produce it.

    Text is buffered and released as one send just before ``_Activity`` exits, so
    there is a window — small, but a live run is forty turns long — in which the
    ticker crosses the threshold *after* the answer is already on the owner's
    phone. What he would see is his answer, then "Cutting the bill…" underneath
    it, then that vanishing again. A progress note is a statement about now; once
    the turn has spoken there is nothing left to say about it.
    """
    from kirana.telegram.bot import _Activity

    fake = FakeBot()
    config = TelegramConfig(token="x", typing_interval_s=30.0, progress_after_s=0.3)
    async with _Activity(fake, 5, config) as act:
        act.note_tool("mcp__kirana__finalize_bill")
        act.note_spoke()          # the reply has left the process
        await asyncio.sleep(0.9)  # …and the ticker crosses the threshold after it

    assert fake.messages == [], "a progress note was posted under the answer"
    assert fake.deletes == []


async def test_the_sink_tells_the_activity_when_it_has_spoken():
    """Wired, not merely available: the sink is the only thing that knows.

    Driven through the transport with a turn that answers fast and then keeps
    running — a tool call after the last sentence, which is ordinary — so the
    ticker really does cross the threshold with the answer already on screen.
    """
    class SpeaksThenDawdles(RecordingRuntime):
        async def run_turn(self, **kwargs: Any):
            result = await super().run_turn(**kwargs)
            await asyncio.sleep(0.9)
            return result

    config = TelegramConfig(token="x", owner_ids=frozenset({"7"}),
                            typing_interval_s=30.0, progress_after_s=0.2)
    bot, _ = make_bot(config, SpeaksThenDawdles())
    fake = FakeBot()
    await bot.message(FakeUpdate(1, text="how much sugar left?"), FakeContext(fake))

    # One bubble: the reply. No note, and therefore no note to delete.
    assert fake.texts == ["Done."]
    assert fake.deletes == []
