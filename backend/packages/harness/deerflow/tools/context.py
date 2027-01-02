"""Execution inputs and state changes shared by DeerFlow's internal tools."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


def discard_event(event: Any) -> None:
    """Default writer for direct invocations without a stream."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolExecutionContext:
    """Per-call capabilities, including state as seen after tool middleware.

    The host owns these objects. Keep their identities (including callbacks,
    stores and authorization data) and return updates separately.
    """

    state: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] | None = None
    config: dict[str, Any] = field(default_factory=dict)
    store: object | None = None
    tool_call_id: str | None = None
    stream_writer: Callable[[Any], None] = discard_event
    # resolve_runtime_owner checks the server-authenticated user before context.
    server_info: object | None = None


@dataclass(frozen=True, slots=True)
class ToolStateUpdate:
    """Partial state, including any tool messages, for the host's reducers."""

    update: dict[str, Any]
