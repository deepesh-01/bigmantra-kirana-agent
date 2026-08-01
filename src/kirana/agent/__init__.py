"""The agent harness: the Claude Agent SDK control loop and everything framing it.

Read in this order:

``prompt.py``       what the model is told, and — more importantly — what it is not.
``config.py``       every environment variable, in one dataclass.
``conversation.py`` the thin seam over ``ClaudeSDKClient``. The loop lives inside it.
``store.py``        durable transport state: update claims and session ids.
``runtime.py``      one turn, from claim to reply.
``console.py``      the same runtime, driven from a terminal. The tests use this.
"""

from __future__ import annotations

from .config import AgentConfig, TelegramConfig, load_dotenv_if_present
from .console import ConsoleSession, run_console
from .conversation import Conversation, TurnOutcome, TurnSink
from .prompt import SYSTEM_PROMPT, build_system_prompt, store_context_block
from .runtime import AgentRuntime, TurnResult
from .store import TransportStore

__all__ = [
    "SYSTEM_PROMPT",
    "AgentConfig",
    "AgentRuntime",
    "ConsoleSession",
    "Conversation",
    "TelegramConfig",
    "TransportStore",
    "TurnOutcome",
    "TurnResult",
    "TurnSink",
    "build_system_prompt",
    "load_dotenv_if_present",
    "run_console",
    "store_context_block",
]
