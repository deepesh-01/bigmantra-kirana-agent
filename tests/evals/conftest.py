"""Scoped to ``tests/evals`` only: the scorecard printer, the recorder, the record.

``pytest_terminal_summary`` rather than a fixture finaliser, so the table is
printed on a failing run — which is every run that matters — and without needing
``-s``. The same hook writes the run record, for the same reason: a run that
failed, or that was cut short, is exactly the run whose evidence is worth having.

**Writing the record is the default.** It used to happen only when
``KIRANA_EVAL_REPORT`` named a path, which is why almost every run this suite has
done left nothing on disk and why the numbers in ``docs/HARNESS.md`` §10 cannot
be re-checked by anybody who was not there. ``KIRANA_EVAL_NO_RECORD=1`` switches
it off and ``KIRANA_EVAL_RUNS_DIR`` moves it; both are opt-in, and neither is
what an ordinary run does.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from evals.recorder import recording
from evals.runrecord import RunRecord, argv, git_state, now, runs_dir_from_env, write_run
from evals.scorecard import SCORECARD

#: ``tests/evals/conftest.py`` → the repository root.
REPO_ROOT = Path(__file__).resolve().parents[2]

#: Taken at import, so the wall clock in the record covers collection and every
#: repetition — including the ones that never reached a scorecard row.
_STARTED = now()


@pytest.fixture(scope="session")
def dispatch_recorder():
    """One recorder for the whole session, installed at the tool dispatch seam."""
    with recording() as recorder:
        yield recorder


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    table = SCORECARD.render()
    if not table:
        return
    terminalreporter.write_line(table)

    destination = os.environ.get("KIRANA_EVAL_REPORT")
    if destination:
        path = Path(destination)
        SCORECARD.write(path)
        terminalreporter.write_line(f"scorecard written to {path}")

    runs_dir = runs_dir_from_env(REPO_ROOT)
    if runs_dir is None:
        terminalreporter.write_line(
            "KIRANA_EVAL_NO_RECORD=1 — this run left no record on disk")
        return
    state = git_state(REPO_ROOT)
    record = RunRecord(card=SCORECARD, git=state, started=_STARTED,
                       finished=now(), argv=argv())
    directory = write_run(record, runs_dir)
    terminalreporter.write_line(f"run recorded in {directory}")
    if state.dirty:
        terminalreporter.write_line(
            f"  TREE WAS DIRTY — this run is not evidence about {state.short}; "
            f"{len(state.dirty_paths)} path(s) uncommitted")
