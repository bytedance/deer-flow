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

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ChatMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from deerflow.models.assistant_payload_replay import restore_assistant_payloads
from deerflow.models.openai_response import GuardedChatOpenAI
from deerflow.models.reasoning_capture import typed_choice_message

_TOOL_SIGNATURES_KEY = "__deerflow_openai_tool_signatures__"


@dataclass
class _CoalescedToolSignature:
    slot: int | None = None
    call_id: str | None = None
    name: str | None = None
    extra_content: dict[str, Any] | None = None
    top_signature: str | None = None
    extra_conflict: bool = False
    top_conflict: bool = False

    @property
    def has_signature(self) -> bool:
        return bool((self.extra_content and not self.extra_conflict) or (self.top_signature and not self.top_conflict))


def _as_non_empty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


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

    call_id = _as_non_empty_str(tc_map.get("id"))
    raw_func = tc_map.get("function")
    func_name = _as_non_empty_str(raw_func.get("name")) if isinstance(raw_func, Mapping) else None

    raw_extra = tc_map.get("extra_content")
    extra_content: dict[str, Any] | None = None
    if isinstance(raw_extra, Mapping) and _extract_google_nested_signature(raw_extra) is not None:
        extra_content = deepcopy(dict(raw_extra))

    top_sig = _as_non_empty_str(tc_map.get("thought_signature")) or _as_non_empty_str(tc_map.get("thoughtSignature"))

    if streaming:
        # Record opening identity (id / name) as well as any signature delta so
        # signatures arriving on a different chunk than id/name still join cleanly.
        if extra_content is None and top_sig is None and call_id is None and func_name is None:
            return None
    else:
        # Still record slot identity alongside signed siblings so positional order stays exact.
        if extra_content is None and top_sig is None and call_id is None and func_name is None:
            return None

    event: dict[str, Any] = {"slot": slot}
    if call_id is not None:
        event["id"] = call_id
    if func_name is not None:
        event["name"] = func_name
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
    call_id = _as_non_empty_str(event.get("id"))
    if record.call_id is None and call_id is not None:
        record.call_id = call_id
    name = _as_non_empty_str(event.get("name"))
    if record.name is None and name is not None:
        record.name = name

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
    active_by_slot: dict[int, _CoalescedToolSignature] = {}

    for event in events:
        if not isinstance(event, Mapping):
            continue
        slot = _as_slot_index(event.get("slot"))
        call_id = _as_non_empty_str(event.get("id"))

        if slot is not None:
            existing = active_by_slot.get(slot)
            if existing is not None and existing.call_id is not None and call_id is not None and existing.call_id != call_id:
                existing = None
            if existing is None:
                existing = _CoalescedToolSignature(slot=slot)
                active_by_slot[slot] = existing
                records.append(existing)
            _merge_event_into_record(existing, event)
            continue

        # Unindexed event (malformed stream chunk without index): only join an
        # existing record when call_id matches uniquely; never guess by position.
        if call_id is not None:
            id_matches = [rec for rec in records if rec.call_id == call_id]
            if len(id_matches) == 1:
                _merge_event_into_record(id_matches[0], event)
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


def _sanitize_chunk_for_super(chunk: dict[str, Any]) -> dict[str, Any]:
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
        if not isinstance(delta, Mapping) or not isinstance(delta.get("tool_calls"), list):
            new_choices.append(choice)
            continue

        raw_tcs = delta["tool_calls"]
        sanitized_tcs: list[Any] = []
        tc_changed = False
        for raw_tc in raw_tcs:
            tc_map = _tool_call_as_mapping(raw_tc)
            if tc_map is None:
                sanitized_tcs.append(raw_tc)
                continue
            has_index = _as_slot_index(tc_map.get("index")) is not None
            raw_func = tc_map.get("function")
            has_func_dict = isinstance(raw_func, Mapping)
            has_func_payload = has_func_dict and (raw_func.get("name") is not None or raw_func.get("arguments") is not None)
            has_id = _as_non_empty_str(tc_map.get("id")) is not None

            if has_index and has_func_dict and (has_func_payload or has_id):
                sanitized_tcs.append(raw_tc)
                continue

            tc_changed = True
            if has_index and (has_id or has_func_payload):
                fixed_tc = dict(tc_map)
                fixed_tc["function"] = dict(raw_func) if has_func_dict else {"name": None, "arguments": None}
                sanitized_tcs.append(fixed_tc)
            # Pure signature/metadata-only delta without id or function payload:
            # omit from super() so LangChain does not fabricate an empty tool call.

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
    """Restore assistant tool-call signatures without drifting across ``ChatMessage(role='assistant')``."""
    assistant_originals: list[BaseMessage] = [msg for msg in original_messages if isinstance(msg, AIMessage) or (isinstance(msg, ChatMessage) and msg.role == "assistant")]
    assistant_payloads = [msg for msg in payload_messages if isinstance(msg, dict) and msg.get("role") == "assistant"]

    if len(assistant_originals) == len(assistant_payloads) and any(not isinstance(msg, AIMessage) for msg in assistant_originals):
        for payload_msg, orig_msg in zip(assistant_payloads, assistant_originals, strict=True):
            if isinstance(orig_msg, AIMessage):
                _restore_tool_call_signatures(payload_msg, orig_msg)
        return

    restore_assistant_payloads(payload_messages, original_messages, _restore_tool_call_signatures)


class PatchedChatOpenAI(GuardedChatOpenAI):
    """ChatOpenAI with ``thought_signature`` preservation for Gemini thinking via OpenAI gateway."""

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

        safe_chunk = _sanitize_chunk_for_super(chunk) if isinstance(chunk, dict) else chunk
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
        if not isinstance(raw_choices, Sequence):
            return result

        patched_generations: list[ChatGeneration] | None = None
        for index, generation in enumerate(result.generations):
            message = generation.message
            if not isinstance(message, AIMessage) or index >= len(raw_choices):
                continue

            raw_tool_calls: Any = None
            if isinstance(response, Mapping):
                choice = raw_choices[index]
                choice_msg = choice.get("message") if isinstance(choice, Mapping) else None
                raw_tool_calls = choice_msg.get("tool_calls") if isinstance(choice_msg, Mapping) else None
            else:
                typed_msg = typed_choice_message(response, index)
                raw_tool_calls = getattr(typed_msg, "tool_calls", None)
                if raw_tool_calls is None and isinstance(typed_msg, Mapping):
                    raw_tool_calls = typed_msg.get("tool_calls")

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

    used_indices: set[int] = set()
    for payload_idx, payload_tc in enumerate(payload_tool_calls):
        if not isinstance(payload_tc, dict):
            continue
        p_id = _as_non_empty_str(payload_tc.get("id"))
        raw_func = payload_tc.get("function")
        p_name = _as_non_empty_str(raw_func.get("name")) if isinstance(raw_func, Mapping) else None

        matched_idx: int | None = None

        if p_id is not None and not _is_synthetic_dangling_id(p_id):
            id_candidates = [idx for idx, rec in enumerate(records) if idx not in used_indices and rec.call_id == p_id]
            if len(id_candidates) == 1:
                rec = records[id_candidates[0]]
                if rec.name is None or p_name is None or rec.name == p_name:
                    matched_idx = id_candidates[0]
            elif len(id_candidates) > 1:
                name_filtered = [idx for idx in id_candidates if records[idx].name is None or p_name is None or records[idx].name == p_name]
                if name_filtered:
                    matched_idx = name_filtered[0]

        if matched_idx is None and payload_idx < len(records) and payload_idx not in used_indices:
            candidate = records[payload_idx]
            ids_compatible = candidate.call_id is None or p_id is None or _is_synthetic_dangling_id(p_id)
            names_compatible = candidate.name is None or p_name is None or candidate.name == p_name
            if candidate.slot is not None and ids_compatible and names_compatible:
                matched_idx = payload_idx

        if matched_idx is None:
            continue

        used_indices.add(matched_idx)
        matched_record = records[matched_idx]
        if matched_record.has_signature:
            _apply_record_to_payload_tool_call(payload_tc, matched_record)
