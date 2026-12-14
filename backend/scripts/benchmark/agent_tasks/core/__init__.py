"""Public Python API for agent task experiments. No terminal or Gateway is required to import it."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .bundle import ExperimentRecord, GradeRecord, TrialRecord
from .progress import ProgressCallback, ProgressEvent
from .spec import ExperimentSpec, TaskSpec, load_experiment, load_tasks, resolve_experiment

if TYPE_CHECKING:
    from .grade import grade_experiment
    from .plan import plan_experiment
    from .report import build_report
    from .run import run_experiment
    from .summary import RunSummary, summarize_run

# A worker importing core.bundle must not pull the experiment orchestrators
# back into the child. Load each operation only when a caller requests it.
_OPERATIONS = {
    "RunSummary": "summary",
    "build_report": "report",
    "grade_experiment": "grade",
    "plan_experiment": "plan",
    "run_experiment": "run",
    "summarize_run": "summary",
}


def __getattr__(name: str) -> Any:
    if name not in _OPERATIONS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f".{_OPERATIONS[name]}", __name__), name)


__all__ = [
    "ExperimentRecord",
    "ExperimentSpec",
    "GradeRecord",
    "ProgressCallback",
    "ProgressEvent",
    "RunSummary",
    "TaskSpec",
    "TrialRecord",
    "build_report",
    "grade_experiment",
    "load_experiment",
    "load_tasks",
    "plan_experiment",
    "resolve_experiment",
    "run_experiment",
    "summarize_run",
]
