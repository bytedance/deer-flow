"""Helpers for keeping AIMessage tool-call metadata consistent."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.messages import AIMessage

_OPENAI_TOOL_SIGNATURES_KEY = "__deerflow_openai_tool_signatures__"

# Content block types that provider adapters re-serialize as tool calls,
# mapped to the keys (in priority order) holding the id that pairs with
# ``AIMessage.tool_calls[*]["id"]``. These mirror the content surfaces in
# ``tool_call_args``. Anthropic re-emits a ``tool_use`` block whose id is
# absent from ``tool_calls``; the OpenAI Responses input builder re-emits
# every ``function_call``/``custom_tool_call`` block, whose ``id`` is the
# ``fc_…`` item id and whose ``call_id`` is the tool-call id; Google GenAI
# ``function_call`` blocks carry the tool-call id in ``id``, or none at all;
# LangChain v1 ``tool_call``/``tool_call_chunk`` blocks convert back to any of
# these shapes.
_CONTENT_TOOL_CALL_ID_KEYS: dict[str, tuple[str, ...]] = {
    "tool_use": ("id",),
    "function_call": ("call_id", "id"),
    "custom_tool_call": ("call_id",),
    "tool_call": ("id",),
    "tool_call_chunk": ("id",),
}


def _raw_tool_call_id(raw_tool_call: Any) -> str | None:
    if not isinstance(raw_tool_call, dict):
        return None

    raw_id = raw_tool_call.get("id")
    return raw_id if isinstance(raw_id, str) and raw_id else None


def _content_block_call_id(block: dict[str, Any], id_keys: tuple[str, ...]) -> str | None:
    for key in id_keys:
        value = block.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _tool_call_block_id_keys(block: Any) -> tuple[str, ...] | None:
    block_type = block.get("type") if isinstance(block, dict) else None
    return _CONTENT_TOOL_CALL_ID_KEYS.get(block_type) if isinstance(block_type, str) else None


def mask_rejected_tool_names(message: AIMessage, rejected: dict[str, str], replacement: str) -> AIMessage:
    """Keep provider copies of a rejected name in sync within one assistant turn."""

    def mask(entry: dict, call_id: object) -> dict:
        if isinstance(call_id, str) and call_id in rejected and entry.get("name") == rejected[call_id]:
            return {**entry, "name": replacement}
        return entry

    update = {}
    for field in ("tool_calls", "invalid_tool_calls", "tool_call_chunks"):
        calls = getattr(message, field, None)
        if isinstance(calls, list) and calls:
            update[field] = [mask(call, call.get("id")) if isinstance(call, dict) else call for call in calls]

    raw = (message.additional_kwargs or {}).get("tool_calls")
    if isinstance(raw, list):
        # The caller already removed malformed raw entries before pairing results.
        rewritten = [{**mask(call, call.get("id")), "function": mask(call["function"], call.get("id"))} for call in raw]
        update["additional_kwargs"] = {**message.additional_kwargs, "tool_calls": rewritten}

    if isinstance(message.content, list):
        blocks = []
        for block in message.content:
            keys = _tool_call_block_id_keys(block)
            blocks.append(mask(block, _content_block_call_id(block, keys)) if keys else block)
        update["content"] = blocks
    return message.model_copy(update=update)


def _sync_content_tool_call_blocks(content: Any, retained_calls: list[dict[str, Any]]) -> Any:
    """Drop content tool-call blocks whose call is no longer on the message.

    A block left behind is sent as a tool call with no matching tool result,
    which Anthropic and the OpenAI Responses API reject on every later request
    for the thread. Blocks without an id (Gemini-style ``function_call``) pair
    by name, in order, with the retained calls that no id-bearing block already
    matched. Returns ``content`` itself when no block is dropped.
    """
    if not isinstance(content, list):
        return content

    retained_ids = {call["id"] for call in retained_calls if isinstance(call.get("id"), str) and call["id"]}
    # (block, is a tool-call block, the call id it carries or None when id-less)
    entries: list[tuple[Any, bool, str | None]] = []
    for block in content:
        id_keys = _tool_call_block_id_keys(block)
        entries.append((block, id_keys is not None, _content_block_call_id(block, id_keys) if id_keys is not None else None))
    matched_ids = {call_id for _, _, call_id in entries if call_id in retained_ids}
    idless_budget = Counter(call["name"] for call in retained_calls if isinstance(call.get("name"), str) and not (isinstance(call.get("id"), str) and call["id"] in matched_ids))

    synced: list[Any] = []
    for block, is_tool_call_block, call_id in entries:
        if not is_tool_call_block:
            synced.append(block)
            continue
        if call_id is not None:
            if call_id in retained_ids:
                synced.append(block)
            continue
        name = block.get("name")
        if isinstance(name, str) and idless_budget[name] > 0:
            idless_budget[name] -= 1
            synced.append(block)
    return content if len(synced) == len(content) else synced


def _safe_equal(left: Any, right: Any) -> bool:
    try:
        return bool(left == right)
    except RecursionError:
        return left is right


def _match_retained_tool_call_indices(
    orig_tool_calls: Sequence[Mapping[str, Any]],
    retained_tool_calls: Sequence[Mapping[str, Any]],
) -> list[int | None]:
    """Map each retained tool call to its original occurrence index in ``orig_tool_calls``."""
    used_orig: set[int] = set()
    matched: list[int | None] = [None] * len(retained_tool_calls)

    for r_idx, r_tc in enumerate(retained_tool_calls):
        for o_idx, o_tc in enumerate(orig_tool_calls):
            if o_idx not in used_orig and r_tc is o_tc:
                matched[r_idx] = o_idx
                used_orig.add(o_idx)
                break

    for r_idx, r_tc in enumerate(retained_tool_calls):
        if matched[r_idx] is not None:
            continue
        for o_idx, o_tc in enumerate(orig_tool_calls):
            if o_idx not in used_orig and o_tc.get("id") == r_tc.get("id") and o_tc.get("name") == r_tc.get("name") and _safe_equal(o_tc.get("args"), r_tc.get("args")):
                matched[r_idx] = o_idx
                used_orig.add(o_idx)
                break

    for r_idx, r_tc in enumerate(retained_tool_calls):
        if matched[r_idx] is not None:
            continue
        for o_idx, o_tc in enumerate(orig_tool_calls):
            if o_idx not in used_orig and o_tc.get("id") == r_tc.get("id") and o_tc.get("name") == r_tc.get("name"):
                matched[r_idx] = o_idx
                used_orig.add(o_idx)
                break

    for r_idx, r_tc in enumerate(retained_tool_calls):
        if matched[r_idx] is not None:
            continue
        r_id = r_tc.get("id")
        if isinstance(r_id, str) and r_id:
            for o_idx, o_tc in enumerate(orig_tool_calls):
                if o_idx not in used_orig and o_tc.get("id") == r_id:
                    matched[r_idx] = o_idx
                    used_orig.add(o_idx)
                    break

    return matched


def _sync_raw_additional_tool_calls(
    raw_tool_calls: list[Any],
    *,
    orig_tool_calls: Sequence[Mapping[str, Any]],
    orig_invalid_tool_calls: Sequence[Mapping[str, Any]],
    retained_tool_calls: Sequence[Mapping[str, Any]],
    matched_orig_indices: Sequence[int | None],
    kept_ids: set[str],
) -> list[Any]:
    if not orig_tool_calls:
        return [raw_tc for raw_tc in raw_tool_calls if _raw_tool_call_id(raw_tc) in kept_ids]

    if not orig_invalid_tool_calls and len(raw_tool_calls) == len(orig_tool_calls) and all(_raw_tool_call_id(raw_tool_calls[idx]) == orig_tool_calls[idx].get("id") for idx in range(len(orig_tool_calls))):
        synced: list[Any] = []
        used_raw: set[int] = set()
        for r_idx, r_tc in enumerate(retained_tool_calls):
            o_idx = matched_orig_indices[r_idx] if r_idx < len(matched_orig_indices) else None
            if o_idx is not None and o_idx not in used_raw:
                synced.append(raw_tool_calls[o_idx])
                used_raw.add(o_idx)
                continue
            r_id = r_tc.get("id")
            if isinstance(r_id, str) and r_id:
                fallback_idx = next((idx for idx, raw_tc in enumerate(raw_tool_calls) if idx not in used_raw and _raw_tool_call_id(raw_tc) == r_id), None)
                if fallback_idx is not None:
                    synced.append(raw_tool_calls[fallback_idx])
                    used_raw.add(fallback_idx)
        return synced

    def _raw_args(raw_tc: Any) -> Any:
        func = raw_tc.get("function") if isinstance(raw_tc, Mapping) else None
        raw_arg_str = func.get("arguments") if isinstance(func, Mapping) else None
        if isinstance(raw_arg_str, str):
            stripped = raw_arg_str.strip()
            if not stripped:
                return {}
            try:
                return json.loads(stripped)
            except (ValueError, RecursionError):
                return raw_arg_str
        return None

    def _raw_arg_str(raw_tc: Any) -> str | None:
        func = raw_tc.get("function") if isinstance(raw_tc, Mapping) else None
        raw_arg = func.get("arguments") if isinstance(func, Mapping) else None
        return raw_arg if isinstance(raw_arg, str) else None

    orig_to_raw: dict[int, int] = {}
    used_raw_for_orig: set[int] = set()
    for o_idx, o_tc in enumerate(orig_tool_calls):
        o_id = o_tc.get("id")
        if not (isinstance(o_id, str) and o_id):
            continue
        o_name = o_tc.get("name")
        o_args = o_tc.get("args")
        found_orig = next(
            (
                idx
                for idx, raw_tc in enumerate(raw_tool_calls)
                if idx not in used_raw_for_orig
                and _raw_tool_call_id(raw_tc) == o_id
                and isinstance(raw_tc, Mapping)
                and isinstance(raw_tc.get("function"), Mapping)
                and raw_tc["function"].get("name") == o_name
                and _safe_equal(_raw_args(raw_tc), o_args)
            ),
            None,
        )
        if found_orig is None:
            found_orig = next(
                (idx for idx, raw_tc in enumerate(raw_tool_calls) if idx not in used_raw_for_orig and _raw_tool_call_id(raw_tc) == o_id),
                None,
            )
        if found_orig is not None:
            orig_to_raw[o_idx] = found_orig
            used_raw_for_orig.add(found_orig)

    used_raw: set[int] = set()
    selected_indices: set[int] = set()
    for r_idx, r_tc in enumerate(retained_tool_calls):
        o_idx = matched_orig_indices[r_idx] if r_idx < len(matched_orig_indices) else None
        found = orig_to_raw.get(o_idx) if o_idx is not None else None
        if found is not None and found in used_raw:
            found = None
        r_id = r_tc.get("id")
        if found is None and isinstance(r_id, str) and r_id:
            r_name = r_tc.get("name")
            r_args = r_tc.get("args")
            found = next(
                (
                    idx
                    for idx, raw_tc in enumerate(raw_tool_calls)
                    if idx not in used_raw
                    and _raw_tool_call_id(raw_tc) == r_id
                    and isinstance(raw_tc, Mapping)
                    and isinstance(raw_tc.get("function"), Mapping)
                    and raw_tc["function"].get("name") == r_name
                    and _safe_equal(_raw_args(raw_tc), r_args)
                ),
                None,
            )
            if found is None:
                found = next(
                    (idx for idx, raw_tc in enumerate(raw_tool_calls) if idx not in used_raw and _raw_tool_call_id(raw_tc) == r_id),
                    None,
                )
        if found is not None:
            used_raw.add(found)
            selected_indices.add(found)

    reserved_raw = used_raw | used_raw_for_orig
    for inv_tc in orig_invalid_tool_calls:
        inv_id = inv_tc.get("id")
        if not (isinstance(inv_id, str) and inv_id):
            continue
        inv_name = inv_tc.get("name")
        inv_args = inv_tc.get("args")
        found_inv = next(
            (
                idx
                for idx, raw_tc in enumerate(raw_tool_calls)
                if idx not in reserved_raw
                and _raw_tool_call_id(raw_tc) == inv_id
                and isinstance(raw_tc, Mapping)
                and isinstance(raw_tc.get("function"), Mapping)
                and (inv_name is None or raw_tc["function"].get("name") == inv_name)
                and isinstance(inv_args, str)
                and _raw_arg_str(raw_tc) == inv_args
            ),
            None,
        )
        if found_inv is None:
            found_inv = next(
                (idx for idx, raw_tc in enumerate(raw_tool_calls) if idx not in reserved_raw and _raw_tool_call_id(raw_tc) == inv_id),
                None,
            )
        if found_inv is not None:
            reserved_raw.add(found_inv)
            selected_indices.add(found_inv)

    return [raw_tc for idx, raw_tc in enumerate(raw_tool_calls) if idx in selected_indices]


def clone_ai_message_with_tool_calls(
    message: AIMessage,
    tool_calls: list[dict[str, Any]],
    *,
    content: Any | None = None,
) -> AIMessage:
    """Clone an AIMessage while keeping every provider tool-call surface in sync.

    Besides ``tool_calls``, the raw ``additional_kwargs`` payload and the
    provider tool-call blocks in ``content`` (including a caller-supplied
    ``content``) are trimmed to the retained calls. Blocks for calls still on
    ``invalid_tool_calls`` are kept, because ``DanglingToolCallMiddleware``
    answers those calls with placeholder tool results.
    """
    kept_ids = {tc["id"] for tc in tool_calls if isinstance(tc.get("id"), str) and tc["id"]}
    orig_tool_calls = [tc for tc in (getattr(message, "tool_calls", None) or []) if isinstance(tc, dict)]
    retained_valid = [tc for tc in tool_calls if isinstance(tc, dict)]

    update: dict[str, Any] = {"tool_calls": tool_calls}
    invalid_tool_calls = [tc for tc in (getattr(message, "invalid_tool_calls", None) or []) if isinstance(tc, dict)]
    matched_orig_indices = _match_retained_tool_call_indices(orig_tool_calls, retained_valid)
    source_content = content if content is not None else message.content
    synced_content = _sync_content_tool_call_blocks(source_content, [*tool_calls, *invalid_tool_calls])
    if content is not None or synced_content is not message.content:
        update["content"] = synced_content

    additional_kwargs = dict(getattr(message, "additional_kwargs", {}) or {})
    raw_tool_calls = additional_kwargs.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        synced_raw_tool_calls = _sync_raw_additional_tool_calls(
            raw_tool_calls,
            orig_tool_calls=orig_tool_calls,
            orig_invalid_tool_calls=invalid_tool_calls,
            retained_tool_calls=retained_valid,
            matched_orig_indices=matched_orig_indices,
            kept_ids=kept_ids,
        )
        if synced_raw_tool_calls:
            additional_kwargs["tool_calls"] = synced_raw_tool_calls
        else:
            additional_kwargs.pop("tool_calls", None)

    if _OPENAI_TOOL_SIGNATURES_KEY in additional_kwargs:
        from deerflow.models.patched_openai import sync_openai_tool_signature_metadata

        sync_openai_tool_signature_metadata(
            additional_kwargs,
            orig_tool_calls=orig_tool_calls,
            orig_invalid_tool_calls=invalid_tool_calls,
            retained_tool_calls=retained_valid,
            matched_orig_indices=matched_orig_indices,
        )

    if not tool_calls:
        additional_kwargs.pop("function_call", None)

    update["additional_kwargs"] = additional_kwargs

    response_metadata = dict(getattr(message, "response_metadata", {}) or {})
    if not tool_calls and response_metadata.get("finish_reason") == "tool_calls":
        response_metadata["finish_reason"] = "stop"
    update["response_metadata"] = response_metadata

    return message.model_copy(update=update)
