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
    "CONSOLE_EXPORTER_REFUSED",
    "DEFAULT_MODEL",
    "OTEL_PASSTHROUGH",
    "AgentConfig",
    "TelegramConfig",
    "TurnLogConfig",
    "load_dotenv_if_present",
    "resolve_cli_path",
    "telemetry_env",
]

log = logging.getLogger(__name__)

#: The model the shop runs on, named in one place so the dataclass default and
#: the environment fallback cannot drift apart. Every rate in
#: ``docs/HARNESS.md`` §10 was measured against this string; change it and the
#: numbers describe a bot that no longer exists. ``KIRANA_AGENT_MODEL``
#: overrides it for a deliberate comparison.
DEFAULT_MODEL = "claude-sonnet-5"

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


def _float(*names: str, default: float) -> float:
    """Same again, for a threshold that is genuinely fractional.

    ``progress_after_s`` was read through :func:`_int`, so ``10.5`` in a ``.env``
    fell back to the default *silently as far as the operator is concerned* — the
    warning names it, but the value he typed simply did not apply. A note timing
    is exactly the knob somebody tunes in half-seconds.
    """
    raw = _env(*names)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s=%r is not a number; using %s", names[0], raw, default)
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
class TurnLogConfig:
    """Where the structured turn log goes, and whether it carries message text.

    Off unless ``KIRANA_TURNLOG`` names a file. That is deliberate: a normal run
    of this bot should cost nothing for an instrument nobody is reading, and a
    log that is always on is a log that is never looked at.
    """

    #: JSONL file, appended to. ``None`` — the default — means no log at all.
    path: Path | None = None

    #: Whether the owner's message and the model's reply go into the record.
    #: **Default off.** Structure — codes, counts, durations — diagnoses every
    #: defect the last three live rounds produced, and none of it is the shop's
    #: business data. Turning this on is a decision to keep a transcript of a
    #: real shop's chat on disk, so it is a separate switch with a separate name
    #: and it is documented as being for a disposable shop. Same discipline the
    #: CLI's own ``OTEL_LOG_USER_PROMPTS`` uses.
    include_text: bool = False

    @property
    def enabled(self) -> bool:
        return self.path is not None

    @classmethod
    def from_env(cls) -> TurnLogConfig:
        raw = (os.environ.get("KIRANA_TURNLOG") or "").strip()
        return cls(
            path=Path(raw).expanduser() if raw else None,
            include_text=_bool("KIRANA_TURNLOG_TEXT", default=False),
        )


# ---------------------------------------------------------------------------
# layer 2 — the CLI's own OpenTelemetry, which is environment and nothing else
# ---------------------------------------------------------------------------

#: The Agent SDK emits no telemetry of its own; the ``claude`` CLI it spawns
#: does, and it is configured entirely by environment variables. The SDK merges
#: ``ClaudeAgentOptions.env`` **on top of** the inherited environment, so on this
#: harness a variable exported in the shell already reaches the CLI without any
#: code. What this list is for is the two things inheritance does not give:
#:
#: 1. a single place a reader can see which variables are in play, and a
#:    ``--check`` line that says whether telemetry is on and where it points;
#: 2. the console-exporter guard below, which needs to *override* an inherited
#:    value rather than merely decline to set one.
#:
#: Names are taken from https://code.claude.com/docs/en/agent-sdk/observability
#: (read 2026-08-02). Note ``OTEL_METRIC_EXPORT_INTERVAL`` is singular and
#: ``OTEL_LOGS_EXPORT_INTERVAL``/``OTEL_TRACES_EXPORT_INTERVAL`` are plural —
#: that is the CLI's spelling, not a typo here.
OTEL_PASSTHROUGH: tuple[str, ...] = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
    "CLAUDE_CODE_OTEL_DIAG_STDERR",
    "OTEL_TRACES_EXPORTER",
    "OTEL_METRICS_EXPORTER",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_METRIC_EXPORT_INTERVAL",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_TRACES_EXPORT_INTERVAL",
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_METRICS_INCLUDE_SESSION_ID",
    # Content, all opt-in, all off unless the operator sets them. Listed so they
    # pass through when deliberately enabled and so the reader can see that the
    # default is structure-only on both layers.
    "OTEL_LOG_USER_PROMPTS",
    "OTEL_LOG_TOOL_DETAILS",
)

#: Per-signal exporter switches. Each one is a place ``console`` can appear.
_EXPORTER_VARS = ("OTEL_TRACES_EXPORTER", "OTEL_METRICS_EXPORTER", "OTEL_LOGS_EXPORTER")

CONSOLE_EXPORTER_REFUSED = (
    "%s=console was refused. The console exporter writes telemetry to stdout, and "
    "stdout is the Agent SDK's message channel — it would corrupt the transport, not "
    "just add noise. Overridden to 'none' for the CLI subprocess. Point "
    "OTEL_EXPORTER_OTLP_ENDPOINT at a local collector instead (docs/HARNESS.md §12)."
)

#: What a refused exporter is set to. ``none`` is the OpenTelemetry-standard
#: value for "no exporter for this signal", so the CLI's own configuration
#: reader handles it rather than us hoping an empty string is ignored.
_NO_EXPORTER = "none"


def telemetry_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """The OTel variables to hand the CLI, with ``console`` made impossible.

    Returns ``{}`` when telemetry is not enabled, so the normal case adds nothing
    to the subprocess environment.

    Three things happen here that a comment could not do:

    * **``console`` is overridden, not warned about.** The variable may have been
      inherited from the operator's shell, in which case declining to set it
      changes nothing — the CLI would still see it. ``env`` is merged on top of
      the inherited environment, so writing ``none`` into the returned dict is
      the only thing that actually stops it.
    * **Traces without the beta flag are silently no traces.** If an exporter is
      configured for traces and ``CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`` is unset,
      it is set here and said out loud, because the alternative is an operator
      watching an empty Phoenix and concluding the harness is broken.
    * **A service name is defaulted.** The CLI reports ``claude-code`` otherwise,
      which is indistinguishable from every other Claude Code on the collector.
    """
    env = dict(os.environ if source is None else source)
    if not _truthy(env.get("CLAUDE_CODE_ENABLE_TELEMETRY")):
        return {}

    out: dict[str, str] = {}
    for name in OTEL_PASSTHROUGH:
        value = env.get(name)
        if value:
            out[name] = value

    for name in _EXPORTER_VARS:
        if (out.get(name) or "").strip().lower() == "console":
            log.error(CONSOLE_EXPORTER_REFUSED, name)
            out[name] = _NO_EXPORTER

    traces = (out.get("OTEL_TRACES_EXPORTER") or "").strip().lower()
    if traces and traces != _NO_EXPORTER and not _truthy(
            out.get("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA")):
        log.info("OTEL_TRACES_EXPORTER=%s needs CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1; "
                 "setting it for the CLI subprocess", traces)
        out["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] = "1"

    out.setdefault("OTEL_SERVICE_NAME", "kirana-agent")
    return out


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in _TRUE


@dataclass(frozen=True)
class AgentConfig:
    """How the model is driven."""

    db_path: Path = Path(DEFAULT_DB_PATH)
    artifacts_dir: Path = Path("data/artifacts")

    #: Pinned, not left to the CLI's default, because every rate in
    #: ``docs/HARNESS.md`` §10 is a rate **for a named model** and the eval
    #: suite proved that is not cosmetic: ``document-caption-not-restated``
    #: read 8/8 on the CLI default and 0/8 on ``claude-sonnet-5`` against
    #: byte-identical ``src/``. Leaving this ``None`` meant a reviewer could
    #: deploy the repository and talk to a bot whose behaviour was never the
    #: one we measured.
    #:
    #: The cost is real and is the reason it was ``None`` before: an alias
    #: retired between now and review stops resolving. That failure is loud
    #: and one environment variable fixes it, which is the better trade than
    #: numbers that quietly describe a different bot.
    model: str | None = DEFAULT_MODEL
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
    #: and ``CLAUDE_CONFIG_DIR`` reach it in a deploy, and how the OpenTelemetry
    #: variables reach it when telemetry is switched on. See :func:`telemetry_env`.
    env: dict[str, str] = field(default_factory=dict)

    #: Layer 1 of the observability: our own structured turn log.
    turnlog: TurnLogConfig = field(default_factory=TurnLogConfig)

    @property
    def otel_on(self) -> bool:
        """Whether anything in :attr:`env` turns the CLI's telemetry on."""
        return _truthy(self.env.get("CLAUDE_CODE_ENABLE_TELEMETRY"))

    @property
    def otel_diag(self) -> bool:
        """Whether the CLI was asked to print exporter errors to stderr.

        Read by the runtime, which otherwise logs the subprocess's stderr at
        DEBUG — where a diagnostic the operator explicitly asked for would be
        invisible on a normal INFO run.
        """
        return _truthy(self.env.get("CLAUDE_CODE_OTEL_DIAG_STDERR"))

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
        # Layer 2. Empty unless CLAUDE_CODE_ENABLE_TELEMETRY is set, and never
        # containing `console` for any signal whatever the operator exported.
        env.update(telemetry_env())

        return cls(
            db_path=db,
            artifacts_dir=artifacts,
            # `or DEFAULT_MODEL`, not `or None`: an unset variable must land on
            # the same model the dataclass names, or `AgentConfig()` and
            # `AgentConfig.from_env()` would drive different bots and only one
            # of them would be the one the evals measured.
            model=os.environ.get("KIRANA_AGENT_MODEL") or DEFAULT_MODEL,
            max_turns=_int("KIRANA_AGENT_MAX_TURNS", "KIRANA_MAX_TURNS", default=24),
            turn_timeout_s=float(_int("KIRANA_TURN_TIMEOUT_S", default=240)),
            narrate_after_s=float(_int("KIRANA_NARRATE_AFTER_S", default=-1)),
            cwd=cwd,
            cli_path=os.environ.get("KIRANA_CLAUDE_CLI_PATH") or None,
            env=env,
            turnlog=TurnLogConfig.from_env(),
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
    #: How long a turn may run before the owner gets a progress note.
    #:
    #: 12 → 5 → **11**, and the last move is not a reversal. At 5 s the note
    #: fired on 20 of the third run's 37 turns and *flashed*: nine of the
    #: twenty-one appearances lasted under two seconds, seven under one, the
    #: shortest half a second. Part of that was the broken clock in
    #: :class:`~kirana.telegram.bot._Activity` (drift +1.64 s, now fixed), but
    #: only part — at a p50 first reply of 7.2 s, a 5 s threshold is a note that
    #: beats the answer to the screen by two seconds on the median turn.
    #:
    #: **Re-derived against ``data/turns-r3.jsonl``'s own 37 first-send times,
    #: with the clock fixed so the note fires when it is asked to:**
    #:
    #: ==========  =======  ==============  ========  ========
    #: threshold   fires    median visible  under 2 s  shortest
    #: ==========  =======  ==============  ========  ========
    #: 5 s         31/37    2.8 s           10        0.5 s
    #: 8 s         14/37    3.0 s            4        0.5 s
    #: 9 s         11/37    6.0 s            4        0.5 s
    #: 10 s         8/37    7.8 s            2        0.5 s
    #: **11 s**    **7/37** **8.7 s**       **1**     **0.6 s**
    #: 12 s         6/37    7.9 s            0        3.0 s
    #: ==========  =======  ==============  ========  ========
    #:
    #: The UX report proposed 9, computed with the +1.64 s drift still applied —
    #: i.e. a note that fires at 10.6 s. Fixing the clock removes the drift, so
    #: the *config value* that delivers the behaviour it recommended (7 of 37,
    #: 8.7 s median on screen) is 11, and 9 would land on the row it rejected.
    #: The cost is a turn at 10 s showing nothing but the typing indicator; that
    #: indicator has not lapsed once in three live rounds.
    progress_after_s: float = 11.0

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
            progress_after_s=_float("KIRANA_PROGRESS_AFTER_S", default=11.0),
            inline_choices=_bool("KIRANA_INLINE_CHOICES", default=True),
            pin_draft=_bool("KIRANA_PIN_DRAFT", default=False),
        )
