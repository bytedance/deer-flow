"""Build paired comparison reports (``report.json`` and ``report.md``) from ``grades.jsonl``.

Every number compared between arms (pass rate, mean cost per trial, tokens per
solved task, cache hit ratio, lead turns, wall time, and per-task pass counts
and labels) is computed over the trials of **included pairs only**, so both
arms are always measured on the exact same ``(task, rep)`` set. Cost columns
further restrict to included pairs in which both trials have complete usage.
Per-arm triage counts are reported separately as an unpaired inventory of
participating trials with no rates.

When ``experiment.json`` is present, it is authoritative: only grade rows for
that experiment, its planned tasks, ``control``/``treatment`` arms, and planned
repetitions take part; all other rows are reported under ``unexpected_rows``.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from .bundle import (
    GRADES_FILE,
    REPORT_JSON_FILE,
    REPORT_MD_FILE,
    TRIAL_FILE,
    ExperimentRecord,
    GradeRecord,
    iter_trials,
    read_experiment,
    read_grades,
    trial_dir,
    write_json,
    write_text_atomic,
)
from .triage import LIMIT_STOP_REASONS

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


def _trial_exists_on_disk(out: Path, task_id: str, arm: str, rep: int) -> bool:
    return (trial_dir(out, task_id, arm, rep) / TRIAL_FILE).is_file()


def _load_fingerprints(out: Path, *, experiment_name: str | None = None) -> dict[tuple[str, str, int], str | None]:
    """Read ``assembly_fingerprint`` from each readable, directory-matching trial directory."""
    fingerprints: dict[tuple[str, str, int], str | None] = {}
    for trial_bundle in iter_trials(out):
        dir_task = trial_bundle.directory.parent.parent.name
        dir_arm = trial_bundle.directory.parent.name
        dir_rep = int(trial_bundle.directory.name)
        try:
            record = trial_bundle.record
        except (ValueError, OSError):
            continue
        if (record.task_id, record.arm, record.rep) != (dir_task, dir_arm, dir_rep):
            continue
        if experiment_name is not None and record.experiment != experiment_name:
            continue
        fingerprints[(record.task_id, record.arm, record.rep)] = record.assembly_fingerprint
    return fingerprints


def _partition_grades(
    grades: list[GradeRecord],
    experiment: ExperimentRecord | None,
) -> tuple[list[GradeRecord], list[dict[str, Any]]]:
    """When a plan is present, split rows into participating vs ``unexpected_rows``."""
    if experiment is None:
        return list(grades), []

    planned_tasks = set(experiment.tasks)
    participating: list[GradeRecord] = []
    unexpected: list[dict[str, Any]] = []
    for grade in grades:
        reasons: list[str] = []
        if grade.experiment != experiment.name:
            reasons.append(f"experiment={grade.experiment!r} (expected {experiment.name!r})")
        if grade.task_id not in planned_tasks:
            reasons.append(f"unplanned_task:{grade.task_id}")
        if grade.arm not in PLANNED_ARMS:
            reasons.append(f"unplanned_arm:{grade.arm}")
        if grade.rep < 1 or grade.rep > experiment.trials:
            reasons.append(f"rep={grade.rep} (planned 1..{experiment.trials})")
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
    return participating, unexpected


def _format_reason_label(reason: str) -> str:
    return _REASON_LABELS.get(reason, reason)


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
    out: Path,
    grades: list[GradeRecord],
    fingerprints: dict[tuple[str, str, int], str | None],
    *,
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
        pairs_with_trials = sum(1 for task_id, rep in pair_keys if (task_id, rep) in observed_grade_pairs or _trial_exists_on_disk(out, task_id, "control", rep) or _trial_exists_on_disk(out, task_id, "treatment", rep))
    else:
        pair_keys = set(observed_grade_pairs)
        pairs_with_trials = len(observed_grade_pairs)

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
                status = "not_graded" if _trial_exists_on_disk(out, task_id, arm, rep) else "not_run"
                return status, "missing"
            if len(rows) > 1:
                return "duplicate_grade", "duplicate"
            row = rows[0]
            if not _is_included(row):
                return row.triage, row.triage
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
                        "control_rows": len(ctrl_rows),
                        "treatment_rows": len(trt_rows),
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

        ctrl_fp = fingerprints.get((task_id, "control", rep))
        trt_fp = fingerprints.get((task_id, "treatment", rep))
        if isinstance(ctrl_fp, str) and ctrl_fp and ctrl_fp == trt_fp:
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

    complete_usage_pairs = [(ctrl, trt) for ctrl, trt in included_pairs if ctrl.metrics.usage_complete and trt.metrics.usage_complete]
    cost_excluded_pairs = len(included_pairs) - len(complete_usage_pairs)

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
        "cost_pairs": len(complete_usage_pairs),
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
    return paired, included_pairs, complete_usage_pairs, pairs_by_task, excluded_by_task


def _summarize_arm(
    all_grades: list[GradeRecord],
    paired_trials: list[GradeRecord],
    cost_trials: list[GradeRecord],
    *,
    cost_excluded_pairs: int,
) -> dict[str, Any]:
    """Build unpaired triage inventory plus paired-only outcomes and complete-usage cost."""
    triage_counts = {name: 0 for name in TRIAGE_CLASSES}
    for grade in all_grades:
        if grade.triage in triage_counts:
            triage_counts[grade.triage] += 1

    n_paired = len(paired_trials)
    n_passed = sum(1 for grade in paired_trials if grade.passed is True)
    n_budget = sum(1 for grade in paired_trials if grade.triage == "budget")
    n_budget_stopped = sum(1 for grade in paired_trials if _is_budget_stopped(grade))
    n_over_token_budget = n_budget - n_budget_stopped
    n_unclassified_model_errors = sum(1 for grade in paired_trials if "model_error_unclassified" in grade.flags)
    pass_rate = (n_passed / n_paired) if n_paired > 0 else None

    n_cost = len(cost_trials)
    n_cost_passed = sum(1 for grade in cost_trials if grade.passed is True)
    total_tokens = sum(grade.metrics.total_tokens for grade in cost_trials)
    input_tokens = sum(grade.metrics.input_tokens for grade in cost_trials)
    output_tokens = sum(grade.metrics.output_tokens for grade in cost_trials)
    lead_input_tokens = sum(grade.metrics.lead_input_tokens for grade in cost_trials)
    subagent_tokens = sum(grade.metrics.subagent_tokens for grade in cost_trials)
    cache_read_tokens = sum(grade.metrics.cache_read_tokens for grade in cost_trials)

    mean_total_tokens = (total_tokens / n_cost) if n_cost > 0 else None
    mean_input_tokens = (input_tokens / n_cost) if n_cost > 0 else None
    mean_output_tokens = (output_tokens / n_cost) if n_cost > 0 else None
    mean_subagent_tokens = (subagent_tokens / n_cost) if n_cost > 0 else None
    mean_cache_read_tokens = (cache_read_tokens / n_cost) if n_cost > 0 else None
    tokens_per_solved = (total_tokens / n_cost_passed) if n_cost_passed > 0 else None
    cache_hit_ratio = (cache_read_tokens / lead_input_tokens) if lead_input_tokens > 0 else None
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
            "cache_hit_ratio": _round_opt(cache_hit_ratio, 6),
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
    caveats = ["Fewer than 3 repetitions per task or a paired pass-rate difference under 3 percentage points is not evidence of a difference; no statistical significance tests are computed."]
    declared_trials = experiment.get("trials")
    low_rep_tasks = [task_id for task_id, info in tasks.items() if info["pairs"] < MIN_REPS_FOR_EVIDENCE]
    if (isinstance(declared_trials, int) and declared_trials < MIN_REPS_FOR_EVIDENCE) or low_rep_tasks:
        detail = f" ({', '.join(low_rep_tasks)})" if low_rep_tasks else ""
        caveats.append(f"Fewer than {MIN_REPS_FOR_EVIDENCE} included repetitions on at least one task{detail}; treat differences as exploratory only.")

    delta_pp = paired.get("pass_rate_delta_pp")
    if delta_pp is not None and abs(delta_pp) < MIN_DELTA_PP_FOR_EVIDENCE:
        caveats.append(f"Paired pass-rate difference ({delta_pp:+.2f} pp) is under {MIN_DELTA_PP_FOR_EVIDENCE:.0f} percentage points and is not evidence of a difference.")

    if unexpected_rows:
        caveats.append(f"{len(unexpected_rows)} unexpected grade row(s) did not match experiment.json and were excluded from the inventory and paired comparison.")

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
        caveats.append(f"{len(not_graded_pairs)} pair(s) have a trial.json on disk that is not graded.")
    if other_excluded:
        caveats.append(f"{len(other_excluded)} pair(s) were excluded because at least one arm was not run, blocked, or eval_error.")

    excluded_by_arm = paired.get("excluded_trials_by_arm") or {}
    ctrl_lost = excluded_by_arm.get("control", {}).get("total", 0)
    trt_lost = excluded_by_arm.get("treatment", {}).get("total", 0)
    if ctrl_lost != trt_lost:
        caveats.append(f"Uneven trial exclusion across arms (control: {ctrl_lost}, treatment: {trt_lost}); uneven exclusion selects the sample.")

    cost_excluded = paired.get("cost_excluded_pairs", 0)
    if cost_excluded > 0:
        caveats.append(f"{cost_excluded} included pair(s) were omitted from all cost columns because at least one arm had incomplete usage.")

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
        caveats.append(f"Included pairs contain trial(s) with unclassified model errors ({summary}); look at gateway.log before trusting the difference.")

    if grader_changed_tasks:
        caveats.append(f"Task(s) were graded with checks that differ from the planned grader digest: {', '.join(grader_changed_tasks)}.")

    if not has_experiment_file:
        caveats.append("experiment.json was absent; experiment metadata was inferred from grades.jsonl, and the planned pairs and task files could not be checked.")

    return caveats


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _fmt_float(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _fmt_delta(value: float | None) -> str:
    return "n/a" if value is None else f"{value:+.2f} pp"


def render_markdown(report: dict[str, Any]) -> str:
    """Render ``report`` into readable Markdown tables."""
    exp = report["experiment"]
    arms = report["arms"]
    paired = report["paired"]
    tasks = report["tasks"]
    caveats = report["caveats"]

    lines: list[str] = []
    name = exp.get("name") or "(unnamed)"
    lever = exp.get("declared_lever") or "(not specified)"
    lines.append(f"# Agent Task Eval Report: {name}")
    lines.append("")
    lines.append(f"- **Declared lever**: `{lever}`")
    lines.append(f"- **Planned repetitions**: {exp.get('trials', 'n/a')}")
    lines.append(f"- **Tasks**: {len(tasks)}")
    lines.append("")

    lines.append("## Trial Inventory (All Trials, Unpaired)")
    lines.append("")
    lines.append("| Arm | Total Trials | Behavior | Budget | Blocked | Eval Error |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for arm, data in arms.items():
        tri = data["triage"]
        lines.append(f"| {arm} | {data['trials']} | {tri['behavior']} | {tri['budget']} | {tri['blocked']} | {tri['eval_error']} |")
    lines.append("")

    lines.append("## Paired Comparison")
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

    lines.append("## Arm Outcomes & Cost (Included Pairs Only)")
    lines.append("")
    cost_pairs = paired.get("cost_pairs", paired["pairs"])
    cost_excluded = paired.get("cost_excluded_pairs", 0)
    lines.append(
        "Token totals include the lead agent, subagents, and middleware; cache hit ratio is computed over lead-agent input tokens. "
        f"Cost columns cover {cost_pairs} of {paired['pairs']} included pair(s) with complete usage ({cost_excluded} pair(s) left out)."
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

    lines.append("## Per-Task Breakdown (Included Pairs Only)")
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

    lines.append("## Caveats")
    lines.append("")
    for caveat in caveats:
        lines.append(f"- {caveat}")
    lines.append("")
    return "\n".join(lines)


def build_report(out: Path) -> dict[str, Any]:
    """Read ``grades.jsonl``, write ``report.json`` and ``report.md``, and return the report dict."""
    # An unreadable experiment.json stops the command and writes nothing.
    experiment_record = read_experiment(out)
    grades_path = out / GRADES_FILE
    if not grades_path.is_file():
        raise ValueError(f"grades file not found: {grades_path}")

    all_grades = read_grades(out)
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

    grades, unexpected_rows = _partition_grades(all_grades, experiment_record)
    arms_order = _ordered_arm_names(grades, has_plan=has_experiment_file)
    fingerprints = _load_fingerprints(out, experiment_name=experiment_record.name if experiment_record is not None else None)

    paired, included_pairs, complete_usage_pairs, pairs_by_task, excluded_by_task = _build_paired(
        out,
        grades,
        fingerprints,
        planned_pair_keys=planned_pair_keys,
    )
    paired_by_arm: dict[str, list[GradeRecord]] = {
        "control": [ctrl for ctrl, _ in included_pairs],
        "treatment": [trt for _, trt in included_pairs],
    }
    cost_by_arm: dict[str, list[GradeRecord]] = {
        "control": [ctrl for ctrl, _ in complete_usage_pairs],
        "treatment": [trt for _, trt in complete_usage_pairs],
    }
    arms = {
        arm: _summarize_arm(
            [grade for grade in grades if grade.arm == arm],
            paired_by_arm.get(arm, []),
            cost_by_arm.get(arm, []),
            cost_excluded_pairs=paired["cost_excluded_pairs"],
        )
        for arm in arms_order
    }
    tasks = _build_tasks(grades, arms_order, pairs_by_task, excluded_by_task, planned_task_ids=planned_task_ids)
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

    report = {
        "experiment": experiment_info,
        "arms": arms,
        "paired": paired,
        "tasks": tasks,
        "unexpected_rows": unexpected_rows,
        "caveats": caveats,
    }
    write_json(out / REPORT_JSON_FILE, report)
    write_text_atomic(out / REPORT_MD_FILE, render_markdown(report))
    return report
