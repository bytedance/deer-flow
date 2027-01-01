"""Tests for TokenUsageMiddleware attribution annotations."""

import logging
from unittest.mock import MagicMock

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph.message import add_messages

from deerflow.agents.middlewares.durable_context_middleware import is_durable_context_data
from deerflow.agents.middlewares.todo_middleware import (
    TODO_REMINDER_MESSAGE_NAME,
    TodoMiddleware,
    _build_todo_cleared_notice,
    _build_todo_reminder,
    is_todo_reminder_message,
)
from deerflow.agents.middlewares.token_usage_middleware import (
    TOKEN_USAGE_ATTRIBUTION_KEY,
    TokenUsageMiddleware,
    _build_todo_actions,
    _normalize_todos,
)
from deerflow.subagents.status_contract import SUBAGENT_TOKEN_USAGE_KEY


def _make_runtime():
    runtime = MagicMock()
    runtime.context = {"thread_id": "test-thread"}
    return runtime


class TestTokenUsageMiddleware:
    def test_logs_cache_token_details(self, caplog):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="Here is the final answer.",
            usage_metadata={
                "input_tokens": 350,
                "output_tokens": 240,
                "total_tokens": 590,
                "input_token_details": {
                    "audio": 10,
                    "cache_creation": 200,
                    "cache_read": 100,
                },
                "output_token_details": {
                    "audio": 10,
                    "reasoning": 200,
                },
            },
        )

        with caplog.at_level(
            logging.INFO,
            logger="deerflow.agents.middlewares.token_usage_middleware",
        ):
            result = middleware.after_model({"messages": [message]}, _make_runtime())

        assert result is not None
        assert "LLM token usage: input=350 output=240 total=590" in caplog.text
        assert "input_token_details={'audio': 10, 'cache_creation': 200, 'cache_read': 100}" in caplog.text
        assert "output_token_details={'audio': 10, 'reasoning': 200}" in caplog.text

    def test_logs_basic_tokens_when_no_detail_fields_in_usage_metadata(self, caplog):
        """When usage_metadata has only totals (no input_token_details), log just the counts."""
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="Here is the final answer.",
            usage_metadata={
                "input_tokens": 350,
                "output_tokens": 240,
                "total_tokens": 590,
            },
        )

        with caplog.at_level(
            logging.INFO,
            logger="deerflow.agents.middlewares.token_usage_middleware",
        ):
            result = middleware.after_model({"messages": [message]}, _make_runtime())

        assert result is not None
        assert "LLM token usage: input=350 output=240 total=590" in caplog.text
        assert "input_token_details" not in caplog.text

    def test_no_log_when_usage_metadata_is_missing(self, caplog):
        """When usage_metadata is absent, no token usage line is logged."""
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="Here is the final answer.",
            response_metadata={
                "usage": {
                    "input_tokens": 350,
                    "output_tokens": 240,
                    "total_tokens": 590,
                }
            },
        )

        with caplog.at_level(
            logging.INFO,
            logger="deerflow.agents.middlewares.token_usage_middleware",
        ):
            result = middleware.after_model({"messages": [message]}, _make_runtime())

        assert result is not None
        assert "LLM token usage" not in caplog.text

    def test_annotates_todo_updates_with_structured_actions(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "write_todos:1",
                    "name": "write_todos",
                    "args": {
                        "todos": [
                            {"content": "Inspect streaming path", "status": "completed"},
                            {"content": "Design token attribution schema", "status": "in_progress"},
                        ]
                    },
                }
            ],
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        )

        state = {
            "messages": [message],
            "todos": [
                {"content": "Inspect streaming path", "status": "in_progress"},
                {"content": "Design token attribution schema", "status": "pending"},
            ],
        }

        result = middleware.after_model(state, _make_runtime())

        assert result is not None
        updated_message = result["messages"][0]
        attribution = updated_message.additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["kind"] == "tool_batch"
        assert attribution["shared_attribution"] is True
        assert attribution["tool_call_ids"] == ["write_todos:1"]
        assert attribution["actions"] == [
            {
                "kind": "todo_complete",
                "content": "Inspect streaming path",
                "tool_call_id": "write_todos:1",
            },
            {
                "kind": "todo_start",
                "content": "Design token attribution schema",
                "tool_call_id": "write_todos:1",
            },
        ]

    def test_stored_todos_with_unreadable_entries_still_get_attribution(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "write_todos:1",
                    "name": "write_todos",
                    "args": {"todos": [{"content": "Ship it", "status": "in_progress"}]},
                }
            ],
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        )
        state = {"messages": [message], "todos": ["oops", None, {"content": "Ship it", "status": "pending"}]}

        result = middleware.after_model(state, _make_runtime())

        attribution = result["messages"][0].additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["actions"] == [{"kind": "todo_start", "content": "Ship it", "tool_call_id": "write_todos:1"}]

    def test_stored_todos_that_are_not_a_list_still_get_attribution(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "write_todos:1",
                    "name": "write_todos",
                    "args": {"todos": [{"content": "Ship it", "status": "in_progress"}]},
                }
            ],
        )
        state = {"messages": [message], "todos": {"content": "Ship it", "status": "pending"}}

        result = middleware.after_model(state, _make_runtime())

        attribution = result["messages"][0].additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["actions"] == [{"kind": "todo_start", "content": "Ship it", "tool_call_id": "write_todos:1"}]

    def test_annotates_subagent_and_search_steps(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "task:1",
                    "name": "task",
                    "args": {
                        "description": "spec-coder patch message grouping",
                        "subagent_type": "general-purpose",
                    },
                },
                {
                    "id": "web_search:1",
                    "name": "web_search",
                    "args": {"query": "LangGraph useStream messages tuple"},
                },
            ],
        )

        result = middleware.after_model({"messages": [message]}, _make_runtime())

        assert result is not None
        attribution = result["messages"][0].additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["kind"] == "tool_batch"
        assert attribution["shared_attribution"] is True
        assert attribution["actions"] == [
            {
                "kind": "subagent",
                "description": "spec-coder patch message grouping",
                "subagent_type": "general-purpose",
                "tool_call_id": "task:1",
            },
            {
                "kind": "search",
                "tool_name": "web_search",
                "query": "LangGraph useStream messages tuple",
                "tool_call_id": "web_search:1",
            },
        ]

    def test_marks_final_answer_when_no_tools(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(content="Here is the final answer.")

        result = middleware.after_model({"messages": [message]}, _make_runtime())

        assert result is not None
        attribution = result["messages"][0].additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["kind"] == "final_answer"
        assert attribution["shared_attribution"] is False
        assert attribution["actions"] == []

    def test_annotates_removed_todos(self):
        middleware = TokenUsageMiddleware()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "write_todos:remove",
                    "name": "write_todos",
                    "args": {
                        "todos": [],
                    },
                }
            ],
        )

        result = middleware.after_model(
            {
                "messages": [message],
                "todos": [
                    {"content": "Archive obsolete plan", "status": "pending"},
                ],
            },
            _make_runtime(),
        )

        assert result is not None
        attribution = result["messages"][0].additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]
        assert attribution["kind"] == "todo_update"
        assert attribution["shared_attribution"] is False
        assert attribution["actions"] == [
            {
                "kind": "todo_remove",
                "content": "Archive obsolete plan",
                "tool_call_id": "write_todos:remove",
            }
        ]

    def test_merges_subagent_usage_by_message_position_when_ai_message_ids_are_missing(self):
        middleware = TokenUsageMiddleware()
        first_dispatch = AIMessage(
            content="",
            tool_calls=[{"id": "task:first", "name": "task", "args": {}}],
        )
        second_dispatch = AIMessage(
            content="",
            tool_calls=[
                {"id": "task:second-a", "name": "task", "args": {}},
                {"id": "task:second-b", "name": "task", "args": {}},
            ],
        )
        messages = [
            first_dispatch,
            ToolMessage(content="first", tool_call_id="task:first"),
            second_dispatch,
            ToolMessage(
                content="second-a",
                tool_call_id="task:second-a",
                additional_kwargs={SUBAGENT_TOKEN_USAGE_KEY: {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
            ),
            ToolMessage(
                content="second-b",
                tool_call_id="task:second-b",
                additional_kwargs={SUBAGENT_TOKEN_USAGE_KEY: {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27}},
            ),
            AIMessage(content="done"),
        ]

        result = middleware.after_model({"messages": messages}, _make_runtime())

        assert result is not None
        usage_updates = [message for message in result["messages"] if getattr(message, "usage_metadata", None)]
        assert len(usage_updates) == 1
        updated = usage_updates[0]
        assert updated.tool_calls == second_dispatch.tool_calls
        assert updated.usage_metadata == {
            "input_tokens": 30,
            "output_tokens": 12,
            "total_tokens": 42,
        }

    @pytest.mark.parametrize(
        ("between", "attributed"),
        [
            # DurableContextMiddleware persists this right before the reply.
            ([HumanMessage(content="<durable_context_data/>", additional_kwargs={"hide_from_ui": True, "durable_context_data": True})], True),
            # TodoMiddleware persists a reminder when state["todos"] diverges from visible write_todos.
            ([_build_todo_reminder("- [in_progress] Finish task", edited_after_write=False)], True),
            # TodoMiddleware persists a clear notice when todos are emptied after a visible plan.
            ([_build_todo_cleared_notice()], True),
            # Both persisted middleware updates can sit between the tool result and the reply.
            (
                [
                    HumanMessage(content="<durable_context_data/>", additional_kwargs={"hide_from_ui": True, "durable_context_data": True}),
                    _build_todo_reminder("- [in_progress] Finish task", edited_after_write=True),
                ],
                True,
            ),
            # A steer receipt: attribute_deferred_subagent_usage owns this usage.
            ([HumanMessage(content="Also check the tests.")], False),
            # A caller-supplied message reusing the reminder name/hidden flag still ends the walk.
            ([HumanMessage(content="Also check the tests.", name=TODO_REMINDER_MESSAGE_NAME, additional_kwargs={"hide_from_ui": True})], False),
        ],
        ids=[
            "durable-context-update",
            "todo-reminder",
            "todo-cleared-notice",
            "durable-context-and-todo-reminder",
            "user-message",
            "forged-todo-reminder",
        ],
    )
    def test_subagent_usage_reaches_its_dispatch_only_across_persisted_middleware_updates(self, between, attributed):
        assert all(is_durable_context_data(msg) or is_todo_reminder_message(msg) for msg in between) is attributed
        middleware = TokenUsageMiddleware()
        dispatch = AIMessage(
            id="dispatch",
            content="",
            tool_calls=[{"id": "task:1", "name": "task", "args": {}}],
            usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        )
        messages = [
            dispatch,
            ToolMessage(
                content="task result",
                tool_call_id="task:1",
                additional_kwargs={SUBAGENT_TOKEN_USAGE_KEY: {"input_tokens": 9000, "output_tokens": 1000, "total_tokens": 10000}},
            ),
            *between,
            AIMessage(id="reply", content="done"),
        ]

        result = middleware.after_model({"messages": messages}, _make_runtime())

        assert result is not None
        updated = {message.id: message for message in result["messages"]}
        if attributed:
            assert updated["dispatch"].usage_metadata == {"input_tokens": 9100, "output_tokens": 1020, "total_tokens": 10120}
        else:
            assert "dispatch" not in updated

    def test_reused_tool_call_id_keeps_usage_scoped_to_each_run_history(self):
        middleware = TokenUsageMiddleware()
        tool_call_id = "reused-provider-tool-call-id"

        def apply_usage(usage):
            dispatch = AIMessage(
                content="",
                tool_calls=[{"id": tool_call_id, "name": "task", "args": {}}],
            )
            messages = [
                dispatch,
                ToolMessage(
                    content="task result",
                    tool_call_id=tool_call_id,
                    additional_kwargs={SUBAGENT_TOKEN_USAGE_KEY: usage},
                ),
                AIMessage(content="done"),
            ]

            result = middleware.after_model({"messages": messages}, _make_runtime())

            assert result is not None
            return next(message.usage_metadata for message in result["messages"] if getattr(message, "usage_metadata", None))

        assert apply_usage({"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}) == {
            "input_tokens": 10,
            "output_tokens": 2,
            "total_tokens": 12,
        }
        assert apply_usage({"input_tokens": 90, "output_tokens": 8, "total_tokens": 98}) == {
            "input_tokens": 90,
            "output_tokens": 8,
            "total_tokens": 98,
        }

    def test_subagent_usage_attribution_is_idempotent_when_state_is_reprocessed(self):
        middleware = TokenUsageMiddleware()
        dispatch = AIMessage(
            id="dispatch-message",
            content="",
            tool_calls=[{"id": "task:replayed", "name": "task", "args": {}}],
        )
        tool_result = ToolMessage(
            id="tool-message",
            content="task result",
            tool_call_id="task:replayed",
            additional_kwargs={
                SUBAGENT_TOKEN_USAGE_KEY: {
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "total_tokens": 12,
                }
            },
        )
        final = AIMessage(id="final-message", content="done")
        messages = [dispatch, tool_result, final]

        first_update = middleware.after_model({"messages": messages}, _make_runtime())

        assert first_update is not None
        checkpoint_messages = add_messages(messages, first_update["messages"])
        updated_dispatch = next(message for message in checkpoint_messages if message.id == dispatch.id)
        assert updated_dispatch.usage_metadata == {
            "input_tokens": 10,
            "output_tokens": 2,
            "total_tokens": 12,
        }

        second_update = middleware.after_model({"messages": checkpoint_messages}, _make_runtime())

        assert second_update is None

    def test_deferred_subagent_usage_targets_dispatch_message_id_when_call_id_is_reused(self):
        from deerflow.agents.middlewares.token_usage_middleware import attribute_deferred_subagent_usage

        first_dispatch = AIMessage(
            id="ai-1",
            content="",
            tool_calls=[{"id": "call_0", "name": "task", "args": {"description": "first"}}],
        )
        second_dispatch = AIMessage(
            id="ai-2",
            content="",
            tool_calls=[{"id": "call_0", "name": "task", "args": {"description": "second"}}],
        )
        latest = AIMessage(id="ai-3", content="summary reply")
        usage_first = {"input_tokens": 300, "output_tokens": 50, "total_tokens": 350}
        usage_second = {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50}

        messages = [
            first_dispatch,
            ToolMessage(content="pending", tool_call_id="call_0", name="task"),
            HumanMessage(content="steer"),
            second_dispatch,
            ToolMessage(content="done", tool_call_id="call_0", name="task"),
            latest,
        ]
        updates = attribute_deferred_subagent_usage(messages, [("call_0", usage_first, "ai-1"), ("call_0", usage_second, "ai-2")])
        by_id = {message.id: message.usage_metadata for message in updates}
        assert by_id == {"ai-1": usage_first, "ai-2": usage_second}

        # If ai-1 was compacted away, fall back to the newest AIMessage rather than charging ai-2 as the dispatcher.
        compacted_updates = attribute_deferred_subagent_usage(messages[2:], [("call_0", usage_first, "ai-1")])
        assert [(message.id, message.usage_metadata) for message in compacted_updates] == [("ai-3", usage_first)]

    def test_deferred_subagent_usage_keeps_empty_id_first_dispatch_separate_from_later_scoped_dispatch(self):
        from deerflow.agents.middlewares.token_usage_middleware import attribute_deferred_subagent_usage

        first_dispatch = AIMessage(
            id="",
            content="",
            tool_calls=[{"id": "call_0", "name": "task", "args": {"description": "first"}}],
        )
        second_dispatch = AIMessage(
            id="ai-2",
            content="",
            tool_calls=[{"id": "call_0", "name": "task", "args": {"description": "second"}}],
        )
        latest = AIMessage(id="ai-3", content="waiting")
        usage_first = {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}
        usage_second = {"input_tokens": 200, "output_tokens": 5, "total_tokens": 205}
        messages = [
            first_dispatch,
            ToolMessage(id="pending-1", content="pending", tool_call_id="call_0", name="task"),
            HumanMessage(content="steer-1"),
            second_dispatch,
            ToolMessage(id="pending-2", content="pending", tool_call_id="call_0", name="task"),
            HumanMessage(content="steer-2"),
            latest,
        ]

        # 4-tuple with pending result_id attributes to the exact unscoped first dispatch.
        updates_4 = attribute_deferred_subagent_usage(
            messages,
            [("call_0", usage_first, None, "pending-1"), ("call_0", usage_second, "ai-2", "pending-2")],
        )
        assert [(m.id, m.usage_metadata) for m in updates_4] == [("", usage_first), ("ai-2", usage_second)]

        # 3-tuple with dispatch_message_id=None still distinguishes the unscoped dispatch from scoped ai-2.
        updates_3 = attribute_deferred_subagent_usage(
            messages,
            [("call_0", usage_first, None), ("call_0", usage_second, "ai-2")],
        )
        assert [(m.id, m.usage_metadata) for m in updates_3] == [("", usage_first), ("ai-2", usage_second)]

        # Legacy 2-tuple keeps backward-compatible newest-match behavior.
        updates_legacy = attribute_deferred_subagent_usage(messages, [("call_0", usage_second)])
        assert [(m.id, m.usage_metadata) for m in updates_legacy] == [("ai-2", usage_second)]


class TestBuildTodoActions:
    def test_duplicate_content_emits_todo_remove(self):
        """When next_todos has duplicate content entries that exhaust previous_by_content,
        the positional fallback must not consume an unrelated previous todo as matched.
        The unrelated previous entry should still produce a todo_remove action."""
        previous = [
            {"content": "A", "status": "pending"},
            {"content": "B", "status": "pending"},
        ]
        next_todos = [
            {"content": "A", "status": "in_progress"},
            {"content": "A", "status": "completed"},
        ]
        actions = _build_todo_actions(previous, next_todos)
        assert any(a.get("kind") == "todo_remove" and a.get("content") == "B" for a in actions), f"Expected todo_remove for B but got: {actions}"


@pytest.mark.parametrize(
    "status, expected_status",
    [
        ("pending", "pending"),
        ("in_progress", "in_progress"),
        ("completed", "completed"),
        ("blocked", "blocked"),
        ("waiting", "waiting"),
        ("unknown", None),
        (None, None),
        (True, None),
        (1, None),
        ([], None),
        ({}, None),
    ],
)
def test_normalize_todos_only_keeps_valid_string_statuses(status, expected_status):
    todo = {"content": "Example task", "status": status}
    expected = {"content": "Example task"}
    if expected_status is not None:
        expected["status"] = expected_status

    assert _normalize_todos([todo]) == [expected]


class _ToolCallingModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("status", [[], {}, "unknown", "completed", "blocked", "waiting"], ids=["list", "dict", "unknown-string", "completed", "blocked", "waiting"])
async def test_todo_validation_remains_recoverable_with_token_attribution(status, use_async):
    """Attribution runs before ToolNode validates model-generated TODO arguments."""
    todo = {"content": "Example task", "status": status}
    model = _ToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "write_todos", "id": "todo-call", "args": {"todos": [todo]}}]),
            AIMessage(content="Final answer"),
        ]
    )
    graph = create_agent(model=model, tools=[], middleware=[TodoMiddleware(), TokenUsageMiddleware()])
    state = {"messages": [HumanMessage(content="Plan the example task")]}

    result = await graph.ainvoke(state) if use_async else graph.invoke(state)

    assert result["messages"][-1].content == "Final answer"
    tool_messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "todo-call"
    if isinstance(status, str) and status in {"completed", "blocked", "waiting"}:
        assert tool_messages[0].status == "success"
        assert result["todos"] == [todo]
    else:
        assert tool_messages[0].status == "error"
        assert "todos.0.status" in tool_messages[0].content
        assert not result.get("todos")
    dispatch = next(message for message in result["messages"] if isinstance(message, AIMessage) and message.tool_calls)
    assert dispatch.tool_calls[0]["args"] == {"todos": [todo]}
    assert dispatch.additional_kwargs[TOKEN_USAGE_ATTRIBUTION_KEY]["tool_call_ids"] == ["todo-call"]
