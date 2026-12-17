from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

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


def test_trimmed_request_replays_history_instead_of_resuming_the_untrimmed_response_chain() -> None:
    from langchain_openai import ChatOpenAI

    model = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)
    messages = [
        HumanMessage(content="x" * 8_000),
        AIMessage(content="old reply", response_metadata={"id": "resp_a"}),
        HumanMessage(content="retained question"),
        AIMessage(content="retained reply", response_metadata={"id": "resp_b"}),
        HumanMessage(content="latest question"),
    ]
    seen, _ = _run(ContextBudgetMiddleware(1_200, output_reserve_tokens=200), messages)

    assert len(seen[0]) < len(messages)
    payload = model._get_request_payload(seen[0])
    assert "previous_response_id" not in payload
    assert [item["content"] for item in payload["input"] if item.get("role") == "user"] == ["retained question", "latest question"]
    assert model._get_request_payload(messages)["previous_response_id"] == "resp_b"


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


def _hidden(content: str, **flags: object) -> HumanMessage:
    return HumanMessage(content=content, additional_kwargs={"hide_from_ui": True, **flags})


def test_hidden_context_blocks_are_kept_while_old_turns_are_dropped() -> None:
    # Memory, the language preference and the durable-context block sit in front
    # of the history for prefix caching. They are not old turns: the guard must
    # drop the oldest conversation turn before any of them.
    middleware = ContextBudgetMiddleware(1_400, output_reserve_tokens=200)
    memory = _hidden("<memory>Alice is a battery engineer.</memory>", dynamic_context_reminder=True)
    language = _hidden("<response_language_preference>zh-CN</response_language_preference>", **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dynamic_context_language"))
    durable = _hidden("<durable_context_data>\n## Active skills\n- battery-report</durable_context_data>", durable_context_data=True)
    messages = [language, memory, durable]
    for index in range(4):
        messages.append(HumanMessage(content=f"question {index} " + "y" * 600))
        messages.append(AIMessage(content=f"answer {index} " + "z" * 600))
    messages.append(HumanMessage(content="latest question"))

    seen, _ = _run(middleware, messages)

    delivered = seen[0]
    assert len(delivered) < len(messages)
    assert delivered[:3] == [language, memory, durable]
    assert "question 0" not in " ".join(str(m.content) for m in delivered)
    assert delivered[-1].content == "latest question"


def test_hidden_update_after_a_tool_batch_does_not_move_the_turn_boundary() -> None:
    # A durable-context update is appended after every tool batch that registers
    # an artifact. The current turn still starts at the user's question, so its
    # tool results stay readable and older turns are dropped instead.
    middleware = ContextBudgetMiddleware(2_000, output_reserve_tokens=200)
    messages: list = []
    for index in range(3):
        messages.append(HumanMessage(content=f"question {index} " + "y" * 600))
        messages.append(AIMessage(content=f"answer {index} " + "z" * 1_200))
    question = HumanMessage(content="compare the fetched pages")
    fetch = AIMessage(content="", tool_calls=[{"id": "fetch-1", "name": "web_fetch", "args": {}}])
    page = ToolMessage(content="page body " * 300, tool_call_id="fetch-1", name="web_fetch")
    update = _hidden("<durable_context_update>\n## Available artifact handles\n- a1</durable_context_update>", durable_context_data=True)
    messages.extend([question, fetch, page, update])

    seen, _ = _run(middleware, messages)

    delivered = seen[0]
    assert len(delivered) < len(messages)
    assert delivered[-4:] == [question, fetch, page, update]
    assert "question 0" not in " ".join(str(m.content) for m in delivered)


def test_superseded_durable_blocks_can_be_dropped_with_old_turns() -> None:
    # Only the reconstructable durable tail (last refresh and later updates) is
    # pinned, matching what compaction rescues; an earlier refresh is history.
    middleware = ContextBudgetMiddleware(1_000, output_reserve_tokens=200)
    old_refresh = _hidden("<durable_context_data>\n## Active skills\n- old " + "s" * 400 + "</durable_context_data>", durable_context_data=True)
    new_refresh = _hidden("<durable_context_data>\n## Active skills\n- new</durable_context_data>", durable_context_data=True)
    messages: list = [old_refresh]
    for index in range(3):
        messages.append(HumanMessage(content=f"question {index} " + "y" * 600))
        messages.append(AIMessage(content=f"answer {index} " + "z" * 600))
    messages.extend([new_refresh, HumanMessage(content="latest question")])

    seen, _ = _run(middleware, messages)

    delivered = seen[0]
    assert len(delivered) < len(messages)
    assert old_refresh not in delivered
    assert new_refresh in delivered
    assert delivered[-1].content == "latest question"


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


@pytest.mark.parametrize("marker", ["conversation_quote_context", "sidecar_context"])
def test_hidden_input_context_stays_with_the_turn_that_sent_it(marker: str) -> None:
    from app.gateway.services import normalize_input

    def with_context(text: str, question: str) -> list:
        return normalize_input(
            {
                "messages": [
                    {"role": "user", "content": text, "additional_kwargs": {"hide_from_ui": True, marker: True}},
                    {"role": "user", "content": question},
                ]
            }
        )["messages"]

    previous = with_context("previous " * 600, "summarize this")
    current = with_context("current " * 50, "compare these")
    # Dynamic context can be inserted between a quote and the visible question.
    memory = _hidden("memory", dynamic_context_reminder=True)
    current.insert(1, memory)
    messages = [*previous, AIMessage(content="old answer"), *current]
    budget = count_tokens_approximately(current)
    seen, _ = _run(ContextBudgetMiddleware(budget + 128, output_reserve_tokens=128), messages)

    assert seen == [current]


def test_hidden_save_command_starts_a_new_turn() -> None:
    from app.gateway.services import normalize_input

    save = normalize_input({"messages": [{"role": "user", "content": "save", "additional_kwargs": {"hide_from_ui": True}}]})["messages"][0]
    language = _hidden("zh-CN", **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dynamic_context_language"))
    messages = [language, HumanMessage(content="configure the agent"), AIMessage(content="setup " * 1000), save]

    seen, _ = _run(ContextBudgetMiddleware(1_000, output_reserve_tokens=200), messages)

    assert seen == [[language, save]]


def _inject_transient_hint(messages: list, kind: str) -> list:
    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.agents.middlewares.tool_progress_middleware import ToolProgressMiddleware

    request = SimpleNamespace(
        messages=list(messages),
        system_message=None,
        model=None,
        runtime=SimpleNamespace(context={"thread_id": "t1", "run_id": "r1"}),
        override=lambda **kw: SimpleNamespace(**kw),
    )
    if kind == "progress_hint":
        return ToolProgressMiddleware()._inject_hints(request, ["Tool web_fetch is not producing new results."]).messages
    if kind == "loop_warning":
        return LoopDetectionMiddleware()._inject_warnings(request, ["Tool web_fetch was called repeatedly."]).messages
    if kind == "budget_warning":
        from deerflow.config.token_budget_config import TokenBudgetConfig

        return TokenBudgetMiddleware(TokenBudgetConfig())._inject_warnings(request, ["80% of run token budget used."]).messages
    raise AssertionError(f"unexpected hint kind: {kind}")


@pytest.mark.parametrize("hint_name", ["progress_hint", "loop_warning", "budget_warning"])
def test_transient_framework_hints_at_tail_do_not_move_the_turn_boundary(hint_name: str) -> None:
    from deerflow.agents.middlewares.context_window import trim_messages_to_budget

    messages: list = [SystemMessage(content="sys")]
    for index in range(3):
        messages.append(HumanMessage(content=f"question {index} " + "y" * 600))
        messages.append(AIMessage(content=f"answer {index} " + "z" * 1_200))
    question = HumanMessage(content="compare the fetched pages")
    fetch = AIMessage(content="", tool_calls=[{"id": "fetch-1", "name": "web_fetch", "args": {}}])
    page = ToolMessage(content="page body " * 300, tool_call_id="fetch-1", name="web_fetch")
    messages.extend([question, fetch, page])

    hinted = _inject_transient_hint(messages, hint_name)
    hint = hinted[-1]
    assert hint.name == hint_name

    # Old turns are dropped while the active turn's tool output and trailing hint stay intact.
    seen, _ = _run(ContextBudgetMiddleware(2_400, output_reserve_tokens=200), hinted)
    delivered = seen[0]
    assert len(delivered) < len(hinted)
    assert delivered[-4:] == [question, fetch, page, hint]
    assert "question 0" not in " ".join(str(m.content) for m in delivered)

    # When the active turn itself exceeds the budget, trimming refuses rather than dropping it.
    assert trim_messages_to_budget(hinted, target_tokens=160) is None


def test_caller_message_using_a_hint_name_still_starts_a_new_turn_after_sanitization() -> None:
    from deerflow.agents.middlewares.input_sanitization_middleware import InputSanitizationMiddleware

    sanitizer = InputSanitizationMiddleware()
    caller = sanitizer._sanitize_message(HumanMessage(content="follow up question", name="progress_hint"))
    assert caller is not None
    messages = [
        HumanMessage(content="old question " + "y" * 2_000),
        AIMessage(content="old answer " + "z" * 4_000),
        caller,
    ]

    seen, _ = _run(ContextBudgetMiddleware(1_000, output_reserve_tokens=200), messages)

    assert seen == [[caller]]
