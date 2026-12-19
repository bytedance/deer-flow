"""Offline grading of untrusted experiment output.

Verify each trial's seal, identity and plan before loading any task code.
Grade files only when they match the manifest written during collection.
Unreadable evidence affects only the trial that produced it.
"""

from __future__ import annotations

import math
import types
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .bundle import (
    ENVIRONMENT_FILE,
    EVENTS_FILE,
    GRADES_FILE,
    RUNS_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    CheckResult,
    ExperimentRecord,
    GradeRecord,
    TrialBundle,
    TrialMetrics,
    TrialRecord,
    discover_trials,
    load_staged_task,
    read_experiment,
    read_json,
    read_jsonl,
    seal_digest,
    user_data_manifest,
    verify_seal,
    write_jsonl,
)
from .checks import compile_probe_module, run_check
from .environment import checked_resources
from .evidence import NATIVE_EVIDENCE, EvidencePlan, EvidenceReader, TrialIdentity, open_evidence
from .grade_summary import PLANNED_ARMS, GradeSummary, summarize_grades
from .metrics import extract_metrics_from_data, valid_cache_read
from .progress import ProgressCallback, emit
from .spec import TASKS_DIR, TaskSpec, is_task_id, load_task, stage_task, task_grader_digest, task_input_digest
from .triage import check_blocked, triage_trial


def _merge_flags(flags: Sequence[str], extra_flags: Sequence[str]) -> list[str]:
    merged = list(flags)
    for flag in extra_flags:
        if flag and flag not in merged:
            merged.append(flag)
    return merged


def _directory_key(directory: Path) -> tuple[str, str, int]:
    """Derive ``(task_id, arm, rep)`` from a ``trials/<task>/<arm>/<rep>`` path."""
    dir_task = directory.parent.parent.name
    dir_arm = directory.parent.name
    try:
        dir_rep = int(directory.name)
    except ValueError:
        dir_rep = 1
    return dir_task, dir_arm, max(dir_rep, 1)


def _harness_error_grade(
    record: TrialRecord,
    *,
    grader_digest: str | None = None,
    extra_flags: Sequence[str] = (),
) -> GradeRecord:
    flags = ["harness_error"]
    if record.error is not None:
        flags.append(f"phase:{record.error.phase}")
        reason = f"harness_error ({record.error.phase}): {record.error.type}: {record.error.message}"
    else:
        reason = "harness_error"
    return GradeRecord(
        experiment=record.experiment,
        task_id=record.task_id,
        arm=record.arm,
        rep=record.rep,
        triage="blocked",
        triage_reason=reason,
        passed=None,
        checks=[],
        metrics=TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False),
        flags=_merge_flags(flags, extra_flags),
        grader_digest=grader_digest,
    )


def _read_bundle_evidence(
    bundle: TrialBundle,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Read runs, events, state, and manifest defensively.

    Returns ``(runs, events, state, manifest, error_message)``. Any parse error
    or invalid top-level type returns a descriptive ``error_message`` so the
    caller can block only this trial.
    """
    runs: list[dict[str, Any]] = []
    runs_path = bundle.directory / RUNS_FILE
    if runs_path.is_file():
        try:
            raw_runs = read_json(runs_path)
        except Exception as exc:
            return [], [], None, None, f"unreadable {RUNS_FILE}: {type(exc).__name__}: {exc}"
        if not isinstance(raw_runs, list) or not all(isinstance(item, dict) for item in raw_runs):
            return [], [], None, None, f"unreadable {RUNS_FILE}: expected a JSON list of objects"
        for run in raw_runs:
            for key in ("run_id", "thread_id", "status", "stop_reason"):
                if run.get(key) is not None and not isinstance(run[key], str):
                    return [], [], None, None, f"unreadable {RUNS_FILE}: invalid {key}"
        runs = raw_runs

    events: list[dict[str, Any]] = []
    events_path = bundle.directory / EVENTS_FILE
    if events_path.is_file():
        try:
            raw_events = read_jsonl(events_path)
        except Exception as exc:
            return [], [], None, None, f"unreadable {EVENTS_FILE}: {type(exc).__name__}: {exc}"
        if not all(isinstance(item, dict) for item in raw_events):
            return [], [], None, None, f"unreadable {EVENTS_FILE}: every line must be a JSON object"
        for event in raw_events:
            for key in ("event_type", "run_id", "thread_id"):
                if key in event and not isinstance(event[key], str):
                    return [], [], None, None, f"unreadable {EVENTS_FILE}: invalid {key}"
            content = event.get("content")
            if event.get("event_type") == "run.terminal" and isinstance(content, dict) and "status" in content and not isinstance(content["status"], str):
                return [], [], None, None, f"unreadable {EVENTS_FILE}: invalid terminal status"
            if event.get("event_type") == "run.delivery" and isinstance(content, dict):
                for key in ("paths", "produced_paths"):
                    paths = content.get(key, [])
                    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                        return [], [], None, None, f"unreadable {EVENTS_FILE}: invalid delivery {key}"
        events = raw_events

    state: dict[str, Any] | None = None
    state_path = bundle.directory / STATE_FILE
    if state_path.is_file():
        try:
            raw_state = read_json(state_path)
        except Exception as exc:
            return [], [], None, None, f"unreadable {STATE_FILE}: {type(exc).__name__}: {exc}"
        if not isinstance(raw_state, dict):
            return [], [], None, None, f"unreadable {STATE_FILE}: expected a JSON object"
        state = raw_state

    manifest: dict[str, Any] | None = None
    manifest_path = bundle.directory / USER_DATA_MANIFEST_FILE
    if manifest_path.is_file():
        try:
            raw_manifest = read_json(manifest_path)
        except Exception as exc:
            return [], [], None, None, f"unreadable {USER_DATA_MANIFEST_FILE}: {type(exc).__name__}: {exc}"
        if not isinstance(raw_manifest, dict):
            return [], [], None, None, f"unreadable {USER_DATA_MANIFEST_FILE}: expected a JSON object"
        manifest = raw_manifest

    return runs, events, state, manifest, None


def _verify_user_data_manifest(user_data: Path, manifest: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Compare ``user-data/`` against ``manifest`` in paths, sizes, and SHA-256 hashes.

    Returns ``(flag, reason)`` when invalid or mismatched, else ``(None, None)``.
    """
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        return "evidence_unreadable", f"unreadable {USER_DATA_MANIFEST_FILE}: 'files' must be a list"

    expected: dict[str, tuple[int, str]] = {}
    for entry in raw_files:
        if not isinstance(entry, Mapping):
            return "evidence_unreadable", f"unreadable {USER_DATA_MANIFEST_FILE}: file entry must be an object"
        rel = entry.get("path")
        size = entry.get("bytes")
        sha = entry.get("sha256")
        if not isinstance(rel, str) or not rel or isinstance(size, bool) or not isinstance(size, int) or size < 0 or not isinstance(sha, str) or not sha:
            return "evidence_unreadable", f"unreadable {USER_DATA_MANIFEST_FILE}: malformed file entry {entry!r}"
        if rel in expected:
            return "evidence_unreadable", f"unreadable {USER_DATA_MANIFEST_FILE}: duplicate path {rel!r}"
        expected[rel] = (size, sha)

    try:
        actual_files = user_data_manifest(user_data)["files"]
    except OSError as exc:
        return "evidence_unreadable", f"could not read user-data files: {exc}"

    actual: dict[str, tuple[int, str]] = {entry["path"]: (entry["bytes"], entry["sha256"]) for entry in actual_files}

    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(path for path in set(expected) & set(actual) if expected[path] != actual[path])
    if missing or extra or changed:
        parts: list[str] = []
        if missing:
            parts.append(f"missing: {', '.join(missing)}")
        if extra:
            parts.append(f"extra: {', '.join(extra)}")
        if changed:
            parts.append(f"modified: {', '.join(changed)}")
        return "manifest_mismatch", f"user-data does not match {USER_DATA_MANIFEST_FILE} ({'; '.join(parts)})"

    return None, None


def _error_grade(
    bundle: TrialBundle,
    reason: str,
    *flags: str,
    experiment: str = "",
    record: TrialRecord | None = None,
) -> GradeRecord:
    """Use the path for identity even if trial.json is lost or names another trial."""
    task, arm, rep = _directory_key(bundle.directory)
    return GradeRecord(
        experiment=experiment or (record.experiment if record else ""),
        task_id=task,
        arm=arm,
        rep=rep,
        triage="eval_error",
        passed=None,
        triage_reason=reason,
        flags=list(flags),
        metrics=TrialMetrics(wall_seconds=record.wall_seconds if record and math.isfinite(record.wall_seconds) else 0),
    )


def _record_flags(record: TrialRecord) -> list[str]:
    return ["nonzero_exit"] if record.exit_code not in (None, 0) else []


def _redacted(record: TrialRecord) -> bool:
    return any(Path(name).is_relative_to(USER_DATA_DIR) or Path(name).is_relative_to("snapshots") or name == "turns.json" for name in record.redacted_files)


def grade_trial(
    bundle: TrialBundle,
    task: TaskSpec | None,
    *,
    grader_digest: str | None = None,
    extra_flags: Sequence[str] = (),
    probe_module: types.ModuleType | None = None,
    _record: TrialRecord | None = None,
    _evidence: EvidencePlan | None = None,
) -> GradeRecord:
    """Grade one trial bundle using ``task`` (or record ``eval_error``/``blocked``)."""
    try:
        record = _record or bundle.record
    except (OSError, ValueError, RecursionError) as exc:
        return _error_grade(bundle, f"unreadable {TRIAL_FILE}: {exc}", "incomplete_evidence", "evidence_unreadable", *extra_flags)
    extra_flags = _merge_flags(extra_flags, _record_flags(record))
    if not is_task_id(record.task_id):
        return _error_grade(bundle, f"trial.json task_id {record.task_id!r} is not a valid task id", "evidence_mismatch", *extra_flags, record=record)
    if _redacted(record):
        return _error_grade(bundle, "Redaction changed files under user-data/ or turn evidence after collection", "redacted_user_data", *extra_flags, record=record)
    try:
        return _score_trial(bundle, record, task, grader_digest, extra_flags, probe_module, _evidence)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        return _error_grade(bundle, f"unreadable evidence: {type(exc).__name__}: {exc}", "incomplete_evidence", "evidence_unreadable", *extra_flags, record=record)


def _evidence_gaps(requires: Sequence[str], reader: EvidenceReader, state: dict[str, Any] | None) -> list[tuple[str, str]]:
    """``(flag, text)`` for each required evidence that is not complete, with its reason.

    Missing and unselected evidence keep the ``unobserved`` flag, and partial
    evidence is told apart as ``partial_evidence``, so a reader can see that
    records exist and their completeness was not confirmed. The reason follows
    the text in brackets. This also holds for evidence written before reasons
    existed: its trial was an evaluation error before and still is.
    """
    gaps = []
    for evidence in requires:
        if evidence == "conversation_state.v1" and state is None:
            gaps.append(("unobserved", f"unobserved: {evidence}"))
        if evidence in NATIVE_EVIDENCE:
            continue
        view = reader.get(evidence)
        if view.complete:
            continue
        flag, label = ("partial_evidence", "partial") if view.state == "partial" else ("unobserved", "unobserved")
        gaps.append((flag, f"{label}: {evidence}" + (f" ({view.reason})" if view.reason else "")))
    return gaps


def _score_trial(
    bundle: TrialBundle,
    record: TrialRecord,
    task: TaskSpec | None,
    grader_digest: str | None,
    extra_flags: Sequence[str],
    probe_module: types.ModuleType | None,
    evidence_plan: EvidencePlan | None = None,
) -> GradeRecord:
    # A harness_error trial is blocked before any other evidence of it is read.
    if record.status == "harness_error":
        return _harness_error_grade(record, grader_digest=None, extra_flags=extra_flags)

    resolved_grader_digest = grader_digest if grader_digest is not None else (task_grader_digest(task) if task is not None and task.root is not None else None)

    runs, events, state, manifest, read_err = _read_bundle_evidence(bundle)
    if read_err is not None:
        return GradeRecord(
            experiment=record.experiment,
            task_id=record.task_id,
            arm=record.arm,
            rep=record.rep,
            triage="eval_error",
            triage_reason=read_err,
            passed=None,
            checks=[],
            metrics=TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False),
            flags=_merge_flags(["incomplete_evidence", "evidence_unreadable"], extra_flags),
            grader_digest=resolved_grader_digest,
        )

    metrics = extract_metrics_from_data(events, runs, record)

    if metrics.cache_read_tokens is not None and not valid_cache_read(metrics):
        extra_flags = _merge_flags(extra_flags, ["invalid_cache_read"])

    # A manifest that is there must describe the files that are there.
    if manifest is not None:
        manifest_flag, manifest_reason = _verify_user_data_manifest(bundle.user_data, manifest)
        if manifest_flag is not None and manifest_reason is not None:
            return GradeRecord(
                experiment=record.experiment,
                task_id=record.task_id,
                arm=record.arm,
                rep=record.rep,
                triage="eval_error" if manifest_flag == "evidence_unreadable" else "blocked",
                triage_reason=manifest_reason,
                passed=None,
                checks=[],
                metrics=metrics,
                flags=_merge_flags(["incomplete_evidence", manifest_flag], extra_flags),
                grader_digest=resolved_grader_digest,
            )

    # Triage blocked (or ScriptFault eval_error) trials before scoring checks.
    log = bundle.gateway_log.read_text(encoding="utf-8", errors="replace") if record.status == "timeout" and bundle.gateway_log.is_file() else ""
    blocked = check_blocked(record, runs, events, metrics, state=state, gateway_log=log)
    if blocked is not None:
        return GradeRecord(
            experiment=record.experiment,
            task_id=record.task_id,
            arm=record.arm,
            rep=record.rep,
            triage=blocked.triage,
            triage_reason=blocked.reason,
            passed=None,
            checks=[],
            metrics=metrics,
            flags=_merge_flags(blocked.flags, extra_flags),
            grader_digest=resolved_grader_digest,
        )

    # A trial that gets this far is scored on the files it left. Collection
    # always writes their manifest, so without one nothing says that these are
    # the files that were collected.
    if manifest is None:
        return GradeRecord(
            experiment=record.experiment,
            task_id=record.task_id,
            arm=record.arm,
            rep=record.rep,
            triage="blocked",
            triage_reason=f"{USER_DATA_MANIFEST_FILE} is missing, so the collected files cannot be verified",
            passed=None,
            checks=[],
            metrics=metrics,
            flags=_merge_flags(["incomplete_evidence", "missing_manifest"], extra_flags),
            grader_digest=resolved_grader_digest,
        )

    if task is None:
        return GradeRecord(
            experiment=record.experiment,
            task_id=record.task_id,
            arm=record.arm,
            rep=record.rep,
            triage="eval_error",
            triage_reason=f"unknown task: {record.task_id}",
            passed=None,
            checks=[],
            metrics=metrics,
            flags=_merge_flags(["unknown_task"], extra_flags),
            grader_digest=None,
        )

    compiled_probe = probe_module
    if compiled_probe is None and task.root is not None and any(c.kind == "python" for c in task.checks) and task.probe_path.is_file():
        compiled_probe, _ = compile_probe_module(task.probe_path, task_root=task.root)

    results = []
    for check in task.checks:
        reader = None
        if check.requires:
            if evidence_plan is None or not record.execution_id:
                return _error_grade(bundle, "check needs a declared evidence plan", "unobserved", record=record)
            identity = TrialIdentity(execution_id=record.execution_id, task_id=record.task_id, arm=record.arm, rep=record.rep)
            run_ids = tuple(record.run_ids) if record.expects_run_evidence else None
            reader = open_evidence(bundle.directory, identity, evidence_plan, check.requires, run_ids=run_ids, thread_id=record.thread_id)
            gaps = _evidence_gaps(check.requires, reader, state)
            if gaps:
                # Evidence that is not complete leaves the check unscored: the trial
                # is an evaluation error, never a pass or a fail of the agent.
                results.append(CheckResult(id=check.id, kind=check.kind, passed=False, error="; ".join(text for _, text in gaps)))
                extra_flags = _merge_flags(extra_flags, sorted({flag for flag, _ in gaps}))
                continue
        result = run_check(check, task=task, user_data=bundle.user_data, events=events, runs=runs, probe_module=compiled_probe, evidence=reader, state=state if "conversation_state.v1" in check.requires else None)
        result.report_fields = check.report_fields
        if check.precondition and not result.passed and result.error is None:
            result.error = f"scenario not established: {result.detail}"[:512]
            extra_flags = _merge_flags(extra_flags, ["scenario_missed"])
        results.append(result)
    decision = triage_trial(record, runs, events, metrics, results, state=state, gateway_log=log)
    passed: bool | None = None if decision.triage in {"blocked", "eval_error"} else all(result.passed for result in results)
    return GradeRecord(
        experiment=record.experiment,
        task_id=record.task_id,
        arm=record.arm,
        rep=record.rep,
        triage=decision.triage,
        triage_reason=decision.reason,
        passed=passed,
        checks=results,
        metrics=metrics,
        flags=_merge_flags(decision.flags, extra_flags),
        grader_digest=resolved_grader_digest,
    )


def _check_trial_identity(
    record: TrialRecord,
    *,
    dir_task: str,
    dir_arm: str,
    dir_rep: int,
    experiment: ExperimentRecord | None,
) -> str | None:
    """Verify ``record`` matches its directory and (when present) ``experiment``."""
    reasons: list[str] = []
    if not is_task_id(record.task_id):
        reasons.append(f"task_id {record.task_id!r} is not a valid task id")
    if not is_task_id(dir_task):
        reasons.append(f"directory task {dir_task!r} is not a valid task id")
    if record.task_id != dir_task:
        reasons.append(f"task_id {record.task_id!r} != directory {dir_task!r}")
    if record.arm != dir_arm:
        reasons.append(f"arm {record.arm!r} != directory {dir_arm!r}")
    if record.rep != dir_rep:
        reasons.append(f"rep {record.rep} != directory {dir_rep}")
    if experiment is not None:
        if record.execution_id != experiment.execution_id:
            reasons.append("execution_id does not match the plan")
        if record.experiment != experiment.name:
            reasons.append(f"experiment {record.experiment!r} != plan {experiment.name!r}")
        if record.task_id not in experiment.tasks:
            reasons.append(f"task {record.task_id!r} is not in plan")
        if record.arm not in PLANNED_ARMS:
            reasons.append(f"arm {record.arm!r} is not in plan")
        if experiment.comparison:
            order = experiment.comparison.order
            if record.order >= len(order) or order[record.order] != (dir_task, dir_arm, dir_rep):
                reasons.append("trial position does not match the paired plan")
        if record.rep < 1 or record.rep > experiment.trials:
            reasons.append(f"rep {record.rep} is outside planned trials 1..{experiment.trials}")
    return "; ".join(reasons) if reasons else None


@dataclass
class _LoadedTask:
    spec: TaskSpec | None
    grader_digest: str | None
    probe_module: types.ModuleType | None = None
    load_error: str | None = None
    grader_changed: bool = False


def _task_source(out: Path, task_id: str, tasks_dir: Path | None, experiment: ExperimentRecord | None) -> TaskSpec | None:
    if experiment is not None and tasks_dir is None:
        return load_staged_task(out, task_id, experiment)
    root = tasks_dir or TASKS_DIR
    directory = root / task_id
    if not directory.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"task directory escapes tasks_dir: {task_id!r}")
    if experiment is None and not (directory / "task.yaml").is_file():
        return None
    return load_task(directory)


def _load_task_for_grading(
    task_id: str,
    *,
    out: Path,
    tasks_dir: Path | None,
    experiment: ExperimentRecord | None,
    private: Path,
) -> _LoadedTask:
    """Snapshot once per task. Check the private copy before executing any probe code."""
    try:
        source = _task_source(out, task_id, tasks_dir, experiment)
        if source is None:
            return _LoadedTask(None, None)
        if source.root is None:
            raise ValueError("task was not loaded from a directory")
        if source.probe_path.is_file() and not source.probe_path.resolve().is_relative_to(source.root.resolve()):
            raise ValueError(f"probe path escapes task directory: {task_id!r}")
        task = stage_task(source, private)
        digest = task_grader_digest(task)
        expected = experiment.tasks[task_id] if experiment else None
        changed = expected is not None and digest != expected.grader
        if expected and (task_input_digest(task) != expected.input or (tasks_dir is None and changed)):
            return _LoadedTask(None, digest, load_error="task changed since the run")
        module = None
        if task.probe_path.is_file():
            module, _ = compile_probe_module(task.probe_path, task_root=task.root)
        return _LoadedTask(task, digest, module, grader_changed=changed)
    except (OSError, ValueError, RuntimeError) as exc:
        return _LoadedTask(None, None, load_error=f"failed to load task {task_id}: {type(exc).__name__}: {exc}")


def _source_changed(out: Path, tasks_dir: Path | None, experiment: ExperimentRecord, loaded: _LoadedTask) -> bool:
    """Preserve the snapshot verdicts but exclude comparisons if their source changed during grading."""
    if loaded.spec is None:
        return False
    task_id = loaded.spec.id
    try:
        current = _task_source(out, task_id, tasks_dir, experiment)
        # load_staged_task already checked both planned digests. An explicit
        # replacement grader instead needs to match the snapshot we just used.
        if tasks_dir is None:
            return False
        return current is None or task_input_digest(current) != experiment.tasks[task_id].input or task_grader_digest(current) != loaded.grader_digest
    except (OSError, ValueError, RuntimeError):
        return True


def _verified_record(out: Path, bundle: TrialBundle, experiment: ExperimentRecord | None) -> TrialRecord | GradeRecord:
    """Return the record only after identity checks, or the grade explaining their failure."""
    name = experiment.name if experiment else ""
    task, arm, rep = _directory_key(bundle.directory)
    try:
        record = bundle.record
        if not math.isfinite(record.wall_seconds):
            raise ValueError("non-finite wall time")
    except (OSError, ValueError, RecursionError) as exc:
        return _error_grade(bundle, f"unreadable {TRIAL_FILE}: {type(exc).__name__}: {exc}", "incomplete_evidence", "evidence_unreadable", experiment=name)

    flags = _record_flags(record)
    mismatch = _check_trial_identity(record, dir_task=task, dir_arm=arm, dir_rep=rep, experiment=experiment)
    if mismatch:
        return _error_grade(bundle, f"evidence mismatch: {mismatch}", "evidence_mismatch", *flags, experiment=name, record=record)
    if experiment and record.status != "harness_error":
        problem = experiment.bindings.trial_problem(out, arm, task, bundle.directory, lambda: bundle.events)
        if problem:
            return _error_grade(bundle, *problem, *flags, record=record)
    if experiment and record.expects_run_evidence:
        planned = experiment.fingerprints.get(arm, {}).get(task)
        if planned is not None and record.assembly_fingerprint != planned:
            return _error_grade(bundle, "assembly fingerprint does not match the plan", "assembly_mismatch", *flags, record=record)

    return record


def _grade_verified(
    bundle: TrialBundle,
    record: TrialRecord,
    out: Path,
    experiment: ExperimentRecord | None,
    tasks_dir: Path | None,
    private: Path,
    cache: dict[str, _LoadedTask],
) -> GradeRecord:
    task = record.task_id
    # Neither a harness failure nor redacted output needs a probe.
    if record.status == "harness_error" or _redacted(record):
        return grade_trial(bundle, None, _record=record)
    if task not in cache:
        cache[task] = _load_task_for_grading(task, out=out, tasks_dir=tasks_dir, experiment=experiment, private=private)
    loaded = cache[task]
    if loaded.load_error:
        grade = _error_grade(bundle, loaded.load_error, "task_changed" if experiment else "task_load_error", *_record_flags(record), record=record)
        grade.grader_digest = loaded.grader_digest
        return grade
    return grade_trial(
        bundle, loaded.spec, grader_digest=loaded.grader_digest, extra_flags=("grader_changed",) if loaded.grader_changed else (), probe_module=loaded.probe_module, _record=record, _evidence=experiment.evidence_plan if experiment else None
    )


def grade_with_summary(
    out: Path,
    *,
    tasks_dir: Path | None = None,
    progress: ProgressCallback | None = None,
    write_empty: bool = False,
    destination: Path | None = None,
) -> tuple[list[GradeRecord], GradeSummary]:
    """Grade and summarize one snapshot. An empty listing leaves previous results intact by default."""
    emit(progress, "grade_reading")
    experiment = read_experiment(out)
    if experiment and experiment.batch and destination is None:
        raise ValueError("use grade RUN --archive ROOT for versioned evidence")
    name = experiment.name if experiment else ""
    trials, strays = discover_trials(out)
    total = len(trials)
    emit(progress, "grade_discovered", name=name, total=total)
    cache: dict[str, _LoadedTask] = {}
    grades: list[GradeRecord] = []
    unverified: dict[str, int] = {}
    claimed: dict[str, GradeRecord] = {}
    planned_found = 0
    with TemporaryDirectory(prefix="agent-task-graders-") as private:
        for current, bundle in enumerate(trials, 1):
            directory = bundle.directory
            task, arm, rep = _directory_key(directory)
            # A planned directory is present even when the seal or record is unreadable.
            if experiment and task in experiment.tasks and arm in PLANNED_ARMS and 1 <= rep <= experiment.trials:
                planned_found += 1
            emit(progress, "grade_trial", name=name, current=current, total=total, task_id=task, arm=arm, rep=rep)
            digest = None
            verified = False
            try:
                reason = verify_seal(out, directory, experiment)
                if experiment and not directory.is_symlink():
                    digest = seal_digest(directory)
                if reason:
                    grade = _error_grade(bundle, reason, "observations_broken" if "observations/" in reason else "seal_broken", experiment=name)
                else:
                    result = _verified_record(out, bundle, experiment)
                    if isinstance(result, GradeRecord):
                        grade = result
                    else:
                        resources = ()
                        if experiment and experiment.environment and result.status != "harness_error":
                            identity = {"experiment": name, "execution_id": experiment.execution_id, "task_id": task, "arm": arm, "rep": rep}
                            resources = checked_resources(experiment.environment, read_json(directory / ENVIRONMENT_FILE), identity)
                        verified = True
                        grade = _grade_verified(bundle, result, out, experiment, tasks_dir, Path(private), cache)
                        # A shared runtime invalidates both uses, even across different pairs.
                        for resource in resources:
                            prior = claimed.setdefault(resource, grade)
                            if prior is not grade:
                                for affected in (prior, grade):
                                    affected.triage = "eval_error"
                                    affected.triage_reason = "environment resource shared across trials"
                                    affected.passed = None
                                    if "environment_reused" not in affected.flags:
                                        affected.flags.append("environment_reused")
            except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
                grade = _error_grade(bundle, f"unreadable evidence: {type(exc).__name__}: {exc}", "evidence_unreadable", experiment=name)
            if experiment:
                grade.execution_id = experiment.execution_id
                grade.seal_sha256 = digest
                if not verified:
                    # An unreadable trial record prevents verification. An unreadable
                    # events file can fail later, after the same checks succeeded.
                    flag = "evidence_unreadable" if "evidence_unreadable" in grade.flags else grade.flags[0]
                    unverified[flag] = unverified.get(flag, 0) + 1
            grades.append(grade)
        if experiment and trials:
            emit(progress, "grade_rechecking", name=name, current=total, total=total)
            changed = {task_id for task_id, loaded in cache.items() if _source_changed(out, tasks_dir, experiment, loaded)}
            for grade in grades:
                if grade.task_id in changed and grade.triage in ("behavior", "budget"):
                    grade.flags.append("task_changed_during_grading")
    summary = summarize_grades(out, grades, experiment, tasks_dir, strays, unverified, planned_found)
    if grades or write_empty:
        emit(progress, "grade_saving", name=name, current=total, total=total)
        path = (destination or out) / GRADES_FILE
        if destination is not None and path.exists():
            raise ValueError("grade version exists")
        write_jsonl(path, grades)
        summary.grades_file = str(path)
    return grades, summary


def grade_experiment(out: Path, *, tasks_dir: Path | None = None, progress: ProgressCallback | None = None) -> list[GradeRecord]:
    """Verify evidence before reading it. A fixed grader is opt-in via --tasks."""
    grades, _ = grade_with_summary(out, tasks_dir=tasks_dir, progress=progress, write_empty=True)
    return grades


# Retain the original Python entry point for existing callers.
grade_output = grade_experiment
