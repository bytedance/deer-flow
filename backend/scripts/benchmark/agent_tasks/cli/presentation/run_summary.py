"""Execution statistics from finished trials. Grading remains a separate step."""

from __future__ import annotations

import shlex
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ...bundle import ExperimentRecord, TrialBundle, TrialRecord, trial_dir
from ...metrics import extract_metrics_from_data
from .console import title
from .formatting import duration, fields, next_command, plain, tokens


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

    def row(self, name: str) -> str:
        mean = duration(self.wall_seconds / self.count) if self.count else "N/A"
        return f"  {name:<10} {self.completed:>9} {self.timeout:>8} {self.harness_error:>8} {mean:>9} {tokens(self.total_tokens, self.usage_complete):>12}"


def _usage(bundle: TrialBundle, record: TrialRecord) -> tuple[int | None, bool]:
    try:
        metrics = extract_metrics_from_data(bundle.events, bundle.runs, record)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        # A missing or malformed bundle must not turn the run into a CLI failure.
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

    def describe(self) -> str:
        details = f"  {self.phase}/{self.error_type}" if self.phase else ""
        if self.exit_code:
            details += f"  exit {self.exit_code}"
        label = plain(f"  {self.task_id}  {self.arm}  rep {self.rep}  {self.status}{details}")
        return f"{label}\n    {plain(self.log)}"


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

    def add(self, record: TrialRecord, plan: ExperimentRecord | None) -> str:
        """Read usage once, after the parent is done with the bundle."""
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
        return f"{record.status}  {duration(record.wall_seconds)}  {tokens(count, complete)} tokens"

    def data(self, elapsed: float, interrupted: bool) -> dict:
        return {
            **asdict(self),
            "out": str(self.out),
            "recorded": self.overall.count,
            "not_started": self.planned - self.started,
            "elapsed_seconds": round(elapsed, 3),
            "interrupted": interrupted,
        }

    def render(self, elapsed: float, interrupted: bool) -> str:
        total = self.overall
        if interrupted:
            state = "Run interrupted"
        elif self.issues:
            state = "Run finished with issues"
        else:
            state = title("Run finished")
        lines = [
            f"{state}  {plain(self.experiment)}  |  {total.count}/{self.planned} trials recorded  |  {duration(elapsed)}",
            "",
            "  Arm        Completed  Timeout  Harness      Mean       Tokens",
            *(stats.row(arm) for arm, stats in self.arms.items()),
            total.row("Total"),
            "",
        ]
        if interrupted:
            lines.append(f"  Not started  {self.planned - self.started}  |  Started without a record  {self.started - total.count}")
        if self.mode == "scripted":
            lines.append("  Scripted tokens are estimates. No provider was called.")
        elif self.mode == "mixed":
            lines.append("  Token totals include estimates for scripted calls.")
        if not total.usage_complete:
            lines.append("  Incomplete usage. >= marks a lower bound and N/A means unavailable.")
        fingerprints = ", ".join(f"{count} {label}" for label, count in self.fingerprints.items() if count)
        lines.append(fields([("Fingerprints", fingerprints or "N/A"), ("Evidence", str(self.out))]))
        if self.issues:
            lines.extend(["", "Trial issues", *(issue.describe() for issue in self.issues[:5])])
            if len(self.issues) > 5:
                lines.append(f"  ... and {len(self.issues) - 5} more. See trials/ under the evidence directory.")
        if not interrupted and total.completed + total.timeout:
            lines.extend(["", "Completed means evidence was collected. Run grade to check task outcomes.", next_command(f"grade {shlex.quote(str(self.out))}")])
        return "\n".join(lines)
