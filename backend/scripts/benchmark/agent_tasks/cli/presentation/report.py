"""Report stages and the one-screen summary of a paired comparison.

Everything printed here comes from the dict that ``build_report`` returns and
from the plan it was built from: names, task ids, arms, repetitions, counts,
reasons the harness composed, flags and paths. A report holds no text from a
trial, and the summary adds none.
"""

import math
import re
import textwrap
from collections import Counter
from pathlib import Path
from typing import Any

from ...core.bundle import REPORT_JSON_FILE, REPORT_MD_FILE, trial_dir
from ...core.progress import ProgressEvent
from ...core.report import pair_reason_label
from ...core.spec import ExperimentSpec
from .console import title
from .experiment import setting
from .formatting import duration, fields, next_command, plain, table
from .locations import Locations
from .progress import Progress

FIRST_STAGE = "Reading the plan and grades"
# A pipe gets about this many count lines for a step that repeats per grade row.
LOG_LINES = 10
CASES = 3
NOT_AVAILABLE = "N/A"
WRAP = 96
# The report copies an error type from fallback metadata in the evidence, where nothing restricts it.
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")


def report_stage(event: ProgressEvent) -> str:
    match event.phase:
        case "report_reading":
            return FIRST_STAGE
        case "report_verifying":
            # Neutral: without a plan no row is checked against a trial.
            return f"[{event.current}/{event.total}] Checking each grade row"
        case "report_pairing":
            return "Pairing the arms by task and repetition"
        case "report_computing":
            return "Computing pass rates and cost"
        case "report_analyzing":
            return "Collecting caveats"
        case "report_saving":
            return f"Saving {REPORT_JSON_FILE} and {REPORT_MD_FILE}"
        case _:
            raise ValueError(f"Unknown report phase {event.phase}")


class ReportView:
    """Follow ``build_report`` and remember how far it got, to say what an interrupt left."""

    def __init__(self, display: Progress):
        self.display = display
        self.saving = False
        self.saved = False
        self._shown = FIRST_STAGE
        self._bucket = -1

    def __call__(self, event: ProgressEvent) -> None:
        if event.phase == "report_saving":
            self.saving = True
        if event.phase == "report_verifying" and not self.display.tty:
            # A log line per row would bury the other stages under thousands of lines.
            bucket = event.current * LOG_LINES // max(event.total, 1)
            if bucket == self._bucket:
                return
            self._bucket = bucket
        stage = report_stage(event)
        if stage != self._shown:
            self._shown = stage
            self.display.show(stage)

    def interrupted(self) -> str:
        if self.saved:
            return f"Report interrupted. {REPORT_JSON_FILE} and {REPORT_MD_FILE} were written; open them, or run report again for the summary."
        if self.saving:
            return f"Report interrupted while saving. {REPORT_JSON_FILE} and {REPORT_MD_FILE} may be out of step; run report again to write both."
        return f"Report interrupted. {REPORT_JSON_FILE} and {REPORT_MD_FILE} were not changed."


def _clip(text: str, width: int = 160) -> str:
    text = plain(text)
    return text if len(text) <= width else text[: width - 3] + "..."


def _wrap(text: str, indent: str = "  - ") -> list[str]:
    return textwrap.wrap(plain(text), WRAP, initial_indent=indent, subsequent_indent=" " * len(indent), break_on_hyphens=False) or [indent.rstrip()]


def _finite(value: Any) -> float | None:
    """A figure the summary can print. Hand-built grades can carry NaN or an infinity into the report."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _percent(value: Any) -> str:
    number = _finite(value)
    return NOT_AVAILABLE if number is None or _finite(number * 100) is None else f"{number * 100:.1f}%"


def _points(value: Any) -> str:
    number = _finite(value)
    return NOT_AVAILABLE if number is None else f"{number:+.2f} pp"


def _relative(control: Any, treatment: Any) -> str:
    low, high = _finite(control), _finite(treatment)
    if low is None or high is None or low == 0:
        return NOT_AVAILABLE
    change = _finite((high - low) / low * 100)
    return NOT_AVAILABLE if change is None else f"{change:+.1f}%"


def _mean_tokens(value: Any) -> str:
    number = _finite(value)
    return NOT_AVAILABLE if number is None else f"{number:,.0f}"


def _mean_wall(value: Any) -> str:
    number = _finite(value)
    return NOT_AVAILABLE if number is None else duration(number)


def _status(value: Any) -> str:
    return str(value) if type(value) is int else NOT_AVAILABLE


def _error_type(value: Any) -> str:
    return value if isinstance(value, str) and _TYPE_NAME.fullmatch(value) else NOT_AVAILABLE


def _arm(comparison: dict[str, Any], arm: str) -> dict[str, Any]:
    return comparison["arms"].get(arm) or {"passed": 0, "included_pairs": 0, "cost": {}}


def _comparison_table(comparison: dict[str, Any]) -> list[str]:
    """Pass rate over the included pairs and cost over the cost pairs, or why a figure is missing."""
    paired = comparison["paired"]
    if not paired["pairs"]:
        return ["  No comparison: no pair is included, so there is no pass rate or cost to compare."]
    rows = [
        [
            "Pass rate",
            f"{_percent(paired['control_pass_rate'])} ({paired['control_passes']}/{paired['pairs']})",
            f"{_percent(paired['treatment_pass_rate'])} ({paired['treatment_passes']}/{paired['pairs']})",
            _points(paired["pass_rate_delta_pp"]),
        ]
    ]
    lines = []
    if paired["cost_pairs"]:
        tokens = [_arm(comparison, arm)["cost"].get("mean_total_tokens") for arm in ("control", "treatment")]
        wall = [_arm(comparison, arm)["cost"].get("mean_wall_seconds") for arm in ("control", "treatment")]
        rows.append(["Mean tokens / trial", _mean_tokens(tokens[0]), _mean_tokens(tokens[1]), _relative(*tokens)])
        rows.append(["Mean wall time", _mean_wall(wall[0]), _mean_wall(wall[1]), _relative(*wall)])
    else:
        lines.append(f"  Cost: {NOT_AVAILABLE}. Each of the {paired['pairs']} included pair(s) has a usage gap on at least one arm.")
    return table(["Metric", "control", "treatment", "delta"], rows).splitlines() + lines


def _outcomes(paired: dict[str, Any]) -> list[tuple[str, int]]:
    return [
        ("Both passed", paired["concordant"]["both_passed"]),
        ("Both failed", paired["concordant"]["both_failed"]),
        ("Only control passed", paired["discordant"]["control_only_count"]),
        ("Only treatment passed", paired["discordant"]["treatment_only_count"]),
        ("Excluded", len(paired["excluded_pairs"])),
    ]


def _exclusion_reasons(paired: dict[str, Any]) -> list[tuple[str, int]]:
    counts = Counter(pair_reason_label(str(pair["reason"])) for pair in paired["excluded_pairs"])
    return counts.most_common()


def _bars(paired: dict[str, Any]) -> list[str]:
    outcomes = _outcomes(paired)
    total = sum(count for _, count in outcomes)
    width = max(len(label) for label, _ in outcomes)
    size = 24
    lines = []
    for label, count in outcomes:
        filled = round(size * count / total) if total else 0
        lines.append(f"  {label:<{width}}  {'#' * filled}{'.' * (size - filled)}  {count}")
    return lines


def _trial_directory(out: Path, task_id: str, arm: str, rep: int) -> str:
    """The trial directory to open, only when it is there inside the output directory.

    Without a plan the task id comes from a grade row, and ``/outside`` would
    otherwise name a path anywhere on the machine.
    """
    directory = trial_dir(out, task_id, arm, rep)
    try:
        inside = directory.resolve().is_relative_to((out / "trials").resolve()) and directory.is_dir()
    except (OSError, RuntimeError, ValueError):
        inside = False
    return _clip(str(directory), 400) if inside else "no trial directory"


def _cases(out: Path, pairs: list[dict[str, Any]], heading: str, limit: int | None) -> list[str]:
    if not pairs:
        return []
    shown = pairs if limit is None else pairs[:limit]
    lines = ["", heading]
    for pair in shown:
        task_id, rep = str(pair["task_id"]), int(pair["rep"])
        lines.append(_clip(f"  {task_id}  rep {rep}"))
        lines.append(fields([(f"  {arm}", _trial_directory(out, task_id, arm, rep)) for arm in ("control", "treatment")]))
    if len(pairs) > len(shown):
        lines.append(f"  ... and {len(pairs) - len(shown)} more under paired.discordant in {REPORT_JSON_FILE}; --verbose lists all.")
    return lines


def _setting(spec: ExperimentSpec | None) -> str:
    if spec is None:
        return "unknown (no plan, or its spec cannot be read)"
    try:
        return setting(spec)
    except (KeyError, ValueError, TypeError):
        return "unknown (the plan's arms cannot be compared)"


def _coverage(paired: dict[str, Any]) -> str:
    planned = paired.get("planned_pairs")
    # Without a plan the report counts the pairs that grade rows name; nothing says that their trials exist.
    observed = "with trials" if planned is not None else "named by grade rows"
    parts = [
        f"{planned if planned is not None else NOT_AVAILABLE} planned",
        f"{paired.get('pairs_with_trials', 0)} {observed}",
        f"{paired['pairs']} included",
        f"{paired['cost_pairs']}/{paired['pairs']} included pairs with complete usage" if paired["pairs"] else "0 for cost",
    ]
    return "  |  ".join(parts) + ("  (no plan)" if planned is None else "")


def _title(report: dict[str, Any]) -> str:
    paired = report["paired"]
    planned = paired.get("planned_pairs")
    # Without a plan the name comes from unverified grade rows, so none is shown, as in grade.
    name = plain(str(report["experiment"].get("name") or "(unnamed)")) if planned is not None else "No plan"
    included = f"{paired['pairs']}/{planned} pairs included" if planned is not None else f"{paired['pairs']} pairs included"
    state = title("Report ready") if paired["pairs"] else "Report has no included pair"
    return f"{state}  {name}  |  {included}  |  {paired['cost_pairs']} of them count for cost"


def _notes(report: dict[str, Any], mode: str | None) -> list[str]:
    notes = []
    # The mode is what the plan configures, not what the trials did.
    if mode == "scripted":
        notes.append("The plan uses the scripted model only: this run checks the pipeline, not a model, and its token usage is an estimate.")
    elif mode == "mixed":
        notes.append("The plan uses the scripted model for some trials; their token usage is an estimate.")
    # Every caveat is shown: each kind appears at most once, and a hidden one is a risk nobody reads.
    lines = ["", "Reading notes"]
    for note in [*notes, *(str(caveat) for caveat in report["caveats"])]:
        lines.extend(_wrap(note))
    return lines


def _verbose(out: Path, report: dict[str, Any]) -> list[str]:
    paired = report["paired"]
    lines = ["", "Distribution of pair outcomes", *_bars(paired)]
    if report["tasks"]:
        rows = []
        for task_id, data in report["tasks"].items():
            control, treatment = data["arms"].get("control") or {}, data["arms"].get("treatment") or {}
            rows.append(
                [
                    _clip(str(task_id), 60),
                    str(data["pairs"]),
                    str(data["excluded_pairs"]),
                    f"{control.get('passed', 0)}/{control.get('included_pairs', 0)}",
                    f"{treatment.get('passed', 0)}/{treatment.get('included_pairs', 0)}",
                    _points(data["paired_delta_pp"]),
                    ", ".join(data["labels"]) or "-",
                ]
            )
        lines.extend(["", "By task (included pairs)", table(["Task", "Pairs", "Excluded", "control", "treatment", "delta", "labels"], rows, text=(6,))])
    if paired["excluded_pairs"]:
        rows = [[_clip(str(pair["task_id"]), 60), str(pair["rep"]), str(pair["control_triage"]), str(pair["treatment_triage"]), pair_reason_label(str(pair["reason"]))] for pair in paired["excluded_pairs"]]
        lines.extend(["", "Excluded pairs", table(["Task", "Rep", "control", "treatment", "reason"], rows, text=(2, 3, 4))])
    if report["unexpected_rows"]:
        rows = [[_clip(str(row["task_id"]), 60), _clip(str(row["arm"]), 20), str(row["rep"]), _clip(", ".join(str(reason) for reason in row["reasons"]), 100)] for row in report["unexpected_rows"]]
        lines.extend(["", "Rejected grade rows", table(["Task", "Arm", "Rep", "reasons"], rows, text=(1, 3))])
    if report.get("trial_notes"):
        # Their flags can hold a run's stop reason as the evidence wrote it. grade --verbose lists these trials with filtered flags.
        lines.extend(["", f"Trial notes  {len(report['trial_notes'])} trial(s) have notes; see Trial Notes in {REPORT_MD_FILE}, or run grade --verbose."])
    if report.get("unclassified_model_errors"):
        rows = [[_clip(str(row["task_id"]), 60), str(row["arm"]), str(row["rep"]), _status(row["status_code"]), _error_type(row["error_type"]), str(row["passed"])] for row in report["unclassified_model_errors"]]
        lines.extend(["", "Unclassified model errors (see gateway.log in each trial directory)", table(["Task", "Arm", "Rep", "status", "error type", "passed"], rows, text=(1, 4, 5))])
        sensitivity = report.get("without_unclassified_model_errors")
        if sensitivity:
            lines.extend(["", f"Without those pairs  |  {sensitivity['paired']['pairs']} pairs included  |  {sensitivity['paired']['cost_pairs']} for cost", *_comparison_table(sensitivity)])
    return lines


def render_summary(report: dict[str, Any], out: Path, spec: ExperimentSpec | None, mode: str | None, *, verbose: bool = False, where: Locations | None = None) -> str:
    """``out`` holds the trials. ``where`` names the layout: without it ``out`` is an ordinary output directory."""
    where = where or Locations(out=out)
    paired = report["paired"]
    lines = [
        _title(report),
        "",
        fields([("Setting", _setting(spec)), ("Coverage", _coverage(paired))]),
        "",
        *_comparison_table(report),
        "",
        "Pair outcomes  " + "  ".join(f"{count} {label.lower()}" for label, count in _outcomes(paired)),
    ]
    reasons = _exclusion_reasons(paired)
    if reasons:
        shown = reasons if verbose else reasons[:3]
        more = f", +{len(reasons) - len(shown)} more" if len(reasons) > len(shown) else ""
        lines.append(_clip("  Excluded by reason: " + ", ".join(f"{count} {label}" for label, count in shown) + more, 400))
    limit = None if verbose else CASES
    lines += _cases(out, paired["discordant"]["treatment_only"], "Only treatment passed", limit)
    lines += _cases(out, paired["discordant"]["control_only"], "Only control passed", limit)
    if verbose:
        lines += _verbose(out, report)
    lines += _notes(report, mode)
    files = []
    if where.archived and where.grades_file:
        files.append(("Grades", str(where.grades_file)))
    files.extend([("Markdown", str(where.report_markdown or out / REPORT_MD_FILE)), ("JSON", str(where.report_json or out / REPORT_JSON_FILE))])
    lines += ["", fields(files)]
    not_graded = sum(info.get("by_reason", {}).get("not_graded", 0) for info in (paired.get("excluded_trials_by_arm") or {}).values())
    if not_graded:
        lines += ["", f"{not_graded} trial(s) have evidence that is not graded."]
        if command := where.grade_command():
            lines.append(next_command(command))
    elif not verbose and not where.archived:
        # In an archive a second report is a new version, not a wider view of this one.
        if command := where.report_command():
            lines += ["", next_command(f"{command} --verbose")]
    return "\n".join(lines)
