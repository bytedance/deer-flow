"""Load inputs and invoke the benchmark. Defer heavy imports until progress is visible."""

from __future__ import annotations

import argparse
import json
import sys
import time

from ..bundle import REPORT_MD_FILE, stray_trial_directories
from ..spec import ExperimentSpec, TaskSpec, load_experiment, load_tasks, resolve_experiment


def _load(experiment: str) -> tuple[ExperimentSpec, list[TaskSpec]]:
    spec = load_experiment(resolve_experiment(experiment))
    return spec, load_tasks(spec.tasks)


def plan(args: argparse.Namespace) -> int:
    from .presentation.plan import plan_stage, plan_summary
    from .presentation.progress import Progress

    try:
        with Progress(enabled=not args.json) as display:
            from ..plan import plan_experiment

            spec, tasks = _load(args.experiment)
            record = plan_experiment(spec, tasks, out=args.out, progress=None if args.json else lambda event: display.show(plan_stage(event)))
    except (OSError, RuntimeError) as error:
        print(f"error: plan failed: {error}", file=sys.stderr)
        return 1
    print(record.model_dump_json(indent=2) if args.json else plan_summary(record, spec, tasks, args.experiment, args.out))
    return 0


def run(args: argparse.Namespace) -> int:
    from .presentation.progress import Progress

    interrupted = False
    view = None
    try:
        with Progress(enabled=not args.json) as display:
            from ..trial import run_experiment
            from .presentation.run import RunView

            spec, tasks = _load(args.experiment)
            view = RunView(display, spec, tasks, args.out)
            records = run_experiment(spec, tasks, out=args.out, live=args.live, progress=view)
    except KeyboardInterrupt:
        if view is None:
            raise
        interrupted = True
        records = None
    except (OSError, RuntimeError) as error:
        print(f"error: run failed: {error}", file=sys.stderr)
        return 1

    elapsed = time.monotonic() - display.started
    summary = view.result(records)
    if args.json:
        print(json.dumps(summary.data(elapsed, interrupted), indent=2))
    else:
        print(summary.render(elapsed, interrupted))
    if interrupted:
        print("Run interrupted. Trials that did not start have no record.", file=sys.stderr)
        return 130
    if records and all(record.status == "harness_error" for record in records):
        # Nothing ran. A caller that only reads the exit code must not take this for a result.
        print("error: every trial failed in the harness; see gateway.log in a trial directory", file=sys.stderr)
        return 1
    return 0


def grade(args: argparse.Namespace) -> int:
    from ..checks import grade_output

    # Without ``--tasks`` a trial is graded with the copy of its task that ``plan`` staged.
    grades = grade_output(args.out) if args.tasks is None else grade_output(args.out, tasks_dir=args.tasks)
    for stray in stray_trial_directories(args.out):
        print(f"ignored {stray}: not a trial directory (trials/<task>/<arm>/<repetition>)", file=sys.stderr)
    counts: dict[str, int] = {}
    for grade in grades:
        counts[grade.triage] = counts.get(grade.triage, 0) + 1
    print(f"{len(grades)} trials graded: " + ", ".join(f"{count} {triage}" for triage, count in sorted(counts.items())))
    return 0


def report(args: argparse.Namespace) -> int:
    from ..report import build_report

    build_report(args.out)
    print((args.out / REPORT_MD_FILE).read_text(encoding="utf-8"))
    return 0


def validate_tasks(args: argparse.Namespace) -> int:
    from ..checks import validate_task

    failed = False
    for task in load_tasks(args.tasks or None):
        problems = validate_task(task)
        failed |= bool(problems)
        print(f"{task.id}: " + ("ok" if not problems else "; ".join(problems)))
    return 1 if failed else 0
