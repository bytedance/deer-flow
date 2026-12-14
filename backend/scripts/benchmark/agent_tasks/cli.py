"""Command line for the agent task evals. Run from ``backend/``:

    python -m scripts.benchmark.agent_tasks plan <experiment> [--json] [--out <dir>]
    python -m scripts.benchmark.agent_tasks run <experiment> --out <dir>
    python -m scripts.benchmark.agent_tasks grade <dir> [--tasks <dir>]
    python -m scripts.benchmark.agent_tasks report <dir>
    python -m scripts.benchmark.agent_tasks validate-tasks

``plan`` stops the Gateway at assembly. Only ``run --live`` may call a provider.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .bundle import REPORT_MD_FILE, stray_trial_directories
from .spec import ExperimentSpec, TaskSpec, load_experiment, load_tasks, resolve_experiment


def _load(experiment: str) -> tuple[ExperimentSpec, list[TaskSpec]]:
    spec = load_experiment(resolve_experiment(experiment))
    return spec, load_tasks(spec.tasks)


def _plan(args: argparse.Namespace) -> int:
    from .plan_output import plan_progress, plan_summary

    try:
        with plan_progress(enabled=not args.json) as progress:
            from .plan import plan_experiment

            spec, tasks = _load(args.experiment)
            record = plan_experiment(spec, tasks, out=args.out, progress=progress)
    except (OSError, RuntimeError) as error:
        print(f"error: plan failed: {error}", file=sys.stderr)
        return 1
    print(record.model_dump_json(indent=2) if args.json else plan_summary(record, spec, tasks, args.experiment, args.out))
    return 0


def _run(args: argparse.Namespace) -> int:
    from .trial import run_experiment

    spec, tasks = _load(args.experiment)
    records = run_experiment(spec, tasks, out=args.out, live=args.live)
    counts: dict[str, int] = {}
    for record in records:
        counts[record.status] = counts.get(record.status, 0) + 1
    print(f"{len(records)} trials: " + ", ".join(f"{count} {status}" for status, count in sorted(counts.items())))
    if records and counts.get("harness_error") == len(records):
        # Nothing ran. A caller that only reads the exit code must not take this for a result.
        print("error: every trial failed in the harness; see gateway.log in a trial directory", file=sys.stderr)
        return 1
    return 0


def _grade(args: argparse.Namespace) -> int:
    from .checks import grade_output

    # Without ``--tasks`` a trial is graded with the copy of its task that ``plan`` staged.
    grades = grade_output(args.out) if args.tasks is None else grade_output(args.out, tasks_dir=args.tasks)
    for stray in stray_trial_directories(args.out):
        print(f"ignored {stray}: not a trial directory (trials/<task>/<arm>/<repetition>)", file=sys.stderr)
    counts: dict[str, int] = {}
    for grade in grades:
        counts[grade.triage] = counts.get(grade.triage, 0) + 1
    print(f"{len(grades)} trials graded: " + ", ".join(f"{count} {triage}" for triage, count in sorted(counts.items())))
    return 0


def _report(args: argparse.Namespace) -> int:
    from .report import build_report

    build_report(args.out)
    print((args.out / REPORT_MD_FILE).read_text(encoding="utf-8"))
    return 0


def _validate_tasks(args: argparse.Namespace) -> int:
    from .checks import validate_task

    failed = False
    for task in load_tasks(args.tasks or None):
        problems = validate_task(task)
        failed |= bool(problems)
        print(f"{task.id}: " + ("ok" if not problems else "; ".join(problems)))
    return 1 if failed else 0


def _output_directory(value: str) -> Path:
    """An absolute path. A trial process runs in its own directory, where a relative path would name another place."""
    return Path(value).resolve()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.benchmark.agent_tasks", description="End-to-end lead-agent task evals with paired arms.")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="Preview the experiment without calling a model", description="Compare the assembled agents and preview the trial count without calling a model. Progress goes to stderr.")
    plan.add_argument("experiment", help="A file, or a name in experiments/")
    plan.add_argument("--json", action="store_true", help="Print the full plan as JSON without progress messages")
    plan.add_argument("--out", type=_output_directory, default=None, help="Also write experiment.json and the arm records here")
    plan.set_defaults(handler=_plan)

    run = sub.add_parser("run", help="Run every trial through a real Gateway and collect evidence")
    run.add_argument("experiment", help="A file, or a name in experiments/")
    run.add_argument("--out", type=_output_directory, required=True)
    run.add_argument("--live", action="store_true", help="Allow a model block that calls a provider")
    run.set_defaults(handler=_run)

    grade = sub.add_parser("grade", help="Grade collected evidence; no Gateway and no model call")
    grade.add_argument("out", type=_output_directory)
    grade.add_argument(
        "--tasks",
        type=_output_directory,
        default=None,
        metavar="DIR",
        help="Grade with the tasks in DIR and not with the copies the plan staged, for a run whose checks were fixed afterwards; the report says so",
    )
    grade.set_defaults(handler=_grade)

    report = sub.add_parser("report", help="Compare the arms from grades.jsonl")
    report.add_argument("out", type=_output_directory)
    report.set_defaults(handler=_report)

    validate = sub.add_parser("validate-tasks", help="Run each task's checks over its reference and negative trees")
    validate.add_argument("tasks", nargs="*", help="Task ids; every task when omitted")
    validate.set_defaults(handler=_validate_tasks)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if args.command == "plan":
            print("Plan interrupted.", file=sys.stderr)
            return 130
        # ``run`` has already ended the running trial and recorded it as interrupted.
        print("interrupted; the trials that did not run have no record", file=sys.stderr)
        return 130
