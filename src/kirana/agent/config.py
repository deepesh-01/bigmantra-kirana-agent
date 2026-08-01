"""Everything the harness reads from the environment, in one place.

Nothing below this module reads ``os.environ`` for configuration, so a test can
construct a :class:`AgentConfig` directly and know it has covered every knob.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..db import DEFAULT_DB_PATH

__all__ = [
    "AgentConfig",
    "TelegramConfig",
    "load_dotenv_if_present",
    "resolve_cli_path",
]

log = logging.getLogger(__name__)

#: Built-in Claude Code tools are switched off wholesale (``tools=[]``). This
#: list is the belt to that pair of braces: even if a future SDK re-introduces a
#: built-in by another route, it is named as disallowed. A shop agent has no
#: business touching a filesystem or a shell.
BLOCKED_BUILTINS = (
    "Bash", "BashOutput", "KillShell", "Read", "Write", "Edit", "NotebookEdit",
    "Glob", "Grep", "WebFetch", "WebSearch", "Task", "TodoWrite", "Skill",
    "SlashCommand", "ExitPlanMode",
)


def load_dotenv_if_present() -> None:
    """Load ``.env`` if python-dotenv is installed and a file exists.

    Real environment variables always win: a deploy sets them directly and must
    not be overridden by a ``.env`` that got baked into an image by accident.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - dotenv is a declared dependency
        return
    load_dotenv(override=False)


def _env(*names: str, default: str | None = None) -> str | None:
    """First of ``names`` that is set, warning loudly about the older spellings.

    Two variables were in circulation before this module existed
    (``KIRANA_ARTIFACT_DIR``, ``KIRANA_MAX_TURNS``). Silently ignoring one is the
    worst outcome — the owner edits a value, nothing changes, and there is
    nothing to see. Silently *accepting* both is only a little better, because
    the two spellings then drift apart. So: accept, and say so.
    """
    for index, name in enumerate(names):
        value = os.environ.get(name)
        if value:
            if index:
                log.warning("%s is the old name for %s; rename it in your .env",
                            name, names[0])
            return value
    return default


def _int(*names: str, default: int) -> int:
    """Same, coerced. A value that is not a number falls back loudly."""
    raw = _env(*names)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r is not an integer; using %d", names[0], raw, default)
        return default


#: Everything a human plausibly types meaning "on". Anything else — including a
#: typo — is off, because every flag these read is a UI experiment and the safe
#: reading of an unparseable value is "do not change the shop's chat".
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off", ""})


def _bool(*names: str, default: bool) -> bool:
    raw = (_env(*names) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return default if raw == "" else False
    log.warning("%s=%r is not a yes/no value; using %s", names[0], raw, default)
    return default


@dataclass(frozen=True)
class AgentConfig:
    """How the model is driven."""

    db_path: Path = Path(DEFAULT_DB_PATH)
    artifacts_dir: Path = Path("data/artifacts")

    #: ``None`` lets the CLI pick its default model, which is the right
    #: behaviour when a model alias is retired between now and review.
    model: str | None = None
    max_turns: int = 24

    #: Wall-clock ceiling for one owner message. A turn that chains a dozen tool
    #: calls is normal; a turn that never returns is a hung Telegram reply, and
    #: the owner deserves an honest sentence instead of silence.
    turn_timeout_s: float = 240.0

    #: How long a turn must **already** have been running before assistant text
    #: written between two tool calls is released to the owner mid-turn.
    #:
    #: The first live run showed why this needs a threshold rather than a
    #: policy. Text that lands before a tool call is sometimes addressed to the
    #: owner ("Maggi stays at 6, adding Tata Salt.") and sometimes scratchpad
    #: ("Owner explicitly said …— that's AASH-ATTA-5KG, matches default too.").
    #: Nothing in the transport may tell them apart, because telling them apart
    #: means reading the text. So the tie was broken on the clock: hold by
    #: default, and release on a turn slow enough that any sentence beats
    #: silence.
    #:
    #: **The second live run retired that escape hatch, and the default is now
    #: "never".** Two measurements decided it. The release fired on 13 of 41
    #: turns — p90 had risen to 12.4 s, so 8 s was not the rare path it was
    #: designed against — and what it released was exactly what it exists to
    #: suppress: *"cost/margin ke liye find_products se pull karta hoon —
    #: list_catalogue mein wo fields nahi aate"*. Meanwhile the risk it insures
    #: against did not materialise once: the typing indicator was continuously
    #: visible on all 41 turns including a 20.8 s one, and the progress note
    #: names the current step in the shop's language and is now taken down when
    #: the turn ends. Two mechanisms already cover "the owner thinks it died",
    #: and neither can leak a tool name.
    #:
    #: The knob stays because the mechanism is sound and the measurement is of
    #: *this* shop on *this* model. ``0`` releases before every tool call (the
    #: pre-P1 behaviour), a positive value restores the threshold, and a
    #: negative value — the default — never releases early.
    narrate_after_s: float = -1.0

    #: Where the CLI subprocess runs. Deliberately *not* the repository: the
    #: shop agent has no reason to see this source tree.
    cwd: Path | None = None

    #: Explicit path to the ``claude`` binary. Unset locally (it is on PATH);
    #: set in the container, where PATH is minimal. See ``docs/HARNESS.md``.
    cli_path: str | None = None

    #: Extra environment for the CLI subprocess — this is how ``ANTHROPIC_API_KEY``
    #: and ``CLAUDE_CONFIG_DIR`` reach it in a deploy.
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> AgentConfig:
        db = Path(os.environ.get("KIRANA_DB_PATH") or DEFAULT_DB_PATH).expanduser()
        artifacts = Path(
            _env("KIRANA_ARTIFACTS_DIR", "KIRANA_ARTIFACT_DIR", default="data/artifacts")
        ).expanduser()

        cwd_raw = os.environ.get("KIRANA_AGENT_CWD")
        cwd = Path(cwd_raw).expanduser() if cwd_raw else db.parent / "agent-cwd"

        env: dict[str, str] = {}
        for key in ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL",
                    "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                    "CLAUDE_CODE_USE_VERTEX", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
            value = os.environ.get(key)
            if value:
                env[key] = value

        return cls(
            db_path=db,
            artifacts_dir=artifacts,
            model=os.environ.get("KIRANA_AGENT_MODEL") or None,
            max_turns=_int("KIRANA_AGENT_MAX_TURNS", "KIRANA_MAX_TURNS", default=24),
            turn_timeout_s=float(_int("KIRANA_TURN_TIMEOUT_S", default=240)),
            narrate_after_s=float(_int("KIRANA_NARRATE_AFTER_S", default=-1)),
            cwd=cwd,
            cli_path=os.environ.get("KIRANA_CLAUDE_CLI_PATH") or None,
            env=env,
        )


def resolve_cli_path(configured: str | None = None) -> tuple[str, str]:
    """The ``claude`` binary that will *actually* be used, and how it was found.

    ``--check`` used to print ``shutil.which("claude")``, which on this machine
    is ``~/.local/bin/claude`` — and the runtime then used a different binary,
    the one bundled inside the ``claude-agent-sdk`` wheel in ``.venv``. Harmless
    until it is not: the deployment section of ``docs/HARNESS.md`` turns on which
    binary runs (glibc vs musl, no Node in the image), so a check that reports
    the wrong one is worse than no check.

    So this mirrors ``SubprocessCLITransport._find_cli`` in the installed SDK,
    which prefers the bundled binary over ``PATH``. Read off the package rather
    than assumed; if a future SDK changes the order this will drift, which is why
    it returns the *reason* alongside the path and a test pins the order.
    """
    if configured:
        return configured, "KIRANA_CLAUDE_CLI_PATH"

    try:
        import claude_agent_sdk

        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        if bundled.is_file():
            return str(bundled), "bundled in the claude-agent-sdk wheel"
    except ImportError:  # pragma: no cover - the SDK is a declared dependency
        pass

    import shutil

    found = shutil.which("claude")
    if found:
        return found, "PATH"

    # The SDK's own fallback list, in its order.
    for candidate in (
        Path.home() / ".npm-global/bin/claude",
        Path("/usr/local/bin/claude"),
        Path.home() / ".local/bin/claude",
        Path.home() / "node_modules/.bin/claude",
        Path.home() / ".yarn/bin/claude",
        Path.home() / ".claude/local/claude",
    ):
        if candidate.is_file():
            return str(candidate), "SDK fallback location"

    return "NOT FOUND — set KIRANA_CLAUDE_CLI_PATH", "nowhere"


@dataclass(frozen=True)
class TelegramConfig:
    """How the transport is driven."""

    token: str
    #: Telegram *user* ids permitted to operate the shop. Empty means anybody,
    #: which is a development convenience the bot shouts about on startup.
    owner_ids: frozenset[str] = frozenset()
    #: Seconds between typing indicators while a turn is running. Inside
    #: Telegram's ~5 s decay, and measured continuously visible on every turn of
    #: the live run. Do not raise it past 5.0.
    typing_interval_s: float = 4.0
    #: How long a turn may run before the owner gets a progress note. Dropped
    #: from 12 s to 5 s after the live run: p50 was 5.3 s and p90 9.2 s, so at
    #: 12 s the note fired on almost nothing and the slow turns it exists for
    #: were already halfway done.
    progress_after_s: float = 5.0

    #: Inline choice buttons under a reply that ended on an unresolved
    #: ambiguity. **On by default since the second live run.** That run drove
    #: them for 41 turns and found the mechanism sound — labels are
    #: self-contained catalogue rows, so a tap still reads correctly after the
    #: conversation has moved on or after `/new`; one-way doors correctly had no
    #: keyboard — but blocked on two defects, both now closed: a tap left no
    #: trace in the transcript (P10, `_echo_choice`) and buttons appeared only
    #: when the *last* tool result carried them, which from the counter looked
    #: random (P11, `ChoiceTracker`). D168, D169, D171.
    inline_choices: bool = True

    #: The running draft bill, pinned to the top of the chat and edited in
    #: place. **Off, and staying off**: the second live run measured it and the
    #: verdict is in D172. The code is kept because the measurement is worth
    #: more with the thing that produced it still runnable.
    pin_draft: bool = False

    @property
    def open_to_everyone(self) -> bool:
        return not self.owner_ids

    def is_owner(self, user_id: str | int | None) -> bool:
        if self.open_to_everyone:
            return True
        return user_id is not None and str(user_id) in self.owner_ids

    @classmethod
    def from_env(cls) -> TelegramConfig:
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        raw = os.environ.get("KIRANA_OWNER_IDS") or ""
        ids = frozenset(part.strip() for part in raw.split(",") if part.strip())
        return cls(
            token=token,
            owner_ids=ids,
            typing_interval_s=float(_int("KIRANA_TYPING_INTERVAL_S", default=4)),
            progress_after_s=float(_int("KIRANA_PROGRESS_AFTER_S", default=5)),
            inline_choices=_bool("KIRANA_INLINE_CHOICES", default=True),
            pin_draft=_bool("KIRANA_PIN_DRAFT", default=False),
        )
