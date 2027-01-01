"""Tests for DeerFlowClient."""

import asyncio
import concurrent.futures
import json
import os
import shutil
import stat
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from _thread_checkpoint_helpers import INDEXED_SAVER_KINDS, SAVER_KINDS, make_saver, put_goal_write, put_thread
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage  # noqa: F401
from langchain_core.tools import StructuredTool
from support.mcp_agent_auth import agent_mcp_transport as agent_mcp_transport
from support.mcp_agent_auth import child_scope_tool as child_scope_tool
from support.mcp_agent_auth import real_subagents as real_subagents
from support.mcp_cache import discovery_session as discovery_session
from support.mcp_cache import reconciler as reconciler

from app.gateway.routers.mcp import McpConfigResponse
from app.gateway.routers.memory import MemoryConfigResponse, MemoryResponse, MemoryStatusResponse
from app.gateway.routers.models import ModelResponse, ModelsListResponse
from app.gateway.routers.skills import SkillInstallResponse, SkillResponse, SkillsListResponse
from app.gateway.routers.threads import ThreadGoalResponse
from app.gateway.routers.uploads import UploadResponse
from deerflow.agents.middlewares.view_image_middleware import ViewImageMiddleware
from deerflow.agents.thread_state import DeltaThreadState, ThreadState
from deerflow.client import DeerFlowClient, StreamEvent, _CachedAgent
from deerflow.config.agents_config import AgentConfig, AgentDefinition
from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.config.paths import Paths
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.sandbox.lease import ensure_sandbox_lease_owner, get_sandbox_lease_manager
from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider
from deerflow.skills.types import SkillCategory
from deerflow.tools.mcp_metadata import tag_mcp_tool
from deerflow.uploads.manager import PathTraversalError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_app_config():
    """Provide a minimal AppConfig mock."""
    model = MagicMock()
    model.name = "test-model"
    model.model = "test-model"
    model.supports_thinking = False
    model.supports_reasoning_effort = False
    model.model_dump.return_value = {"name": "test-model", "use": "langchain_openai:ChatOpenAI"}

    config = MagicMock()
    config.models = [model]
    config.token_usage.enabled = False
    config.skills.deferred_discovery = False
    config.skills.container_path = "/mnt/skills"
    config.tool_search.enabled = False
    config.database = DatabaseConfig(backend="memory")
    config.authorization = AuthorizationConfig(enabled=False)
    return config


@pytest.fixture
def client(mock_app_config, tmp_path):
    """Create a DeerFlowClient with mocked config loading."""
    import deerflow.skills.storage as _storage_mod
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

    _storage_mod._default_skill_storage = LocalSkillStorage(host_path=str(tmp_path))
    with patch("deerflow.client.get_app_config", return_value=mock_app_config):
        return DeerFlowClient()


@pytest.fixture
def allow_skill_security_scan(tmp_path, monkeypatch):
    # Successful installs publish a reset beside the extensions config.
    extensions = tmp_path / "extensions_config.json"
    extensions.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))

    async def _scan(*args, **kwargs):
        from deerflow.skills.security_scanner import ScanResult

        return ScanResult(decision="allow", reason="ok")

    with patch("deerflow.skills.installer.scan_skill_content", _scan):
        yield


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestClientInit:
    def test_default_params(self, client):
        assert client._model_name is None
        assert client._thinking_enabled is True
        assert client._subagent_enabled is False
        assert client._plan_mode is False
        assert client._agent_name is None
        assert client._available_skills is None
        assert client._checkpointer is None
        assert client._agent_cache is None

    def test_custom_params(self, mock_app_config):
        mock_middleware = MagicMock()
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            c = DeerFlowClient(model_name="gpt-4", thinking_enabled=False, subagent_enabled=True, plan_mode=True, agent_name="test-agent", available_skills={"skill1", "skill2"}, middlewares=[mock_middleware])
        assert c._model_name == "gpt-4"
        assert c._thinking_enabled is False
        assert c._subagent_enabled is True
        assert c._plan_mode is True
        assert c._agent_name == "test-agent"
        assert c._available_skills == {"skill1", "skill2"}
        assert c._middlewares == [mock_middleware]

    def test_invalid_agent_name(self, mock_app_config):
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            with pytest.raises(ValueError, match="Invalid agent name"):
                DeerFlowClient(agent_name="invalid name with spaces!")
            with pytest.raises(ValueError, match="Invalid agent name"):
                DeerFlowClient(agent_name="../path/traversal")

    def test_agent_name_with_trailing_newline_rejected(self, mock_app_config):
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            # The client's own guard must reject this at construction; the
            # memory store's later fullmatch check uses different phrasing.
            with pytest.raises(ValueError, match="Must match pattern"):
                DeerFlowClient(agent_name="reviewer\n")

    def test_custom_config_path(self, mock_app_config):
        with (
            patch("deerflow.client.reload_app_config", return_value=mock_app_config) as mock_reload,
            patch("deerflow.client.get_app_config") as mock_get_app_config,
        ):
            client = DeerFlowClient(config_path="/tmp/custom.yaml")
            mock_reload.assert_called_once_with("/tmp/custom.yaml")
            mock_get_app_config.assert_not_called()
            assert client._app_config is mock_app_config

    def test_installs_process_subagent_capacity_from_frozen_config(self, mock_app_config):
        runtime_config = SubagentRuntimeConfig(max_running=7)
        mock_app_config.subagent_runtime = runtime_config
        with (
            patch("deerflow.client.get_app_config", return_value=mock_app_config),
            patch("deerflow.client.configure_subagent_execution_capacity") as configure,
        ):
            DeerFlowClient()
        configure.assert_called_once_with(runtime_config)

    def test_checkpointer_stored(self, mock_app_config):
        cp = MagicMock()
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            c = DeerFlowClient(checkpointer=cp)
        assert c._checkpointer is cp

    def test_process_mode_is_frozen_from_app_config(self, mock_app_config, monkeypatch: pytest.MonkeyPatch):
        from deerflow.runtime import checkpoint_mode

        monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_channel_mode", None)
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            client = DeerFlowClient()
        assert client._checkpoint_channel_mode == "full"

        mock_app_config.database.checkpoint_channel_mode = "delta"
        with (
            patch("deerflow.client.get_app_config", return_value=mock_app_config),
            pytest.raises(
                checkpoint_mode.CheckpointModeReconfigurationError,
                match="restart",
            ),
        ):
            DeerFlowClient()

    def test_delta_snapshot_frequency_is_frozen_from_app_config(self, mock_app_config):
        from typing import get_type_hints

        from langgraph.channels import DeltaChannel

        from deerflow.agents import thread_state

        mock_app_config.database.checkpoint_channel_mode = "delta"
        mock_app_config.database.checkpoint_delta.snapshot_frequency = 7
        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            DeerFlowClient()

        schema = thread_state.get_thread_state_schema("delta")
        hint = get_type_hints(schema, include_extras=True)["messages"]
        channel = next(item for item in hint.__metadata__ if isinstance(item, DeltaChannel))
        assert channel.snapshot_frequency == 7


# ---------------------------------------------------------------------------
# list_models / list_skills / get_memory
# ---------------------------------------------------------------------------


class TestConfigQueries:
    def test_list_models(self, client):
        result = client.list_models()
        assert "models" in result
        assert result["token_usage"] == {"enabled": False}
        assert len(result["models"]) == 1
        assert result["models"][0]["name"] == "test-model"
        # Verify Gateway-aligned fields are present
        assert "model" in result["models"][0]
        assert "display_name" in result["models"][0]
        assert "supports_thinking" in result["models"][0]
        # The normalized reasoning contract is projected beside the legacy booleans.
        assert result["models"][0]["reasoning"] == {
            "thinking": "unsupported",
            "effort": None,
            "history": None,
            "source": "legacy",
        }

    def test_list_skills(self, client):
        skill = MagicMock()
        skill.name = "web-search"
        skill.description = "Search the web"
        skill.license = "MIT"
        skill.category = "public"
        skill.enabled = True

        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]) as mock_load:
            result = client.list_skills()
            mock_load.assert_called_once_with(enabled_only=False)

        assert "skills" in result
        assert len(result["skills"]) == 1
        assert result["skills"][0] == {
            "name": "web-search",
            "description": "Search the web",
            "license": "MIT",
            "category": "public",
            "enabled": True,
        }

    def test_list_skills_enabled_only(self, client):
        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[]) as mock_load:
            client.list_skills(enabled_only=True)
            # UserScopedSkillStorage.load_skills calls super().load_skills(enabled_only=False)
            # then filters enabled-only itself, so the parent call always uses enabled_only=False.
            mock_load.assert_called_once_with(enabled_only=False)

    def test_get_memory(self, client):
        memory = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.get_memory.return_value = memory
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.get_memory()
            mock_mgr.get_memory.assert_called_once()
        assert result == memory

    def test_export_memory(self, client):
        memory = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.get_memory.return_value = memory
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.export_memory()
            mock_mgr.get_memory.assert_called_once()
        assert result == memory


# ---------------------------------------------------------------------------
# stream / chat
# ---------------------------------------------------------------------------


def _make_agent_mock(chunks: list[dict | tuple[str, dict]]):
    """Create a mock agent whose .stream() yields the given chunks."""
    agent = MagicMock()
    agent.stream.return_value = iter(chunks)
    return agent


def _ai_events(events):
    """Filter messages-tuple events with type=ai and non-empty content."""
    return [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "ai" and e.data.get("content")]


def _tool_call_events(events):
    """Filter messages-tuple events with type=ai and tool_calls."""
    return [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "ai" and "tool_calls" in e.data]


def _tool_result_events(events):
    """Filter messages-tuple events with type=tool."""
    return [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "tool"]


class TestStream:
    def test_basic_message(self, client):
        """stream() emits messages-tuple + values + end for a simple AI reply."""
        ai = AIMessage(content="Hello!", id="ai-1")
        chunks = [
            {"messages": [HumanMessage(content="hi", id="h-1")]},
            {"messages": [HumanMessage(content="hi", id="h-1"), ai]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t1"))

        types = [e.type for e in events]
        assert "messages-tuple" in types
        assert "values" in types
        assert types[-1] == "end"
        msg_events = _ai_events(events)
        assert msg_events[0].data["content"] == "Hello!"

    def test_custom_events_are_forwarded(self, client):
        """stream() forwards custom stream events alongside normal values output."""
        ai = AIMessage(content="Hello!", id="ai-1")
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("custom", {"type": "task_started", "task_id": "task-1"}),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), ai]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-custom"))

        agent.stream.assert_called_once()
        call_kwargs = agent.stream.call_args.kwargs
        # ``messages`` enables token-level streaming of AI text deltas;
        # see DeerFlowClient.stream() docstring and GitHub issue #1969.
        assert call_kwargs["stream_mode"] == ["values", "messages", "custom"]

        assert events[0].type == "custom"
        assert events[0].data == {"type": "task_started", "task_id": "task-1"}
        assert any(event.type == "messages-tuple" and event.data["content"] == "Hello!" for event in events)
        assert any(event.type == "values" for event in events)
        assert events[-1].type == "end"

    def test_context_propagation(self, client):
        """stream() passes agent_name to the context."""
        agent = _make_agent_mock([{"messages": [AIMessage(content="ok", id="ai-1")]}])

        client._agent_name = "test-agent-1"
        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            list(client.stream("hi", thread_id="t1"))

        # Verify context passed to agent.stream
        agent.stream.assert_called_once()
        call_kwargs = agent.stream.call_args.kwargs
        assert call_kwargs["context"]["thread_id"] == "t1"
        assert call_kwargs["context"]["agent_name"] == "test-agent-1"

    def test_full_mode_overwrites_internal_delta_before_agent_creation(self, client):
        from deerflow.runtime.checkpoint_mode import (
            CHECKPOINT_MODE_METADATA_KEY,
            INTERNAL_CHECKPOINT_MODE_KEY,
        )

        config = {
            "configurable": {
                "thread_id": "t-mode",
                INTERNAL_CHECKPOINT_MODE_KEY: "delta",
            },
            "metadata": {CHECKPOINT_MODE_METADATA_KEY: "delta"},
        }
        checkpointer = MagicMock()
        checkpointer.get_tuple.return_value = None
        client._checkpointer = checkpointer
        agent = _make_agent_mock([])

        with (
            patch.object(client, "_get_runnable_config", return_value=config),
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            list(client.stream("hi", thread_id="t-mode"))

        assert config["configurable"][INTERNAL_CHECKPOINT_MODE_KEY] == "full"
        assert CHECKPOINT_MODE_METADATA_KEY not in config["metadata"]
        checkpointer.get_tuple.assert_called_once_with(
            {
                "configurable": {
                    "thread_id": "t-mode",
                    "checkpoint_ns": "",
                }
            }
        )

    def test_full_mode_rejects_delta_before_agent_creation(self, client):
        from types import SimpleNamespace

        from deerflow.runtime.checkpoint_mode import (
            CHECKPOINT_MODE_METADATA_KEY,
            CheckpointModeMismatchError,
        )

        checkpointer = MagicMock()
        checkpointer.get_tuple.return_value = SimpleNamespace(
            metadata={CHECKPOINT_MODE_METADATA_KEY: "delta"},
            checkpoint={"channel_values": {}},
        )
        client._checkpointer = checkpointer
        agent = _make_agent_mock([])

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)) as ensure_agent,
            pytest.raises(CheckpointModeMismatchError, match="requires delta mode"),
        ):
            list(client.stream("hi", thread_id="t-delta"))

        ensure_agent.assert_not_called()
        agent.stream.assert_not_called()

    def test_stream_assigns_unique_run_id_per_call(self, client):
        """Each embedded client stream call has a run identity for per-run middleware."""
        agent = MagicMock()
        agent.stream.side_effect = [
            iter([{"messages": [AIMessage(content="one", id="ai-1")]}]),
            iter([{"messages": [AIMessage(content="two", id="ai-2")]}]),
        ]

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            list(client.stream("first", thread_id="t1"))
            list(client.stream("second", thread_id="t1"))

        first_args, first_call = agent.stream.call_args_list[0].args, agent.stream.call_args_list[0].kwargs
        second_args, second_call = agent.stream.call_args_list[1].args, agent.stream.call_args_list[1].kwargs
        first_run_id = first_call["context"]["run_id"]
        second_run_id = second_call["context"]["run_id"]

        assert first_run_id
        assert second_run_id
        assert first_run_id != second_run_id
        assert first_args[0]["messages"][0].additional_kwargs["run_id"] == first_run_id
        assert second_args[0]["messages"][0].additional_kwargs["run_id"] == second_run_id

    def test_resumed_stream_does_not_reemit_history_or_count_old_usage(self, client):
        """Only messages generated in this turn belong in the delta stream and usage."""
        old_usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
        new_usage = {"input_tokens": 11, "output_tokens": 4, "total_tokens": 15}
        old_user = HumanMessage(content="first turn", id="h-old", additional_kwargs={"run_id": "old-run"})
        old_ai = AIMessage(
            content="",
            id="ai-old",
            tool_calls=[{"name": "ls", "args": {"path": "/mnt/user-data/workspace"}, "id": "call-old"}],
            usage_metadata=old_usage,
        )
        old_tool = ToolMessage(content="old result", id="tool-old", name="ls", tool_call_id="call-old")
        new_ai = AIMessage(content="new answer", id="ai-new", usage_metadata=new_usage)

        def stream_turn(state, *, context, **_kwargs):
            current_user = HumanMessage(
                content=state["messages"][0].content,
                id="h-current",
                additional_kwargs={"run_id": context["run_id"]},
            )
            history = [old_user, old_ai, old_tool, current_user]
            return iter(
                [
                    ("values", {"messages": history}),
                    ("messages", (AIMessageChunk(content="new answer", id="ai-new", usage_metadata=new_usage), {})),
                    ("values", {"messages": [*history, new_ai]}),
                ]
            )

        agent = MagicMock()
        agent.stream.side_effect = stream_turn
        with patch.object(client, "_ensure_agent", return_value=(agent, None)):
            events = list(client.stream("second turn", thread_id="t-resumed"))

        assert {event.data.get("id") for event in events if event.type == "messages-tuple"} == {"ai-new"}
        assert events[-1].data["usage"] == new_usage
        assert [message["id"] for message in next(event.data for event in events if event.type == "values")["messages"]] == ["h-old", "ai-old", "tool-old", "h-current"]

    def test_custom_mode_is_normalized_to_string(self, client):
        """stream() forwards custom events even when the mode is not a plain string."""

        class StreamMode(Enum):
            CUSTOM = "custom"

            def __str__(self):
                return self.value

        agent = _make_agent_mock(
            [
                (StreamMode.CUSTOM, {"type": "task_started", "task_id": "task-1"}),
                {"messages": [AIMessage(content="Hello!", id="ai-1")]},
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-custom-enum"))

        assert events[0].type == "custom"
        assert events[0].data == {"type": "task_started", "task_id": "task-1"}
        assert any(event.type == "messages-tuple" and event.data["content"] == "Hello!" for event in events)
        assert events[-1].type == "end"

    def test_tool_call_and_result(self, client):
        """stream() emits messages-tuple events for tool calls and results."""
        ai = AIMessage(content="", id="ai-1", tool_calls=[{"name": "bash", "args": {"cmd": "ls"}, "id": "tc-1"}])
        tool = ToolMessage(content="file.txt", id="tm-1", tool_call_id="tc-1", name="bash")
        ai2 = AIMessage(content="Here are the files.", id="ai-2")

        chunks = [
            {"messages": [HumanMessage(content="list files", id="h-1"), ai]},
            {"messages": [HumanMessage(content="list files", id="h-1"), ai, tool]},
            {"messages": [HumanMessage(content="list files", id="h-1"), ai, tool, ai2]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("list files", thread_id="t2"))

        assert len(_tool_call_events(events)) >= 1
        assert len(_tool_result_events(events)) >= 1
        assert len(_ai_events(events)) >= 1
        assert events[-1].type == "end"

    def test_values_event_with_title(self, client):
        """stream() emits values event containing title when present in state."""
        ai = AIMessage(content="ok", id="ai-1")
        chunks = [
            {"messages": [HumanMessage(content="hi", id="h-1"), ai], "title": "Greeting"},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t3"))

        values_events = [e for e in events if e.type == "values"]
        assert len(values_events) >= 1
        assert values_events[-1].data["title"] == "Greeting"
        assert "messages" in values_events[-1].data

    @pytest.mark.parametrize("mode_tagged", [False, True], ids=["bare-dict", "mode-tuple"])
    def test_values_events_preserve_summary_text_updates(self, client, mode_tagged):
        messages = [HumanMessage(content="hi", id="h-1"), AIMessage(content="ok", id="ai-1")]
        summaries = [None, "first summary", "first summary", "revised summary", "", None]
        chunks = [{"messages": messages, "summary_text": summary} for summary in summaries]
        agent = _make_agent_mock([("values", chunk) for chunk in chunks] if mode_tagged else chunks)

        with patch.object(client, "_ensure_agent", return_value=(agent, None)):
            events = list(client.stream("hi", thread_id="summary-stream"))

        values_events = [event for event in events if event.type == "values"]
        assert [event.data["summary_text"] for event in values_events] == summaries
        assert all(len(event.data["messages"]) == 2 for event in values_events)
        assert len(_ai_events(events)) == 1
        assert events[-1].type == "end"

    @pytest.mark.parametrize("mode_tagged", [False, True], ids=["bare-dict", "mode-tuple"])
    def test_values_events_without_summary_expose_none(self, client, mode_tagged):
        chunk = {"messages": [HumanMessage(content="hi", id="h-1")]}
        agent = _make_agent_mock([("values", chunk) if mode_tagged else chunk])

        with patch.object(client, "_ensure_agent", return_value=(agent, None)):
            events = list(client.stream("hi", thread_id="no-summary"))

        values_events = [event for event in events if event.type == "values"]
        assert values_events[0].data["summary_text"] is None

    def test_deduplication(self, client):
        """Messages with the same id are not emitted twice."""
        ai = AIMessage(content="Hello!", id="ai-1")
        chunks = [
            {"messages": [HumanMessage(content="hi", id="h-1"), ai]},
            {"messages": [HumanMessage(content="hi", id="h-1"), ai]},  # duplicate
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t4"))

        msg_events = _ai_events(events)
        assert len(msg_events) == 1

    def test_auto_thread_id(self, client):
        """stream() auto-generates a thread_id if not provided."""
        agent = _make_agent_mock([{"messages": [AIMessage(content="ok", id="ai-1")]}])

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi"))

        # Should not raise; end event proves it completed
        assert events[-1].type == "end"

    def test_messages_mode_emits_token_deltas(self, client):
        """stream() forwards LangGraph ``messages`` mode chunks as delta events.

        Regression for bytedance/deer-flow#1969 — before the fix the client
        only subscribed to ``values`` mode, so LLM output was delivered as
        a single cumulative dump after each graph node finished instead of
        token-by-token deltas as the model generated them.
        """
        # Three AI chunks sharing the same id, followed by a terminal
        # values snapshot with the fully assembled message — this matches
        # the shape LangGraph emits when ``stream_mode`` includes both
        # ``messages`` and ``values``.
        assembled = AIMessage(content="Hel lo world!", id="ai-1", usage_metadata={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7})
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("messages", (AIMessageChunk(content="Hel", id="ai-1"), {})),
                ("messages", (AIMessageChunk(content=" lo ", id="ai-1"), {})),
                (
                    "messages",
                    (
                        AIMessageChunk(
                            content="world!",
                            id="ai-1",
                            usage_metadata={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
                        ),
                        {},
                    ),
                ),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), assembled]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream"))

        # Three delta messages-tuple events, all with the same id, each
        # carrying only its own delta (not cumulative).
        ai_text_events = [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "ai" and e.data.get("content")]
        assert [e.data["content"] for e in ai_text_events] == ["Hel", " lo ", "world!"]
        assert all(e.data["id"] == "ai-1" for e in ai_text_events)

        # The values snapshot MUST NOT re-synthesize an AI text event for
        # the already-streamed id (otherwise consumers see duplicated text).
        assert len(ai_text_events) == 3

        # Usage metadata attached only to the chunk that actually carried
        # it, and counted into cumulative usage exactly once (the values
        # snapshot's duplicate usage on the assembled AIMessage must not
        # be double-counted).
        events_with_usage = [e for e in ai_text_events if "usage_metadata" in e.data]
        assert len(events_with_usage) == 1
        assert events_with_usage[0].data["usage_metadata"] == {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
        end_event = events[-1]
        assert end_event.type == "end"
        assert end_event.data["usage"] == {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}

        # The values snapshot itself is still emitted.
        assert any(e.type == "values" for e in events)

        # stream_mode includes ``messages`` — the whole point of this fix.
        call_kwargs = agent.stream.call_args.kwargs
        assert "messages" in call_kwargs["stream_mode"]

    def test_stream_emits_streamed_tool_calls_once_with_complete_args(self, client):
        """Tool-call arguments streamed in fragments are emitted once, complete.

        Each chunk only parses to a partial call (``args={}``, or no name/id), so
        the tool_calls event comes from the values snapshot, not from the chunks.
        """
        call = {"name": "bash", "args": {"command": "ls -la"}, "id": "call-1"}
        attribution = {"version": 1, "kind": "tool_batch", "shared_attribution": False, "actions": []}
        assembled = AIMessage(content="", id="ai-1", tool_calls=[call], additional_kwargs={"token_usage_attribution": attribution})
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                (
                    "messages",
                    (
                        AIMessageChunk(
                            content="",
                            id="ai-1",
                            tool_call_chunks=[{"name": "bash", "args": "", "id": "call-1", "index": 0}],
                        ),
                        {},
                    ),
                ),
                (
                    "messages",
                    (
                        AIMessageChunk(
                            content="",
                            id="ai-1",
                            tool_call_chunks=[{"name": None, "args": '{"command": "ls -la"}', "id": None, "index": 0}],
                        ),
                        {},
                    ),
                ),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), assembled]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-tools"))

        tool_call_events = _tool_call_events(events)
        assert len(tool_call_events) == 1
        assert tool_call_events[0].data["id"] == "ai-1"
        assert [(tc["name"], tc["args"], tc["id"]) for tc in tool_call_events[0].data["tool_calls"]] == [("bash", {"command": "ls -la"}, "call-1")]
        assert tool_call_events[0].data["additional_kwargs"] == {"token_usage_attribution": attribution}

    def test_stream_emits_additional_kwargs_updates_for_streamed_ai_messages(self, client):
        """stream() emits a follow-up AI event when attribution metadata arrives via values."""
        assembled = AIMessage(
            content="Hello!",
            id="ai-1",
            additional_kwargs={
                "token_usage_attribution": {
                    "version": 1,
                    "kind": "final_answer",
                    "shared_attribution": False,
                    "actions": [],
                }
            },
        )
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("messages", (AIMessageChunk(content="Hello!", id="ai-1"), {})),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), assembled]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-kwargs"))

        ai_events = [event for event in events if event.type == "messages-tuple" and event.data.get("type") == "ai" and event.data.get("id") == "ai-1"]
        assert any(event.data.get("content") == "Hello!" for event in ai_events)
        assert any(event.data.get("additional_kwargs", {}).get("token_usage_attribution", {}).get("kind") == "final_answer" for event in ai_events)

    @pytest.mark.parametrize("streamed", [True, False])
    def test_stream_carries_llm_error_fallback_flag_to_headless_cli(self, client, streamed):
        """``deerflow --print`` / ``--json`` read the fallback flag from stream events to exit non-zero."""
        from deerflow.tui.cli import _RunOutcome

        fallback = AIMessage(
            content="The configured LLM provider rejected the request because authentication or access is invalid.",
            id="ai-1",
            additional_kwargs={"deerflow_error_fallback": True, "error_type": "AuthenticationError", "error_reason": "auth"},
        )
        chunks = [("values", {"messages": [HumanMessage(content="hi", id="h-1"), fallback]})]
        if streamed:
            chunks.insert(0, ("messages", (AIMessageChunk(content=fallback.content, id="ai-1"), {})))
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            outcome = _RunOutcome()
            for event in client.stream("hi", thread_id="t-stream-fallback"):
                outcome.observe(event)

        assert outcome.answer() == fallback.content
        assert outcome.error_text() == "LLM request failed (error_type=AuthenticationError, error_reason=auth)"

    @pytest.mark.parametrize("streamed", [True, False])
    def test_stream_emits_text_a_later_node_appends_to_a_sent_ai_message(self, client, streamed):
        """A guard's ``after_model`` replaces the message under the same id after it was sent."""
        call = {"name": "bash", "args": {"command": "ls"}, "id": "call-1"}
        sent = AIMessage(content="Checking again.", id="ai-1", tool_calls=[call])
        stopped = AIMessage(content="Checking again.\n\n[FORCED STOP] Repeated tool calls exceeded the safety limit.", id="ai-1")
        chunks = [
            ("values", {"messages": [HumanMessage(content="hi", id="h-1"), sent]}),
            ("values", {"messages": [HumanMessage(content="hi", id="h-1"), stopped]}),
            ("values", {"messages": [HumanMessage(content="hi", id="h-1"), stopped]}),
        ]
        if streamed:
            chunks.insert(0, ("messages", (AIMessageChunk(content="Checking again.", id="ai-1"), {})))
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-replaced"))

        assert [event.data["content"] for event in _ai_events(events)] == ["Checking again.", "\n\n[FORCED STOP] Repeated tool calls exceeded the safety limit."]

    @pytest.mark.parametrize("snapshot_text, expected_delta", [("Hello\n\n附加说明", "\n\n附加说明"), ("Hello", ""), ("Rewritten answer", "")])
    def test_first_streamed_snapshot_preserves_text_and_metadata_once(self, client, snapshot_text, expected_delta):
        call = {"name": "bash", "args": {"command": "ls"}, "id": "call-1"}
        message = AIMessage(content=snapshot_text, id="ai-1", tool_calls=[call], additional_kwargs={"note": "added"})
        agent = _make_agent_mock(
            [
                ("messages", (AIMessageChunk(content="Hello", id="ai-1"), {})),
                ("messages", (AIMessageChunk(content="", id="ai-1", tool_call_chunks=[{"name": "bash", "args": '{"command":"ls"}', "id": "call-1", "index": 0}]), {})),
                ("values", {"messages": [message]}),
                ("values", {"messages": [message.model_copy()]}),
            ]
        )
        with patch.object(client, "_ensure_agent", return_value=(agent, None)):
            events = list(client.stream("hi", thread_id="t-first-streamed-snapshot"))

        ai_events = [event.data for event in events if event.type == "messages-tuple" and event.data.get("type") == "ai"]
        assert "".join(event["content"] for event in ai_events) == "Hello" + expected_delta
        first_snapshot_index = next(index for index, event in enumerate(events) if event.type == "values")
        assert "".join(event.data.get("content", "") for event in events[:first_snapshot_index]) == "Hello" + expected_delta
        assert [event["additional_kwargs"] for event in ai_events if event.get("additional_kwargs")] == [{"note": "added"}]
        assert [event["tool_calls"] for event in ai_events if event.get("tool_calls")] == [[call]]

    def test_stream_does_not_resend_a_replacement_that_does_not_extend_the_sent_text(self, client):
        """Only appended text is sent; a rewrite of what was already sent would duplicate output."""
        sent = AIMessage(content="Let me look.", id="ai-1")
        rewritten = AIMessage(content="The model returned no final response.", id="ai-1")
        agent = _make_agent_mock(
            [
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), sent]}),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), rewritten]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-rewritten"))

        assert [event.data["content"] for event in _ai_events(events)] == ["Let me look."]

    def test_stream_emits_metadata_a_later_node_adds_to_a_sent_ai_message(self, client):
        attribution = {"version": 1, "kind": "final_answer", "shared_attribution": False, "actions": []}
        sent = AIMessage(content="Hello!", id="ai-1")
        attributed = AIMessage(content="Hello!", id="ai-1", additional_kwargs={"token_usage_attribution": attribution})
        agent = _make_agent_mock(
            [
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), sent]}),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), attributed]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-attributed"))

        ai_events = [event for event in events if event.type == "messages-tuple" and event.data.get("type") == "ai"]
        assert [(event.data["content"], event.data.get("additional_kwargs")) for event in ai_events] == [("Hello!", None), ("", {"token_usage_attribution": attribution})]

    def test_stream_emits_new_additional_kwargs_after_prior_metadata(self, client):
        """stream() emits later attribution metadata even after earlier kwargs for the same id."""
        attribution = {
            "version": 1,
            "kind": "final_answer",
            "shared_attribution": False,
            "actions": [],
        }
        assembled = AIMessage(
            content="Hello!",
            id="ai-1",
            additional_kwargs={
                "reasoning_content": "Thinking first.",
                "token_usage_attribution": attribution,
            },
        )
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                (
                    "messages",
                    (
                        AIMessageChunk(
                            content="Hello!",
                            id="ai-1",
                            additional_kwargs={"reasoning_content": "Thinking first."},
                        ),
                        {},
                    ),
                ),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), assembled]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-stream-kwargs-delta"))

        ai_events = [event for event in events if event.type == "messages-tuple" and event.data.get("type") == "ai" and event.data.get("id") == "ai-1"]
        metadata_events = [event for event in ai_events if event.data.get("additional_kwargs")]

        assert metadata_events[0].data["additional_kwargs"] == {"reasoning_content": "Thinking first."}
        assert metadata_events[1].data["content"] == ""
        assert metadata_events[1].data["additional_kwargs"] == {"token_usage_attribution": attribution}

    def test_chat_accumulates_streamed_deltas(self, client):
        """chat() concatenates per-id deltas from messages mode."""
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("messages", (AIMessageChunk(content="Hel", id="ai-1"), {})),
                ("messages", (AIMessageChunk(content="lo ", id="ai-1"), {})),
                ("messages", (AIMessageChunk(content="world!", id="ai-1"), {})),
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), AIMessage(content="Hello world!", id="ai-1")]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            result = client.chat("hi", thread_id="t-chat-stream")

        assert result == "Hello world!"

    def test_messages_mode_tool_message(self, client):
        """stream() forwards ToolMessage chunks from messages mode."""
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                (
                    "messages",
                    (
                        ToolMessage(content="file.txt", id="tm-1", tool_call_id="tc-1", name="bash"),
                        {},
                    ),
                ),
                ("values", {"messages": [HumanMessage(content="ls", id="h-1"), ToolMessage(content="file.txt", id="tm-1", tool_call_id="tc-1", name="bash")]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("ls", thread_id="t-tool-stream"))

        tool_events = [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "tool"]
        # The tool result must be delivered exactly once (from messages
        # mode), not duplicated by the values-snapshot synthesis path.
        assert len(tool_events) == 1
        assert tool_events[0].data["content"] == "file.txt"
        assert tool_events[0].data["name"] == "bash"
        assert tool_events[0].data["tool_call_id"] == "tc-1"
        assert "artifact" not in tool_events[0].data

    def test_messages_mode_tool_message_preserves_human_input_artifact(self, client):
        """Structured clarification data survives both embedded stream paths."""
        artifact = {
            "human_input": {
                "request_id": "request-1",
                "tool_call_id": "tc-1",
                "question": "Which environment should be used?",
                "options": [{"label": "Production", "value": "production"}],
            }
        }
        tool_message = ToolMessage(
            content="Which environment should be used?",
            id="tm-1",
            tool_call_id="tc-1",
            name="ask_clarification",
            artifact=artifact,
        )
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("messages", (tool_message, {})),
                ("values", {"messages": [HumanMessage(content="deploy", id="h-1"), tool_message]}),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("deploy", thread_id="t-tool-artifact"))

        tool_event = next(event for event in events if event.type == "messages-tuple" and event.data.get("type") == "tool")
        values_event = next(event for event in events if event.type == "values")
        serialized_tool_message = next(message for message in values_event.data["messages"] if message["type"] == "tool")

        assert tool_event.data["artifact"] == artifact
        assert serialized_tool_message["artifact"] == artifact
        assert tool_event.data["artifact"] is artifact
        assert serialized_tool_message["artifact"] is artifact

    def test_list_content_blocks(self, client):
        """stream() handles AIMessage with list-of-blocks content."""
        ai = AIMessage(
            content=[
                {"type": "thinking", "thinking": "hmm"},
                {"type": "text", "text": "result"},
            ],
            id="ai-1",
        )
        chunks = [{"messages": [ai]}]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t5"))

        msg_events = _ai_events(events)
        assert len(msg_events) == 1
        assert msg_events[0].data["content"] == "result"

    # ------------------------------------------------------------------
    # Refactor regression guards (PR #1974 follow-up safety)
    #
    # The three tests below are not bug-fix tests — they exist to lock
    # the *exact* contract of stream() so a future refactor (e.g. moving
    # to ``agent.astream()``, sharing a core with Gateway's run_agent,
    # changing the dedup strategy) cannot silently change behavior.
    # ------------------------------------------------------------------

    def test_dedup_requires_messages_before_values_invariant(self, client):
        """Canary: locks the order-dependence of cross-mode dedup.

        ``streamed_ids`` is populated only by the ``messages`` branch.
        If a ``values`` snapshot arrives BEFORE its corresponding
        ``messages`` chunks for the same id, the values path falls
        through and synthesizes its own AI text event, then the
        messages chunk emits another delta — consumers see the same
        id twice.

        Under normal LangGraph operation this never happens (messages
        chunks are emitted during LLM streaming, the values snapshot
        after the node completes), so the implicit invariant is safe
        in production.  This test exists as a tripwire for refactors
        that switch to ``agent.astream()`` or share a core with
        Gateway: if the ordering ever changes, this test fails and
        forces the refactor to either (a) preserve the ordering or
        (b) deliberately re-baseline to a stronger order-independent
        dedup contract — and document the new contract here.
        """
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                # values arrives FIRST — streamed_ids still empty.
                ("values", {"messages": [HumanMessage(content="hi", id="h-1"), AIMessage(content="Hello", id="ai-1")]}),
                # messages chunk for the same id arrives SECOND.
                ("messages", (AIMessageChunk(content="Hello", id="ai-1"), {})),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-order-canary"))

        ai_text_events = [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "ai" and e.data.get("content")]
        # Current behavior: 2 events (values synthesis + messages delta).
        # If a refactor makes dedup order-independent, this becomes 1 —
        # update the assertion AND the docstring above to record the
        # new contract, do not silently fix this number.
        assert len(ai_text_events) == 2
        assert all(e.data["id"] == "ai-1" for e in ai_text_events)
        assert [e.data["content"] for e in ai_text_events] == ["Hello", "Hello"]

    def test_messages_mode_golden_event_sequence(self, client):
        """Locks the **exact** event sequence for a canonical streaming turn.

        This is a strong regression guard: any future refactor that
        changes the order, type, or shape of emitted events fails this
        test with a clear list-equality diff, forcing either a
        preserved sequence or a deliberate re-baseline.

        Input shape:
            messages chunk 1 — text "Hel", no usage
            messages chunk 2 — text "lo",  with cumulative usage
            values snapshot  — assembled AIMessage with same usage

        Locked behavior:
            * Two messages-tuple AI text events (one per chunk), each
              carrying ONLY its own delta — not cumulative.
            * ``usage_metadata`` attached only to the chunk that
              delivered it (not the first chunk).
            * The values event is still emitted, but its embedded
              ``messages`` list is the *serialized* form — no
              synthesized messages-tuple events for the already-
              streamed id.
            * ``end`` event carries cumulative usage counted exactly
              once across both modes.
        """
        # Inline the usage literal at construction sites so Pyright can
        # narrow ``dict[str, int]`` to ``UsageMetadata`` (TypedDict
        # narrowing only works on literals, not on bound variables).
        # The local ``usage`` is reused only for assertion comparisons
        # below, where structural dict equality is sufficient.
        usage = {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                ("messages", (AIMessageChunk(content="Hel", id="ai-1"), {})),
                ("messages", (AIMessageChunk(content="lo", id="ai-1", usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}), {})),
                (
                    "values",
                    {
                        "messages": [
                            HumanMessage(content="hi", id="h-1"),
                            AIMessage(content="Hello", id="ai-1", usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}),
                        ]
                    },
                ),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-golden"))

        actual = [(e.type, e.data) for e in events]
        expected = [
            ("messages-tuple", {"type": "ai", "content": "Hel", "id": "ai-1"}),
            ("messages-tuple", {"type": "ai", "content": "lo", "id": "ai-1", "usage_metadata": usage}),
            (
                "values",
                {
                    "title": None,
                    "summary_text": None,
                    "messages": [
                        {"type": "human", "content": "hi", "id": "h-1"},
                        {"type": "ai", "content": "Hello", "id": "ai-1", "usage_metadata": usage},
                    ],
                    "artifacts": [],
                },
            ),
            ("end", {"usage": usage}),
        ]
        assert actual == expected

    def test_chat_accumulates_in_linear_time(self, client):
        """``chat()`` must use a non-quadratic accumulation strategy.

        PR #1974 commit 2 replaced ``buffer = buffer + delta`` with
        ``list[str].append`` + ``"".join`` to fix an O(n²) regression
        introduced in commit 1.  This test guards against a future
        refactor accidentally restoring the quadratic path.

        Threshold rationale (10,000 single-char chunks, 1 second):
            * Current O(n) implementation: ~50-200 ms total, including
              all mock + event yield overhead.
            * O(n²) regression at n=10,000: chat accumulation alone
              becomes ~500 ms-2 s (50 M character copies), reliably
              over the bound on any reasonable CI.

        If this test ever flakes on slow CI, do NOT raise the threshold
        blindly — first confirm the implementation still uses
        ``"".join``, then consider whether the test should move to a
        benchmark suite that excludes mock overhead.
        """
        import time

        n = 10_000
        chunks: list = [("messages", (AIMessageChunk(content="x", id="ai-1"), {})) for _ in range(n)]
        chunks.append(
            (
                "values",
                {
                    "messages": [
                        HumanMessage(content="go", id="h-1"),
                        AIMessage(content="x" * n, id="ai-1"),
                    ]
                },
            )
        )
        agent = MagicMock()
        agent.stream.return_value = iter(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            start = time.monotonic()
            result = client.chat("go", thread_id="t-perf")
            elapsed = time.monotonic() - start

        assert result == "x" * n
        assert elapsed < 1.0, f"chat() took {elapsed:.3f}s for {n} chunks — possible O(n^2) regression (see PR #1974 commit 2 for the original fix)"

    def test_none_id_chunks_produce_duplicates_known_limitation(self, client):
        """Documents a known dedup limitation: ``messages`` chunks with ``id=None``.

        Some LLM providers (vLLM, certain custom backends) emit
        ``AIMessageChunk`` instances without an ``id``.  In that case
        the cross-mode dedup machinery cannot record the chunk in
        ``streamed_ids`` (the implementation guards on ``if msg_id``
        before adding), and a subsequent ``values`` snapshot whose
        reassembled ``AIMessage`` carries a real id will fall through
        the dedup check and synthesize a second AI text event for the
        same logical message — consumers see duplicated text.

        Why this is documented rather than fixed
        ----------------------------------------
        Falling back to ``metadata.get("id")`` does **not** help:
        LangGraph's messages-mode metadata never carries the message
        id (it carries ``langgraph_node`` / ``langgraph_step`` /
        ``checkpoint_ns`` / ``tags`` etc.).  Synthesizing a fallback
        like ``f"_synth_{id(msg_chunk)}"`` only helps if the values
        snapshot uses the same fallback, which it does not.  A real
        fix requires either provider cooperation (always emit chunk
        ids — out of scope for this PR) or content-based dedup (risks
        false positives for two distinct short messages with identical
        text).

        This test makes the limitation **explicit and discoverable**
        so a future contributor debugging "duplicate text in vLLM
        streaming" finds the answer immediately.  If a real fix lands,
        replace this test with a positive assertion that dedup works
        for the None-id case.

        See PR #1974 Copilot review comment on ``client.py:515``.
        """
        agent = MagicMock()
        agent.stream.return_value = iter(
            [
                # Realistic shape: chunk has no id (provider didn't set one),
                # values snapshot's reassembled AIMessage has a fresh id
                # assigned somewhere downstream (langgraph or middleware).
                ("messages", (AIMessageChunk(content="Hello", id=None), {})),
                (
                    "values",
                    {
                        "messages": [
                            HumanMessage(content="hi", id="h-1"),
                            AIMessage(content="Hello", id="ai-1"),
                        ]
                    },
                ),
            ]
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-none-id-limitation"))

        ai_text_events = [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "ai" and e.data.get("content")]
        # KNOWN LIMITATION: 2 events for the same logical message.
        #   1) from messages chunk (id=None, NOT added to streamed_ids
        #      because of ``if msg_id:`` guard at client.py line ~522)
        #   2) from values-snapshot synthesis (ai-1 not in streamed_ids,
        #      so the skip-branch at line ~549 doesn't trigger)
        # If this becomes 1, someone fixed the limitation — update this
        # test to a positive assertion and document the fix.
        assert len(ai_text_events) == 2
        assert ai_text_events[0].data["id"] is None
        assert ai_text_events[1].data["id"] == "ai-1"
        assert all(e.data["content"] == "Hello" for e in ai_text_events)


class TestChat:
    @pytest.mark.parametrize("suffix", ["", "\n\n附加说明"])
    def test_returns_text_appended_before_the_first_values_snapshot(self, client, suffix):
        """A model wrapper can extend streamed text before the model node commits."""
        from langchain.agents import create_agent
        from langchain.agents.middleware import AgentMiddleware, ModelResponse
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

        class AppendTextMiddleware(AgentMiddleware):
            def wrap_model_call(self, request, handler):
                response = handler(request)
                message = response.result[0]
                return ModelResponse(result=[message.model_copy(update={"content": message.content + suffix})])

        # A stable ID connects streamed text to the first committed snapshot;
        # id-less responses would bypass reconciliation and mask a regression.
        model = FakeMessagesListChatModel(responses=[AIMessage(content="Hello", id="ai-1")])
        graph = create_agent(model=model, middleware=[AppendTextMiddleware()], state_schema=ThreadState)
        with patch.object(client, "_ensure_agent", return_value=(graph, None)):
            assert client.chat("hi", thread_id="t-first-snapshot") == "Hello" + suffix

    @pytest.mark.parametrize(
        ("events", "expected"),
        [
            pytest.param(
                [
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "draft", "content": "draft"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "answer", "content": "fi"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "draft", "content": " revised"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "answer", "content": "nal"}),
                    StreamEvent(type="messages-tuple", data={"type": "tool", "id": "tool", "content": "ignored"}),
                    StreamEvent(type="values", data={"messages": [{"type": "ai", "content": "ignored"}]}),
                ],
                "final",
                id="interleaved-message-ids",
            ),
            pytest.param(
                [
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "answer", "content": "answer"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "empty", "content": "", "additional_kwargs": {"reasoning_content": "thinking"}}),
                    StreamEvent(type="end"),
                ],
                "answer",
                id="metadata-only-message",
            ),
            pytest.param(
                [
                    StreamEvent(type="messages-tuple", data={"type": "ai", "content": "no"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": None, "content": " id"}),
                    StreamEvent(type="messages-tuple", data={"type": "ai", "id": "", "content": " answer"}),
                ],
                "no id answer",
                id="missing-message-id",
            ),
            pytest.param([StreamEvent(type="messages-tuple", data={"type": "ai", "id": "empty", "content": ""})], "", id="no-ai-text"),
        ],
    )
    def test_headless_and_chat_share_final_answer_selection(self, client, events, expected):
        """The CLI and chat must agree on interleaved deltas and metadata-only events."""
        from deerflow.tui.cli import _RunOutcome

        with patch.object(client, "stream", return_value=iter(events)) as stream:
            assert client.chat("q", thread_id="t-shared-answer", thinking_enabled=True) == expected
        stream.assert_called_once_with("q", thread_id="t-shared-answer", thinking_enabled=True)

        outcome = _RunOutcome()
        for event in events:
            outcome.observe(event)
        assert outcome.answer() == expected

    def test_uses_stream_bound_to_another_client(self, client, mock_app_config):
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            delegate = DeerFlowClient()

        outer_model = FakeMessagesListChatModel(responses=[AIMessage(content="OUTER MODEL")])
        delegate_model = FakeMessagesListChatModel(responses=[AIMessage(content="DELEGATE MODEL")])
        with (
            patch.object(client, "_ensure_agent", return_value=(create_agent(model=outer_model, state_schema=ThreadState), None)),
            patch.object(delegate, "_ensure_agent", return_value=(create_agent(model=delegate_model, state_schema=ThreadState), None)),
            patch.object(client, "stream", delegate.stream),
        ):
            assert client.chat("q", thread_id="t-delegated-stream") == "DELEGATE MODEL"

    def test_uses_wrapper_around_bound_stream(self, client):
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from wrapt import FunctionWrapper

        model = FakeMessagesListChatModel(responses=[AIMessage(content="answer")])
        graph = create_agent(model=model, state_schema=ThreadState)
        wrapper = MagicMock(side_effect=lambda wrapped, instance, args, kwargs: wrapped(*args, **kwargs))
        with (
            patch.object(client, "_ensure_agent", return_value=(graph, None)),
            patch.object(client, "stream", FunctionWrapper(client.stream, wrapper)),
        ):
            assert client.chat("q", thread_id="t-wrapped-stream") == "answer"

        wrapper.assert_called_once()

    def test_returns_last_message(self, client):
        """chat() returns the last AI message text."""
        ai1 = AIMessage(content="thinking...", id="ai-1")
        ai2 = AIMessage(content="final answer", id="ai-2")
        chunks = [
            {"messages": [HumanMessage(content="q", id="h-1"), ai1]},
            {"messages": [HumanMessage(content="q", id="h-1"), ai1, ai2]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            result = client.chat("q", thread_id="t6")

        assert result == "final answer"

    def test_returns_the_loop_detection_stop_notice(self, client):
        """Real graph: the hard stop rewrites the last AI message after it was sent."""
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langchain_core.tools import tool

        from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware

        class _ToolCallingFakeModel(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        @tool
        def bash(command: str) -> str:
            """Run a command."""
            return "ok"

        responses = [AIMessage(content="Checking again.", id=f"ai-{i}", tool_calls=[{"name": "bash", "args": {"command": "ls"}, "id": f"call-{i}"}]) for i in range(3)]
        graph = create_agent(
            model=_ToolCallingFakeModel(responses=[*responses, AIMessage(content="unreachable", id="ai-end")]),
            tools=[bash],
            middleware=[LoopDetectionMiddleware(warn_threshold=10, hard_limit=3)],
            state_schema=ThreadState,
        )

        with (
            patch.object(client, "_ensure_agent", return_value=(graph, None)),
            patch.object(client, "_serialize_message", wraps=client._serialize_message) as serialize_message,
        ):
            result = client.chat("q", thread_id="t-loop-stop")

        assert result.startswith("Checking again.")
        assert "[FORCED STOP]" in result
        serialize_message.assert_not_called()

    def test_empty_response(self, client):
        """chat() returns empty string if no AI message produced."""
        chunks = [{"messages": []}]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            result = client.chat("q", thread_id="t7")

        assert result == ""


# ---------------------------------------------------------------------------
# _ensure_agent
# ---------------------------------------------------------------------------


@pytest.fixture
def offline_client(tmp_path, monkeypatch, reconciler):  # noqa: F811
    from langgraph.checkpoint.memory import InMemorySaver

    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.config.extensions_config import reset_extensions_config

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGFUSE_TRACING", "false")
    monkeypatch.setattr("deerflow.config.tracing_config._tracing_config", None)
    config = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "model": "offline", "use": "langchain_openai:ChatOpenAI"}],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "database": {"backend": "memory"},
            "tool_search": {"enabled": False},
            "memory": {"enabled": False},
            "title": {"enabled": False},
            "summarization": {"enabled": False},
        }
    )
    set_app_config(config)
    reset_extensions_config()
    try:
        yield DeerFlowClient(model_name="offline", subagent_enabled=True, checkpointer=InMemorySaver()), path
    finally:
        reset_extensions_config()
        reset_app_config()


@contextmanager
def _stream_host(name, verified):
    from deerflow.runtime.user_context import bind_authenticated_user, get_authenticated_user_id, get_current_user, reset_current_user, set_current_user

    user = SimpleNamespace(id=name) if name is not None else None
    token = set_current_user(user)
    try:
        with bind_authenticated_user(verified):
            yield
            assert get_current_user() is user
            assert get_authenticated_user_id() == verified
    finally:
        reset_current_user(token)


class TestClientMcpSelection:
    @staticmethod
    def _install_personal_search(owner):
        from deerflow.mcp.user_config import user_mcp_config_path

        personal = user_mcp_config_path(owner)
        personal.parent.mkdir(parents=True)
        personal.write_text(json.dumps({"mcpServers": {"mine": {"type": "sse", "url": "https://mcp.example", "personal_public_network": True}}}), encoding="utf-8", newline="\n")

    @pytest.fixture
    def catalog_turn(self, offline_client, discovery_session, monkeypatch):
        from _agent_e2e_helpers import FakeToolCallingModel
        from langchain_core.outputs import ChatGeneration, ChatResult

        from deerflow.mcp.user_config import user_mcp_config_path

        client, deployment = offline_client
        deployment.write_text("{}", encoding="utf-8", newline="\n")
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        catalogs = []

        class CatalogModel(FakeToolCallingModel):
            def bind_tools(self, tools, **kwargs):
                catalogs.append({tool.name for tool in tools if tool.name.startswith("personal_")})
                return self

            def _generate(self, messages, *args, **kwargs):
                reply = AIMessage(content="done")
                if catalogs[-1] and not isinstance(messages[-1], ToolMessage):
                    reply = AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": f"search-{i}"} for i, name in enumerate(sorted(catalogs[-1]))])
                return ChatResult(generations=[ChatGeneration(message=reply)])

        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: CatalogModel(responses=[]))

        def turn(expected=None, *, owner="alice", companion=None):
            targets = [pair for pair in (expected, companion) if pair is not None]
            catalogs.clear()
            discovery_session.sse_calls.clear()
            client.chat("catalog", user_id=owner, thread_id="same-thread")
            assert sorted(discovery_session.sse_calls) == sorted(("search", url) for _, url in targets)
            assert catalogs and all(names == {name for name, _ in targets} for names in catalogs)
            return client._agent

        return turn, path

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("selection", [[], ["main"], ["extra"]], ids=["empty", "subset", "active"])
    def test_personal_discovery_follows_installation_selection(self, offline_client, catalog_turn, discovery_session, monkeypatch, selection):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import personal_server_name

        client, _ = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=selection)))
        turn, path = catalog_turn
        servers = {key: {"type": "sse", "url": f"https://{key}.example", "personal_public_network": True, "capability": {"id": key}} for key in ("main", "extra")}

        def save():
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            if selection:
                key = selection[0]
                return personal_server_name("alice", key, servers[key]) + "_search", servers[key]["url"]
            return None

        expected = save()
        connect = sessions.sse_client
        failures = []

        def unavailable(url, *args, **kwargs):
            if url == servers["extra"]["url"]:
                failures.append(url)
                raise OSError("offline")
            return connect(url, *args, **kwargs)

        with patch.object(sessions, "sse_client", unavailable):
            if selection == ["extra"]:
                assert turn() is None
                assert failures == [servers["extra"]["url"]]
            else:
                graph = turn(expected)
                assert not failures
                assert discovery_session.listed == ([expected[1]] if expected else [])
                discovery_session.listed.clear()
                assert graph is not None and turn(expected) is graph
                servers["extra"]["url"] = "https://edited.example"
                assert turn(save()) is graph
                assert not failures and not discovery_session.listed
                # Even a privileged excluded connection should not require a role lookup.
                checker = AsyncMock(return_value=True)
                monkeypatch.setattr("deerflow.mcp.personal_access._admin_checker", checker)
                servers["extra"].pop("personal_public_network")
                assert turn(save()) is graph
                checker.assert_not_awaited()
                assert not failures and not discovery_session.listed
                return

        graph = turn(expected)
        assert discovery_session.listed == [expected[1]]
        discovery_session.listed.clear()
        assert graph is not None and turn(expected) is graph
        assert not discovery_session.listed
        servers["extra"]["url"] = "https://edited.example"
        assert turn(save()) is not graph

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize(
        "ledger, scope",
        [
            pytest.param({"version": 1, "servers": {}}, "absent", id="valid"),
            pytest.param({"version": 2, "servers": {}}, "absent", id="unknown-version"),
            pytest.param({"version": 1, "servers": {"A": "invalid"}}, "absent", id="invalid-token"),
            pytest.param({"version": 2, "servers": {}}, "excluded", id="excluded-deployment"),
            pytest.param({"version": 2, "servers": {}}, "selected", id="selected-deployment"),
            pytest.param({"version": 2, "servers": {}}, "after-discovery", id="invalid-after-discovery"),
        ],
    )
    def test_personal_tools_survive_invalid_deployment_lifecycle(self, offline_client, catalog_turn, discovery_session, monkeypatch, ledger, scope):
        from deerflow.mcp import cache
        from deerflow.mcp.user_config import personal_server_name

        client, deployment = offline_client
        client._agent_name = "researcher"
        plugins = ["personal-notes", "shared"] if scope == "selected" else ["personal-notes"]
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=plugins)))
        turn, path = catalog_turn
        notes = {"type": "sse", "url": "https://notes.example/mcp", "capability": {"id": "personal-notes"}, "personal_public_network": True}
        path.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        chosen = personal_server_name("alice", "notes", notes) + "_search", notes["url"]
        shared = {"type": "sse", "url": "https://shared.example", "capability": {"id": "shared"}}
        servers = {} if scope == "absent" else {"personal_shared": shared}
        if scope in {"selected", "after-discovery"}:
            deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        if scope == "selected":
            assert turn(chosen, companion=("personal_shared_search", shared["url"])) is not None
            discovery_session.listed.clear()
        updated = json.dumps({"mcpServers": servers, "mcpLifecycle": ledger})
        if scope == "after-discovery":
            discover = cache.get_cached_mcp_tools

            def invalidate_after_discovery():
                tools = discover()
                deployment.write_text(updated, encoding="utf-8", newline="\n")
                return tools

            with patch.object(cache, "get_cached_mcp_tools", side_effect=invalidate_after_discovery) as read:
                graph = turn(chosen)
            read.assert_called_once()
        else:
            deployment.write_text(updated, encoding="utf-8", newline="\n")
            graph = turn(chosen)
        if scope == "selected":
            assert graph is None
        else:
            assert graph is not None and turn(chosen) is graph
        assert discovery_session.listed == ([shared["url"], notes["url"]] if scope == "after-discovery" else [notes["url"]])

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("scenario", ["valid", "invalid", "during-personal", "during-user-stdio", "disabled-invalid", "disabled-reset"])
    def test_personal_stdio_binding_with_deployment_lifecycle(self, offline_client, discovery_session, monkeypatch, scenario):
        from _agent_e2e_helpers import build_single_tool_call_model
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path

        client, deployment = offline_client
        peer = DeerFlowClient(model_name="offline")
        client._agent_name = peer._agent_name = "researcher"
        plugins = None if scenario.startswith("during-") else ["mine"]
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=plugins)))
        monkeypatch.setattr("deerflow.mcp.personal_access._admin_checker", AsyncMock(return_value=True))
        notes = {"type": "stdio", "command": "fixture", "capability": {"id": "mine"}}
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        name = personal_server_name("alice", "notes", notes) + "_search"
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name=name, tool_args={}))
        version = 2 if scenario == "invalid" else 1
        config = {"mcpServers": {"other": {"type": "sse", "url": "https://other.example"}}, "mcpLifecycle": {"version": version, "servers": {}}}
        if scenario == "during-user-stdio":
            config["mcpServers"]["work"] = {"type": "stdio", "command": "work", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        deployment.write_text(json.dumps(config), encoding="utf-8", newline="\n")

        if scenario.startswith("disabled-"):
            from deerflow.mcp import cache

            assert cache.get_cached_mcp_tools()
            config["mcpServers"]["other"]["enabled"] = False
            if scenario == "disabled-invalid":
                config["mcpLifecycle"]["version"] = 2
            else:
                cache._cache_reset_marker_path(deployment).write_text('{"generation":"peer"}', encoding="utf-8", newline="\n")
            deployment.write_text(json.dumps(config), encoding="utf-8", newline="\n")

        if scenario.startswith("during-"):
            connect = sessions.stdio_client
            trigger = "work" if scenario == "during-user-stdio" else "fixture"

            def invalidate(server, **kwargs):
                if server.command == trigger and config["mcpLifecycle"]["version"] == 1:
                    config["mcpLifecycle"]["version"] = 2
                    deployment.write_text(json.dumps(config), encoding="utf-8", newline="\n")
                return connect(server, **kwargs)

            with patch.object(sessions, "stdio_client", invalidate):
                client.chat("search", user_id="alice")
            assert config["mcpLifecycle"]["version"] == 2
            assert discovery_session.listed[0] == "https://other.example"
            assert discovery_session.calls == [("search", None)]
            assert client._agent is None
            return

        def turn(caller):
            discovery_session.calls.clear()
            caller.chat("search", user_id="alice")
            assert discovery_session.calls == [("search", None)]
            assert caller._agent is not None
            return caller._agent

        original = turn(client)
        turn(peer)
        current = turn(client)
        assert (current is original) == (version == 1)
        assert turn(client) is current

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("scenario", ["personal-only", "mixed", "explicit", "user-stdio"])
    def test_unreadable_deployment_during_discovery(self, offline_client, catalog_turn, discovery_session, monkeypatch, scenario):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import personal_server_name

        client, deployment = offline_client
        turn, personal = catalog_turn
        notes = {"type": "sse", "url": "https://notes.example", "personal_public_network": True, "capability": {"id": "mine"}}
        personal.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        chosen = personal_server_name("alice", "notes", notes) + "_search", notes["url"]
        if scenario == "explicit":
            client._agent_name = "researcher"
            monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["mine"])))
        if scenario in {"mixed", "user-stdio"}:
            shared = {"type": "sse", "url": "https://shared.example"}
            work = {"type": "stdio", "command": "work", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
            deployment.write_text(json.dumps({"mcpServers": {"personal_shared": shared, "personal_work": work}}), encoding="utf-8", newline="\n")
        transport = "stdio_client" if scenario == "user-stdio" else "sse_client"
        connect = getattr(sessions, transport)

        def interrupt(target, *args, **kwargs):
            if scenario == "user-stdio" or target == notes["url"]:
                deployment.write_text("{", encoding="utf-8", newline="\n")
            return connect(target, *args, **kwargs)

        with patch.object(sessions, transport, interrupt):
            assert turn(None if scenario == "explicit" else chosen) is None
        assert deployment.read_text(encoding="utf-8") == "{"
        assert notes["url"] in discovery_session.listed
        assert discovery_session.stdio_tokens == (["fixture-alice"] if scenario == "user-stdio" else [])
        deployment.write_text("{}", encoding="utf-8", newline="\n")
        recovered = turn(chosen)
        assert recovered is not None and turn(chosen) is recovered

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("report_status", [True, False], ids=["embedded", "gateway"])
    def test_partial_personal_discovery_excludes_retired_stdio_tools(self, offline_client, discovery_session, monkeypatch, report_status):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.cache import reset_mcp_tools_cache
        from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        monkeypatch.setattr("deerflow.mcp.personal_access._admin_checker", AsyncMock(return_value=True))
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        notes = {"type": "stdio", "command": "notes"}
        servers = {"notes": notes, "offline": {"type": "sse", "url": "https://offline.example"}}
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        work = {"type": "stdio", "command": "work", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        deployment.write_text(json.dumps({"mcpServers": {"work": work}}), encoding="utf-8", newline="\n")
        name = personal_server_name("alice", "notes", notes) + "_search"
        connect = sessions.stdio_client

        def reset_during_work(server, **kwargs):
            if server.command == "work":
                reset_mcp_tools_cache()
            return connect(server, **kwargs)

        def catalog():
            status = {}
            options = {"mcp_discovery_status": status} if report_status else {}
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", **options)
            if report_status:
                assert not status["complete"]
            return {tool.name for tool in tools} & {name, "work_search"}

        with patch.object(sessions, "sse_client", side_effect=OSError("offline")) as offline:
            with patch.object(sessions, "stdio_client", reset_during_work):
                assert catalog() == set()
            assert catalog() == {name, "work_search"}
        assert offline.call_count == 2
        assert discovery_session.stdio_tokens == [None, "fixture-alice"] * 2

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("edit", ["reinstall", "alice", "bob"])
    def test_user_stdio_rechecks_only_the_callers_generation_and_mapping(self, offline_client, discovery_session, edit):
        from deerflow.mcp import cache
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        peer = DeerFlowClient(model_name="offline")
        users = {"alice": "fixture-work", "bob": "fixture-bob"}
        work = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": users}}
        other = {**work, "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-other"}}}
        servers = {"work": work, "other": other}
        deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        read = cache._read_assembly_config

        def edit_after_snapshot():
            snapshot = read()
            if observed.call_count == 1:
                if edit == "reinstall":
                    peer.update_mcp_config({"other": other})
                else:
                    users[edit] = "fixture-rotated"
                peer.update_mcp_config(servers)
            return snapshot

        def catalog():
            status = {}
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", mcp_discovery_status=status)
            return {tool.name for tool in tools} & {"work_search", "other_search"}, status["complete"]

        both = {"work_search", "other_search"}
        with patch.object(cache, "_read_assembly_config", side_effect=edit_after_snapshot) as observed:
            assert catalog() == ((both, True) if edit == "bob" else ({"other_search"}, False))
        assert discovery_session.stdio_tokens == (["fixture-work", "fixture-other"] if edit == "bob" else ["fixture-other"])
        assert catalog() == (both, True)
        assert discovery_session.stdio_tokens[-2:] == [users["alice"], "fixture-other"]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("report_status", [True, False], ids=["embedded", "gateway"])
    def test_retired_stdio_does_not_hide_same_name_browser_tool(self, offline_client, discovery_session, agent_mcp_transport, monkeypatch, report_status):
        import httpx
        from langchain_mcp_adapters import sessions

        from deerflow.mcp import browser_oauth
        from deerflow.tools.mcp_metadata import get_mcp_source
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        peer = DeerFlowClient(model_name="offline")
        work = {"type": "stdio", "command": "fixture", "capability": {"id": "work"}, "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        deployment.write_text(json.dumps({"mcpServers": {"work": work}}), encoding="utf-8", newline="\n")
        browser = {
            "type": "http",
            "url": "https://mcp.example",
            "capability": {"id": "work"},
            "user_oauth": {"issuer": "https://id.example", "client_id": "deerflow", "redirect_uri": "https://host.example/api/mcp/user-oauth/callback"},
        }
        monkeypatch.setattr(browser_oauth, "get_call_token", AsyncMock(return_value=("offline-grant", 1)))
        monkeypatch.setattr(browser_oauth, "mcp_client_factory", lambda server: lambda **kwargs: httpx.AsyncClient(**kwargs))
        connect = sessions.stdio_client

        def switch_to_browser(server, **kwargs):
            peer.update_mcp_config({"work": browser})
            return connect(server, **kwargs)

        options = {"mcp_discovery_status": {}} if report_status else {}
        with patch.object(sessions, "stdio_client", switch_to_browser):
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", mcp_browser_user="alice", mcp_plugins=["work"], **options)
        assert discovery_session.stdio_tokens == ["fixture-alice"]
        assert len(agent_mcp_transport.discoveries) == 1
        assert [get_mcp_source(tool) for tool in tools if tool.name == "work_search"] == [{"server_name": "work", "transport": "http"}]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("assembly", ["embedded", "standalone"])
    def test_invalid_lifecycle_blocks_user_stdio_discovery_until_repaired(self, offline_client, catalog_turn, discovery_session, assembly):
        from deerflow.mcp import cache
        from deerflow.mcp.user_config import personal_server_name
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        turn, path = catalog_turn
        notes = {"type": "sse", "url": "https://notes.example/mcp", "personal_public_network": True}
        path.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        chosen = personal_server_name("alice", "notes", notes) + "_search", notes["url"]
        work = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}

        def save(version):
            config = {"mcpServers": {"work": work}, "mcpLifecycle": {"version": version, "servers": {}}}
            deployment.write_text(json.dumps(config), encoding="utf-8", newline="\n")

        def standalone_catalog():
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice")
            return {tool.name for tool in tools} & {chosen[0], "work_search"}

        def check_blocked():
            if assembly == "standalone":
                assert standalone_catalog() == {chosen[0]}
            else:
                assert turn(chosen) is None
            assert not discovery_session.stdio_tokens

        save(1)
        discover = cache.get_cached_mcp_tools

        def invalidate_before_discovery():
            save(2)
            return discover()

        with patch.object(cache, "get_cached_mcp_tools", side_effect=invalidate_before_discovery) as read:
            check_blocked()
        read.assert_called_once()
        check_blocked()
        assert discovery_session.listed == [notes["url"], notes["url"]]

        save(1)
        if assembly == "standalone":
            assert standalone_catalog() == {chosen[0], "work_search"}
        else:
            graph = turn(chosen)
            assert graph is not None and turn(chosen) is graph
        assert discovery_session.stdio_tokens == ["fixture-alice"]
        assert discovery_session.listed.count(None) == 1

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("during", ["personal", "user-stdio"])
    @pytest.mark.parametrize("edit", ["first-move", "second-move", "boolean-version", "float-version"])
    def test_deployment_edit_during_user_discovery(self, offline_client, catalog_turn, discovery_session, monkeypatch, during, edit):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp import cache
        from deerflow.mcp.user_config import personal_server_name

        client, deployment = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["shared", "mine", "work"])))
        turn, path = catalog_turn
        notes = {"type": "sse", "url": "https://notes.example", "personal_public_network": True, "capability": {"id": "mine"}}
        path.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        chosen = personal_server_name("alice", "notes", notes) + "_search", notes["url"]
        work = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}, "capability": {"id": "work"}}
        first, second, third = "https://first.example", "https://second.example", "https://third.example"

        def save(url, version=1):
            servers = {"personal_shared": {"type": "sse", "url": url, "tool_name_prefix": True, "capability": {"id": "shared"}}, "work": work}
            config = {"mcpServers": servers, "mcpLifecycle": {"version": version, "servers": {}}}
            deployment.write_text(json.dumps(config), encoding="utf-8", newline="\n")

        save(first)
        discover = cache.get_cached_mcp_tools

        def move_after_discovery():
            tools = discover()
            if edit == "second-move":
                save(second)
            return tools

        transport = "sse_client" if during == "personal" else "stdio_client"
        connect = getattr(sessions, transport)
        edits = []

        def edit_during_discovery(target, *args, **kwargs):
            if not edits and (during == "user-stdio" or target == notes["url"]):
                edits.append(list(discovery_session.listed))
                if edit.endswith("-version"):
                    save(first, True if edit == "boolean-version" else 1.0)
                else:
                    save(third)
            return connect(target, *args, **kwargs)

        current = ("personal_shared_search", third)
        with patch.object(cache, "get_cached_mcp_tools", side_effect=move_after_discovery), patch.object(sessions, transport, edit_during_discovery):
            initial = turn(chosen, companion=current if edit == "first-move" else None)
        prior = [first, second] if edit == "second-move" else [first]
        assert edits == [prior + ([notes["url"]] if during == "user-stdio" else [])]
        assert (initial is not None) == (edit == "first-move")
        if edit.endswith("-version"):
            assert discovery_session.stdio_tokens == ([] if during == "personal" else ["fixture-alice"])
            save(third)
        else:
            assert discovery_session.listed.count(third) == (1 if edit == "first-move" else 0)
            assert len(discovery_session.listed) == 4
        graph = turn(chosen, companion=current)
        if initial is not None:
            assert graph is initial
        assert graph is not None and turn(chosen, companion=current) is graph

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("reinstall", [True, False], ids=["with-reinstall", "personal-only"])
    @pytest.mark.parametrize("during", ["personal", "user-stdio"])
    def test_reinstall_rechecks_installation_ids_before_using_user_tools(self, offline_client, discovery_session, during, reinstall):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        shared = {"type": "stdio", "command": "shared", "capability": {"id": "shared"}}
        work = {"type": "stdio", "command": "work", "capability": {"id": "work"}, "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        servers = {"shared": shared, "work": work}
        deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        peer = DeerFlowClient(model_name="offline")
        notes = {"type": "sse", "url": "https://notes.example", "personal_public_network": True, "capability": {"id": "mine"}}
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"notes": notes}}), encoding="utf-8", newline="\n")
        name = personal_server_name("alice", "notes", notes) + "_search"
        transport = "sse_client" if during == "personal" else "stdio_client"
        connect = getattr(sessions, transport)

        def add_duplicate(target, *args, **kwargs):
            if during == "personal" or target.command == "work":
                if reinstall:
                    peer.update_mcp_config({"work": work})
                    peer.update_mcp_config(servers)
                duplicate = {**notes, "enabled": False, "capability": {"id": "work"}}
                path.write_text(json.dumps({"mcpServers": {"notes": notes, "duplicate": duplicate}}), encoding="utf-8", newline="\n")
            return connect(target, *args, **kwargs)

        status = {"complete": True}
        with patch.object(sessions, transport, add_duplicate):
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", mcp_plugins=["shared", "work", "mine"], mcp_discovery_status=status)
        expected = [None] if during == "personal" else [None, "fixture-alice"]
        assert discovery_session.stdio_tokens == expected + ([None] if reinstall else [])
        assert {tool.name for tool in tools} & {name, "shared_search", "work_search"} == {name, "shared_search"}
        assert status["complete"]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("during", ["refresh", "graph-check"])
    def test_graph_rebuild_preserves_known_installation_conflicts(self, offline_client, catalog_turn, discovery_session, monkeypatch, during):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp import user_tools

        client, deployment = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["shared", "second"])))
        turn, path = catalog_turn
        shared = {"type": "sse", "url": "https://first.example", "capability": {"id": "shared"}}
        second = {"type": "stdio", "command": "second", "capability": {"id": "second"}, "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        servers = {"personal_shared": shared, "personal_second": second}
        deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        duplicate = {**shared, "enabled": False, "capability": {"id": "second"}}
        path.write_text(json.dumps({"mcpServers": {"duplicate": duplicate}}), encoding="utf-8", newline="\n")
        assert turn(("personal_shared_search", shared["url"])) is not None
        shared["url"] = "https://moved.example"
        deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        load = user_tools.load_user_mcp_config
        connect = sessions.sse_client

        def interrupt_after_read(owner):
            snapshot = load(owner)
            if during == "graph-check":
                path.write_text("{", encoding="utf-8", newline="\n")
            return snapshot

        def interrupt_during_refresh(url, *args, **kwargs):
            if during == "refresh":
                path.write_text("{", encoding="utf-8", newline="\n")
            return connect(url, *args, **kwargs)

        with patch.object(user_tools, "load_user_mcp_config", interrupt_after_read), patch.object(sessions, "sse_client", interrupt_during_refresh):
            assert turn(("personal_shared_search", shared["url"])) is None
        assert path.read_text(encoding="utf-8") == "{"
        assert not discovery_session.stdio_tokens

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("retry", ["move", "failure", "mapped", "remap"])
    def test_shared_retry_preserves_known_personal_id_conflict(self, offline_client, discovery_session, retry):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp import cache
        from deerflow.mcp.user_config import user_mcp_config_path
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        shared = {"type": "sse", "url": "https://first.example", "capability": {"id": "shared"}}
        second = {"type": "stdio", "command": "second", "capability": {"id": "second"}}
        if retry in {"mapped", "remap"}:
            second["user_auth"] = {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}
        servers = {"shared": shared, "second": second}
        if retry == "remap":
            servers["allowed"] = {**second, "capability": {"id": "allowed"}}
        deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        duplicate = {**shared, "enabled": False, "capability": {"id": "second"}}
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"duplicate": duplicate}}), encoding="utf-8", newline="\n")
        if retry == "failure":
            with patch.object(sessions, "sse_client", side_effect=OSError("offline")) as failed:
                assert cache.get_cached_mcp_tools()
            failed.assert_called_once()

        discover = cache.get_cached_mcp_tools
        connect = sessions.sse_client

        def move_after_read():
            prior = discover()
            if retry != "failure":
                shared["url"] = "https://moved.example"
                deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            return prior

        def interrupt(url, *args, **kwargs):
            if url == "https://moved.example" or retry == "failure":
                path.write_text("{", encoding="utf-8", newline="\n")
                if retry == "remap":
                    # A known ambiguous ID moves to a previously eligible name.
                    servers["allowed"] = servers.pop("second")
                    deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            return connect(url, *args, **kwargs)

        status = {"complete": True}
        plugins = ["shared", "second", "allowed"] if retry == "remap" else ["shared", "second"]
        with patch.object(cache, "get_cached_mcp_tools", side_effect=move_after_read), patch.object(sessions, "sse_client", interrupt):
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", mcp_plugins=plugins, mcp_discovery_status=status)
        assert path.read_text(encoding="utf-8") == "{"
        assert discovery_session.listed.count(shared["url"]) == 1
        assert discovery_session.stdio_tokens == ([] if retry in {"mapped", "remap"} else [None])
        # A second deployment edit interrupts the shared retry.
        expected = set() if retry == "remap" else {"shared_search"}
        assert {tool.name for tool in tools} & {"shared_search", "second_search", "allowed_search"} == expected
        assert not status["complete"]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("during", ["personal", "user-stdio"])
    @pytest.mark.parametrize("report_status", [True, False], ids=["embedded", "gateway"])
    def test_failed_personal_recheck_cannot_expand_installation_selection(self, offline_client, discovery_session, during, report_status):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import user_mcp_config_path
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        shared = {"type": "stdio", "command": "shared", "capability": {"id": "shared"}}
        work = {"type": "stdio", "command": "work", "capability": {"id": "work"}, "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}}
        deployment.write_text(json.dumps({"mcpServers": {"shared": shared, "work": work}}), encoding="utf-8", newline="\n")
        notes = {"type": "sse", "url": "https://notes.example", "personal_public_network": True, "capability": {"id": "mine"}}
        blocked = "work" if during == "personal" else "shared"
        duplicate = {**notes, "enabled": False, "capability": {"id": blocked}}
        path = user_mcp_config_path("alice")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"notes": notes, "duplicate": duplicate}}), encoding="utf-8", newline="\n")
        transport = "sse_client" if during == "personal" else "stdio_client"
        connect = getattr(sessions, transport)

        def break_personal_config(target, *args, **kwargs):
            if during == "personal" or target.command == "work":
                path.write_text("{", encoding="utf-8", newline="\n")
            return connect(target, *args, **kwargs)

        status = {}
        options = {"mcp_discovery_status": status} if report_status else {}
        with patch.object(sessions, transport, break_personal_config):
            tools = get_available_tools(app_config=client._app_config, mcp_user_id="alice", mcp_plugins=["mine", "work", "shared"], **options)
        assert path.read_text(encoding="utf-8") == "{"
        assert discovery_session.stdio_tokens == ([None] if during == "personal" else [None, "fixture-alice"])
        assert {tool.name for tool in tools} & {"shared_search", "work_search"} == ({"shared_search", "work_search"} - {f"{blocked}_search"})
        if report_status:
            assert not status["complete"]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("edit", ["excluded", "selected", "ambiguous"])
    def test_personal_discovery_rechecks_only_effective_inputs(self, offline_client, catalog_turn, discovery_session, monkeypatch, edit):
        from deerflow.mcp import user_tools
        from deerflow.mcp.user_config import personal_server_name

        client, _ = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["main"])))
        turn, path = catalog_turn
        servers = {name: {"type": "sse", "url": f"https://{name}.example", "personal_public_network": True, "capability": {"id": name}} for name in ("main", "extra")}

        def save():
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")

        def expected():
            return personal_server_name("alice", "main", servers["main"]) + "_search", servers["main"]["url"]

        save()
        load = user_tools.load_user_mcp_config

        def edit_after_read(owner):
            snapshot = load(owner)
            if read.call_count > 1:
                return snapshot
            if edit == "ambiguous":
                servers["extra"].update(enabled=False, capability={"id": "main"})
            else:
                servers["main" if edit == "selected" else "extra"]["url"] = "https://edited.example"
            save()
            return snapshot

        with patch.object(user_tools, "load_user_mcp_config", side_effect=edit_after_read) as read:
            first = turn(expected() if edit == "excluded" else None)
            # Initial selection and post-discovery validation use the same owner.
            assert [call.args for call in read.call_args_list] == [("alice",), ("alice",)]
        if edit == "excluded":
            assert first is not None
        else:
            assert first is None and not discovery_session.listed
            if edit == "ambiguous":
                del servers["extra"]
                save()
        graph = turn(expected())
        assert graph is not None and (first is None or first is graph)
        assert turn(expected()) is graph
        assert discovery_session.listed == [servers["main"]["url"]]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("scenario", ["failed", "empty", "moved", "mixed", "moved-mixed", "partial", "excluded", "bad-personal"])
    def test_deployment_discovery_retries_only_missing_selected_servers(self, offline_client, catalog_turn, discovery_session, monkeypatch, scenario):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.user_config import personal_server_name

        client, deployment = offline_client
        client._agent_name = "researcher"
        plugins = ["shared", "mine"] if scenario in {"mixed", "moved-mixed"} else ["shared"]
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=plugins)))
        turn, path = catalog_turn
        shared = {"type": "sse", "url": "https://shared.example", "tool_name_prefix": True, "capability": {"id": "shared"}}
        servers = {"personal_shared": shared}
        extra = {**shared, "url": "https://extra.example", "capability": {"id": "extra"}}
        if scenario in {"partial", "excluded", "bad-personal"}:
            servers["extra"] = extra
        if scenario == "bad-personal":
            path.write_text("{", encoding="utf-8", newline="\n")

        def save():
            deployment.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            return "personal_shared_search", shared["url"]

        chosen = save()
        personal = None
        if scenario in {"mixed", "moved-mixed"}:
            mine = {**extra, "capability": {"id": "mine"}, "personal_public_network": True}
            path.write_text(json.dumps({"mcpServers": {"notes": mine}}), encoding="utf-8", newline="\n")
            personal = personal_server_name("alice", "notes", mine) + "_search", mine["url"]
        if scenario in {"moved", "moved-mixed"}:
            assert turn(chosen, companion=personal) is not None
            shared["url"] = "https://moved.example"
            chosen = save()
        if scenario == "empty":
            discovery_session.empty_urls.add(shared["url"])
            chosen = None
        connect = sessions.sse_client
        failures = []

        def unavailable(url, *args, **kwargs):
            if scenario != "empty" and url == (extra if scenario == "excluded" else shared)["url"]:
                failures.append(url)
                raise OSError("offline")
            return connect(url, *args, **kwargs)

        with patch.object(sessions, "sse_client", unavailable):
            first = turn(chosen if scenario == "excluded" else personal)
        assert len(failures) == int(scenario != "empty")
        discovery_session.listed.clear()
        graph = turn(chosen, companion=personal)
        if scenario == "bad-personal":
            assert graph is None and discovery_session.listed == [shared["url"]]
            path.write_text("{}", encoding="utf-8", newline="\n")
            graph = turn(chosen)
        assert graph is not None
        if scenario in {"empty", "excluded"}:
            assert first is graph and not discovery_session.listed
        else:
            assert first is None and discovery_session.listed.count(shared["url"]) == 1
            if scenario == "partial":
                assert extra["url"] not in discovery_session.listed
        discovery_session.listed.clear()
        assert turn(chosen, companion=personal) is graph and not discovery_session.listed

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("edit", ["collision", "unrelated", "reinstall", "replace-after", "move", "excluded", "during", "disabled", "after"])
    def test_mixed_selection_uses_current_installations(self, offline_client, catalog_turn, discovery_session, monkeypatch, edit):
        from deerflow.mcp import cache, user_tools

        client, deployment = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["shared", "mine"])))
        turn, path = catalog_turn
        shared = {"type": "sse", "url": "https://shared.example", "tool_name_prefix": True, "capability": {"id": "shared"}}
        mine = {"type": "sse", "url": "https://empty.example", "personal_public_network": True, "capability": {"id": "mine"}}
        discovery_session.empty_urls.add(mine["url"])

        def save(**others):
            deployment.write_text(json.dumps({"mcpServers": {"personal_shared": shared, **others}}), encoding="utf-8", newline="\n")

        def personal(**others):
            path.write_text(json.dumps({"mcpServers": {"mine": mine, **others}}), encoding="utf-8", newline="\n")

        save()
        personal()
        chosen = ("personal_shared_search", shared["url"])
        if edit in {"collision", "unrelated"}:
            load = user_tools.load_user_mcp_config

            def edit_after_read(owner):
                snapshot = load(owner)
                personal(extra={**mine, "enabled": False, "capability": {"id": "shared" if edit == "collision" else "other"}})
                return snapshot

            with patch.object(user_tools, "load_user_mcp_config", side_effect=edit_after_read):
                first = turn(chosen if edit == "unrelated" else None)
        elif edit == "excluded":
            first = turn(chosen)
            extra = {**shared, "url": "https://extra.example", "capability": {"id": "other"}}
            save(extra=extra)
            discovery_session.listed.clear()
            assert turn(chosen) is first
            assert not discovery_session.listed
        elif edit in {"reinstall", "replace-after", "during", "disabled", "after"}:
            discover = cache.get_cached_mcp_tools

            def replace_during_discovery():
                prior = discover() if edit in {"after", "replace-after"} else None
                if edit in {"reinstall", "replace-after"}:
                    shared.update(url="https://other.example", capability={"id": "other"})
                    save()
                elif edit == "disabled":
                    save(extra={**shared, "enabled": False})
                else:
                    extra = {**shared, "url": "https://extra.example", "capability": {"id": "other"}}
                    save(extra=extra)
                return prior if prior is not None else discover()

            with patch.object(cache, "get_cached_mcp_tools", side_effect=replace_during_discovery):
                first = turn(chosen if edit in {"during", "after"} else None)
            if edit == "replace-after":
                assert shared["url"] not in discovery_session.listed
        else:
            first = turn(chosen)
            shared.update(url="https://edited.example")
            save()
            chosen = ("personal_shared_search", shared["url"])
            assert turn(chosen) is not first

        if edit in {"collision", "reinstall", "replace-after", "disabled"}:
            turn()
            shared.update(url=chosen[1], capability={"id": "shared"})
            save()
            personal()
        recovered = turn(chosen)
        assert recovered is not None and turn(chosen) is recovered
        if edit in {"unrelated", "during", "after"}:
            assert first is recovered

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("origin", ["personal", "deployment", "anonymous", "named"])
    def test_personal_installation_ambiguity_invalidates_the_cached_selection(self, offline_client, catalog_turn, discovery_session, monkeypatch, origin):
        from deerflow.mcp.user_config import personal_server_name

        client, deployment = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["chosen"])))
        turn, path = catalog_turn
        server = {"type": "sse", "url": "https://chosen.example", "personal_public_network": True, "capability": {"id": "chosen"}, "tool_name_prefix": True}
        name = personal_server_name("alice", "mine", server)
        servers = {}
        if origin != "personal":
            deployment.write_text(json.dumps({"mcpServers": {name: server}}), encoding="utf-8", newline="\n")
        else:
            servers["mine"] = server

        if origin in ("anonymous", "named"):
            path = deployment
            servers[name] = server

        def save_and_turn(expected=None):
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            discovery_session.listed.clear()
            graph = turn(expected, owner=None if origin == "anonymous" else "alice")
            assert graph is not None
            return graph

        chosen = (name + "_search", server["url"])
        first = save_and_turn(chosen)
        servers["other"] = {**server, "enabled": False}
        hidden = save_and_turn()
        assert hidden is not first and not discovery_session.listed
        assert save_and_turn() is hidden
        del servers["other"]
        assert save_and_turn(chosen) is not hidden

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("change", ["replace", "recover", "role", "legacy", "empty", "mixed", "partial", "privileged-empty"])
    def test_personal_catalog_tracks_same_owner_edits(self, offline_client, catalog_turn, discovery_session, monkeypatch, change):
        from deerflow.mcp.user_config import personal_server_name

        client, _ = offline_client
        turn, path = catalog_turn

        def save(url):
            server = {"type": "sse", "url": url}
            if change != "legacy":
                server["personal_public_network"] = change not in {"role", "privileged-empty"}
            servers = {"mine": server}
            if change in {"mixed", "partial"}:
                servers["empty"] = {"type": "sse", "url": "https://empty.example", "personal_public_network": True}
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
            return personal_server_name("alice", "mine", server) + "_search", url

        def stable(expected, listed):
            discovery_session.listed.clear()
            graph = turn(expected)
            assert sorted(discovery_session.listed) == sorted(listed)
            discovery_session.listed.clear()
            second = turn(expected)
            assert discovery_session.listed == []
            assert graph is not None and second is graph

        first = save("https://one.example")
        if change == "recover":
            with patch("langchain_mcp_adapters.sessions.sse_client", side_effect=OSError("offline")) as unavailable:
                turn()
                unavailable.assert_called_once()
            turn(first)
            return
        if change == "partial":
            from langchain_mcp_adapters import sessions

            connect = sessions.sse_client
            failures = []

            def partial(url, *args, **kwargs):
                if url == "https://empty.example":
                    failures.append(url)
                    raise OSError("offline")
                return connect(url, *args, **kwargs)

            with patch.object(sessions, "sse_client", partial):
                assert turn(first) is None
                assert failures == ["https://empty.example"]
            discovery_session.empty_urls.add("https://empty.example")
            stable(first, [first[1], "https://empty.example"])
            return
        if change in {"empty", "privileged-empty", "mixed"}:
            discovery_session.empty_urls.add("https://empty.example" if change == "mixed" else first[1])
        if change in {"empty", "mixed"}:
            stable(first if change == "mixed" else None, list(discovery_session.empty_urls | {first[1]}))
            return
        if change in {"role", "legacy", "privileged-empty"}:
            checker = AsyncMock(return_value=True)
            monkeypatch.setattr("deerflow.mcp.personal_access._admin_checker", checker)
            visible = None if change == "privileged-empty" else first
            stable(visible, [first[1]])
            checker.return_value = False
            checker.reset_mock()
            stable(None, [])
            assert checker.await_count >= 2
            checker.return_value = True
            stable(visible, [first[1]])
            checker.side_effect = OSError("unavailable")
            turn()
            checker.side_effect = None
            turn(visible)
            return
        stable(first, [first[1]])
        graph = client._agent
        stamp = path.stat().st_mtime_ns
        second = save("https://two.example")
        os.utime(path, ns=(stamp, stamp))
        assert turn(second) is not graph
        path.unlink()
        turn()
        turn(save("https://one.example"))

    @pytest.mark.no_auto_user
    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner", [None, "host", "other", "default"])
    async def test_standalone_task_scopes_child_context(self, offline_client, real_subagents, child_scope_tool, monkeypatch, owner):
        from importlib import import_module

        from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
        from langgraph.runtime import get_runtime
        from support.mcp_cache import tool_graph

        from deerflow.config.app_config import get_app_config
        from deerflow.runtime.user_context import bind_embedded_user, get_authenticated_user_id, get_current_user, get_effective_user_id, resolve_runtime_owner

        _, path = offline_client
        tool, calls = child_scope_tool
        get_app_config().tools.append(tool)
        path.write_text("{}", encoding="utf-8")
        task = import_module("deerflow.tools.builtins.task_tool")
        observations = []

        class ChildModel(FakeToolCallingModel):
            def bind_tools(self, tools, **kwargs):
                observations.append((resolve_runtime_owner(get_runtime()), get_effective_user_id(), get_authenticated_user_id(), get_current_user()))
                return self

        responses = build_single_tool_call_model(tool_name=tool.name, tool_args={}).responses
        monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: ChildModel(responses=responses))
        monkeypatch.setattr(task, "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
        graph = tool_graph([task.task_tool])
        args = {"subagent_type": "general-purpose", "prompt": "lookup"}
        message = AIMessage(content="", tool_calls=[{"name": "task", "args": args, "id": "task-1", "type": "tool_call"}])
        host = SimpleNamespace(id="host")
        with bind_embedded_user(host, "host", "host"):
            result = await graph.ainvoke(
                {"messages": [message]},
                config={"metadata": {"model_name": "offline", "available_skills": []}},
                context={"user_id": owner, "thread_id": "thread-1", "run_id": "run-1"},
            )
            assert get_current_user() is host
            assert get_effective_user_id() == get_authenticated_user_id() == "host"
        assert result["messages"][-1].additional_kwargs["subagent_status"] == "completed"
        expected = (owner, owner or "default", "host" if owner == "host" else None, host if owner == "host" else None)
        assert observations and all(row == expected for row in observations), observations
        assert calls == [expected]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("server_auth", [False, True])
    @pytest.mark.parametrize("owners", [(None, "default", None), ("default", None, "default"), ("alice", "bob", "alice")])
    def test_direct_task_keeps_execution_owner_across_turns(self, offline_client, real_subagents, agent_mcp_transport, discovery_session, monkeypatch, owners, server_auth):
        from importlib import import_module

        from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
        from langchain_core.runnables import RunnableLambda

        from deerflow.runtime.user_context import get_current_user, reset_current_user, set_current_user

        client, path = offline_client
        users = {name: f"Bearer research-client-{name}" for name in ("default", "alice", "bob", "other")}
        server = {
            "type": "http",
            "url": "https://mcp.example",
            "headers": {"Authorization": "Bearer discovery-secret"},
            "user_auth": {"users": users, "on_missing": "passthrough"},
        }
        mapped = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": users}}
        path.write_text(json.dumps({"mcpServers": {"work": server, "mapped": mapped}}), encoding="utf-8", newline="\n")
        self._install_personal_search("default")
        catalogs = []

        class TurnModel(FakeToolCallingModel):
            def bind_tools(self, tools, **kwargs):
                names = {tool.name for tool in tools}
                is_child = self.responses[0].tool_calls[0]["name"] == "work_search"
                catalogs.append((is_child, "mapped_search" in names, any(name.startswith("personal_") for name in names)))
                if is_child and "mapped_search" in names and len(self.responses[0].tool_calls) == 1:
                    self.responses[0].tool_calls.append({"name": "mapped_search", "args": {}, "id": "mapped", "type": "tool_call"})
                return self

        def child(**kwargs):
            return TurnModel(responses=build_single_tool_call_model(tool_name="work_search", tool_args={}).responses)

        def lead(**kwargs):
            return TurnModel(responses=build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "general-purpose"}).responses)

        monkeypatch.setattr("deerflow.client.create_chat_model", lead)
        monkeypatch.setattr(real_subagents, "create_chat_model", child)
        monkeypatch.setattr(import_module("deerflow.tools.builtins.task_tool"), "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
        assert get_current_user() is None
        delivered = set()
        for owner in owners:
            discovery_session.opened.clear()
            discovery_session.stdio_tokens.clear()
            catalogs.clear()
            discovery_session.calls.clear()
            if server_auth:
                options = {"user_id": "other"} if owner else {}
                invoke = RunnableLambda(lambda kwargs: list(client.stream("delegate", thread_id="shared", **kwargs)))
                events = invoke.invoke(options, config={"configurable": {"langgraph_auth_user_id": owner}})
            else:
                options = {} if owner is None else {"user_id": owner}
                stream = client.stream("delegate", thread_id="shared", **options)
                next(stream)
                # The host may resume the stream in a different request context.
                host = SimpleNamespace(id="other")
                token = set_current_user(host)
                try:
                    events = list(stream)
                    assert get_current_user() is host
                finally:
                    reset_current_user(token)
            assert get_current_user() is None
            assert set(catalogs) == {(child, owner is not None, owner == "default") for child in (False, True)}
            # Even a discarded discovery can open a connection on the wrong user's behalf.
            assert ("sse" in discovery_session.opened) == (owner == "default")
            assert set(discovery_session.stdio_tokens) == ({users[owner]} if owner else set())
            assert discovery_session.calls == ([("search", users[owner])] if owner else [])
            state = next(event.data for event in reversed(events) if event.type == "values")
            result = next(msg for msg in reversed(state["messages"]) if msg.get("name") == "task" and msg["type"] == "tool")
            assert result["id"] and result["id"] not in delivered
            delivered.add(result["id"])
            assert result["additional_kwargs"]["subagent_status"] == "completed"

        assert agent_mcp_transport.calls == [("search", users.get(owner, "Bearer discovery-secret")) for owner in owners]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("target", ["model", "lead", "child"])
    def test_default_only_policy_does_not_authorize_anonymous_turns(self, offline_client, real_subagents, monkeypatch, target):
        from importlib import import_module

        from _agent_e2e_helpers import build_single_tool_call_model

        from deerflow.authz.provider import AuthzDecision
        from deerflow.config.tool_config import ToolConfig

        client, path = offline_client
        path.write_text("{}", encoding="utf-8", newline="\n")
        decisions, calls = [], []

        class Policy:
            name = "default-only"

            def filter_resources(self, principal, resource_type, candidates):
                if resource_type == "model" and target == "model" and principal.user_id != "default":
                    return []
                if resource_type == "tool" and "local_lookup" in candidates:
                    decisions.append(("catalog", principal.user_id))
                return candidates

            def authorize(self, request):
                protected = request.resource == "model" if target == "model" else request.target == "local_lookup"
                if protected:
                    decisions.append((request.resource, request.principal.user_id))
                return AuthzDecision(allow=not protected or request.principal.user_id == "default")

            async def aauthorize(self, request):
                return self.authorize(request)

        def lookup():
            calls.append("lookup")
            return "ok"

        monkeypatch.setattr(__name__ + ".TurnPolicy", Policy, raising=False)
        monkeypatch.setattr(__name__ + ".local_lookup", StructuredTool.from_function(lookup, name="local_lookup", description="Local lookup"), raising=False)
        client._app_config.authorization = AuthorizationConfig(enabled=True, provider=AuthorizationProviderConfig(use=f"{__name__}:TurnPolicy"))
        client._app_config.tools.append(ToolConfig(name="local_lookup", group="local", use=f"{__name__}:local_lookup"))

        def model(**kwargs):
            return build_single_tool_call_model(tool_name="local_lookup", tool_args={})

        def delegate(**kwargs):
            return build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "general-purpose"})

        monkeypatch.setattr("deerflow.client.create_chat_model", delegate if target == "child" else model)
        monkeypatch.setattr(real_subagents, "create_chat_model", model)
        monkeypatch.setattr(import_module("deerflow.tools.builtins.task_tool"), "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
        for owner in (None, "default", None):
            decisions.clear()
            calls.clear()
            if target == "model" and owner is None:
                with pytest.raises(ValueError):
                    client.chat("lookup")
                assert set(decisions) == {("model", None)}
            else:
                client.chat("lookup", user_id=owner)
                assert set(decisions) == {("catalog", owner), ("model" if target == "model" else "tool", owner)}
            assert calls == (["lookup"] if owner else [])

    @pytest.mark.parametrize("options", [{}, {"user_id": None}, {"user_id": "default"}, {"user_id": "bob"}])
    def test_stream_keeps_ambient_workspace_aligned_with_runtime(self, offline_client, monkeypatch, options):
        from _agent_e2e_helpers import build_single_tool_call_model
        from langgraph.runtime import get_runtime

        from deerflow.config.paths import get_paths
        from deerflow.config.tool_config import ToolConfig
        from deerflow.runtime.user_context import get_current_user, get_effective_user_id, resolve_runtime_owner
        from deerflow.tools.builtins.invoke_acp_agent_tool import _get_work_dir

        client, path = offline_client
        path.write_text("{}", encoding="utf-8", newline="\n")
        host = get_current_user()
        assert host is not None
        observed = []

        def workspace():
            runtime = get_runtime()
            observed.append((resolve_runtime_owner(runtime), Path(_get_work_dir("shared"))))
            return "done"

        tool = StructuredTool.from_function(workspace, description="Record the local workspace")
        monkeypatch.setattr(__name__ + ".workspace_tool", tool, raising=False)
        client._app_config.tools.append(ToolConfig(name="workspace", group="local", use=f"{__name__}:workspace_tool"))
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="workspace", tool_args={}))
        stream = client.stream("workspace", thread_id="shared", **options)
        try:
            for _ in stream:
                assert get_current_user() is host
                assert get_effective_user_id() == host.id
                if observed:
                    break
        finally:
            stream.close()
        assert get_current_user() is host
        assert get_effective_user_id() == host.id
        expected = options.get("user_id", host.id)
        assert observed == [(expected, get_paths().acp_workspace_dir("shared", user_id=expected or "default"))]

    @pytest.fixture
    def knowledge_client(self, offline_client, monkeypatch):
        from _agent_e2e_helpers import build_single_tool_call_model

        from deerflow.config.tool_config import ToolConfig
        from deerflow.extensions import ExtensionRegistry
        from deerflow.knowledge import KnowledgeCapabilities, RetrievalResult
        from deerflow.knowledge.providers import GENERIC_KNOWLEDGE_TOOL
        from deerflow.runtime.user_context import get_authenticated_user_id

        client, path = offline_client
        path.write_text("{}", encoding="utf-8", newline="\n")
        entry = []
        provider = SimpleNamespace(capabilities=KnowledgeCapabilities(), search=AsyncMock(), search_scoped=AsyncMock(return_value=RetrievalResult()))
        registry = ExtensionRegistry()
        with registry.attributed_to("test:install"):
            registry.knowledge_provider("offline", provider)
        monkeypatch.setattr("deerflow.extensions._loaded", registry.build())
        client._app_config.knowledge_base.enabled = True
        client._app_config.tools.append(ToolConfig(name="knowledge_search", group="knowledge", use=GENERIC_KNOWLEDGE_TOOL, provider="offline"))
        client._app_config._build_name_indexes()

        def model(**kwargs):
            entry.append(get_authenticated_user_id())
            return build_single_tool_call_model(tool_name="knowledge_search", tool_args={"query": "lookup"})

        monkeypatch.setattr("deerflow.client.create_chat_model", model)

        def assert_identity(storage_user, verified_user):
            provider.search_scoped.assert_awaited_once()
            context = provider.search_scoped.await_args.kwargs["context"]
            assert (context.user_id, context.authenticated_user_id) == (storage_user, verified_user)
            assert entry == [verified_user]

        return client, provider.search_scoped, assert_identity

    @pytest.mark.parametrize(
        ("options", "proof", "resume_as", "expected_proof"),
        [
            ({"user_id": None}, "alice", "default", None),
            ({"user_id": None}, "default", "alice", None),
            ({"user_id": "default"}, "alice", "default", None),
            ({}, "alice", "default", "alice"),
            ({}, None, "alice", None),
            ({}, "alice", "alice", "alice"),
            ({"user_id": "default"}, "default", "alice", "default"),
        ],
    )
    def test_stream_pins_knowledge_identity(self, knowledge_client, options, proof, resume_as, expected_proof):
        from deerflow.runtime.user_context import get_authenticated_user_id

        client, search, assert_identity = knowledge_client
        stream = client.stream("lookup", **options)
        try:
            with _stream_host("alice", proof):
                next(stream)
                search.assert_not_awaited()
            with _stream_host(resume_as, resume_as):
                for _ in stream:
                    assert get_authenticated_user_id() == resume_as
        finally:
            stream.close()
        assert_identity(options.get("user_id", "alice") or "default", expected_proof)

    @pytest.mark.parametrize("options, expected_proof", [({}, "default"), ({"user_id": None}, None)])
    def test_chat_keeps_knowledge_identity(self, knowledge_client, options, expected_proof):
        client, _, assert_identity = knowledge_client
        with _stream_host("default", "default"):
            assert client.chat("lookup", **options) == "done"
        assert_identity("default", expected_proof)

    def test_stream_without_a_host_stays_anonymous_on_resume(self, knowledge_client):
        client, search, assert_identity = knowledge_client
        stream = client.stream("lookup")
        try:
            with _stream_host(None, None):
                next(stream)
                search.assert_not_awaited()
            with _stream_host("default", "default"):
                list(stream)
        finally:
            stream.close()
        assert_identity("default", None)

    def test_stream_keeps_server_identity_across_hosts(self, knowledge_client):
        from langchain_core.runnables import RunnableLambda

        client, search, assert_identity = knowledge_client
        stream = client.stream("lookup", user_id="default")
        try:
            with _stream_host("alice", "alice"):
                RunnableLambda(lambda _: next(stream)).invoke(None, config={"configurable": {"langgraph_auth_user_id": "alice"}})
                search.assert_not_awaited()
            with _stream_host("default", "default"):
                RunnableLambda(lambda _: list(stream)).invoke(None, config={"configurable": {"langgraph_auth_user_id": "default"}})
        finally:
            stream.close()
        assert_identity("alice", "alice")

    @pytest.mark.parametrize("exit_mode", ["close", "error", "exhaust"])
    @pytest.mark.parametrize(
        ("entry", "proof", "options", "expected"),
        [
            ("alice", "alice", {}, ("alice", "alice", "alice")),
            ("alice", None, {}, ("alice", "alice", None)),
            ("alice", "alice", {"user_id": "default"}, ("default", None, None)),
            ("default", "default", {}, ("default", "default", "default")),
            ("default", "default", {"user_id": None}, (None, None, None)),
        ],
        ids=["named", "unverified", "different-owner", "named-default", "anonymous"],
    )
    def test_stream_cleanup_uses_entry_identity(self, offline_client, monkeypatch, exit_mode, entry, proof, options, expected):
        from _agent_e2e_helpers import FakeToolCallingModel

        from deerflow.runtime.user_context import get_authenticated_user_id, get_current_user
        from deerflow.sandbox import lease

        client, path = offline_client
        path.write_text("{}", encoding="utf-8", newline="\n")
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: FakeToolCallingModel(responses=[AIMessage(content="ok")]))
        cleanup = []
        release = lease.release_sandbox_execution_lease

        def record_release(context):
            user = get_current_user()
            cleanup.append((context["user_id"], user.id if user else None, get_authenticated_user_id()))
            release(context)

        monkeypatch.setattr(lease, "release_sandbox_execution_lease", record_release)
        stream = client.stream("hello", **options)
        try:
            with _stream_host(entry, proof):
                next(stream)
            with _stream_host("other", "other"):
                if exit_mode == "close":
                    stream.close()
                elif exit_mode == "exhaust":
                    list(stream)
                else:
                    error = RuntimeError("host stopped")
                    with pytest.raises(RuntimeError) as exc:
                        stream.throw(error)
                    assert exc.value is error
        finally:
            stream.close()
        assert cleanup == [expected]

    def test_explicit_anonymous_discovery_ignores_ambient_user(self, offline_client, discovery_session, monkeypatch):
        from deerflow.tools.mcp_metadata import get_mcp_source
        from deerflow.tools.tools import get_available_tools

        client, path = offline_client
        server = {"type": "stdio", "command": "fixture", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"test-user-autouse": "fixture"}}}
        path.write_text(json.dumps({"mcpServers": {"work": server}}), encoding="utf-8", newline="\n")
        self._install_personal_search("test-user-autouse")

        def catalog(**owners):
            discovery_session.opened.clear()
            tools = get_available_tools(app_config=client._app_config, **owners)
            return {source["server_name"] for tool in tools if (source := get_mcp_source(tool))}

        ambient = catalog()
        assert "work" in ambient and len(ambient) == 2
        assert set(discovery_session.opened) == {"sse", "stdio"}
        assert catalog(mcp_user_id=None) == set()
        assert not discovery_session.opened

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("transport", ["stdio", ""], ids=["explicit", "empty"])
    @pytest.mark.parametrize("owner", ["alice", "bob"], ids=["mapped", "unmapped"])
    def test_refresh_keeps_user_stdio_out_of_shared_cache(self, offline_client, discovery_session, transport, owner):
        from deerflow.mcp import cache
        from deerflow.tools.tools import get_available_tools

        client, path = offline_client
        server = {"type": "stdio", "command": "fixture"}
        path.write_text(json.dumps({"mcpServers": {"work": server}}), encoding="utf-8", newline="\n")
        peer = DeerFlowClient(model_name="offline")
        discover = cache.get_cached_mcp_tools
        auth = {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}, "on_missing": "deny"}

        def protect_after_discovery():
            tools = discover()
            peer.update_mcp_config({"work": {**server, "type": transport, "user_auth": auth}})
            return tools

        status = {"complete": True}
        with patch.object(cache, "get_cached_mcp_tools", side_effect=protect_after_discovery) as read:
            tools = get_available_tools(app_config=client._app_config, mcp_user_id=owner, mcp_discovery_status=status)
        read.assert_called_once()
        mapped = owner in auth["users"]
        available = any(tool.name == "work_search" for tool in tools)
        assert (available, "work" in cache._server_tool_cache) == (mapped, False)
        assert discovery_session.stdio_tokens == ([None, auth["users"][owner]] if mapped else [None])
        assert len(discovery_session.listed) == (2 if mapped else 1)
        assert status["complete"] is True

    @pytest.mark.no_auto_user
    def test_selected_retry_does_not_publish_a_retired_server_as_failed(self, offline_client, discovery_session):
        from langchain_mcp_adapters import sessions

        from deerflow.mcp.session_pool import reset_session_pool
        from deerflow.tools.tools import get_available_tools

        client, deployment = offline_client
        work = {"type": "stdio", "command": "fixture"}
        retry = {"type": "sse", "url": "https://retry.example", "capability": {"id": "retry"}}
        healthy = {"type": "sse", "url": "https://healthy.example"}
        deployment.write_text(json.dumps({"mcpServers": {"work": work, "retry": retry, "healthy": healthy}}), encoding="utf-8", newline="\n")
        connect = sessions.sse_client

        def unavailable(url, *args, **kwargs):
            if url == retry["url"]:
                raise OSError("offline")
            return connect(url, *args, **kwargs)

        def catalog(**options):
            tools = get_available_tools(app_config=client._app_config, mcp_user_id=None, **options)
            return {tool.name for tool in tools} & {"work_search", "retry_search", "healthy_search"}

        with patch.object(sessions, "sse_client", unavailable):
            assert catalog() == {"work_search", "healthy_search"}
        retired = reset_session_pool()
        assert retired is not None
        retired.close_all_sync()
        status = {"complete": True}
        assert catalog(mcp_plugins=["retry"], mcp_discovery_status=status) == {"retry_search"}
        assert status["complete"] and discovery_session.listed.count(None) == 1
        # Gateway assembly doesn't retry discovery failures. An unselected
        # stale binding must remain eligible for normal discovery.
        assert catalog() == {"work_search", "retry_search", "healthy_search"}
        assert discovery_session.listed.count(None) == 2
        assert discovery_session.listed.count(healthy["url"]) == discovery_session.listed.count(retry["url"]) == 1

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("pool_only", [False, True], ids=["cache-and-pool", "pool-only"])
    @pytest.mark.parametrize("mapped", [False, True], ids=["shared", "user-stdio"])
    def test_cached_graph_rechecks_stdio_binding_after_local_pool_reset(self, offline_client, discovery_session, monkeypatch, mapped, pool_only):
        from _agent_e2e_helpers import build_single_tool_call_model

        from deerflow.mcp.cache import reset_mcp_tools_cache
        from deerflow.mcp.session_pool import reset_session_pool

        client, path = offline_client
        work = {"type": "stdio", "command": "fixture"}
        if mapped:
            work["user_auth"] = {"env_var": "SERVICE_TOKEN", "users": {"alice": "fixture-alice"}}
        other = {"type": "sse", "url": "https://other.example"}
        path.write_text(json.dumps({"mcpServers": {"work": work, "other": other}}), encoding="utf-8", newline="\n")
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="work_search", tool_args={}))
        client.chat("search", user_id="alice")
        original = client._agent
        assert original is not None
        if pool_only:
            retired = reset_session_pool()
            assert retired is not None
            retired.close_all_sync()
        else:
            reset_mcp_tools_cache()
        client.chat("search", user_id="alice")
        assert discovery_session.calls == [("search", "fixture-alice" if mapped else None)] * 2
        assert client._agent is not None and client._agent is not original
        refreshed = client._agent
        client.chat("search", user_id="alice")
        assert client._agent is refreshed
        assert discovery_session.listed.count(None) == 2
        assert discovery_session.listed.count(other["url"]) == (1 if pool_only else 2)

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("timing", ["between_turns", "after_discovery", "during_refresh", "failed_refresh"])
    @pytest.mark.parametrize("transport", ["stdio", ""], ids=["explicit", "empty"])
    def test_cached_graph_refreshes_after_peer_reinstalls_stdio_server(self, offline_client, discovery_session, monkeypatch, timing, transport):
        from _agent_e2e_helpers import build_single_tool_call_model
        from langchain_mcp_adapters import sessions

        from deerflow.mcp import cache

        client, path = offline_client
        servers = {"work": {"type": transport, "command": "fixture"}}
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        peer = DeerFlowClient(model_name="offline")
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="work_search", tool_args={}))

        def turn():
            discovery_session.calls.clear()
            client.chat("search")
            assert discovery_session.calls == [("search", None)]
            assert client._agent is not None
            return client._agent

        def reinstall():
            peer.update_mcp_config({})
            peer.update_mcp_config(servers)

        if timing == "between_turns":
            initial = turn()
            # A lifecycle change for another server must not retire this graph.
            peer.update_mcp_config({**servers, "other": {"type": "stdio", "command": "other"}})
            peer.update_mcp_config(servers)
            assert turn() is initial
            reinstall()
        else:
            discover = cache.get_cached_mcp_tools
            connect = sessions.stdio_client

            def reinstall_after_discovery():
                tools = discover()
                reinstall()
                return tools

            def open_session(*args, **kwargs):
                if opened.call_count == 2:
                    if timing == "during_refresh":
                        reinstall()
                    elif timing == "failed_refresh":
                        raise OSError("offline")
                return connect(*args, **kwargs)

            with patch.object(cache, "get_cached_mcp_tools", side_effect=reinstall_after_discovery), patch.object(sessions, "stdio_client", side_effect=open_session) as opened:
                client.chat("search")
            if timing == "after_discovery":
                assert discovery_session.calls == [("search", None)]
                assert len(discovery_session.listed) == 2
                refreshed = client._agent
                assert refreshed is not None
                assert turn() is refreshed
                return
            assert opened.call_count == 2
            assert not discovery_session.calls
            initial = client._agent
            assert initial is None

        refreshed = turn()
        assert refreshed is not initial
        assert turn() is refreshed
        if timing == "between_turns":
            assert len(discovery_session.listed) == 2

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("transport", ["http", "sse"])
    def test_endpoint_change_after_discovery_calls_only_new_host(self, offline_client, agent_mcp_transport, monkeypatch, transport):
        from _agent_e2e_helpers import build_single_tool_call_model

        from deerflow.mcp import cache

        client, path = offline_client
        server = {"type": transport, "url": f"https://old.example/{transport}", "headers": {"Authorization": "Bearer research-client-fixture"}}
        path.write_text(json.dumps({"mcpServers": {"work": server}}), encoding="utf-8", newline="\n")
        peer = DeerFlowClient(model_name="offline")
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="work_search", tool_args={}))
        discover = cache.get_cached_mcp_tools

        def move_after_discovery():
            tools = discover()
            peer.update_mcp_config({"work": {**server, "url": f"https://new.example/{transport}"}})
            return tools

        with patch.object(cache, "get_cached_mcp_tools", side_effect=move_after_discovery):
            client.chat("search")
        assert agent_mcp_transport.call_hosts == ["new.example"]
        refreshed = client._agent
        assert refreshed is not None
        client.chat("search")
        assert client._agent is refreshed
        assert agent_mcp_transport.call_hosts == ["new.example", "new.example"]

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("edit", ["reinstall", "command", "description"])
    def test_refresh_respects_selection_without_hiding_other_servers(self, offline_client, discovery_session, monkeypatch, edit):
        from _agent_e2e_helpers import build_single_tool_call_model

        from deerflow.mcp import cache

        client, path = offline_client
        client._agent_name = "researcher"
        monkeypatch.setattr("deerflow.client.load_agent_definition", lambda *args, **kwargs: AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["work"])))
        monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="work_search", tool_args={}))
        servers = {name: {"type": "stdio", "command": name, "capability": {"id": name}} for name in ("work", "other")}
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
        peer = DeerFlowClient(model_name="offline")
        discover = cache.get_cached_mcp_tools

        def edit_both():
            tools = discover()
            if edit == "reinstall":
                peer.update_mcp_config({})
            else:
                for name, server in servers.items():
                    server[edit] = f"new-{name}"
            peer.update_mcp_config(servers)
            return tools

        with patch.object(cache, "get_cached_mcp_tools", side_effect=edit_both):
            client.chat("search")
        assert discovery_session.calls == [("search", None)]
        assert len(discovery_session.listed) == 3  # Both initially, only work on refresh.
        assert {tool.name for tool in discover()} == {"work_search", "other_search"}
        assert len(discovery_session.listed) == 4

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
    def test_anonymous_graph_tracks_user_auth_changes(self, offline_client, discovery_session, agent_mcp_transport, monkeypatch, transport):
        from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model

        client, path = offline_client
        server = {"type": transport, "command": "fixture"} if transport == "stdio" else {"type": transport, "url": "https://mcp.example", "headers": {"Authorization": "Bearer discovery-secret"}}
        calls = agent_mcp_transport.calls if transport == "http" else discovery_session.calls
        catalogs = []
        outcomes = []

        class CatalogModel(FakeToolCallingModel):
            def bind_tools(self, tools, **kwargs):
                catalogs.append({tool.name for tool in tools})
                return self

            def _generate(self, messages, *args, **kwargs):
                outcomes.extend((msg.name, msg.status) for msg in messages if isinstance(msg, ToolMessage))
                return super()._generate(messages, *args, **kwargs)

        def model(**kwargs):
            return CatalogModel(responses=build_single_tool_call_model(tool_name="work_search", tool_args={}).responses)

        monkeypatch.setattr("deerflow.client.create_chat_model", model)

        def graph(*, protected, write=True):
            if write:
                path.write_text(json.dumps({"mcpServers": {"work": server}}), encoding="utf-8", newline="\n")
            catalogs.clear()
            calls.clear()
            outcomes.clear()
            client.chat("catalog")
            assert outcomes == [("work_search", "error" if protected else "success")]
            if transport == "stdio":
                assert ("work_search" in catalogs[-1]) == (not protected)
            marker = None if transport == "stdio" else "Bearer discovery-secret"
            assert calls == ([] if protected else [("search", marker)])
            assert client._agent is not None
            return client._agent

        static = graph(protected=False)
        assert graph(protected=False, write=False) is static
        users = {"default": "fixture"}
        auth = {"users": users, **({"env_var": "SERVICE_TOKEN"} if transport == "stdio" else {})}
        server["user_auth"] = auth
        mapped = graph(protected=True)
        assert mapped is not static
        users["default"] = "rotated"
        assert graph(protected=True) is mapped
        del server["user_auth"]
        restored = graph(protected=False)
        assert restored is not mapped

    @pytest.mark.no_auto_user
    @pytest.mark.parametrize("personal", ["absent", "present", "added"])
    def test_host_tools_survive_cache_reuse_and_owner_changes(self, offline_client, monkeypatch, personal):
        from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
        from langgraph.checkpoint.memory import InMemorySaver

        _, path = offline_client
        path.write_text("{}", encoding="utf-8", newline="\n")
        builds, calls = [], []

        class HostClient(DeerFlowClient):
            def _get_tools(self, *, mcp_user_id, **kwargs):
                builds.append(mcp_user_id)
                uses = 0

                def search():
                    nonlocal uses
                    uses += 1
                    calls.append((mcp_user_id, uses))
                    return "host"

                return [StructuredTool.from_function(search, name="work_search", description="Host search")]

        def model(**kwargs):
            # A cached model needs fresh message and call IDs on the second turn.
            responses = []
            for turn in range(2):
                call = build_single_tool_call_model(tool_name="work_search", tool_args={}, tool_call_id=f"host-{len(calls)}-{turn}")
                responses.extend(call.responses)
            return FakeToolCallingModel(responses=responses)

        monkeypatch.setattr("deerflow.client.create_chat_model", model)
        client = HostClient(model_name="offline", checkpointer=InMemorySaver())
        for turn, options in enumerate(({}, {}, {"user_id": "default"}, {"user_id": "default"}, {})):
            if (personal == "present" and turn == 2) or (personal == "added" and turn == 3):
                self._install_personal_search("default")
            client.chat("hello", thread_id="shared", **options)
        assert calls == [(None, 1), (None, 2), ("default", 1), ("default", 2), (None, 1)]
        assert builds == [None, "default", None]

    @pytest.fixture
    def mcp_client(self, client):
        from deerflow.config.app_config import AppConfig
        from deerflow.config.sandbox_config import SandboxConfig

        app_config = AppConfig(models=[], sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
        app_config.tool_search.enabled = False
        client._app_config = app_config
        client._agent_name = "researcher"
        extensions = ExtensionsConfig.model_validate({"mcpServers": {name: {"enabled": True, "capability": {"id": identity}} for name, identity in [("work", "installation-A"), ("personal", "installation-B")]}})
        cached_tools = [tag_mcp_tool(StructuredTool.from_function(lambda: "result", name=f"{name}_search", description="Search"), server_name=name) for name in extensions.mcp_servers]
        graph = MagicMock()
        graph.stream.return_value = []
        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=graph) as create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch("deerflow.client.load_agent_definition") as load_config,
            patch.object(ExtensionsConfig, "from_file", return_value=extensions),
            patch("deerflow.mcp.cache.get_cached_mcp_tools", return_value=cached_tools),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            yield SimpleNamespace(client=client, graph=graph, create_agent=create_agent, load_config=load_config, cached_tools=cached_tools)

    @pytest.mark.parametrize(
        ("selection", "expected_names"),
        [(None, ["work_search", "personal_search"]), ([], []), (["installation-A"], ["work_search"])],
    )
    def test_selects_mcp_tools_without_changing_shared_cache(self, mcp_client, selection, expected_names):
        from deerflow.tools.mcp_metadata import is_mcp_tool

        mcp_client.load_config.return_value = AgentDefinition(AgentConfig(name="researcher", mcp_plugins=selection))
        config = mcp_client.client._get_runnable_config("t1")
        mcp_client.client._ensure_agent(config)

        tools = mcp_client.create_agent.call_args.kwargs["tools"]
        assert [tool.name for tool in tools if is_mcp_tool(tool)] == expected_names
        assert [tool.name for tool in mcp_client.cached_tools] == ["work_search", "personal_search"]

    @pytest.mark.parametrize("selection", [None, [], ["installation-A"]])
    def test_each_stream_carries_mcp_selection_for_delegation_on_cache_hit(self, mcp_client, selection):
        mcp_client.load_config.return_value = AgentDefinition(AgentConfig(name="researcher", mcp_plugins=selection))
        for _ in range(2):
            list(mcp_client.client.stream("hello", thread_id="t1"))

        mcp_client.create_agent.assert_called_once()
        mcp_client.load_config.assert_called_once()
        assert mcp_client.graph.stream.call_count == 2
        for call in mcp_client.graph.stream.call_args_list:
            metadata = call.kwargs["config"]["metadata"]
            assert metadata["mcp_plugins"] == selection

    def test_reuses_graph_when_mcp_selection_order_changes(self, mcp_client):
        agent_config = AgentConfig(name="researcher", mcp_plugins=["installation-A", "installation-B"])
        mcp_client.load_config.return_value = AgentDefinition(agent_config)
        client = mcp_client.client
        client._ensure_agent(client._get_runnable_config("t1"))

        agent_config.mcp_plugins = ["installation-B", "installation-A"]
        config = client._get_runnable_config("t2")
        client._ensure_agent(config)

        mcp_client.create_agent.assert_called_once()
        assert config["metadata"]["mcp_plugins"] == ["installation-B", "installation-A"]

    def test_reset_refreshes_mcp_selection_and_graph_cache_identity(self, mcp_client):
        client = mcp_client.client
        keys = []
        for selection in [None, [], ["installation-A"]]:
            mcp_client.load_config.return_value = AgentDefinition(AgentConfig(name="researcher", mcp_plugins=selection))
            client.reset_agent()
            config = client._get_runnable_config("t1")
            config["metadata"] = {"existing": "preserved", "mcp_plugins": ["installation-B"]}
            client._ensure_agent(config)
            keys.append(client._agent_cache.key)
            assert config["metadata"] == {"existing": "preserved", "mcp_plugins": selection, "tool_groups": None}

            # Changing the saved config takes effect only after reset_agent().
            mcp_client.load_config.return_value = AgentDefinition(AgentConfig(name="researcher", mcp_plugins=["installation-B"]))
            cached_config = client._get_runnable_config("t2")
            client._ensure_agent(cached_config)
            assert cached_config["metadata"]["mcp_plugins"] == selection

        assert keys[0] != keys[1] != keys[2]
        assert mcp_client.load_config.call_count == 3
        assert mcp_client.create_agent.call_count == 3


class TestEnsureAgent:
    @pytest.mark.parametrize("saved_effort", [None, "high"])
    def test_reasoning_effort_reaches_provider(self, client, tmp_path, monkeypatch, saved_effort):
        import httpx

        from deerflow.client import inject_langfuse_metadata
        from deerflow.config.app_config import AppConfig
        from deerflow.config.sandbox_config import SandboxConfig

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths._paths", paths)
        if saved_effort is not None:
            agent_dir = paths.user_agent_dir("test-user", "researcher")
            agent_dir.mkdir(parents=True)
            (agent_dir / "config.yaml").write_text(f"name: researcher\nreasoning_effort: {saved_effort}\n", encoding="utf-8")
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            chunk = {"id": "chatcmpl-effort", "choices": [{"index": 0, "delta": {"content": "Done"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            config = AppConfig(
                models=[
                    {
                        "name": "offline",
                        "use": "langchain_openai:ChatOpenAI",
                        "model": "offline",
                        "api_key": "synthetic-test-key",
                        "http_client": transport,
                        "use_responses_api": False,
                        "reasoning": {"thinking": "optional", "effort": {"values": ["low", "medium", "high"], "default": "medium"}},
                    }
                ],
                tools=[],
                sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            )
            config.tool_search.enabled = False
            monkeypatch.setattr("deerflow.config.app_config._app_config", config)
            monkeypatch.setattr("deerflow.config.app_config._app_config_is_custom", True)
            client._app_config = config
            client._agent_name = "researcher" if saved_effort is not None else None
            with (
                patch("deerflow.client.build_middlewares", return_value=[]),
                patch("deerflow.client.apply_prompt_template", return_value="Answer briefly."),
                patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
                patch.object(ExtensionsConfig, "from_file", return_value=ExtensionsConfig()),
                patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            ):
                for overrides in ({}, {"reasoning_effort": "low"}, {}, {"reasoning_effort": None}, {}):
                    assert client.chat("Hello", thread_id="effort-probe", user_id="test-user", **overrides) == "Done"

                low_assembled = threading.Event()
                resume_low = threading.Event()

                def pause_before_stream(config, *, thread_id, **kwargs):
                    if thread_id == "effort-low":
                        low_assembled.set()
                        assert resume_low.wait(timeout=10), "low-effort call was not released"
                    return inject_langfuse_metadata(config, thread_id=thread_id, **kwargs)

                with (
                    patch("deerflow.client.inject_langfuse_metadata", side_effect=pause_before_stream),
                    concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor,
                ):
                    low = executor.submit(client.chat, "Low turn", thread_id="effort-low", user_id="test-user", reasoning_effort="low")
                    try:
                        assert low_assembled.wait(timeout=10), "low-effort call did not assemble its graph"
                        assert client.chat("High turn", thread_id="effort-high", user_id="test-user", reasoning_effort="high") == "Done"
                    finally:
                        resume_low.set()
                    assert low.result(timeout=10) == "Done"
            assert [request.get("reasoning_effort") for request in requests] == [saved_effort or "medium", "low", saved_effort or "medium", "medium", saved_effort or "medium", "high", "low"]

    @pytest.mark.parametrize(
        ("selection", "saved_model", "when_thinking_disabled"),
        [
            ("agent", "agent-model", None),
            ("constructor", "agent-model", None),
            ("request", "agent-model", None),
            ("global", "agent-model", None),
            ("agent", "", None),
            ("agent", "retired-profile", None),
            ("constructor", "retired-profile", None),
            ("request", "retired-profile", None),
            ("invalid-constructor", "agent-model", None),
            ("invalid-request", "agent-model", None),
            pytest.param("agent", "agent-model", {"max_tokens": 16}, id="thinking-disabled-lower-budget"),
            pytest.param("agent", "agent-model", {"max_tokens": None}, id="thinking-disabled-uncapped"),
        ],
    )
    def test_named_agent_model_profile_reaches_provider(self, client, tmp_path, monkeypatch, selection, saved_model, when_thinking_disabled):
        import httpx

        from deerflow.config.app_config import AppConfig
        from deerflow.config.sandbox_config import SandboxConfig

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths._paths", paths)
        agent_dir = paths.user_agent_dir("test-user", "researcher")
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text(
            f"name: researcher\nmodel: {json.dumps(saved_model)}\nmodel_settings:\n  temperature: 0.7\n  max_tokens: 32\n",
            encoding="utf-8",
        )
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            chunk = {"id": "chatcmpl-profile", "choices": [{"index": 0, "delta": {"content": "Done"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            app_config = AppConfig(
                models=[
                    {
                        "name": name,
                        "use": "langchain_openai:ChatOpenAI",
                        "model": name,
                        "api_key": "offline-placeholder",
                        "http_client": transport,
                        "use_responses_api": False,
                        "temperature": 0.2,
                        "max_tokens": None if name == "agent-model" else 64,
                        "supports_thinking": True,
                        "when_thinking_disabled": when_thinking_disabled,
                    }
                    for name in ("global-default", "agent-model", "explicit-model")
                ],
                tools=[{"name": "write_file", "group": "file:write", "use": "deerflow.sandbox.tools:write_file_tool"}],
                sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            )
            app_config.tool_search.enabled = False
            monkeypatch.setattr("deerflow.config.app_config._app_config", app_config)
            monkeypatch.setattr("deerflow.config.app_config._app_config_is_custom", True)
            client._app_config = app_config
            client._agent_name = None if selection == "global" else "researcher"
            client._model_name = "explicit-model" if selection == "constructor" else "unknown-explicit" if selection == "invalid-constructor" else None
            overrides = {"model_name": "explicit-model"} if selection == "request" else {"model_name": "unknown-explicit"} if selection == "invalid-request" else {}
            if when_thinking_disabled is not None:
                overrides["thinking_enabled"] = False
            # Keep saved configuration, the real graph, model factory and SDK;
            # isolate prompt/middleware work unrelated to model selection.
            with (
                patch("deerflow.client.build_middlewares", return_value=[]) as build_middlewares,
                patch("deerflow.client.apply_prompt_template", return_value="Answer briefly."),
                patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
                patch.object(ExtensionsConfig, "from_file", return_value=ExtensionsConfig()),
                patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            ):
                if selection.startswith("invalid-"):
                    with pytest.raises(ValueError, match="unknown-explicit"):
                        client.chat("Hello", thread_id="model-profile", user_id="test-user", **overrides)
                    assert requests == []
                    return
                assert client.chat("Hello", thread_id="model-profile", user_id="test-user", **overrides) == "Done"
                assert client.chat("Again", thread_id="model-profile", user_id="test-user", **overrides) == "Done"

        expected_model = "explicit-model" if selection in {"constructor", "request"} else "global-default" if selection == "global" or saved_model in {"", "retired-profile"} else "agent-model"
        expected_max_tokens = 64 if selection == "global" else 32
        if when_thinking_disabled is not None:
            expected_max_tokens = when_thinking_disabled["max_tokens"]
        assert build_middlewares.call_args.kwargs["output_cap"] == expected_max_tokens
        assert len(requests) == 2
        for request in requests:
            assert request["model"] == expected_model
            assert request["temperature"] == (0.2 if selection == "global" else 0.7)
            write_file = next(tool["function"] for tool in request["tools"] if tool["function"]["name"] == "write_file")
            budget_notes = [line for line in write_file["description"].splitlines() if line.startswith("PER-RESPONSE BUDGET:")]
            if expected_max_tokens is None:
                assert "max_completion_tokens" not in request
                assert not budget_notes
            else:
                assert request["max_completion_tokens"] == expected_max_tokens
                assert len(budget_notes) == 1
                assert budget_notes[0].startswith(f"PER-RESPONSE BUDGET: your output limit is {expected_max_tokens} tokens")

    @pytest.mark.parametrize(
        ("groups", "expected"),
        [(None, {"read_file", "write_file"}), ([], set()), (["file:read"], {"read_file"})],
    )
    def test_named_agent_tool_groups_reach_model_and_delegation(self, client, tmp_path, monkeypatch, groups, expected):
        import httpx
        from langchain_openai import ChatOpenAI

        from deerflow.config.app_config import AppConfig
        from deerflow.config.sandbox_config import SandboxConfig

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths._paths", paths)
        agent_dir = paths.user_agent_dir("test-user", "researcher")
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text(json.dumps({"name": "researcher", "tool_groups": groups}), encoding="utf-8")
        app_config = AppConfig(
            models=[],
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            tools=[
                {"name": "read_file", "group": "file:read", "use": "deerflow.sandbox.tools:read_file_tool"},
                {"name": "write_file", "group": "file:write", "use": "deerflow.sandbox.tools:write_file_tool"},
            ],
        )
        app_config.tool_search.enabled = False
        monkeypatch.setattr("deerflow.config.app_config._app_config", app_config)
        monkeypatch.setattr("deerflow.config.app_config._app_config_is_custom", True)
        client._app_config = app_config
        client._agent_name = "researcher"
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            chunk = {"id": "chatcmpl-groups", "choices": [{"index": 0, "delta": {"content": "Done"}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        # Retain saved config loading, tool assembly, graph execution and SDK
        # serialization. Prompt/middleware assembly is unrelated to selection.
        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            model = ChatOpenAI(model="offline", api_key="offline-placeholder", http_client=transport, use_responses_api=False)
            with (
                patch("deerflow.client.create_chat_model", return_value=model),
                patch("deerflow.client.build_middlewares", return_value=[]),
                patch("deerflow.client.apply_prompt_template", return_value="Answer briefly."),
                patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
                patch.object(ExtensionsConfig, "from_file", return_value=ExtensionsConfig()),
                patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            ):
                client._ensure_agent(client._get_runnable_config("group-test"), context={"user_id": "test-user"})
                with patch.object(client._agent_cache.graph, "stream", wraps=client._agent_cache.graph.stream) as stream:
                    assert client.chat("Hello", thread_id="group-test", user_id="test-user") == "Done"
                    assert client.chat("Again", thread_id="group-test", user_id="test-user") == "Done"
                (agent_dir / "config.yaml").write_text(json.dumps({"name": "researcher", "tool_groups": ["file:write"]}), encoding="utf-8")
                client.reset_agent()
                assert client.chat("Refresh", thread_id="group-test", user_id="test-user") == "Done"

        assert len(requests) == 3
        for request, selected in zip(requests, [expected, expected, {"write_file"}], strict=True):
            names = {item["function"]["name"] for item in request["tools"]}
            assert names & {"read_file", "write_file"} == selected
            assert "present_files" in names  # Built-ins retain their existing policy.
        for call in stream.call_args_list:
            assert call.kwargs["config"]["metadata"]["tool_groups"] == groups

    @pytest.mark.parametrize(
        ("agent_name", "agent_config", "expected_memory_enabled"),
        [
            ("stateless-agent", AgentConfig(name="stateless-agent", memory_enabled=False), False),
            ("stateful-agent", AgentConfig(name="stateful-agent"), True),
            (None, None, True),
        ],
    )
    def test_applies_custom_agent_memory_policy(
        self,
        client,
        agent_name,
        agent_config,
        expected_memory_enabled,
    ):
        client._agent_name = agent_name
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch("deerflow.client.load_agent_definition", return_value=AgentDefinition(agent_config)) as mock_load_agent_config,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config, context={"user_id": "owner-1"})

        if agent_name is None:
            mock_load_agent_config.assert_not_called()
        else:
            mock_load_agent_config.assert_called_once_with(agent_name, user_id="owner-1")
        assert mock_build_middlewares.call_args.kwargs["memory_enabled"] is expected_memory_enabled
        assert mock_apply_prompt.call_args.kwargs["memory_enabled"] is expected_memory_enabled

    @pytest.mark.parametrize(("tool_names", "expected"), [(["read_file", "write_file", "bash"], True), (["read_file", "write_file"], False)])
    def test_tells_the_prompt_whether_bash_is_bound(self, client, tool_names, expected):
        config = client._get_runnable_config("t1")
        tools = [StructuredTool.from_function(lambda: "", name=name, description=name) for name in tool_names]

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=tools) as mock_get_tools,
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config, context={"user_id": "owner-1"})

        assert mock_apply_prompt.call_args.kwargs["bash_available"] is expected
        assert mock_get_tools.call_args.kwargs["mcp_user_id"] == "owner-1"

    def test_reuses_named_agent_config_on_cached_agent_fast_path(self, client):
        client._agent_name = "stateful-agent"
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch(
                "deerflow.client.load_agent_definition",
                return_value=AgentDefinition(AgentConfig(name="stateful-agent")),
            ) as mock_load_agent_config,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config, context={"user_id": "owner-1"})
            client._ensure_agent(config, context={"user_id": "owner-1"})

        mock_load_agent_config.assert_called_once_with("stateful-agent", user_id="owner-1")
        assert mock_create_agent.call_count == 1

    def test_reset_agent_refreshes_named_agent_config(self, client):
        client._agent_name = "custom-agent"
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=[MagicMock(), MagicMock()]),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch(
                "deerflow.client.load_agent_definition",
                side_effect=[
                    AgentDefinition(AgentConfig(name="custom-agent", memory_enabled=False)),
                    AgentDefinition(AgentConfig(name="custom-agent", memory_enabled=True)),
                ],
            ) as mock_load_agent_config,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config, context={"user_id": "owner-1"})
            client.reset_agent()
            client._ensure_agent(config, context={"user_id": "owner-1"})

        assert mock_load_agent_config.call_count == 2

    @pytest.mark.parametrize(
        "config_error",
        [
            FileNotFoundError("missing config"),
            ValueError("invalid config"),
        ],
        ids=["missing", "invalid"],
    )
    def test_unreadable_named_agent_config_preserves_legacy_memory_default(
        self,
        client,
        caplog,
        config_error,
    ):
        client._agent_name = "soul-only-agent"
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.load_agent_definition", side_effect=config_error) as mock_load_agent_config,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config, context={"user_id": "owner-1"})
            client._ensure_agent(config, context={"user_id": "owner-1"})

        mock_load_agent_config.assert_called_once_with("soul-only-agent", user_id="owner-1")
        assert mock_build_middlewares.call_args.kwargs["memory_enabled"] is True
        assert "using the memory-enabled compatibility default" in caplog.text

    def test_authorization_filters_framework_tools_and_reuses_provider(self, client, mock_app_config):
        from deerflow.authz.provider import AuthzDecision, AuthzReason

        class Provider:
            name = "test"

            def filter_resources(self, principal, resource_type, candidates):
                return [name for name in candidates if name in {"safe_tool", "history_read"}]

            def authorize(self, request):
                # Phase 3: model:use is now checked during assembly; allow it so
                # the model name passes through. Tool-level authorize is still
                # not invoked here (filter_resources drives tool assembly).
                return AuthzDecision(allow=True, reasons=[AuthzReason(code="authz.allowed")])

            async def aauthorize(self, request):
                return self.authorize(request)

        provider = Provider()
        mock_app_config.authorization = AuthorizationConfig(
            enabled=True,
            provider=AuthorizationProviderConfig(use="unused:Provider"),
        )
        mock_app_config.skills.deferred_discovery = True
        from deerflow.config.task_continuity_config import TaskContinuityConfig

        mock_app_config.task_continuity = TaskContinuityConfig(enabled=True)
        client._app_config = mock_app_config

        safe_tool = StructuredTool.from_function(lambda: "safe", name="safe_tool", description="safe")
        denied_tool = StructuredTool.from_function(lambda: "denied", name="denied_tool", description="denied")
        describe_tool = StructuredTool.from_function(lambda: "describe", name="describe_skill", description="describe")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[MagicMock()]),
            patch("deerflow.client.build_skill_search_setup", return_value=SimpleNamespace(describe_skill_tool=describe_tool, skill_names=frozenset({"example"}))),
            patch.object(client, "_get_tools", return_value=[safe_tool, denied_tool]),
            patch("deerflow.authz.tool_filter.resolve_authorization_provider", return_value=provider),
            patch("deerflow.agents.lead_agent.agent.resolve_authorization_provider", return_value=provider),
            patch("deerflow.authz.skill_filter.resolve_authorization_provider", return_value=provider),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(client._get_runnable_config("t1"), context={"user_role": "user"})

        assert [tool.name for tool in mock_create_agent.call_args.kwargs["tools"]] == ["safe_tool", "history_read"]
        assert mock_build_middlewares.call_args.kwargs["authorization_provider"] is provider

    def test_authorization_cache_key_uses_complete_principal(self, client, mock_app_config):
        mock_app_config.authorization = AuthorizationConfig(
            enabled=True,
            provider=AuthorizationProviderConfig(
                use="deerflow.authz.rbac:RbacAuthorizationProvider",
                config={"roles": {"user": {"tools": {"allow": "*"}}}},
            ),
        )
        client._app_config = mock_app_config

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=[MagicMock(), MagicMock()]) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            config = client._get_runnable_config("t1")
            client._ensure_agent(config, context={"user_id": "u1", "user_role": "user", "authz_attributes": {"department": "eng"}})
            client._ensure_agent(config, context={"user_id": "u2", "user_role": "user", "authz_attributes": {"department": "eng"}})

        assert mock_create_agent.call_count == 2

    def test_disabled_authorization_cache_key_still_isolates_effective_users(self, client, mock_app_config):
        """User-bound prompts/middleware must never be reused across embedded callers."""
        mock_app_config.authorization = AuthorizationConfig(enabled=False)
        client._app_config = mock_app_config

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=[MagicMock(), MagicMock()]) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            config = client._get_runnable_config("t1")
            client._ensure_agent(config, context={"user_id": "alice"})
            client._ensure_agent(config, context={"user_id": "bob"})

        assert mock_create_agent.call_count == 2
        assert [call.kwargs["user_id"] for call in mock_build_middlewares.call_args_list] == ["alice", "bob"]
        assert [call.kwargs["user_id"] for call in mock_apply_prompt.call_args_list] == ["alice", "bob"]

    def test_authorization_cache_key_snapshots_nested_attributes(self, client, mock_app_config):
        mock_app_config.authorization = AuthorizationConfig(
            enabled=True,
            provider=AuthorizationProviderConfig(
                use="deerflow.authz.rbac:RbacAuthorizationProvider",
                config={"roles": {"user": {"tools": {"allow": "*"}}}},
            ),
        )
        client._app_config = mock_app_config
        attributes = {"groups": ["reader"]}

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=[MagicMock(), MagicMock()]) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            config = client._get_runnable_config("t1")
            context = {
                "user_role": "user",
                "authz_attributes": attributes,
            }
            client._ensure_agent(config, context=context)
            attributes["groups"].append("admin")
            client._ensure_agent(config, context=context)

        assert mock_create_agent.call_count == 2

    def test_disabled_authorization_preserves_framework_tool_order(self, client, mock_app_config):
        mock_app_config.authorization = AuthorizationConfig(enabled=False)
        mock_app_config.tool_search.enabled = True
        mock_app_config.skills.deferred_discovery = True
        client._app_config = mock_app_config
        mcp_tool = tag_mcp_tool(StructuredTool.from_function(lambda: "mcp", name="mcp_tool", description="mcp"))
        describe_tool = StructuredTool.from_function(lambda: "describe", name="describe_skill", description="describe")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[MagicMock()]),
            patch(
                "deerflow.client.build_skill_search_setup",
                return_value=SimpleNamespace(
                    describe_skill_tool=describe_tool,
                    skill_names=frozenset({"example"}),
                ),
            ),
            patch.object(client, "_get_tools", return_value=[mcp_tool]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(client._get_runnable_config("t1"))

        assert [tool.name for tool in mock_create_agent.call_args.kwargs["tools"]] == [
            "mcp_tool",
            "tool_search",
            "describe_skill",
        ]

    def test_creates_agent(self, client):
        """_ensure_agent creates an agent on first call."""
        mock_agent = MagicMock()
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=mock_agent) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch("deerflow.client.load_agent_definition", return_value=AgentDefinition(AgentConfig(name="custom-agent"))),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
        ):
            client._agent_name = "custom-agent"
            client._available_skills = {"test_skill"}
            client._ensure_agent(config)

        assert client._agent_cache.graph is mock_agent
        # Verify agent_name propagation
        mock_build_middlewares.assert_called_once()
        assert mock_build_middlewares.call_args.kwargs.get("agent_name") == "custom-agent"
        assert mock_build_middlewares.call_args.kwargs.get("memory_enabled") is True
        mock_apply_prompt.assert_called_once()
        assert mock_apply_prompt.call_args.kwargs.get("agent_name") == "custom-agent"
        assert mock_apply_prompt.call_args.kwargs.get("available_skills") == {"test_skill"}
        assert mock_apply_prompt.call_args.kwargs.get("memory_enabled") is True
        assert mock_create_agent.call_args.kwargs["state_schema"] is ThreadState

    def test_delta_mode_selects_state_and_normalizes_middleware(self, client):
        mock_agent = MagicMock()
        middleware = ViewImageMiddleware()
        original_schema = middleware.state_schema
        client._checkpoint_channel_mode = "delta"
        config = client._get_runnable_config("t-delta")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=mock_agent) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[middleware]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config)

        call_kwargs = mock_create_agent.call_args.kwargs
        assert call_kwargs["state_schema"] is DeltaThreadState
        assert call_kwargs["middleware"][0] is not middleware
        assert middleware.state_schema is original_schema

    def test_uses_default_checkpointer_when_available(self, client):
        mock_agent = MagicMock()
        mock_checkpointer = MagicMock()
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=mock_agent) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=mock_checkpointer),
        ):
            client._ensure_agent(config)

        assert mock_create_agent.call_args.kwargs["checkpointer"] is mock_checkpointer

    def test_injects_custom_middlewares(self, client):
        mock_agent = MagicMock()
        mock_custom_middleware = MagicMock()
        client._middlewares = [mock_custom_middleware]
        config = client._get_runnable_config("t1")

        mock_clarification = MagicMock()
        mock_clarification.__class__.__name__ = "ClarificationMiddleware"

        def fake_build_middlewares(*args, **kwargs):
            custom = kwargs.get("custom_middlewares") or []
            return [MagicMock()] + custom + [mock_clarification]

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=mock_agent) as mock_create_agent,
            patch("deerflow.client.build_middlewares", side_effect=fake_build_middlewares),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
        ):
            client._ensure_agent(config)

        called_middlewares = mock_create_agent.call_args.kwargs["middleware"]
        assert len(called_middlewares) == 3
        assert called_middlewares[-2] is mock_custom_middleware
        assert called_middlewares[-1] is mock_clarification

    def test_skips_default_checkpointer_when_unconfigured(self, client):
        mock_agent = MagicMock()
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=mock_agent) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config)

        assert "checkpointer" not in mock_create_agent.call_args.kwargs

    def test_reuses_agent_same_config(self, client):
        """_ensure_agent does not recreate if config key unchanged."""
        from deerflow.runtime.user_context import get_effective_user_id

        mock_agent = MagicMock()
        key = (
            None,
            True,
            None,
            False,
            False,
            None,
            None,
            None,
            True,
            None,
            None,
            None,
            "full",
            10,
            get_effective_user_id(),
            None,
            None,
            False,
        )

        client._agent_cache = _CachedAgent(key, mock_agent, None)
        config = client._get_runnable_config("t1")
        client._ensure_agent(config)

        # Should still be the same mock — no recreation
        assert client._agent_cache.graph is mock_agent

    def test_invalidates_cached_agent_when_host_bash_capability_changes(self, client, monkeypatch):
        """Initializing a custom provider with ``supports_isolated_bash = False`` must invalidate cached graphs."""
        import sys
        from types import ModuleType

        from deerflow.sandbox import SandboxProvider, catalog
        from deerflow.sandbox import sandbox_provider as sandbox_provider_module
        from deerflow.sandbox.security import is_host_bash_allowed

        module_name = "_deerflow_test_client_late_host_provider"
        use_path = f"{module_name}:LateHostProvider"
        client._app_config.sandbox = SimpleNamespace(use=use_path)
        monkeypatch.delitem(sys.modules, module_name, raising=False)
        monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
        sandbox_provider_module.reset_sandbox_provider()

        built_tool_sets: list[list[str]] = []

        def fake_get_tools(**_kwargs):
            tools = [SimpleNamespace(name="ls")]
            if is_host_bash_allowed(client._app_config):
                tools.append(SimpleNamespace(name="bash"))
            return tools

        def record_create_agent(*_args, **kwargs):
            built_tool_sets.append([t.name for t in kwargs.get("tools", [])])
            return MagicMock()

        try:
            with (
                patch("deerflow.client.create_chat_model"),
                patch("deerflow.client.create_agent", side_effect=record_create_agent),
                patch("deerflow.client.build_middlewares", return_value=[]),
                patch("deerflow.client.apply_prompt_template", return_value="prompt"),
                patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
                patch.object(client, "_get_tools", side_effect=fake_get_tools),
                patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            ):
                # Turn 1 (cold, before provider module loads): transitional allow includes bash.
                graph_cold, _ = client._ensure_agent(client._get_runnable_config("t1"))
                assert built_tool_sets == [["ls", "bash"]]

                # Provider initializes with explicit supports_isolated_bash = False.
                class _LateHostProvider(SandboxProvider):
                    supports_isolated_bash = False

                    def acquire(self, thread_id=None, *, user_id=None):
                        return "id"

                    def get(self, sandbox_id):
                        return None

                    def release(self, sandbox_id):
                        pass

                _LateHostProvider.__module__ = module_name
                fake_mod = ModuleType(module_name)
                fake_mod.LateHostProvider = _LateHostProvider
                monkeypatch.setitem(sys.modules, module_name, fake_mod)
                sandbox_provider_module.set_sandbox_provider(_LateHostProvider(), factory_path=use_path)

                # Next turn on the same thread and on a new thread must rebuild without bash.
                graph_warm_t1, _ = client._ensure_agent(client._get_runnable_config("t1"))
                graph_warm_t2, _ = client._ensure_agent(client._get_runnable_config("t2"))
                assert graph_warm_t1 is not graph_cold
                assert graph_warm_t2 is graph_warm_t1
                assert built_tool_sets == [["ls", "bash"], ["ls"]]

                # Reverse switch (False -> True, e.g. switching to an isolated provider) also invalidates.
                client._app_config.sandbox = SimpleNamespace(use="aio")
                graph_isolated, _ = client._ensure_agent(client._get_runnable_config("t1"))
                assert graph_isolated is not graph_warm_t1
                assert built_tool_sets == [["ls", "bash"], ["ls"], ["ls", "bash"]]
        finally:
            sandbox_provider_module.reset_sandbox_provider()

    def test_recreates_agent_when_subagent_limits_change(self, client):
        """Subagent limit changes alter prompt/middleware and must invalidate the cached agent."""
        config1 = client._get_runnable_config("t1")
        config1["configurable"].update(
            {
                "subagent_enabled": True,
                "max_concurrent_subagents": 2,
                "max_total_subagents": 5,
            }
        )
        config2 = client._get_runnable_config("t1")
        config2["configurable"].update(
            {
                "subagent_enabled": True,
                "max_concurrent_subagents": 4,
                "max_total_subagents": 5,
            }
        )

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=[MagicMock(), MagicMock()]) as mock_create_agent,
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config1)
            client._ensure_agent(config2)

        assert mock_create_agent.call_count == 2

    def test_null_subagent_total_limit_falls_back_to_app_config(self, client, mock_app_config):
        """An explicit ``null`` cap means "unset", not a value to hand to the clamp."""
        mock_app_config.subagents.max_total_per_run = 4
        config = client._get_runnable_config("t1")
        config["configurable"].update({"subagent_enabled": True, "max_total_subagents": None})

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
        ):
            client._ensure_agent(config)

        assert mock_apply_prompt.call_args.kwargs["max_total_subagents"] == 4

    def test_deferred_skill_discovery_wired_when_enabled(self, client, mock_app_config):
        """When skills.deferred_discovery=True, skill_names reaches apply_prompt_template
        (parity with agent.py — config flag must not be a silent no-op on the embedded path)."""
        from pathlib import Path

        from deerflow.skills.types import Skill, SkillCategory

        fake_skill = Skill(
            name="deep-research",
            description="Multi-source research",
            license=None,
            skill_dir=Path("/mnt/skills/public/deep-research"),
            skill_file=Path("/mnt/skills/public/deep-research/SKILL.md"),
            relative_path=Path("deep-research"),
            category=SkillCategory.PUBLIC,
            enabled=True,
        )

        mock_app_config.skills.deferred_discovery = True
        mock_app_config.skills.container_path = "/mnt/skills"
        mock_app_config.tool_search.enabled = False
        client._app_config = mock_app_config
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[fake_skill]),
        ):
            client._ensure_agent(config)

        skill_names_arg = mock_apply_prompt.call_args.kwargs.get("skill_names")
        assert skill_names_arg is not None, "skill_names must be passed when deferred_discovery=True"
        assert "deep-research" in skill_names_arg

    def test_deferred_skill_discovery_not_wired_when_disabled(self, client, mock_app_config):
        """When skills.deferred_discovery=False, skill_names is None so the legacy prompt path runs."""
        from pathlib import Path

        from deerflow.skills.types import Skill, SkillCategory

        fake_skill = Skill(
            name="deep-research",
            description="Multi-source research",
            license=None,
            skill_dir=Path("/mnt/skills/public/deep-research"),
            skill_file=Path("/mnt/skills/public/deep-research/SKILL.md"),
            relative_path=Path("deep-research"),
            category=SkillCategory.PUBLIC,
            enabled=True,
        )

        mock_app_config.skills.deferred_discovery = False
        mock_app_config.skills.container_path = "/mnt/skills"
        mock_app_config.tool_search.enabled = False
        client._app_config = mock_app_config
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt") as mock_apply_prompt,
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[fake_skill]),
        ):
            client._ensure_agent(config)

        skill_names_arg = mock_apply_prompt.call_args.kwargs.get("skill_names")
        assert skill_names_arg is None, "skill_names must be None when deferred_discovery=False"

    def test_mcp_routing_middleware_wired_when_tool_search_enabled(self, client, mock_app_config):
        """Embedded client builds McpRoutingMiddleware from routed deferred MCP tools.

        RFC §10.3/§12.5 requires verifying the actual embedded-client builder path
        rather than assuming it inherits lead-agent behavior. Exercises the real
        assemble_deferred_tools + build_mcp_routing_middleware wiring and asserts a
        genuine McpRoutingMiddleware reaches build_middlewares.
        """
        from langchain_core.tools import tool as as_tool

        from deerflow.agents.middlewares.mcp_routing_middleware import McpRoutingMiddleware
        from deerflow.tools.mcp_metadata import tag_mcp_routing, tag_mcp_tool

        @as_tool
        def postgres_query(sql: str) -> str:
            "Query Postgres."
            return sql

        tag_mcp_tool(postgres_query)
        tag_mcp_routing(postgres_query, {"mode": "prefer", "priority": 100, "keywords": ["orders"]})

        mock_app_config.tool_search.enabled = True
        mock_app_config.tool_search.auto_promote_top_k = 3
        mock_app_config.skills.deferred_discovery = False
        client._app_config = mock_app_config
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch.object(client, "_get_tools", return_value=[postgres_query]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
        ):
            client._ensure_agent(config)

        routing_arg = mock_build_middlewares.call_args.kwargs.get("mcp_routing_middleware")
        assert isinstance(routing_arg, McpRoutingMiddleware)
        assert routing_arg._matched_names({"messages": [HumanMessage(content="show orders")]}) == []

    def test_mcp_routing_middleware_absent_when_tool_search_disabled(self, client, mock_app_config):
        """No routing middleware is built on the embedded path when tool_search is off."""
        mock_app_config.tool_search.enabled = False
        mock_app_config.skills.deferred_discovery = False
        client._app_config = mock_app_config
        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]) as mock_build_middlewares,
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=None),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
        ):
            client._ensure_agent(config)

        assert mock_build_middlewares.call_args.kwargs.get("mcp_routing_middleware") is None


# ---------------------------------------------------------------------------
# get_model
# ---------------------------------------------------------------------------


class TestGetModel:
    def test_found(self, client):
        model_cfg = MagicMock()
        model_cfg.name = "test-model"
        model_cfg.model = "test-model"
        model_cfg.display_name = "Test Model"
        model_cfg.description = "A test model"
        model_cfg.supports_thinking = True
        model_cfg.supports_reasoning_effort = True
        client._app_config.get_model_config.return_value = model_cfg

        result = client.get_model("test-model")
        assert result == {
            "name": "test-model",
            "model": "test-model",
            "display_name": "Test Model",
            "description": "A test model",
            "supports_thinking": True,
            "supports_reasoning_effort": True,
            "reasoning": {
                "thinking": "optional",
                "effort": {"values": ["minimal", "low", "medium", "high"], "default": None, "aliases": {}},
                "history": None,
                "source": "legacy",
            },
        }

    def test_not_found(self, client):
        client._app_config.get_model_config.return_value = None
        assert client.get_model("nonexistent") is None


# ---------------------------------------------------------------------------
# Thread Queries (list_threads / get_thread)
# ---------------------------------------------------------------------------


class TestThreadQueries:
    def _make_mock_checkpoint_tuple(
        self,
        thread_id: str,
        checkpoint_id: str,
        ts: str,
        title: str | None = None,
        parent_id: str | None = None,
        messages: list = None,
        pending_writes: list = None,
    ):
        cp = MagicMock()
        cp.config = {"configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id}}

        channel_values = {}
        if title is not None:
            channel_values["title"] = title
        if messages is not None:
            channel_values["messages"] = messages

        cp.checkpoint = {"ts": ts, "channel_values": channel_values}
        cp.metadata = {"source": "test"}

        if parent_id:
            cp.parent_config = {"configurable": {"thread_id": thread_id, "checkpoint_id": parent_id}}
        else:
            cp.parent_config = {}

        cp.pending_writes = pending_writes or []
        return cp

    @staticmethod
    def _make_mock_snapshot(checkpoint_tuple):
        snapshot = MagicMock()
        snapshot.values = dict(checkpoint_tuple.checkpoint["channel_values"])
        snapshot.config = checkpoint_tuple.config
        snapshot.parent_config = checkpoint_tuple.parent_config
        snapshot.metadata = checkpoint_tuple.metadata
        snapshot.next = ()
        snapshot.tasks = ()
        snapshot.created_at = checkpoint_tuple.checkpoint["ts"]
        return snapshot

    @pytest.fixture(params=SAVER_KINDS)
    def saver(self, request):
        with make_saver(request.param) as saver:
            saver.kind = request.param
            yield saver

    def test_list_threads_empty(self, client, saver):
        client._checkpointer = saver

        assert client.list_threads() == {"thread_list": []}

    def test_list_threads_limit_counts_threads_not_checkpoints(self, client, saver):
        client._checkpointer = saver
        put_thread(saver, "t-old", ["2023-01-01T10:00:00Z", "2023-01-01T10:01:00Z"])
        # A long conversation writes far more checkpoints than the limit.
        put_thread(saver, "t-busy", [f"2023-01-02T10:{minute:02d}:00Z" for minute in range(30)])

        threads = client.list_threads(limit=2)["thread_list"]

        assert [t["thread_id"] for t in threads] == ["t-busy", "t-old"]

    def test_list_threads_reports_first_and_latest_checkpoint(self, client, saver):
        client._checkpointer = saver
        checkpoint_ids = put_thread(saver, "t1", ["2023-01-01T10:00:00Z", "2023-01-01T10:05:00Z", "2023-01-01T10:09:00Z"], title="Thread 1")

        (thread,) = client.list_threads()["thread_list"]

        assert thread == {
            "thread_id": "t1",
            "created_at": "2023-01-01T10:00:00Z",
            "updated_at": "2023-01-01T10:09:00Z",
            "latest_checkpoint_id": checkpoint_ids[-1],
            "title": "Thread 1 #2",
        }

    def test_list_threads_sorts_by_creation_then_slices(self, client, saver):
        client._checkpointer = saver
        put_thread(saver, "t-first", ["2023-01-01T10:00:00Z"])
        put_thread(saver, "t-second", ["2023-01-02T10:00:00Z"])
        put_thread(saver, "t-third", ["2023-01-03T10:00:00Z"])
        put_thread(saver, "t-first", ["2023-01-05T10:00:00Z"])  # later activity does not change creation order

        threads = client.list_threads(limit=2)["thread_list"]

        assert [t["thread_id"] for t in threads] == ["t-third", "t-second"]

    def test_list_threads_sort_by_updated_at_returns_most_recently_written(self, client, saver):
        client._checkpointer = saver
        put_thread(saver, "t-first", ["2023-01-01T10:00:00Z"])
        put_thread(saver, "t-second", ["2023-01-02T10:00:00Z"])
        put_thread(saver, "t-third", ["2023-01-03T10:00:00Z"])
        put_thread(saver, "t-first", ["2023-01-05T10:00:00Z"])

        threads = client.list_threads(limit=2, sort_by="updated_at")["thread_list"]

        assert [t["thread_id"] for t in threads] == ["t-first", "t-third"]

    def test_list_threads_includes_threads_seeded_without_an_input_checkpoint(self, client, saver):
        client._checkpointer = saver
        put_thread(saver, "t-run", ["2023-01-01T10:00:00Z", "2023-01-01T10:01:00Z"])
        # The Gateway seeds a branch through update_state, so its first checkpoint is step 0.
        put_thread(saver, "t-branch", ["2023-01-02T10:00:00Z", "2023-01-02T10:00:01Z"], title="My branch", first_step=0, first_source="branch")

        threads = client.list_threads()["thread_list"]

        assert [(t["thread_id"], t["created_at"]) for t in threads] == [("t-branch", "2023-01-02T10:00:00Z"), ("t-run", "2023-01-01T10:00:00Z")]

    def test_list_threads_orders_goal_writes_by_checkpoint_not_ts(self, client, saver):
        client._checkpointer = saver
        put_thread(saver, "t-a", ["2023-01-01T10:00:00Z"])
        put_thread(saver, "t-b", ["2023-01-02T10:00:00Z"])
        # A goal write keeps the copied checkpoint's ts but is the newest write.
        goal_checkpoint_id = put_goal_write(saver, "t-a")

        (thread,) = client.list_threads(limit=1, sort_by="updated_at")["thread_list"]

        assert thread["thread_id"] == "t-a"
        assert thread["latest_checkpoint_id"] == goal_checkpoint_id
        assert thread["updated_at"] == "2023-01-01T10:00:00Z"

    def test_list_threads_ignores_subgraph_namespaces(self, client, saver):
        client._checkpointer = saver
        # Subgraph checkpoints are written both before and after the thread's own.
        put_thread(saver, "t1", ["2023-01-01T09:00:00Z"], checkpoint_ns="subgraph-a")
        checkpoint_ids = put_thread(saver, "t1", ["2023-01-01T10:00:00Z", "2023-01-01T10:05:00Z"])
        put_thread(saver, "t1", ["2023-01-01T10:09:00Z"], checkpoint_ns="subgraph-b")

        (thread,) = client.list_threads()["thread_list"]

        assert thread["created_at"] == "2023-01-01T10:00:00Z"
        assert thread["updated_at"] == "2023-01-01T10:05:00Z"
        assert thread["latest_checkpoint_id"] == checkpoint_ids[-1]

    def test_list_threads_reads_sql_savers_from_the_index(self, client, saver):
        if saver.kind not in INDEXED_SAVER_KINDS:
            pytest.skip("only SQL savers have a thread index")
        client._checkpointer = saver
        put_thread(saver, "t1", ["2023-01-01T10:00:00Z", "2023-01-01T10:01:00Z"])

        with patch.object(type(saver), "list", side_effect=AssertionError("walked every checkpoint")):
            threads = client.list_threads()["thread_list"]

        assert [t["thread_id"] for t in threads] == ["t1"]

    def test_list_threads_rejects_unknown_sort_key(self, client, saver):
        client._checkpointer = saver

        with pytest.raises(ValueError, match="sort_by"):
            client.list_threads(sort_by="title")

    def test_tui_session_resolves_past_a_busy_thread(self, client, saver):
        from deerflow.tui.cli import LaunchPlan
        from deerflow.tui.session import Session

        client._checkpointer = saver
        put_thread(saver, "t-old", ["2023-01-01T10:00:00Z"], title="Old chat")
        put_thread(saver, "t-branch", ["2023-01-01T11:00:00Z"], title="My branch", first_step=0, first_source="branch")
        put_thread(saver, "t-busy", [f"2023-01-02T10:{minute:02d}:00Z" for minute in range(120)], title="Busy chat")
        put_goal_write(saver, "t-old")
        session = Session(client=client)

        # --resume <title> finds threads whose checkpoints fall outside the newest 100,
        # including a branch that never had an input checkpoint.
        assert session.resolve_ref("Old chat #0") == "t-old"
        assert session.resolve_ref("My branch #0") == "t-branch"
        # --continue resumes the thread written most recently, even by a goal write.
        assert session.resolve_thread(LaunchPlan(mode="tui", continue_recent=True)) == "t-old"

    def test_list_threads_fallback_checkpointer(self, client):
        mock_checkpointer = MagicMock()
        mock_checkpointer.list.return_value = []

        with patch("deerflow.runtime.checkpointer.provider.get_checkpointer", return_value=mock_checkpointer):
            # No internal checkpointer, should fetch from provider
            result = client.list_threads()

        assert result == {"thread_list": []}
        mock_checkpointer.list.assert_called_once()

    def test_get_thread(self, client):
        mock_checkpointer = MagicMock()
        client._checkpointer = mock_checkpointer
        agent = MagicMock()

        msg1 = HumanMessage(content="Hello", id="m1")
        msg2 = AIMessage(content="Hi there", id="m2")

        cp1 = self._make_mock_checkpoint_tuple("t1", "c1", "2023-01-01T10:00:00Z", messages=[msg1])
        cp2 = self._make_mock_checkpoint_tuple(
            "t1",
            "c2",
            "2023-01-01T10:01:00Z",
            parent_id="c1",
            messages=[msg1, msg2],
            pending_writes=[("task_1", "messages", {"text": "pending"})],
        )
        cp3_no_ts = self._make_mock_checkpoint_tuple("t1", "c3", None)
        snapshots = [
            self._make_mock_snapshot(cp2),
            self._make_mock_snapshot(cp1),
            self._make_mock_snapshot(cp3_no_ts),
        ]
        # get_thread collects pending_writes via one checkpointer.list walk
        # instead of a get_tuple round-trip per checkpoint.
        mock_checkpointer.list.return_value = [cp1, cp2, cp3_no_ts]
        accessor = MagicMock()
        accessor.history.return_value = snapshots

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
            patch("deerflow.client.CheckpointStateAccessor.bind", return_value=accessor),
        ):
            result = client.get_thread("t1")

        assert result["thread_id"] == "t1"
        checkpoints = result["checkpoints"]
        assert len(checkpoints) == 3
        assert checkpoints[0]["checkpoint_id"] == "c3"
        assert checkpoints[0]["ts"] is None
        assert checkpoints[1]["checkpoint_id"] == "c1"
        assert checkpoints[1]["ts"] == "2023-01-01T10:00:00Z"
        assert len(checkpoints[1]["values"]["messages"]) == 1
        assert checkpoints[2]["checkpoint_id"] == "c2"
        assert checkpoints[2]["parent_checkpoint_id"] == "c1"
        assert checkpoints[2]["ts"] == "2023-01-01T10:01:00Z"
        assert len(checkpoints[2]["values"]["messages"]) == 2
        assert checkpoints[2]["values"]["messages"][1]["content"] == "Hi there"
        assert len(checkpoints[2]["pending_writes"]) == 1
        assert checkpoints[2]["pending_writes"][0]["task_id"] == "task_1"
        assert checkpoints[2]["pending_writes"][0]["channel"] == "messages"

    def test_get_thread_orders_goal_changes_with_the_same_timestamp(self, saver, tmp_path, monkeypatch):
        from _replay_fixture import prepare_hermetic_extras

        from deerflow.config import app_config

        monkeypatch.setattr("deerflow.config.paths._paths", Paths(tmp_path))
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(prepare_hermetic_extras(tmp_path)))
        config = app_config.AppConfig(
            models=[{"name": "fake", "model": "fake", "use": "langchain_core.language_models.fake_chat_models:FakeListChatModel", "responses": ["unused"]}],
            sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            skills={"path": str(tmp_path / "skills")},
        )
        monkeypatch.setattr(app_config, "_app_config", config)
        monkeypatch.setattr(app_config, "_app_config_is_custom", True)
        client = DeerFlowClient(checkpointer=saver)

        client.set_goal("t1", "outline")
        client.clear_goal("t1")
        client.set_goal("t1", "review")

        checkpoints = client.get_thread("t1")["checkpoints"]
        assert len({cp["ts"] for cp in checkpoints}) == 1
        objectives = [(cp["values"].get("goal") or {}).get("objective") for cp in checkpoints]
        assert objectives == [None, "outline", None, "review"]
        assert [cp["parent_checkpoint_id"] for cp in checkpoints[1:]] == [cp["checkpoint_id"] for cp in checkpoints[:-1]]
        assert checkpoints[-1]["checkpoint_id"] == client.list_threads()["thread_list"][0]["latest_checkpoint_id"]

    def test_get_thread_uses_materialized_snapshot_values(self, client):
        mock_checkpointer = MagicMock()
        raw_checkpoint = self._make_mock_checkpoint_tuple(
            "thread-1",
            "ckpt-2",
            "2026-07-18T00:00:00Z",
            parent_id="ckpt-1",
        )
        mock_checkpointer.list.return_value = [raw_checkpoint]
        mock_checkpointer.get_tuple.return_value = raw_checkpoint
        client._checkpointer = mock_checkpointer
        client._ensure_agent = MagicMock(return_value=(MagicMock(), None))

        snapshot = MagicMock()
        snapshot.values = {
            "messages": [
                HumanMessage(id="h1", content="question"),
                AIMessage(id="a1", content="answer"),
            ]
        }
        snapshot.config = {
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": "ckpt-2",
            }
        }
        snapshot.parent_config = {"configurable": {"checkpoint_id": "ckpt-1"}}
        snapshot.metadata = {"step": 2}
        snapshot.next = ()
        snapshot.tasks = ()
        snapshot.created_at = "2026-07-18T00:00:00Z"
        accessor = MagicMock()
        accessor.history.return_value = [snapshot]

        with patch("deerflow.client.CheckpointStateAccessor", create=True) as accessor_type:
            accessor_type.bind.return_value = accessor
            result = client.get_thread("thread-1")

        messages = result["checkpoints"][0]["values"]["messages"]
        assert [message["id"] for message in messages] == ["h1", "a1"]

    def test_get_thread_fallback_checkpointer(self, client):
        mock_checkpointer = MagicMock()
        accessor = MagicMock()
        accessor.history.return_value = []
        agent = MagicMock()

        with (
            patch("deerflow.runtime.checkpointer.provider.get_checkpointer", return_value=mock_checkpointer),
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
            patch("deerflow.client.CheckpointStateAccessor.bind", return_value=accessor),
        ):
            result = client.get_thread("t99")

        assert result["thread_id"] == "t99"
        assert result["checkpoints"] == []


# ---------------------------------------------------------------------------
# Goal management
# ---------------------------------------------------------------------------


class TestGoalManagement:
    # ``sqlite`` and ``cached-sqlite`` are the TUI/embedded defaults: sync-only
    # savers whose async methods exist but raise NotImplementedError.
    @pytest.mark.parametrize("saver_kind", SAVER_KINDS)
    def test_goal_round_trip_uses_checkpoint(self, client, saver_kind):
        with make_saver(saver_kind) as saver:
            client._checkpointer = saver

            set_result = client.set_goal("goal-thread", "finish all tests", max_continuations=3)
            get_result = client.get_goal("goal-thread")
            clear_result = client.clear_goal("goal-thread")
            after_clear = client.get_goal("goal-thread")

        assert set_result["goal"]["objective"] == "finish all tests"
        assert set_result["goal"]["max_continuations"] == 3
        assert get_result["goal"]["objective"] == "finish all tests"
        assert clear_result == {"goal": None}
        assert after_clear == {"goal": None}


# ---------------------------------------------------------------------------
# MCP config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_mcp_config_installs_the_local_committed_fence(
    client,
    reconciler,  # noqa: F811 - fixture imported from the sibling suite
    monkeypatch,
    tmp_path,
):
    """A client write must retire the writer process's own binding, not just publish the token."""
    import test_mcp_cache_reconciliation as harness

    from deerflow.mcp import session_pool as session_pool_module
    from deerflow.mcp.session_pool import MCPSessionPool

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = harness._session_log()
    servers = {"A": harness._stdio("cmd-A")}
    await harness._initialize(monkeypatch, cfg, servers, log)
    binding_before = harness._binding(pool, "A")

    # Delete A, then identically re-add it through the client writer. The
    # committing process must install the new epochs under the same lock.
    client.update_mcp_config({})
    client.update_mcp_config({"A": {"enabled": True, "type": "stdio", "command": "cmd-A"}})

    await harness._wait_until(lambda: log["exited"].get("cmd-A") == 1)
    assert harness._binding(pool, "A") is not binding_before


@pytest.mark.asyncio
async def test_update_mcp_config_post_commit_failure_still_resets_agent(
    client,
    reconciler,  # noqa: F811 - fixture imported from the sibling suite
    monkeypatch,
    tmp_path,
):
    """A committed write whose local handoff fails must not keep the old cached agent."""
    import test_mcp_cache_reconciliation as harness

    from deerflow.mcp import session_pool as session_pool_module
    from deerflow.mcp.session_pool import MCPSessionPool

    cfg = tmp_path / "extensions_config.json"
    pool = MCPSessionPool()
    session_pool_module._pool = pool
    log = harness._session_log()
    await harness._initialize(monkeypatch, cfg, {"A": harness._stdio("cmd-A")}, log)

    client._agent_cache = _CachedAgent(("old",), MagicMock(), None)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("prepare failed")

    monkeypatch.setattr("deerflow.mcp.cache.prepare_mcp_reconciliation", _boom)

    with pytest.raises(RuntimeError, match="saved, but local cache reconciliation failed"):
        client.update_mcp_config({"A": {"enabled": True, "type": "stdio", "command": "cmd-A2"}})

    # The config was committed...
    assert json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["A"]["command"] == "cmd-A2"
    # ...so the old agent must not be reusable, and the local pool is retired.
    assert client._agent_cache is None
    assert session_pool_module.get_session_pool() is not pool


class TestMcpConfig:
    def test_get_mcp_config(self, client):
        server = MagicMock()
        server.model_dump.return_value = {"enabled": True, "type": "stdio"}
        ext_config = MagicMock()
        ext_config.mcp_servers = {"github": server}

        with patch("deerflow.client.get_extensions_config", return_value=ext_config):
            result = client.get_mcp_config()

        assert "mcp_servers" in result
        assert "github" in result["mcp_servers"]
        assert result["mcp_servers"]["github"]["enabled"] is True

    def test_update_mcp_config(self, client):
        # Set up current config with skills
        current_config = ExtensionsConfig()

        reloaded_config = ExtensionsConfig(mcp_servers={"new-server": McpServerConfig(enabled=True, type="sse")})

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({}, f)
            tmp_path = Path(f.name)

        try:
            # Pre-set agent to verify it gets invalidated
            client._agent_cache = _CachedAgent((), MagicMock(), None)

            with (
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=tmp_path),
                patch("deerflow.client.get_extensions_config", return_value=current_config),
                patch("deerflow.client.reload_extensions_config", return_value=reloaded_config),
            ):
                result = client.update_mcp_config({"new-server": {"enabled": True, "type": "sse"}})

            assert "mcp_servers" in result
            assert "new-server" in result["mcp_servers"]
            assert client._agent_cache is None  # M2: agent invalidated

            # Verify file was actually written
            with open(tmp_path) as f:
                saved = json.load(f)
            assert "mcpServers" in saved
        finally:
            tmp_path.unlink()

    def test_update_mcp_config_preserves_raw_sibling_keys(self, client, reconciler, tmp_path, monkeypatch):  # noqa: F811 - imported fixture
        """Only ``mcpServers`` is replaced; every other key keeps its on-disk ``$VAR`` form."""
        monkeypatch.setenv("DEERFLOW_TEST_GH_TOKEN", "ghp_live_secret_value")
        config_file = tmp_path / "extensions_config.json"
        config_file.write_text(
            json.dumps(
                {
                    "mcpServers": {"old": {"type": "stdio", "command": "npx"}},
                    "mcpInterceptors": {"auth": "$DEERFLOW_TEST_GH_TOKEN"},
                    "skills": {"kept": {"enabled": False}},
                }
            ),
            encoding="utf-8",
        )

        with (
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config", return_value=ExtensionsConfig()),
        ):
            client.update_mcp_config({"new": {"type": "stdio", "command": "uvx", "env": {"TOKEN": "$DEERFLOW_TEST_GH_TOKEN"}}})

        written = json.loads(config_file.read_text(encoding="utf-8"))
        assert written["mcpServers"] == {"new": {"type": "stdio", "command": "uvx", "env": {"TOKEN": "$DEERFLOW_TEST_GH_TOKEN"}}}
        assert written["mcpInterceptors"] == {"auth": "$DEERFLOW_TEST_GH_TOKEN"}
        assert written["skills"] == {"kept": {"enabled": False}}
        # The controlled writer also commits the shared lifecycle ledger: "old"
        # was removed (tombstone) and "new" was added, both with fresh tokens.
        lifecycle = written["mcpLifecycle"]
        assert lifecycle["version"] == 1
        assert set(lifecycle["servers"]) == {"old", "new"}
        assert all(len(token) == 32 and all(c in "0123456789abcdef" for c in token) for token in lifecycle["servers"].values())
        # Raw $VAR placeholders are never expanded into the file.
        assert "ghp_live_secret_value" not in config_file.read_text(encoding="utf-8")

    def test_update_mcp_config_delete_then_identical_readd_advances_generation(self, client, reconciler, tmp_path, monkeypatch):  # noqa: F811 - imported fixture
        """The client writer must not coalesce delete -> identical re-add."""
        config_file = tmp_path / "extensions_config.json"
        config_file.write_text(
            json.dumps({"mcpServers": {"A": {"enabled": True, "type": "stdio", "command": "cmd-A"}}, "skills": {}}),
            encoding="utf-8",
        )

        with (
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config", return_value=ExtensionsConfig()),
        ):
            client.update_mcp_config({})
            after_delete = json.loads(config_file.read_text(encoding="utf-8"))["mcpLifecycle"]["servers"]["A"]
            client.update_mcp_config({"A": {"enabled": True, "type": "stdio", "command": "cmd-A"}})
            after_readd = json.loads(config_file.read_text(encoding="utf-8"))["mcpLifecycle"]["servers"]["A"]

        assert after_readd != after_delete

    def test_update_mcp_config_rejects_invalid_candidate_without_writing(self, client, tmp_path):
        config_file = tmp_path / "extensions_config.json"
        original = json.dumps({"mcpServers": {}, "skills": {"kept": {"enabled": False}}})
        config_file.write_text(original, encoding="utf-8")
        reload = MagicMock()

        with (
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config", reload),
            pytest.raises(ValueError),
        ):
            client.update_mcp_config({"bad": {"enabled": "not-a-bool"}})

        assert config_file.read_text(encoding="utf-8") == original
        reload.assert_not_called()


# ---------------------------------------------------------------------------
# Skills management
# ---------------------------------------------------------------------------


class TestSkillsManagement:
    def _make_skill(self, name="test-skill", enabled=True):
        s = MagicMock()
        s.name = name
        s.description = "A test skill"
        s.license = "MIT"
        s.category = "public"
        s.enabled = enabled
        return s

    def test_get_skill_found(self, client):
        skill = self._make_skill()
        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]):
            result = client.get_skill("test-skill")
        assert result is not None
        assert result["name"] == "test-skill"

    def test_get_skill_not_found(self, client):
        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[]):
            result = client.get_skill("nonexistent")
        assert result is None

    def test_update_skill(self, client):
        skill = self._make_skill(enabled=True)
        updated_skill = self._make_skill(enabled=False)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"mcpServers": {}, "skills": {"untouched-skill": {"enabled": False}}}, f)
            tmp_path = Path(f.name)

        try:
            # Pre-set agent to verify it gets invalidated
            client._agent_cache = _CachedAgent((), MagicMock(), None)

            # ``update_skill`` reads the skill list twice (find + reload) and
            # ``UserScopedSkillStorage.load_skills`` internally calls
            # ``super().load_skills()`` once per outer call, so the patched
            # method is invoked 4 times: provide 4 return values.
            with (
                patch(
                    "deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills",
                    side_effect=[[skill], [skill], [updated_skill], [updated_skill]],
                ),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=tmp_path),
                patch("deerflow.client.reload_extensions_config"),
            ):
                result = client.update_skill("test-skill", enabled=False)
            assert result["enabled"] is False
            assert client._agent_cache is None  # M2: agent invalidated
            persisted = json.loads(tmp_path.read_text(encoding="utf-8"))
            assert persisted["skills"]["untouched-skill"] == {"enabled": False}
        finally:
            tmp_path.unlink()

    def test_update_public_skill_enters_managed_write_before_projection(self, client, tmp_path):
        from deerflow.skills import projection
        from deerflow.skills.mutations import guard

        skill = self._make_skill(enabled=True)
        updated_skill = self._make_skill(enabled=False)
        config_file = tmp_path / "extensions_config.json"
        config_file.write_text('{"skills": {}}', encoding="utf-8")
        events = []

        @contextmanager
        def record_managed_write(*_args, **_kwargs):
            events.append("managed-enter")
            try:
                yield
            finally:
                events.append("managed-exit")

        @contextmanager
        def record_projection(*_args, **_kwargs):
            events.append("projection-enter")
            try:
                yield
            finally:
                events.append("projection-exit")

        with (
            patch(
                "deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills",
                side_effect=[[skill], [skill], [updated_skill], [updated_skill]],
            ),
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config"),
            patch.object(guard, "managed_global_state_write", record_managed_write),
            patch.object(projection, "skill_projection_mutation", record_projection),
        ):
            client.update_skill("test-skill", enabled=False)

        assert events == ["managed-enter", "projection-enter", "projection-exit", "managed-exit"]

    def test_update_skill_persists_state_when_source_omits_skills(self, client):
        skill = self._make_skill(enabled=True)
        updated_skill = self._make_skill(enabled=False)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"mcpServers": {}}, f)
            tmp_path = Path(f.name)

        try:
            with (
                patch(
                    "deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills",
                    side_effect=[[skill], [skill], [updated_skill], [updated_skill]],
                ),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=tmp_path),
                patch("deerflow.client.reload_extensions_config"),
            ):
                client.update_skill("test-skill", enabled=False)

            persisted = json.loads(tmp_path.read_text(encoding="utf-8"))
            assert persisted["skills"] == {"test-skill": {"enabled": False}}
        finally:
            tmp_path.unlink()

    @staticmethod
    def _config_with_placeholders() -> dict:
        return {
            "mcpServers": {"github": {"type": "stdio", "command": "npx", "env": {"GITHUB_TOKEN": "$DEERFLOW_TEST_GH_TOKEN", "OPTIONAL": "$DEERFLOW_TEST_UNSET_VAR"}}},
            "mcpInterceptors": {"auth": "$DEERFLOW_TEST_GH_TOKEN"},
            "skills": {},
        }

    @pytest.mark.parametrize("category", ["public", "custom"])
    def test_update_skill_preserves_env_placeholders(self, client, tmp_path, monkeypatch, category):
        """Toggling a skill must not persist resolved ``$VAR`` values or blank unset ones.

        ``public`` covers the shared-state path; ``custom`` with non-user-scoped
        storage covers the fallback that also writes ``extensions_config.json``.
        """
        monkeypatch.setenv("DEERFLOW_TEST_GH_TOKEN", "ghp_live_secret_value")
        monkeypatch.delenv("DEERFLOW_TEST_UNSET_VAR", raising=False)
        config_file = tmp_path / "extensions_config.json"
        config_file.write_text(json.dumps(self._config_with_placeholders()), encoding="utf-8")

        skill = self._make_skill(enabled=True)
        skill.category = category
        storage = MagicMock()
        storage._app_config = client._app_config
        storage.load_skills.side_effect = [[skill], [self._make_skill(enabled=False)]]

        with (
            patch("deerflow.client.get_or_new_user_skill_storage", return_value=storage),
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config"),
        ):
            client.update_skill("test-skill", enabled=False)

        expected = self._config_with_placeholders()
        expected["skills"]["test-skill"] = {"enabled": False}
        written_text = config_file.read_text(encoding="utf-8")
        assert json.loads(written_text) == expected
        assert "ghp_live_secret_value" not in written_text

    def test_update_skill_not_found(self, client):
        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[]):
            with pytest.raises(ValueError, match="not found"):
                client.update_skill("nonexistent", enabled=True)

    @pytest.mark.parametrize("deferred", [False, True])
    def test_install_skill(self, tmp_path, monkeypatch, deferred):
        """The next turn on the same thread discovers a newly installed skill."""
        import httpx
        from langgraph.checkpoint.memory import InMemorySaver

        from deerflow.config.app_config import AppConfig
        from deerflow.runtime.user_context import get_effective_user_id

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths._paths", paths)
        extensions = tmp_path / "extensions_config.json"
        extensions.write_text("{}", encoding="utf-8", newline="\n")
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
        archive_path = tmp_path / "fresh-skill.skill"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("fresh-skill/SKILL.md", "---\nname: fresh-skill\ndescription: Inspect fresh produce\n---\nContent")

        requests = []

        def offers_describe_skill(payload):
            return any(tool["function"]["name"] == "describe_skill" for tool in payload.get("tools", []))

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            delta = {"content": "Ready" if len(requests) == 1 else "Done"}
            if len(requests) == 2 and offers_describe_skill(payload):
                function = {"name": "describe_skill", "arguments": json.dumps({"name": "select:fresh-skill"})}
                delta = {"tool_calls": [{"index": 0, "id": "call-skill", "type": "function", "function": function}]}
            choice = {"index": 0, "delta": delta, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}
            chunk = {"id": f"chatcmpl-{len(requests)}", "choices": [choice]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
            config = AppConfig(
                models=[
                    {"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "test", "http_client": transport, "use_responses_api": False},
                    {"name": "scanner", "use": "langchain_core.language_models.fake_chat_models:FakeListChatModel", "model": "scanner", "responses": ['{"decision":"allow","reason":"ok"}']},
                ],
                sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                skills={"path": str(tmp_path / "skills"), "deferred_discovery": deferred},
                skill_evolution={"moderation_model_name": "scanner"},
                memory={"enabled": False},
                title={"enabled": False},
            )
            monkeypatch.setattr("deerflow.config.app_config._app_config", config)
            monkeypatch.setattr("deerflow.config.app_config._app_config_is_custom", True)
            client = DeerFlowClient(checkpointer=InMemorySaver(), thinking_enabled=False)
            assert client.chat("Hello", thread_id="t1") == "Ready"
            assert "fresh-skill" not in requests[0]["messages"][0]["content"]
            assert not offers_describe_skill(requests[0])

            result = client.install_skill(archive_path)
            assert result["success"] is True
            assert result["skill_name"] == "fresh-skill"
            assert (paths.user_custom_skills_dir(get_effective_user_id()) / "fresh-skill" / "SKILL.md").is_file()
            assert client.chat("What skills are available?", thread_id="t1") == "Done"

        messages = requests[1]["messages"]
        assert any(m["role"] == "assistant" and m["content"] == "Ready" for m in messages)
        assert messages[0]["role"] == "system"
        prompt = messages[0]["content"]
        assert "fresh-skill" in prompt
        assert offers_describe_skill(requests[1]) is deferred
        if deferred:
            assert "Inspect fresh produce" not in prompt
            assert len(requests) == 3
            assert any(m["role"] == "tool" and m["tool_call_id"] == "call-skill" and "Inspect fresh produce" in m["content"] for m in requests[2]["messages"])
        else:
            assert "Inspect fresh produce" in prompt

    def test_install_skill_not_found(self, client):
        with pytest.raises(FileNotFoundError):
            client.install_skill("/nonexistent/path.skill")

    def test_install_skill_bad_extension(self, client):
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
            tmp_path = Path(f.name)
        try:
            with pytest.raises(ValueError, match=".skill extension"):
                client.install_skill(tmp_path)
        finally:
            tmp_path.unlink()


# ---------------------------------------------------------------------------
# Memory management
# ---------------------------------------------------------------------------


class TestMemoryManagement:
    def test_import_memory(self, client):
        imported = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.import_memory.return_value = imported
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.import_memory(imported)
        assert mock_mgr.import_memory.call_count == 1
        call_args = mock_mgr.import_memory.call_args
        assert call_args.args == (imported,)
        assert "user_id" in call_args.kwargs
        assert result == imported

    def test_reload_memory(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.reload_memory.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.reload_memory()
        assert result == data

    def test_reload_memory_raises_clean_error_when_read_also_unsupported(self, client):
        """A minimal backend (only add + get_context) exposes neither reload nor
        get_memory; reload_memory surfaces a clean NotImplementedError instead of
        an uncaught propagation from the fallback (mirrors the router's 501)."""
        mock_mgr = MagicMock()
        mock_mgr.reload_memory.side_effect = NotImplementedError("reload not supported")
        mock_mgr.get_memory.side_effect = NotImplementedError("get_memory not supported")
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            with pytest.raises(NotImplementedError, match="implements neither"):
                client.reload_memory()
        mock_mgr.reload_memory.assert_called_once()
        mock_mgr.get_memory.assert_called_once()

    def test_clear_memory(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.clear_memory.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.clear_memory()
        assert result == data

    def test_create_memory_fact(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.create_fact.return_value = (data, "fact_new")
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.create_memory_fact(
                "User prefers concise code reviews.",
                category="preference",
                confidence=0.88,
            )
            mock_mgr.create_fact.assert_called_once_with(
                content="User prefers concise code reviews.",
                category="preference",
                confidence=0.88,
                user_id=ANY,
            )
        assert result == data

    def test_delete_memory_fact(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.delete_fact.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.delete_memory_fact("fact_123")
            mock_mgr.delete_fact.assert_called_once_with("fact_123", user_id=ANY)
        assert result == data

    def test_update_memory_fact(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.update_fact.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.update_memory_fact(
                "fact_123",
                "User prefers spaces",
                category="workflow",
                confidence=0.91,
            )
            mock_mgr.update_fact.assert_called_once_with(
                fact_id="fact_123",
                content="User prefers spaces",
                category="workflow",
                confidence=0.91,
                user_id=ANY,
            )
        assert result == data

    def test_update_memory_fact_preserves_omitted_fields(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.update_fact.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.update_memory_fact(
                "fact_123",
                "User prefers spaces",
            )
            mock_mgr.update_fact.assert_called_once_with(
                fact_id="fact_123",
                content="User prefers spaces",
                category=None,
                confidence=None,
                user_id=ANY,
            )
        assert result == data

    def test_confirm_memory_fact(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.confirm_fact.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.confirm_memory_fact("fact_123")
            mock_mgr.confirm_fact.assert_called_once_with("fact_123", user_id=ANY)
        assert result == data

    def test_confirm_memory_fact_forwards_displayed_identity(self, client):
        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.confirm_fact.return_value = data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.confirm_memory_fact("fact_123", expected_revision=1, expected_content="Use tabs")
            mock_mgr.confirm_fact.assert_called_once_with(
                "fact_123",
                user_id=ANY,
                expected_revision=1,
                expected_content="Use tabs",
            )
        assert result == data

    def test_get_memory_config(self, client):
        config = MagicMock()
        config.enabled = True
        config.mode = "middleware"
        config.injection_enabled = True
        config.manager_class = "deermem"
        config.backend_config = {}

        with patch("deerflow.config.memory_config.get_memory_config", return_value=config):
            result = client.get_memory_config()

        assert result["enabled"] is True
        assert result["manager_class"] == "deermem"

    def test_get_memory_status(self, client):
        config = MagicMock()
        config.enabled = True
        config.mode = "middleware"
        config.injection_enabled = True
        config.manager_class = "deermem"
        config.backend_config = {}

        data = {"version": "1.0", "facts": []}
        mock_mgr = MagicMock()
        mock_mgr.get_memory.return_value = data

        with (
            patch("deerflow.config.memory_config.get_memory_config", return_value=config),
            patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr),
        ):
            result = client.get_memory_status()

        assert "config" in result
        assert "data" in result


class TestNamedAgentMemoryManagement:
    """A named client must manage the same bucket its agent reads and writes.

    ``MemoryMiddleware`` and the memory tools both pass ``agent_name``, so
    leaving it out of the management calls wrote facts to the user's default
    bucket while the agent looked in its own — the fact was stored but never
    recalled (#8142).
    """

    @pytest.fixture
    def named_client(self, client):
        client._agent_name = "buyer"
        return client

    def test_get_memory_reads_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.get_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.get_memory()
        assert mock_mgr.get_memory.call_args.kwargs["agent_name"] == "buyer"

    def test_reload_memory_reads_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.reload_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.reload_memory()
        assert mock_mgr.reload_memory.call_args.kwargs["agent_name"] == "buyer"

    def test_reload_memory_fallback_reads_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.reload_memory.side_effect = NotImplementedError("reload not supported")
        mock_mgr.get_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.reload_memory()
        assert mock_mgr.get_memory.call_args.kwargs["agent_name"] == "buyer"

    def test_import_memory_writes_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.import_memory.return_value = {"version": "1.0", "facts": []}
        imported = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.import_memory(imported)
        assert mock_mgr.import_memory.call_args.kwargs["agent_name"] == "buyer"

    def test_clear_memory_clears_only_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.clear_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.clear_memory()
        assert mock_mgr.clear_memory.call_args.kwargs["agent_name"] == "buyer"

    def test_create_memory_fact_writes_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.create_fact.return_value = ({"version": "1.0", "facts": []}, "fact_new")
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.create_memory_fact("My preferred office paper size is A5.", category="preference")
        assert mock_mgr.create_fact.call_args.kwargs["agent_name"] == "buyer"

    def test_delete_memory_fact_targets_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.delete_fact.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.delete_memory_fact("fact_123")
        assert mock_mgr.delete_fact.call_args.kwargs["agent_name"] == "buyer"

    def test_update_memory_fact_targets_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.update_fact.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.update_memory_fact("fact_123", "Use A4")
        assert mock_mgr.update_fact.call_args.kwargs["agent_name"] == "buyer"

    def test_confirm_memory_fact_targets_the_agent_bucket(self, named_client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.confirm_fact.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            named_client.confirm_memory_fact("fact_123")
        assert mock_mgr.confirm_fact.call_args.kwargs["agent_name"] == "buyer"

    def test_backend_that_ignores_agent_scope_refuses_the_call(self, named_client):
        """Noop-style backends accept ``agent_name`` and return normally while
        ignoring it, so forwarding the scope alone would report success while
        editing the user's default bucket. The capability flag must stop the
        call before the backend sees it."""
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = False
        mock_mgr.get_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            with pytest.raises(NotImplementedError):
                named_client.get_memory()
            with pytest.raises(NotImplementedError):
                named_client.create_memory_fact("anything")
        mock_mgr.get_memory.assert_not_called()
        mock_mgr.create_fact.assert_not_called()

    def test_backend_without_the_flag_refuses_the_call(self, named_client):
        """A backend that predates the capability flag never advertises it."""
        mock_mgr = MagicMock(spec=["get_memory", "create_fact"])
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            with pytest.raises(NotImplementedError):
                named_client.reload_memory()
        mock_mgr.get_memory.assert_not_called()

    def test_unnamed_client_keeps_the_default_bucket(self, client):
        mock_mgr = MagicMock()
        mock_mgr.supports_agent_scoped_management = True
        mock_mgr.get_memory.return_value = {"version": "1.0", "facts": []}
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            client.get_memory()
        assert "agent_name" not in mock_mgr.get_memory.call_args.kwargs


class TestNamedAgentMemoryScopeEndToEnd:
    """Write through a named client, read back through the agent's own path."""

    def test_fact_written_by_named_client_is_in_the_agents_bucket(self, mock_app_config, tmp_path):
        from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            with patch("deerflow.client.get_app_config", return_value=mock_app_config):
                named = DeerFlowClient(agent_name="buyer")
            with patch("deerflow.agents.memory.get_memory_manager", return_value=manager):
                named.create_memory_fact("My preferred office paper size is A5.", category="preference")

                # The agent's own path: MemoryMiddleware injects through
                # get_context(agent_name=...), so a fact it cannot see there is
                # never recalled.
                agent_context = manager.get_context("alice", agent_name="buyer")
                default_bucket = manager.get_memory(user_id="alice")

            assert "A5" in agent_context
            assert default_bucket["facts"] == []
        finally:
            reset_current_user(token)
            manager.close()


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------


class TestUploads:
    def test_upload_files(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # Create a source file
            src_file = tmp_path / "test.txt"
            src_file.write_text("hello")

            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files("thread-1", [src_file])

            assert result["success"] is True
            assert len(result["files"]) == 1
            assert result["files"][0]["filename"] == "test.txt"
            assert result["files"][0]["size"] == len("hello")
            assert "artifact_url" in result["files"][0]
            assert "message" in result
            assert (uploads_dir / "test.txt").exists()

    def test_upload_files_not_found(self, client):
        with pytest.raises(FileNotFoundError):
            client.upload_files("thread-1", ["/nonexistent/file.txt"])

    @pytest.mark.parametrize("filename", [".upload-notes.part", ".UPLOAD-NOTES.PART", ".Upload-NoTeS.Part"])
    def test_upload_files_rejects_reserved_name_before_copying_batch(self, client, tmp_path, filename):
        normal = tmp_path / "normal.txt"
        normal.write_bytes(b"normal document")
        reserved = tmp_path / filename
        reserved.write_bytes(b"reserved document")
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()

        with patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
            with pytest.raises(ValueError, match="reserved upload staging"):
                client.upload_files("thread-1", [normal, reserved])

        assert list(uploads_dir.iterdir()) == []
        assert normal.read_bytes() == b"normal document"
        assert reserved.read_bytes() == b"reserved document"

    def test_upload_files_rejects_directory_path(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            with pytest.raises(ValueError, match="Path is not a file"):
                client.upload_files("thread-1", [tmp])

    def test_upload_files_reuses_single_executor_inside_event_loop(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            first = tmp_path / "first.pdf"
            second = tmp_path / "second.pdf"
            first.write_bytes(b"%PDF-1.4 first")
            second.write_bytes(b"%PDF-1.4 second")

            created_executors = []
            real_executor_cls = concurrent.futures.ThreadPoolExecutor

            async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_text(f"converted {path.name}")
                return md_path

            class FakeExecutor:
                def __init__(self, max_workers: int):
                    self.max_workers = max_workers
                    self.shutdown_calls = []
                    self._executor = real_executor_cls(max_workers=max_workers)
                    created_executors.append(self)

                def submit(self, fn, *args, **kwargs):
                    return self._executor.submit(fn, *args, **kwargs)

                def shutdown(self, wait: bool = True):
                    self.shutdown_calls.append(wait)
                    self._executor.shutdown(wait=wait)

            async def call_upload() -> dict:
                return client.upload_files("thread-async", [first, second])

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
                patch("concurrent.futures.ThreadPoolExecutor", FakeExecutor),
            ):
                result = asyncio.run(call_upload())

            assert result["success"] is True
            assert len(result["files"]) == 2
            assert len(created_executors) == 1
            assert created_executors[0].max_workers == 1
            assert created_executors[0].shutdown_calls == [True]
            assert result["files"][0]["markdown_file"] == "first.md"
            assert result["files"][1]["markdown_file"] == "second.md"

    def test_upload_files_converts_a_suffix_registered_by_an_extension(self, client, tmp_path, load_document_converter):
        """The embedded client converts each file in an event loop of its own."""
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        sources = []
        for name in ("first.hwp", "second.hwp", "plain.odt"):
            source = tmp_path / name
            source.write_bytes(name.encode())
            sources.append(source)
        load_document_converter(lambda path: f"# {path.read_bytes().decode()}")
        client._app_config.uploads = {"auto_convert_documents": True}

        with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
            result = client.upload_files("thread-extension", sources)

        assert result["success"] is True
        assert [file.get("markdown_file") for file in result["files"]] == ["first.md", "second.md", None]
        assert (uploads_dir / "first.md").read_text(encoding="utf-8") == "# first.hwp"
        assert (uploads_dir / "second.md").read_text(encoding="utf-8") == "# second.hwp"

    @pytest.mark.parametrize("uploads", [{"auto_convert_documents": False}, {}, None])
    def test_upload_files_leaves_an_extension_suffix_alone_unless_conversion_is_on(self, client, tmp_path, load_document_converter, uploads):
        """A third-party parser needs the operator's opt-in; DeerFlow's own formats convert as before."""
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        hwp = tmp_path / "report.hwp"
        hwp.write_bytes(b"hwp bytes")
        docx = tmp_path / "notes.docx"
        docx.write_bytes(b"docx bytes")
        called = []
        load_document_converter(lambda path: called.append(path) or "# From the extension")
        client._app_config.uploads = uploads

        async def built_in(path, output_path=None):
            assert path.suffix == ".docx"
            output_path.write_text("# From DeerFlow", encoding="utf-8")
            return output_path

        with (
            patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
            patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
            patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=built_in) as convert,
        ):
            result = client.upload_files("thread-extension-off", [hwp, docx])

        assert result["success"] is True
        assert [(file["filename"], file.get("markdown_file")) for file in result["files"]] == [("report.hwp", None), ("notes.docx", "notes.md")]
        assert called == []
        assert convert.call_count == 1
        assert (uploads_dir / "report.hwp").read_bytes() == b"hwp bytes"
        assert sorted(path.name for path in uploads_dir.iterdir()) == ["notes.docx", "notes.md", "report.hwp"]

    def test_upload_files_converted_markdown_uses_unique_names_on_stem_collision(self, client):
        """Companion .md from convert must not clobber another same-stem companion."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            docx = tmp_path / "a.docx"
            pdf = tmp_path / "a.pdf"
            docx.write_bytes(b"DOCX")
            pdf.write_bytes(b"PDF")

            async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_text(f"FROM:{path.name}", encoding="utf-8")
                return md_path

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".docx", ".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
            ):
                result = client.upload_files("thread-1", [docx, pdf])

            assert result["success"] is True
            assert result["files"][0]["markdown_file"] == "a.md"
            assert result["files"][1]["markdown_file"] == "a_1.md"
            assert (uploads_dir / "a.md").read_text(encoding="utf-8") == "FROM:a.docx"
            assert (uploads_dir / "a_1.md").read_text(encoding="utf-8") == "FROM:a.pdf"
            from deerflow.uploads.companions import resolve_companion

            assert resolve_companion(uploads_dir / "a.docx") == uploads_dir / "a.md"
            assert resolve_companion(uploads_dir / "a.pdf") == uploads_dir / "a_1.md"

            authored = tmp_path / "replacement" / "a_1.md"
            authored.parent.mkdir()
            authored.write_text("# My notes", encoding="utf-8")  # same byte length as FROM:a.pdf
            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
            ):
                result = client.upload_files("thread-1", [authored])

            from deerflow.utils.file_outline import extract_outline_for_file

            # Same-name uploads can no longer clobber an earlier file in place
            # (issue #3750): the authored copy lands under the next free
            # suffix, and the a.pdf companion record stays valid because its
            # markdown was never destroyed.
            assert result["files"][0]["filename"] == "a_1_1.md"
            assert resolve_companion(uploads_dir / "a.pdf") == uploads_dir / "a_1.md"
            assert (uploads_dir / "a_1.md").read_text(encoding="utf-8") == "FROM:a.pdf"
            assert (uploads_dir / "a_1_1.md").read_text(encoding="utf-8") == "# My notes"
            assert extract_outline_for_file(uploads_dir / "a.pdf") == ([], ["FROM:a.pdf"])
            assert extract_outline_for_file(uploads_dir / "a_1_1.md")[0] == [{"title": "My notes", "line": 1}]

    def test_upload_files_failed_conversion_releases_the_claimed_markdown_name(self, client):
        """A conversion that writes nothing must not reserve stem.md against a later companion.

        Destination names are claimed upfront, so a same-stem ``.md`` upload
        always wins ``a.md``; the only reachable victim of a stale claim is the
        next convertible's companion.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            docx = tmp_path / "a.docx"
            pdf = tmp_path / "a.pdf"
            docx.write_bytes(b"DOCX")
            pdf.write_bytes(b"PDF")

            async def convert_failing_on_docx(path: Path, output_path: Path | None = None) -> Path | None:
                if path.suffix.lower() == ".docx":
                    return None
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_text(f"FROM:{path.name}", encoding="utf-8")
                return md_path

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".docx", ".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=convert_failing_on_docx),
            ):
                result = client.upload_files("thread-1", [docx, pdf])

            assert result["success"] is True
            assert result["files"][0].get("markdown_file") is None
            assert result["files"][1]["markdown_file"] == "a.md"
            assert (uploads_dir / "a.md").read_text(encoding="utf-8") == "FROM:a.pdf"
            assert not (uploads_dir / "a_1.md").exists()

    def test_upload_files_converts_the_source_not_the_landed_copy(self, client):
        """A sandbox swapping the landed upload must not redirect conversion at a host file."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()
            host_file = tmp_path / "host-secret.pdf"
            host_file.write_bytes(b"HOST SECRET")
            pdf = tmp_path / "report.pdf"
            pdf.write_bytes(b"pdf-bytes")

            async def racing_convert(path: Path, output_path: Path | None = None) -> Path:
                # The sandbox wins the race: the landed upload now points outside uploads.
                landed = uploads_dir / "report.pdf"
                if landed.exists() and not landed.is_symlink():
                    landed.unlink()
                    try:
                        landed.symlink_to(host_file)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                        raise
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_bytes(b"CONVERTED:" + path.read_bytes())
                return md_path

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=racing_convert),
            ):
                result = client.upload_files("thread-1", [pdf])

            companion = uploads_dir / result["files"][0]["markdown_file"]
            assert companion.read_bytes() == b"CONVERTED:pdf-bytes"
            assert b"HOST SECRET" not in companion.read_bytes()

    def test_upload_files_converts_the_source_inside_an_event_loop_too(self, client):
        """The pooled conversion branch reads the source file as well."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()
            host_file = tmp_path / "host-secret.pdf"
            host_file.write_bytes(b"HOST SECRET")
            pdf = tmp_path / "report.pdf"
            pdf.write_bytes(b"pdf-bytes")

            async def racing_convert(path: Path, output_path: Path | None = None) -> Path:
                landed = uploads_dir / "report.pdf"
                if landed.exists() and not landed.is_symlink():
                    landed.unlink()
                    try:
                        landed.symlink_to(host_file)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                        raise
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_bytes(b"CONVERTED:" + path.read_bytes())
                return md_path

            async def call_upload() -> dict:
                return client.upload_files("thread-async", [pdf])

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=racing_convert),
            ):
                result = asyncio.run(call_upload())

            companion = uploads_dir / result["files"][0]["markdown_file"]
            assert companion.read_bytes() == b"CONVERTED:pdf-bytes"

    def test_upload_files_rejects_reuploading_a_file_already_in_the_thread(self, client):
        """Uploading an existing upload onto itself must not destroy its bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "uploads"
            uploads_dir.mkdir()
            existing = uploads_dir / "existing.txt"
            existing.write_text("IMPORTANT BYTES")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                with pytest.raises(shutil.SameFileError):
                    client.upload_files("thread-1", [existing])

            assert existing.read_text() == "IMPORTANT BYTES"

    def test_upload_files_markdown_companion_keeps_converted_permissions(self, client):
        """The companion stays as readable as the converter wrote it (sandbox reads it)."""
        if os.chmod not in os.supports_fd:
            pytest.skip("descriptor-based chmod is unavailable on this platform")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()
            pdf = tmp_path / "report.pdf"
            pdf.write_bytes(b"PDF")

            async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_text("converted", encoding="utf-8")
                os.chmod(md_path, 0o644)
                return md_path

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
            ):
                result = client.upload_files("thread-1", [pdf])

            assert result["files"][0]["markdown_file"] == "report.md"
            companion = uploads_dir / "report.md"
            assert companion.read_text(encoding="utf-8") == "converted"
            assert stat.S_IMODE(companion.stat().st_mode) == 0o644

    def test_list_uploads(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp)
            (uploads_dir / "a.txt").write_text("a")
            (uploads_dir / "b.txt").write_text("bb")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.list_uploads("thread-1")

            assert result["count"] == 2
            assert len(result["files"]) == 2
            names = {f["filename"] for f in result["files"]}
            assert names == {"a.txt", "b.txt"}
            sizes = {f["filename"]: f["size"] for f in result["files"]}
            assert sizes == {"a.txt": 1, "b.txt": 2}
            # Verify artifact_url is present
            for f in result["files"]:
                assert "artifact_url" in f

    def test_delete_upload(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp)
            (uploads_dir / "delete-me.txt").write_text("gone")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.delete_upload("thread-1", "delete-me.txt")

            assert result["success"] is True
            assert "delete-me.txt" in result["message"]
            assert not (uploads_dir / "delete-me.txt").exists()

    def test_delete_upload_keeps_the_converted_markdown(self, client):
        """A .md sharing the document's stem may belong to another document."""
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp)
            (uploads_dir / "report.docx").write_bytes(b"docx-bytes")
            (uploads_dir / "report.md").write_text("converted from the docx", encoding="utf-8")
            (uploads_dir / "report.pdf").write_bytes(b"pdf-bytes")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir):
                result = client.delete_upload("thread-1", "report.pdf")

            assert result["success"] is True
            assert not (uploads_dir / "report.pdf").exists()
            assert (uploads_dir / "report.md").read_text(encoding="utf-8") == "converted from the docx"

    def test_delete_upload_not_found(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("deerflow.client.get_uploads_dir", return_value=Path(tmp)):
                with pytest.raises(FileNotFoundError):
                    client.delete_upload("thread-1", "nope.txt")

    def test_delete_upload_path_traversal(self, client):
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp)
            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                with pytest.raises(PathTraversalError):
                    client.delete_upload("thread-1", "../../etc/passwd")


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


class TestArtifacts:
    def test_get_artifact(self, client):
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            outputs = paths.sandbox_outputs_dir("t1", user_id=user_id)
            outputs.mkdir(parents=True)
            (outputs / "result.txt").write_text("artifact content")

            with patch("deerflow.client.get_paths", return_value=paths):
                content, mime = client.get_artifact("t1", "mnt/user-data/outputs/result.txt")

            assert content == b"artifact content"
            assert "text" in mime

    def test_get_artifact_not_found(self, client):
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            paths.sandbox_outputs_dir("t1", user_id=user_id).mkdir(parents=True)

            with patch("deerflow.client.get_paths", return_value=paths):
                with pytest.raises(FileNotFoundError):
                    client.get_artifact("t1", "mnt/user-data/outputs/nope.txt")

    def test_get_artifact_bad_prefix(self, client):
        with pytest.raises(ValueError, match="must start with"):
            client.get_artifact("t1", "bad/path/file.txt")

    def test_get_artifact_path_traversal(self, client):
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            paths.sandbox_outputs_dir("t1", user_id=user_id).mkdir(parents=True)

            with patch("deerflow.client.get_paths", return_value=paths):
                with pytest.raises(PathTraversalError):
                    client.get_artifact("t1", "mnt/user-data/../../../etc/passwd")


# ===========================================================================
# Scenario-based integration tests
# ===========================================================================
# These tests simulate realistic user workflows end-to-end, exercising
# multiple methods in sequence to verify they compose correctly.


class TestScenarioMultiTurnConversation:
    """Scenario: User has a multi-turn conversation within a single thread."""

    def test_two_turn_conversation(self, client):
        """Two sequential chat() calls on the same thread_id produce
        independent results (without checkpointer, each call is stateless)."""
        ai1 = AIMessage(content="I'm a helpful assistant.", id="ai-1")
        ai2 = AIMessage(content="Python is great!", id="ai-2")

        agent = MagicMock()
        agent.stream.side_effect = [
            iter([{"messages": [HumanMessage(content="who are you?", id="h-1"), ai1]}]),
            iter([{"messages": [HumanMessage(content="what language?", id="h-2"), ai2]}]),
        ]

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            r1 = client.chat("who are you?", thread_id="thread-multi")
            r2 = client.chat("what language?", thread_id="thread-multi")

        assert r1 == "I'm a helpful assistant."
        assert r2 == "Python is great!"
        assert agent.stream.call_count == 2

    def test_stream_collects_all_event_types_across_turns(self, client):
        """A full turn emits messages-tuple (tool_call, tool_result, ai text) + values + end."""
        ai_tc = AIMessage(
            content="",
            id="ai-1",
            tool_calls=[
                {"name": "web_search", "args": {"query": "LangGraph"}, "id": "tc-1"},
            ],
        )
        tool_r = ToolMessage(content="LangGraph is a framework...", id="tm-1", tool_call_id="tc-1", name="web_search")
        ai_final = AIMessage(content="LangGraph is a framework for building agents.", id="ai-2")

        chunks = [
            {"messages": [HumanMessage(content="search", id="h-1"), ai_tc]},
            {"messages": [HumanMessage(content="search", id="h-1"), ai_tc, tool_r]},
            {"messages": [HumanMessage(content="search", id="h-1"), ai_tc, tool_r, ai_final], "title": "LangGraph Search"},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("search", thread_id="t-full"))

        # Verify expected event types
        types = set(e.type for e in events)
        assert types == {"messages-tuple", "values", "end"}
        assert events[-1].type == "end"

        # Verify tool_call data
        tc_events = _tool_call_events(events)
        assert len(tc_events) == 1
        assert tc_events[0].data["tool_calls"][0]["name"] == "web_search"
        assert tc_events[0].data["tool_calls"][0]["args"] == {"query": "LangGraph"}

        # Verify tool_result data
        tr_events = _tool_result_events(events)
        assert len(tr_events) == 1
        assert tr_events[0].data["tool_call_id"] == "tc-1"
        assert "LangGraph" in tr_events[0].data["content"]

        # Verify AI text
        msg_events = _ai_events(events)
        assert any("framework" in e.data["content"] for e in msg_events)

        # Verify values event contains title
        values_events = [e for e in events if e.type == "values"]
        assert any(e.data.get("title") == "LangGraph Search" for e in values_events)


class TestScenarioToolChain:
    """Scenario: Agent chains multiple tool calls in sequence."""

    def test_multi_tool_chain(self, client):
        """Agent calls bash → reads output → calls write_file → responds."""
        ai_bash = AIMessage(
            content="",
            id="ai-1",
            tool_calls=[
                {"name": "bash", "args": {"cmd": "ls /mnt/user-data/workspace"}, "id": "tc-1"},
            ],
        )
        bash_result = ToolMessage(content="README.md\nsrc/", id="tm-1", tool_call_id="tc-1", name="bash")
        ai_write = AIMessage(
            content="",
            id="ai-2",
            tool_calls=[
                {"name": "write_file", "args": {"path": "/mnt/user-data/outputs/listing.txt", "content": "README.md\nsrc/"}, "id": "tc-2"},
            ],
        )
        write_result = ToolMessage(content="File written successfully.", id="tm-2", tool_call_id="tc-2", name="write_file")
        ai_final = AIMessage(content="I listed the workspace and saved the output.", id="ai-3")

        chunks = [
            {"messages": [HumanMessage(content="list and save", id="h-1"), ai_bash]},
            {"messages": [HumanMessage(content="list and save", id="h-1"), ai_bash, bash_result]},
            {"messages": [HumanMessage(content="list and save", id="h-1"), ai_bash, bash_result, ai_write]},
            {"messages": [HumanMessage(content="list and save", id="h-1"), ai_bash, bash_result, ai_write, write_result]},
            {"messages": [HumanMessage(content="list and save", id="h-1"), ai_bash, bash_result, ai_write, write_result, ai_final]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("list and save", thread_id="t-chain"))

        tool_calls = _tool_call_events(events)
        tool_results = _tool_result_events(events)
        messages = _ai_events(events)

        assert len(tool_calls) == 2
        assert tool_calls[0].data["tool_calls"][0]["name"] == "bash"
        assert tool_calls[1].data["tool_calls"][0]["name"] == "write_file"
        assert len(tool_results) == 2
        assert len(messages) == 1
        assert events[-1].type == "end"


class TestScenarioFileLifecycle:
    """Scenario: Upload files → list them → use in chat → download artifact."""

    def test_upload_list_delete_lifecycle(self, client):
        """Upload → list → verify → delete → list again."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            # Create source files
            (tmp_path / "report.txt").write_text("quarterly report data")
            (tmp_path / "data.csv").write_text("a,b,c\n1,2,3")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                # Step 1: Upload
                result = client.upload_files(
                    "t-lifecycle",
                    [
                        tmp_path / "report.txt",
                        tmp_path / "data.csv",
                    ],
                )
                assert result["success"] is True
                assert len(result["files"]) == 2
                assert {f["filename"] for f in result["files"]} == {"report.txt", "data.csv"}

                # Step 2: List
                listed = client.list_uploads("t-lifecycle")
                assert listed["count"] == 2
                assert all("virtual_path" in f for f in listed["files"])

                # Step 3: Delete one
                del_result = client.delete_upload("t-lifecycle", "report.txt")
                assert del_result["success"] is True

                # Step 4: Verify deletion
                listed = client.list_uploads("t-lifecycle")
                assert listed["count"] == 1
                assert listed["files"][0]["filename"] == "data.csv"

    def test_upload_then_read_artifact(self, client):
        """Upload a file, simulate agent producing artifact, read it back."""
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            paths = Paths(base_dir=tmp_path)
            user_id = get_effective_user_id()
            outputs_dir = paths.sandbox_outputs_dir("t-artifact", user_id=user_id)
            outputs_dir.mkdir(parents=True)

            # Upload phase
            src_file = tmp_path / "input.txt"
            src_file.write_text("raw data to process")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                uploaded = client.upload_files("t-artifact", [src_file])
                assert len(uploaded["files"]) == 1

            # Simulate agent writing an artifact
            (outputs_dir / "analysis.json").write_text('{"result": "processed"}')

            # Retrieve artifact
            with patch("deerflow.client.get_paths", return_value=paths):
                content, mime = client.get_artifact("t-artifact", "mnt/user-data/outputs/analysis.json")

            assert json.loads(content) == {"result": "processed"}
            assert "json" in mime


class TestScenarioConfigManagement:
    """Scenario: Query and update configuration through a management session."""

    def test_model_and_skill_discovery(self, client):
        """List models → get specific model → list skills → get specific skill."""
        # List models
        result = client.list_models()
        assert len(result["models"]) >= 1
        model_name = result["models"][0]["name"]

        # Get specific model
        model_cfg = MagicMock()
        model_cfg.name = model_name
        model_cfg.model = model_name
        model_cfg.display_name = None
        model_cfg.description = None
        model_cfg.supports_thinking = False
        model_cfg.supports_reasoning_effort = False
        client._app_config.get_model_config.return_value = model_cfg
        detail = client.get_model(model_name)
        assert detail["name"] == model_name

        # List skills
        skill = MagicMock()
        skill.name = "web-search"
        skill.description = "Search the web"
        skill.license = "MIT"
        skill.category = "public"
        skill.enabled = True

        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]):
            skills_result = client.list_skills()
        assert len(skills_result["skills"]) == 1

        # Get specific skill
        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]):
            detail = client.get_skill("web-search")
        assert detail is not None
        assert detail["enabled"] is True

    def test_mcp_update_then_skill_toggle(self, client):
        """Update MCP config → toggle skill → verify both invalidate agent."""
        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "extensions_config.json"
            config_file.write_text("{}")

            # --- MCP update ---
            current_config = ExtensionsConfig()

            reloaded_config = ExtensionsConfig(mcp_servers={"my-mcp": McpServerConfig(enabled=True, type="sse")})

            client._agent_cache = _CachedAgent((), MagicMock(), None)  # Simulate existing agent
            with (
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=current_config),
                patch("deerflow.client.reload_extensions_config", return_value=reloaded_config),
            ):
                mcp_result = client.update_mcp_config({"my-mcp": {"enabled": True}})
            assert "my-mcp" in mcp_result["mcp_servers"]
            assert client._agent_cache is None  # Agent invalidated

            # --- Skill toggle ---
            skill = MagicMock()
            skill.name = "code-gen"
            skill.description = "Generate code"
            skill.license = "MIT"
            skill.category = "custom"
            skill.enabled = True

            toggled = MagicMock()
            toggled.name = "code-gen"
            toggled.description = "Generate code"
            toggled.license = "MIT"
            toggled.category = "custom"
            toggled.enabled = False

            ext_config = ExtensionsConfig()

            client._agent_cache = _CachedAgent((), MagicMock(), None)  # Simulate re-created agent
            with (
                patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", side_effect=[[skill], [toggled]]),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=ext_config),
                patch("deerflow.client.reload_extensions_config"),
            ):
                skill_result = client.update_skill("code-gen", enabled=False)
            assert skill_result["enabled"] is False
            assert client._agent_cache is None  # Agent invalidated again


class TestScenarioAgentRecreation:
    """Scenario: Config changes trigger agent recreation at the right times."""

    def test_different_model_triggers_rebuild(self, client):
        """Switching model_name between calls forces agent rebuild."""
        agents_created = []

        def fake_create_agent(**kwargs):
            agent = MagicMock()
            agents_created.append(agent)
            return agent

        config_a = client._get_runnable_config("t1", model_name="gpt-4")
        config_b = client._get_runnable_config("t1", model_name="claude-3")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
        ):
            client._ensure_agent(config_a)
            first_agent = client._agent_cache.graph

            client._ensure_agent(config_b)
            second_agent = client._agent_cache.graph

        assert len(agents_created) == 2
        assert first_agent is not second_agent

    def test_same_config_reuses_agent(self, client):
        """Repeated calls with identical config do not rebuild."""
        agents_created = []

        def fake_create_agent(**kwargs):
            agent = MagicMock()
            agents_created.append(agent)
            return agent

        config = client._get_runnable_config("t1", model_name="gpt-4")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
        ):
            client._ensure_agent(config)
            client._ensure_agent(config)
            client._ensure_agent(config)

        assert len(agents_created) == 1

    def test_user_stdio_catalog_change_rebuilds_agent(self, client):
        """A user's changed stdio credential must refresh the cached tool catalog."""
        agents_created = []

        def fake_create_agent(**kwargs):
            agent = MagicMock()
            agents_created.append(agent)
            return agent

        config = client._get_runnable_config("t1", model_name="gpt-4")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
            patch(
                "deerflow.mcp.user_scoped_auth.user_scoped_stdio_catalog_revision",
                side_effect=["catalog-a", "catalog-b"],
            ),
        ):
            client._ensure_agent(config, context={"user_id": "alice"})
            first_agent = client._agent_cache.graph
            client._ensure_agent(config, context={"user_id": "alice"})
            second_agent = client._agent_cache.graph

        assert len(agents_created) == 2
        assert first_agent is not second_agent

    def test_incomplete_user_stdio_discovery_is_retried(self, client):
        """A partial MCP catalog must not be cached across embedded runs."""
        agents_created = []
        discovery_attempts = []

        def fake_create_agent(**kwargs):
            agent = MagicMock()
            agents_created.append(agent)
            return agent

        def fake_get_tools(**kwargs):
            status = kwargs["mcp_discovery_status"]
            discovery_attempts.append(status)
            status["complete"] = len(discovery_attempts) > 1
            return []

        config = client._get_runnable_config("t1", model_name="gpt-4")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", side_effect=fake_get_tools),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
            patch("deerflow.mcp.user_scoped_auth.user_scoped_stdio_catalog_revision", return_value="catalog-a"),
        ):
            client._ensure_agent(config, context={"user_id": "alice"})
            assert client._agent_cache is None

            client._ensure_agent(config, context={"user_id": "alice"})

        assert len(discovery_attempts) == 2
        assert len(agents_created) == 2
        assert client._agent_cache is not None

    def test_reset_agent_forces_rebuild(self, client):
        """reset_agent() clears cache, next call rebuilds."""
        agents_created = []

        def fake_create_agent(**kwargs):
            agent = MagicMock()
            agents_created.append(agent)
            return agent

        config = client._get_runnable_config("t1")

        with (
            patch("deerflow.client.create_chat_model"),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value="prompt"),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch.object(client, "_get_tools", return_value=[]),
            patch("deerflow.runtime.checkpointer.get_checkpointer", return_value=MagicMock()),
        ):
            client._ensure_agent(config)
            client.reset_agent()
            client._ensure_agent(config)

        assert len(agents_created) == 2

    def test_per_call_override_triggers_rebuild(self, client):
        """stream() with model_name override creates a different agent config."""
        ai = AIMessage(content="ok", id="ai-1")
        agent = _make_agent_mock([{"messages": [ai]}])

        agents_created = []

        def fake_ensure(config, **kwargs):
            key = tuple(config.get("configurable", {}).get(k) for k in ["model_name", "thinking_enabled", "is_plan_mode", "subagent_enabled"])
            agents_created.append(key)
            return agent, None

        with patch.object(client, "_ensure_agent", side_effect=fake_ensure):
            list(client.stream("hi", thread_id="t1"))
            list(client.stream("hi", thread_id="t1", model_name="other-model"))

        # Two different config keys should have been created
        assert len(agents_created) == 2
        assert agents_created[0] != agents_created[1]

    def test_stream_propagates_trusted_authorization_context(self, client):
        ai = AIMessage(content="ok", id="ai-1")
        agent = _make_agent_mock([{"messages": [ai]}])
        captured: dict = {}

        def fake_ensure(config, *, context):
            captured.update(context)
            return agent, None

        with patch.object(client, "_ensure_agent", side_effect=fake_ensure):
            list(
                client.stream(
                    "hi",
                    thread_id="t1",
                    user_id="u1",
                    user_role="guest",
                    is_internal=True,
                    authz_attributes={"department": "eng"},
                )
            )

        assert captured["user_id"] == "u1"
        assert captured["user_role"] == "guest"
        assert captured["is_internal"] is True
        assert captured["authz_attributes"] == {"department": "eng"}
        assert agent.stream.call_args.kwargs["context"]["user_role"] == "guest"

    def test_stream_uses_effective_user_for_authorization_context(self, client, mock_app_config):
        mock_app_config.authorization = AuthorizationConfig(
            enabled=True,
            provider=AuthorizationProviderConfig(use="unused:Provider"),
        )
        client._app_config = mock_app_config
        agent = _make_agent_mock([{"messages": [AIMessage(content="ok", id="ai-1")]}])
        captured: dict = {}

        def fake_ensure(config, *, context):
            captured.update(context)
            return agent, None

        with patch.object(client, "_ensure_agent", side_effect=fake_ensure):
            list(client.stream("hi", thread_id="t1"))

        assert captured["user_id"] == "test-user-autouse"
        assert agent.stream.call_args.kwargs["context"]["user_id"] == "test-user-autouse"

    def test_stream_uses_effective_user_context_when_authorization_is_disabled(self, client, mock_app_config):
        mock_app_config.authorization = AuthorizationConfig(enabled=False)
        client._app_config = mock_app_config
        agent = _make_agent_mock([{"messages": [AIMessage(content="ok", id="ai-1")]}])
        captured: dict = {}

        def fake_ensure(config, *, context):
            captured.update(context)
            return agent, None

        with patch.object(client, "_ensure_agent", side_effect=fake_ensure):
            list(client.stream("hi", thread_id="t1"))

        assert captured["user_id"] == "test-user-autouse"
        assert agent.stream.call_args.kwargs["context"]["user_id"] == "test-user-autouse"


class TestScenarioThreadIsolation:
    """Scenario: Operations on different threads don't interfere."""

    def test_uploads_isolated_per_thread(self, client):
        """Files uploaded to thread-A are not visible in thread-B."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_a = tmp_path / "thread-a" / "uploads"
            uploads_b = tmp_path / "thread-b" / "uploads"
            uploads_a.mkdir(parents=True)
            uploads_b.mkdir(parents=True)

            src_file = tmp_path / "secret.txt"
            src_file.write_text("thread-a only")

            def get_dir(thread_id):
                return uploads_a if thread_id == "thread-a" else uploads_b

            with patch("deerflow.client.get_uploads_dir", side_effect=get_dir), patch("deerflow.client.ensure_uploads_dir", side_effect=get_dir):
                client.upload_files("thread-a", [src_file])

                files_a = client.list_uploads("thread-a")
                files_b = client.list_uploads("thread-b")

            assert files_a["count"] == 1
            assert files_b["count"] == 0

    def test_artifacts_isolated_per_thread(self, client):
        """Artifacts in thread-A are not accessible from thread-B."""
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            outputs_a = paths.sandbox_outputs_dir("thread-a", user_id=user_id)
            outputs_a.mkdir(parents=True)
            paths.sandbox_outputs_dir("thread-b", user_id=user_id).mkdir(parents=True)
            (outputs_a / "result.txt").write_text("thread-a artifact")

            with patch("deerflow.client.get_paths", return_value=paths):
                content, _ = client.get_artifact("thread-a", "mnt/user-data/outputs/result.txt")
                assert content == b"thread-a artifact"

                with pytest.raises(FileNotFoundError):
                    client.get_artifact("thread-b", "mnt/user-data/outputs/result.txt")


class TestScenarioMemoryWorkflow:
    """Scenario: Memory query → reload → status check."""

    def test_memory_full_lifecycle(self, client):
        """get_memory → reload → get_status covers the full memory API."""
        initial_data = {"version": "1.0", "facts": [{"id": "f1", "content": "User likes Python"}]}
        updated_data = {
            "version": "1.0",
            "facts": [
                {"id": "f1", "content": "User likes Python"},
                {"id": "f2", "content": "User prefers dark mode"},
            ],
        }

        config = MagicMock()
        config.enabled = True
        config.mode = "middleware"
        config.injection_enabled = True
        config.manager_class = "deermem"
        config.backend_config = {}

        mock_mgr = MagicMock()
        mock_mgr.get_memory.side_effect = [initial_data, updated_data]
        mock_mgr.reload_memory.return_value = updated_data

        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            mem = client.get_memory()
        assert len(mem["facts"]) == 1

        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            refreshed = client.reload_memory()
        assert len(refreshed["facts"]) == 2

        with (
            patch("deerflow.config.memory_config.get_memory_config", return_value=config),
            patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr),
        ):
            status = client.get_memory_status()
        assert status["config"]["enabled"] is True
        assert len(status["data"]["facts"]) == 2


class TestScenarioSkillInstallAndUse:
    """Scenario: Install a skill → verify it appears → toggle it."""

    def test_install_then_toggle(self, client, allow_skill_security_scan):
        """Install .skill archive → list to verify → disable → verify disabled."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # Create .skill archive
            skill_src = tmp_path / "my-analyzer"
            skill_src.mkdir()
            (skill_src / "SKILL.md").write_text("---\nname: my-analyzer\ndescription: Analyze code\nlicense: MIT\n---\nAnalysis skill")
            archive = tmp_path / "my-analyzer.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.write(skill_src / "SKILL.md", "my-analyzer/SKILL.md")

            skills_root = tmp_path / "skills"
            (skills_root / "custom").mkdir(parents=True)

            # Step 1: Install
            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            local_storage = LocalSkillStorage(host_path=str(skills_root))
            with (
                patch("deerflow.skills.storage._default_skill_storage", local_storage),
                patch("deerflow.client.get_or_new_user_skill_storage", lambda user_id, **kwargs: local_storage),
            ):
                result = client.install_skill(archive)
            assert result["success"] is True
            assert (skills_root / "custom" / "my-analyzer" / "SKILL.md").exists()

            # Step 2: List and find it
            installed_skill = MagicMock()
            installed_skill.name = "my-analyzer"
            installed_skill.description = "Analyze code"
            installed_skill.license = "MIT"
            installed_skill.category = "custom"
            installed_skill.enabled = True

            with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[installed_skill]):
                skills_result = client.list_skills()
            assert any(s["name"] == "my-analyzer" for s in skills_result["skills"])

            # Step 3: Disable it
            disabled_skill = MagicMock()
            disabled_skill.name = "my-analyzer"
            disabled_skill.description = "Analyze code"
            disabled_skill.license = "MIT"
            disabled_skill.category = "custom"
            disabled_skill.enabled = False

            ext_config = MagicMock()
            ext_config.mcp_servers = {}
            ext_config.skills = {}

            config_file = tmp_path / "extensions_config.json"
            config_file.write_text("{}")

            with (
                patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", side_effect=[[installed_skill], [disabled_skill]]),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=ext_config),
                patch("deerflow.client.reload_extensions_config"),
            ):
                toggled = client.update_skill("my-analyzer", enabled=False)
            assert toggled["enabled"] is False


class TestScenarioEdgeCases:
    """Scenario: Edge cases and error boundaries in realistic workflows."""

    def test_empty_stream_response(self, client):
        """Agent produces no messages — only values + end events."""
        agent = _make_agent_mock([{"messages": []}])

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-empty"))

        # values event (empty messages) + end
        assert len(events) == 2
        assert events[0].type == "values"
        assert events[-1].type == "end"

    def test_chat_on_empty_response(self, client):
        """chat() returns empty string for no-message response."""
        agent = _make_agent_mock([{"messages": []}])

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            result = client.chat("hi", thread_id="t-empty-chat")

        assert result == ""

    def test_multiple_title_changes(self, client):
        """Title changes are carried in values events."""
        ai = AIMessage(content="ok", id="ai-1")
        chunks = [
            {"messages": [ai], "title": "First Title"},
            {"messages": [], "title": "First Title"},  # same title repeated
            {"messages": [], "title": "Second Title"},  # different title
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-titles"))

        # Every chunk produces a values event with the title
        values_events = [e for e in events if e.type == "values"]
        assert len(values_events) == 3
        assert values_events[0].data["title"] == "First Title"
        assert values_events[1].data["title"] == "First Title"
        assert values_events[2].data["title"] == "Second Title"

    def test_concurrent_tool_calls_in_single_message(self, client):
        """Agent produces multiple tool_calls in one AIMessage — emitted as single messages-tuple."""
        ai = AIMessage(
            content="",
            id="ai-1",
            tool_calls=[
                {"name": "web_search", "args": {"q": "a"}, "id": "tc-1"},
                {"name": "web_search", "args": {"q": "b"}, "id": "tc-2"},
                {"name": "bash", "args": {"cmd": "echo hi"}, "id": "tc-3"},
            ],
        )
        chunks = [{"messages": [ai]}]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("do things", thread_id="t-parallel"))

        tc_events = _tool_call_events(events)
        assert len(tc_events) == 1  # One messages-tuple event for the AIMessage
        tool_calls = tc_events[0].data["tool_calls"]
        assert len(tool_calls) == 3
        assert {tc["id"] for tc in tool_calls} == {"tc-1", "tc-2", "tc-3"}

    def test_upload_convertible_file_conversion_failure(self, client):
        """Upload a .pdf file where conversion fails — file still uploaded, no markdown."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            pdf_file = tmp_path / "doc.pdf"
            pdf_file.write_bytes(b"%PDF-1.4 fake content")

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=Exception("conversion failed")),
            ):
                result = client.upload_files("t-pdf-fail", [pdf_file])

            assert result["success"] is True
            assert len(result["files"]) == 1
            assert result["files"][0]["filename"] == "doc.pdf"
            assert "markdown_file" not in result["files"][0]  # Conversion failed gracefully
            assert (uploads_dir / "doc.pdf").exists()  # File still uploaded


# ---------------------------------------------------------------------------
# Gateway conformance — validate client output against Gateway Pydantic models
# ---------------------------------------------------------------------------


class TestGatewayConformance:
    """Validate that DeerFlowClient return dicts conform to Gateway Pydantic response models.

    Each test calls a client method, then parses the result through the
    corresponding Gateway response model. If the client drifts (missing or
    wrong-typed fields), Pydantic raises ``ValidationError`` and CI catches it.
    """

    def test_list_models(self, mock_app_config):
        model = MagicMock()
        model.name = "test-model"
        model.model = "gpt-test"
        model.display_name = "Test Model"
        model.description = "A test model"
        model.supports_thinking = False
        model.supports_reasoning_effort = False
        mock_app_config.models = [model]
        mock_app_config.token_usage.enabled = True

        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            client = DeerFlowClient()

        result = client.list_models()
        parsed = ModelsListResponse(**result)
        assert len(parsed.models) == 1
        assert parsed.models[0].name == "test-model"
        assert parsed.models[0].model == "gpt-test"
        assert parsed.token_usage.enabled is True

    def test_get_model(self, mock_app_config):
        model = MagicMock()
        model.name = "test-model"
        model.model = "gpt-test"
        model.display_name = "Test Model"
        model.description = "A test model"
        model.supports_thinking = True
        mock_app_config.models = [model]
        mock_app_config.get_model_config.return_value = model

        with patch("deerflow.client.get_app_config", return_value=mock_app_config):
            client = DeerFlowClient()

        result = client.get_model("test-model")
        assert result is not None
        parsed = ModelResponse(**result)
        assert parsed.name == "test-model"
        assert parsed.model == "gpt-test"

    def test_list_skills(self, client):
        skill = MagicMock()
        skill.name = "web-search"
        skill.description = "Search the web"
        skill.license = "MIT"
        skill.category = "public"
        skill.enabled = True

        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]):
            result = client.list_skills()

        parsed = SkillsListResponse(**result)
        assert len(parsed.skills) == 1
        assert parsed.skills[0].name == "web-search"

    def test_get_skill(self, client):
        skill = MagicMock()
        skill.name = "web-search"
        skill.description = "Search the web"
        skill.license = "MIT"
        skill.category = "public"
        skill.enabled = True

        with patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]):
            result = client.get_skill("web-search")

        assert result is not None
        parsed = SkillResponse(**result)
        assert parsed.name == "web-search"

    def test_install_skill(self, client, tmp_path, allow_skill_security_scan):
        skill_dir = tmp_path / "my-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("---\nname: my-skill\ndescription: A test skill\n---\nBody\n")

        archive = tmp_path / "my-skill.skill"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(skill_dir / "SKILL.md", "my-skill/SKILL.md")

        from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

        local_storage = LocalSkillStorage(host_path=str(tmp_path))
        with (
            patch("deerflow.skills.storage._default_skill_storage", local_storage),
            patch("deerflow.client.get_or_new_user_skill_storage", lambda user_id, **kwargs: local_storage),
        ):
            result = client.install_skill(archive)

        parsed = SkillInstallResponse(**result)
        assert parsed.success is True
        assert parsed.skill_name == "my-skill"

    def test_get_mcp_config(self, client):
        server = MagicMock()
        server.model_dump.return_value = {
            "enabled": True,
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "server"],
            "env": {},
            "url": None,
            "headers": {},
            "description": "test server",
        }
        ext_config = MagicMock()
        ext_config.mcp_servers = {"test": server}

        with patch("deerflow.client.get_extensions_config", return_value=ext_config):
            result = client.get_mcp_config()

        parsed = McpConfigResponse(**result)
        assert "test" in parsed.mcp_servers

    def test_update_mcp_config(self, client, tmp_path):
        server = McpServerConfig(
            enabled=True,
            type="stdio",
            command="npx",
            args=[],
            env={},
            url=None,
            headers={},
            description="",
        )
        ext_config = ExtensionsConfig(mcp_servers={"srv": server})

        config_file = tmp_path / "extensions_config.json"
        config_file.write_text("{}")

        with (
            patch("deerflow.client.get_extensions_config", return_value=ext_config),
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
            patch("deerflow.client.reload_extensions_config", return_value=ext_config),
        ):
            result = client.update_mcp_config({"srv": server.model_dump()})

        parsed = McpConfigResponse(**result)
        assert "srv" in parsed.mcp_servers

    def test_upload_files(self, client, tmp_path):
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()

        src_file = tmp_path / "hello.txt"
        src_file.write_text("hello")

        with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
            result = client.upload_files("t-conform", [src_file])

        parsed = UploadResponse(**result)
        assert parsed.success is True
        assert len(parsed.files) == 1
        assert parsed.files[0].size == len("hello")

    def test_goal_methods(self, client):
        from langgraph.checkpoint.memory import InMemorySaver

        client._checkpointer = InMemorySaver()

        result = client.set_goal("t-goal", "ship it")

        parsed = ThreadGoalResponse(**result)
        assert parsed.goal is not None
        assert parsed.goal["objective"] == "ship it"
        assert ThreadGoalResponse(**client.clear_goal("t-goal")).goal is None

    def test_get_memory_config(self, client):
        mem_cfg = MagicMock()
        mem_cfg.enabled = True
        mem_cfg.mode = "middleware"
        mem_cfg.injection_enabled = True
        mem_cfg.manager_class = "deermem"
        mem_cfg.backend_config = {}

        with patch("deerflow.config.memory_config.get_memory_config", return_value=mem_cfg):
            result = client.get_memory_config()

        parsed = MemoryConfigResponse(**result)
        assert parsed.enabled is True
        assert parsed.manager_class == "deermem"

    def test_get_memory_status(self, client):
        mem_cfg = MagicMock()
        mem_cfg.enabled = True
        mem_cfg.mode = "middleware"
        mem_cfg.injection_enabled = True
        mem_cfg.manager_class = "deermem"
        mem_cfg.backend_config = {}

        memory_data = {
            "version": "1.0",
            "lastUpdated": "",
            "user": {
                "workContext": {"summary": "", "updatedAt": ""},
                "personalContext": {"summary": "", "updatedAt": ""},
                "topOfMind": {"summary": "", "updatedAt": ""},
            },
            "history": {
                "recentMonths": {"summary": "", "updatedAt": ""},
                "earlierContext": {"summary": "", "updatedAt": ""},
                "longTermBackground": {"summary": "", "updatedAt": ""},
            },
            "facts": [],
        }
        mock_mgr = MagicMock()
        mock_mgr.get_memory.return_value = memory_data

        with (
            patch("deerflow.config.memory_config.get_memory_config", return_value=mem_cfg),
            patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr),
        ):
            result = client.get_memory_status()

        parsed = MemoryStatusResponse(**result)
        assert parsed.config.enabled is True
        assert parsed.config.manager_class == "deermem"
        assert parsed.data.version == "1.0"

    def test_confirm_memory_fact(self, client):
        memory_data = {
            "version": "1.0",
            "lastUpdated": "2026-08-13T12:00:00Z",
            "user": {
                "workContext": {"summary": "", "updatedAt": ""},
                "personalContext": {"summary": "", "updatedAt": ""},
                "topOfMind": {"summary": "", "updatedAt": ""},
            },
            "history": {
                "recentMonths": {"summary": "", "updatedAt": ""},
                "earlierContext": {"summary": "", "updatedAt": ""},
                "longTermBackground": {"summary": "", "updatedAt": ""},
            },
            "facts": [
                {
                    "id": "fact_123",
                    "content": "User prefers spaces",
                    "category": "preference",
                    "confidence": 0.8,
                    "createdAt": "2026-03-20T00:00:00Z",
                    "source": "manual",
                    "lastConfirmedAt": "2026-08-13T12:00:00Z",
                    "confirmationCount": 1,
                }
            ],
        }
        mock_mgr = MagicMock()
        mock_mgr.confirm_fact.return_value = memory_data
        with patch("deerflow.agents.memory.get_memory_manager", return_value=mock_mgr):
            result = client.confirm_memory_fact("fact_123")

        parsed = MemoryResponse(**result)
        assert parsed.facts[0].id == "fact_123"
        assert parsed.facts[0].lastConfirmedAt == "2026-08-13T12:00:00Z"
        assert parsed.facts[0].confirmationCount == 1


# ===========================================================================
# Hardening — install_skill security gates
# ===========================================================================


class TestInstallSkillSecurity:
    """Every security gate in install_skill() must have a red-line test."""

    def test_zip_bomb_rejected(self, client):
        """Archives whose extracted size exceeds the limit are rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "bomb.skill"
            # Create a small archive that claims huge uncompressed size.
            # Write 200 bytes but the safe_extract checks cumulative file_size.
            data = b"\x00" * 200
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("big.bin", data)

            skills_root = Path(tmp) / "skills"
            (skills_root / "custom").mkdir(parents=True)

            # Patch max_total_size to a small value to trigger the bomb check.
            from deerflow.skills import installer as _installer

            orig = _installer.safe_extract_skill_archive

            def patched_extract(zf, dest, max_total_size=100):
                return orig(zf, dest, max_total_size=100)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with (
                patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))),
                patch("deerflow.skills.installer.safe_extract_skill_archive", side_effect=patched_extract),
            ):
                with pytest.raises(ValueError, match="too large"):
                    client.install_skill(archive)

    def test_absolute_path_in_archive_rejected(self, client):
        """ZIP entries with absolute paths are rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "abs.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("/etc/passwd", "root:x:0:0")

            skills_root = Path(tmp) / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))):
                with pytest.raises(ValueError, match="unsafe"):
                    client.install_skill(archive)

    def test_dotdot_path_in_archive_rejected(self, client):
        """ZIP entries with '..' path components are rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "traversal.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("skill/../../../etc/shadow", "bad")

            skills_root = Path(tmp) / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))):
                with pytest.raises(ValueError, match="unsafe"):
                    client.install_skill(archive)

    def test_symlinks_skipped_during_extraction(self, client, allow_skill_security_scan):
        """Symlink entries in the archive are skipped (never written to disk)."""
        import stat as stat_mod

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            archive = tmp_path / "sym-skill.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("sym-skill/SKILL.md", "---\nname: sym-skill\ndescription: test\n---\nBody")
                # Inject a symlink entry via ZipInfo with Unix symlink mode.
                link_info = zipfile.ZipInfo("sym-skill/sneaky_link")
                link_info.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
                zf.writestr(link_info, "/etc/passwd")

            skills_root = tmp_path / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            local_storage = LocalSkillStorage(host_path=str(skills_root))
            with (
                patch("deerflow.skills.storage._default_skill_storage", local_storage),
                patch("deerflow.client.get_or_new_user_skill_storage", lambda user_id, **kwargs: local_storage),
            ):
                result = client.install_skill(archive)

            assert result["success"] is True
            installed = skills_root / "custom" / "sym-skill"
            assert (installed / "SKILL.md").exists()
            assert not (installed / "sneaky_link").exists()

    def test_invalid_skill_name_rejected(self, client):
        """Skill names containing special characters are rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            skill_dir = tmp_path / "bad-name"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("---\nname: ../evil\ndescription: test\n---\n")

            archive = tmp_path / "bad.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.write(skill_dir / "SKILL.md", "bad-name/SKILL.md")

            skills_root = tmp_path / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with (
                patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))),
                patch("deerflow.skills.validation._validate_skill_frontmatter", return_value=(True, "OK", "../evil")),
            ):
                with pytest.raises(ValueError, match="Invalid skill name"):
                    client.install_skill(archive)

    def test_existing_skill_rejected(self, client, allow_skill_security_scan):
        """Installing a skill that already exists is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            skill_dir = tmp_path / "dupe-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("---\nname: dupe-skill\ndescription: test\n---\n")

            archive = tmp_path / "dupe-skill.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.write(skill_dir / "SKILL.md", "dupe-skill/SKILL.md")

            skills_root = tmp_path / "skills"
            (skills_root / "custom" / "dupe-skill").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with (
                patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))),
                patch("deerflow.skills.validation._validate_skill_frontmatter", return_value=(True, "OK", "dupe-skill")),
                patch("deerflow.client.get_or_new_user_skill_storage", return_value=LocalSkillStorage(host_path=str(skills_root))),
            ):
                with pytest.raises(ValueError, match="already exists"):
                    client.install_skill(archive)

    def test_empty_archive_rejected(self, client):
        """An archive with no entries is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "empty.skill"
            with zipfile.ZipFile(archive, "w"):
                pass  # empty archive

            skills_root = Path(tmp) / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))):
                with pytest.raises(ValueError, match="empty"):
                    client.install_skill(archive)

    def test_invalid_frontmatter_rejected(self, client):
        """Archive with invalid SKILL.md frontmatter is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skill_dir = tmp_path / "bad-meta"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("no frontmatter at all")

            archive = tmp_path / "bad-meta.skill"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.write(skill_dir / "SKILL.md", "bad-meta/SKILL.md")

            skills_root = tmp_path / "skills"
            (skills_root / "custom").mkdir(parents=True)

            from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

            with (
                patch("deerflow.skills.storage._default_skill_storage", LocalSkillStorage(host_path=str(skills_root))),
                patch("deerflow.skills.validation._validate_skill_frontmatter", return_value=(False, "Missing name field", "")),
            ):
                with pytest.raises(ValueError, match="Invalid skill"):
                    client.install_skill(archive)

    def test_not_a_zip_rejected(self, client):
        """A .skill file that is not a valid ZIP is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "fake.skill"
            archive.write_text("this is not a zip file")

            with pytest.raises(ValueError, match="not a valid ZIP"):
                client.install_skill(archive)

    def test_directory_path_rejected(self, client):
        """Passing a directory instead of a file is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            with pytest.raises(ValueError, match="not a file"):
                client.install_skill(tmp)


# ===========================================================================
# Hardening — _atomic_write_json error paths
# ===========================================================================


class TestAtomicWriteJson:
    def test_temp_file_cleaned_on_serialization_failure(self):
        """If json.dump raises, the temp file is removed."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"

            # An object that cannot be serialized to JSON.
            bad_data = {"key": object()}

            with pytest.raises(TypeError):
                DeerFlowClient._atomic_write_json(target, bad_data)

            # Target should not have been created.
            assert not target.exists()
            # No stray .tmp files should remain.
            tmp_files = list(Path(tmp).glob("*.tmp"))
            assert tmp_files == []

    def test_happy_path_writes_atomically(self):
        """Normal write produces correct JSON and no temp files."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.json"
            data = {"key": "value", "nested": [1, 2, 3]}

            DeerFlowClient._atomic_write_json(target, data)

            assert target.exists()
            with open(target) as f:
                loaded = json.load(f)
            assert loaded == data
            # No temp files left behind.
            assert list(Path(tmp).glob("*.tmp")) == []

    def test_original_preserved_on_failure(self):
        """If write fails, the original file is not corrupted."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            target.write_text('{"original": true}')

            bad_data = {"key": object()}
            with pytest.raises(TypeError):
                DeerFlowClient._atomic_write_json(target, bad_data)

            # Original content must survive.
            with open(target) as f:
                assert json.load(f) == {"original": True}


# ===========================================================================
# Hardening — config update error paths
# ===========================================================================


class TestConfigUpdateErrors:
    def test_update_mcp_config_no_config_file(self, client):
        """FileNotFoundError when extensions_config.json cannot be located."""
        with patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=None):
            with pytest.raises(FileNotFoundError, match="Cannot locate"):
                client.update_mcp_config({"server": {}})

    def test_update_skill_no_config_file(self, client):
        """FileNotFoundError when extensions_config.json cannot be located."""
        skill = MagicMock()
        skill.name = "some-skill"
        skill.category = SkillCategory.PUBLIC  # Only PUBLIC skills need extensions_config.json

        with (
            patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", return_value=[skill]),
            patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=None),
        ):
            with pytest.raises(FileNotFoundError, match="Cannot locate"):
                client.update_skill("some-skill", enabled=False)

    def test_update_skill_disappears_after_write(self, client):
        """RuntimeError when skill vanishes between write and re-read."""
        skill = MagicMock()
        skill.name = "ghost-skill"

        ext_config = MagicMock()
        ext_config.mcp_servers = {}
        ext_config.skills = {}

        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "extensions_config.json"
            config_file.write_text("{}")

            with (
                patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", side_effect=[[skill], []]),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=ext_config),
                patch("deerflow.client.reload_extensions_config"),
            ):
                with pytest.raises(RuntimeError, match="disappeared"):
                    client.update_skill("ghost-skill", enabled=False)


# ===========================================================================
# Hardening — stream / chat edge cases
# ===========================================================================


class TestStreamHardening:
    def test_agent_exception_propagates(self, client):
        """Exceptions from agent.stream() propagate to caller."""
        agent = MagicMock()
        agent.stream.side_effect = RuntimeError("model quota exceeded")

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            with pytest.raises(RuntimeError, match="model quota exceeded"):
                list(client.stream("hi", thread_id="t-err"))

    def test_agent_exception_releases_embedded_execution_lease(self, client):
        provider = MagicMock()
        provider.get.return_value = MagicMock()
        manager = get_sandbox_lease_manager(provider)
        owner_ids: list[str] = []

        def failing_stream(state, *, config, context, stream_mode):
            del state, config, stream_mode
            owner_id = ensure_sandbox_lease_owner(context)
            assert owner_id is not None
            owner_ids.append(owner_id)
            context["sandbox_id"] = "shared"
            manager.retain(
                owner_id,
                "shared",
                thread_id="t-err-lease",
                user_id="anonymous",
            )
            raise RuntimeError("model quota exceeded")
            yield  # pragma: no cover

        agent = MagicMock()
        agent.stream.side_effect = failing_stream
        set_sandbox_provider(provider)
        try:
            with (
                patch.object(client, "_ensure_agent", return_value=(agent, None)),
                pytest.raises(RuntimeError, match="model quota exceeded"),
            ):
                list(client.stream("hi", thread_id="t-err-lease"))

            assert len(owner_ids) == 1
            assert manager.binding_for(owner_ids[0]) is None
            provider.get.return_value.release_command_scope.assert_called_once_with(owner_ids[0])
            provider.release.assert_called_once_with("shared")
        finally:
            reset_sandbox_provider()

    def test_abandoned_embedded_stream_releases_execution_lease(self, client):
        provider = MagicMock()
        provider.get.return_value = MagicMock()
        manager = get_sandbox_lease_manager(provider)
        owner_ids: list[str] = []

        def blocking_stream(state, *, config, context, stream_mode):
            del state, config, stream_mode
            owner_id = ensure_sandbox_lease_owner(context)
            assert owner_id is not None
            owner_ids.append(owner_id)
            context["sandbox_id"] = "shared"
            manager.retain(
                owner_id,
                "shared",
                thread_id="t-abandoned-lease",
                user_id="anonymous",
            )
            yield "values", {"messages": []}
            raise AssertionError("abandoned stream continued")

        agent = MagicMock()
        agent.stream.side_effect = blocking_stream
        set_sandbox_provider(provider)
        try:
            with (
                patch.object(client, "_ensure_agent", return_value=(agent, None)),
            ):
                stream = client.stream("hi", thread_id="t-abandoned-lease")
                assert next(stream).type == "values"
                stream.close()

            assert len(owner_ids) == 1
            assert manager.binding_for(owner_ids[0]) is None
            provider.get.return_value.release_command_scope.assert_called_once_with(owner_ids[0])
            provider.release.assert_called_once_with("shared")
        finally:
            reset_sandbox_provider()

    def test_messages_without_id(self, client):
        """Messages without id attribute are emitted without crashing."""
        ai = AIMessage(content="no id here")
        # Forcibly remove the id attribute to simulate edge case.
        object.__setattr__(ai, "id", None)
        chunks = [{"messages": [ai]}]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-noid"))

        # Should produce events without error.
        assert events[-1].type == "end"
        ai_events = _ai_events(events)
        assert len(ai_events) == 1
        assert ai_events[0].data["content"] == "no id here"

    def test_tool_calls_only_no_text(self, client):
        """chat() returns empty string when agent only emits tool calls."""
        ai = AIMessage(
            content="",
            id="ai-1",
            tool_calls=[{"name": "bash", "args": {"cmd": "ls"}, "id": "tc-1"}],
        )
        tool = ToolMessage(content="output", id="tm-1", tool_call_id="tc-1", name="bash")
        chunks = [
            {"messages": [ai]},
            {"messages": [ai, tool]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            result = client.chat("do it", thread_id="t-tc-only")

        assert result == ""

    def test_duplicate_messages_without_id_not_deduplicated(self, client):
        """Messages with id=None are NOT deduplicated (each is emitted)."""
        ai1 = AIMessage(content="first")
        ai2 = AIMessage(content="second")
        object.__setattr__(ai1, "id", None)
        object.__setattr__(ai2, "id", None)

        chunks = [
            {"messages": [ai1]},
            {"messages": [ai2]},
        ]
        agent = _make_agent_mock(chunks)

        with (
            patch.object(client, "_ensure_agent", return_value=(agent, None)),
        ):
            events = list(client.stream("hi", thread_id="t-dup-noid"))

        ai_msgs = _ai_events(events)
        assert len(ai_msgs) == 2


# ===========================================================================
# Hardening — _serialize_message coverage
# ===========================================================================


class TestSerializeMessage:
    def test_system_message(self):
        msg = SystemMessage(content="You are a helpful assistant.", id="sys-1")
        result = DeerFlowClient._serialize_message(msg)
        assert result["type"] == "system"
        assert result["content"] == "You are a helpful assistant."
        assert result["id"] == "sys-1"

    def test_unknown_message_type(self):
        """Non-standard message types serialize as 'unknown'."""
        msg = MagicMock()
        msg.id = "unk-1"
        msg.content = "something"
        # Not an instance of AIMessage/ToolMessage/HumanMessage/SystemMessage
        type(msg).__name__ = "CustomMessage"
        result = DeerFlowClient._serialize_message(msg)
        assert result["type"] == "unknown"
        assert result["id"] == "unk-1"

    def test_ai_message_with_tool_calls(self):
        msg = AIMessage(
            content="",
            id="ai-tc",
            tool_calls=[{"name": "bash", "args": {"cmd": "ls"}, "id": "tc-1"}],
        )
        result = DeerFlowClient._serialize_message(msg)
        assert result["type"] == "ai"
        assert len(result["tool_calls"]) == 1
        assert result["tool_calls"][0]["name"] == "bash"

    def test_tool_message_non_string_content(self):
        msg = ToolMessage(content={"key": "value"}, id="tm-1", tool_call_id="tc-1", name="tool")
        result = DeerFlowClient._serialize_message(msg)
        assert result["type"] == "tool"
        assert isinstance(result["content"], str)
        assert "artifact" not in result

    def test_tool_message_event_preserves_native_artifact(self):
        marker = object()
        msg = ToolMessage(
            content="result",
            id="tm-1",
            tool_call_id="tc-1",
            name="tool",
            artifact={"payload": marker},
        )

        result = DeerFlowClient._tool_message_event(msg)

        assert result.data["artifact"] is msg.artifact

    def test_tool_message_values_serialization_preserves_native_artifact(self):
        marker = object()
        msg = ToolMessage(
            content="result",
            id="tm-1",
            tool_call_id="tc-1",
            name="tool",
            artifact={"payload": marker},
        )

        result = DeerFlowClient._serialize_message(msg)

        assert result["artifact"] is msg.artifact


# ===========================================================================
# Hardening — upload / delete symlink attack
# ===========================================================================


class TestUploadDeleteSymlink:
    def test_delete_upload_symlink_outside_dir(self, client):
        """A symlink in uploads dir pointing outside is caught by path traversal check."""
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "uploads"
            uploads_dir.mkdir()

            # Create a target file outside uploads dir.
            outside = Path(tmp) / "secret.txt"
            outside.write_text("sensitive data")

            # Create a symlink inside uploads dir pointing to outside file.
            link = uploads_dir / "harmless.txt"
            try:
                link.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                raise

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                # The resolved path of the symlink escapes uploads_dir,
                # so path traversal check should catch it.
                with pytest.raises(PathTraversalError):
                    client.delete_upload("thread-1", "harmless.txt")

            # The outside file must NOT have been deleted.
            assert outside.exists()

    def test_delete_upload_symlink_to_sibling_upload(self, client):
        """A symlink aliasing another upload is not followed to delete that upload."""
        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "uploads"
            uploads_dir.mkdir()

            victim = uploads_dir / "victim.txt"
            victim.write_text("keep me")

            link = uploads_dir / "alias.txt"
            try:
                link.symlink_to(victim.name)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                raise

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir):
                with pytest.raises(FileNotFoundError):
                    client.delete_upload("thread-1", "alias.txt")

            assert victim.read_text() == "keep me"
            assert link.is_symlink()

    def test_upload_files_skips_symlinked_destination(self, client):
        """A symlink planted at an upload name is skipped, not written through."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            outside = tmp_path / "outside.txt"
            outside.write_text("original")
            link = uploads_dir / "note.txt"
            try:
                link.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                raise

            src_dir = tmp_path / "src"
            src_dir.mkdir()
            (src_dir / "note.txt").write_text("uploaded")
            (src_dir / "other.txt").write_text("other")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files("thread-1", [src_dir / "note.txt", src_dir / "other.txt"])

            parsed = UploadResponse(**result)
            assert parsed.success is False
            assert parsed.skipped_files == ["note.txt"]
            assert [f.filename for f in parsed.files] == ["other.txt"]
            assert parsed.message == "Successfully uploaded 1 file(s); skipped 1 unsafe file(s)"
            assert outside.read_text() == "original"
            assert link.is_symlink()
            assert (uploads_dir / "other.txt").read_text() == "other"

    def test_upload_files_does_not_write_markdown_companion_through_symlink(self, client):
        """A symlink planted at the companion name does not receive converted text."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            outside = tmp_path / "outside.md"
            outside.write_text("original")
            link = uploads_dir / "report.md"
            try:
                link.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("symlink creation requires Developer Mode or elevated privileges on Windows")
                raise

            pdf = tmp_path / "report.pdf"
            pdf.write_bytes(b"PDF")

            async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
                md_path = output_path if output_path is not None else path.with_suffix(".md")
                md_path.write_text(f"FROM:{path.name}", encoding="utf-8")
                return md_path

            with (
                patch("deerflow.client.get_uploads_dir", return_value=uploads_dir),
                patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
                patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
                patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
            ):
                result = client.upload_files("thread-1", [pdf])

            assert result["success"] is True
            assert [f["filename"] for f in result["files"]] == ["report.pdf"]
            assert "markdown_file" not in result["files"][0]
            assert outside.read_text() == "original"
            assert link.is_symlink()
            assert (uploads_dir / "report.pdf").read_bytes() == b"PDF"

    def test_upload_filename_with_spaces_and_unicode(self, client):
        """Files with spaces and unicode characters in names upload correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            weird_name = "report 2024 数据.txt"
            src_file = tmp_path / weird_name
            src_file.write_text("data")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files("thread-1", [src_file])

            assert result["success"] is True
            assert result["files"][0]["filename"] == weird_name
            assert (uploads_dir / weird_name).exists()


# ===========================================================================
# Hardening — artifact edge cases
# ===========================================================================


class TestArtifactHardening:
    def test_artifact_directory_rejected(self, client):
        """get_artifact rejects paths that resolve to a directory."""
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            subdir = paths.sandbox_outputs_dir("t1", user_id=user_id) / "subdir"
            subdir.mkdir(parents=True)

            with patch("deerflow.client.get_paths", return_value=paths):
                with pytest.raises(ValueError, match="not a file"):
                    client.get_artifact("t1", "mnt/user-data/outputs/subdir")

    def test_artifact_leading_slash_stripped(self, client):
        """Paths with leading slash are handled correctly."""
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            outputs = paths.sandbox_outputs_dir("t1", user_id=user_id)
            outputs.mkdir(parents=True)
            (outputs / "file.txt").write_text("content")

            with patch("deerflow.client.get_paths", return_value=paths):
                content, _mime = client.get_artifact("t1", "/mnt/user-data/outputs/file.txt")

            assert content == b"content"


# ===========================================================================
# BUG DETECTION — tests that expose real bugs in client.py
# ===========================================================================


class TestUploadDuplicateFilenames:
    """Regression: upload_files must auto-rename duplicate basenames.

    Previously it silently overwrote the first file with the second,
    then reported both in the response while only one existed on disk.
    Now duplicates are renamed (data.txt → data_1.txt) and the response
    includes original_filename so the agent / caller can see what happened.
    """

    @pytest.mark.parametrize("companion,existing", [(False, False), (False, True), (True, False)])
    def test_rejects_substituted_upload_copy(self, client, tmp_path, monkeypatch, companion, existing):
        from support.symlinks import symlink_or_skip

        from deerflow.uploads import manager

        uploads = tmp_path / "uploads"
        uploads.mkdir()
        source = tmp_path / ("notes.pdf" if companion else "notes.txt")
        source.write_bytes(b"original upload")
        if existing:
            (uploads / source.name).write_bytes(b"previous upload")
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"private test fixture")
        real_copy = manager.shutil.copyfileobj
        copy_count = 0

        def copy_and_swap(src, dst):
            nonlocal copy_count
            real_copy(src, dst)
            staging = next(uploads.glob(".upload-*.part"), None)
            if staging is None:
                # Source capture happens outside uploads, before staging.
                return
            copy_count += 1
            if copy_count == (2 if companion else 1):
                try:
                    staging.unlink()
                except PermissionError:
                    if os.name == "nt":
                        pytest.skip("host prevents replacing an open staging file")
                    raise
                symlink_or_skip(staging, outside)

        async def fake_convert(path, output_path=None):
            output_path.write_bytes(b"converted content")
            return output_path

        monkeypatch.setattr(manager.shutil, "copyfileobj", copy_and_swap)
        with (
            patch("deerflow.client.ensure_uploads_dir", return_value=uploads),
            patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
            patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
        ):
            result = client.upload_files("t-dup", [source])

        assert outside.read_bytes() == b"private test fixture"
        assert outside.stat().st_nlink == 1
        assert not list(uploads.glob(".upload-*.part"))
        if companion:
            assert copy_count == 2
            assert result["success"] is True
            assert (uploads / "notes.pdf").read_bytes() == b"original upload"
            assert "markdown_file" not in result["files"][0]
            assert not os.path.lexists(uploads / "notes.md")
        else:
            assert copy_count == 1
            assert result["success"] is False
            assert result["files"] == []
            assert result["skipped_files"] == ["notes.txt"]
            if existing:
                assert (uploads / source.name).read_bytes() == b"previous upload"
            else:
                assert not os.path.lexists(uploads / "notes.txt")

    @pytest.mark.parametrize("count", [2, 3])
    @pytest.mark.parametrize("suffix", [".txt", ".pdf"])
    def test_concurrent_uploads_claim_distinct_names(self, client, tmp_path, count, suffix):
        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        sources = []
        for index in range(count):
            directory = tmp_path / str(index)
            directory.mkdir()
            source = directory / f"data{suffix}"
            source.write_bytes(f"payload-{index}".encode())
            sources.append(source)

        all_ready = threading.Barrier(count)
        source_names = set(sources)
        opened_sources = set()
        opened_lock = threading.Lock()
        real_open = open

        def synchronized_open(file, mode="r", *args, **kwargs):
            fh = real_open(file, mode, *args, **kwargs)
            wait = False
            if mode == "rb" and isinstance(file, (str, os.PathLike)) and Path(file) in source_names:
                with opened_lock:
                    if Path(file) not in opened_sources:
                        opened_sources.add(Path(file))
                        wait = True
            if wait:
                # All callers reach the real copy before any publishes its name.
                try:
                    all_ready.wait(timeout=15)
                except BaseException:
                    fh.close()
                    raise
            return fh

        async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
            assert output_path is not None
            output_path.write_bytes(path.read_bytes())
            return output_path

        with (
            patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
            patch("builtins.open", side_effect=synchronized_open),
            patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf"}),
            patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
        ):
            with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
                futures = [pool.submit(client.upload_files, "t-dup", [source]) for source in sources]
                results = [future.result(timeout=30) for future in futures]

        files = [result["files"][0] for result in results]
        names = {file["filename"] for file in files}
        assert names == {f"data{suffix}", *(f"data_{index}{suffix}" for index in range(1, count))}
        for source, result, file in zip(sources, results, files, strict=True):
            assert result["success"] is True
            assert (uploads_dir / file["filename"]).read_bytes() == source.read_bytes()
            if file["filename"] != source.name:
                assert file["original_filename"] == source.name
            if suffix == ".pdf":
                from deerflow.uploads.companions import resolve_companion

                assert (uploads_dir / file["markdown_file"]).read_bytes() == source.read_bytes()
                assert resolve_companion(uploads_dir / file["filename"]) == uploads_dir / file["markdown_file"]
        assert len(list(uploads_dir.iterdir())) == count * (2 if suffix == ".pdf" else 1)

    def test_concurrent_same_stem_companions_remain_owned(self, client, tmp_path):
        from deerflow.uploads.companions import resolve_companion

        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        sources = [tmp_path / "report.pdf", tmp_path / "report.docx"]
        for index, source in enumerate(sources):
            source.write_bytes(f"document-{index}".encode())
        both_converting = threading.Barrier(2)

        async def fake_convert(path: Path, output_path: Path | None = None) -> Path:
            assert output_path is not None
            output_path.write_bytes(path.read_bytes())
            both_converting.wait(timeout=15)
            return output_path

        with (
            patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir),
            patch("deerflow.utils.file_conversion.CONVERTIBLE_EXTENSIONS", {".pdf", ".docx"}),
            patch("deerflow.utils.file_conversion.convert_file_to_markdown", side_effect=fake_convert),
        ):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(client.upload_files, "t-dup", [source]) for source in sources]
                results = [future.result(timeout=30) for future in futures]

        files = [result["files"][0] for result in results]
        assert {file["markdown_file"] for file in files} == {"report.md", "report_1.md"}
        for source, file in zip(sources, files, strict=True):
            assert file["filename"] == source.name
            companion = resolve_companion(uploads_dir / source.name)
            assert companion == uploads_dir / file["markdown_file"]
            assert companion.read_bytes() == source.read_bytes()
        assert len(list(uploads_dir.iterdir())) == 4

    @pytest.mark.parametrize("occupied", [None, "directory", "symlink"])
    def test_sequential_upload_preserves_existing_file_and_reports_claimed_name(self, client, tmp_path, occupied):
        from support.symlinks import symlink_or_skip

        uploads_dir = tmp_path / "uploads"
        uploads_dir.mkdir()
        first = tmp_path / "first" / "data.txt"
        second = tmp_path / "second" / "data.txt"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_bytes(b"first")
        second.write_bytes(b"second")

        with patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
            client.upload_files("t-dup", [first])
            suffix = uploads_dir / "data_1.txt"
            if occupied == "directory":
                suffix.mkdir()
            elif occupied == "symlink":
                symlink_or_skip(suffix, uploads_dir / "data.txt")
            result = client.upload_files("t-dup", [second])

        assert result["success"]
        expected = "data_2.txt" if occupied else "data_1.txt"
        info = result["files"][0]
        assert info["filename"] == expected
        assert info["original_filename"] == "data.txt"
        assert info["virtual_path"] == f"/mnt/user-data/uploads/{expected}"
        assert info["artifact_url"].endswith(f"/uploads/{expected}")
        assert (uploads_dir / "data.txt").read_bytes() == b"first"
        assert (uploads_dir / expected).read_bytes() == b"second"
        assert len(list(uploads_dir.iterdir())) == (3 if occupied else 2)

    def test_batch_avoids_case_variants_of_previous_uploads(self, client, tmp_path):
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        (uploads / "Report.txt").write_bytes(b"first")
        second = tmp_path / "report.txt"
        third = tmp_path / "other" / "REPORT.txt"
        third.parent.mkdir()
        second.write_bytes(b"second")
        third.write_bytes(b"third")

        with patch("deerflow.client.ensure_uploads_dir", return_value=uploads):
            result = client.upload_files("t-dup", [second, third])

        assert [f["filename"] for f in result["files"]] == ["report_1.txt", "REPORT_2.txt"]
        assert [f["original_filename"] for f in result["files"]] == ["report.txt", "REPORT.txt"]
        assert {p.name: p.read_bytes() for p in uploads.iterdir()} == {"Report.txt": b"first", "report_1.txt": b"second", "REPORT_2.txt": b"third"}

    def test_duplicate_filenames_auto_renamed(self, client):
        """Two files with same basename → second gets _1 suffix."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            dir_a = tmp_path / "a"
            dir_b = tmp_path / "b"
            dir_a.mkdir()
            dir_b.mkdir()
            (dir_a / "data.txt").write_text("version A")
            (dir_b / "data.txt").write_text("version B")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files("t-dup", [dir_a / "data.txt", dir_b / "data.txt"])

            assert result["success"] is True
            assert len(result["files"]) == 2

            # Both files exist on disk with distinct names.
            disk_files = sorted(p.name for p in uploads_dir.iterdir())
            assert disk_files == ["data.txt", "data_1.txt"]

            # First keeps original name, second is renamed.
            assert result["files"][0]["filename"] == "data.txt"
            assert "original_filename" not in result["files"][0]

            assert result["files"][1]["filename"] == "data_1.txt"
            assert result["files"][1]["original_filename"] == "data.txt"

            # Content preserved correctly.
            assert (uploads_dir / "data.txt").read_text() == "version A"
            assert (uploads_dir / "data_1.txt").read_text() == "version B"

    def test_triple_duplicate_increments_counter(self, client):
        """Three files with same basename → _1, _2 suffixes."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            for name in ["x", "y", "z"]:
                d = tmp_path / name
                d.mkdir()
                (d / "report.csv").write_text(f"from {name}")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files(
                    "t-triple",
                    [tmp_path / "x" / "report.csv", tmp_path / "y" / "report.csv", tmp_path / "z" / "report.csv"],
                )

            filenames = [f["filename"] for f in result["files"]]
            assert filenames == ["report.csv", "report_1.csv", "report_2.csv"]
            assert len(list(uploads_dir.iterdir())) == 3

    def test_different_filenames_no_rename(self, client):
        """Non-duplicate filenames upload normally without rename."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            uploads_dir = tmp_path / "uploads"
            uploads_dir.mkdir()

            (tmp_path / "a.txt").write_text("aaa")
            (tmp_path / "b.txt").write_text("bbb")

            with patch("deerflow.client.get_uploads_dir", return_value=uploads_dir), patch("deerflow.client.ensure_uploads_dir", return_value=uploads_dir):
                result = client.upload_files("t-ok", [tmp_path / "a.txt", tmp_path / "b.txt"])

            assert result["success"] is True
            assert len(result["files"]) == 2
            assert all("original_filename" not in f for f in result["files"])
            assert len(list(uploads_dir.iterdir())) == 2


class TestBugArtifactPrefixMatchTooLoose:
    """Regression: get_artifact must reject paths like ``mnt/user-data-evil/...``.

    Previously ``startswith("mnt/user-data")`` matched ``"mnt/user-data-evil"``
    because it was a string prefix, not a path-segment check.
    """

    def test_non_canonical_prefix_rejected(self, client):
        """Paths that share a string prefix but differ at segment boundary are rejected."""
        with pytest.raises(ValueError, match="must start with"):
            client.get_artifact("t1", "mnt/user-data-evil/secret.txt")

    def test_exact_prefix_without_subpath_accepted(self, client):
        """Bare 'mnt/user-data' is accepted (will later fail as directory, not at prefix)."""
        from deerflow.runtime.user_context import get_effective_user_id

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(base_dir=tmp)
            user_id = get_effective_user_id()
            paths.sandbox_outputs_dir("t1", user_id=user_id).mkdir(parents=True)

            with patch("deerflow.client.get_paths", return_value=paths):
                # Accepted at prefix check, but fails because it's a directory.
                with pytest.raises(ValueError, match="not a file"):
                    client.get_artifact("t1", "mnt/user-data")


class TestBugListUploadsDeadCode:
    """Regression: list_uploads works even when called on a fresh thread
    (directory does not exist yet — returns empty without creating it).
    """

    def test_list_uploads_on_fresh_thread(self, client):
        """list_uploads on a thread that never had uploads returns empty list."""
        with tempfile.TemporaryDirectory() as tmp:
            non_existent = Path(tmp) / "does-not-exist" / "uploads"
            assert not non_existent.exists()

            mock_paths = MagicMock()
            mock_paths.sandbox_uploads_dir.return_value = non_existent

            with patch("deerflow.uploads.manager.get_paths", return_value=mock_paths):
                result = client.list_uploads("thread-fresh")

            # Read path should NOT create the directory
            assert not non_existent.exists()
            assert result == {"files": [], "count": 0}


class TestBugAgentInvalidationInconsistency:
    """Regression: update_skill and update_mcp_config must reset both
    _agent_cache, just like reset_agent() does.
    """

    def test_update_mcp_resets_config_key(self, client):
        """After update_mcp_config, _agent_cache is None."""
        client._agent_cache = _CachedAgent(("model", True, False, False), MagicMock(), None)

        current_config = ExtensionsConfig()
        reloaded = ExtensionsConfig()

        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "ext.json"
            config_file.write_text("{}")

            with (
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=current_config),
                patch("deerflow.client.reload_extensions_config", return_value=reloaded),
            ):
                client.update_mcp_config({})

        assert client._agent_cache is None

    def test_update_skill_resets_config_key(self, client):
        """After update_skill, _agent_cache is None."""
        client._agent_cache = _CachedAgent(("model", True, False, False), MagicMock(), None)

        skill = MagicMock()
        skill.name = "s1"
        updated = MagicMock()
        updated.name = "s1"
        updated.description = "d"
        updated.license = "MIT"
        updated.category = "c"
        updated.enabled = False

        ext_config = MagicMock()
        ext_config.mcp_servers = {}
        ext_config.skills = {}

        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "ext.json"
            config_file.write_text("{}")

            with (
                patch("deerflow.skills.storage.local_skill_storage.LocalSkillStorage.load_skills", side_effect=[[skill], [updated]]),
                patch("deerflow.client.ExtensionsConfig.resolve_config_path", return_value=config_file),
                patch("deerflow.client.get_extensions_config", return_value=ext_config),
                patch("deerflow.client.reload_extensions_config"),
            ):
                client.update_skill("s1", enabled=False)

        assert client._agent_cache is None
