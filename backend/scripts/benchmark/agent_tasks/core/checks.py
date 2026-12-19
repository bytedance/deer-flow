"""Deterministic checks and task grader validation.

Checks read the final user data and recorded delivery and run events.
A check that crashes or returns an invalid result records ``CheckResult.error``
so the grader can flag an evaluation error.
"""

from __future__ import annotations

import hashlib
import json
import math
import types
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from . import synthetic
from .bundle import (
    VIRTUAL_USER_DATA,
    CheckResult,
    GradeRecord,
    ProbeContext,
    _dumps,
    read_json,
    user_data_path,
)
from .evidence import NATIVE_EVIDENCE, EvidencePlan, EvidenceReader, EvidenceView, ObservationRecord, TrialIdentity, identity_kind
from .spec import CheckSpec, TaskSpec, seed_name_problems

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
            raise _StrictJSONError(f"duplicate JSON key: {key[:80]!r}")
        obj[key] = value
    return obj


# The small tabular tasks expect a few hundred bytes. Bound both parsing
# and diagnostics independently of the machine's recursion and CSV limits.
_MAX_OUTPUT_BYTES = 64 * 1024
_MAX_JSON_DEPTH = 64


def read_output(path: Path, *, encoding: str = "utf-8") -> str:
    with path.open("rb") as stream:
        data = stream.read(_MAX_OUTPUT_BYTES + 1)
    if len(data) > _MAX_OUTPUT_BYTES:
        raise ValueError(f"output exceeds size limit of {_MAX_OUTPUT_BYTES} bytes")
    return data.decode(encoding)


def parse_strict_json(text: str, *, parse_float: Callable[[str], Any] = _parse_finite_float) -> Any:
    """Reject duplicate keys, non-JSON constants and excessive nesting in a deliverable."""
    try:
        value = json.loads(text, parse_constant=_reject_json_constant, parse_float=parse_float, object_pairs_hook=_unique_object_pairs)
    except RecursionError as exc:
        raise ValueError(f"JSON exceeds depth limit of {_MAX_JSON_DEPTH}") from exc
    pending = [(value, 1)]
    while pending:
        node, depth = pending.pop()
        if isinstance(node, (dict, list)):
            if depth > _MAX_JSON_DEPTH:
                raise ValueError(f"JSON exceeds depth limit of {_MAX_JSON_DEPTH}")
            children = node.values() if isinstance(node, dict) else node
            pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    return value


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


def compile_probe_module(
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
        module, err = compile_probe_module(probe_path, task_root=task_root)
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
        parsed = parse_strict_json(read_output(target))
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
    evidence: EvidenceReader | None = None,
    state: dict[str, Any] | None = None,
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
        evidence=evidence,
        state=state,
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
    evidence: EvidenceReader | None = None,
    state: dict[str, Any] | None = None,
) -> CheckResult:
    """Run one check defensively; invalid specs or crashes become ``CheckResult.error``."""
    spec_errors = validate_check_spec(check)
    if spec_errors:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error="; ".join(spec_errors))

    try:
        if check.kind == "delivered":
            result = _run_delivered(check, events)
        elif check.kind == "file_exists":
            result = _run_file_exists(check, user_data)
        elif check.kind == "json_file":
            result = _run_json_file(check, user_data)
        elif check.kind == "event":
            result = _run_event(check, events)
        elif check.kind == "python":
            result = _run_python(check, task=task, user_data=user_data, events=events, runs=runs, probe_module=probe_module, evidence=evidence, state=state)
        else:
            return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"unsupported check kind: {check.kind!r}")

        # Decide on the full answer, then bound what follows it into grades.jsonl.
        if len(json.dumps(result.fields, ensure_ascii=True)) > 4096:
            result.fields = {"truncated": True}
        result.detail = result.detail[:512]
        if result.error:
            result.error = result.error[:512]
        return result
    except Exception as exc:
        return CheckResult(id=check.id, kind=check.kind, passed=False, error=f"check crashed: {type(exc).__name__}: {exc}"[:512])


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
    fixture: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    supplied = events if events is not None else _fixture_events(_fixture_evidence(tree) if fixture is None else fixture)
    if supplied is not None:
        ev = supplied
        if events is None:
            # The tree's own journal can hold several runs, in turn order.
            run_ids = list(dict.fromkeys(event.get("run_id") for event in ev))
            return ev, [synthetic.run_record([event for event in ev if event.get("run_id") == run_id]) for run_id in run_ids]
    else:
        output_paths = _output_paths_under(tree)
        if delivered is None:
            ev = synthetic.delivery_events(task.turn_texts[0], output_paths)
        else:
            log = synthetic.EventLog()
            log.start(task.turn_texts[0])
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


def _fixture_evidence(tree: Path) -> dict[str, Any]:
    """Read a complete example or apply a JSON Patch to a fresh copy of this task's reference."""
    full = tree / "evidence.json"
    patch = tree / "evidence.patch.json"
    if full.is_symlink() or patch.is_symlink():
        raise ValueError("linked evidence fixture")
    if patch.exists():
        import jsonpatch

        reference = tree.parent.parent / "reference/evidence.json"
        if tree.parent.name not in {"positive", "negative"} or full.exists() or not patch.is_file():
            raise ValueError("use evidence.patch.json alone in a positive or negative case")
        if reference.parent.is_symlink() or reference.is_symlink() or not reference.is_file():
            raise ValueError("evidence.patch.json requires reference/evidence.json")
        try:
            edits = parse_strict_json(patch.read_text(encoding="utf-8"))
            if not isinstance(edits, list) or not edits or any(not isinstance(edit, dict) for edit in edits):
                raise ValueError
            data = jsonpatch.apply_patch(read_json(reference), edits)
        except (jsonpatch.JsonPatchException, jsonpatch.JsonPointerException, ValueError, TypeError, LookupError, AttributeError, OverflowError) as error:
            raise ValueError("invalid evidence.patch.json or reference mismatch") from error
    elif full.is_file():
        data = read_json(full)
    else:
        return {}
    if not isinstance(data, dict):
        raise ValueError("expected an evidence object")
    return data


def _fixture_events(data: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The run events an example supplies as ``run_events.v1`` in its ``evidence.json``, if it supplies any.

    An example whose checks read the run journal needs events that a clean
    delivery does not produce. ``ValueError`` when the entry is not a list of
    events that name their run.
    """
    if "run_events.v1" not in data:
        return None
    events = data["run_events.v1"]
    if not isinstance(events, list) or not events or not all(isinstance(event, dict) and isinstance(event.get("run_id"), str) and isinstance(event.get("event_type"), str) for event in events):
        raise ValueError("run_events.v1 in evidence.json is a non-empty list of events that name their run and type")
    return events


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


class _FixtureReader(EvidenceReader):
    """Validate synthetic facts with the live record schema, without inventing a seal."""

    def __init__(self, tree: Path, task_id: str, check: CheckSpec, fixture: dict[str, Any] | None = None):
        super().__init__(tree, EvidencePlan(), None, frozenset(check.requires))
        self.state = None
        required = set(check.requires) - {"artifacts.v1", "run_events.v1"}
        if not required:
            return
        data = _fixture_evidence(tree) if fixture is None else deepcopy(fixture)
        if not required.issubset(data):
            raise ValueError("missing required evidence fixture")
        identity = TrialIdentity(execution_id="0" * 32, task_id=task_id, arm="fixture", rep=1)
        for name in required:
            if name == "conversation_state.v1":
                if not isinstance(data[name], dict):
                    raise ValueError("invalid conversation state")
                self.state = data[name]
            elif name not in NATIVE_EVIDENCE:
                if not isinstance(data[name], list):
                    raise ValueError("expected an array of observations")
                rows = tuple(ObservationRecord.model_validate(row) for row in data[name])
                if any(row.trial != identity or row.evidence != name or row.seq != seq for seq, row in enumerate(rows, 1)):
                    raise ValueError("invalid fixture identity or sequence")
                # A fixture of event evidence stands for a confirmed count: its rows are all there were.
                expected = len(rows) if identity_kind(name) == "event" else None
                self._cache[name] = EvidenceView(evidence=name, status="available", complete=True, records=rows, expected=expected)


def _validate_example(check: CheckSpec, task: TaskSpec, tree: Path, events: list, runs: list, module: types.ModuleType | None, fixture: dict[str, Any]) -> CheckResult:
    try:
        reader = _FixtureReader(tree, task.id, check, fixture) if check.requires else None
    except (ValueError, OSError, RecursionError):
        return CheckResult(id=check.id, kind=check.kind, passed=False, error="missing or invalid evidence.json fixture")
    return run_check(check, task=task, user_data=tree, events=events, runs=runs, probe_module=module, evidence=reader, state=reader.state if reader else None)


def validate_task(task: TaskSpec) -> list[str]:
    """Validate the reference, optional positive examples, and exact failures of each negative example."""
    problems: list[str] = []
    if task.root is None:
        return ["task was not loaded from a directory"]

    # Compile probe.py bytes once directly (no import loader / bytecode cache).
    probe_module: types.ModuleType | None = None
    if any(check.kind == "python" for check in task.checks) and task.probe_path.is_file():
        probe_module, _ = compile_probe_module(task.probe_path, task_root=task.root)

    problems.extend(seed_name_problems(task))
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
        positives = task.positive_dir
        trees = [task.reference_dir]
        if positives.is_dir():
            trees.extend(sorted(path for path in positives.iterdir() if path.is_dir()))
        for tree in trees:
            label = tree.relative_to(task.root).as_posix()
            try:
                fixture = _fixture_evidence(tree)
                ref_events, ref_runs = _events_for_tree(task, tree, fixture=fixture)
            except (ValueError, KeyError, OSError, RecursionError) as exc:
                problems.append(f"{label}: invalid run events in evidence.json: {exc}")
                continue
            ref_results: list[CheckResult] = []
            for check in task.checks:
                result = _validate_example(check, task, tree, ref_events, ref_runs, probe_module, fixture)
                ref_results.append(result)
                if result.error is not None:
                    problems.append(f"{label}: check {result.id!r} errored: {result.error}")
                elif not result.passed:
                    problems.append(f"{label}: check {result.id!r} failed ({result.detail})")
            if all(r.error is None for r in ref_results):
                ser_err = _check_grade_roundtrip(task.id, ref_results)
                if ser_err is not None:
                    problems.append(f"{label}: {ser_err}")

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

            try:
                fixture = _fixture_evidence(case_dir)
                case_events, case_runs = _events_for_tree(task, case_dir, delivered=delivered_override, events=events_override, fixture=fixture)
            except (ValueError, KeyError, OSError, RecursionError) as exc:
                problems.append(f"negative/{case_dir.name}: invalid evidence fixture: {exc}")
                continue
            results = [_validate_example(check, task, case_dir, case_events, case_runs, probe_module, fixture) for check in task.checks]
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
