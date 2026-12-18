"""What an archive stage hands to an observer in the same process. Never part of the evidence.

``core.progress`` is a contract module that a trial worker imports, so it
cannot name the run and grade summaries. This module can: only the archive and
a command line import it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .bundle import ExperimentRecord

if TYPE_CHECKING:
    from .grade_summary import GradeSummary
    from .spec import ExperimentSpec, TaskSpec
    from .summary import RunSummary

Stage = Literal["validate", "plan", "run", "grade", "report"]


@dataclass(frozen=True)
class StageResult:
    """What one archive stage produced.

    These are the trusted in-memory results that the ordinary commands already
    render: the frozen plan, the run summary, the grade summary and the report
    dict. An archive event keeps its own closed set of counters and reasons;
    nothing of this object is written to the archive.

    A run hands its result twice: before its first trial, with the frozen plan
    and ``run=None``, so that an observer follows the trials from the objects
    the archive checked; and after its last trial, partial or not, with the
    summary. Every other stage hands its result once, when it succeeded.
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
            # As in ``progress.emit``: a display must not stop or fail a stage. Let Ctrl-C through.
            pass
