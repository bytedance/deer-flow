"""Plan once and execute each staged trial in the experimental order."""

from pathlib import Path

from .bundle import TrialRecord, file_sha256, load_staged_task, read_experiment, staged_scripts_dir
from .comparison import pair_reason
from .config import KILL_GRACE_SECONDS
from .plan import prepare_plan, trial_references
from .progress import ProgressCallback, emit
from .spec import Comparison, ExperimentSpec, TaskSpec, script_path, trial_order


def trial_progress(directory: Path) -> tuple[str | None, int]:
    """Return the observed phase and number of started turns without exposing run IDs."""
    from ..runtime import process

    return process.trial_progress(directory)


def schedule(spec: ExperimentSpec, tasks: list[TaskSpec]) -> list[tuple[TaskSpec, str, int]]:
    """``(task, arm, rep)`` in execution order.

    Per repetition and task both arms run back to back, and the arm that goes
    first alternates between repetitions, so provider drift over time does not
    line up with one arm.
    """
    by_id = {task.id: task for task in tasks}
    return [(by_id[task_id], arm, rep) for task_id, arm, rep in trial_order(list(by_id), spec.trials)]


def run_experiment(
    spec: ExperimentSpec,
    tasks: list[TaskSpec],
    *,
    out: Path,
    live: bool = False,
    scripts_dir: Path | None = None,
    kill_grace_seconds: float = KILL_GRACE_SECONDS,
    progress: ProgressCallback | None = None,
) -> list[TrialRecord]:
    """Plan, then run every trial one at a time. Returns the trial records in order.

    ``plan`` stages every task and script into ``out``. Before each trial the
    staged copy of the task is loaded and checked against the plan's digests,
    and the staged script against the plan's SHA-256; a copy that changed stops
    the run with an error that names the task. Every trial is given the staged
    copies, so a change to ``tasks/`` or to a source script while the run is
    under way reaches no trial.
    """
    out = Path(out).absolute()
    prepare_plan(spec, tasks, out=out, scripts_dir=scripts_dir, purpose="live" if live else "offline", progress=progress)
    return _execute_plan(spec, tasks, out=out, kill_grace_seconds=kill_grace_seconds, progress=progress)


def _execute_plan(spec: ExperimentSpec, tasks: list[TaskSpec], *, out: Path, kill_grace_seconds: float = KILL_GRACE_SECONDS, progress: ProgressCallback | None = None) -> list[TrialRecord]:
    """Execute a checked, staged design. Never assemble a replacement plan."""
    # Execute against the same redacted plan that grade and report will consume.
    experiment = read_experiment(out)
    if experiment is None:
        raise ValueError(f"plan wrote no experiment record to {out}")
    emit(progress, "planned", plan=experiment)
    names = sorted(trial_references(spec, tasks))

    from ..runtime import process

    records = []
    trials = schedule(spec, tasks)
    for order, (task, arm, rep) in enumerate(trials):
        if (experiment.subjects or experiment.batch) and (spec.model_dump(mode="json") != experiment.spec or read_experiment(out) != experiment):
            raise ValueError("source comparison definition or plan drift")
        try:
            staged = load_staged_task(out, task.id, experiment)
        except ValueError as error:
            raise ValueError(f"{error}; the arms would not get the planned input, so the run stops here") from error
        script = None
        if task.id in experiment.scripts:
            script = script_path(staged, staged_scripts_dir(out))
            if script.is_symlink() or not script.is_file() or file_sha256(script) != experiment.scripts[task.id]:
                raise ValueError(f"the plan's copy of the script of task {task.id} was changed or lost after planning; the arms would not play the planned script, so the run stops here")
        emit(progress, "trial_started", task_id=task.id, arm=arm, rep=rep, current=order + 1, total=len(trials), turns=len(staged.turns))
        records.append(
            process.run_trial(
                spec,
                staged,
                arm,
                rep,
                order=order,
                out=out,
                planned_fingerprint=experiment.fingerprints[arm][task.id],
                script=script,
                kill_grace_seconds=kill_grace_seconds,
                redact_names=names,
                progress=progress,
            )
        )
    _refuse_identical_pairs(records, experiment.comparison)
    return records


def _refuse_identical_pairs(records: list[TrialRecord], rule: Comparison | None = None) -> None:
    """Fail the run when both arms of a pair ran the same agent.

    Plan refuses identical arms, and a trial whose agent differs from the plan
    is a harness error, so this only fires if both guards were bypassed. It is
    checked anyway: comparing an agent with itself must never pass silently.
    """
    by_pair: dict[tuple[str, int], dict[str, str | None]] = {}
    for record in records:
        by_pair.setdefault((record.task_id, record.rep), {})[record.arm] = record.assembly_fingerprint
    identical = [f"{task_id} rep {rep}" for (task_id, rep), arms in by_pair.items() if pair_reason(rule, arms.get("control"), arms.get("treatment")) == "identical_assembly"]
    if identical:
        raise ValueError(f"both arms ran the same agent in: {', '.join(identical)}; the comparison is void")
