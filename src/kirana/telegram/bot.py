"""Telegram long-polling transport.

**The only text this module inspects is Telegram command syntax.** ``/start``,
``/new`` and ``/help`` are matched by python-telegram-bot's own
``CommandHandler``, and each does a transport-level thing — greet, clear the
conversation, explain itself. Every other message, without exception and without
being looked at, is handed to :meth:`AgentRuntime.run_turn`. There is no keyword
match, no regex over the body, no classifier and no dispatch table deciding which
capability a message wants. The model decides, because it is the only thing here
that can.

Grep this file for ``if`` over message content and you will find the allow-list
check and nothing else.

What the transport genuinely owns
---------------------------------
* **Who is allowed to talk.** Rejected before a model call, not after one.
* **Which delivery of an update is real.** The claim happens in the runtime, but
  the identity — ``tg:<chat_id>:<update_id>`` — is minted here, because
  ``update_id`` is a transport fact.
* **Making a slow turn legible.** Typing indicator, and one honest note if the
  turn runs long.
* **Getting bytes out.** 4096-character splitting, and PDFs and decks as
  documents.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from pathlib import Path
from typing import Any, Self

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from ..agent.config import TelegramConfig
from ..agent.runtime import AgentRuntime, TurnResult
from .format import chunk

__all__ = ["KiranaBot", "build_application"]

log = logging.getLogger(__name__)


WELCOME = (
    "Kirana counter, ready.\n\n"
    "Just talk normally — “50 packets Maggi came in, cost ₹12, MRP ₹14”, "
    "“bill: 2kg sugar, 4 Maggi, UPI”, “how much sugar left?”, "
    "“Ramesh paid ₹300”, “today's sales”, “send that bill as PDF”.\n\n"
    "/new starts a fresh conversation. Your stock, khata, bills and standing "
    "preferences are not touched by it."
)

NEW_CHAT = (
    "New chat. I have forgotten what we were talking about.\n"
    "Stock, khata, bills and your standing preferences are all still there — "
    "those live in the shop's books, not in the conversation."
)

NOT_OWNER = "This bot is not open to you."

WORKING_NOTE = "Working on it…"


class TelegramSink:
    """Pushes assistant text to the chat the moment the model finishes a thought."""

    def __init__(self, bot: Any, chat_id: int, reply_to: int | None = None) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._reply_to = reply_to
        self.tools: list[str] = []

    async def on_text(self, text: str) -> None:
        for piece in chunk(text):
            try:
                await self._bot.send_message(
                    chat_id=self._chat_id, text=piece,
                    reply_to_message_id=self._reply_to,
                    allow_sending_without_reply=True,
                )
            except TelegramError:
                log.exception("chat %s: could not send a reply chunk", self._chat_id)
            self._reply_to = None  # only the first piece quotes the owner's message

    async def on_tool(self, tool_name: str) -> None:
        self.tools.append(tool_name)


class _Activity:
    """Typing indicator, plus one honest note if the turn runs long.

    Telegram clears "typing…" after about five seconds, so it has to be re-sent.
    A tool-chaining turn — look up four products, open a bill, add lines, price
    it, finalise — routinely runs past that, and a bot that shows nothing during
    it looks dead.
    """

    def __init__(self, bot: Any, chat_id: int, config: TelegramConfig) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._config = config
        self._task: asyncio.Task | None = None

    async def _run(self) -> None:
        elapsed = 0.0
        noted = False
        while True:
            with contextlib.suppress(TelegramError):
                await self._bot.send_chat_action(self._chat_id, ChatAction.TYPING)
            await asyncio.sleep(self._config.typing_interval_s)
            elapsed += self._config.typing_interval_s
            if not noted and elapsed >= self._config.progress_after_s:
                noted = True
                with contextlib.suppress(TelegramError):
                    await self._bot.send_message(self._chat_id, WORKING_NOTE)

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class KiranaBot:
    """Handlers. Holds the runtime and the allow-list, and nothing about the shop."""

    def __init__(self, runtime: AgentRuntime, config: TelegramConfig) -> None:
        self.runtime = runtime
        self.config = config

    # -- authorisation -----------------------------------------------------

    async def _authorised(self, update: Update) -> tuple[bool, str | None]:
        """The Telegram *user* id, or a refusal.

        Identity is the user, not the chat. A group chat has its own id and the
        owner's preferences are his, so keying anything durable off the chat id
        would make his defaults vanish the moment he messaged from a group —
        which is exactly the bug that shows up live during a review. The chat id
        scopes the *conversation*; the user id scopes the *shop*.
        """
        user = update.effective_user
        user_id = str(user.id) if user else None
        if self.config.is_owner(user_id):
            return True, user_id
        log.warning("refused chat %s from user %s (%s)",
                    update.effective_chat.id if update.effective_chat else "?",
                    user_id, user.username if user else "?")
        if update.effective_message is not None:
            with contextlib.suppress(TelegramError):
                await update.effective_message.reply_text(NOT_OWNER)
        return False, user_id

    # -- commands (transport-level only) -----------------------------------

    async def start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, _owner = await self._authorised(update)
        if not allowed or update.effective_message is None:
            return
        await update.effective_message.reply_text(WELCOME)

    async def new(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, _owner = await self._authorised(update)
        if not allowed or update.effective_chat is None:
            return
        await self.runtime.reset_chat(update.effective_chat.id)
        if update.effective_message is not None:
            await update.effective_message.reply_text(NEW_CHAT)

    # -- everything else ---------------------------------------------------

    async def message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        allowed, owner_id = await self._authorised(update)
        if not allowed:
            return

        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None or not (message.text or message.caption):
            return

        text = message.text or message.caption or ""
        # The idempotency scope for the whole turn. Minted here because
        # update_id is a transport fact; consumed by every mutating tool call
        # through ToolContext.turn_key.
        turn_key = f"tg:{chat.id}:{update.update_id}"

        sink = TelegramSink(context.bot, chat.id, reply_to=message.message_id)
        async with _Activity(context.bot, chat.id, self.config):
            result = await self.runtime.run_turn(
                chat_id=chat.id,
                owner_id=owner_id or str(chat.id),
                text=text,
                turn_key=turn_key,
                source="telegram",
                update_id=update.update_id,
                sink=sink,
            )

        if result.deduped:
            # Telegram redelivered a message. Two shapes, and they are not the
            # same: one we already answered (say nothing — the owner has the
            # original reply, and a second would be a lie about work that did not
            # happen twice), and one whose turn died with the process that was
            # running it. The runtime has already put a sentence about the second
            # through the sink; either way there is nothing more to attach.
            log.info("chat %s: no reply generated for %s (%s)",
                     chat.id, turn_key, result.dedupe_reason)
            return

        await self._send_artifacts(context.bot, chat.id, result)

    async def _send_artifacts(self, bot: Any, chat_id: int, result: TurnResult) -> None:
        for path in AgentRuntime.artifact_paths(result):
            try:
                # Read off the event loop: a deck with charts is a few hundred
                # kilobytes, and blocking the loop stalls every other chat.
                payload = await asyncio.to_thread(Path(path).read_bytes)
                await bot.send_document(chat_id=chat_id, document=payload,
                                        filename=path.name)
            except (TelegramError, OSError):
                log.exception("chat %s: could not send %s", chat_id, path)
                with contextlib.suppress(TelegramError):
                    await bot.send_message(
                        chat_id,
                        f"The file {html.escape(path.name)} was generated but Telegram "
                        "would not take it. It is saved on the shop's disk.",
                    )

    # -- last line of defence ---------------------------------------------

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Anything that escaped a handler. The process keeps polling regardless."""
        log.exception("unhandled error while processing %r", update,
                      exc_info=context.error)
        chat_id = None
        if isinstance(update, Update) and update.effective_chat is not None:
            chat_id = update.effective_chat.id
        if chat_id is None:
            return
        with contextlib.suppress(TelegramError):
            await context.bot.send_message(
                chat_id,
                "Something went wrong on my side and I could not finish that. "
                "I am still running — ask me to check the current state before retrying.",
            )


def build_application(runtime: AgentRuntime, config: TelegramConfig) -> Application:
    """Wire the handlers. Three commands, one catch-all, one error handler."""
    if not config.token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Get one from @BotFather and put it in .env, "
            "or run `python -m kirana --console` to drive the same agent from a terminal."
        )

    bot = KiranaBot(runtime, config)

    async def _shutdown(_: Application) -> None:
        await runtime.aclose()

    app = (
        Application.builder()
        .token(config.token)
        # Two chats — or the owner and his son at two tills — must not queue
        # behind one another. Turns within a *single* chat still serialise, on a
        # per-chat lock in the runtime, because the second message in a chat is
        # usually about the bill the first one opened.
        .concurrent_updates(True)
        .post_shutdown(_shutdown)
        .build()
    )

    app.add_handler(CommandHandler(["start", "help"], bot.start))
    app.add_handler(CommandHandler("new", bot.new))
    # Everything that is not one of those three commands. No inspection, no
    # routing: straight to the model with the tools attached.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.message))
    app.add_error_handler(bot.on_error)
    return app
