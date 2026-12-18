"""Plan stages and preview of the proposed experiment."""

from pathlib import Path

from ...core.bundle import EXPERIMENT_FILE, ExperimentRecord
from ...core.progress import ProgressEvent
from ...core.spec import ExperimentSpec, TaskSpec
from .console import title
from .experiment import agent_diff, model_info, planned_size, preview, setting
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
    live = model_mode != "scripted"
    mode = f"{models} (requires --live, provider charges may apply)" if live else "Scripted model. This checks the pipeline only."
    rows = [
        ("Setting", setting(spec)),
        ("Agent diff", agent_diff(record)),
        ("Tasks", preview(list(record.tasks))),
        ("Planned run", planned_size(len(record.tasks), record.trials)),
        ("Run mode", mode),
    ]
    saved = where.plan_file if where is not None else out / EXPERIMENT_FILE if out is not None else None
    if saved is not None:
        rows.append(("Saved", str(saved)))
    command = (where or Locations()).run_command(experiment, live=live)
    return f"{title('Plan ready')}  {plain(record.name)}  |  0 model calls\n\n{fields(rows)}\n\n{next_command(command)}"
