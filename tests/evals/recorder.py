"""What the tools actually returned this turn — the grounding check's evidence.

``TurnResult`` carries tool *names*, not tool *results*, and that is correct: the
transport has no use for the envelopes and carrying them would be state nobody
reads. But "every rupee figure in the reply traces to a figure a tool returned"
cannot be checked from names alone, so the eval needs the payloads.

Rather than adding a hook to the runtime for a test's benefit, this records at
:func:`kirana.tools.registry.dispatch` — the function whose own docstring calls
it *"the seam the tests and the SDK share"*. The SDK's in-process tool handler
resolves ``dispatch`` out of that module's globals on every call
(``registry._bind``), so patching the module attribute captures exactly what the
model was handed, in order, with nothing in production changed. Nothing is
mutated: the original is called, its result is passed straight back, and a copy
of the JSON is kept.

**One turn at a time.** Records are attributed to a turn by slicing the log
between :meth:`DispatchRecorder.mark` and the end of the turn, which is exact
only while a single turn is in flight. The runner therefore runs reps
sequentially, and :meth:`DispatchRecorder.mark` refuses a second concurrent
window rather than quietly mis-attributing one. Bucketing by ``ctx.turn_key``
would lift that restriction; it is not worth it for a suite whose wall time is
dominated by model latency anyway.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from kirana.tools import registry

__all__ = ["DispatchRecorder", "ToolRecord", "recording"]


@dataclass(frozen=True)
class ToolRecord:
    """One tool call, exactly as the model made it and exactly as it came back."""

    name: str
    args: dict[str, Any]
    #: The envelope, decoded. ``{"ok": true, "tool": …, "data": {…}}`` or the
    #: refusal shape. This is the same JSON the SDK serialised to the model.
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.payload.get("ok"))

    @property
    def refusal_code(self) -> str | None:
        refusal = self.payload.get("refusal")
        return refusal.get("code") if isinstance(refusal, dict) else None


class DispatchRecorder:
    """Every tool envelope produced while the patch is installed, in order."""

    def __init__(self) -> None:
        self.records: list[ToolRecord] = []
        self._open_window = False

    def mark(self) -> int:
        if self._open_window:  # pragma: no cover - a runner bug, not a model one
            raise RuntimeError(
                "two eval turns are in flight at once; records cannot be attributed "
                "to a turn by position any more. Run reps sequentially."
            )
        self._open_window = True
        return len(self.records)

    def since(self, mark: int) -> list[ToolRecord]:
        self._open_window = False
        return list(self.records[mark:])


@contextlib.contextmanager
def recording() -> Iterator[DispatchRecorder]:
    """Install the recorder for the duration of the block."""
    recorder = DispatchRecorder()
    original = registry.dispatch

    def patched(ctx: Any, name: str, args: dict[str, Any] | None = None) -> Any:
        result = original(ctx, name, args)
        try:
            payload = json.loads(result.to_json())
        except Exception:  # noqa: BLE001  # pragma: no cover - will not encode
            payload = {}
        recorder.records.append(
            ToolRecord(name=name, args=dict(args or {}),
                       payload=payload if isinstance(payload, dict) else {})
        )
        return result

    registry.dispatch = patched
    try:
        yield recorder
    finally:
        registry.dispatch = original
