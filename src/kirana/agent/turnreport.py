"""A file of turn records → the scorecard the next UX round is argued from.

    python -m kirana --turnlog-report data/turns.jsonl

The format is deliberately the eval suite's: a fixed-width table, a rule, and a
few summary lines. That format has worked — it prints a number rather than a
colour, and a number survives being told to somebody who was not there.

What this is *for*: three live rounds were diagnosed from screenshots and a
human's stopwatch, and twice the latency the critic measured was Telegram Web's
message-list virtualisation rather than a stalled bot. Every figure below is
taken from the moment a send *returned* inside this process, so none of it can
be a rendering artefact in a browser.

Nothing here computes money. ``cost.usd`` is summed because it is a cost in
dollars from ``ResultMessage``, and no rupee figure exists in a default-mode
record at all — see :mod:`kirana.agent.turnlog`.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .turnlog import READABLE_VERSIONS

__all__ = ["TurnReport", "read_records", "render"]

_WIDTH = 78


def read_records(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Every well-formed record in the file, plus a complaint per bad line.

    A half-written last line is expected — the file is appended to by a bot that
    may still be running — so a bad line is reported and skipped rather than
    being allowed to end the run.
    """
    records: list[dict[str, Any]] = []
    problems: list[str] = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                problems.append(f"line {number}: not JSON, skipped")
                continue
            if not isinstance(record, dict):
                problems.append(f"line {number}: not an object, skipped")
                continue
            version = record.get("v")
            if version not in READABLE_VERSIONS:
                problems.append(f"line {number}: record version {version!r}, skipped")
                continue
            records.append(record)
    return records, problems


def _percentile(values: list[int], fraction: float) -> int | None:
    """Nearest-rank percentile. No interpolation, no numpy, no dependency.

    Nearest-rank is the right choice at these sample sizes: a live round is
    forty turns, and interpolating between the 36th and 37th of them invents a
    latency nobody experienced.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), round(fraction * len(ordered) + 0.5)))
    return ordered[rank - 1]


def _column(values: list[int]) -> str:
    if not values:
        return "        —        —        —"
    p50, p90, top = _percentile(values, 0.5), _percentile(values, 0.9), max(values)
    return f"{p50:>9,}{p90:>9,}{top:>9,}"


@dataclass
class TurnReport:
    """Everything the file says, counted once."""

    records: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    # -- slices --------------------------------------------------------------

    @property
    def ran(self) -> list[dict[str, Any]]:
        """Turns that actually reached the model. The denominator for latency.

        Decided on ``claim.fresh`` and nothing else, because that is the flag
        the harness itself gates the model call on. A redelivery has
        ``fresh: false``; a tap on a dead button has no ``claim`` at all,
        because it never got as far as asking for one.
        """
        return [r for r in self.records if r.get("claim", {}).get("fresh")]

    @staticmethod
    def _is_real_tap(record: dict[str, Any]) -> bool:
        """A tap that resolved and started a turn."""
        tap = record.get("chat", {}).get("tap") or {}
        return bool(tap.get("reason") == "ok" and record.get("claim", {}).get("fresh"))

    @property
    def dead_taps(self) -> list[dict[str, Any]]:
        """Taps on a button that no longer resolved. See ``_log_dead_tap``."""
        return [r for r in self.records
                if (r.get("chat", {}).get("tap") or {}).get("reason") not in (None, "ok")]

    def _ms(self, key: str) -> list[int]:
        return [r["ms"][key] for r in self.ran
                if isinstance(r.get("ms", {}).get(key), int)]

    def _first_visible(self) -> list[int]:
        """When anything at all reached the owner's screen.

        The earlier of the progress note and the first real message. This is the
        number that means "the chat looked dead for N ms", and it is not either
        column on its own: on a slow turn the note is what the owner sees, and on
        a fast one the note never fires.
        """
        out: list[int] = []
        for record in self.ran:
            stamps = [record.get("ms", {}).get(key)
                      for key in ("progress", "first_send")]
            usable = [value for value in stamps if isinstance(value, int)]
            if usable:
                out.append(min(usable))
        return out

    @staticmethod
    def _bubbles(record: dict[str, Any]) -> int:
        """What the turn left on screen: pieces of prose plus files that landed.

        Read off the record where it is there, recomputed where it is not — a
        version-1 record predates the field, and printing ``0`` for a whole file
        of them would be a worse lie than the one this field was added to fix.
        """
        chat = record.get("chat", {})
        value = chat.get("bubbles")
        if isinstance(value, int):
            return value
        return int(chat.get("sent", 0) or 0) + sum(
            1 for artifact in chat.get("artifacts", []) if artifact.get("sent"))

    def _notes(self) -> list[dict[str, Any]]:
        """The progress note off every turn that ran."""
        return [r.get("chat", {}).get("progress_note", {}) for r in self.ran]

    @property
    def legacy(self) -> list[dict[str, Any]]:
        """Records written before ``outcome.silent`` was corrected. See D253."""
        return [r for r in self.records if r.get("v") != max(READABLE_VERSIONS)]

    def cost_usd(self) -> float:
        """Total spend, summed over **sessions** and not over turns.

        ``ResultMessage.total_cost_usd`` is a running total for the CLI session,
        measured on this harness (see :class:`~kirana.agent.turnlog.TurnRecorder`).
        Adding the column up over-reported a five-turn run by roughly 3×, which
        is the sort of number that gets quoted once and then repeated. Maximum
        per session id, summed across sessions; a turn with no session — a
        redelivery, a dead tap — contributes nothing because it cost nothing.
        """
        by_session: dict[str, float] = {}
        for record in self.records:
            session = record.get("session", {})
            sid, usd = session.get("id"), session.get("cost_usd")
            if isinstance(sid, str) and isinstance(usd, int | float):
                by_session[sid] = max(by_session.get(sid, 0.0), float(usd))
        return sum(by_session.values())

    # -- rendering -----------------------------------------------------------

    def render(self) -> str:
        if not self.records:
            return "no turn records in that file"

        header = f"TURN LOG SCORECARD   {len(self.records)} records   {self._span()}"
        lines = ["", "=" * _WIDTH, header, "=" * _WIDTH]

        ran = self.ran
        deduped = [r for r in self.records if r.get("outcome", {}).get("deduped")]
        lines += [
            (f"{len(ran)} turns ran the model · {len(deduped)} redelivered and "
             f"dropped · {len(self.dead_taps)} dead taps"),
            "",
            "LATENCY (ms)                          p50      p90      max",
            "-" * _WIDTH,
            f"  {'telegram queue → handler'.ljust(34)}{_column(self._ms('queue'))}",
            f"  {'handler → anything on screen'.ljust(34)}{_column(self._first_visible())}",
            f"  {'handler → first message sent'.ljust(34)}{_column(self._ms('first_send'))}",
            f"  {'handler → last message sent'.ljust(34)}{_column(self._ms('last_send'))}",
            f"  {'handler → turn complete'.ljust(34)}{_column(self._ms('total'))}",
            f"  {'model time (ResultMessage)'.ljust(34)}{_column(self._ms('model'))}",
        ]

        uploads = [a["upload_ms"] for r in self.records
                   for a in r.get("chat", {}).get("artifacts", [])
                   if isinstance(a.get("upload_ms"), int)]
        if uploads:
            lines.append(f"  {'artifact upload'.ljust(34)}{_column(uploads)}")
        # How long the progress note was actually on screen, on the turns it
        # appeared. A note that flashes for half a second is worse than no note,
        # and this is the number that says which one shipped.
        visible = [n["visible_ms"] for n in self._notes()
                   if isinstance(n.get("visible_ms"), int)]
        if visible:
            lines.append(f"  {'progress note on screen'.ljust(34)}{_column(visible)}")
            brief = sum(1 for value in visible if value < 2000)
            if brief:
                lines.append(f"  {' ':34}{brief} of {len(visible)} under 2 s "
                             "<- the note flashed")

        # -- what the model did ---------------------------------------------
        histogram: Counter[str] = Counter()
        durations: dict[str, list[int]] = {}
        refusals: Counter[str] = Counter()
        unreturned = 0
        for record in self.records:
            for call in record.get("tools", {}).get("calls", []):
                name = str(call.get("name", "?"))
                histogram[name] += 1
                if isinstance(call.get("ms"), int):
                    durations.setdefault(name, []).append(call["ms"])
                else:
                    unreturned += 1
                if call.get("code"):
                    refusals[str(call["code"])] += 1

        lines += ["", "TOOL CALLS", "-" * _WIDTH]
        if not histogram:
            lines.append("  none")
        else:
            width = max(len(name) for name in histogram)
            for name, count in histogram.most_common():
                calls = durations.get(name, [])
                p50 = _percentile(calls, 0.5)
                p90 = _percentile(calls, 0.9)
                lines.append(
                    f"  {name.ljust(width)}  {count:>4}   "
                    f"p50 {p50 if p50 is not None else '—':>6}ms   "
                    f"p90 {p90 if p90 is not None else '—':>6}ms")
            per_turn = sum(histogram.values()) / len(ran) if ran else 0.0
            lines.append(f"  {'-' * width}  {sum(histogram.values()):>4}   "
                         f"{per_turn:.1f} per turn that ran")
        if unreturned:
            lines.append(f"  {unreturned} call(s) never returned a result — "
                         "the turn was cut off while one was running")

        lines += ["", "REFUSAL CODES", "-" * _WIDTH]
        if not refusals:
            lines.append("  none — no tool said no in this file")
        else:
            width = max(len(code) for code in refusals)
            for code, count in refusals.most_common():
                lines.append(f"  {code.ljust(width)}  {count:>4}")

        # -- what the owner saw ---------------------------------------------
        silent = [r for r in self.records if r.get("outcome", {}).get("silent")]
        sends = [r.get("chat", {}).get("sent", 0) for r in ran]
        failed = sum(r.get("chat", {}).get("failed", 0) for r in self.records)
        quoted = sum(1 for r in ran if r.get("chat", {}).get("quoted"))
        artifacts = [a for r in self.records
                     for a in r.get("chat", {}).get("artifacts", [])]
        uncaptioned = [a for a in artifacts if not a.get("caption")]
        unsent_files = [a for a in artifacts if not a.get("sent")]
        notes = self._notes()
        shown = [n for n in notes if n.get("shown")]
        left_standing = [n for n in shown if not n.get("deleted")]
        bubbles = [self._bubbles(r) for r in ran]
        offered = sum((r.get("chat", {}).get("choices") or {}).get("offered", 0)
                      for r in self.records)
        offering_turns = sum(1 for r in self.records
                             if (r.get("chat", {}).get("choices") or {}).get("offered"))
        # A keyboard on anything but the first piece of the reply means the
        # question and the buttons that answer it are in different bubbles.
        split_keyboards = [r for r in self.records
                           if ((r.get("chat", {}).get("choices") or {})
                               .get("on_chunk") not in (None, 1))]
        taps = [r for r in self.records if self._is_real_tap(r)]
        repairs: Counter[str] = Counter()
        for record in self.records:
            repairs.update(record.get("chat", {}).get("repairs", []))
        tg_errors: Counter[str] = Counter()
        for record in self.records:
            tg_errors.update(record.get("chat", {}).get("telegram_errors", []))

        def row(label: str, value: str, flag: str = "") -> str:
            """One line of the panel. ``flag`` is an arrow at a number that is a
            defect rather than a measurement — an empty one reads as fine."""
            return f"  {label.ljust(32)}{value}{flag}"

        per_turn = (sum(sends) / len(ran)) if ran else 0.0
        lines += [
            "",
            "WHAT THE OWNER SAW",
            "-" * _WIDTH,
            row("messages delivered", f"{sum(sends)}   ({per_turn:.1f} per turn)"),
            row("bubbles left on screen",
                f"{sum(bubbles)}   ({(sum(bubbles) / len(ran)) if ran else 0.0:.1f} "
                "per turn, files included)"),
            row("turns that ended silent", str(len(silent)),
                "   <- every one of these is a defect" if silent else ""),
            row("send failures", str(failed)),
            row("replies that quoted the owner", f"{quoted} of {len(ran)}"),
            row("progress note appeared", f"{len(shown)} of {len(ran)}"),
            row("progress note left standing", str(len(left_standing)),
                "   <- litter above the answer" if left_standing else ""),
            row("files sent",
                f"{len(artifacts) - len(unsent_files)} of {len(artifacts)}"),
            row("files sent without a caption", str(len(uncaptioned)),
                "   <- a bare filename in the chat" if uncaptioned else ""),
            row("choices offered", f"{offered} across {offering_turns} turn(s)"),
            row("choices tapped",
                f"{len(taps)}   ({len(self.dead_taps)} tapped after it had died)"),
        ]
        if split_keyboards:
            lines.append(row("keyboard not on the first chunk", str(len(split_keyboards)),
                             "   <- the question is in another bubble"))
        if repairs:
            lines.append(row("harness repairs fired",
                             ", ".join(f"{k}×{v}" for k, v in repairs.most_common())))
        if tg_errors:
            lines.append(row("telegram API errors",
                             ", ".join(f"{k}×{v}" for k, v in tg_errors.most_common())))

        # -- failures --------------------------------------------------------
        errors = [r for r in self.records if r.get("outcome", {}).get("error")]
        lines += ["", "TURNS THAT FAILED", "-" * _WIDTH]
        if not errors:
            lines.append("  none")
        else:
            by_kind: Counter[str] = Counter(
                str(r["outcome"].get("error")) for r in errors)
            width = max(len(kind) for kind in by_kind)
            for kind, count in by_kind.most_common():
                lines.append(f"  {kind.ljust(width)}  {count:>4}")
            for record in errors[:10]:
                lines.append(f"    {record.get('turn_key')}  "
                             f"{record['outcome'].get('error')}  "
                             f"stop={record['outcome'].get('stop_reason')}  "
                             f"sent={record.get('chat', {}).get('sent')}")

        # -- cost ------------------------------------------------------------
        cost = self.cost_usd()
        sessions = {r.get("session", {}).get("id") for r in self.records}
        sessions.discard(None)
        tokens: Counter[str] = Counter()
        for record in self.records:
            for key in ("input", "output", "cache_read", "cache_creation"):
                value = record.get("cost", {}).get(key)
                if isinstance(value, int):
                    tokens[key] += value
        summary = f"${cost:.4f} over {len(ran)} turns in {len(sessions)} session(s)"
        if tokens:
            summary += (f" · {tokens['input']:,} in / {tokens['output']:,} out / "
                        f"{tokens['cache_read']:,} cache-read")
        lines += ["", "-" * _WIDTH, summary]
        if tokens and not tokens["cache_read"]:
            lines.append("cache_read is zero across the whole file — prompt caching is "
                         "not working,\nwhich costs more than anything else here saves.")
        if self.legacy:
            lines.append(
                f"{len(self.legacy)} of these records predate the `silent` correction "
                "(record v1). In those it\nmeans 'no prose left the sink', which counts "
                "a dead tap answered with a sentence\nas a defect — and it cannot be "
                "recomputed here, because the send that proves\notherwise was never "
                "written down. See kirana.agent.turnlog.RECORD_VERSION.")
        if self.problems:
            lines += ["", "SKIPPED LINES", "-" * _WIDTH,
                      *(f"  {problem}" for problem in self.problems[:20])]
        lines.append("=" * _WIDTH)
        return "\n".join(lines)

    def _span(self) -> str:
        stamps = sorted(str(r.get("ts")) for r in self.records if r.get("ts"))
        if not stamps:
            return ""
        return f"{stamps[0]} → {stamps[-1]}" if stamps[0] != stamps[-1] else stamps[0]


def render(path: Path) -> str:
    records, problems = read_records(path)
    return TurnReport(records, problems).render()
