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
from kirana.agent.config import AgentConfig
from kirana.agent.console import ConsoleSession
from kirana.agent.runtime import AgentRuntime

from .checks import Check, Finding, TurnView, universal_findings
from .recorder import DispatchRecorder

__all__ = ["CaseResult", "EvalCase", "RepRun", "Step", "StepRun", "run_case"]


@dataclass(frozen=True)
class Step:
    """One owner message, and what must be true of the reply to it."""

    say: str
    checks: tuple[Check, ...] = ()
    #: ``/new`` before this message. The transport-level reset, exactly as the
    #: owner types it — conversation gone, database untouched.
    new_chat_first: bool = False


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
    threshold: float = 1.0


@dataclass
class StepRun:
    said: str
    reply: str
    tools: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    #: Leak/grounding findings from the scan that runs on every turn. Recorded,
    #: reported as an incidence rate, deliberately **not** part of the verdict —
    #: see ``checks.UNIVERSAL_CHECKS``.
    universal: list[Finding] = field(default_factory=list)
    seconds: float = 0.0
    cost_usd: float = 0.0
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
        return sum(step.cost_usd for step in self.steps)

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
    try:
        for step in case.steps:
            if step.new_chat_first:
                await session.new()
            rep.steps.append(await _run_step(session, step, recorder))
    finally:
        await runtime.aclose()
    return rep


async def _run_step(session: ConsoleSession, step: Step,
                    recorder: DispatchRecorder) -> StepRun:
    mark = recorder.mark()
    started = time.monotonic()
    result = await session.say(step.say)
    elapsed = time.monotonic() - started
    view = TurnView(said=step.say, result=result, records=recorder.since(mark))

    findings: list[Finding] = []
    for check in step.checks:
        findings.extend(check(view))

    return StepRun(
        said=step.say,
        reply=view.reply,
        tools=view.tools,
        findings=findings,
        universal=universal_findings(view),
        seconds=elapsed,
        cost_usd=result.cost_usd or 0.0,
        error=result.error,
    )
