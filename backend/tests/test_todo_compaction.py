"""Todo context survives compaction through state, not stale reminder snapshots."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from deerflow.agents.middlewares.dynamic_context_middleware import _DYNAMIC_CONTEXT_REMINDER_KEY
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.agents.middlewares.todo_middleware import TODO_REMINDER_MESSAGE_NAME, TodoMiddleware, _build_todo_reminder
from deerflow.agents.thread_state import ThreadState
from deerflow.utils.messages import UNTRUSTED_INPUT_KEY


def _reminder(msg_id: str) -> HumanMessage:
    return _build_todo_reminder(
        "STALE TODO: [pending] Inspect the Gateway routes",
        edited_after_write=False,
        message_id=msg_id,
    )


def _legacy_reminder(msg_id: str, *, additional_kwargs: dict | None = None) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        name=TODO_REMINDER_MESSAGE_NAME,
        additional_kwargs={"hide_from_ui": True, **(additional_kwargs or {})},
        content=(
            "<system_reminder>\n"
            "Your todo list from earlier is no longer visible in the current context window, "
            "but it is still active. Here is the current state:\n\n"
            "STALE LEGACY TODO: [pending] Inspect the Gateway routes\n\n"
            "Continue tracking and updating this todo list as you work. "
            "Call `write_todos` whenever the status of any item changes.\n"
            "</system_reminder>"
        ),
    )


def _pre_2907_reminder(msg_id: str) -> HumanMessage:
    return HumanMessage(
        id=msg_id,
        name=TODO_REMINDER_MESSAGE_NAME,
        content=(
            "<system_reminder>\n"
            "Your todo list from earlier is no longer visible in the current context window, "
            "but it is still active. Here is the current state:\n\n"
            "STALE PRE-2907 TODO: [pending] Inspect the Gateway routes\n\n"
            "Continue tracking and updating this todo list as you work. "
            "Call `write_todos` whenever the status of any item changes.\n"
            "</system_reminder>"
        ),
    )


def _todos() -> list[dict[str, str]]:
    return [
        {"content": "Inspect the Gateway routes", "status": "completed"},
        {"content": "Document the authentication endpoints", "status": "completed"},
    ]


def _messages(*, visible_write_todos: bool = False) -> list:
    name = "write_todos" if visible_write_todos else "read_file"
    args = {"todos": _todos()} if visible_write_todos else {"path": "backend/app/gateway/routers/auth.py"}
    return [
        SystemMessage(content="Document the project accurately.", id="system"),
        HumanMessage(content="Document the Gateway routes.", id="old-user"),
        _reminder("old-todo"),
        AIMessage(content="I inspected the route definitions.", id="old-ai"),
        HumanMessage(content="Include the authentication endpoints.", id="current-user"),
        AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "recent-call"}], id="recent-ai"),
        ToolMessage(content="Current endpoint documentation is ready.", tool_call_id="recent-call", name=name, id="recent-tool"),
        _reminder("recent-todo"),
    ]


def _middleware(*, trigger: int = 4, text: str = "Gateway route documentation is ready.", hooks=None):
    model = MagicMock()
    model.invoke.return_value = SimpleNamespace(text=text)
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(text=text))
    model.with_config.return_value = model
    return DeerFlowSummarizationMiddleware(model=model, trigger=("messages", trigger), keep=("messages", 3), token_counter=len, before_summarization=hooks)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("force", [False, True], ids=["automatic", "manual"])
async def test_compaction_excludes_todo_reminders_from_summary_and_retained_context(asynchronous, force):
    events = []
    middleware = _middleware(trigger=1000 if force else 4, hooks=[events.append])
    messages = _messages()
    memory = HumanMessage(content="User prefers detailed API examples.", id="memory", additional_kwargs={"hide_from_ui": True, _DYNAMIC_CONTEXT_REMINDER_KEY: True})
    # An unrelated hidden message must not be removed with the todo reminders.
    messages.insert(1, memory)
    state = {"messages": messages, "todos": _todos()}
    original = deepcopy(state)
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})

    result = await middleware.acompact_state(state, runtime, force=force) if asynchronous else middleware.compact_state(state, runtime, force=force)

    assert result is not None
    assert [m.id for m in result.messages_to_summarize] == ["old-user", "old-ai"]
    assert [m.id for m in result.preserved_messages] == ["system", "memory", "current-user", "recent-ai", "recent-tool"]
    call = middleware.model.ainvoke.call_args if asynchronous else middleware.model.invoke.call_args
    assert "STALE TODO" not in str(call)
    assert "Gateway routes" in str(call)
    assert events[0].messages_to_summarize == result.messages_to_summarize
    assert events[0].preserved_messages == result.preserved_messages
    assert state == original


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_compaction_excludes_legacy_unstamped_todo_reminder(asynchronous):
    middleware = _middleware(trigger=4)
    messages = [
        SystemMessage(content="Document the project accurately.", id="system"),
        HumanMessage(content="First question", id="old-user-1"),
        AIMessage(content="First answer", id="old-ai-1"),
        _legacy_reminder("legacy-todo"),
        HumanMessage(content="Second question", id="old-user-2"),
        AIMessage(content="Second answer", id="old-ai-2"),
    ]
    state = {"messages": messages, "todos": _todos()}
    original = deepcopy(state)
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})

    result = await middleware.acompact_state(state, runtime) if asynchronous else middleware.compact_state(state, runtime)

    assert result is not None
    assert all(message.id != "legacy-todo" for message in result.messages_to_summarize)
    assert all(message.id != "legacy-todo" for message in result.preserved_messages)
    assert {message.id for message in result.messages_to_summarize + result.preserved_messages} == {message.id for message in messages if message.id != "legacy-todo"}
    call = middleware.model.ainvoke.call_args if asynchronous else middleware.model.invoke.call_args
    assert "STALE LEGACY TODO" not in str(call)
    assert state == original


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_compaction_excludes_pre_2907_reminder_without_hidden_flag(asynchronous):
    middleware = _middleware(trigger=4)
    messages = [
        SystemMessage(content="Document the project accurately.", id="system"),
        HumanMessage(content="Document the Gateway routes.", id="current-user"),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "call-1"}], id="ai-1"),
        ToolMessage(content="result 1", tool_call_id="call-1", name="read_file", id="tool-1"),
        _pre_2907_reminder("legacy-todo"),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "b.py"}, "id": "call-2"}], id="ai-2"),
        ToolMessage(content="result 2", tool_call_id="call-2", name="read_file", id="tool-2"),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "c.py"}, "id": "call-3"}], id="ai-3"),
        ToolMessage(content="result 3", tool_call_id="call-3", name="read_file", id="tool-3"),
    ]
    state = {"messages": messages, "todos": _todos()}
    original = deepcopy(state)
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})

    result = await middleware.acompact_state(state, runtime) if asynchronous else middleware.compact_state(state, runtime)

    assert result is not None
    assert all(message.id != "legacy-todo" for message in result.messages_to_summarize)
    assert all(message.id != "legacy-todo" for message in result.preserved_messages)
    assert any(message.id == "current-user" for message in result.preserved_messages)
    call = middleware.model.ainvoke.call_args if asynchronous else middleware.model.invoke.call_args
    assert "STALE PRE-2907 TODO" not in str(call)
    assert state == original


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("caller_shape", ["visible", "hidden-wrapper", "hidden-untrusted-legacy", "human-input-response", "visible-legacy-false"])
async def test_compaction_preserves_caller_text_named_todo_reminder(asynchronous, caller_shape):
    middleware = _middleware(trigger=4)
    if caller_shape == "visible":
        caller = HumanMessage(content="Please keep this request", id="caller-request", name=TODO_REMINDER_MESSAGE_NAME)
    elif caller_shape == "hidden-wrapper":
        caller = HumanMessage(
            content="<system_reminder>\nanything\n</system_reminder>\n\nPlease keep this request",
            id="caller-request",
            name=TODO_REMINDER_MESSAGE_NAME,
            additional_kwargs={"hide_from_ui": True},
        )
    elif caller_shape == "human-input-response":
        caller = _legacy_reminder(
            "caller-request",
            additional_kwargs={
                "human_input_response": {
                    "version": 1,
                    "kind": "human_input_response",
                    "source": "ask_clarification",
                    "request_id": "clarification:call-1",
                    "response_kind": "text",
                    "value": "Use Postgres",
                }
            },
        )
    elif caller_shape == "visible-legacy-false":
        caller = _legacy_reminder("caller-request", additional_kwargs={"hide_from_ui": False})
    else:
        caller = _legacy_reminder("caller-request", additional_kwargs={UNTRUSTED_INPUT_KEY: True})
    messages = [
        SystemMessage(content="Document the project accurately.", id="system"),
        HumanMessage(content="First question", id="old-user-1"),
        AIMessage(content="First answer", id="old-ai-1"),
        HumanMessage(content="Second question", id="old-user-2"),
        AIMessage(content="Second answer", id="old-ai-2"),
        caller,
    ]
    state = {"messages": messages}
    original = deepcopy(state)
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})

    result = await middleware.acompact_state(state, runtime) if asynchronous else middleware.compact_state(state, runtime)

    assert result is not None
    assert result.preserved_messages[-1].id == "caller-request"
    assert result.preserved_messages[-1].content == caller.content
    assert all(message.id != "caller-request" for message in result.messages_to_summarize)
    assert state == original


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("aged", [False, True], ids=["stays-preserved", "ages-into-summary"])
async def test_repeated_compaction_keeps_caller_message_as_ordinary_history(asynchronous, aged):
    middleware = _middleware(trigger=4)
    caller = HumanMessage(
        content="Please keep this request",
        id="caller-request",
        name=TODO_REMINDER_MESSAGE_NAME,
    )
    first_messages = [
        SystemMessage(content="Document the project accurately.", id="system"),
        HumanMessage(content="First question", id="old-user-1"),
        AIMessage(content="First answer", id="old-ai-1"),
        HumanMessage(content="Second question", id="old-user-2"),
        AIMessage(content="Second answer", id="old-ai-2"),
        caller,
    ]
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})
    first_state = {"messages": first_messages}
    first_result = await middleware.acompact_state(first_state, runtime) if asynchronous else middleware.compact_state(first_state, runtime)
    assert first_result is not None
    assert first_result.preserved_messages[-1].id == "caller-request"

    if aged:
        appended = [
            HumanMessage(content="New question", id="new-user"),
            AIMessage(content="New answer", id="new-ai"),
            HumanMessage(content="Another question", id="new-user-2"),
            AIMessage(content="Another answer", id="new-ai-2"),
        ]
    else:
        appended = [AIMessage(content="New answer", id="new-ai")]
    second_state = {
        "messages": [*first_result.preserved_messages, *appended],
        "summary_text": first_result.summary_text,
    }
    original_second_state = deepcopy(second_state)
    second_result = await middleware.acompact_state(second_state, runtime, force=True) if asynchronous else middleware.compact_state(second_state, runtime, force=True)

    assert second_result is not None
    summarized_ids = [message.id for message in second_result.messages_to_summarize]
    preserved_ids = [message.id for message in second_result.preserved_messages]
    assert summarized_ids.count("caller-request") == (1 if aged else 0)
    assert preserved_ids.count("caller-request") == (0 if aged else 1)
    assert len(preserved_ids) == len(set(preserved_ids))
    assert len(summarized_ids) == len(set(summarized_ids))
    call = middleware.model.ainvoke.call_args if asynchronous else middleware.model.invoke.call_args
    if aged:
        # Once outside the retained tail it is summarized like any other history.
        assert "Please keep this request" in str(call)
    else:
        assert "Please keep this request" not in str(call)
    assert second_state == original_second_state


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("reason", ["below-trigger", "summary-failed", "no-history"])
async def test_unsuccessful_compaction_leaves_todo_reminders_and_state_untouched(asynchronous, reason):
    events = []
    middleware = _middleware(trigger=1000 if reason == "below-trigger" else 4, text=" " if reason == "summary-failed" else "summary", hooks=[events.append])
    messages = _messages()
    if reason == "no-history":
        messages = [SystemMessage(content="Document the project.", id="system"), HumanMessage(content="Document auth.", id="user"), _reminder("todo-1"), _reminder("todo-2")]
    state = {"messages": messages, "todos": _todos(), "summary_text": "previous summary"}
    original = deepcopy(state)
    runtime = SimpleNamespace(context={"thread_id": "docs", "run_id": "docs-run"})

    result = await middleware.abefore_model(state, runtime) if asynchronous else middleware.before_model(state, runtime)

    assert result is None
    assert state == original
    assert events == []


class _CapturingModel(BaseChatModel):
    _seen: list[list] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self):
        return "todo-compaction-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="The Gateway documentation is complete."))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("context", ["rebuild", "empty-todos", "visible-write-todos"])
async def test_next_model_gets_current_todos_after_compaction(asynchronous, context):
    model = _CapturingModel()
    summary = _middleware()
    graph = create_agent(model=model, middleware=[summary, TodoMiddleware()], state_schema=ThreadState)
    todos = [] if context == "empty-todos" else _todos()
    state = {"messages": _messages(visible_write_todos=context == "visible-write-todos"), "todos": todos}
    runtime_context = {"thread_id": "docs", "run_id": "docs-run"}

    result = await graph.ainvoke(state, context=runtime_context) if asynchronous else graph.invoke(state, context=runtime_context)

    assert result["todos"] == todos
    assert result["summary_text"] == "Gateway route documentation is ready."
    assert len(model._seen) == 1
    request = model._seen[0]
    assert all("STALE TODO" not in str(m.content) for m in request)
    reminders = [m for m in request if isinstance(m, HumanMessage) and m.name == TODO_REMINDER_MESSAGE_NAME]
    persisted = [m for m in result["messages"] if isinstance(m, HumanMessage) and m.name == TODO_REMINDER_MESSAGE_NAME]
    assert len(reminders) == len(persisted) == (1 if context == "rebuild" else 0)
    if reminders:
        assert "[completed] Inspect the Gateway routes" in reminders[0].content
        assert "[completed] Document the authentication endpoints" in reminders[0].content
        assert reminders[0].additional_kwargs["hide_from_ui"] is True
    assert {"recent-ai", "recent-tool"}.issubset({m.id for m in request})
