"""Run one case k times against a fresh shop, and keep every transcript.

Each repetition gets its own directory, its own SQLite file seeded from scratch,
its own ``AgentRuntime`` and its own conversation. Nothing carries over between
reps, so a case that mutates the shop — adding a product, cutting a bill — can be
run as many times as you like and the k results are k independent samples rather
than one sample and (k-1) follow-ups.

Reps are sequential. Wall time is dominated by model latency either way, and the
recorder attributes tool envelopes to a turn by position, which is exact only
with one turn in flight (see :mod:`tests.evals.recorder`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from kirana.__main__ import bootstrap
from kirana.agent.artifacts import caption
from kirana.agent.config import AgentConfig
from kirana.agent.console import ConsoleSession
from kirana.agent.runtime import AgentRuntime, TurnResult

from .checks import Check, Finding, TurnView, universal_findings
from .recorder import DispatchRecorder, ToolRecord

__all__ = ["CaseResult", "EvalCase", "RedExample", "RepRun", "Step", "StepRun",
           "run_case"]


@dataclass(frozen=True)
class RedExample:
    """A turn this step's checks **must** reject, with the reason it exists.

    The suite's oldest rule is that an eval which has never gone red is not
    evidence, and ``test_every_case_rejects_a_reply_that_breaks_every_rule`` is
    the floor: one reply that breaks every rule at once, fed to every step. It
    proves a step's checks are wired up. It does not prove they are the *right*
    checks — a step whose only real assertion is ``reply_is_not_empty`` passes it.

    So every case added after the first thirteen carries its own counter-example:
    the defect it was written for, in the shape it actually arrived in, asserted
    to produce a finding. Where the defect was seen live the text is verbatim
    from the transcript; where it was predicted, the ``why`` says so.

    Deterministic, free, and it runs in the ordinary suite —
    ``test_checks.py::test_every_red_example_is_rejected``.
    """

    why: str
    reply: str
    records: tuple[ToolRecord, ...] = ()
    tools: tuple[str, ...] = ()
    artifacts: tuple[dict, ...] = ()
    #: Earlier turns, for the one check that compares against them.
    history: tuple[tuple[str, str], ...] = ()

    def view(self, said: str) -> TurnView:
        return TurnView(
            said=said,
            result=TurnResult(
                chat_id="red", owner_id="7", turn_key="red",
                texts=[self.reply] if self.reply else [],
                tool_calls=[f"mcp__kirana__{name}" for name in self.tools],
                artifacts=list(self.artifacts),
            ),
            records=list(self.records),
            history=list(self.history),
        )


@dataclass(frozen=True)
class Step:
    """One owner message, and what must be true of the reply to it."""

    say: str
    checks: tuple[Check, ...] = ()
    #: ``/new`` before this message. The transport-level reset, exactly as the
    #: owner types it — conversation gone, database untouched.
    new_chat_first: bool = False
    #: Turns these checks are required to reject. See :class:`RedExample`.
    must_reject: tuple[RedExample, ...] = ()


@dataclass(frozen=True)
class EvalCase:
    id: str
    #: One line, in the terms of the live finding it comes from.
    measures: str
    steps: tuple[Step, ...]
    #: The pass rate this behaviour is *required* to reach. It encodes the
    #: requirement, not today's behaviour: a case sitting below its threshold is
    #: the point of the suite, and the number to watch is the rate, not the
    #: red/green.
    #:
    #: **Write it as a fraction, never as a rounded decimal.** The first round-4
    #: baseline printed two rows reading `2/3 · 67% · needs 67% · RED`, because
    #: ``2/3 = 0.6667`` is not ``>= 0.67``. The literal was always standing in for
    #: *"two of three"*; it now says so. Latent since the suite was written and
    #: invisible until a case landed exactly on its own threshold.
    threshold: float = 1.0


@dataclass
class StepRun:
    said: str
    reply: str
    tools: list[str] = field(default_factory=list)
    #: One entry per document the turn produced, rendered as the transport would
    #: caption it: ``invoice_pdf: INV/2026-27/00001 · ₹292.00``. Kept because
    #: ``caption_not_restated`` is unreadable without it in the transcript.
    documents: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    #: Leak/grounding findings from the scan that runs on every turn. Recorded,
    #: reported as an incidence rate, deliberately **not** part of the verdict —
    #: see ``checks.UNIVERSAL_CHECKS``.
    universal: list[Finding] = field(default_factory=list)
    seconds: float = 0.0
    #: ``TurnResult.cost_usd``, which is the **session's running total** rather
    #: than this turn's — see ``agent.turnlog.TurnRecorder``. Kept under the name
    #: the runtime gives it and summed nowhere; :meth:`RepRun.cost_usd` does the
    #: max-per-session arithmetic that number requires.
    cost_usd: float = 0.0
    session_id: str | None = None
    error: str | None = None


@dataclass
class RepRun:
    index: int
    steps: list[StepRun] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(not step.findings for step in self.steps)

    @property
    def cost_usd(self) -> float:
        """The rep's real cost: the **maximum per session**, then summed.

        ``ResultMessage.total_cost_usd`` climbs monotonically across a session
        and resets when ``/new`` starts a new one — ``agent.turnlog`` measured
        0.1626 → 0.1828 → 0.2092 for three turns that really cost about two cents
        each. Adding the column up over-reports, and it over-reports more the
        more steps a case has, which is precisely the direction round 4 moved the
        suite in: 16 of the 31 steps are now in multi-step cases.

        So: group by session id, take the last (largest) figure in each, add
        those. A case with a ``/new`` in it has two sessions and genuinely costs
        the sum of both. ``docs/HARNESS.md`` §10's earlier dollar figures were
        taken with the naive sum and are high by roughly the two multi-step cases
        it had; the correction is recorded there.
        """
        per_session: dict[str, float] = {}
        for index, step in enumerate(self.steps):
            key = step.session_id or f"step-{index}"
            per_session[key] = max(per_session.get(key, 0.0), step.cost_usd)
        return sum(per_session.values())

    @property
    def seconds(self) -> float:
        return sum(step.seconds for step in self.steps)

    def transcript(self) -> str:
        lines: list[str] = []
        for step in self.steps:
            lines.append(f"  owner> {step.said}")
            reply = step.reply or "(nothing)"
            for number, line in enumerate(reply.splitlines() or [""]):
                lines.append(f"  {'bot  >' if number == 0 else '       '} {line}")
            lines.append(f"         [tools: {', '.join(step.tools) or 'none'}"
                         f" · {step.seconds:.1f}s]")
            for document in step.documents:
                lines.append(f"         [file: {document}]")
            for finding in step.findings:
                lines.append(f"    FAIL {finding}")
            for finding in step.universal:
                lines.append(f"    (scan) {finding}")
        return "\n".join(lines)


@dataclass
class CaseResult:
    case: EvalCase
    reps: list[RepRun] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for rep in self.reps if rep.ok)

    @property
    def rate(self) -> float:
        return self.passed / len(self.reps) if self.reps else 0.0

    @property
    def green(self) -> bool:
        return bool(self.reps) and self.rate >= self.case.threshold

    @property
    def cost_usd(self) -> float:
        return sum(rep.cost_usd for rep in self.reps)

    @property
    def seconds(self) -> float:
        return sum(rep.seconds for rep in self.reps)

    @property
    def marks(self) -> str:
        """One character per repetition, in order: ``.`` passed, ``X`` failed.

        ``..X`` and ``.X.`` are the same rate and a different story, and that
        difference only survives into a committed record if it is written down
        per repetition rather than aggregated away.
        """
        return "".join("." if rep.ok else "X" for rep in self.reps)

    def first_failure(self) -> RepRun | None:
        return next((rep for rep in self.reps if not rep.ok), None)

    def failure_report(self) -> str:
        rep = self.first_failure()
        if rep is None:
            return ""
        return (f"{self.case.id} — first failing run (rep {rep.index + 1} of "
                f"{len(self.reps)}):\n{rep.transcript()}")


async def run_case(
    case: EvalCase,
    *,
    k: int,
    root: Path,
    recorder: DispatchRecorder,
    model: str | None = None,
    owner_id: str = "7",
    turn_timeout_s: float = 240.0,
) -> CaseResult:
    outcome = CaseResult(case=case)
    for index in range(k):
        outcome.reps.append(
            await _run_rep(case, index, root=root, recorder=recorder, model=model,
                           owner_id=owner_id, turn_timeout_s=turn_timeout_s)
        )
    return outcome


async def _run_rep(
    case: EvalCase,
    index: int,
    *,
    root: Path,
    recorder: DispatchRecorder,
    model: str | None,
    owner_id: str,
    turn_timeout_s: float,
) -> RepRun:
    work = root / f"{case.id}-rep{index + 1}"
    config = AgentConfig(
        db_path=work / "kirana.db",
        artifacts_dir=work / "artifacts",
        cwd=work / "agent-cwd",
        model=model,
        max_turns=24,
        turn_timeout_s=turn_timeout_s,
    )
    bootstrap(config)
    runtime = AgentRuntime(config)
    session = ConsoleSession(runtime, chat_id=f"eval-{case.id}-{index + 1}",
                             owner_id=owner_id, verbose=False)
    rep = RepRun(index=index)
    history: list[tuple[str, str]] = []
    try:
        for step in case.steps:
            if step.new_chat_first:
                await session.new()
            run = await _run_step(session, step, recorder, history)
            rep.steps.append(run)
            history.append((run.said, run.reply))
    finally:
        await runtime.aclose()
    return rep


async def _run_step(session: ConsoleSession, step: Step,
                    recorder: DispatchRecorder,
                    history: list[tuple[str, str]]) -> StepRun:
    mark = recorder.mark()
    started = time.monotonic()
    result = await session.say(step.say)
    elapsed = time.monotonic() - started
    view = TurnView(said=step.say, result=result, records=recorder.since(mark),
                    history=list(history))

    findings: list[Finding] = []
    for check in step.checks:
        findings.extend(check(view))

    return StepRun(
        said=step.say,
        reply=view.reply,
        tools=view.tools,
        documents=[
            f"{record.get('kind')}: {caption(record) or '(no caption)'}"
            for record in view.artifacts
        ],
        findings=findings,
        universal=universal_findings(view),
        seconds=elapsed,
        cost_usd=result.cost_usd or 0.0,
        session_id=result.session_id,
        error=result.error,
    )
