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

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from deerflow.config import get_enabled_tracing_providers
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, resolve_trace_id

# Lazy-imported below to avoid a circular import: ``deerflow.runtime`` eagerly
# imports the run worker, which in turn needs ``deerflow.tracing``.
_DEFAULT_TRACE_NAME = "lead-agent"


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
    """Merge Langfuse trace-attribute metadata into ``config["metadata"]``.

    Shared by the gateway worker (``runtime/runs/worker.py``) and the
    embedded client (``client.py``) so the two paths cannot drift apart.

    Caller-supplied metadata wins via ``setdefault`` — an upstream value
    for e.g. ``langfuse_session_id`` set by the frontend stays untouched.
    The ``config`` dict is mutated in place; the call is a no-op when
    Langfuse is not in the enabled tracing providers.
    """
    langfuse_metadata = build_langfuse_trace_metadata(
        thread_id=thread_id,
        user_id=user_id,
        assistant_id=assistant_id,
        model_name=model_name,
        environment=environment,
        deerflow_trace_id=deerflow_trace_id,
    )
    if not langfuse_metadata:
        return

    merged_metadata = dict(config.get("metadata") or {})
    for key, value in langfuse_metadata.items():
        merged_metadata.setdefault(key, value)
    config["metadata"] = merged_metadata


_LANGFUSE_RESERVED_METADATA_KEYS = frozenset(
    {
        "langfuse_session_id",
        "langfuse_user_id",
        "langfuse_trace_name",
        "langfuse_tags",
        "langfuse_prompt",
    }
)


def load_langfuse_propagator() -> Callable[..., Any] | None:
    """Import and return ``langfuse.propagate_attributes`` when Langfuse is enabled.

    Callers running inside an async event loop can invoke this inside
    ``asyncio.to_thread`` alongside ``create_chat_model`` so importing
    ``langfuse`` never performs synchronous disk I/O on the event loop.
    """
    if "langfuse" not in get_enabled_tracing_providers():
        return None
    from langfuse import propagate_attributes

    return propagate_attributes


@contextmanager
def langfuse_trace_attributes_scope(
    config: Mapping[str, Any] | None,
    *,
    propagator: Callable[..., Any] | None = None,
) -> Iterator[None]:
    """Propagate Langfuse trace-level attributes for standalone non-chain model calls.

    ``langfuse.langchain.CallbackHandler`` only calls ``propagate_attributes``
    from ``on_chain_start(parent_run_id=None)``. Direct ``model.ainvoke`` calls
    fire ``on_chat_model_start`` directly, so without this scope Langfuse keeps
    ``langfuse_user_id`` / ``langfuse_trace_name`` / ``langfuse_tags`` only as
    observation metadata instead of propagating ``user.id``,
    ``langfuse.trace.name``, ``langfuse.trace.tags`` and trace metadata onto the
    exported OpenTelemetry trace.
    """
    if "langfuse" not in get_enabled_tracing_providers() or not config:
        yield
        return

    propagate = propagator if propagator is not None else load_langfuse_propagator()
    if propagate is None:
        yield
        return

    metadata = config.get("metadata")
    meta_dict = metadata if isinstance(metadata, Mapping) else {}

    user_id = meta_dict.get("langfuse_user_id")
    if not isinstance(user_id, str):
        user_id = None

    session_id = meta_dict.get("langfuse_session_id")
    if not isinstance(session_id, str):
        session_id = None

    trace_name = meta_dict.get("langfuse_trace_name")
    if not isinstance(trace_name, str):
        trace_name = None

    tags_list: list[str] = []
    raw_langfuse_tags = meta_dict.get("langfuse_tags")
    if isinstance(raw_langfuse_tags, list):
        for tag in raw_langfuse_tags:
            tag_str = str(tag)
            if tag_str not in tags_list:
                tags_list.append(tag_str)
    raw_config_tags = config.get("tags")
    if isinstance(raw_config_tags, list):
        for tag in raw_config_tags:
            tag_str = str(tag)
            if tag_str not in tags_list:
                tags_list.append(tag_str)

    trace_metadata = {str(k): v for k, v in meta_dict.items() if k not in _LANGFUSE_RESERVED_METADATA_KEYS and isinstance(v, str)}

    with propagate(
        user_id=user_id,
        session_id=session_id,
        trace_name=trace_name,
        tags=tags_list or None,
        metadata=trace_metadata or None,
    ):
        yield
