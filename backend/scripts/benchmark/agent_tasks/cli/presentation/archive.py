"""Follow archive stages with the ordinary progress and summaries, then show the flow and the next legal step.

Each stage shows the same progress on stderr as its ordinary command and, when
it produced a result, the same summary on stdout with archive paths. The flow
block at the end comes from the archive events only: identifiers, statuses,
counters and reasons from a closed set. It keeps the state of the flow
(planned, recorded, completed, not started) apart from the outcome of the
tasks (passed, failed, unscored, valid pairs), and it names one next step that
the archive accepts, or says in words why none applies.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...core.progress import ProgressCallback, ProgressEvent
from ...core.stages import StageResult
from .console import diagnostic
from .formatting import fields, next_command, plain
from .locations import Locations, is_id, short
from .progress import Progress

FIRST = {
    "validate": "Validating the selected tasks",
    "plan": "Loading experiment and tasks",
    "run": "Checking the frozen design",
    "grade": "Reading experiment plan",
    "report": "Reading the plan and grades",
}
_COMMAND_PREFIX = next_command("")
_REFUSED_AGAIN = "this design has already been executed"
_LIVE = "a provider call needs explicit --live"
_CHANGED = "recorded files changed"


@dataclass
class Invocation:
    """What the caller asked for, for the next command. Paths are absolute."""

    root: Path
    experiment: str | None = None
    batch: str | None = None
    live: bool = False
    verbose: bool = False
    # The run that ``grade`` or ``report`` was given, for a refusal that ends before the archive names it.
    run: Path | None = None


@dataclass
class Step:
    """The next step after a flow: words, and a command only when the archive accepts it."""

    lines: list[str] = field(default_factory=list)
    command: str | None = None


def _emit(text: str) -> bool:
    """Print a result to stdout. False when its reader is gone: that ends the output, never the archive."""
    stream = sys.stdout
    try:
        print(text, file=stream, flush=True)
    except (OSError, ValueError):
        _discard(stream)
        return False
    return True


def _discard(stream: Any) -> None:
    """Point a stream whose reader is gone at the null device.

    What it still holds can then be flushed when the interpreter exits, so the
    exit status keeps reporting the stages and not the lost progress lines.
    """
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, stream.fileno())
        finally:
            os.close(null)
    except (AttributeError, OSError, ValueError):
        pass


def _without_commands(text: str) -> str:
    """A summary of a stage that a later stage of the same pipeline followed: its next command already ran."""
    return "\n".join(line for line in text.splitlines() if not line.startswith(_COMMAND_PREFIX)).rstrip()


class ArchiveView:
    """Progress and summaries of the stages of one archive invocation."""

    def __init__(self, call: Invocation, *, human: bool):
        self.call = call
        self.human = human
        self.display: Progress | None = None
        self.target: ProgressCallback | None = None
        self.results: dict[str, StageResult] = {}
        self.started = time.monotonic()
        self.summaries: list[str] = []
        # The reader of stdout went away, as in ``pipeline ... | head``: the stages go on without their summaries.
        self.closed = False

    # The two callbacks that ``core.archive.Archive`` receives.

    def progress(self, event: ProgressEvent) -> None:
        if self.target is not None:
            self.target(event)

    def observe(self, result: StageResult) -> None:
        self.results[result.stage] = result
        if result.stage == "run" and result.run is None and self.display is not None and result.spec is not None and result.directory is not None:
            from .run import RunView

            # A frozen design starts at ``planned``: RunView shows its header there and never assembles again.
            self.target = RunView(self.display, result.spec, list(result.tasks), result.directory, where=Locations(root=self.call.root, design_id=result.directory.name))

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Show the progress of one stage on stderr, and clear it before its summary reaches stdout."""
        self.results.pop(name, None)
        self.started = time.monotonic()
        if not self.human:
            yield
            return
        display = Progress(enabled=True, first=FIRST[name])
        shown = display.enabled
        try:
            with display:
                self.display = display
                self.target = self._follow(name, display)
                try:
                    yield
                finally:
                    self.display = None
                    self.target = None
        finally:
            if shown and not display.enabled:
                # A write to stderr failed and the display turned itself off.
                _discard(display.stream)

    @staticmethod
    def _follow(name: str, display: Progress) -> ProgressCallback | None:
        if name == "plan":
            from .plan import plan_stage

            return lambda event: display.show(plan_stage(event))
        if name == "grade":
            from .grade import show_grade_progress

            return lambda event: show_grade_progress(display, event)
        if name == "report":
            from .report import ReportView

            return ReportView(display)
        # ``run`` follows once the archive has checked the design (``observe``).
        return None

    def summary(self, event: dict[str, Any]) -> str | None:
        """The ordinary summary of the stage that wrote ``event``, with its archive paths, or ``None``."""
        result = self.results.get(event["stage"])
        if result is None:
            return None
        root = self.call.root
        elapsed = time.monotonic() - self.started
        if result.stage == "plan" and result.plan is not None and result.spec is not None and event["status"] == "complete":
            from .plan import plan_summary

            return plan_summary(result.plan, result.spec, list(result.tasks), self.call.experiment or "", result.directory, where=Locations(root=root, design_id=event["id"]))
        if result.stage == "run" and result.run is not None and is_id(event.get("run")):
            from .run_summary import render_summary

            return render_summary(result.run, elapsed, event["status"] == "interrupted", where=Locations(root=root, design_id=event["run"]))
        if result.stage == "grade" and result.grade is not None and event["status"] == "complete":
            from .grade import render_grade

            return render_grade(result.grade, self.call.verbose, where=Locations(root=root, design_id=event["run"], grade_id=event["id"]))
        if result.stage == "report" and result.report is not None and event["status"] == "complete":
            from ...core.report import planned_setting
            from .report import render_summary

            run = root / "runs" / event["run"]
            report = dict(result.report)
            spec, mode = planned_setting(run, report)
            where = Locations(root=root, design_id=event["run"], grade_id=event["grade"], report_id=event["id"])
            return render_summary(report, run, spec, mode, verbose=self.call.verbose, where=where)
        return None

    def finished(self, event: dict[str, Any], *, last: bool) -> None:
        """Print the summary of a finished stage. Within a pipeline only the last summary keeps its next command."""
        if not self.human:
            return
        try:
            text = self.summary(event)
        except Exception:
            # A display failure never changes the archive. The flow block below still names the files.
            diagnostic(f"{event['stage']}: the summary could not be shown; see {self.call.root / 'index.md'}")
            return
        if text is None:
            return
        if not last:
            text = _without_commands(text)
        self.summaries.append(text)
        if not self.closed:
            self.closed = not _emit(text + "\n")


# The flow block, from the archive events alone.


def _count(event: dict[str, Any], key: str) -> str:
    value = event.get(key)
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "?"


def _row(event: dict[str, Any]) -> str:
    stage, status = event["stage"], event["status"]
    parts = [f"{stage:<8}  {status:<11}  {short(event.get('id'))}"]
    if status == "skipped":
        pass
    elif stage == "plan" and "planned" in event:
        parts.append(f"Planned {_count(event, 'planned')} trials")
    elif stage == "run" and "recorded" in event:
        usage = "complete" if event.get("usage_complete") else "incomplete"
        parts.append(f"Recorded {_count(event, 'recorded')}/{_count(event, 'planned')}  |  Completed {_count(event, 'completed')}  |  Not started {_count(event, 'not_started')}  |  Usage {usage}")
    elif stage == "grade" and "passed" in event:
        parts.append(f"Passed {_count(event, 'passed')}  |  Failed {_count(event, 'failed')}  |  Unscored {_count(event, 'unscored')}")
    elif stage == "report" and "pairs" in event:
        parts.append(f"Grade {short(event.get('grade'))}  |  Valid pairs {_count(event, 'pairs')}  |  Pairs with complete usage {_count(event, 'cost_pairs')}")
    return "  " + "  ".join(parts)


def _paths(root: Path, events: list[dict[str, Any]]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for event in events:
        if event["status"] == "skipped":
            continue
        where = Locations(root=root, design_id=event.get("run") or event.get("design"), grade_id=event.get("grade"), report_id=event["id"] if event["stage"] == "report" else None)
        if event["stage"] == "plan" and event.get("design") and where.design:
            rows.append(("Design", str(where.design)))
        elif event["stage"] == "run" and event.get("recorded") is not None and where.run:
            rows.append(("Evidence", str(where.run)))
        elif event["stage"] == "grade" and event["status"] == "complete" and where.grades_file:
            rows.append(("Grades", str(where.grades_file)))
        elif event["stage"] == "report" and event["status"] == "complete" and where.report_markdown:
            rows.append(("Report", f"{where.report_markdown}  (of grade {short(event.get('grade'))})"))
    rows.append(("Index", str(root / "index.md")))
    return rows


def _quoted(path: Path) -> str:
    return shlex.quote(str(path))


def _plan_again(call: Invocation, batch: str | None) -> str | None:
    """Freeze a new design. Only a name or a path that the caller gave can be repeated."""
    batch = batch or call.batch
    if not call.experiment or batch not in ("smoke", "pilot", "formal"):
        return None
    return f"plan {shlex.quote(call.experiment)} --archive {_quoted(call.root)} --batch {batch}"


def _grade_versions(root: Path, run: str, rows: list[dict[str, Any]]) -> list[str]:
    """One line per complete grade of ``run``, with the command that reports it. Never a choice among them."""
    grades = [row for row in rows if row.get("stage") == "grade" and row.get("status") == "complete" and is_id(row.get("id"))]
    reports = [row for row in rows if row.get("stage") == "report" and row.get("status") == "complete"]
    lines = []
    for row in grades:
        written = [short(report.get("id")) for report in reports if report.get("grade") == row["id"]]
        state = f"reports {', '.join(written)}" if written else "no report yet"
        lines.append(f"  Grade {row['id']}  |  Passed {_count(row, 'passed')}  Failed {_count(row, 'failed')}  Unscored {_count(row, 'unscored')}  |  {state}")
        command = Locations(root=root, design_id=run, grade_id=row["id"]).report_command()
        if command:
            lines.append("    " + next_command(command).removeprefix("Next  "))
    return lines


def _history(root: Path, run: str | None) -> list[dict[str, Any]]:
    from ...core.archive import versions

    return versions(root, run) if is_id(run) else []


def next_step(call: Invocation, events: list[dict[str, Any]]) -> Step:
    """The next legal step after ``events``: what the archive accepts from here, never a consumed design again."""
    root = call.root
    ran = [event for event in events if event["status"] != "skipped"]
    if not ran:
        return Step(["Nothing ran."])
    failed = next((event for event in ran if event["exit"]), None)
    event = failed or ran[-1]
    stage, status, reason = event["stage"], event["status"], event.get("reason") or ""
    run = event.get("run") if is_id(event.get("run")) else None
    if run is None and call.run is not None and call.run.parent == root / "runs" and is_id(call.run.name):
        run = call.run.name
    where = Locations(root=root, design_id=run, grade_id=event.get("grade") if stage == "grade" else None)

    if stage == "validate":
        invalid = sorted(str(task) for task in (event.get("invalid_tasks") or {}))
        if invalid:
            return Step(["Fix the listed tasks; nothing was frozen."], "validate-tasks " + " ".join(shlex.quote(task) for task in invalid))
        command = f"pipeline {shlex.quote(call.experiment)} --archive {_quoted(root)} --batch {call.batch}" if call.experiment and call.batch else None
        return Step(["The experiment could not be validated; nothing was frozen. Correct the definition at the fields named above."], command)

    if stage == "plan":
        if status == "complete":
            design = Locations(root=root, design_id=event.get("design"))
            command = design.run_command(call.experiment, live=call.live) if call.experiment else None
            return Step(["Execute the frozen design once; a design runs only once."], command)
        return Step(["No design was frozen. Correct the cause above, then freeze a new design."], _plan_again(call, event.get("batch")))

    if stage == "run":
        recorded = event.get("recorded")
        rows = _history(root, run)
        if event.get("drift"):
            names = ", ".join(str(name) for name in event["drift"])
            return Step([f"The frozen design no longer matches: {names}. It never runs; freeze a new design from the current files."], _plan_again(call, event.get("batch")))
        if reason == _LIVE:
            design = Locations(root=root, design_id=event.get("design"))
            command = design.run_command(call.experiment, live=True) if call.experiment else None
            return Step(["This design calls a model provider (charges may apply). Pass --live to allow it; nothing has run yet."], command)
        if reason == _REFUSED_AGAIN:
            # The design is consumed. Its recorded trials can only be graded, as a new version.
            recorded_rows = [row for row in rows if row.get("stage") == "run" and row.get("recorded")]
            if not recorded_rows:
                return Step(["This design has been consumed without a recorded trial. Freeze a new design to run again."], _plan_again(call, event.get("batch")))
            lines = ["This design has been consumed: a design runs once. Its recorded trials can be graded as a new version."]
            versions = _grade_versions(root, run, rows) if run else []
            if versions:
                lines += ["Existing grades of this run:", *versions]
            return Step(lines, where.grade_command())
        if reason == _CHANGED:
            return Step(["The frozen design changed after it was recorded. It never runs; freeze a new design."], _plan_again(call, event.get("batch")))
        if recorded is None:
            # Refused before the design was copied: identity, foreign path or an unknown version.
            return Step(["Nothing ran. Pass --from-plan ROOT/designs/ID of a complete plan in this archive."])
        if status == "complete":
            return Step(["Grade the recorded trials; each grade is a new version of this run."], where.grade_command())
        lines = []
        if status == "interrupted":
            lines.append("The run was interrupted.")
        elif status == "partial":
            lines.append("The run ended before every planned trial completed.")
        elif status == "failed":
            lines.append("The run stopped with an error.")
        if not recorded:
            return Step([*lines, "No trial was recorded and the design is consumed. Freeze a new design to run again."], _plan_again(call, event.get("batch")))
        lines.append(f"{recorded} recorded trial(s) are kept and can be graded; the design is consumed and does not run again.")
        if again := _plan_again(call, event.get("batch")):
            lines += ["To run the missing trials, freeze a new design:", "  " + next_command(again).removeprefix("Next  ")]
        return Step(lines, where.grade_command())

    if stage == "grade":
        rows = _history(root, run)
        if status == "complete":
            versions = _grade_versions(root, run, rows) if run else []
            lines = ["Each grade is a version of its own; an earlier grade and its reports stay as they are."]
            if sum(row.get("stage") == "grade" and row.get("status") == "complete" for row in rows) > 1:
                lines += ["Grades of this run:", *versions]
            if not (event.get("passed") or event.get("failed")):
                return Step([*lines, "No trial was scored, so a report would compare nothing. Inspect the trials listed above."])
            return Step(lines, where.report_command())
        if reason == _CHANGED:
            return Step(["The recorded evidence changed after it was recorded. Do not grade it; compare the run directory with its event in index.md."])
        if reason == "no recorded trials for this execution":
            return Step(["This run recorded no trial, so there is nothing to grade. Freeze a new design to run again."], _plan_again(call, event.get("batch")))
        if run is None:
            return Step(["Pass a run of this archive: ROOT/runs/ID."])
        return Step(["No grade version was written. Correct the cause above, then grade again; this appends a new version."], Locations(root=root, design_id=run).grade_command())

    if stage == "report":
        rows = _history(root, run)
        if status == "complete":
            lines = [f"Report {short(event['id'])} is a new version for grade {short(event.get('grade'))}; earlier reports stay as they are."]
            if event.get("pairs") == 0:
                lines.append("No valid pair: the arms' pass rates are not compared.")
            return Step(lines)
        if reason == _CHANGED:
            return Step(["The recorded evidence or the grade changed after it was recorded. No report was written."])
        versions = _grade_versions(root, run, rows) if run else []
        if versions:
            return Step(["Name one grade version of this run; a report never picks one by itself:", *versions])
        if run is not None:
            return Step(["This run has no complete grade yet."], Locations(root=root, design_id=run).grade_command())
        return Step(["Pass a run of this archive: ROOT/runs/ID."])
    return Step()


def _hint(reason: str) -> str | None:
    from ...core.diagnostics import REASONS

    return next((text for name, text in REASONS.items() if reason.endswith(name)), None)


def present(call: Invocation, events: list[dict[str, Any]], *, machine: bool, view: ArchiveView | None = None) -> None:
    """Print the archive's JSON, or the flow block and the next step."""
    root = call.root
    if machine:
        print(json.dumps({"archive": str(root), "events": events}, indent=2))
        return
    for event in events:
        if event.get("reason") and event["status"] != "skipped":
            reason = event["reason"]
            diagnostic(plain(reason if reason.startswith(event["stage"]) else f"{event['stage']} {event['status']}: {reason}"))
    lines = ["Archive flow", *(_row(event) for event in events)]
    for event in events:
        if event.get("reason"):
            lines.append(plain(f"    {event['stage']}: {event['reason']}"))
            if hint := _hint(event["reason"]):
                lines.append(f"    {hint}")
    lines += ["", fields(_paths(root, events)), ""]
    step = next_step(call, events)
    lines += step.lines
    # The summary of the last stage may already name the next command, from the facts of its stage.
    named = [line for line in view.summaries[-1].splitlines() if line.startswith(_COMMAND_PREFIX)] if view is not None and view.summaries else []
    failed = any(event["exit"] for event in events if event["status"] != "skipped")
    if step.command and not (named and not failed) and next_command(step.command) not in named:
        lines.append(next_command(step.command))
    elif not step.command and not named and failed and not any(_COMMAND_PREFIX.removeprefix("Next  ") in line for line in step.lines):
        # The step may already list each version with its own command.
        lines.append("Next  No command applies from here.")
    if view is None or not view.closed:
        _emit("\n".join(lines).rstrip())


def archived_run_refusal(run: Path, root: Path, command: str) -> tuple[str, list[str]]:
    """What an ordinary ``grade`` or ``report`` says about a run that an archive holds, without touching it."""
    rows = _history(root, run.name)
    lines: list[str] = []
    where = Locations(root=root, design_id=run.name)
    if command == "grade":
        message = f"{run} is a run of the archive {root}. Grade it as a new version of that archive; an ordinary grade would write into its evidence."
        if versions := _grade_versions(root, run.name, rows):
            lines += ["Existing grades of this run:", *versions]
        if cmd := where.grade_command():
            lines.append(next_command(cmd))
        return message, lines
    message = f"{run} is a run of the archive {root}. A report of it belongs to one grade version of that archive."
    versions = _grade_versions(root, run.name, rows)
    if versions:
        lines += ["Name one grade version; a report never picks one by itself:", *versions]
    elif cmd := where.grade_command():
        lines += ["This run has no complete grade yet. Grade it as a new version first:", next_command(cmd)]
    return message, lines
