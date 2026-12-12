"""Deterministic checks, task grader validation, and offline grading pipeline.

Checks grade the final state (collected user data and recorded delivery/run
events), never the trajectory. A check that crashes or returns an invalid shape
records ``CheckResult.error`` and marks the trial ``eval_error`` rather than
blaming the agent.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import synthetic
from .bundle import (
    EXPERIMENT_FILE,
    GRADES_FILE,
    VIRTUAL_USER_DATA,
    CheckResult,
    GradeRecord,
    ProbeContext,
    TrialBundle,
    iter_trials,
    read_json,
    user_data_path,
    write_jsonl,
)
from .metrics import extract_metrics
from .spec import TASKS_DIR, CheckSpec, TaskSpec, load_task, task_grader_digest, task_input_digest
from .triage import check_blocked, triage_trial

_ALLOWED_PARAMS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    # kind -> (required_keys, allowed_keys)
    "delivered": (frozenset({"path"}), frozenset({"path"})),
    "file_exists": (frozenset({"path"}), frozenset({"path"})),
    "json_file": (frozenset({"path"}), frozenset({"path"})),
    "event": (frozenset({"type"}), frozenset({"type", "min_count"})),
    "python": (frozenset({"fn"}), frozenset({"fn", "params"})),
}

_PROBE_RESULT_KEYS = frozenset({"passed", "fields", "detail"})
_EXPECT_KEYS = frozenset({"fails", "delivered", "events"})


def _is_safe_relative_user_path(raw: str) -> bool:
    rel = user_data_path(raw)
    if not rel or rel.startswith("/"):
        return False
    parts = Path(rel).parts
    return bool(parts) and ".." not in parts


def _resolve_user_file(user_data: Path, raw_path: str) -> tuple[str, Path | None]:
    rel = user_data_path(raw_path)
    if not _is_safe_relative_user_path(raw_path):
        return rel, None
    base = user_data.resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        return rel, None
    return rel, target


def _parse_probe_fn(fn: Any) -> tuple[str | None, str | None]:
    if not isinstance(fn, str) or not fn.startswith("probe:"):
        return None, f"python check 'fn' must be 'probe:<function>', got {fn!r}"
    func_name = fn.split(":", 1)[1]
    if not func_name or not func_name.isidentifier():
        return None, f"python check 'fn' has invalid function name: {fn!r}"
    return func_name, None


def validate_check_spec(check: CheckSpec, *, task: TaskSpec | None = None) -> list[str]:
    """Validate parameter names, types, and probe target for one ``CheckSpec``."""
    problems: list[str] = []
    if check.kind not in _ALLOWED_PARAMS:
        return [f"check {check.id!r}: unsupported kind {check.kind!r}"]

    required, allowed = _ALLOWED_PARAMS[check.kind]
    params = check.params
    missing = sorted(required - set(params))
    unknown = sorted(set(params) - allowed)
    if missing:
        problems.append(f"check {check.id!r}: missing required parameter(s): {', '.join(missing)}")
    if unknown:
        problems.append(f"check {check.id!r}: unknown parameter(s): {', '.join(unknown)}")
    if problems:
        return problems

    if check.kind in {"delivered", "file_exists", "json_file"}:
        raw_path = params["path"]
        if not isinstance(raw_path, str) or not raw_path.strip():
            problems.append(f"check {check.id!r}: 'path' must be a non-empty string")
        elif not _is_safe_relative_user_path(raw_path):
            problems.append(f"check {check.id!r}: 'path' must stay inside user data: {raw_path!r}")

    elif check.kind == "event":
        event_type = params["type"]
        if not isinstance(event_type, str) or not event_type.strip():
            problems.append(f"check {check.id!r}: 'type' must be a non-empty string")
        if "min_count" in params:
            min_count = params["min_count"]
            if isinstance(min_count, bool) or not isinstance(min_count, int) or min_count < 1:
                problems.append(f"check {check.id!r}: 'min_count' must be an integer >= 1")

    elif check.kind == "python":
        func_name, err = _parse_probe_fn(params["fn"])
        if err is not None:
            problems.append(f"check {check.id!r}: {err}")
        if "params" in params and not isinstance(params["params"], dict):
            problems.append(f"check {check.id!r}: 'params' must be a mapping")
        if not problems and task is not None and task.root is not None and func_name is not None:
            _, load_err = _load_probe_function(task.probe_path, func_name)
            if load_err is not None:
                problems.append(f"check {check.id!r}: {load_err}")

    return problems


def _load_probe_function(probe_path: Path, func_name: str) -> tuple[Callable[[ProbeContext], Any] | None, str | None]:
    if not probe_path.is_file():
        return None, f"probe file not found: {probe_path}"
    digest = hashlib.sha256(str(probe_path.resolve()).encode("utf-8")).hexdigest()[:12]
    module_name = f"_deerflow_agent_task_probe_{digest}"
    spec = importlib.util.spec_from_file_location(module_name, probe_path)
    if spec is None or spec.loader is None:
        return None, f"could not load probe module from {probe_path}"
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        return None, f"failed to import {probe_path.name}: {type(exc).__name__}: {exc}"
    func = getattr(module, func_name, None)
    if not callable(func):
        return None, f"probe function {func_name!r} not found or not callable in {probe_path.name}"
    return func, None


def _collected_delivery_field(events: Sequence[Mapping[str, Any]], key: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for event in events:
        if not isinstance(event, Mapping) or event.get("event_type") != "run.delivery":
            continue
        content = event.get("content")
        if not isinstance(content, Mapping):
            continue
        raw_paths = content.get(key)
        if not isinstance(raw_paths, list):
            continue
        for item in raw_paths:
            if not isinstance(item, str) or not item.strip():
                continue
            normalized = user_data_path(item)
            if normalized and normalized not in seen:
                seen.add(normalized)
                found.append(normalized)
    return found


def _run_delivered(check: CheckSpec, events: Sequence[Mapping[str, Any]]) -> CheckResult:
    expected = user_data_path(check.params["path"])
    delivered = _collected_delivery_field(events, "paths")
    produced = _collected_delivery_field(events, "produced_paths")
    passed = expected in delivered
    detail = "delivered" if passed else f"{expected} not listed in run.delivery"
    return CheckResult(
        id=check.id,
        kind=check.kind,
        passed=passed,
        fields={"expected_path": expected, "delivered_paths": delivered, "produced_paths": produced},
        detail=detail,
    )


def _run_file_exists(check: CheckSpec, user_data: Path) -> CheckResult:
    rel, target = _resolve_user_file(user_data, check.params["path"])
    if target is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"invalid user-data path: {check.params['path']!r}")
    exists = target.is_file()
    size = target.stat().st_size if exists else None
    detail = "exists" if exists else f"missing file: {rel}"
    return CheckResult(
        id=check.id,
        kind=check.kind,
        passed=exists,
        fields={"path": rel, "exists": exists, "bytes": size},
        detail=detail,
    )


def _run_json_file(check: CheckSpec, user_data: Path) -> CheckResult:
    rel, target = _resolve_user_file(user_data, check.params["path"])
    if target is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"invalid user-data path: {check.params['path']!r}")
    if not target.is_file():
        return CheckResult(
            id=check.id,
            kind=check.kind,
            passed=False,
            fields={"path": rel, "exists": False, "valid_json": False, "root_type": None},
            detail=f"missing file: {rel}",
        )
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return CheckResult(
            id=check.id,
            kind=check.kind,
            passed=False,
            fields={"path": rel, "exists": True, "valid_json": False, "root_type": None},
            detail=f"invalid JSON: {exc}",
        )
    return CheckResult(
        id=check.id,
        kind=check.kind,
        passed=True,
        fields={"path": rel, "exists": True, "valid_json": True, "root_type": type(parsed).__name__},
        detail="valid JSON",
    )


def _run_event(check: CheckSpec, events: Sequence[Mapping[str, Any]]) -> CheckResult:
    event_type = check.params["type"]
    min_count = check.params.get("min_count", 1)
    count = sum(1 for event in events if isinstance(event, Mapping) and event.get("event_type") == event_type)
    passed = count >= min_count
    detail = f"found {count} (min {min_count})"
    return CheckResult(
        id=check.id,
        kind=check.kind,
        passed=passed,
        fields={"event_type": event_type, "count": count, "min_count": min_count},
        detail=detail,
    )


def _run_python(
    check: CheckSpec,
    *,
    task: TaskSpec,
    user_data: Path,
    events: Sequence[dict[str, Any]],
    runs: Sequence[dict[str, Any]],
) -> CheckResult:
    func_name, err = _parse_probe_fn(check.params["fn"])
    if err is not None or func_name is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=err or "invalid probe function")
    if task.root is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error="task has no root directory")

    func, load_err = _load_probe_function(task.probe_path, func_name)
    if load_err is not None or func is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=load_err or "probe load failed")

    ctx = ProbeContext(
        user_data=user_data,
        hidden=task.hidden_dir,
        events=list(events),
        runs=list(runs),
        params=dict(check.params.get("params") or {}),
    )
    try:
        raw = func(ctx)
    except Exception as exc:
        return CheckResult(
            id=check.id,
            kind=check.kind,
            passed=False,
            error=f"probe {func_name} raised {type(exc).__name__}: {exc}",
        )

    shape_err = _validate_probe_return(raw)
    if shape_err is not None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=shape_err)

    return CheckResult(
        id=check.id,
        kind=check.kind,
        passed=raw["passed"],
        fields=dict(raw["fields"]),
        detail=raw["detail"],
    )


def _validate_probe_return(raw: Any) -> str | None:
    if not isinstance(raw, Mapping):
        return f"probe must return a mapping, got {type(raw).__name__}"
    keys = set(raw.keys())
    missing = sorted(_PROBE_RESULT_KEYS - keys)
    extra = sorted(keys - _PROBE_RESULT_KEYS)
    if missing:
        return f"probe return missing key(s): {', '.join(missing)}"
    if extra:
        return f"probe return has unknown key(s): {', '.join(extra)}"
    if not isinstance(raw["passed"], bool):
        return f"probe 'passed' must be bool, got {type(raw['passed']).__name__}"
    if not isinstance(raw["fields"], Mapping):
        return f"probe 'fields' must be a mapping, got {type(raw['fields']).__name__}"
    if not isinstance(raw["detail"], str):
        return f"probe 'detail' must be str, got {type(raw['detail']).__name__}"
    return None


def run_check(
    check: CheckSpec,
    *,
    task: TaskSpec,
    user_data: Path,
    events: Sequence[dict[str, Any]],
    runs: Sequence[dict[str, Any]],
) -> CheckResult:
    """Run one check defensively; invalid specs or crashes become ``CheckResult.error``."""
    spec_errors = validate_check_spec(check)
    if spec_errors:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error="; ".join(spec_errors))

    try:
        if check.kind == "delivered":
            return _run_delivered(check, events)
        if check.kind == "file_exists":
            return _run_file_exists(check, user_data)
        if check.kind == "json_file":
            return _run_json_file(check, user_data)
        if check.kind == "event":
            return _run_event(check, events)
        if check.kind == "python":
            return _run_python(check, task=task, user_data=user_data, events=events, runs=runs)
    except Exception as exc:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"check crashed: {type(exc).__name__}: {exc}")

    return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"unsupported check kind: {check.kind!r}")


def _output_paths_under(tree: Path) -> list[str]:
    outputs_dir = tree / "outputs"
    if not outputs_dir.is_dir():
        return []
    return sorted(path.relative_to(tree).as_posix() for path in outputs_dir.rglob("*") if path.is_file())


def _events_for_tree(
    task: TaskSpec,
    tree: Path,
    *,
    delivered: list[str] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if events is not None:
        ev = events
    else:
        output_paths = _output_paths_under(tree)
        if delivered is None:
            ev = synthetic.delivery_events(task.turns[0], output_paths)
        else:
            log = synthetic.EventLog()
            log.start(task.turns[0])
            for path in output_paths:
                (call_id,) = log.ai(tool_calls=[{"name": "write_file", "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"}}])
                log.tool_result(call_id, "write_file", stamped=False)
            if delivered:
                (call_id,) = log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": [f"{VIRTUAL_USER_DATA}/{p}" for p in delivered]}}])
                log.tool_result(call_id, None, "Successfully presented files", stamped=False)
            log.ai("Done.")
            log.finish(delivered=delivered, produced=output_paths)
            ev = log.events
    runs = [synthetic.run_record(ev)] if ev else []
    return ev, runs


def validate_task(task: TaskSpec) -> list[str]:
    """Validate a task's checks against its ``reference/`` and ``negative/`` trees."""
    problems: list[str] = []
    if task.root is None:
        return ["task was not loaded from a directory"]

    for check in task.checks:
        problems.extend(validate_check_spec(check, task=task))
    if problems:
        return problems

    check_ids = {check.id for check in task.checks}

    # 1. Reference tree must pass every check.
    if not task.reference_dir.is_dir():
        problems.append("missing reference/ directory")
    else:
        ref_events, ref_runs = _events_for_tree(task, task.reference_dir)
        for check in task.checks:
            result = run_check(check, task=task, user_data=task.reference_dir, events=ref_events, runs=ref_runs)
            if result.error is not None:
                problems.append(f"reference: check {result.id!r} errored: {result.error}")
            elif not result.passed:
                problems.append(f"reference: check {result.id!r} failed ({result.detail})")

    # 2. Negative trees must fail exactly the checks listed in expect.json,
    #    and every check id of the task must be exercised by at least one negative case.
    covered_checks: set[str] = set()
    if not task.negative_dir.is_dir():
        problems.append("missing negative/ directory")
    else:
        case_dirs = sorted(path for path in task.negative_dir.iterdir() if path.is_dir())
        if not case_dirs:
            problems.append("negative/ has no test cases")
        for case_dir in case_dirs:
            expect_path = case_dir / "expect.json"
            if not expect_path.is_file():
                problems.append(f"negative/{case_dir.name}: missing expect.json")
                continue
            try:
                expect = read_json(expect_path)
            except Exception as exc:
                problems.append(f"negative/{case_dir.name}: invalid expect.json: {exc}")
                continue
            if not isinstance(expect, dict):
                problems.append(f"negative/{case_dir.name}: expect.json must be a JSON object")
                continue
            extra_keys = sorted(set(expect) - _EXPECT_KEYS)
            if extra_keys:
                problems.append(f"negative/{case_dir.name}: unknown expect.json key(s): {', '.join(extra_keys)}")
                continue
            fails = expect.get("fails")
            if not isinstance(fails, list) or not fails or not all(isinstance(item, str) for item in fails):
                problems.append(f"negative/{case_dir.name}: expect.json 'fails' must be a non-empty list of check ids")
                continue
            unknown_ids = sorted(set(fails) - check_ids)
            if unknown_ids:
                problems.append(f"negative/{case_dir.name}: unknown check id(s) in expect.json: {', '.join(unknown_ids)}")
                continue

            delivered_override = expect.get("delivered")
            if delivered_override is not None and (not isinstance(delivered_override, list) or not all(isinstance(p, str) for p in delivered_override)):
                problems.append(f"negative/{case_dir.name}: expect.json 'delivered' must be a list of paths")
                continue
            events_override = expect.get("events")
            if events_override is not None and (not isinstance(events_override, list) or not all(isinstance(e, dict) for e in events_override)):
                problems.append(f"negative/{case_dir.name}: expect.json 'events' must be a list of event objects")
                continue

            expected_failed = set(fails)
            covered_checks.update(expected_failed)

            case_events, case_runs = _events_for_tree(task, case_dir, delivered=delivered_override, events=events_override)
            results = [run_check(check, task=task, user_data=case_dir, events=case_events, runs=case_runs) for check in task.checks]
            errored = [result for result in results if result.error is not None]
            if errored:
                for result in errored:
                    problems.append(f"negative/{case_dir.name}: check {result.id!r} errored: {result.error}")
                continue

            actual_failed = {result.id for result in results if not result.passed}
            if actual_failed != expected_failed:
                missed = sorted(expected_failed - actual_failed)
                unexpected = sorted(actual_failed - expected_failed)
                parts: list[str] = []
                if missed:
                    parts.append(f"expected to fail but passed: {', '.join(missed)}")
                if unexpected:
                    parts.append(f"expected to pass but failed: {', '.join(unexpected)}")
                problems.append(f"negative/{case_dir.name}: {'; '.join(parts)}")

        uncovered = sorted(check_ids - covered_checks)
        if uncovered:
            problems.append(f"negative/: check id(s) not covered by any negative case: {', '.join(uncovered)}")

    return problems


def _merge_flags(flags: Sequence[str], extra_flags: Sequence[str]) -> list[str]:
    merged = list(flags)
    for flag in extra_flags:
        if flag and flag not in merged:
            merged.append(flag)
    return merged


def grade_trial(
    bundle: TrialBundle,
    task: TaskSpec | None,
    *,
    grader_digest: str | None = None,
    extra_flags: Sequence[str] = (),
) -> GradeRecord:
    """Grade one trial bundle using ``task`` (or record ``eval_error`` if missing)."""
    record = bundle.record
    events = bundle.events
    runs = bundle.runs
    state = bundle.state
    metrics = extract_metrics(bundle)
    resolved_grader_digest = grader_digest if grader_digest is not None else (task_grader_digest(task) if task is not None and task.root is not None else None)

    # Triage blocked trials before scoring checks.
    blocked = check_blocked(record, runs, events, metrics, state=state)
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

    results = [run_check(check, task=task, user_data=bundle.user_data, events=events, runs=runs) for check in task.checks]
    decision = triage_trial(record, runs, events, metrics, results, state=state)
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


def _recorded_task_digests(out: Path) -> dict[str, tuple[str | None, str | None]]:
    exp_path = out / EXPERIMENT_FILE
    if not exp_path.is_file():
        return {}
    raw = read_json(exp_path)
    if not isinstance(raw, Mapping):
        return {}
    tasks = raw.get("tasks")
    if not isinstance(tasks, Mapping):
        return {}
    digests: dict[str, tuple[str | None, str | None]] = {}
    for k, v in tasks.items():
        if not isinstance(k, str) or not isinstance(v, Mapping):
            continue
        input_digest = v.get("input") if isinstance(v.get("input"), str) else None
        grader_digest = v.get("grader") if isinstance(v.get("grader"), str) else None
        digests[k] = (input_digest, grader_digest)
    return digests


def grade_output(out: Path, *, tasks_dir: Path = TASKS_DIR) -> list[GradeRecord]:
    """Grade every trial under ``out`` and write ``grades.jsonl``."""
    recorded_digests = _recorded_task_digests(out)
    task_cache: dict[str, TaskSpec | None] = {}
    grader_digest_cache: dict[str, str | None] = {}
    load_errors: dict[str, str] = {}
    input_changed_tasks: set[str] = set()
    grader_changed_tasks: set[str] = set()
    grades: list[GradeRecord] = []

    for bundle in iter_trials(out):
        record = bundle.record
        task_id = record.task_id
        if task_id not in task_cache:
            task_dir = tasks_dir / task_id
            if (task_dir / "task.yaml").is_file():
                try:
                    loaded = load_task(task_dir)
                except Exception as exc:
                    task_cache[task_id] = None
                    grader_digest_cache[task_id] = None
                    load_errors[task_id] = f"failed to load task {task_id}: {type(exc).__name__}: {exc}"
                else:
                    task_cache[task_id] = loaded
                    current_grader = task_grader_digest(loaded)
                    grader_digest_cache[task_id] = current_grader
                    expected_input, expected_grader = recorded_digests.get(task_id, (None, None))
                    if expected_input is not None and task_input_digest(loaded) != expected_input:
                        input_changed_tasks.add(task_id)
                    elif expected_grader is not None and current_grader != expected_grader:
                        grader_changed_tasks.add(task_id)
            else:
                task_cache[task_id] = None
                grader_digest_cache[task_id] = None

        if task_id in load_errors:
            grades.append(
                GradeRecord(
                    experiment=record.experiment,
                    task_id=record.task_id,
                    arm=record.arm,
                    rep=record.rep,
                    triage="eval_error",
                    triage_reason=load_errors[task_id],
                    passed=None,
                    checks=[],
                    metrics=extract_metrics(bundle),
                    flags=["task_load_error"],
                    grader_digest=None,
                )
            )
        elif task_id in input_changed_tasks:
            grades.append(
                GradeRecord(
                    experiment=record.experiment,
                    task_id=record.task_id,
                    arm=record.arm,
                    rep=record.rep,
                    triage="eval_error",
                    triage_reason="task changed since the run",
                    passed=None,
                    checks=[],
                    metrics=extract_metrics(bundle),
                    flags=["task_changed"],
                    grader_digest=grader_digest_cache[task_id],
                )
            )
        else:
            extra_flags = ("grader_changed",) if task_id in grader_changed_tasks else ()
            grades.append(
                grade_trial(
                    bundle,
                    task_cache[task_id],
                    grader_digest=grader_digest_cache[task_id],
                    extra_flags=extra_flags,
                )
            )

    write_jsonl(out / GRADES_FILE, grades)
    return grades
