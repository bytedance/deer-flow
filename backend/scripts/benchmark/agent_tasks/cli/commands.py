"""Load inputs and invoke the benchmark. Defer heavy imports until progress is visible."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import time
from contextlib import nullcontext
from pathlib import Path

from .. import core
from ..core.bundle import GRADES_FILE, REPORT_JSON_FILE, REPORT_MD_FILE
from .presentation.console import diagnostic


def failure(prefix: str, error: BaseException) -> None:
    """Report an error without input values, author-written keys or quoted file lines, and say where to look."""
    from ..core.diagnostics import REASONS, controlled_reason, safe_message
    from .presentation.formatting import plain

    diagnostic(plain(f"{prefix}{safe_message(error)}"))
    if (reason := controlled_reason(error)) is not None:
        diagnostic(f"  {reason}: {REASONS[reason]}")


def _load(experiment: str) -> tuple[core.ExperimentSpec, list[core.TaskSpec]]:
    spec = core.load_experiment(core.resolve_experiment(experiment))
    return spec, spec.load_tasks()


def plan(args: argparse.Namespace) -> int:
    if args.archive or args.batch:
        return archived(args)
    from .presentation.plan import plan_stage, plan_summary
    from .presentation.progress import Progress

    try:
        with Progress(enabled=not args.json) as display:
            spec, tasks = _load(args.experiment)
            record = core.plan_experiment(spec, tasks, out=args.out, progress=None if args.json else lambda event: display.show(plan_stage(event)))
    except (OSError, RuntimeError) as error:
        failure("error: plan failed: ", error)
        return 1
    print(record.model_dump_json(indent=2) if args.json else plan_summary(record, spec, tasks, args.experiment, args.out))
    return 0


def run(args: argparse.Namespace) -> int:
    if args.from_plan:
        return archived(args)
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
        failure("error: run failed: ", error)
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


def _refuse_lines(message: str, lines: list[str]) -> int:
    from .presentation.formatting import plain

    diagnostic(plain(f"error: {message}"))
    for line in lines:
        diagnostic(plain(line))
    return 2


def _frozen_by_a_batch(out: Path) -> bool:
    """Whether the plan in ``out`` carries a batch: evidence of an archive, also when its index is gone or damaged."""
    from ..core.bundle import read_experiment

    try:
        record = read_experiment(out)
    except (OSError, ValueError):
        return False
    return bool(record and record.batch)


def _refuse_archived(out: Path, command: str, tasks: Path | None = None) -> int | None:
    """Point an ordinary ``grade`` or ``report`` of an archived run to the archive form, before anything is read."""
    from .presentation.archive import archived_run_refusal
    from .presentation.locations import Locations

    where = Locations.detect(out)
    if not where.archived or where.root is None:
        return None
    return _refuse_lines(*archived_run_refusal(out, where.root, command, tasks=tasks))


def _grade_file_id(path: Path) -> int:
    try:
        return path.lstat().st_ino
    except FileNotFoundError:
        return 0


def grade(args: argparse.Namespace) -> int:
    if args.archive:
        return archived(args)
    from .presentation.formatting import plain
    from .presentation.progress import Progress

    # Refuse before the first stage is shown: nothing has been read yet.
    if not args.out.is_dir():
        return _refuse(_not_a_run(args.out))
    if (refused := _refuse_archived(args.out, "grade", args.tasks)) is not None:
        return refused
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
        failure("error: grade failed: ", error)
        return 1


def report(args: argparse.Namespace) -> int:
    if args.archive or args.grade_id:
        return archived(args)
    from ..core.report import planned_setting
    from .presentation.progress import Progress
    from .presentation.report import FIRST_STAGE, ReportView, render_summary

    out = args.out
    # Refuse before build_report can read anything, so a wrong path changes nothing.
    if not out.is_dir():
        return _refuse(_not_a_run(out))
    if (refused := _refuse_archived(out, "report")) is not None:
        return refused
    if not (out / GRADES_FILE).is_file():
        if _frozen_by_a_batch(out):
            return _refuse(
                f"{out} holds evidence that an archive batch froze, and no archive index names it. Restore index.json of its archive, then run this report again: with the index back it lists what the run allows, and it writes nothing."
            )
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
        failure("error: report failed: ", error)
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
    if args.experiment and args.tasks:
        return _refuse("choose task IDs or --experiment")
    tasks = _load(args.experiment)[1] if args.experiment else core.load_tasks(args.tasks or None)
    for task in tasks:
        problems = validate_task(task)
        failed |= bool(problems)
        print(f"{task.id}: " + ("ok" if not problems else "; ".join(problems)))
    return 1 if failed else 0


def _archive_command(args: argparse.Namespace, batch: str | None, design: Path | None, directory: Path | None, grade_id: str | None) -> str:
    """Reproducible archive-relative arguments for the event, never raw paths or invalid input."""
    name = getattr(args, "experiment", "")
    name = name if re.fullmatch("[a-z0-9][a-z0-9-]*", name) else "<definition>"
    if args.command == "run":
        key = design.name if re.fullmatch("[a-f0-9]{32}", design.name) else "<design>"
        command = f"run {name} --from-plan designs/{key}"
    elif args.command in ("grade", "report"):
        key = directory.name if re.fullmatch("[a-f0-9]{32}", directory.name) else "<run>"
        command = f"{args.command} runs/{key} --archive ."
        if getattr(args, "tasks", None):
            command += " --tasks <override>"
        if grade_id and re.fullmatch("[a-f0-9]{32}", grade_id):
            command += " --grade-id " + grade_id
    else:
        command = f"{args.command} {name} --archive . --batch {batch}"
    if getattr(args, "live", False):
        command += " --live"
    if args.json:
        command += " --json"
    return command


def archived(args: argparse.Namespace) -> int:
    from ..core.archive import Archive, Refusal
    from .presentation.archive import ArchiveView, Invocation, present, write_document, wrong_archive_refusal
    from .presentation.locations import Locations

    pipeline = args.command == "pipeline"
    root = args.from_plan.parent.parent if args.command == "run" else args.archive
    if not root:
        return _refuse("choose --archive ROOT with a batch or grade ID")
    if args.command == "run" and (args.from_plan.parent.name != "designs" or not (root / "index.json").is_file()):
        return _refuse("use --from-plan ROOT/designs/ID")
    if args.command in ("grade", "report") and not (root / "index.json").is_file():
        owner = Locations.detect(args.out)
        if owner.archived and owner.root is not None and owner.root != root:
            return _refuse_lines(*wrong_archive_refusal(args.out, owner.root, args.command, grade_id=getattr(args, "grade_id", None), tasks=getattr(args, "tasks", None)))
        return _refuse("pass the existing archive of this run")
    markdown = getattr(args, "markdown", False)
    # --json and --markdown each print one document. Neither shows progress.
    view = ArchiveView(
        Invocation(
            root=root.resolve(),
            experiment=getattr(args, "experiment", None),
            batch=getattr(args, "batch", None),
            live=getattr(args, "live", False),
            verbose=getattr(args, "verbose", False),
            run=getattr(args, "out", None),
            tasks=getattr(args, "tasks", None),
        ),
        human=not (args.json or markdown),
    )
    archive = Archive(root, progress=view.progress, observer=view.observe)
    batch = getattr(args, "batch", None)
    stages = ("validate", "plan", "run", "grade", "report") if pipeline else (args.command,)
    events = []
    failed = None
    design = getattr(args, "from_plan", None)
    directory = getattr(args, "out", None)
    grade_id = getattr(args, "grade_id", None)
    try:
        with archive.writer():
            for stage in stages:

                def action(event, stage=stage):
                    if stage == "validate":
                        archive.validate(event, args.experiment)
                    elif stage == "plan":
                        archive.freeze(event, args.experiment)
                    elif stage == "run":
                        archive.execute(event, args.experiment, design, args.live)
                    elif stage == "grade":
                        archive.score(event, directory, getattr(args, "tasks", None))
                    elif stage == "report":
                        if not grade_id:
                            raise Refusal("specify --grade-id for this report")
                        archive.render(event, directory, grade_id)

                command = _archive_command(args, batch, design, directory, grade_id)
                with view.stage(stage) if not failed else nullcontext():
                    event = archive.record(stage, command, None if failed else action, batch=batch, reason=f"skipped after {failed['stage']}" if failed else "")
                events.append(event)
                if event["exit"] and not failed:
                    failed = event
                if event["status"] != "skipped":
                    view.finished(event, last=stage == stages[-1] or bool(event["exit"]))
                if stage == "plan":
                    design = root / "designs" / event["id"]
                    directory = root / "runs" / event["id"]
                if stage == "grade":
                    grade_id = event["id"]
    except Refusal as exc:
        return _refuse(str(exc))
    except (ValueError, OSError, RuntimeError) as exc:
        diagnostic(f"archive error ({type(exc).__name__})")
        return 1
    if markdown:
        report = events[-1]
        if report["status"] == "complete":
            # The report that this call published, byte for byte, through the guarded write of every result.
            write_document((root / "reports" / report["id"] / REPORT_MD_FILE).read_bytes())
        elif report.get("reason"):
            diagnostic(f"report {report['status']}: {report['reason']}")
    else:
        present(view.call, events, machine=args.json, view=view)
    return failed["exit"] if failed else 0
