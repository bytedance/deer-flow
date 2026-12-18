"""Plan stages and preview of the proposed experiment."""

from pathlib import Path

from ...core.bundle import ExperimentRecord
from ...core.progress import ProgressEvent
from ...core.spec import ExperimentSpec, TaskSpec
from .console import title
from .experiment import design_rows, model_info, planned_size, preview, run_mode
from .formatting import fields, next_command, plain
from .locations import Locations


def plan_stage(event: ProgressEvent) -> str:
    match event.phase:
        case "checking":
            return f"Checking {event.name} settings, tasks and scripts"
        case "staging":
            return "Staging inputs and hashing task files"
        case "assembling":
            return f"[{event.current}/{event.total}] Assembling {event.arm} agent for {event.task_id}"
        case "comparing":
            return "Comparing agent settings, tools and middleware"
        case "saving":
            return "Saving the plan and agent descriptions"
        case _:
            raise ValueError(f"Unknown plan phase {event.phase}")


def plan_summary(record: ExperimentRecord, spec: ExperimentSpec, tasks: list[TaskSpec], experiment: str, out: Path | None, *, where: Locations | None = None) -> str:
    """Summarize what changed and what a *future* run would execute.

    ``where`` names the layout the plan was saved in. Without it the plan is a preview for an ordinary run.
    """
    models, model_mode = model_info(spec, tasks)
    where = where or Locations(out=out)
    rows = [
        *design_rows(record, spec),
        ("Tasks", preview(list(record.tasks))),
        ("Planned run", planned_size(len(record.tasks), record.trials)),
        ("Run mode", run_mode(models, model_mode, previewing=True)),
    ]
    if where.plan_file:
        rows.append(("Saved", str(where.plan_file)))
    command = where.run_command(experiment, live=model_mode != "scripted")
    next_step = next_command(command) if command else "Next  Locate the saved design before running."
    return f"{title('Plan ready')}  {plain(record.name)}  |  0 model calls\n\n{fields(rows)}\n\n{next_step}"
