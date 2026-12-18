"""Render raw execution counts and evidence locations on the terminal."""

from ...core.summary import Issue, RunSummary, Totals
from .console import title
from .formatting import duration, fields, next_command, plain, tokens
from .locations import Locations


def _row(stats: Totals, name: str) -> str:
    seconds = stats.mean_wall_seconds
    mean = duration(seconds) if seconds is not None else "N/A"
    return f"  {name:<10} {stats.completed:>9} {stats.timeout:>8} {stats.harness_error:>8} {mean:>9} {tokens(stats.total_tokens, stats.usage_complete):>12}"


def _describe(issue: Issue) -> str:
    details = f"  {issue.phase}/{issue.error_type}" if issue.phase else ""
    if issue.exit_code:
        details += f"  exit {issue.exit_code}"
    label = plain(f"  {issue.task_id}  {issue.arm}  rep {issue.rep}  {issue.status}{details}")
    return f"{label}\n    {plain(issue.log)}"


def render_summary(summary: RunSummary, elapsed: float, interrupted: bool, *, where: Locations | None = None) -> str:
    where = where or Locations(out=summary.out)
    total = summary.overall
    if interrupted:
        state = "Run interrupted"
    elif summary.issues or total.count != summary.planned:
        state = "Run finished with issues"
    else:
        state = title("Run finished")
    lines = [
        f"{state}  {plain(summary.experiment)}  |  {total.count}/{summary.planned} trials recorded  |  {duration(elapsed)}",
        "",
        "  Arm        Completed  Timeout  Harness      Mean       Tokens",
        *(_row(stats, arm) for arm, stats in summary.arms.items()),
        _row(total, "Total"),
        "",
    ]
    if interrupted or summary.not_started or summary.unrecorded:
        lines.append(f"  Not started  {summary.not_started}  |  Started without a record  {summary.unrecorded}")
    if summary.mode == "scripted":
        lines.append("  Scripted tokens are estimates. No provider was called.")
    elif summary.mode == "mixed":
        lines.append("  Token totals include estimates for scripted calls.")
    if not total.usage_complete:
        lines.append("  Incomplete usage. >= marks a lower bound and N/A means unavailable.")
    fingerprints = ", ".join(f"{count} {label}" for label, count in summary.fingerprints.items() if count)
    lines.append(fields([("Fingerprints", f"Against each arm's own plan  |  {fingerprints or 'N/A'}"), ("Evidence", str(where.run or summary.out))]))
    if summary.issues:
        lines.extend(["", "Trial issues", *(_describe(issue) for issue in summary.issues[:5])])
        if len(summary.issues) > 5:
            lines.append(f"  ... and {len(summary.issues) - 5} more. See trials/ under the evidence directory.")
    if not interrupted and total.completed + total.timeout:
        lines.extend(["", "Completed means evidence was collected. Run grade to check task outcomes."])
        if command := where.grade_command():
            lines.append(next_command(command))
    return "\n".join(lines)
