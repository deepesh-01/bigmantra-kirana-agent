"""The output. A measuring instrument has to print a number, not a colour.

pytest's own report answers "did it pass". That is the least useful thing to
know about a stochastic behaviour: a case that passed 2 of 3 today and 3 of 3
after a prompt change has moved, and neither run is red or green in any way that
survives being told to somebody. So the run prints a table — case, k, pass rate,
the threshold it is held to — plus the first failing transcript per case, which
is the only artifact from which a human can tell *why*.

The table is printed from ``pytest_terminal_summary`` (see ``conftest.py``) so it
appears whether the run passed, failed or was cut short.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .runner import CaseResult

__all__ = ["SCORECARD", "Scorecard"]


@dataclass
class Scorecard:
    results: list[CaseResult] = field(default_factory=list)
    k: int = 0
    model: str | None = None
    #: How many cases the suite *has*. When fewer ran — ``-k`` was used, or the
    #: run was cut short — the record has to say so, or a five-case run reads as
    #: a five-case suite six months later.
    total_cases: int = 0

    def record(self, result: CaseResult) -> None:
        self.results.append(result)

    @property
    def sorted_results(self) -> list[CaseResult]:
        """One stable order, used by every renderer, so two runs diff cleanly."""
        return sorted(self.results, key=lambda r: r.case.id)

    @property
    def partial(self) -> bool:
        return bool(self.total_cases) and len(self.results) < self.total_cases

    # -- aggregate over every turn the suite produced -----------------------

    @property
    def turns(self) -> int:
        return sum(len(rep.steps) for result in self.results for rep in result.reps)

    @property
    def turns_with_a_leak(self) -> int:
        return sum(
            1
            for result in self.results
            for rep in result.reps
            for step in rep.steps
            if any(f.check.startswith("F1/") for f in step.universal)
        )

    @property
    def turns_ungrounded(self) -> int:
        return sum(
            1
            for result in self.results
            for rep in result.reps
            for step in rep.steps
            if any(f.check.startswith("grounding/") for f in step.universal)
        )

    @property
    def cost_usd(self) -> float:
        return sum(result.cost_usd for result in self.results)

    @property
    def seconds(self) -> float:
        return sum(result.seconds for result in self.results)

    # -- rendering -----------------------------------------------------------

    def render(self) -> str:
        if not self.results:
            return ""
        width = max(len(result.case.id) for result in self.results)
        lines = [
            "",
            "=" * 78,
            (f"MODEL-BEHAVIOUR EVAL SCORECARD   "
             f"model={self.model or '(CLI default)'}   k={self.k}"),
            "=" * 78,
            f"{'case'.ljust(width)}   pass    rate   needs   reps   verdict",
        ]
        for result in self.sorted_results:
            lines.append(
                f"{result.case.id.ljust(width)}   "
                f"{result.passed}/{len(result.reps)}   "
                f"{result.rate:5.0%}   {result.case.threshold:5.0%}   "
                f"{result.marks.ljust(6)} "
                f"{'green' if result.green else 'RED'}"
            )
        if self.partial:
            lines.append(f"(PARTIAL — {len(self.results)} of {self.total_cases} "
                         f"cases ran; case selection was used)")
        lines += [
            "-" * 78,
            (f"{self.turns} model turns · "
             f"{self.turns_with_a_leak} carried a machine identifier "
             f"({self._pct(self.turns_with_a_leak)}) · "
             f"{self.turns_ungrounded} carried an ungrounded figure "
             f"({self._pct(self.turns_ungrounded)})"),
            f"${self.cost_usd:.2f} · {self.seconds / 60:.1f} min of model time",
            "",
            ("The two incidence figures are a scan run over every turn of every "
             "case, not\nfolded into any case's verdict — see "
             "checks.UNIVERSAL_CHECKS."),
        ]
        scan = self.scan_lines()
        if scan:
            lines += ["", "-" * 78,
                      "EVERY SCAN HIT, INCLUDING IN CASES THAT PASSED THEIR OWN CHECKS",
                      "-" * 78, *scan]
        failures = [result.failure_report() for result in self.sorted_results
                    if not result.green]
        if failures:
            lines += ["", "=" * 78, "FIRST FAILING TRANSCRIPT PER RED CASE", "=" * 78]
            for report in failures:
                lines += ["", report]
        lines.append("=" * 78)
        return "\n".join(lines)

    def scan_lines(self) -> list[str]:
        """Every universal-scan hit, deduplicated, with the case it came from.

        Printed even for cases that went green, because the biggest sample of F1
        is the turns that were not looking for it: a case measuring round trips
        still produced *"sku COLGAT-STRONG-TEETH"* on its second turn, and that
        is evidence for the prompt change whether or not it moved a verdict.
        """
        seen: dict[tuple[str, str], int] = {}
        for result in self.sorted_results:
            for rep in result.reps:
                for step in rep.steps:
                    for finding in step.universal:
                        key = (result.case.id, str(finding))
                        seen[key] = seen.get(key, 0) + 1
        return [f"  {case_id} ×{count}  {detail}" for (case_id, detail), count
                in seen.items()]

    def pct(self, count: int) -> str:
        return f"{count / self.turns:.0%}" if self.turns else "n/a"

    #: The old private name, kept so nothing that reads a scorecard has to care.
    _pct = pct

    def to_json(self) -> str:
        return json.dumps({
            "model": self.model,
            "k": self.k,
            "turns": self.turns,
            "turns_with_a_leak": self.turns_with_a_leak,
            "turns_ungrounded": self.turns_ungrounded,
            "cost_usd": round(self.cost_usd, 4),
            "seconds": round(self.seconds, 1),
            "cases": [
                {
                    "id": result.case.id,
                    "measures": result.case.measures,
                    "k": len(result.reps),
                    "passed": result.passed,
                    "rate": round(result.rate, 3),
                    "threshold": result.case.threshold,
                    "green": result.green,
                    "marks": result.marks,
                    "cost_usd": round(result.cost_usd, 4),
                    "reps": [
                        {
                            "index": rep.index + 1,
                            "ok": rep.ok,
                            "seconds": round(rep.seconds, 1),
                            "steps": [
                                {
                                    "said": step.said,
                                    "reply": step.reply,
                                    "tools": step.tools,
                                    "documents": step.documents,
                                    "findings": [str(f) for f in step.findings],
                                    "scan": [str(f) for f in step.universal],
                                    "error": step.error,
                                }
                                for step in rep.steps
                            ],
                        }
                        for rep in result.reps
                    ],
                }
                for result in self.sorted_results
            ],
        }, ensure_ascii=False, indent=2)

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")


#: Filled in as cases run; printed by ``pytest_terminal_summary``.
SCORECARD = Scorecard()
