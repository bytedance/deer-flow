"""Native generateContent compatibility for Gemini."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.genai.types import Content, FunctionDeclaration, Tool
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_google_genai import ChatGoogleGenerativeAI

from deerflow.sandbox.tools import str_replace_tool

_GEMINI_FC_SIGNATURES_KEY = "__gemini_function_call_thought_signatures__"
_INTERNAL_CALL_ID_PREFIX = "__deerflow_gemini_tc_"
_UNPAIRED_RESULT_ID_PREFIX = "__deerflow_gemini_unpaired_tr_"


def _str_replace_declaration() -> Tool:
    # The provider's OpenAPI Schema conversion drops the argument alternatives.
    return Tool(
        function_declarations=[
            FunctionDeclaration(
                name=str_replace_tool.name,
                description=str_replace_tool.description,
                parameters_json_schema=str_replace_tool.tool_call_schema.model_json_schema(),
            ),
        ],
    )


def _is_str_replace_tool(tool: Any) -> bool:
    if tool is str_replace_tool:
        return True
    if not isinstance(tool, dict):
        return False
    function = tool.get("function")
    name = tool.get("name")
    if not isinstance(name, str) and isinstance(function, dict):
        name = function.get("name")
    return name == str_replace_tool.name


@dataclass
class _IssuedCall:
    index: int
    internal_id: str
    name: str | None
    answered: bool = False


def _clean_tool_name(name: object) -> str | None:
    if not isinstance(name, str):
        return None
    stripped = name.strip()
    return stripped or None


def _needs_tool_call_isolation(messages: Sequence[BaseMessage]) -> bool:
    seen_calls: dict[str, str | None] = {}
    seen_results: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or ():
                call_id = call.get("id") if isinstance(call, Mapping) else None
                if not isinstance(call_id, str):
                    continue
                if not call_id or call_id in seen_calls or call_id in seen_results:
                    return True
                seen_calls[call_id] = _clean_tool_name(call.get("name"))
        elif isinstance(message, ToolMessage):
            tc_id = message.tool_call_id
            if not isinstance(tc_id, str):
                continue
            if not tc_id or tc_id in seen_results or tc_id not in seen_calls:
                return True
            call_name = seen_calls[tc_id]
            result_name = _clean_tool_name(message.name)
            if call_name is not None and result_name is not None and call_name != result_name:
                return True
            seen_results.add(tc_id)
    return False


def _assign_reused_id_results(
    calls: list[_IssuedCall],
    stored: list[tuple[int, str | None]],
) -> dict[int, _IssuedCall]:
    """Pair stored tool results with call occurrences sharing one original ID.

    Mirrors ``DanglingToolCallMiddleware._assign_reused_id_results`` so direct
    native Gemini requests and middleware-preprocessed histories resolve reused
    IDs identically: named results prefer the most recent preceding turn that
    issued the ID under that tool name (without backfilling earlier interrupted
    same-tool turns once that latest turn is answered, and without consuming
    differently named open slots), while unnamed results run afterward so they
    cannot take slots needed by named results.
    """
    owners: dict[int, _IssuedCall] = {}

    def claim(result_index: int, call: _IssuedCall, result_name: str | None) -> None:
        call.answered = True
        if call.name is None:
            call.name = result_name
        owners[result_index] = call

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
            continue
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


def _isolate_tool_call_occurrences(
    messages: list[BaseMessage],
) -> tuple[list[BaseMessage], dict[str, str]]:
    """Scope tool-call/result IDs per occurrence so reused IDs pair with their own turn.

    ``ChatGoogleGenerativeAI`` scans all ``ToolMessage``s from the beginning of
    the transcript on every ``AIMessage`` without consuming matched entries, so
    when a later turn reuses an ID such as ``call_0`` it silently replays the
    first turn's tool output (or attaches a later turn's output to an earlier
    interrupted call). Rewriting copies with unique internal IDs keeps each
    turn's ``FunctionResponse`` and thought signature paired while leaving
    caller-owned messages untouched.
    """
    if not _needs_tool_call_isolation(messages):
        return messages, {}

    isolated_by_index: dict[int, BaseMessage] = {}
    original_ids: dict[str, str] = {}
    calls_by_id: dict[str, list[_IssuedCall]] = defaultdict(list)
    stored_by_id: dict[str, list[tuple[int, str | None]]] = defaultdict(list)
    occurrence = 0

    for msg_index, message in enumerate(messages):
        if isinstance(message, AIMessage) and message.tool_calls:
            first_internal_for_id: dict[str, str] = {}
            rewritten_calls: list[Any] = []
            changed = False
            for call in message.tool_calls:
                if not isinstance(call, Mapping) or not isinstance(call.get("id"), str):
                    rewritten_calls.append(call)
                    continue
                orig_id = call["id"]
                internal_id = f"{_INTERNAL_CALL_ID_PREFIX}{occurrence}__"
                occurrence += 1
                original_ids[internal_id] = orig_id
                first_internal_for_id.setdefault(orig_id, internal_id)
                calls_by_id[orig_id].append(_IssuedCall(msg_index, internal_id, _clean_tool_name(call.get("name"))))
                rewritten_calls.append({**call, "id": internal_id})
                changed = True

            if not changed:
                continue

            update: dict[str, Any] = {"tool_calls": rewritten_calls}
            raw_sigs = message.additional_kwargs.get(_GEMINI_FC_SIGNATURES_KEY)
            if isinstance(raw_sigs, Mapping) and first_internal_for_id:
                patched_sigs = dict(raw_sigs)
                for orig_id, internal_id in first_internal_for_id.items():
                    if orig_id in raw_sigs:
                        patched_sigs[internal_id] = raw_sigs[orig_id]
                update["additional_kwargs"] = {
                    **message.additional_kwargs,
                    _GEMINI_FC_SIGNATURES_KEY: patched_sigs,
                }
            isolated_by_index[msg_index] = message.model_copy(update=update)
        elif isinstance(message, ToolMessage) and isinstance(message.tool_call_id, str):
            stored_by_id[message.tool_call_id].append((msg_index, _clean_tool_name(message.name)))

    for call_id, stored in stored_by_id.items():
        calls = calls_by_id.get(call_id)
        if not calls:
            continue
        owners = _assign_reused_id_results(calls, stored)
        for result_index, _ in stored:
            matched_call = owners.get(result_index)
            target_id = matched_call.internal_id if matched_call is not None else f"{_UNPAIRED_RESULT_ID_PREFIX}{result_index}__"
            isolated_by_index[result_index] = messages[result_index].model_copy(update={"tool_call_id": target_id})

    isolated = [isolated_by_index.get(idx, message) for idx, message in enumerate(messages)]
    return isolated, original_ids


def _restore_tool_call_ids(
    messages: list[BaseMessage],
    contents: list[Content],
    original_ids: Mapping[str, str] | None = None,
) -> None:
    # LangChain emits one model Content per AIMessage. It groups the matching
    # ToolMessages into the following user Content, in tool-result arrival order.
    id_map = original_ids or {}
    model_turns = ((index, content) for index, content in enumerate(contents) if content.role == "model")
    ai_messages = (message for message in messages if isinstance(message, AIMessage))
    result_order: dict[str, int] = {}
    for message in messages:
        if isinstance(message, ToolMessage):
            # LangChain consumes only the first result for each ID.
            result_order.setdefault(message.tool_call_id, len(result_order))
    for message, (index, content) in zip(ai_messages, model_turns, strict=True):
        if not message.tool_calls:
            continue
        calls = (part.function_call for part in content.parts or [] if part.function_call is not None)
        for call, tool_call in zip(calls, message.tool_calls, strict=True):
            raw_id = tool_call["id"]
            call.id = id_map.get(raw_id, raw_id)

        result_names = {call["id"]: call["name"] for call in message.tool_calls if call["id"] in result_order}
        if result_names:
            responses = (part.function_response for part in contents[index + 1].parts or [] if part.function_response is not None)
            for response, call_id in zip(responses, sorted(result_names, key=result_order.__getitem__), strict=True):
                response.id = id_map.get(call_id, call_id)
                response.name = result_names[call_id] or response.name


class GeminiChatModel(ChatGoogleGenerativeAI):
    def bind_tools(self, tools: Sequence[Any], tool_config=None, *, tool_choice=None, **kwargs: Any):
        if not any(_is_str_replace_tool(tool) for tool in tools):
            return super().bind_tools(tools, tool_config, tool_choice=tool_choice, **kwargs)

        other_tools = [tool for tool in tools if not _is_str_replace_tool(tool)]
        binding = super().bind_tools(other_tools, tool_config, tool_choice=tool_choice, **kwargs)
        # Bind the native Tool object after LangChain formats the other tools.
        return binding.bind(tools=[*binding.kwargs["tools"], _str_replace_declaration()])

    def _format_tools(self, tools=None, functions=None):
        if tools and any(_is_str_replace_tool(tool) for tool in tools):
            tools = [_str_replace_declaration() if _is_str_replace_tool(tool) else tool for tool in tools]
        return super()._format_tools(tools, functions)

    def _prepare_request_with_isolated_tool_calls(self, messages: list[BaseMessage], **kwargs: Any) -> tuple[dict[str, Any], list[BaseMessage], dict[str, str]]:
        isolated_messages, original_ids = _isolate_tool_call_occurrences(messages)
        request = super()._prepare_request(isolated_messages, **kwargs)
        return request, isolated_messages, original_ids

    def _prepare_request(self, messages: list[BaseMessage], **kwargs: Any) -> dict[str, Any]:
        request, _, _ = self._prepare_request_with_isolated_tool_calls(messages, **kwargs)
        return request


class Gemini38FlashChatModel(GeminiChatModel):
    def _prepare_request(self, messages: list[BaseMessage], **kwargs: Any) -> dict[str, Any]:
        request, isolated_messages, original_ids = self._prepare_request_with_isolated_tool_calls(messages, **kwargs)
        config = request["config"]
        config.candidate_count = config.temperature = config.top_p = config.top_k = None
        _restore_tool_call_ids(isolated_messages, request["contents"], original_ids)
        return request
