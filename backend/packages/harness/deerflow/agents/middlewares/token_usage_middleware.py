"""Middleware for logging token usage and annotating step attribution."""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.todo import Todo
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.runtime import Runtime

from deerflow.agents.middlewares.durable_context_middleware import is_durable_context_data
from deerflow.agents.middlewares.todo_middleware import is_todo_reminder_message
from deerflow.subagents.status_contract import SUBAGENT_TOKEN_USAGE_KEY, normalize_token_usage

logger = logging.getLogger(__name__)

TOKEN_USAGE_ATTRIBUTION_KEY = "token_usage_attribution"
SUBAGENT_TOKEN_USAGE_ATTRIBUTED_KEY = "subagent_token_usage_attributed"


def _string_arg(value: Any) -> str | None:
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    return None


def _normalize_todos(value: Any) -> list[Todo]:
    if not isinstance(value, list):
        return []

    normalized: list[Todo] = []
    for item in value:
        if not isinstance(item, dict):
            continue

        todo: Todo = {}
        content = _string_arg(item.get("content"))
        status = item.get("status")

        if content is not None:
            todo["content"] = content
        if isinstance(status, str) and status in {"pending", "in_progress", "completed", "blocked", "waiting"}:
            todo["status"] = status

        normalized.append(todo)

    return normalized


def _todo_action_kind(previous: Todo | None, current: Todo) -> str:
    status = current.get("status")
    previous_content = previous.get("content") if previous else None
    current_content = current.get("content")

    if previous is None:
        if status == "completed":
            return "todo_complete"
        if status == "in_progress":
            return "todo_start"
        return "todo_update"

    if previous_content != current_content:
        return "todo_update"

    if status == "completed":
        return "todo_complete"
    if status == "in_progress":
        return "todo_start"
    return "todo_update"


def _build_todo_actions(previous_todos: list[Todo], next_todos: list[Todo]) -> list[dict[str, Any]]:
    # This is the single source of truth for precise write_todos token
    # attribution. The frontend intentionally falls back to a generic
    # "Update to-do list" label when this metadata is missing or malformed.
    previous_by_content: dict[str, list[tuple[int, Todo]]] = defaultdict(list)
    matched_previous_indices: set[int] = set()

    for index, todo in enumerate(previous_todos):
        content = todo.get("content")
        if isinstance(content, str) and content:
            previous_by_content[content].append((index, todo))

    actions: list[dict[str, Any]] = []

    for index, todo in enumerate(next_todos):
        content = todo.get("content")
        if not isinstance(content, str) or not content:
            continue

        previous_match: Todo | None = None
        content_matches = previous_by_content.get(content)
        if content_matches:
            while content_matches and content_matches[0][0] in matched_previous_indices:
                content_matches.pop(0)
            if content_matches:
                previous_index, previous_match = content_matches.pop(0)
                matched_previous_indices.add(previous_index)

        if previous_match is None and content not in previous_by_content and index < len(previous_todos) and index not in matched_previous_indices:
            previous_match = previous_todos[index]
            matched_previous_indices.add(index)

        if previous_match is not None:
            previous_content = previous_match.get("content")
            previous_status = previous_match.get("status")
            if previous_content == content and previous_status == todo.get("status"):
                continue

        actions.append(
            {
                "kind": _todo_action_kind(previous_match, todo),
                "content": content,
            }
        )

    for index, todo in enumerate(previous_todos):
        if index in matched_previous_indices:
            continue

        content = todo.get("content")
        if not isinstance(content, str) or not content:
            continue

        actions.append(
            {
                "kind": "todo_remove",
                "content": content,
            }
        )

    return actions


def _describe_tool_call(tool_call: dict[str, Any], todos: list[Todo]) -> list[dict[str, Any]]:
    name = _string_arg(tool_call.get("name")) or "unknown"
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    tool_call_id = _string_arg(tool_call.get("id"))

    if name == "write_todos":
        next_todos = _normalize_todos(args.get("todos"))
        actions = _build_todo_actions(todos, next_todos)
        if not actions:
            return [
                {
                    "kind": "tool",
                    "tool_name": name,
                    "tool_call_id": tool_call_id,
                }
            ]
        return [
            {
                **action,
                "tool_call_id": tool_call_id,
            }
            for action in actions
        ]

    if name == "task":
        return [
            {
                "kind": "subagent",
                "description": _string_arg(args.get("description")),
                "subagent_type": _string_arg(args.get("subagent_type")),
                "tool_call_id": tool_call_id,
            }
        ]

    if name in {"web_search", "image_search"}:
        query = _string_arg(args.get("query"))
        return [
            {
                "kind": "search",
                "tool_name": name,
                "query": query,
                "tool_call_id": tool_call_id,
            }
        ]

    if name == "present_files":
        return [
            {
                "kind": "present_files",
                "tool_call_id": tool_call_id,
            }
        ]

    if name == "ask_clarification":
        return [
            {
                "kind": "clarification",
                "tool_call_id": tool_call_id,
            }
        ]

    return [
        {
            "kind": "tool",
            "tool_name": name,
            "description": _string_arg(args.get("description")),
            "tool_call_id": tool_call_id,
        }
    ]


def _infer_step_kind(message: AIMessage, actions: list[dict[str, Any]]) -> str:
    if actions:
        first_kind = actions[0].get("kind")
        if len(actions) == 1 and first_kind in {"todo_start", "todo_complete", "todo_update", "todo_remove"}:
            return "todo_update"
        if len(actions) == 1 and first_kind == "subagent":
            return "subagent_dispatch"
        return "tool_batch"

    if message.content:
        return "final_answer"
    return "thinking"


def _has_tool_call(message: AIMessage, tool_call_id: str) -> bool:
    """Return True if the AIMessage contains a tool_call with the given id."""
    for tc in message.tool_calls or []:
        if isinstance(tc, dict):
            if tc.get("id") == tool_call_id:
                return True
        elif hasattr(tc, "id") and tc.id == tool_call_id:
            return True
    return False


def _subagent_usage_from_tool_message(message: ToolMessage) -> dict[str, int] | None:
    """Read validated subagent usage from the current run's message state."""
    additional_kwargs = getattr(message, "additional_kwargs", None)
    if not isinstance(additional_kwargs, dict):
        return None
    if additional_kwargs.get(SUBAGENT_TOKEN_USAGE_ATTRIBUTED_KEY) is True:
        return None
    return normalize_token_usage(additional_kwargs.get(SUBAGENT_TOKEN_USAGE_KEY))


def _build_attribution(message: AIMessage, todos: Any) -> dict[str, Any]:
    tool_calls = getattr(message, "tool_calls", None) or []
    actions: list[dict[str, Any]] = []
    # ``todos`` is the stored channel value: checkpoint writes and direct
    # integrations can Overwrite it with any shape, so normalize it before
    # reading entries instead of trusting the write_todos shape.
    current_todos = _normalize_todos(todos)

    for raw_tool_call in tool_calls:
        if not isinstance(raw_tool_call, dict):
            continue

        described_actions = _describe_tool_call(raw_tool_call, current_todos)
        actions.extend(described_actions)

        if raw_tool_call.get("name") == "write_todos":
            args = raw_tool_call.get("args") if isinstance(raw_tool_call.get("args"), dict) else {}
            current_todos = _normalize_todos(args.get("todos"))

    tool_call_ids: list[str] = []
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            continue

        tool_call_id = _string_arg(tool_call.get("id"))
        if tool_call_id is not None:
            tool_call_ids.append(tool_call_id)

    return {
        # Schema changes should remain additive where possible so older
        # frontends can ignore unknown fields and fall back safely.
        "version": 1,
        "kind": _infer_step_kind(message, actions),
        "shared_attribution": len(actions) > 1,
        "tool_call_ids": tool_call_ids,
        "actions": actions,
    }


def _add_subagent_usage(message: AIMessage, usage: dict[str, int]) -> AIMessage:
    previous = message.usage_metadata or {}
    merged = {
        **previous,
        "input_tokens": previous.get("input_tokens", 0) + usage["input_tokens"],
        "output_tokens": previous.get("output_tokens", 0) + usage["output_tokens"],
        "total_tokens": previous.get("total_tokens", 0) + usage["total_tokens"],
    }
    return message.model_copy(update={"usage_metadata": merged})


DeferredSubagentUsage = tuple[str, dict[str, int]] | tuple[str, dict[str, int], str | None] | tuple[str, dict[str, int], str | None, str | None]


def _find_dispatch_for_tool_result_id(messages: list[Any], result_id: str, tool_call_id: str, *, require_unscoped: bool = False) -> int | None:
    """Find the AIMessage that issued the ToolMessage identified by *result_id*."""
    for idx in range(len(messages) - 1, -1, -1):
        message = messages[idx]
        if isinstance(message, ToolMessage) and message.id == result_id and message.tool_call_id == tool_call_id:
            for dispatch_idx in range(idx - 1, -1, -1):
                candidate = messages[dispatch_idx]
                if isinstance(candidate, AIMessage) and _has_tool_call(candidate, tool_call_id):
                    if require_unscoped and candidate.id:
                        continue
                    return dispatch_idx
            return None
    return None


def attribute_deferred_subagent_usage(messages: list[Any], deferred: list[DeferredSubagentUsage]) -> list[AIMessage]:
    """Return AIMessage copies carrying usage of subagents that outlived their ToolMessage.

    A steered task's pending ToolMessage is no longer next to the latest
    AIMessage and its receipt is a HumanMessage, so the terminal-message walk
    below cannot see this usage. The caller owns delivering each entry once.
    """
    updates: dict[int, AIMessage] = {}
    indexes = [idx for idx in range(len(messages) - 1, -1, -1) if isinstance(messages[idx], AIMessage)]
    for entry in deferred:
        if len(entry) == 4:
            tool_call_id, usage, dispatch_message_id, result_id = entry
            scoped = True
        elif len(entry) == 3:
            tool_call_id, usage, dispatch_message_id = entry
            result_id = None
            scoped = True
        else:
            tool_call_id, usage = entry
            dispatch_message_id = None
            result_id = None
            scoped = False
        target = None
        if dispatch_message_id:
            target = next(
                (idx for idx in indexes if messages[idx].id == dispatch_message_id and _has_tool_call(messages[idx], tool_call_id)),
                None,
            )
        elif scoped:
            if result_id:
                target = _find_dispatch_for_tool_result_id(messages, result_id, tool_call_id, require_unscoped=True)
            if target is None:
                target = next(
                    (idx for idx in indexes if not messages[idx].id and _has_tool_call(messages[idx], tool_call_id)),
                    None,
                )
        else:
            target = next((idx for idx in indexes if _has_tool_call(messages[idx], tool_call_id)), None)
        if target is None:
            # Compaction can drop the dispatch, so fall back to the newest AIMessage.
            target = indexes[0] if indexes else None
        if target is None:
            logger.warning("Token budget missed subagent usage for %s: no AIMessage to charge", tool_call_id)
            continue
        updates[target] = _add_subagent_usage(updates.get(target, messages[target]), usage)
    return [updates[idx] for idx in sorted(updates)]


def _attribute_completed_subagent_usage(messages: list[Any]) -> dict[int, AIMessage | ToolMessage]:
    """Return copied dispatch/terminal message updates without current-step attribution."""
    # Annotate subagent token usage onto the AIMessage that dispatched it.
    # Terminal usage travels with the current run's ToolMessage, so provider
    # tool-call IDs reused by another run cannot overwrite attribution state.
    # Walk backward through consecutive ToolMessages before the new AIMessage
    # so that multiple concurrent task tool calls all get their subagent tokens
    # written back to the same dispatch message (merging into one update).
    state_updates: dict[int, AIMessage | ToolMessage] = {}
    if len(messages) >= 2:
        idx = len(messages) - 2
        # DurableContextMiddleware and TodoMiddleware persist hidden updates
        # (durable-context records and todo reminders / clear notices) right
        # before the reply that follows a tool batch. Neither is a turn
        # boundary, so step over them. A genuine user message still ends the
        # walk: a steered task's usage is charged by
        # attribute_deferred_subagent_usage instead.
        while idx >= 0 and (is_durable_context_data(messages[idx]) or is_todo_reminder_message(messages[idx])):
            idx -= 1
        while idx >= 0:
            tool_msg = messages[idx]
            if not isinstance(tool_msg, ToolMessage) or not tool_msg.tool_call_id:
                break

            subagent_usage = _subagent_usage_from_tool_message(tool_msg)
            if subagent_usage:
                # Search backward from the ToolMessage to find the AIMessage
                # that dispatched it.  A single model response can dispatch
                # multiple task tool calls, so we can't assume a fixed offset.
                dispatch_idx = idx - 1
                while dispatch_idx >= 0:
                    candidate = messages[dispatch_idx]
                    if isinstance(candidate, AIMessage) and _has_tool_call(candidate, tool_msg.tool_call_id):
                        # Accumulate into an existing update for the same
                        # AIMessage (multiple task calls in one response),
                        # or merge fresh from the original message.
                        existing_update = state_updates.get(dispatch_idx)
                        state_updates[dispatch_idx] = _add_subagent_usage(existing_update if isinstance(existing_update, AIMessage) else candidate, subagent_usage)
                        tool_metadata = dict(tool_msg.additional_kwargs)
                        tool_metadata[SUBAGENT_TOKEN_USAGE_ATTRIBUTED_KEY] = True
                        state_updates[idx] = tool_msg.model_copy(update={"additional_kwargs": tool_metadata})
                        break
                    dispatch_idx -= 1
            idx -= 1

    return state_updates


class TokenUsageMiddleware(AgentMiddleware):
    """Logs token usage from model responses and annotates the AI step."""

    def _apply(self, state: AgentState) -> dict | None:
        messages = state.get("messages", [])
        if not messages:
            return None

        state_updates = _attribute_completed_subagent_usage(messages)

        last = messages[-1]
        if not isinstance(last, AIMessage):
            if state_updates:
                return {"messages": [state_updates[idx] for idx in sorted(state_updates)]}
            return None

        usage = getattr(last, "usage_metadata", None)
        if usage:
            input_token_details = usage.get("input_token_details") or {}
            output_token_details = usage.get("output_token_details") or {}
            detail_parts = []
            if input_token_details:
                detail_parts.append(f"input_token_details={input_token_details}")
            if output_token_details:
                detail_parts.append(f"output_token_details={output_token_details}")
            detail_suffix = f" {' '.join(detail_parts)}" if detail_parts else ""
            logger.info(
                "LLM token usage: input=%s output=%s total=%s%s",
                usage.get("input_tokens", "?"),
                usage.get("output_tokens", "?"),
                usage.get("total_tokens", "?"),
                detail_suffix,
            )

        todos = state.get("todos") or []
        attribution = _build_attribution(last, todos if isinstance(todos, list) else [])
        additional_kwargs = dict(getattr(last, "additional_kwargs", {}) or {})

        if additional_kwargs.get(TOKEN_USAGE_ATTRIBUTION_KEY) == attribution:
            return {"messages": [state_updates[idx] for idx in sorted(state_updates)]} if state_updates else None

        additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY] = attribution
        updated_msg = last.model_copy(update={"additional_kwargs": additional_kwargs})
        state_updates[len(messages) - 1] = updated_msg
        return {"messages": [state_updates[idx] for idx in sorted(state_updates)]}

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state)


class CompletedSubagentUsageMiddleware(AgentMiddleware):
    """Backfill completed subagent usage before the lead budget checks it."""

    def _apply(self, state: AgentState) -> dict | None:
        state_updates = _attribute_completed_subagent_usage(state.get("messages", []))
        return {"messages": [state_updates[idx] for idx in sorted(state_updates)]} if state_updates else None

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state)
