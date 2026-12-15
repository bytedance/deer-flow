"""Load inputs and invoke the benchmark. Defer heavy imports until progress is visible."""

from __future__ import annotations

import argparse
import json
import shlex
import time
from pathlib import Path

from .. import core
from ..core.bundle import GRADES_FILE, REPORT_JSON_FILE, REPORT_MD_FILE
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


def _refuse(message: str, command: str | None = None) -> int:
    """End a command whose input is wrong before it reads or writes anything."""
    from .presentation.formatting import next_command, plain

    diagnostic(plain(f"error: {message}"))
    if command:
        diagnostic(next_command(command))
    return 2


def _not_a_run(out: Path) -> str:
    return f"{out} is not a directory. Pass the output directory of a run (run EXPERIMENT --out DIR)."


def _grade_file_id(path: Path) -> int:
    try:
        return path.lstat().st_ino
    except FileNotFoundError:
        return 0


def grade(args: argparse.Namespace) -> int:
    from .presentation.formatting import plain
    from .presentation.progress import Progress

    # Refuse before the first stage is shown: nothing has been read yet.
    if not args.out.is_dir():
        return _refuse(_not_a_run(args.out))
    if args.tasks is not None and not args.tasks.is_dir():
        return _refuse(f"--tasks {args.tasks} is not a directory. Pass a directory of tasks, or leave --tasks out to grade with the copies the plan staged.")
    path = args.out / GRADES_FILE
    before = None
    try:
        with Progress(enabled=not args.json, first="Reading experiment plan") as display:
            from .presentation.grade import render_grade, show_grade_progress

            before = _grade_file_id(path)
            _, summary = core.grade_with_summary(args.out, tasks_dir=args.tasks, progress=None if args.json else lambda event: show_grade_progress(display, event))

        for stray in summary.stray_directories:
            diagnostic(plain(f"ignored {stray}: not a trial directory (trials/<task>/<arm>/<repetition>)"))
        if not summary.found:
            return _refuse(f"{args.out} holds no trial, so nothing was graded and grades.jsonl was not changed. Pass the output directory of a run (run EXPERIMENT --out DIR).")
        print(json.dumps(summary.data(), indent=2) if args.json else render_grade(summary, args.verbose))
        return 0
    except KeyboardInterrupt:
        # A signal can arrive after the atomic rename but before the writer returns.
        try:
            changed = before is not None and _grade_file_id(path) != before
        except OSError:
            diagnostic("Grade interrupted. Could not check grades.jsonl. Run grade again.")
        else:
            diagnostic("Grade interrupted. grades.jsonl was written." if changed else "Grade interrupted. grades.jsonl was not changed.")
        return 130
    except (OSError, RuntimeError) as error:
        diagnostic(plain(f"error: grade failed: {error}"))
        return 1


def report(args: argparse.Namespace) -> int:
    from ..core.report import planned_setting
    from .presentation.formatting import plain
    from .presentation.progress import Progress
    from .presentation.report import FIRST_STAGE, ReportView, render_summary

    out = args.out
    # Refuse before build_report can read anything, so a wrong path changes nothing.
    if not out.is_dir():
        return _refuse(_not_a_run(out))
    if not (out / GRADES_FILE).is_file():
        return _refuse(f"{out} has no {GRADES_FILE}. Grade the trials first.", f"grade {shlex.quote(str(out))}")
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
    # A figure too large for a float stops the computation before anything is written.
    except (OSError, RuntimeError, ArithmeticError) as error:
        diagnostic(plain(f"error: report failed: {error}"))
        return 1
    try:
        # Outside the failure handler: a closed stdout is not a failed report. Both files are written by now.
        print(text)
    except KeyboardInterrupt:
        diagnostic(view.interrupted())
        return 130
    return 0


def validate_tasks(args: argparse.Namespace) -> int:
    from ..core.checks import validate_task

    failed = False
    for task in core.load_tasks(args.tasks or None):
        problems = validate_task(task)
        failed |= bool(problems)
        print(f"{task.id}: " + ("ok" if not problems else "; ".join(problems)))
    return 1 if failed else 0
