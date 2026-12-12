"""Build evidence bundles without a Gateway.

The grading side is tested against these bundles, and ``validate-tasks`` uses
one to run a task's checks over its reference and negative trees. Event shapes
follow ``contracts/run_event_stream_contract.json``. A bundle written by a real
trial is the authority: when the two disagree, fix this module.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .bundle import (
    EVENTS_FILE,
    GATEWAY_LOG_FILE,
    RUNS_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    VIRTUAL_USER_DATA,
    TrialError,
    TrialRecord,
    TrialStatus,
    trial_dir,
    user_data_manifest,
    write_json,
    write_jsonl,
)
from .spec import Budget

CLOCK = "2026-01-01T00:00:00+00:00"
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
        event = {
            "thread_id": self.thread_id,
            "run_id": self.run_id,
            "seq": len(self.events) + 1,
            "event_type": event_type,
            "category": category,
            "content": content,
            "metadata": metadata or {},
            "created_at": CLOCK,
        }
        self.events.append(event)
        return event

    def start(self, prompt: str) -> None:
        self.add("run.start", "trace", {"chain": "LangGraph"})
        self.add("llm.human.input", "message", {"type": "human", "content": prompt})

    def ai(
        self,
        text: str = "",
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        caller: str = "lead_agent",
        input_tokens: int = 1000,
        output_tokens: int = 100,
        cache_read: int = 0,
        latency_ms: int = 500,
        stop_reason: str | None = None,
    ) -> list[str]:
        """Add one model response and return the ids of its tool calls."""
        calls = []
        for call in tool_calls or []:
            self._tool_calls += 1
            calls.append({"name": call["name"], "args": call.get("args", {}), "id": call.get("id") or f"call_{self._tool_calls}", "type": "tool_call"})
        self._llm_calls += 1
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "input_token_details": {"cache_read": cache_read},
        }
        self.add(
            "llm.ai.response",
            "message",
            {"type": "ai", "content": text, "tool_calls": calls, "additional_kwargs": {}, "response_metadata": {}},
            {
                "caller": caller,
                "caller_category": "lead_agent" if caller == "lead_agent" else "middleware",
                "usage": usage,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "latency_ms": latency_ms,
                "llm_call_index": self._llm_calls,
                "model": self.model,
                "stop_reason": stop_reason or ("tool_use" if calls else "end_turn"),
                "status": "ok",
            },
        )
        return [call["id"] for call in calls]

    def tool_result(self, tool_call_id: str, name: str, content: str = "OK", *, error_type: str | None = None) -> None:
        meta: dict[str, Any] = {"status": "error" if error_type else "success", "source": "exception" if error_type else "tool_return"}
        if error_type:
            meta |= {"error_type": error_type, "recoverable_by_model": True, "recommended_next_action": "try_alternative"}
        self.add(
            "llm.tool.result",
            "message",
            {
                "type": "tool",
                "name": name,
                "content": content,
                "tool_call_id": tool_call_id,
                "status": "error" if error_type else "success",
                "additional_kwargs": {"deerflow_tool_meta": meta},
            },
        )

    def llm_error(self, message: str = "RateLimitError: 429") -> None:
        self.add("llm.error", "trace", message)

    def middleware(self, tag: str, *, name: str, action: str, hook: str = "after_model", changes: dict[str, Any] | None = None) -> None:
        self.add(f"middleware:{tag}", "middleware", {"name": name, "hook": hook, "action": action, "changes": changes or {}})

    def finish(self, *, status: str = "success", delivered: list[str] | None = None, error: str | None = None) -> None:
        """Close the run. ``delivered`` holds user-data paths such as ``outputs/a.json``."""
        if error is not None:
            self.add("run.error", "error", error)
        else:
            self.add("run.end", "outputs", {"messages": []}, {"status": "success"})
        paths = [f"{VIRTUAL_USER_DATA}/{path}" for path in delivered or []]
        self.add("run.delivery", "outputs", {"presented": len(paths), "paths": paths, "by_tool": {"present_files": paths} if paths else {}})
        self.add("run.terminal", "trace", {"status": status}, {"protocol_version": 1, "recovered": False})


def delivery_events(prompt: str, delivered: list[str], *, model: str = MODEL_NAME) -> list[dict[str, Any]]:
    """A clean run: write each file, present them, answer."""
    log = EventLog(model=model)
    log.start(prompt)
    for path in delivered:
        (call_id,) = log.ai(tool_calls=[{"name": "write_file", "args": {"path": f"{VIRTUAL_USER_DATA}/{path}"}}])
        log.tool_result(call_id, "write_file")
    if delivered:
        (call_id,) = log.ai(tool_calls=[{"name": "present_files", "args": {"filepaths": [f"{VIRTUAL_USER_DATA}/{path}" for path in delivered]}}], cache_read=800)
        log.tool_result(call_id, "present_files", "Successfully presented files")
    log.ai("Done.", cache_read=800)
    log.finish(delivered=delivered)
    return log.events


def run_record(events: list[dict[str, Any]], *, status: str = "success", stop_reason: str | None = None, model: str = MODEL_NAME) -> dict[str, Any]:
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
        "model_name": model,
    }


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
    fingerprint: str | None = "0" * 64,
) -> Path:
    """Write one trial directory and return it.

    ``user_data`` copies an existing tree. ``files`` adds or replaces files by
    user-data path. With neither ``events`` nor ``runs`` the trial has no run.
    """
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
        experiment=experiment,
        task_id=task_id,
        arm=arm,
        rep=rep,
        order=order,
        status=status,
        error=error,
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
    write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(target))
    (directory / GATEWAY_LOG_FILE).write_text("", encoding="utf-8")
    return directory
