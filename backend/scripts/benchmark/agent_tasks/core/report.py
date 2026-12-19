"""Build paired comparison reports (``report.json`` and ``report.md``) from ``grades.jsonl``.

Every number compared between arms (pass rate, mean cost per trial, tokens per
solved task, cache hit ratio, lead turns, wall time, and per-task pass counts
and labels) is computed over the trials of **included pairs only**, so both
arms have the same ``(task, rep)`` set. Cost columns
further restrict to included pairs in which neither trial has a detected usage gap.
Cache ratios omit impossible readings and use only known orders for the position breakdown.
Per-arm triage counts are reported separately as an unpaired inventory of
participating trials with no rates.

When ``experiment.json`` is present, it is authoritative: only grade rows for
that experiment, its planned tasks, ``control``/``treatment`` arms, and planned
repetitions take part; all other rows are reported under ``unexpected_rows``.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .bundle import (
    GRADES_FILE,
    REPORT_JSON_FILE,
    REPORT_MD_FILE,
    TRIAL_FILE,
    ExperimentRecord,
    GradeRecord,
    TrialBundle,
    TrialRecord,
    iter_trials,
    load_staged_task,
    read_experiment,
    read_grades,
    seal_digest,
    verify_seal,
    write_json,
    write_text_atomic,
)
from .comparison import pair_reason, safe_label, setting
from .config import SCRIPTED_MODEL_USE, model_info
from .evidence import ManifestEntry, ResolvedEvidence, identity_kind, read_manifest
from .metrics import valid_cache_read
from .progress import ProgressCallback, emit
from .spec import Comparison, ExperimentSpec
from .triage import LIMIT_STOP_REASONS, model_error_details

TRIAGE_CLASSES: tuple[str, ...] = ("behavior", "budget", "blocked", "eval_error")
INCLUDED_TRIAGES: frozenset[str] = frozenset({"behavior", "budget"})
PLANNED_ARMS: tuple[str, str] = ("control", "treatment")
MIN_REPS_FOR_EVIDENCE = 3
MIN_DELTA_PP_FOR_EVIDENCE = 3.0

_REASON_LABELS: dict[str, str] = {
    "not_run": "not run",
    "not_graded": "not graded",
    "duplicate_grade": "duplicate grade",
    "grader_digest_mismatch": "grader digest mismatch",
    "identical_assembly": "identical assembly",
}


def _ordered_arm_names(grades: list[GradeRecord], *, has_plan: bool) -> list[str]:
    if has_plan:
        return list(PLANNED_ARMS)
    seen = {grade.arm for grade in grades}
    ordered = [arm for arm in PLANNED_ARMS if arm in seen]
    ordered.extend(sorted(seen - set(ordered)))
    return ordered


def _is_included(grade: GradeRecord) -> bool:
    return grade.triage in INCLUDED_TRIAGES and grade.passed is not None


def _is_budget_stopped(grade: GradeRecord) -> bool:
    if grade.triage != "budget":
        return False
    if "timeout" in grade.flags:
        return True
    if grade.metrics.stop_reason in LIMIT_STOP_REASONS:
        return True
    return any(flag in LIMIT_STOP_REASONS for flag in grade.flags)


def _round_opt(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


_Key = tuple[str, str, int]


def _key(row: GradeRecord | TrialRecord) -> _Key:
    return row.task_id, row.arm, row.rep


def _current_seal(out: Path, grade: GradeRecord, bundle: TrialBundle | None, experiment: ExperimentRecord) -> bool:
    if not bundle or bundle.directory.is_symlink() or not grade.seal_sha256:
        return False
    try:
        if seal_digest(bundle.directory) != grade.seal_sha256:
            return False
        # Report rereads order, fingerprint and fallback metadata. Do not let
        # post-grade edits change those figures while the seal file stays put.
        # A broken-seal verdict itself is still useful in the error inventory.
        if grade.triage == "eval_error" and {"seal_broken", "observations_broken"}.intersection(grade.flags):
            return True
        return verify_seal(out, bundle.directory, experiment) is None
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return False


def _coverage(entry: ResolvedEvidence, member: ManifestEntry | None, broken: bool) -> dict[str, Any]:
    """One coverage row of a trial: the status, the record count when it is known, and why it is not complete.

    Zero records of a complete entry is ``no_calls_observed`` for evidence of
    model calls, as before, and ``no_events_confirmed`` for event evidence,
    whose zero rests on sources apart from the observer. ``expected`` is the
    count those sources established, for event evidence only.
    """
    count = None
    reason = ""
    if broken:
        status, reason = "unverified", "the trial's seal or observations failed verification"
    elif entry.status != "selected":
        status, reason = "unobserved", f"not selected: {entry.reason}"
    elif not member or member.status == "missing":
        status, reason = "unobserved", (member.reason if member else "") or "the collector wrote no records"
    elif member.status == "partial":
        status, reason = "partial", member.reason
        # A partial entry of event evidence compares its records with ``expected``, so the row shows both.
        # A partial entry of model calls keeps no count, as before.
        if identity_kind(entry.evidence) == "event":
            count = member.records
    else:
        count = member.records
        status = "observed" if count else ("no_events_confirmed" if identity_kind(entry.evidence) == "event" else "no_calls_observed")
    # A row without a reason is written as before reasons existed, so a report of old evidence stays byte-identical.
    row: dict[str, Any] = {"evidence": entry.evidence, "status": status, "records": count} | ({"reason": reason} if reason else {})
    if member is not None and member.expected is not None and not broken:
        row["expected"] = member.expected
    return row


def _partition_grades(
    out: Path,
    grades: list[GradeRecord],
    experiment: ExperimentRecord | None,
    bundles: dict[_Key, TrialBundle],
    *,
    progress: ProgressCallback | None = None,
) -> tuple[list[GradeRecord], list[dict[str, Any]], dict[_Key, list[str]]]:
    """Reject every copy of a duplicate before either the inventory or the comparison."""
    counts = Counter((g.experiment, _key(g)) for g in grades)
    participating: list[GradeRecord] = []
    unexpected: list[dict[str, Any]] = []
    rejected: dict[_Key, list[str]] = defaultdict(list)
    for index, grade in enumerate(grades, start=1):
        # Counters only: the task and arm of a row are unchecked text from grades.jsonl.
        emit(progress, "report_verifying", current=index, total=len(grades))
        key = _key(grade)
        reasons: list[str] = []
        if experiment:
            if grade.experiment != experiment.name:
                reasons.append(f"experiment={grade.experiment!r} (expected {experiment.name!r})")
            if grade.task_id not in experiment.tasks:
                reasons.append(f"unplanned_task:{grade.task_id}")
            if grade.arm not in PLANNED_ARMS:
                reasons.append(f"unplanned_arm:{grade.arm}")
            if grade.rep > experiment.trials:
                reasons.append(f"rep={grade.rep} (planned 1..{experiment.trials})")
        # Only a row in this experiment can name a planned trial. Never form a
        # filesystem path from unchecked task or arm names in grades.jsonl.
        if not reasons:
            if experiment:
                if counts[(grade.experiment, key)] > 1:
                    reasons.append("duplicate_grade")
                if grade.execution_id != experiment.execution_id:
                    reasons.append("foreign_grade")
                bundle = bundles.get(key)
                if not _current_seal(out, grade, bundle, experiment):
                    reasons.append("stale_grade")
                if grade.triage in INCLUDED_TRIAGES and not (grade.grader_digest or "").strip():
                    reasons.append("missing_grader_digest")
            elif grade.execution_id is not None or grade.seal_sha256 is not None:
                # A lost plan must not turn an old comparison into a hand-built one.
                reasons.append("foreign_grade")
            if reasons:
                rejected[key].append(reasons[0])
        if reasons:
            unexpected.append(
                {
                    "experiment": grade.experiment,
                    "task_id": grade.task_id,
                    "arm": grade.arm,
                    "rep": grade.rep,
                    "triage": grade.triage,
                    "passed": grade.passed,
                    "reasons": reasons,
                }
            )
        else:
            participating.append(grade)
    return participating, unexpected, rejected


def _read_records(grades: list[GradeRecord], bundles: dict[_Key, TrialBundle]) -> dict[_Key, TrialRecord]:
    """Only scored trials need their fingerprint and position. Never reread a broken trial."""
    records: dict[_Key, TrialRecord] = {}
    for grade in grades:
        key = _key(grade)
        if not _is_included(grade) or key not in bundles:
            continue
        try:
            record = bundles[key].record
        except (OSError, ValueError, RecursionError):
            continue
        if _key(record) == key and record.experiment == grade.experiment and (grade.execution_id is None or record.execution_id == grade.execution_id):
            records[key] = record
    return records


def _format_reason_label(reason: str) -> str:
    return _REASON_LABELS.get(reason, reason)


def pair_reason_label(reason: str) -> str:
    """The reason of an excluded pair as ``report.md`` spells it."""
    return _format_pair_reason_md(reason)


def _format_pair_reason_md(reason: str) -> str:
    parts = [part.strip() for part in reason.split(",")]
    formatted: list[str] = []
    for part in parts:
        if "=" in part:
            arm, code = part.split("=", 1)
            formatted.append(f"{arm}={_format_reason_label(code)}")
        else:
            formatted.append(_format_reason_label(part))
    return ", ".join(formatted)


def _build_paired(
    grades: list[GradeRecord],
    records: dict[_Key, TrialRecord],
    bundles: dict[_Key, TrialBundle],
    rejected: dict[_Key, list[str]],
    *,
    rule: Comparison | None = None,
    planned_pair_keys: set[tuple[str, int]] | None = None,
) -> tuple[
    dict[str, Any],
    list[tuple[GradeRecord, GradeRecord]],
    list[tuple[GradeRecord, GradeRecord]],
    dict[str, list[tuple[GradeRecord, GradeRecord]]],
    dict[str, int],
]:
    rows_by_key: dict[tuple[str, str, int], list[GradeRecord]] = defaultdict(list)
    observed_grade_pairs: set[tuple[str, int]] = set()
    for grade in grades:
        rows_by_key[(grade.task_id, grade.arm, grade.rep)].append(grade)
        observed_grade_pairs.add((grade.task_id, grade.rep))

    if planned_pair_keys is not None:
        pair_keys = set(planned_pair_keys)
        pairs_with_trials = sum(any((task_id, arm, rep) in bundles for arm in PLANNED_ARMS) for task_id, rep in pair_keys)
    else:
        pair_keys = observed_grade_pairs | {(task, rep) for task, _, rep in rejected}
        pairs_with_trials = len(pair_keys)

    included_pairs: list[tuple[GradeRecord, GradeRecord]] = []
    pairs_by_task: dict[str, list[tuple[GradeRecord, GradeRecord]]] = defaultdict(list)
    excluded_by_task: dict[str, int] = defaultdict(int)
    excluded_pairs: list[dict[str, Any]] = []
    identical_assembly_pairs: list[dict[str, Any]] = []
    grader_mismatch_pairs: list[dict[str, Any]] = []
    duplicate_grade_pairs: list[dict[str, Any]] = []
    excluded_by_arm_reason: dict[str, dict[str, int]] = {
        "control": defaultdict(int),
        "treatment": defaultdict(int),
    }

    both_passed = 0
    both_failed = 0
    control_only: list[dict[str, Any]] = []
    treatment_only: list[dict[str, Any]] = []

    for task_id, rep in sorted(pair_keys):
        ctrl_rows = rows_by_key.get((task_id, "control", rep), [])
        trt_rows = rows_by_key.get((task_id, "treatment", rep), [])

        def _arm_exclusion(arm: str, rows: list[GradeRecord]) -> tuple[str | None, str]:
            if not rows:
                key = (task_id, arm, rep)
                if key in rejected:
                    reason = rejected[key][0]
                    return reason, "duplicate" if reason == "duplicate_grade" else "rejected"
                status = "not_graded" if key in bundles else "not_run"
                return status, "missing"
            if len(rows) > 1:
                return "duplicate_grade", "duplicate"
            row = rows[0]
            if not _is_included(row):
                return row.triage, row.triage
            if "task_changed_during_grading" in row.flags:
                return "task_changed_during_grading", row.triage
            return None, row.triage

        ctrl_excl, ctrl_triage = _arm_exclusion("control", ctrl_rows)
        trt_excl, trt_triage = _arm_exclusion("treatment", trt_rows)

        if ctrl_excl is not None or trt_excl is not None:
            reasons: list[str] = []
            if ctrl_excl is not None:
                reasons.append(f"control={ctrl_excl}")
                excluded_by_arm_reason["control"][ctrl_excl] += 1
            if trt_excl is not None:
                reasons.append(f"treatment={trt_excl}")
                excluded_by_arm_reason["treatment"][trt_excl] += 1
            entry = {
                "task_id": task_id,
                "rep": rep,
                "control_triage": ctrl_triage,
                "treatment_triage": trt_triage,
                "reason": ", ".join(reasons),
            }
            excluded_pairs.append(entry)
            if ctrl_excl == "duplicate_grade" or trt_excl == "duplicate_grade":
                duplicate_grade_pairs.append(
                    {
                        "task_id": task_id,
                        "rep": rep,
                        "control_rows": len(ctrl_rows) + len(rejected.get((task_id, "control", rep), [])),
                        "treatment_rows": len(trt_rows) + len(rejected.get((task_id, "treatment", rep), [])),
                    }
                )
            excluded_by_task[task_id] += 1
            continue

        ctrl = ctrl_rows[0]
        trt = trt_rows[0]

        if ctrl.grader_digest != trt.grader_digest:
            excluded_pairs.append(
                {
                    "task_id": task_id,
                    "rep": rep,
                    "control_triage": ctrl.triage,
                    "treatment_triage": trt.triage,
                    "reason": "grader_digest_mismatch",
                }
            )
            grader_mismatch_pairs.append(
                {
                    "task_id": task_id,
                    "rep": rep,
                    "control_grader_digest": ctrl.grader_digest,
                    "treatment_grader_digest": trt.grader_digest,
                }
            )
            excluded_by_arm_reason["control"]["grader_digest_mismatch"] += 1
            excluded_by_arm_reason["treatment"]["grader_digest_mismatch"] += 1
            excluded_by_task[task_id] += 1
            continue

        ctrl_record, trt_record = records.get(_key(ctrl)), records.get(_key(trt))
        ctrl_fp = ctrl_record.assembly_fingerprint if ctrl_record else None
        trt_fp = trt_record.assembly_fingerprint if trt_record else None
        if pair_reason(rule, ctrl_fp, trt_fp) == "identical_assembly":
            excluded_pairs.append(
                {
                    "task_id": task_id,
                    "rep": rep,
                    "control_triage": ctrl.triage,
                    "treatment_triage": trt.triage,
                    "reason": "identical_assembly",
                }
            )
            identical_assembly_pairs.append(
                {
                    "task_id": task_id,
                    "rep": rep,
                    "assembly_fingerprint": ctrl_fp,
                }
            )
            excluded_by_arm_reason["control"]["identical_assembly"] += 1
            excluded_by_arm_reason["treatment"]["identical_assembly"] += 1
            excluded_by_task[task_id] += 1
            continue

        included_pairs.append((ctrl, trt))
        pairs_by_task[task_id].append((ctrl, trt))
        if ctrl.passed and trt.passed:
            both_passed += 1
        elif not ctrl.passed and not trt.passed:
            both_failed += 1
        elif ctrl.passed and not trt.passed:
            control_only.append({"task_id": task_id, "rep": rep})
        else:
            treatment_only.append({"task_id": task_id, "rep": rep})

    cost_pairs = [(ctrl, trt) for ctrl, trt in included_pairs if ctrl.metrics.usage_complete and trt.metrics.usage_complete]
    cost_excluded_pairs = len(included_pairs) - len(cost_pairs)

    n_pairs = len(included_pairs)
    ctrl_passes = sum(1 for ctrl, _ in included_pairs if ctrl.passed)
    trt_passes = sum(1 for _, trt in included_pairs if trt.passed)
    ctrl_rate = (ctrl_passes / n_pairs) if n_pairs > 0 else None
    trt_rate = (trt_passes / n_pairs) if n_pairs > 0 else None
    delta_pp = ((trt_rate - ctrl_rate) * 100.0) if (ctrl_rate is not None and trt_rate is not None) else None

    excluded_trials_by_arm = {
        arm: {
            "total": sum(counts.values()),
            "by_reason": dict(sorted(counts.items())),
        }
        for arm, counts in excluded_by_arm_reason.items()
    }

    paired = {
        "planned_pairs": len(planned_pair_keys) if planned_pair_keys is not None else None,
        "pairs_with_trials": pairs_with_trials,
        "pairs": n_pairs,
        "cost_pairs": len(cost_pairs),
        "cost_excluded_pairs": cost_excluded_pairs,
        "control_passes": ctrl_passes,
        "treatment_passes": trt_passes,
        "control_pass_rate": _round_opt(ctrl_rate, 6),
        "treatment_pass_rate": _round_opt(trt_rate, 6),
        "pass_rate_delta_pp": _round_opt(delta_pp, 4),
        "concordant": {
            "both_passed": both_passed,
            "both_failed": both_failed,
        },
        "discordant": {
            "control_only": control_only,
            "treatment_only": treatment_only,
            "control_only_count": len(control_only),
            "treatment_only_count": len(treatment_only),
        },
        "excluded_pairs": excluded_pairs,
        "excluded_trials_by_arm": excluded_trials_by_arm,
        "identical_assembly_pairs": identical_assembly_pairs,
        "grader_mismatch_pairs": grader_mismatch_pairs,
        "duplicate_grade_pairs": duplicate_grade_pairs,
    }
    return paired, included_pairs, cost_pairs, pairs_by_task, excluded_by_task


def _cache_ratio(trials: list[GradeRecord]) -> float | None:
    inputs = sum(g.metrics.lead_input_tokens for g in trials)
    return _round_opt(sum(g.metrics.cache_read_tokens for g in trials if g.metrics.cache_read_tokens is not None) / inputs) if inputs else None


def _cache_positions(pairs: list[tuple[GradeRecord, GradeRecord]], records: dict[_Key, TrialRecord]) -> dict[_Key, str]:
    positions = {}
    for control, treatment in pairs:
        left, right = records.get(_key(control)), records.get(_key(treatment))
        if left and right and left.order != right.order:
            first, second = (control, treatment) if left.order < right.order else (treatment, control)
            positions[_key(first)] = "first"
            positions[_key(second)] = "second"
    return positions


def _summarize_arm(
    all_grades: list[GradeRecord],
    paired_trials: list[GradeRecord],
    cost_trials: list[GradeRecord],
    *,
    cost_excluded_pairs: int,
    positions: dict[_Key, str],
) -> dict[str, Any]:
    """Build unpaired triage inventory plus paired-only outcomes and cost with no detected usage gaps."""
    triage_counts = {name: 0 for name in TRIAGE_CLASSES}
    for grade in all_grades:
        if grade.triage in triage_counts:
            triage_counts[grade.triage] += 1

    n_paired = len(paired_trials)
    n_passed = sum(1 for grade in paired_trials if grade.passed is True)
    n_budget = sum(1 for grade in paired_trials if grade.triage == "budget")
    n_budget_stopped = sum(1 for grade in paired_trials if _is_budget_stopped(grade))
    n_over_token_budget = n_budget - n_budget_stopped
    n_unclassified_model_errors = sum(1 for grade in all_grades if "model_error_unclassified" in grade.flags)
    pass_rate = (n_passed / n_paired) if n_paired > 0 else None

    n_cost = len(cost_trials)
    n_cost_passed = sum(1 for grade in cost_trials if grade.passed is True)
    total_tokens = sum(grade.metrics.total_tokens for grade in cost_trials)
    input_tokens = sum(grade.metrics.input_tokens for grade in cost_trials)
    output_tokens = sum(grade.metrics.output_tokens for grade in cost_trials)
    subagent_tokens = sum(grade.metrics.subagent_tokens for grade in cost_trials)
    cache_trials = [g for g in cost_trials if valid_cache_read(g.metrics) and g.metrics.lead_input_tokens > 0]
    unreported = sum(g.metrics.cache_read_tokens is None and g.metrics.lead_input_tokens > 0 for g in cost_trials)
    cache_by_position = {}
    for position in ("first", "second"):
        measured = [g for g in cache_trials if positions.get(_key(g)) == position]
        cache_by_position[position] = {
            "pairs": sum(positions.get(_key(g)) == position for g in paired_trials),
            "measured": len(measured),
            "cache_hit_ratio": _cache_ratio(measured),
        }

    mean_total_tokens = (total_tokens / n_cost) if n_cost > 0 else None
    mean_input_tokens = (input_tokens / n_cost) if n_cost > 0 else None
    mean_output_tokens = (output_tokens / n_cost) if n_cost > 0 else None
    mean_subagent_tokens = (subagent_tokens / n_cost) if n_cost > 0 else None
    mean_cache_read_tokens = sum(g.metrics.cache_read_tokens for g in cache_trials if g.metrics.cache_read_tokens is not None) / len(cache_trials) if cache_trials else None
    tokens_per_solved = (total_tokens / n_cost_passed) if n_cost_passed > 0 else None
    mean_lead_turns = (sum(grade.metrics.lead_turns for grade in cost_trials) / n_cost) if n_cost > 0 else None
    mean_wall_seconds = (sum(grade.metrics.wall_seconds for grade in cost_trials) / n_cost) if n_cost > 0 else None

    return {
        # Unpaired inventory over participating trials of this arm (counts only, no rates).
        "trials": len(all_grades),
        "triage": triage_counts,
        # Compared metrics computed strictly over included pairs.
        "included_pairs": n_paired,
        "budget_trials": n_budget,
        "budget_stopped_trials": n_budget_stopped,
        "over_token_budget_trials": n_over_token_budget,
        "unclassified_model_error_trials": n_unclassified_model_errors,
        "passed": n_passed,
        "pass_rate": _round_opt(pass_rate, 6),
        "cost": {
            "pairs": n_cost,
            "excluded_pairs": cost_excluded_pairs,
            "mean_total_tokens": _round_opt(mean_total_tokens, 2),
            "mean_input_tokens": _round_opt(mean_input_tokens, 2),
            "mean_output_tokens": _round_opt(mean_output_tokens, 2),
            "mean_subagent_tokens": _round_opt(mean_subagent_tokens, 2),
            "mean_cache_read_tokens": _round_opt(mean_cache_read_tokens, 2),
            "tokens_per_solved_task": _round_opt(tokens_per_solved, 2),
            "cache_hit_ratio": _cache_ratio(cache_trials),
            "cache_by_position": cache_by_position,
            **({"cache_measured": len(cache_trials), "cache_unreported": unreported} if unreported else {}),
            "mean_lead_turns": _round_opt(mean_lead_turns, 4),
            "mean_wall_seconds": _round_opt(mean_wall_seconds, 4),
        },
    }


def _build_tasks(
    grades: list[GradeRecord],
    arms_order: list[str],
    pairs_by_task: dict[str, list[tuple[GradeRecord, GradeRecord]]],
    excluded_by_task: dict[str, int],
    *,
    planned_task_ids: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    if planned_task_ids is not None:
        task_ids = sorted(planned_task_ids)
    else:
        task_ids = sorted({grade.task_id for grade in grades})
    tasks_report: dict[str, dict[str, Any]] = {}

    for task_id in task_ids:
        task_pairs = pairs_by_task.get(task_id, [])
        n_pairs = len(task_pairs)
        paired_by_arm: dict[str, list[GradeRecord]] = {
            "control": [ctrl for ctrl, _ in task_pairs],
            "treatment": [trt for _, trt in task_pairs],
        }

        per_arm: dict[str, dict[str, Any]] = {}
        for arm in arms_order:
            arm_paired = paired_by_arm.get(arm, [])
            n_arm = len(arm_paired)
            n_pass = sum(1 for g in arm_paired if g.passed is True)
            n_budget = sum(1 for g in arm_paired if g.triage == "budget")
            per_arm[arm] = {
                "included_pairs": n_arm,
                "budget_trials": n_budget,
                "passed": n_pass,
                "failed": n_arm - n_pass,
                "pass_rate": _round_opt(n_pass / n_arm if n_arm > 0 else None, 6),
            }

        paired_ctrl_passes = sum(1 for ctrl, _ in task_pairs if ctrl.passed)
        paired_trt_passes = sum(1 for _, trt in task_pairs if trt.passed)
        paired_delta_pp = ((paired_trt_passes - paired_ctrl_passes) / n_pairs * 100.0) if n_pairs > 0 else None

        labels: list[str] = []
        if n_pairs > 0:
            if paired_trt_passes == paired_ctrl_passes:
                labels.append("no-lift")
            elif paired_trt_passes < paired_ctrl_passes:
                labels.append("negative-delta")
            if paired_ctrl_passes == n_pairs:
                labels.append("control-saturated")
            if paired_trt_passes == n_pairs:
                labels.append("treatment-saturated")
            if (0 < paired_ctrl_passes < n_pairs) or (0 < paired_trt_passes < n_pairs):
                labels.append("flaky")

        tasks_report[task_id] = {
            "arms": per_arm,
            "pairs": n_pairs,
            "excluded_pairs": excluded_by_task.get(task_id, 0),
            "paired_control_passes": paired_ctrl_passes,
            "paired_treatment_passes": paired_trt_passes,
            "paired_delta_pp": _round_opt(paired_delta_pp, 4),
            "labels": labels,
        }
    return tasks_report


def _grader_changed_tasks(grades: list[GradeRecord], planned_graders: dict[str, str]) -> list[str]:
    changed: set[str] = set()
    for grade in grades:
        if "grader_changed" in grade.flags:
            changed.add(grade.task_id)
            continue
        planned_digest = planned_graders.get(grade.task_id)
        if planned_digest is not None and grade.grader_digest is not None and grade.grader_digest != planned_digest:
            changed.add(grade.task_id)
    return sorted(changed)


def _build_caveats(
    experiment: dict[str, Any],
    has_experiment_file: bool,
    arms: dict[str, dict[str, Any]],
    paired: dict[str, Any],
    tasks: dict[str, dict[str, Any]],
    *,
    unexpected_rows: list[dict[str, Any]],
    grader_changed_tasks: list[str],
) -> list[str]:
    caveats = ["Fewer than 3 repetitions per task or a paired pass-rate difference under 3 percentage points is not evidence of a difference. No statistical significance tests are computed."]
    declared_trials = experiment.get("trials")
    low_rep_tasks = [task_id for task_id, info in tasks.items() if info["pairs"] < MIN_REPS_FOR_EVIDENCE]
    if (isinstance(declared_trials, int) and declared_trials < MIN_REPS_FOR_EVIDENCE) or low_rep_tasks:
        detail = f" ({', '.join(low_rep_tasks)})" if low_rep_tasks else ""
        caveats.append(f"Fewer than {MIN_REPS_FOR_EVIDENCE} included repetitions on at least one task{detail}; treat differences as exploratory only.")

    delta_pp = paired.get("pass_rate_delta_pp")
    if delta_pp is not None and abs(delta_pp) < MIN_DELTA_PP_FOR_EVIDENCE:
        caveats.append(f"Paired pass-rate difference ({delta_pp:+.2f} pp) is under {MIN_DELTA_PP_FOR_EVIDENCE:.0f} percentage points and is not evidence of a difference.")

    if unexpected_rows:
        caveats.append(f"{len(unexpected_rows)} unexpected grade row(s) were excluded from the inventory and paired comparison. See the rejected rows for reasons.")

    excluded = paired.get("excluded_pairs") or []
    identical = paired.get("identical_assembly_pairs") or []
    grader_mismatch = paired.get("grader_mismatch_pairs") or []
    duplicate_pairs = paired.get("duplicate_grade_pairs") or []
    not_run_both = [pair for pair in excluded if pair.get("reason") == "control=not_run, treatment=not_run"]
    not_graded_pairs = [pair for pair in excluded if "not_graded" in str(pair.get("reason", ""))]
    special = {
        *(pair["task_id"] + ":" + str(pair["rep"]) for pair in identical),
        *(pair["task_id"] + ":" + str(pair["rep"]) for pair in grader_mismatch),
        *(pair["task_id"] + ":" + str(pair["rep"]) for pair in duplicate_pairs),
        *(pair["task_id"] + ":" + str(pair["rep"]) for pair in not_run_both),
        *(pair["task_id"] + ":" + str(pair["rep"]) for pair in not_graded_pairs),
    }
    other_excluded = [pair for pair in excluded if (pair["task_id"] + ":" + str(pair["rep"])) not in special]

    if identical:
        caveats.append(f"{len(identical)} pair(s) were excluded because both arms assembled the same agent (identical_assembly).")
    if duplicate_pairs:
        caveats.append(f"{len(duplicate_pairs)} pair(s) were excluded because an arm had duplicate grade rows.")
    if grader_mismatch:
        caveats.append(f"{len(grader_mismatch)} pair(s) were excluded because the two arms carried different grader digests.")
    if not_run_both:
        caveats.append(f"{len(not_run_both)} planned pair(s) have no trial on either arm.")
    if not_graded_pairs:
        caveats.append(f"{len(not_graded_pairs)} pair(s) have trial evidence on disk that is not graded.")
    if other_excluded:
        caveats.append(f"{len(other_excluded)} pair(s) were excluded because an arm had no usable grade.")

    excluded_by_arm = paired.get("excluded_trials_by_arm") or {}
    ctrl_lost = excluded_by_arm.get("control", {}).get("total", 0)
    trt_lost = excluded_by_arm.get("treatment", {}).get("total", 0)
    if ctrl_lost != trt_lost:
        caveats.append(f"Uneven trial exclusion across arms (control: {ctrl_lost}, treatment: {trt_lost}); uneven exclusion selects the sample.")

    cost_excluded = paired.get("cost_excluded_pairs", 0)
    if cost_excluded > 0:
        caveats.append(f"{cost_excluded} included pair(s) were omitted from all cost columns because at least one arm had a detected usage gap.")

    stopped_counts = {arm: data["budget_stopped_trials"] for arm, data in arms.items() if data.get("budget_stopped_trials", 0) > 0}
    if stopped_counts:
        summary = ", ".join(f"{arm}: {count}" for arm, count in stopped_counts.items())
        caveats.append(f"Included pairs contain budget-stopped trial(s) whose cost was cut short ({summary}).")

    over_token_counts = {arm: data["over_token_budget_trials"] for arm, data in arms.items() if data.get("over_token_budget_trials", 0) > 0}
    if over_token_counts:
        summary = ", ".join(f"{arm}: {count}" for arm, count in over_token_counts.items())
        caveats.append(f"Included pairs contain trial(s) that finished above their token budget ({summary}); their cost was not cut short.")

    unclassified_counts = {arm: data["unclassified_model_error_trials"] for arm, data in arms.items() if data.get("unclassified_model_error_trials", 0) > 0}
    if unclassified_counts:
        summary = ", ".join(f"{arm}: {count}" for arm, count in unclassified_counts.items())
        caveats.append(f"Trials with unclassified model errors, including excluded pairs ({summary}). Check gateway.log and compare the figures with those pairs removed.")

    if any("task_changed_during_grading" in pair["reason"] for pair in excluded):
        caveats.append("Task files changed during grading. Both arms used the same private copy. Regrade the affected tasks with stable files before comparing them.")
    if grader_changed_tasks:
        caveats.append(f"Task(s) were graded with checks that differ from the planned grader digest: {', '.join(grader_changed_tasks)}.")

    if not has_experiment_file:
        caveats.insert(0, "This evidence has no plan and was not verified. Because experiment.json was absent, the planned pairs and task files could not be checked.")

    return caveats


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _fmt_float(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _fmt_delta(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.2f} pp"


def _trial_checks(grades: list[GradeRecord], paired: dict[str, Any]) -> list[dict[str, Any]]:
    """Publish a numeric projection of the exact grader's selected facts."""
    excluded = {(row["task_id"], row["rep"]) for row in paired["excluded_pairs"]}
    rows = []
    for grade in grades:
        facts = {}
        for check in grade.checks:
            for path in check.report_fields:
                value: Any = check.fields
                for key in path.split("."):
                    value = value.get(key) if isinstance(value, dict) else None
                facts[f"{safe_label(check.id)}.{path}"] = value if isinstance(value, bool | int | float) else None
        rows.append(
            {
                "task_id": grade.task_id,
                "arm": grade.arm,
                "rep": grade.rep,
                "included": (grade.task_id, grade.rep) not in excluded,
                "triage": grade.triage,
                "passed": grade.passed,
                "failed_checks": [safe_label(c.id) for c in grade.checks if not c.passed],
                "facts": facts,
            }
        )
    return rows


def _append_trial_checks(lines: list[str], report: dict[str, Any]) -> None:
    paired = report["paired"]
    total = paired["planned_pairs"]
    lines.append(f"- **Valid pairs** {paired['pairs']}/{total} · **Complete usage** {paired['cost_pairs']}/{total} · **Excluded** {len(paired['excluded_pairs'])}")
    if ref := report.get("archive"):
        root = f"../../runs/{ref['run']}/"
        grades = f"../../grades/{ref['grade']}/{GRADES_FILE}"
    else:
        root, grades = "", GRADES_FILE
    lines.extend(["", f"## Trial checks · [Grade records]({grades})", "", "| Trial | Arm | Rep | Pair | Verdict | Failed checks | Observed facts |", "| --- | --- | ---: | --- | --- | --- | --- |"])
    for row in report["trial_checks"]:
        task, arm, rep = row["task_id"], row["arm"], row["rep"]
        path = f"{root}trials/{task}/{arm}/{rep}/{TRIAL_FILE}"
        trial = f"[{task}]({path})" if re.fullmatch(r"[a-z0-9_-]+", task) else safe_label(task)
        included = "included" if row["included"] else "excluded"
        verdict = row["triage"] if row["passed"] is None else ("pass" if row["passed"] else "fail")
        failed = ", ".join(row["failed_checks"]) or "—"
        facts = " · ".join(f"`{key}={json.dumps(value) if value is not None else 'n/a'}`" for key, value in row["facts"].items()) or "—"
        lines.append(f"| {trial} | {arm} | {rep} | {included} | {verdict} | {failed} | {facts} |")


def render_markdown(report: dict[str, Any]) -> str:
    """Render ``report`` into readable Markdown tables."""
    exp = report["experiment"]
    arms = report["arms"]
    tasks = report["tasks"]
    caveats = report["caveats"]

    lines: list[str] = []
    name = exp.get("name") or "(unnamed)"
    lever = exp.get("declared_lever") or "(not specified)"
    lines.append(f"# Agent Task Eval Report: {name}")
    lines.append("")
    lines.append(f"- **Declared lever**: `{safe_label(lever) if exp.get('declared_lever') else lever}`")
    if exp.get("git_head"):
        lines.append(f"- **Checkout** `{safe_label(exp['git_head'])}`")
    if exp.get("spec"):
        try:
            description = setting(ExperimentSpec.model_validate(exp["spec"]))
        except (TypeError, ValueError):
            description = None
        if description:
            lines.append(f"- **Setting** `{description}`")
    if paths := exp.get("descriptor_diff"):
        lines.append("- **Assembly changes** " + ", ".join(f"`{safe_label(path)}`" for path in paths))
    environment = exp.get("environment")
    if environment:
        lines.append(f"- **Agent environment** `{environment['profile']}` (`{environment['provider']}`)")
        if environment.get("cpus") and environment.get("memory"):
            lines.append(f"- **Limits** CPU `{environment['cpus']}` · Memory `{environment['memory']}`")
        if capabilities := environment.get("capabilities"):
            lines.append("- **Capabilities** " + ", ".join(f"`{name}`" for name in capabilities))
        if versions := environment.get("versions"):
            lines.append("- **Pinned versions** " + ", ".join(f"`{name}=={version}`" for name, version in sorted(versions.items())))
        if environment.get("image_id"):
            lines.append(f"- **Agent image** `{environment['image_id']}`")
            lines.append(f"- **Network** `{environment['network']}` · **Proxy image** `{environment['proxy_image_id']}`")
        if (exp.get("model") or {}).get("use") == SCRIPTED_MODEL_USE:
            lines.append("- **Scripted run** Tool calls were prescribed. Scores only verify execution and artifacts.")
    comparison = exp.get("comparison") or {}
    if comparison and (exp.get("subjects") or exp.get("materials")):
        lines.append("- **Changed files** " + ", ".join(f"`{path}`" for path in comparison["differences"]))
    if materials := exp.get("materials"):
        for index, item in enumerate(materials["control"]):
            label = item["kind"].capitalize()
            revisions = (f"{arm} `{materials[arm][index]['revision']}`" for arm in PLANNED_ARMS)
            lines.append(f"- **{label} revisions** " + ", ".join(revisions))
    lines.append(f"- **Planned repetitions**: {exp.get('trials', 'n/a')}")
    lines.append(f"- **Tasks**: {len(tasks)}")
    if "trial_checks" in report:
        _append_trial_checks(lines, report)
    lines.append("")

    lines.append("## Trial Inventory (Accepted Rows, Unpaired)")
    lines.append("")
    lines.append("| Arm | Total Trials | Behavior | Budget | Blocked | Eval Error |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for arm, data in arms.items():
        tri = data["triage"]
        lines.append(f"| {arm} | {data['trials']} | {tri['behavior']} | {tri['budget']} | {tri['blocked']} | {tri['eval_error']} |")
    lines.append("")

    if report["unexpected_rows"]:
        lines.extend(["### Rejected Grade Rows", "", "| Task | Arm | Rep | Reasons |", "| --- | --- | ---: | --- |"])
        for row in report["unexpected_rows"]:
            lines.append(f"| {row['task_id']} | {row['arm']} | {row['rep']} | {', '.join(row['reasons'])} |")
        lines.append("")

    if report.get("trial_notes"):
        lines.extend(["### Trial Notes", "", "| Task | Arm | Rep | Class | Flags |", "| --- | --- | ---: | --- | --- |"])
        for row in report["trial_notes"]:
            lines.append(f"| {row['task_id']} | {row['arm']} | {row['rep']} | {row['triage']} | {', '.join(row['flags'])} |")
        lines.append("")

    if report.get("observations"):
        # The reason column appears only when a row has a reason, so a report of old evidence keeps its table.
        reasons = any(row.get("reason") for row in report["observations"])
        header, rule = "| Task | Arm | Rep | Evidence | Status | Records |", "| --- | --- | ---: | --- | --- | ---: |"
        lines.extend(["## Observation coverage", "", header + (" Reason |" if reasons else ""), rule + (" --- |" if reasons else "")])
        for row in report["observations"]:
            count = row["records"] if row["records"] is not None else "n/a"
            line = f"| {row['task_id']} | {row['arm']} | {row['rep']} | {row['evidence']} | {row['status']} | {count} |"
            if reasons:
                # A reason is one table cell.
                line += " " + " ".join(str(row.get("reason") or "").split()).replace("|", "\\|") + " |"
            lines.append(line)
        lines.append("")
    _append_comparison(lines, report, "Paired Comparison")
    if report.get("unclassified_model_errors"):
        lines.extend(["## Unclassified Model Errors", "", "| Task | Arm | Rep | Status | Error Type | Passed |", "| --- | --- | ---: | ---: | --- | --- |"])
        for row in report["unclassified_model_errors"]:
            status = row["status_code"] if row["status_code"] is not None else "n/a"
            lines.append(f"| {row['task_id']} | {row['arm']} | {row['rep']} | {status} | {row['error_type'] or 'n/a'} | {row['passed']} |")
        lines.append("")
        lines.extend(["The comparison below omits both arms of every pair listed above.", ""])
        _append_comparison(lines, report["without_unclassified_model_errors"], "Sensitivity to Unclassified Model Errors")

    lines.append("## Caveats")
    lines.append("")
    for caveat in caveats:
        lines.append(f"- {caveat}")
    lines.append("")
    # A lone surrogate in a path or error type has no UTF-8 spelling.
    return "\n".join(lines).encode("utf-8", errors="backslashreplace").decode("utf-8")


def _append_comparison(lines: list[str], comparison: dict[str, Any], title: str) -> None:
    paired, arms, tasks = comparison["paired"], comparison["arms"], comparison["tasks"]
    lines.append(f"## {title}")
    lines.append("")
    disc = paired["discordant"]
    conc = paired["concordant"]
    planned_pairs_str = "n/a" if paired.get("planned_pairs") is None else str(paired["planned_pairs"])
    pairs_with_trials_str = str(paired.get("pairs_with_trials", paired["pairs"]))
    lines.append("| Planned Pairs | Pairs With Trials | Included Pairs | Control Pass Rate | Treatment Pass Rate | Delta | Both Passed | Both Failed | Control Only | Treatment Only | Excluded Pairs |")
    lines.append("| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    lines.append(
        f"| {planned_pairs_str} | {pairs_with_trials_str} | {paired['pairs']} | {_fmt_pct(paired['control_pass_rate'])} | {_fmt_pct(paired['treatment_pass_rate'])} "
        f"| {_fmt_delta(paired['pass_rate_delta_pp'])} | {conc['both_passed']} | {conc['both_failed']} "
        f"| {disc['control_only_count']} | {disc['treatment_only_count']} | {len(paired['excluded_pairs'])} |"
    )
    lines.append("")

    if paired["excluded_pairs"]:
        lines.append("### Excluded Pairs")
        lines.append("")
        lines.append("| Task | Rep | Control | Treatment | Reason |")
        lines.append("| --- | ---: | --- | --- | --- |")
        for pair in paired["excluded_pairs"]:
            lines.append(f"| {pair['task_id']} | {pair['rep']} | {pair['control_triage']} | {pair['treatment_triage']} | {_format_pair_reason_md(pair['reason'])} |")
        lines.append("")

    excluded_by_arm = paired.get("excluded_trials_by_arm") or {}
    if any(info.get("total", 0) > 0 for info in excluded_by_arm.values()):
        lines.append("### Excluded Trials by Arm and Reason")
        lines.append("")
        lines.append("| Arm | Reason | Count |")
        lines.append("| --- | --- | ---: |")
        for arm in ("control", "treatment"):
            by_reason = excluded_by_arm.get(arm, {}).get("by_reason", {})
            for reason, count in sorted(by_reason.items()):
                lines.append(f"| {arm} | {_format_reason_label(reason)} | {count} |")
        lines.append("")

    lines.append("### Arm Outcomes & Cost (Included Pairs Only)")
    lines.append("")
    cost_pairs = paired.get("cost_pairs", paired["pairs"])
    cost_excluded = paired.get("cost_excluded_pairs", 0)
    lines.append(
        "Token totals include reported usage for the lead agent, subagents and middleware. Cache hit ratios use lead-agent input tokens. "
        f"Cost columns cover {cost_pairs} of {paired['pairs']} included pair(s) with no detected usage gap ({cost_excluded} pair(s) left out)."
    )
    lines.append("")
    lines.append("| Arm | Included Pairs | Cost Pairs | Budget Trials | Passed | Pass Rate | Mean Tokens / Trial | Mean Subagent Tokens | Tokens / Solved | Cache Hit Ratio | Mean Lead Turns | Mean Wall (s) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for arm, data in arms.items():
        cost = data["cost"]
        lines.append(
            f"| {arm} | {data['included_pairs']} | {cost.get('pairs', data['included_pairs'])} | {data['budget_trials']} | {data['passed']} | {_fmt_pct(data['pass_rate'])} "
            f"| {_fmt_float(cost['mean_total_tokens'], 1)} | {_fmt_float(cost.get('mean_subagent_tokens'), 1)} | {_fmt_float(cost['tokens_per_solved_task'], 1)} "
            f"| {_fmt_pct(cost['cache_hit_ratio'])} | {_fmt_float(cost['mean_lead_turns'], 2)} "
            f"| {_fmt_float(cost['mean_wall_seconds'], 2)} |"
        )
    lines.append("")

    if paired["has_cache_reads"]:
        lines.extend(
            [
                "### Cache Hit Ratio by Position",
                "",
                "| Arm | Pairs Led | Hit Ratio When First | Trials Measured | Hit Ratio When Second | Trials Measured |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for arm, data in arms.items():
            positions = data["cost"]["cache_by_position"]
            first, second = positions["first"], positions["second"]
            lines.append(f"| {arm} | {first['pairs']} | {_fmt_pct(first['cache_hit_ratio'])} | {first['measured']} | {_fmt_pct(second['cache_hit_ratio'])} | {second['measured']} |")
        lines.append("")

    lines.append("### Per-Task Breakdown (Included Pairs Only)")
    lines.append("")
    lines.append("| Task | Pairs | Excluded | Control Passes | Treatment Passes | Paired Delta | Labels |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
    for task_id, data in tasks.items():
        ctrl = data["arms"].get("control")
        trt = data["arms"].get("treatment")
        ctrl_str = f"{ctrl['passed']}/{ctrl['included_pairs']}" if ctrl else "0/0"
        trt_str = f"{trt['passed']}/{trt['included_pairs']}" if trt else "0/0"
        labels = ", ".join(data["labels"]) if data["labels"] else "-"
        lines.append(f"| {task_id} | {data['pairs']} | {data['excluded_pairs']} | {ctrl_str} | {trt_str} | {_fmt_delta(data['paired_delta_pp'])} | {labels} |")
    lines.append("")


def _comparison(
    grades: list[GradeRecord],
    records: dict[_Key, TrialRecord],
    bundles: dict[_Key, TrialBundle],
    rejected: dict[_Key, list[str]],
    arms_order: list[str],
    planned_task_ids: list[str] | None,
    planned_pair_keys: set[tuple[str, int]] | None,
    *,
    rule: Comparison | None = None,
    progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    emit(progress, "report_pairing")
    paired, included_pairs, cost_pairs, pairs_by_task, excluded_by_task = _build_paired(
        grades,
        records,
        bundles,
        rejected,
        rule=rule,
        planned_pair_keys=planned_pair_keys,
    )
    emit(progress, "report_computing")
    paired_by_arm: dict[str, list[GradeRecord]] = {
        "control": [ctrl for ctrl, _ in included_pairs],
        "treatment": [trt for _, trt in included_pairs],
    }
    cost_by_arm: dict[str, list[GradeRecord]] = {
        "control": [ctrl for ctrl, _ in cost_pairs],
        "treatment": [trt for _, trt in cost_pairs],
    }
    positions = _cache_positions(included_pairs, records)
    arms = {
        arm: _summarize_arm(
            [grade for grade in grades if grade.arm == arm],
            paired_by_arm.get(arm, []),
            cost_by_arm.get(arm, []),
            cost_excluded_pairs=paired["cost_excluded_pairs"],
            positions=positions,
        )
        for arm in arms_order
    }
    tasks = _build_tasks(grades, arms_order, pairs_by_task, excluded_by_task, planned_task_ids=planned_task_ids)
    counted = [g for pair in included_pairs for g in pair]
    paired["has_cache_reads"] = any(g.metrics.cache_read_tokens is not None and g.metrics.cache_read_tokens > 0 for g in counted)
    paired["has_external_usage"] = any(g.metrics.subagent_tokens > 0 or g.metrics.middleware_tokens > 0 for g in counted)
    return {"arms": arms, "paired": paired, "tasks": tasks}


def _unclassified_rows(grades: list[GradeRecord], bundles: dict[_Key, TrialBundle]) -> list[dict[str, Any]]:
    rows = []
    for grade in grades:
        if "model_error_unclassified" not in grade.flags:
            continue
        bundle = bundles.get(_key(grade))
        try:
            status, error_type = model_error_details(bundle) if bundle else (None, None)
        except (OSError, TypeError, ValueError, RecursionError):
            status, error_type = None, None
        rows.append({"task_id": grade.task_id, "arm": grade.arm, "rep": grade.rep, "status_code": status, "error_type": error_type, "passed": grade.passed})
    return rows


def build_report(out: Path, *, progress: ProgressCallback | None = None, grade_dir: Path | None = None, destination: Path | None = None, archive_ref: dict[str, str] | None = None) -> dict[str, Any]:
    """Read ``grades.jsonl``, write ``report.json`` and ``report.md``, and return the report dict.

    ``progress`` receives a ``ProgressEvent`` at each step, in this order:
    ``report_reading``, one ``report_verifying`` per grade row, ``report_pairing``,
    ``report_computing``, ``report_analyzing`` and ``report_saving``. Nothing is
    written before ``report_saving``. An event carries counters only.
    """
    emit(progress, "report_reading")
    # An unreadable experiment.json stops the command and writes nothing.
    experiment_record = read_experiment(out)
    if experiment_record and experiment_record.batch and (grade_dir is None or destination is None):
        raise ValueError("use report RUN --archive ROOT --grade-id ID for versioned evidence")
    grades_path = (grade_dir or out) / GRADES_FILE
    if not grades_path.is_file():
        raise ValueError(f"grades file not found: {grades_path}")

    all_grades = read_grades(grade_dir or out)
    has_experiment_file = experiment_record is not None

    if experiment_record is not None:
        experiment_info = experiment_record.model_dump(mode="json")
        planned_task_ids: list[str] | None = sorted(experiment_record.tasks.keys())
        planned_graders = {task_id: digests.grader for task_id, digests in experiment_record.tasks.items()}
        planned_pair_keys: set[tuple[str, int]] | None = {(task_id, rep) for task_id in planned_task_ids for rep in range(1, experiment_record.trials + 1)}
    else:
        reps = max((grade.rep for grade in all_grades), default=0)
        experiment_name = all_grades[0].experiment if all_grades else None
        experiment_info = {
            "name": experiment_name,
            "declared_lever": None,
            "trials": reps,
            "tasks": sorted({grade.task_id for grade in all_grades}),
        }
        planned_task_ids = None
        planned_graders = {}
        planned_pair_keys = None

    bundles = {(b.directory.parent.parent.name, b.directory.parent.name, int(b.directory.name)): b for b in iter_trials(out)}
    grades, unexpected_rows, rejected = _partition_grades(out, all_grades, experiment_record, bundles, progress=progress)
    arms_order = _ordered_arm_names(all_grades, has_plan=has_experiment_file)
    records = _read_records(grades, bundles)
    rule = experiment_record.comparison if experiment_record else None
    comparison = _comparison(grades, records, bundles, rejected, arms_order, planned_task_ids, planned_pair_keys, rule=rule, progress=progress)
    arms, paired, tasks = comparison["arms"], comparison["paired"], comparison["tasks"]
    emit(progress, "report_analyzing")
    grader_changed = _grader_changed_tasks(grades, planned_graders)
    caveats = _build_caveats(
        experiment_info,
        has_experiment_file,
        arms,
        paired,
        tasks,
        unexpected_rows=unexpected_rows,
        grader_changed_tasks=grader_changed,
    )

    report: dict[str, Any] = {
        "experiment": experiment_info,
        **comparison,
        "unexpected_rows": unexpected_rows,
        "caveats": caveats,
    }
    if experiment_record:
        report["trial_checks"] = _trial_checks(grades, paired)
    if experiment_record and experiment_record.evidence_plan:
        plan = experiment_record.evidence_plan
        rows = []
        for grade in grades:
            broken = bool({"seal_broken", "observations_broken"}.intersection(grade.flags))
            members = {}
            if not broken and plan.observed():
                members = {item.evidence: item for item in read_manifest(bundles[_key(grade)].directory).entries}
            for entry in plan.entries:
                if entry.provider_kind == "native":
                    continue
                rows.append({"task_id": grade.task_id, "arm": grade.arm, "rep": grade.rep, **_coverage(entry, members.get(entry.evidence), broken)})
        if rows:
            report["observations"] = rows
    if paired["has_external_usage"]:
        caveats.append("No detected gap means each run reported usage covering the observed responses. The Gateway HTTP record omits the count of subagent and middleware calls without usage, so reported totals may be low.")
    for arm, totals in arms.items():
        cost = totals["cost"]
        if cost.get("cache_unreported"):
            caveats.append(f"{arm} has unreported cache usage on {cost['cache_unreported']} trial(s). Cache ratios use {cost['cache_measured']} of {cost['pairs']} cost trials.")
    if paired["has_cache_reads"]:
        caveats.append("Compare arms only within the same pair position for cache hit ratios. The first arm may encounter a cold cache. Tied or unknown execution orders have no position.")

    notes = []
    for grade in grades:
        flags = list(grade.flags)
        if grade.metrics.cache_read_tokens is not None and not valid_cache_read(grade.metrics) and "invalid_cache_read" not in flags:
            flags.append("invalid_cache_read")
        if grade.triage == "eval_error" or {"nonzero_exit", "invalid_cache_read", "waiting_for_input"}.intersection(flags):
            notes.append({"task_id": grade.task_id, "arm": grade.arm, "rep": grade.rep, "triage": grade.triage, "flags": flags})
    if notes:
        report["trial_notes"] = notes
    if any("invalid_cache_read" in note["flags"] for note in notes):
        caveats.append("Cache reads exceeded lead input tokens on trials flagged invalid_cache_read. Their cache figures are omitted.")

    unclassified = _unclassified_rows(grades, bundles)
    if unclassified:
        report["unclassified_model_errors"] = unclassified
        affected = {(r["task_id"], r["rep"]) for r in unclassified}
        remaining = [g for g in grades if (g.task_id, g.rep) not in affected]
        remaining_keys = planned_pair_keys - affected if planned_pair_keys is not None else None
        remaining_rejected = {k: v for k, v in rejected.items() if (k[0], k[2]) not in affected}
        report["without_unclassified_model_errors"] = _comparison(remaining, records, bundles, remaining_rejected, arms_order, planned_task_ids, remaining_keys, rule=rule)
    if archive_ref:
        report["archive"] = archive_ref
    markdown = render_markdown(report)
    if archive_ref:
        markdown += f"\nBatch {archive_ref['batch']} · Run {archive_ref['execution_id']} · Grade {archive_ref['grade']} · Report {archive_ref['report']}\n"
    emit(progress, "report_saving")
    target = destination or out
    if destination is not None and any((target / name).exists() for name in (REPORT_JSON_FILE, REPORT_MD_FILE)):
        raise ValueError("report version exists")
    write_json(target / REPORT_JSON_FILE, report)
    write_text_atomic(target / REPORT_MD_FILE, markdown)
    return report


def planned_setting(out: Path, report: dict[str, Any]) -> tuple[ExperimentSpec | None, str | None]:
    """The experiment and model mode of the plan that ``report`` was built from.

    Both are ``None`` when the evidence has no plan or the plan's spec does not
    load. The mode is what ``model_info`` resolves after the task and arm
    patches, so it needs the staged tasks, whose config patches can replace the
    model: it is ``None`` when a staged copy is missing or no longer has the
    planned digests, and when the plan lists no task. Neither value is part of
    the report.
    """
    info = report.get("experiment") or {}
    if "execution_id" not in info:
        return None, None
    try:
        experiment = ExperimentRecord.model_validate(info)
        spec = ExperimentSpec.model_validate(experiment.spec)
    except (ValueError, TypeError):
        return None, None
    if not experiment.tasks:
        # ``model_info`` over no task is ``all([])``: scripted by vacuous truth, which no plan shows.
        return spec, None
    try:
        tasks = [load_staged_task(out, task_id, experiment) for task_id in sorted(experiment.tasks)]
        _, mode = model_info(spec, tasks)
    except (OSError, ValueError, TypeError, RecursionError):
        return spec, None
    return spec, mode
