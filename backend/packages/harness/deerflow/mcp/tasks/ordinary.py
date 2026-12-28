"""Driver for ordinary MCP submit/status/cancel tool contracts."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from langchain_core.runnables.config import var_child_runnable_config
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from deerflow.constants import MCP_TASK_REMOTE_ID_MAX_LENGTH
from deerflow.mcp.tasks.models import (
    TaskReference,
    TaskSnapshot,
    TaskStatus,
    TaskSubmission,
    TaskSubmitRequest,
)
from deerflow.runtime.user_context import bind_embedded_user

ORDINARY_MCP_TASK_DRIVER = "ordinary-tools"
_MAX_TOOL_ERROR_DETAIL_CHARS = 500


class McpTaskProtocolError(RuntimeError):
    """A remote task tool returned a deterministic contract violation."""


class McpTaskConnectionUnavailableError(LookupError):
    """The persisted task connection no longer resolves to a configured server.

    Personal server names are content-addressed by their full definition, and
    deployment servers belong to the startup snapshot. Once that definition
    changes or disappears, retrying the lookup cannot restore the handle.

    It remains a ``LookupError``: these call sites previously raised that type,
    so existing callers keep their behavior. The task service catches this
    exact type when it needs to classify the lookup failure as permanent.
    """


class McpTaskToolCaller(Protocol):
    """Callers may implement ``deployment_destination_digest(server_name: str) -> str``.

    Derive a secret-safe digest solely from the caller's startup snapshot.
    Keep it stable across restarts for the same destination and raise
    ``McpTaskConnectionUnavailableError`` if the server cannot be resolved.
    The driver saves and verifies it for deployment tasks without agent
    credentials. Callers that omit the hook manage their own destination binding.
    """

    async def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        user_id: str | None,
        thread_id: str,
        thread_incarnation: str | None = None,
        request_scoped_headers: bool = False,
        connection_scope: Literal["deployment", "personal"] = "deployment",
        agent_auth: dict[str, Any] | None = None,
    ) -> Any: ...


class _SubmitPayload(BaseModel):
    task_id: str = Field(min_length=1)
    status: Literal["running"]
    model_config = ConfigDict(extra="ignore")


class _ResultArtifact(BaseModel):
    uri: str = Field(min_length=1)
    mime_type: str = Field(min_length=1)
    model_config = ConfigDict(extra="ignore")


class _StatusPayload(BaseModel):
    task_id: str = Field(min_length=1, max_length=MCP_TASK_REMOTE_ID_MAX_LENGTH)
    status: Literal["running", "input_required", "completed", "failed", "cancelled"]
    result: Any | None = None
    result_artifact: _ResultArtifact | None = None
    error: str | None = None
    error_code: str | None = None
    input_required: dict[str, Any] | None = None
    poll_after_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    model_config = ConfigDict(extra="ignore")


class _CancelPayload(BaseModel):
    task_id: str = Field(min_length=1, max_length=MCP_TASK_REMOTE_ID_MAX_LENGTH)
    status: Literal["cancelled", "completed", "failed"]
    result: Any | None = None
    result_artifact: _ResultArtifact | None = None
    error: str | None = None
    model_config = ConfigDict(extra="ignore")


_REMOTE_TO_LOCAL_STATUS = {
    "running": TaskStatus.WORKING,
    "input_required": TaskStatus.INPUT_REQUIRED,
    "completed": TaskStatus.COMPLETED,
    "failed": TaskStatus.FAILED,
    "cancelled": TaskStatus.CANCELLED,
}


def _tool_name(data: dict[str, Any], role: str) -> str:
    value = data.get(role)
    if not isinstance(value, str) or not value:
        raise McpTaskProtocolError(f"Task driver_data is missing required {role!r}")
    return value


def _execution_owner(task: TaskSubmitRequest | TaskReference) -> str | None:
    # Older rows only recorded the storage ID. Never infer anonymity from "default".
    anonymous = task.driver_data.get("anonymous", False)
    if not isinstance(anonymous, bool):
        raise McpTaskProtocolError("Task driver_data has an invalid anonymous flag")
    return None if anonymous else task.user_id


def _connection_scope(data: dict[str, Any]) -> Literal["deployment", "personal"]:
    # Older task rows predate personal connections and are deployment-owned.
    scope = data.get("connection_scope", "deployment")
    if scope not in ("deployment", "personal"):
        raise McpTaskProtocolError("Task driver_data has an invalid connection scope")
    return scope


def _first_error_text(call_result: Any) -> str | None:
    content = getattr(call_result, "content", None)
    if not isinstance(content, (list, tuple)):
        return None
    for item in content:
        if isinstance(item, dict):
            if item.get("type") != "text":
                continue
            text = item.get("text")
        else:
            if getattr(item, "type", None) != "text":
                continue
            text = getattr(item, "text", None)
        if isinstance(text, str) and (text := text.strip()):
            return text[:_MAX_TOOL_ERROR_DETAIL_CHARS]
    return None


def _structured_content(call_result: Any, *, tool_name: str) -> Any:
    if bool(getattr(call_result, "isError", False)):
        message = f"MCP task tool {tool_name!r} returned an error"
        if detail := _first_error_text(call_result):
            message = f"{message}: {detail}"
        raise RuntimeError(message)
    value = getattr(call_result, "structuredContent", None)
    if value is None:
        raise McpTaskProtocolError(f"MCP task tool {tool_name!r} must return structuredContent; text content is not parsed")
    return value


def _parse(model_type: type[BaseModel], value: Any, *, tool_name: str) -> BaseModel:
    try:
        return model_type.model_validate(value)
    except ValidationError as exc:
        raise McpTaskProtocolError(f"Invalid structuredContent from MCP task tool {tool_name!r}: {exc}") from exc


def _artifact_dict(artifact: _ResultArtifact | None) -> dict[str, str] | None:
    return artifact.model_dump() if artifact is not None else None


def _snapshot_from_status(payload: _StatusPayload | _CancelPayload) -> TaskSnapshot:
    input_required = getattr(payload, "input_required", None)
    if getattr(payload, "error_code", None) == "task_not_found":
        return TaskSnapshot(
            status=TaskStatus.FAILED,
            error=payload.error or "Remote MCP task was not found",
        )
    if payload.status == "input_required" and input_required is None:
        raise McpTaskProtocolError("Invalid structuredContent: input_required status requires input_required")
    return TaskSnapshot(
        status=_REMOTE_TO_LOCAL_STATUS[payload.status],
        result=payload.result,
        result_artifact=_artifact_dict(payload.result_artifact),
        error=payload.error,
        input_required=input_required,
        poll_after_seconds=getattr(payload, "poll_after_seconds", None),
    )


@dataclass(frozen=True)
class TaskOwner:
    """ID-only current user for a stored task, without profile or role data."""

    id: str


@contextmanager
def task_control_context(owner: str | None) -> Iterator[None]:
    """Keep the polling graph and its user out of status and cancellation."""
    token = var_child_runnable_config.set({})
    try:
        with bind_embedded_user(TaskOwner(owner) if owner is not None else None, owner, None):
            yield
    finally:
        var_child_runnable_config.reset(token)


class OrdinaryMcpTaskDriver:
    """Bind a configured ordinary three-tool contract to normalized task state."""

    def __init__(self, caller: McpTaskToolCaller) -> None:
        self._caller = caller
        # Only a declared keyword opts in. A **kwargs wrapper can forward
        # directly to a legacy caller. Never retry a possibly submitted job.
        try:
            runtime = inspect.signature(caller.call_tool).parameters.get("submit_runtime")
        except (TypeError, ValueError):
            runtime = None
        self._accepts_runtime = runtime is not None and runtime.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)

    def _destination_digest(self, task: TaskSubmitRequest | TaskReference) -> str | None:
        # Personal names and agent credentials already bind their destinations.
        # Custom tool callers may not use the Gateway's deployment configuration.
        if _connection_scope(task.driver_data) == "personal" or task.driver_data.get("agent_auth") is not None:
            return None
        resolve = getattr(self._caller, "deployment_destination_digest", None)
        return resolve(task.server_name) if resolve is not None else None

    async def submit(self, request: TaskSubmitRequest) -> TaskSubmission:
        tool_name = _tool_name(request.driver_data, "submit_tool")
        driver_data = dict(request.driver_data)
        destination = self._destination_digest(request)
        if destination is not None:
            driver_data["destination_digest"] = destination
        result = await self._caller.call_tool(
            server_name=request.server_name,
            tool_name=tool_name,
            arguments=request.arguments,
            user_id=_execution_owner(request),
            thread_id=request.thread_id,
            thread_incarnation=request.thread_incarnation,
            # Submit alone is awaited inside the Agent run, so it is the one
            # durable-task call that can carry the run's request-scoped
            # credentials; status and cancel run after that run ended.
            request_scoped_headers=True,
            **({"submit_runtime": request.submit_runtime} if self._accepts_runtime and request.submit_runtime is not None else {}),
            connection_scope=_connection_scope(request.driver_data),
            **({"agent_auth": request.driver_data["agent_auth"]} if "agent_auth" in request.driver_data else {}),
        )
        payload = _parse(
            _SubmitPayload,
            _structured_content(result, tool_name=tool_name),
            tool_name=tool_name,
        )
        assert isinstance(payload, _SubmitPayload)
        return TaskSubmission(
            remote_task_id=payload.task_id,
            snapshot=TaskSnapshot(status=TaskStatus.SUBMITTED),
            driver_data=driver_data,
        )

    async def _call_control_tool(self, task: TaskReference, tool_name: str) -> Any:
        # Custom callers and static transports can also consult implicit
        # repository and filesystem scopes before any auth interceptor runs.
        owner = _execution_owner(task)
        with task_control_context(owner):
            # Never infer a legacy task's destination from today's server name.
            if task.driver_data.get("destination_digest") != self._destination_digest(task):
                raise McpTaskConnectionUnavailableError("MCP task destination changed or cannot be verified")
            return await self._caller.call_tool(
                server_name=task.server_name,
                tool_name=tool_name,
                arguments={"task_id": task.remote_task_id},
                user_id=owner,
                thread_id=task.thread_id,
                thread_incarnation=task.thread_incarnation,
                connection_scope=_connection_scope(task.driver_data),
                **({"agent_auth": task.driver_data["agent_auth"]} if "agent_auth" in task.driver_data else {}),
            )

    async def get_status(self, task: TaskReference) -> TaskSnapshot:
        tool_name = _tool_name(task.driver_data, "status_tool")
        result = await self._call_control_tool(task, tool_name)
        payload = _parse(
            _StatusPayload,
            _structured_content(result, tool_name=tool_name),
            tool_name=tool_name,
        )
        assert isinstance(payload, _StatusPayload)
        self._require_matching_task_id(payload.task_id, task.remote_task_id)
        return _snapshot_from_status(payload)

    async def cancel(self, task: TaskReference) -> TaskSnapshot:
        tool_name = _tool_name(task.driver_data, "cancel_tool")
        result = await self._call_control_tool(task, tool_name)
        payload = _parse(
            _CancelPayload,
            _structured_content(result, tool_name=tool_name),
            tool_name=tool_name,
        )
        assert isinstance(payload, _CancelPayload)
        self._require_matching_task_id(payload.task_id, task.remote_task_id)
        return _snapshot_from_status(payload)

    @staticmethod
    def _require_matching_task_id(actual: str, expected: str) -> None:
        if actual != expected:
            raise McpTaskProtocolError(f"MCP task response task_id does not match the persisted remote task: expected {expected!r}, got {actual!r}")
