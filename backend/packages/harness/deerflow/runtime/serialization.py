"""Canonical serialization for LangChain / LangGraph objects.

Provides a single source of truth for converting LangChain message
objects, Pydantic models, and LangGraph state dicts into plain
JSON-serialisable Python structures.

Consumers: ``deerflow.runtime.runs.worker`` (SSE publishing) and
``app.gateway.routers.threads`` (REST responses).
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from typing import Any

from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY, SHARED_THREAD_SKILL_VIEW_STATE_KEY

#: Middleware-internal channels that are checkpoint bookkeeping, not public
#: state. They stay readable inside the graph but never reach an API response.
_CHECKPOINT_ONLY_CHANNELS = frozenset({"durable_context_snapshot", SHARED_THREAD_SKILL_VIEW_STATE_KEY, SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY})


def serialize_lc_object(obj: Any) -> Any:
    """Recursively serialize a LangChain object to a JSON-serialisable dict.

    Non-finite floats (``NaN`` / ``inf`` / ``-inf``) are normalized to ``None``.
    They are not valid JSON (RFC 8259) and reach this serializer from ordinary
    runtime data — e.g. ``json.loads("1e400")`` yields ``inf`` for a tool parsing
    external JSON, or a provider logprob of ``-inf`` for a zero-probability token.
    Left untouched they break both display paths that share this serializer: the
    SSE wire (``format_sse`` / the Redis bridge encode with the lenient default,
    emitting bare ``NaN`` / ``Infinity`` tokens the ``langgraph-sdk`` / useStream
    decoder rejects) and the REST surface (Starlette's ``JSONResponse`` uses
    ``allow_nan=False`` and raises, turning a thread read into HTTP 500). This is
    a display/wire normalization only; persisted checkpoint state is never routed
    through here.

    Nesting depth is not bounded by the interpreter recursion limit. A value
    nested deeper than ``_RECURSIVE_WALK_DEPTH`` is re-walked from the root with
    an explicit stack, which replaces a reference back to an enclosing
    container (a cycle) and any container nested deeper than
    ``_MAX_NESTING_DEPTH`` with ``None``. Model-authored data such as tool-call
    ``args`` can nest arbitrarily deep; it previously raised ``RecursionError``
    (failing the stream publish) or, inside a ``model_dump()`` result, degraded
    the whole message to its ``str()`` repr.
    """
    try:
        return _serialize_recursive(obj, 0)
    except _NestingTooDeep:
        return _serialize_iterative(obj)


#: Nesting at which the recursive walk hands the value to the iterative one.
#: Ordinary wire payloads (messages, tool calls, state channels) stay well below
#: it, so they keep the cheaper recursive walk.
_RECURSIVE_WALK_DEPTH = 100

#: Maximum nesting of the serialized output; deeper containers become ``None``.
#: This keeps the result encodable by the wire's ``json.dumps`` (whose C
#: recursion guard trips near 10,000 levels) and guarantees termination for an
#: object whose ``model_dump()`` / ``dict()`` keeps building fresh containers.
_MAX_NESTING_DEPTH = 1000


class _NestingTooDeep(Exception):
    """Aborts the recursive walk so the value is re-walked iteratively."""


def _serialize_recursive(obj: Any, depth: int) -> Any:
    if obj is None:
        return None
    # ``bool`` is a subclass of ``int``, so it passes through unchanged here.
    if isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    # Converting an object counts as a level too, so a ``model_dump()`` that
    # returns another object (or itself) cannot recurse without bound.
    if depth >= _RECURSIVE_WALK_DEPTH:
        raise _NestingTooDeep
    if isinstance(obj, dict):
        return {k: _serialize_recursive(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize_recursive(item, depth + 1) for item in obj]
    return _serialize_recursive(_to_plain(obj), depth + 1)


def _serialize_iterative(obj: Any) -> Any:
    """Serialize *obj* with an explicit stack instead of recursion."""
    root, children = _stage(obj)
    if children is None:
        return root
    # A frame is (output container, iterator over its source's (key, child)
    # pairs, source object). Holding the source in its frame keeps it alive for
    # the whole visit, so an id in ``active`` is never reused by a freshly built
    # object (e.g. a ``model_dump()`` result) and misread as a cycle.
    stack = [(root, children, obj)]
    active = {id(obj)}
    while stack:
        container, children, source = stack[-1]
        for key, child in children:
            value, grandchildren = _stage(child)
            if grandchildren is None:
                container[key] = value
            elif id(child) in active or len(stack) >= _MAX_NESTING_DEPTH:
                container[key] = None
            else:
                container[key] = value
                active.add(id(child))
                stack.append((value, grandchildren, child))
                break
        else:
            stack.pop()
            active.discard(id(source))
    return root


def _stage(obj: Any) -> tuple[Any, Iterator[tuple[Any, Any]] | None]:
    """Normalize one level of *obj* for the iterative walk.

    Returns ``(value, None)`` for a leaf, otherwise an empty output container
    and an iterator over the ``(key, child)`` pairs that fill it.
    """
    # Bounded like the nesting: a ``model_dump()`` that keeps returning objects
    # (or itself) ends as ``None`` instead of looping forever.
    for _ in range(_MAX_NESTING_DEPTH):
        if obj is None:
            return None, None
        if isinstance(obj, (str, int)):
            return obj, None
        if isinstance(obj, float):
            return (obj if math.isfinite(obj) else None), None
        if isinstance(obj, dict):
            return {}, iter(obj.items())
        if isinstance(obj, (list, tuple)):
            # Pre-sized so each child is written back by index.
            return [None] * len(obj), enumerate(obj)
        obj = _to_plain(obj)
    return None, None


def _to_plain(obj: Any) -> Any:
    """Return the value to serialize in place of a non-JSON object."""
    # Pydantic v2 — the dump is walked too, so non-finite floats nested in it
    # (e.g. a message's ``response_metadata``) are normalized, not returned raw.
    # Only a failing ``model_dump()`` call falls back: an error while walking
    # its result must not degrade the whole object to its ``str()`` repr.
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump()
        except Exception:
            pass
    # Pydantic v1 / older objects
    if hasattr(obj, "dict"):
        try:
            return obj.dict()
        except Exception:
            pass
    # Interrupt is a __slots__ class — no model_dump/dict/__dict__, so it
    # would reach str() and produce a malformed payload.
    try:
        from langgraph.types import Interrupt
    except ImportError:
        pass
    else:
        if isinstance(obj, Interrupt):
            return {"value": obj.value, "id": getattr(obj, "id", None)}
    # Last resort
    try:
        return str(obj)
    except Exception:
        return repr(obj)


def serialize_channel_values(channel_values: dict[str, Any]) -> dict[str, Any]:
    """Serialize channel values, stripping internal LangGraph keys.

    Only ``__pregel_*`` keys are removed — ``__interrupt__`` is deliberately
    preserved so the LangGraph SDK can detect interrupt events from values
    chunks (see issue #3595). The middleware-owned ``durable_context_snapshot``
    and ``shared_thread_skill_view`` / ``shared_thread_skill_view_revision``
    channels are also removed because they are model/checkpoint state, not
    public API data.
    """
    result: dict[str, Any] = {}
    for key, value in channel_values.items():
        if key.startswith("__pregel_") or key in _CHECKPOINT_ONLY_CHANNELS:
            continue
        result[key] = serialize_lc_object(value)
    return result


def strip_data_url_image_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove ``data:``-scheme ``image_url`` blocks from *hide_from_ui* messages.

    The history and run-wait endpoints return checkpoint-persisted messages to
    the frontend.  ``ViewImageMiddleware`` now keeps its base64 image payloads
    inside the model request, but threads checkpointed by earlier versions still
    hold them in ``hide_from_ui`` human messages — these are internal model
    context and must not be sent over the wire (huge response bodies, no UI
    value).

    Only content blocks of type ``image_url`` whose URL starts with ``data:``
    are stripped.  Text blocks, ``https://`` image URLs, and non-hidden
    messages are left untouched so that message ordering and count are
    preserved.
    """
    result: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            result.append(msg)
            continue

        # Only touch messages explicitly flagged as hidden from the UI.
        additional_kwargs = msg.get("additional_kwargs")
        if not (isinstance(additional_kwargs, dict) and additional_kwargs.get("hide_from_ui") is True):
            result.append(msg)
            continue

        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue

        # Filter out image_url blocks with data: scheme.
        filtered = [block for block in content if not (isinstance(block, dict) and block.get("type") == "image_url" and isinstance(block.get("image_url"), dict) and str(block["image_url"].get("url", "")).startswith("data:"))]
        result.append({**msg, "content": filtered})
    return result


def serialize_channel_values_for_api(channel_values: dict[str, Any]) -> dict[str, Any]:
    """Serialize channel values and strip base64 image data from messages.

    Convenience wrapper combining :func:`serialize_channel_values` with
    :func:`strip_data_url_image_blocks`.  Use this in all REST endpoints
    that return channel values to the frontend so that ``data:``-scheme
    base64 image payloads are never sent over the wire.
    """
    result = serialize_channel_values(channel_values)
    if isinstance(result.get("messages"), list):
        result["messages"] = strip_data_url_image_blocks(result["messages"])
    return result


def serialize_messages_tuple(obj: Any) -> Any:
    """Serialize a messages-mode tuple ``(chunk, metadata)``.

    The metadata dict rides the same wire as the chunk, so it goes through the
    same canonical serializer: a non-finite float in metadata (LangGraph merges
    caller-supplied run metadata, which can carry one) would otherwise reach
    ``format_sse`` / the Redis bridge encode and emit a bare ``NaN`` /
    ``Infinity`` token the SSE decoder rejects. Real LangGraph metadata also
    contains tuples (``langgraph_triggers`` / ``langgraph_path``); they become
    lists here, their JSON wire shape anyway.
    """
    if isinstance(obj, tuple) and len(obj) == 2:
        chunk, metadata = obj
        return [
            serialize_lc_object(chunk),
            serialize_lc_object(metadata) if isinstance(metadata, dict) else {},
        ]
    return serialize_lc_object(obj)


def _serialize_state_frame(frame: Any, state_keys: frozenset[str]) -> Any:
    """Filter only documented state-bearing fields on one public stream frame."""
    if isinstance(frame, (list, tuple)):
        return [_serialize_state_frame(item, state_keys) for item in frame]
    if not isinstance(frame, dict):
        return serialize_lc_object(frame)
    return {key: serialize_channel_values(value) if key in state_keys and isinstance(value, dict) else serialize_lc_object(value) for key, value in frame.items()}


def serialize(obj: Any, *, mode: str = "") -> Any:
    """Serialize LangChain objects with mode-specific handling.

    * ``messages`` — obj is ``(message_chunk, metadata_dict)``
    * ``values`` — obj is the full state dict; ``__pregel_*`` keys stripped and
      base64 ``data:`` image blocks dropped from hide_from_ui messages
    * ``updates``: node state writes have internal channels stripped
    * ``checkpoints`` / ``tasks`` / ``debug``: the same channel filter applies
      only to their documented state-bearing fields, not to nested app data
    * everything else — recursive ``model_dump()`` / ``dict()`` fallback
    """
    if mode == "messages":
        return serialize_messages_tuple(obj)
    if mode == "values":
        # ``values`` snapshots stream the full state to the frontend, so they
        # must drop base64 image payloads the same way the REST endpoints do.
        return serialize_channel_values_for_api(obj) if isinstance(obj, dict) else serialize_lc_object(obj)
    if mode == "updates" and isinstance(obj, dict):
        return {node: serialize_channel_values(update) if isinstance(update, dict) else serialize_lc_object(update) for node, update in obj.items()}
    if mode == "checkpoints":
        return _serialize_state_frame(obj, frozenset({"values", "channel_values"}))
    if mode == "tasks":
        return _serialize_state_frame(obj, frozenset({"input", "result"}))
    if mode == "debug" and isinstance(obj, dict):
        return {key: _serialize_state_frame(value, frozenset({"values", "channel_values", "input", "result"})) if key == "payload" else serialize_lc_object(value) for key, value in obj.items()}
    return serialize_lc_object(obj)
