"""In-process notifications for observers. These are never part of the evidence."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .bundle import ExperimentRecord, TrialRecord

if TYPE_CHECKING:
    from .grade_summary import GradeSummary
    from .spec import ExperimentSpec, TaskSpec
    from .summary import RunSummary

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


Stage = Literal["validate", "plan", "run", "grade", "report"]


@dataclass(frozen=True)
class StageResult:
    """What one archive stage produced, for an observer in the same process.

    These are the trusted in-memory results that the ordinary commands already
    render: the frozen plan, the run summary, the grade summary and the report
    dict. An archive event keeps its own closed set of counters and reasons;
    nothing of this object is written to the archive.
    """

    stage: Stage
    # designs/<design-id>, runs/<design-id>, grades/<grade-id> or reports/<report-id>.
    directory: Path | None = None
    spec: ExperimentSpec | None = None
    tasks: tuple[TaskSpec, ...] = ()
    plan: ExperimentRecord | None = None
    run: RunSummary | None = None
    grade: GradeSummary | None = None
    report: Mapping[str, Any] | None = None


StageCallback = Callable[[StageResult], None]


def notify(observer: StageCallback | None, stage: Stage, **fields: Any) -> None:
    """Hand a stage result to an observer. A failing observer changes nothing in the stage."""
    if observer is not None:
        try:
            observer(StageResult(stage, **fields))
        except Exception:
            # As in ``emit``: a display must not stop or fail a stage. Let Ctrl-C through.
            pass
