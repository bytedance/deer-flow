from __future__ import annotations

import asyncio
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import StructuredTool

from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware


def _tool_pair(size: int = 4000) -> list:
    ai = AIMessage(content="", tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}])
    tool = ToolMessage(content="x" * size, tool_call_id="call-1", name="read_file")
    return [ai, tool]


def _history(turns: int = 6) -> list:
    messages: list = [SystemMessage(content="system prompt")]
    for index in range(turns):
        messages.append(HumanMessage(content=f"question {index} " + "y" * 300))
        messages.append(AIMessage(content=f"answer {index} " + "z" * 300))
    messages.extend(_tool_pair())
    messages.append(HumanMessage(content="latest question"))
    return messages


def _run(middleware: ContextBudgetMiddleware, messages: list) -> tuple[list[list], object]:
    seen: list[list] = []

    async def handler(request) -> AIMessage:
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    request = SimpleNamespace(messages=messages, system_message=None, model=None)
    asyncio.run(middleware.awrap_model_call(request, handler))
    return seen, request


def test_request_over_budget_is_trimmed_without_touching_the_original_list() -> None:
    middleware = ContextBudgetMiddleware(1200, output_reserve_tokens=200)
    messages = _history()
    original_snapshot = list(messages)
    original_tool_content = messages[-2].content

    seen, request = _run(middleware, messages)

    delivered = seen[0]
    assert len(delivered) < len(original_snapshot)
    assert count_tokens_approximately(delivered) <= 1000
    assert delivered[0].content == "system prompt"
    assert delivered[-1].content == "latest question"
    # Stored history is untouched: same objects, same long tool output.
    assert request.messages is messages
    assert all(a is b for a, b in zip(messages, original_snapshot))
    assert messages[-2].content == original_tool_content


def test_tool_call_pairs_stay_whole_when_history_is_dropped() -> None:
    middleware = ContextBudgetMiddleware(900, output_reserve_tokens=100)
    messages = _history(turns=10)

    seen, _ = _run(middleware, messages)

    delivered = seen[0]
    tool_ids = {message.tool_call_id for message in delivered if isinstance(message, ToolMessage)}
    call_ids = {call["id"] for message in delivered if isinstance(message, AIMessage) for call in message.tool_calls or []}
    assert tool_ids <= call_ids


def test_request_inside_budget_passes_through_untouched() -> None:
    middleware = ContextBudgetMiddleware(100_000)
    messages = _history(turns=2)
    original = list(messages)

    seen, request = _run(middleware, messages)

    assert seen[0] == original
    assert seen[0][0] is original[0]


def test_undeclared_window_passes_through() -> None:
    middleware = ContextBudgetMiddleware(None)
    messages = _history()

    seen, _ = _run(middleware, messages)

    assert len(seen[0]) == len(messages)


def test_profile_limit_is_used_when_constructor_has_no_window() -> None:
    middleware = ContextBudgetMiddleware(None, output_reserve_tokens=100)
    messages = _history(turns=10)
    seen: list[list] = []

    async def handler(request) -> AIMessage:
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    request = SimpleNamespace(messages=messages, system_message=None, model=SimpleNamespace(profile={"max_input_tokens": 900}))
    asyncio.run(middleware.awrap_model_call(request, handler))

    assert len(seen[0]) < len(messages)


def test_static_system_message_counts_toward_the_budget() -> None:
    middleware = ContextBudgetMiddleware(1_200, output_reserve_tokens=200)
    messages = _history(turns=8)
    original = list(messages)
    seen: list[list] = []

    async def handler(request) -> AIMessage:
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    system_message = SystemMessage(content="system " + "s" * 1_000)
    request = SimpleNamespace(messages=messages, system_message=system_message, model=None)
    asyncio.run(middleware.awrap_model_call(request, handler))

    delivered_tokens = count_tokens_approximately(seen[0]) + count_tokens_approximately([system_message])
    assert delivered_tokens <= 1_000
    assert request.messages is messages
    assert all(a is b for a, b in zip(messages, original))


def test_sync_and_async_agree_on_the_trimmed_request() -> None:
    middleware = ContextBudgetMiddleware(900, output_reserve_tokens=100)
    messages = _history()
    captured: dict[str, list] = {}

    def sync_handler(request):
        captured["sync"] = list(request.messages)
        return AIMessage(content="ok")

    async def async_handler(request):
        captured["async"] = list(request.messages)
        return AIMessage(content="ok")

    request = SimpleNamespace(messages=messages, system_message=None, model=None)
    middleware.wrap_model_call(request, sync_handler)
    asyncio.run(middleware.awrap_model_call(request, async_handler))

    assert [m.content for m in captured["sync"]] == [m.content for m in captured["async"]]


def test_synopsis_alone_keeps_every_message_when_it_fits_the_budget() -> None:
    # The digest pass can satisfy the budget without dropping a message, so the
    # "nothing changed" guard must compare tool content; it used to assume a
    # shorter list and raised TypeError when only tool results were shortened.
    middleware = ContextBudgetMiddleware(1_200, output_reserve_tokens=200)
    messages = _history(turns=2)
    original = list(messages)
    original_tool_content = messages[-2].content

    seen, request = _run(middleware, messages)

    delivered = seen[0]
    assert len(delivered) == len(messages) == 8
    assert count_tokens_approximately(delivered) <= 1_000
    assert delivered[-1].content == "latest question"
    assert delivered[-2].content != original_tool_content
    assert "elided" in delivered[-2].content
    assert [m.content for m in delivered[:-2]] == [m.content for m in messages[:-2]]
    # The stored history and the request stay untouched.
    assert request.messages is messages
    assert all(a is b for a, b in zip(messages, original))
    assert messages[-2].content == original_tool_content


def test_exact_fit_keeps_active_turn_and_drops_older_history() -> None:
    system = SystemMessage(content="answer briefly")
    current = HumanMessage(content="current request " * 256)
    messages = [HumanMessage(content="previous question " * 120), AIMessage(content="previous answer " * 120), current]
    original = [m.model_dump() for m in messages]
    budget = count_tokens_approximately([system]) + count_tokens_approximately([current])
    middleware = ContextBudgetMiddleware(budget + 128, output_reserve_tokens=128)
    request = SimpleNamespace(messages=messages, system_message=system, model=None)
    seen = []

    def handler(outbound):
        seen.append(outbound)
        return AIMessage(content="ok")

    middleware.wrap_model_call(request, handler)
    assert seen[0].messages == [current]
    assert seen[0].system_message == system
    assert [m.model_dump() for m in request.messages] == original


def _wide_tool(name: str, description_chars: int) -> StructuredTool:
    def run(query: str) -> str:
        return query

    return StructuredTool.from_function(run, name=name, description="d" * description_chars)


def test_bound_tool_schemas_count_against_the_budget() -> None:
    # Providers count tool definitions with the prompt. A request whose messages
    # fit but whose messages plus tool schemas do not must still be trimmed.
    messages = _history()
    tools = [_wide_tool(f"tool_{index}", 2000) for index in range(4)]
    tool_tokens = count_tokens_approximately([], tools=tools)
    message_tokens = count_tokens_approximately(messages)
    budget = message_tokens + tool_tokens // 2
    middleware = ContextBudgetMiddleware(max_input_tokens=budget + 1024, output_reserve_tokens=1024)
    seen: list[list] = []

    async def handler(request) -> AIMessage:
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    request = SimpleNamespace(messages=messages, system_message=None, model=None, tools=tools)
    asyncio.run(middleware.awrap_model_call(request, handler))

    assert len(seen[0]) < len(messages)
    assert count_tokens_approximately(seen[0]) + tool_tokens <= budget
    assert seen[0][-1].content == "latest question"


def test_tool_schema_count_is_reused_for_the_same_bound_tools(monkeypatch) -> None:
    from deerflow.agents.middlewares import context_budget_middleware as module

    calls = 0
    real = module.tool_schema_tokens

    def counting(tools):
        nonlocal calls
        calls += 1
        return real(tools)

    monkeypatch.setattr(module, "tool_schema_tokens", counting)
    tools = [_wide_tool("tool_a", 200), _wide_tool("tool_b", 200)]
    middleware = ContextBudgetMiddleware(max_input_tokens=100_000, output_reserve_tokens=1024)

    async def handler(request) -> AIMessage:
        return AIMessage(content="ok")

    for _ in range(3):
        request = SimpleNamespace(messages=[HumanMessage(content="hi")], system_message=None, model=None, tools=list(tools))
        asyncio.run(middleware.awrap_model_call(request, handler))
    assert calls == 1

    request = SimpleNamespace(messages=[HumanMessage(content="hi")], system_message=None, model=None, tools=[tools[0]])
    asyncio.run(middleware.awrap_model_call(request, handler))
    assert calls == 2


def test_unserializable_tool_schema_does_not_fail_the_model_call() -> None:
    messages = _history()
    middleware = ContextBudgetMiddleware(max_input_tokens=100_000, output_reserve_tokens=1024)
    seen: list[list] = []

    async def handler(request) -> AIMessage:
        seen.append(list(request.messages))
        return AIMessage(content="ok")

    request = SimpleNamespace(messages=messages, system_message=None, model=None, tools=[object()])
    asyncio.run(middleware.awrap_model_call(request, handler))

    assert seen[0] == messages
