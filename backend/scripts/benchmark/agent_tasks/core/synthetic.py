"""Build evidence bundles without a Gateway.

The grading side is tested against these bundles, and ``validate-tasks`` uses
one to run a task's checks over its reference and negative trees. Event shapes
follow ``contracts/run_event_stream_contract.json`` and a bundle written by a
real trial. The real bundle is the authority: when the two disagree, fix this
module.

Three things a reader must not assume, because real runs break them:

- A tool result's ``name`` can be ``None`` (``present_files`` returns its message
  through a state update). Resolve the tool by ``tool_call_id`` from the
  response that made the call.
- ``deerflow_tool_meta`` is missing on some successful results. ``status`` on
  the message itself is always there.
- ``usage`` has ``input_token_details`` only when the provider reports cache use.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from .bundle import (
    EVENTS_FILE,
    EXPERIMENT_FILE,
    GATEWAY_LOG_FILE,
    RUNS_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    VIRTUAL_USER_DATA,
    ExperimentRecord,
    TaskDigests,
    TrialError,
    TrialRecord,
    TrialStatus,
    new_execution_id,
    read_experiment,
    seal_trial,
    staged_tasks_dir,
    trial_dir,
    user_data_manifest,
    write_json,
    write_jsonl,
)
from .spec import Budget, TaskSpec, stage_task, task_grader_digest, task_input_digest
from .turns import schedule

CLOCK = "2026-01-01T00:00:00+00:00"
USER_ID = "00000000-0000-4000-8000-000000000000"
THREAD_ID = "00000000-0000-4000-8000-000000000001"
RUN_ID = "00000000-0000-4000-8000-000000000002"
MODEL_NAME = "synthetic-model"


class EventLog:
    """Append run events with the store's envelope and an increasing ``seq``."""

    def __init__(self, *, thread_id: str = THREAD_ID, run_id: str = RUN_ID, model: str = MODEL_NAME):
        self.thread_id = thread_id
        self.run_id = run_id
        self.model = model
        self.events: list[dict[str, Any]] = []
        self._llm_calls = 0
        self._tool_calls = 0

    def add(self, event_type: str, category: str, content: Any, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        metadata = dict(metadata or {})
        if isinstance(content, dict):
            # Serialization markers the database store adds.
            metadata |= {"content_is_json": True, "content_is_dict": True}
        event = {
            "thread_id": self.thread_id,
            "run_id": self.run_id,
            "user_id": USER_ID,
            "seq": len(self.events) + 1,
            "event_type": event_type,
            "category": category,
            "content": content,
            "metadata": metadata,
            "created_at": CLOCK,
        }
        self.events.append(event)
        return event

    def start(self, prompt: str) -> None:
        self.add("run.start", "trace", {"chain": "unknown"}, {"caller": "lead_agent"})
        self.add("llm.human.input", "message", {"type": "human", "content": prompt}, {"caller": "lead_agent"})

    def ai(
        self,
        text: str = "",
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        caller: str = "lead_agent",
        input_tokens: int = 1000,
        output_tokens: int = 100,
        cache_read: int | None = None,
        latency_ms: int = 500,
        stop_reason: str | None = None,
    ) -> list[str]:
        """Add one model response and return the ids of its tool calls."""
        calls = []
        for call in tool_calls or []:
            self._tool_calls += 1
            calls.append({"name": call["name"], "args": call.get("args", {}), "id": call.get("id") or f"call_{self._tool_calls}", "type": "tool_call"})
        self._llm_calls += 1
        usage: dict[str, Any] = {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens}
        if cache_read is not None:
            usage["input_token_details"] = {"cache_read": cache_read}
        self.add(
            "llm.ai.response",
            "message",
            {
                "type": "ai",
                "id": f"ai_{self._llm_calls}",
                "name": None,
                "content": text,
                "tool_calls": calls,
                "invalid_tool_calls": [],
                "additional_kwargs": {},
                "response_metadata": {},
                "usage_metadata": usage,
            },
            {
                "caller": caller,
                "caller_category": "lead_agent" if caller == "lead_agent" else "middleware",
                "usage": usage,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "latency_ms": latency_ms,
                "llm_call_index": self._llm_calls,
                "provider": "synthetic",
                "model": self.model,
                # Provider vocabulary; do not branch on it.
                "stop_reason": stop_reason or ("tool_calls" if calls else "stop"),
                "status": "ok",
            },
        )
        return [call["id"] for call in calls]

    def tool_result(self, tool_call_id: str, name: str | None, content: str = "OK", *, error_type: str | None = None, stamped: bool = True) -> None:
        """Add one tool result. ``stamped=False`` leaves out ``deerflow_tool_meta``."""
        meta = {
            "status": "error" if error_type else "success",
            "error_type": error_type,
            "recoverable_by_model": True,
            "recommended_next_action": "try_alternative" if error_type else "continue",
            "source": "exception" if error_type else "tool_return",
        }
        self.add(
            "llm.tool.result",
            "message",
            {
                "type": "tool",
                "id": f"tool_{tool_call_id}",
                "name": name,
                "content": content,
                "tool_call_id": tool_call_id,
                "artifact": None,
                "status": "error" if error_type else "success",
                "additional_kwargs": {"deerflow_tool_meta": meta} if stamped or error_type else {},
                "response_metadata": {},
            },
        )

    def llm_error(self, message: str = "Error code: 429 - rate limit exceeded", *, error_type: str = "RateLimitError") -> None:
        """A model call that raised. ``error_type`` is the exception class; the content is its message."""
        self.add("llm.error", "trace", message, {"caller": "lead_agent", "status": "error", "error_type": error_type})

    def run_error(self, message: str = "", *, error_type: str | None = None) -> None:
        self.add("run.error", "error", message, {"error_type": error_type} if error_type else {})

    def middleware(self, tag: str, *, name: str, action: str, hook: str = "after_model", changes: dict[str, Any] | None = None) -> None:
        self.add(f"middleware:{tag}", "middleware", {"name": name, "hook": hook, "action": action, "changes": changes or {}})

    def finish(self, *, status: str = "success", delivered: list[str] | None = None, produced: list[str] | None = None, error: str | None = None, run_end: bool = True) -> None:
        """Close the run.

        The worker publishes ``run.end`` after delivery for settled runs.
        A pause has no such event. Pass ``run_end=False`` to replay legacy
        interrupted trials without the worker's final event.

        ``delivered`` holds the user-data paths the agent presented, such as
        ``outputs/a.json``. ``produced`` holds the output files the run wrote and
        defaults to ``delivered``; pass it to model a file that was written and
        never presented.
        """
        if error is not None:
            self.run_error(error)
        presented = [f"{VIRTUAL_USER_DATA}/{path}" for path in delivered or []]
        written = [f"{VIRTUAL_USER_DATA}/{path}" for path in (delivered if produced is None else produced) or []]
        content: dict[str, Any] = {"presented": len(presented), "paths": presented, "by_tool": {"present_files": presented} if presented else {}}
        if written:
            self.add(
                "workspace_changes",
                "workspace",
                f"{len(written)} file changed +{len(written)} -0",
                {"workspace_changes": {"version": 1, "files": [{"path": path, "root": "outputs", "status": "created"} for path in written]}},
            )
            matched = [path for path in written if path in presented]
            content |= {
                "verification": {"source": "outputs_changed", "requirement": "verified_presentation_matches_produced_output"},
                "produced_paths": written,
                "presented_paths": presented,
                "matched_paths": matched,
                "stage": "presented" if matched else ("mismatched" if presented else "not_started"),
                "satisfied": bool(matched),
                "enforcement": "advisory",
            }
        self.add("run.delivery", "outputs", content)
        if run_end and status != "waiting_for_input":
            self.add("run.end", "outputs", {"messages": []}, {"status": status})
        self.add("run.terminal", "trace", {"status": status}, {"protocol_version": 1, "recovered": False})


def delivery_events(prompt: str, delivered: list[str], *, model: str = MODEL_NAME) -> list[dict[str, Any]]:
    """A clean run: write each file, present them, answer."""
    log = EventLog(model=model)
    log.start(prompt)
    for path in delivered:
        (call_id,) = log.ai(tool_calls=[{"name": "write_file", "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"}}], cache_read=0)
        log.tool_result(call_id, "write_file", stamped=False)
    if delivered:
        (call_id,) = log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": [f"{VIRTUAL_USER_DATA}/{path}" for path in delivered]}}], cache_read=800)
        log.tool_result(call_id, None, "Successfully presented files", stamped=False)
    log.ai("Done.", cache_read=800)
    log.finish(delivered=delivered)
    return log.events


def model_failure_events(
    prompt: str,
    *,
    error_type: str = "RateLimitError",
    message: str = "Error code: 429 - rate limit exceeded",
    attempts: int = 1,
) -> list[dict[str, Any]]:
    """A run whose model call raised. Pair it with ``run_record(events, status="error")``."""
    log = EventLog()
    log.start(prompt)
    for _ in range(attempts):
        log.llm_error(message, error_type=error_type)
    log.finish(status="error")
    return log.events


def empty_response_events(prompt: str, *, retries: int = 1, model: str = MODEL_NAME) -> list[dict[str, Any]]:
    """A run where the provider returned empty AI responses and failed without ``llm.error``."""
    log = EventLog(model=model)
    log.start(prompt)
    for _ in range(retries + 1):
        log.ai("", input_tokens=1000, output_tokens=1)
    log.finish(status="error")
    return log.events


def recovered_events(
    prompt: str,
    delivered: list[str] | None = None,
    *,
    error_type: str = "ScriptedProviderError",
    message: str = "scripted provider failure",
    failures: int = 2,
    model: str = MODEL_NAME,
) -> list[dict[str, Any]]:
    """A run that hit transient ``llm.error`` attempts and then recovered to ``success``."""
    log = EventLog(model=model)
    log.start(prompt)
    for _ in range(failures):
        log.llm_error(message, error_type=error_type)
    for path in delivered or []:
        (call_id,) = log.ai(tool_calls=[{"name": "write_file", "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"}}], cache_read=0)
        log.tool_result(call_id, "write_file", stamped=False)
    if delivered:
        (call_id,) = log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": [f"{VIRTUAL_USER_DATA}/{path}" for path in delivered]}}])
        log.tool_result(call_id, None, "Successfully presented files", stamped=False)
    log.ai("Done.")
    log.finish(status="success", delivered=delivered or [])
    return log.events


def _approval_request(tool_call_id: str, path: str) -> dict[str, Any]:
    request_id = "tool_approval:00000000000040008000000000000003"
    action = {
        "request_id": request_id,
        "tool_call_id": tool_call_id,
        "tool_name": "write_file",
        "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"},
        "reason": "Human approval is required for this operation.",
    }
    return {"version": 2, "kind": "hitl_approval", "request_id": request_id, "actions": [action]}


def approval_pause_events(prompt: str, path: str = "outputs/summary.json", *, model: str = MODEL_NAME) -> list[dict[str, Any]]:
    """A run that stops at a tool approval which nobody answers.

    The shape is that of a real trial with ``hitl_approval`` on. The write waits
    for a person, the graph is interrupted, and the run ends
    ``waiting_for_input``: a ``run.error`` of type ``GraphInterrupt``, then
    an empty ``run.delivery``. The agent did nothing wrong, and
    nothing was written. Pair it with ``run_record(events,
    status="waiting_for_input")`` and ``approval_pause_state``.

    An agent that asks its own clarifying question is another case: that run
    ends ``success``.
    """
    log = EventLog(model=model)
    log.start(prompt)
    (call_id,) = log.ai(tool_calls=[{"name": "write_file", "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"}}])
    log.run_error(f"(Interrupt(value={_approval_request(call_id, path)!r}, id='00000000000040008000000000000004'),)", error_type="GraphInterrupt")
    log.finish(status="waiting_for_input")
    return log.events


def approval_pause_state(prompt: str = "go", path: str = "outputs/summary.json", *, tool_call_id: str = "call_1") -> dict[str, Any]:
    """``state.json`` of the run in ``approval_pause_events``: the ``tools`` node is next and holds the pending approval."""
    task = {"id": "00000000-0000-4000-8000-000000000005", "name": "tools", "interrupts": [{"value": _approval_request(tool_call_id, path)}]}
    return thread_state(prompt) | {"next": ["tools"], "tasks": [task]}


def thread_data_paths(thread_id: str = THREAD_ID, *, user_id: str = USER_ID) -> dict[str, str]:
    """``values.thread_data`` matching the path layout ``ThreadDataMiddleware`` writes."""
    base = f"/tmp/synthetic/.deer-flow/users/{user_id}/threads/{thread_id}/user-data"
    return {
        "workspace_path": f"{base}/workspace",
        "uploads_path": f"{base}/uploads",
        "outputs_path": f"{base}/outputs",
    }


def thread_state(
    prompt: str = "go",
    *,
    thread_id: str = THREAD_ID,
    run_id: str = RUN_ID,
    messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a ``state.json`` snapshot tied to ``thread_id`` and ``run_id`` with no fallback marker."""
    default_messages = [
        {
            "type": "human",
            "name": "user-input",
            "id": "human_1",
            "content": prompt,
            "additional_kwargs": {"run_id": run_id, "timestamp": CLOCK},
            "response_metadata": {},
        }
    ]
    return {
        "values": {
            "messages": default_messages if messages is None else messages,
            "thread_data": thread_data_paths(thread_id),
        }
    }


def fallback_state(
    prompt: str = "go",
    *,
    error_reason: str,
    error_type: str = "ScriptedProviderError",
    error_detail: str = "provider failure",
    error_status_code: int | None = None,
    error_code: str | None = None,
    content: str = "The configured LLM provider failed.",
    thread_id: str = THREAD_ID,
    run_id: str = RUN_ID,
) -> dict[str, Any]:
    """Build a ``state.json`` snapshot whose last AI message carries the fallback marker."""
    additional: dict[str, Any] = {
        "deerflow_error_fallback": True,
        "error_type": error_type,
        "error_reason": error_reason,
        "error_detail": error_detail,
    }
    if error_status_code is not None:
        additional["error_status_code"] = error_status_code
    if error_code is not None:
        additional["error_code"] = error_code
    return {
        "values": {
            "messages": [
                {
                    "type": "human",
                    "name": "user-input",
                    "id": "human_1",
                    "content": prompt,
                    "additional_kwargs": {"run_id": run_id, "timestamp": CLOCK},
                    "response_metadata": {},
                },
                {
                    "type": "ai",
                    "name": None,
                    "id": "ai_fallback_1",
                    "content": content,
                    "tool_calls": [],
                    "invalid_tool_calls": [],
                    "additional_kwargs": additional,
                    "response_metadata": {},
                },
            ],
            "thread_data": thread_data_paths(thread_id),
        }
    }


def retry_warning(detail: str, *, attempts: int = 3) -> str:
    """The line the Gateway logs when it decides to retry a failed model call, as a real trial's ``gateway.log`` holds it.

    ``detail`` is the error as the Gateway words it, for example ``HTTP 503``
    or its sentence for a response without content.
    """
    return f"2026-12-13 05:59:19 - deerflow.agents.middlewares.llm_error_handling_middleware - WARNING - Transient LLM error on attempt 1/{attempts}; retrying in 30000ms: {detail}\n"


def cancelled_events(prompt: str) -> list[dict[str, Any]]:
    """A run cancelled at the wall budget. Pair it with ``run_record(events, status="interrupted")``."""
    log = EventLog()
    log.start(prompt)
    log.run_error(error_type="CancelledError")
    log.run_error(error_type="CancelledError")
    log.finish(status="interrupted")
    return log.events


def run_record(events: list[dict[str, Any]], *, status: str = "success", stop_reason: str | None = None) -> dict[str, Any]:
    """A Gateway run record whose token totals agree with ``events``."""
    responses = [event for event in events if event["event_type"] == "llm.ai.response"]
    input_tokens = sum(event["metadata"]["usage"]["input_tokens"] for event in responses)
    output_tokens = sum(event["metadata"]["usage"]["output_tokens"] for event in responses)
    return {
        "run_id": events[0]["run_id"] if events else RUN_ID,
        "thread_id": events[0]["thread_id"] if events else THREAD_ID,
        "assistant_id": "lead_agent",
        "status": status,
        "metadata": {},
        "kwargs": {},
        "multitask_strategy": "reject",
        "created_at": CLOCK,
        "updated_at": CLOCK,
        "total_input_tokens": input_tokens,
        "total_output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "llm_call_count": len(responses),
        "lead_agent_tokens": input_tokens + output_tokens,
        "subagent_tokens": 0,
        "middleware_tokens": 0,
        "message_count": sum(1 for event in events if event["category"] == "message"),
        "stop_reason": stop_reason,
    }


def arm_fingerprint(arm: str) -> str:
    """The fingerprint ``write_plan`` and ``write_trial`` give an arm: it depends on the arm alone."""
    return hashlib.sha256(arm.encode("utf-8")).hexdigest()


def write_plan(out: Path, tasks: list[TaskSpec], *, experiment: str = "synthetic", trials: int = 1, lever: str = "tool_search.enabled", fingerprints: bool = True) -> ExperimentRecord:
    """Write the plan of a synthetic run: ``experiment.json`` and the staged tasks.

    It is what ``plan`` leaves, without an assembly: the tasks are staged with
    ``stage_task``, the record has a new execution id, the digests of the staged
    tasks and one fingerprint per arm. Write it before the trials, so that
    ``write_trial`` gives them its execution id and seals them.

    ``fingerprints=False`` leaves the planned fingerprints out, for a test that
    runs a real trial under this plan: nothing assembled the agent here, so the
    plan cannot say what the trial will assemble.
    """
    staged = [stage_task(task, staged_tasks_dir(out)) for task in tasks]
    spec = {"name": experiment, "declared_lever": lever, "trials": trials, "tasks": [task.id for task in tasks]}
    record = ExperimentRecord(
        name=experiment,
        execution_id=new_execution_id(),
        declared_lever=lever,
        spec=spec,
        spec_sha256=hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
        turn_plans={task.id: steps for task in staged if (steps := schedule(task))},
        tasks={task.id: TaskDigests(input=task_input_digest(task), grader=task_grader_digest(task)) for task in staged},
        fingerprints={arm: {task.id: arm_fingerprint(arm) for task in staged} for arm in ("control", "treatment")} if fingerprints else {},
        trials=trials,
        model={"name": MODEL_NAME},
        descriptor_diff=[lever],
        started_at=CLOCK,
    )
    write_json(out / EXPERIMENT_FILE, record)
    return record


def write_trial(
    out: Path,
    *,
    task_id: str,
    arm: str = "control",
    rep: int = 1,
    experiment: str = "synthetic",
    order: int = 0,
    status: TrialStatus = "completed",
    error: TrialError | None = None,
    events: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
    user_data: Path | None = None,
    files: dict[str, str | bytes] | None = None,
    wall_seconds: float = 12.5,
    budget: Budget | None = None,
    fingerprint: str | None = "",
    state: dict[str, Any] | None = None,
    exit_code: int | None = 0,
    redacted_files: list[str] | None = None,
    seal: bool | None = None,
    gateway_log: str = "",
) -> Path:
    """Write one trial directory and return it.

    ``user_data`` copies an existing tree. ``files`` adds or replaces files by
    user-data path. With neither ``events`` nor ``runs`` the trial has no run.
    ``fingerprint`` defaults to a value that depends only on the arm, as in a
    valid experiment; pass the same value for both arms to model identical arms.

    When ``out`` holds a plan (``write_plan``), the trial gets the plan's
    execution id and is sealed, as a trial of ``run`` is. ``seal=False`` leaves
    the seal out. A test that changes a sealed trial's files to model something
    that happened during the run seals it again with ``bundle.seal_trial``; one
    that models a change after the run does not.
    """
    if fingerprint == "":
        fingerprint = arm_fingerprint(arm)
    plan = read_experiment(out)
    if seal is None:
        seal = plan is not None
    directory = trial_dir(out, task_id, arm, rep)
    target = directory / USER_DATA_DIR
    if target.exists():
        shutil.rmtree(target)
    if user_data is not None:
        shutil.copytree(user_data, target, ignore=shutil.ignore_patterns("expect.json"))
    target.mkdir(parents=True, exist_ok=True)
    for relative, content in (files or {}).items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)

    events = events or []
    if runs is None:
        runs = [run_record(events)] if events else []
    record = TrialRecord(
        experiment=plan.name if plan is not None else experiment,
        execution_id=plan.execution_id if plan is not None else None,
        task_id=task_id,
        arm=arm,
        rep=rep,
        order=order,
        status=status,
        error=error,
        exit_code=exit_code,
        redacted_files=redacted_files or [],
        thread_id=THREAD_ID if runs else None,
        run_ids=[run["run_id"] for run in runs],
        interaction="interactive",
        model_name=MODEL_NAME,
        assembly_fingerprint=fingerprint,
        budget=budget or Budget(),
        started_at=CLOCK,
        finished_at=CLOCK,
        wall_seconds=wall_seconds,
    )
    write_json(directory / TRIAL_FILE, record)
    write_json(directory / RUNS_FILE, runs)
    write_jsonl(directory / EVENTS_FILE, events)
    if state is not None:
        write_json(directory / STATE_FILE, state)
    write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(target))
    (directory / GATEWAY_LOG_FILE).write_text(gateway_log, encoding="utf-8", newline="\n")
    if seal:
        seal_trial(out, directory)
    return directory
