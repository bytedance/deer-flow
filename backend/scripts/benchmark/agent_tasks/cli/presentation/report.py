"""Report stages and the one-screen summary of a paired comparison.

Everything printed here comes from the dict that ``build_report`` returns and
from the plan it was built from: names, task ids, arms, repetitions, counts,
reasons the harness composed, flags and paths. A report holds no text from a
trial, and the summary adds none.
"""

import shlex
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
from .progress import Progress

FIRST_STAGE = "Reading the plan and grades"
# A pipe gets about this many count lines for a step that repeats per grade row.
LOG_LINES = 10
CASES = 3
NOTES = 4
NOT_AVAILABLE = "N/A"
WRAP = 96


def report_stage(event: ProgressEvent) -> str:
    match event.phase:
        case "report_reading":
            return FIRST_STAGE
        case "report_verifying":
            return f"[{event.current}/{event.total}] Rechecking each grade against its trial"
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


def _percent(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else f"{value * 100:.1f}%"


def _points(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else f"{value:+.2f} pp"


def _relative(control: float | None, treatment: float | None) -> str:
    if control is None or treatment is None or control == 0:
        return NOT_AVAILABLE
    return f"{(treatment - control) / control * 100:+.1f}%"


def _mean_tokens(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else f"{value:,.0f}"


def _mean_wall(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else duration(value)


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


def _cases(out: Path, pairs: list[dict[str, Any]], heading: str, limit: int | None) -> list[str]:
    if not pairs:
        return []
    shown = pairs if limit is None else pairs[:limit]
    lines = ["", heading]
    for pair in shown:
        task_id, rep = str(pair["task_id"]), int(pair["rep"])
        lines.append(_clip(f"  {task_id}  rep {rep}"))
        lines.append(fields([(f"  {arm}", _clip(str(trial_dir(out, task_id, arm, rep)), 400)) for arm in ("control", "treatment")]))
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
    parts = [
        f"{planned if planned is not None else NOT_AVAILABLE} planned",
        f"{paired.get('pairs_with_trials', 0)} with trials",
        f"{paired['pairs']} included",
        f"{paired['cost_pairs']} for cost",
    ]
    return "  |  ".join(parts) + ("  (no plan)" if planned is None else "")


def _title(report: dict[str, Any]) -> str:
    paired = report["paired"]
    name = plain(str(report["experiment"].get("name") or "(unnamed)"))
    planned = paired.get("planned_pairs")
    included = f"{paired['pairs']}/{planned} pairs included" if planned is not None else f"{paired['pairs']} pairs included"
    state = title("Report ready") if paired["pairs"] else "Report has no included pair"
    return f"{state}  {name}  |  {included}  |  {paired['cost_pairs']} of them count for cost"


def _notes(report: dict[str, Any], mode: str | None, verbose: bool) -> list[str]:
    notes = []
    if mode == "scripted":
        notes.append("Scripted run: no provider was called. It checks the pipeline only, and its token usage is an estimate.")
    elif mode == "mixed":
        notes.append("Some trials used the scripted model; their token usage is an estimate.")
    caveats = [str(caveat) for caveat in report["caveats"]]
    shown = caveats if verbose else caveats[:NOTES]
    lines = ["", "Reading notes"]
    for note in [*notes, *shown]:
        lines.extend(_wrap(note))
    if len(caveats) > len(shown):
        lines.append(f"  ... and {len(caveats) - len(shown)} more under Caveats in {REPORT_MD_FILE}; --verbose prints all.")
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
        lines.extend(["", "By task (included pairs)", table(["Task", "Pairs", "Excluded", "control", "treatment", "delta", "labels"], rows)])
    if paired["excluded_pairs"]:
        rows = [[_clip(str(pair["task_id"]), 60), str(pair["rep"]), str(pair["control_triage"]), str(pair["treatment_triage"]), pair_reason_label(str(pair["reason"]))] for pair in paired["excluded_pairs"]]
        lines.extend(["", "Excluded pairs", table(["Task", "Rep", "control", "treatment", "reason"], rows)])
    if report["unexpected_rows"]:
        rows = [[_clip(str(row["task_id"]), 60), _clip(str(row["arm"]), 20), str(row["rep"]), _clip(", ".join(str(reason) for reason in row["reasons"]), 100)] for row in report["unexpected_rows"]]
        lines.extend(["", "Rejected grade rows", table(["Task", "Arm", "Rep", "reasons"], rows)])
    if report.get("trial_notes"):
        rows = [[_clip(str(row["task_id"]), 60), str(row["arm"]), str(row["rep"]), str(row["triage"]), _clip(", ".join(row["flags"]), 100)] for row in report["trial_notes"]]
        lines.extend(["", "Trial notes", table(["Task", "Arm", "Rep", "class", "flags"], rows)])
    if report.get("unclassified_model_errors"):
        rows = [
            [_clip(str(row["task_id"]), 60), str(row["arm"]), str(row["rep"]), str(row["status_code"]) if row["status_code"] is not None else NOT_AVAILABLE, _clip(str(row["error_type"] or NOT_AVAILABLE), 60), str(row["passed"])]
            for row in report["unclassified_model_errors"]
        ]
        lines.extend(["", "Unclassified model errors (see gateway.log in each trial directory)", table(["Task", "Arm", "Rep", "status", "error type", "passed"], rows)])
        sensitivity = report.get("without_unclassified_model_errors")
        if sensitivity:
            lines.extend(["", f"Without those pairs  |  {sensitivity['paired']['pairs']} pairs included  |  {sensitivity['paired']['cost_pairs']} for cost", *_comparison_table(sensitivity)])
    return lines


def render_summary(report: dict[str, Any], out: Path, spec: ExperimentSpec | None, mode: str | None, *, verbose: bool = False) -> str:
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
    lines += _notes(report, mode, verbose)
    lines += ["", fields([("Markdown", str(out / REPORT_MD_FILE)), ("JSON", str(out / REPORT_JSON_FILE))])]
    not_graded = sum(info.get("by_reason", {}).get("not_graded", 0) for info in (paired.get("excluded_trials_by_arm") or {}).values())
    if not_graded:
        lines += ["", f"{not_graded} trial(s) have evidence that is not graded.", next_command(f"grade {shlex.quote(str(out))}")]
    elif not verbose:
        lines += ["", next_command(f"report {shlex.quote(str(out))} --verbose")]
    return "\n".join(lines)
