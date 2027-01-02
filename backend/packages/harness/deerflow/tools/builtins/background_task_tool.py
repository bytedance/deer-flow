"""Persistent workers attached to the current conversation."""

import json

from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
from langchain_core.messages import AIMessage, ToolMessage

from deerflow.agents.middlewares.input_sanitization_middleware import neutralize_untrusted_tags
from deerflow.agents.middlewares.turn_budget_middleware import inheritable_recursion_limit
from deerflow.coordination_runtime import (
    MAX_WORKER_TITLE_LENGTH,
    BackgroundTaskRequest,
    background_tool_submission_key,
    get_coordination_task_runtime,
    is_coordination_worker_context,
    summarize_pending_input,
)
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_RUNTIME_KEY, execution_scope
from deerflow.mcp.tasks.runtime import is_mcp_task_runtime_available
from deerflow.mcp_scope import runtime_thread_incarnation
from deerflow.persistence.coordination.sql import TaskNotFound
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.builtins.background_tasks_tool import cancel_background_task as cancel_external_task
from deerflow.tools.context import ToolExecutionContext, ToolStateUpdate
from deerflow.tools.langgraph_adapter import context_tool


def _bound(runtime: ToolExecutionContext):
    service = get_coordination_task_runtime()
    context = runtime.context or {}
    thread_id = context.get("thread_id") or (runtime.config.get("configurable") or {}).get("thread_id")
    runs = context.get(AGENT_RUNS_CONTEXT_KEY)
    if service is None or runs is None or not isinstance(thread_id, str) or is_coordination_worker_context(context) or context.get("is_subagent"):
        raise ValueError("Background workers are unavailable in this conversation")
    return service, runs.for_plugin("native-coordination"), resolve_runtime_user_id(runtime), thread_id


def _assistant_message_id(runtime: ToolExecutionContext, tool_name: str) -> str:
    state = getattr(runtime, "state", None)
    messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
    dispatch = next((message for message in reversed(messages or ()) if isinstance(message, AIMessage)), None)
    if dispatch is None or not isinstance(dispatch.id, str) or not dispatch.id.strip():
        raise ValueError("Background task submission requires an originating model message with an ID")
    tool_call_id = runtime.tool_call_id
    calls = [call for call in dispatch.tool_calls if isinstance(call, dict) and call.get("id") == tool_call_id]
    if not tool_call_id or len(calls) != 1 or calls[0].get("name") != tool_name:
        raise ValueError("Background task submission requires a unique tool call in the originating model message")
    return dispatch.id


def _json(value) -> str:
    return neutralize_untrusted_tags(json.dumps(value, ensure_ascii=False))


def _summary(view):
    task = view["task"]
    return {
        "task_id": task["id"],
        "worker_thread_id": (view["assignment"] or {}).get("thread_id"),
        "title": task["title"],
        "status": task["status"],
    }


@context_tool()
async def start_background_task(title: str, prompt: str, runtime: ToolExecutionContext, assistant_id: str = "lead_agent") -> ToolStateUpdate:
    """Start a persistent worker with a short title and a self-contained prompt. The worker continues independently."""
    service, runs, owner, thread = _bound(runtime)
    title, prompt = " ".join(title.split())[:MAX_WORKER_TITLE_LENGTH], prompt.strip()
    if not title or not 1 <= len(prompt) <= 16384 or not 1 <= len(assistant_id) <= 128:
        raise ValueError("Provide a title, a task prompt and a valid assistant ID")
    context = runtime.context or {}
    run_id = context.get("run_id")
    if not run_id:
        raise ValueError("Background dispatch requires an active run")
    metadata = runtime.config.get("metadata") or {}
    captured = {**(runtime.config.get("configurable") or {}), **context}
    if metadata.get("model_name"):
        captured["model_name"] = metadata["model_name"]
    view = await service.start_background(
        BackgroundTaskRequest(
            user_id=owner,
            thread_id=thread,
            run_id=run_id,
            tool_call_id=runtime.tool_call_id,
            assistant_message_id=_assistant_message_id(runtime, "start_background_task"),
            title=title,
            prompt=prompt,
            assistant_id=assistant_id,
            runs=runs,
            thread_incarnation=runtime_thread_incarnation(runtime),
            context=captured,
            config=inheritable_recursion_limit(runtime),
            knowledge_scope=execution_scope(context[KNOWLEDGE_SCOPE_RUNTIME_KEY]) if KNOWLEDGE_SCOPE_RUNTIME_KEY in context else None,
        )
    )
    result = _summary(view)
    return ToolStateUpdate(
        update={
            "messages": [
                ToolMessage(
                    name="start_background_task",
                    tool_call_id=runtime.tool_call_id,
                    content=_json(result) + "\nBriefly tell the user the task started, then finish this turn. Do not poll. Results and input requests will wake this conversation automatically.",
                    additional_kwargs={
                        "background_task_id": result["task_id"],
                        "worker_thread_id": result["worker_thread_id"],
                        "background_task_title": result["title"],
                        "background_task_status": result["status"],
                    },
                )
            ]
        }
    )


@context_tool()
async def send_task_followup(task_id: str, message: str, runtime: ToolExecutionContext, reply_to_execution_id: str | None = None) -> str:
    """Queue a revision or answer a worker's text clarification.

    For an answer, copy reply_to_execution_id from the question's pending_input.
    Omit it for queued work. A legacy question uses the first queued input as its
    answer. If input is already queued, check the worker for its next question.
    Leave approvals and forms to the user in the worker.
    """
    service, runs, owner, thread = _bound(runtime)
    message = message.strip()
    if not 1 <= len(message) <= 16384:
        raise ValueError("Provide a follow-up of 1 to 16384 characters")
    message_id = _assistant_message_id(runtime, "send_task_followup")
    key = background_tool_submission_key(thread, runtime_thread_incarnation(runtime), message_id, runtime.tool_call_id)
    await service.background_view(owner, thread, task_id)
    if reply_to_execution_id is not None:
        view = await service.resume_task(owner, task_id, request_id=key, value=message, expected_execution_id=reply_to_execution_id, clarification_only=True)
        return _json({**_summary(view), "replied_to_execution_id": reply_to_execution_id})
    receipt = await service.submit_input(owner, task_id, request_id=f"input:{key}", content=message, runs=runs)
    return _json({**_summary(await service.background_view(owner, thread, task_id)), "sequence": receipt["sequence"]})


@context_tool()
async def get_background_task(task_id: str, runtime: ToolExecutionContext) -> str:
    """Check a persistent worker in this conversation when the user asks for its status or results."""
    service, _runs, owner, thread = _bound(runtime)
    view = await service.background_view(owner, thread, task_id)
    execution = view["execution"] or {}
    pending = execution.get("pending_input")
    result = {
        **_summary(view),
        "waiting_for_input": view["waiting_for_input"],
        "pending_input": summarize_pending_input(pending, execution_id=execution.get("id")),
        "result_summary": (view["result_summary"] or "")[:2400] or None,
        "error": (execution.get("error") or "")[:1200] or None,
        "artifacts": [{"id": item["id"], "path": item["source_path"][:240]} for item in execution.get("artifacts", [])[:8]],
    }
    return _json(result)


@context_tool()
async def cancel_background_task(runtime: ToolExecutionContext, task_id: str | None = None, task: str | None = None) -> str:
    """Cancel a persistent worker by task_id. For a task listed by list_background_tasks, pass its ID or name as task."""
    if task_id is not None:
        service, runs, owner, thread = _bound(runtime)
        try:
            view = await service.background_view(owner, thread, task_id)
        except TaskNotFound:
            if not is_mcp_task_runtime_available():
                raise
            task = task_id
        else:
            cancelled = await service.cancel(runs, owner, task_id, view["task"]["revision"])
            return _json({"task_id": task_id, "status": cancelled["status"]})
    if not is_mcp_task_runtime_available():
        raise ValueError("Provide a persistent worker task_id")
    return _json(await cancel_external_task.coroutine(runtime=runtime, task=task))


COORDINATION_TASK_TOOLS = (start_background_task, send_task_followup, get_background_task, cancel_background_task)
