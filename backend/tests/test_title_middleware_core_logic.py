"""Core behavior tests for TitleMiddleware."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.constants import TAG_NOSTREAM

from deerflow.agents.middlewares import title_middleware as title_middleware_module
from deerflow.agents.middlewares.dynamic_context_middleware import _DYNAMIC_CONTEXT_REMINDER_KEY
from deerflow.agents.middlewares.title_middleware import TitleMiddleware
from deerflow.agents.middlewares.todo_middleware import TodoMiddleware
from deerflow.config.title_config import TitleConfig, get_title_config, set_title_config
from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_step_text", ["", "Let me look that up."])
async def test_configured_title_model_receives_the_final_reply_after_tools(monkeypatch, tool_step_text):
    events = []

    @tool
    def lookup() -> str:
        """Get the requested information."""
        events.append("tool")
        return "lookup result"

    async def title_model(prompt, **kwargs):
        events.append(prompt)
        return AIMessage(content="Resolved conversation title")

    monkeypatch.setattr(title_middleware_module, "create_chat_model", lambda **_: SimpleNamespace(ainvoke=title_model))
    model = build_single_tool_call_model(tool_name="lookup", tool_args={}, final_text="The final answer is available.")
    model.responses[0].content = tool_step_text
    graph = create_agent(
        model=model,
        tools=[lookup],
        middleware=[TitleMiddleware(title_config=TitleConfig(model_name="test-title-model"))],
    )
    output = await graph.ainvoke({"messages": [HumanMessage(content="Please look up the result")]})

    assert output["title"] == "Resolved conversation title"
    assert len(events) == 2
    assert events[0] == "tool"
    assert "The final answer is available." in events[1]


@pytest.mark.asyncio
async def test_return_direct_tool_end_keeps_local_title_without_calling_title_model(monkeypatch):
    @tool(return_direct=True)
    def lookup() -> str:
        """Get the requested information."""
        return "lookup result"

    create_title_model = MagicMock()
    monkeypatch.setattr(title_middleware_module, "create_chat_model", create_title_model)
    graph = create_agent(
        model=build_single_tool_call_model(tool_name="lookup", tool_args={}),
        tools=[lookup],
        middleware=[TitleMiddleware(title_config=TitleConfig(model_name="test-title-model"))],
    )
    state = await graph.ainvoke({"messages": [HumanMessage(content="Please look up the result")]})

    assert state["title"] == "Please look up the result"
    assert state["messages"][-1].type == "tool"
    create_title_model.assert_not_called()


@pytest.mark.asyncio
async def test_title_waits_for_todo_continuation_after_text_only_progress(monkeypatch):
    title_model = AsyncMock(return_value=AIMessage(content="Completed task"))
    monkeypatch.setattr(title_middleware_module, "create_chat_model", lambda **_: SimpleNamespace(ainvoke=title_model))
    todos = TodoMiddleware()
    monkeypatch.setattr(todos, "_MAX_COMPLETION_REMINDERS", 1)
    graph = create_agent(
        model=FakeToolCallingModel(responses=[AIMessage(content="Still working"), AIMessage(content="Finished report")]),
        middleware=[todos, TitleMiddleware(title_config=TitleConfig(model_name="test-title-model"))],
    )
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Prepare report")], "todos": [{"content": "Prepare report", "status": "in_progress"}]},
        context={},
    )
    assert result["title"] == "Completed task"
    title_model.assert_awaited_once()
    prompt = title_model.await_args.args[0]
    assert "Finished report" in prompt
    assert "Still working" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [True, False])
async def test_title_prompt_excludes_reasoning_blocks(monkeypatch, visible):
    title_model = AsyncMock(return_value=AIMessage(content="Model title"))
    monkeypatch.setattr(title_middleware_module, "create_chat_model", lambda **_: SimpleNamespace(ainvoke=title_model))
    blocks = [{"type": "reasoning", "text": "Private reasoning"}]
    if visible:
        blocks.append({"type": "text", "text": "Public answer"})
    middleware = TitleMiddleware(title_config=TitleConfig(model_name="title-model"))
    result = await middleware.aafter_agent({"messages": [HumanMessage(content="My question"), AIMessage(content=blocks)]}, MagicMock())
    if visible:
        assert result == {"title": "Model title"}
        prompt = title_model.await_args.args[0]
        assert "Public answer" in prompt
        assert "Private reasoning" not in prompt
    else:
        assert result == {"title": "My question"}
        title_model.assert_not_awaited()


@pytest.mark.parametrize("serialized", [False, True])
def test_compaction_reminder_preserves_first_user_turn_for_fallback(serialized):
    middleware = TitleMiddleware(title_config=TitleConfig())
    reminder = HumanMessage(name="todo_reminder", content="Pending todos", additional_kwargs={"hide_from_ui": True})
    messages = [HumanMessage(content="My task"), reminder.model_dump() if serialized else reminder]
    assert middleware.after_agent({"messages": messages}, MagicMock()) == {"title": "My task"}
    messages.append(HumanMessage(content="Another task"))
    assert middleware.after_agent({"messages": messages}, MagicMock()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("serialized", [False, True])
async def test_user_instruction_during_tool_execution_stays_in_first_turn(monkeypatch, serialized):
    title_model = AsyncMock(return_value=AIMessage(content="Report title"))
    monkeypatch.setattr(title_middleware_module, "create_chat_model", lambda **_: SimpleNamespace(ainvoke=title_model))
    middleware = TitleMiddleware(title_config=TitleConfig(model_name="title-model"))
    instruction = HumanMessage(content="Include totals", additional_kwargs={"run_input_id": "i1", "run_input_source": "user", "run_id": "r1"})
    messages = [
        HumanMessage(content="Prepare the report"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "tool1"}]),
        instruction.model_dump() if serialized else instruction,
        AIMessage(content="The total is ten"),
    ]
    assert await middleware.aafter_agent({"messages": messages}, MagicMock()) == {"title": "Report title"}
    prompt = title_model.await_args.args[0]
    assert "Prepare the report" in prompt and "The total is ten" in prompt
    messages.append(HumanMessage(content="Start a different report"))
    assert await middleware.aafter_agent({"messages": messages}, MagicMock()) is None
    title_model.assert_awaited_once()


def _clone_title_config(config: TitleConfig) -> TitleConfig:
    # Avoid mutating shared global config objects across tests.
    return TitleConfig(**config.model_dump())


def _set_test_title_config(**overrides) -> TitleConfig:
    config = _clone_title_config(get_title_config())
    for key, value in overrides.items():
        setattr(config, key, value)
    set_title_config(config)
    return config


class TestTitleMiddlewareCoreLogic:
    def setup_method(self):
        # Title config is a global singleton; snapshot and restore for test isolation.
        self._original = _clone_title_config(get_title_config())

    def teardown_method(self):
        set_title_config(self._original)

    def test_should_generate_title_for_first_complete_exchange(self):
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="帮我总结这段代码"),
                AIMessage(content="好的，我先看结构"),
            ]
        }

        assert middleware._should_generate_title(state) is True

    def test_should_generate_title_with_dynamic_context_reminder(self):
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="<system-reminder>\n<memory>User prefers Python.</memory>\n</system-reminder>",
                    additional_kwargs={_DYNAMIC_CONTEXT_REMINDER_KEY: True},
                ),
                HumanMessage(content="帮我总结这段代码"),
                AIMessage(content="好的，我先看结构"),
            ]
        }

        assert middleware._should_generate_title(state) is True

    @pytest.mark.parametrize(
        "message",
        [
            HumanMessage(
                content="<current_uploads>\nThe following files were uploaded in this message:\n\n- report.pdf\n</current_uploads>\n\n分析这份报告",
                additional_kwargs={ORIGINAL_USER_CONTENT_KEY: "分析这份报告"},
            ),
            {
                "type": "human",
                "content": "<current_uploads>\n...\n</current_uploads>\n\n分析这份报告",
                "additional_kwargs": {ORIGINAL_USER_CONTENT_KEY: "分析这份报告"},
            },
        ],
        ids=["langchain-message", "checkpoint-dict"],
    )
    def test_title_uses_original_user_content_when_upload_context_is_injected(self, message):
        middleware = TitleMiddleware()

        state = {
            "messages": [message, AIMessage(content="好的，我来分析报告")],
        }

        assert middleware._get_title_user_message(state) == "分析这份报告"

    def test_attachment_only_single_file_uses_filename_as_local_title(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="<current_uploads>\nThe following files were uploaded in this message:\n\n- report.pdf\n</current_uploads>\n\n",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "report.pdf"}],
                    },
                ),
                AIMessage(content="好的，我来分析 report.pdf"),
            ],
            "uploaded_files": [{"filename": "report.pdf"}],
        }

        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "report.pdf"}

    def test_interrupted_attachment_only_title_uses_filename(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={ORIGINAL_USER_CONTENT_KEY: ""},
                ),
            ],
            "uploaded_files": [{"filename": "report.pdf", "path": "/mnt/user-data/uploads/report.pdf"}],
        }

        assert middleware._generate_title_result(state, allow_partial_exchange=True) == {"title": "report.pdf"}

    @pytest.mark.parametrize("original_user_content", ["", " \t\n"], ids=["empty", "whitespace-only"])
    def test_attachment_only_title_skips_configured_title_model(self, monkeypatch, original_user_content):
        _set_test_title_config(enabled=True, model_name="title-model")
        middleware = TitleMiddleware()
        create_model = MagicMock()
        monkeypatch.setattr(title_middleware_module, "create_chat_model", create_model)
        state = {
            "messages": [
                HumanMessage(
                    content="<current_uploads>\nThe following files were uploaded in this message:\n\n- report.pdf\n</current_uploads>\n\n",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: original_user_content,
                        "files": [{"filename": "report.pdf"}],
                    },
                ),
                AIMessage(content="好的，我来分析 report.pdf"),
            ],
            "uploaded_files": [{"filename": "report.pdf"}],
        }

        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "report.pdf"}
        create_model.assert_not_called()

    def test_attachment_only_multiple_files_uses_count_title(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "report.pdf"}, {"filename": "data.csv"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [{"filename": "report.pdf"}, {"filename": "data.csv"}],
        }

        assert middleware._generate_title_result(state) == {"title": "2 files uploaded"}

    @pytest.mark.parametrize("generate_async", [False, True], ids=["sync", "async"])
    def test_attachment_only_multiple_files_respects_title_max_chars(self, generate_async):
        config = _set_test_title_config(enabled=True, model_name=None, max_chars=10)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="", additional_kwargs={ORIGINAL_USER_CONTENT_KEY: ""}),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [
                {"filename": "report.pdf", "path": "/mnt/user-data/uploads/report.pdf"},
                {"filename": "data.csv", "path": "/mnt/user-data/uploads/data.csv"},
            ],
        }

        result = asyncio.run(middleware._agenerate_title_result(state)) if generate_async else middleware._generate_title_result(state)

        assert result == {"title": "2 files"}
        assert len(result["title"]) <= config.max_chars

    def test_attachment_only_duplicate_paths_are_counted_once_before_name_cleanup(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="", additional_kwargs={ORIGINAL_USER_CONTENT_KEY: ""}),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [
                {"filename": "report.pdf", "path": "/mnt/user-data/uploads/report.pdf"},
                {"filename": "report.pdf", "path": "/mnt/user-data/uploads/report.pdf"},
            ],
        }

        assert middleware._generate_title_result(state) == {"title": "report.pdf"}

    def test_attachment_only_distinct_paths_with_same_cleaned_name_are_not_deduplicated(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="", additional_kwargs={ORIGINAL_USER_CONTENT_KEY: ""}),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [
                {"filename": "a\tb.pdf", "path": "/mnt/user-data/uploads/a\tb.pdf"},
                {"filename": "a b.pdf", "path": "/mnt/user-data/uploads/a b.pdf"},
            ],
        }

        assert middleware._generate_title_result(state) == {"title": "2 files uploaded"}

    def test_attachment_only_without_valid_filename_falls_back_to_new_conversation(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "../not-an-upload.txt"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [],
        }

        assert middleware._generate_title_result(state) == {"title": "New Conversation"}

    def test_attachment_filename_title_cleans_controls_and_preserves_extension_when_truncated(self):
        config = _set_test_title_config(enabled=True, model_name=None, max_chars=20)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "quarterly\nreport\twith-extra-details.xlsx"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [{"filename": "quarterly\nreport\twith-extra-details.xlsx"}],
        }

        assert middleware._generate_title_result(state) == {"title": "quarterly rep...xlsx"}
        assert len(middleware._attachment_only_title(state) or "") <= config.max_chars

    def test_attachment_filename_without_suffix_respects_configured_max_chars(self):
        config = _set_test_title_config(enabled=True, model_name=None, max_chars=60)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="", additional_kwargs={ORIGINAL_USER_CONTENT_KEY: ""}),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [{"filename": "x" * 70}],
        }

        result = middleware._generate_title_result(state)

        assert result == {"title": "x" * 57 + "..."}
        assert len(result["title"]) == config.max_chars

    def test_attachment_filename_title_preserves_percent_and_unicode(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "2026%预算报告（最终版）.xlsx"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [{"filename": "2026%预算报告（最终版）.xlsx"}],
        }

        assert middleware._generate_title_result(state) == {"title": "2026%预算报告（最终版）.xlsx"}

    def test_user_text_title_takes_precedence_over_attachment_filename(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="<current_uploads>\n...\n</current_uploads>\n\nAnalyze this report",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "Analyze this report",
                        "files": [{"filename": "report.pdf"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [{"filename": "report.pdf"}],
        }

        assert middleware._generate_title_result(state) == {"title": "Analyze this report"}

    def test_attachment_filename_metadata_is_ignored_without_validated_upload_state(self):
        _set_test_title_config(enabled=True, model_name=None)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="",
                    additional_kwargs={
                        ORIGINAL_USER_CONTENT_KEY: "",
                        "files": [{"filename": "unverified.pdf"}],
                    },
                ),
                AIMessage(content="好的"),
            ],
            "uploaded_files": [],
        }

        assert middleware._generate_title_result(state) == {"title": "New Conversation"}

    def test_title_preserves_structured_content_without_original_user_content(self):
        middleware = TitleMiddleware()
        state = {
            "messages": [
                {
                    "type": "human",
                    "content": [{"type": "text", "content": "嵌套的用户请求"}],
                },
                {"type": "ai", "content": "好的"},
            ]
        }

        assert middleware._get_title_user_message(state) == "嵌套的用户请求"

    def test_should_not_generate_title_when_disabled_or_already_set(self):
        middleware = TitleMiddleware()

        _set_test_title_config(enabled=False)
        disabled_state = {
            "messages": [HumanMessage(content="Q"), AIMessage(content="A")],
            "title": None,
        }
        assert middleware._should_generate_title(disabled_state) is False

        _set_test_title_config(enabled=True)
        titled_state = {
            "messages": [HumanMessage(content="Q"), AIMessage(content="A")],
            "title": "Existing Title",
        }
        assert middleware._should_generate_title(titled_state) is False

    def test_should_not_generate_title_after_second_user_turn(self):
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="第一问"),
                AIMessage(content="第一答"),
                HumanMessage(content="第二问"),
                AIMessage(content="第二答"),
            ]
        }

        assert middleware._should_generate_title(state) is False

    def test_generate_title_uses_async_model_and_respects_max_chars(self, monkeypatch):
        _set_test_title_config(max_chars=12, model_name="title-model")
        middleware = TitleMiddleware()
        model = MagicMock()
        model.ainvoke = AsyncMock(return_value=AIMessage(content="短标题"))
        monkeypatch.setattr(title_middleware_module, "create_chat_model", MagicMock(return_value=model))

        state = {
            "messages": [
                HumanMessage(content="请帮我写一个很长很长的脚本标题"),
                AIMessage(content="好的，先确认需求"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))
        title = result["title"]

        assert title == "短标题"
        title_middleware_module.create_chat_model.assert_called_once_with(name="title-model", thinking_enabled=False, attach_tracing=False)
        model.ainvoke.assert_awaited_once()
        assert model.ainvoke.await_args.kwargs["config"] == {
            "run_name": "title_agent",
            "tags": ["middleware:title", TAG_NOSTREAM],
        }

    def test_title_model_config_preserves_parent_tags_and_adds_nostream(self, monkeypatch):
        middleware = TitleMiddleware()
        monkeypatch.setattr(
            title_middleware_module,
            "get_config",
            MagicMock(return_value={"tags": ["parent"]}),
        )

        config = middleware._get_runnable_config()

        assert config["run_name"] == "title_agent"
        assert config["tags"] == ["parent", "middleware:title", TAG_NOSTREAM]

    def test_generate_title_uses_explicit_app_config_without_global_config(self, monkeypatch):
        title_config = TitleConfig(enabled=True, model_name="title-model", max_chars=20)
        app_config = SimpleNamespace(title=title_config)
        middleware = TitleMiddleware(app_config=app_config)
        model = MagicMock()
        model.ainvoke = AsyncMock(return_value=AIMessage(content="显式标题"))

        def fail_get_title_config():
            raise AssertionError("ambient get_title_config() must not be used when app_config is explicit")

        monkeypatch.setattr(title_middleware_module, "get_title_config", fail_get_title_config)
        monkeypatch.setattr(title_middleware_module, "create_chat_model", MagicMock(return_value=model))

        state = {
            "messages": [
                HumanMessage(content="请帮我写一个标题"),
                AIMessage(content="好的"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "显式标题"}
        title_middleware_module.create_chat_model.assert_called_once_with(
            name="title-model",
            thinking_enabled=False,
            attach_tracing=False,
            app_config=app_config,
        )

    def test_generate_title_normalizes_structured_message_content(self, monkeypatch):
        _set_test_title_config(max_chars=20, model_name="title-model")
        middleware = TitleMiddleware()
        model = MagicMock()
        model.ainvoke = AsyncMock(return_value=AIMessage(content="请帮我总结这段代码"))
        monkeypatch.setattr(title_middleware_module, "create_chat_model", MagicMock(return_value=model))

        state = {
            "messages": [
                HumanMessage(content=[{"type": "text", "text": "请帮我总结这段代码"}]),
                AIMessage(content=[{"type": "text", "text": "好的，先看结构"}]),
            ]
        }

        result = asyncio.run(middleware._agenerate_title_result(state))
        title = result["title"]

        assert title == "请帮我总结这段代码"

    @pytest.mark.parametrize(
        ("model_title", "expected"),
        [
            ("Plan the\nbudget review", "Plan the budget review"),
            ('"Plan the budget\treview"\n', "Plan the budget review"),
        ],
    )
    def test_generate_title_collapses_line_breaks_in_model_title(self, monkeypatch, model_title, expected):
        _set_test_title_config(max_chars=40, model_name="title-model")
        middleware = TitleMiddleware()
        model = MagicMock()
        model.ainvoke = AsyncMock(return_value=AIMessage(content=model_title))
        monkeypatch.setattr(title_middleware_module, "create_chat_model", MagicMock(return_value=model))

        state = {
            "messages": [
                HumanMessage(content="Help me plan the budget review"),
                AIMessage(content="Sure"),
            ]
        }

        assert asyncio.run(middleware._agenerate_title_result(state)) == {"title": expected}

    def test_generate_title_fallback_for_long_message(self, monkeypatch):
        _set_test_title_config(max_chars=20, model_name="title-model")
        middleware = TitleMiddleware()
        model = MagicMock()
        model.ainvoke = AsyncMock(side_effect=RuntimeError("model unavailable"))
        monkeypatch.setattr(title_middleware_module, "create_chat_model", MagicMock(return_value=model))

        state = {
            "messages": [
                HumanMessage(content="这是一个非常长的问题描述，需要被截断以形成fallback标题"),
                AIMessage(content="收到"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))
        title = result["title"]

        # Assert behavior (truncated fallback + ellipsis) without overfitting exact text.
        assert title.endswith("...")
        assert title.startswith("这是一个非常长的问题描述")

    def test_aafter_model_uses_local_fallback_when_no_title_model_is_configured(self, monkeypatch):
        """Default async path must not block stream completion on a second LLM call."""
        _set_test_title_config(max_chars=20, model_name=None)
        middleware = TitleMiddleware()
        create_chat_model = MagicMock()
        monkeypatch.setattr(title_middleware_module, "create_chat_model", create_chat_model)

        state = {
            "messages": [
                HumanMessage(content="请帮我写测试"),
                AIMessage(content="好的"),
            ]
        }
        result = asyncio.run(middleware.aafter_model(state, runtime=MagicMock()))

        assert result == {"title": "请帮我写测试"}
        create_chat_model.assert_not_called()

    def test_async_generate_title_result_uses_local_fallback_without_model_name(self, monkeypatch):
        """The default async helper path avoids the hidden title-model LLM call."""
        _set_test_title_config(max_chars=20, model_name=None)
        middleware = TitleMiddleware()
        create_chat_model = MagicMock()
        monkeypatch.setattr(title_middleware_module, "create_chat_model", create_chat_model)

        state = {
            "messages": [
                HumanMessage(content="流式回答结束后不要再等待标题模型"),
                AIMessage(content="好的"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "流式回答结束后不要再等待标题模型"}
        create_chat_model.assert_not_called()

    def test_async_local_fallback_does_not_format_unused_prompt_template(self, monkeypatch):
        """Local fallback should not depend on the LLM prompt template."""
        _set_test_title_config(max_chars=20, model_name=None, prompt_template="{missing_placeholder}")
        middleware = TitleMiddleware()
        create_chat_model = MagicMock()
        monkeypatch.setattr(title_middleware_module, "create_chat_model", create_chat_model)

        state = {
            "messages": [
                HumanMessage(content="默认标题路径不应读取模型 prompt"),
                AIMessage(content="好的"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "默认标题路径不应读取模型 prompt"}
        create_chat_model.assert_not_called()

    def test_async_title_model_falls_back_when_prompt_template_is_invalid(self, monkeypatch):
        """Opt-in LLM title generation still degrades locally on template errors."""
        _set_test_title_config(max_chars=20, model_name="title-model", prompt_template="{usr_msg}")
        middleware = TitleMiddleware()
        create_chat_model = MagicMock()
        monkeypatch.setattr(title_middleware_module, "create_chat_model", create_chat_model)

        state = {
            "messages": [
                HumanMessage(content="请帮我写测试"),
                AIMessage(content="好的"),
            ]
        }
        result = asyncio.run(middleware._agenerate_title_result(state))

        assert result == {"title": "请帮我写测试"}
        create_chat_model.assert_not_called()

    def test_after_model_sync_delegates_to_sync_helper(self, monkeypatch):
        middleware = TitleMiddleware()

        monkeypatch.setattr(middleware, "_generate_title_result", MagicMock(return_value={"title": "同步标题"}))
        result = middleware.after_model({"messages": []}, runtime=MagicMock())
        assert result == {"title": "同步标题"}

        monkeypatch.setattr(middleware, "_generate_title_result", MagicMock(return_value=None))
        assert middleware.after_model({"messages": []}, runtime=MagicMock()) is None

    def test_sync_generate_title_uses_fallback_without_model(self):
        """Sync path avoids LLM calls and derives a local fallback title."""
        _set_test_title_config(max_chars=20)
        middleware = TitleMiddleware()

        state = {
            "messages": [
                HumanMessage(content="请帮我写测试"),
                AIMessage(content="好的"),
            ]
        }
        result = middleware._generate_title_result(state)
        assert result == {"title": "请帮我写测试"}

    def test_sync_generate_title_respects_fallback_truncation(self):
        """Sync fallback path still respects max_chars truncation rules."""
        _set_test_title_config(max_chars=50)
        middleware = TitleMiddleware()

        state = {
            "messages": [
                HumanMessage(content="这是一个非常长的问题描述，需要被截断以形成fallback标题，而且这里继续补充更多上下文，确保超过本地fallback截断阈值"),
                AIMessage(content="回复"),
            ]
        }
        result = middleware._generate_title_result(state)
        assert result["title"].endswith("...")
        assert result["title"].startswith("这是一个非常长的问题描述")
        assert len(result["title"]) <= 50

    @pytest.mark.parametrize("max_chars", [10, 20, 40, 49, 50, 52, 53, 60, 200])
    def test_fallback_title_never_exceeds_max_chars(self, max_chars):
        """``max_chars`` bounds the fallback title, not just its body.

        The ellipsis is part of the returned title, so a body of exactly
        ``min(max_chars, 50)`` characters overshot the configured cap by three.
        ``model_name: null`` is the shipped default, so this is the path every
        title takes out of the box -- not an error branch.
        """
        _set_test_title_config(max_chars=max_chars, model_name=None)
        middleware = TitleMiddleware()

        title = middleware._fallback_title("x" * 200)

        assert len(title) <= max_chars
        assert title.endswith("...")

    @pytest.mark.parametrize("max_chars", [10, 20, 50])
    def test_fallback_title_honours_the_same_cap_as_the_model_path(self, max_chars):
        """Both title paths read ``config.max_chars``; both must respect it.

        ``_parse_title`` slices the model's answer to ``max_chars`` exactly. The
        local path is the other half of the same contract.
        """
        _set_test_title_config(max_chars=max_chars, model_name=None)
        middleware = TitleMiddleware()
        long_text = "x" * 200

        assert len(middleware._parse_title(long_text)) <= max_chars
        assert len(middleware._fallback_title(long_text)) <= max_chars

    def test_fallback_title_keeps_default_config_output_unchanged(self):
        """The default ``max_chars=60`` leaves room for the ellipsis already.

        Reserving that room must not shorten titles that were never over the
        cap, so the shipped configuration keeps emitting a 50-character body.
        """
        _set_test_title_config(max_chars=60, model_name=None)
        middleware = TitleMiddleware()

        title = middleware._fallback_title("x" * 200)

        assert title == "x" * 50 + "..."

    @pytest.mark.parametrize(
        ("user_message", "expected_title"),
        [
            ("Hi,\n\nplease review this:\n\tdef f(): pass", "Hi, please review this: def f(): pass"),
            ("\n\n  hello world  \n", "hello world"),
            (" " * 60 + "Quarterly report", "Quarterly report"),
            ("line one\r\n" * 20, "line one line one line one line one line one line..."),
        ],
        ids=["line-breaks-and-tab", "surrounding-whitespace", "leading-whitespace-past-the-cut", "cut-after-collapsing"],
    )
    def test_fallback_title_is_a_single_line(self, user_message, expected_title):
        """The local title is a one-line label, as the attachment title already is.

        ``model_name: null`` is the shipped default, so a multi-line first
        message put its line breaks into the title, and enough leading
        whitespace left a title made of the ellipsis alone.
        """
        _set_test_title_config(max_chars=60, model_name=None)
        middleware = TitleMiddleware()
        state = {"messages": [HumanMessage(content=user_message), AIMessage(content="ok")]}

        assert middleware.after_model(state, runtime=MagicMock()) == {"title": expected_title}

    def test_parse_title_strips_think_tags(self):
        """Title model responses with <think>...</think> blocks are stripped before use."""
        middleware = TitleMiddleware()
        raw = "<think>用户想要研究贵阳发展情况。我需要使用 deep-research skill。</think>贵阳近5年发展报告研究"
        result = middleware._parse_title(raw)
        assert "<think>" not in result
        assert result == "贵阳近5年发展报告研究"

    def test_parse_title_strips_think_tags_only_response(self):
        """If model only outputs a think block and nothing else, title is empty string."""
        middleware = TitleMiddleware()
        raw = "<think>just thinking, no real title</think>"
        result = middleware._parse_title(raw)
        assert result == ""

    def test_build_title_prompt_strips_assistant_think_tags(self):
        """<think> blocks in assistant messages are stripped before being included in the title prompt."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(content="贵阳发展报告研究"),
                AIMessage(content="<think>分析用户需求</think>我将为您研究贵阳的发展情况。"),
            ]
        }
        prompt, _ = middleware._build_title_prompt(state)
        assert "<think>" not in prompt

    def test_build_title_prompt_uses_real_user_message_with_dynamic_context_reminder(self):
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                HumanMessage(
                    content="<system-reminder>\n<memory>User prefers Python.</memory>\n</system-reminder>",
                    additional_kwargs={_DYNAMIC_CONTEXT_REMINDER_KEY: True},
                ),
                HumanMessage(content="请帮我写测试"),
                AIMessage(content="好的"),
            ]
        }

        prompt, user_msg = middleware._build_title_prompt(state)
        assert user_msg == "请帮我写测试"
        assert "<system-reminder>" not in prompt
        assert "User prefers Python" not in prompt

    def test_should_generate_title_partial_exchange_allows_user_only(self):
        """Interrupted-run path can produce a fallback from a lone human message."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {"messages": [HumanMessage(content="只有人类消息，AI 还没回复")]}

        assert middleware._should_generate_title(state) is False
        assert middleware._should_generate_title(state, allow_partial_exchange=True) is True

    def test_should_generate_title_partial_exchange_skips_when_titled(self):
        """Existing title still wins, even on the interrupted-run path."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [HumanMessage(content="问题")],
            "title": "Already set",
        }
        assert middleware._should_generate_title(state, allow_partial_exchange=True) is False

    def test_should_generate_title_handles_dict_messages(self):
        """Checkpoint channel_values store messages as dicts; the middleware must accept them."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                {"type": "human", "content": "问"},
                {"type": "ai", "content": "答"},
            ]
        }
        assert middleware._should_generate_title(state) is True

    def test_sync_generate_title_from_dict_messages(self):
        """Sync fallback path can derive title text from dict-form messages."""
        _set_test_title_config(max_chars=20)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                {"role": "user", "content": "请帮我写测试"},
                {"role": "assistant", "content": "好的"},
            ]
        }
        assert middleware._generate_title_result(state) == {"title": "请帮我写测试"}

    def test_should_generate_title_handles_none_messages_channel(self):
        """A checkpoint with ``messages=None`` (partially-initialized state) must not crash."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        # ``messages`` key exists but is None — ``state.get("messages", [])`` would
        # have returned ``None`` (default only applies on missing key), so this
        # exercises the ``or []`` coercion the helper relies on.
        state = {"messages": None}

        assert middleware._should_generate_title(state) is False
        assert middleware._should_generate_title(state, allow_partial_exchange=True) is False

    def test_build_title_prompt_handles_none_messages_channel(self):
        """``_build_title_prompt`` must also tolerate a None messages channel."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {"messages": None}

        prompt, user_msg = middleware._build_title_prompt(state)
        assert user_msg == ""
        # Prompt is still well-formed — just empty user/assistant slots.
        assert "{user_msg}" not in prompt  # the template was formatted, not left raw

    def test_should_generate_title_dict_messages_role_normalization(self):
        """Dict-form messages may use either ``type`` or ``role``; both must map correctly."""
        _set_test_title_config(enabled=True)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                # ``role: user`` should be normalized to ``human``
                {"role": "user", "content": "Q"},
                # ``role: assistant`` should be normalized to ``ai``
                {"role": "assistant", "content": "A"},
            ]
        }
        assert middleware._should_generate_title(state) is True

    def test_partial_exchange_with_dict_human_message(self):
        """Interrupted-run path must accept a lone dict-form first-turn user message."""
        _set_test_title_config(enabled=True, max_chars=20)
        middleware = TitleMiddleware()
        state = {"messages": [{"role": "user", "content": "请帮我写测试"}]}

        result = middleware._generate_title_result(state, allow_partial_exchange=True)
        assert result == {"title": "请帮我写测试"}

    def test_partial_exchange_ignores_dict_dynamic_context_reminder(self):
        """Checkpoint dicts can include hidden memory reminders that should not count as real user turns."""
        _set_test_title_config(enabled=True, max_chars=20)
        middleware = TitleMiddleware()
        state = {
            "messages": [
                {
                    "type": "human",
                    "content": "<memory>User prefers concise titles.</memory>",
                    "additional_kwargs": {"hide_from_ui": True, _DYNAMIC_CONTEXT_REMINDER_KEY: True},
                },
                {"type": "human", "content": "请帮我写测试", "additional_kwargs": {}},
            ]
        }

        assert middleware._should_generate_title(state, allow_partial_exchange=True) is True
        assert middleware._generate_title_result(state, allow_partial_exchange=True) == {"title": "请帮我写测试"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "response", "expected"),
        [
            ("好的", "<think>用户想研究贵阳。</think>贵阳发展研究", "贵阳发展研究"),
            ("好的", "<THINK>unfinished", "请帮我研究贵阳近5年发展情况"),
            ("<think>unfinished", None, "请帮我研究贵阳近5年发展情况"),
            ("    <think>unfinished", None, "请帮我研究贵阳近5年发展情况"),
            ("好的", "\t<think>unfinished", "请帮我研究贵阳近5年发展情况"),
            ("<think>r</think>  ", None, "请帮我研究贵阳近5年发展情况"),
            ("好的", "<think>r</think>  ", "请帮我研究贵阳近5年发展情况"),
            ("好的", "    <think>done</think>Useful title", "Useful title"),
            ("Example:\n    <think>literal", "XML example", "XML example"),
            ("好的", "Using <think> in XML", "Using <think> in XML"),
        ],
    )
    async def test_generate_title_async_strips_think_tags_in_response(self, monkeypatch, answer, response, expected):
        middleware = TitleMiddleware(title_config=TitleConfig(model_name="title-model"))
        title_model = AsyncMock(return_value=AIMessage(content=response or "Unexpected title"))
        monkeypatch.setattr(title_middleware_module, "create_chat_model", lambda **_: SimpleNamespace(ainvoke=title_model))
        state = {"messages": [HumanMessage(content="请帮我研究贵阳近5年发展情况"), AIMessage(content=answer)]}

        assert await middleware.aafter_agent(state, MagicMock()) == {"title": expected}
        if response is None:
            title_model.assert_not_awaited()
        else:
            title_model.assert_awaited_once()
