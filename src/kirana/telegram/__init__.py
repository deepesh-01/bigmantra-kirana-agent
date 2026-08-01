"""Telegram transport. The chat is the entire interface — there is no other one.

``bot.py``    handlers, allow-list, typing indicator, documents. No intent routing.
``format.py`` splitting a reply to fit Telegram's message limit.

Absolute imports mean ``from telegram import Update`` inside this package still
resolves to python-telegram-bot, not to this module.
"""

from __future__ import annotations

from .bot import KiranaBot, build_application
from .format import TELEGRAM_MAX_CHARS, chunk

__all__ = ["TELEGRAM_MAX_CHARS", "KiranaBot", "build_application", "chunk"]
