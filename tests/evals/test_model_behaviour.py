"""The eval suite. Real model calls, opt-in, costed.

    KIRANA_EVAL_TESTS=1 .venv/bin/python -m pytest tests/evals -q

Knobs:

* ``KIRANA_EVAL_K`` — repetitions per case (default 3). One pass is not a
  verdict; the number this reports is a pass rate.
* ``KIRANA_AGENT_MODEL`` — the model under test. The baseline in
  ``docs/HARNESS.md`` §10 was measured on ``claude-sonnet-5``, which is what the
  bot runs.
* ``KIRANA_EVAL_REPORT`` — write the full scorecard, transcripts and all, as
  JSON to this path.
* ``KIRANA_EVAL_RUNS_DIR`` / ``KIRANA_EVAL_NO_RECORD`` — where the durable run
  record goes, and how to switch it off. **On by default**; see
  ``evals.runrecord`` and ``eval-runs/README.md``.

**Cost.** 24 cases, 31 owner turns per repetition, so ``k=3`` is 93 model turns —
see ``eval-runs/index.md`` for what each run actually cost rather than what it was
estimated to. Round 4 roughly doubled the suite, and a full ``k=3`` sweep is now a
few dollars and something over twenty minutes; ``k=1`` is a third of that and is
the right shakedown before spending the rest. Deliberately gated behind its own
variable rather than ``KIRANA_LIVE_TESTS``: that one is a handful of calls worth
pennies, and nobody should discover the difference from a bill.

A correction that affects every dollar figure recorded before round 4: the runner
used to sum ``TurnResult.cost_usd`` across a case's steps, and that field is the
**session's** running total rather than the turn's (``agent.turnlog``). Multi-step
cases were therefore over-reported. :meth:`evals.runner.RepRun.cost_usd` now takes
the maximum per session id and sums those.

Each case runs against a **fresh, seeded database in a fresh directory**, one
repetition at a time. Nothing touches ``data/``.
"""

from __future__ import annotations

import os

import pytest

from evals.cases import CASES
from evals.runner import EvalCase, run_case
from evals.scorecard import SCORECARD

pytestmark = pytest.mark.skipif(
    os.environ.get("KIRANA_EVAL_TESTS") != "1",
    reason="set KIRANA_EVAL_TESTS=1 to run the model-behaviour evals "
           "(real model calls; ~$1.50 for a full k=3 run)",
)

K = int(os.environ.get("KIRANA_EVAL_K") or 3)
MODEL = os.environ.get("KIRANA_AGENT_MODEL") or None


@pytest.fixture(scope="session")
def eval_root(tmp_path_factory):
    return tmp_path_factory.mktemp("evals")


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_model_behaviour(case: EvalCase, eval_root, dispatch_recorder) -> None:
    SCORECARD.k, SCORECARD.model = K, MODEL
    SCORECARD.total_cases = len(CASES)
    result = await run_case(case, k=K, root=eval_root, recorder=dispatch_recorder,
                            model=MODEL)
    SCORECARD.record(result)

    if result.green:
        return
    # The transcript, not just the number: a rate is only actionable next to the
    # thing the model actually said.
    pytest.fail(
        f"{case.id}: {result.passed}/{len(result.reps)} = {result.rate:.0%}, "
        f"needs {case.threshold:.0%}\n"
        f"  measures: {case.measures}\n\n{result.failure_report()}",
        pytrace=False,
    )
