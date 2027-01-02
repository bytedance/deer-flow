"""Patched ChatOpenAI that preserves thought_signature for Gemini thinking models.

When using Gemini with thinking enabled via an OpenAI-compatible gateway (e.g.
Google AI Studio ``/v1beta/openai/``, Vertex AI OpenAI compatibility, or a
third-party proxy), the API attaches a ``thought_signature`` to tool-call
objects (either nested under ``extra_content.google.thought_signature`` on
Google's official endpoints or at top-level ``thought_signature`` /
``thoughtSignature`` on third-party proxies) and requires that signature to be
echoed back verbatim on every subsequent request.

Standard ``langchain_openai.ChatOpenAI`` parses tool calls into structured
``AIMessage.tool_calls`` / ``AIMessageChunk.tool_call_chunks`` without retaining
provider-specific tool-call fields in ``additional_kwargs``, and serializes only
``id``, ``type``, and ``function`` on outgoing requests. Dropping the signature
causes HTTP 400 ``INVALID_ARGUMENT`` errors on multi-turn tool-calling threads.

This module captures tool-call signature metadata from both non-streaming
responses (``_create_chat_result``) and streaming chunks
(``_convert_chunk_to_generation_chunk``) and restores the original wire
structure onto outgoing Chat Completions payloads in ``_get_request_payload``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ChatMessage
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.utils.json import parse_partial_json

from deerflow.models.assistant_payload_replay import restore_assistant_payloads
from deerflow.models.openai_response import GuardedChatOpenAI
from deerflow.models.response_errors import STREAM_TRUNCATED_METADATA_KEY

_TOOL_SIGNATURES_KEY = "__deerflow_openai_tool_signatures__"
_UNPARSED_ARGS = object()
_UNKNOWN_TOOL_NAME = "unknown_tool"


@dataclass
class _StreamSignatureState:
    # Indexed slots that already supplied function data, even when the delta
    # carried no ID. Late metadata for these slots is forwarded immediately so
    # the call keeps its ID and signature.
    function_slots: set[int] = field(default_factory=set)
    # Indexed metadata-only deltas for a slot whose function has not arrived yet.
    # Released into the first function-bearing delta for that slot and dropped
    # at stream end when the slot never becomes a call.
    pending_metadata: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Function-bearing deltas held back while an earlier slot is still pending
    # metadata, so LangChain sees the calls in slot order.
    held_tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Whether any chunk carried a finish reason. A stream that ends without one
    # while calls are still held is truncated, like any other mid-call EOF.
    saw_finish_reason: bool = False

    def drain_releasable_tool_calls(self, *, flush: bool = False) -> list[dict[str, Any]]:
        """Return held calls that are no longer blocked, in slot order.

        A held slot stays blocked while an earlier slot still waits for its
        function payload. With ``flush`` the pending metadata slots are dropped
        (they never became calls), so every remaining held call is released.
        """
        if flush:
            self.pending_metadata.clear()
        released: list[dict[str, Any]] = []
        while self.held_tool_calls:
            slot = min(self.held_tool_calls)
            if not flush and any(pending < slot for pending in self.pending_metadata):
                break
            released.append(self.held_tool_calls.pop(slot))
        return released


_CURRENT_STREAM_STATE: ContextVar[_StreamSignatureState | None] = ContextVar(
    "_deerflow_patched_openai_stream_state",
    default=None,
)


@dataclass
class _CoalescedToolSignature:
    slot: int | None = None
    call_id: str | None = None
    name: str | None = None
    args_text: str | None = None
    extra_content: dict[str, Any] | None = None
    top_signature: str | None = None
    extra_conflict: bool = False
    top_conflict: bool = False
    streamed: bool = False

    @property
    def has_signature(self) -> bool:
        return bool((self.extra_content and not self.extra_conflict) or (self.top_signature and not self.top_conflict))


def _canonical_args(value: Any) -> Any:
    if value is None:
        return _UNPARSED_ARGS
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return {}
        try:
            # LangChain's non-streaming tool parser accepts control characters
            # inside JSON strings (``strict=False``), so match that leniency.
            return json.loads(stripped, strict=False)
        except (ValueError, RecursionError):
            return value
    return value


def _is_valid_json_object_args(raw_args: str | None) -> bool:
    if raw_args is None:
        return True
    stripped = raw_args.strip()
    if not stripped:
        return True
    try:
        return isinstance(json.loads(stripped, strict=False), dict)
    except (ValueError, RecursionError):
        return False


def _partial_parsed_object_args(raw_args: str | None) -> Any:
    """Parse arguments the way LangChain does for streamed tool-call chunks.

    ``AIMessageChunk`` accepts arguments through ``parse_partial_json``, so a
    streamed call can be a valid ``tool_call`` even when its argument string is
    not strict JSON (but still parses to a dict). Returns the parsed value, or
    ``_UNPARSED_ARGS`` when the string does not parse to an object.
    """
    if raw_args is None:
        return {}
    stripped = raw_args.strip()
    if not stripped:
        return {}
    try:
        parsed = parse_partial_json(stripped, strict=False)
    except (ValueError, RecursionError):
        return _UNPARSED_ARGS
    return parsed if isinstance(parsed, dict) else _UNPARSED_ARGS


def _safe_equal(left: Any, right: Any) -> bool:
    try:
        return bool(left == right)
    except RecursionError:
        return left is right


def _as_non_empty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_call_id(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _normalize_tool_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else _UNKNOWN_TOOL_NAME


def _names_match(rec_name: str | None, target_name: str | None) -> bool:
    norm_rec = _normalize_tool_name(rec_name)
    norm_target = _normalize_tool_name(target_name)
    return norm_rec is None or norm_target is None or norm_rec == norm_target


def _as_slot_index(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _tool_call_as_mapping(tool_call: Any) -> Mapping[str, Any] | None:
    if isinstance(tool_call, Mapping):
        return tool_call
    model_dump = getattr(tool_call, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _extract_google_nested_signature(extra_content: Mapping[str, Any]) -> str | None:
    google = extra_content.get("google")
    if not isinstance(google, Mapping):
        return None
    return _as_non_empty_str(google.get("thought_signature")) or _as_non_empty_str(google.get("thoughtSignature"))


def _extract_single_tool_signature_event(
    tool_call: Any,
    *,
    default_slot: int | None,
    streaming: bool,
) -> dict[str, Any] | None:
    tc_map = _tool_call_as_mapping(tool_call)
    if tc_map is None:
        return None

    slot = _as_slot_index(tc_map.get("index")) if streaming else default_slot
    if not streaming and slot is None:
        slot = _as_slot_index(tc_map.get("index"))

    call_id = _as_call_id(tc_map.get("id"))
    raw_func = tc_map.get("function")
    func_name = _as_non_empty_str(raw_func.get("name")) if isinstance(raw_func, Mapping) else None
    raw_arg_val = raw_func.get("arguments") if isinstance(raw_func, Mapping) else None
    if streaming:
        func_args = _as_non_empty_str(raw_arg_val)
    else:
        func_args = raw_arg_val if isinstance(raw_arg_val, str) else None

    raw_extra = tc_map.get("extra_content")
    extra_content: dict[str, Any] | None = None
    if isinstance(raw_extra, Mapping) and _extract_google_nested_signature(raw_extra) is not None:
        extra_content = deepcopy(dict(raw_extra))

    top_sig = _as_non_empty_str(tc_map.get("thought_signature")) or _as_non_empty_str(tc_map.get("thoughtSignature"))

    if extra_content is None and top_sig is None and call_id is None and func_name is None and func_args is None:
        return None

    event: dict[str, Any] = {"slot": slot}
    if streaming:
        event["stream"] = True
    if call_id is not None:
        event["id"] = call_id
    if func_name is not None:
        event["name"] = func_name
    if func_args is not None:
        event["args"] = func_args
    if extra_content is not None:
        event["extra_content"] = extra_content
    if top_sig is not None:
        event["top_signature"] = top_sig
    return event


def _capture_tool_signature_events(
    raw_tool_calls: Sequence[Any],
    *,
    streaming: bool,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for ordinal, raw_tc in enumerate(raw_tool_calls):
        event = _extract_single_tool_signature_event(
            raw_tc,
            default_slot=None if streaming else ordinal,
            streaming=streaming,
        )
        if event is not None:
            events.append(event)
    if not streaming and not any("extra_content" in e or "top_signature" in e for e in events):
        return []
    return events


def _merge_extra_content(target: _CoalescedToolSignature, incoming: Mapping[str, Any]) -> None:
    if target.extra_conflict:
        return
    incoming_sig = _extract_google_nested_signature(incoming)
    if target.extra_content is None:
        target.extra_content = deepcopy(dict(incoming))
        return

    existing_sig = _extract_google_nested_signature(target.extra_content)
    if existing_sig is not None and incoming_sig is not None and existing_sig != incoming_sig:
        target.extra_conflict = True
        target.extra_content = None
        return

    merged = deepcopy(target.extra_content)
    for key, value in incoming.items():
        if key == "google" and isinstance(value, Mapping) and isinstance(merged.get("google"), Mapping):
            google_merged = dict(merged["google"])
            for g_key, g_val in value.items():
                if g_key in ("thought_signature", "thoughtSignature") and existing_sig is not None:
                    continue
                google_merged[g_key] = deepcopy(g_val)
            merged["google"] = google_merged
        else:
            merged[key] = deepcopy(value)
    target.extra_content = merged


def _merge_event_into_record(record: _CoalescedToolSignature, event: Mapping[str, Any]) -> None:
    is_stream = event.get("stream") is True
    if is_stream:
        record.streamed = True
    call_id = _as_call_id(event.get("id"))
    if record.call_id is None and call_id is not None:
        record.call_id = call_id

    name = _as_non_empty_str(event.get("name"))
    if name is not None:
        if is_stream:
            record.name = name if record.name is None else f"{record.name}{name}"
        elif record.name is None:
            record.name = name

    args_part = event.get("args")
    if isinstance(args_part, str):
        if is_stream:
            if args_part:
                record.args_text = args_part if record.args_text is None else f"{record.args_text}{args_part}"
        elif record.args_text is None:
            record.args_text = args_part

    raw_extra = event.get("extra_content")
    if isinstance(raw_extra, Mapping):
        _merge_extra_content(record, raw_extra)

    top_sig = _as_non_empty_str(event.get("top_signature"))
    if top_sig is not None and not record.top_conflict:
        if record.top_signature is None:
            record.top_signature = top_sig
        elif record.top_signature != top_sig:
            record.top_conflict = True
            record.top_signature = None


def _coalesce_tool_signature_events(events: Sequence[Mapping[str, Any]]) -> list[_CoalescedToolSignature]:
    records: list[_CoalescedToolSignature] = []

    for event in events:
        if not isinstance(event, Mapping):
            continue
        slot = _as_slot_index(event.get("slot"))
        call_id = _as_call_id(event.get("id"))
        ev_has_payload = _as_non_empty_str(event.get("name")) is not None or (isinstance(event.get("args"), str) and bool(event.get("args")))

        if slot is not None:
            existing = None
            if call_id is not None:
                existing = next(
                    (rec for rec in records if rec.slot == slot and rec.call_id == call_id),
                    None,
                )
                if existing is None:
                    id_matches = [rec for rec in records if rec.call_id == call_id]
                    if len(id_matches) == 1 and id_matches[0].slot is None:
                        candidate = id_matches[0]
                        candidate_has_payload = candidate.name is not None or candidate.args_text is not None
                        if not ev_has_payload or not candidate_has_payload:
                            existing = candidate
                            if ev_has_payload:
                                existing.slot = slot
            if existing is None:
                existing = next(
                    (rec for rec in records if rec.slot == slot and (rec.call_id is None or call_id is None or rec.call_id == call_id)),
                    None,
                )
            if existing is None:
                existing = _CoalescedToolSignature(slot=slot)
                records.append(existing)
            _merge_event_into_record(existing, event)
            continue

        # Unindexed event: merge by unique call_id only when at least one side is
        # metadata-only. Complete unindexed function calls survive as distinct
        # calls in LangChain even when they reuse the same ID, so each needs its
        # own record.
        if call_id is not None:
            id_matches = [rec for rec in records if rec.call_id == call_id]
            if len(id_matches) == 1:
                target = id_matches[0]
                target_has_payload = target.name is not None or target.args_text is not None
                if not ev_has_payload or not target_has_payload:
                    _merge_event_into_record(target, event)
                    continue

        unslotted = _CoalescedToolSignature(slot=None)
        _merge_event_into_record(unslotted, event)
        records.append(unslotted)

    return records


def _records_from_legacy_raw_tool_calls(raw_tool_calls: Sequence[Any]) -> list[_CoalescedToolSignature]:
    events: list[dict[str, Any]] = []
    for ordinal, raw_tc in enumerate(raw_tool_calls):
        event = _extract_single_tool_signature_event(raw_tc, default_slot=ordinal, streaming=False)
        if event is not None:
            events.append(event)
    return _coalesce_tool_signature_events(events)


def _merge_deferred_tool_call(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge buffered indexed metadata with a later delta for the same slot.

    Null fields in a metadata-only update never erase a captured value (in
    particular a buffered function payload).
    """
    merged = dict(existing)
    for key, value in incoming.items():
        if key == "extra_content" and isinstance(value, Mapping) and isinstance(merged.get("extra_content"), Mapping):
            extra = dict(merged["extra_content"])
            for e_key, e_value in value.items():
                if e_key == "google" and isinstance(e_value, Mapping) and isinstance(extra.get("google"), Mapping):
                    extra["google"] = {**dict(extra["google"]), **dict(e_value)}
                else:
                    extra[e_key] = e_value
            merged["extra_content"] = extra
        elif key == "function":
            if not isinstance(value, Mapping):
                continue
            if isinstance(merged.get("function"), Mapping):
                function = dict(merged["function"])
                for f_key, f_value in value.items():
                    if f_value is not None:
                        function[f_key] = f_value
                merged["function"] = function
            elif any(f_value is not None for f_value in value.values()):
                merged["function"] = {f_key: f_value for f_key, f_value in value.items() if f_value is not None}
        elif key in ("id", "index"):
            if value not in (None, ""):
                merged[key] = value
        elif value is not None:
            merged[key] = value
    return merged


def _merge_streamed_tool_call(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    """Merge two streamed deltas for the same slot, concatenating function fragments."""
    merged = dict(existing)
    for key, value in incoming.items():
        if key == "function" and isinstance(value, Mapping):
            function = dict(merged["function"]) if isinstance(merged.get("function"), Mapping) else {}
            for f_key, f_value in value.items():
                if f_key in ("name", "arguments"):
                    if isinstance(f_value, str):
                        left = function.get(f_key)
                        function[f_key] = (left if isinstance(left, str) else "") + f_value
                elif f_value is not None:
                    function[f_key] = f_value
            merged["function"] = function
        elif key == "extra_content" and isinstance(value, Mapping) and isinstance(merged.get("extra_content"), Mapping):
            extra = dict(merged["extra_content"])
            for e_key, e_value in value.items():
                if e_key == "google" and isinstance(e_value, Mapping) and isinstance(extra.get("google"), Mapping):
                    extra["google"] = {**dict(extra["google"]), **dict(e_value)}
                else:
                    extra[e_key] = e_value
            merged["extra_content"] = extra
        elif key in ("id", "index"):
            if value not in (None, ""):
                merged[key] = value
        elif value is not None:
            merged[key] = value
    return merged


def _sanitize_chunk_for_super(
    chunk: dict[str, Any],
    *,
    stream_state: _StreamSignatureState | None = None,
) -> dict[str, Any]:
    """Normalize metadata-only or null-function tool_call deltas before LangChain parses them.

    ``langchain_openai`` iterates ``delta["tool_calls"]`` expecting every entry to
    carry an integer ``"index"`` and a dict ``"function"``; a signature-only
    trailing delta without ``"function"`` triggers a ``KeyError`` that drops
    valid sibling tool calls in the same delta, while ``"function": None`` from
    ``model_dump()`` raises ``AttributeError``.
    """
    container = chunk
    nested_key = None
    if not isinstance(chunk.get("choices"), list) and isinstance(chunk.get("chunk"), Mapping):
        nested = chunk["chunk"]
        if isinstance(nested.get("choices"), list):
            container = dict(nested)
            nested_key = "chunk"

    choices = container.get("choices")
    if not isinstance(choices, list) or not choices:
        return chunk

    changed = False
    new_choices: list[Any] = []
    for choice in choices:
        if not isinstance(choice, Mapping):
            new_choices.append(choice)
            continue
        delta = choice.get("delta")
        if not isinstance(delta, Mapping):
            new_choices.append(choice)
            continue

        raw_tcs = delta["tool_calls"] if isinstance(delta.get("tool_calls"), list) else []
        sanitized_tcs: list[Any] = []
        tc_changed = False
        for raw_tc in raw_tcs:
            tc_map = _tool_call_as_mapping(raw_tc)
            if tc_map is None:
                sanitized_tcs.append(raw_tc)
                continue
            raw_index = tc_map.get("index")
            slot_index = _as_slot_index(raw_index)
            has_index = slot_index is not None
            has_valid_or_null_index = "index" in tc_map and (has_index or raw_index is None)
            call_id = _as_call_id(tc_map.get("id"))
            has_id = call_id is not None
            raw_func = tc_map.get("function")
            has_func_dict = isinstance(raw_func, Mapping)
            has_indexed_func_payload = has_func_dict and (raw_func.get("name") is not None or raw_func.get("arguments") is not None)
            has_unindexed_func_payload = has_func_dict and (_as_non_empty_str(raw_func.get("name")) is not None or _as_non_empty_str(raw_func.get("arguments")) is not None)

            if stream_state is not None and slot_index is not None:
                if has_id and not has_indexed_func_payload:
                    # Indexed metadata-only delta (no function payload).
                    if slot_index in stream_state.held_tool_calls:
                        held = _merge_deferred_tool_call(stream_state.held_tool_calls[slot_index], dict(tc_map))
                        held["index"] = slot_index
                        stream_state.held_tool_calls[slot_index] = held
                        tc_changed = True
                        continue
                    if slot_index not in stream_state.function_slots:
                        # The function for this slot may still arrive in a later
                        # delta: hold the metadata so the slot does not become a
                        # phantom call while the ID and signature are kept for
                        # the real call.
                        pending = {k: v for k, v in dict(tc_map).items() if k != "index"}
                        previous = stream_state.pending_metadata.get(slot_index)
                        metadata_only = _merge_deferred_tool_call(previous, pending) if previous is not None else pending
                        metadata_only["index"] = slot_index
                        stream_state.pending_metadata[slot_index] = metadata_only
                        tc_changed = True
                        continue
                    # Late metadata for a slot that already supplied function
                    # data: forward it so the call picks up the ID and signature.
                elif has_indexed_func_payload:
                    stream_state.function_slots.add(slot_index)
                    pending = stream_state.pending_metadata.pop(slot_index, None)
                    previous_held = stream_state.held_tool_calls.pop(slot_index, None)
                    if pending is not None or previous_held is not None:
                        merged_tc: dict[str, Any] = {}
                        for piece in (pending, previous_held, tc_map):
                            if piece is not None:
                                merged_tc = _merge_streamed_tool_call(merged_tc, piece)
                        merged_tc["index"] = slot_index
                        if not isinstance(merged_tc.get("function"), Mapping):
                            merged_tc["function"] = {"name": None, "arguments": None}
                        raw_tc = merged_tc
                        tc_map = merged_tc
                        raw_func = merged_tc["function"]
                        has_func_dict = True
                        has_indexed_func_payload = True
                        has_valid_or_null_index = True
                        call_id = _as_call_id(tc_map.get("id"))
                        has_id = call_id is not None
                        tc_changed = True
                    if any(pending_slot < slot_index for pending_slot in stream_state.pending_metadata):
                        # An earlier slot still waits for its function: hold this
                        # call back so LangChain sees the calls in slot order.
                        held = dict(tc_map)
                        held["index"] = slot_index
                        stream_state.held_tool_calls[slot_index] = held
                        tc_changed = True
                        continue

            should_forward = (has_id or has_indexed_func_payload) if has_index else has_unindexed_func_payload
            if not should_forward:
                # Pure signature/metadata-only delta (including unindexed or
                # post-unindexed id+signature updates with no function payload):
                # omit from super() so LangChain does not fabricate an extra tool call.
                tc_changed = True
                continue

            if has_valid_or_null_index and has_func_dict:
                sanitized_tcs.append(raw_tc)
            else:
                tc_changed = True
                fixed_tc = dict(tc_map)
                fixed_tc["index"] = slot_index
                fixed_tc["function"] = dict(raw_func) if has_func_dict else {"name": None, "arguments": None}
                sanitized_tcs.append(fixed_tc)

        if stream_state is not None:
            # Release held calls only after this delta's own calls so their
            # relative slot order is preserved.
            released = stream_state.drain_releasable_tool_calls()
            if released:
                sanitized_tcs.extend(released)
                tc_changed = True
            if choice.get("finish_reason") is not None:
                # The stream is ending: metadata-only slots never became calls,
                # so drop them and release every held call.
                stream_state.saw_finish_reason = True
                released = stream_state.drain_releasable_tool_calls(flush=True)
                if released:
                    sanitized_tcs.extend(released)
                    tc_changed = True

        if tc_changed:
            changed = True
            new_delta = dict(delta)
            if sanitized_tcs:
                new_delta["tool_calls"] = sanitized_tcs
            else:
                new_delta.pop("tool_calls", None)
            new_choice = dict(choice)
            new_choice["delta"] = new_delta
            new_choices.append(new_choice)
        else:
            new_choices.append(choice)

    if not changed:
        return chunk

    updated_container = dict(container)
    updated_container["choices"] = new_choices
    if nested_key is not None:
        outer = dict(chunk)
        outer[nested_key] = updated_container
        return outer
    return updated_container


def _extract_chunk_choices(chunk: Mapping[str, Any]) -> Sequence[Any]:
    choices = chunk.get("choices")
    if isinstance(choices, Sequence) and not isinstance(choices, (str, bytes)):
        return choices
    nested = chunk.get("chunk")
    if isinstance(nested, Mapping):
        nested_choices = nested.get("choices")
        if isinstance(nested_choices, Sequence) and not isinstance(nested_choices, (str, bytes)):
            return nested_choices
    return ()


def _with_signature_events(
    message: AIMessage | AIMessageChunk,
    events: list[dict[str, Any]],
) -> AIMessage | AIMessageChunk:
    additional_kwargs = dict(message.additional_kwargs)
    existing = additional_kwargs.get(_TOOL_SIGNATURES_KEY)
    if isinstance(existing, list):
        additional_kwargs[_TOOL_SIGNATURES_KEY] = [*existing, *events]
    else:
        additional_kwargs[_TOOL_SIGNATURES_KEY] = list(events)
    return message.model_copy(update={"additional_kwargs": additional_kwargs})


def _is_synthetic_dangling_id(call_id: str | None) -> bool:
    return bool(call_id and call_id.startswith("deerflow_synthetic_tool_call_"))


def _apply_record_to_payload_tool_call(payload_tc: dict[str, Any], record: _CoalescedToolSignature) -> None:
    if record.extra_content and not record.extra_conflict:
        existing_extra = payload_tc.get("extra_content")
        if isinstance(existing_extra, Mapping):
            merged_extra = deepcopy(dict(existing_extra))
            for key, val in record.extra_content.items():
                if key == "google" and isinstance(val, Mapping) and isinstance(merged_extra.get("google"), Mapping):
                    merged_extra["google"] = {**deepcopy(dict(merged_extra["google"])), **deepcopy(dict(val))}
                else:
                    merged_extra[key] = deepcopy(val)
            payload_tc["extra_content"] = merged_extra
        else:
            payload_tc["extra_content"] = deepcopy(record.extra_content)

    if record.top_signature and not record.top_conflict:
        payload_tc["thought_signature"] = record.top_signature


def _restore_assistant_messages(
    payload_messages: Sequence[dict[str, Any]],
    original_messages: Sequence[BaseMessage],
) -> None:
    """Restore assistant tool-call signatures in turn order without drifting across repeated IDs."""
    assistant_originals: list[BaseMessage] = [msg for msg in original_messages if isinstance(msg, AIMessage) or (isinstance(msg, ChatMessage) and msg.role == "assistant")]
    assistant_payloads = [msg for msg in payload_messages if isinstance(msg, dict) and msg.get("role") == "assistant"]

    if len(assistant_originals) == len(assistant_payloads):
        for payload_msg, orig_msg in zip(assistant_payloads, assistant_originals, strict=True):
            if isinstance(orig_msg, AIMessage):
                _restore_tool_call_signatures(payload_msg, orig_msg)
        return

    restore_assistant_payloads(payload_messages, original_messages, _restore_tool_call_signatures)


def _chunk_has_truncation_marker(chunk: ChatGenerationChunk) -> bool:
    message = getattr(chunk, "message", None)
    metadata = getattr(message, "response_metadata", None)
    return isinstance(metadata, dict) and metadata.get(STREAM_TRUNCATED_METADATA_KEY) is True


class PatchedChatOpenAI(GuardedChatOpenAI):
    """ChatOpenAI with ``thought_signature`` preservation for Gemini thinking via OpenAI gateway."""

    def _flush_stream_tool_calls(self, state: _StreamSignatureState, *, saw_truncation_marker: bool) -> list[ChatGenerationChunk]:
        """Emit held tool calls when a stream ends without a finish-reason delta.

        ``OpenAIStreamTruncationMixin`` only sees the chunks forwarded while it
        runs, so calls flushed here after EOF are invisible to its truncation
        guard. When the stream never finished and the guard did not emit its
        marker, emit it here so a truncated reply is still treated as one.
        """
        released = state.drain_releasable_tool_calls(flush=True)
        if not released:
            return []
        tool_call_chunks: list[dict[str, Any]] = []
        for tc in released:
            raw_func = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
            tool_call_chunks.append(
                tool_call_chunk(
                    name=raw_func.get("name"),
                    args=raw_func.get("arguments"),
                    id=_as_call_id(tc.get("id")),
                    index=_as_slot_index(tc.get("index")),
                )
            )
        flushed = [ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=tool_call_chunks))]
        if not state.saw_finish_reason and not saw_truncation_marker:
            flushed.append(ChatGenerationChunk(message=AIMessageChunk(content="", response_metadata={STREAM_TRUNCATED_METADATA_KEY: True})))
        return flushed

    def _stream(self, *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        state = _StreamSignatureState()
        inner = super()._stream(*args, **kwargs)
        saw_truncation_marker = False
        try:
            while True:
                token = _CURRENT_STREAM_STATE.set(state)
                try:
                    try:
                        chunk = next(inner)
                    except StopIteration:
                        break
                finally:
                    _CURRENT_STREAM_STATE.reset(token)
                saw_truncation_marker = saw_truncation_marker or _chunk_has_truncation_marker(chunk)
                yield chunk
            yield from self._flush_stream_tool_calls(state, saw_truncation_marker=saw_truncation_marker)
        finally:
            close = getattr(inner, "close", None)
            if callable(close):
                close()

    async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        state = _StreamSignatureState()
        inner = super()._astream(*args, **kwargs)
        saw_truncation_marker = False
        try:
            while True:
                token = _CURRENT_STREAM_STATE.set(state)
                try:
                    try:
                        chunk = await inner.__anext__()
                    except StopAsyncIteration:
                        break
                finally:
                    _CURRENT_STREAM_STATE.reset(token)
                saw_truncation_marker = saw_truncation_marker or _chunk_has_truncation_marker(chunk)
                yield chunk
            for flushed in self._flush_stream_tool_calls(state, saw_truncation_marker=saw_truncation_marker):
                yield flushed
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                await aclose()

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> ChatGenerationChunk | None:
        choices = _extract_chunk_choices(chunk) if isinstance(chunk, Mapping) else ()
        captured_events: list[dict[str, Any]] = []
        if choices:
            first_choice = choices[0]
            delta = first_choice.get("delta") if isinstance(first_choice, Mapping) else None
            raw_tool_calls = delta.get("tool_calls") if isinstance(delta, Mapping) else None
            if isinstance(raw_tool_calls, Sequence) and not isinstance(raw_tool_calls, (str, bytes)):
                captured_events = _capture_tool_signature_events(raw_tool_calls, streaming=True)

        safe_chunk = _sanitize_chunk_for_super(chunk, stream_state=_CURRENT_STREAM_STATE.get()) if isinstance(chunk, dict) else chunk
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            safe_chunk,
            default_chunk_class,
            base_generation_info,
        )
        if not captured_events:
            return generation_chunk

        if generation_chunk is None:
            return ChatGenerationChunk(
                message=AIMessageChunk(content="", additional_kwargs={_TOOL_SIGNATURES_KEY: captured_events}),
                generation_info=dict(base_generation_info) if base_generation_info else None,
            )

        if isinstance(generation_chunk.message, AIMessageChunk):
            return ChatGenerationChunk(
                message=_with_signature_events(generation_chunk.message, captured_events),
                generation_info=generation_chunk.generation_info,
            )
        return generation_chunk

    def _create_chat_result(
        self,
        response: dict | Any,
        generation_info: dict | None = None,
    ) -> ChatResult:
        result = super()._create_chat_result(response, generation_info=generation_info)
        raw_choices = response.get("choices") if isinstance(response, Mapping) else getattr(response, "choices", None)
        if not isinstance(raw_choices, Sequence) or isinstance(raw_choices, (str, bytes)):
            return result

        patched_generations: list[ChatGeneration] | None = None
        for index, generation in enumerate(result.generations):
            message = generation.message
            if not isinstance(message, AIMessage) or index >= len(raw_choices):
                continue

            choice = raw_choices[index]
            choice_msg = choice.get("message") if isinstance(choice, Mapping) else getattr(choice, "message", None)
            raw_tool_calls = getattr(choice_msg, "tool_calls", None)
            if raw_tool_calls is None and isinstance(choice_msg, Mapping):
                raw_tool_calls = choice_msg.get("tool_calls")

            if not isinstance(raw_tool_calls, Sequence) or isinstance(raw_tool_calls, (str, bytes)):
                continue

            events = _capture_tool_signature_events(raw_tool_calls, streaming=False)
            if not events:
                continue

            if patched_generations is None:
                patched_generations = list(result.generations)
            patched_generations[index] = ChatGeneration(
                message=_with_signature_events(message, events),
                generation_info=generation.generation_info,
            )

        if patched_generations is None:
            return result
        return ChatResult(generations=patched_generations, llm_output=result.llm_output)

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        """Get request payload with ``thought_signature`` preserved on tool-call objects."""
        original_messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return payload

        _restore_assistant_messages(messages, original_messages)
        return payload


def sync_openai_tool_signature_metadata(
    additional_kwargs: dict[str, Any],
    *,
    orig_tool_calls: Sequence[Mapping[str, Any]],
    orig_invalid_tool_calls: Sequence[Mapping[str, Any]],
    retained_tool_calls: Sequence[Mapping[str, Any]],
    matched_orig_indices: Sequence[int | None],
) -> None:
    """Prune and re-slot captured OpenAI tool-call signature metadata to match retained calls."""
    captured_events = additional_kwargs.get(_TOOL_SIGNATURES_KEY)
    if captured_events is None:
        return
    if not isinstance(captured_events, Sequence) or isinstance(captured_events, (str, bytes)):
        additional_kwargs.pop(_TOOL_SIGNATURES_KEY, None)
        return
    if not retained_tool_calls and not orig_invalid_tool_calls:
        additional_kwargs.pop(_TOOL_SIGNATURES_KEY, None)
        return

    records = _coalesce_tool_signature_events(captured_events)
    if not records or not any(rec.has_signature for rec in records):
        additional_kwargs.pop(_TOOL_SIGNATURES_KEY, None)
        return

    def _compatible(rec: _CoalescedToolSignature, tc: Mapping[str, Any]) -> bool:
        tc_id = _as_call_id(tc.get("id"))
        tc_name = _as_non_empty_str(tc.get("name"))
        id_ok = rec.call_id is None or tc_id is None or rec.call_id == tc_id
        name_ok = _names_match(rec.name, tc_name)
        return id_ok and name_ok

    def _exact_id_compatible(rec: _CoalescedToolSignature, tc: Mapping[str, Any]) -> bool:
        tc_id = _as_call_id(tc.get("id"))
        tc_name = _as_non_empty_str(tc.get("name"))
        return rec.call_id == tc_id and _names_match(rec.name, tc_name)

    def _args_match(rec: _CoalescedToolSignature, tc: Mapping[str, Any]) -> bool:
        if rec.args_text is None or "args" not in tc:
            return False
        tc_args = _canonical_args(tc.get("args"))
        if tc_args is _UNPARSED_ARGS:
            return False
        rec_args = _canonical_args(rec.args_text)
        if rec_args is not _UNPARSED_ARGS and _safe_equal(rec_args, tc_args):
            return True
        if rec.streamed:
            # LangChain repairs streamed argument fragments with parse_partial_json,
            # so the call's parsed args may not equal the raw captured text.
            partial = _partial_parsed_object_args(rec.args_text)
            return partial is not _UNPARSED_ARGS and _safe_equal(partial, tc_args)
        return False

    def _invalid_args_match(rec: _CoalescedToolSignature, inv_tc: Mapping[str, Any]) -> bool:
        inv_args = inv_tc.get("args")
        if rec.args_text is not None and isinstance(inv_args, str):
            return rec.args_text == inv_args
        return _args_match(rec, inv_tc)

    def _positional_match(rec: _CoalescedToolSignature, tc: Mapping[str, Any], idx: int) -> bool:
        """Whether a record at position ``idx`` can pair with the call at that position.

        A reordered stream (held calls drained in slot order) presents calls in
        slot order while records keep capture order, so a record whose slot is
        not its list position must be matched by the argument-aware search.
        """
        if rec.slot is not None and rec.slot != idx:
            return False
        if not _compatible(rec, tc):
            return False
        return rec.args_text is None or "args" not in tc or _args_match(rec, tc)

    orig_to_rec: dict[int, int] = {}
    used_rec_for_orig: set[int] = set()
    if not orig_invalid_tool_calls and len(records) == len(orig_tool_calls) and all(_positional_match(records[idx], orig_tool_calls[idx], idx) for idx in range(len(orig_tool_calls))):
        for idx in range(len(orig_tool_calls)):
            orig_to_rec[idx] = idx
            used_rec_for_orig.add(idx)
    else:
        for o_idx, o_tc in enumerate(orig_tool_calls):
            found = next(
                (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and _exact_id_compatible(rec, o_tc) and _args_match(rec, o_tc)),
                None,
            )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and _compatible(rec, o_tc) and _args_match(rec, o_tc)),
                    None,
                )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and rec.slot == o_idx and _exact_id_compatible(rec, o_tc) and _is_valid_json_object_args(rec.args_text)),
                    None,
                )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and _exact_id_compatible(rec, o_tc) and _is_valid_json_object_args(rec.args_text)),
                    None,
                )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and rec.slot == o_idx and _compatible(rec, o_tc) and _is_valid_json_object_args(rec.args_text)),
                    None,
                )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and _compatible(rec, o_tc) and _is_valid_json_object_args(rec.args_text)),
                    None,
                )
            if found is None:
                found = next(
                    (r_idx for r_idx, rec in enumerate(records) if r_idx not in used_rec_for_orig and _compatible(rec, o_tc)),
                    None,
                )
            if found is not None:
                orig_to_rec[o_idx] = found
                used_rec_for_orig.add(found)

    used_records: set[int] = set()
    reserved_records: set[int] = used_rec_for_orig.copy()
    invalid_to_rec: dict[int, int] = {}
    # A surviving invalid call keeps its own record even when a retained valid
    # call replaces a different original call with unmatched arguments: reserve
    # every invalid call's best record before any fallback can claim it.
    for inv_pos, inv_tc in enumerate(orig_invalid_tool_calls):
        inv_idx = next(
            (idx for idx, rec in enumerate(records) if idx not in reserved_records and _compatible(rec, inv_tc) and _invalid_args_match(rec, inv_tc)),
            None,
        )
        if inv_idx is None:
            inv_idx = next(
                (idx for idx, rec in enumerate(records) if idx not in reserved_records and _compatible(rec, inv_tc)),
                None,
            )
        if inv_idx is not None:
            reserved_records.add(inv_idx)
            invalid_to_rec[inv_pos] = inv_idx
    synced_events: list[dict[str, Any]] = []
    for new_slot, r_tc in enumerate(retained_tool_calls):
        o_idx = matched_orig_indices[new_slot] if new_slot < len(matched_orig_indices) else None
        rec_idx = orig_to_rec.get(o_idx) if o_idx is not None else None
        if rec_idx is not None and rec_idx in used_records:
            rec_idx = None
        if rec_idx is None:
            rec_idx = next(
                (idx for idx, rec in enumerate(records) if idx not in used_records and idx not in reserved_records and _compatible(rec, r_tc) and _args_match(rec, r_tc)),
                None,
            )
        if rec_idx is None:
            rec_idx = next(
                (idx for idx, rec in enumerate(records) if idx not in used_records and idx not in reserved_records and _compatible(rec, r_tc)),
                None,
            )

        rec = records[rec_idx] if rec_idx is not None else None
        if rec_idx is not None:
            used_records.add(rec_idx)

        event: dict[str, Any] = {"slot": new_slot}
        if rec is not None and rec.streamed:
            event["stream"] = True
        call_id = _as_call_id(r_tc.get("id")) or (rec.call_id if rec is not None else None)
        name = _as_non_empty_str(r_tc.get("name")) or (rec.name if rec is not None else None)
        if call_id is not None:
            event["id"] = call_id
        if name is not None:
            event["name"] = name
        if rec is not None and rec.args_text is not None:
            event["args"] = rec.args_text
        elif "args" in r_tc and r_tc.get("args") is not None:
            try:
                event["args"] = json.dumps(r_tc["args"]) if not isinstance(r_tc["args"], str) else r_tc["args"]
            except (TypeError, ValueError, RecursionError):
                pass
        if rec is not None and rec.extra_content and not rec.extra_conflict:
            event["extra_content"] = deepcopy(rec.extra_content)
        if rec is not None and rec.top_signature and not rec.top_conflict:
            event["top_signature"] = rec.top_signature
        synced_events.append(event)

    reserved_records = used_records | reserved_records
    for inv_pos, inv_tc in enumerate(orig_invalid_tool_calls):
        inv_idx = invalid_to_rec.get(inv_pos)
        if inv_idx is None or inv_idx in used_records:
            inv_idx = next(
                (idx for idx, rec in enumerate(records) if idx not in reserved_records and _compatible(rec, inv_tc) and _invalid_args_match(rec, inv_tc)),
                None,
            )
        if inv_idx is None:
            inv_idx = next(
                (idx for idx, rec in enumerate(records) if idx not in reserved_records and _compatible(rec, inv_tc)),
                None,
            )
        rec = None
        if inv_idx is not None:
            reserved_records.add(inv_idx)
            used_records.add(inv_idx)
            rec = records[inv_idx]
        inv_slot = len(synced_events)
        inv_event: dict[str, Any] = {"slot": inv_slot}
        if rec is not None and rec.streamed:
            inv_event["stream"] = True
        call_id = _as_call_id(inv_tc.get("id")) or (rec.call_id if rec is not None else None)
        name = _as_non_empty_str(inv_tc.get("name")) or (rec.name if rec is not None else None)
        if call_id is not None:
            inv_event["id"] = call_id
        if name is not None:
            inv_event["name"] = name
        if rec is not None and rec.args_text is not None:
            inv_event["args"] = rec.args_text
        elif isinstance(inv_tc.get("args"), str):
            inv_event["args"] = inv_tc["args"]
        if rec is not None and rec.extra_content and not rec.extra_conflict:
            inv_event["extra_content"] = deepcopy(rec.extra_content)
        if rec is not None and rec.top_signature and not rec.top_conflict:
            inv_event["top_signature"] = rec.top_signature
        synced_events.append(inv_event)

    if any("extra_content" in e or "top_signature" in e for e in synced_events):
        additional_kwargs[_TOOL_SIGNATURES_KEY] = synced_events
    else:
        additional_kwargs.pop(_TOOL_SIGNATURES_KEY, None)


def _record_binding_rank(record: _CoalescedToolSignature) -> tuple[bool, bool]:
    """Prefer a record with an explicit name and captured args over unbound metadata."""
    return (record.name is not None, record.args_text is not None)


def _record_args_match(record: _CoalescedToolSignature, p_args: Any) -> bool:
    """Whether a captured record's args match a payload call's canonical args.

    Records with no captured args text (empty/None arguments on the wire)
    serialize as ``{}``. Streamed records may hold argument fragments that
    LangChain repaired with ``parse_partial_json``, so those compare their
    partial parse too.
    """
    if p_args is _UNPARSED_ARGS:
        return False
    if record.args_text is None:
        return _safe_equal({}, p_args)
    if _safe_equal(_canonical_args(record.args_text), p_args):
        return True
    if record.streamed:
        partial = _partial_parsed_object_args(record.args_text)
        return partial is not _UNPARSED_ARGS and _safe_equal(partial, p_args)
    return False


def _restore_tool_call_signatures(payload_msg: dict, orig_msg: AIMessage) -> None:
    """Re-inject Gemini ``thought_signature`` metadata onto serialized tool calls."""
    payload_tool_calls: list[dict] = payload_msg.get("tool_calls") or []
    if not payload_tool_calls:
        return

    captured_events = orig_msg.additional_kwargs.get(_TOOL_SIGNATURES_KEY)
    records: list[_CoalescedToolSignature] = []
    if isinstance(captured_events, Sequence) and not isinstance(captured_events, (str, bytes)):
        records = _coalesce_tool_signature_events(captured_events)
    if not records:
        legacy_raw = orig_msg.additional_kwargs.get("tool_calls") or []
        if isinstance(legacy_raw, Sequence) and not isinstance(legacy_raw, (str, bytes)):
            records = _records_from_legacy_raw_tool_calls(legacy_raw)

    if not records or not any(rec.has_signature for rec in records):
        return

    assigned: dict[int, int] = {}
    used_indices: set[int] = set()

    # Pass 1: Reserve records that match an explicit (non-synthetic) payload call ID.
    for payload_idx, payload_tc in enumerate(payload_tool_calls):
        if not isinstance(payload_tc, dict):
            continue
        p_id = _as_call_id(payload_tc.get("id"))
        if p_id is None or _is_synthetic_dangling_id(p_id):
            continue
        raw_func = payload_tc.get("function")
        p_name = _as_non_empty_str(raw_func.get("name")) if isinstance(raw_func, Mapping) else None
        p_args = _canonical_args(raw_func.get("arguments")) if isinstance(raw_func, Mapping) else _UNPARSED_ARGS

        id_candidates = [idx for idx, rec in enumerate(records) if idx not in used_indices and rec.call_id == p_id]
        name_filtered = [idx for idx in id_candidates if _names_match(records[idx].name, p_name)]
        matched_idx: int | None = None
        if len(name_filtered) == 1:
            matched_idx = name_filtered[0]
        elif len(name_filtered) > 1:
            if p_args is not _UNPARSED_ARGS:
                args_filtered = [idx for idx in name_filtered if _record_args_match(records[idx], p_args)]
                if args_filtered:
                    matched_idx = max(args_filtered, key=lambda idx: _record_binding_rank(records[idx]))
                else:
                    # Keep valid JSON-object calls apart from malformed raw
                    # arguments when both share the same id and name.
                    is_object_args = isinstance(p_args, dict)
                    kind_filtered = [idx for idx in name_filtered if _is_valid_json_object_args(records[idx].args_text) == is_object_args]
                    if kind_filtered:
                        matched_idx = max(kind_filtered, key=lambda idx: _record_binding_rank(records[idx]))
            if matched_idx is None:
                matched_idx = max(name_filtered, key=lambda idx: _record_binding_rank(records[idx]))

        if matched_idx is not None:
            assigned[payload_idx] = matched_idx
            used_indices.add(matched_idx)

    # Pass 2: Match remaining ID-less / synthetic-ID (or unmatched) calls against
    # unreserved records by name and arguments first, then positional fallback.
    for payload_idx, payload_tc in enumerate(payload_tool_calls):
        if payload_idx in assigned or not isinstance(payload_tc, dict):
            continue
        p_id = _as_call_id(payload_tc.get("id"))
        is_synthetic = _is_synthetic_dangling_id(p_id)
        raw_func = payload_tc.get("function")
        p_name = _as_non_empty_str(raw_func.get("name")) if isinstance(raw_func, Mapping) else None
        p_args = _canonical_args(raw_func.get("arguments")) if isinstance(raw_func, Mapping) else _UNPARSED_ARGS

        eligible: list[int] = []
        for idx, rec in enumerate(records):
            if idx in used_indices:
                continue
            if rec.slot is None and rec.name is None and rec.args_text is None:
                continue
            ids_compatible = rec.call_id is None if is_synthetic else (rec.call_id is None or p_id is None)
            names_compatible = _names_match(rec.name, p_name)
            if ids_compatible and names_compatible:
                eligible.append(idx)

        if not eligible:
            continue

        norm_p_name = _normalize_tool_name(p_name)
        if norm_p_name is not None:
            exact_name = [idx for idx in eligible if _normalize_tool_name(records[idx].name) == norm_p_name]
            if exact_name:
                eligible = exact_name

        matched_idx = None
        if p_args is not _UNPARSED_ARGS:
            args_matches = [idx for idx in eligible if _record_args_match(records[idx], p_args)]
            if args_matches:
                matched_idx = max(args_matches, key=lambda idx: _record_binding_rank(records[idx]))
        if matched_idx is None:
            bound = [idx for idx in eligible if _record_binding_rank(records[idx]) != (False, False)]
            candidates = bound or eligible
            matched_idx = payload_idx if payload_idx in candidates else candidates[0]

        assigned[payload_idx] = matched_idx
        used_indices.add(matched_idx)

    for payload_idx, matched_idx in assigned.items():
        matched_record = records[matched_idx]
        if matched_record.has_signature:
            _apply_record_to_payload_tool_call(payload_tool_calls[payload_idx], matched_record)
