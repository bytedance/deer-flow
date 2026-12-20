"""Process-local bridge from background worker tools to the host."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import Any, Protocol

MAX_WORKER_TITLE_LENGTH = 120
COORDINATION_WORKER_CONTEXT_KEY = "_coordination_worker"


def is_coordination_worker_context(context) -> bool:
    return isinstance(context, Mapping) and context.get(COORDINATION_WORKER_CONTEXT_KEY) is True


def background_tool_submission_key(thread_id: str, thread_incarnation: str | None, assistant_message_id: str, tool_call_id: str) -> str:
    identity = json.dumps((thread_id, thread_incarnation, assistant_message_id, tool_call_id), separators=(",", ":"))
    return sha256(identity.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BackgroundTaskRequest:
    user_id: str
    thread_id: str
    run_id: str
    tool_call_id: str
    assistant_message_id: str
    title: str
    prompt: str
    assistant_id: str
    runs: Any
    thread_incarnation: str | None
    context: dict
    config: dict
    knowledge_scope: dict | None


class CoordinationTaskRuntime(Protocol):
    async def start_background(self, request: BackgroundTaskRequest) -> dict: ...

    async def background_view(self, owner: str, thread_id: str, task_id: str) -> dict: ...

    async def submit_input(self, owner: str, task_id: str, *, request_id: str, content: str, runs: Any = None, allow_reopen: bool = True) -> dict: ...

    async def resume_task(self, owner: str, task_id: str, *, request_id: str, value: str, expected_execution_id: str, clarification_only: bool) -> dict: ...

    async def cancel(self, runs: Any, owner: str, task_id: str, revision: int) -> dict: ...


def is_text_clarification(pending: dict) -> bool:
    return pending.get("kind") == "clarification" and pending.get("resumable_inline") is True and (pending.get("request") or {}).get("source") == "ask_clarification"


def summarize_pending_input(pending: dict | None, *, execution_id: str | None = None) -> dict | None:
    if pending is None:
        return None
    request = pending.get("request") or {}
    kind = pending["kind"]
    if kind == "hitl_approval":
        return {"kind": kind, "tools": [str(action.get("name") or action.get("tool_name") or "")[:120] for action in (request.get("actions") or [])[:8]]}
    preview = {"kind": kind, "question": str(request.get("question") or pending.get("prompt") or "")[:1600]}
    if execution_id and is_text_clarification(pending):
        preview["reply_to_execution_id"] = execution_id
    if kind == "clarification" and request.get("options"):
        preview["options"] = [str(option.get("label") or "")[:160] for option in request["options"][:6]]
    return preview


_runtime: CoordinationTaskRuntime | None = None
_lock = Lock()


def set_coordination_task_runtime(runtime: CoordinationTaskRuntime | None) -> None:
    global _runtime
    with _lock:
        _runtime = runtime


def get_coordination_task_runtime() -> CoordinationTaskRuntime | None:
    with _lock:
        return _runtime


def is_coordination_task_runtime_available() -> bool:
    return get_coordination_task_runtime() is not None
