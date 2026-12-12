"""Deterministic checks, task grader validation, and offline grading pipeline.

Checks grade the final state (collected user data and recorded delivery/run
events), never the trajectory. A check that crashes or returns an invalid or
unserializable shape records ``CheckResult.error`` and marks the trial
``eval_error`` rather than blaming the agent.

Every file in an output directory is treated as untrusted data: ``grade_output``
validates the plan with ``read_experiment``, checks each trial's identity
against its directory and plan before loading task code, isolates unreadable
evidence to the affected trial, and scores a trial's files only when they
match the ``user-data.manifest.json`` that collection wrote.
"""

from __future__ import annotations

import hashlib
import json
import math
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import synthetic
from .bundle import (
    EVENTS_FILE,
    GRADES_FILE,
    RUNS_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_MANIFEST_FILE,
    VIRTUAL_USER_DATA,
    CheckResult,
    ExperimentRecord,
    GradeRecord,
    ProbeContext,
    TrialBundle,
    TrialMetrics,
    TrialRecord,
    _dumps,
    iter_trials,
    read_experiment,
    read_json,
    read_jsonl,
    user_data_manifest,
    user_data_path,
    write_jsonl,
)
from .metrics import extract_metrics_from_data
from .spec import TASKS_DIR, CheckSpec, TaskSpec, is_task_id, load_task, task_grader_digest, task_input_digest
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
_PLANNED_ARMS = frozenset({"control", "treatment"})


class _StrictJSONError(ValueError):
    pass


def _reject_json_constant(constant: str) -> Any:
    raise _StrictJSONError(f"non-JSON constant {constant!r} is not allowed")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise _StrictJSONError(f"non-finite JSON number: {token[:40]!r}")
    return value


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _StrictJSONError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def parse_strict_json(text: str) -> Any:
    """Parse JSON strictly: reject duplicate keys, ``NaN``/``Infinity``, and non-finite floats."""
    return json.loads(
        text,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
        object_pairs_hook=_unique_object_pairs,
    )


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


def _compile_probe_module(
    probe_path: Path,
    *,
    task_root: Path | None = None,
    source_bytes: bytes | None = None,
) -> tuple[types.ModuleType | None, str | None]:
    """Compile and execute ``probe.py`` directly from its bytes with no bytecode cache."""
    if task_root is not None:
        resolved_root = task_root.resolve()
        resolved_probe = probe_path.resolve()
        if not resolved_probe.is_relative_to(resolved_root):
            return None, f"probe path escapes task directory: {probe_path}"
    if source_bytes is None:
        if not probe_path.is_file():
            return None, f"probe file not found: {probe_path}"
        try:
            source_bytes = probe_path.read_bytes()
        except OSError as exc:
            return None, f"failed to read {probe_path.name}: {exc}"
    digest = hashlib.sha256(source_bytes).hexdigest()[:12]
    module_name = f"_deerflow_agent_task_probe_{digest}"
    module = types.ModuleType(module_name)
    module.__file__ = str(probe_path)
    try:
        code = compile(source_bytes, str(probe_path), "exec")
        exec(code, module.__dict__)
    except Exception as exc:
        return None, f"failed to execute {probe_path.name}: {type(exc).__name__}: {exc}"
    return module, None


def _load_probe_function(
    probe_path: Path,
    func_name: str,
    *,
    task_root: Path | None = None,
    probe_module: types.ModuleType | None = None,
) -> tuple[Callable[[ProbeContext], Any] | None, str | None]:
    if probe_module is None:
        module, err = _compile_probe_module(probe_path, task_root=task_root)
        if err is not None or module is None:
            return None, err or f"could not load probe module from {probe_path}"
    else:
        module = probe_module
    func = getattr(module, func_name, None)
    if not callable(func):
        return None, f"probe function {func_name!r} not found or not callable in {probe_path.name}"
    return func, None


def validate_check_spec(
    check: CheckSpec,
    *,
    task: TaskSpec | None = None,
    probe_module: types.ModuleType | None = None,
) -> list[str]:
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
            _, load_err = _load_probe_function(task.probe_path, func_name, task_root=task.root, probe_module=probe_module)
            if load_err is not None:
                problems.append(f"check {check.id!r}: {load_err}")

    return problems


def _check_json_keys_and_values(value: Any, seen: set[int]) -> str | None:
    """Reject non-JSON types, non-string dict keys, non-finite floats, and cycles."""
    if value is None or isinstance(value, (bool, int, str)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return f"non-finite float {value!r} cannot be stored in grades.jsonl"
        return None
    obj_id = id(value)
    if obj_id in seen:
        return "circular reference in probe fields"
    if isinstance(value, list):
        seen.add(obj_id)
        try:
            for item in value:
                err = _check_json_keys_and_values(item, seen)
                if err is not None:
                    return err
        finally:
            seen.remove(obj_id)
        return None
    if isinstance(value, dict):
        seen.add(obj_id)
        try:
            for k, v in value.items():
                if not isinstance(k, str):
                    return f"probe fields dict key must be str, got {type(k).__name__}"
                err = _check_json_keys_and_values(v, seen)
                if err is not None:
                    return err
        finally:
            seen.remove(obj_id)
        return None
    return f"probe fields contain non-JSON value of type {type(value).__name__}"


def _validate_check_result_serializable(result: CheckResult) -> str | None:
    """Verify ``result`` survives strict JSON serialization and the grades-file writer."""
    key_err = _check_json_keys_and_values(result.fields, set())
    if key_err is not None:
        return key_err
    try:
        strict_text = json.dumps(result.model_dump(mode="python"), allow_nan=False)
        CheckResult.model_validate(json.loads(strict_text))
        dumped = _dumps(result)
        dumped.encode("utf-8")
        CheckResult.model_validate(json.loads(dumped))
    except Exception as exc:
        return f"probe result cannot be serialized to grades.jsonl: {type(exc).__name__}: {exc}"
    return None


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
        parsed = parse_strict_json(target.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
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
    probe_module: types.ModuleType | None = None,
) -> CheckResult:
    func_name, err = _parse_probe_fn(check.params["fn"])
    if err is not None or func_name is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=err or "invalid probe function")
    if task.root is None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error="task has no root directory")

    func, load_err = _load_probe_function(task.probe_path, func_name, task_root=task.root, probe_module=probe_module)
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

    try:
        result = CheckResult(
            id=check.id,
            kind=check.kind,
            passed=raw["passed"],
            fields=dict(raw["fields"]),
            detail=raw["detail"],
        )
    except Exception as exc:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"invalid probe CheckResult: {type(exc).__name__}: {exc}")

    ser_err = _validate_check_result_serializable(result)
    if ser_err is not None:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=ser_err)

    return result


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
    probe_module: types.ModuleType | None = None,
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
            return _run_python(check, task=task, user_data=user_data, events=events, runs=runs, probe_module=probe_module)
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


def _check_grade_roundtrip(task_id: str, results: list[CheckResult]) -> str | None:
    """Verify a ``GradeRecord`` holding ``results`` survives the grades.jsonl serialization."""
    probe_grade = GradeRecord(
        experiment="validate",
        task_id=task_id,
        arm="control",
        rep=1,
        triage="behavior",
        passed=all(r.passed for r in results),
        checks=results,
    )
    try:
        text = _dumps(probe_grade)
        text.encode("utf-8")
        GradeRecord.model_validate(json.loads(text))
    except Exception as exc:
        return f"grade serialization failed: {type(exc).__name__}: {exc}"
    return None


def validate_task(task: TaskSpec) -> list[str]:
    """Validate a task's checks against its ``reference/`` and ``negative/`` trees."""
    problems: list[str] = []
    if task.root is None:
        return ["task was not loaded from a directory"]

    # Compile probe.py bytes once directly (no import loader / bytecode cache).
    probe_module: types.ModuleType | None = None
    if any(check.kind == "python" for check in task.checks) and task.probe_path.is_file():
        probe_module, _ = _compile_probe_module(task.probe_path, task_root=task.root)

    for check in task.checks:
        problems.extend(validate_check_spec(check, task=task, probe_module=probe_module))
    if problems:
        return problems

    for stray in task.seed_strays():
        rel = stray.relative_to(task.root).as_posix()
        problems.append(f"seed stray not uploaded to the agent: {rel}")

    check_ids = {check.id for check in task.checks}

    # 1. Reference tree must pass every check.
    if not task.reference_dir.is_dir():
        problems.append("missing reference/ directory")
    else:
        ref_events, ref_runs = _events_for_tree(task, task.reference_dir)
        ref_results: list[CheckResult] = []
        for check in task.checks:
            result = run_check(check, task=task, user_data=task.reference_dir, events=ref_events, runs=ref_runs, probe_module=probe_module)
            ref_results.append(result)
            if result.error is not None:
                problems.append(f"reference: check {result.id!r} errored: {result.error}")
            elif not result.passed:
                problems.append(f"reference: check {result.id!r} failed ({result.detail})")
        if all(r.error is None for r in ref_results):
            ser_err = _check_grade_roundtrip(task.id, ref_results)
            if ser_err is not None:
                problems.append(f"reference: {ser_err}")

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
            results = [run_check(check, task=task, user_data=case_dir, events=case_events, runs=case_runs, probe_module=probe_module) for check in task.checks]
            errored = [result for result in results if result.error is not None]
            if errored:
                for result in errored:
                    problems.append(f"negative/{case_dir.name}: check {result.id!r} errored: {result.error}")
                continue

            ser_err = _check_grade_roundtrip(task.id, results)
            if ser_err is not None:
                problems.append(f"negative/{case_dir.name}: {ser_err}")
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


def _safe_metrics_for_error(bundle: TrialBundle, record: TrialRecord) -> TrialMetrics:
    """Best-effort metrics when a trial fails before checks; never raises on corrupt evidence."""
    runs, events, _state, _manifest, err = _read_bundle_evidence(bundle)
    if err is not None:
        return TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False)
    return extract_metrics_from_data(events, runs, record)


def grade_trial(
    bundle: TrialBundle,
    task: TaskSpec | None,
    *,
    grader_digest: str | None = None,
    extra_flags: Sequence[str] = (),
    probe_module: types.ModuleType | None = None,
    _record: TrialRecord | None = None,
) -> GradeRecord:
    """Grade one trial bundle using ``task`` (or record ``eval_error``/``blocked``)."""
    if _record is None:
        try:
            record = bundle.record
        except Exception as exc:
            dir_task, dir_arm, dir_rep = _directory_key(bundle.directory)
            return GradeRecord(
                experiment="",
                task_id=dir_task,
                arm=dir_arm,
                rep=dir_rep,
                triage="blocked",
                triage_reason=f"unreadable {TRIAL_FILE}: {type(exc).__name__}: {exc}",
                passed=None,
                checks=[],
                metrics=TrialMetrics(usage_complete=False),
                flags=_merge_flags(["incomplete_evidence", "evidence_unreadable"], extra_flags),
                grader_digest=None,
            )
    else:
        record = _record

    if not is_task_id(record.task_id):
        dir_task, dir_arm, dir_rep = _directory_key(bundle.directory)
        return GradeRecord(
            experiment=record.experiment,
            task_id=dir_task,
            arm=dir_arm,
            rep=dir_rep,
            triage="eval_error",
            triage_reason=f"trial.json task_id {record.task_id!r} is not a valid task id",
            passed=None,
            checks=[],
            metrics=TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False),
            flags=_merge_flags(["evidence_mismatch"], extra_flags),
            grader_digest=None,
        )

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
            triage="blocked",
            triage_reason=read_err,
            passed=None,
            checks=[],
            metrics=TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False),
            flags=_merge_flags(["incomplete_evidence", "evidence_unreadable"], extra_flags),
            grader_digest=resolved_grader_digest,
        )

    metrics = extract_metrics_from_data(events, runs, record)

    # A manifest that is there must describe the files that are there.
    if manifest is not None:
        manifest_flag, manifest_reason = _verify_user_data_manifest(bundle.user_data, manifest)
        if manifest_flag is not None and manifest_reason is not None:
            return GradeRecord(
                experiment=record.experiment,
                task_id=record.task_id,
                arm=record.arm,
                rep=record.rep,
                triage="blocked",
                triage_reason=manifest_reason,
                passed=None,
                checks=[],
                metrics=metrics,
                flags=_merge_flags(["incomplete_evidence", manifest_flag], extra_flags),
                grader_digest=resolved_grader_digest,
            )

    # Triage blocked (or ScriptFault eval_error) trials before scoring checks.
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
        compiled_probe, _ = _compile_probe_module(task.probe_path, task_root=task.root)

    results = [run_check(check, task=task, user_data=bundle.user_data, events=events, runs=runs, probe_module=compiled_probe) for check in task.checks]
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
        if record.experiment != experiment.name:
            reasons.append(f"experiment {record.experiment!r} != plan {experiment.name!r}")
        if record.task_id not in experiment.tasks:
            reasons.append(f"task {record.task_id!r} is not in plan")
        if record.arm not in _PLANNED_ARMS:
            reasons.append(f"arm {record.arm!r} is not in plan")
        if record.rep < 1 or record.rep > experiment.trials:
            reasons.append(f"rep {record.rep} is outside planned trials 1..{experiment.trials}")
    return "; ".join(reasons) if reasons else None


@dataclass
class _LoadedTask:
    spec: TaskSpec | None
    grader_digest: str | None
    probe_module: types.ModuleType | None = None
    load_error: str | None = None
    input_changed: bool = False
    grader_changed: bool = False


def _load_task_for_grading(
    task_id: str,
    *,
    tasks_dir: Path,
    experiment: ExperimentRecord | None,
) -> _LoadedTask:
    resolved_tasks_dir = tasks_dir.resolve()
    task_dir = tasks_dir / task_id
    if not task_dir.resolve().is_relative_to(resolved_tasks_dir):
        return _LoadedTask(spec=None, grader_digest=None, load_error=f"task directory escapes tasks_dir: {task_id!r}")
    if not (task_dir / "task.yaml").is_file():
        return _LoadedTask(spec=None, grader_digest=None)
    try:
        loaded = load_task(task_dir)
    except Exception as exc:
        return _LoadedTask(spec=None, grader_digest=None, load_error=f"failed to load task {task_id}: {type(exc).__name__}: {exc}")

    # Snapshot probe.py bytes right alongside hashing so the exact bytes hashed
    # are the bytes compiled (with no import loader and no .pyc cache).
    probe_module: types.ModuleType | None = None
    probe_bytes: bytes | None = None
    if loaded.probe_path.is_file():
        if not loaded.probe_path.resolve().is_relative_to(task_dir.resolve()):
            return _LoadedTask(spec=None, grader_digest=None, load_error=f"probe path escapes task directory: {task_id!r}")
        probe_bytes = loaded.probe_path.read_bytes()

    current_grader = task_grader_digest(loaded)
    if probe_bytes is not None:
        if loaded.probe_path.read_bytes() != probe_bytes:
            probe_bytes = loaded.probe_path.read_bytes()
            current_grader = task_grader_digest(loaded)
        probe_module, _ = _compile_probe_module(loaded.probe_path, task_root=loaded.root, source_bytes=probe_bytes)

    expected = experiment.tasks.get(task_id) if experiment is not None else None
    input_changed = False
    grader_changed = False
    if expected is not None:
        if task_input_digest(loaded) != expected.input:
            input_changed = True
        elif current_grader != expected.grader:
            grader_changed = True

    return _LoadedTask(
        spec=loaded,
        grader_digest=current_grader,
        probe_module=probe_module,
        input_changed=input_changed,
        grader_changed=grader_changed,
    )


def grade_output(out: Path, *, tasks_dir: Path = TASKS_DIR) -> list[GradeRecord]:
    """Grade every trial under ``out`` and write ``grades.jsonl``."""
    # An unreadable experiment.json stops the command and writes nothing.
    experiment = read_experiment(out)
    task_cache: dict[str, _LoadedTask] = {}
    grades: list[GradeRecord] = []

    for bundle in iter_trials(out):
        dir_task, dir_arm, dir_rep = _directory_key(bundle.directory)
        try:
            record = bundle.record
        except Exception as exc:
            grades.append(
                GradeRecord(
                    experiment=experiment.name if experiment is not None else "",
                    task_id=dir_task,
                    arm=dir_arm,
                    rep=dir_rep,
                    triage="blocked",
                    triage_reason=f"unreadable {TRIAL_FILE}: {type(exc).__name__}: {exc}",
                    passed=None,
                    checks=[],
                    metrics=TrialMetrics(usage_complete=False),
                    flags=["incomplete_evidence", "evidence_unreadable"],
                    grader_digest=None,
                )
            )
            continue

        mismatch = _check_trial_identity(record, dir_task=dir_task, dir_arm=dir_arm, dir_rep=dir_rep, experiment=experiment)
        if mismatch is not None:
            grades.append(
                GradeRecord(
                    experiment=experiment.name if experiment is not None else record.experiment,
                    task_id=dir_task,
                    arm=dir_arm,
                    rep=dir_rep,
                    triage="eval_error",
                    triage_reason=f"evidence mismatch: {mismatch}",
                    passed=None,
                    checks=[],
                    metrics=TrialMetrics(wall_seconds=float(record.wall_seconds), usage_complete=False),
                    flags=["evidence_mismatch"],
                    grader_digest=None,
                )
            )
            continue

        # Block harness_error before reading any other evidence or loading task code.
        if record.status == "harness_error":
            grades.append(_harness_error_grade(record))
            continue

        task_id = record.task_id
        loaded = task_cache.get(task_id)
        if loaded is None:
            loaded = _load_task_for_grading(task_id, tasks_dir=tasks_dir, experiment=experiment)
            task_cache[task_id] = loaded

        if loaded.load_error is not None:
            grades.append(
                GradeRecord(
                    experiment=record.experiment,
                    task_id=record.task_id,
                    arm=record.arm,
                    rep=record.rep,
                    triage="eval_error",
                    triage_reason=loaded.load_error,
                    passed=None,
                    checks=[],
                    metrics=_safe_metrics_for_error(bundle, record),
                    flags=["task_load_error"],
                    grader_digest=None,
                )
            )
        elif loaded.input_changed:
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
                    metrics=_safe_metrics_for_error(bundle, record),
                    flags=["task_changed"],
                    grader_digest=loaded.grader_digest,
                )
            )
        else:
            extra_flags = ("grader_changed",) if loaded.grader_changed else ()
            grades.append(
                grade_trial(
                    bundle,
                    loaded.spec,
                    grader_digest=loaded.grader_digest,
                    extra_flags=extra_flags,
                    probe_module=loaded.probe_module,
                    _record=record,
                )
            )

    write_jsonl(out / GRADES_FILE, grades)
    return grades
