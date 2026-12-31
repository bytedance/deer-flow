"""Agent2Agent (A2A) protocol types and wire mappings for the Gateway.

The Gateway exposes DeerFlow threads and runs through the A2A JSON-RPC
binding.  This module holds the pure protocol layer: request parsing, the
``Task``/streaming event shapes, and the Agent Card.  Gateway orchestration
lives in :mod:`app.gateway.a2a.service`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from deerflow.runtime.runs.schemas import RunStatus
from deerflow.utils.time import now_iso

if TYPE_CHECKING:
    from deerflow.runtime.runs.manager import RunRecord

A2A_PROTOCOL_VERSION = "0.3.0"
A2A_RPC_PATH = "/api/a2a"
A2A_AGENT_CARD_PATHS = (
    "/.well-known/agent-card.json",
    "/api/a2a/.well-known/agent-card.json",
)
A2A_TEXT_MIME_TYPE = "text/plain"

# JSON-RPC and A2A-defined error codes.
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603
A2A_SERVER_ERROR = -32000
A2A_TASK_NOT_FOUND = -32001
A2A_TASK_NOT_CANCELABLE = -32002
A2A_PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
A2A_UNSUPPORTED_OPERATION = -32004
A2A_CONTENT_TYPE_NOT_SUPPORTED = -32005

# Canonical method name -> accepted JSON-RPC method names.  A2A 0.3 renamed
# the methods from slash-style to PascalCase; both spellings reach the same
# handler so clients built against either revision can interoperate.
METHOD_ALIASES: dict[str, str] = {
    "message/send": "SendMessage",
    "SendMessage": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "SendStreamingMessage": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "GetTask": "GetTask",
    "tasks/cancel": "CancelTask",
    "CancelTask": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
    "SubscribeToTask": "SubscribeToTask",
}

METHOD_PERMISSIONS: dict[str, tuple[str, str]] = {
    "SendMessage": ("runs", "create"),
    "SendStreamingMessage": ("runs", "create"),
    "GetTask": ("runs", "read"),
    "CancelTask": ("runs", "cancel"),
    "SubscribeToTask": ("runs", "read"),
}

# RunStatus values that no longer advance.  ``waiting_for_input`` is terminal
# for a single run: the agent paused for a reply, which arrives as a new run.
TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.success,
        RunStatus.error,
        RunStatus.timeout,
        RunStatus.interrupted,
        RunStatus.waiting_for_input,
    }
)

_RUN_STATUS_TO_TASK_STATE: dict[RunStatus, str] = {
    RunStatus.pending: "submitted",
    RunStatus.running: "working",
    RunStatus.success: "completed",
    RunStatus.waiting_for_input: "input-required",
    RunStatus.error: "failed",
    RunStatus.timeout: "failed",
    RunStatus.interrupted: "canceled",
}


class A2AError(Exception):
    """A protocol error that becomes a JSON-RPC error response."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: Any = None,
        http_status: int = 200,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status


@dataclass(frozen=True)
class ParsedMessage:
    """Validated A2A message fields needed to start a DeerFlow run."""

    text: str
    message_id: str
    context_id: str | None
    task_id: str | None
    metadata: dict[str, Any]


@dataclass(frozen=True)
class SendMessageParams:
    message: ParsedMessage
    history_length: int | None
    assistant_id: str | None
    blocking: bool = True


def jsonrpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def jsonrpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def to_task_state(status: RunStatus | str) -> str:
    """Map a DeerFlow run status onto an A2A ``TaskState``."""
    try:
        run_status = status if isinstance(status, RunStatus) else RunStatus(status)
    except ValueError:
        return "unknown"
    return _RUN_STATUS_TO_TASK_STATE.get(run_status, "unknown")


def is_terminal_run_status(status: RunStatus | str) -> bool:
    try:
        run_status = status if isinstance(status, RunStatus) else RunStatus(status)
    except ValueError:
        return False
    return run_status in TERMINAL_RUN_STATUSES


# A2A ``TaskState`` values that end a task from the client's point of view.
TERMINAL_TASK_STATES = frozenset({"completed", "failed", "canceled", "input-required", "rejected"})


def is_terminal_task_state(state: Any) -> bool:
    return isinstance(state, str) and state in TERMINAL_TASK_STATES


def text_part(text: str) -> dict[str, Any]:
    return {"kind": "text", "text": text}


def message_payload(
    *,
    role: str,
    text: str,
    message_id: str,
    context_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": "message",
        "messageId": message_id,
        "role": role,
        "parts": [text_part(text)],
    }
    if context_id is not None:
        payload["contextId"] = context_id
    if task_id is not None:
        payload["taskId"] = task_id
    return payload


def _part_kind(part: dict[str, Any]) -> str | None:
    kind = part.get("kind")
    if kind is None:
        kind = part.get("type")
    return kind if isinstance(kind, str) else None


def parse_message(raw: Any) -> ParsedMessage:
    """Validate an incoming A2A ``Message``.

    Only text parts are accepted.  File and data parts would require fetching
    or persisting remote resources with the caller's authority; rejecting them
    keeps the protocol surface explicit until that is designed.
    """
    if not isinstance(raw, dict):
        raise A2AError(JSONRPC_INVALID_PARAMS, "message must be an object")

    role = raw.get("role", "user")
    if role != "user":
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.role must be 'user'")

    kind = raw.get("kind")
    if kind is not None and kind != "message":
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.kind must be 'message'")

    message_id = raw.get("messageId")
    if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 128:
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.messageId must be a non-empty string of at most 128 characters")
    message_id = message_id.strip()

    context_id = raw.get("contextId")
    if context_id is not None and (not isinstance(context_id, str) or not context_id):
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.contextId must be a non-empty string when provided")

    task_id = raw.get("taskId")
    if task_id is not None and (not isinstance(task_id, str) or not task_id):
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.taskId must be a non-empty string when provided")

    metadata = raw.get("metadata")
    if metadata is None:
        metadata = {}
    elif not isinstance(metadata, dict):
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.metadata must be an object")

    parts = raw.get("parts")
    if not isinstance(parts, list) or not parts:
        raise A2AError(JSONRPC_INVALID_PARAMS, "message.parts must be a non-empty array")

    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            raise A2AError(JSONRPC_INVALID_PARAMS, "message.parts entries must be objects")
        part_kind = _part_kind(part)
        if part_kind != "text":
            raise A2AError(
                A2A_CONTENT_TYPE_NOT_SUPPORTED,
                "Only text/plain message parts are supported",
                data={"partKind": part_kind},
            )
        text = part.get("text")
        if not isinstance(text, str):
            raise A2AError(JSONRPC_INVALID_PARAMS, "text parts require a string 'text' field")
        texts.append(text)

    combined = "\n\n".join(text for text in texts if text.strip())
    if not combined.strip():
        raise A2AError(JSONRPC_INVALID_PARAMS, "message contains no non-empty text")

    return ParsedMessage(
        text=combined,
        message_id=message_id,
        context_id=context_id,
        task_id=task_id,
        metadata=metadata,
    )


def _accepted_output_modes(configuration: dict[str, Any]) -> None:
    modes = configuration.get("acceptedOutputModes")
    if modes is None:
        return
    if not isinstance(modes, list) or not all(isinstance(mode, str) for mode in modes):
        raise A2AError(JSONRPC_INVALID_PARAMS, "configuration.acceptedOutputModes must be an array of strings")
    normalized = {mode.split(";", 1)[0].strip().lower() for mode in modes}
    if A2A_TEXT_MIME_TYPE not in normalized and "*/*" not in normalized:
        raise A2AError(
            A2A_CONTENT_TYPE_NOT_SUPPORTED,
            f"DeerFlow produces {A2A_TEXT_MIME_TYPE} output",
            data={"acceptedOutputModes": modes},
        )


def parse_send_message_params(params: dict[str, Any]) -> SendMessageParams:
    message = parse_message(params.get("message"))

    configuration = params.get("configuration")
    history_length: int | None = None
    blocking = True
    if configuration is not None:
        if not isinstance(configuration, dict):
            raise A2AError(JSONRPC_INVALID_PARAMS, "configuration must be an object")
        if configuration.get("pushNotificationConfig") is not None:
            raise A2AError(A2A_PUSH_NOTIFICATION_NOT_SUPPORTED, "Push notifications are not supported")
        _accepted_output_modes(configuration)
        raw_history = configuration.get("historyLength")
        if raw_history is not None:
            if isinstance(raw_history, bool) or not isinstance(raw_history, int) or raw_history < 0:
                raise A2AError(JSONRPC_INVALID_PARAMS, "configuration.historyLength must be a non-negative integer")
            history_length = raw_history
        raw_blocking = configuration.get("blocking")
        if raw_blocking is not None:
            if not isinstance(raw_blocking, bool):
                raise A2AError(JSONRPC_INVALID_PARAMS, "configuration.blocking must be a boolean")
            blocking = raw_blocking

    params_metadata = params.get("metadata")
    if params_metadata is not None and not isinstance(params_metadata, dict):
        raise A2AError(JSONRPC_INVALID_PARAMS, "params.metadata must be an object")

    assistant_id = None
    for source in (params_metadata or {}, message.metadata):
        value = source.get("assistant_id")
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise A2AError(JSONRPC_INVALID_PARAMS, "metadata.assistant_id must be a non-empty string")
            assistant_id = value.strip()
            break

    return SendMessageParams(
        message=message,
        history_length=history_length,
        assistant_id=assistant_id,
        blocking=blocking,
    )


def parse_task_id_params(params: dict[str, Any]) -> str:
    task_id = params.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise A2AError(JSONRPC_INVALID_PARAMS, "params.id must be a non-empty task id")
    return task_id.strip()


def parse_history_length(params: dict[str, Any]) -> int | None:
    raw_history = params.get("historyLength")
    if raw_history is None:
        return None
    if isinstance(raw_history, bool) or not isinstance(raw_history, int) or raw_history < 0:
        raise A2AError(JSONRPC_INVALID_PARAMS, "historyLength must be a non-negative integer")
    return raw_history


def task_status(
    record: RunRecord,
    *,
    status_message: str | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "state": state or to_task_state(record.status),
        "timestamp": record.updated_at or record.created_at or now_iso(),
    }
    if status_message:
        status["message"] = message_payload(
            role="agent",
            text=status_message,
            message_id=f"{record.run_id}:{status['state']}",
            context_id=record.thread_id,
            task_id=record.run_id,
        )
    return status


def task_payload(
    record: RunRecord,
    *,
    artifact_text: str | None = None,
    status_message: str | None = None,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize a run record as an A2A ``Task``.

    ``taskId`` is the DeerFlow run id and ``contextId`` is its thread id, so
    conversation continuity uses the existing thread history.
    """
    task: dict[str, Any] = {
        "kind": "task",
        "id": record.run_id,
        "contextId": record.thread_id,
        "status": task_status(record, status_message=status_message),
    }
    if artifact_text:
        task["artifacts"] = [
            {
                "artifactId": f"{record.run_id}-response",
                "name": "response",
                "parts": [text_part(artifact_text)],
            }
        ]
    if history:
        task["history"] = history
    deerflow_metadata: dict[str, Any] = {
        "threadId": record.thread_id,
        "runId": record.run_id,
    }
    if record.assistant_id:
        deerflow_metadata["assistantId"] = record.assistant_id
    if record.model_name:
        deerflow_metadata["model"] = record.model_name
    if record.stop_reason:
        deerflow_metadata["stopReason"] = record.stop_reason
    task["metadata"] = {"deerflow": deerflow_metadata}
    return task


def status_update_event(
    record: RunRecord,
    *,
    final: bool,
    status_message: str | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": "status-update",
        "taskId": record.run_id,
        "contextId": record.thread_id,
        "status": task_status(record, status_message=status_message, state=state),
        "final": final,
    }


def artifact_update_event(
    record: RunRecord,
    *,
    text: str,
    artifact_id: str | None = None,
    append: bool = False,
    last_chunk: bool = False,
) -> dict[str, Any]:
    return {
        "kind": "artifact-update",
        "taskId": record.run_id,
        "contextId": record.thread_id,
        "artifact": {
            "artifactId": artifact_id or f"{record.run_id}-response",
            "name": "response",
            "parts": [text_part(text)],
        },
        "append": append,
        "lastChunk": last_chunk,
    }


def user_message_history(
    record: RunRecord,
    *,
    text: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    if limit == 0:
        return []
    user_text = text if text is not None else record.first_human_message
    if not user_text:
        return []
    message_id = ""
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    if isinstance(metadata.get("a2a_message_id"), str):
        message_id = metadata["a2a_message_id"]
    return [
        message_payload(
            role="user",
            text=user_text,
            message_id=message_id or f"{record.run_id}-user",
            context_id=record.thread_id,
        )
    ]


def _safe_base_url(request: Any) -> str:
    parsed = urlsplit(str(request.base_url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("request has no public http(s) base URL")
    prefix = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{prefix}"


def public_rpc_url(request: Any) -> str:
    """Return the externally reachable JSON-RPC endpoint for *request*."""
    return f"{_safe_base_url(request)}{A2A_RPC_PATH}"


def agent_card(request: Any, *, version: str) -> dict[str, Any]:
    """Build the public Agent Card for this Gateway."""
    rpc_url = public_rpc_url(request)
    return {
        "name": "DeerFlow",
        "description": ("DeerFlow is an open-source agent harness with tools, skills, memory, subagents, and sandboxed execution."),
        "version": version,
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "url": rpc_url,
        "preferredTransport": "JSONRPC",
        "additionalInterfaces": [{"url": rpc_url, "transport": "JSONRPC"}],
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "stateTransitionHistory": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": [A2A_TEXT_MIME_TYPE],
        "defaultOutputModes": [A2A_TEXT_MIME_TYPE],
        "skills": [
            {
                "id": "lead_agent",
                "name": "DeerFlow agent",
                "description": ("General-purpose agent that can search, read and write files, run code in a sandbox, and delegate to subagents."),
                "tags": ["agent", "research", "coding", "automation"],
                "examples": ["Summarize the attached research notes."],
                "inputModes": [A2A_TEXT_MIME_TYPE],
                "outputModes": [A2A_TEXT_MIME_TYPE],
            }
        ],
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "DeerFlow personal access token",
                "description": "Send a DeerFlow PAT as `Authorization: Bearer dfp_...` with runs, thread and cancel scopes.",
            }
        },
        "security": [{"bearerAuth": []}],
        "supportsAuthenticatedExtendedCard": False,
    }
