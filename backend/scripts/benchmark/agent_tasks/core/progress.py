"""In-process notifications for observers. These are never part of the evidence."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .bundle import ExperimentRecord, TrialRecord

PlanPhase = Literal["checking", "staging", "assembling", "comparing", "saving"]
RunPhase = Literal["planning", "planned", "trial_started", "finalizing", "trial_finished"]
# ``grade`` and ``report`` read evidence that nothing has verified yet. Their events carry
# a name, counters and a trial key, and never a record, a bundle or text taken from evidence.
GradePhase = Literal["grade_reading", "grade_discovered", "grade_trial", "grade_rechecking", "grade_saving"]
ReportPhase = Literal["report_reading", "report_verifying", "report_pairing", "report_computing", "report_analyzing", "report_saving"]
Phase = PlanPhase | RunPhase | GradePhase | ReportPhase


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
