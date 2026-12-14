"""Unpaired execution statistics. All usage comes from finished trial bundles."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .bundle import ExperimentRecord, TrialBundle, TrialRecord, read_experiment, trial_dir
from .metrics import extract_metrics_from_data


@dataclass
class Totals:
    completed: int = 0
    timeout: int = 0
    harness_error: int = 0
    wall_seconds: float = 0
    total_tokens: int | None = None
    usage_complete: bool = False

    @property
    def count(self) -> int:
        return self.completed + self.timeout + self.harness_error

    def add(self, record: TrialRecord, usage: int | None, complete: bool) -> None:
        self.usage_complete = (not self.count or self.usage_complete) and complete
        if usage is not None:
            self.total_tokens = (self.total_tokens or 0) + usage
        if not self.usage_complete and not self.total_tokens:
            self.total_tokens = None
        self.wall_seconds += record.wall_seconds
        if record.status == "completed":
            self.completed += 1
        elif record.status == "timeout":
            self.timeout += 1
        else:
            self.harness_error += 1

    @property
    def mean_wall_seconds(self) -> float | None:
        return self.wall_seconds / self.count if self.count else None


def _usage(bundle: TrialBundle, record: TrialRecord) -> tuple[int | None, bool]:
    try:
        metrics = extract_metrics_from_data(bundle.events, bundle.runs, record)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        # Keep the record in counts even when the bundle has no readable usage.
        return None, False
    if not metrics.usage_complete and not metrics.total_tokens:
        return None, False
    return metrics.total_tokens, metrics.usage_complete


@dataclass
class Issue:
    task_id: str
    arm: str
    rep: int
    status: str
    phase: str | None
    error_type: str | None
    exit_code: int | None
    log: str


@dataclass
class RunSummary:
    experiment: str
    out: Path
    planned: int
    started: int = 0
    mode: str | None = None
    plan_seconds: float | None = None
    overall: Totals = field(default_factory=Totals)
    arms: dict[str, Totals] = field(default_factory=lambda: {"control": Totals(), "treatment": Totals()})
    fingerprints: dict[str, int] = field(default_factory=lambda: {"matched": 0, "mismatched": 0, "unavailable": 0})
    issues: list[Issue] = field(default_factory=list)

    def add(self, record: TrialRecord, plan: ExperimentRecord | None) -> tuple[int | None, bool]:
        """Record a finished trial and return its token count and usage completeness."""
        bundle = TrialBundle(trial_dir(self.out, record.task_id, record.arm, record.rep))
        count, complete = _usage(bundle, record)
        self.overall.add(record, count, complete)
        self.arms[record.arm].add(record, count, complete)
        expected = plan.fingerprints.get(record.arm, {}).get(record.task_id) if plan else None
        actual = record.assembly_fingerprint
        error = record.error
        if (error and error.type == "AssemblyMismatch") or (expected and actual and actual != expected):
            self.fingerprints["mismatched"] += 1
        elif expected and actual:
            self.fingerprints["matched"] += 1
        else:
            self.fingerprints["unavailable"] += 1
        if record.status != "completed" or error or record.exit_code:
            self.issues.append(Issue(record.task_id, record.arm, record.rep, record.status, error.phase if error else None, error.type if error else None, record.exit_code, str(bundle.gateway_log)))
        self.started = max(self.started, self.overall.count)
        return count, complete

    @property
    def not_started(self) -> int:
        return self.planned - self.started

    @property
    def unrecorded(self) -> int:
        return self.started - self.overall.count

    def reconcile(self, records: list[TrialRecord] | None, plan: ExperimentRecord | None) -> RunSummary:
        """Keep observed results on interrupt. Use the returned records if an observer missed one."""
        if records is None or self.overall.count == len(records):
            return self
        summary = RunSummary(self.experiment, self.out, self.planned, mode=self.mode, plan_seconds=self.plan_seconds)
        for record in records:
            summary.add(record, plan)
        return summary

    def data(self, elapsed: float, interrupted: bool) -> dict:
        return {
            **asdict(self),
            "out": str(self.out),
            "recorded": self.overall.count,
            "not_started": self.not_started,
            "elapsed_seconds": round(elapsed, 3),
            "interrupted": interrupted,
        }


def summarize_run(out: Path, records: list[TrialRecord], *, mode: str | None = None) -> RunSummary:
    """Summarize records returned by run_experiment against that execution's plan.

    The resolved model mode is optional. The plan alone cannot reveal task overrides.
    """
    # Read the plan from the same directory as the token evidence. A preview
    # or a different execution can have exactly the same trial keys.
    plan = read_experiment(out)
    if plan is None:
        raise ValueError(f"No experiment plan found in {out}")
    summary = RunSummary(plan.name, out, len(plan.tasks) * 2 * plan.trials, mode=mode)
    for record in records:
        if record.execution_id != plan.execution_id:
            raise ValueError(f"Trial {record.task_id}/{record.arm}/{record.rep} belongs to a different execution")
        summary.add(record, plan)
    return summary
