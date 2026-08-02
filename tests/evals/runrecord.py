"""Every run leaves a record on disk, whether or not anybody asked for one.

A scorecard printed to a terminal is gone the moment the window closes, and the
claims this suite exists to support are claims *over time* — *"F1 went from 8
leaks in 39 turns to 1 in 74"*, *"arm C took it to 16/16"*. Those were true when
they were written and there is nothing on disk that would let a stranger check
them in six months. So the default changed: a run writes a directory under
``eval-runs/`` unless it is explicitly told not to, and those directories are
committed.

What a record has to carry, and why each part
---------------------------------------------
**The commit, and whether the tree was dirty.** A run against uncommitted code
is not evidence about any commit — it is evidence about a state that no longer
exists anywhere. Rather than record a flag and hope somebody reads it, a dirty
run is named ``…-<sha>-dirty`` and its summary opens with a line saying so in
capitals. It cannot be mistaken for a run against a commit at a glance, which is
the only kind of reading these files will get.

**The model and ``k``.** A rate without them is a number without units. k=3 and
k=16 answer different questions about the same behaviour, and §10 of
``docs/HARNESS.md`` has a worked example of k=3 agreeing with a fix and missing
its cost.

**Per-case, per-repetition verdicts.** Not just the rate: ``..X`` and ``.X.`` are
the same rate and a different story when you are looking at whether the third
repetition is always the one that fails.

**The failing transcripts, and only those.** Full transcripts for every
repetition would be roughly 100 KB a run at k=3 across 24 cases, committed
forever, to preserve text nobody will read — the replies that passed. So a
passing step keeps its length and a hash of its text and drops the text itself. A
hash is enough to answer *"did the model say the same thing as last time"*,
which is the only question a passing reply gets asked, and it costs twelve
characters. Failing steps keep everything.

**Cost and wall clock.** So that the next person can decide what a run is worth
before starting one, from measurements rather than from an estimate.

The layout
----------
::

    eval-runs/
      README.md                      what these are and how to read two of them
      index.md                       one line per run, appended, newest last
      <timestamp>-<sha>[-dirty]/
        summary.md                   the diffable artifact
        run.json                     the machine record
        scorecard.txt                the terminal output, verbatim

``summary.md`` is the one to diff. It is deliberately one line per case in a
stable sort order, so ``diff`` between two runs shows exactly the cases that
moved and nothing else — a JSON diff would show every reordered key and every
transcript.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .scorecard import Scorecard

__all__ = ["DEFAULT_RUNS_DIR", "GitState", "RunRecord", "git_state", "write_run"]

#: Committed, and inside the repository on purpose. A record kept in ``/tmp`` is
#: not evidence, it is a side effect.
DEFAULT_RUNS_DIR = "eval-runs"

_INDEX_HEADER = (
    "# Eval run index\n"
    "\n"
    "One line per run, appended. `dirty` means the working tree had uncommitted\n"
    "changes, so the run says nothing about the commit named beside it.\n"
    "\n"
    "| when | commit | | model | k | cases | green | turns | leaks | ungrounded | $ | min |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
)


@dataclass(frozen=True)
class GitState:
    sha: str
    dirty: bool
    #: Paths with uncommitted changes, capped. Named rather than counted: "3
    #: files" does not tell you whether the prompt was one of them.
    dirty_paths: tuple[str, ...] = ()
    branch: str = ""

    @property
    def short(self) -> str:
        return self.sha[:7] if self.sha else "unknown"

    @property
    def label(self) -> str:
        return f"{self.short}-dirty" if self.dirty else self.short

    @property
    def system_under_test_dirty(self) -> bool:
        """Whether any uncommitted path is in ``src/`` — i.e. in the agent itself.

        The distinction is worth drawing rather than collapsing into one boolean.
        A run taken while the *eval suite* is uncommitted still measures the
        committed agent exactly, and that is the ordinary case: a new case is
        written, run, and only then committed with the number it produced. A run
        taken while ``src/kirana/`` is uncommitted measures something that exists
        nowhere, and that is the case the A/B arms in §10 were — patch, run,
        revert.

        Both are recorded as dirty and neither may be quoted as *"at <sha>"*.
        This says which kind it was.
        """
        return any(path.startswith("src/") for path in self.dirty_paths)


def _git(*args: str) -> str:
    """Raw stdout, trailing newlines only.

    Not ``.strip()``: ``git status --porcelain`` emits ``XY<space>PATH`` and an
    unstaged modification has a **leading space** in ``XY``. Stripping ate it on
    the first line only, so ``tests/evals/__init__.py`` was recorded as
    ``ests/evals/__init__.py`` — and, worse, a first-line ``src/kirana/prompt.py``
    would have been recorded as ``rc/kirana/prompt.py`` and missed by
    :attr:`GitState.system_under_test_dirty`, which is the one field a reader
    would rely on to decide whether a run measured the committed agent. Found by
    reading the first record this module ever wrote.
    """
    try:
        out = subprocess.run(
            ["git", *args], capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git
        return ""
    return out.stdout.rstrip("\n") if out.returncode == 0 else ""


def parse_status(status: str) -> tuple[str, ...]:
    """Paths out of ``git status --porcelain``. ``XY<space>PATH``, columns fixed."""
    paths: list[str] = []
    for line in status.splitlines():
        if len(line) <= 3:
            continue
        path = line[3:]
        # A rename reads ``R  old -> new``; the new name is the one that matters.
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        paths.append(path.strip().strip('"'))
    return tuple(paths)


def git_state(root: Path | None = None) -> GitState:
    """The commit under test, and whether what ran was actually that commit."""
    where = ["-C", str(root)] if root else []
    sha = _git(*where, "rev-parse", "HEAD")
    branch = _git(*where, "rev-parse", "--abbrev-ref", "HEAD").strip()
    paths = parse_status(_git(*where, "status", "--porcelain"))
    return GitState(sha=sha.strip(), dirty=bool(paths), dirty_paths=paths[:40],
                    branch=branch)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class RunRecord:
    """One run, in the three shapes a reader needs it in."""

    card: Scorecard
    git: GitState
    started: datetime
    finished: datetime
    argv: tuple[str, ...] = ()

    @property
    def directory_name(self) -> str:
        stamp = self.started.strftime("%Y-%m-%dT%H-%M-%SZ")
        return f"{stamp}-{self.git.label}"

    @property
    def wall_minutes(self) -> float:
        return (self.finished - self.started).total_seconds() / 60.0

    # -- the machine record --------------------------------------------------

    def to_json(self) -> str:
        card = self.card
        return json.dumps({
            "schema": 1,
            "run": {
                "started": self.started.isoformat().replace("+00:00", "Z"),
                "finished": self.finished.isoformat().replace("+00:00", "Z"),
                "wall_minutes": round(self.wall_minutes, 2),
                "argv": list(self.argv),
                "python": platform.python_version(),
                "host": platform.node(),
            },
            "code": {
                "sha": self.git.sha,
                "short": self.git.short,
                "branch": self.git.branch,
                # Repeated as a top-level boolean as well as in the directory
                # name, because a JSON consumer will not read the directory name.
                "dirty": self.git.dirty,
                "dirty_paths": list(self.git.dirty_paths),
                "evidence_about_this_commit": not self.git.dirty,
                # A dirty *harness* still measures the committed agent; a dirty
                # `src/` measures something that exists nowhere. Both are dirty.
                "system_under_test_dirty": self.git.system_under_test_dirty,
            },
            "conditions": {
                "model": card.model,
                "k": card.k,
                "cases_run": [result.case.id for result in card.sorted_results],
                "partial": card.partial,
            },
            "totals": {
                "cases": len(card.results),
                "green": sum(1 for r in card.results if r.green),
                "red": sum(1 for r in card.results if not r.green),
                "turns": card.turns,
                "turns_with_a_leak": card.turns_with_a_leak,
                "turns_ungrounded": card.turns_ungrounded,
                "cost_usd": round(card.cost_usd, 4),
                "model_minutes": round(card.seconds / 60.0, 1),
            },
            "cases": [self._case_json(result) for result in card.sorted_results],
        }, ensure_ascii=False, indent=2)

    def _case_json(self, result: Any) -> dict:   # CaseResult, unimportable here
        return {
            "id": result.case.id,
            "k": len(result.reps),
            "passed": result.passed,
            "rate": round(result.rate, 3),
            "threshold": result.case.threshold,
            "green": result.green,
            "marks": result.marks,
            "cost_usd": round(result.cost_usd, 4),
            "measures": result.case.measures,
            "reps": [
                {
                    "index": rep.index + 1,
                    "ok": rep.ok,
                    "seconds": round(rep.seconds, 1),
                    "steps": [
                        {
                            "said": step.said,
                            "tools": step.tools,
                            "documents": step.documents,
                            "reply_chars": len(step.reply),
                            "reply_sha": _digest(step.reply),
                            # Kept for a failing repetition, dropped for a passing
                            # one — see the module docstring. `findings` and `scan`
                            # are kept either way: they are short, and a scan hit
                            # on a passing turn is the larger sample of F1.
                            **({"reply": step.reply} if not rep.ok else {}),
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

    # -- the diffable artifact -----------------------------------------------

    def to_summary(self) -> str:
        card = self.card
        width = max((len(r.case.id) for r in card.results), default=4)
        lines: list[str] = []
        if self.git.dirty:
            lines += [
                "# EVAL RUN — DIRTY TREE, NOT EVIDENCE ABOUT ANY COMMIT",
                "",
                (f"The working tree had {len(self.git.dirty_paths)} uncommitted "
                 f"path(s) when this ran. The commit named below is the one it "
                 f"was *based* on, not the one that produced these numbers."),
                "",
                (f"**`src/` was {'DIRTY TOO' if self.git.system_under_test_dirty else 'clean'}"
                 f"** — the agent under test "
                 + ("was itself uncommitted, so these numbers describe a state that "
                    "exists nowhere else."
                    if self.git.system_under_test_dirty else
                    "is exactly the commit below; the uncommitted paths are harness, "
                    "docs or records.")),
                "",
                "Uncommitted:",
                *[f"- `{path}`" for path in self.git.dirty_paths],
            ]
        else:
            lines.append(f"# Eval run — {self.git.short}")
        lines += [
            "",
            f"- when      {self.started.isoformat().replace('+00:00', 'Z')}",
            (f"- commit    {self.git.sha or 'unknown'}"
             f"{'  (DIRTY)' if self.git.dirty else ''}"),
            f"- branch    {self.git.branch or 'unknown'}",
            f"- model     {card.model or '(CLI default)'}",
            f"- k         {card.k}",
            (f"- cases     {len(card.results)}"
             f"{'  (PARTIAL — case selection was used)' if card.partial else ''}"),
            f"- turns     {card.turns}",
            f"- cost      ${card.cost_usd:.2f}",
            (f"- wall      {self.wall_minutes:.1f} min "
             f"({card.seconds / 60.0:.1f} min of model time)"),
            "",
            "## Cases",
            "",
            "`marks` is one character per repetition, in order: `.` passed, `X` failed.",
            "",
            f"| {'case'.ljust(width)} | pass | rate | needs | marks | |",
            f"|{'-' * (width + 2)}|---|---|---|---|---|",
        ]
        for result in card.sorted_results:
            lines.append(
                f"| {result.case.id.ljust(width)} | {result.passed}/{len(result.reps)} "
                f"| {result.rate:.0%} | {result.case.threshold:.0%} "
                f"| `{result.marks}` | {'green' if result.green else '**RED**'} |"
            )
        lines += [
            "",
            "## Cross-case scan",
            "",
            "Run on every turn of every case regardless of what that case measures, and",
            "reported outside the verdicts — see `checks.UNIVERSAL_CHECKS`.",
            "",
            f"- turns                     {card.turns}",
            (f"- carried an identifier     {card.turns_with_a_leak}"
             f" ({card.pct(card.turns_with_a_leak)})"),
            (f"- carried an ungrounded fig {card.turns_ungrounded}"
             f" ({card.pct(card.turns_ungrounded)})"),
        ]
        scan = card.scan_lines()
        if scan:
            lines += ["", "```", *scan, "```"]
        lines.append("")
        return "\n".join(lines)

    def index_row(self) -> str:
        card = self.card
        green = sum(1 for r in card.results if r.green)
        return (
            f"| {self.started.strftime('%Y-%m-%d %H:%M')} "
            f"| `{self.git.short}` | {'**dirty**' if self.git.dirty else ''} "
            f"| {card.model or 'default'} | {card.k} | {len(card.results)} "
            f"| {green}/{len(card.results)} | {card.turns} "
            f"| {card.turns_with_a_leak} | {card.turns_ungrounded} "
            f"| {card.cost_usd:.2f} | {self.wall_minutes:.1f} |\n"
        )


def write_run(record: RunRecord, runs_dir: Path) -> Path:
    """Write the three files and append the index row. Returns the directory."""
    directory = runs_dir / record.directory_name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text(record.to_json(), encoding="utf-8")
    (directory / "summary.md").write_text(record.to_summary(), encoding="utf-8")
    (directory / "scorecard.txt").write_text(record.card.render() + "\n",
                                             encoding="utf-8")

    index = runs_dir / "index.md"
    if not index.exists():
        index.write_text(_INDEX_HEADER, encoding="utf-8")
    with index.open("a", encoding="utf-8") as handle:
        handle.write(record.index_row())
    return directory


def runs_dir_from_env(repo_root: Path) -> Path | None:
    """Where records go, or ``None`` when recording is switched off.

    Off is opt-in and loud (``KIRANA_EVAL_NO_RECORD=1``) rather than the default,
    which is the whole change: the previous behaviour wrote nothing unless
    ``KIRANA_EVAL_REPORT`` was set, and so almost every run so far left nothing
    behind.
    """
    if os.environ.get("KIRANA_EVAL_NO_RECORD") == "1":
        return None
    override = os.environ.get("KIRANA_EVAL_RUNS_DIR")
    return Path(override) if override else repo_root / DEFAULT_RUNS_DIR


def now() -> datetime:
    return datetime.now(UTC)


def argv() -> tuple[str, ...]:
    return tuple(sys.argv)
