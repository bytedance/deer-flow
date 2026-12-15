"""Load inputs and invoke the benchmark. Defer heavy imports until progress is visible."""

from __future__ import annotations

import argparse
import json
import shlex
import time

from .. import core
from ..core.bundle import GRADES_FILE, REPORT_JSON_FILE, REPORT_MD_FILE, stray_trial_directories
from .presentation.console import diagnostic


def _load(experiment: str) -> tuple[core.ExperimentSpec, list[core.TaskSpec]]:
    spec = core.load_experiment(core.resolve_experiment(experiment))
    return spec, core.load_tasks(spec.tasks)


def plan(args: argparse.Namespace) -> int:
    from .presentation.plan import plan_stage, plan_summary
    from .presentation.progress import Progress

    try:
        with Progress(enabled=not args.json) as display:
            spec, tasks = _load(args.experiment)
            record = core.plan_experiment(spec, tasks, out=args.out, progress=None if args.json else lambda event: display.show(plan_stage(event)))
    except (OSError, RuntimeError) as error:
        diagnostic(f"error: plan failed: {error}")
        return 1
    print(record.model_dump_json(indent=2) if args.json else plan_summary(record, spec, tasks, args.experiment, args.out))
    return 0


def run(args: argparse.Namespace) -> int:
    from .presentation.progress import Progress

    interrupted = False
    view = None
    try:
        with Progress(enabled=not args.json) as display:
            from .presentation.run import RunView

            spec, tasks = _load(args.experiment)
            view = RunView(display, spec, tasks, args.out)
            records = core.run_experiment(spec, tasks, out=args.out, live=args.live, progress=view)
    except KeyboardInterrupt:
        if view is None:
            raise
        interrupted = True
        records = None
    except (OSError, RuntimeError) as error:
        diagnostic(f"error: run failed: {error}")
        return 1

    elapsed = time.monotonic() - display.started
    summary = view.result(records)
    if args.json:
        print(json.dumps(summary.data(elapsed, interrupted), indent=2))
    else:
        from .presentation.run_summary import render_summary

        print(render_summary(summary, elapsed, interrupted))
    if interrupted:
        diagnostic("Run interrupted. Trials that did not start have no record.")
        return 130
    if records and all(record.status == "harness_error" for record in records):
        # Nothing ran. A caller that only reads the exit code must not take this for a result.
        diagnostic("error: every trial failed in the harness; see gateway.log in a trial directory")
        return 1
    return 0


def grade(args: argparse.Namespace) -> int:
    # Without ``--tasks`` a trial is graded with the copy of its task that ``plan`` staged.
    grades = core.grade_experiment(args.out, tasks_dir=args.tasks)
    for stray in stray_trial_directories(args.out):
        diagnostic(f"ignored {stray}: not a trial directory (trials/<task>/<arm>/<repetition>)")
    counts: dict[str, int] = {}
    for grade in grades:
        counts[grade.triage] = counts.get(grade.triage, 0) + 1
    print(f"{len(grades)} trials graded: " + ", ".join(f"{count} {triage}" for triage, count in sorted(counts.items())))
    return 0


def report(args: argparse.Namespace) -> int:
    from ..core.report import planned_setting
    from .presentation.formatting import next_command
    from .presentation.progress import Progress
    from .presentation.report import FIRST_STAGE, ReportView, render_summary

    out = args.out
    # Refuse before build_report can read anything, so a wrong path changes nothing.
    if not out.is_dir():
        diagnostic(f"error: no output directory at {out}; pass the directory that run wrote and grade graded")
        return 2
    if not (out / GRADES_FILE).is_file():
        diagnostic(f"error: {out} has no {GRADES_FILE}; grade the trials first")
        diagnostic(next_command(f"grade {shlex.quote(str(out))}"))
        return 2
    machine = args.json or args.markdown
    view = None
    try:
        with Progress(enabled=not machine, first=FIRST_STAGE) as display:
            view = ReportView(display)
            # The view follows a machine mode as well: its display is off, and it still knows how far saving got.
            report = core.build_report(out, progress=view)
            view.saved = True
        if args.json:
            # The document as written, which already ends with a newline.
            text = (out / REPORT_JSON_FILE).read_text(encoding="utf-8").removesuffix("\n")
        elif args.markdown:
            text = (out / REPORT_MD_FILE).read_text(encoding="utf-8")
        else:
            spec, mode = planned_setting(out, report)
            text = render_summary(report, out, spec, mode, verbose=args.verbose)
    except KeyboardInterrupt:
        if view is None:
            raise
        diagnostic(view.interrupted())
        return 130
    except (OSError, RuntimeError) as error:
        diagnostic(f"error: report failed: {error}")
        return 1
    print(text)
    return 0


def validate_tasks(args: argparse.Namespace) -> int:
    from ..core.checks import validate_task

    failed = False
    for task in core.load_tasks(args.tasks or None):
        problems = validate_task(task)
        failed |= bool(problems)
        print(f"{task.id}: " + ("ok" if not problems else "; ".join(problems)))
    return 1 if failed else 0
