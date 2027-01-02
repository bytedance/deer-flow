from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace

import pytest
from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import tool

from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
from deerflow.agents.middlewares.context_window import trim_messages_for_overflow
from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
from deerflow.subagents.final_turn import FINAL_TURN_NOTICE, FinalTurnMiddleware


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

    request = SimpleNamespace(messages=messages, system_message=None, model=None, tools=[])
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

    request = SimpleNamespace(messages=messages, system_message=None, model=SimpleNamespace(profile={"max_input_tokens": 900}), tools=[])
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
    request = SimpleNamespace(messages=messages, system_message=system_message, model=None, tools=[])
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

    request = SimpleNamespace(messages=messages, system_message=None, model=None, tools=[])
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
    request = SimpleNamespace(messages=messages, system_message=system, model=None, tools=[])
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


def test_usage_metadata_scaling_trims_when_the_raw_estimate_fits() -> None:
    # A prior AI reply carries the provider's real usage. The calibrated counter
    # scales the estimate up (clamped to 1.25x) and the guard trims even though
    # the raw estimate would have passed the budget untouched. The tool-call unit
    # (AI + ToolMessage) is the smallest multi-message slice where scaling still
    # fires, so the trim loop sees the same inflated count and digests the
    # oversized tool output. The same content without provider usage stays
    # untouched, pinning the cause to calibration.
    def build(use_usage: bool) -> list:
        ai = AIMessage(
            content="",
            tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}],
            usage_metadata=({"input_tokens": 900, "output_tokens": 200, "total_tokens": 1100} if use_usage else None),
            response_metadata={"model_provider": "openai"},
        )
        tool = ToolMessage(content="x" * 2000, tool_call_id="call-1", name="read_file")
        return [HumanMessage(content="q" * 100), ai, tool, HumanMessage(content="latest question")]

    raw = count_tokens_approximately(build(True))
    # budget == raw: the raw estimate fits exactly, so an unscaled guard no-ops.
    middleware = ContextBudgetMiddleware(raw + 1, output_reserve_tokens=1)

    # _run snapshots the messages the handler actually receives, i.e. after the
    # middleware has (or has not) trimmed the request copy it passes downstream.
    seen_with_usage, _ = _run(middleware, build(True))
    seen_plain, _ = _run(middleware, build(False))

    delivered_with = seen_with_usage[0]
    delivered_plain = seen_plain[0]
    assert count_tokens_approximately(build(True)) == raw
    # With provider usage the counter scales the estimate up, the guard sees an
    # overrun and trims: the oversized tool output at index 2 is digested down.
    assert len(delivered_with[2].content) < 2000
    # Without provider usage there is no calibration, the raw estimate fits, and
    # the guard passes the request through untouched.
    assert len(delivered_plain[2].content) == 2000


def test_usage_metadata_scaling_trims_singleton_history_without_tool_calls() -> None:
    # Reviewer scenario: a history AI carries provider usage but makes no tool
    # call, so message_units splits every message into a singleton unit. A
    # usage_metadata-scaled counter only scales when a slice is longer than one
    # message, so summing per-unit counts (the old trim loop) stayed at the raw
    # estimate even though the guard's whole-list scaled count was over budget.
    # The guard would then flag an overrun the trim loop could not see and
    # forward the oversized request untouched. Counting the whole surviving
    # list after each drop keeps the two sides consistent.
    def build(use_usage: bool) -> list:
        ai = AIMessage(
            content="reply",
            usage_metadata=({"input_tokens": 900, "output_tokens": 200, "total_tokens": 1100} if use_usage else None),
            response_metadata={"model_provider": "openai"},
        )
        return [HumanMessage(content="x" * 2000), ai, HumanMessage(content="latest question")]

    raw = count_tokens_approximately(build(True))
    middleware = ContextBudgetMiddleware(raw + 1, output_reserve_tokens=1)

    seen_with_usage, _ = _run(middleware, build(True))
    seen_plain, _ = _run(middleware, build(False))

    delivered_with = seen_with_usage[0]
    delivered_plain = seen_plain[0]
    # With provider usage the whole-list scaled count exceeds the budget; the
    # oldest singleton unit (the oversized question) is dropped and the active
    # question stays last.
    assert len(delivered_with) == 2
    assert delivered_with[-1].content == "latest question"
    assert "x" * 2000 not in " ".join(str(message.content) for message in delivered_with)
    # Without provider usage there is no calibration, the raw estimate fits, and
    # the request is passed through untouched.
    assert len(delivered_plain) == 3
    assert "x" * 2000 in str(delivered_plain[0].content)


def _scaled_count(items: list) -> int:
    return count_tokens_approximately(items, use_usage_metadata_scaling=True)


@pytest.mark.parametrize("counter", [count_tokens_approximately, _scaled_count], ids=["builtin", "wrapped"])
def test_trimming_can_fit_with_history_when_the_active_turn_alone_looks_too_large(counter) -> None:
    call, result = _tool_pair()
    call.response_metadata["model_provider"] = "openai"
    call.usage_metadata = {"input_tokens": 290, "output_tokens": 10, "total_tokens": 300}
    active = [HumanMessage("q" * 800), call, result]
    recent = [HumanMessage("h" * 320), AIMessage("ok", response_metadata={"model_provider": "openai"})]
    messages = [HumanMessage("old" * 1000), AIMessage("a" * 400), *recent, *active]
    budget = _scaled_count(recent + active)
    # A shorter prefix raises the multiplier applied to the new tool output.
    assert _scaled_count(active) > budget
    assert _scaled_count(messages[1:]) > budget

    seen, _ = _run(ContextBudgetMiddleware(budget + 1, output_reserve_tokens=1, token_counter=counter), messages)
    assert seen == [recent + active]
    # No suffix fits one token below the minimum. Leave that to overflow recovery.
    seen, _ = _run(ContextBudgetMiddleware(budget, output_reserve_tokens=1, token_counter=counter), messages)
    assert seen == [messages]


def test_elision_marker_can_grow_a_usage_prefix_and_lower_the_total() -> None:
    report = AIMessage("done", response_metadata={"model_provider": "openai"}, usage_metadata={"input_tokens": 280, "output_tokens": 20, "total_tokens": 300})
    messages = [HumanMessage("find it"), *_tool_pair(size=4400), *_tool_pair(size=401), report, HumanMessage("question" * 475)]
    scaled = partial(count_tokens_approximately, use_usage_metadata_scaling=True)

    seen, _ = _run(ContextBudgetMiddleware(1_400, output_reserve_tokens=100), messages)
    delivered = seen[0]
    assert len(delivered) == len(messages)
    # The second synopsis adds a marker for just one elided character.
    # Its longer prefix brings the scaled count down enough to keep both calls.
    assert len(delivered[4].content) > len(messages[4].content)
    assert scaled(delivered) <= 1_300 < scaled([*delivered[:4], *messages[4:]])


def test_shortening_a_result_after_the_usage_report_can_make_both_calls_fit() -> None:
    call, result = _tool_pair(size=2000)
    call.response_metadata["model_provider"] = "openai"
    call.usage_metadata = {"input_tokens": 160, "output_tokens": 20, "total_tokens": 180}
    messages = [HumanMessage("h"), *_tool_pair(size=4400), call, result, HumanMessage("latest")]

    seen, _ = _run(ContextBudgetMiddleware(400, output_reserve_tokens=80), messages)
    # The second result is outside the reported prefix. Shortening it lowers
    # the total without raising the multiplier or dropping an older message.
    assert len(seen[0]) == len(messages)
    assert count_tokens_approximately(seen[0], use_usage_metadata_scaling=True) <= 320


def test_long_history_skips_recounts_but_keeps_the_first_fitting_calibrated_suffix(monkeypatch) -> None:
    history = []
    for i in range(128):
        history.append(HumanMessage(f"Check batch {i}"))
        call, result = _tool_pair(size=80)
        call.response_metadata["model_provider"] = "openai"
        history.extend([call, result])
        history.append(AIMessage("Done", response_metadata={"model_provider": "openai"}, usage_metadata={"input_tokens": 8000, "output_tokens": 10, "total_tokens": 8010}))
    messages = [*history, HumanMessage("Compare the last two batches")]
    # Keep half the batches and the current request. Even after the raw count
    # fits, a sizeable part of the history must go to fit the calibrated count.
    expected = messages[64 * 4 :]
    budget = count_tokens_approximately(expected, use_usage_metadata_scaling=True)
    assert budget > count_tokens_approximately(expected)
    _assert_bounded_recounts(monkeypatch, messages, budget, expected)


@pytest.mark.parametrize("sizes, ratio", [((2000,), 0.98), ((452, 402), 1.08)], ids=["late-scaling", "near-cutoff"])
def test_digesting_many_tool_results_skips_recounts_without_skipping_a_fit(monkeypatch, sizes: tuple[int, ...], ratio: float) -> None:
    from deerflow.agents.middlewares import context_window

    messages = [HumanMessage("Find the affected options")]
    for i in range(128):
        call, result = _tool_pair(size=sizes[i % len(sizes)])
        call.response_metadata["model_provider"] = "openai"
        messages.extend([call, result])
    call, result = _tool_pair(size=400)
    call.response_metadata["model_provider"] = "openai"
    messages.extend([HumanMessage("Continue"), call])
    usage = round(count_tokens_approximately(messages) * ratio)
    call.usage_metadata = {"input_tokens": usage - 10, "output_tokens": 10, "total_tokens": usage}
    messages.append(result)

    # The large results need several edits before calibration kicks in. Near
    # the cutoff the elision marker alternately shrinks and grows the prefix.
    # Just below the reported prefix plus the new result. Force a full scan for the reference.
    budget = usage + count_tokens_approximately([result]) - 1
    expected = context_window.trim_messages_to_budget(messages, target_tokens=budget, token_counter=_scaled_count)
    assert expected is not None
    _assert_bounded_recounts(monkeypatch, messages, budget, expected)


def _assert_bounded_recounts(monkeypatch, messages: list, budget: int, expected: list) -> None:
    from deerflow.agents.middlewares import context_window

    visits = 0

    def tracked(items, **kwargs):
        nonlocal visits
        visits += len(items)
        return count_tokens_approximately(items, **kwargs)

    monkeypatch.setattr(context_window, "count_tokens_approximately", tracked)
    counter = partial(tracked, use_usage_metadata_scaling=True)
    assert context_window.trim_messages_to_budget(messages, target_tokens=budget, token_counter=counter) == expected
    assert visits < 12 * len(messages)


def test_first_drop_that_fits_counts_only_the_protected_turn_unscaled(monkeypatch) -> None:
    from deerflow.agents.middlewares import context_window

    messages = [HumanMessage("old" * 100), AIMessage("previous answer"), HumanMessage("latest")]
    budget = count_tokens_approximately(messages[1:], use_usage_metadata_scaling=True)
    calls = []

    def tracked(items, **kwargs):
        calls.append((len(items), kwargs.get("use_usage_metadata_scaling", False)))
        return count_tokens_approximately(items, **kwargs)

    monkeypatch.setattr(context_window, "count_tokens_approximately", tracked)
    counter = partial(tracked, use_usage_metadata_scaling=True)
    assert context_window.trim_messages_to_budget(messages, target_tokens=budget, token_counter=counter) == messages[1:]
    # Count the protected turn once. Neither the full request nor the first fit
    # needs a second pass over history.
    assert sorted(calls) == [(1, False), (2, True), (3, True)]


@pytest.mark.parametrize("shortfall", [0, 1], ids=["exact-fit", "one-token-over"])
def test_dropping_a_foreign_provider_can_activate_usage_scaling(shortfall: int) -> None:
    foreign = AIMessage("a" * 400, response_metadata={"model_provider": "anthropic"})
    report = AIMessage("b" * 400, response_metadata={"model_provider": "openai"}, usage_metadata={"input_tokens": 950, "output_tokens": 50, "total_tokens": 1000})
    messages = [HumanMessage("old"), foreign, HumanMessage("question"), report, HumanMessage("latest")]
    scaled = partial(count_tokens_approximately, use_usage_metadata_scaling=True)
    budget = scaled(messages[-2:]) - shortfall
    # Removing the first provider makes the estimate rise above the raw count.
    assert scaled(messages[1:]) == count_tokens_approximately(messages[1:]) > budget
    assert count_tokens_approximately(messages[2:]) <= budget < scaled(messages[2:])

    seen, _ = _run(ContextBudgetMiddleware(budget + 1, output_reserve_tokens=1), messages)
    assert seen == [messages[-2:] if not shortfall else messages[-1:]]


def test_dropping_last_usage_report_resets_the_scale_before_dropping_more_history() -> None:
    report = AIMessage("ok", response_metadata={"model_provider": "openai"}, usage_metadata={"input_tokens": 950, "output_tokens": 50, "total_tokens": 1000})
    tail = [HumanMessage("q" * 400), AIMessage("a" * 400, response_metadata={"model_provider": "openai"}), HumanMessage("latest")]
    messages = [HumanMessage("old"), report, *tail]
    budget = count_tokens_approximately([report, *tail])
    assert count_tokens_approximately([report, *tail], use_usage_metadata_scaling=True) > budget

    seen, _ = _run(ContextBudgetMiddleware(budget + 1, output_reserve_tokens=1), messages)
    assert seen == [tail]


def test_partial_subclass_can_override_the_builtin_count() -> None:
    class MessageCounter(partial):
        def __call__(self, messages):
            return len(messages)

    messages = [HumanMessage("old"), AIMessage("answer"), HumanMessage("x" * 50), AIMessage("y" * 50), HumanMessage("new")]
    counter = MessageCounter(count_tokens_approximately, use_usage_metadata_scaling=True)
    seen, _ = _run(ContextBudgetMiddleware(3, output_reserve_tokens=1, token_counter=counter), messages)
    assert seen == [messages[-2:]]


def test_plain_callable_counter_does_not_crash_when_request_carries_tools() -> None:
    # Reviewer: _count_tools routed tool-schema counting through the injected
    # token_counter using langchain-core's tools= keyword. The repo convention
    # is a plain callable (DeerFlowSummarizationMiddleware(token_counter=len)
    # in 40+ tests); such callables accept no keywords and raised
    # TypeError: len() takes no keyword arguments on the first request that
    # carried tools. Tool-schema counting now always uses count_tokens_approximately,
    # so a plain message counter must not break the tool path, whether the
    # request passes through or is trimmed.
    @tool
    def read_file() -> str:
        """Read a file."""
        return ""

    async def deliver(middleware: ContextBudgetMiddleware, messages: list) -> list:
        seen: list[list] = []

        async def handler(request) -> AIMessage:
            seen.append(list(request.messages))
            return AIMessage(content="ok")

        request = SimpleNamespace(messages=messages, system_message=None, model=None, tools=[read_file])
        await middleware.awrap_model_call(request, handler)
        return seen[0]

    # Pass-through: within budget, tools present, no TypeError.
    passthrough = asyncio.run(deliver(ContextBudgetMiddleware(100_000, token_counter=len), [HumanMessage(content="hi")]))
    assert [message.content for message in passthrough] == ["hi"]

    # Trim path: budget leaves room for the tool schemas but the message count
    # (len is the injected counter) still overflows, so the guard trims while
    # tools remain attached. The trim loop calls the plain counter on whole
    # surviving lists and must not crash.
    tool_tokens = count_tokens_approximately([], tools=[read_file])
    over_budget = asyncio.run(deliver(ContextBudgetMiddleware(tool_tokens + 6, output_reserve_tokens=1, token_counter=len), _history(turns=4)))
    assert len(over_budget) < len(_history(turns=4))


def test_message_units_groups_invalid_and_raw_tool_calls_with_tool_results() -> None:
    from deerflow.agents.middlewares.context_window import message_units

    invalid_ai = AIMessage(
        content="",
        tool_calls=[],
        invalid_tool_calls=[{"id": "call_bad", "name": "write_file", "args": "{bad", "error": "invalid json"}],
    )
    invalid_result = ToolMessage(content="error", tool_call_id="call_bad", name="write_file")
    next_user = HumanMessage(content="next")
    assert message_units([invalid_ai, invalid_result, next_user]) == [[invalid_ai, invalid_result], [next_user]]

    raw_ai = AIMessage.model_construct(
        content="",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={"tool_calls": [{"id": "call_raw", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        response_metadata={},
    )
    raw_result = ToolMessage(content="ok", tool_call_id="call_raw", name="bash")
    assert message_units([raw_ai, raw_result, next_user]) == [[raw_ai, raw_result], [next_user]]

    empty_raw_ai = AIMessage(content="plain", tool_calls=[], additional_kwargs={"tool_calls": []})
    non_list_raw_ai = AIMessage(content="plain", tool_calls=[], additional_kwargs={"tool_calls": "none"})
    stray_result = ToolMessage(content="stray", tool_call_id="call_stray", name="bash")
    assert message_units([empty_raw_ai, stray_result]) == [[empty_raw_ai], [stray_result]]
    assert message_units([non_list_raw_ai, stray_result]) == [[non_list_raw_ai], [stray_result]]


def test_dangling_repair_and_context_budget_do_not_leave_orphan_tool_message_for_invalid_tool_calls() -> None:
    from deerflow.agents.middlewares.dangling_tool_call_middleware import DanglingToolCallMiddleware

    class _Request:
        def __init__(self, messages: list) -> None:
            self.messages = messages
            self.system_message = None
            self.model = None
            self.tools = []

        def override(self, **kwargs):
            updated = _Request(kwargs.get("messages", self.messages))
            updated.system_message = kwargs.get("system_message", self.system_message)
            updated.model = kwargs.get("model", self.model)
            updated.tools = kwargs.get("tools", self.tools)
            return updated

    dangling = DanglingToolCallMiddleware()
    budget = ContextBudgetMiddleware(5, output_reserve_tokens=1, token_counter=len)
    messages = [
        SystemMessage(content="sys"),
        AIMessage(
            content="bad call",
            tool_calls=[],
            invalid_tool_calls=[{"id": "call_bad", "name": "write_file", "args": "{bad", "error": "invalid json"}],
        ),
        HumanMessage(content="older"),
        HumanMessage(content="latest"),
    ]

    sync_seen: list[list] = []

    def sync_leaf(req):
        sync_seen.append(list(req.messages))
        return AIMessage(content="ok")

    dangling.wrap_model_call(_Request(messages), lambda req: budget.wrap_model_call(req, sync_leaf))

    async_seen: list[list] = []

    async def async_leaf(req):
        async_seen.append(list(req.messages))
        return AIMessage(content="ok")

    asyncio.run(dangling.awrap_model_call(_Request(messages), lambda req: budget.awrap_model_call(req, async_leaf)))

    for delivered in (sync_seen[0], async_seen[0]):
        assert not [message for message in delivered if isinstance(message, ToolMessage)]
        assert isinstance(delivered[0], SystemMessage)
        assert delivered[-1].content == "latest"


def test_overflow_trim_drops_raw_tool_call_and_tool_result_together() -> None:
    from deerflow.agents.middlewares.context_window import trim_messages_to_budget

    sys_msg = SystemMessage(content="sys")
    raw_ai = AIMessage.model_construct(
        content="",
        type="ai",
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={"tool_calls": [{"id": "call_raw", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        response_metadata={},
    )
    raw_result = ToolMessage(content="out", tool_call_id="call_raw", name="bash")
    latest = HumanMessage(content="latest")

    trimmed = trim_messages_to_budget([sys_msg, raw_ai, raw_result, latest], target_tokens=3, token_counter=len)

    assert trimmed == [sys_msg, latest]


def test_fallback_model_uses_its_own_window_and_output_cap() -> None:
    from deerflow.models.fallbacks import ModelFallback

    primary_model = SimpleNamespace(name="primary")
    small_model = SimpleNamespace(name="small-backup")
    unbounded_model = SimpleNamespace(name="unbounded-backup")
    small_fallback = ModelFallback("small-backup", small_model, context_window=1_200, output_cap=200)
    unbounded_fallback = ModelFallback("unbounded-backup", unbounded_model, context_window=None, output_cap=None)

    primary_config = SimpleNamespace(context_window=200_000, max_tokens=4_096)
    middleware = ContextBudgetMiddleware.from_model_config(
        primary_config,
        fallback_models=(small_fallback, unbounded_fallback),
    )

    messages = _history(turns=8)
    primary_seen: list[list] = []
    small_seen: list[list] = []
    unbounded_seen: list[list] = []

    middleware.wrap_model_call(
        SimpleNamespace(messages=messages, system_message=None, model=primary_model, tools=[]),
        lambda req: (primary_seen.append(list(req.messages)), AIMessage(content="ok"))[1],
    )
    middleware.wrap_model_call(
        SimpleNamespace(messages=messages, system_message=None, model=small_model, tools=[]),
        lambda req: (small_seen.append(list(req.messages)), AIMessage(content="ok"))[1],
    )
    middleware.wrap_model_call(
        SimpleNamespace(messages=messages, system_message=None, model=unbounded_model, tools=[]),
        lambda req: (unbounded_seen.append(list(req.messages)), AIMessage(content="ok"))[1],
    )

    assert len(primary_seen[0]) == len(messages)
    assert len(small_seen[0]) < len(messages)
    assert count_tokens_approximately(small_seen[0]) <= 1_000
    # A fallback without a declared window does not inherit the primary's window.
    assert len(unbounded_seen[0]) == len(messages)
    assert middleware.release_policy_parameters()["fallback_budgets"] == [
        {"name": "small-backup", "context_window": 1_200, "output_cap": 200},
        {"name": "unbounded-backup", "context_window": None, "output_cap": None},
    ]


def test_subagent_and_lead_stacks_mount_fallback_aware_context_budget_inner_of_filter_and_coalescing() -> None:
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware
    from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
    from deerflow.agents.middlewares.system_message_coalescing_middleware import SystemMessageCoalescingMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.models.fallbacks import ModelFallback

    app_config = AppConfig(
        models=[
            ModelConfig(name="primary", use="langchain_openai:ChatOpenAI", model="primary", context_window=200_000, fallbacks=["backup"]),
            ModelConfig(name="backup", use="langchain_openai:ChatOpenAI", model="backup", context_window=16_000, max_tokens=2_048),
        ],
        sandbox=SandboxConfig(use="test"),
    )
    fallback = ModelFallback("backup", SimpleNamespace(name="backup"), context_window=16_000, output_cap=2_048)
    deferred_setup = SimpleNamespace(deferred_names={"mcp_big_tool"}, catalog_hash="hash-1", tool_search_tool=None)

    lead_stack = build_middlewares(
        config={"configurable": {}},
        model_name="primary",
        app_config=app_config,
        deferred_setup=deferred_setup,
        model_fallbacks=(fallback,),
    )
    subagent_stack = build_subagent_runtime_middlewares(
        app_config=app_config,
        model_name="primary",
        deferred_setup=deferred_setup,
        model_fallbacks=(fallback,),
    )

    for stack in (lead_stack, subagent_stack):
        llm_idx = next(i for i, mw in enumerate(stack) if isinstance(mw, LLMErrorHandlingMiddleware))
        filter_idx = next(i for i, mw in enumerate(stack) if isinstance(mw, DeferredToolFilterMiddleware))
        coalesce_idx = next(i for i, mw in enumerate(stack) if isinstance(mw, SystemMessageCoalescingMiddleware))
        budget_idx = next(i for i, mw in enumerate(stack) if isinstance(mw, ContextBudgetMiddleware))
        assert llm_idx < filter_idx < coalesce_idx < budget_idx
        assert stack[llm_idx]._inner_context_budget is True
        assert stack[budget_idx]._fallback_models == (fallback,)


def test_trim_drops_relocated_tool_result_images_with_their_source_calls() -> None:
    from deerflow_extension_api import ContentKind, provenance_kwargs

    from deerflow.agents.middlewares.context_window import message_units, trim_messages_to_budget

    def _screenshot_exchange(idx: int) -> list:
        call_id = f"call-{idx}"
        ai = AIMessage(content="", tool_calls=[{"id": call_id, "name": "screenshot", "args": {}}])
        tool_msg = ToolMessage(
            content=[{"type": "text", "text": "[Image 1: attached in the next user message]"}],
            tool_call_id=call_id,
            name="screenshot",
        )
        relocated = HumanMessage(
            id=f"tool-result-images:{call_id}",
            content=[
                {"type": "text", "text": "Images returned by the tool calls above. " + "x" * 1_200},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{'A' * 1_200}"}},
            ],
            additional_kwargs={"hide_from_ui": True, **provenance_kwargs(ContentKind.IMAGE_PAYLOAD, "tool_result")},
        )
        return [ai, tool_msg, relocated]

    exchange_1 = _screenshot_exchange(1)
    exchange_2 = _screenshot_exchange(2)
    latest_q = HumanMessage(content="current question")

    # Relocated tool-result-images stay grouped with their source AI+Tool unit.
    assert message_units([*exchange_1, *exchange_2]) == [exchange_1, exchange_2]

    # Dropping old exchanges removes their relocated images too (no orphan image message).
    trimmed = trim_messages_to_budget([*exchange_1, *exchange_2, latest_q], target_tokens=count_tokens_approximately([latest_q]) + 10)
    assert trimmed == [latest_q]

    # Partial trim drops the oldest exchange (call + result + image) while keeping the newer one intact.
    mid_budget = count_tokens_approximately([*exchange_2, latest_q]) + 10
    assert count_tokens_approximately([*exchange_1, *exchange_2, latest_q]) > mid_budget
    trimmed_mid = trim_messages_to_budget([*exchange_1, *exchange_2, latest_q], target_tokens=mid_budget)
    assert trimmed_mid == [*exchange_2, latest_q]

    # Active-turn relocated images remain protected while older ones are dropped.
    active_exchange = _screenshot_exchange(3)
    trimmed_active = trim_messages_to_budget(
        [*exchange_1, *exchange_2, latest_q, *active_exchange],
        target_tokens=count_tokens_approximately([latest_q, *active_exchange]) + 10,
    )
    assert trimmed_active == [latest_q, *active_exchange]


def test_trim_messages_for_overflow_numeric_and_heuristic_boundaries() -> None:
    from deerflow.agents.middlewares.context_window import plan_overflow_target, trim_messages_for_overflow

    messages = [
        HumanMessage(content="old question " + "q" * 2_000),
        AIMessage(content="old answer " + "a" * 2_000),
        HumanMessage(content="current question"),
    ]
    msg_tokens = count_tokens_approximately(messages)
    active_tokens = count_tokens_approximately([messages[-1]])

    # 1. Numeric limit where only the 90% margin (7,372) sits below overhead (7,569),
    #    while overhead + active_turn fits inside limit - output_reserve (7,936).
    overhead = 7_569
    current_total = overhead + msg_tokens
    exc = ValueError(f"This model's maximum context length is 8192 tokens. However, you requested {current_total + 256} tokens ({current_total} in the messages, 256 in the completion).")
    res = trim_messages_for_overflow(
        messages,
        exc=exc,
        detail=str(exc),
        current_tokens=current_total,
        fixed_overhead_tokens=overhead,
        output_reserve_tokens=256,
    )
    assert res is not None
    trimmed, budget = res
    assert trimmed == [messages[-1]]
    assert budget == overhead + active_tokens <= 8_192 - 256

    # 2. Numeric limit where output_reserve leaves no room for overhead + active_turn: refuses retry.
    exc_too_tight = ValueError("This model's maximum context length is 8192 tokens.")
    assert (
        trim_messages_for_overflow(
            messages,
            exc=exc_too_tight,
            detail=str(exc_too_tight),
            current_tokens=current_total,
            fixed_overhead_tokens=overhead,
            output_reserve_tokens=700,
        )
        is None
    )
    # Zero remaining input capacity (output_reserve >= limit) never retries even with unit counters.
    assert (
        trim_messages_for_overflow(
            messages,
            exc=exc_too_tight,
            detail=str(exc_too_tight),
            current_tokens=len(messages),
            output_reserve_tokens=8_192,
            token_counter=len,
        )
        is None
    )

    # 3. vLLM lower-bound prompt report ("at least P input tokens") never scales
    #    primary_target or hard_input_limit UP, and scales both DOWN when P > current_tokens.
    lb_smaller = ValueError("This model's maximum context length is 8192 tokens. However, you requested 256 output tokens and your prompt contains at least 9000 input tokens.")
    plan_lb_smaller = plan_overflow_target(lb_smaller, str(lb_smaller), 10_000, output_reserve_tokens=256)
    assert plan_lb_smaller.used_heuristic is False
    assert plan_lb_smaller.primary_target == int(8_192 * 0.9)
    assert plan_lb_smaller.hard_input_limit == 8_192 - 256
    assert plan_lb_smaller.primary_target <= plan_lb_smaller.hard_input_limit

    lb_larger = ValueError("This model's maximum context length is 8192 tokens. However, you requested 256 output tokens and your prompt contains at least 15000 input tokens.")
    plan_lb_larger = plan_overflow_target(lb_larger, str(lb_larger), 10_000, output_reserve_tokens=256)
    assert plan_lb_larger.used_heuristic is False
    assert plan_lb_larger.primary_target == 10_000 * int(8_192 * 0.9) // 15_000
    assert plan_lb_larger.hard_input_limit == 10_000 * (8_192 - 256) // 15_000

    # 4. Unknown limit tries 60% of total first when attainable, and falls back to
    #    reduced-history when fixed overhead makes 60% of total unattainable.
    ten_turns: list = []
    for idx in range(10):
        ten_turns.append(HumanMessage(content=f"q{idx} " + "x" * 820))
        ten_turns.append(AIMessage(content=f"a{idx} " + "y" * 820))
    ten_turns.append(HumanMessage(content="latest"))
    unknown_exc = ValueError("context_length_exceeded")

    res_total60 = trim_messages_for_overflow(
        ten_turns,
        exc=unknown_exc,
        detail="context_length_exceeded",
        current_tokens=4_007 + count_tokens_approximately(ten_turns),
        fixed_overhead_tokens=4_007,
    )
    assert res_total60 is not None
    trimmed_total60, budget_total60 = res_total60
    assert budget_total60 == int((4_007 + count_tokens_approximately(ten_turns)) * 0.6)
    assert 4_007 + count_tokens_approximately(trimmed_total60) <= 6_000

    res_reduced = trim_messages_for_overflow(
        messages,
        exc=unknown_exc,
        detail="context_length_exceeded",
        current_tokens=4_868 + msg_tokens,
        fixed_overhead_tokens=4_868,
    )
    assert res_reduced is not None
    trimmed_reduced, budget_reduced = res_reduced
    assert 4_868 + count_tokens_approximately(trimmed_reduced) < 4_868 + msg_tokens
    assert budget_reduced < 4_868 + msg_tokens


def _final_turn_request(messages: list, message_budget: int) -> list:
    """Return what reaches the model on a subagent's last turn."""
    final_turn = FinalTurnMiddleware(max_turns=2)
    final_turn.before_model({}, None)
    final_turn.before_model({}, None)
    budget = ContextBudgetMiddleware(message_budget + 1024, output_reserve_tokens=1024)
    delivered: list = []
    request = ModelRequest(model=None, messages=messages)
    final_turn.wrap_model_call(request, lambda inner: budget.wrap_model_call(inner, lambda final: delivered.extend(final.messages)))
    return delivered


@pytest.mark.parametrize(
    "opening",
    [
        pytest.param([HumanMessage(content="s" * 200, name="durable_context_data", additional_kwargs={"hide_from_ui": True})], id="request-compacted"),
        pytest.param([], id="no-human-message"),
        pytest.param([HumanMessage(content="research every item")], id="request-present"),
    ],
)
def test_final_turn_notice_does_not_displace_the_last_tool_result(opening: list) -> None:
    evidence = [*opening, *_tool_pair(size=400)]
    tokens = count_tokens_approximately(evidence)

    # Without room for the notice, the evidence is sent on its own.
    assert _final_turn_request(evidence, tokens + 20) == evidence

    roomy = _final_turn_request(evidence, tokens + 200)
    assert roomy[:-1] == evidence
    assert roomy[-1].content == FINAL_TURN_NOTICE


def test_final_turn_notice_is_kept_when_dropping_older_history_makes_room() -> None:
    old = [HumanMessage(content="old question " + "y" * 800), AIMessage(content="old answer " + "z" * 800)]
    current = [HumanMessage(content="research every item"), *_tool_pair(size=400)]

    delivered = _final_turn_request([*old, *current], count_tokens_approximately(current) + 150)

    assert delivered[:-1] == current
    assert delivered[-1].content == FINAL_TURN_NOTICE


@pytest.mark.parametrize("detail", ["maximum context length is 150 tokens", "prompt is too long"])
def test_overflow_retry_drops_the_final_turn_notice_before_the_evidence(detail: str) -> None:
    evidence = [HumanMessage(content="research every item"), *_tool_pair(size=400)]
    rejected = _final_turn_request(evidence, 10_000)

    trimmed, target = trim_messages_for_overflow(rejected, exc=RuntimeError(detail), detail=detail, current_tokens=count_tokens_approximately(rejected))

    assert trimmed == evidence
    # The retry applies the target as its budget and must reach the same request.
    assert _final_turn_request(evidence, target) == evidence


@pytest.mark.parametrize("opening", [[HumanMessage(content="s" * 200, name="durable_context_data", additional_kwargs={"hide_from_ui": True})], []], ids=["request-compacted", "no-human-message"])
def test_subagent_limit_notice_does_not_displace_the_collected_results(opening: list) -> None:
    messages = [*opening, *_tool_pair(size=400), AIMessage(content="[SUBAGENT LIMIT REACHED]")]
    limit = SubagentLimitMiddleware()
    runtime = SimpleNamespace(context={"run_id": "run"})
    dropped = AIMessage(content="", tool_calls=[{"id": "call-2", "name": "task", "args": {}}])
    delegations = [{"id": str(index), "run_id": "run"} for index in range(limit.max_total)]
    limit.after_model({"messages": [dropped], "delegations": delegations}, runtime)
    budget = ContextBudgetMiddleware(count_tokens_approximately(messages) + 20 + 1024, output_reserve_tokens=1024)
    delivered: list = []
    request = ModelRequest(model=None, messages=messages, state={"messages": messages}, runtime=runtime)

    limit.wrap_model_call(request, lambda inner: budget.wrap_model_call(inner, lambda final: delivered.extend(final.messages)))

    assert delivered[:-1] == messages
    assert delivered[-1].name == "subagent_limit_notice"
