"""Show grading progress and verdicts without quoting trial messages."""

from collections import defaultdict
from math import ceil
from pathlib import Path

from ...core.bundle import ENVIRONMENT_FILE, EVENTS_FILE, GATEWAY_LOG_FILE, RUNS_FILE, SEAL_FILE, TRIAL_FILE, USER_DATA_DIR, USER_DATA_MANIFEST_FILE
from ...core.evidence import MANIFEST_PATH
from ...core.grade_summary import PLANNED_ARMS, GradeIssue, GradeSummary
from ...core.materials.harness import SUBJECT_FILE
from ...core.progress import ProgressEvent
from ...core.report import INCLUDED_TRIAGES
from .console import title
from .formatting import fields, next_command, plain, table
from .locations import Locations
from .progress import Progress
from .report import MISSING_MANIFEST, trial_member_exists


def show_grade_progress(display: Progress, event: ProgressEvent) -> None:
    match event.phase:
        case "grade_reading":
            # Progress opened with this stage before importing the grader.
            return
        case "grade_discovered":
            display.show(f"Found {event.total} trial{'s' if event.total != 1 else ''}")
        case "grade_trial":
            current, total = event.current, event.total
            # Keep both endpoints and sample evenly between them in a log.
            if display.tty or current == total or (current - 1) % ceil((total - 1) / 9) == 0:
                display.show(f"[{current}/{total}] Grading {event.task_id}  {event.arm}  rep {event.rep}")
        case "grade_rechecking":
            display.show("Rechecking task sources")
        case "grade_saving":
            display.show("Writing grades.jsonl")


def _evidence(summary: GradeSummary) -> str:
    if not summary.has_plan:
        return "No plan. Evidence was not verified."
    text = f"Seal and identity verified for {summary.verified}/{summary.found}"
    if summary.unverified:
        text += "  |  " + ", ".join(f"{count} {flag}" for flag, count in summary.unverified.items())
    return text


def _graders(summary: GradeSummary) -> str:
    source = {"staged": "Staged with the plan", "override": f"--tasks {summary.tasks_dir}", "library": "Task library"}[summary.grader_source]
    changes = []
    for flag, tasks in (
        ("grader_changed", summary.grader_changed),
        ("task_changed", summary.task_changed),
        ("task_changed_during_grading", summary.task_changed_during_grading),
    ):
        if tasks:
            changes.append(f"{flag}  {', '.join(tasks)}")
    return "  |  ".join([source, *changes])


def _shared_failures(summary: GradeSummary, verbose: bool) -> list[str]:
    """Group scored check failures by task, without inferring which repetitions pair."""
    arms: dict[tuple[str, str], set[str]] = defaultdict(set)
    for issue in summary.issues:
        if issue.triage in INCLUDED_TRIAGES:
            for check in issue.failed_checks:
                arms[issue.task_id, check.id].add(issue.arm)
    shared = [key for key, seen in arms.items() if seen.issuperset(PLANNED_ARMS)]
    if not shared:
        return []
    shown = shared if verbose else shared[:5]
    lines = ["", "Checks failed in both arms (by task, across repetitions)"]
    lines.extend(plain(f"  {task}  |  {check}") for task, check in shown)
    if len(shared) > len(shown):
        lines.append(f"  ... and {len(shared) - len(shown)} more. Use --verbose to list all.")
    return lines


def _candidates(issue: GradeIssue, verbose: bool) -> tuple[str, ...]:
    if "environment_reused" in issue.flags:
        return (ENVIRONMENT_FILE,)
    if "observations_broken" in issue.flags:
        return MANIFEST_PATH, SEAL_FILE
    if "partial_evidence" in issue.flags or "unobserved" in issue.flags:
        # The manifest entry holds the reason the declared evidence is not complete.
        return (MANIFEST_PATH,)
    if "subject_mismatch" in issue.flags:
        return (SUBJECT_FILE,)
    if "material_mismatch" in issue.flags:
        return (EVENTS_FILE,)
    if "manifest_mismatch" in issue.flags or "missing_manifest" in issue.flags:
        return USER_DATA_MANIFEST_FILE, f"{USER_DATA_DIR}/"
    if "seal_broken" in issue.flags:
        return SEAL_FILE, TRIAL_FILE
    if not verbose:
        return ()
    if "harness_error" in issue.flags or "harness_timeout" in issue.flags:
        return TRIAL_FILE, GATEWAY_LOG_FILE
    if "provider_error" in issue.flags:
        return GATEWAY_LOG_FILE, EVENTS_FILE
    if issue.failed_checks:
        return f"{USER_DATA_DIR}/", EVENTS_FILE
    return TRIAL_FILE, RUNS_FILE, EVENTS_FILE


def _files(issue: GradeIssue, verbose: bool) -> list[str]:
    candidates = _candidates(issue, verbose)
    available = [name for name in candidates if trial_member_exists(Path(issue.directory), name)]
    lines = []
    if MANIFEST_PATH in candidates and MANIFEST_PATH not in available:
        lines.append(f"    {MISSING_MANIFEST}")
    if available:
        lines.append(f"    Open  {', '.join(available)}")
    return lines


def _describe(issue: GradeIssue, verbose: bool) -> str:
    details = ["  ".join([issue.task_id, issue.arm, f"rep {issue.rep}", issue.triage])]
    if issue.failed_checks:
        details.append("failed checks: " + ", ".join(check.id for check in issue.failed_checks))
    if issue.flags:
        details.append("flags: " + ", ".join(issue.flags))
    lines = [plain("  " + "  |  ".join(details)), f"    {plain(issue.directory)}"]
    lines.extend(_files(issue, verbose))
    if verbose:
        # A probe's detail or exception may quote credentials or trial content.
        for check in issue.failed_checks:
            lines.append(f"    {plain(check.id)} ({plain(check.kind)})")
    return "\n".join(lines)


def render_grade(summary: GradeSummary, verbose: bool, *, where: Locations | None = None) -> str:
    name = plain(summary.experiment) if summary.experiment is not None else "No plan"
    planned = str(summary.planned) if summary.has_plan else "N/A"
    coverage = f"  Planned  {planned}  |  Found  {summary.found}"
    if summary.missing:
        coverage += f"  |  Missing  {summary.missing}"
    if summary.unplanned:
        coverage += f"  |  Not in plan  {summary.unplanned}"
    rows = [[arm, str(g.passed), str(g.failed), str(g.blocked), str(g.eval_error)] for arm, g in summary.arms.items()]
    lines = [
        f"{title('Grade complete')}  {name}  |  {summary.found} trial{'s' if summary.found != 1 else ''}",
        f"  {summary.passed} passed  |  {summary.failed} failed  |  {summary.unscored} unscored",
        coverage,
        "",
        table(["Arm", "Passed", "Failed", "Blocked", "Eval error"], rows),
        "",
        fields([("Checks", f"{summary.checks_passed}/{summary.checks_run} passed on scored trials"), ("Evidence", _evidence(summary)), ("Graders", _graders(summary))]),
    ]
    if verbose:
        for task, (expected, used) in summary.grader_changed.items():
            lines.append(plain(f"    {task}  planned {expected[:12]}  used {used[:12]}"))
    if summary.issues:
        lines.extend(_shared_failures(summary, verbose))
        shown = summary.issues if verbose else summary.issues[:5]
        lines.extend(["", "Failed or unscored trials", *(_describe(issue, verbose) for issue in shown)])
        if len(shown) < len(summary.issues):
            lines.append(f"  ... and {len(summary.issues) - len(shown)} more. Use --verbose to list all.")
    label = "Grades (private check details and errors)" if verbose and any(issue.failed_checks for issue in summary.issues) else "Grades"
    grades = where.grades_file if where is not None else None
    lines.extend(["", fields([(label, str(grades or summary.grades_file))]), ""])
    if summary.passed + summary.failed:
        command = (where or Locations(out=Path(summary.out))).report_command()
        lines.append(next_command(command) if command else "Next  No report command applies here.")
    else:
        lines.append("Next  No trials scored. Inspect the flagged trials above and their files before grading again.")
    return "\n".join(lines)
