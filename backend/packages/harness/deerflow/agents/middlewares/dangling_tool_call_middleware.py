"""Middleware to fix dangling tool calls and orphan tool results in message history.

A dangling tool call occurs when an AIMessage contains tool_calls but there are
no corresponding ToolMessages in the history (e.g., due to user interruption or
request cancellation). An orphan ToolMessage occurs when a tool result exists
without a matching AIMessage tool_call (e.g., after summarization/branching
dropped the upstream AIMessage). Both cause strict-provider rejections.

This middleware intercepts the model call to:
- Sanitize malformed tool-call names and arguments before provider serialization
- Insert synthetic ToolMessages with an error indicator for each dangling AIMessage
  tool_call, ensuring correct message ordering
- Drop orphan ToolMessages whose originating tool_call is no longer present in the
  request, preventing strict OpenAI-compatible backends from returning HTTP 400

Note: Uses wrap_model_call instead of before_model to ensure patches are inserted
at the correct positions (immediately after each dangling AIMessage), not appended
to the end of the message list as before_model + add_messages reducer would do.
"""

import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, override

from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.runtime import Runtime

from deerflow.agents.middlewares.model_response import append_visible_text, has_visible_content
from deerflow.agents.middlewares.tool_call_args import sanitize_response_metadata
from deerflow.agents.middlewares.tool_call_metadata import mask_rejected_tool_names
from deerflow.agents.middlewares.tool_transform_meta import append_tool_transform

logger = logging.getLogger(__name__)

# Workaround for issue #2894: malformed write_file calls can carry huge Markdown
# payloads in invalid tool-call args. Keep recovery error details short so the
# synthetic ToolMessage does not echo large or malformed content back to the model.
_MAX_RECOVERY_ERROR_DETAIL_LEN = 500
_UNKNOWN_TOOL_NAME = "unknown_tool"
_CLOSING_TAG = re.compile(r"</[\w.:-]+>")
_EMPTY_TOOL_NAME_ERROR = "Tool call could not be executed because its name was missing or empty."
_INVALID_CALL_ERROR = "The model returned a malformed tool call that could not be executed. Please try again."
_SYNTHETIC_TOOL_CALL_ID_PREFIX = "deerflow_synthetic_tool_call_"

# Middleware producers spell an absent provider ID differently: "" is the canonical
# spelling, but ``str(tool_call.get("id", ""))`` yields "None" once the key is present
# with a null value, and the artifact/deferred/knowledge middlewares fall back to
# "missing_tool_call_id". They all answer the same call, so pairing treats them alike.
_ABSENT_TOOL_CALL_ID_SPELLINGS = frozenset({"None", "missing_tool_call_id"})


def _canonical_tool_call_id(tool_call_id: object) -> object:
    """Return one value for every spelling middleware uses for "this call had no ID"."""
    return "" if _absent_tool_call_id(tool_call_id) else tool_call_id


def _absent_tool_call_id(tool_call_id: object) -> bool:
    """Whether an ID is missing in any spelling: null, blank, or a producer sentinel."""
    if not _valid_tool_call_id(tool_call_id):
        return True
    return isinstance(tool_call_id, str) and tool_call_id in _ABSENT_TOOL_CALL_ID_SPELLINGS


def _same_tool_call_id(left: object, right: object) -> bool:
    return _canonical_tool_call_id(left) == _canonical_tool_call_id(right)


def _valid_tool_name(name: object) -> bool:
    return isinstance(name, str) and bool(name.strip())


def _valid_tool_call_id(tool_call_id: object) -> bool:
    return isinstance(tool_call_id, str) and bool(tool_call_id.strip())


def _tool_call_name(tool_call: dict) -> object:
    """Return a call's declared name, mirroring _message_tool_calls' raw-payload fallback."""
    name = tool_call.get("name")
    if _valid_tool_name(name):
        return name
    function = tool_call.get("function")
    return function.get("name") if isinstance(function, dict) else name


def _names_can_pair(call_name: object, result_name: object) -> bool:
    """Whether a result's name contradicts a call's name.

    Either side may legitimately be missing (the empty-name sibling recovery exists
    for exactly that), and a missing name cannot contradict anything — only two
    usable names that differ rule the pairing out.
    """
    if not _valid_tool_name(call_name) or not _valid_tool_name(result_name):
        return True
    return call_name.strip() == result_name.strip()


def _relabel_tool_call_ids(tool_calls: list, msg_index: int, source: str) -> tuple[list, list[dict], bool]:
    """Replace malformed ids in one tool-call list with stable synthetic ids.

    The id is derived from the call's position so both the pairing pass and the
    model-bound message agree on it without threading state between them.

    Returns the rewritten list, one ``{original, synthetic, name, executable}`` claim
    entry per relabelled call, and whether anything changed. The executable flag
    breaks ties between equally strong name matches.
    """
    relabeled: list = []
    assigned: list[dict] = []
    changed = False
    for position, tool_call in enumerate(tool_calls):
        if not isinstance(tool_call, dict) or _valid_tool_call_id(tool_call.get("id")):
            relabeled.append(tool_call)
            continue
        synthetic = f"{_SYNTHETIC_TOOL_CALL_ID_PREFIX}{msg_index}_{source}_{position}"
        relabeled.append({**tool_call, "id": synthetic})
        changed = True
        name = _tool_call_name(tool_call)
        assigned.append(
            {
                "original": tool_call.get("id"),
                "synthetic": synthetic,
                "name": name.strip() if _valid_tool_name(name) else "",
                "executable": source != "invalid",
            }
        )
    return relabeled, assigned, changed


def _unnamed_result_slots(messages: list, start: int, calls: list[dict]) -> Counter[str] | None:
    """Reserve calls for named results. Only a complete turn can use position to break ties."""
    slots = Counter(call["name"] for call in calls)
    count = 0
    for index in range(start + 1, len(messages)):
        msg = messages[index]
        if getattr(msg, "type", None) == "ai":
            break
        if isinstance(msg, ToolMessage) and _absent_tool_call_id(msg.tool_call_id):
            count += 1
            if _valid_tool_name(msg.name):
                # Match the same way as _claim_synthetic_id: exact name first,
                # then a call with no name. A contradiction breaks alignment.
                name = msg.name.strip()
                key = name if slots[name] else ""
                if not slots[key]:
                    return None
                slots[key] -= 1
    return slots if count == len(calls) else None


def _claim_synthetic_id(open_calls: list[dict], result: ToolMessage, slots: Counter[str] | None) -> str | None:
    """Consume the open malformed call that ``result`` answers, returning its new id.

    Malformed originals are all equally empty, so they cannot identify their own
    result; ``open_calls`` is already scoped to the issuing turn. Within that turn the
    result's name narrows the candidates. An exact name match takes precedence
    over candidates with missing names. Within the same name-match priority,
    executable calls take precedence so an invalid same-name sibling cannot
    steal or block their result (#7821). A persisted ToolMessage can still pair
    with an invalid call (#2894). Among the remaining candidates:

    * one compatible call — its name, or being the turn's only call, identifies it;
    * several compatible calls — position identifies them only when ``slots`` is
      available, i.e. the result and call counts match. Identical parallel calls
      (two ``bash``) are distinguishable by nothing else, and order here is a
      construction guarantee rather than an assumption about the provider: LangGraph's
      ``ToolNode`` builds the results with ``asyncio.gather`` / ``executor.map`` over
      ``tool_calls``, both of which yield in input order however the tools interleave.
      A *missing* result means a call was interrupted — this middleware's own trigger —
      so the surviving results can no longer be trusted to line up with the calls.

    Returning ``None`` leaves the result malformed for the orphan pass to drop, which is
    what an unattributable result gets today — better than inventing a pairing.
    """
    candidates = [position for position, entry in enumerate(open_calls) if _same_tool_call_id(entry["original"], result.tool_call_id) and _names_can_pair(entry["name"], result.name)]
    if _valid_tool_name(result.name):
        exact_matches = [position for position in candidates if _valid_tool_name(open_calls[position]["name"])]
        candidates = exact_matches or candidates
    elif slots is not None:
        # Reserve by name count so identical calls still take their results
        # in storage order even when only the second result has a name.
        candidates = [i for i in candidates if slots[open_calls[i]["name"]] > 0]

    executable_matches = [position for position in candidates if open_calls[position]["executable"]]
    candidates = executable_matches or candidates
    if not candidates or (len(candidates) > 1 and slots is None):
        return None
    call = open_calls.pop(candidates[0])
    if slots is not None and not _valid_tool_name(result.name):
        slots[call["name"]] -= 1
    return call["synthetic"]


def _normalize_tool_name(name: object) -> str:
    return name.strip() if _valid_tool_name(name) else _UNKNOWN_TOOL_NAME


def _has_invalid_tool_name(name: object) -> bool:
    return not _valid_tool_name(name)


def _mask_rejected_result(result: ToolMessage, name: str) -> ToolMessage:
    """Replace a name echoed by tool dispatch, preserving unrelated diagnostics."""
    kwargs = dict(result.additional_kwargs or {})
    append_tool_transform(kwargs, "sanitized", by="DanglingToolCallMiddleware")
    content = result.content
    if isinstance(content, str):
        content = content.replace(name, _UNKNOWN_TOOL_NAME)
    elif isinstance(content, list):
        blocks = []
        for block in content:
            if isinstance(block, str):
                block = block.replace(name, _UNKNOWN_TOOL_NAME)
            elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                block = {**block, "text": block["text"].replace(name, _UNKNOWN_TOOL_NAME)}
            blocks.append(block)
        content = blocks
    return result.model_copy(update={"name": _UNKNOWN_TOOL_NAME, "content": content, "additional_kwargs": kwargs})


def _parse_json_object(value: object) -> dict | None:
    """Parse a JSON-object string, returning None for other inputs."""
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_valid_structured_tool_call(tool_call: object) -> bool:
    return isinstance(tool_call, dict) and "id" in tool_call and "name" in tool_call and "args" in tool_call


def _is_valid_invalid_tool_call(tool_call: object) -> bool:
    return isinstance(tool_call, dict) and "id" in tool_call and "name" in tool_call and "args" in tool_call


def _is_valid_raw_tool_call(raw_tool_call: object) -> bool:
    return isinstance(raw_tool_call, dict) and raw_tool_call.get("type", "function") == "function" and isinstance(raw_tool_call.get("function"), dict)


def _is_json_serializable_dict(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def _normalize_tool_arguments(arguments: object) -> str:
    """Return a JSON-object string safe for OpenAI-compatible replay."""
    if isinstance(arguments, dict):
        try:
            return json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return "{}"
    return arguments if _parse_json_object(arguments) is not None else "{}"


@dataclass
class _IssuedCall:
    """One tool call while results are assigned: where it was issued and the tool it names."""

    index: int
    position: int
    # None when the call named no usable tool, until it accepts a named result.
    name: str | None
    answered: bool = False


class DanglingToolCallMiddleware(AgentMiddleware[AgentState]):
    """Inserts placeholder ToolMessages for dangling tool calls and drops orphan
    ToolMessages (tool results whose originating AIMessage tool_call is gone).

    Scans the message history for:
    - AIMessages whose tool_calls lack corresponding ToolMessages, and injects
      synthetic error responses immediately after the offending AIMessage
    - ToolMessages with no matching AIMessage tool_call (orphans), and drops
      them so strict OpenAI-compatible backends do not reject the request
    """

    @staticmethod
    def _message_tool_calls(msg) -> list[dict]:
        """Return normalized tool calls from structured fields or raw provider payloads.

        LangChain stores malformed provider function calls in ``invalid_tool_calls``.
        They do not execute, but provider adapters may still serialize enough of
        the call id/name back into the next request that strict OpenAI-compatible
        validators expect a matching ToolMessage. Treat them as dangling calls so
        the next model request stays well-formed and the model sees a recoverable
        tool error instead of another provider 400.
        """
        normalized: list[dict] = []

        raw_structured = getattr(msg, "tool_calls", None)
        tool_calls = [tc for tc in raw_structured if _is_valid_structured_tool_call(tc)] if isinstance(raw_structured, list) else []
        for tool_call in tool_calls:
            original_name = tool_call.get("name")
            normalized_call = dict(tool_call)
            normalized_call["name"] = _normalize_tool_name(original_name)
            if _has_invalid_tool_name(original_name):
                normalized_call["invalid_tool_name"] = True
            normalized.append(normalized_call)

        raw_invalid = getattr(msg, "invalid_tool_calls", None)
        invalid_tool_calls = [tc for tc in raw_invalid if _is_valid_invalid_tool_call(tc)] if isinstance(raw_invalid, list) else []

        additional_kwargs = getattr(msg, "additional_kwargs", None)
        raw_tool_calls = additional_kwargs.get("tool_calls") if isinstance(additional_kwargs, dict) else None
        # The raw payload is a fallback serialization of the same calls: the
        # OpenAI serializer reaches for it only once BOTH structured views are
        # empty (mirrors the gating in _normalize_tool_call_ids).  Collecting
        # it while invalid_tool_calls is non-empty would count the same call
        # twice and emit two ToolMessages for one id — the exact duplicate-id
        # shape strict providers reject.
        if not tool_calls and not invalid_tool_calls and isinstance(raw_tool_calls, list):
            for raw_tc in raw_tool_calls:
                if not _is_valid_raw_tool_call(raw_tc):
                    continue

                function = raw_tc["function"]
                name = raw_tc.get("name")
                if not _valid_tool_name(name):
                    name = function.get("name")

                args = raw_tc.get("args", {})
                if not args:
                    parsed_args = _parse_json_object(function.get("arguments"))
                    args = parsed_args if parsed_args is not None else {}

                normalized_call = {
                    "id": raw_tc.get("id"),
                    "name": _normalize_tool_name(name),
                    "args": args if isinstance(args, dict) else {},
                }
                if _has_invalid_tool_name(name):
                    normalized_call["invalid_tool_name"] = True
                normalized.append(normalized_call)

        for invalid_tc in invalid_tool_calls:
            original_name = invalid_tc.get("name")
            normalized_call = {
                "id": invalid_tc.get("id"),
                "name": _normalize_tool_name(original_name),
                "args": {},
                "invalid": True,
                "error": invalid_tc.get("error"),
            }
            if _has_invalid_tool_name(original_name):
                normalized_call["invalid_tool_name"] = True
            normalized.append(normalized_call)

        return normalized

    @staticmethod
    def _synthetic_tool_message_content(tool_call: dict) -> str:
        if tool_call.get("invalid_tool_name"):
            return f"[{_EMPTY_TOOL_NAME_ERROR} Use one of the available tool names when retrying.]"
        if tool_call.get("invalid"):
            name = tool_call.get("name")
            error = tool_call.get("error")
            error_text = error[:_MAX_RECOVERY_ERROR_DETAIL_LEN] if isinstance(error, str) and error else ""
            # Workaround for issue #2894: malformed write_file calls can carry huge Markdown
            # payloads in invalid tool-call args. Keep recovery guidance actionable without
            # echoing large or malformed content back to the model.
            if name == "write_file":
                details = f" Parser error: {error_text}" if error_text else ""
                return (
                    "[write_file failed before execution: the tool-call arguments were not valid JSON, "
                    "so no file was written. This often happens when the model tries to write a very "
                    "large Markdown file in a single tool call, especially when `content` contains "
                    "unescaped quotes, inline JSON, backslashes, or code fences. Do not retry the same "
                    "large `write_file` payload for this artifact; provide the report/content directly "
                    "as normal assistant text in your next response. If a file write is still needed "
                    f"later, split the file into smaller sections instead of one large payload.{details}]"
                )
            if error_text:
                return f"[Tool call could not be executed because its arguments were invalid: {error_text}]"
            return "[Tool call could not be executed because its arguments were invalid.]"
        return "[Tool call was interrupted and did not return a result.]"

    @staticmethod
    def _strip_malformed_tool_calls(messages: list) -> list:
        """Remove malformed tool-call entries and containers before pairing.

        Filtering corrupted entries before ID recovery and pairing guarantees
        they never receive synthetic ToolMessages and any persisted ToolMessage
        pointing at their IDs is dropped as an orphan.
        """
        rewritten: dict[int, object] = {}
        for index, msg in enumerate(messages):
            if getattr(msg, "type", None) != "ai":
                continue

            update: dict[str, Any] = {}

            tool_calls = getattr(msg, "tool_calls", None)
            if tool_calls is not None and not isinstance(tool_calls, list):
                update["tool_calls"] = []
            elif isinstance(tool_calls, list):
                kept_tool_calls = [tc for tc in tool_calls if _is_valid_structured_tool_call(tc)]
                if len(kept_tool_calls) != len(tool_calls):
                    update["tool_calls"] = kept_tool_calls

            invalid_tool_calls = getattr(msg, "invalid_tool_calls", None)
            if invalid_tool_calls is not None and not isinstance(invalid_tool_calls, list):
                update["invalid_tool_calls"] = []
            elif isinstance(invalid_tool_calls, list):
                kept_invalid = [tc for tc in invalid_tool_calls if _is_valid_invalid_tool_call(tc)]
                if len(kept_invalid) != len(invalid_tool_calls):
                    update["invalid_tool_calls"] = kept_invalid

            additional_kwargs = getattr(msg, "additional_kwargs", None)
            if isinstance(additional_kwargs, dict) and "tool_calls" in additional_kwargs:
                raw_tool_calls = additional_kwargs["tool_calls"]
                if not isinstance(raw_tool_calls, list):
                    cleaned_kwargs = dict(additional_kwargs)
                    cleaned_kwargs.pop("tool_calls", None)
                    update["additional_kwargs"] = cleaned_kwargs
                else:
                    kept_raw = [tc for tc in raw_tool_calls if _is_valid_raw_tool_call(tc)]
                    if not kept_raw:
                        cleaned_kwargs = dict(additional_kwargs)
                        cleaned_kwargs.pop("tool_calls", None)
                        update["additional_kwargs"] = cleaned_kwargs
                    elif len(kept_raw) != len(raw_tool_calls):
                        update["additional_kwargs"] = {**additional_kwargs, "tool_calls": kept_raw}

            if update:
                rewritten[index] = msg.model_copy(update=update)

        if not rewritten:
            return messages
        return [rewritten.get(index, msg) for index, msg in enumerate(messages)]

    @staticmethod
    def _sanitize_ai_message_tool_calls(msg):
        """Return an AIMessage with model-bound tool calls safe to serialize."""
        if getattr(msg, "type", None) != "ai":
            return msg

        changed = False
        update: dict = {}

        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls is not None and not isinstance(tool_calls, list):
            update["tool_calls"] = []
            changed = True
        elif isinstance(tool_calls, list) and tool_calls:
            structured_changed = False
            sanitized_tool_calls = []
            for tool_call in tool_calls:
                if not _is_valid_structured_tool_call(tool_call):
                    structured_changed = True
                    continue
                sanitized = dict(tool_call)
                normalized_name = _normalize_tool_name(sanitized.get("name"))
                if sanitized.get("name") != normalized_name:
                    sanitized["name"] = normalized_name
                    structured_changed = True
                if not _is_json_serializable_dict(sanitized.get("args")):
                    sanitized["args"] = {}
                    structured_changed = True
                sanitized_tool_calls.append(sanitized)
            if structured_changed:
                update["tool_calls"] = sanitized_tool_calls
                changed = True

        invalid_tool_calls = getattr(msg, "invalid_tool_calls", None)
        if invalid_tool_calls is not None and not isinstance(invalid_tool_calls, list):
            update["invalid_tool_calls"] = []
            changed = True
        elif isinstance(invalid_tool_calls, list) and invalid_tool_calls:
            invalid_changed = False
            sanitized_invalid_tool_calls = []
            for invalid_tool_call in invalid_tool_calls:
                if not _is_valid_invalid_tool_call(invalid_tool_call):
                    invalid_changed = True
                    continue
                sanitized = dict(invalid_tool_call)
                normalized_name = _normalize_tool_name(sanitized.get("name"))
                normalized_arguments = _normalize_tool_arguments(sanitized.get("args"))
                if sanitized.get("name") != normalized_name:
                    sanitized["name"] = normalized_name
                    invalid_changed = True
                if sanitized.get("args") != normalized_arguments:
                    sanitized["args"] = normalized_arguments
                    invalid_changed = True
                sanitized_invalid_tool_calls.append(sanitized)
            if invalid_changed:
                update["invalid_tool_calls"] = sanitized_invalid_tool_calls
                changed = True

        additional_kwargs = dict(getattr(msg, "additional_kwargs", {}) or {})
        if "tool_calls" in additional_kwargs:
            raw_tool_calls = additional_kwargs["tool_calls"]
            if not isinstance(raw_tool_calls, list):
                additional_kwargs.pop("tool_calls", None)
                update["additional_kwargs"] = additional_kwargs
                changed = True
            else:
                raw_changed = False
                sanitized_raw_tool_calls = []
                for raw_tool_call in raw_tool_calls:
                    if not _is_valid_raw_tool_call(raw_tool_call):
                        raw_changed = True
                        continue

                    sanitized_raw = dict(raw_tool_call)
                    if "type" not in sanitized_raw:
                        sanitized_raw["type"] = "function"
                        raw_changed = True
                    function = sanitized_raw["function"]
                    sanitized_function = dict(function)
                    normalized_name = _normalize_tool_name(sanitized_function.get("name"))
                    normalized_arguments = _normalize_tool_arguments(sanitized_function.get("arguments"))
                    if sanitized_function.get("name") != normalized_name:
                        sanitized_function["name"] = normalized_name
                        raw_changed = True
                    if sanitized_function.get("arguments") != normalized_arguments:
                        sanitized_function["arguments"] = normalized_arguments
                        raw_changed = True
                    if sanitized_function != function:
                        sanitized_raw["function"] = sanitized_function
                    sanitized_raw_tool_calls.append(sanitized_raw)

                if not sanitized_raw_tool_calls:
                    additional_kwargs.pop("tool_calls", None)
                    update["additional_kwargs"] = additional_kwargs
                    changed = True
                elif raw_changed:
                    additional_kwargs["tool_calls"] = sanitized_raw_tool_calls
                    update["additional_kwargs"] = additional_kwargs
                    changed = True

        if not changed:
            return msg
        return msg.model_copy(update=update)

    @staticmethod
    def _normalize_tool_call_ids(messages: list) -> list:
        """Return messages with malformed tool-call ids replaced by synthetic ids.

        A provider that omits a tool-call id parses into a well-formed ``tool_calls``
        entry with an empty/``None`` id. Such an id can never enter the pairing set
        below, so the call's own result is dropped as an orphan and no placeholder
        replaces it — the request then reaches the provider with an empty id and the
        tool result gone. Normalizing ids up front lets the pairing and placeholder
        logic treat the call like any other, mirroring the empty-name recovery.
        """
        rewritten: dict[int, object] = {}
        # Malformed calls from the most recent AIMessage that are still unanswered.
        # Walking in document order and resetting here is what scopes a result to the
        # turn that issued it: a result never answers a call from an earlier turn, so
        # an earlier dangling call must not consume a later turn's result.
        open_calls: list[dict] = []
        slots: Counter[str] | None = None

        for index, msg in enumerate(messages):
            if getattr(msg, "type", None) == "ai":
                update: dict = {}
                assigned: list[dict] = []
                raw_structured = getattr(msg, "tool_calls", None)
                structured = raw_structured if isinstance(raw_structured, list) else []
                additional_kwargs = getattr(msg, "additional_kwargs", None) or {}
                raw_tool_calls = additional_kwargs.get("tool_calls") if isinstance(additional_kwargs, dict) else None

                raw_invalid = getattr(msg, "invalid_tool_calls", None)
                invalid = raw_invalid if isinstance(raw_invalid, list) else []
                sources: list[tuple[str, list, str]] = [
                    ("call", structured, "tool_calls"),
                    ("invalid", invalid, "invalid_tool_calls"),
                ]
                # The raw payload is a fallback view of the same calls, so relabel it only when
                # it is the view actually serialized: the OpenAI serializer reaches for it only
                # once *both* structured views are empty. Minting an id for a shadowed raw view
                # would owe a placeholder to a call the provider never sees, putting an orphan
                # tool result on the wire.
                if not structured and not invalid and isinstance(raw_tool_calls, list):
                    sources.append(("raw", raw_tool_calls, "additional_kwargs"))

                for source, tool_calls, field in sources:
                    relabeled, source_assigned, changed = _relabel_tool_call_ids(tool_calls, index, source)
                    assigned.extend(source_assigned)
                    if not changed:
                        continue
                    update[field] = {**additional_kwargs, "tool_calls": relabeled} if field == "additional_kwargs" else relabeled

                open_calls = assigned
                slots = _unnamed_result_slots(messages, index, assigned) if assigned else None
                if update:
                    rewritten[index] = msg.model_copy(update=update)
                continue

            # Re-point an already-paired result at its call's new id so the pairing
            # below keeps it instead of dropping it as an orphan. Results carrying a
            # producer sentinel are still unpaired — the sentinel is not the call's id.
            if not open_calls or not isinstance(msg, ToolMessage) or not _absent_tool_call_id(msg.tool_call_id):
                continue
            synthetic = _claim_synthetic_id(open_calls, msg, slots)
            if synthetic is not None:
                rewritten[index] = msg.model_copy(update={"tool_call_id": synthetic})

        if not rewritten:
            return messages
        return [rewritten.get(index, msg) for index, msg in enumerate(messages)]

    @staticmethod
    def _result_tool_name(msg: ToolMessage) -> str | None:
        """Return the tool name a result reports, or None when it names no tool."""
        name = getattr(msg, "name", None)
        return name.strip() if _valid_tool_name(name) else None

    @staticmethod
    def _assign_reused_id_results(calls: list[_IssuedCall], stored: list[tuple[int, str | None]]) -> list[tuple[int, _IssuedCall]]:
        """Return (result index, call) pairs for the calls and stored results that share one id.

        A result answers a call issued before it. A result that names its tool
        goes to the most recent turn that issued the id under that name; when that
        turn's calls with the name are all answered, it is a duplicate and answers
        nothing, so it can never fill an interrupted call from an earlier turn. A
        call that named no tool takes the name of the result it accepts, so a
        duplicate of that result is recognized too. A named result that no earlier
        call can own answers the most recent earlier call that named no tool, and
        otherwise waits for the first later call with its name, or one that named
        no tool. Named results are placed first, so a result without a name cannot
        take a slot a named one needs; each then fills the most recent turn that
        still has an unanswered call. Calls of one turn are answered in the order
        they were issued.
        """
        owners: list[tuple[int, _IssuedCall]] = []

        def claim(result_index: int, call: _IssuedCall, result_name: str | None) -> None:
            call.answered = True
            if call.name is None:
                call.name = result_name
            owners.append((result_index, call))

        def first_in_latest_turn(candidates: list[_IssuedCall]) -> _IssuedCall | None:
            if not candidates:
                return None
            turn = max(call.index for call in candidates)
            return next(call for call in candidates if call.index == turn)

        waiting: list[tuple[int, str]] = []
        for result_index, result_name in stored:
            if result_name is None:
                continue
            earlier = [call for call in calls if call.index < result_index]
            named = [call for call in earlier if call.name == result_name]
            if named:
                turn = max(call.index for call in named)
                call = next((call for call in named if call.index == turn and not call.answered), None)
                if call is not None:
                    claim(result_index, call, result_name)
                continue  # Otherwise a duplicate of that turn's answered call.
            call = first_in_latest_turn([call for call in earlier if call.name is None and not call.answered])
            if call is not None:
                claim(result_index, call, result_name)
            else:
                waiting.append((result_index, result_name))

        for result_index, result_name in waiting:
            later = [call for call in calls if call.index > result_index and not call.answered]
            call = next((call for call in later if call.name == result_name), None) or next((call for call in later if call.name is None), None)
            if call is not None:
                claim(result_index, call, result_name)

        for result_index, result_name in stored:
            if result_name is not None:
                continue
            call = first_in_latest_turn([call for call in calls if call.index < result_index and not call.answered])
            if call is None:
                call = next((call for call in calls if call.index > result_index and not call.answered), None)
            if call is not None:
                claim(result_index, call, None)
        return owners

    def _pair_tool_results(self, messages: list) -> tuple[dict[tuple[int, int], ToolMessage], set[int]]:
        """Map each tool call, as (message index, call position), to the result that answers it.

        A tool-call id is unique only within one response: some providers number
        every response's calls from ``call_0``. So results are assigned per id,
        preferring the most recent turn that issued it, and tool names decide
        between turns when different tools reuse the id (see
        ``_assign_reused_id_results``). An interrupted call whose id a later turn
        reused stays unanswered instead of taking that turn's result.

        Ownership is tracked per id, so a result delayed past a later turn that did
        not reuse its id still answers its own call. ``pair_tool_call_results``
        differs in two corners: it pairs only within the most recent AIMessage, so
        it leaves such a delayed result unanswered, and it ignores a result stored
        before its call.

        Returns the pairs and the indexes of the results they use.
        """
        calls_by_id: dict[object, list[_IssuedCall]] = defaultdict(list)
        stored_by_id: dict[object, list[tuple[int, str | None]]] = defaultdict(list)
        for index, msg in enumerate(messages):
            if getattr(msg, "type", None) == "ai":
                for position, tc in enumerate(self._message_tool_calls(msg)):
                    tc_id = tc.get("id")
                    if tc_id:
                        calls_by_id[tc_id].append(_IssuedCall(index, position, None if tc.get("invalid_tool_name") else tc.get("name")))
            elif isinstance(msg, ToolMessage):
                stored_by_id[msg.tool_call_id].append((index, self._result_tool_name(msg)))

        results: dict[tuple[int, int], ToolMessage] = {}
        paired: set[int] = set()
        for call_id, stored in stored_by_id.items():
            for result_index, call in self._assign_reused_id_results(calls_by_id.get(call_id, []), stored):
                results[(call.index, call.position)] = messages[result_index]
                paired.add(result_index)
        return results, paired

    def _build_patched_messages(self, messages: list) -> list | None:
        """Return messages with tool results grouped after their tool-call AIMessage.

        This normalizes model-bound causal order before provider serialization while
        preserving already-valid transcripts unchanged.
        """
        cleaned = self._strip_malformed_tool_calls(messages)
        normalized = self._normalize_tool_call_ids(cleaned)
        results_by_call, paired_results = self._pair_tool_results(normalized)

        patched: list = []
        patch_count = 0
        drop_count = 0
        for index, msg in enumerate(normalized):
            if isinstance(msg, ToolMessage):
                if index in paired_results:
                    continue  # Will be re-emitted after its AIMessage
                # Orphan: no call in the request owns this result. Its call was
                # removed (e.g. by summarization), or the call with its id
                # already has a result. Drop it from the model request so strict
                # providers do not reject it with HTTP 400. Persisted state is
                # untouched; this only affects the single model call.
                drop_count += 1
                continue

            assistant_index = len(patched)
            patched.append(self._sanitize_ai_message_tool_calls(msg))
            if getattr(msg, "type", None) != "ai":
                continue

            # Pair by the original names before masking any rejected calls for replay.
            calls = self._message_tool_calls(msg)
            rejected_names: dict[str, str] = {}
            id_counts = None
            for position, tc in enumerate(calls):
                tc_id = tc.get("id")
                if not tc_id:
                    continue

                existing_tool_msg = results_by_call.get((index, position))
                if existing_tool_msg is not None:
                    if tc.get("invalid_tool_name") and _has_invalid_tool_name(existing_tool_msg.name):
                        existing_tool_msg = existing_tool_msg.model_copy(update={"name": tc["name"]})
                    elif existing_tool_msg.status == "error" and _CLOSING_TAG.search(tc["name"]):
                        # A provider can put argument markup in the name. Replaying it in
                        # both the call and the rejection can prompt the same bad call.
                        if id_counts is None:
                            id_counts = Counter(call.get("id") for call in calls)
                        if id_counts[tc_id] == 1:
                            rejected_names[tc_id] = tc["name"]
                            existing_tool_msg = _mask_rejected_result(existing_tool_msg, tc["name"])
                    patched.append(existing_tool_msg)
                else:
                    patched.append(
                        ToolMessage(
                            content=self._synthetic_tool_message_content(tc),
                            tool_call_id=tc_id,
                            name=tc.get("name", "unknown"),
                            status="error",
                        )
                    )
                    patch_count += 1
            if rejected_names:
                patched[assistant_index] = mask_rejected_tool_names(patched[assistant_index], rejected_names, _UNKNOWN_TOOL_NAME)

        if patched == messages and not drop_count:
            return None
        if drop_count or patch_count:
            logger.warning(
                "DanglingToolCallMiddleware: %d orphan(s) dropped, %d placeholder(s) injected",
                drop_count,
                patch_count,
            )
        # Unchanged messages retain their identity. A copy, move, insertion or
        # deletion ends the reusable prefix. Every later response chains back
        # through the old history, even if its own message was unchanged.
        replay = False
        for index, message in enumerate(patched):
            replay = replay or index >= len(messages) or message is not messages[index]
            patched[index] = sanitize_response_metadata(message, clear_chain_id=replay)
        return patched

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        """Surface invalid calls when the graph has no executable call to route."""
        messages = state.get("messages")
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or last.tool_calls or not last.invalid_tool_calls or has_visible_content(last):
            return None

        # Keep the invalid calls for the next request's synthetic ToolMessages.
        metadata = {
            **last.additional_kwargs,
            **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dangling_tool_call"),
            "deerflow_error_fallback": True,
            "error_reason": "invalid_tool_call",
            "error_detail": _INVALID_CALL_ERROR,
        }
        fallback = last.model_copy(update={"content": append_visible_text(last, _INVALID_CALL_ERROR), "additional_kwargs": metadata})
        return {"messages": [fallback]}

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        return self.after_model(state, runtime)

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        patched = self._build_patched_messages(request.messages)
        if patched is not None:
            request = request.override(messages=patched)
        return handler(request)

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        patched = self._build_patched_messages(request.messages)
        if patched is not None:
            request = request.override(messages=patched)
        return await handler(request)
