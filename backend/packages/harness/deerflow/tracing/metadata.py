"""Langfuse trace-attribute metadata builders.

The Langfuse v4 ``langchain.CallbackHandler`` lifts a fixed set of reserved
keys from ``RunnableConfig.metadata`` onto the root trace:

- ``langfuse_session_id`` → groups traces (LangGraph thread → Langfuse Session)
- ``langfuse_user_id``    → trace user_id (powers the Users page)
- ``langfuse_trace_name`` → human-readable trace name
- ``langfuse_tags``       → trace tags

See ``langfuse/langchain/CallbackHandler.py::_parse_langfuse_trace_attributes``
and https://langfuse.com/docs/observability/features/sessions for the
contract. Builders here exist so the gateway/run worker can inject the
right metadata without leaking Langfuse internals into the call sites.
"""

from __future__ import annotations

from typing import Any

from deerflow.config import get_enabled_tracing_providers
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, resolve_trace_id

# Lazy-imported below to avoid a circular import: ``deerflow.runtime`` eagerly
# imports the run worker, which in turn needs ``deerflow.tracing``.
_DEFAULT_TRACE_NAME = "lead-agent"

# Generic per-run metadata read by the OpenTelemetry GenAI callback handler.
# The agent key is deliberately distinct from the checkpoint metadata's
# ``deerflow_agent_name`` key: the worker stamps that key with its own binding
# (``__default__`` for the lead agent) before tracing metadata is injected, so
# sharing it would either lose the effective assistant id or corrupt checkpoint
# policy metadata.
OTEL_CONVERSATION_ID_METADATA_KEY = "deerflow_conversation_id"
OTEL_AGENT_NAME_METADATA_KEY = "deerflow_trace_agent_name"
OTEL_MODEL_NAME_METADATA_KEY = "deerflow_model_name"


def build_langfuse_trace_metadata(
    *,
    thread_id: str | None,
    user_id: str | None = None,
    assistant_id: str | None = None,
    model_name: str | None = None,
    environment: str | None = None,
    deerflow_trace_id: str | None = None,
) -> dict[str, Any]:
    """Return Langfuse trace-attribute metadata for ``RunnableConfig.metadata``.

    Returns ``{}`` when Langfuse is not in the enabled tracing providers so
    callers can unconditionally merge the result without affecting LangSmith
    or other tracers.

    Args:
        thread_id: LangGraph thread id; mapped to ``langfuse_session_id``.
        user_id: Effective user id; falls back to ``DEFAULT_USER_ID`` when
            ``None`` so the Langfuse Users page works in no-auth mode.
        assistant_id: Optional agent identifier; defaults to ``"lead-agent"``.
        model_name: Model name; emitted as ``model:<name>`` in ``langfuse_tags``.
        environment: Deployment env (e.g. ``"production"``); emitted as
            ``env:<value>`` in ``langfuse_tags``.
        deerflow_trace_id: Optional DeerFlow request trace id; falls back to
            the current request trace context when omitted. Always emitted --
            it is what ties a Langfuse trace back to the log lines and the
            ``X-Trace-Id`` the same request returned.
    """
    if "langfuse" not in get_enabled_tracing_providers():
        return {}

    from deerflow.runtime.user_context import DEFAULT_USER_ID

    metadata: dict[str, Any] = {
        "langfuse_session_id": thread_id,
        "langfuse_user_id": user_id or DEFAULT_USER_ID,
        "langfuse_trace_name": assistant_id or _DEFAULT_TRACE_NAME,
    }
    metadata[DEERFLOW_TRACE_METADATA_KEY] = resolve_trace_id(deerflow_trace_id)

    tags: list[str] = []
    if environment:
        tags.append(f"env:{environment}")
    if model_name:
        tags.append(f"model:{model_name}")
    if tags:
        metadata["langfuse_tags"] = tags

    return metadata


def build_otel_trace_metadata(
    *,
    thread_id: str | None,
    assistant_id: str | None = None,
    model_name: str | None = None,
    deerflow_trace_id: str | None = None,
) -> dict[str, Any]:
    """Return OpenTelemetry GenAI trace metadata for ``RunnableConfig.metadata``.

    Returns ``{}`` when OpenTelemetry tracing is not in the enabled providers so
    callers can unconditionally merge the result. The callback handler reads
    these keys at the graph root to name the ``invoke_agent`` span and to set
    ``gen_ai.conversation.id`` on every span of the run.
    """
    if "otel" not in get_enabled_tracing_providers():
        return {}

    metadata: dict[str, Any] = {DEERFLOW_TRACE_METADATA_KEY: resolve_trace_id(deerflow_trace_id)}
    if thread_id:
        metadata[OTEL_CONVERSATION_ID_METADATA_KEY] = thread_id
    if assistant_id:
        metadata[OTEL_AGENT_NAME_METADATA_KEY] = assistant_id
    if model_name:
        metadata[OTEL_MODEL_NAME_METADATA_KEY] = model_name
    return metadata


def inject_langfuse_metadata(
    config: dict,
    *,
    thread_id: str | None,
    user_id: str | None = None,
    assistant_id: str | None = None,
    model_name: str | None = None,
    environment: str | None = None,
    deerflow_trace_id: str | None = None,
) -> None:
    """Merge per-run tracing metadata into ``config["metadata"]``.

    Historically named for Langfuse, where the first call sites appeared. It
    also injects the OpenTelemetry GenAI trace metadata when ``OTEL_TRACING`` is
    enabled, so every graph entry point that already calls this helper feeds
    both callback providers without a second call.

    Shared by the gateway worker (``runtime/runs/worker.py``) and the
    embedded client (``client.py``) so the two paths cannot drift apart.

    Caller-supplied metadata wins via ``setdefault`` — an upstream value
    for e.g. ``langfuse_session_id`` set by the frontend stays untouched.
    The ``config`` dict is mutated in place; the call is a no-op when neither
    provider is enabled.
    """
    trace_metadata = build_langfuse_trace_metadata(
        thread_id=thread_id,
        user_id=user_id,
        assistant_id=assistant_id,
        model_name=model_name,
        environment=environment,
        deerflow_trace_id=deerflow_trace_id,
    )
    trace_metadata.update(
        build_otel_trace_metadata(
            thread_id=thread_id,
            assistant_id=assistant_id,
            model_name=model_name,
            deerflow_trace_id=deerflow_trace_id,
        )
    )
    if not trace_metadata:
        return

    merged_metadata = dict(config.get("metadata") or {})
    for key, value in trace_metadata.items():
        merged_metadata.setdefault(key, value)
    config["metadata"] = merged_metadata
