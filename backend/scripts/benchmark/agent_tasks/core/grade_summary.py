"""Summarize verdicts without loading evidence or exposing trial messages."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .bundle import GRADES_FILE, ExperimentRecord, GradeRecord, Triage, trial_dir
from .triage import INFRA_STOP_REASONS, LIMIT_STOP_REASONS

PLANNED_ARMS = ("control", "treatment")
_KNOWN_STOPS = LIMIT_STOP_REASONS | INFRA_STOP_REASONS | {"safety_capped"}


@dataclass
class ArmGrades:
    passed: int = 0
    failed: int = 0
    blocked: int = 0
    eval_error: int = 0


@dataclass
class FailedCheck:
    id: str
    kind: str
    detail: str
    error: str | None


@dataclass
class GradeIssue:
    task_id: str
    arm: str
    rep: int
    triage: Triage
    failed_checks: list[FailedCheck]
    flags: list[str]
    directory: str


@dataclass
class GradeSummary:
    experiment: str | None
    out: str
    grades_file: str
    has_plan: bool
    planned: int | None
    found: int
    missing: int | None
    unplanned: int | None
    verified: int | None
    unverified: dict[str, int]
    grader_source: str
    tasks_dir: str | None
    stray_directories: list[str]
    passed: int = 0
    failed: int = 0
    unscored: int = 0
    arms: dict[str, ArmGrades] = field(default_factory=dict)
    checks_passed: int = 0
    checks_run: int = 0
    grader_changed: dict[str, tuple[str, str]] = field(default_factory=dict)
    task_changed: list[str] = field(default_factory=list)
    task_changed_during_grading: list[str] = field(default_factory=list)
    issues: list[GradeIssue] = field(default_factory=list)

    def data(self) -> dict:
        """Only verbose output includes grader diagnostics and digest comparisons."""
        data = asdict(self)
        data["grader_changed"] = list(self.grader_changed)
        for issue in data["issues"]:
            issue["failed_checks"] = [check["id"] for check in issue["failed_checks"]]
        return data


def _summary_flags(grade: GradeRecord) -> list[str]:
    # Triage copies an arbitrary run stop reason into flags. Only the known
    # reasons are labels that can safely appear alongside the grader's flags.
    stop = grade.metrics.stop_reason
    if stop and stop not in _KNOWN_STOPS:
        return [flag for flag in grade.flags if flag != stop]
    return list(grade.flags)


def summarize_grades(
    out: Path,
    grades: list[GradeRecord],
    plan: ExperimentRecord | None,
    tasks_dir: Path | None,
    strays: list[Path],
    unverified: dict[str, int],
    planned_found: int,
) -> GradeSummary:
    arms = PLANNED_ARMS if plan else ()
    planned = len(plan.tasks) * len(arms) * plan.trials if plan else None
    summary = GradeSummary(
        experiment=plan.name if plan else None,
        out=str(out),
        grades_file=str(out / GRADES_FILE),
        has_plan=plan is not None,
        planned=planned,
        found=len(grades),
        missing=planned - planned_found if planned is not None else None,
        unplanned=len(grades) - planned_found if plan else None,
        verified=len(grades) - sum(unverified.values()) if plan else None,
        unverified=unverified,
        grader_source="override" if tasks_dir else "staged" if plan else "library",
        tasks_dir=str(tasks_dir) if tasks_dir else None,
        stray_directories=[str(path) for path in strays],
        arms={arm: ArmGrades() for arm in arms},
    )
    for grade in grades:
        arm = summary.arms.setdefault(grade.arm, ArmGrades())
        if grade.triage == "blocked":
            arm.blocked += 1
            summary.unscored += 1
        elif grade.triage == "eval_error":
            arm.eval_error += 1
            summary.unscored += 1
        else:
            summary.checks_run += len(grade.checks)
            summary.checks_passed += sum(check.passed for check in grade.checks)
            if grade.passed:
                arm.passed += 1
                summary.passed += 1
            else:
                arm.failed += 1
                summary.failed += 1

        task = grade.task_id
        flags = _summary_flags(grade)
        if plan and "grader_changed" in flags and grade.grader_digest:
            summary.grader_changed[task] = (plan.tasks[task].grader, grade.grader_digest)
        if "task_changed" in flags and task not in summary.task_changed:
            summary.task_changed.append(task)
        if "task_changed_during_grading" in flags and task not in summary.task_changed_during_grading:
            summary.task_changed_during_grading.append(task)
        if not grade.passed:
            failed = [FailedCheck(c.id, c.kind, c.detail, c.error) for c in grade.checks if not c.passed]
            directory = trial_dir(out, task, grade.arm, grade.rep)
            summary.issues.append(GradeIssue(task, grade.arm, grade.rep, grade.triage, failed, flags, str(directory)))
    return summary
