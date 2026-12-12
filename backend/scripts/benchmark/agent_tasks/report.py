"""Build paired comparison reports (``report.json`` and ``report.md``) from ``grades.jsonl``.

Every number compared between arms (pass rate, mean cost per trial, tokens per
solved task, cache hit ratio, lead turns, wall time, and per-task pass counts
and labels) is computed over the trials of **included pairs only**, so both
arms are always measured on the exact same ``(task, rep)`` set. Per-arm triage
counts are reported separately as an unpaired inventory of all trials with no
rates.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from .bundle import (
    EXPERIMENT_FILE,
    GRADES_FILE,
    REPORT_JSON_FILE,
    REPORT_MD_FILE,
    GradeRecord,
    iter_trials,
    read_grades,
    read_json,
    write_json,
)

TRIAGE_CLASSES: tuple[str, ...] = ("behavior", "budget", "blocked", "eval_error")
INCLUDED_TRIAGES: frozenset[str] = frozenset({"behavior", "budget"})
MIN_REPS_FOR_EVIDENCE = 3
MIN_DELTA_PP_FOR_EVIDENCE = 3.0


def _ordered_arm_names(grades: list[GradeRecord]) -> list[str]:
    seen = {grade.arm for grade in grades}
    ordered = [arm for arm in ("control", "treatment") if arm in seen]
    ordered.extend(sorted(seen - set(ordered)))
    return ordered


def _is_included(grade: GradeRecord) -> bool:
    return grade.triage in INCLUDED_TRIAGES and grade.passed is not None


def _round_opt(value: float | None, digits: int = 6) -> float | None:
    return round(value, digits) if value is not None else None


def _load_fingerprints(out: Path) -> dict[tuple[str, str, int], str | None]:
    """Read ``assembly_fingerprint`` from each trial directory when present."""
    fingerprints: dict[tuple[str, str, int], str | None] = {}
    for trial_bundle in iter_trials(out):
        record = trial_bundle.record
        fingerprints[(record.task_id, record.arm, record.rep)] = record.assembly_fingerprint
    return fingerprints


def _planned_tasks_and_pairs(
    experiment: dict[str, Any],
    has_experiment_file: bool,
) -> tuple[list[str], set[tuple[str, int]] | None, dict[str, str]]:
    """Return ``(planned_task_ids, planned_pair_keys, planned_grader_digests)``."""
    if not has_experiment_file:
        return [], None, {}
    raw_tasks = experiment.get("tasks")
    planned_task_ids: list[str] = []
    planned_graders: dict[str, str] = {}
    if isinstance(raw_tasks, dict):
        for task_id, entry in sorted(raw_tasks.items()):
            if not isinstance(task_id, str):
                continue
            planned_task_ids.append(task_id)
            if isinstance(entry, dict) and isinstance(entry.get("grader"), str):
                planned_graders[task_id] = entry["grader"]
    elif isinstance(raw_tasks, list):
        planned_task_ids = sorted(task_id for task_id in raw_tasks if isinstance(task_id, str))

    raw_trials = experiment.get("trials")
    planned_trials = raw_trials if isinstance(raw_trials, int) and not isinstance(raw_trials, bool) and raw_trials > 0 else 0
    if planned_task_ids and planned_trials > 0:
        planned_pair_keys: set[tuple[str, int]] | None = {(task_id, rep) for task_id in planned_task_ids for rep in range(1, planned_trials + 1)}
    else:
        planned_pair_keys = set() if planned_task_ids else None
    return planned_task_ids, planned_pair_keys, planned_graders


def _build_paired(
    grades: list[GradeRecord],
    fingerprints: dict[tuple[str, str, int], str | None],
    *,
    planned_pair_keys: set[tuple[str, int]] | None = None,
) -> tuple[
    dict[str, Any],
    list[tuple[GradeRecord, GradeRecord]],
    dict[str, list[tuple[GradeRecord, GradeRecord]]],
    dict[str, int],
]:
    by_key: dict[tuple[str, str, int], GradeRecord] = {}
    observed_pair_keys: set[tuple[str, int]] = set()
    for grade in grades:
        by_key[(grade.task_id, grade.arm, grade.rep)] = grade
        observed_pair_keys.add((grade.task_id, grade.rep))
    pair_keys = observed_pair_keys | (planned_pair_keys or set())

    included_pairs: list[tuple[GradeRecord, GradeRecord]] = []
    pairs_by_task: dict[str, list[tuple[GradeRecord, GradeRecord]]] = defaultdict(list)
    excluded_by_task: dict[str, int] = defaultdict(int)
    excluded_pairs: list[dict[str, Any]] = []
    identical_assembly_pairs: list[dict[str, Any]] = []

    both_passed = 0
    both_failed = 0
    control_only: list[dict[str, Any]] = []
    treatment_only: list[dict[str, Any]] = []

    for task_id, rep in sorted(pair_keys):
        ctrl = by_key.get((task_id, "control", rep))
        trt = by_key.get((task_id, "treatment", rep))
        if ctrl is None or trt is None or not _is_included(ctrl) or not _is_included(trt):
            reasons: list[str] = []
            if ctrl is None:
                reasons.append("control=missing")
            elif not _is_included(ctrl):
                reasons.append(f"control={ctrl.triage}")
            if trt is None:
                reasons.append("treatment=missing")
            elif not _is_included(trt):
                reasons.append(f"treatment={trt.triage}")
            excluded_pairs.append(
                {
                    "task_id": task_id,
                    "rep": rep,
                    "control_triage": ctrl.triage if ctrl is not None else "missing",
                    "treatment_triage": trt.triage if trt is not None else "missing",
                    "reason": ", ".join(reasons),
                }
            )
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

    n_pairs = len(included_pairs)
    ctrl_passes = sum(1 for ctrl, _ in included_pairs if ctrl.passed)
    trt_passes = sum(1 for _, trt in included_pairs if trt.passed)
    ctrl_rate = (ctrl_passes / n_pairs) if n_pairs > 0 else None
    trt_rate = (trt_passes / n_pairs) if n_pairs > 0 else None
    delta_pp = ((trt_rate - ctrl_rate) * 100.0) if (ctrl_rate is not None and trt_rate is not None) else None

    paired = {
        "planned_pairs": len(planned_pair_keys) if planned_pair_keys is not None else None,
        "pairs_with_trials": len(observed_pair_keys),
        "pairs": n_pairs,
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
        "identical_assembly_pairs": identical_assembly_pairs,
    }
    return paired, included_pairs, pairs_by_task, excluded_by_task


def _summarize_arm(all_grades: list[GradeRecord], paired_trials: list[GradeRecord]) -> dict[str, Any]:
    """Build unpaired triage inventory plus paired-only pass rate and mean cost."""
    triage_counts = {name: 0 for name in TRIAGE_CLASSES}
    for grade in all_grades:
        if grade.triage in triage_counts:
            triage_counts[grade.triage] += 1

    n_paired = len(paired_trials)
    n_passed = sum(1 for grade in paired_trials if grade.passed is True)
    n_budget = sum(1 for grade in paired_trials if grade.triage == "budget")
    pass_rate = (n_passed / n_paired) if n_paired > 0 else None

    total_tokens = sum(grade.metrics.total_tokens for grade in paired_trials)
    input_tokens = sum(grade.metrics.input_tokens for grade in paired_trials)
    output_tokens = sum(grade.metrics.output_tokens for grade in paired_trials)
    lead_input_tokens = sum(grade.metrics.lead_input_tokens for grade in paired_trials)
    subagent_tokens = sum(grade.metrics.subagent_tokens for grade in paired_trials)
    cache_read_tokens = sum(grade.metrics.cache_read_tokens for grade in paired_trials)

    mean_total_tokens = (total_tokens / n_paired) if n_paired > 0 else None
    mean_input_tokens = (input_tokens / n_paired) if n_paired > 0 else None
    mean_output_tokens = (output_tokens / n_paired) if n_paired > 0 else None
    mean_subagent_tokens = (subagent_tokens / n_paired) if n_paired > 0 else None
    mean_cache_read_tokens = (cache_read_tokens / n_paired) if n_paired > 0 else None
    tokens_per_solved = (total_tokens / n_passed) if n_passed > 0 else None
    cache_hit_ratio = (cache_read_tokens / lead_input_tokens) if lead_input_tokens > 0 else None
    mean_lead_turns = (sum(grade.metrics.lead_turns for grade in paired_trials) / n_paired) if n_paired > 0 else None
    mean_wall_seconds = (sum(grade.metrics.wall_seconds for grade in paired_trials) / n_paired) if n_paired > 0 else None

    return {
        # Unpaired inventory over all trials of this arm (counts only, no rates).
        "trials": len(all_grades),
        "triage": triage_counts,
        # Compared metrics computed strictly over included pairs.
        "included_pairs": n_paired,
        "budget_trials": n_budget,
        "passed": n_passed,
        "pass_rate": _round_opt(pass_rate, 6),
        "cost": {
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
    task_ids = sorted({grade.task_id for grade in grades} | set(planned_task_ids or ()))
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


def _load_experiment_info(out: Path, grades: list[GradeRecord]) -> tuple[dict[str, Any], bool]:
    exp_path = out / EXPERIMENT_FILE
    if exp_path.is_file():
        raw = read_json(exp_path)
        if isinstance(raw, dict):
            return raw, True
    reps = max((grade.rep for grade in grades), default=0)
    experiment_name = grades[0].experiment if grades else None
    return {
        "name": experiment_name,
        "declared_lever": None,
        "trials": reps,
        "tasks": sorted({grade.task_id for grade in grades}),
    }, False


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
    grader_changed_tasks: list[str] | None = None,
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

    excluded = paired.get("excluded_pairs") or []
    identical = paired.get("identical_assembly_pairs") or []
    unrun_planned = [pair for pair in excluded if pair.get("control_triage") == "missing" and pair.get("treatment_triage") == "missing"]
    other_excluded = [pair for pair in excluded if pair.get("reason") != "identical_assembly" and pair not in unrun_planned]
    if identical:
        caveats.append(f"{len(identical)} pair(s) were excluded because both arms assembled the same agent (identical_assembly).")
    if unrun_planned:
        caveats.append(f"{len(unrun_planned)} planned pair(s) have no trial on either arm.")
    if other_excluded:
        caveats.append(f"{len(other_excluded)} pair(s) were excluded because at least one arm was missing, blocked, or eval_error.")

    budget_counts = {arm: data["budget_trials"] for arm, data in arms.items() if data["budget_trials"] > 0}
    if budget_counts:
        summary = ", ".join(f"{arm}: {count}" for arm, count in budget_counts.items())
        caveats.append(f"Included pairs contain budget-stopped trial(s) whose cost was cut short ({summary}).")

    if grader_changed_tasks:
        caveats.append(f"Task(s) were graded with checks that differ from the planned grader digest: {', '.join(grader_changed_tasks)}.")

    if not has_experiment_file:
        caveats.append("experiment.json was absent; experiment metadata was inferred from grades.jsonl.")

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
            lines.append(f"| {pair['task_id']} | {pair['rep']} | {pair['control_triage']} | {pair['treatment_triage']} | {pair['reason']} |")
        lines.append("")

    lines.append("## Arm Outcomes & Cost (Included Pairs Only)")
    lines.append("")
    lines.append("Token totals include the lead agent, subagents, and middleware; cache hit ratio is computed over lead-agent input tokens.")
    lines.append("")
    lines.append("| Arm | Included Pairs | Budget Trials | Passed | Pass Rate | Mean Tokens / Trial | Mean Subagent Tokens | Tokens / Solved | Cache Hit Ratio | Mean Lead Turns | Mean Wall (s) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for arm, data in arms.items():
        cost = data["cost"]
        lines.append(
            f"| {arm} | {data['included_pairs']} | {data['budget_trials']} | {data['passed']} | {_fmt_pct(data['pass_rate'])} "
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
    grades_path = out / GRADES_FILE
    if not grades_path.is_file():
        raise ValueError(f"grades file not found: {grades_path}")

    grades = read_grades(out)
    experiment, has_experiment_file = _load_experiment_info(out, grades)
    planned_task_ids, planned_pair_keys, planned_graders = _planned_tasks_and_pairs(experiment, has_experiment_file)
    arms_order = _ordered_arm_names(grades)
    fingerprints = _load_fingerprints(out)

    paired, included_pairs, pairs_by_task, excluded_by_task = _build_paired(
        grades,
        fingerprints,
        planned_pair_keys=planned_pair_keys,
    )
    paired_by_arm: dict[str, list[GradeRecord]] = {
        "control": [ctrl for ctrl, _ in included_pairs],
        "treatment": [trt for _, trt in included_pairs],
    }
    arms = {arm: _summarize_arm([grade for grade in grades if grade.arm == arm], paired_by_arm.get(arm, [])) for arm in arms_order}
    tasks = _build_tasks(grades, arms_order, pairs_by_task, excluded_by_task, planned_task_ids=planned_task_ids)
    grader_changed = _grader_changed_tasks(grades, planned_graders)
    caveats = _build_caveats(experiment, has_experiment_file, arms, paired, tasks, grader_changed_tasks=grader_changed)

    report = {
        "experiment": experiment,
        "arms": arms,
        "paired": paired,
        "tasks": tasks,
        "caveats": caveats,
    }
    write_json(out / REPORT_JSON_FILE, report)
    (out / REPORT_MD_FILE).write_text(render_markdown(report), encoding="utf-8", newline="\n")
    return report
