"""In-process notifications for observers. These are never part of the evidence."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .bundle import ExperimentRecord, TrialRecord

Phase = Literal["checking", "staging", "assembling", "comparing", "saving", "planning", "planned", "trial_started", "finalizing", "trial_finished"]


@dataclass(frozen=True)
class ProgressEvent:
    phase: Phase
    name: str = ""
    task_id: str = ""
    arm: str = ""
    current: int = 0
    total: int = 0
    turns: int = 0
    rep: int = 0
    plan: ExperimentRecord | None = None
    record: TrialRecord | None = None


ProgressCallback = Callable[[ProgressEvent], None]


def emit(progress: ProgressCallback | None, phase: Phase, **fields: Any) -> None:
    if progress is not None:
        event = ProgressEvent(phase, **fields)
        try:
            progress(event)
        except Exception:
            # A disconnected terminal must not stop a trial. Let Ctrl-C through.
            pass
