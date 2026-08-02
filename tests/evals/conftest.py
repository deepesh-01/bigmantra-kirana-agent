"""Scoped to ``tests/evals`` only: the scorecard printer and the shared recorder.

``pytest_terminal_summary`` rather than a fixture finaliser, so the table is
printed on a failing run — which is every run that matters — and without needing
``-s``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from evals.recorder import recording
from evals.scorecard import SCORECARD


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
