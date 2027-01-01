"""Tests for the IM channel system (MessageBus, ChannelManager, channel adapters)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.channels.base import Channel
from app.channels.dedupe_store import MemoryInboundDedupeStore
from app.channels.message_bus import (
    PENDING_CLARIFICATION_METADATA_KEY,
    InboundMessage,
    InboundMessageType,
    MessageBus,
    OutboundMessage,
    ResolvedAttachment,
)
from app.channels.store import JsonChannelStore
from deerflow.skills.types import Skill, SkillCategory


def test_known_channel_command_detection_only_matches_control_commands():
    from app.channels.commands import is_known_channel_command

    assert is_known_channel_command("/new")
    assert is_known_channel_command("/agent list")
    assert is_known_channel_command("/HELP now")
    assert not is_known_channel_command("/mnt/user-data/uploads/report.pdf")
    assert not is_known_channel_command("/data-analysis analyze uploads/foo.csv")
    assert not is_known_channel_command(" /new")


def test_model_command_is_a_known_channel_command():
    from app.channels.commands import KNOWN_CHANNEL_COMMANDS, is_known_channel_command

    assert "/model" in KNOWN_CHANNEL_COMMANDS
    assert is_known_channel_command("/model gpt-4")
    assert is_known_channel_command("/MODEL")
    # Prefix collisions must not classify as the /model command.
    assert not is_known_channel_command("/modeling stuff")


@pytest.mark.parametrize(
    ("text", "is_command"),
    [
        ("/task start Write a report", True),
        ("/task START Write a report", True),
        ("/TASK start", True),
        ("/task   start\nline2", True),
        ("/task", False),
        ("/task Summarize the meeting notes", False),
        ("/task starting now", False),
        (" /task start x", False),
        ("/tasks start x", False),
    ],
)
def test_feishu_task_command_requires_exact_start_subcommand(text, is_command):
    from app.channels.commands import is_feishu_task_command

    assert is_feishu_task_command(text) is is_command


def test_strip_leading_mentions_only_drops_flush_leading_mentions():
    from app.channels.commands import is_known_channel_command, strip_leading_mentions

    assert strip_leading_mentions("@bot /goal") == "/goal"
    assert strip_leading_mentions("@_user_1 /goal ship") == "/goal ship"
    assert strip_leading_mentions("<@U1> /status") == "/status"
    assert strip_leading_mentions("@bot @_user_2 /help") == "/help"
    assert strip_leading_mentions("@bot") == ""
    assert strip_leading_mentions("") == ""
    # No leading mention -> unchanged, including the leading-space non-command case.
    assert strip_leading_mentions("/goal") == "/goal"
    assert strip_leading_mentions(" /new") == " /new"
    assert strip_leading_mentions("hello /goal") == "hello /goal"
    # The shared classifier is deliberately NOT changed to strip mentions: Slack
    # relies on it keeping a leading non-bot mention as chat (see Slack tests), so
    # mention handling lives in the adapters, not here.
    assert not is_known_channel_command("@bot /goal")


@pytest.mark.parametrize("mode", ["interactive", "autonomous", "webhook", "scheduled"])
def test_channel_policy_explicit_interaction_mode_overrides_legacy_flag(tmp_path, mode):
    from app.channels.manager import ChannelManager
    from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

    channel_name = "policy-explicit-interactive"
    previous = CHANNEL_RUN_POLICY.get(channel_name)
    CHANNEL_RUN_POLICY[channel_name] = ChannelRunPolicy(is_interactive=False, interaction_mode=mode)
    try:
        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=tmp_path / "store.json"))
        msg = InboundMessage(channel_name=channel_name, chat_id="chat", user_id="user", text="hello")
        context: dict[str, object] = {}
        asyncio.run(manager._apply_channel_policy(msg, context))
        from app.gateway.services import merge_run_context_overrides
        from deerflow.agents.interaction_policy import resolve_run_interaction_policy

        config = {}
        merge_run_context_overrides(config, context, internal=True)
        assert resolve_run_interaction_policy(config).mode.value == mode
        assert context["interaction_mode"] == mode
        if mode == "interactive":
            assert "disable_clarification" not in context
        else:
            assert context["disable_clarification"] is True
    finally:
        if previous is None:
            CHANNEL_RUN_POLICY.pop(channel_name, None)
        else:
            CHANNEL_RUN_POLICY[channel_name] = previous


def test_channel_policy_legacy_noninteractive_remains_supported(tmp_path):
    from app.channels.manager import ChannelManager
    from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

    channel_name = "policy-legacy-noninteractive"
    previous = CHANNEL_RUN_POLICY.get(channel_name)
    CHANNEL_RUN_POLICY[channel_name] = ChannelRunPolicy(is_interactive=False)
    try:
        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=tmp_path / "store.json"))
        msg = InboundMessage(channel_name=channel_name, chat_id="chat", user_id="user", text="hello")
        context: dict[str, object] = {}
        asyncio.run(manager._apply_channel_policy(msg, context))
        assert context["disable_clarification"] is True
        assert "interaction_mode" not in context
    finally:
        if previous is None:
            CHANNEL_RUN_POLICY.pop(channel_name, None)
        else:
            CHANNEL_RUN_POLICY[channel_name] = previous


def _make_channel_skill(tmp_path: Path, name: str, *, enabled: bool = True) -> Skill:
    skill_dir = tmp_path / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(f"# {name}\n", encoding="utf-8")
    return Skill(
        name=name,
        description=f"Description for {name}",
        license="MIT",
        skill_dir=skill_dir,
        skill_file=skill_file,
        relative_path=Path(name),
        category=SkillCategory.CUSTOM,
        enabled=enabled,
    )


def _make_channel_skill_storage(skills: list[Skill]):
    return SimpleNamespace(
        load_skills=lambda *, enabled_only: [skill for skill in skills if skill.enabled] if enabled_only else skills,
        get_container_root=lambda: "/mnt/skills",
    )


def _run(coro):
    """Run an async coroutine synchronously."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _wait_for(condition, *, timeout=5.0, interval=0.05):
    """Poll *condition* until it returns True, or raise after *timeout* seconds."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        await asyncio.sleep(interval)
    raise TimeoutError(f"Condition not met within {timeout}s")


# ---------------------------------------------------------------------------
# MessageBus tests
# ---------------------------------------------------------------------------


class TestMessageBus:
    def test_coordination_tasks_are_disabled_by_default(self):
        assert MessageBus().coordination_tasks_enabled is False

    def test_publish_and_get_inbound(self):
        bus = MessageBus()

        async def go():
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="hello",
            )
            await bus.publish_inbound(msg)
            result = await bus.get_inbound()
            assert result.text == "hello"
            assert result.channel_name == "test"
            assert result.chat_id == "chat1"

        _run(go())

    def test_inbound_queue_is_fifo(self):
        bus = MessageBus()

        async def go():
            for i in range(3):
                await bus.publish_inbound(InboundMessage(channel_name="test", chat_id="c", user_id="u", text=f"msg{i}"))
            for i in range(3):
                msg = await bus.get_inbound()
                assert msg.text == f"msg{i}"

        _run(go())

    def test_outbound_callback(self):
        bus = MessageBus()
        received = []

        async def callback(msg):
            received.append(msg)

        async def go():
            bus.subscribe_outbound(callback)
            out = OutboundMessage(channel_name="test", chat_id="c1", thread_id="t1", text="reply")
            await bus.publish_outbound(out)
            assert len(received) == 1
            assert received[0].text == "reply"

        _run(go())

    def test_unsubscribe_outbound(self):
        bus = MessageBus()
        received = []

        async def callback(msg):
            received.append(msg)

        async def go():
            bus.subscribe_outbound(callback)
            bus.unsubscribe_outbound(callback)
            out = OutboundMessage(channel_name="test", chat_id="c1", thread_id="t1", text="reply")
            await bus.publish_outbound(out)
            assert len(received) == 0

        _run(go())

    def test_unsubscribe_outbound_removes_fresh_bound_method_reference(self):
        bus = MessageBus()
        received = []

        class Handler:
            async def callback(self, msg):
                received.append((self, msg))

        handler = Handler()
        other_handler = Handler()

        async def go():
            bus.subscribe_outbound(handler.callback)
            bus.subscribe_outbound(other_handler.callback)
            bus.unsubscribe_outbound(handler.callback)
            out = OutboundMessage(channel_name="test", chat_id="c1", thread_id="t1", text="reply")
            await bus.publish_outbound(out)
            assert received == [(other_handler, out)]

        _run(go())

    def test_outbound_error_does_not_crash(self):
        bus = MessageBus()

        async def bad_callback(msg):
            raise ValueError("boom")

        received = []

        async def good_callback(msg):
            received.append(msg)

        async def go():
            bus.subscribe_outbound(bad_callback)
            bus.subscribe_outbound(good_callback)
            out = OutboundMessage(channel_name="test", chat_id="c1", thread_id="t1", text="reply")
            await bus.publish_outbound(out)
            assert len(received) == 1

        _run(go())

    def test_inbound_message_defaults(self):
        msg = InboundMessage(channel_name="test", chat_id="c", user_id="u", text="hi")
        assert msg.msg_type == InboundMessageType.CHAT
        assert msg.thread_ts is None
        assert msg.files == []
        assert msg.metadata == {}
        assert msg.created_at > 0

    def test_outbound_message_defaults(self):
        msg = OutboundMessage(channel_name="test", chat_id="c", thread_id="t", text="hi")
        assert msg.artifacts == []
        assert msg.is_final is True
        assert msg.thread_ts is None
        assert msg.metadata == {}


# ---------------------------------------------------------------------------
# Channel base class tests
# ---------------------------------------------------------------------------


class DummyChannel(Channel):
    """Concrete test implementation of Channel."""

    def __init__(self, bus, config=None):
        super().__init__(name="dummy", bus=bus, config=config or {})
        self.sent_messages: list[OutboundMessage] = []
        self._running = False

    async def start(self):
        self._running = True
        self.bus.subscribe_outbound(self._on_outbound)

    async def stop(self):
        self._running = False
        self.bus.unsubscribe_outbound(self._on_outbound)

    async def send(self, msg: OutboundMessage):
        self.sent_messages.append(msg)


class TestChannelBase:
    def test_make_inbound(self):
        bus = MessageBus()
        ch = DummyChannel(bus)
        msg = ch._make_inbound(
            chat_id="c1",
            user_id="u1",
            text="hello",
            msg_type=InboundMessageType.COMMAND,
        )
        assert msg.channel_name == "dummy"
        assert msg.chat_id == "c1"
        assert msg.text == "hello"
        assert msg.msg_type == InboundMessageType.COMMAND

    def test_on_outbound_routes_to_channel(self):
        bus = MessageBus()
        ch = DummyChannel(bus)

        async def go():
            await ch.start()
            msg = OutboundMessage(channel_name="dummy", chat_id="c1", thread_id="t1", text="hi")
            await bus.publish_outbound(msg)
            assert len(ch.sent_messages) == 1

        _run(go())

    def test_on_outbound_ignores_other_channels(self):
        bus = MessageBus()
        ch = DummyChannel(bus)

        async def go():
            await ch.start()
            msg = OutboundMessage(channel_name="other", chat_id="c1", thread_id="t1", text="hi")
            await bus.publish_outbound(msg)
            assert len(ch.sent_messages) == 0

        _run(go())

    def test_send_with_retry_retries_until_success(self, monkeypatch):
        bus = MessageBus()
        ch = DummyChannel(bus)
        attempts = 0
        sleep = AsyncMock()
        monkeypatch.setattr("app.channels.base.asyncio.sleep", sleep)

        async def flaky_send():
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise RuntimeError(f"failure {attempts}")
            return "sent"

        result = _run(ch._send_with_retry(flaky_send, max_retries=3, log_prefix="[Dummy]"))

        assert result == "sent"
        assert attempts == 3
        assert [call.args[0] for call in sleep.await_args_list] == [1, 2]

    def test_log_future_error_handles_cancelled_future(self, caplog):
        bus = MessageBus()
        ch = DummyChannel(bus)
        fut = Future()
        fut.cancel()

        with caplog.at_level(logging.ERROR):
            ch._log_future_error(fut, "prepare_inbound", "m1")

        assert "prepare_inbound" not in caplog.text

    def test_log_future_error_surfaces_future_exception(self, caplog):
        bus = MessageBus()
        ch = DummyChannel(bus)
        fut = Future()
        fut.set_exception(RuntimeError("boom"))

        with caplog.at_level(logging.ERROR):
            ch._log_future_error(fut, "prepare_inbound", "m1")

        assert "prepare_inbound failed for msg_id=m1: boom" in caplog.text

    def test_channel_capabilities_match_channel_defaults(self):
        from app.channels.buzz import BuzzChannel
        from app.channels.catalog import CHANNEL_DEFINITIONS
        from app.channels.dingtalk import DingTalkChannel
        from app.channels.discord import DiscordChannel
        from app.channels.feishu import FeishuChannel
        from app.channels.github import GitHubChannel
        from app.channels.qq import QQChannel
        from app.channels.slack import SlackChannel
        from app.channels.telegram import TelegramChannel
        from app.channels.wechat import WechatChannel
        from app.channels.wecom import WeComChannel

        bus = MessageBus()
        defaults = {
            "buzz": BuzzChannel(bus=bus, config={"relay_url": "wss://buzz.example.com"}).supports_streaming,
            "dingtalk": DingTalkChannel(bus=bus, config={}).supports_streaming,
            "discord": DiscordChannel(bus=bus, config={}).supports_streaming,
            "feishu": FeishuChannel(bus=bus, config={}).supports_streaming,
            "github": GitHubChannel(bus=bus, config={}).supports_streaming,
            "qq": QQChannel(bus=bus, config={}).supports_streaming,
            "slack": SlackChannel(bus=bus, config={}).supports_streaming,
            "telegram": TelegramChannel(bus=bus, config={}).supports_streaming,
            "wechat": WechatChannel(bus=bus, config={}).supports_streaming,
            "wecom": WeComChannel(bus=bus, config={}).supports_streaming,
        }

        assert {name: definition.supports_streaming for name, definition in CHANNEL_DEFINITIONS.items()} == defaults


# ---------------------------------------------------------------------------
# _extract_response_text tests
# ---------------------------------------------------------------------------


class TestExtractResponseText:
    def test_string_content(self):
        from app.channels.manager import _extract_response_text

        result = {"messages": [{"type": "ai", "content": "hello"}]}
        assert _extract_response_text(result) == "hello"

    def test_list_content_blocks(self):
        from app.channels.manager import _extract_response_text

        result = {"messages": [{"type": "ai", "content": [{"type": "text", "text": "hello"}, {"type": "text", "text": " world"}]}]}
        assert _extract_response_text(result) == "hello world"

    def test_picks_last_ai_message(self):
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "ai", "content": "first"},
                {"type": "human", "content": "question"},
                {"type": "ai", "content": "second"},
            ]
        }
        assert _extract_response_text(result) == "second"

    def test_empty_messages(self):
        from app.channels.manager import _extract_response_text

        assert _extract_response_text({"messages": []}) == ""

    def test_no_ai_messages(self):
        from app.channels.manager import _extract_response_text

        result = {"messages": [{"type": "human", "content": "hi"}]}
        assert _extract_response_text(result) == ""

    def test_list_result(self):
        from app.channels.manager import _extract_response_text

        result = [{"type": "ai", "content": "from list"}]
        assert _extract_response_text(result) == "from list"

    def test_skips_empty_ai_content(self):
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "ai", "content": ""},
                {"type": "ai", "content": "actual response"},
            ]
        }
        assert _extract_response_text(result) == "actual response"

    def test_clarification_tool_message(self):
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "human", "content": "健身"},
                {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {"question": "您想了解哪方面？"}}]},
                {"type": "tool", "name": "ask_clarification", "content": "您想了解哪方面？"},
            ]
        }
        assert _extract_response_text(result) == "您想了解哪方面？"

    def test_clarification_over_empty_ai(self):
        """When AI content is empty but ask_clarification tool message exists, use the tool message."""
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "ai", "content": ""},
                {"type": "tool", "name": "ask_clarification", "content": "Could you clarify?"},
            ]
        }
        assert _extract_response_text(result) == "Could you clarify?"

    def test_does_not_leak_previous_turn_text(self):
        """When current turn AI has no text (only tool calls), do not return previous turn's text."""
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "human", "content": "hello"},
                {"type": "ai", "content": "Hi there!"},
                {"type": "human", "content": "export data"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/data.csv"]}}],
                },
                {"type": "tool", "name": "present_files", "content": "ok"},
            ]
        }
        # Should return "" (no text in current turn), NOT "Hi there!" from previous turn
        assert _extract_response_text(result) == ""

    def test_ignores_hidden_human_control_messages(self):
        """Hidden control messages should not terminate current-turn response extraction."""
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "human", "content": "plan this"},
                {"type": "ai", "content": "Here is the plan."},
                {
                    "type": "human",
                    "name": "todo_reminder",
                    "content": "keep todos updated",
                    "additional_kwargs": {"hide_from_ui": True},
                },
            ]
        }

        assert _extract_response_text(result) == "Here is the plan."


class TestClarificationDetection:
    def test_final_clarification_tool_message_is_pending(self):
        from app.channels.manager import _has_current_turn_clarification

        result = {
            "messages": [
                {"type": "human", "content": "deploy"},
                {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {}}]},
                {"type": "tool", "name": "ask_clarification", "content": "Which environment?"},
            ]
        }
        assert _has_current_turn_clarification(result) is True

    def test_clarification_followed_by_regular_ai_is_not_pending(self):
        from app.channels.manager import _has_current_turn_clarification

        result = {
            "messages": [
                {"type": "human", "content": "deploy"},
                {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {}}]},
                {"type": "tool", "name": "ask_clarification", "content": "Which environment?"},
                {"type": "ai", "content": "I will continue without pending clarification."},
            ]
        }
        assert _has_current_turn_clarification(result) is False

    def test_previous_turn_clarification_does_not_mark_current_turn(self):
        from app.channels.manager import _has_current_turn_clarification

        result = {
            "messages": [
                {"type": "human", "content": "deploy"},
                {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {}}]},
                {"type": "tool", "name": "ask_clarification", "content": "Which environment?"},
                {"type": "human", "content": "prod"},
                {"type": "ai", "content": "Deploying to prod."},
            ]
        }
        assert _has_current_turn_clarification(result) is False


# ---------------------------------------------------------------------------
# ChannelManager tests
# ---------------------------------------------------------------------------


def _make_mock_langgraph_client(thread_id="test-thread-123", run_result=None):
    """Create a mock langgraph_sdk async client."""
    mock_client = MagicMock()

    # threads.create() returns a Thread-like dict
    mock_client.threads.create = AsyncMock(return_value={"thread_id": thread_id})
    mock_client.threads.update = AsyncMock(return_value={"thread_id": thread_id})

    # threads.get() returns thread info (succeeds by default)
    mock_client.threads.get = AsyncMock(return_value={"thread_id": thread_id})

    # runs.wait() returns the final state with messages
    if run_result is None:
        run_result = {
            "messages": [
                {"type": "human", "content": "hi"},
                {"type": "ai", "content": "Hello from agent!"},
            ]
        }
    mock_client.runs.wait = AsyncMock(return_value=run_result)

    return mock_client


def _mock_gateway_models(monkeypatch, model_names):
    """Route GET /api/models through a stubbed httpx client returning *model_names*."""

    class MockResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"models": [{"name": name} for name in model_names]}

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url, **kwargs):
            return MockResponse()

    monkeypatch.setattr("app.channels.manager.httpx.AsyncClient", MockAsyncClient)


def _make_allowlist_exc(model: str):
    """Build the 400 admission error a stale model selection produces."""
    import httpx
    from langgraph_sdk.errors import BadRequestError

    request = httpx.Request("POST", "http://gateway/api/runs")
    response = httpx.Response(400, request=request)
    return BadRequestError(
        f"Model {model!r} is not in the configured model allowlist",
        response=response,
        body={"detail": f"Model {model!r} is not in the configured model allowlist"},
    )


async def _make_channel_connection_repo(tmp_path: Path):
    from deerflow.persistence.channel_connections import ChannelConnectionRepository, ChannelCredentialCipher
    from deerflow.persistence.engine import get_session_factory, init_engine

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'channel-connections.db'}", sqlite_dir=str(tmp_path))
    return ChannelConnectionRepository(
        get_session_factory(),
        cipher=ChannelCredentialCipher.from_key("test-channel-key"),
    )


def _make_stream_part(event: str, data):
    return SimpleNamespace(event=event, data=data)


def _ok_stream_events():
    """Minimal successful streaming run: one text chunk plus a final values frame."""
    return [
        _make_stream_part(
            "messages-tuple",
            [{"id": "ai-1", "content": "Hello", "type": "AIMessageChunk"}, {"langgraph_node": "agent"}],
        ),
        _make_stream_part(
            "values",
            {"messages": [{"type": "human", "content": "hi"}, {"type": "ai", "content": "Hello"}], "artifacts": []},
        ),
    ]


def _make_async_iterator(items):
    async def iterator():
        for item in items:
            yield item

    return iterator()


def _make_channel_manager(tmp_path):
    from app.channels.manager import ChannelManager

    bus = MessageBus()
    store = JsonChannelStore(path=tmp_path / "store.json")
    return bus, store, ChannelManager(bus=bus, store=store)


async def _replay_channel_sse(tmp_path, monkeypatch, frames, *, finish="end"):
    from langgraph_sdk.client import LangGraphClient

    from app.gateway.services import format_sse

    monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0)
    bus, _, manager = _make_channel_manager(tmp_path)
    outbound = []
    waiting = asyncio.Event()

    async def capture(message):
        outbound.append((message.text, message.is_final))

    async def body():
        for frame in frames:
            yield frame.encode()
        if finish == "end":
            yield format_sse("end", None).encode()
        elif finish == "cancel":
            waiting.set()
            await asyncio.Event().wait()

    def stream(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    bus.subscribe_outbound(capture)
    inbound = InboundMessage(channel_name="feishu", chat_id="chat-1", user_id="user-1", text="Hello")
    async with httpx.AsyncClient(transport=httpx.MockTransport(stream), base_url="http://test/api") as http:
        chat = manager._handle_streaming_chat(LangGraphClient(http), inbound, "thread-1", "lead_agent", {}, {}, {"role": "user", "content": inbound.text})
        if finish == "cancel":
            task = asyncio.create_task(chat)
            try:
                await asyncio.wait_for(waiting.wait(), 5)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            await chat
    return outbound


class TestChannelManager:
    def test_get_client_includes_csrf_header_and_cookie(self):
        from app.channels.manager import ChannelManager

        bus = MessageBus()
        store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
        # An external Gateway keeps langgraph_sdk.get_client(); loopback hosts
        # build a trust_env=False client and are covered by the run-client tests.
        manager = ChannelManager(bus=bus, store=store, langgraph_url="http://gateway.example.com/api")

        with patch("langgraph_sdk.get_client") as get_client:
            get_client.return_value = object()

            manager._get_client()

        get_client.assert_called_once()
        kwargs = get_client.call_args.kwargs
        assert kwargs["url"] == "http://gateway.example.com/api"
        headers = kwargs["headers"]
        csrf_token = headers["X-CSRF-Token"]
        assert csrf_token
        assert headers["Cookie"] == f"csrf_token={csrf_token}"
        assert headers["X-DeerFlow-Internal-Token"]

    def test_concurrent_inbound_for_same_chat_reuses_single_thread(self, tmp_path):
        # Each inbound message is dispatched on its own task, so two messages
        # arriving close together for the same chat can both look up a missing
        # thread before either stores one. Without per-conversation locking they
        # each create a thread and the second store overwrites the first,
        # orphaning a Gateway thread and splitting the conversation. The create
        # path must be serialized so only one thread is created and reused.
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            created_ids: list[str] = []
            first_create_started = asyncio.Event()
            release_create = asyncio.Event()

            async def blocking_create(*, metadata=None, headers=None):
                thread_id = f"thread-{len(created_ids) + 1}"
                created_ids.append(thread_id)
                first_create_started.set()
                # Hold the create open so a second concurrent message has a
                # chance to race in before this one stores its thread_id.
                await release_create.wait()
                return {"thread_id": thread_id}

            mock_client = MagicMock()
            mock_client.threads.create = blocking_create
            manager._client = mock_client

            msg = InboundMessage(channel_name="slack", chat_id="C1", user_id="U1", text="hi")

            task1 = asyncio.create_task(manager._get_or_create_thread(mock_client, msg))
            await first_create_started.wait()
            # task2 should block on the per-conversation lock rather than enter
            # threads.create a second time.
            task2 = asyncio.create_task(manager._get_or_create_thread(mock_client, msg))
            await asyncio.sleep(0)
            release_create.set()

            (tid1, created1), (tid2, created2) = await asyncio.gather(task1, task2)

            assert len(created_ids) == 1
            assert tid1 == tid2 == "thread-1"
            assert created1 is True
            assert created2 is False
            assert await store.get_thread_id("slack", "C1") == "thread-1"

        _run(go())

    @pytest.mark.parametrize("first_exit", ["error", "cancel"])
    def test_thread_create_waiters_keep_one_lock_generation_after_first_aborts(self, first_exit, tmp_path):
        """A queued creator must remain visible after the first creator aborts.

        The first creator used to remove the conversation's lock entry in its
        ``finally`` block even while a second creator was queued on that lock.
        A late third caller could then install a new lock and create a second
        thread concurrently with the queued caller.
        """

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            first_create_started = asyncio.Event()
            release_first_with_error = asyncio.Event()
            second_lookup_started = asyncio.Event()
            second_create_started = asyncio.Event()
            third_lookup_started = asyncio.Event()
            allow_third_lookup = asyncio.Event()
            third_create_started = asyncio.Event()
            release_later_creates = asyncio.Event()
            lookup_counts: dict[str, int] = {}
            create_calls = 0
            active_later_creates = 0
            max_active_later_creates = 0

            async def lookup_thread_id(msg):
                lookup_counts[msg.text] = lookup_counts.get(msg.text, 0) + 1
                if msg.text == "second" and lookup_counts[msg.text] == 1:
                    second_lookup_started.set()
                if msg.text == "third" and lookup_counts[msg.text] == 1:
                    third_lookup_started.set()
                    await allow_third_lookup.wait()
                return None

            async def create_first_thread(_client, _msg):
                nonlocal create_calls, active_later_creates, max_active_later_creates
                create_calls += 1
                call_number = create_calls
                if call_number == 1:
                    first_create_started.set()
                    await release_first_with_error.wait()
                    raise RuntimeError("synthetic first-create failure")

                active_later_creates += 1
                max_active_later_creates = max(max_active_later_creates, active_later_creates)
                if call_number == 2:
                    second_create_started.set()
                else:
                    third_create_started.set()
                try:
                    await release_later_creates.wait()
                finally:
                    active_later_creates -= 1
                return f"thread-{call_number}", True

            manager._lookup_thread_id = lookup_thread_id
            manager._create_first_thread = create_first_thread
            client = MagicMock()
            first_msg = InboundMessage(channel_name="slack", chat_id="C1", user_id="U1", text="first")
            second_msg = InboundMessage(channel_name="slack", chat_id="C1", user_id="U1", text="second")
            third_msg = InboundMessage(channel_name="slack", chat_id="C1", user_id="U1", text="third")

            first = asyncio.create_task(manager._get_or_create_thread(client, first_msg))
            await first_create_started.wait()
            second = asyncio.create_task(manager._get_or_create_thread(client, second_msg))
            await second_lookup_started.wait()

            if first_exit == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                release_first_with_error.set()
                with pytest.raises(RuntimeError, match="synthetic first-create failure"):
                    await first

            await second_create_started.wait()
            third = asyncio.create_task(manager._get_or_create_thread(client, third_msg))
            await third_lookup_started.wait()
            allow_third_lookup.set()
            turn_complete = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(turn_complete.set_result, None)
            await turn_complete

            bypassed_lock_generation = third_create_started.is_set()
            max_active_before_release = max_active_later_creates
            release_later_creates.set()
            await asyncio.gather(second, third)

            assert not bypassed_lock_generation, "late caller bypassed the queued creator through a new lock generation"
            assert max_active_before_release == 1
            assert max_active_later_creates == 1
            assert not manager._thread_create_locks._entries_by_loop

        _run(go())

    def test_fetch_gateway_includes_internal_auth_headers(self, monkeypatch):
        from app.channels.manager import ChannelManager

        class MockResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"facts": [{"text": "a"}]}

        class MockAsyncClient:
            def __init__(self, *args, **kwargs):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def get(self, url, **kwargs):
                calls.append({"url": url, **kwargs})
                return MockResponse()

        calls = []
        monkeypatch.setattr("app.channels.manager.httpx.AsyncClient", MockAsyncClient)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001")

            reply = await manager._fetch_gateway("/api/memory", "memory")

            assert reply == "Memory contains 1 fact(s)."
            assert calls[0]["url"] == "http://gateway:8001/api/memory"
            assert calls[0]["timeout"] == 10
            assert calls[0]["headers"]["X-DeerFlow-Internal-Token"]

        _run(go())

    def test_fetch_gateway_uses_bound_owner_headers(self, monkeypatch):
        from app.channels.manager import ChannelManager
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME

        class MockResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"facts": [{"text": "owner fact"}]}

        class MockAsyncClient:
            def __init__(self, *args, **kwargs):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def get(self, url, **kwargs):
                calls.append({"url": url, **kwargs})
                return MockResponse()

        calls = []
        monkeypatch.setattr("app.channels.manager.httpx.AsyncClient", MockAsyncClient)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001")
            msg = InboundMessage(
                channel_name="slack",
                chat_id="C123",
                user_id="U-platform",
                owner_user_id="deerflow-user-1",
                connection_id="connection-1",
                text="/memory",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._fetch_gateway("/api/memory", "memory", msg=msg)

            assert reply == "Memory contains 1 fact(s)."
            assert calls[0]["headers"][INTERNAL_OWNER_USER_ID_HEADER_NAME] == "deerflow-user-1"

        _run(go())

    def test_handle_chat_calls_channel_receive_file_for_inbound_files(self, monkeypatch, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            modified_msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="with /mnt/user-data/uploads/demo.png",
                files=[{"image_key": "img_1"}],
            )
            mock_channel = MagicMock()
            mock_channel.receive_file = AsyncMock(return_value=modified_msg)
            mock_channel.supports_streaming = False
            mock_service = MagicMock()
            mock_service.get_channel.return_value = mock_channel
            monkeypatch.setattr("app.channels.service.get_channel_service", lambda: mock_service)

            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                owner_user_id="owner-1",
                connection_id="connection-1",
                text="hi [image]",
                files=[{"image_key": "img_1"}],
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_channel.receive_file.assert_awaited_once()
            called_msg, called_thread_id = mock_channel.receive_file.await_args.args
            assert called_msg.text == "hi [image]"
            assert isinstance(called_thread_id, str)
            assert called_thread_id
            assert mock_channel.receive_file.await_args.kwargs["user_id"] == "owner-1"

            mock_client.runs.wait.assert_called_once()
            run_call_args = mock_client.runs.wait.call_args
            assert run_call_args[1]["input"]["messages"][0]["content"] == "with /mnt/user-data/uploads/demo.png"

        _run(go())

    def test_ingest_inbound_files_uses_explicit_owner_bucket(self, tmp_path, monkeypatch):
        from app.channels.manager import INBOUND_FILE_READERS, _ingest_inbound_files
        from deerflow.config.paths import Paths

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.uploads.manager.get_paths", lambda: paths)

        async def read_file(file_info, client):
            del file_info, client
            return b"owner data"

        INBOUND_FILE_READERS["owner-test"] = read_file

        async def go():
            try:
                created = await _ingest_inbound_files(
                    "thread-owner",
                    InboundMessage(
                        channel_name="owner-test",
                        chat_id="C123",
                        user_id="U-platform",
                        text="file",
                        files=[{"filename": "report.txt", "type": "file"}],
                    ),
                    user_id="owner-1",
                )
            finally:
                INBOUND_FILE_READERS.pop("owner-test", None)

            assert created == [
                {
                    "filename": "report.txt",
                    "size": len(b"owner data"),
                    "path": "/mnt/user-data/uploads/report.txt",
                    "is_image": False,
                }
            ]
            assert (paths.sandbox_uploads_dir("thread-owner", user_id="owner-1") / "report.txt").read_bytes() == b"owner data"
            assert not paths.sandbox_uploads_dir("thread-owner").exists()

        _run(go())

    def test_channel_storage_user_id_falls_back_to_platform_user(self, monkeypatch):
        """Unbound auth-enabled channels stage files under the same bucket the run uses.

        ``_resolve_run_params`` runs an unbound msg under ``safe(msg.user_id)``, so
        ``_channel_storage_user_id`` must resolve to the same value instead of
        ``None`` (which would fall back to ``"default"`` in the dispatcher task and
        cross buckets — the agent would read uploads the channel never wrote there).
        """
        from app.channels.manager import _channel_storage_user_id, _safe_user_id_for_run

        # Auth enabled (no auth-disabled owner), unbound (no owner_user_id).
        monkeypatch.setattr("app.channels.manager._auth_disabled_owner_user_id", lambda: None)

        unbound = InboundMessage(channel_name="slack", chat_id="C1", user_id="U-platform", text="hi")
        assert _channel_storage_user_id(unbound) == _safe_user_id_for_run("U-platform")

        bound = InboundMessage(channel_name="slack", chat_id="C1", user_id="U-platform", text="hi", owner_user_id="owner-1")
        assert _channel_storage_user_id(bound) == _safe_user_id_for_run("owner-1")

        anonymous = InboundMessage(channel_name="slack", chat_id="C1", user_id="", text="hi")
        assert _channel_storage_user_id(anonymous) is None

    def test_handle_chat_creates_thread(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                topic_id="topic1",
                thread_ts="msg1",
                connection_id="conn1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            # Thread should be created through Gateway
            mock_client.threads.create.assert_called_once()
            assert mock_client.threads.create.call_args.kwargs["metadata"] == {
                "channel_source": {
                    "type": "im_channel",
                    "provider": "test",
                    "chat_id": "chat1",
                    "topic_id": "topic1",
                    "thread_ts": "msg1",
                    "connection_id": "conn1",
                }
            }

            # Thread ID should be stored
            thread_id = await store.get_thread_id("test", "chat1", topic_id="topic1")
            assert thread_id == "test-thread-123"

            # runs.wait should be called with the thread_id
            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args
            assert call_args[0][0] == "test-thread-123"  # thread_id
            assert call_args[0][1] == "lead_agent"  # assistant_id
            assert call_args[1]["input"]["messages"][0]["content"] == "hi"
            assert call_args[1]["config"]["configurable"]["checkpoint_ns"] == ""
            assert call_args[1]["config"]["configurable"]["thread_id"] == "test-thread-123"

            assert len(outbound_received) == 1
            assert outbound_received[0].text == "Hello from agent!"

        _run(go())

    def test_run_input_message_has_a_unique_id(self, tmp_path):
        """Each run's human message carries its own id.

        The Gateway stores run input as sent, while ``add_messages`` gives an
        id-less message a fresh uuid in the checkpoint. A web client that
        reconnects to a running channel thread rebuilds the input from both
        copies and can only match them by id.
        """

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()
            for text in ("first", "second"):
                await bus.publish_inbound(InboundMessage(channel_name="test", chat_id="chat1", user_id="user1", text=text))
            await _wait_for(lambda: len(outbound_received) >= 2)
            await manager.stop()

            ids = [call.kwargs["input"]["messages"][0].get("id") for call in mock_client.runs.wait.call_args_list]
            assert len(ids) == 2
            assert all(isinstance(message_id, str) and message_id for message_id in ids)
            assert ids[0] != ids[1]

        _run(go())

    def test_run_input_message_id_matches_its_checkpoint_copy(self):
        """The id a channel sends survives run admission into both copies."""
        from langgraph.graph.message import add_messages

        from app.channels.manager import _human_input_message
        from app.gateway.services import _canonical_run_record_input, normalize_input

        raw_input = {"messages": [_human_input_message("hello", original_content="/skill hello")]}
        graph_input = normalize_input(raw_input, trusted_internal=True)

        record = _canonical_run_record_input(raw_input, graph_input)
        checkpoint_messages = add_messages([], graph_input["messages"])

        assert record["messages"][0]["id"] == checkpoint_messages[0].id == raw_input["messages"][0]["id"]

    def test_worker_pool_dedupes_stable_provider_message_id(self, tmp_path):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            manager._client = _make_mock_langgraph_client()
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            def _slack_inbound(message_id: str) -> InboundMessage:
                # Distinct objects per publish, like a real provider redelivery.
                return InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U123",
                    text="sensitive prompt",
                    topic_id="1710000000.000100",
                    metadata={"team_id": "T123", "message_id": message_id},
                )

            # Same stable message_id delivered twice -> processed once.
            await bus.publish_inbound(_slack_inbound("1710000000.000200"))
            await bus.publish_inbound(_slack_inbound("1710000000.000200"))
            await _wait_for(lambda: manager._client.runs.wait.call_count == 1 and len(outbound_received) == 1)
            await asyncio.sleep(0.05)
            assert manager._client.threads.create.call_count == 1
            assert manager._client.runs.wait.call_count == 1
            assert len(outbound_received) == 1

            # Negative control: a *different* message_id must still be processed,
            # so an over-dedupe regression (dropping distinct messages) is caught.
            await bus.publish_inbound(_slack_inbound("1710000000.000999"))
            await _wait_for(lambda: manager._client.runs.wait.call_count == 2 and len(outbound_received) == 2)
            await asyncio.sleep(0.05)
            await manager.stop()

            assert manager._client.runs.wait.call_count == 2
            assert len(outbound_received) == 2

        _run(go())

    def test_inbound_dedupe_key_fails_closed_without_workspace(self):
        """Without a workspace identifier, skip dedupe instead of collapsing workspaces (willem #3)."""
        from app.channels.manager import ChannelManager

        with_workspace = InboundMessage(
            channel_name="slack",
            chat_id="C1",
            user_id="U1",
            text="x",
            metadata={"team_id": "T1", "message_id": "m1"},
        )
        assert ChannelManager._inbound_dedupe_key(with_workspace) == ("slack", "T1", "C1", "m1")

        without_workspace = InboundMessage(
            channel_name="slack",
            chat_id="C1",
            user_id="U1",
            text="x",
            metadata={"message_id": "m1"},
        )
        assert ChannelManager._inbound_dedupe_key(without_workspace) is None

    def test_inbound_dedupe_key_uses_chat_id_for_chat_scoped_providers_when_unbound(self):
        """Unbound telegram/feishu/wechat must still form a dedupe key via chat_id.

        Those adapters persist connection.workspace_id = chat_id, but
        attach_connection_identity only sets msg.workspace_id when a connection
        exists. Provider redeliveries on unbound (or not-yet-bound) chats would
        otherwise skip the entire inbound dedupe path and run the agent N times.
        """
        from app.channels.manager import ChannelManager

        for channel, chat_id, message_id in (
            ("telegram", "12345", "42"),
            ("feishu", "oc_abc", "om_1"),
            ("wechat", "wx_user_1", "m1"),
        ):
            unbound = InboundMessage(
                channel_name=channel,
                chat_id=chat_id,
                user_id="u1",
                text="hi",
                metadata={"message_id": message_id},
            )
            assert ChannelManager._inbound_dedupe_key(unbound) == (channel, chat_id, chat_id, message_id)

            # Bound shape (workspace already on the message) must keep the same key
            # so bound and unbound redeliveries of the same chat share the cache.
            bound = InboundMessage(
                channel_name=channel,
                chat_id=chat_id,
                user_id="u1",
                text="hi",
                workspace_id=chat_id,
                metadata={"message_id": message_id},
            )
            assert ChannelManager._inbound_dedupe_key(bound) == (channel, chat_id, chat_id, message_id)

    def test_inbound_dedupe_key_uses_dingtalk_conversation_id_when_unbound(self):
        """DingTalk stamps conversation_id on every inbound; use it when unbound.

        Group connections store workspace_id=conversation_id; P2P stores None.
        Without a metadata fallback, unbound groups and all P2P traffic skipped
        dedupe entirely (including bound P2P, whose connection.workspace_id is
        None). conversation_id is already on the message and is the natural
        tenant scope — same role as Slack team_id / Discord guild_id.
        """
        from app.channels.manager import ChannelManager

        group_unbound = InboundMessage(
            channel_name="dingtalk",
            chat_id="cid123",
            user_id="staff1",
            text="hi",
            metadata={
                "conversation_type": "2",
                "conversation_id": "cid123",
                "message_id": "mid1",
            },
        )
        assert ChannelManager._inbound_dedupe_key(group_unbound) == ("dingtalk", "cid123", "cid123", "mid1")

        p2p = InboundMessage(
            channel_name="dingtalk",
            chat_id="staff1",
            user_id="staff1",
            text="hi",
            # Bound P2P still has workspace_id=None on the connection record.
            connection_id="conn1",
            owner_user_id="owner1",
            workspace_id=None,
            metadata={
                "conversation_type": "1",
                "conversation_id": "cid_p2p",
                "message_id": "mid1",
            },
        )
        assert ChannelManager._inbound_dedupe_key(p2p) == ("dingtalk", "cid_p2p", "staff1", "mid1")

    def test_inbound_dedupe_chat_scoped_fallback_does_not_collapse_distinct_chats(self):
        """newly_missed guard: chat_id fallback must not cross-dedupe two chats.

        Same stable message_id string in two different chats is legitimate and
        must produce distinct keys (message_ids are only unique per chat on
        Telegram/Feishu/WeChat).
        """
        from app.channels.manager import ChannelManager

        a = InboundMessage(
            channel_name="telegram",
            chat_id="111",
            user_id="u1",
            text="hi",
            metadata={"message_id": "42"},
        )
        b = InboundMessage(
            channel_name="telegram",
            chat_id="222",
            user_id="u2",
            text="hi",
            metadata={"message_id": "42"},
        )
        assert ChannelManager._inbound_dedupe_key(a) == ("telegram", "111", "111", "42")
        assert ChannelManager._inbound_dedupe_key(b) == ("telegram", "222", "222", "42")
        assert ChannelManager._inbound_dedupe_key(a) != ChannelManager._inbound_dedupe_key(b)

    @pytest.mark.parametrize(
        ("channel", "chat_id"),
        (
            ("wechat", "wx_user_1"),
            ("telegram", "12345"),
            ("feishu", "oc_abc"),
        ),
    )
    def test_worker_pool_dedupes_unbound_chat_scoped_redelivery(self, tmp_path, monkeypatch, channel, chat_id):
        """Provider redelivery of an unbound chat-scoped message runs the agent once.

        Shaped like wechat.py / telegram.py inbound metadata (message_id only, no
        workspace_id / team_id) before attach_connection_identity finds a binding.
        Parametrized across all three CHAT_SCOPED_WORKSPACE_CHANNELS so the
        streaming dispatch path (telegram/feishu) is covered end-to-end too, not
        only WeChat's runs.wait path.
        """
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)
        from app.channels.manager import ChannelManager

        streaming = ChannelManager._channel_supports_streaming(channel)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            manager._client = _make_mock_langgraph_client()
            manager._client.runs.stream = MagicMock(side_effect=lambda *a, **kw: _make_async_iterator(_ok_stream_events()))
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            # The mock the channel's dispatch path actually drives.
            run_call = manager._client.runs.stream if streaming else manager._client.runs.wait

            def _inbound(message_id: str) -> InboundMessage:
                return InboundMessage(
                    channel_name=channel,
                    chat_id=chat_id,
                    user_id="u1",
                    text=f"hello from {channel}",
                    metadata={"message_id": message_id},
                )

            await bus.publish_inbound(_inbound("m-1"))
            await bus.publish_inbound(_inbound("m-1"))
            await _wait_for(lambda: run_call.call_count == 1 and any(m.is_final for m in outbound_received))
            await asyncio.sleep(0.05)
            assert run_call.call_count == 1

            # Distinct message_id still processes (negative control / newly_missed).
            await bus.publish_inbound(_inbound("m-2"))
            await _wait_for(lambda: run_call.call_count == 2)
            await asyncio.sleep(0.05)
            await manager.stop()

            assert run_call.call_count == 2

        _run(go())

    @pytest.mark.parametrize("admitted", [False, True], ids=["before-admission", "after-admission"])
    def test_streaming_transient_failure_releases_dedupe_key_only_before_admission(self, tmp_path, monkeypatch, admitted):
        """A swallowed streaming error releases the key only while the manager
        still owns the outcome, and only after its final outbound.

        _release_inbound_dedupe_key lives in _handle_message's `except Exception`
        handler, but _handle_streaming_chat handles its own errors and never
        re-raises — so without an explicit release the key recorded on receipt
        survives the full dedupe TTL and the provider's redelivery (the retry
        that would recover a failure) is silently dropped. Releasing before the
        final outbound would let that retry overtake the terminal reply.

        Once the Gateway has admitted the run (a frame arrived), a broken
        stream no longer releases the key: the run continues on the Gateway
        (``on_disconnect: continue``), so the redelivery would execute the
        same turn twice.
        """
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            outbound_received: list[OutboundMessage] = []
            key_present_during_final_publish: list[bool] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)
                if msg.is_final:
                    key = manager._inbound_dedupe_key(_inbound())
                    key_present_during_final_publish.append(key in manager._inbound_dedupe_store._store)

            bus.subscribe_outbound(capture_outbound)

            def _failing_stream(*args, **kwargs):
                async def gen():
                    if admitted:
                        yield _make_stream_part(
                            "messages-tuple",
                            [{"id": "ai-1", "content": "Partial", "type": "AIMessageChunk"}, {"langgraph_node": "agent"}],
                        )
                    raise ConnectionError("stream broken")

                return gen()

            manager._client = _make_mock_langgraph_client()
            manager._client.runs.stream = MagicMock(side_effect=_failing_stream)
            await manager.start()

            def _inbound() -> InboundMessage:
                return InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="u1",
                    text="hi",
                    metadata={"message_id": "m-1"},
                )

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: any(m.is_final for m in outbound_received))
            await asyncio.sleep(0.05)
            assert manager._client.runs.stream.call_count == 1
            assert key_present_during_final_publish == [True]

            # The provider redelivers the same message after the failure.
            await bus.publish_inbound(_inbound())
            await asyncio.wait_for(bus.join_inbound(), timeout=5)
            await manager.stop()

            # Before admission the retry runs; after admission it is a duplicate
            # of a run the Gateway is still executing and must be dropped.
            assert manager._client.runs.stream.call_count == (1 if admitted else 2)

        _run(go())

    def test_thread_busy_releases_dedupe_key(self, tmp_path):
        """A busy thread is transient, so its redelivery must stay reprocessable.

        runs.wait's ConflictError is handled in place (busy message, no re-raise),
        so it bypasses _handle_message's release just like the streaming path.
        """
        import httpx
        from langgraph_sdk.errors import ConflictError

        from app.channels.manager import THREAD_BUSY_MESSAGE, ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/t/runs")
            conflict = ConflictError(
                "Thread is already running a task.",
                response=httpx.Response(409, request=request),
                body={"message": "Thread is already running a task."},
            )
            manager._client = _make_mock_langgraph_client()
            manager._client.runs.wait = AsyncMock(side_effect=conflict)
            await manager.start()

            def _inbound() -> InboundMessage:
                return InboundMessage(
                    channel_name="wechat",
                    chat_id="wx_user_1",
                    user_id="wx_user_1",
                    text="hi",
                    metadata={"message_id": "m-1"},
                )

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: any(m.text == THREAD_BUSY_MESSAGE for m in outbound_received))
            await asyncio.sleep(0.05)
            assert manager._client.runs.wait.call_count == 1

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: manager._client.runs.wait.call_count == 2)
            await manager.stop()

            assert manager._client.runs.wait.call_count == 2

        _run(go())

    def test_wait_reports_a_step_limit_stop_and_releases_dedupe_key(self, tmp_path):
        """``/wait`` returns a step-limit stop only as an error: reply with its message, not a generic failure."""
        from app.channels.manager import ChannelManager

        step_limit_text = "The run stopped at its step limit (recursion_limit=100) before finishing. Created but not presented: /mnt/user-data/outputs/report.md. Send a message to continue."

        async def go():
            bus = MessageBus()
            manager = ChannelManager(bus=bus, store=JsonChannelStore(path=tmp_path / "store.json"))
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            manager._client = _make_mock_langgraph_client()
            # The SDK's exception for the Gateway's /wait error envelope.
            manager._client.runs.wait = AsyncMock(side_effect=Exception(f"GraphRecursionError: {step_limit_text}"))
            await manager.start()

            def _inbound() -> InboundMessage:
                return InboundMessage(channel_name="wechat", chat_id="wx_user_1", user_id="wx_user_1", text="write the report", metadata={"message_id": "m-1"})

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: len(outbound_received) == 1)
            assert [m.text for m in outbound_received] == [step_limit_text]

            # The run ended, so a provider redelivery may retry it.
            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: manager._client.runs.wait.call_count == 2)
            await manager.stop()

        _run(go())

    def test_fire_and_forget_thread_busy_releases_dedupe_key(self, tmp_path):
        """Same invariant for a fire-and-forget channel that does not buffer follow-ups."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        from app.channels.manager import THREAD_BUSY_MESSAGE, ChannelManager
        from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

        channel_name = "test-fire-and-forget-retry"
        original = CHANNEL_RUN_POLICY.get(channel_name)
        CHANNEL_RUN_POLICY[channel_name] = ChannelRunPolicy(
            is_interactive=False,
            fire_and_forget=True,
            requires_bound_identity=False,
            buffer_followups_on_busy=False,
        )

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/t/runs")
            conflict = ConflictError(
                "Thread is already running a task.",
                response=httpx.Response(409, request=request),
                body={"message": "Thread is already running a task."},
            )
            manager._client = _make_mock_langgraph_client()
            manager._client.runs.create = AsyncMock(side_effect=conflict)
            await manager.start()

            def _inbound() -> InboundMessage:
                return InboundMessage(
                    channel_name=channel_name,
                    chat_id="owner/repo",
                    user_id="dev",
                    owner_user_id="agent-owner-1",
                    workspace_id="owner/repo",
                    text="hi",
                    metadata={"message_id": "delivery-1:dev:agent"},
                )

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: any(m.text == THREAD_BUSY_MESSAGE for m in outbound_received))
            await asyncio.sleep(0.05)
            assert manager._client.runs.create.call_count == 1

            await bus.publish_inbound(_inbound())
            await _wait_for(lambda: manager._client.runs.create.call_count == 2)
            await manager.stop()

            assert manager._client.runs.create.call_count == 2

        try:
            _run(go())
        finally:
            if original is None:
                CHANNEL_RUN_POLICY.pop(channel_name, None)
            else:
                CHANNEL_RUN_POLICY[channel_name] = original

    @staticmethod
    def _thread_busy_conflict():
        from langgraph_sdk.errors import ConflictError

        request = httpx.Request("POST", "http://127.0.0.1:2024/threads/t/runs")
        return ConflictError(
            "Thread is already running a task.",
            response=httpx.Response(409, request=request),
            body={"message": "Thread is already running a task."},
        )

    @staticmethod
    def _failed_run_inbound(method: str, channel_name: str) -> InboundMessage:
        if method == "create":
            return InboundMessage(channel_name=channel_name, chat_id="owner/repo", user_id="dev", owner_user_id="agent-owner-1", workspace_id="owner/repo", text="hi", metadata={"message_id": "delivery-1:dev:agent"})
        return InboundMessage(channel_name=channel_name, chat_id="wx_user_1", user_id="wx_user_1", text="hi", metadata={"message_id": "m-1"})

    _HANDLED_RUN_ERRORS = {
        # case id: (client method, exception factory, stale /model pin recovery, reply text)
        "wait-generic-error": ("wait", lambda: RuntimeError("boom"), False, "An internal error occurred. Please try again."),
        "wait-thread-busy": ("wait", "busy", False, None),
        "wait-stale-pin": ("wait", lambda: RuntimeError("model gone"), True, "pin reset"),
        "wait-step-limit": ("wait", lambda: Exception("GraphRecursionError: The run stopped at its step limit."), False, "The run stopped at its step limit."),
        "fire-and-forget-thread-busy": ("create", "busy", False, None),
        "fire-and-forget-stale-pin": ("create", lambda: RuntimeError("model gone"), True, "pin reset"),
    }

    @pytest.mark.parametrize("case", list(_HANDLED_RUN_ERRORS))
    def test_failed_run_reply_is_published_before_dedupe_release(self, tmp_path, monkeypatch, case):
        """A run that failed to start releases its key only after the failure reply.

        Publishing awaits the channel's send. A key released before it lets a
        provider redelivery start over on another worker while the earlier
        attempt's reply is still on its way, so the two replies can arrive out
        of order. The key is still released, so the redelivery retries.
        """
        from app.channels.manager import THREAD_BUSY_MESSAGE, ChannelManager
        from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

        method, make_exc, stale_pin, reply = self._HANDLED_RUN_ERRORS[case]
        if make_exc == "busy":
            make_exc, reply = self._thread_busy_conflict, THREAD_BUSY_MESSAGE
        channel_name = "wechat"
        if method == "create":
            channel_name = "test-fire-and-forget-reply-order"
            monkeypatch.setitem(
                CHANNEL_RUN_POLICY,
                channel_name,
                ChannelRunPolicy(is_interactive=False, fire_and_forget=True, requires_bound_identity=False, buffer_followups_on_busy=False),
            )

        def _inbound() -> InboundMessage:
            return self._failed_run_inbound(method, channel_name)

        async def go():
            bus = MessageBus()
            manager = ChannelManager(bus=bus, store=JsonChannelStore(path=tmp_path / "store.json"))
            key = manager._inbound_dedupe_key(_inbound())
            replies: list[tuple[str, bool]] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                replies.append((msg.text, key in manager._inbound_dedupe_store._store))

            bus.subscribe_outbound(capture_outbound)
            manager._client = _make_mock_langgraph_client()
            run_call = AsyncMock(side_effect=make_exc())
            setattr(manager._client.runs, method, run_call)
            if stale_pin:
                monkeypatch.setattr(manager, "_stale_pin_recovery", AsyncMock(return_value=SimpleNamespace(text="pin reset")))
            await manager.start()
            try:
                await bus.publish_inbound(_inbound())
                await asyncio.wait_for(bus.join_inbound(), timeout=5)
                assert replies == [(reply, True)]

                # The key was released after the reply: the redelivery runs again.
                await bus.publish_inbound(_inbound())
                await asyncio.wait_for(bus.join_inbound(), timeout=5)
                assert run_call.call_count == 2
            finally:
                await manager.stop()

        _run(go())

    @pytest.mark.parametrize(
        ("case", "key_kept"),
        [(case, False) for case in _HANDLED_RUN_ERRORS] + [("wait-connect-error", False), ("wait-read-timeout", True)],
    )
    def test_shutdown_during_failed_run_reply_keeps_the_release_decision(self, tmp_path, monkeypatch, case, key_kept):
        """Shutdown cancelling the failure reply must not change whether the key is released.

        A run the Gateway rejected or that ended still releases its key, so the
        redelivery retries. A ``/wait`` read timeout keeps it, because the run
        may have been admitted and may still be running.
        """
        from app.channels.manager import ChannelManager
        from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

        request = httpx.Request("POST", "http://127.0.0.1:2024/threads/t/runs/wait")
        transport_errors = {
            "wait-connect-error": ("wait", lambda: httpx.ConnectError("refused", request=request), False),
            "wait-read-timeout": ("wait", lambda: httpx.ReadTimeout("timed out", request=request), False),
        }
        if case in transport_errors:
            method, make_exc, stale_pin = transport_errors[case]
        else:
            method, make_exc, stale_pin, _ = self._HANDLED_RUN_ERRORS[case]
        if make_exc == "busy":
            make_exc = self._thread_busy_conflict
        channel_name = "wechat"
        if method == "create":
            channel_name = "test-fire-and-forget-reply-cancel"
            monkeypatch.setitem(
                CHANNEL_RUN_POLICY,
                channel_name,
                ChannelRunPolicy(is_interactive=False, fire_and_forget=True, requires_bound_identity=False, buffer_followups_on_busy=False),
            )
        msg = self._failed_run_inbound(method, channel_name)

        async def go():
            bus = MessageBus()
            manager = ChannelManager(bus=bus, store=JsonChannelStore(path=tmp_path / "store.json"), shutdown_grace_period_seconds=0.05)
            key = manager._inbound_dedupe_key(msg)
            assert key is not None
            reply_started = asyncio.Event()

            async def block_outbound(_: OutboundMessage) -> None:
                reply_started.set()
                await asyncio.Event().wait()

            bus.subscribe_outbound(block_outbound)
            manager._client = _make_mock_langgraph_client()
            setattr(manager._client.runs, method, AsyncMock(side_effect=make_exc()))
            if stale_pin:
                monkeypatch.setattr(manager, "_stale_pin_recovery", AsyncMock(return_value=SimpleNamespace(text="pin reset")))
            await manager.start()
            try:
                await bus.publish_inbound(msg)
                await asyncio.wait_for(reply_started.wait(), timeout=5)
            finally:
                await manager.stop()

            assert (key in manager._inbound_dedupe_store._store) is key_kept

        _run(go())

    @pytest.mark.parametrize("case", ["wait-generic-error", "wait-thread-busy"])
    def test_failed_run_reply_that_cannot_be_sent_still_releases_dedupe_key(self, tmp_path, monkeypatch, case):
        """Replying first must not strand the key when the reply itself raises."""
        from app.channels.manager import ChannelManager

        make_exc = self._thread_busy_conflict if case == "wait-thread-busy" else (lambda: RuntimeError("boom"))

        def _inbound() -> InboundMessage:
            return InboundMessage(channel_name="wechat", chat_id="wx_user_1", user_id="wx_user_1", text="hi", metadata={"message_id": "m-1"})

        async def go():
            bus = MessageBus()
            manager = ChannelManager(bus=bus, store=JsonChannelStore(path=tmp_path / "store.json"))
            manager._client = _make_mock_langgraph_client()
            manager._client.runs.wait = AsyncMock(side_effect=make_exc())
            monkeypatch.setattr(manager, "_send_error", AsyncMock(side_effect=RuntimeError("channel store unavailable")))
            await manager.start()
            try:
                await bus.publish_inbound(_inbound())
                await asyncio.wait_for(bus.join_inbound(), timeout=5)
                assert manager._inbound_dedupe_key(_inbound()) not in manager._inbound_dedupe_store._store

                await bus.publish_inbound(_inbound())
                await asyncio.wait_for(bus.join_inbound(), timeout=5)
                assert manager._client.runs.wait.call_count == 2
            finally:
                await manager.stop()

        _run(go())

    @pytest.mark.asyncio
    async def test_github_redelivery_is_deduped_like_other_channels(self, tmp_path):
        """A redelivered GitHub webhook must dispatch the agent only once.

        PR #3584 added inbound dedupe for the IM channels; the GitHub channel
        added in PR #3754 never stamped the ``message_id`` / workspace the
        dedupe keys on, so a redelivered GitHub webhook (the native
        "Redeliver" button, the REST API, or an operator's own recovery
        script — GitHub does not auto-retry a failed delivery) re-ran the
        agent with real side effects (e.g. a duplicate PR comment). The
        dispatcher now stamps the X-GitHub-Delivery
        GUID (scoped per agent) plus the repo, so the same manager dedupe
        absorbs the replay — while a second agent bound to the same delivery,
        and a genuinely new delivery, still fire.
        """
        from app.channels.manager import ChannelManager

        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=tmp_path / "store.json"))

        def _gh(delivery: str, agent: str = "reviewer", owner_user_id: str = "alice") -> InboundMessage:
            # Shaped exactly as app.gateway.github.dispatcher.fanout_event
            # emits: a 3-part (delivery, owner_user_id, agent) message_id —
            # ``dedupe_message_id = f"{delivery_id}:{match.user_id}:{agent.name}"``
            # — plus the matching ``owner_user_id`` field fanout_event sets
            # from ``match.user_id``.
            return InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="alice",
                owner_user_id=owner_user_id,
                text="@bot please review",
                topic_id=f"7:{agent}",
                workspace_id="zhfeng/llm-gateway",
                metadata={"message_id": f"{delivery}:{owner_user_id}:{agent}", "agent_name": agent},
            )

        # The dedupe key matches the other channels' 4-tuple shape.
        assert ChannelManager._inbound_dedupe_key(_gh("d1")) == ("github", "zhfeng/llm-gateway", "zhfeng/llm-gateway", "d1:alice:reviewer")

        # First delivery fires; an identical redelivery of the same GUID is dropped.
        assert await manager._is_duplicate_inbound(_gh("d1")) is False
        assert await manager._is_duplicate_inbound(_gh("d1")) is True
        # A genuinely new delivery still fires.
        assert await manager._is_duplicate_inbound(_gh("d2")) is False
        # A second agent fanned out from the SAME delivery is not cross-deduped.
        assert await manager._is_duplicate_inbound(_gh("d1", agent="coder")) is False
        # A second user's SAME-named agent on the SAME delivery is not
        # cross-deduped either. A helper still stamping the old 2-part
        # (delivery, agent) id could not even express this case — it would
        # collide with the very first assertion's "d1"+"reviewer" key and
        # silently drop this user's run (willem-bd, PR #4104 review).
        assert await manager._is_duplicate_inbound(_gh("d1", owner_user_id="bob")) is False

    def test_worker_pool_releases_dedupe_key_when_handling_fails(self, tmp_path):
        """A transient handling failure must not black-hole a provider redelivery (ShenAC #1)."""
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)
            client = _make_mock_langgraph_client()
            attempts = {"n": 0}

            async def flaky_wait(*args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("transient gateway 503")
                return {"messages": [{"type": "human", "content": "hi"}, {"type": "ai", "content": "recovered"}]}

            client.runs.wait = AsyncMock(side_effect=flaky_wait)
            manager._client = client

            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="slack",
                chat_id="C123",
                user_id="U123",
                text="hello",
                metadata={"team_id": "T123", "message_id": "m-1"},
            )

            # First delivery fails transiently; the dedupe key must be released.
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: attempts["n"] == 1 and len(outbound_received) >= 1)

            # Provider redelivers the same message_id: it must be reprocessed, not dropped.
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: attempts["n"] == 2)
            await asyncio.sleep(0.05)
            await manager.stop()

            assert attempts["n"] == 2

        _run(go())

    def test_handle_chat_outbound_preserves_inbound_metadata(self, tmp_path):
        """DingTalk (and similar) need inbound metadata on outbound sends (e.g. sender_staff_id)."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            await manager.start()

            meta = {
                "sender_staff_id": "staff_001",
                "conversation_type": "1",
                "conversation_id": "conv_001",
            }
            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                metadata=meta,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            assert outbound_received[0].metadata == meta

        _run(go())

    def test_handle_chat_marks_clarification_outbound_metadata(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            mock_client = _make_mock_langgraph_client(
                run_result={
                    "messages": [
                        {"type": "human", "content": "deploy"},
                        {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {}}]},
                        {"type": "tool", "name": "ask_clarification", "content": "Which environment?"},
                    ]
                }
            )
            manager._client = mock_client
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="deploy",
                metadata={"message_id": "msg-1"},
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert outbound_received[0].text == "Which environment?"
            assert outbound_received[0].metadata["message_id"] == "msg-1"
            assert outbound_received[0].metadata[PENDING_CLARIFICATION_METADATA_KEY] is True

        _run(go())

    def test_handle_chat_does_not_mark_regular_outbound_as_clarification(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            await manager.start()

            await bus.publish_inbound(InboundMessage(channel_name="test", chat_id="chat1", user_id="user1", text="hi"))
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert outbound_received[0].text == "Hello from agent!"
            assert PENDING_CLARIFICATION_METADATA_KEY not in outbound_received[0].metadata

        _run(go())

    def test_handle_chat_outbound_drops_large_metadata_keys(self, tmp_path):
        """Large metadata keys like raw_message should be stripped from outbound messages."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            await manager.start()

            meta = {
                "sender_staff_id": "staff_001",
                "conversation_type": "1",
                "raw_message": {"huge": "payload" * 1000},
                "ref_msg": {"also": "large"},
            }
            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                metadata=meta,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            out_meta = outbound_received[0].metadata
            assert "sender_staff_id" in out_meta
            assert "conversation_type" in out_meta
            assert "raw_message" not in out_meta
            assert "ref_msg" not in out_meta

        _run(go())

    def test_handle_chat_uses_channel_session_overrides(self):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(
                bus=bus,
                store=store,
                channel_sessions={
                    "slack": {
                        "assistant_id": "mobile_agent",
                        "config": {"recursion_limit": 55},
                        "context": {
                            "thinking_enabled": False,
                            "subagent_enabled": True,
                        },
                    }
                },
            )

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(channel_name="slack", chat_id="chat1", user_id="user1", text="hi")
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args
            assert call_args[0][1] == "lead_agent"
            assert call_args[1]["config"]["recursion_limit"] == 55
            assert call_args[1]["config"]["configurable"]["checkpoint_ns"] == ""
            assert call_args[1]["config"]["configurable"]["thread_id"] == "test-thread-123"
            assert call_args[1]["context"]["thinking_enabled"] is False
            assert call_args[1]["context"]["subagent_enabled"] is True
            assert call_args[1]["context"]["agent_name"] == "mobile-agent"

        _run(go())

    def test_clarification_follow_up_preserves_history(self, monkeypatch, tmp_path):
        """Conversation should continue after ask_clarification instead of resetting history."""
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            history_by_checkpoint: dict[tuple[str, str], list[str]] = {}

            async def _runs_wait(thread_id, assistant_id, *, input, config, context, multitask_strategy=None, metadata=None, on_disconnect=None):
                del assistant_id, context  # unused in this test, kept for signature parity

                checkpoint_ns = config.get("configurable", {}).get("checkpoint_ns")
                key = (thread_id, str(checkpoint_ns))
                history = history_by_checkpoint.setdefault(key, [])

                human_text = input["messages"][0]["content"]
                history.append(human_text)

                if len(history) == 1:
                    return {
                        "messages": [
                            {"type": "human", "content": history[0]},
                            {
                                "type": "ai",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "name": "ask_clarification",
                                        "args": {"question": "Which environment should I use?"},
                                    }
                                ],
                            },
                            {
                                "type": "tool",
                                "name": "ask_clarification",
                                "content": "Which environment should I use?",
                            },
                        ]
                    }

                if len(history) == 2 and history[0] == "Deploy my app" and history[1] == "prod":
                    return {
                        "messages": [
                            {"type": "human", "content": history[0]},
                            {
                                "type": "ai",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "name": "ask_clarification",
                                        "args": {"question": "Which environment should I use?"},
                                    }
                                ],
                            },
                            {
                                "type": "tool",
                                "name": "ask_clarification",
                                "content": "Which environment should I use?",
                            },
                            {"type": "human", "content": history[1]},
                            {"type": "ai", "content": "Got it. I will deploy to prod."},
                        ]
                    }

                return {
                    "messages": [
                        {"type": "human", "content": history[-1]},
                        {"type": "ai", "content": "History missing; clarification repeated."},
                    ]
                }

            mock_client = MagicMock()
            mock_client.threads.create = AsyncMock(return_value={"thread_id": "clarify-thread-1"})
            mock_client.threads.get = AsyncMock(return_value={"thread_id": "clarify-thread-1"})
            mock_client.runs.wait = AsyncMock(side_effect=_runs_wait)
            manager._client = mock_client

            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="user1",
                    text="Deploy my app",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="user1",
                    text="prod",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 2)
            await manager.stop()

            assert outbound_received[0].text == "Which environment should I use?"
            assert outbound_received[1].text == "Got it. I will deploy to prod."

            assert mock_client.runs.wait.call_count == 2
            first_call = mock_client.runs.wait.call_args_list[0]
            second_call = mock_client.runs.wait.call_args_list[1]
            assert first_call.kwargs["config"]["configurable"]["checkpoint_ns"] == ""
            assert second_call.kwargs["config"]["configurable"]["checkpoint_ns"] == ""

        _run(go())

    def test_handle_chat_uses_user_session_overrides(self):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(
                bus=bus,
                store=store,
                default_session={"context": {"is_plan_mode": True}},
                channel_sessions={
                    "slack": {
                        "assistant_id": "mobile_agent",
                        "config": {"recursion_limit": 55},
                        "context": {
                            "thinking_enabled": False,
                            "subagent_enabled": False,
                        },
                        "users": {
                            "vip-user": {
                                "assistant_id": " VIP_AGENT ",
                                "config": {"recursion_limit": 77},
                                "context": {
                                    "thinking_enabled": True,
                                    "subagent_enabled": True,
                                },
                            }
                        },
                    }
                },
            )

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(channel_name="slack", chat_id="chat1", user_id="vip-user", text="hi")
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args
            assert call_args[0][1] == "lead_agent"
            assert call_args[1]["config"]["recursion_limit"] == 77
            assert call_args[1]["context"]["thinking_enabled"] is True
            assert call_args[1]["context"]["subagent_enabled"] is True
            assert call_args[1]["context"]["agent_name"] == "vip-agent"
            assert call_args[1]["context"]["is_plan_mode"] is True

        _run(go())

    def test_handle_chat_rejects_invalid_custom_agent_name(self):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(
                bus=bus,
                store=store,
                channel_sessions={
                    "telegram": {
                        "assistant_id": "bad agent!",
                    }
                },
            )

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(channel_name="telegram", chat_id="chat1", user_id="user1", text="hi")
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text == ("Invalid channel session assistant_id 'bad agent!'. Use 'lead_agent' or a custom agent name containing only letters, digits, and hyphens.")

        _run(go())

    def test_handle_feishu_chat_streams_multiple_outbound_updates(self, monkeypatch, tmp_path):
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            stream_events = [
                _make_stream_part(
                    "messages-tuple",
                    [
                        {"id": "ai-1", "content": "Hello", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                ),
                _make_stream_part(
                    "messages-tuple",
                    [
                        {"id": "ai-1", "content": " world", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                ),
                _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "hi"},
                            {"type": "ai", "content": "Hello world"},
                        ],
                        "artifacts": [],
                    },
                ),
            ]

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_make_async_iterator(stream_events))
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                thread_ts="om-source-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 3)
            await manager.stop()

            mock_client.runs.stream.assert_called_once()
            assert [msg.text for msg in outbound_received] == ["Hello ▉", "Hello world ▉", "Hello world"]
            assert [msg.is_final for msg in outbound_received] == [False, False, True]
            assert all(msg.thread_ts == "om-source-1" for msg in outbound_received)

        _run(go())

    def test_handle_streaming_chat_accepts_runtime_messages_event(self, monkeypatch, tmp_path):
        """The embedded runtime emits SSE event name "messages" (LangGraph
        Platform semantics) for the requested "messages-tuple" stream mode —
        the manager must accumulate text from those events too."""
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            stream_events = [
                _make_stream_part(
                    "messages",
                    [
                        {"id": "ai-1", "content": "Hello", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                ),
                _make_stream_part(
                    "messages",
                    [
                        {"id": "ai-1", "content": " world", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                ),
                _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "hi"},
                            {"type": "ai", "content": "Hello world"},
                        ],
                        "artifacts": [],
                    },
                ),
            ]

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_make_async_iterator(stream_events))
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="telegram",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                thread_ts="42",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 3)
            await manager.stop()

            mock_client.runs.stream.assert_called_once()
            assert [msg.text for msg in outbound_received] == ["Hello ▉", "Hello world ▉", "Hello world"]
            assert [msg.is_final for msg in outbound_received] == [False, False, True]

        _run(go())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("early_snapshot", [False, True], ids=["no-early-state", "after-tool"])
    @pytest.mark.parametrize(
        "event, parts, expected, snapshot",
        [
            ("messages", ("1", "12 records"), "112 records", None),
            ("messages-tuple", ("谢", "谢你"), "谢谢你", "谢谢你！"),
        ],
        ids=["numeric-fallback", "cjk-progress"],
    )
    async def test_streaming_chat_preserves_prefix_overlapping_deltas(self, tmp_path, monkeypatch, event, parts, expected, snapshot, early_snapshot):
        from langchain_core.messages import AIMessageChunk

        from app.gateway.services import format_sse
        from deerflow.runtime.serialization import serialize_messages_tuple

        frames = []
        if early_snapshot:
            messages = [
                {"type": "human", "content": "Hello"},
                {"type": "ai", "id": "plan", "content": "Let me check.", "tool_calls": [{"name": "read_file", "id": "lookup"}]},
                {"type": "tool", "name": "read_file", "tool_call_id": "lookup", "content": "ok"},
            ]
            frames.append(format_sse("values", {"messages": messages}))
        frames.extend(format_sse(event, serialize_messages_tuple((AIMessageChunk(id="answer", content=part), {}))) for part in parts)
        if snapshot is not None:
            frames.append(format_sse("values", {"messages": [{"type": "ai", "id": "answer", "content": snapshot}]}))
            frames.append(format_sse(event, serialize_messages_tuple((AIMessageChunk(id="answer", content=""), {}))))

        outbound = await _replay_channel_sse(tmp_path, monkeypatch, frames)
        assert outbound == [(parts[0] + " ▉", False), (expected + " ▉", False), (snapshot or expected, True)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "message_id, tail, finish, expected",
        [
            pytest.param("answer", "\n", "end", "112 total", id="same-id-newline"),
            pytest.param("next", "\n", "end", "112 total", id="new-id-newline"),
            pytest.param("next", [{"type": "reasoning", "text": "private"}], "end", "112 total", id="reasoning"),
            pytest.param("next", [{"type": "reasoning", "text": "private"}, {"type": "text", "text": "113 records"}], "end", "113 records", id="mixed"),
            pytest.param("next", "113 rec", "eof", "112 total", id="early-eof"),
            pytest.param("next", "113 rec", "cancel", "112 total", id="cancelled"),
        ],
    )
    async def test_streaming_chat_only_replaces_snapshot_with_completed_visible_text(self, tmp_path, monkeypatch, message_id, tail, finish, expected):
        from app.gateway.services import format_sse

        frames = [
            format_sse("messages", [{"type": "AIMessageChunk", "id": "answer", "content": "112 records"}, {}]),
            format_sse("values", {"messages": [{"type": "ai", "id": "answer", "content": "112 total"}]}),
            format_sse("messages", [{"type": "AIMessageChunk", "id": message_id, "content": tail}, {}]),
        ]
        outbound = await _replay_channel_sse(tmp_path, monkeypatch, frames, finish=finish)
        assert [text for text, final in outbound if final] == [expected]
        assert all("private" not in text for text, _ in outbound)

    def test_handle_feishu_streaming_marks_only_final_clarification_outbound(self, monkeypatch, tmp_path):
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            stream_events = [
                _make_stream_part(
                    "messages-tuple",
                    [
                        {"id": "ai-1", "content": "Thinking", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                ),
                _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "deploy"},
                            {"type": "ai", "content": "", "tool_calls": [{"name": "ask_clarification", "args": {}}]},
                            {"type": "tool", "name": "ask_clarification", "content": "Which environment?"},
                        ],
                        "artifacts": [],
                    },
                ),
            ]
            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_make_async_iterator(stream_events))
            manager._client = mock_client
            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="user1",
                    text="deploy",
                    thread_ts="om-source-1",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 2)
            await manager.stop()

            assert [msg.is_final for msg in outbound_received] == [False, False, True]
            assert outbound_received[0].text == "Thinking ▉"
            assert outbound_received[1].text == "Which environment? ▉"
            assert outbound_received[2].text == "Which environment?"
            assert all(PENDING_CLARIFICATION_METADATA_KEY not in msg.metadata for msg in outbound_received[:-1])
            assert outbound_received[-1].metadata[PENDING_CLARIFICATION_METADATA_KEY] is True

        _run(go())

    def test_handle_feishu_stream_error_still_sends_final(self, monkeypatch, tmp_path):
        """When the stream raises mid-way, a final outbound with is_final=True must still be published."""
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            async def _failing_stream():
                yield _make_stream_part(
                    "messages-tuple",
                    [
                        {"id": "ai-1", "content": "Partial", "type": "AIMessageChunk"},
                        {"langgraph_node": "agent"},
                    ],
                )
                raise ConnectionError("stream broken")

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_failing_stream())
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                thread_ts="om-source-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: any(m.is_final for m in outbound_received))
            await manager.stop()

            # Should have at least one intermediate and one final message
            final_msgs = [m for m in outbound_received if m.is_final]
            assert len(final_msgs) == 1
            assert final_msgs[0].thread_ts == "om-source-1"

        _run(go())

    def test_handle_feishu_stream_conflict_sends_busy_message(self, monkeypatch, tmp_path):
        import httpx
        from langgraph_sdk.errors import ConflictError

        from app.channels.manager import THREAD_BUSY_MESSAGE

        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            async def _conflict_stream():
                request = httpx.Request("POST", "http://127.0.0.1:2024/runs")
                response = httpx.Response(409, request=request)
                raise ConflictError(
                    "Thread is already running a task. Wait for it to finish or choose a different multitask strategy.",
                    response=response,
                    body={"message": "Thread is already running a task. Wait for it to finish or choose a different multitask strategy."},
                )
                yield  # pragma: no cover

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_conflict_stream())
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text="hi",
                thread_ts="om-source-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: any(m.is_final for m in outbound_received))
            await manager.stop()

            final_msgs = [m for m in outbound_received if m.is_final]
            assert len(final_msgs) == 1
            assert final_msgs[0].text == THREAD_BUSY_MESSAGE
            assert final_msgs[0].thread_ts == "om-source-1"

        _run(go())

    def test_handle_feishu_same_thread_messages_queue_instead_of_busy(self, monkeypatch, tmp_path):
        from app.channels.manager import THREAD_BUSY_MESSAGE

        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            first_started = asyncio.Event()
            release_first = asyncio.Event()
            second_started = asyncio.Event()

            async def _stream(thread_id, assistant_id, *, input, **kwargs):  # noqa: ARG001
                prompt = input["messages"][0]["content"]
                if prompt == "first":
                    first_started.set()
                    await release_first.wait()
                    yield _make_stream_part(
                        "values",
                        {
                            "messages": [
                                {"type": "human", "content": "first"},
                                {"type": "ai", "content": "First done"},
                            ],
                            "artifacts": [],
                        },
                    )
                    return

                second_started.set()
                yield _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "second"},
                            {"type": "ai", "content": "Second done"},
                        ],
                        "artifacts": [],
                    },
                )

            mock_client = _make_mock_langgraph_client(thread_id="feishu-thread-1")
            mock_client.runs.stream = MagicMock(side_effect=_stream)
            manager._client = mock_client

            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="user1",
                    text="first",
                    topic_id="topic-1",
                    thread_ts="om-source-1",
                )
            )
            await _wait_for(first_started.is_set)

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="user1",
                    text="second",
                    topic_id="topic-1",
                    thread_ts="om-source-2",
                )
            )

            await _wait_for(lambda: any(message.thread_ts == "om-source-2" and message.text.startswith("Queued behind another request") for message in outbound_received))
            assert second_started.is_set() is False

            release_first.set()
            await _wait_for(second_started.is_set)
            await _wait_for(lambda: len([message for message in outbound_received if message.is_final]) == 2)
            await manager.stop()

            assert all(message.text != THREAD_BUSY_MESSAGE for message in outbound_received)
            second_turn = [message for message in outbound_received if message.thread_ts == "om-source-2"]
            assert second_turn[0].text.startswith("Queued behind another request")
            assert any(message.text == "thinking..." for message in second_turn if message.is_final is False)
            assert second_turn[-1].text == "Second done"
            assert mock_client.runs.stream.call_count == 2

        _run(go())

    def test_handle_feishu_queue_waiter_cleanup_on_cancelled_progress_publish(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            msg = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text="second",
                topic_id="topic-1",
                thread_ts="om-source-2",
            )

            thread_id = "feishu-thread-1"
            serial_state, _ = manager._begin_serialized_thread_run(
                channel_name="feishu",
                thread_id=thread_id,
            )
            assert serial_state is not None
            await serial_state.lock.acquire()

            manager._get_client = MagicMock(return_value=object())
            manager._get_or_create_thread = AsyncMock(return_value=(thread_id, False))
            manager._update_thread_channel_metadata = AsyncMock()
            manager._load_thread_agent = AsyncMock(return_value=None)
            manager._load_thread_model = AsyncMock(return_value=None)
            manager._publish_progress_update = AsyncMock(side_effect=asyncio.CancelledError())
            manager._handle_chat_on_thread = AsyncMock()

            with pytest.raises(asyncio.CancelledError):
                await manager._handle_chat(msg, bound_identity_checked=True)

            leaked_state = manager._serialized_thread_runs.get(("feishu", thread_id))
            assert leaked_state is serial_state
            assert leaked_state.waiters == 1
            assert leaked_state.lock.locked() is True
            manager._handle_chat_on_thread.assert_not_awaited()

            manager._finish_serialized_thread_run(
                channel_name="feishu",
                thread_id=thread_id,
                state=serial_state,
                lock_acquired=True,
            )
            assert ("feishu", thread_id) not in manager._serialized_thread_runs

        _run(go())

    def test_handle_feishu_different_threads_can_stream_concurrently(self, monkeypatch, tmp_path):
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            first_started = asyncio.Event()
            second_started = asyncio.Event()
            release_streams = asyncio.Event()

            async def create_thread(**kwargs):
                topic_id = kwargs["metadata"]["channel_source"]["topic_id"]
                return {"thread_id": f"thread-{topic_id}"}

            async def _stream(thread_id, assistant_id, *, input, **kwargs):  # noqa: ARG001
                if thread_id == "thread-topic-a":
                    first_started.set()
                elif thread_id == "thread-topic-b":
                    second_started.set()
                await release_streams.wait()
                yield _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": input["messages"][0]["content"]},
                            {"type": "ai", "content": f"done:{thread_id}"},
                        ],
                        "artifacts": [],
                    },
                )

            mock_client = _make_mock_langgraph_client()
            mock_client.threads.create = AsyncMock(side_effect=create_thread)
            mock_client.runs.stream = MagicMock(side_effect=_stream)
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            await manager.start()
            await bus.publish_inbound(
                InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="user1",
                    text="first",
                    topic_id="topic-a",
                    thread_ts="om-source-a",
                )
            )
            await bus.publish_inbound(
                InboundMessage(
                    channel_name="feishu",
                    chat_id="chat1",
                    user_id="user1",
                    text="second",
                    topic_id="topic-b",
                    thread_ts="om-source-b",
                )
            )

            await _wait_for(first_started.is_set)
            await _wait_for(second_started.is_set)
            release_streams.set()
            await _wait_for(lambda: len([message for message in outbound_received if message.is_final]) == 2)
            await manager.stop()

            assert mock_client.runs.stream.call_count == 2
            assert not any(message.text.startswith("Queued behind another request") for message in outbound_received)

        _run(go())

    def test_handle_command_help(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/help",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            assert "/new" in outbound_received[0].text
            assert "/help" in outbound_received[0].text

        _run(go())

    def test_handle_command_blank_text_is_reported_without_running_agent(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="   ",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text.startswith("Unknown command.")

        _run(go())

    def test_handle_command_rejects_multi_slash_control_command(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="//help",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text.startswith("Unknown command: //help.")

        _run(go())

    def test_handle_command_requires_control_command_at_start(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client(thread_id="new-thread-456")
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text=" /new",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.threads.create.assert_not_called()
            assert await store.get_thread_id("test", "chat1") is None
            assert outbound_received[0].text.startswith("Unknown command: /new.")

        _run(go())

    def test_handle_command_outbound_thread_id_uses_topic_thread(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            await store.set_thread_id("test", "chat1", "base-thread")
            await store.set_thread_id("test", "chat1", "topic-thread", topic_id="topic-1")

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/status",
                msg_type=InboundMessageType.COMMAND,
                topic_id="topic-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert outbound_received[0].text == "Active thread: topic-thread"
            assert outbound_received[0].thread_id == "topic-thread"

        _run(go())

    @pytest.mark.parametrize(
        ("coordination_enabled", "text"),
        [
            (False, "/task Summarize the meeting notes"),
            (True, "/task Summarize the meeting notes"),
            (False, "/task start the migration"),
        ],
    )
    def test_feishu_task_command_falls_back_to_enabled_skill(self, tmp_path, coordination_enabled, text):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            dispatch = AsyncMock() if coordination_enabled else None
            manager = ChannelManager(bus=bus, store=JsonChannelStore(tmp_path / "store.json"), dispatch_coordination_task=dispatch)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "task")])
            manager._handle_chat = AsyncMock()
            outbound = AsyncMock()
            bus.subscribe_outbound(outbound)
            msg = InboundMessage(
                channel_name="feishu",
                chat_id="chat",
                user_id="user",
                text=text,
                msg_type=InboundMessageType.COMMAND,
                metadata={"chat_type": "p2p"},
            )

            await manager._handle_command(msg)

            manager._handle_chat.assert_awaited_once()
            (chat_msg,), kwargs = manager._handle_chat.await_args
            assert kwargs == {"bound_identity_checked": True}
            assert chat_msg.msg_type == InboundMessageType.CHAT
            assert chat_msg.text == text
            outbound.assert_not_awaited()
            if dispatch is not None:
                dispatch.assert_not_awaited()

        _run(go())

    def test_handle_command_slash_skill_routes_to_chat(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args
            assert call_args[1]["input"]["messages"][0]["content"] == "/data-analysis analyze uploads/foo.csv"
            assert outbound_received[0].text == "Hello from agent!"

        _run(go())

    def test_handle_command_slash_skill_with_attachment_preserves_original_content(self, monkeypatch, tmp_path):
        async def fake_ingest(thread_id, msg, *, user_id=None):
            del user_id
            return [
                {
                    "filename": "report.pdf",
                    "size": 12,
                    "path": "/mnt/user-data/uploads/report.pdf",
                    "is_image": False,
                }
            ]

        monkeypatch.setattr("app.channels.manager._ingest_inbound_files", fake_ingest)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            original_text = "/data-analysis analyze report.pdf"
            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text=original_text,
                files=[{"filename": "report.pdf"}],
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_called_once()
            human_message = mock_client.runs.wait.call_args[1]["input"]["messages"][0]
            assert original_text in human_message["content"]
            files = human_message.get("additional_kwargs", {}).get("files", [])
            assert len(files) == 1
            assert files[0]["filename"] == "report.pdf", "File metadata must reach the run request via additional_kwargs.files"
            # injects <current_uploads> downstream.
            assert outbound_received[0].text == "Hello from agent!"

        _run(go())

    def test_streaming_slash_skill_with_attachment_preserves_original_content(self, monkeypatch, tmp_path):
        async def fake_ingest(thread_id, msg, *, user_id=None):
            del user_id
            return [
                {
                    "filename": "report.pdf",
                    "size": 12,
                    "path": "/mnt/user-data/uploads/report.pdf",
                    "is_image": False,
                }
            ]

        monkeypatch.setattr("app.channels.manager._ingest_inbound_files", fake_ingest)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(
                return_value=_make_async_iterator(
                    [
                        _make_stream_part(
                            "values",
                            {"messages": [{"type": "ai", "content": "streamed response"}]},
                        )
                    ]
                )
            )
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            original_text = "/data-analysis analyze report.pdf"
            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text=original_text,
                files=[{"filename": "report.pdf"}],
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: any(message.is_final for message in outbound_received))
            await manager.stop()

            mock_client.runs.stream.assert_called_once()
            human_message = mock_client.runs.stream.call_args[1]["input"]["messages"][0]
            assert original_text in human_message["content"]
            files = human_message.get("additional_kwargs", {}).get("files", [])
            assert len(files) == 1
            assert files[0]["filename"] == "report.pdf", "File metadata must reach the run request via additional_kwargs.files"

        _run(go())

    def test_handle_command_slash_skill_requires_command_at_start(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="  /data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text.startswith("Unknown command: /data-analysis.")

        _run(go())

    def test_handle_command_slash_skill_respects_custom_agent_skill_whitelist(self, monkeypatch, tmp_path):
        from app.channels.manager import ChannelManager

        monkeypatch.setattr("app.channels.manager.load_agent_config", lambda name, *, user_id=None: SimpleNamespace(skills=["frontend-design"]))

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(
                bus=bus,
                store=store,
                default_session={"assistant_id": "analyst-agent"},
            )
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text == "Skill `/data-analysis` is not available for this agent."

        _run(go())

    def test_slash_skill_whitelist_loads_agent_config_for_the_resolved_owner(self, monkeypatch):
        """The per-user custom agent whitelist must be read from the same owner
        bucket the run uses. ``_resolve_run_params`` resolves that owner into
        ``run_context["user_id"]`` (per ``_channel_storage_user_id``, the single
        source of truth for run identity and storage), but the whitelist
        pre-check dropped it, so ``load_agent_config`` fell back to the dispatch
        loop's unset contextvar (``"default"``) — reading, or failing to find,
        the wrong user's agent config.
        """
        from app.channels.manager import ChannelManager

        captured: dict[str, object] = {}

        def spy_load_agent_config(name, *, user_id=None):
            captured["name"] = name
            captured["user_id"] = user_id
            return SimpleNamespace(skills=["data-analysis"])

        monkeypatch.setattr("app.channels.manager.load_agent_config", spy_load_agent_config)

        bus = MessageBus()
        store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
        manager = ChannelManager(bus=bus, store=store, default_session={"assistant_id": "analyst-agent"})

        # A bound connection: the owner resolves to a real, non-default bucket.
        msg = InboundMessage(
            channel_name="test",
            chat_id="chat1",
            user_id="platform-user",
            owner_user_id="owner-alice",
            text="/data-analysis go",
            msg_type=InboundMessageType.COMMAND,
        )

        expected_owner = manager._resolve_run_params(msg, "")[2].get("user_id")

        manager._resolve_available_skill_names(msg, "")

        assert expected_owner and expected_owner != "default"
        assert captured["user_id"] == expected_owner

    def test_slash_skill_whitelist_for_a_bound_message_ignores_the_json_store_mapping(self, monkeypatch, tmp_path):
        """A bound message's thread lives in the connection repository only
        (``lookup_thread_id``). When the repository has no mapping yet, the whitelist
        pre-check used to fall back to reading the JSON ``ChannelStore`` itself, so a
        legacy unbound mapping for the same chat — here a thread pinned to a
        frontend-only custom agent — decided which skills the bound user could run.
        """
        from app.channels.manager import ChannelManager

        loaded_agents: list[str] = []

        def spy_load_agent_config(name, *, user_id=None):
            loaded_agents.append(name)
            return SimpleNamespace(skills=["frontend-design"])

        monkeypatch.setattr("app.channels.manager.load_agent_config", spy_load_agent_config)

        class EmptyConnectionRepo:
            async def get_thread_id(self, connection_id, external_conversation_id, external_topic_id=None):
                return None

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            await store.set_thread_id("test", "chat1", "legacy-thread", user_id="platform-user")
            manager = ChannelManager(bus=bus, store=store, connection_repo=EmptyConnectionRepo())
            manager._remember_thread_agent("legacy-thread", "frontend-only")
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis")])

            routed_to_chat: list[InboundMessage] = []

            async def record_chat(msg, **kwargs):
                routed_to_chat.append(msg)

            manager._handle_chat = record_chat
            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            await manager._handle_command(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="platform-user",
                    connection_id="conn-1",
                    owner_user_id="owner-alice",
                    text="/data-analysis go",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            assert outbound_received == []
            assert len(routed_to_chat) == 1
            assert loaded_agents == []

        _run(go())

    def test_handle_command_slash_skill_reports_disabled_skill(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "data-analysis", enabled=False)])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text == "Skill `/data-analysis` is installed but disabled. Enable it before using slash activation."

        _run(go())

    def test_handle_command_uninstalled_slash_skill_stays_unknown_command(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "frontend-design")])

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text.startswith("Unknown command: /data-analysis.")

        _run(go())

    def test_handle_command_slash_skill_resolution_error_is_reported(self, monkeypatch, tmp_path):
        from app.channels.manager import SlashSkillCommandResolutionError

        def fail_resolution(text, available_skills=None, storage=None):
            raise SlashSkillCommandResolutionError("Failed to resolve slash skill command. Please check the skill configuration.")

        monkeypatch.setattr("app.channels.manager._resolve_slash_skill_command", fail_resolution)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            await store.set_thread_id("test", "chat1", "base-thread")
            await store.set_thread_id("test", "chat1", "topic-thread", topic_id="topic-1")

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/data-analysis analyze uploads/foo.csv",
                msg_type=InboundMessageType.COMMAND,
                topic_id="topic-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_not_called()
            assert outbound_received[0].text == "Failed to resolve slash skill command. Please check the skill configuration."
            assert outbound_received[0].thread_id == "topic-thread"

        _run(go())

    def test_handle_command_new(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            await store.set_thread_id("test", "chat1", "old-thread")

            mock_client = _make_mock_langgraph_client(thread_id="new-thread-456")
            manager._client = mock_client

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/new",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            new_thread = await store.get_thread_id("test", "chat1")
            assert new_thread == "new-thread-456"
            assert new_thread != "old-thread"
            assert "New conversation started" in outbound_received[0].text

            # threads.create should be called for /new
            mock_client.threads.create.assert_called_once()

        _run(go())

    def test_handle_command_agent_list_is_owner_scoped(self, monkeypatch, tmp_path):
        seen_user_ids = []

        def fake_list_custom_agents(*, user_id=None):
            seen_user_ids.append(user_id)
            return [
                SimpleNamespace(name="researcher", description="Researches sources"),
                SimpleNamespace(name="writer", description=""),
            ]

        monkeypatch.setattr("app.channels.manager.list_custom_agents", fake_list_custom_agents)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            outbound_received = []

            async def capture_outbound(message):
                outbound_received.append(message)

            bus.subscribe_outbound(capture_outbound)

            await manager._handle_command(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="platform-user",
                    owner_user_id="deerflow-user-1",
                    text="/agent list",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            assert seen_user_ids == ["deerflow-user-1"]
            assert outbound_received[0].text == ("Available agents:\n• lead_agent — Default agent\n• researcher — Researches sources\n• writer")

        _run(go())

    def test_handle_command_agent_use_starts_pinned_conversation(self, monkeypatch):
        from app.channels.manager import ChannelManager

        loaded = []

        def fake_load_agent_config(name, *, user_id=None):
            loaded.append((name, user_id))
            return SimpleNamespace(name=name)

        monkeypatch.setattr("app.channels.manager.load_agent_config", fake_load_agent_config)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "old-thread")
            manager = ChannelManager(bus=bus, store=store)
            mock_client = _make_mock_langgraph_client(thread_id="research-thread")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                owner_user_id="deerflow-user-1",
                text="/agent use Researcher",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_agent_command(msg, "use Researcher")

            assert loaded == [("researcher", "deerflow-user-1")]
            assert await store.get_thread_id("test", "chat1") == "research-thread"
            create_kwargs = mock_client.threads.create.call_args.kwargs
            assert create_kwargs["metadata"]["channel_agent_name"] == "researcher"
            assert create_kwargs["metadata"]["agent_name"] == "researcher"
            assert reply == "Agent 'researcher' selected. New conversation started."
            _, _, run_context = manager._resolve_run_params(msg, "research-thread")
            assert run_context["agent_name"] == "researcher"

        _run(go())

    @pytest.mark.parametrize("config_carrier", ["context", "configurable"])
    def test_agent_use_custom_agent_overrides_every_gateway_config_carrier(self, monkeypatch, config_carrier):
        """The command pin must win after the real Gateway config merge.

        Channel session config can carry ``agent_name`` in either RunnableConfig
        container.  Leaving an inherited value in one container makes Gateway's
        ``setdefault`` merge preserve a stale agent even though the command
        reports that the new agent was selected.
        """
        from app.channels.manager import ChannelManager
        from app.gateway.services import build_run_config, merge_run_context_overrides
        from deerflow.agents.lead_agent.agent import _get_runtime_config

        monkeypatch.setattr(
            "app.channels.manager.load_agent_config",
            lambda name, *, user_id=None: SimpleNamespace(name=name),
        )

        async def go():
            manager = ChannelManager(
                bus=MessageBus(),
                store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
                channel_sessions={
                    "test": {
                        "config": {config_carrier: {"agent_name": "configured-writer"}},
                    }
                },
            )
            manager._client = _make_mock_langgraph_client(thread_id="research-thread")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                owner_user_id="deerflow-user-1",
                text="/agent use researcher",
                msg_type=InboundMessageType.COMMAND,
            )

            await manager._handle_agent_command(msg, "use researcher")
            assistant_id, run_config, run_context = manager._resolve_run_params(msg, "research-thread")
            gateway_config = build_run_config(
                "research-thread",
                run_config,
                None,
                assistant_id=assistant_id,
            )
            merge_run_context_overrides(gateway_config, run_context, internal=True)

            assert gateway_config["configurable"]["agent_name"] == "researcher"
            assert gateway_config["context"]["agent_name"] == "researcher"
            assert _get_runtime_config(gateway_config)["agent_name"] == "researcher"

        _run(go())

    def test_selected_agent_is_restored_from_thread_metadata(self):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            manager = ChannelManager(
                bus=bus,
                store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
                channel_sessions={
                    "test": {
                        "assistant_id": "configured-writer",
                        "context": {"agent_name": "configured-context-agent"},
                    }
                },
            )
            mock_client = _make_mock_langgraph_client(thread_id="research-thread")
            mock_client.threads.get.return_value = {
                "thread_id": "research-thread",
                "metadata": {"channel_agent_name": "researcher"},
            }
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                owner_user_id="deerflow-user-1",
                text="Continue",
            )

            await manager._load_thread_agent(mock_client, msg, "research-thread")
            mock_client.threads.get.assert_awaited_once()
            _, _, run_context = manager._resolve_run_params(msg, "research-thread")
            assert run_context["agent_name"] == "researcher"

        _run(go())

    def test_agent_use_lead_agent_overrides_configured_default(self):
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(
                bus=bus,
                store=store,
                channel_sessions={"test": {"assistant_id": "configured-writer"}},
            )
            mock_client = _make_mock_langgraph_client(thread_id="default-thread")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/agent use lead_agent",
                msg_type=InboundMessageType.COMMAND,
            )

            await manager._handle_agent_command(msg, "use lead_agent")

            create_metadata = mock_client.threads.create.call_args.kwargs["metadata"]
            assert create_metadata["channel_agent_name"] == "lead_agent"
            assert "agent_name" not in create_metadata
            _, _, run_context = manager._resolve_run_params(msg, "default-thread")
            assert "agent_name" not in run_context

        _run(go())

    @pytest.mark.parametrize("config_carrier", ["context", "configurable"])
    def test_agent_use_lead_agent_clears_every_gateway_config_carrier(self, config_carrier):
        """Resetting to lead_agent must remove every inherited custom-agent pin."""
        from app.channels.manager import ChannelManager
        from app.gateway.services import build_run_config, merge_run_context_overrides
        from deerflow.agents.lead_agent.agent import _get_runtime_config

        async def go():
            manager = ChannelManager(
                bus=MessageBus(),
                store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
                channel_sessions={
                    "test": {
                        "config": {config_carrier: {"agent_name": "configured-writer"}},
                    }
                },
            )
            manager._client = _make_mock_langgraph_client(thread_id="default-thread")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/agent use lead_agent",
                msg_type=InboundMessageType.COMMAND,
            )

            await manager._handle_agent_command(msg, "use lead_agent")
            assistant_id, run_config, run_context = manager._resolve_run_params(msg, "default-thread")
            gateway_config = build_run_config(
                "default-thread",
                run_config,
                None,
                assistant_id=assistant_id,
            )
            merge_run_context_overrides(gateway_config, run_context, internal=True)

            assert "agent_name" not in gateway_config["configurable"]
            assert "agent_name" not in gateway_config["context"]
            assert "agent_name" not in _get_runtime_config(gateway_config)

        _run(go())

    def test_handle_command_model_pin_persists_to_thread_metadata(self, monkeypatch):
        from app.channels.manager import ChannelManager
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME

        _mock_gateway_models(monkeypatch, ["model-a", "model-b"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                owner_user_id="deerflow-user-1",
                text="/model model-b",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "model-b")

            assert reply == "Model 'model-b' selected. It applies to this conversation from the next message."
            update_kwargs = mock_client.threads.update.call_args.kwargs
            assert update_kwargs["metadata"]["channel_model_name"] == "model-b"
            assert update_kwargs["headers"][INTERNAL_OWNER_USER_ID_HEADER_NAME] == "deerflow-user-1"
            _, _, run_context = manager._resolve_run_params(msg, "thread-1")
            assert run_context["model_name"] == "model-b"

        _run(go())

    @pytest.mark.parametrize("config_carrier", ["context", "configurable"])
    def test_model_pin_overrides_every_gateway_config_carrier(self, monkeypatch, config_carrier):
        """A /model pin must win after the real Gateway config merge.

        ``merge_run_context_overrides`` copies body.context into both
        RunnableConfig containers with ``setdefault``, so a session-configured
        ``model_name`` in either container would shadow a pin that only lives
        in body.context.
        """
        from app.channels.manager import ChannelManager
        from app.gateway.services import build_run_config, merge_run_context_overrides
        from deerflow.agents.lead_agent.agent import _get_runtime_config

        _mock_gateway_models(monkeypatch, ["model-a", "model-b"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={
                    "test": {
                        "context": {"model_name": "session-model"},
                        "config": {config_carrier: {"model_name": "configured-model"}},
                    }
                },
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model model-b",
                msg_type=InboundMessageType.COMMAND,
            )

            await manager._handle_model_command(msg, "model-b")
            assistant_id, run_config, run_context = manager._resolve_run_params(msg, "thread-1")
            gateway_config = build_run_config("thread-1", run_config, None, assistant_id=assistant_id)
            merge_run_context_overrides(gateway_config, run_context, internal=True)

            assert gateway_config["configurable"]["model_name"] == "model-b"
            assert gateway_config["context"]["model_name"] == "model-b"
            assert _get_runtime_config(gateway_config)["model_name"] == "model-b"

        _run(go())

    def test_model_command_rejects_unknown_model(self, monkeypatch):
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model nope",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "nope")

            assert reply == "Unknown model 'nope'. Available models:\n• model-a"
            mock_client.threads.update.assert_not_called()
            _, _, run_context = manager._resolve_run_params(msg, "thread-1")
            assert "model_name" not in run_context

        _run(go())

    def test_model_default_clears_pin(self):
        from app.channels.manager import CHANNEL_MODEL_METADATA_KEY, ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            manager._thread_model_names["thread-1"] = "model-b"
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model default",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "default")

            assert reply == "Model selection reset. This conversation now follows the configured default."
            update_kwargs = mock_client.threads.update.call_args.kwargs
            assert update_kwargs["metadata"][CHANNEL_MODEL_METADATA_KEY] is None
            _, _, run_context = manager._resolve_run_params(msg, "thread-1")
            assert "model_name" not in run_context

        _run(go())

    def test_model_command_requires_active_conversation(self):
        from app.channels.manager import ChannelManager

        async def go():
            manager = ChannelManager(
                bus=MessageBus(),
                store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
            )
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model model-a",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "model-a")

            assert reply == "No active conversation. Send a message first, then use /model."
            mock_client.threads.update.assert_not_called()

        _run(go())

    def test_model_pin_restored_from_thread_metadata(self):
        """After a Gateway restart the pin comes back from durable thread metadata."""
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(return_value={"thread_id": "thread-1", "metadata": {"channel_model_name": "model-b"}})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            pinned = await manager._load_thread_model(mock_client, msg, "thread-1")

            assert pinned == "model-b"
            _, _, run_context = manager._resolve_run_params(msg, "thread-1")
            assert run_context["model_name"] == "model-b"
            # Second read hits the cache and does not re-fetch.
            mock_client.threads.get.reset_mock()
            assert await manager._load_thread_model(mock_client, msg, "thread-1") == "model-b"
            mock_client.threads.get.assert_not_called()

        _run(go())

    def test_model_status_reports_pin_and_sources(self):
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": {"context": {"model_name": "session-model"}}},
            )
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(return_value={"thread_id": "thread-1", "metadata": {"channel_model_name": "model-b"}})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: model-b (pinned for this conversation). Use /model default to reset."

            # Cleared pin -> the session-configured model is reported.
            manager._remember_thread_model("thread-1", None)
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: session-model (from session configuration)."

            # No thread, no session config -> server default.
            manager2 = ChannelManager(
                bus=MessageBus(),
                store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
            )
            reply = await manager2._handle_model_command(msg, "")
            assert reply == "Current model: server default. Use /models to list available models."

        _run(go())

    def test_model_status_reads_configurable_carrier(self):
        """Session layers can pin model_name under config.configurable too; the
        status reply must report it instead of falling back to 'server default'."""
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": {"config": {"configurable": {"model_name": "configured-model"}}}},
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")

            assert reply == "Current model: configured-model (from session configuration)."

        _run(go())

    def test_model_status_mirrors_runtime_precedence(self):
        """Layer order (default < channel < user) applies within each carrier,
        and the context carrier beats configurable (_get_runtime_config)."""
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                default_session={
                    "context": {"model_name": "default-ctx"},
                    "config": {"configurable": {"model_name": "default-cfg"}},
                },
                channel_sessions={"test": {"context": {"model_name": "channel-ctx"}}},
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            # Within the context carrier, the channel layer beats the default layer.
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: channel-ctx (from session configuration)."

            # A user-layer configurable entry cannot shadow a channel-layer context entry.
            manager._channel_sessions["test"].setdefault("users", {}).setdefault("platform-user", {})["config"] = {"configurable": {"model_name": "user-cfg"}}
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: channel-ctx (from session configuration)."

            # A user-layer context entry wins over every configurable entry.
            manager._channel_sessions["test"]["users"]["platform-user"]["context"] = {"model_name": "user-ctx"}
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: user-ctx (from session configuration)."

        _run(go())

    def test_fresh_model_pin_survives_cache_eviction_during_cold_load(self, monkeypatch):
        """A cold metadata GET racing a successful /model write plus a
        clear-on-pressure eviction must not publish its stale snapshot: the
        generation guard refetches after invalidation, so the committed pin
        survives in the cache exactly as it does in durable metadata."""
        from app.channels.manager import ChannelManager

        monkeypatch.setattr("app.channels.manager.IN_PROCESS_CACHE_MAX_ENTRIES", 1)

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            get_started = asyncio.Event()
            release_get = asyncio.Event()
            responses = [
                {"thread_id": "thread-1", "metadata": {}},  # stale pre-pin snapshot
                {"thread_id": "thread-1", "metadata": {"channel_model_name": "new-model"}},
            ]

            async def gated_get(tid, **kwargs):
                if len(responses) > 1:
                    get_started.set()
                    await release_get.wait()
                return responses.pop(0)

            mock_client.threads.get = AsyncMock(side_effect=gated_get)

            load = asyncio.create_task(manager._load_thread_model(mock_client, msg, "thread-1"))
            await get_started.wait()
            # A successful /model write commits, then clear-on-pressure evicts it.
            manager._remember_thread_model("thread-1", "new-model")
            manager._remember_thread_model("other-thread", "x")
            manager._remember_thread_model("third-thread", "y")  # cap=1: len 2 > 1 → clear()
            assert "thread-1" not in manager._thread_model_names
            release_get.set()

            assert await load == "new-model"
            assert manager._thread_model_names["thread-1"] == "new-model"
            assert mock_client.threads.get.await_count == 2

        _run(go())

    def test_model_status_resolves_context_carried_agent(self, monkeypatch):
        """A session-carried agent_name (context carrier) resolves that agent's
        configured model: the runtime honors the same carrier, so /model must
        match the next run instead of reporting server default."""
        from app.channels.manager import ChannelManager

        def fake_load_agent_config(name, *, user_id=None):
            assert name == "coder"
            return SimpleNamespace(model="coder-model")

        monkeypatch.setattr("app.channels.manager.load_agent_config", fake_load_agent_config)

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": {"context": {"agent_name": "coder"}}},
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: coder-model (from agent configuration)."

        _run(go())

    def test_model_status_context_agent_beats_session_assistant_id(self, monkeypatch):
        """assistant_id from a session layer loses to a context-carried
        agent_name: the run path only defaults the assistant-derived name into
        context (setdefault), so the carrier wins — and the status must too."""
        from app.channels.manager import ChannelManager

        configs = {"coder": "coder-model", "writer": "writer-model"}

        def fake_load_agent_config(name, *, user_id=None):
            return SimpleNamespace(model=configs[name])

        monkeypatch.setattr("app.channels.manager.load_agent_config", fake_load_agent_config)

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": {"assistant_id": "writer", "context": {"agent_name": "coder"}}},
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: coder-model (from agent configuration)."

        _run(go())

    def test_model_status_thread_agent_pin_beats_context_agent(self, monkeypatch):
        """An explicit thread pin overwrites every carrier
        (_apply_explicit_agent_choice), so it beats a context-carried
        agent_name in the status reply too."""
        from app.channels.manager import ChannelManager

        configs = {"coder": "coder-model", "writer": "writer-model"}

        def fake_load_agent_config(name, *, user_id=None):
            return SimpleNamespace(model=configs[name])

        monkeypatch.setattr("app.channels.manager.load_agent_config", fake_load_agent_config)

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": {"context": {"agent_name": "coder"}}},
            )
            manager._thread_agent_names["thread-1"] = "writer"
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: writer-model (from agent configuration)."

        _run(go())

    def test_handle_chat_continues_when_model_pin_preload_fails(self):
        """A transient pin-lookup failure on a reused thread must not surface as
        the generic error reply; the message is processed without the pin."""
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "test-thread-123", topic_id="topic1")
            manager = ChannelManager(bus=bus, store=store)
            manager._client = _make_mock_langgraph_client()

            async def raising_pin_load(client, msg, thread_id):
                raise RuntimeError("transient gateway failure")

            manager._load_thread_model = raising_pin_load
            outbound_received = []

            async def capture_outbound(message):
                outbound_received.append(message)

            bus.subscribe_outbound(capture_outbound)
            await manager.start()
            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="user1",
                    text="hi",
                    topic_id="topic1",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            manager._client.runs.wait.assert_called_once()
            assert outbound_received[0].text == "Hello from agent!"

        _run(go())

    def test_model_pin_write_wins_over_in_flight_cold_load(self, monkeypatch):
        """A /model write committed while a cold threads.get is in flight must
        survive: the older GET snapshot must never overwrite the fresh cache."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a", "model-b"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")

            get_started = asyncio.Event()
            release_get = asyncio.Event()

            async def delayed_get(tid, **kwargs):
                get_started.set()
                await release_get.wait()
                # The GET returns metadata captured before the pin was written.
                return {"thread_id": tid, "metadata": {}}

            mock_client.threads.get = delayed_get
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model model-b",
                msg_type=InboundMessageType.COMMAND,
            )

            load_task = asyncio.create_task(manager._load_thread_model(mock_client, msg, "thread-1"))
            await get_started.wait()
            pin_task = asyncio.create_task(manager._handle_model_command(msg, "model-b"))
            # Without serialization the pin commits now; releasing the GET then
            # lets the stale snapshot clobber the cache.
            await asyncio.sleep(0.05)
            release_get.set()
            loaded, pin_reply = await asyncio.gather(load_task, pin_task)

            assert pin_reply == "Model 'model-b' selected. It applies to this conversation from the next message."
            assert manager._thread_model_names["thread-1"] == "model-b"
            _, _, run_context = manager._resolve_run_params(msg, "thread-1")
            assert run_context["model_name"] == "model-b"

        _run(go())

    @pytest.mark.parametrize(
        ("channel_layer", "expected"),
        [
            # config.context survives build_run_config and beats every other carrier.
            (
                {
                    "context": {"model_name": "ctx-model"},
                    "config": {
                        "context": {"model_name": "cfg-ctx-model"},
                        "configurable": {"model_name": "cfg-conf-model"},
                    },
                },
                "cfg-ctx-model",
            ),
            # No config.context: the top-level context carrier beats configurable.
            (
                {
                    "context": {"model_name": "ctx-model"},
                    "config": {"configurable": {"model_name": "cfg-conf-model"}},
                },
                "ctx-model",
            ),
            # Only configurable: it is what the run uses.
            ({"config": {"configurable": {"model_name": "cfg-conf-model"}}}, "cfg-conf-model"),
            # Only config.context.
            ({"config": {"context": {"model_name": "cfg-ctx-model"}}}, "cfg-ctx-model"),
        ],
    )
    def test_model_status_matches_merged_runtime_config(self, channel_layer, expected):
        """The /model status reply must equal the model in the real merged runtime config."""
        from app.channels.manager import ChannelManager
        from app.gateway.services import build_run_config, merge_run_context_overrides
        from deerflow.agents.lead_agent.agent import _get_runtime_config

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={"test": channel_layer},
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reported, _ = await manager._resolve_configured_model_name(manager._client, msg, "thread-1")

            # Replay the manager's run params through the real Gateway merge.
            _, run_config, run_context = manager._resolve_run_params(msg, "thread-1")
            gateway_config = build_run_config("thread-1", run_config, None)
            merge_run_context_overrides(gateway_config, run_context, internal=True)
            runtime_model = _get_runtime_config(gateway_config).get("model_name")

            assert reported == runtime_model == expected

        _run(go())

    def test_model_status_mirrors_nested_carrier_replacement(self):
        """A later session layer carrying a carrier key replaces it wholesale
        (shallow merge); the status must not resurrect the replaced value."""
        from app.channels.manager import ChannelManager
        from app.gateway.services import build_run_config, merge_run_context_overrides
        from deerflow.agents.lead_agent.agent import _get_runtime_config

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(
                bus=MessageBus(),
                store=store,
                channel_sessions={
                    "test": {
                        "config": {"configurable": {"model_name": "chan-cfg"}},
                        "users": {"platform-user": {"config": {"configurable": {}}}},
                    }
                },
            )
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reported, _ = await manager._resolve_configured_model_name(manager._client, msg, "thread-1")

            _, run_config, run_context = manager._resolve_run_params(msg, "thread-1")
            gateway_config = build_run_config("thread-1", run_config, None)
            merge_run_context_overrides(gateway_config, run_context, internal=True)
            runtime_model = _get_runtime_config(gateway_config).get("model_name")

            assert reported is None and runtime_model is None
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: server default. Use /models to list available models."

        _run(go())

    def test_model_status_reports_custom_agent_model(self, monkeypatch):
        """A conversation pinned to a custom agent whose config sets ``model:``
        runs that model — the agent factory falls back to it when the request
        carries none — so the status reply must report it, not 'server default'."""
        from types import SimpleNamespace

        from app.channels import manager as manager_module
        from app.channels.manager import ChannelManager

        monkeypatch.setattr(
            manager_module,
            "load_agent_config",
            lambda name, *, user_id=None: SimpleNamespace(model="agent-model"),
        )

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store, channel_sessions={"test": {}})
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(return_value={"thread_id": "thread-1", "metadata": {"channel_agent_name": "coder"}})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")

            assert reply == "Current model: agent-model (from agent configuration)."
            # Session layer wins over the agent fallback (requested > agent_model_name).
            manager._channel_sessions["test"]["context"] = {"model_name": "session-model"}
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: session-model (from session configuration)."

        _run(go())

    def test_model_status_agent_without_configured_model(self, monkeypatch):
        """A custom agent with no ``model:`` (or an unloadable config) leaves the
        conversation on the server default; the status must say so, not crash."""
        from types import SimpleNamespace

        from app.channels import manager as manager_module
        from app.channels.manager import ChannelManager

        monkeypatch.setattr(
            manager_module,
            "load_agent_config",
            lambda name, *, user_id=None: SimpleNamespace(model=None),
        )

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(return_value={"thread_id": "thread-1", "metadata": {"channel_agent_name": "coder"}})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")

            assert reply == "Current model: server default. Use /models to list available models."

            # An unloadable agent config (deleted agent) degrades the same way.
            def _raise(name, *, user_id=None):
                raise FileNotFoundError(name)

            monkeypatch.setattr(manager_module, "load_agent_config", _raise)
            reply = await manager._handle_model_command(msg, "")
            assert reply == "Current model: server default. Use /models to list available models."

        _run(go())

    def test_model_pin_write_does_not_wait_for_in_flight_cold_load(self, monkeypatch):
        """The cold threads.get runs outside _model_pin_lock: a /model write must
        commit while a slow GET is still in flight instead of queueing behind it,
        and the finished GET must then lose to the committed write."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["new-model"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            get_started = asyncio.Event()
            release_get = asyncio.Event()

            async def slow_get(thread_id, **kwargs):
                get_started.set()
                await release_get.wait()
                return {"thread_id": thread_id, "metadata": {"channel_model_name": "old-model"}}

            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(side_effect=slow_get)
            mock_client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            load_task = asyncio.ensure_future(manager._load_thread_model(mock_client, msg, "thread-1"))
            await get_started.wait()
            # With the GET outside the pin lock this write completes without
            # releasing the blocked GET.
            reply = await asyncio.wait_for(manager._handle_model_command(msg, "new-model"), timeout=5)
            assert reply == "Model 'new-model' selected. It applies to this conversation from the next message."
            assert manager._thread_model_names["thread-1"] == "new-model"
            # The stale snapshot arriving after the write must not overwrite it.
            release_get.set()
            assert await load_task == "new-model"
            assert manager._thread_model_names["thread-1"] == "new-model"

        _run(go())

    def test_models_command_omits_pin_footer_on_fetch_failure(self, monkeypatch):
        """The pin footer decorates only a successful listing — a failed fetch
        must not advertise a pin next to an error that lists nothing."""
        from app.channels.manager import ChannelManager

        async def _raise(path, *, msg=None):
            raise RuntimeError("gateway down")

        monkeypatch.setattr(ChannelManager, "_fetch_gateway_json", _raise)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001")
            manager._thread_model_names["thread-1"] = "model-b"
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            outbound_received = []
            bus.subscribe_outbound(outbound_received.append)

            await manager._handle_command(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="platform-user",
                    text="/models",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            assert outbound_received[0].text == "Failed to fetch models information."

        _run(go())

    def test_stale_model_pin_admission_failure_resets_pin(self, monkeypatch):
        """A run rejected because the pinned model left the allowlist must not
        leave the conversation bricked: the rejected selection is cleared
        (durable write plus cache) and the reply names the recovery."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            manager._remember_thread_model("thread-1", "gone-model")
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            recovery = await manager._stale_pin_recovery(msg, _make_allowlist_exc("gone-model"), expected_pin="gone-model", thread_id="thread-1")

            assert recovery is not None and recovery.resolved is True
            text = recovery.text
            assert "gone-model" in text and "/model" in text
            assert "not processed" in text
            assert manager._thread_model_names["thread-1"] is None
            mock_client.threads.update.assert_awaited_once()
            assert mock_client.threads.update.await_args.kwargs["metadata"] == {"channel_model_name": None}

        _run(go())

    def test_stale_pin_recovery_does_not_erase_replacement_pin(self, monkeypatch):
        """A delayed rejection for an old pin must not clear a newer selection
        committed while the rejected run was in flight."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            # The replacement selection is current; the failed run used gone-model.
            manager._remember_thread_model("thread-1", "model-b")
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            recovery = await manager._stale_pin_recovery(msg, _make_allowlist_exc("gone-model"), expected_pin="gone-model", thread_id="thread-1")

            assert recovery is not None and recovery.resolved is True
            text = recovery.text
            assert "gone-model" in text and "model-b" in text and "unchanged" in text
            assert manager._thread_model_names["thread-1"] == "model-b"
            mock_client.threads.update.assert_not_awaited()

        _run(go())

    def test_stale_pin_recovery_rechecks_pin_under_the_lock(self, monkeypatch):
        """The under-lock re-check is the last line of defense: a /model write
        that commits while recovery waits on _model_pin_lock must win over the
        stale rejection. Without it, recovery persists a clear that silently
        erases the user's fresh selection from durable metadata. (The sibling
        test covers replacement visible at read time; this one covers the
        replacement landing in the lock-wait window — the only window the
        re-check exists for, and the one the background drain task is most
        exposed to since it holds no serialized-run lock.)"""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            manager._remember_thread_model("thread-1", "gone-model")
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            # Hold the lock like an in-flight /model write does; recovery
            # reads the stale cache value, then parks on the lock.
            await manager._model_pin_lock.acquire()
            recovery_task = asyncio.create_task(manager._stale_pin_recovery(msg, _make_allowlist_exc("gone-model"), expected_pin="gone-model", thread_id="thread-1"))
            # Everything before the lock is synchronous, so one yield parks
            # recovery on the acquire; the simulated write then publishes its
            # value under the lock exactly like the real /model path.
            await asyncio.sleep(0)
            manager._remember_thread_model("thread-1", "new-model")
            manager._model_pin_lock.release()

            recovery = await recovery_task

            # The re-check saw the newer pin: recovery persisted nothing, and
            # the user's fresh selection survives — cache and durable alike.
            assert recovery is not None and recovery.resolved is True
            mock_client.threads.update.assert_not_awaited()
            assert manager._thread_model_names["thread-1"] == "new-model"
            assert "new-model" in recovery.text and "unchanged" in recovery.text

        _run(go())

    def test_stale_pin_recovery_ignores_other_failures(self, monkeypatch):
        """Only the allowlist rejection for the run's own selection is handled:
        other errors, unknown selections, and config-caused rejections are not."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            # Unrelated error.
            assert await manager._stale_pin_recovery(msg, RuntimeError("boom"), expected_pin="gone-model", thread_id="thread-1") is None
            # Allowlist rejection, but the caller cannot name the run's selection.
            assert await manager._stale_pin_recovery(msg, _make_allowlist_exc("gone-model"), expected_pin=None, thread_id="thread-1") is None
            # Allowlist rejection for a selection this thread does not hold
            # (session-config-caused): nothing to clear, and the reply names
            # the configuration source instead of claiming a default takeover.
            recovery = await manager._stale_pin_recovery(msg, _make_allowlist_exc("cfg-model"), expected_pin="cfg-model", thread_id="thread-1")
            assert recovery is not None and recovery.resolved is False
            text = recovery.text
            assert "cfg-model" in text and "session configuration" in text
            assert "configured default" not in text

        _run(go())

    def test_streaming_chat_recovers_stale_model_pin(self, monkeypatch):
        """Streaming channels never reach _handle_message's generic handler:
        start_run's 400 surfaces inside _handle_streaming_chat, which must clear
        the stale pin and deliver the recovery as its single final outbound."""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            bus = MessageBus()
            outbounds: list[OutboundMessage] = []
            bus.subscribe_outbound(outbounds.append)
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=bus, store=store)
            manager._remember_thread_model("thread-1", "gone-model")
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})

            def failing_stream(*args, **kwargs):
                async def gen():
                    raise _make_allowlist_exc("gone-model")
                    yield  # pragma: no cover

                return gen()

            mock_client.runs.stream = failing_stream
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="hello",
            )

            await manager._handle_streaming_chat(
                mock_client,
                msg,
                "thread-1",
                "lead_agent",
                {"configurable": {"thread_id": "thread-1"}},
                {"model_name": "gone-model", "thread_id": "thread-1"},
                {"role": "user", "content": "hello"},
            )

            finals = [o for o in outbounds if o.is_final]
            assert len(finals) == 1
            assert "gone-model" in finals[0].text and "/model" in finals[0].text
            assert "An error occurred while processing your request" not in finals[0].text
            assert manager._thread_model_names["thread-1"] is None
            mock_client.threads.update.assert_awaited_once()
            assert mock_client.threads.update.await_args.kwargs["metadata"] == {"channel_model_name": None}

        _run(go())

    def test_models_command_marks_current_pin(self, monkeypatch):
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a", "model-b"])

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001")
            manager._thread_model_names["thread-1"] = "model-b"
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            outbound_received = []

            async def capture_outbound(message):
                outbound_received.append(message)

            bus.subscribe_outbound(capture_outbound)

            await manager._handle_command(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="platform-user",
                    text="/models",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            assert outbound_received[0].text == ("Available models:\n• model-a\n• model-b\nCurrent conversation model: model-b (pinned via /model)")

        _run(go())

    def test_models_command_skips_malformed_entries(self, monkeypatch):
        """A malformed entry in the Gateway payload must not turn /models into
        the generic internal-error reply: the listing renders the valid names,
        mirroring the guarded comprehension in _handle_model_command."""
        from app.channels.manager import ChannelManager

        async def _payload(self, path, *, msg=None):
            return {"models": [{"name": "model-a"}, {"broken": True}, "garbage", 42]}

        monkeypatch.setattr(ChannelManager, "_fetch_gateway_json", _payload)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001")
            manager._client = _make_mock_langgraph_client(thread_id="thread-1")
            outbound_received = []

            async def capture_outbound(message):
                outbound_received.append(message)

            bus.subscribe_outbound(capture_outbound)

            await manager._handle_command(
                InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="platform-user",
                    text="/models",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            assert outbound_received[0].text == "Available models:\n• model-a"

        _run(go())

    def test_model_command_usage_rejects_multiple_args(self):
        """`/model a b` is rejected with usage text before any I/O happens."""
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model model-a model-b",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "model-a model-b")

            assert reply == "Usage: /model [<name>|default]"
            mock_client.threads.update.assert_not_called()

        _run(go())

    def test_model_status_degrades_when_pin_lookup_fails(self):
        """A Gateway failure while reading the pin must not bubble into the
        generic message error handler — the status reply degrades to unknown."""
        from app.channels.manager import ChannelManager

        async def go():
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            await store.set_thread_id("test", "chat1", "thread-1")
            manager = ChannelManager(bus=MessageBus(), store=store)
            mock_client = _make_mock_langgraph_client(thread_id="thread-1")
            mock_client.threads.get = AsyncMock(side_effect=RuntimeError("gateway down"))
            manager._client = mock_client
            msg = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="platform-user",
                text="/model",
                msg_type=InboundMessageType.COMMAND,
            )

            reply = await manager._handle_model_command(msg, "")

            assert reply == "Current model: unknown. Use /models to list available models."
            mock_client.threads.update.assert_not_called()

        _run(go())

    def test_each_topic_creates_new_thread(self, tmp_path):
        """Messages with distinct topic_ids should each create a new DeerFlow thread."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            # Return a different thread_id for each create call
            thread_ids = iter(["thread-1", "thread-2"])

            async def create_thread(**kwargs):
                return {"thread_id": next(thread_ids)}

            mock_client = _make_mock_langgraph_client()
            mock_client.threads.create = AsyncMock(side_effect=create_thread)
            manager._client = mock_client

            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager.start()

            # Send two messages with different topic_ids (e.g. group chat, each starts a new topic)
            for i, text in enumerate(["first", "second"]):
                await bus.publish_inbound(
                    InboundMessage(
                        channel_name="test",
                        chat_id="chat1",
                        user_id="user1",
                        text=text,
                        topic_id=f"topic-{i}",
                    )
                )
            await _wait_for(lambda: mock_client.runs.wait.call_count >= 2)
            await manager.stop()

            # threads.create should be called twice (different topics)
            assert mock_client.threads.create.call_count == 2

            # runs.wait should be called twice with different thread_ids
            assert mock_client.runs.wait.call_count == 2
            wait_thread_ids = [c[0][0] for c in mock_client.runs.wait.call_args_list]
            assert "thread-1" in wait_thread_ids
            assert "thread-2" in wait_thread_ids

        _run(go())

    def test_same_topic_reuses_thread(self, monkeypatch, tmp_path):
        """Messages with the same topic_id should reuse the same DeerFlow thread."""
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client(thread_id="topic-thread-1")
            manager._client = mock_client

            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager.start()

            # Send two messages with the same topic_id (simulates replies in a thread)
            for text in ["first message", "follow-up"]:
                msg = InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="user1",
                    text=text,
                    topic_id="topic-root-123",
                )
                await bus.publish_inbound(msg)

            await _wait_for(lambda: mock_client.runs.wait.call_count >= 2)
            await manager.stop()

            # threads.create should be called only ONCE (second message reuses the thread)
            mock_client.threads.create.assert_called_once()
            mock_client.threads.update.assert_called_once_with(
                "topic-thread-1",
                metadata={
                    "channel_source": {
                        "type": "im_channel",
                        "provider": "test",
                        "chat_id": "chat1",
                        "topic_id": "topic-root-123",
                    }
                },
            )

            # Both runs.wait calls should use the same thread_id
            assert mock_client.runs.wait.call_count == 2
            for call in mock_client.runs.wait.call_args_list:
                assert call[0][0] == "topic-thread-1"

        _run(go())

    def test_none_topic_reuses_thread(self, tmp_path):
        """Messages with topic_id=None should reuse the same thread (e.g. a private/direct chat)."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client(thread_id="private-thread-1")
            manager._client = mock_client

            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager.start()

            # Send two messages with topic_id=None (simulates a private/direct chat)
            for text in ["hello", "what did I just say?"]:
                msg = InboundMessage(
                    channel_name="slack",
                    chat_id="chat1",
                    user_id="user1",
                    text=text,
                    topic_id=None,
                )
                await bus.publish_inbound(msg)

            await _wait_for(lambda: mock_client.runs.wait.call_count >= 2)
            await manager.stop()

            # threads.create should be called only ONCE (second message reuses the thread)
            mock_client.threads.create.assert_called_once()

            # Both runs.wait calls should use the same thread_id
            assert mock_client.runs.wait.call_count == 2
            for call in mock_client.runs.wait.call_args_list:
                assert call[0][0] == "private-thread-1"

        _run(go())

    def test_different_topics_get_different_threads(self, tmp_path):
        """Messages with different topic_ids should create separate threads."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            thread_ids = iter(["thread-A", "thread-B"])

            async def create_thread(**kwargs):
                return {"thread_id": next(thread_ids)}

            mock_client = _make_mock_langgraph_client()
            mock_client.threads.create = AsyncMock(side_effect=create_thread)
            manager._client = mock_client

            bus.subscribe_outbound(lambda msg: None)
            await manager.start()

            # Send messages with different topic_ids
            for topic in ["topic-1", "topic-2"]:
                msg = InboundMessage(
                    channel_name="test",
                    chat_id="chat1",
                    user_id="user1",
                    text="hi",
                    topic_id=topic,
                )
                await bus.publish_inbound(msg)

            await _wait_for(lambda: mock_client.runs.wait.call_count >= 2)
            await manager.stop()

            # threads.create called twice (different topics)
            assert mock_client.threads.create.call_count == 2

            # runs.wait used different thread_ids
            wait_thread_ids = [c[0][0] for c in mock_client.runs.wait.call_args_list]
            assert set(wait_thread_ids) == {"thread-A", "thread-B"}

        _run(go())

    def test_handle_command_bootstrap_with_text(self, tmp_path):
        """/bootstrap <text> should route to chat with is_bootstrap=True in run_context."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/bootstrap setup my workspace",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            # Should go through the chat path (runs.wait), not the command reply path
            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args

            # The text sent to the agent should be the part after /bootstrap
            assert call_args[1]["input"]["messages"][0]["content"] == "setup my workspace"

            # run_context should contain is_bootstrap=True
            assert call_args[1]["context"]["is_bootstrap"] is True

            # Normal context fields should still be present
            assert "thread_id" in call_args[1]["context"]

            # Should get the agent response (not a command reply)
            assert outbound_received[0].text == "Hello from agent!"

        _run(go())

    def test_handle_command_bootstrap_without_text(self, tmp_path):
        """/bootstrap with no text should use a default message."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/bootstrap",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            mock_client.runs.wait.assert_called_once()
            call_args = mock_client.runs.wait.call_args

            # Default text should be used when no text is provided
            assert call_args[1]["input"]["messages"][0]["content"] == "Initialize workspace"
            assert call_args[1]["context"]["is_bootstrap"] is True

        _run(go())

    def test_handle_command_bootstrap_feishu_uses_streaming(self, monkeypatch, tmp_path):
        """/bootstrap from feishu should go through the streaming path."""
        monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            stream_events = [
                _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "hello"},
                            {"type": "ai", "content": "Bootstrap done"},
                        ],
                        "artifacts": [],
                    },
                ),
            ]

            mock_client = _make_mock_langgraph_client()
            mock_client.runs.stream = MagicMock(return_value=_make_async_iterator(stream_events))
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat1",
                user_id="user1",
                text="/bootstrap hello",
                msg_type=InboundMessageType.COMMAND,
                thread_ts="om-source-1",
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: any(m.is_final for m in outbound_received))
            await manager.stop()

            # Should use streaming path (runs.stream, not runs.wait)
            mock_client.runs.stream.assert_called_once()
            call_args = mock_client.runs.stream.call_args

            assert call_args[1]["input"]["messages"][0]["content"] == "hello"
            assert call_args[1]["config"]["configurable"]["checkpoint_ns"] == ""
            assert call_args[1]["config"]["configurable"]["thread_id"] == "test-thread-123"
            assert call_args[1]["context"]["is_bootstrap"] is True

            # Final message should be published
            final_msgs = [m for m in outbound_received if m.is_final]
            assert len(final_msgs) == 1
            assert final_msgs[0].text == "Bootstrap done"

        _run(go())

    def test_handle_command_bootstrap_creates_thread_if_needed(self, tmp_path):
        """/bootstrap should create a new thread when none exists."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client(thread_id="bootstrap-thread")
            manager._client = mock_client

            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/bootstrap init",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            # A thread should be created
            mock_client.threads.create.assert_called_once()
            assert await store.get_thread_id("test", "chat1") == "bootstrap-thread"

        _run(go())

    def test_help_includes_bootstrap(self, tmp_path):
        """/help output should mention /bootstrap."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager.start()

            inbound = InboundMessage(
                channel_name="test",
                chat_id="chat1",
                user_id="user1",
                text="/help",
                msg_type=InboundMessageType.COMMAND,
            )
            await bus.publish_inbound(inbound)
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert "/bootstrap" in outbound_received[0].text

        _run(go())


class TestResolveRunParamsUserId:
    """Regression for PR #3294: channel identity must reach ``run_context``
    while staying safe for user-scoped filesystem buckets.
    """

    def _manager(self):
        from app.channels.manager import ChannelManager

        bus = MessageBus()
        store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
        return ChannelManager(bus=bus, store=store)

    def test_safe_user_id_is_passed_through(self, monkeypatch):
        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        msg = InboundMessage(channel_name="telegram", chat_id="c", user_id="123456", text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == "123456"
        assert run_context["channel_user_id"] == "123456"

    def test_resolve_run_params_plumbs_channel_name_into_run_context(self):
        """``channel_name`` must land on ``run_context`` so in-graph code can
        gate tool exposure on it.

        Concretely: the lead-agent factory withholds the ``update_agent``
        tool from runs whose ``run_context["channel_name"]`` is webhook-shaped
        (currently ``"github"``). If this plumbing regresses, the factory
        loses the only signal it has to make that decision and webhook
        runs silently regain a privilege-escalation path.
        """
        manager = self._manager()

        gh_msg = InboundMessage(channel_name="github", chat_id="acme/widget", user_id="alice", text="hi")
        _, _, gh_ctx = manager._resolve_run_params(gh_msg, "thread-1")
        assert gh_ctx["channel_name"] == "github"

        tg_msg = InboundMessage(channel_name="telegram", chat_id="c", user_id="42", text="hi")
        _, _, tg_ctx = manager._resolve_run_params(tg_msg, "thread-2")
        assert tg_ctx["channel_name"] == "telegram"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"user_id": "U-platform", "owner_user_id": "deerflow-user-1"},  # bound
            {"user_id": "U-platform"},  # unbound auth-enabled
            {"user_id": "feishu|ou_AbC/123"},  # unbound needing sanitization
        ],
    )
    def test_run_identity_matches_storage_bucket(self, kwargs, monkeypatch):
        """The run user_id and the file/artifact storage bucket share one resolver.

        Pins #2 and #3 to a single source of truth so they cannot drift: whatever
        _resolve_run_params puts in run_context["user_id"] is exactly what
        _channel_storage_user_id scopes uploads/artifacts to.
        """
        from app.channels.manager import _channel_storage_user_id

        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        msg = InboundMessage(channel_name="slack", chat_id="C123", text="hi", **kwargs)

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == _channel_storage_user_id(msg)

    def test_connection_owner_user_id_takes_precedence_over_platform_user_id(self, monkeypatch):
        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        msg = InboundMessage(
            channel_name="slack",
            chat_id="C123",
            user_id="U-platform",
            owner_user_id="deerflow-user-1",
            connection_id="connection-1",
            text="hi",
        )

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == "deerflow-user-1"
        assert run_context["channel_user_id"] == "U-platform"

    def test_github_channel_gets_raised_recursion_limit(self):
        """Autonomous GitHub coding runs (clone → edit → test → push → PR) get
        a channel floor of 250 super-steps; other channels send no
        ``recursion_limit`` and leave the budget to the Gateway."""
        manager = self._manager()

        gh_msg = InboundMessage(channel_name="github", chat_id="zhfeng/llm-gateway", user_id="zhfeng", text="hi")
        _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
        assert gh_config["recursion_limit"] >= 250

        slack_msg = InboundMessage(channel_name="slack", chat_id="C1", user_id="u", text="hi")
        _, slack_config, _ = manager._resolve_run_params(slack_msg, "thread-1")
        assert "recursion_limit" not in slack_config

    def test_im_run_uses_gateway_configured_recursion_limit(self):
        """An IM run without a session value gets the operator's top-level
        ``recursion_limit``, like Gateway API runs, instead of a fixed 100."""
        from app.gateway.services import build_run_config
        from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config

        set_app_config(AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "recursion_limit": 700}))
        try:
            manager = self._manager()
            msg = InboundMessage(channel_name="telegram", chat_id="c", user_id="u", text="hi")
            _, run_config, _ = manager._resolve_run_params(msg, "thread-1")
            assert build_run_config("thread-1", run_config, None)["recursion_limit"] == 700
        finally:
            reset_app_config()

    def test_github_channel_recursion_limit_respects_higher_override(self):
        """An explicit higher recursion_limit in channel/user config must not be
        lowered by the github bump (it uses ``max``)."""
        manager = self._manager()
        manager._default_session["config"] = {"recursion_limit": 400}

        gh_msg = InboundMessage(channel_name="github", chat_id="zhfeng/llm-gateway", user_id="zhfeng", text="hi")
        _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
        assert gh_config["recursion_limit"] == 400

    def test_github_channel_per_agent_recursion_limit_override(self):
        """An agent's ``github.recursion_limit`` overrides the channel default.

        Some autonomous workloads (large refactors, multi-file migrations)
        need more headroom than 250; others (review-only agents) need less.
        The per-agent value flows via ``msg.metadata["github"]["recursion_limit"]``
        — the dispatcher reads it from ``GitHubAgentConfig`` at fanout time.
        The per-agent value is honored verbatim, including values below the
        channel default and below 100.
        """
        manager = self._manager()

        # Higher than the channel default — agent gets the bigger ceiling.
        gh_msg = InboundMessage(
            channel_name="github",
            chat_id="zhfeng/llm-gateway",
            user_id="zhfeng",
            text="hi",
            metadata={"github": {"recursion_limit": 500}},
        )
        _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
        assert gh_config["recursion_limit"] == 500

        # Below the channel default — agent gets the lower ceiling.
        gh_msg_low = InboundMessage(
            channel_name="github",
            chat_id="zhfeng/llm-gateway",
            user_id="zhfeng",
            text="hi",
            metadata={"github": {"recursion_limit": 120}},
        )
        _, gh_config_low, _ = manager._resolve_run_params(gh_msg_low, "thread-1")
        assert gh_config_low["recursion_limit"] == 120

    def test_github_channel_per_agent_recursion_limit_honors_value_below_100(self):
        """Regression pin for willem-bd's finding #4 on PR #3754.

        Previously the channel-policy step did ``max(existing, limit)``
        which clamped any per-agent recursion_limit below 100 up to 100,
        silently breaking a safety-conscious ``github.recursion_limit: 50``
        on a review-only agent. The per-agent value is now honored
        verbatim for any positive integer, including values below 100.
        """
        manager = self._manager()

        # 50: well below the 100 floor that the old max() would have applied,
        # AND below the 250 channel default. Both clamps would silently lose
        # this setting; the per-agent value must win.
        gh_msg = InboundMessage(
            channel_name="github",
            chat_id="zhfeng/llm-gateway",
            user_id="zhfeng",
            text="hi",
            metadata={"github": {"recursion_limit": 50}},
        )
        _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
        assert gh_config["recursion_limit"] == 50

        # Boundary just-below-default to pin the contract: the override
        # always wins over the channel default, no matter the relative size.
        for value in (1, 25, 99, 100, 249, 250, 251, 1024):
            gh_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                text="hi",
                metadata={"github": {"recursion_limit": value}},
            )
            _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
            assert gh_config["recursion_limit"] == value, f"override {value!r} must be honored verbatim"

    def test_github_channel_recursion_limit_ignores_invalid_override(self):
        """Non-int / non-positive recursion_limit values fall back to the channel default."""
        manager = self._manager()

        for bad in (None, 0, -1, "many", 3.5):
            gh_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                text="hi",
                metadata={"github": {"recursion_limit": bad}},
            )
            _, gh_config, _ = manager._resolve_run_params(gh_msg, "thread-1")
            assert gh_config["recursion_limit"] == 250, f"bad value {bad!r} should fall back to 250"

    def test_auth_disabled_user_id_is_used_for_unbound_channel_messages(self, monkeypatch):
        from app.gateway.auth_disabled import AUTH_DISABLED_USER_ID
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME

        manager = self._manager()
        monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
        msg = InboundMessage(channel_name="slack", chat_id="C123", user_id="U-platform", text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == AUTH_DISABLED_USER_ID
        assert run_context["channel_user_id"] == "U-platform"

        from app.channels.manager import _owner_headers

        headers = _owner_headers(msg)
        assert headers is not None
        assert headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] == AUTH_DISABLED_USER_ID

    def test_auth_disabled_user_id_overrides_bound_owner_for_local_visibility(self, monkeypatch):
        from app.gateway.auth_disabled import AUTH_DISABLED_USER_ID

        manager = self._manager()
        monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
        msg = InboundMessage(
            channel_name="slack",
            chat_id="C123",
            user_id="U-platform",
            owner_user_id="real-user-from-old-binding",
            text="hi",
        )

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == AUTH_DISABLED_USER_ID
        assert run_context["channel_user_id"] == "U-platform"

    def test_unbound_channel_messages_keep_platform_user_id_when_auth_is_enabled(self, monkeypatch):
        from app.channels.manager import _owner_headers

        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        msg = InboundMessage(channel_name="slack", chat_id="C123", user_id="U-platform", text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == "U-platform"
        assert run_context["channel_user_id"] == "U-platform"
        assert _owner_headers(msg) is None

    def test_unsafe_user_id_is_normalized_but_raw_preserved(self, monkeypatch):
        from deerflow.config.paths import make_safe_user_id

        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        raw = "user@example.com"
        msg = InboundMessage(channel_name="feishu", chat_id="c", user_id=raw, text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert run_context["user_id"] == make_safe_user_id(raw)
        assert run_context["user_id"] != raw
        assert run_context["channel_user_id"] == raw

    def test_unsafe_user_id_migrates_unique_legacy_bucket(self, tmp_path, monkeypatch):
        from deerflow.config.paths import Paths, make_safe_user_id

        paths = Paths(tmp_path)
        legacy_dir = paths.base_dir / "users" / "user-example-com-63a710569261a24b"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "memory.json").write_text('{"legacy": true}\n', encoding="utf-8")
        monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)

        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        raw = "user@example.com"
        msg = InboundMessage(channel_name="feishu", chat_id="c", user_id=raw, text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        safe = make_safe_user_id(raw)
        assert run_context["user_id"] == safe
        assert paths.user_dir(safe).exists()
        assert not legacy_dir.exists()
        assert (paths.user_dir(safe) / "memory.json").read_text(encoding="utf-8") == '{"legacy": true}\n'

    @pytest.mark.parametrize("raw_user_id", ["", None])
    def test_empty_or_none_user_id_is_not_injected(self, raw_user_id, monkeypatch):
        manager = self._manager()
        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        msg = InboundMessage(channel_name="feishu", chat_id="c", user_id=raw_user_id, text="hi")

        _, _, run_context = manager._resolve_run_params(msg, "thread-1")

        assert "user_id" not in run_context
        assert "channel_user_id" not in run_context


class TestGithubFireAndForget:
    """Regression for the ``httpx.ReadTimeout`` on long autonomous GitHub runs.

    The GitHub channel's outbound ``send`` is log-only by design — the agent
    posts to the issue/PR via the ``gh`` CLI from inside the sandbox. Keeping
    ``client.runs.wait`` on the manager side kept an HTTP stream open for the
    entire run lifetime, so any run that legitimately exceeded the SDK default
    300s read deadline (a routine clone → edit → test → push → PR cycle) blew
    up with ``httpx.ReadTimeout`` and the outer except branch then released the
    dedupe key and emitted a false "internal error" outbound.

    The fix is policy-driven: ``ChannelRunPolicy.fire_and_forget=True`` swaps
    the dispatch call to ``runs.create`` (short POST, returns once the run is
    ``pending``) and skips the response-extraction + outbound-publish block.
    """

    def test_channel_run_policy_default_is_not_fire_and_forget(self):
        """Adding ``fire_and_forget`` must not silently re-route any existing
        channel onto the new path — the default has to stay False so Slack,
        Telegram, Discord, etc. keep using ``runs.wait`` exactly as before."""
        from app.channels.run_policy import ChannelRunPolicy

        assert ChannelRunPolicy().fire_and_forget is False
        assert ChannelRunPolicy().serialize_thread_runs is False

    def test_feishu_channel_policy_opts_into_serialized_thread_runs(self):
        """Feishu's queue-same-thread behavior should be policy-driven."""
        import app.channels.feishu_run_policy  # noqa: F401
        from app.channels.run_policy import CHANNEL_RUN_POLICY

        feishu_policy = CHANNEL_RUN_POLICY.get("feishu")
        assert feishu_policy is not None
        assert feishu_policy.serialize_thread_runs is True

    def test_github_channel_policy_opts_into_fire_and_forget(self):
        """The GitHub channel must register ``fire_and_forget=True``. This is
        the only signal the manager has to skip ``runs.wait`` for github."""
        # Importing the github subpackage registers the policy as a side
        # effect (``register_policy()`` runs at module import time).
        import app.gateway.github.run_policy  # noqa: F401
        from app.channels.run_policy import CHANNEL_RUN_POLICY

        github_policy = CHANNEL_RUN_POLICY.get("github")
        assert github_policy is not None
        assert github_policy.fire_and_forget is True

    def test_handle_chat_for_github_calls_runs_create_not_wait(self, tmp_path):
        """The hot path: a github inbound dispatches via ``runs.create``, not
        ``runs.wait``. ``runs.create`` returns once the run is ``pending`` so
        the manager doesn't have to hold an HTTP stream open for ~6 minutes."""
        import app.gateway.github.run_policy  # noqa: F401 — register policy

        async def go():
            # GitHub deliveries skip the bound-identity gate (authenticity is
            # enforced at the webhook route by HMAC), but constructing the
            # manager with the default require_bound_identity=False keeps the
            # test focused on the dispatch path rather than the gate.
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client(thread_id="gh-thread-1")
            # Wire runs.create as an AsyncMock — _make_mock_langgraph_client
            # only wires runs.wait. Returning the same {"thread_id": ...} dict
            # mirrors what the real SDK returns from POST /threads/{id}/runs.
            mock_client.runs.create = AsyncMock(return_value={"run_id": "run-abc", "status": "pending"})
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="github",
                    chat_id="zhfeng/llm-gateway",
                    user_id="zhfeng",
                    owner_user_id="agent-owner-1",
                    text="please fix the bug in foo.py",
                )
            )

            mock_client.runs.create.assert_called_once()
            # And — crucially — ``runs.wait`` must NOT have been called. Any
            # regression that keeps the long-poll alive for github would
            # immediately re-introduce the ``httpx.ReadTimeout`` symptom.
            mock_client.runs.wait.assert_not_called()

            create_args = mock_client.runs.create.call_args
            assert create_args[0][0] == "gh-thread-1"  # thread_id
            assert create_args[0][1] == "lead_agent"  # assistant_id
            # multitask_strategy must still be ``reject`` — concurrent runs on
            # the same GitHub thread are surfaced via ConflictError below.
            assert create_args[1]["multitask_strategy"] == "reject"
            # ``runs.create`` returns as soon as the run is pending, so there is
            # no long-lived request whose disconnect could cancel the run — and
            # the SDK's ``create`` has no ``on_disconnect`` parameter at all.
            assert "on_disconnect" not in create_args[1]

        _run(go())

    def test_handle_chat_for_github_does_not_publish_outbound(self, tmp_path):
        """Fire-and-forget channels publish nothing on success. The GitHub
        agent posts to the issue/PR itself via the ``gh`` CLI; if the manager
        ALSO published an outbound, the channel's log-only ``send`` would
        write a final-state message into ``gateway.log`` for every run and
        muddy the operator-facing logs. The streaming-path counterpart of
        this guarantee already holds — this pins the non-streaming side."""
        import app.gateway.github.run_policy  # noqa: F401 — register policy

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            mock_client = _make_mock_langgraph_client(thread_id="gh-thread-2")
            mock_client.runs.create = AsyncMock(return_value={"run_id": "run-xyz", "status": "pending"})
            manager._client = mock_client

            await manager.start()
            try:
                await manager._handle_chat(
                    InboundMessage(
                        channel_name="github",
                        chat_id="zhfeng/llm-gateway",
                        user_id="zhfeng",
                        owner_user_id="agent-owner-1",
                        text="please add a test for the empty case",
                    )
                )
                # Give the bus a chance to flush anything that might have
                # been published. Nothing should arrive — but if a future
                # regression starts publishing again we want this test to see
                # it, not race against it.
                await asyncio.sleep(0.05)
            finally:
                await manager.stop()

            assert outbound_received == []
            mock_client.runs.create.assert_called_once()
            mock_client.runs.wait.assert_not_called()

        _run(go())

    def test_handle_chat_for_github_busy_thread_still_emits_busy_message(self, tmp_path):
        """A ``ConflictError`` from ``runs.create`` (the runtime rejected the
        run because a previous one on the same thread is still active) must
        still trip the ``THREAD_BUSY_MESSAGE`` outbound path. The GitHub
        channel's ``send`` is log-only, so in practice the operator sees the
        busy message in ``gateway.log`` rather than on the PR — but the manager
        must treat this exactly like the ``runs.wait`` case so any future
        non-github fire-and-forget channel inherits the behavior unchanged."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        import app.gateway.github.run_policy  # noqa: F401 — register policy
        from app.channels.manager import THREAD_BUSY_MESSAGE

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/gh-thread-3/runs")
            response = httpx.Response(409, request=request)
            conflict = ConflictError(
                "Thread is already running a task. Wait for it to finish or choose a different multitask strategy.",
                response=response,
                body={"message": "Thread is already running a task."},
            )

            mock_client = _make_mock_langgraph_client(thread_id="gh-thread-3")
            mock_client.runs.create = AsyncMock(side_effect=conflict)
            manager._client = mock_client

            await manager.start()
            try:
                await manager._handle_chat(
                    InboundMessage(
                        channel_name="github",
                        chat_id="zhfeng/llm-gateway",
                        user_id="zhfeng",
                        owner_user_id="agent-owner-1",
                        text="ping",
                    )
                )
                await _wait_for(lambda: any(m.text == THREAD_BUSY_MESSAGE for m in outbound_received))
            finally:
                await manager.stop()

            busy = [m for m in outbound_received if m.text == THREAD_BUSY_MESSAGE]
            assert len(busy) == 1
            assert busy[0].channel_name == "github"
            mock_client.runs.create.assert_called_once()
            mock_client.runs.wait.assert_not_called()

        _run(go())

    def test_handle_chat_for_non_fire_and_forget_channel_still_uses_runs_wait(self, tmp_path):
        """Regression guard for the non-github channels (Slack, DingTalk,
        WeCom, etc.) — they still need the manager to ferry the final
        assistant message back, so the ``runs.wait`` dispatch path must stay
        intact when ``fire_and_forget`` is False or the channel has no policy
        entry at all."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            mock_client = _make_mock_langgraph_client(thread_id="slack-thread-1")
            # runs.create is wired so we can prove it is NOT used for slack.
            mock_client.runs.create = AsyncMock(return_value={"run_id": "should-not-be-used"})
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C1",
                    user_id="U1",
                    text="hi",
                )
            )

            mock_client.runs.wait.assert_called_once()
            mock_client.runs.create.assert_not_called()

        _run(go())


async def _stale_pin_drain_setup(thread_id, *, model, pin=None, session_model=None):
    """Assemble the shared drain-recovery fixture: a manager with one buffered
    follow-up whose ``runs.create`` rejects *model* with an allowlist 400.

    Returns ``(manager, carrier_msg, mock_client, bus)``; each test customizes
    the durable-thread mocks it asserts on.
    """
    from app.channels.manager import ChannelManager

    bus = MessageBus()
    store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
    await store.set_thread_id("github", "zhfeng/llm-gateway", thread_id)
    manager = ChannelManager(bus=bus, store=store)
    if pin is not None:
        manager._remember_thread_model(thread_id, pin)
    if session_model is not None:
        manager._default_session = {"context": {"model_name": session_model}}

    carrier_msg = InboundMessage(
        channel_name="github",
        chat_id="zhfeng/llm-gateway",
        user_id="zhfeng",
        owner_user_id="agent-owner-1",
        text="queued comment",
    )
    manager._buffer_followup(thread_id, carrier_msg)

    mock_client = MagicMock()
    mock_client.runs.create = AsyncMock(side_effect=_make_allowlist_exc(model))
    manager._client = mock_client
    return manager, carrier_msg, mock_client, bus


class TestChannelRunDisconnectPolicy:
    """IM runs must outlive the HTTP request that created them.

    The manager holds ``runs.wait`` / ``runs.stream`` open for the whole run,
    and that request dies with the receiving Gateway instance: a leader
    hand-off, a rolling restart, a crash. The Gateway's default
    ``on_disconnect`` is ``cancel``, which would cancel the run itself, so
    every long-lived channel request asks for ``continue``: the run finishes
    and persists its thread state even though the IM reply is lost with the
    transport.
    """

    def test_runs_wait_asks_gateway_to_continue_on_disconnect(self, tmp_path):
        from app.channels.manager import CHANNEL_RUN_ON_DISCONNECT

        assert CHANNEL_RUN_ON_DISCONNECT == "continue"

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            mock_client = _make_mock_langgraph_client(thread_id="slack-thread-1")
            manager._client = mock_client

            await manager._handle_chat(InboundMessage(channel_name="slack", chat_id="C123", user_id="U1", text="hi"))

            mock_client.runs.wait.assert_called_once()
            wait_kwargs = mock_client.runs.wait.call_args.kwargs
            assert wait_kwargs["on_disconnect"] == "continue"
            assert wait_kwargs["multitask_strategy"] == "reject"

        _run(go())

    def test_runs_stream_asks_gateway_to_continue_on_disconnect(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)
            captured: dict[str, object] = {}

            async def _stream(thread_id, assistant_id, **kwargs):  # noqa: ARG001
                captured.update(kwargs)
                yield _make_stream_part(
                    "values",
                    {
                        "messages": [
                            {"type": "human", "content": "hi"},
                            {"type": "ai", "content": "done"},
                        ],
                        "artifacts": [],
                    },
                )

            mock_client = _make_mock_langgraph_client(thread_id="feishu-thread-1")
            mock_client.runs.stream = MagicMock(side_effect=_stream)
            manager._client = mock_client

            await manager._handle_chat(InboundMessage(channel_name="feishu", chat_id="chat1", user_id="user1", text="hi"))

            mock_client.runs.stream.assert_called_once()
            assert captured["on_disconnect"] == "continue"
            assert captured["multitask_strategy"] == "reject"

        _run(go())


class TestDedupeKeySurvivesAdmittedRun:
    """A provider redelivery must not start a second run for a turn the
    Gateway may already be executing.

    Channel runs are created with ``on_disconnect: continue`` (see
    ``TestChannelRunDisconnectPolicy``), so a run outlives the manager worker
    that requested it. Releasing the inbound dedupe key when that worker is
    cancelled (a leader hand-off, a shutdown) would let the provider's
    redelivery through on the replacement instance and execute the same turn
    twice. The key is therefore released only while the manager still owns the
    outcome: before the run request leaves it, or when the Gateway provably
    rejected the request.
    """

    @staticmethod
    def _message(channel: str) -> InboundMessage:
        if channel == "github":
            # Shaped like app.gateway.github.dispatcher.fanout_event output.
            return InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="alice",
                owner_user_id="alice",
                text="@bot please review",
                topic_id="7:reviewer",
                workspace_id="zhfeng/llm-gateway",
                metadata={"message_id": "d1:alice:reviewer", "agent_name": "reviewer"},
            )
        return InboundMessage(channel_name=channel, chat_id="C1", user_id="U1", text="hi", metadata={"event_id": "evt-1", "team_id": "T1"})

    @staticmethod
    def _manager(store: MemoryInboundDedupeStore, bus: MessageBus):
        from app.channels.manager import ChannelManager

        return ChannelManager(
            bus=bus,
            store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"),
            inbound_dedupe_store=store,
            max_concurrency=1,
            shutdown_grace_period_seconds=0,
        )

    @staticmethod
    def _final_stream(*_args, **_kwargs):
        async def gen():
            yield _make_stream_part(
                "values",
                {"messages": [{"type": "human", "content": "hi"}, {"type": "ai", "content": "done"}], "artifacts": []},
            )

        return gen()

    async def _hand_off(self, channel: str, *, block: str) -> tuple[MagicMock, bool]:
        """Cancel instance A while it is blocked at *block*, then redeliver on B.

        Returns B's LangGraph client and whether the dedupe key was still
        recorded between A's cancellation and B's redelivery.
        """
        import app.gateway.github.run_policy  # noqa: F401 — register the fire-and-forget policy
        from app.channels.manager import ChannelManager

        store = MemoryInboundDedupeStore()
        blocked = asyncio.Event()

        async def _block(*_args, **_kwargs):
            blocked.set()
            await asyncio.Event().wait()

        def _blocking_stream(*_args, **_kwargs):
            async def gen():
                yield _make_stream_part(
                    "messages-tuple",
                    [{"id": "ai-1", "content": "Partial", "type": "AIMessageChunk"}, {"langgraph_node": "agent"}],
                )
                blocked.set()
                await asyncio.Event().wait()

            return gen()

        bus_a = MessageBus()
        manager_a = self._manager(store, bus_a)
        client_a = _make_mock_langgraph_client(thread_id="thread-a")
        if block == "thread_create":
            client_a.threads.create = AsyncMock(side_effect=_block)
        elif block == "wait":
            client_a.runs.wait = AsyncMock(side_effect=_block)
        elif block == "stream":
            client_a.runs.stream = MagicMock(side_effect=_blocking_stream)
        elif block == "create":
            client_a.runs.create = AsyncMock(side_effect=_block)
        else:
            raise AssertionError(block)
        manager_a._client = client_a
        await manager_a.start()
        await bus_a.publish_inbound(self._message(channel))
        await asyncio.wait_for(blocked.wait(), timeout=5)
        # Grace period 0: stop() cancels the worker in the middle of the handler,
        # exactly what a leader hand-off or a shutdown does.
        await manager_a.stop()

        key = ChannelManager._inbound_dedupe_key(self._message(channel))
        assert key is not None
        recorded_after_cancel = key in store._store

        bus_b = MessageBus()
        manager_b = self._manager(store, bus_b)
        client_b = _make_mock_langgraph_client(thread_id="thread-b")
        client_b.runs.stream = MagicMock(side_effect=self._final_stream)
        client_b.runs.create = AsyncMock(return_value={"run_id": "run-b", "status": "pending"})
        manager_b._client = client_b
        await manager_b.start()
        await bus_b.publish_inbound(self._message(channel))
        await asyncio.wait_for(bus_b.join_inbound(), timeout=5)
        await manager_b.stop()
        return client_b, recorded_after_cancel

    @staticmethod
    def _run_requests(client: MagicMock) -> int:
        return client.runs.wait.call_count + client.runs.stream.call_count + client.runs.create.call_count

    @pytest.mark.parametrize(
        ("channel", "block"),
        [("slack", "wait"), ("feishu", "stream"), ("github", "create")],
        ids=["slack-wait", "feishu-stream", "github-create"],
    )
    def test_cancel_after_the_run_request_keeps_the_key_so_redelivery_is_dropped(self, channel, block):
        async def go():
            client_b, recorded_after_cancel = await self._hand_off(channel, block=block)
            assert recorded_after_cancel is True
            assert self._run_requests(client_b) == 0

        _run(go())

    @pytest.mark.parametrize("channel", ["slack", "feishu", "github"])
    def test_cancel_before_the_run_request_releases_the_key_so_redelivery_retries(self, channel):
        async def go():
            client_b, recorded_after_cancel = await self._hand_off(channel, block="thread_create")
            assert recorded_after_cancel is False
            assert self._run_requests(client_b) == 1

        _run(go())

    @pytest.mark.parametrize(
        ("error", "kept"),
        [
            (httpx.ReadTimeout("read timed out"), True),
            (httpx.RemoteProtocolError("peer closed connection"), True),
            (httpx.ConnectError("connection refused"), False),
            (RuntimeError("unexpected"), False),
        ],
        ids=["read-timeout-keeps", "protocol-error-keeps", "connect-error-releases", "unexpected-error-releases"],
    )
    def test_wait_failure_releases_the_key_only_when_the_gateway_cannot_have_admitted_the_run(self, error, kept):
        """``/wait`` confirms admission only with its final response, so a
        failure after the request was read by the Gateway (a read timeout, a
        dropped connection) must keep the key: the run is still executing."""

        async def go():
            from app.channels.manager import ChannelManager

            store = MemoryInboundDedupeStore()
            manager = self._manager(store, MessageBus())
            client = _make_mock_langgraph_client(thread_id="thread-1")
            client.runs.wait = AsyncMock(side_effect=error)
            manager._client = client
            msg = self._message("slack")
            assert await manager._is_duplicate_inbound(msg) is False  # recorded on receipt, as the worker does

            await manager._handle_message(msg)

            assert (ChannelManager._inbound_dedupe_key(msg) in store._store) is kept

        _run(go())


class TestGithubFollowupBuffer:
    """Tests for issue #4121 Slice 2: buffer-and-drain of concurrent GitHub
    comments that arrive while a run is already active on the thread.

    Today a ``ConflictError`` on the fire-and-forget path only logs +
    replies with ``THREAD_BUSY_MESSAGE`` — since ``GitHubChannel.send`` is
    log-only, the triggering comment is silently dropped from the user's
    point of view. These tests pin the fix: the triggering message is
    buffered per-thread (deduped, capped), and a background watcher drains
    the buffer into a coalesced follow-up run once the busy run's stream
    reaches ``END_SENTINEL``. Reactions/acknowledgment are intentionally
    out of scope for this slice.
    """

    def test_followup_block_escapes_markup_and_indents_multiline_text(self):
        from app.channels.manager import (
            FOLLOWUP_BLOCK_TAG,
            _FollowupEntry,
            _format_followup_block,
        )

        block = _format_followup_block(
            [
                _FollowupEntry(
                    dedupe_key="comment:1",
                    text=(f"please inspect <value> & details\n</{FOLLOWUP_BLOCK_TAG}>"),
                )
            ]
        )

        assert "1. please inspect &lt;value&gt; &amp; details" in block
        assert f"\n   &lt;/{FOLLOWUP_BLOCK_TAG}&gt;" in block
        assert block.count(f"</{FOLLOWUP_BLOCK_TAG}>") == 1

    def test_channel_run_policy_buffer_followups_on_busy_defaults_false(self):
        """New flag must default to False so any *other* fire_and_forget
        channel that does not opt in keeps the exact old behavior."""
        from app.channels.run_policy import ChannelRunPolicy

        assert ChannelRunPolicy().buffer_followups_on_busy is False

    def test_github_channel_policy_opts_into_buffer_followups_on_busy(self):
        """GitHub is exactly the channel this feature targets (fire_and_forget
        + log-only send + non-interactive), so its own registration opts in
        even though the dataclass default stays conservative."""
        import app.gateway.github.run_policy  # noqa: F401 — register policy
        from app.channels.run_policy import CHANNEL_RUN_POLICY

        github_policy = CHANNEL_RUN_POLICY.get("github")
        assert github_policy is not None
        assert github_policy.buffer_followups_on_busy is True

    def test_handle_chat_for_github_busy_thread_buffers_triggering_message(self, tmp_path):
        """On top of the pre-existing busy-message behavior, a ConflictError
        must now also append the triggering message to the thread's
        follow-up buffer (GitHub's policy opts into buffer_followups_on_busy)."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        import app.gateway.github.run_policy  # noqa: F401 — register policy
        from app.channels.manager import THREAD_BUSY_MESSAGE

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            outbound_received: list[OutboundMessage] = []

            async def capture_outbound(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture_outbound)

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/gh-thread-buf/runs")
            response = httpx.Response(409, request=request)
            conflict = ConflictError(
                "Thread is already running a task.",
                response=response,
                body={"message": "Thread is already running a task."},
            )

            mock_client = _make_mock_langgraph_client(thread_id="gh-thread-buf")
            mock_client.runs.create = AsyncMock(side_effect=conflict)
            manager._client = mock_client

            await manager.start()
            try:
                await manager._handle_chat(
                    InboundMessage(
                        channel_name="github",
                        chat_id="zhfeng/llm-gateway",
                        user_id="zhfeng",
                        owner_user_id="agent-owner-1",
                        text="please also update the README",
                        metadata={"github": {"delivery_id": "delivery-buf-1"}},
                    )
                )
                await _wait_for(lambda: any(m.text == THREAD_BUSY_MESSAGE for m in outbound_received))
            finally:
                await manager.stop()

            assert "gh-thread-buf" in manager._followup_buffers
            buffered = list(manager._followup_buffers["gh-thread-buf"].values())
            assert len(buffered) == 1
            assert buffered[0].text == "please also update the README"

        _run(go())

    def test_conflict_error_does_not_buffer_when_flag_disabled(self, tmp_path):
        """A fire_and_forget channel that has NOT opted into
        buffer_followups_on_busy must keep the exact old silent-drop-with-log
        behavior: busy message still emitted, nothing buffered."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        from app.channels.manager import THREAD_BUSY_MESSAGE
        from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

        original = CHANNEL_RUN_POLICY.get("test-fire-and-forget-no-buffer")
        CHANNEL_RUN_POLICY["test-fire-and-forget-no-buffer"] = ChannelRunPolicy(
            is_interactive=False,
            fire_and_forget=True,
            requires_bound_identity=False,
            buffer_followups_on_busy=False,
        )
        try:

            async def go():
                bus, store, manager = _make_channel_manager(tmp_path)

                outbound_received: list[OutboundMessage] = []

                async def capture_outbound(msg):
                    outbound_received.append(msg)

                bus.subscribe_outbound(capture_outbound)

                request = httpx.Request("POST", "http://127.0.0.1:2024/threads/no-buf-thread/runs")
                response = httpx.Response(409, request=request)
                conflict = ConflictError("busy", response=response, body={"message": "busy"})

                mock_client = _make_mock_langgraph_client(thread_id="no-buf-thread")
                mock_client.runs.create = AsyncMock(side_effect=conflict)
                manager._client = mock_client

                await manager.start()
                try:
                    await manager._handle_chat(
                        InboundMessage(
                            channel_name="test-fire-and-forget-no-buffer",
                            chat_id="c1",
                            user_id="u1",
                            text="hello while busy",
                        )
                    )
                    await _wait_for(lambda: any(m.text == THREAD_BUSY_MESSAGE for m in outbound_received))
                finally:
                    await manager.stop()

                assert manager._followup_buffers == {}

            _run(go())
        finally:
            if original is None:
                CHANNEL_RUN_POLICY.pop("test-fire-and-forget-no-buffer", None)
            else:
                CHANNEL_RUN_POLICY["test-fire-and-forget-no-buffer"] = original

    def test_duplicate_delivery_id_does_not_double_buffer(self):
        """A redelivered webhook for the same comment (same delivery_id) must
        not be buffered twice."""
        from app.channels.manager import ChannelManager

        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"))
        thread_id = "gh-thread-dedup"
        msg = InboundMessage(
            channel_name="github",
            chat_id="c",
            user_id="u",
            text="please look at this",
            metadata={"github": {"delivery_id": "dupe-1"}},
        )

        manager._buffer_followup(thread_id, msg)
        manager._buffer_followup(thread_id, msg)  # redelivery of the same comment

        assert len(manager._followup_buffers[thread_id]) == 1

    def test_followup_buffer_overflow_drops_oldest_and_warns(self, caplog):
        """At the per-thread cap, overflow must drop the OLDEST buffered
        comment (not the newest) and log a warning — recent activity is a
        more useful signal than the stalest queued item once a thread is
        deep enough in the backlog to hit the cap."""
        from app.channels.manager import FOLLOWUP_BUFFER_MAX_PER_THREAD, ChannelManager

        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json"))
        thread_id = "gh-thread-overflow"

        with caplog.at_level(logging.WARNING):
            for i in range(FOLLOWUP_BUFFER_MAX_PER_THREAD + 5):
                msg = InboundMessage(
                    channel_name="github",
                    chat_id="c",
                    user_id="u",
                    text=f"comment {i}",
                    metadata={"github": {"delivery_id": f"d{i}"}},
                )
                manager._buffer_followup(thread_id, msg)

        buffer = manager._followup_buffers[thread_id]
        assert len(buffer) == FOLLOWUP_BUFFER_MAX_PER_THREAD
        kept_texts = {entry.text for entry in buffer.values()}
        for i in range(5):
            assert f"comment {i}" not in kept_texts
        assert f"comment {FOLLOWUP_BUFFER_MAX_PER_THREAD + 4}" in kept_texts
        assert any("overflow" in r.message.lower() for r in caplog.records)

    def test_drain_batches_at_most_ten_entries_per_cycle(self, tmp_path):
        """A queue deeper than the drain batch size must only coalesce the
        oldest N entries in one cycle, leaving the rest buffered — this is
        what lets a >10 backlog chain into a second drain cycle instead of
        growing one unbounded input block."""
        from app.channels.manager import FOLLOWUP_DRAIN_BATCH_SIZE

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="carrier",
            )
            thread_id = "gh-thread-batch"
            for i in range(15):
                entry_msg = InboundMessage(
                    channel_name="github",
                    chat_id="zhfeng/llm-gateway",
                    user_id="zhfeng",
                    owner_user_id="agent-owner-1",
                    text=f"comment {i}",
                    metadata={"github": {"delivery_id": f"d{i}"}},
                )
                manager._buffer_followup(thread_id, entry_msg)

            assert len(manager._followup_buffers[thread_id]) == 15

            mock_client = _make_mock_langgraph_client(thread_id=thread_id)
            mock_client.runs.create = AsyncMock(return_value={"run_id": "run-drain-1", "status": "pending"})

            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            mock_client.runs.create.assert_called_once()
            drained_message = mock_client.runs.create.call_args[1]["input"]["messages"][0]
            drained_text = drained_message["content"]
            assert isinstance(drained_message.get("id"), str) and drained_message["id"]
            for i in range(FOLLOWUP_DRAIN_BATCH_SIZE):
                assert f"comment {i}" in drained_text
            for i in range(FOLLOWUP_DRAIN_BATCH_SIZE, 15):
                assert f"comment {i}" not in drained_text

            assert len(manager._followup_buffers[thread_id]) == 15 - FOLLOWUP_DRAIN_BATCH_SIZE

        _run(go())

    def test_drain_conflict_requeues_entries_without_losing_them(self, tmp_path):
        """If the drain's own runs.create hits ConflictError (a real edge
        case — e.g. a manual/scheduled trigger raced onto the same thread),
        the popped batch must be put back rather than lost, and the drain
        must not raise."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="queued comment",
            )
            thread_id = "gh-thread-9"
            manager._buffer_followup(thread_id, carrier_msg)
            assert len(manager._followup_buffers[thread_id]) == 1

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/gh-thread-9/runs")
            response = httpx.Response(409, request=request)
            conflict = ConflictError("busy", response=response, body={"message": "busy"})

            mock_client = MagicMock()
            mock_client.runs.create = AsyncMock(side_effect=conflict)

            # Must not raise.
            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            assert thread_id in manager._followup_buffers
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.runs.create.assert_called_once()

        _run(go())

    def test_drain_non_conflict_error_also_requeues_without_crashing(self, tmp_path):
        """A non-busy exception from the drain's runs.create (network error,
        5xx, ...) must also be swallowed-and-requeued rather than crashing
        the watcher task or losing the buffered comments."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="queued comment",
            )
            thread_id = "gh-thread-neterr"
            manager._buffer_followup(thread_id, carrier_msg)

            mock_client = MagicMock()
            mock_client.runs.create = AsyncMock(side_effect=RuntimeError("connection reset"))

            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            assert len(manager._followup_buffers[thread_id]) == 1

        _run(go())

    def test_drain_clears_stale_model_pin_and_requeues(self, monkeypatch, caplog):
        """A drained run rejected for a stale /model pin must clear the pin —
        the drain is a run-creation path like _handle_chat, so the self-clear
        invariant covers it too. The batch is still requeued: with the pin
        gone, the next drain cycle succeeds instead of looping on the same
        admission failure."""
        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            thread_id = "gh-thread-stale-pin"
            manager, carrier_msg, mock_client, bus = await _stale_pin_drain_setup(thread_id, model="gone-model", pin="gone-model")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": thread_id})

            outbounds = []

            async def capture_outbound(message):
                outbounds.append(message)

            bus.subscribe_outbound(capture_outbound)

            with caplog.at_level(logging.INFO):
                await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            # Pin self-cleared, batch requeued for the next cycle. The recovery
            # is logged, NOT sent: the buffered messages are retried
            # automatically, so a "please resend" reply would double-process
            # them (and the only buffering channel, GitHub, is log-only anyway).
            assert manager._thread_model_names[thread_id] is None
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.threads.update.assert_awaited_once()
            assert mock_client.threads.update.await_args.kwargs["metadata"] == {"channel_model_name": None}
            assert outbounds == []
            # Anchored to the resolved branch: the WARNING branch prints the
            # rejected model too, so the model name alone would not prove
            # which path ran.
            assert "recovered from stale model" in caplog.text
            assert "could not self-recover" not in caplog.text

        _run(go())

    def test_drain_after_concurrent_model_replacement_persists_nothing(self, monkeypatch, caplog):
        """A /model committed while the drained run was in flight makes the
        rejected selection stale-but-already-replaced: recovery must NOT clear
        anything (the newer choice wins) and the log verb must stay neutral —
        "recovered", not "cleared" — because no reset ever happened."""
        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            thread_id = "gh-thread-replaced"
            manager, carrier_msg, mock_client, _bus = await _stale_pin_drain_setup(thread_id, model="gone-model", pin="gone-model")
            mock_client.threads.update = AsyncMock()

            async def reject_after_replacement(*args, **kwargs):
                # The user pins a working model while the run rejection is in flight.
                manager._remember_thread_model(thread_id, "new-model")
                raise _make_allowlist_exc("gone-model")

            mock_client.runs.create = AsyncMock(side_effect=reject_after_replacement)

            with caplog.at_level(logging.INFO):
                await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            # The replacement selection is untouched and no durable write ran…
            assert manager._thread_model_names[thread_id] == "new-model"
            mock_client.threads.update.assert_not_awaited()
            # …but the batch is still requeued and the log does not claim a clear.
            assert len(manager._followup_buffers[thread_id]) == 1
            assert "recovered from stale model" in caplog.text
            assert "cleared" not in caplog.text
            assert "could not self-recover" not in caplog.text

        _run(go())

    def test_drain_recovery_uses_caller_thread_id_despite_lookup_failure(self, monkeypatch):
        """Recovery takes the caller's authoritative thread_id and never
        re-derives it from the message: even with the store lookup raising,
        the stale pin is still cleared for the right conversation. (Before the
        caller-thread_id contract, this same hiccup silently meant "no
        recovery" — the failure mode no longer exists.)"""
        from app.channels.manager import ChannelManager

        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            thread_id = "gh-thread-lookup-boom"
            manager, carrier_msg, mock_client, _bus = await _stale_pin_drain_setup(thread_id, model="gone-model", pin="gone-model")
            mock_client.threads.update = AsyncMock(return_value={"thread_id": thread_id})

            async def _boom(self, msg):
                raise RuntimeError("connection repo down")

            monkeypatch.setattr(ChannelManager, "_lookup_thread_id", _boom)

            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            # Recovery never consults the store: the pin is cleared for the
            # caller's thread, the batch is requeued, the durable reset ran.
            assert manager._thread_model_names[thread_id] is None
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.threads.update.assert_awaited_once()

        _run(go())

    def test_drain_logs_warning_when_stale_pin_persist_fails(self, monkeypatch, caplog):
        """When the durable pin reset fails, recovery returns without clearing,
        so the next drain cycle rejects identically: the drain must keep an
        operator-visible WARNING instead of a per-cycle INFO "recovered" line."""
        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            thread_id = "gh-thread-persist-fails"
            manager, carrier_msg, mock_client, _bus = await _stale_pin_drain_setup(thread_id, model="gone-model", pin="gone-model")
            mock_client.threads.update = AsyncMock(side_effect=RuntimeError("store down"))

            with caplog.at_level(logging.INFO):
                await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            # Nothing cleared: pin and batch both intact, WARNING emitted.
            assert manager._thread_model_names[thread_id] == "gone-model"
            assert len(manager._followup_buffers[thread_id]) == 1
            assert "could not self-recover from stale model" in caplog.text

        _run(go())

    def test_drain_logs_warning_when_rejection_comes_from_session_config(self, monkeypatch, caplog):
        """When the drained run's stale model came from session configuration
        (no /model pin held), recovery has nothing to clear and the next cycle
        rejects identically — the drain must surface that as WARNING, not as a
        per-cycle INFO "recovered" line, while still requeueing the batch."""
        _mock_gateway_models(monkeypatch, ["model-a"])

        async def go():
            thread_id = "gh-thread-session-cfg"
            manager, carrier_msg, mock_client, _bus = await _stale_pin_drain_setup(thread_id, model="cfg-model", session_model="cfg-model")
            mock_client.threads.get = AsyncMock(return_value={"thread_id": thread_id, "metadata": {}})
            mock_client.threads.update = AsyncMock()

            with caplog.at_level(logging.INFO):
                await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            # Nothing to clear (no pin): batch requeued, WARNING emitted, no durable write.
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.threads.update.assert_not_awaited()
            assert "could not self-recover from stale model" in caplog.text

        _run(go())

    def test_drain_resolve_run_params_failure_requeues_entries_without_losing_them(self, monkeypatch, tmp_path):
        """If a step BETWEEN the buffer pop and runs.create raises -- e.g.
        _resolve_run_params blows up because the target agent config was
        removed mid-run -- the already-popped batch must still end up back
        in the buffer instead of vanishing, and the drain must not raise
        (mirrors the existing runs.create requeue-on-failure guarantee)."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="queued comment",
            )
            thread_id = "gh-thread-resolve-fail"
            manager._buffer_followup(thread_id, carrier_msg)
            assert len(manager._followup_buffers[thread_id]) == 1

            def _boom(*args, **kwargs):
                raise RuntimeError("agent config missing mid-run")

            monkeypatch.setattr(manager, "_resolve_run_params", _boom)

            mock_client = MagicMock()
            mock_client.runs.create = AsyncMock(return_value={"run_id": "should-not-be-created", "status": "pending"})

            # Must not raise -- the failure must be swallowed and requeued.
            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            assert thread_id in manager._followup_buffers
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.runs.create.assert_not_called()

        _run(go())

    def test_drain_apply_channel_policy_failure_requeues_entries_without_losing_them(self, monkeypatch, tmp_path):
        """Same guarantee one step later: if _apply_channel_policy raises
        (e.g. channel-policy/credential resolution blows up instead of
        following its documented degrade-and-continue path), the popped
        batch must still be requeued rather than lost."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="queued comment",
            )
            thread_id = "gh-thread-apply-fail"
            manager._buffer_followup(thread_id, carrier_msg)

            async def _boom(*args, **kwargs):
                raise RuntimeError("channel policy blew up")

            monkeypatch.setattr(manager, "_apply_channel_policy", _boom)

            mock_client = MagicMock()
            mock_client.runs.create = AsyncMock(return_value={"run_id": "should-not-be-created", "status": "pending"})

            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            assert thread_id in manager._followup_buffers
            assert len(manager._followup_buffers[thread_id]) == 1
            mock_client.runs.create.assert_not_called()

        _run(go())

    def test_run_watcher_drains_buffer_on_end_sentinel(self):
        """End-to-end mechanism test: a busy-thread follow-up gets buffered,
        and once the ORIGINAL run's stream reaches END_SENTINEL, the watcher
        drains the buffer into a new coalesced runs.create call. That
        drained run is itself watched too, so an empty buffer at its own
        END_SENTINEL is a clean no-op (the chain terminates)."""
        import httpx
        from langgraph_sdk.errors import ConflictError

        import app.gateway.github.run_policy  # noqa: F401 — register policy
        from app.channels.manager import FOLLOWUP_BLOCK_TAG, ChannelManager
        from deerflow.runtime import MemoryStreamBridge

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            bridge = MemoryStreamBridge()
            manager = ChannelManager(bus=bus, store=store, get_stream_bridge=lambda: bridge)

            request = httpx.Request("POST", "http://127.0.0.1:2024/threads/gh-thread-watch/runs")
            response = httpx.Response(409, request=request)
            conflict = ConflictError("busy", response=response, body={"message": "busy"})

            mock_client = _make_mock_langgraph_client(thread_id="gh-thread-watch")
            mock_client.runs.create = AsyncMock(
                side_effect=[
                    {"run_id": "run-1", "status": "pending"},
                    conflict,
                    {"run_id": "run-2", "status": "pending"},
                ]
            )
            manager._client = mock_client

            # First message: no active run yet -> succeeds, watcher spawned for run-1.
            await manager._handle_chat(
                InboundMessage(
                    channel_name="github",
                    chat_id="zhfeng/llm-gateway",
                    user_id="zhfeng",
                    owner_user_id="agent-owner-1",
                    text="first comment",
                    metadata={"github": {"delivery_id": "d1"}},
                )
            )
            # Second message: thread is busy -> ConflictError -> buffered.
            await manager._handle_chat(
                InboundMessage(
                    channel_name="github",
                    chat_id="zhfeng/llm-gateway",
                    user_id="zhfeng",
                    owner_user_id="agent-owner-1",
                    text="second comment while busy",
                    metadata={"github": {"delivery_id": "d2"}},
                )
            )

            assert len(manager._followup_buffers["gh-thread-watch"]) == 1

            # The busy run completes -> watcher observes END_SENTINEL -> drains.
            await bridge.publish_end("run-1")
            await _wait_for(lambda: mock_client.runs.create.call_count == 3, timeout=2.0)

            drain_call = mock_client.runs.create.call_args_list[2]
            assert drain_call[0][0] == "gh-thread-watch"
            coalesced_text = drain_call[1]["input"]["messages"][0]["content"]
            assert "second comment while busy" in coalesced_text
            assert f"<{FOLLOWUP_BLOCK_TAG}>" in coalesced_text

            await _wait_for(lambda: "gh-thread-watch" not in manager._followup_buffers)

            # The drained run (run-2) also gets watched. Ending it with an
            # empty buffer must be a clean no-op — no 4th runs.create call.
            await bridge.publish_end("run-2")
            await asyncio.sleep(0.2)
            assert mock_client.runs.create.call_count == 3

        _run(go())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retired_status", [None, "success", "running"], ids=["end", "retired-finished", "retired-active"])
    async def test_followup_watcher_waits_for_end_after_stream_gap(self, tmp_path, retired_status):
        from langgraph_sdk.client import LangGraphClient

        from app.channels.manager import ChannelManager
        from deerflow.runtime import MemoryStreamBridge, StreamGap

        observed = asyncio.Queue()

        class ObservedBridge(MemoryStreamBridge):
            async def subscribe(self, run_id, **kwargs):
                observed.put_nowait((run_id, kwargs.get("last_event_id")))
                async for entry in super().subscribe(run_id, **kwargs):
                    if isinstance(entry, StreamGap):
                        observed.put_nowait(entry)
                    yield entry

        def runs(request):
            if request.method == "GET":
                observed.put_nowait(request.url.path)
                return httpx.Response(200, json={"run_id": "original", "status": retired_status})
            observed.put_nowait(json.loads(request.content)["input"]["messages"][0]["content"])
            return httpx.Response(200, json={"run_id": "followup", "status": "pending"})

        bridge = ObservedBridge(queue_maxsize=1)
        manager = ChannelManager(bus=MessageBus(), store=JsonChannelStore(path=tmp_path / "store.json"), get_stream_bridge=lambda: bridge)
        msg = InboundMessage(channel_name="github", chat_id="org/repo", user_id="reviewer", owner_user_id="owner", text="check the tests")
        async with httpx.AsyncClient(transport=httpx.MockTransport(runs), base_url="http://test") as http:
            manager._client = LangGraphClient(http)
            try:
                async with asyncio.timeout(5):
                    manager._maybe_spawn_followup_watcher("thread", {"run_id": "original"}, msg)
                    (watcher,) = manager._followup_watcher_tasks
                    assert await observed.get() == ("original", None)
                    manager._buffer_followup("thread", msg)

                    # Overflow the unread history twice while the original run is still active.
                    for _ in range(2):
                        await bridge.publish("original", "values", {"step": 1})
                        await bridge.publish("original", "values", {"step": 2})
                        gap = await observed.get()
                        assert isinstance(gap, StreamGap)
                        assert gap.latest_available_event_id is not None
                        assert await observed.get() == ("original", gap.latest_available_event_id)

                    if retired_status is None:
                        await bridge.publish_end("original")
                    else:
                        await bridge.cleanup("original")
                        gap = await observed.get()
                        assert isinstance(gap, StreamGap) and gap.latest_available_event_id is None
                        assert await observed.get() == "/threads/thread/runs/original"

                    await watcher
                    if retired_status == "running":
                        assert len(manager._followup_buffers["thread"]) == 1
                        assert observed.empty()
                        return
                    assert msg.text in await observed.get()
                    assert await observed.get() == ("followup", None)
                    assert "thread" not in manager._followup_buffers
            finally:
                await manager.stop()
                await bridge.close()

    def test_stop_cancels_inflight_followup_watcher_task(self):
        """A follow-up watcher spawned for a run that is still active must be
        tracked and actually cancelled+awaited by manager.stop() rather than
        left running as an orphaned task -- otherwise a run that ends AFTER
        shutdown would still fire a brand new runs.create() into a manager
        that has already been stopped."""
        from app.channels.manager import ChannelManager
        from deerflow.runtime import MemoryStreamBridge

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            bridge = MemoryStreamBridge()
            manager = ChannelManager(bus=bus, store=store, get_stream_bridge=lambda: bridge)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="carrier",
            )
            thread_id = "gh-thread-stop-watcher"
            # Something buffered, so a slipped-through drain would have a
            # non-empty batch to (wrongly) fire a run for.
            manager._buffer_followup(
                thread_id,
                InboundMessage(
                    channel_name="github",
                    chat_id="c",
                    user_id="u",
                    text="queued while busy",
                    metadata={"github": {"delivery_id": "d-stop-1"}},
                ),
            )

            mock_client = _make_mock_langgraph_client(thread_id=thread_id)
            mock_client.runs.create = AsyncMock(return_value={"run_id": "run-should-not-fire", "status": "pending"})
            manager._client = mock_client

            await manager.start()

            # Spawn a watcher for a run whose stream never ends -- it sits
            # suspended awaiting stream_bridge.subscribe(), exactly like a
            # real in-flight watcher for a long-running GitHub coding run.
            manager._maybe_spawn_followup_watcher(thread_id, {"run_id": "run-being-watched"}, carrier_msg)
            await asyncio.sleep(0.05)

            assert len(manager._followup_watcher_tasks) == 1
            watcher_task = next(iter(manager._followup_watcher_tasks))
            assert not watcher_task.done()

            await manager.stop()

            assert watcher_task.done()
            assert watcher_task.cancelled()
            assert watcher_task not in manager._followup_watcher_tasks

            # A late "run completed" signal for the (cancelled) watched run
            # must not resurrect a drain -- nothing is subscribed anymore.
            await bridge.publish_end("run-being-watched")
            await asyncio.sleep(0.1)
            mock_client.runs.create.assert_not_called()

        _run(go())

    def test_drain_after_stop_does_not_create_run(self, tmp_path):
        """Belt-and-suspenders guard: even if a drain call reaches
        _drain_followups_for_thread after the manager has been stopped (e.g.
        a watcher that had already slipped past its own cancellation point
        mid-drain), it must not fire client.runs.create against the stopped
        manager, and the buffered entries must remain untouched (not popped,
        not lost)."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            carrier_msg = InboundMessage(
                channel_name="github",
                chat_id="zhfeng/llm-gateway",
                user_id="zhfeng",
                owner_user_id="agent-owner-1",
                text="carrier",
            )
            thread_id = "gh-thread-post-stop-drain"
            manager._buffer_followup(
                thread_id,
                InboundMessage(
                    channel_name="github",
                    chat_id="c",
                    user_id="u",
                    text="queued",
                    metadata={"github": {"delivery_id": "d-post-stop-1"}},
                ),
            )

            await manager.start()
            await manager.stop()
            assert manager._running is False

            mock_client = MagicMock()
            mock_client.runs.create = AsyncMock(return_value={"run_id": "should-not-fire", "status": "pending"})

            await manager._drain_followups_for_thread(mock_client, thread_id, carrier_msg)

            mock_client.runs.create.assert_not_called()
            assert len(manager._followup_buffers[thread_id]) == 1

        _run(go())

    def test_channel_manager_get_stream_bridge_threaded_from_service(self):
        """The app.py -> service.py -> manager.py plumbing: ChannelService
        must forward get_stream_bridge through to its ChannelManager."""
        from app.channels.service import ChannelService

        sentinel = object()
        service = ChannelService(channels_config={}, get_stream_bridge=lambda: sentinel)

        assert service.manager._get_stream_bridge() is sentinel

    def test_start_channel_service_forwards_get_stream_bridge(self):
        """The module-level singleton entrypoint must also thread the
        callable through to ChannelService.from_app_config."""
        import app.channels.service as service_module

        captured: dict[str, object] = {}

        class _FakeService:
            async def start(self):
                return None

            def get_status(self):
                return {}

        def fake_from_app_config(app_config=None, *, get_stream_bridge=None, credentials_cipher=None, **_lease):
            captured["get_stream_bridge"] = get_stream_bridge
            return _FakeService()

        async def go():
            service_module._channel_service = None
            with patch.object(service_module.ChannelService, "from_app_config", staticmethod(fake_from_app_config)):
                sentinel = object()
                await service_module.start_channel_service(get_stream_bridge=lambda: sentinel)

            assert captured["get_stream_bridge"]() is sentinel

        try:
            _run(go())
        finally:
            service_module._channel_service = None


class _BoundIdentityRepo:
    def __init__(self, connections: list[dict[str, str | None]] | None = None) -> None:
        self.connections = list(connections or [])
        self.lookups: list[dict[str, str | None]] = []
        self.thread_sets: list[dict[str, str | None]] = []

    async def find_connection_by_external_identity(self, *, provider: str, external_account_id: str, workspace_id: str | None = None):
        self.lookups.append(
            {
                "provider": provider,
                "external_account_id": external_account_id,
                "workspace_id": workspace_id,
            }
        )
        for connection in self.connections:
            if connection.get("provider") == provider and connection.get("external_account_id") == external_account_id and connection.get("workspace_id") == workspace_id:
                return connection
        return None

    async def get_thread_id(self, connection_id: str, chat_id: str, topic_id: str | None = None):
        return None

    async def set_thread_id(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        provider: str,
        external_conversation_id: str,
        external_topic_id: str | None,
        thread_id: str,
    ) -> None:
        self.thread_sets.append(
            {
                "connection_id": connection_id,
                "owner_user_id": owner_user_id,
                "provider": provider,
                "external_conversation_id": external_conversation_id,
                "external_topic_id": external_topic_id,
                "thread_id": thread_id,
            }
        )

    async def claim_thread_id(self, **binding) -> str:
        await self.set_thread_id(**binding)
        return binding["thread_id"]


class TestChannelManagerBoundIdentityPolicy:
    def test_unbound_auth_enabled_chat_is_rejected_before_thread_or_run_creation(self, monkeypatch):
        from app.channels.manager import BOUND_IDENTITY_REQUIRED_MESSAGE, ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    text="hi",
                    thread_ts="1710000000.000100",
                )
            )

            assert len(outbound_received) == 1
            assert outbound_received[0].text == BOUND_IDENTITY_REQUIRED_MESSAGE
            assert outbound_received[0].thread_id == ""
            assert outbound_received[0].connection_id is None
            assert outbound_received[0].owner_user_id is None
            mock_client.threads.create.assert_not_called()
            mock_client.runs.wait.assert_not_called()

        _run(go())

    def test_bound_identity_repo_unavailable_uses_transient_failure_message(self, monkeypatch):
        from app.channels.manager import BOUND_IDENTITY_UNAVAILABLE_MESSAGE, ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    owner_user_id="deerflow-user-1",
                    connection_id="connection-1",
                    workspace_id="T123",
                    text="hi",
                )
            )

            assert len(outbound_received) == 1
            assert outbound_received[0].text == BOUND_IDENTITY_UNAVAILABLE_MESSAGE
            assert outbound_received[0].connection_id is None
            assert outbound_received[0].owner_user_id is None
            mock_client.threads.create.assert_not_called()
            mock_client.runs.wait.assert_not_called()

        _run(go())

    def test_unbound_auth_enabled_chat_is_rejected_before_run_creation(self, monkeypatch):
        from app.channels.manager import BOUND_IDENTITY_REQUIRED_MESSAGE, ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager.start()
            try:
                await asyncio.wait_for(
                    manager._handle_message(
                        InboundMessage(
                            channel_name="slack",
                            chat_id="C123",
                            user_id="U-platform",
                            text="hi",
                        )
                    ),
                    timeout=0.5,
                )
            finally:
                await manager.stop()

            assert len(outbound_received) == 1
            assert outbound_received[0].text == BOUND_IDENTITY_REQUIRED_MESSAGE
            assert outbound_received[0].connection_id is None
            assert outbound_received[0].owner_user_id is None

        _run(go())

    def test_bound_auth_enabled_chat_is_allowed_when_bound_identity_is_required(self, monkeypatch):
        from app.channels.manager import ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            repo = _BoundIdentityRepo(
                [
                    {
                        "id": "connection-1",
                        "owner_user_id": "deerflow-user-1",
                        "provider": "slack",
                        "external_account_id": "U-platform",
                        "workspace_id": "T123",
                    }
                ]
            )
            manager = ChannelManager(bus=bus, store=store, connection_repo=repo, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client(thread_id="thread-bound")
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    owner_user_id="deerflow-user-1",
                    connection_id="connection-1",
                    workspace_id="T123",
                    text="hi",
                )
            )

            mock_client.threads.create.assert_called_once()
            mock_client.runs.wait.assert_called_once()
            run_context = mock_client.runs.wait.call_args.kwargs["context"]
            assert run_context["user_id"] == "deerflow-user-1"
            assert run_context["channel_user_id"] == "U-platform"

        _run(go())

    def test_bound_auth_enabled_message_checks_bound_identity_once_on_hot_path(self, monkeypatch):
        from app.channels.manager import ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            repo = _BoundIdentityRepo(
                [
                    {
                        "id": "connection-1",
                        "owner_user_id": "deerflow-user-1",
                        "provider": "slack",
                        "external_account_id": "U-platform",
                        "workspace_id": "T123",
                    }
                ]
            )
            manager = ChannelManager(bus=bus, store=store, connection_repo=repo, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client(thread_id="thread-bound")
            manager._client = mock_client
            await manager.start()
            try:
                await manager._handle_message(
                    InboundMessage(
                        channel_name="slack",
                        chat_id="C123",
                        user_id="U-platform",
                        owner_user_id="deerflow-user-1",
                        connection_id="connection-1",
                        workspace_id="T123",
                        text="hi",
                    )
                )
            finally:
                await manager.stop()

            assert repo.lookups == [
                {
                    "provider": "slack",
                    "external_account_id": "U-platform",
                    "workspace_id": "T123",
                }
            ]
            mock_client.threads.create.assert_called_once()
            mock_client.runs.wait.assert_called_once()

        _run(go())

    def test_auth_enabled_chat_rejects_unverified_bound_identity(self, monkeypatch):
        from app.channels.manager import BOUND_IDENTITY_REQUIRED_MESSAGE, ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            repo = _BoundIdentityRepo(
                [
                    {
                        "id": "actual-connection",
                        "owner_user_id": "actual-owner",
                        "provider": "slack",
                        "external_account_id": "U-platform",
                        "workspace_id": None,
                    }
                ]
            )
            manager = ChannelManager(bus=bus, store=store, connection_repo=repo, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    owner_user_id="forged-owner",
                    connection_id="forged-connection",
                    text="hi",
                )
            )

            assert len(outbound_received) == 1
            assert outbound_received[0].text == BOUND_IDENTITY_REQUIRED_MESSAGE
            assert outbound_received[0].connection_id == "actual-connection"
            assert outbound_received[0].owner_user_id == "actual-owner"
            mock_client.threads.create.assert_not_called()
            mock_client.runs.wait.assert_not_called()

        _run(go())

    def test_auth_disabled_chat_keeps_default_user_when_bound_identity_is_required(self, monkeypatch):
        from app.channels.manager import ChannelManager
        from app.gateway.auth_disabled import AUTH_DISABLED_USER_ID

        monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client(thread_id="thread-local")
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    text="hi",
                )
            )

            mock_client.threads.create.assert_called_once()
            mock_client.runs.wait.assert_called_once()
            run_context = mock_client.runs.wait.call_args.kwargs["context"]
            assert run_context["user_id"] == AUTH_DISABLED_USER_ID
            assert run_context["channel_user_id"] == "U-platform"

        _run(go())

    def test_legacy_open_bot_mode_allows_unbound_auth_enabled_chat(self, monkeypatch):
        from app.channels.manager import ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=False)
            mock_client = _make_mock_langgraph_client(thread_id="thread-legacy")
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    text="hi",
                )
            )

            mock_client.threads.create.assert_called_once()
            mock_client.runs.wait.assert_called_once()
            run_context = mock_client.runs.wait.call_args.kwargs["context"]
            assert run_context["user_id"] == "U-platform"
            assert run_context["channel_user_id"] == "U-platform"

        _run(go())

    def test_unbound_auth_enabled_new_command_is_rejected_before_thread_creation(self, monkeypatch):
        from app.channels.manager import BOUND_IDENTITY_REQUIRED_MESSAGE, ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client()
            manager._client = mock_client
            outbound_received = []

            async def capture(msg):
                outbound_received.append(msg)

            bus.subscribe_outbound(capture)
            await manager._handle_command(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    text="/new",
                    msg_type=InboundMessageType.COMMAND,
                    thread_ts="1710000000.000100",
                )
            )

            assert len(outbound_received) == 1
            assert outbound_received[0].text == BOUND_IDENTITY_REQUIRED_MESSAGE
            assert outbound_received[0].thread_id == ""
            assert outbound_received[0].connection_id is None
            assert outbound_received[0].owner_user_id is None
            mock_client.threads.create.assert_not_called()

        _run(go())

    def test_bound_auth_enabled_new_command_creates_thread(self, monkeypatch):
        from app.channels.manager import ChannelManager

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            repo = _BoundIdentityRepo(
                [
                    {
                        "id": "connection-1",
                        "owner_user_id": "deerflow-user-1",
                        "provider": "slack",
                        "external_account_id": "U-platform",
                        "workspace_id": "T123",
                    }
                ]
            )
            manager = ChannelManager(bus=bus, store=store, connection_repo=repo, require_bound_identity=True)
            mock_client = _make_mock_langgraph_client(thread_id="thread-bound")
            manager._client = mock_client

            await manager._handle_command(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C123",
                    user_id="U-platform",
                    owner_user_id="deerflow-user-1",
                    connection_id="connection-1",
                    workspace_id="T123",
                    text="/new",
                    msg_type=InboundMessageType.COMMAND,
                )
            )

            mock_client.threads.create.assert_called_once()

        _run(go())

    def test_webhook_channel_run_policy_opts_out_of_bound_identity_gate(self, monkeypatch):
        """A channel whose ChannelRunPolicy declares ``requires_bound_identity=False``
        is exempt from the per-sender bound-identity gate, even when
        ``require_bound_identity=True`` is on for interactive IM channels in the
        same deployment. This is what lets GitHub webhook deliveries reach the
        agent: they are HMAC-authenticated at the route, and the sender→DeerFlow
        binding lives in the agent's config.yaml ownership, not in the
        channel-connections table.
        """
        from app.channels.manager import ChannelManager
        from app.channels.run_policy import CHANNEL_RUN_POLICY, ChannelRunPolicy

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        # Save+restore so test parallelism / re-import side effects from
        # app.gateway.github.run_policy don't leak across tests.
        original = CHANNEL_RUN_POLICY.get("webhook-fixture")
        CHANNEL_RUN_POLICY["webhook-fixture"] = ChannelRunPolicy(
            is_interactive=False,
            requires_bound_identity=False,
        )
        try:

            async def go():
                bus = MessageBus()
                store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
                manager = ChannelManager(bus=bus, store=store, require_bound_identity=True)
                mock_client = _make_mock_langgraph_client(thread_id="thread-webhook")
                manager._client = mock_client

                await manager._handle_chat(
                    InboundMessage(
                        channel_name="webhook-fixture",
                        chat_id="repo-owner/repo-name",
                        user_id="commenter-login",
                        # owner_user_id is set by the dispatcher from the
                        # agent binding, NOT from a channel-connection row.
                        owner_user_id="agent-installer-user",
                        text="hi",
                    )
                )

                # If the gate fired, threads.create would never be called and
                # one outbound rejection would be on the bus instead. We
                # assert the agent path ran.
                mock_client.threads.create.assert_called_once()
                mock_client.runs.wait.assert_called_once()

            _run(go())
        finally:
            if original is None:
                CHANNEL_RUN_POLICY.pop("webhook-fixture", None)
            else:
                CHANNEL_RUN_POLICY["webhook-fixture"] = original


class TestChannelManagerConnectionRouting:
    def test_connection_scoped_conversations_do_not_share_threads(self, tmp_path, monkeypatch):
        from app.channels.manager import ChannelManager
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME
        from deerflow.persistence.engine import close_engine

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)

        async def go():
            repo = await _make_channel_connection_repo(tmp_path)
            alice = await repo.upsert_connection(
                owner_user_id="alice",
                provider="slack",
                external_account_id="U-alice",
                workspace_id="T1",
            )
            bob = await repo.upsert_connection(
                owner_user_id="bob",
                provider="slack",
                external_account_id="U-bob",
                workspace_id="T1",
            )

            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "legacy-store.json")
            manager = ChannelManager(bus=bus, store=store, connection_repo=repo)
            mock_client = _make_mock_langgraph_client()
            mock_client.threads.create = AsyncMock(
                side_effect=[
                    {"thread_id": "thread-alice"},
                    {"thread_id": "thread-bob"},
                ]
            )
            manager._client = mock_client

            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C-shared",
                    user_id="U-alice",
                    owner_user_id="alice",
                    connection_id=alice["id"],
                    text="hello",
                    thread_ts="1710000000.000100",
                    topic_id="1710000000.000100",
                )
            )
            await manager._handle_chat(
                InboundMessage(
                    channel_name="slack",
                    chat_id="C-shared",
                    user_id="U-bob",
                    owner_user_id="bob",
                    connection_id=bob["id"],
                    text="hello",
                    thread_ts="1710000000.000100",
                    topic_id="1710000000.000100",
                )
            )

            assert await repo.get_thread_id(alice["id"], "C-shared", "1710000000.000100") == "thread-alice"
            assert await repo.get_thread_id(bob["id"], "C-shared", "1710000000.000100") == "thread-bob"
            assert await store.list_entries() == []

            first_context = mock_client.runs.wait.call_args_list[0].kwargs["context"]
            second_context = mock_client.runs.wait.call_args_list[1].kwargs["context"]
            assert first_context["user_id"] == "alice"
            assert first_context["channel_user_id"] == "U-alice"
            assert second_context["user_id"] == "bob"
            assert second_context["channel_user_id"] == "U-bob"

            first_create_headers = mock_client.threads.create.call_args_list[0].kwargs["headers"]
            second_create_headers = mock_client.threads.create.call_args_list[1].kwargs["headers"]
            assert first_create_headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] == "alice"
            assert second_create_headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] == "bob"

            first_run_headers = mock_client.runs.wait.call_args_list[0].kwargs["headers"]
            second_run_headers = mock_client.runs.wait.call_args_list[1].kwargs["headers"]
            assert first_run_headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] == "alice"
            assert second_run_headers[INTERNAL_OWNER_USER_ID_HEADER_NAME] == "bob"

        try:
            _run(go())
        finally:
            _run(close_engine())


# ---------------------------------------------------------------------------
# ChannelService tests
# ---------------------------------------------------------------------------


class TestExtractArtifacts:
    @pytest.mark.parametrize(
        "results, expected",
        [
            (["error", "error"], []),
            (["success", "error"], ["first.md"]),
            (["error", "success"], ["second.md"]),
            (["success", "success"], ["first.md", "second.md"]),
            (["error"], []),
            (["success"], []),
        ],
    )
    def test_parallel_presentations_with_duplicate_ids(self, results, expected):
        from app.channels.manager import _extract_artifacts

        calls = [{"id": "dup", "name": "present_files", "args": {"filepaths": [f"/mnt/user-data/outputs/{name}.md"]}} for name in ("first", "second")]
        messages = [{"type": "ai", "tool_calls": calls}]
        messages.extend({"type": "tool", "name": "present_files", "tool_call_id": "dup", "status": status} for status in results)
        assert _extract_artifacts(messages) == [f"/mnt/user-data/outputs/{name}" for name in expected]

    @pytest.mark.parametrize("call_id, result_id", [("", ""), (None, "missing_tool_call_id"), (None, "None"), ("  ", "")])
    def test_rejected_presentation_without_provider_id(self, call_id, result_id):
        from app.channels.manager import _extract_artifacts

        messages = [
            {"type": "ai", "tool_calls": [{"id": call_id, "name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/old.md"]}}]},
            {"type": "tool", "name": "present_files", "tool_call_id": result_id, "status": "error"},
            {"type": "ai", "tool_calls": [{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/new.md"]}}]},
            {"type": "tool", "name": "present_files", "tool_call_id": "", "content": "Successfully presented files"},
        ]
        assert _extract_artifacts(messages) == ["/mnt/user-data/outputs/new.md"]

    @pytest.mark.parametrize(
        "failure",
        [
            {"status": "error"},
            {"status": "success", "additional_kwargs": {"deerflow_tool_meta": {"status": "error"}}},
            {"content": [{"type": "text", "text": "Error: invalid output"}]},
        ],
    )
    def test_rejection_is_scoped_to_one_parallel_call_and_one_occurrence(self, failure):
        from app.channels.manager import _extract_artifacts

        def call(call_id, filename):
            return {"name": "present_files", "id": call_id, "args": {"filepaths": [f"/mnt/user-data/outputs/{filename}"]}}

        messages = [
            {"type": "human", "content": "send the reports"},
            {"type": "ai", "tool_calls": [call("a", "first.md")]},
            {"type": "tool", "tool_call_id": "a", "content": "Successfully presented files"},
            {"type": "ai", "tool_calls": [call("a", "rejected.md"), call("b", "second.md")]},
            {"type": "tool", "tool_call_id": "b", "content": "Successfully presented files"},
            {"type": "tool", "tool_call_id": "a", **failure},
            {"type": "ai", "tool_calls": [call("a", "third.md")]},
            {"type": "tool", "tool_call_id": "a", "content": "Successfully presented files"},
        ]
        assert _extract_artifacts(messages) == [f"/mnt/user-data/outputs/{name}.md" for name in ("first", "second", "third")]

    def test_extracts_from_present_files_tool_call(self):
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "generate report"},
                {
                    "type": "ai",
                    "content": "Here is your report.",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                    ],
                },
                {"type": "tool", "name": "present_files", "content": "Successfully presented files"},
            ]
        }
        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/report.md"]

    def test_empty_when_no_present_files(self):
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "hello"},
                {"type": "ai", "content": "hello"},
            ]
        }
        assert _extract_artifacts(result) == []

    def test_empty_for_list_result_no_tool_calls(self):
        from app.channels.manager import _extract_artifacts

        result = [{"type": "ai", "content": "hello"}]
        assert _extract_artifacts(result) == []

    def test_only_extracts_after_last_human_message(self):
        """Artifacts from previous turns (before the last human message) should be ignored."""
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "make report"},
                {
                    "type": "ai",
                    "content": "Created report.",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                    ],
                },
                {"type": "tool", "name": "present_files", "content": "ok"},
                {"type": "human", "content": "add chart"},
                {
                    "type": "ai",
                    "content": "Created chart.",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/chart.png"]}},
                    ],
                },
                {"type": "tool", "name": "present_files", "content": "ok"},
            ]
        }
        # Should only return chart.png (from the last turn)
        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/chart.png"]

    def test_multiple_files_in_single_call(self):
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "export"},
                {
                    "type": "ai",
                    "content": "Done.",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/a.txt", "/mnt/user-data/outputs/b.csv"]}},
                    ],
                },
            ]
        }
        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/a.txt", "/mnt/user-data/outputs/b.csv"]

    def test_multiple_calls_keep_presentation_order_and_deduplicate(self):
        """A file presented twice in one turn is delivered once, in the order presented.

        ``present_files`` relies on the ``merge_artifacts`` reducer, which keeps
        first-presented order and drops repeats; the IM reply must match it.
        """
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "chart then report"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [{"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/chart.png"]}}],
                },
                {"type": "tool", "name": "present_files", "content": "Successfully presented files"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md", "/mnt/user-data/outputs/chart.png"]}},
                    ],
                },
                {"type": "tool", "name": "present_files", "content": "Successfully presented files"},
                {"type": "ai", "content": "Done."},
            ]
        }

        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/chart.png", "/mnt/user-data/outputs/report.md"]

    def test_single_call_with_repeated_path_delivers_it_once(self):
        """``merge_artifacts`` also drops repeats inside one ``present_files`` call."""
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "send the chart"},
                {
                    "type": "ai",
                    "content": "",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/chart.png", "/mnt/user-data/outputs/report.md", "/mnt/user-data/outputs/chart.png"]}},
                    ],
                },
                {"type": "tool", "name": "present_files", "content": "Successfully presented files"},
                {"type": "ai", "content": "Done."},
            ]
        }

        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/chart.png", "/mnt/user-data/outputs/report.md"]

    def test_ignores_hidden_human_control_messages(self):
        """Hidden control messages should not hide current-turn present_files artifacts."""
        from app.channels.manager import _extract_artifacts

        result = {
            "messages": [
                {"type": "human", "content": "export"},
                {
                    "type": "ai",
                    "content": "Done.",
                    "tool_calls": [
                        {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/plan.md"]}},
                    ],
                },
                {
                    "type": "human",
                    "name": "todo_completion_reminder",
                    "content": "mark tasks complete",
                    "additional_kwargs": {"hide_from_ui": True},
                },
            ]
        }

        assert _extract_artifacts(result) == ["/mnt/user-data/outputs/plan.md"]


class TestFormatArtifactText:
    def test_single_artifact(self):
        from app.channels.manager import _format_artifact_text

        text = _format_artifact_text(["/mnt/user-data/outputs/report.md"])
        assert text == "Created File: 📎 report.md"

    def test_multiple_artifacts(self):
        from app.channels.manager import _format_artifact_text

        text = _format_artifact_text(
            ["/mnt/user-data/outputs/a.txt", "/mnt/user-data/outputs/b.csv"],
        )
        assert text == "Created Files: 📎 a.txt、b.csv"


class TestHandleChatWithArtifacts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_id, second_id, snapshot, expect_accepted",
        [("dup", "dup", False, False), (None, "", False, False), ("a", "b", False, True), ("dup", "dup", True, True)],
    )
    async def test_parallel_presentations_finish_in_reverse_order(self, tmp_path, monkeypatch, first_id, second_id, snapshot, expect_accepted):
        from app.gateway.services import format_sse

        def call(call_id, *files):
            return {"id": call_id, "name": "present_files", "args": {"filepaths": [f"/mnt/user-data/{path}" for path in files]}}

        calls = [call(first_id, "outputs/rejected.md", "uploads/original.zip"), call(second_id, "outputs/accepted.md"), call("other", "outputs/other.md")]
        messages = [{"type": "ai", "tool_calls": calls}]
        results = [{"type": "tool", "name": "present_files", "tool_call_id": tc["id"], "content": "Error: invalid batch" if i == 0 else "Successfully presented files"} for i, tc in enumerate(calls)]
        frames = [format_sse("values", {"messages": messages})]
        frames.extend(format_sse("messages-tuple", [result, {"langgraph_node": "tools"}]) for result in reversed(results))
        if snapshot:
            frames.append(format_sse("values", {"messages": [*messages, *results]}))

        outbound = await _replay_channel_sse(tmp_path, monkeypatch, frames, finish="eof")
        text = outbound[-1][0]
        assert "rejected.md" not in text
        assert "original.zip" not in text
        assert ("accepted.md" in text) == expect_accepted
        assert "other.md" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event", ["messages", "messages-tuple"])
    @pytest.mark.parametrize("tail", ["rejected", "pending", "accepted", "retry", "step-limit"])
    async def test_presentation_after_last_stream_snapshot(self, tmp_path, monkeypatch, event, tail):
        from app.gateway.services import format_sse

        def call(filename):
            return {"type": "ai", "tool_calls": [{"id": "same", "name": "present_files", "args": {"filepaths": [f"/mnt/user-data/outputs/{filename}"]}}]}

        ok = {"type": "tool", "tool_call_id": "same", "name": "present_files", "content": "Successfully presented files"}
        rejected = {**ok, "content": "Error: invalid batch"}
        messages = [{"type": "human", "content": "send reports"}, call("first.md"), ok, call("next.md")]
        frames = [format_sse("values", {"messages": messages})]
        if tail != "pending":
            frames.append(format_sse(event, [ok if tail == "accepted" else rejected, {"langgraph_node": "tools"}]))
        if tail == "retry":
            frames.append(format_sse("values", {"messages": [*messages, rejected, call("retry.md"), ok]}))
        if tail == "step-limit":
            frames.append(format_sse("error", {"name": "GraphRecursionError", "message": "Step limit reached."}))

        outbound = await _replay_channel_sse(tmp_path, monkeypatch, frames, finish="end" if tail in ("retry", "step-limit") else "eof")
        text = outbound[-1][0]
        assert "first.md" in text
        assert ("next.md" in text) == (tail == "accepted")
        assert ("retry.md" in text) == (tail == "retry")
        assert ("Step limit reached." in text) == (tail == "step-limit")
        assert "invalid batch" not in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("channel, cut_stream", [("feishu", False), ("slack", False), ("feishu", True)])
    @pytest.mark.parametrize("retry", [False, True])
    async def test_rejected_batch_contributes_no_uploads_or_filenames(self, tmp_path, monkeypatch, channel, cut_stream, retry):
        from langgraph_sdk.client import LangGraphClient

        from app.gateway.services import format_sse
        from deerflow.config.paths import Paths
        from deerflow.tools.builtins import present_file_tool

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths._paths", paths)
        paths.ensure_thread_dirs("thread-1", user_id="user-1")
        outputs = paths.sandbox_outputs_dir("thread-1", user_id="user-1")
        (outputs / "notice.md").write_text("Notice", encoding="utf-8")
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs)}}, context={"thread_id": "thread-1", "user_id": "user-1"})
        notice = "/mnt/user-data/outputs/notice.md"
        messages = [{"type": "human", "content": "Send the notice and the original archive"}]

        def present(call_id, files):
            result = present_file_tool.func(runtime=runtime, filepaths=files, tool_call_id=call_id)
            messages.append({"type": "ai", "content": "Preparing files.", "tool_calls": [{"id": call_id, "name": "present_files", "args": {"filepaths": files}}]})
            messages.append({**result.update["messages"][0].model_dump(mode="json"), "name": "present_files"})
            return result.update.get("artifacts", [])

        assert present("batch", [notice, "/mnt/user-data/uploads/original.zip"]) == []
        if retry:
            assert present("retry", [notice]) == [notice]
        messages.append({"type": "ai", "content": "Finished."})

        def respond(request):
            state = {"messages": messages}
            if request.url.path.endswith("/stream"):
                if cut_stream:
                    # Disconnect after the last tool response but before its state snapshot.
                    frames = format_sse("values", {"messages": messages[:-2]}) + format_sse("messages", [messages[-2], {"langgraph_node": "tools"}])
                else:
                    frames = format_sse("values", state) + format_sse("end", None)
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=frames)
            return httpx.Response(200, json=state)

        bus, _, manager = _make_channel_manager(tmp_path)
        capture = AsyncMock()
        bus.subscribe_outbound(capture)
        inbound = InboundMessage(channel_name=channel, chat_id="chat", user_id="user-1", text=messages[0]["content"])
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://test/api") as http:
            await manager._handle_chat_on_thread(LangGraphClient(http), inbound, "thread-1", storage_user_id="user-1")

        reply = capture.await_args.args[0]
        assert reply.is_final
        assert reply.text.startswith("Preparing files." if cut_stream else "Finished.")
        assert reply.artifacts == ([notice] if retry else [])
        assert [item.filename for item in reply.attachments] == (["notice.md"] if retry else [])
        assert "original.zip" not in reply.text
        assert reply.text.count("notice.md") == int(retry)

    def test_bound_owner_artifacts_resolve_from_owner_outputs_bucket(self, tmp_path, monkeypatch):
        from app.channels.manager import ChannelManager
        from deerflow.config.paths import Paths

        paths = Paths(tmp_path)
        monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
        # Attachment resolution goes through the shared outputs-confinement
        # helper, which binds ``get_paths`` at import like the other consumers.
        monkeypatch.setattr("app.gateway.path_utils.get_paths", lambda: paths)
        outputs_dir = paths.sandbox_outputs_dir("test-thread-123", user_id="owner-1")
        outputs_dir.mkdir(parents=True)
        (outputs_dir / "report.md").write_text("owner report", encoding="utf-8")

        async def go():
            bus = MessageBus()
            store = JsonChannelStore(path=tmp_path / "store.json")
            manager = ChannelManager(bus=bus, store=store)

            run_result = {
                "messages": [
                    {"type": "human", "content": "generate report"},
                    {
                        "type": "ai",
                        "content": "Here is your report.",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                ],
            }
            mock_client = _make_mock_langgraph_client(run_result=run_result)
            manager._client = mock_client

            outbound_received = []
            bus.subscribe_outbound(lambda msg: outbound_received.append(msg))
            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="c1",
                    user_id="U-platform",
                    owner_user_id="owner-1",
                    connection_id="connection-1",
                    text="generate report",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            assert len(outbound_received[0].attachments) == 1
            assert outbound_received[0].attachments[0].actual_path == outputs_dir / "report.md"

        _run(go())

    def test_artifacts_appended_to_text(self, tmp_path):
        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            run_result = {
                "messages": [
                    {"type": "human", "content": "generate report"},
                    {
                        "type": "ai",
                        "content": "Here is your report.",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                ],
            }
            mock_client = _make_mock_langgraph_client(run_result=run_result)
            manager._client = mock_client

            outbound_received = []
            bus.subscribe_outbound(lambda msg: outbound_received.append(msg))
            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="c1",
                    user_id="u1",
                    text="generate report",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            assert "Here is your report." in outbound_received[0].text
            assert "report.md" in outbound_received[0].text
            assert outbound_received[0].artifacts == ["/mnt/user-data/outputs/report.md"]

        _run(go())

    def test_artifacts_only_no_text(self, tmp_path):
        """When agent produces artifacts but no text, the artifacts should be the response."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            run_result = {
                "messages": [
                    {"type": "human", "content": "export data"},
                    {
                        "type": "ai",
                        "content": "",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/output.csv"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                ],
            }
            mock_client = _make_mock_langgraph_client(run_result=run_result)
            manager._client = mock_client

            outbound_received = []
            bus.subscribe_outbound(lambda msg: outbound_received.append(msg))
            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="c1",
                    user_id="u1",
                    text="export data",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            # Should NOT be the "(No response from agent)" fallback
            assert outbound_received[0].text != "(No response from agent)"
            assert "output.csv" in outbound_received[0].text
            assert outbound_received[0].artifacts == ["/mnt/user-data/outputs/output.csv"]

        _run(go())

    def test_hidden_human_control_message_does_not_trigger_no_response_fallback(self, tmp_path):
        """Plan-mode hidden control messages should not mask the final AI response."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            run_result = {
                "messages": [
                    {"type": "human", "content": "make a plan"},
                    {"type": "ai", "content": "Here is a concrete plan."},
                    {
                        "type": "human",
                        "name": "todo_reminder",
                        "content": "sync todos",
                        "additional_kwargs": {"hide_from_ui": True},
                    },
                ]
            }
            mock_client = _make_mock_langgraph_client(run_result=run_result)
            manager._client = mock_client

            outbound_received = []
            bus.subscribe_outbound(lambda msg: outbound_received.append(msg))
            await manager.start()

            await bus.publish_inbound(
                InboundMessage(
                    channel_name="test",
                    chat_id="c1",
                    user_id="u1",
                    text="make a plan",
                )
            )
            await _wait_for(lambda: len(outbound_received) >= 1)
            await manager.stop()

            assert len(outbound_received) == 1
            assert outbound_received[0].text == "Here is a concrete plan."

        _run(go())

    def test_only_last_turn_artifacts_returned(self, tmp_path):
        """Only artifacts from the current turn's present_files calls should be included."""

        async def go():
            bus, store, manager = _make_channel_manager(tmp_path)

            # Turn 1: produces report.md
            turn1_result = {
                "messages": [
                    {"type": "human", "content": "make report"},
                    {
                        "type": "ai",
                        "content": "Created report.",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                ],
            }
            # Turn 2: accumulated messages include turn 1's artifacts, but only chart.png is new
            turn2_result = {
                "messages": [
                    {"type": "human", "content": "make report"},
                    {
                        "type": "ai",
                        "content": "Created report.",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/report.md"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                    {"type": "human", "content": "add chart"},
                    {
                        "type": "ai",
                        "content": "Created chart.",
                        "tool_calls": [
                            {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/outputs/chart.png"]}},
                        ],
                    },
                    {"type": "tool", "name": "present_files", "content": "ok"},
                ],
            }

            mock_client = _make_mock_langgraph_client(thread_id="thread-dup-test")
            mock_client.runs.wait = AsyncMock(side_effect=[turn1_result, turn2_result])
            manager._client = mock_client

            outbound_received = []
            outbound_queue: asyncio.Queue[OutboundMessage] = asyncio.Queue()

            async def record_outbound(msg: OutboundMessage) -> None:
                outbound_received.append(msg)
                await outbound_queue.put(msg)

            bus.subscribe_outbound(record_outbound)
            await manager.start()
            try:
                # Model completed turns on one thread; concurrent worker replies
                # can arrive in either order after off-loop artifact preparation.
                for text in ["make report", "add chart"]:
                    msg = InboundMessage(
                        channel_name="test",
                        chat_id="c1",
                        user_id="u1",
                        text=text,
                        topic_id="topic-dup",
                    )
                    await bus.publish_inbound(msg)
                    await asyncio.wait_for(outbound_queue.get(), timeout=5.0)
            finally:
                await manager.stop()

            assert len(outbound_received) == 2

            # Turn 1: should include report.md
            assert "report.md" in outbound_received[0].text
            assert outbound_received[0].artifacts == ["/mnt/user-data/outputs/report.md"]

            # Turn 2: should include ONLY chart.png (report.md is from previous turn)
            assert "chart.png" in outbound_received[1].text
            assert "report.md" not in outbound_received[1].text
            assert outbound_received[1].artifacts == ["/mnt/user-data/outputs/chart.png"]

        _run(go())


class TestDiscordChannel:
    # Auto-generated ids for these payloads run 2-36 KB; the 36 KB one exceeds the
    # 32767-char PYTEST_CURRENT_TEST limit on Windows, so give them short ids.
    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("x" * 1990 + "\n\n" + "y" * 30, id="paragraph-tail"),
            pytest.param("x" * 2000 + "\n\n\n" + "y" * 30, id="paragraph-trailing-newlines"),
            pytest.param("x" * 2000 + "\n" + "y" * 2000, id="newline-mid-message"),
            pytest.param(("第一段\n\n" + "句" * 1990 + "\n\n最后一段") * 3, id="multibyte-paragraphs"),
            pytest.param("x" * 4500, id="unbroken-run"),
            pytest.param("```py\nprint(1)\n```\n" + "x" * 1990 + "\n" + "y" * 30, id="code-block-closed-before-split"),
            pytest.param("use ```inline``` here " * 200, id="inline-backticks"),
            pytest.param("```inline``` opens no block\n" * 150, id="code-block-closed-on-its-opening-line"),
            pytest.param("```python\nprint(1)```\n\n" + "This is ordinary prose after the example.\n" * 100, id="code-block-closed-right-after-its-code"),
            pytest.param("~~~js\n" + "let a = 1;\n" * 400 + "~~~", id="tildes-open-no-code-block"),
            pytest.param("\\```py\n" + "not code\n" * 400, id="escaped-backticks-open-no-code-block"),
            pytest.param("```" + "i" * 600 + "\n" + "code line\n" * 400 + "```", id="language-tag-too-long-to-carry"),
        ],
    )
    def test_split_text_preserves_content_within_discord_limit(self, text: str):
        from app.channels.discord import _DISCORD_MAX_MESSAGE_LEN, DiscordChannel

        chunks = DiscordChannel._split_text(text)

        assert all(0 < len(chunk) <= _DISCORD_MAX_MESSAGE_LEN for chunk in chunks)
        assert "".join(chunks) == text

    def test_split_text_preserves_empty_and_short_messages(self):
        from app.channels.discord import DiscordChannel

        assert DiscordChannel._split_text("") == [""]
        assert DiscordChannel._split_text("hello\n\nworld") == ["hello\n\nworld"]

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param(
                "intro\n```py\n" + "".join(f"line {i:02d} of code\n" for i in range(8)) + "```\nafter\n",
                [
                    "intro\n```py\nline 00 of code\nline 01 of code\nline 02 of code\nline 03 of code\n```",
                    "```py\nline 04 of code\nline 05 of code\nline 06 of code\nline 07 of code\n```\nafter\n",
                ],
                id="closed-and-reopened",
            ),
            pytest.param(
                "```py\n" + "".join(f"line {i:02d} of code\n" for i in range(6)) + "print(9)```\nafter\n",
                [
                    "```py\nline 00 of code\nline 01 of code\nline 02 of code\nline 03 of code\n```",
                    "```py\nline 04 of code\nline 05 of code\nprint(9)```\nafter\n",
                ],
                id="block-closing-right-after-its-last-code",
            ),
            pytest.param(
                "```py\nprint(1)```\n" + "".join(f"prose line {i:02d}\n" for i in range(8)),
                [
                    "```py\nprint(1)```\n" + "".join(f"prose line {i:02d}\n" for i in range(4)),
                    "".join(f"prose line {i:02d}\n" for i in range(4, 8)),
                ],
                id="prose-after-a-closed-block-stays-prose",
            ),
            pytest.param(
                "Run this: ```sh\n" + "echo step\n" * 12 + "```",
                ["Run this: ```sh\n" + "echo step\n" * 6 + "```", "```sh\n" + "echo step\n" * 6 + "```"],
                id="block-opening-mid-line",
            ),
            pytest.param(
                "x" * 66 + "\n```py\n" + "code\n" * 3 + "```",
                ["x" * 66 + "\n", "```py\n" + "code\n" * 3 + "```"],
                id="block-opening-on-the-last-line-moves-to-the-next-message",
            ),
            pytest.param(
                "```py\n" + "x" * 35 + "\n" + "x" * 34 + "\n```\nafter\n",
                ["```py\n" + "x" * 35 + "\n" + "x" * 34 + "\n```", "\nafter\n"],
                id="closing-run-ending-at-the-limit-stays-in-the-message",
            ),
            pytest.param(
                "```py\n" + ("x" * 34 + "\n") * 2 + "\n\n```\nafter\n",
                ["```py\n" + "x" * 34 + "\n```", "```py\n" + "x" * 34 + "\n\n\n```\nafter\n"],
                id="reopened-block-keeps-code-before-its-closing-run",
            ),
            pytest.param(
                "```\n" + "z" * 170 + "\n```",
                ["```\n" + "z" * 72 + "\n```", "```\n" + "z" * 72 + "\n```", "```\n" + "z" * 26 + "\n```"],
                id="unbroken-code-line",
            ),
            pytest.param(
                "```py\n" + "line of code\n" * 10,
                ["```py\n" + "line of code\n" * 5 + "```", "```py\n" + "line of code\n" * 5],
                id="unterminated-block-stays-unterminated",
            ),
            pytest.param(
                "w" * 70 + "```python\n" + "print(1)\n" * 8 + "```",
                ["w" * 70, "```python\n" + "print(1)\n" * 7 + "```", "```python\nprint(1)\n```"],
                id="cut-in-the-language-tag-moves-the-block-to-the-next-message",
            ),
            pytest.param(
                "w" * 66 + "```python\n" + "print(1)\n" * 8 + "```",
                ["w" * 66, "```python\n" + "print(1)\n" * 7 + "```", "```python\nprint(1)\n```"],
                id="cut-before-the-first-code-moves-the-block-to-the-next-message",
            ),
            pytest.param(
                "```py\r\n" + "line of code\r\n" * 8 + "```\r\nafter\r\n",
                ["```py\r\n" + "line of code\r\n" * 4 + "```", "```py\n" + "line of code\r\n" * 4 + "```\r\nafter\r\n"],
                id="crlf-block-reopens-with-its-language-tag",
            ),
        ],
    )
    def test_split_text_closes_and_reopens_a_cut_code_block(self, monkeypatch, text: str, expected: list[str]):
        """A split inside a code block must leave both messages rendering it as code.

        Without this the first message ends in an unclosed block and the second
        starts with bare code, so neither renders a code block and the code is
        read as markdown. Text after a closed block must stay prose.
        """
        from app.channels import discord as discord_module

        monkeypatch.setattr(discord_module, "_DISCORD_MAX_MESSAGE_LEN", 80)

        chunks = discord_module.DiscordChannel._split_text(text)

        assert chunks == expected
        assert all(len(chunk) <= 80 for chunk in chunks)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("w" * 78 + "```code```", ["w" * 78, "```code```"], id="backtick-run"),
            pytest.param("w" * 79 + "\\```code", ["w" * 79, "\\```code"], id="escape"),
            pytest.param("w" * 79 + "\r\nmore", ["w" * 79, "\r\nmore"], id="crlf"),
        ],
    )
    def test_split_text_cut_inside_a_line_keeps_backtick_runs_escapes_and_crlf_whole(self, monkeypatch, text: str, expected: list[str]):
        """A cut through ```, a backslash escape or a CRLF would change which runs open a block."""
        from app.channels import discord as discord_module

        monkeypatch.setattr(discord_module, "_DISCORD_MAX_MESSAGE_LEN", 80)

        assert discord_module.DiscordChannel._split_text(text) == expected

    def test_split_text_keeps_a_long_code_block_rendering_at_discord_limit(self):
        from app.channels.discord import _DISCORD_MAX_MESSAGE_LEN, DiscordChannel

        code = "".join(f"    result_{i} = compute_value({i}, factor=2)\n" for i in range(150))
        text = "Here is the script:\n\n```python\n" + code + "```\n\nRun it with python."

        chunks = DiscordChannel._split_text(text)

        assert len(chunks) > 2
        assert all(len(chunk) <= _DISCORD_MAX_MESSAGE_LEN for chunk in chunks)
        # Every message closes the block it opens.
        assert all(sum(line.startswith("```") for line in chunk.split("\n")) == 2 for chunk in chunks)
        assert chunks[0].startswith("Here is the script:\n\n```python\n")
        assert all(chunk.endswith("\n```") for chunk in chunks[:-1])
        assert all(chunk.startswith("```python\n    result_") for chunk in chunks[1:])
        assert chunks[-1].endswith("```\n\nRun it with python.")

    # Discord's client renders a code block from three backticks to the next
    # three, with an optional language tag line; it is not CommonMark.
    _DISCORD_CODE_BLOCK_RE = re.compile(r"```(?:([a-z0-9_+\-.#]+?)\n)?\n*([^\n][\s\S]*?)\n*```", re.IGNORECASE)

    @classmethod
    def _discord_render(cls, text: str) -> tuple[str, str, bool]:
        """(prose, code, ends inside a block) of *text* as the Discord client shows it, line breaks dropped."""
        # The client's parser turns CRLF and a lone CR into LF before it parses.
        text = re.sub(r"\r\n?", "\n", text)
        prose, code, index = [], [], 0
        while index < len(text):
            if text[index] == "\\" and re.match(r"[^0-9A-Za-z\s]", text[index + 1 : index + 2]):
                prose.append(text[index : index + 2])
                index += 2
                continue
            if text.startswith("```", index):
                if block := cls._DISCORD_CODE_BLOCK_RE.match(text, index):
                    code.append(block.group(2))
                    index = block.end()
                    continue
                if "```" not in text[index + 3 :]:
                    tail = text[index + 3 :]
                    language = re.match(r"[a-z0-9_+\-.#]+?\n", tail, re.IGNORECASE)
                    code.append(tail[language.end() :] if language else tail)
                    return "".join(prose).replace("\n", ""), "".join(code).replace("\n", ""), True
            prose.append(text[index])
            index += 1
        return "".join(prose).replace("\n", ""), "".join(code).replace("\n", ""), False

    def test_split_text_with_code_blocks_keeps_prose_and_code_apart(self, monkeypatch):
        """Random replies mixing prose and code blocks render the same prose and code once split.

        The expected rendering comes from Discord's code-block rule applied to
        the whole reply, independently of the splitter's own parser.
        """
        import random

        from app.channels import discord as discord_module

        limit = 120
        monkeypatch.setattr(discord_module, "_DISCORD_MAX_MESSAGE_LEN", limit)
        rng = random.Random(8086)
        pieces = ["```", "```py\n", "```py\r\n", "x```", "\\```", "~~~\n", "````", "\n", "\n\n", "\r\n"]

        for _ in range(300):
            parts = []
            for _ in range(rng.randint(1, 60)):
                # Prose has spaces, so no prose run after backticks reads as a language tag.
                parts.append(rng.choice(pieces) if rng.random() < 0.2 else "ww " * rng.randint(0, 20) + rng.choice(("\n", "\r\n")))
            text = "".join(parts)

            chunks = discord_module.DiscordChannel._split_text(text)

            assert all(0 < len(chunk) <= limit for chunk in chunks), text
            rendered = [self._discord_render(chunk) for chunk in chunks]
            prose, code, ends_open = self._discord_render(text)
            if not ends_open:
                # Discord shows an unclosed block as plain text, so only a reply
                # that closes its blocks has a rendering to keep: every message
                # closes its blocks, and none moves text between prose and code.
                assert not any(part[2] for part in rendered), text
                assert "".join(part[0] for part in rendered) == prose, text
                assert "".join(part[1] for part in rendered) == code, text

    def test_stop_prevents_queued_typing_starter_from_creating_task(self):
        from app.channels.discord import DiscordChannel

        async def go():
            channel = DiscordChannel(MessageBus(), config={})
            channel._running = True
            typing_target = SimpleNamespace(typing=AsyncMock())

            # Queue the starter without yielding to it.  stop() therefore runs
            # first and must form a boundary that the delayed starter cannot
            # cross by installing a fresh infinite typing loop afterwards.
            starter = asyncio.create_task(channel._start_typing(typing_target, "chat-1"))
            await channel.stop()
            await starter

            try:
                assert channel._typing_tasks == {}
            finally:
                leaked_tasks = list(channel._typing_tasks.values())
                for task in leaked_tasks:
                    task.cancel()
                await asyncio.gather(*leaked_tasks, return_exceptions=True)

        _run(go())

    def test_stop_serializes_typing_cleanup_with_discord_loop(self):
        from app.channels.discord import DiscordChannel

        class BlockingTypingTasks(dict):
            def __init__(self, lookup_started: threading.Event, release_lookup: threading.Event):
                super().__init__()
                self._lookup_started = lookup_started
                self._release_lookup = release_lookup
                self.registered_task = None

            def __contains__(self, key):
                self._lookup_started.set()
                if not self._release_lookup.wait(timeout=5):
                    raise TimeoutError("typing-task lookup was not released")
                return super().__contains__(key)

            def __setitem__(self, key, value):
                self.registered_task = value
                super().__setitem__(key, value)

        async def go():
            channel = DiscordChannel(MessageBus(), config={})
            channel._running = True
            typing_target = SimpleNamespace(typing=AsyncMock())

            discord_loop = asyncio.new_event_loop()
            loop_ready = threading.Event()

            def run_discord_loop():
                asyncio.set_event_loop(discord_loop)
                loop_ready.set()
                discord_loop.run_forever()

            discord_thread = threading.Thread(target=run_discord_loop, daemon=True)
            discord_thread.start()
            assert await asyncio.to_thread(loop_ready.wait, 5)

            lookup_started = threading.Event()
            release_lookup = threading.Event()
            stop_started = threading.Event()
            channel._discord_loop = discord_loop
            typing_tasks = BlockingTypingTasks(lookup_started, release_lookup)
            channel._typing_tasks = typing_tasks
            channel.bus.unsubscribe_outbound = MagicMock(side_effect=lambda _callback: stop_started.set())

            starter = asyncio.run_coroutine_threadsafe(channel._start_typing(typing_target, "chat-1"), discord_loop)
            stop_task = None

            try:
                # Pause the Discord loop after _start_typing() has observed
                # _running=True but before it can create and register the task.
                assert await asyncio.to_thread(lookup_started.wait, 5)

                stop_task = asyncio.create_task(channel.stop())
                # unsubscribe_outbound() runs immediately after stop() flips
                # _running to False.  Once this fires, release the Discord
                # loop so any queued cleanup can serialize after registration.
                assert await asyncio.to_thread(stop_started.wait, 5)
                release_lookup.set()

                await asyncio.wait_for(stop_task, timeout=5)
                await asyncio.wait_for(asyncio.wrap_future(starter), timeout=5)

                assert typing_tasks == {}
                assert typing_tasks.registered_task is not None
                assert typing_tasks.registered_task.done()
            finally:
                release_lookup.set()
                if stop_task is not None and not stop_task.done():
                    stop_task.cancel()
                    await asyncio.gather(stop_task, return_exceptions=True)

                if not starter.done():
                    starter.cancel()
                await asyncio.gather(asyncio.wrap_future(starter), return_exceptions=True)

                async def cleanup_typing_tasks():
                    leaked_tasks = list(channel._typing_tasks.values())
                    for task in leaked_tasks:
                        task.cancel()
                    await asyncio.gather(*leaked_tasks, return_exceptions=True)
                    channel._typing_tasks.clear()

                cleanup = asyncio.run_coroutine_threadsafe(cleanup_typing_tasks(), discord_loop)
                await asyncio.wait_for(asyncio.wrap_future(cleanup), timeout=5)
                discord_loop.call_soon_threadsafe(discord_loop.stop)
                await asyncio.to_thread(discord_thread.join, 5)
                assert not discord_thread.is_alive()
                discord_loop.close()

        _run(go())

    def test_stop_does_not_await_typing_tasks_from_stopped_discord_loop(self):
        from app.channels.discord import DiscordChannel

        async def go():
            channel = DiscordChannel(MessageBus(), config={})
            channel._running = True
            typing_target = SimpleNamespace(typing=AsyncMock())

            discord_loop = asyncio.new_event_loop()
            loop_ready = threading.Event()

            def run_discord_loop():
                asyncio.set_event_loop(discord_loop)
                loop_ready.set()
                discord_loop.run_forever()

            discord_thread = threading.Thread(target=run_discord_loop, daemon=True)
            discord_thread.start()
            assert await asyncio.to_thread(loop_ready.wait, 5)

            channel._discord_loop = discord_loop
            channel._thread = discord_thread
            starter = asyncio.run_coroutine_threadsafe(channel._start_typing(typing_target, "chat-1"), discord_loop)
            await asyncio.wait_for(asyncio.wrap_future(starter), timeout=5)
            typing_task = channel._typing_tasks["chat-1"]

            discord_loop.call_soon_threadsafe(discord_loop.stop)
            await asyncio.to_thread(discord_thread.join, 5)
            assert not discord_thread.is_alive()
            assert not discord_loop.is_running()
            assert not typing_task.done()

            try:
                # The task belongs to a loop that has already exited.  stop()
                # must not gather it from the main loop, and must still finish
                # clearing all channel lifecycle state.
                await channel.stop()

                assert channel._typing_tasks == {}
                assert channel._thread is None
                assert channel._discord_loop is None
            finally:

                def drain_stopped_loop():
                    asyncio.set_event_loop(discord_loop)
                    if not typing_task.done():
                        typing_task.cancel()
                    discord_loop.run_until_complete(asyncio.gather(typing_task, return_exceptions=True))
                    discord_loop.close()

                await asyncio.to_thread(drain_stopped_loop)

        _run(go())

    def test_run_client_drains_typing_tasks_before_worker_loop_exits(self):
        from app.channels.discord import DiscordChannel

        channel = DiscordChannel(MessageBus(), config={})
        channel._running = True
        typing_target = SimpleNamespace(typing=AsyncMock())

        class FailingClient:
            def __init__(self):
                self.closed = False
                self.typing_task = None

            async def start(self, _token):
                await channel._start_typing(typing_target, "chat-1")
                self.typing_task = channel._typing_tasks["chat-1"]
                raise RuntimeError("simulated disconnect")

            def is_closed(self):
                return self.closed

            async def close(self):
                self.closed = True

        client = FailingClient()
        channel._client = client
        channel._bot_token = "token"

        try:
            with patch("app.channels.discord.logger.exception"):
                channel._run_client()

            assert channel._typing_tasks == {}
            assert client.typing_task is not None
            assert client.typing_task.done()
            assert client.closed
        finally:
            discord_loop = channel._discord_loop
            if discord_loop is not None and not discord_loop.is_closed():
                discord_loop.close()


class TestFeishuChannel:
    @pytest.mark.parametrize(
        ("coordination_enabled", "text", "chat_type", "reply"),
        [
            pytest.param(False, "/task Summarize the meeting notes", "p2p", None, id="disabled-skill"),
            pytest.param(False, "/task start the migration", "p2p", None, id="disabled-start"),
            pytest.param(True, "/task Summarize the meeting notes", "p2p", None, id="enabled-skill"),
            pytest.param(True, "/task", "p2p", None, id="enabled-bare-task"),
            pytest.param(True, "/task start", "p2p", "Usage: /task start <objective> (up to 16,384 characters)", id="missing-objective"),
            pytest.param(True, "/task start " + "x" * 16385, "p2p", "Usage: /task start <objective> (up to 16,384 characters)", id="oversized-objective"),
            pytest.param(True, "/task START Write a report", "p2p", "Task ID: task-1\nStatus: queued", id="start-task"),
            pytest.param(True, "@_user_1 /task start Write a report", "group", "Tasks are available in bound Feishu private chats.", id="group-start"),
        ],
    )
    def test_feishu_task_command_routes_to_chat_or_coordination(self, tmp_path, coordination_enabled, text, chat_type, reply):
        from app.channels.feishu import FeishuChannel
        from app.channels.manager import ChannelManager

        async def go():
            bus = MessageBus()
            dispatch = AsyncMock(return_value={"task": {"id": "task-1", "status": "queued"}, "authorization_required": False}) if coordination_enabled else None
            manager = ChannelManager(bus=bus, store=JsonChannelStore(tmp_path / "store.json"), dispatch_coordination_task=dispatch)
            manager._skill_storage = _make_channel_skill_storage([_make_channel_skill(tmp_path, "task")])
            manager._handle_message = AsyncMock(wraps=manager._handle_message)
            client = _make_mock_langgraph_client()
            client.runs.stream.return_value = _make_async_iterator([_make_stream_part("values", {"messages": [{"type": "ai", "content": "Hello from agent!"}]})])
            manager._client = client
            channel = FeishuChannel(bus, {})
            channel._main_loop = asyncio.get_running_loop()
            channel._open_threadsafe_future_intake()
            event = MagicMock()
            event.event.message.chat_id = "oc_chat"
            event.event.message.chat_type = chat_type
            event.event.message.message_id = "om_message"
            event.event.message.root_id = event.event.message.parent_id = event.event.message.thread_id = None
            event.event.message.content = json.dumps({"text": text})
            event.event.sender.sender_id.open_id = "ou_user"
            replies = asyncio.Queue()

            async def capture_final(msg):
                if msg.is_final:
                    replies.put_nowait(msg.text)

            bus.subscribe_outbound(capture_final)
            await manager.start()
            try:
                await asyncio.to_thread(channel._on_message, event)
                actual_reply = await asyncio.wait_for(replies.get(), timeout=5)
            finally:
                await channel.stop()
                await manager.stop()

            manager._handle_message.assert_awaited_once()
            (inbound,) = manager._handle_message.await_args.args
            if reply is None:
                assert inbound.msg_type == InboundMessageType.CHAT
                client.runs.stream.assert_called_once()
                assert client.runs.stream.call_args.kwargs["input"]["messages"][0]["content"] == text
                assert actual_reply == "Hello from agent!"
            else:
                assert inbound.msg_type == InboundMessageType.COMMAND
                client.runs.stream.assert_not_called()
                assert actual_reply == reply

            if dispatch is not None:
                if text == "/task START Write a report":
                    dispatch.assert_awaited_once_with(inbound, request_id=manager._run_idempotency_key(inbound), objective="Write a report", notify_completion=True)
                else:
                    dispatch.assert_not_awaited()

        _run(go())

    def test_prepare_inbound_publishes_without_waiting_for_running_card(self):
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            bus.publish_inbound = AsyncMock()
            channel = FeishuChannel(bus, config={})

            reply_started = asyncio.Event()
            release_reply = asyncio.Event()

            async def slow_reply(message_id: str, text: str) -> str:
                reply_started.set()
                await release_reply.wait()
                return "om-running-card"

            channel._add_reaction = AsyncMock()
            channel._reply_card = AsyncMock(side_effect=slow_reply)

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                user_id="user-1",
                text="hello",
                thread_ts="om-source-msg",
            )

            prepare_task = asyncio.create_task(channel._prepare_inbound("om-source-msg", inbound))

            await _wait_for(lambda: bus.publish_inbound.await_count == 1)
            await prepare_task

            assert reply_started.is_set()
            assert "om-source-msg" in channel._running_card_tasks
            assert channel._reply_card.await_count == 1

            release_reply.set()
            await _wait_for(lambda: channel._running_card_ids.get("om-source-msg") == "om-running-card")
            await _wait_for(lambda: "om-source-msg" not in channel._running_card_tasks)

        _run(go())

    def test_prepare_inbound_topic_reply_includes_source_preview(self):
        from app.channels.feishu import SOURCE_PREVIEW_METADATA_KEY, FeishuChannel

        async def go():
            bus = MessageBus()
            bus.publish_inbound = AsyncMock()
            channel = FeishuChannel(bus, config={})

            reply_started = asyncio.Event()
            release_reply = asyncio.Event()

            async def slow_reply(message_id: str, text: str) -> str:
                reply_started.set()
                await release_reply.wait()
                return "om-running-card"

            channel._add_reaction = AsyncMock()
            channel._reply_card = AsyncMock(side_effect=slow_reply)

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                user_id="user-1",
                text="follow-up question",
                thread_ts="om-source-msg",
                metadata={SOURCE_PREVIEW_METADATA_KEY: "follow-up question"},
            )

            prepare_task = asyncio.create_task(channel._prepare_inbound("om-source-msg", inbound))

            await _wait_for(lambda: bus.publish_inbound.await_count == 1)
            await _wait_for(reply_started.is_set)

            preview_text = channel._reply_card.await_args.args[1]
            assert preview_text == "> follow-up question\n\nthinking..."

            await prepare_task
            release_reply.set()
            await _wait_for(lambda: channel._running_card_ids.get("om-source-msg") == "om-running-card")

        _run(go())

    def test_prepare_inbound_and_send_share_running_card_task(self):
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            bus.publish_inbound = AsyncMock()
            store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
            channel = FeishuChannel(bus, config={"channel_store": store})
            channel._api_client = MagicMock()

            reply_started = asyncio.Event()
            release_reply = asyncio.Event()

            async def slow_reply(message_id: str, text: str) -> str:
                reply_started.set()
                await release_reply.wait()
                return "om-running-card"

            channel._add_reaction = AsyncMock()
            channel._reply_card = AsyncMock(side_effect=slow_reply)
            channel._update_card = AsyncMock()

            inbound = InboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                user_id="user-1",
                text="hello",
                thread_ts="om-source-msg",
            )

            prepare_task = asyncio.create_task(channel._prepare_inbound("om-source-msg", inbound))
            await _wait_for(lambda: bus.publish_inbound.await_count == 1)
            await _wait_for(reply_started.is_set)

            send_task = asyncio.create_task(
                channel.send(
                    OutboundMessage(
                        channel_name="feishu",
                        chat_id="chat-1",
                        thread_id="thread-1",
                        text="Hello",
                        is_final=False,
                        thread_ts="om-source-msg",
                        metadata={
                            "user_id": "user-1",
                            "root_id": "om-root-msg",
                            "topic_id": "om-root-msg",
                        },
                    )
                )
            )

            await asyncio.sleep(0)
            assert channel._reply_card.await_count == 1

            release_reply.set()
            await prepare_task
            await send_task

            assert channel._reply_card.await_count == 1
            channel._update_card.assert_awaited_once_with("om-running-card", "Hello")
            assert "om-source-msg" not in channel._running_card_tasks
            assert await store.get_thread_id("feishu", "chat-1", topic_id="om-source-msg") == "thread-1"
            assert await store.get_thread_id("feishu", "chat-1", topic_id="om-running-card") == "thread-1"
            assert await store.get_thread_id("feishu", "chat-1", topic_id="om-root-msg") == "thread-1"

        _run(go())

    def test_streaming_reuses_single_running_card(self):
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
            PatchMessageRequest,
            PatchMessageRequestBody,
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})

            channel._api_client = MagicMock()
            channel._ReplyMessageRequest = ReplyMessageRequest
            channel._ReplyMessageRequestBody = ReplyMessageRequestBody
            channel._PatchMessageRequest = PatchMessageRequest
            channel._PatchMessageRequestBody = PatchMessageRequestBody
            channel._CreateMessageReactionRequest = CreateMessageReactionRequest
            channel._CreateMessageReactionRequestBody = CreateMessageReactionRequestBody
            channel._Emoji = Emoji

            reply_response = MagicMock()
            reply_response.data.message_id = "om-running-card"
            channel._api_client.im.v1.message.reply = MagicMock(return_value=reply_response)
            channel._api_client.im.v1.message.patch = MagicMock()
            channel._api_client.im.v1.message_reaction.create = MagicMock()

            await channel._send_running_reply("om-source-msg")

            await channel.send(
                OutboundMessage(
                    channel_name="feishu",
                    chat_id="chat-1",
                    thread_id="thread-1",
                    text="Hello",
                    is_final=False,
                    thread_ts="om-source-msg",
                )
            )
            await channel.send(
                OutboundMessage(
                    channel_name="feishu",
                    chat_id="chat-1",
                    thread_id="thread-1",
                    text="Hello world",
                    is_final=True,
                    thread_ts="om-source-msg",
                )
            )

            assert channel._api_client.im.v1.message.reply.call_count == 1
            assert channel._api_client.im.v1.message.patch.call_count == 2
            assert channel._api_client.im.v1.message_reaction.create.call_count == 1
            assert "om-source-msg" not in channel._running_card_ids
            assert "om-source-msg" not in channel._running_card_tasks

            first_patch_request = channel._api_client.im.v1.message.patch.call_args_list[0].args[0]
            final_patch_request = channel._api_client.im.v1.message.patch.call_args_list[1].args[0]
            assert first_patch_request.message_id == "om-running-card"
            assert final_patch_request.message_id == "om-running-card"
            assert json.loads(first_patch_request.body.content)["elements"][0]["content"] == "Hello"
            assert json.loads(final_patch_request.body.content)["elements"][0]["content"] == "Hello world"
            assert json.loads(final_patch_request.body.content)["config"]["update_multi"] is True

        _run(go())

    def test_streaming_updates_preserve_source_preview(self):
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
            PatchMessageRequest,
            PatchMessageRequestBody,
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        from app.channels.feishu import SOURCE_PREVIEW_METADATA_KEY, FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})

            channel._api_client = MagicMock()
            channel._ReplyMessageRequest = ReplyMessageRequest
            channel._ReplyMessageRequestBody = ReplyMessageRequestBody
            channel._PatchMessageRequest = PatchMessageRequest
            channel._PatchMessageRequestBody = PatchMessageRequestBody
            channel._CreateMessageReactionRequest = CreateMessageReactionRequest
            channel._CreateMessageReactionRequestBody = CreateMessageReactionRequestBody
            channel._Emoji = Emoji

            reply_response = MagicMock()
            reply_response.data.message_id = "om-running-card"
            channel._api_client.im.v1.message.reply = MagicMock(return_value=reply_response)
            channel._api_client.im.v1.message.patch = MagicMock()
            channel._api_client.im.v1.message_reaction.create = MagicMock()

            metadata = {SOURCE_PREVIEW_METADATA_KEY: "What changed in the last run?"}

            await channel._send_running_reply("om-source-msg", metadata=metadata)
            await channel.send(
                OutboundMessage(
                    channel_name="feishu",
                    chat_id="chat-1",
                    thread_id="thread-1",
                    text="Queued behind another request",
                    is_final=False,
                    thread_ts="om-source-msg",
                    metadata=metadata,
                )
            )
            await channel.send(
                OutboundMessage(
                    channel_name="feishu",
                    chat_id="chat-1",
                    thread_id="thread-1",
                    text="Answer ready",
                    is_final=True,
                    thread_ts="om-source-msg",
                    metadata=metadata,
                )
            )

            reply_request = channel._api_client.im.v1.message.reply.call_args.args[0]
            first_patch_request = channel._api_client.im.v1.message.patch.call_args_list[0].args[0]
            final_patch_request = channel._api_client.im.v1.message.patch.call_args_list[1].args[0]

            assert json.loads(reply_request.body.content)["elements"][0]["content"] == "> What changed in the last run?\n\nthinking..."
            assert json.loads(first_patch_request.body.content)["elements"][0]["content"] == "> What changed in the last run?\n\nQueued behind another request"
            assert json.loads(final_patch_request.body.content)["elements"][0]["content"] == "> What changed in the last run?\n\nAnswer ready"

        _run(go())

    @staticmethod
    def _streaming_alias_channel(tmp_path, *, fail_once: str | None = None):
        """A Feishu channel with a running card and a store that records every alias write."""
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
            PatchMessageRequest,
            PatchMessageRequestBody,
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        from app.channels.feishu import FeishuChannel

        class RecordingStore(JsonChannelStore):
            def __init__(self, path):
                super().__init__(path)
                self.writes: list[str] = []
                self.fail_once = fail_once

            async def set_thread_id(self, channel_name, chat_id, thread_id, *, topic_id=None, user_id=""):
                self.writes.append(topic_id)
                if topic_id == self.fail_once:
                    self.fail_once = None
                    raise RuntimeError("offline store failure")
                await super().set_thread_id(channel_name, chat_id, thread_id, topic_id=topic_id, user_id=user_id)

        store = RecordingStore(tmp_path / "store.json")
        channel = FeishuChannel(MessageBus(), config={"channel_store": store})
        channel._api_client = MagicMock()
        channel._ReplyMessageRequest = ReplyMessageRequest
        channel._ReplyMessageRequestBody = ReplyMessageRequestBody
        channel._PatchMessageRequest = PatchMessageRequest
        channel._PatchMessageRequestBody = PatchMessageRequestBody
        channel._CreateMessageReactionRequest = CreateMessageReactionRequest
        channel._CreateMessageReactionRequestBody = CreateMessageReactionRequestBody
        channel._Emoji = Emoji
        reply_response = MagicMock()
        reply_response.data.message_id = "om-running-card"
        channel._api_client.im.v1.message.reply = MagicMock(return_value=reply_response)
        channel._api_client.im.v1.message.patch = MagicMock()
        channel._api_client.im.v1.message_reaction.create = MagicMock()
        return channel, store

    @staticmethod
    def _streamed_chunk(text: str, *, is_final: bool) -> OutboundMessage:
        return OutboundMessage(
            channel_name="feishu",
            chat_id="chat-1",
            thread_id="thread-1",
            text=text,
            is_final=is_final,
            thread_ts="om-source-msg",
            metadata={"user_id": "ou-user", "message_id": "om-source-msg", "topic_id": "om-root", "root_id": "om-root", "parent_id": "om-parent", "thread_id": "omt-thread"},
        )

    def test_streaming_writes_each_thread_alias_once_per_reply(self, tmp_path):
        aliases = ["om-source-msg", "om-running-card", "om-root", "om-parent", "omt-thread"]

        async def go():
            channel, store = self._streaming_alias_channel(tmp_path)
            await channel._send_running_reply("om-source-msg")

            await channel.send(self._streamed_chunk("He", is_final=False))
            assert store.writes == aliases

            for text in ("Hell", "Hello", "Hello wo"):
                await channel.send(self._streamed_chunk(text, is_final=False))
            assert store.writes == aliases
            assert channel._api_client.im.v1.message.patch.call_count == 4

            # An alias dropped mid-stream is restored: the final outbound writes
            # every alias again, as each chunk used to.
            await store.remove("feishu", "chat-1", topic_id="om-parent")
            await channel.send(self._streamed_chunk("Hello world", is_final=True))
            assert store.writes == aliases * 2
            for topic_id in aliases:
                assert await store.get_thread_id("feishu", "chat-1", topic_id=topic_id) == "thread-1"
            assert "om-source-msg" not in channel._remembered_thread_aliases

        _run(go())

    def test_streaming_retries_a_failed_thread_alias_on_the_next_chunk(self, tmp_path):
        async def go():
            channel, store = self._streaming_alias_channel(tmp_path, fail_once="om-root")
            await channel._send_running_reply("om-source-msg")

            await channel.send(self._streamed_chunk("He", is_final=False))
            assert await store.get_thread_id("feishu", "chat-1", topic_id="om-root") is None

            store.writes.clear()
            await channel.send(self._streamed_chunk("Hello", is_final=False))
            assert store.writes == ["om-root"]
            assert await store.get_thread_id("feishu", "chat-1", topic_id="om-root") == "thread-1"

        _run(go())


class TestFeishuSendFileSuccessChecks:
    """``send_file`` uploads via ``_upload_image``/``_upload_file`` (which already
    raise on a ``response.success() is False`` business failure), then sends the
    resulting file/image message with a raw ``message.reply``/``message.create``
    call whose response was never checked. lark-oapi signals that same kind of
    business-level failure (invalid receiver, permission error, etc.) by
    returning ``success()=False`` without raising, so a failed file/image send
    logged "file sent" and returned ``True`` exactly like a real success.
    """

    def test_send_file_returns_false_on_reply_business_failure(self, tmp_path):
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._ReplyMessageRequest = ReplyMessageRequest
            channel._ReplyMessageRequestBody = ReplyMessageRequestBody
            channel._upload_image = AsyncMock(return_value="img-key-1")

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "param invalid"
            failure_response.get_log_id.return_value = "log-send-file-1"
            channel._api_client.im.v1.message.reply = MagicMock(return_value=failure_response)

            path = tmp_path / "image.png"
            path.write_bytes(b"png")
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/image.png",
                actual_path=path,
                filename="image.png",
                mime_type="image/png",
                size=path.stat().st_size,
                is_image=True,
            )
            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="",
                is_final=True,
                thread_ts="om-source-msg",
            )

            result = await channel.send_file(msg, attachment)

            assert result is False

        _run(go())

    def test_send_file_returns_false_on_create_business_failure(self, tmp_path):
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._CreateMessageRequest = CreateMessageRequest
            channel._CreateMessageRequestBody = CreateMessageRequestBody
            channel._upload_file = AsyncMock(return_value="file-key-1")

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "param invalid"
            failure_response.get_log_id.return_value = "log-send-file-2"
            channel._api_client.im.v1.message.create = MagicMock(return_value=failure_response)

            path = tmp_path / "report.pdf"
            path.write_bytes(b"pdf")
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/report.pdf",
                actual_path=path,
                filename="report.pdf",
                mime_type="application/pdf",
                size=path.stat().st_size,
                is_image=False,
            )
            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="",
                is_final=True,
                thread_ts=None,
            )

            result = await channel.send_file(msg, attachment)

            assert result is False

        _run(go())

    def test_send_file_returns_true_on_reply_business_success(self, tmp_path):
        """Control case: a genuinely successful response still returns True."""
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._ReplyMessageRequest = ReplyMessageRequest
            channel._ReplyMessageRequestBody = ReplyMessageRequestBody
            channel._upload_image = AsyncMock(return_value="img-key-1")

            success_response = MagicMock()
            success_response.success.return_value = True
            channel._api_client.im.v1.message.reply = MagicMock(return_value=success_response)

            path = tmp_path / "image.png"
            path.write_bytes(b"png")
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/image.png",
                actual_path=path,
                filename="image.png",
                mime_type="image/png",
                size=path.stat().st_size,
                is_image=True,
            )
            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="",
                is_final=True,
                thread_ts="om-source-msg",
            )

            result = await channel.send_file(msg, attachment)

            assert result is True

        _run(go())


class TestFeishuCardSuccessChecks:
    """Regression coverage: ``lark-oapi`` signals a *business-level* failure
    (expired/invalid card, permission error, etc.) by returning a response
    whose ``response.success()`` is ``False`` -- the SDK call itself does not
    raise. This file's own ``_upload_image``/``_upload_file``/
    ``_receive_single_file`` already guard against this by checking
    ``response.success()``; ``_reply_card``/``_create_card``/``_update_card``/
    ``_add_reaction`` did not, so a failed card send/update looked identical
    to a successful one to every caller.
    """

    def test_reply_card_raises_on_business_failure_response(self):
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._ReplyMessageRequest = ReplyMessageRequest
            channel._ReplyMessageRequestBody = ReplyMessageRequestBody

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "param invalid"
            failure_response.get_log_id.return_value = "log-reply-1"
            channel._api_client.im.v1.message.reply = MagicMock(return_value=failure_response)

            with pytest.raises(RuntimeError, match="99991400") as exc_info:
                await channel._reply_card("om-source-msg", "hello")
            assert "log-reply-1" in str(exc_info.value)

        _run(go())

    def test_create_card_raises_on_business_failure_response(self):
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._CreateMessageRequest = CreateMessageRequest
            channel._CreateMessageRequestBody = CreateMessageRequestBody

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "param invalid"
            failure_response.get_log_id.return_value = "log-create-1"
            channel._api_client.im.v1.message.create = MagicMock(return_value=failure_response)

            with pytest.raises(RuntimeError, match="99991400") as exc_info:
                await channel._create_card("chat-1", "hello")
            assert "log-create-1" in str(exc_info.value)

        _run(go())

    def test_update_card_raises_on_business_failure_response(self):
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._PatchMessageRequest = PatchMessageRequest
            channel._PatchMessageRequestBody = PatchMessageRequestBody

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "card has expired"
            failure_response.get_log_id.return_value = "log-update-1"
            channel._api_client.im.v1.message.patch = MagicMock(return_value=failure_response)

            with pytest.raises(RuntimeError, match="99991400") as exc_info:
                await channel._update_card("om-running-card", "hello")
            assert "log-update-1" in str(exc_info.value)

        _run(go())

    def test_add_reaction_logs_warning_on_business_failure_without_raising(self, caplog):
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
        )

        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            channel._CreateMessageReactionRequest = CreateMessageReactionRequest
            channel._CreateMessageReactionRequestBody = CreateMessageReactionRequestBody
            channel._Emoji = Emoji

            failure_response = MagicMock()
            failure_response.success.return_value = False
            failure_response.code = 99991400
            failure_response.msg = "reaction not allowed"
            failure_response.get_log_id.return_value = "log-1"
            channel._api_client.im.v1.message_reaction.create = MagicMock(return_value=failure_response)

            with caplog.at_level(logging.WARNING):
                await channel._add_reaction("om-source-msg", "OK")

            assert "99991400" in caplog.text

        _run(go())

    def test_final_streaming_update_falls_back_to_new_card_when_update_card_fails(self):
        """``_send_card_message``'s ``try/except`` around ``_update_card``
        already falls back to a brand-new card reply for a final message --
        but that fallback could never fire while ``_update_card`` swallowed
        business failures silently. Now that ``_update_card`` raises, the
        fallback is reachable."""
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()

            channel._running_card_ids["om-source-msg"] = "om-running-card"
            channel._update_card = AsyncMock(side_effect=RuntimeError("Feishu card update failed: code=99991400, msg=card expired"))
            channel._reply_card = AsyncMock(return_value="om-fallback-card")
            channel._add_reaction = AsyncMock()

            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="final answer",
                is_final=True,
                thread_ts="om-source-msg",
            )

            await channel._send_card_message(msg)

            channel._update_card.assert_awaited_once_with("om-running-card", "final answer")
            channel._reply_card.assert_awaited_once_with("om-source-msg", "final answer")
            assert "om-source-msg" not in channel._running_card_ids

        _run(go())

    def test_non_final_streaming_update_failure_propagates_instead_of_silently_succeeding(self):
        """A non-final ``_update_card`` failure must propagate out of
        ``_send_card_message`` so ``send()``'s ``_send_with_retry`` sees it --
        previously it never would, since ``_update_card`` had no way to raise
        on a business-level failure."""
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()

            channel._running_card_ids["om-source-msg"] = "om-running-card"
            channel._update_card = AsyncMock(side_effect=RuntimeError("Feishu card update failed: code=99991400, msg=card expired"))
            channel._reply_card = AsyncMock()

            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="partial answer",
                is_final=False,
                thread_ts="om-source-msg",
            )

            with pytest.raises(RuntimeError, match="99991400"):
                await channel._send_card_message(msg)

            channel._reply_card.assert_not_awaited()
            assert channel._running_card_ids["om-source-msg"] == "om-running-card"

        _run(go())

    def test_send_retries_after_update_card_business_failure_then_succeeds(self, monkeypatch):
        """End-to-end through ``send()``: a non-final ``_update_card``
        business failure must now engage ``_send_with_retry`` instead of the
        caller believing the streaming update was delivered."""
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            sleep = AsyncMock()
            monkeypatch.setattr("app.channels.base.asyncio.sleep", sleep)

            channel._running_card_ids["om-source-msg"] = "om-running-card"
            channel._update_card = AsyncMock(
                side_effect=[
                    RuntimeError("Feishu card update failed: code=99991400, msg=card expired"),
                    None,
                ]
            )

            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="partial answer",
                is_final=False,
                thread_ts="om-source-msg",
            )

            await channel.send(msg, _max_retries=2)

            assert channel._update_card.await_count == 2
            sleep.assert_awaited_once_with(1)

        _run(go())

    def test_send_retries_after_create_card_business_failure_then_succeeds(self, monkeypatch):
        """End-to-end through ``send()`` for the no-``thread_ts`` path: a
        business failure from ``_create_card`` (unwrapped at the tail of
        ``_send_card_message``) must also engage ``_send_with_retry``,
        mirroring ``test_send_retries_after_update_card_business_failure_then_succeeds``
        for the ``_update_card`` path above."""
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            channel = FeishuChannel(bus, config={})
            channel._api_client = MagicMock()
            sleep = AsyncMock()
            monkeypatch.setattr("app.channels.base.asyncio.sleep", sleep)

            channel._create_card = AsyncMock(
                side_effect=[
                    RuntimeError("Feishu card creation failed: code=99991400, msg=param invalid, log_id=log-1"),
                    None,
                ]
            )

            msg = OutboundMessage(
                channel_name="feishu",
                chat_id="chat-1",
                thread_id="thread-1",
                text="new card message",
                is_final=True,
                thread_ts=None,
            )

            await channel.send(msg, _max_retries=2)

            assert channel._create_card.await_count == 2
            sleep.assert_awaited_once_with(1)

        _run(go())


class _ControlledWeComManager:
    def __init__(self, shutdown_started: asyncio.Event, release_shutdown: asyncio.Event, shutdown_finished: asyncio.Event) -> None:
        self._ws = object()
        self._is_manual_close = False
        self.shutdown_started = shutdown_started
        self.release_shutdown = release_shutdown
        self.shutdown_finished = shutdown_finished
        self.shutdown_tasks: list[asyncio.Task] = []
        self.heartbeat_stopped = False
        self.pending_messages_cleared = False

    def _stop_heartbeat(self) -> None:
        self.heartbeat_stopped = True

    def _clear_pending_messages(self, _reason: str) -> None:
        self.pending_messages_cleared = True

    def disconnect(self) -> None:
        self._is_manual_close = True
        self._stop_heartbeat()
        self._clear_pending_messages("Connection manually closed")
        if self._ws:
            asyncio.ensure_future(self._async_disconnect())

    async def _async_disconnect(self) -> None:
        shutdown_task = asyncio.current_task()
        assert shutdown_task is not None
        self.shutdown_tasks.append(shutdown_task)
        self.shutdown_started.set()
        try:
            await self.release_shutdown.wait()
        finally:
            self._ws = None
            self.shutdown_finished.set()


class _ControlledWeComClient:
    def __init__(self, manager: _ControlledWeComManager) -> None:
        self._ws_manager = manager
        self._started = False
        self.connect_started = asyncio.Event()

    def on(self, *_args) -> None:
        pass

    async def connect(self):
        self._started = True
        self.connect_started.set()
        return self

    def disconnect(self) -> None:
        if not self._started:
            return
        self._started = False
        self._ws_manager.disconnect()


async def _wait_for_next_event_loop_turn() -> None:
    checkpoint = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
    await checkpoint


class TestWeComChannel:
    def test_stop_waits_for_connection_task_cancellation(self):
        from app.channels.wecom import WeComChannel

        async def go():
            channel = WeComChannel(MessageBus(), config={})
            connection_started = asyncio.Event()
            cancellation_finished = asyncio.Event()

            async def connect():
                connection_started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancellation_finished.set()

            connection_task = asyncio.create_task(connect())
            channel._running = True
            channel._ws_client = SimpleNamespace(disconnect=MagicMock())
            channel._ws_task = connection_task
            await connection_started.wait()

            try:
                await channel.stop()

                assert connection_task.done()
                assert cancellation_finished.is_set()
                assert channel._ws_task is None
            finally:
                if not connection_task.done():
                    connection_task.cancel()
                await asyncio.gather(connection_task, return_exceptions=True)

        _run(go())

    def test_stop_waits_for_sdk_shutdown_after_connect_returns(self):
        from app.channels.wecom import WeComChannel

        async def go():
            shutdown_started = asyncio.Event()
            release_shutdown = asyncio.Event()
            shutdown_finished = asyncio.Event()
            manager = _ControlledWeComManager(shutdown_started, release_shutdown, shutdown_finished)
            client = _ControlledWeComClient(manager)
            channel = WeComChannel(MessageBus(), config={})
            connect_task = asyncio.create_task(client.connect())
            await connect_task
            channel._running = True
            channel._ws_client = client
            channel._ws_task = connect_task

            stop_task = asyncio.create_task(channel.stop())
            await shutdown_started.wait()
            await _wait_for_next_event_loop_turn()

            try:
                assert not stop_task.done()
            finally:
                release_shutdown.set()
                await asyncio.gather(stop_task, *manager.shutdown_tasks, return_exceptions=True)

            assert shutdown_finished.is_set()
            assert len(manager.shutdown_tasks) == 1
            assert manager.heartbeat_stopped
            assert manager.pending_messages_cleared
            assert not client._started
            assert channel._ws_client is None
            assert channel._ws_task is None
            assert channel._ws_shutdown_task is None

        _run(go())

    def test_stop_uses_sync_disconnect_fallback_without_sdk_async_helpers(self):
        """A client that exposes neither ``_ws_manager`` (and therefore no
        ``_async_disconnect`` / ``_stop_heartbeat`` / ``_clear_pending_messages``)
        nor an awaitable ``disconnect()`` takes the compatibility fallback:
        ``disconnect()`` is invoked once and ``stop()`` still clears its
        lifecycle references."""
        from app.channels.wecom import WeComChannel

        async def go():
            channel = WeComChannel(MessageBus(), config={})
            disconnect_called = asyncio.Event()
            ws_task = asyncio.create_task(asyncio.sleep(0))
            await ws_task

            class LegacySyncSDKClient:
                def disconnect(self) -> None:
                    disconnect_called.set()

            client = LegacySyncSDKClient()
            channel._running = True
            channel._ws_client = client
            channel._ws_task = ws_task

            await channel.stop()

            assert disconnect_called.is_set()
            assert channel._ws_client is None
            assert channel._ws_task is None
            assert channel._ws_shutdown_task is None

        _run(go())

    def test_stop_awaits_awaitable_disconnect_fallback(self):
        """A client whose ``disconnect()`` returns an awaitable (but has no
        ``_ws_manager``) takes the fallback path and ``stop()`` waits for that
        awaitable to finish before clearing its lifecycle references."""
        from app.channels.wecom import WeComChannel

        async def go():
            channel = WeComChannel(MessageBus(), config={})
            disconnect_called = asyncio.Event()
            disconnect_finished = asyncio.Event()
            ws_task = asyncio.create_task(asyncio.sleep(0))
            await ws_task

            class AwaitableSDKClient:
                async def disconnect(self):
                    disconnect_called.set()
                    await asyncio.sleep(0)
                    disconnect_finished.set()

            client = AwaitableSDKClient()
            channel._running = True
            channel._ws_client = client
            channel._ws_task = ws_task

            await channel.stop()

            assert disconnect_called.is_set()
            assert disconnect_finished.is_set()
            assert channel._ws_client is None
            assert channel._ws_task is None
            assert channel._ws_shutdown_task is None

        _run(go())

    def test_concurrent_start_waits_for_stop_before_installing_new_client(self, monkeypatch):
        from app.channels.wecom import WeComChannel

        async def go():
            old_cancellation_started = asyncio.Event()
            release_old_cancellation = asyncio.Event()
            start_attempted = asyncio.Event()
            new_client = MagicMock()
            new_client.connect_started = asyncio.Event()

            async def connect_new_client():
                new_client.connect_started.set()
                return new_client

            new_client.connect = connect_new_client
            monkeypatch.setitem(
                __import__("sys").modules,
                "aibot",
                SimpleNamespace(
                    WSClient=lambda _options: new_client,
                    WSClientOptions=lambda **kwargs: SimpleNamespace(**kwargs),
                ),
            )

            async def connect_old_client():
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    old_cancellation_started.set()
                    await release_old_cancellation.wait()
                    raise

            old_task = asyncio.create_task(connect_old_client())
            channel = WeComChannel(MessageBus(), config={"bot_id": "bot", "bot_secret": "secret"})
            channel._running = True
            channel._ws_client = SimpleNamespace(disconnect=MagicMock())
            channel._ws_task = old_task

            stop_task = asyncio.create_task(channel.stop())
            await old_cancellation_started.wait()

            async def start_concurrently():
                start_attempted.set()
                await channel.start()

            start_task = asyncio.create_task(start_concurrently())
            await start_attempted.wait()
            release_old_cancellation.set()
            await asyncio.gather(stop_task, start_task)
            await new_client.connect_started.wait()

            assert channel._running
            assert channel._ws_client is new_client
            assert channel._ws_task is not None
            assert channel._ws_task.done()

        _run(go())

    def test_cancelled_stop_finishes_sdk_shutdown_and_clears_state(self):
        from app.channels.wecom import WeComChannel

        async def go():
            shutdown_started = asyncio.Event()
            release_shutdown = asyncio.Event()
            shutdown_finished = asyncio.Event()
            manager = _ControlledWeComManager(shutdown_started, release_shutdown, shutdown_finished)
            client = _ControlledWeComClient(manager)
            channel = WeComChannel(MessageBus(), config={})
            connect_task = asyncio.create_task(client.connect())
            await connect_task
            channel._running = True
            channel._ws_client = client
            channel._ws_task = connect_task
            channel._ws_frames["message-1"] = {"body": {}}
            channel._ws_stream_ids["message-1"] = "stream-1"

            stop_task = asyncio.create_task(channel.stop())
            await shutdown_started.wait()
            await _wait_for_next_event_loop_turn()
            stop_task.cancel()
            await _wait_for_next_event_loop_turn()

            assert not stop_task.done()
            assert not shutdown_finished.is_set()

            release_shutdown.set()

            try:
                with pytest.raises(asyncio.CancelledError):
                    await stop_task
            finally:
                release_shutdown.set()
                await asyncio.gather(*manager.shutdown_tasks, return_exceptions=True)

            assert shutdown_finished.is_set()
            assert channel._ws_client is None
            assert channel._ws_task is None
            assert channel._ws_shutdown_task is None
            assert channel._ws_frames == {}
            assert channel._ws_stream_ids == {}

        _run(go())

    def test_publish_ws_inbound_starts_stream_and_publishes_message(self, monkeypatch):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={})
            channel._ws_client = SimpleNamespace(reply_stream=AsyncMock())

            monkeypatch.setitem(
                __import__("sys").modules,
                "aibot",
                SimpleNamespace(generate_req_id=lambda prefix: "stream-1"),
            )

            frame = {
                "body": {
                    "msgid": "msg-1",
                    "from": {"userid": "user-1"},
                    "aibotid": "bot-1",
                    "chattype": "single",
                }
            }
            files = [{"type": "image", "url": "https://example.com/image.png"}]

            await channel._publish_ws_inbound(frame, "hello", files=files)

            channel._ws_client.reply_stream.assert_awaited_once_with(frame, "stream-1", "Working on it...", False)
            inbound = await bus.get_inbound()
            bus.inbound_task_done()
            assert inbound.channel_name == "wecom"
            assert inbound.chat_id == "user-1"
            assert inbound.user_id == "user-1"
            assert inbound.text == "hello"
            assert inbound.thread_ts == "msg-1"
            assert inbound.topic_id == "user-1"
            assert inbound.files == files
            assert inbound.metadata == {"aibotid": "bot-1", "chattype": "single", "message_id": "msg-1"}
            assert channel._ws_frames["msg-1"] is frame
            assert channel._ws_stream_ids["msg-1"] == "stream-1"

        _run(go())

    def test_publish_ws_inbound_uses_configured_working_message(self, monkeypatch):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={"working_message": "Please wait..."})
            channel._ws_client = SimpleNamespace(reply_stream=AsyncMock())
            channel._working_message = "Please wait..."

            monkeypatch.setitem(
                __import__("sys").modules,
                "aibot",
                SimpleNamespace(generate_req_id=lambda prefix: "stream-1"),
            )

            frame = {
                "body": {
                    "msgid": "msg-1",
                    "from": {"userid": "user-1"},
                }
            }

            await channel._publish_ws_inbound(frame, "hello")

            channel._ws_client.reply_stream.assert_awaited_once_with(frame, "stream-1", "Please wait...", False)

        _run(go())

    def test_publish_ws_inbound_treats_slash_prefixed_paths_as_chat(self, monkeypatch):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={})
            channel._ws_client = SimpleNamespace(reply_stream=AsyncMock())

            monkeypatch.setitem(
                __import__("sys").modules,
                "aibot",
                SimpleNamespace(generate_req_id=lambda prefix: "stream-1"),
            )

            frame = {
                "body": {
                    "msgid": "msg-1",
                    "from": {"userid": "user-1"},
                }
            }

            await channel._publish_ws_inbound(frame, "/mnt/user-data/uploads/report.pdf")

            inbound = await bus.get_inbound()
            bus.inbound_task_done()
            assert inbound.text == "/mnt/user-data/uploads/report.pdf"
            assert inbound.msg_type == InboundMessageType.CHAT

        _run(go())

    def test_on_outbound_sends_attachment_before_clearing_context(self, tmp_path):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={})

            frame = {"body": {"msgid": "msg-1"}}
            ws_client = SimpleNamespace(
                reply_stream=AsyncMock(),
                reply=AsyncMock(),
            )
            channel._ws_client = ws_client
            channel._ws_frames["msg-1"] = frame
            channel._ws_stream_ids["msg-1"] = "stream-1"
            channel._upload_media_ws = AsyncMock(return_value="media-1")

            attachment_path = tmp_path / "image.png"
            attachment_path.write_bytes(b"png")
            attachment = ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/image.png",
                actual_path=attachment_path,
                filename="image.png",
                mime_type="image/png",
                size=attachment_path.stat().st_size,
                is_image=True,
            )

            msg = OutboundMessage(
                channel_name="wecom",
                chat_id="user-1",
                thread_id="thread-1",
                text="done",
                attachments=[attachment],
                is_final=True,
                thread_ts="msg-1",
            )

            await channel._on_outbound(msg)

            ws_client.reply_stream.assert_awaited_once_with(frame, "stream-1", "done", True)
            channel._upload_media_ws.assert_awaited_once_with(
                media_type="image",
                filename="image.png",
                path=str(attachment_path),
                size=attachment.size,
            )
            ws_client.reply.assert_awaited_once_with(frame, {"image": {"media_id": "media-1"}, "msgtype": "image"})
            assert "msg-1" not in channel._ws_frames
            assert "msg-1" not in channel._ws_stream_ids

        _run(go())

    def test_send_falls_back_to_send_message_without_thread_context(self):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={})
            channel._ws_client = SimpleNamespace(send_message=AsyncMock())

            msg = OutboundMessage(
                channel_name="wecom",
                chat_id="user-1",
                thread_id="thread-1",
                text="hello",
                thread_ts=None,
            )

            await channel.send(msg)

            channel._ws_client.send_message.assert_awaited_once_with(
                "user-1",
                {"msgtype": "markdown", "markdown": {"content": "hello"}},
            )

        _run(go())

    def test_on_ws_task_done_logs_error_on_exception(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})
        task = MagicMock()
        task.cancelled.return_value = False
        task.exception.return_value = RuntimeError("boom")

        with caplog.at_level(logging.ERROR):
            channel._on_ws_task_done(task)

        assert any("WeCom WebSocket connection task failed" in r.message and r.levelno == logging.ERROR for r in caplog.records)

    def test_on_ws_task_done_silent_when_cancelled(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})
        task = MagicMock()
        task.cancelled.return_value = True

        with caplog.at_level(logging.ERROR):
            channel._on_ws_task_done(task)

        task.exception.assert_not_called()
        assert caplog.records == []

    def test_on_ws_task_done_silent_when_no_exception(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})
        task = MagicMock()
        task.cancelled.return_value = False
        task.exception.return_value = None

        with caplog.at_level(logging.ERROR):
            channel._on_ws_task_done(task)

        assert caplog.records == []

    def test_on_ws_error_logs_error(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})

        with caplog.at_level(logging.ERROR):
            channel._on_ws_error(RuntimeError("handshake failed"))

        assert any("WeCom WebSocket error" in r.message and r.levelno == logging.ERROR for r in caplog.records)

    def test_on_ws_disconnected_logs_warning(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})

        with caplog.at_level(logging.WARNING):
            channel._on_ws_disconnected()

        assert any("WeCom WebSocket disconnected" in r.message and r.levelno == logging.WARNING for r in caplog.records)

    def test_on_ws_disconnected_logs_reason_when_present(self, caplog):
        import logging

        from app.channels.wecom import WeComChannel

        channel = WeComChannel(MessageBus(), config={})

        with caplog.at_level(logging.WARNING):
            channel._on_ws_disconnected("connection reset")

        assert any("connection reset" in r.message and r.levelno == logging.WARNING for r in caplog.records)

    def test_start_subscribes_connection_lifecycle_events(self, monkeypatch):
        from app.channels.wecom import WeComChannel

        async def go():
            bus = MessageBus()
            channel = WeComChannel(bus, config={"bot_id": "corp123", "bot_secret": "secret"})

            ws_client = MagicMock()

            async def fake_connect():
                return None

            ws_client.connect = fake_connect

            monkeypatch.setitem(
                __import__("sys").modules,
                "aibot",
                SimpleNamespace(
                    WSClient=lambda options: ws_client,
                    WSClientOptions=lambda **kwargs: SimpleNamespace(**kwargs),
                ),
            )

            await channel.start()

            subscribed_events = {call.args[0] for call in ws_client.on.call_args_list}
            assert "error" in subscribed_events
            assert "disconnected" in subscribed_events
            assert channel._ws_task is not None

            await channel.stop()

        _run(go())


class TestChannelService:
    def test_get_status_no_channels(self):
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(channels_config={})
            await service.start()

            status = service.get_status()
            assert status["service_running"] is True
            for ch_status in status["channels"].values():
                assert ch_status["enabled"] is False
                assert ch_status["running"] is False

            await service.stop()

        _run(go())

    def test_is_channel_enabled_reflects_live_config(self):
        """``is_channel_enabled`` is the runtime kill-switch read by the GitHub
        webhook router. Verify it tracks the live ``_config`` dict, including
        updates from ``configure_channel`` (which the UI uses to flip the
        enabled flag without rewriting ``config.yaml``).
        """
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "github": {"enabled": True, "default_mention_login": "bot"},
                    "feishu": {"enabled": False},
                }
            )
            await service.start()

            # Configured + enabled → True.
            assert service.is_channel_enabled("github") is True
            # Configured + disabled → False.
            assert service.is_channel_enabled("feishu") is False
            # Not present at all → False (don't fail open).
            assert service.is_channel_enabled("slack") is False
            # Non-dict garbage in config → False (defensive).
            service._config["broken"] = "not a dict"
            assert service.is_channel_enabled("broken") is False

            # Runtime flip via configure_channel must be visible.
            await service.configure_channel("github", {"enabled": False})
            assert service.is_channel_enabled("github") is False

            await service.stop()

        _run(go())

    def test_disabled_channels_are_skipped(self):
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "feishu": {"enabled": False, "app_id": "x", "app_secret": "y"},
                }
            )
            await service.start()
            assert "feishu" not in service._channels
            await service.stop()

        _run(go())

    def test_concurrent_ensure_channel_ready_starts_channel_once(self):
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "telegram": {"enabled": True, "bot_token": "tg-token"},
                }
            )
            await service.manager.start()
            service._running = True
            start_calls = []

            async def fake_start_channel(name, config):
                start_calls.append(name)
                await asyncio.sleep(0.01)
                service._channels[name] = SimpleNamespace(is_running=True, stop=AsyncMock())
                return True

            service._start_channel = fake_start_channel

            results = await asyncio.gather(
                service.ensure_channel_ready("telegram"),
                service.ensure_channel_ready("telegram"),
            )

            assert results == [True, True]
            assert start_calls == ["telegram"]
            await service.stop()

        _run(go())

    def test_readiness_retry_defers_when_old_instance_fails_to_stop(self):
        """A retained channel whose stop() fails must not be replaced this round.

        The pre-retry cleanup retains the instance when stop() raises; the
        readiness attempt then declines instead of letting _start_channel
        overwrite the still-tracked, still-listening channel — the one-hop-
        later orphan shape from the review.
        """
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        class FailingStopChannel(Channel):
            def __init__(self, bus, config):
                super().__init__(name="telegram", bus=bus, config=config)
                self.stop_calls = 0
                self.bus.subscribe_outbound(self._on_outbound)

            async def start(self):
                self._running = True

            async def stop(self):
                self.stop_calls += 1
                self._running = False
                raise RuntimeError("stop boom")

            async def send(self, msg):
                raise NotImplementedError

            async def _on_outbound(self, msg):
                raise AssertionError("a listener slated for cleanup must never receive outbounds")

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            stale = FailingStopChannel(bus=service.bus, config={})
            service._channels["telegram"] = stale

            ready = await service.ensure_channel_ready("telegram", attempts=2)

            assert ready is False
            assert service._channels.get("telegram") is stale  # retained, not overwritten
            assert stale.stop_calls == 1  # each retry stops the retained instance again
            # The listener stays subscribed precisely because the instance is
            # retained: only a completed stop may unsubscribe it.
            assert any(getattr(listener, "__self__", None) is stale for listener in service.bus._outbound_listeners)

            # Shutdown reports the retained channel's failing stop (ExceptionGroup)
            # instead of silently orphaning it — expected here by construction.
            with pytest.raises(Exception):
                await service.stop()

        _run(go())

    def test_readiness_attempts_do_not_replace_retained_instance(self, monkeypatch):
        """Within one ensure_channel_ready loop, a failed attempt whose cleanup
        retains the instance must end the loop instead of being overwritten.

        The reviewer repro on #5227: with attempts=2 (the production default),
        a channel whose start() never reaches is_running AND whose stop()
        raises used to let attempt 2 construct a fresh instance and overwrite
        the retained one — returning True while the first instance's outbound
        listener stayed subscribed forever.
        """
        import deerflow.reflection as reflection_module
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            created = []

            class FailFastAndUncleanChannel(Channel):
                def __init__(self, bus, config):
                    super().__init__(name="telegram", bus=bus, config=config)
                    self.stop_calls = 0
                    created.append(self)

                async def start(self):
                    # Subscribe the listener, then report a client thread that
                    # died before start() returned (the Discord invalid-token
                    # shape).
                    self.bus.subscribe_outbound(self._on_outbound)
                    self._running = True

                @property
                def is_running(self) -> bool:
                    return False

                async def stop(self):
                    self.stop_calls += 1
                    self._running = False
                    raise RuntimeError("stop boom")

                async def send(self, msg):
                    raise NotImplementedError

                async def _on_outbound(self, msg):
                    raise AssertionError("a listener slated for cleanup must never receive outbounds")

            monkeypatch.setattr(reflection_module, "resolve_class", lambda path, base_class=None: FailFastAndUncleanChannel)

            ready = await service.ensure_channel_ready("telegram", attempts=2)

            assert ready is False
            assert len(created) == 1  # attempt 2 never constructed a replacement
            retained = created[0]
            assert service._channels.get("telegram") is retained
            assert retained.stop_calls == 1
            assert any(getattr(listener, "__self__", None) is retained for listener in service.bus._outbound_listeners)

            with pytest.raises(Exception):
                await service.stop()

        _run(go())

    def test_restart_and_remove_retain_channel_when_stop_fails(self):
        """restart_channel and remove_channel defer instead of orphaning a failed stop."""
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        class FailingStopChannel(Channel):
            def __init__(self, bus, config):
                super().__init__(name="telegram", bus=bus, config=config)
                self.stop_calls = 0
                self.bus.subscribe_outbound(self._on_outbound)

            async def start(self):
                self._running = True

            async def stop(self):
                self.stop_calls += 1
                self._running = False
                raise RuntimeError("stop boom")

            async def send(self, msg):
                raise NotImplementedError

            async def _on_outbound(self, msg):
                raise AssertionError("a listener slated for cleanup must never receive outbounds")

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            original = FailingStopChannel(bus=service.bus, config={})
            service._channels["telegram"] = original

            assert await service.restart_channel("telegram") is False
            assert service._channels.get("telegram") is original
            assert original.stop_calls == 1
            assert any(getattr(listener, "__self__", None) is original for listener in service.bus._outbound_listeners)

            assert await service.remove_channel("telegram") is False
            assert service._channels.get("telegram") is original
            assert original.stop_calls == 2
            assert any(getattr(listener, "__self__", None) is original for listener in service.bus._outbound_listeners)

            with pytest.raises(Exception):
                await service.stop()

        _run(go())

    def test_failed_channel_startup_is_transactional(self, monkeypatch):
        """A channel that never reaches is_running must be stopped before discard.

        start() subscribes the outbound listener before the transport is
        confirmed up, so a client thread that dies immediately (the Discord
        invalid-token shape) must not leave a stale listener behind on the
        bus — repeated readiness attempts would otherwise accumulate dead
        listeners the service can no longer clean up.
        """
        import deerflow.reflection as reflection_module
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            created = []

            class DeadOnArrivalChannel(Channel):
                def __init__(self, bus, config):
                    super().__init__(name="telegram", bus=bus, config=config)
                    self.stop_calls = 0
                    created.append(self)

                async def start(self):
                    # Every adapter subscribes outbound before its transport is up.
                    self.bus.subscribe_outbound(self._on_outbound)
                    self._running = True

                @property
                def is_running(self) -> bool:
                    return False

                async def stop(self):
                    self.stop_calls += 1
                    self._running = False
                    self.bus.unsubscribe_outbound(self._on_outbound)

                async def send(self, msg):
                    raise NotImplementedError

                async def _on_outbound(self, msg):
                    raise AssertionError("a dead listener must never receive outbounds")

            monkeypatch.setattr(reflection_module, "resolve_class", lambda path, base_class=None: DeadOnArrivalChannel)

            ready = await service.ensure_channel_ready("telegram", attempts=3)

            assert ready is False
            assert len(created) == 3
            assert all(channel.stop_calls == 1 for channel in created)
            assert service.bus._outbound_listeners == []
            assert "telegram" not in service._channels

            await service.stop()

        _run(go())

    def test_cancelled_failed_start_cleanup_retains_channel_until_cleaned(self, monkeypatch):
        """Cancellation during failed-start cleanup must not orphan the channel.

        ``_stop_and_discard_channel`` keeps the half-started instance tracked
        until its ``stop()`` completes: cancelling the readiness request
        mid-cleanup (review repro) leaves the instance reachable, so a later
        readiness retry stops it again before replacing it and service
        shutdown can still clean it up. Untracking first would leave the
        subscribed outbound listener owned by nobody — stop count stuck at
        one and the listener still registered after ``service.stop()``.
        """
        import deerflow.reflection as reflection_module
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            release = asyncio.Event()
            created = []

            class SuspendableStopChannel(Channel):
                def __init__(self, bus, config):
                    super().__init__(name="telegram", bus=bus, config=config)
                    self.stop_calls = 0
                    self.stop_entered = asyncio.Event()
                    created.append(self)

                async def start(self):
                    # Every adapter subscribes outbound before its transport is up.
                    self.bus.subscribe_outbound(self._on_outbound)
                    self._running = True

                @property
                def is_running(self) -> bool:
                    return False

                async def stop(self):
                    self.stop_calls += 1
                    self.stop_entered.set()
                    if not release.is_set():
                        await release.wait()
                    self._running = False
                    self.bus.unsubscribe_outbound(self._on_outbound)

                async def send(self, msg):
                    raise NotImplementedError

            monkeypatch.setattr(reflection_module, "resolve_class", lambda path, base_class=None: SuspendableStopChannel)

            # Phase 1: readiness cancelled while the failed-start cleanup is
            # suspended inside stop().
            readiness = asyncio.ensure_future(service.ensure_channel_ready("telegram", attempts=1))
            while not created:
                await asyncio.sleep(0.01)
            await created[0].stop_entered.wait()
            readiness.cancel()
            try:
                await readiness
            except asyncio.CancelledError:
                pass

            retained = service._channels.get("telegram")
            assert retained is created[0]  # retained for retry/shutdown, not orphaned
            assert retained.stop_calls == 1  # first cleanup was interrupted
            assert service.bus._outbound_listeners  # listener still registered

            # Phase 2: a later readiness retry stops the retained instance
            # before replacing it — never swaps an uncleaned channel out.
            release.set()
            ready = await service.ensure_channel_ready("telegram", attempts=1)
            assert ready is False
            assert len(created) == 2
            assert created[0].stop_calls == 2  # cleanup completed on retry
            assert created[1].stop_calls == 1  # replacement got its own teardown
            assert service.bus._outbound_listeners == []
            assert "telegram" not in service._channels

            await service.stop()

        _run(go())

    def test_start_channel_exception_stops_and_discards(self, monkeypatch):
        """A start() that raises mid-way must also stop the half-started channel."""
        import deerflow.reflection as reflection_module
        from app.channels.base import Channel
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(channels_config={"telegram": {"enabled": True, "bot_token": "x"}})
            await service.manager.start()
            service._running = True

            created = []

            class StartRaisesChannel(Channel):
                def __init__(self, bus, config):
                    super().__init__(name="telegram", bus=bus, config=config)
                    self.stop_calls = 0
                    created.append(self)

                async def start(self):
                    self.bus.subscribe_outbound(self._on_outbound)
                    self._running = True
                    raise RuntimeError("simulated invalid token")

                async def stop(self):
                    self.stop_calls += 1
                    self._running = False
                    self.bus.unsubscribe_outbound(self._on_outbound)

                async def send(self, msg):
                    raise NotImplementedError

                async def _on_outbound(self, msg):
                    raise AssertionError("a discarded listener must never receive outbounds")

            monkeypatch.setattr(reflection_module, "resolve_class", lambda path, base_class=None: StartRaisesChannel)

            ready = await service.ensure_channel_ready("telegram", attempts=2)

            assert ready is False
            assert len(created) == 2
            assert all(channel.stop_calls == 1 for channel in created)
            assert service.bus._outbound_listeners == []
            assert "telegram" not in service._channels

            await service.stop()

        _run(go())

    def test_session_config_is_forwarded_to_manager(self):
        from app.channels.service import ChannelService

        service = ChannelService(
            channels_config={
                "session": {"context": {"thinking_enabled": False}},
                "telegram": {
                    "enabled": False,
                    "session": {
                        "assistant_id": "mobile_agent",
                        "users": {
                            "vip": {
                                "assistant_id": "vip_agent",
                            }
                        },
                    },
                },
            }
        )

        assert service.manager._default_session["context"]["thinking_enabled"] is False
        assert service.manager._channel_sessions["telegram"]["assistant_id"] == "mobile_agent"
        assert service.manager._channel_sessions["telegram"]["users"]["vip"]["assistant_id"] == "vip_agent"

    def test_service_urls_fall_back_to_env(self, monkeypatch):
        from app.channels.service import ChannelService

        monkeypatch.setenv("DEER_FLOW_CHANNELS_LANGGRAPH_URL", "http://gateway:8001/api")
        monkeypatch.setenv("DEER_FLOW_CHANNELS_GATEWAY_URL", "http://gateway:8001")

        service = ChannelService(channels_config={})

        assert service.manager._langgraph_url == "http://gateway:8001/api"
        assert service.manager._gateway_url == "http://gateway:8001"

    def test_config_service_urls_override_env(self, monkeypatch):
        from app.channels.service import ChannelService

        monkeypatch.setenv("DEER_FLOW_CHANNELS_LANGGRAPH_URL", "http://gateway:8001/api")
        monkeypatch.setenv("DEER_FLOW_CHANNELS_GATEWAY_URL", "http://gateway:8001")

        service = ChannelService(
            channels_config={
                "langgraph_url": "http://custom-gateway:8001/api",
                "gateway_url": "http://custom-gateway:8001",
            }
        )

        assert service.manager._langgraph_url == "http://custom-gateway:8001/api"
        assert service.manager._gateway_url == "http://custom-gateway:8001"

    def test_from_app_config_uses_explicit_config(self):
        from app.channels.service import ChannelService

        app_config = SimpleNamespace(
            model_extra={
                "channels": {
                    "telegram": {"enabled": False},
                }
            }
        )

        with patch("deerflow.config.app_config.get_app_config", side_effect=AssertionError("should not read global config")):
            service = ChannelService.from_app_config(app_config)

        assert service._config == {"telegram": {"enabled": False}}

    def test_from_app_config_does_not_create_runtime_channels_from_channel_connections(
        self,
        monkeypatch,
        tmp_path,
    ):
        from app.channels.service import ChannelService
        from deerflow.config import paths as paths_module
        from deerflow.config.channel_connections_config import ChannelConnectionsConfig

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr(paths_module, "_paths", None)
        app_config = SimpleNamespace(
            model_extra={},
            channel_connections=ChannelConnectionsConfig.model_validate(
                {
                    "enabled": True,
                    "telegram": {"enabled": True, "bot_username": "deerflow_bot"},
                    "slack": {"enabled": True},
                    "discord": {"enabled": True},
                }
            ),
        )

        service = ChannelService.from_app_config(app_config)

        assert service._config == {}

    def test_from_app_config_preserves_existing_runtime_channels_with_channel_connections_enabled(
        self,
        monkeypatch,
        tmp_path,
    ):
        from app.channels.runtime_config_store import ChannelRuntimeConfigStore
        from app.channels.service import ChannelService
        from deerflow.config import paths as paths_module
        from deerflow.config.channel_connections_config import ChannelConnectionsConfig

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr(paths_module, "_paths", None)
        ChannelRuntimeConfigStore().set_provider_config(
            "slack",
            {
                "enabled": True,
                "bot_token": "xoxb-ui",
                "app_token": "xapp-ui",
            },
        )
        app_config = SimpleNamespace(
            model_extra={
                "channels": {
                    "telegram": {"enabled": True, "bot_token": "telegram-token"},
                    "slack": {"enabled": True, "bot_token": "xoxb", "app_token": "xapp"},
                    "discord": {"enabled": True, "bot_token": "discord-bot-token"},
                }
            },
            channel_connections=ChannelConnectionsConfig.model_validate(
                {
                    "enabled": True,
                    "telegram": {"enabled": True, "bot_username": "deerflow_bot"},
                    "slack": {"enabled": True},
                    "discord": {"enabled": True},
                }
            ),
        )

        service = ChannelService.from_app_config(app_config)

        assert service._config["telegram"]["bot_token"] == "telegram-token"
        # The runtime (UI-entered) value must win over the yaml value.
        assert service._config["slack"]["app_token"] == "xapp-ui"
        assert service._config["discord"]["bot_token"] == "discord-bot-token"

    def test_from_app_config_loads_persisted_runtime_channel_config(self, monkeypatch, tmp_path):
        from app.channels.runtime_config_store import ChannelRuntimeConfigStore
        from app.channels.service import ChannelService
        from deerflow.config import paths as paths_module
        from deerflow.config.channel_connections_config import ChannelConnectionsConfig

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr(paths_module, "_paths", None)
        ChannelRuntimeConfigStore().set_provider_config(
            "slack",
            {
                "enabled": True,
                "bot_token": "xoxb-ui",
                "app_token": "xapp-ui",
            },
        )
        app_config = SimpleNamespace(
            model_extra={},
            channel_connections=ChannelConnectionsConfig.model_validate(
                {
                    "enabled": True,
                    "slack": {"enabled": True},
                }
            ),
        )

        service = ChannelService.from_app_config(app_config)

        assert service._config["slack"] == {
            "enabled": True,
            "bot_token": "xoxb-ui",
            "app_token": "xapp-ui",
        }

    def test_from_app_config_runtime_disconnect_suppresses_file_channel_config(self, monkeypatch, tmp_path):
        from app.channels.runtime_config_store import ChannelRuntimeConfigStore
        from app.channels.service import ChannelService
        from deerflow.config import paths as paths_module
        from deerflow.config.channel_connections_config import ChannelConnectionsConfig

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr(paths_module, "_paths", None)
        ChannelRuntimeConfigStore().set_provider_config(
            "feishu",
            {
                "enabled": False,
                "_runtime_disabled": True,
            },
        )
        app_config = SimpleNamespace(
            model_extra={
                "channels": {
                    "feishu": {
                        "enabled": True,
                        "app_id": "file-app-id",
                        "app_secret": "file-secret",
                    }
                }
            },
            channel_connections=ChannelConnectionsConfig.model_validate(
                {
                    "enabled": True,
                    "feishu": {"enabled": True},
                }
            ),
        )

        service = ChannelService.from_app_config(app_config)

        assert "feishu" not in service._config

    def test_start_retries_configured_channel_until_ready(self, monkeypatch):
        from app.channels.service import ChannelService

        class FlakyReadyChannel(Channel):
            starts = 0

            def __init__(self, bus, config):
                super().__init__(name="slack", bus=bus, config=config)

            async def start(self):
                type(self).starts += 1
                self._running = type(self).starts >= 2

            async def stop(self):
                self._running = False

            async def send(self, msg):
                return None

        monkeypatch.setattr(
            "deerflow.reflection.resolve_class",
            lambda import_path, base_class=None: FlakyReadyChannel,
        )

        async def go():
            service = ChannelService(
                channels_config={
                    "slack": {
                        "enabled": True,
                        "bot_token": "xoxb-ui",
                        "app_token": "xapp-ui",
                    },
                }
            )

            try:
                await service.start()

                assert FlakyReadyChannel.starts == 2
                assert service.get_status()["channels"]["slack"]["running"] is True
            finally:
                await service.stop()

        _run(go())

    def test_feishu_requires_configured_connection_repository_before_start(self, tmp_path, monkeypatch):
        from app.channels.service import ChannelService

        config = SimpleNamespace(channel_connections=SimpleNamespace(enabled=True))
        service = ChannelService(app_config=config, store=JsonChannelStore(tmp_path / "store.json"))
        service._running = True
        loader = MagicMock()
        monkeypatch.setattr("deerflow.reflection.resolve_class", loader)
        assert _run(service._start_channel("feishu", {})) is False
        loader.assert_not_called()

    def test_connection_repo_is_forwarded_to_manager(self):
        from app.channels.service import ChannelService

        repo = object()
        service = ChannelService(channels_config={}, connection_repo=repo)

        assert service.manager._connection_repo is repo

    def test_require_bound_identity_is_forwarded_to_manager(self):
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={}, require_bound_identity=True)

        assert service.manager._require_bound_identity is True

    def test_remove_channel_stops_running_channel_and_forgets_config(self):
        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "slack": {
                        "enabled": True,
                        "bot_token": "xoxb-ui",
                        "app_token": "xapp-ui",
                    },
                }
            )
            channel = AsyncMock()
            service._channels["slack"] = channel
            service._running = True

            assert await service.remove_channel("slack") is True

            channel.stop.assert_awaited_once()
            assert "slack" not in service._channels
            assert "slack" not in service._config

        _run(go())

    def test_disabled_channel_with_string_creds_emits_warning(self, caplog):
        """Warning is emitted when a channel has string credentials but enabled=false."""
        import logging

        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "wecom": {"enabled": False, "bot_id": "corp123", "bot_secret": "secret"},
                }
            )
            with caplog.at_level(logging.WARNING, logger="app.channels.service"):
                await service.start()
            await service.stop()

        _run(go())
        assert any("credentials configured but is disabled" in r.message and r.levelno == logging.WARNING for r in caplog.records)
        assert all("wecom" not in r.message for r in caplog.records)

    def test_disabled_channel_with_int_creds_emits_warning(self, caplog):
        """Warning is emitted even when YAML-parsed integer credentials are present."""
        import logging

        from app.channels.service import ChannelService

        async def go():
            # Simulate YAML parsing a numeric token/ID as an int
            service = ChannelService(
                channels_config={
                    "telegram": {"enabled": False, "bot_token": 123456789},
                }
            )
            with caplog.at_level(logging.WARNING, logger="app.channels.service"):
                await service.start()
            await service.stop()

        _run(go())
        assert any("credentials configured but is disabled" in r.message and r.levelno == logging.WARNING for r in caplog.records)
        assert all("telegram" not in r.message for r in caplog.records)

    def test_disabled_channel_without_creds_emits_info(self, caplog):
        """Only an info log (no warning) is emitted when a channel is disabled with no credentials."""
        import logging

        from app.channels.service import ChannelService

        async def go():
            service = ChannelService(
                channels_config={
                    "telegram": {"enabled": False},
                }
            )
            with caplog.at_level(logging.DEBUG, logger="app.channels.service"):
                await service.start()
            await service.stop()

        _run(go())
        warning_records = [r for r in caplog.records if "telegram" in r.message and r.levelno == logging.WARNING]
        assert not warning_records

    # -- restart_channel config reload tests (issue #3497) --

    @pytest.mark.parametrize("coordination_enabled", [True, False])
    def test_feishu_coordination_capability_survives_restart_and_reconfigure(self, monkeypatch, tmp_path, coordination_enabled):
        from app.channels.feishu import FeishuChannel
        from app.channels.service import ChannelService

        initial_config = {"enabled": True, "app_id": "initial", "app_secret": "test"}
        updated_config = {**initial_config, "app_id": "updated"}
        dispatch = AsyncMock() if coordination_enabled else None
        service = ChannelService(
            channels_config={"feishu": initial_config},
            store=JsonChannelStore(tmp_path / "store.json"),
            dispatch_coordination_task=dispatch,
        )

        async def start_offline(channel):
            channel._running = True
            channel._thread = MagicMock()
            channel._thread.is_alive.side_effect = lambda: channel._running

        monkeypatch.setattr(FeishuChannel, "start", start_offline)
        monkeypatch.setattr(service, "_load_channel_config", lambda name: initial_config)

        async def go():
            await service.start()
            try:
                original = service.get_channel("feishu")
                assert original.bus is service.bus
                assert original.bus.coordination_tasks_enabled is coordination_enabled

                assert await service.restart_channel("feishu")
                restarted = service.get_channel("feishu")
                assert restarted is not original
                assert restarted.bus is original.bus
                assert restarted.bus.coordination_tasks_enabled is coordination_enabled

                assert await service.configure_channel("feishu", updated_config)
                reconfigured = service.get_channel("feishu")
                assert reconfigured is not restarted
                assert reconfigured.config["app_id"] == "updated"
                assert reconfigured.bus is restarted.bus
                assert reconfigured.bus.coordination_tasks_enabled is coordination_enabled
            finally:
                await service.stop()

        _run(go())

    def test_restart_channel_reloads_config_from_disk(self, monkeypatch):
        """restart_channel reads the latest config via get_app_config()."""
        from app.channels.service import ChannelService

        initial_config = {"feishu": {"enabled": True, "app_id": "old_id", "app_secret": "old_secret"}}
        updated_config = {"feishu": {"enabled": True, "app_id": "new_id", "app_secret": "new_secret"}}

        service = ChannelService(channels_config=initial_config)

        def mock_get_app_config():
            return SimpleNamespace(model_extra={"channels": updated_config})

        monkeypatch.setattr("deerflow.config.app_config.get_app_config", mock_get_app_config)

        started_configs = {}

        async def mock_start_channel(name, config):
            started_configs[name] = config
            return True

        service._start_channel = mock_start_channel

        async def go():
            await service.restart_channel("feishu")

        _run(go())

        assert started_configs["feishu"]["app_id"] == "new_id"
        assert started_configs["feishu"]["app_secret"] == "new_secret"
        assert service._config["feishu"]["app_id"] == "new_id"

    def test_configure_channel_keeps_explicit_config_over_stale_file_entry(self, monkeypatch):
        """UI-entered runtime credentials must not be clobbered by a config.yaml reload.

        configure_channel() receives the authoritative config (e.g. from the
        browser Connect/Modify dialog, never written to config.yaml), so its
        restart must skip the file reload that restart_channel() performs for
        operator-triggered restarts.
        """
        from app.channels.service import ChannelService

        def fail_get_app_config():
            raise AssertionError("configure_channel must not reload file config")

        monkeypatch.setattr("deerflow.config.app_config.get_app_config", fail_get_app_config)

        service = ChannelService(channels_config={})
        service._running = True

        started_configs = {}

        async def mock_start_channel(name, config):
            started_configs[name] = config
            return True

        service._start_channel = mock_start_channel

        async def go():
            await service.configure_channel("feishu", {"enabled": True, "app_id": "ui_id", "app_secret": "ui_secret"})

        _run(go())

        assert started_configs["feishu"]["app_id"] == "ui_id"
        assert started_configs["feishu"]["app_secret"] == "ui_secret"
        assert service._config["feishu"]["app_id"] == "ui_id"

    def test_restart_channel_reload_applies_runtime_store_overlay(self, monkeypatch, tmp_path):
        """An operator-triggered restart keeps UI runtime-store credentials for
        channels that have no config.yaml entry."""
        from app.channels.runtime_config_store import ChannelRuntimeConfigStore
        from app.channels.service import ChannelService
        from deerflow.config import paths as paths_module
        from deerflow.config.channel_connections_config import ChannelConnectionsConfig

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr(paths_module, "_paths", None)
        ChannelRuntimeConfigStore().set_provider_config(
            "telegram",
            {"enabled": True, "bot_token": "store-token"},
        )

        def mock_get_app_config():
            return SimpleNamespace(
                model_extra={"channels": {}},
                channel_connections=ChannelConnectionsConfig.model_validate({"enabled": True, "telegram": {"enabled": True, "bot_username": "deerflow_bot"}}),
            )

        monkeypatch.setattr("deerflow.config.app_config.get_app_config", mock_get_app_config)

        service = ChannelService(channels_config={})

        started_configs = {}

        async def mock_start_channel(name, config):
            started_configs[name] = config
            return True

        service._start_channel = mock_start_channel

        async def go():
            await service.restart_channel("telegram")

        _run(go())

        assert started_configs["telegram"]["bot_token"] == "store-token"

    def test_restart_channel_falls_back_to_cached_config_on_error(self, monkeypatch):
        """When get_app_config() fails, restart_channel uses cached config."""
        from app.channels.service import ChannelService

        cached_config = {"feishu": {"enabled": True, "app_id": "cached_id", "app_secret": "cached_secret"}}
        service = ChannelService(channels_config=cached_config)

        def _raise():
            raise RuntimeError("config missing")

        monkeypatch.setattr("deerflow.config.app_config.get_app_config", _raise)

        started_configs = {}

        async def mock_start_channel(name, config):
            started_configs[name] = config
            return True

        service._start_channel = mock_start_channel

        async def go():
            await service.restart_channel("feishu")

        _run(go())

        assert started_configs["feishu"]["app_id"] == "cached_id"

    def test_restart_channel_returns_false_for_unknown_channel(self):
        """restart_channel returns False when the channel has no config."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={})

        async def go():
            result = await service.restart_channel("nonexistent")
            assert result is False

        _run(go())

    def test_restart_channel_stops_existing_channel_before_restart(self):
        """restart_channel stops the running channel instance before restarting."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"feishu": {"enabled": True, "app_id": "x", "app_secret": "y"}})

        stopped = []

        class FakeChannel:
            is_running = True

            async def stop(self):
                stopped.append(True)

        service._channels["feishu"] = FakeChannel()

        started_configs = {}

        async def mock_start_channel(name, config):
            started_configs[name] = config
            return True

        service._start_channel = mock_start_channel

        async def go():
            await service.restart_channel("feishu", reload_config=False)

        _run(go())

        assert stopped
        assert "feishu" in started_configs

    def test_restart_channel_skips_disabled_channel(self, monkeypatch):
        """restart_channel stops the channel and returns True when config has enabled: false."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"feishu": {"enabled": True, "app_id": "x", "app_secret": "y"}})

        stopped = []

        class FakeChannel:
            is_running = True

            async def stop(self):
                stopped.append(True)

        service._channels["feishu"] = FakeChannel()

        # Simulate config.yaml updated to enabled: false
        disabled_config = {"feishu": {"enabled": False, "app_id": "x", "app_secret": "y"}}

        def mock_get_app_config():
            return SimpleNamespace(model_extra={"channels": disabled_config})

        monkeypatch.setattr("deerflow.config.app_config.get_app_config", mock_get_app_config)

        started = []

        async def mock_start_channel(name, config):
            started.append(name)
            return True

        service._start_channel = mock_start_channel

        async def go():
            result = await service.restart_channel("feishu")
            assert result is True  # successfully stopped (no restart needed)

        _run(go())

        assert stopped  # old channel was stopped
        assert not started  # _start_channel was NOT called

    def test_concurrent_restart_channel_serializes(self):
        """Concurrent restart_channel calls serialize per channel rather than racing stop/start."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"telegram": {"enabled": True, "token": "test"}})
        service._running = True

        class FakeChannel:
            def __init__(self):
                self.is_running = True
                self.stop_count = 0

            async def stop(self):
                self.stop_count += 1
                self.is_running = False

        current_instance = FakeChannel()
        service._channels["telegram"] = current_instance

        starts = 0
        active_starts = 0
        max_concurrent_starts = 0

        async def mock_start(name, config):
            nonlocal starts, active_starts, max_concurrent_starts
            active_starts += 1
            max_concurrent_starts = max(max_concurrent_starts, active_starts)
            await asyncio.sleep(0.02)
            service._channels[name] = FakeChannel()
            active_starts -= 1
            starts += 1
            return True

        service._start_channel = mock_start

        async def go():
            results = await asyncio.gather(
                service.restart_channel("telegram", reload_config=False),
                service.restart_channel("telegram", reload_config=False),
            )
            assert all(results)

        _run(go())

        assert max_concurrent_starts == 1
        assert starts == 2

    def test_concurrent_ensure_channel_ready_and_restart(self):
        """ensure_channel_ready and restart_channel serialize without collision."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"telegram": {"enabled": True, "token": "test"}})
        service._running = True

        class FakeChannel:
            def __init__(self):
                self.is_running = True

            async def stop(self):
                # Suspend in stop to yield control to concurrent coroutines
                await asyncio.sleep(0.02)
                self.is_running = False

        service._channels["telegram"] = FakeChannel()

        starts = 0
        active_starts = 0
        max_concurrent_starts = 0

        async def mock_start(name, config):
            nonlocal starts, active_starts, max_concurrent_starts
            active_starts += 1
            max_concurrent_starts = max(max_concurrent_starts, active_starts)
            await asyncio.sleep(0.03)
            service._channels[name] = FakeChannel()
            active_starts -= 1
            starts += 1
            return True

        service._start_channel = mock_start

        async def go():
            # restart_channel suspends in stop(), so ensure_channel_ready must wait on
            # _channel_lock rather than observing is_running=False and racing _start_channel.
            results = await asyncio.gather(
                service.restart_channel("telegram", reload_config=False),
                service.ensure_channel_ready("telegram"),
            )
            assert all(results)

        _run(go())

        assert max_concurrent_starts == 1
        assert starts == 1

    def test_concurrent_remove_and_ensure_channel_ready(self):
        """remove_channel and ensure_channel_ready serialize cleanly without zombie respawns."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"telegram": {"enabled": True, "token": "test"}})
        service._running = True

        class FakeChannel:
            def __init__(self):
                self.is_running = True

            async def stop(self):
                await asyncio.sleep(0.02)
                self.is_running = False

        service._channels["telegram"] = FakeChannel()

        starts = 0

        async def mock_start(name, config):
            nonlocal starts
            starts += 1
            await asyncio.sleep(0.02)
            service._channels[name] = FakeChannel()
            return True

        service._start_channel = mock_start

        async def go():
            # Pass config to ensure_channel_ready (the router pattern) while remove_channel is in flight.
            results = await asyncio.gather(
                service.remove_channel("telegram"),
                service.ensure_channel_ready("telegram", config={"enabled": True, "token": "test"}),
            )
            return results

        results = _run(go())
        # remove_channel succeeds; ensure_channel_ready serialized after it returns False
        # because the channel was removed and the stale pre-wait config snapshot is discarded.
        assert results == [True, False]
        assert starts == 0
        assert "telegram" not in service._channels
        assert "telegram" not in service._config

    def test_concurrent_configure_and_ensure_channel_ready_keeps_authoritative_config(self):
        """ensure_channel_ready does not overwrite authoritative credentials from configure_channel."""
        from app.channels.service import ChannelService

        service = ChannelService(channels_config={"telegram": {"enabled": True, "token": "old"}})
        service._running = True

        class FakeChannel:
            def __init__(self):
                self.is_running = True

            async def stop(self):
                await asyncio.sleep(0.01)
                self.is_running = False

        service._channels["telegram"] = FakeChannel()

        started_configs = []

        async def mock_start(name, config):
            started_configs.append(dict(config))
            await asyncio.sleep(0.02)
            service._channels[name] = FakeChannel()
            return True

        service._start_channel = mock_start

        async def go():
            # configure_channel applies new credentials. A concurrent readiness check
            # carrying a stale snapshot must not revert self._config to "stale".
            results = await asyncio.gather(
                service.configure_channel("telegram", {"enabled": True, "token": "new"}),
                service.ensure_channel_ready("telegram", config={"enabled": True, "token": "stale"}),
            )
            return results

        results = _run(go())
        assert results == [True, True]
        assert service._config["telegram"]["token"] == "new"
        assert all(c["token"] == "new" for c in started_configs)


# ---------------------------------------------------------------------------
# Slack send retry tests
# ---------------------------------------------------------------------------


class TestSlackSendRetry:
    def test_retries_on_failure_then_succeeds(self):
        from app.channels.slack import SlackChannel

        async def go():
            bus = MessageBus()
            ch = SlackChannel(bus=bus, config={"bot_token": "xoxb-test", "app_token": "xapp-test"})

            mock_web = MagicMock()
            call_count = 0

            def post_message(**kwargs):
                nonlocal call_count
                call_count += 1
                if call_count < 3:
                    raise ConnectionError("network error")
                return MagicMock()

            mock_web.chat_postMessage = post_message
            ch._web_client = mock_web

            msg = OutboundMessage(channel_name="slack", chat_id="C123", thread_id="t1", text="hello")
            await ch.send(msg)
            assert call_count == 3

        _run(go())


class TestSlackAllowedUsers:
    @staticmethod
    def _submit_coro(coro, loop, **_kwargs):
        coro.close()
        return True

    @staticmethod
    def _immediate_loop():
        loop = MagicMock()
        loop.is_running.return_value = True
        loop.call_soon_threadsafe.side_effect = lambda callback, *args: callback(*args)
        return loop

    def test_numeric_allowed_users_match_string_event_user_id(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(
            bus=bus,
            config={"allowed_users": [123456]},
        )
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "user": "123456",
            "text": "hello from slack",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        channel._add_reaction.assert_called_once_with("C123", "1710000000.000100", "eyes")
        channel._send_running_reply.assert_called_once_with("C123", "1710000000.000100")
        channel._loop.call_soon_threadsafe.assert_called_once()
        inbound = bus.get_inbound_nowait()
        assert inbound.user_id == "123456"
        assert inbound.chat_id == "C123"
        assert inbound.text == "hello from slack"

    def test_string_allowed_users_match_event_user_id(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(
            bus=bus,
            config={"allowed_users": "U123456"},
        )
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "user": "U123456",
            "text": "hello from slack",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        channel._add_reaction.assert_called_once_with("C123", "1710000000.000100", "eyes")
        channel._send_running_reply.assert_called_once_with("C123", "1710000000.000100")
        channel._loop.call_soon_threadsafe.assert_called_once()
        inbound = bus.get_inbound_nowait()
        assert inbound.user_id == "U123456"
        assert inbound.chat_id == "C123"
        assert inbound.text == "hello from slack"

    def test_connect_code_bypasses_allowed_users_filter(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(
            bus=bus,
            config={"allowed_users": ["U-allowed"], "connection_repo": object()},
        )
        channel._loop = MagicMock()
        channel._loop.is_running.return_value = True
        channel._bind_connection_from_connect_code = AsyncMock(return_value=True)
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "user": "U-blocked",
            "text": "/connect slack-bind-code",
            "team": "T123",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch.object(
            channel,
            "_submit_threadsafe_coroutine",
            side_effect=self._submit_coro,
        ) as submit:
            channel._handle_message_event(event)

        channel._bind_connection_from_connect_code.assert_called_once()
        submit.assert_called_once()
        bus.publish_inbound.assert_not_awaited()
        channel._add_reaction.assert_not_called()
        channel._send_running_reply.assert_not_called()

    def test_app_mention_strips_leading_bot_mention_before_command_detection(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UBOT> /help",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "/help"
        assert inbound.msg_type == InboundMessageType.COMMAND

    def _inbound_text_for(self, event: dict) -> str:
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event({"user": "U123456", "channel": "C123", "ts": "1710000000.000100", **event})

        return bus.get_inbound_nowait().text

    def test_inbound_text_decodes_slack_entity_escapes(self):
        # Slack delivers a user-typed &, < and > as &amp;, &lt; and &gt;.
        text = self._inbound_text_for(
            {
                "type": "app_mention",
                "text": '<@UBOT> if a &lt; b &amp;&amp; c &gt; d: print("R&amp;D")',
            }
        )

        assert text == 'if a < b && c > d: print("R&D")'

    def test_inbound_text_decodes_an_escaped_entity_only_once(self):
        # The user literally typed "&lt;", which Slack sends as "&amp;lt;".
        assert self._inbound_text_for({"text": "write &amp;lt; in HTML"}) == "write &lt; in HTML"

    def test_inbound_text_keeps_slack_control_sequences(self):
        text = self._inbound_text_for({"text": "ask <@U999> about <https://example.com|the doc> &gt; now"})

        assert text == "ask <@U999> about <https://example.com|the doc> > now"

    def test_inbound_text_decodes_entities_inside_slack_link_labels(self):
        text = self._inbound_text_for({"text": "see <https://x.com|a&amp;b>"})

        assert text == "see <https://x.com|a&b>"

    def test_app_mention_strips_labelled_leading_bot_mention(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UBOT|deerflow> /help",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "/help"
        assert inbound.msg_type == InboundMessageType.COMMAND

    def test_app_mention_strips_leading_bot_mention_before_slash_skill(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UBOT> /data-analysis analyze uploads/foo.csv",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "/data-analysis analyze uploads/foo.csv"
        assert inbound.msg_type == InboundMessageType.CHAT

    def test_app_mention_preserves_following_user_mention(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UBOT> <@UASSIGNEE> please review this",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "<@UASSIGNEE> please review this"
        assert inbound.msg_type == InboundMessageType.CHAT

    def test_app_mention_preserves_leading_non_bot_mention_when_bot_id_known(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={"bot_user_id": "UBOT"})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UASSIGNEE> <@UBOT> please review this",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "<@UASSIGNEE> <@UBOT> please review this"
        assert inbound.msg_type == InboundMessageType.CHAT

    def test_app_mention_preserves_leading_non_bot_mention_when_bot_id_unknown(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "type": "app_mention",
            "user": "U123456",
            "text": "<@UASSIGNEE> /help <@UBOT>",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        inbound = bus.get_inbound_nowait()
        assert inbound.text == "<@UASSIGNEE> /help <@UBOT>"
        assert inbound.msg_type == InboundMessageType.CHAT

    def test_socket_event_resolves_bot_user_id_before_app_mention_command_detection(self):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        channel = SlackChannel(bus=bus, config={})
        channel._SocketModeResponse = lambda envelope_id: SimpleNamespace(envelope_id=envelope_id)
        channel._loop = self._immediate_loop()
        channel._running = True
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        client = SimpleNamespace(send_socket_mode_response=MagicMock())
        req = SimpleNamespace(
            envelope_id="env-1",
            type="events_api",
            payload={
                "authorizations": [{"user_id": "UBOT"}],
                "event": {
                    "type": "app_mention",
                    "user": "U123456",
                    "text": "<@UBOT> /help",
                    "channel": "C123",
                    "ts": "1710000000.000100",
                },
            },
        )

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._on_socket_event(client, req)

        inbound = bus.get_inbound_nowait()
        assert channel._bot_user_id == "UBOT"
        assert inbound.text == "/help"
        assert inbound.msg_type == InboundMessageType.COMMAND

    def test_numeric_scalar_allowed_users_matches_stringified_event_user_id(self, caplog):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        bus.publish_inbound = AsyncMock()
        with caplog.at_level("WARNING"):
            channel = SlackChannel(
                bus=bus,
                config={"allowed_users": 123456},
            )
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {
            "user": "123456",
            "text": "hello from slack",
            "channel": "C123",
            "ts": "1710000000.000100",
        }

        with patch(
            "app.channels.slack.asyncio.run_coroutine_threadsafe",
            side_effect=self._submit_coro,
        ):
            channel._handle_message_event(event)

        # A scalar is one entry under the shared allowlist contract, not a misconfiguration.
        assert caplog.records == []
        channel._loop.call_soon_threadsafe.assert_called_once()
        inbound = bus.get_inbound_nowait()
        assert inbound.user_id == "123456"

    @pytest.mark.parametrize(
        ("allowed_users", "admitted"),
        [([""], False), ({"U123456": True}, False), ([" U123456 "], True), (frozenset({"U123456"}), True)],
        ids=["blank-entry", "mapping", "padded-entry", "frozenset"],
    )
    def test_allowlist_gate_uses_parsed_user_ids(self, allowed_users, admitted):
        from app.channels.slack import SlackChannel

        bus = MessageBus()
        channel = SlackChannel(bus=bus, config={"allowed_users": allowed_users})
        channel._loop = self._immediate_loop()
        channel._add_reaction = MagicMock()
        channel._send_running_reply = MagicMock()

        event = {"user": "U123456", "text": "hello from slack", "channel": "C123", "ts": "1710000000.000100"}
        with patch("app.channels.slack.asyncio.run_coroutine_threadsafe", side_effect=self._submit_coro):
            channel._handle_message_event(event)

        assert (not bus.inbound_queue.empty()) is admitted
        assert channel._add_reaction.called is admitted

    @pytest.mark.parametrize("allowed_users", [None, [], (), set(), frozenset(), "", " "])
    def test_unset_or_empty_allowlist_allows_everyone_quietly(self, allowed_users, caplog):
        from app.channels.slack import _parse_allowed_users

        with caplog.at_level(logging.WARNING, logger="app.channels.slack"):
            assert _parse_allowed_users(allowed_users) is None
        assert caplog.records == []

    @pytest.mark.parametrize("allowed_users", ["U123456,U654321", ","])
    def test_scalar_with_separators_stays_one_literal_id_and_warns(self, allowed_users, caplog):
        from app.channels.slack import _parse_allowed_users

        with caplog.at_level(logging.WARNING, logger="app.channels.slack"):
            assert _parse_allowed_users(allowed_users) == {allowed_users}
        assert "YAML list" in caplog.text

    def test_invalid_entries_are_dropped_with_a_warning(self, caplog):
        from app.channels.slack import _parse_allowed_users

        with caplog.at_level(logging.WARNING, logger="app.channels.slack"):
            assert _parse_allowed_users(["U123456", True, 4.2, None, "  "]) == {"U123456"}
        assert "True" in caplog.text
        assert "4.2" in caplog.text
        assert not any(record.levelno == logging.ERROR for record in caplog.records)

    @pytest.mark.parametrize(
        "allowed_users",
        [[""], ["", "  "], [None], [True], {"U123456": True}, {}, True, 4.2],
        ids=["blank-entry", "blank-entries", "null-entry", "bool-entry", "mapping", "empty-mapping", "bool-scalar", "float-scalar"],
    )
    def test_allowlist_without_a_valid_user_id_denies_everyone(self, allowed_users, caplog):
        # A mapping must not authorize its keys, and a list whose entries are
        # all blank (e.g. ``[$SLACK_USER_ID]`` with the variable set to an
        # empty string) must not turn into "allow all".
        from app.channels.slack import _parse_allowed_users

        with caplog.at_level(logging.ERROR, logger="app.channels.slack"):
            assert _parse_allowed_users(allowed_users) == frozenset()
        assert any(record.levelno == logging.ERROR for record in caplog.records)

    def test_raises_after_all_retries_exhausted(self):
        from app.channels.slack import SlackChannel

        async def go():
            bus = MessageBus()
            ch = SlackChannel(bus=bus, config={"bot_token": "xoxb-test", "app_token": "xapp-test"})

            mock_web = MagicMock()
            mock_web.chat_postMessage = MagicMock(side_effect=ConnectionError("fail"))
            ch._web_client = mock_web

            msg = OutboundMessage(channel_name="slack", chat_id="C123", thread_id="t1", text="hello")
            with pytest.raises(ConnectionError):
                await ch.send(msg)

            assert mock_web.chat_postMessage.call_count == 3

        _run(go())

    def test_raises_runtime_error_when_no_attempts_configured(self):
        from app.channels.slack import SlackChannel

        async def go():
            bus = MessageBus()
            ch = SlackChannel(bus=bus, config={"bot_token": "xoxb-test", "app_token": "xapp-test"})
            ch._web_client = MagicMock()

            msg = OutboundMessage(channel_name="slack", chat_id="C123", thread_id="t1", text="hello")
            with pytest.raises(RuntimeError, match="without an exception"):
                await ch.send(msg, _max_retries=0)

        _run(go())


# ---------------------------------------------------------------------------
# Telegram allowed_users tests
# ---------------------------------------------------------------------------


class TestTelegramAllowedUsers:
    """An allowlist the operator configured must never silently open the bot."""

    @staticmethod
    def _channel(config_extra: dict):
        from app.channels.telegram import TelegramChannel

        return TelegramChannel(bus=MessageBus(), config={"bot_token": "test-token", **config_extra})

    @pytest.mark.parametrize(
        "config_extra",
        [{}, {"allowed_users": None}, {"allowed_users": []}, {"allowed_users": ()}, {"allowed_users": set()}, {"allowed_users": frozenset()}, {"allowed_users": " "}],
    )
    def test_unset_or_empty_allowlist_allows_everyone_without_warning(self, config_extra, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.telegram"):
            ch = self._channel(config_extra)

        assert ch._check_user(42)
        assert caplog.records == []

    @pytest.mark.parametrize(
        "allowed_users",
        [[123456, 7], ["123456", " 7 "], (123456, 7), {123456, 7}, frozenset({123456, 7})],
    )
    def test_numeric_ids_are_allowed_and_others_denied(self, allowed_users):
        ch = self._channel({"allowed_users": allowed_users})

        assert ch._check_user(123456)
        assert ch._check_user(7)
        assert not ch._check_user(42)

    @pytest.mark.parametrize("allowed_users", ["123456", 123456], ids=["str", "int"])
    def test_scalar_id_is_one_entry_not_its_digits(self, allowed_users):
        # Iterating the string "123456" used to allow users 1..6 and block 123456.
        ch = self._channel({"allowed_users": allowed_users})

        assert ch._check_user(123456)
        assert not ch._check_user(1)

    @pytest.mark.parametrize("bad_entry", ["@alice", 0, -5])
    def test_unparseable_entry_is_dropped_with_warning(self, bad_entry, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.telegram"):
            ch = self._channel({"allowed_users": [123456, bad_entry]})

        assert ch._check_user(123456)
        assert not ch._check_user(42)
        assert repr(bad_entry) in caplog.text
        # 0 and -5 are numeric, so the hint has to say what they are missing.
        assert "positive numeric" in caplog.text

    def test_frozen_allowlist_drops_invalid_entries_without_blocking_valid_ids(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.telegram"):
            ch = self._channel({"allowed_users": frozenset({123456, "@alice"})})

        assert ch._check_user(123456)
        assert not ch._check_user(42)
        assert "'@alice'" in caplog.text
        assert not any(record.levelno == logging.ERROR for record in caplog.records)

    @pytest.mark.parametrize(
        "allowed_users",
        # "123456,789" is what a ``$ENV`` reference to a comma-separated value resolves to.
        [["@alice", "bob"], "@alice", "123456,789", [True], [4.2], {"id": 42}],
    )
    def test_allowlist_without_a_parseable_entry_denies_everyone(self, allowed_users, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.telegram"):
            ch = self._channel({"allowed_users": allowed_users})

        assert not ch._check_user(42)
        assert not ch._check_user(1)
        assert any(record.levelno == logging.ERROR for record in caplog.records)

    @pytest.mark.parametrize(("allowed_users", "admitted"), [(["@alice"], False), ([42], True)])
    def test_on_text_applies_the_allowlist(self, allowed_users, admitted):
        async def go():
            ch = self._channel({"allowed_users": allowed_users})
            ch._main_loop = asyncio.get_running_loop()
            ch._reserve_inbound = MagicMock(return_value=None)

            await ch._on_text(_make_telegram_update("private", message_id=10), None)

            assert ch._reserve_inbound.called is admitted

        _run(go())


# ---------------------------------------------------------------------------
# Telegram send retry tests
# ---------------------------------------------------------------------------


class TestTelegramSendRetry:
    def test_start_registers_known_channel_commands(self, monkeypatch):
        import sys
        from types import ModuleType

        from app.channels.commands import KNOWN_CHANNEL_COMMANDS
        from app.channels.telegram import TelegramChannel

        class FakeFilter:
            def __init__(self, expr: str):
                self.expr = expr

            def __and__(self, other):
                return FakeFilter(f"{self.expr}&{other.expr}")

            def __or__(self, other):
                return FakeFilter(f"{self.expr}|{other.expr}")

            def __invert__(self):
                return FakeFilter(f"~{self.expr}")

        class FakeApplication:
            def __init__(self):
                self.handlers = []

            def add_handler(self, handler):
                self.handlers.append(handler)

        fake_app = FakeApplication()

        class FakeApplicationBuilder:
            def token(self, token):
                assert token == "test-token"
                return self

            def build(self):
                return fake_app

        def fake_command_handler(command, callback):
            return SimpleNamespace(kind="command", command=command, callback=callback)

        def fake_message_handler(filter_expr, callback):
            return SimpleNamespace(kind="message", filter_expr=filter_expr, callback=callback)

        telegram_mod = ModuleType("telegram")
        telegram_ext_mod = ModuleType("telegram.ext")
        telegram_ext_mod.ApplicationBuilder = FakeApplicationBuilder
        telegram_ext_mod.CommandHandler = fake_command_handler
        telegram_ext_mod.MessageHandler = fake_message_handler
        telegram_ext_mod.filters = SimpleNamespace(
            TEXT=FakeFilter("TEXT"),
            COMMAND=FakeFilter("COMMAND"),
            PHOTO=FakeFilter("PHOTO"),
            Document=SimpleNamespace(ALL=FakeFilter("DOCUMENT")),
        )
        telegram_mod.ext = telegram_ext_mod
        monkeypatch.setitem(sys.modules, "telegram", telegram_mod)
        monkeypatch.setitem(sys.modules, "telegram.ext", telegram_ext_mod)

        class FakeThread:
            def __init__(self, *, target, daemon):
                self.target = target
                self.daemon = daemon

            def start(self):
                return None

            def join(self, timeout=None):
                return None

            def is_alive(self):
                return False

        monkeypatch.setattr("app.channels.telegram.threading.Thread", FakeThread)

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            await ch.start()
            try:
                registered_commands = {handler.command for handler in fake_app.handlers if handler.kind == "command"}
                expected_commands = {command.removeprefix("/") for command in KNOWN_CHANNEL_COMMANDS}
                assert expected_commands <= registered_commands
                assert "start" in registered_commands
                message_filters = {handler.filter_expr.expr for handler in fake_app.handlers if handler.kind == "message"}
                assert {"TEXT&COMMAND", "TEXT&~COMMAND"} <= message_filters
                assert "PHOTO|DOCUMENT" in message_filters
            finally:
                await ch.stop()

        _run(go())

    def test_retries_on_failure_then_succeeds(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            mock_app = MagicMock()
            mock_bot = AsyncMock()
            call_count = 0

            async def send_message(**kwargs):
                nonlocal call_count
                call_count += 1
                if call_count < 3:
                    raise ConnectionError("network error")
                result = MagicMock()
                result.message_id = 999
                return result

            mock_bot.send_message = send_message
            mock_app.bot = mock_bot
            ch._application = mock_app

            msg = OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="hello")
            await ch.send(msg)
            assert call_count == 3

        _run(go())

    def test_raises_after_all_retries_exhausted(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            mock_app = MagicMock()
            mock_bot = AsyncMock()
            mock_bot.send_message = AsyncMock(side_effect=ConnectionError("fail"))
            mock_app.bot = mock_bot
            ch._application = mock_app

            msg = OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="hello")
            with pytest.raises(ConnectionError):
                await ch.send(msg)

            assert mock_bot.send_message.call_count == 3

        _run(go())

    def test_raises_runtime_error_when_no_attempts_configured(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._application = MagicMock()

            msg = OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="hello")
            with pytest.raises(RuntimeError, match="without an exception"):
                await ch.send(msg, _max_retries=0)

        _run(go())


class TestFeishuSendRetry:
    def test_raises_runtime_error_when_no_attempts_configured(self):
        from app.channels.feishu import FeishuChannel

        async def go():
            bus = MessageBus()
            ch = FeishuChannel(bus=bus, config={"app_id": "id", "app_secret": "secret"})
            ch._api_client = MagicMock()

            msg = OutboundMessage(channel_name="feishu", chat_id="chat", thread_id="t1", text="hello")
            with pytest.raises(RuntimeError, match="without an exception"):
                await ch.send(msg, _max_retries=0)

        _run(go())


# ---------------------------------------------------------------------------
# Telegram private-chat thread context tests
# ---------------------------------------------------------------------------


def _make_telegram_update(
    chat_type: str,
    message_id: int,
    *,
    reply_to_message_id: int | None = None,
    text: str | None = "hello",
    caption: str | None = None,
    photo: list[SimpleNamespace] | None = None,
    document: SimpleNamespace | None = None,
):
    """Build a minimal mock telegram Update for testing _on_text / _cmd_generic."""
    update = MagicMock()
    update.effective_chat.type = chat_type
    update.effective_chat.id = 100
    update.effective_user.id = 42
    update.message.text = text
    update.message.caption = caption
    update.message.photo = photo or []
    update.message.document = document
    update.message.message_id = message_id
    if reply_to_message_id is not None:
        reply_msg = MagicMock()
        reply_msg.message_id = reply_to_message_id
        update.message.reply_to_message = reply_msg
    else:
        update.message.reply_to_message = None
    return update


class TestTelegramInboundMessages:
    """Verify Telegram inbound normalization and conversation thread context."""

    def test_private_chat_no_reply_uses_none_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("private", message_id=10)
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id is None

        _run(go())

    def test_photo_caption_uses_largest_size_and_preserves_thread_context(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()
            small = SimpleNamespace(file_id="photo-small", file_unique_id="unique-small", file_size=10, width=90, height=90)
            large = SimpleNamespace(file_id="photo-large", file_unique_id="unique-large", file_size=200, width=800, height=600)
            update = _make_telegram_update(
                "group",
                message_id=40,
                reply_to_message_id=15,
                text=None,
                caption="  Describe this image  ",
                # Do not rely on Telegram returning PhotoSize objects in order.
                photo=[large, small],
            )

            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == "Describe this image"
            assert msg.topic_id == "15"
            assert msg.thread_ts == "40"
            assert len(msg.files) == 1
            assert msg.files[0] == {
                "type": "image",
                "file_id": "photo-large",
                "file_unique_id": "unique-large",
                "filename": "telegram-photo-40.jpg",
                "mime_type": "image/jpeg",
                "size": 200,
            }

        _run(go())

    def test_document_without_caption_still_publishes_an_inbound_turn(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()
            document = SimpleNamespace(
                file_id="document-id",
                file_unique_id="document-unique",
                file_name="../report.pdf",
                mime_type="application/pdf",
                file_size=1234,
            )
            update = _make_telegram_update("private", message_id=41, text=None, document=document)

            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == ""
            assert msg.topic_id is None
            assert msg.files == [
                {
                    "type": "file",
                    "file_id": "document-id",
                    "file_unique_id": "document-unique",
                    "filename": "report.pdf",
                    "mime_type": "application/pdf",
                    "size": 1234,
                }
            ]

        _run(go())

    def test_photo_without_caption_still_publishes_an_inbound_turn(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()
            photo = SimpleNamespace(file_id="photo-id", file_unique_id="photo-unique", file_size=25)
            update = _make_telegram_update("private", message_id=42, text=None, photo=[photo])

            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == ""
            assert msg.files[0]["filename"] == "telegram-photo-42.jpg"
            assert msg.files[0]["file_id"] == "photo-id"

        _run(go())

    def test_document_caption_is_preserved_and_missing_filename_gets_safe_fallback(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()
            document = SimpleNamespace(
                file_id="document-id",
                file_unique_id="document-unique",
                file_name=None,
                mime_type="text/plain",
                file_size=12,
            )
            update = _make_telegram_update("private", message_id=43, text=None, caption="  Review this  ", document=document)

            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == "Review this"
            assert msg.files[0]["filename"] == "telegram-document-43.bin"

        _run(go())

    def test_document_staging_filename_gets_visible_safe_fallback(self):
        from app.channels.telegram import TelegramChannel

        document = SimpleNamespace(
            file_id="document-id",
            file_unique_id="document-unique",
            file_name=".upload-hidden.part",
            mime_type="application/pdf",
            file_size=12,
        )
        update = _make_telegram_update("private", message_id=44, text=None, document=document)

        files = TelegramChannel._extract_inbound_files(update.message)

        assert files[0]["filename"] == "telegram-document-44.bin"

    def test_receive_file_downloads_bytes_without_retaining_telegram_file_id(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            downloaded = bytearray(b"data")
            telegram_file = SimpleNamespace(file_size=4, download_as_bytearray=AsyncMock(return_value=downloaded))
            bot = SimpleNamespace(get_file=AsyncMock(return_value=telegram_file))
            ch._download_bot = bot
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="caption",
                files=[
                    {
                        "type": "file",
                        "file_id": "document-id",
                        "file_unique_id": "document-unique",
                        "filename": "report.pdf",
                        "mime_type": "application/pdf",
                        "size": 4,
                    }
                ],
            )

            result = await ch.receive_file(msg, "thread-1")

            bot.get_file.assert_awaited_once_with("document-id")
            telegram_file.download_as_bytearray.assert_awaited_once_with()
            assert result.text == "caption"
            assert result.files[0]["_content"] is downloaded
            assert result.files == [
                {
                    "type": "file",
                    "filename": "report.pdf",
                    "mime_type": "application/pdf",
                    "size": 4,
                    "_content": b"data",
                }
            ]

        _run(go())

    def test_receive_file_marshals_ptb_download_to_telegram_event_loop(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)

                class LoopBoundFile:
                    file_size = 4

                    async def download_as_bytearray(self):
                        assert asyncio.get_running_loop() is telegram_loop
                        return bytearray(b"data")

                class LoopBoundBot:
                    async def get_file(self, file_id):
                        assert asyncio.get_running_loop() is telegram_loop
                        assert file_id == "document-id"
                        return LoopBoundFile()

                ch._tg_loop = telegram_loop
                ch._download_bot = LoopBoundBot()
                msg = InboundMessage(
                    channel_name="telegram",
                    chat_id="100",
                    user_id="42",
                    text="caption",
                    files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 4}],
                )
                result = await ch.receive_file(msg, "thread-1")
            finally:
                telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

            assert result.files[0]["_content"] == b"data"

        _run(go())

    def test_stop_cancels_and_drains_an_inflight_receive_download(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()
            download_started = threading.Event()
            download_cancelled = threading.Event()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            class SlowTelegramFile:
                file_size = 4

                async def download_as_bytearray(self):
                    download_started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        download_cancelled.set()

            class LoopBoundBot:
                async def get_file(self, file_id):
                    assert asyncio.get_running_loop() is telegram_loop
                    assert file_id == "document-id"
                    return SlowTelegramFile()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop
                ch._thread = loop_thread
                ch._running = True
                ch._download_bot = LoopBoundBot()
                msg = InboundMessage(
                    channel_name="telegram",
                    chat_id="100",
                    user_id="42",
                    text="caption",
                    files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 4}],
                )
                receive_task = asyncio.create_task(ch.receive_file(msg, "thread-1"))
                assert await asyncio.to_thread(download_started.wait, 10)

                await ch.stop()

                with pytest.raises(asyncio.CancelledError):
                    await receive_task
                assert download_cancelled.is_set()
                assert not ch._tg_bridge_tasks
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    @pytest.mark.parametrize("owner_loop", ["missing", "stopped", "closed"])
    def test_stop_releases_abandoned_cleanup_generation(self, caplog, owner_loop):
        from app.channels.telegram import TelegramChannel

        async def go():
            ch = TelegramChannel(bus=MessageBus(), config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop() if owner_loop != "missing" else None
            if owner_loop == "closed":
                telegram_loop.close()
            cleanup_future: Future[None] = Future()
            ch._tg_loop = telegram_loop
            ch._shutdown_resources_future = cleanup_future
            ch._download_bot = SimpleNamespace(shutdown=AsyncMock())
            try:
                with caplog.at_level(logging.WARNING, logger="app.channels.telegram"):
                    await ch.stop()
                    await ch.stop()

                assert ch._shutdown_resources_future is None
                assert caplog.text.count("Telegram loop stopped before its resource cleanup finished") == 1
                # Dropping an abandoned generation is not evidence that its
                # loop-owned clients were closed, nor a reason to cancel it.
                ch._download_bot.shutdown.assert_not_awaited()
                assert not cleanup_future.done()
            finally:
                if telegram_loop is not None and not telegram_loop.is_closed():
                    telegram_loop.close()

        _run(go())

    def test_stop_abandons_only_the_matching_cleanup_generation(self, monkeypatch):
        from app.channels import telegram as telegram_module

        async def go():
            ch = telegram_module.TelegramChannel(bus=MessageBus(), config={"bot_token": "test-token"})
            abandoned: Future[None] = Future()
            replacement: Future[None] = Future()
            ch._shutdown_resources_future = abandoned

            def replace_generation_before_release(*args, **kwargs):
                with ch._shutdown_resources_lock:
                    ch._shutdown_resources_future = replacement

            monkeypatch.setattr(telegram_module.logger, "warning", replace_generation_before_release)
            await ch.stop()

            assert ch._shutdown_resources_future is replacement
            assert not abandoned.done()
            assert not replacement.done()

        _run(go())

    def test_cancelled_stop_keeps_owned_cleanup_and_retry_converges(self):
        """A cancelled stop must not cancel the cleanup the Telegram loop owns."""
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()
            cleanup_started = threading.Event()
            cleanup_finished = threading.Event()
            release_cleanup = threading.Event()
            shutdown_calls = 0

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            class DownloadBot:
                async def shutdown(self):
                    nonlocal shutdown_calls
                    shutdown_calls += 1
                    cleanup_started.set()
                    await asyncio.to_thread(release_cleanup.wait)
                    cleanup_finished.set()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop
                ch._thread = loop_thread
                ch._running = True
                ch._application = SimpleNamespace(bot=SimpleNamespace(shutdown=AsyncMock()), updater=SimpleNamespace(running=False), running=False, shutdown=AsyncMock())
                ch._download_bot = DownloadBot()

                stop_task = asyncio.create_task(ch.stop())
                assert await asyncio.to_thread(cleanup_started.wait, 10)
                stop_task.cancel()

                with pytest.raises(asyncio.CancelledError):
                    await stop_task

                # Cancellation reached the caller only: the loop and the cleanup
                # it owns stay with the channel so a retry can finish them.
                assert not cleanup_finished.is_set()
                assert telegram_loop.is_running()
                assert loop_thread.is_alive()
                assert ch._thread is loop_thread
                assert ch._application is not None
                assert ch._download_bot is not None

                release_cleanup.set()
                assert await asyncio.to_thread(cleanup_finished.wait, 10)
                await ch.stop()

                assert shutdown_calls == 1
                assert ch._download_bot is None
                assert ch._thread is None
                assert ch._application is None
                assert not loop_thread.is_alive()
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_concurrent_stops_share_one_telegram_cleanup_generation(self):
        """Concurrent stops must not schedule a second Telegram-loop cleanup."""
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()
            cleanup_started = threading.Event()
            cleanup_finished = threading.Event()
            release_cleanup = threading.Event()
            shutdown_calls = 0

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            class DownloadBot:
                async def shutdown(self):
                    nonlocal shutdown_calls
                    shutdown_calls += 1
                    cleanup_started.set()
                    await asyncio.to_thread(release_cleanup.wait)
                    cleanup_finished.set()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop
                ch._thread = loop_thread
                ch._running = True
                ch._application = SimpleNamespace(bot=SimpleNamespace(shutdown=AsyncMock()), updater=SimpleNamespace(running=False), running=False, shutdown=AsyncMock())
                ch._download_bot = DownloadBot()

                first = asyncio.create_task(ch.stop())
                assert await asyncio.to_thread(cleanup_started.wait, 10)
                second = asyncio.create_task(ch.stop())
                await asyncio.sleep(0.05)

                assert not first.done()
                assert not second.done()

                release_cleanup.set()
                await asyncio.gather(first, second)

                assert shutdown_calls == 1
                assert await asyncio.to_thread(cleanup_finished.wait, 10)
                assert ch._download_bot is None
                assert ch._thread is None
                assert ch._application is None
                assert not loop_thread.is_alive()
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_shutdown_timeout_keeps_download_bot_cleanup_running(self, monkeypatch):
        """The Gateway deadline must not cancel Telegram-loop-owned Bot cleanup."""
        from app.channels import telegram as telegram_module
        from app.channels.base import ChannelStopTimeout

        async def go():
            bus = MessageBus()
            ch = telegram_module.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()
            cleanup_started = threading.Event()
            cleanup_finished = threading.Event()
            release_cleanup = threading.Event()
            shutdown_calls = 0

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            class DownloadBot:
                async def shutdown(self):
                    nonlocal shutdown_calls
                    shutdown_calls += 1
                    cleanup_started.set()
                    await asyncio.to_thread(release_cleanup.wait)
                    cleanup_finished.set()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop
                ch._thread = loop_thread
                ch._running = True
                ch._application = SimpleNamespace(bot=SimpleNamespace(shutdown=AsyncMock()), updater=SimpleNamespace(running=False), running=False, shutdown=AsyncMock())
                ch._download_bot = DownloadBot()
                monkeypatch.setattr(telegram_module, "TELEGRAM_SHUTDOWN_TIMEOUT_SECONDS", 0.01)

                with pytest.raises(ChannelStopTimeout, match="Telegram loop cleanup is still running"):
                    await ch.stop()

                # The deadline interrupted the wait, not the cleanup: the loop
                # still owns the unfinished download Bot shutdown.
                assert await asyncio.to_thread(cleanup_started.wait, 10)
                assert not cleanup_finished.is_set()
                assert telegram_loop.is_running()
                assert loop_thread.is_alive()
                assert ch._thread is loop_thread
                assert ch._application is not None
                assert ch._download_bot is not None

                release_cleanup.set()
                assert await asyncio.to_thread(cleanup_finished.wait, 10)

                # A retried stop joins that same cleanup and only then tears the
                # channel down.
                monkeypatch.setattr(telegram_module, "TELEGRAM_SHUTDOWN_TIMEOUT_SECONDS", 5.0)
                await ch.stop()

                assert shutdown_calls == 1
                assert ch._download_bot is None
                assert ch._thread is None
                assert ch._application is None
                assert not telegram_loop.is_running()
                assert not loop_thread.is_alive()
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_receive_file_does_not_reuse_ptb_client_after_telegram_loop_stops(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            stopped_loop = asyncio.new_event_loop()
            bot = SimpleNamespace(get_file=AsyncMock())
            ch._tg_loop = stopped_loop
            ch._download_bot = bot
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="caption",
                files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 4}],
            )

            try:
                result = await ch.receive_file(msg, "thread-1")
            finally:
                stopped_loop.close()

            bot.get_file.assert_not_awaited()
            assert result.files == []
            assert result.text.startswith("caption")
            assert "report.pdf" in result.text

        _run(go())

    def test_receive_file_rejects_declared_oversize_before_download(self):
        from app.channels.telegram import TELEGRAM_MAX_INBOUND_FILE_BYTES, TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            bot = SimpleNamespace(get_file=AsyncMock())
            ch._download_bot = bot
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="",
                files=[
                    {
                        "type": "file",
                        "file_id": "too-large",
                        "filename": "archive.zip",
                        "mime_type": "application/zip",
                        "size": TELEGRAM_MAX_INBOUND_FILE_BYTES + 1,
                    }
                ],
            )

            result = await ch.receive_file(msg, "thread-1")

            bot.get_file.assert_not_called()
            assert result.files == []
            assert "archive.zip" in result.text
            assert "20 MB" in result.text

        _run(go())

    def test_receive_file_rejects_download_larger_than_reported(self, monkeypatch):
        from app.channels import telegram

        async def go():
            monkeypatch.setattr(telegram, "TELEGRAM_MAX_INBOUND_FILE_BYTES", 3)
            bus = MessageBus()
            ch = telegram.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_file = SimpleNamespace(file_size=2, download_as_bytearray=AsyncMock(return_value=bytearray(b"four")))
            ch._download_bot = SimpleNamespace(get_file=AsyncMock(return_value=telegram_file))
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="caption",
                files=[{"type": "image", "file_id": "photo-id", "filename": "photo.jpg", "mime_type": "image/jpeg", "size": 2}],
            )

            result = await ch.receive_file(msg, "thread-1")

            assert result.files == []
            assert result.text.startswith("caption")
            assert "photo.jpg" in result.text

        _run(go())

    def test_receive_file_rejects_resolved_oversize_before_downloading(self, monkeypatch):
        from app.channels import telegram

        async def go():
            monkeypatch.setattr(telegram, "TELEGRAM_MAX_INBOUND_FILE_BYTES", 3)
            bus = MessageBus()
            ch = telegram.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            download = AsyncMock(return_value=bytearray(b"four"))
            telegram_file = SimpleNamespace(file_size=4, download_as_bytearray=download)
            ch._download_bot = SimpleNamespace(get_file=AsyncMock(return_value=telegram_file))
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="",
                files=[{"type": "file", "file_id": "file-id", "filename": "large.bin", "size": 2}],
            )

            result = await ch.receive_file(msg, "thread-1")

            download.assert_not_awaited()
            assert result.files == []
            assert "large.bin" in result.text

        _run(go())

    def test_receive_file_accepts_exact_download_limit(self, monkeypatch):
        from app.channels import telegram

        async def go():
            monkeypatch.setattr(telegram, "TELEGRAM_MAX_INBOUND_FILE_BYTES", 4)
            bus = MessageBus()
            ch = telegram.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_file = SimpleNamespace(file_size=4, download_as_bytearray=AsyncMock(return_value=bytearray(b"four")))
            ch._download_bot = SimpleNamespace(get_file=AsyncMock(return_value=telegram_file))
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="",
                files=[{"type": "file", "file_id": "file-id", "filename": "exact.bin", "size": 4}],
            )

            result = await ch.receive_file(msg, "thread-1")

            assert result.files[0]["_content"] == b"four"
            assert result.files[0]["size"] == 4

        _run(go())

    def test_receive_file_download_failure_keeps_caption_and_drops_attachment(self, caplog):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._download_bot = SimpleNamespace(get_file=AsyncMock(side_effect=RuntimeError("GET https://api.telegram.org/bottest-token/getFile failed")))
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="Summarize this",
                files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "mime_type": "application/pdf", "size": 10}],
            )

            with caplog.at_level(logging.ERROR):
                result = await ch.receive_file(msg, "thread-1")

            assert result.files == []
            assert result.text.startswith("Summarize this")
            assert "report.pdf" in result.text
            assert "test-token" not in caplog.text

        _run(go())

    def test_private_chat_slash_skill_text_routes_as_chat(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("private", message_id=12, text="/data-analysis analyze uploads/foo.csv")
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == "/data-analysis analyze uploads/foo.csv"
            assert msg.msg_type == InboundMessageType.CHAT
            assert msg.topic_id is None

        _run(go())

    def test_slash_skill_addressed_to_telegram_bot_strips_username(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update(
                "group",
                message_id=13,
                text="/data-analysis@DeerFlowBot analyze uploads/foo.csv",
            )
            context = SimpleNamespace(bot=SimpleNamespace(username="DeerFlowBot"))
            await ch._on_text(update, context)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == "/data-analysis analyze uploads/foo.csv"
            assert msg.msg_type == InboundMessageType.CHAT
            assert msg.topic_id == "13"

        _run(go())

    def test_private_chat_with_reply_still_uses_none_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("private", message_id=11, reply_to_message_id=5)
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id is None

        _run(go())

    def test_group_chat_no_reply_uses_msg_id_as_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("group", message_id=20)
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id == "20"

        _run(go())

    def test_group_chat_reply_uses_reply_msg_id_as_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("group", message_id=21, reply_to_message_id=15)
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id == "15"

        _run(go())

    def test_supergroup_chat_uses_msg_id_as_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("supergroup", message_id=25)
            await ch._on_text(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id == "25"

        _run(go())

    def test_cmd_generic_private_chat_uses_none_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("private", message_id=30, text="/new")
            await ch._cmd_generic(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id is None
            assert msg.msg_type == InboundMessageType.COMMAND

        _run(go())

    def test_cmd_generic_group_chat_uses_msg_id_as_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("group", message_id=31, text="/status")
            await ch._cmd_generic(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id == "31"
            assert msg.msg_type == InboundMessageType.COMMAND

        _run(go())

    def test_cmd_generic_group_chat_reply_uses_reply_msg_id_as_topic(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("group", message_id=32, reply_to_message_id=20, text="/status")
            await ch._cmd_generic(update, None)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.topic_id == "20"
            assert msg.msg_type == InboundMessageType.COMMAND

        _run(go())

    def test_cmd_generic_strips_addressed_telegram_bot_username(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            ch._main_loop = asyncio.get_running_loop()

            update = _make_telegram_update("group", message_id=33, text="/status@DeerFlowBot")
            context = SimpleNamespace(bot=SimpleNamespace(username="DeerFlowBot"))
            await ch._cmd_generic(update, context)

            msg = await asyncio.wait_for(bus.get_inbound(), timeout=2)
            assert msg.text == "/status"
            assert msg.topic_id == "33"
            assert msg.msg_type == InboundMessageType.COMMAND

        _run(go())

    def test_get_download_bot_returns_none_without_telegram_loop(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            assert ch._tg_loop is None

            result = await ch._get_download_bot()

            assert result is None
            assert ch._download_bot is None

        _run(go())

    def test_get_download_bot_creates_loop_bound_bot_and_caches_it(self):
        from app.channels import telegram as telegram_module

        async def go():
            bus = MessageBus()
            ch = telegram_module.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop

                created_tokens: list[str] = []
                init_loops: list[asyncio.AbstractEventLoop] = []

                class FakeBot:
                    def __init__(self, token: str) -> None:
                        created_tokens.append(token)

                    async def initialize(self) -> None:
                        init_loops.append(asyncio.get_running_loop())

                with patch("telegram.Bot", FakeBot):
                    first = await ch._get_download_bot()
                    second = await ch._get_download_bot()

                # One Bot, built with the configured token and initialized on the
                # Telegram loop; the second call reuses the cached instance.
                assert first is second
                assert first is ch._download_bot
                assert created_tokens == ["test-token"]
                assert init_loops == [telegram_loop]
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_receive_file_uses_download_bot_not_application_bot(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            # The Application's Bot is main-loop-bound; the download must never
            # route through it.
            app_bot = SimpleNamespace(get_file=AsyncMock())
            download_bot = SimpleNamespace(
                get_file=AsyncMock(
                    return_value=SimpleNamespace(
                        file_size=2,
                        download_as_bytearray=AsyncMock(return_value=bytearray(b"data")),
                    )
                )
            )
            ch._application = SimpleNamespace(bot=app_bot)
            ch._download_bot = download_bot
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="caption",
                files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 2}],
            )

            result = await ch.receive_file(msg, "thread-1")

            download_bot.get_file.assert_awaited_once_with("document-id")
            app_bot.get_file.assert_not_awaited()
            assert result.files[0]["_content"] == b"data"

        _run(go())

    def test_stop_shuts_down_download_bot_on_telegram_loop(self):
        """Regression: stop() must close the download Bot's HTTPX clients.

        python-telegram-bot 22.7 has no ``Bot.session``; the old code called
        ``bot.session.close()`` (always an AttributeError, suppressed), leaving
        both request clients open. shutdown() now runs on the Telegram loop.
        Uses the real Bot so the client-close assertion is meaningful.
        """
        import httpx
        from telegram import Bot
        from telegram.request import HTTPXRequest

        from app.channels.telegram import TelegramChannel

        def ok_get_me(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}})

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop
                ch._thread = loop_thread
                ch._running = True

                # A real, initialized Bot (offline via MockTransport) whose
                # HTTPX clients are bound to the Telegram loop; both open.
                real_bot = Bot(token="test-token", request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(ok_get_me)}))
                await ch._run_on_telegram_loop(real_bot.initialize())
                ch._download_bot = real_bot
                assert real_bot._request[0]._client.is_closed is False
                assert real_bot._request[1]._client.is_closed is False

                await ch.stop()

                # Shut down on the Telegram loop (before it stops): both HTTPX
                # clients are closed and the reference is cleared.
                assert ch._download_bot is None
                assert real_bot._request[0]._client.is_closed is True
                assert real_bot._request[1]._client.is_closed is True
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_get_download_bot_cleans_up_on_init_failure(self):
        """A bot whose getMe fails is never cached and its clients are closed."""
        import httpx
        from telegram import Bot
        from telegram.error import TimedOut
        from telegram.request import HTTPXRequest

        from app.channels import telegram as telegram_module

        async def go():
            bus = MessageBus()
            ch = telegram_module.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop

                def timeout_handler(request: httpx.Request) -> httpx.Response:
                    raise httpx.ReadTimeout("read timed out")

                real_bot = Bot(token="test-token", request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(timeout_handler)}))

                with patch("telegram.Bot", lambda token: real_bot):
                    with pytest.raises(TimedOut):
                        await ch._get_download_bot()

                # A bot that failed to initialize is never cached, and its
                # partially-open HTTPX clients are closed.
                assert ch._download_bot is None
                assert real_bot._request[0]._client.is_closed is True
                assert real_bot._request[1]._client.is_closed is True
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_receive_file_init_timeout_does_not_abort_message(self):
        """A first-time getMe timeout is contained to one attachment.

        The old code awaited _get_download_bot() outside the per-attachment
        handler, so a TimedOut escaped receive_file() and the manager aborted
        the whole message. Now the caption is preserved and only the
        attachment is reported unavailable.
        """
        import httpx
        from telegram import Bot
        from telegram.request import HTTPXRequest

        from app.channels import telegram as telegram_module

        async def go():
            bus = MessageBus()
            ch = telegram_module.TelegramChannel(bus=bus, config={"bot_token": "test-token"})
            telegram_loop = asyncio.new_event_loop()
            loop_started: Future[None] = Future()

            def run_telegram_loop():
                asyncio.set_event_loop(telegram_loop)
                telegram_loop.call_soon(loop_started.set_result, None)
                telegram_loop.run_forever()

            loop_thread = threading.Thread(target=run_telegram_loop, daemon=True)
            loop_thread.start()
            try:
                loop_started.result(timeout=2)
                ch._tg_loop = telegram_loop

                def timeout_handler(request: httpx.Request) -> httpx.Response:
                    raise httpx.ReadTimeout("read timed out")

                real_bot = Bot(token="test-token", request=HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(timeout_handler)}))
                msg = InboundMessage(
                    channel_name="telegram",
                    chat_id="100",
                    user_id="42",
                    text="caption",
                    files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 10}],
                )

                with patch("telegram.Bot", lambda token: real_bot):
                    result = await ch.receive_file(msg, "thread-1")

                # No exception escapes; the caption survives and the attachment
                # is reported unavailable.
                assert result.files == []
                assert result.text.startswith("caption")
                assert "report.pdf" in result.text
                assert "download failed" in result.text
                # And the partially-initialized bot was cleaned up, not cached.
                assert ch._download_bot is None
                assert real_bot._request[1]._client.is_closed is True
            finally:
                if telegram_loop.is_running():
                    telegram_loop.call_soon_threadsafe(telegram_loop.stop)
                await asyncio.to_thread(loop_thread.join, 2)
                if loop_thread.is_alive():
                    pytest.fail("Telegram test event loop did not stop")
                telegram_loop.close()

        _run(go())

    def test_receive_file_download_failure_logs_cause_chain_without_token(self, caplog):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            def boom(file_id: str) -> None:
                raise RuntimeError("download aborted") from ConnectionResetError("GET https://api.telegram.org/file/bottest-token/ABC123/photo.jpg")

            ch._download_bot = SimpleNamespace(get_file=AsyncMock(side_effect=boom))
            msg = InboundMessage(
                channel_name="telegram",
                chat_id="100",
                user_id="42",
                text="caption",
                files=[{"type": "file", "file_id": "document-id", "filename": "report.pdf", "size": 10}],
            )

            with caplog.at_level(logging.ERROR):
                result = await ch.receive_file(msg, "thread-1")

            assert result.files == []
            assert "report.pdf" in result.text
            # The cause chain is surfaced for diagnosis...
            assert "caused_by=" in caplog.text
            assert "ConnectionResetError" in caplog.text
            # ...with the token-bearing Bot API file URL masked (host kept for
            # diagnosis; the exact redaction marker varies by which pass handled
            # it — our own vs the global UrlRedactionFilter).
            assert "api.telegram.org" in caplog.text
            assert "ABC123" not in caplog.text
            assert "test-token" not in caplog.text

        _run(go())

    def test_describe_download_cause_redacts_bot_api_urls(self):
        """Both Bot API URL forms carry the token; neither may publish it.

        PTB builds the file download URL as ``/file/bot<token>/…`` and the
        method URLs (getMe, getFile) as ``/bot<token>/<method>`` — the token is
        in the path in every form. The helper redacts the configured token and
        collapses any remaining Bot API URL so a chained HTTP exception cannot
        leak it, while keeping the method name for diagnosis.
        """
        from app.channels.telegram import TelegramChannel

        ch = TelegramChannel(bus=MessageBus(), config={"bot_token": "test-token"})

        def with_cause(cause: BaseException) -> BaseException:
            exc = RuntimeError("x")
            exc.__cause__ = cause
            return exc

        file_exc = with_cause(ConnectionResetError("GET https://api.telegram.org/file/bottest-token/ABC123/photo.jpg"))
        getme_exc = with_cause(ConnectionResetError("GET https://api.telegram.org/bottest-token/getMe"))
        getfile_exc = with_cause(ConnectionResetError("GET https://api.telegram.org/bottest-token/getFile"))

        for exc in (file_exc, getme_exc, getfile_exc):
            cause = ch._describe_download_cause(exc)
            assert "test-token" not in cause
            assert "bottest-token" not in cause

        # The file URL is fully collapsed; the method URLs keep their method
        # name for diagnosis with the token redacted.
        assert "api.telegram.org/file/[redacted]" in ch._describe_download_cause(file_exc)
        assert "bot[redacted]/getMe" in ch._describe_download_cause(getme_exc)
        assert "bot[redacted]/getFile" in ch._describe_download_cause(getfile_exc)

        # A cause with no URL passes through untouched.
        assert ch._describe_download_cause(with_cause(TimeoutError("read timed out"))) == " caused_by=TimeoutError:read timed out"


class TestTelegramProcessingOrder:
    """Ensure 'working on it...' is sent before inbound is published."""

    def test_running_reply_sent_before_publish(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            ch._main_loop = asyncio.get_running_loop()

            order = []

            async def mock_send_running_reply(chat_id, msg_id):
                order.append("running_reply")

            async def mock_publish_inbound(inbound):
                order.append("publish_inbound")

            ch._send_running_reply = mock_send_running_reply
            ch.bus.publish_inbound = mock_publish_inbound

            await ch._process_incoming_with_reply(chat_id="chat1", msg_id=123, inbound=InboundMessage(channel_name="telegram", chat_id="chat1", user_id="user1", text="hello"))

            assert order == ["running_reply", "publish_inbound"]

        _run(go())


# ---------------------------------------------------------------------------
# Slack markdown-to-mrkdwn conversion tests (via markdown_to_mrkdwn library)
# ---------------------------------------------------------------------------


class TestSlackMarkdownConversion:
    """Verify that the SlackChannel.send() path applies mrkdwn conversion."""

    def test_bold_converted(self):
        from app.channels.slack import _slack_md_converter

        result = _slack_md_converter.convert("this is **bold** text")
        assert "*bold*" in result
        assert "**" not in result

    def test_link_converted(self):
        from app.channels.slack import _slack_md_converter

        result = _slack_md_converter.convert("[click](https://example.com)")
        assert "<https://example.com|click>" in result

    def test_heading_converted(self):
        from app.channels.slack import _slack_md_converter

        result = _slack_md_converter.convert("# Title")
        assert "*Title*" in result
        assert "#" not in result

    def test_converter_passes_reserved_characters_through_unchanged(self):
        # The library itself never escapes Slack's reserved characters -- this
        # pins that assumption so SlackChannel.send() knows it must do so itself.
        from app.channels.slack import _slack_md_converter

        result = _slack_md_converter.convert("if a < b && b > c:")
        assert result == "if a < b && b > c:"


# ---------------------------------------------------------------------------
# Slack outbound text escaping tests (Slack's &/</> HTML-entity requirement)
#
# Slack requires callers to replace &, <, and > with their HTML entity
# equivalents before sending message text, because an unescaped `<...>`
# triggers Slack's own mention/link syntax (e.g. `<@USERID>`,
# `<http://url|label>`). See:
# https://api.slack.com/reference/surfaces/formatting#escaping
# ---------------------------------------------------------------------------


class TestSlackTextEscaping:
    @staticmethod
    def _sent_text(text: str) -> str:
        """Send *text* through SlackChannel.send() and return the resulting
        Slack API ``text`` kwarg, without actually hitting the network."""
        from app.channels.slack import SlackChannel

        captured: dict[str, object] = {}

        async def go():
            bus = MessageBus()
            ch = SlackChannel(bus=bus, config={"bot_token": "xoxb-test", "app_token": "xapp-test"})

            mock_web = MagicMock()

            def post_message(**kwargs):
                captured.update(kwargs)
                return MagicMock()

            mock_web.chat_postMessage = post_message
            ch._web_client = mock_web

            msg = OutboundMessage(channel_name="slack", chat_id="C123", thread_id="t1", text=text)
            await ch.send(msg)

        _run(go())
        return captured["text"]

    def test_raw_angle_brackets_and_ampersand_are_escaped(self):
        # Realistic technical/code content containing all three reserved
        # characters must arrive escaped, so Slack renders it as literal text
        # instead of attempting to parse a broken mention/link.
        sent = self._sent_text("if a < b && b > c:")
        assert sent == "if a &lt; b &amp;&amp; b &gt; c:"
        assert "<" not in sent
        assert ">" not in sent

    def test_bot_mention_syntax_is_neutralized_not_interpreted(self):
        # Raw text that happens to look like a mention must not survive as
        # live `<@...>` syntax -- Slack would otherwise try to resolve it.
        sent = self._sent_text("please ask <@U12345> for review")
        assert sent == "please ask &lt;@U12345&gt; for review"

    def test_real_markdown_link_still_converts_without_double_escaping(self):
        # Critical non-regression case: escaping must run BEFORE mrkdwn
        # conversion, not after. The converter's own generated `<url|label>`
        # syntax for a real markdown link must survive untouched -- if
        # escaping ran after conversion instead, this would corrupt into
        # `&lt;url|label&gt;` and Slack would render a dead link.
        sent = self._sent_text("See [DeerFlow docs](https://example.com/docs) for more.")
        assert "<https://example.com/docs|DeerFlow docs>" in sent
        assert "&lt;" not in sent
        assert "&gt;" not in sent

    def test_ampersand_in_link_url_is_escaped_before_conversion(self):
        # & must be escaped first (before < and >) so it doesn't double-escape
        # the &amp;/&lt;/&gt; entities being introduced, and a literal '&' in a
        # URL must still come through as &amp; per Slack's escaping rule --
        # even inside the converter's own generated <url|label> syntax.
        sent = self._sent_text("[Search](https://example.com?a=1&b=2)")
        assert "<https://example.com?a=1&amp;b=2|Search>" in sent

    def test_blockquote_marker_at_line_start_is_preserved(self):
        # A ">" at the very start of a line is Slack's own blockquote marker
        # (the mrkdwn converter passes it through unchanged), not part of the
        # <...> mention/link syntax that & and < neutralize. Escaping it would
        # turn a quoted line into visible "&gt;" text instead of a rendered
        # blockquote.
        sent = self._sent_text("> quoted text")
        assert sent == "> quoted text"

    def test_blockquote_marker_exemption_is_line_start_only(self):
        # The line-start exemption must not widen into "never escape '>'":
        # a "<"/"&" anywhere, and a ">" that is NOT at the start of a line,
        # still escape -- only the leading marker is restored.
        sent = self._sent_text("> a < b & c > d")
        assert sent == "> a &lt; b &amp; c &gt; d"

    def test_blockquote_marker_restored_on_every_line(self):
        # The restoration must apply per-line (re.MULTILINE), not just once
        # at the start of the whole string.
        sent = self._sent_text("intro\n> first quote\nmiddle\n> second quote")
        assert sent == "intro\n> first quote\nmiddle\n> second quote"


# ---------------------------------------------------------------------------
# Telegram streaming tests
# ---------------------------------------------------------------------------


class TestTelegramStreaming:
    @staticmethod
    def _make_channel_with_bot():
        from app.channels.telegram import TelegramChannel

        bus = MessageBus()
        ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

        mock_app = MagicMock()
        bot = SimpleNamespace()
        bot.sent = []
        bot.edited = []
        bot.rich = []
        bot.next_message_id = 100

        async def send_message(**kwargs):
            bot.sent.append(kwargs)
            result = MagicMock()
            result.message_id = bot.next_message_id
            bot.next_message_id += 1
            return result

        async def edit_message_text(**kwargs):
            bot.edited.append(kwargs)
            result = MagicMock()
            result.message_id = kwargs["message_id"]
            return result

        async def do_api_request(endpoint, api_kwargs):
            bot.rich.append((endpoint, api_kwargs))
            result = {"message_id": bot.next_message_id}
            bot.next_message_id += 1
            return result

        bot.send_message = send_message
        bot.edit_message_text = edit_message_text
        bot.do_api_request = do_api_request
        mock_app.bot = bot
        ch._application = mock_app
        return ch, bot

    def test_stream_updates_edit_placeholder_in_place(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            placeholder_id = ch._stream_messages["12345:42"]["message_id"]

            update1 = OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Hello", is_final=False, thread_ts="42")
            await ch.send(update1)

            clock["now"] += 2.0
            update2 = OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Hello world", is_final=False, thread_ts="42")
            await ch.send(update2)

            assert len(bot.sent) == 1  # only the placeholder
            assert [e["message_id"] for e in bot.edited] == [placeholder_id, placeholder_id]
            assert [e["text"] for e in bot.edited] == ["Hello", "Hello world"]

        _run(go())

    def test_stream_updates_throttled_within_interval(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="a", is_final=False, thread_ts="42"))
            clock["now"] += 0.3  # within 1s window -> dropped
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="ab", is_final=False, thread_ts="42"))
            clock["now"] += 1.0  # past window -> edited
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="abc", is_final=False, thread_ts="42"))

            assert [e["text"] for e in bot.edited] == ["a", "abc"]

        _run(go())

    def test_stream_updates_in_group_chat_use_wider_throttle(self, monkeypatch):
        """Telegram groups (negative chat_id) are capped at 20 messages/minute,
        so group-chat stream edits throttle at 3s instead of 1s."""

        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("-100123", 42)

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="-100123", thread_id="t1", text="a", is_final=False, thread_ts="42"))
            clock["now"] += 1.2  # past the 1s private window, within the 3s group window -> dropped
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="-100123", thread_id="t1", text="ab", is_final=False, thread_ts="42"))
            clock["now"] += 2.0  # 3.2s since last edit -> edited
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="-100123", thread_id="t1", text="abc", is_final=False, thread_ts="42"))

            assert [e["text"] for e in bot.edited] == ["a", "abc"]

        _run(go())

    def test_stream_update_without_placeholder_sends_new_message(self):
        async def go():
            ch, bot = self._make_channel_with_bot()

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Hi", is_final=False, thread_ts="42"))

            assert len(bot.sent) == 1
            assert bot.sent[0]["text"] == "Hi"
            # Threads under the user's message that started this turn
            assert bot.sent[0]["reply_to_message_id"] == 42
            assert ch._stream_messages["12345:42"]["message_id"] == 100

        _run(go())

    def test_stream_edit_fallback_message_threads_under_user_message(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)

            async def edit_gone(**kwargs):
                raise Exception("Bad Request: message to edit not found")

            bot.edit_message_text = edit_gone
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Hi", is_final=False, thread_ts="42"))

            # Fallback message threads under the user's message and becomes the new stream target
            assert bot.sent[1]["text"] == "Hi"
            assert bot.sent[1]["reply_to_message_id"] == 42
            assert ch._stream_messages["12345:42"]["message_id"] == 101

        _run(go())

    def test_stream_message_registry_is_bounded(self):
        from app.channels.telegram import MAX_TRACKED_STREAM_MESSAGES

        async def go():
            ch, _bot = self._make_channel_with_bot()

            for i in range(MAX_TRACKED_STREAM_MESSAGES + 1):
                ch._register_stream_message(f"chat:{i}", message_id=i, last_text="x", last_edit_at=0.0)

            assert len(ch._stream_messages) == MAX_TRACKED_STREAM_MESSAGES
            assert "chat:0" not in ch._stream_messages  # oldest evicted
            assert f"chat:{MAX_TRACKED_STREAM_MESSAGES}" in ch._stream_messages

        _run(go())

    def test_stream_update_truncates_long_text(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            long_text = "x" * 5000
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=long_text, is_final=False, thread_ts="42"))

            assert len(bot.edited) == 1
            assert len(bot.edited[0]["text"]) == 4096
            assert bot.edited[0]["text"].endswith("…")

        _run(go())

    def test_stream_update_retry_after_is_dropped(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)

            async def edit_rate_limited(**kwargs):
                exc = Exception("Flood control exceeded")
                exc.retry_after = 5
                raise exc

            bot.edit_message_text = edit_rate_limited
            # Must not raise, must not send a new message
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Hi", is_final=False, thread_ts="42"))
            assert len(bot.sent) == 1  # placeholder only

        _run(go())

    def test_telegram_reports_streaming_support(self):
        from app.channels.catalog import CHANNEL_DEFINITIONS
        from app.channels.telegram import TelegramChannel

        bus = MessageBus()
        ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})
        assert ch.supports_streaming is True
        assert CHANNEL_DEFINITIONS["telegram"].supports_streaming is True

    def test_running_reply_registers_stream_placeholder(self):
        from app.channels.telegram import TelegramChannel

        async def go():
            bus = MessageBus()
            ch = TelegramChannel(bus=bus, config={"bot_token": "test-token"})

            mock_app = MagicMock()
            mock_bot = AsyncMock()
            sent = MagicMock()
            sent.message_id = 777
            mock_bot.send_message = AsyncMock(return_value=sent)
            mock_app.bot = mock_bot
            ch._application = mock_app

            await ch._send_running_reply("12345", 42)

            state = ch._stream_messages["12345:42"]
            assert state["message_id"] == 777
            assert state["last_edit_at"] == 0.0
            assert state["last_text"] == "Working on it..."
            mock_bot.send_message.assert_awaited_once_with(
                chat_id=12345,
                text="Working on it...",
                reply_to_message_id=42,
                allow_sending_without_reply=True,
            )

        _run(go())

    def test_final_message_edits_stream_message_and_clears_state(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            placeholder_id = ch._stream_messages["12345:42"]["message_id"]

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="partial", is_final=False, thread_ts="42"))
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="full answer", is_final=True, thread_ts="42"))

            assert [e["text"] for e in bot.edited] == ["partial", "full answer"]
            assert len(bot.sent) == 1  # placeholder only — final edited, not re-sent
            assert "12345:42" not in ch._stream_messages
            assert ch._last_bot_message["12345"] == placeholder_id

        _run(go())

    def test_final_message_splits_long_text(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            long_text = "a" * 4096 + "b" * 100

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=long_text, is_final=True, thread_ts="42"))

            assert len(bot.edited) == 1
            assert bot.edited[0]["text"] == "a" * 4096
            follow_ups = bot.sent[1:]  # bot.sent[0] is the placeholder
            assert [m["text"] for m in follow_ups] == ["b" * 100]
            # Fake bot assigns ids sequentially: placeholder=100, follow-up chunk=101
            assert ch._last_bot_message["12345"] == 101
            assert "12345:42" not in ch._stream_messages

        _run(go())

    def test_final_message_not_modified_error_is_ignored(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="done", is_final=False, thread_ts="42"))

            async def edit_not_modified(**kwargs):
                raise Exception("Bad Request: message is not modified")

            bot.edit_message_text = edit_not_modified
            # Same text again as final — skipped via the equal-text guard:
            # must not raise, must not send a new message
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="done", is_final=True, thread_ts="42"))

            assert len(bot.sent) == 1  # placeholder only
            assert "12345:42" not in ch._stream_messages

        _run(go())

    def test_final_edit_raising_not_modified_is_swallowed(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            await ch._send_running_reply("12345", 42)
            placeholder_id = ch._stream_messages["12345:42"]["message_id"]

            async def edit_not_modified(**kwargs):
                raise Exception("Bad Request: message is not modified")

            bot.edit_message_text = edit_not_modified
            # Final text differs from last_text, so the edit IS attempted and
            # raises not-modified — must be swallowed, no fallback send.
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="done", is_final=True, thread_ts="42"))

            assert len(bot.sent) == 1  # placeholder only
            assert "12345:42" not in ch._stream_messages
            assert ch._last_bot_message["12345"] == placeholder_id

        _run(go())

    def test_final_without_stream_state_sends_plain_message(self):
        async def go():
            ch, bot = self._make_channel_with_bot()

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="direct", is_final=True, thread_ts=None))

            assert len(bot.sent) == 1
            assert bot.sent[0]["text"] == "direct"
            assert len(bot.edited) == 0

        _run(go())

    def test_final_uses_telegram_rich_markdown_when_enabled(self):
        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            markdown = "# Result\n\n**Bold** and `code`"

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=markdown, is_final=True))

            assert bot.rich == [
                (
                    "sendRichMessage",
                    {"chat_id": 12345, "rich_message": {"markdown": markdown}},
                )
            ]
            assert bot.sent == []

        _run(go())

    def test_plain_command_reply_stays_plain_when_enabled(self):
        """A plain command/error reply (no rich construct) must stay plain text
        even when rich_messages is on, so newlines and <placeholder> tokens
        survive. The text deliberately carries a bracketed-pipe token
        ([condition|clear]) to prove the construct detector stays well-formed."""

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            help_text = "Available commands:\n/goal [condition|clear] — Set or clear a goal\n/agent use <name> — Start with an agent"

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=help_text, is_final=True))

            assert bot.rich == []
            assert [message["text"] for message in bot.sent] == [help_text]

        _run(go())

    def test_plain_flag_list_stays_plain_when_enabled(self):
        """A reply whose lines merely *start* with ``--`` (CLI flag lists,
        signature separators) must stay plain: a table-separator row needs a
        pipe, so a bare ``--verbose`` line is not a GFM delimiter row."""

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            flag_list = "Options:\n--verbose\n--help"

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=flag_list, is_final=True))

            assert bot.rich == []
            assert [message["text"] for message in bot.sent] == [flag_list]

        _run(go())

    def test_plain_arithmetic_stays_plain_when_enabled(self):
        """A reply with spaced asterisks used as multiplication (``2 * 3 * 4``)
        must stay plain: italic emphasis needs tight, non-space delimiters, so
        the spans between the asterisks are not handed to the rich parser."""

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            arithmetic = "Compute: 2 * 3 * 4 = 24"

            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=arithmetic, is_final=True))

            assert bot.rich == []
            assert [message["text"] for message in bot.sent] == [arithmetic]

        _run(go())

    def test_plain_command_reply_stays_plain_on_stream_edit(self, monkeypatch):
        """A streamed-then-final plain reply (no rich construct) must not be
        replaced by a rich edit of the in-flight placeholder."""

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: 1000.0)

            await ch._send_running_reply("12345", 42)
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="Available commands:\n/new — new", is_final=True, thread_ts="42"))

            assert bot.rich == []
            # Final text is applied as a plain edit of the streamed placeholder.
            assert [message["text"] for message in bot.edited] == ["Available commands:\n/new — new"]

        _run(go())

    def test_final_replaces_plain_stream_with_rich_message(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: 1000.0)

            await ch._send_running_reply("12345", 42)
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="**partial", is_final=False, thread_ts="42"))
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="**final**", is_final=True, thread_ts="42"))

            assert bot.rich == [
                (
                    "editMessageText",
                    {
                        "chat_id": 12345,
                        "message_id": 100,
                        "rich_message": {"markdown": "**final**"},
                    },
                )
            ]
            assert [message["text"] for message in bot.sent] == ["Working on it..."]

        _run(go())

    def test_rich_message_bad_request_falls_back_to_plain_text_once(self):
        from telegram.error import BadRequest

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True

            async def reject_rich(endpoint, api_kwargs):
                raise BadRequest("Can't parse rich message")

            bot.do_api_request = reject_rich
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="**answer**", is_final=True))

            assert [message["text"] for message in bot.sent] == ["**answer**"]

        _run(go())

    def test_rich_message_retryable_failure_falls_back_to_plain_text_once(self):
        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True

            async def fail_rich(endpoint, api_kwargs):
                raise RuntimeError("network failed")

            bot.do_api_request = fail_rich
            await ch.send(
                OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="**answer**", is_final=True),
                _max_retries=1,
            )

            assert [message["text"] for message in bot.sent] == ["**answer**"]

        _run(go())

    def test_stream_rich_message_bad_request_falls_back_to_one_plain_text_edit(self, monkeypatch):
        from telegram.error import BadRequest

        async def go():
            ch, bot = self._make_channel_with_bot()
            ch.config["rich_messages"] = True
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: 1000.0)

            await ch._send_running_reply("12345", 42)

            async def fail_rich(endpoint, api_kwargs):
                raise BadRequest("Can't parse rich message")

            bot.do_api_request = fail_rich
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="**answer**", is_final=True, thread_ts="42"))

            assert [message["text"] for message in bot.sent] == ["Working on it..."]
            assert bot.edited == [{"chat_id": 12345, "message_id": 100, "text": "**answer**"}]

        _run(go())

    def test_final_edit_retries_once_after_rate_limit(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            sleeps = []

            async def fake_sleep(delay):
                sleeps.append(delay)

            monkeypatch.setattr("app.channels.telegram.asyncio.sleep", fake_sleep)

            await ch._send_running_reply("12345", 42)
            placeholder_id = ch._stream_messages["12345:42"]["message_id"]

            real_edit = bot.edit_message_text
            calls = {"n": 0}

            async def edit_flaky(**kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    exc = Exception("Flood control exceeded")
                    exc.retry_after = 3
                    raise exc
                return await real_edit(**kwargs)

            bot.edit_message_text = edit_flaky
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="final", is_final=True, thread_ts="42"))

            assert sleeps == [3.0]
            assert [e["text"] for e in bot.edited] == ["final"]
            assert len(bot.sent) == 1  # placeholder only
            assert ch._last_bot_message["12345"] == placeholder_id
            assert "12345:42" not in ch._stream_messages

        _run(go())

    def test_final_edit_double_rate_limit_falls_back_to_new_message(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            sleeps = []

            async def fake_sleep(delay):
                sleeps.append(delay)

            monkeypatch.setattr("app.channels.telegram.asyncio.sleep", fake_sleep)

            await ch._send_running_reply("12345", 42)

            async def edit_rate_limited(**kwargs):
                exc = Exception("Flood control exceeded")
                exc.retry_after = 2
                raise exc

            bot.edit_message_text = edit_rate_limited
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text="final", is_final=True, thread_ts="42"))

            # Fallback delivered the final text as a new message (after the placeholder)
            assert [m["text"] for m in bot.sent] == ["Working on it...", "final"]
            assert ch._last_bot_message["12345"] == 101
            assert "12345:42" not in ch._stream_messages

        _run(go())

    def test_final_overflow_chunk_send_is_retried(self, monkeypatch):
        async def go():
            ch, bot = self._make_channel_with_bot()

            clock = {"now": 1000.0}
            monkeypatch.setattr("app.channels.telegram._monotonic", lambda: clock["now"])

            sleeps = []

            async def fake_sleep(delay):
                sleeps.append(delay)

            monkeypatch.setattr("app.channels.telegram.asyncio.sleep", fake_sleep)

            await ch._send_running_reply("12345", 42)

            real_send = bot.send_message
            failures = {"left": 1}

            async def send_flaky(**kwargs):
                if failures["left"] > 0:
                    failures["left"] -= 1
                    raise ConnectionError("transient")
                return await real_send(**kwargs)

            bot.send_message = send_flaky
            long_text = "a" * 4096 + "b" * 10
            await ch.send(OutboundMessage(channel_name="telegram", chat_id="12345", thread_id="t1", text=long_text, is_final=True, thread_ts="42"))

            assert bot.edited[0]["text"] == "a" * 4096
            assert [m["text"] for m in bot.sent] == ["Working on it...", "b" * 10]
            assert ch._last_bot_message["12345"] == 101

        _run(go())


class TestHandleGoalCommand:
    """Covers the IM-channel ``/goal`` handler (get/set/clear via the Gateway)."""

    @staticmethod
    def _install_mock_httpx(monkeypatch, calls, *, goal_payload=None, fail_method=None, state_values=None, state_status=200, runs=()):
        class MockResponse:
            def __init__(self, url):
                self.url = url

            def raise_for_status(self):
                if self.url.endswith("/state") and state_status != 200:
                    request = httpx.Request("GET", self.url)
                    raise httpx.HTTPStatusError("state unavailable", request=request, response=httpx.Response(state_status, request=request))

            def json(self):
                # The Gateway endpoints the status reply reads, routed by path.
                if self.url.endswith("/state"):
                    return {"values": dict(state_values or {})}
                if "/runs/page" in self.url:
                    return {"data": list(runs), "has_more": False}
                return {"goal": goal_payload}

        class MockAsyncClient:
            def __init__(self, *args, **kwargs):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def _record(self, method, url, **kwargs):
                calls.append({"method": method, "url": url, **kwargs})
                if fail_method == method:
                    raise RuntimeError("gateway down")
                return MockResponse(url)

            async def get(self, url, **kwargs):
                return await self._record("get", url, **kwargs)

            async def put(self, url, **kwargs):
                return await self._record("put", url, **kwargs)

            async def delete(self, url, **kwargs):
                return await self._record("delete", url, **kwargs)

        monkeypatch.setattr("app.channels.manager.httpx.AsyncClient", MockAsyncClient)

    @staticmethod
    def _make_manager(monkeypatch, *, thread_id, **kwargs):
        from app.channels.manager import ChannelManager

        bus = MessageBus()
        store = JsonChannelStore(path=Path(tempfile.mkdtemp()) / "store.json")
        manager = ChannelManager(bus=bus, store=store, gateway_url="http://gateway:8001", **kwargs)

        async def _lookup(msg):
            return thread_id

        monkeypatch.setattr(manager, "_lookup_thread_id", _lookup)
        return manager

    @staticmethod
    def _msg(text):
        return InboundMessage(
            channel_name="slack",
            chat_id="C1",
            user_id="U1",
            text=text,
            msg_type=InboundMessageType.COMMAND,
        )

    def test_status_without_thread_reports_no_active_goal(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls)

        async def go():
            manager = self._make_manager(monkeypatch, thread_id=None)
            reply = await manager._handle_goal_command(self._msg("/goal"), "")
            assert reply == "No active goal."
            assert calls == []  # no thread -> no gateway round-trip

        _run(go())

    def test_status_with_active_goal_reports_objective(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload={"objective": "ship it", "status": "active"})

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal"), "")
            assert reply == "Goal: ship it"
            assert calls[0]["method"] == "get"
            assert calls[0]["url"].endswith("/api/threads/t-1/goal")
            # An active goal also asks whether a run is in flight, never for the met record.
            assert [call["url"].removeprefix("http://gateway:8001") for call in calls[1:]] == ["/api/threads/t-1/runs/page?limit=1"]

        _run(go())

    # The evaluator's own words: never part of an IM reply (host codes only).
    _EVALUATOR_NOTE = "The checker says the provider returned 401 for token sk-secret"

    @pytest.mark.parametrize(
        ("goal_fields", "run_status", "state_line"),
        [
            pytest.param({}, "running", "In progress.", id="in-progress"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "blocked:needs_user_input"}}, "pending", "In progress.", id="in-flight-run-hides-earlier-stand-down"),
            pytest.param({"continuation_count": 2, "last_evaluation": {"satisfied": False}}, "running", "In progress: auto-continued 2/8 times.", id="continuing"),
            pytest.param({"continuation_count": 8, "last_evaluation": {"satisfied": False, "stand_down_reason": "max_continuations_reached"}}, "success", "Stopped: the continuation limit was reached.", id="stopped-at-limit"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "no_progress_detected"}}, "success", "Stopped: no progress was made between turns.", id="stopped-no-progress"),
            pytest.param({"max_continuations": 0, "last_evaluation": {"satisfied": False, "stand_down_reason": "max_continuations_reached"}}, "success", "Stopped: the goal is not met yet.", id="stopped-auto-continue-off"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "blocked:needs_user_input"}}, "success", "Waiting for you: it needs your input.", id="waiting-for-you"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "blocked:external_wait"}}, "error", "Waiting: it is waiting on something external.", id="waiting"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "no_durable_end_of_turn"}}, "success", "No final reply was saved. It's checked again after your next message.", id="unchecked"),
            pytest.param({"last_evaluation": {"satisfied": False, "stand_down_reason": "a_code_from_a_newer_server"}}, "success", "Stopped.", id="unknown-code-is-not-shown"),
            pytest.param({"continuation_count": 3, "last_evaluation": {"satisfied": False}}, "success", "Paused: auto-continued 3/8 times; the run ended before the goal was confirmed.", id="paused"),
            pytest.param({}, "success", None, id="set"),
        ],
    )
    def test_status_reports_goal_state_like_the_web_goal_bar(self, monkeypatch, goal_fields, run_status, state_line):
        goal = {"objective": "ship it", "status": "active", "continuation_count": 0, "max_continuations": 8, **goal_fields}
        if "last_evaluation" in goal:
            goal["last_evaluation"] = {**goal["last_evaluation"], "reason": self._EVALUATOR_NOTE}
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload=goal, runs=[{"run_id": "r-1", "status": run_status}])

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal"), "")
            assert reply == "\n".join(["Goal: ship it"] + ([state_line] if state_line else []))
            assert "401" not in reply and "secret" not in reply

        _run(go())

    @pytest.mark.parametrize(
        ("relied_on_assumption", "expected"),
        [(False, "Goal met: ship it"), (True, "Goal met, with an assumption: ship it")],
    )
    def test_status_reports_a_met_goal_from_its_outcome_record(self, monkeypatch, relied_on_assumption, expected):
        # A met goal is cleared (GET /goal says none) and recorded as goal_outcome.
        outcome = {
            "status": "achieved",
            "objective": "ship it",
            "goal_created_at": "2026-10-26T08:00:00Z",
            "achieved_at": "2026-10-26T08:30:00Z",
            "continuation_count": 1,
            "max_continuations": 8,
            "reason": self._EVALUATOR_NOTE,
            "relied_on_assumption": relied_on_assumption,
            "reply_message_id": "ai-1",
        }
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload=None, state_values={"goal_outcome": outcome})

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal"), "")
            assert reply == expected
            assert [call["url"].removeprefix("http://gateway:8001") for call in calls] == ["/api/threads/t-1/goal", "/api/threads/t-1/state"]

        _run(go())

    def test_status_with_no_goal_reports_none(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload=None)

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal"), "")
            assert reply == "No active goal."

        _run(go())

    @pytest.mark.parametrize(("state_status", "expected"), [(404, "No active goal."), (500, "Failed to fetch goal information.")])
    def test_status_when_the_thread_state_cannot_be_read(self, monkeypatch, state_status, expected):
        # 404: a bound thread with no checkpoint yet, so nothing was ever met there.
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload=None, state_status=state_status)

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            assert await manager._handle_goal_command(self._msg("/goal"), "") == expected

        _run(go())

    def test_goal_replies_follow_the_owner_language(self, monkeypatch):
        from dataclasses import replace

        from app.channels.reply_locale import ReplyLocaleResolver

        lookups = []

        class _Preferences:  # stands in for the user_preferences table
            def __init__(self, sessions):
                pass

            async def get(self, user_id):
                lookups.append(user_id)
                return {"locale": "zh-CN"} if user_id == "owner-zh" else {}

        monkeypatch.setattr("app.channels.reply_locale.UserPreferencesRepository", _Preferences)
        stopped = {"objective": "写周报", "status": "active", "continuation_count": 8, "max_continuations": 8, "last_evaluation": {"satisfied": False, "stand_down_reason": "max_continuations_reached"}}
        outcome = {"status": "achieved", "objective": "写周报", "goal_created_at": "", "relied_on_assumption": False}
        resolver = ReplyLocaleResolver(session_factory=object(), default_locale="en-US")

        async def reply(args, owner, **mock):
            calls = []
            self._install_mock_httpx(monkeypatch, calls, **mock)
            manager = self._make_manager(monkeypatch, thread_id="t-1", reply_locale=resolver)
            msg = replace(self._msg(f"/goal {args}".strip()), owner_user_id=owner)
            return await manager._handle_goal_command(msg, args)

        async def go():
            assert await reply("", "owner-zh", goal_payload=stopped) == "目标：写周报\n已停止：已达到继续处理的次数上限。"
            assert await reply("", "owner-zh", goal_payload=None, state_values={"goal_outcome": outcome}) == "目标已达成：写周报"
            assert await reply("", "owner-zh", goal_payload=None) == "当前没有目标。"
            assert await reply("", "owner-zh", fail_method="get") == "无法获取目标信息。"
            assert await reply("clear", "owner-zh") == "目标已清除。"
            assert await reply("clear", "owner-zh", fail_method="delete") == "无法清除目标。"
            assert await reply("do X", "owner-zh", fail_method="put") == "无法设置目标。"
            # No language preference: the configured default (en-US here).
            assert await reply("", "owner-en", goal_payload=stopped) == "Goal: 写周报\nStopped: the continuation limit was reached."
            assert set(lookups) == {"owner-zh", "owner-en"}

        _run(go())

    def test_clear_with_thread_calls_delete(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls)

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal clear"), "clear")
            assert reply == "Goal cleared."
            assert calls[0]["method"] == "delete"

        _run(go())

    def test_clear_without_thread_is_noop(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls)

        async def go():
            manager = self._make_manager(monkeypatch, thread_id=None)
            reply = await manager._handle_goal_command(self._msg("/goal reset"), "reset")
            assert reply == "Goal cleared."
            assert calls == []

        _run(go())

    def test_set_with_existing_thread_puts_objective(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload={"objective": "finish the work"})

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            chats = []

            async def _handle_chat(msg, **kwargs):
                chats.append((msg, kwargs))

            monkeypatch.setattr(manager, "_handle_chat", _handle_chat)

            reply = await manager._handle_goal_command(self._msg("/goal finish the work"), "finish the work")
            assert reply is None
            assert calls[0]["method"] == "put"
            assert calls[0]["json"] == {"objective": "finish the work"}
            assert chats[0][0].text == "finish the work"
            assert chats[0][0].msg_type == InboundMessageType.CHAT
            assert chats[0][1] == {"bound_identity_checked": True}

        _run(go())

    def test_set_without_thread_creates_one(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls, goal_payload={"objective": "do X"})

        async def go():
            manager = self._make_manager(monkeypatch, thread_id=None)
            chats = []

            async def _create(client, msg):
                return "new-thread", True

            async def _handle_chat(msg, **kwargs):
                chats.append((msg, kwargs))

            monkeypatch.setattr(manager, "_create_first_thread", _create)
            monkeypatch.setattr(manager, "_get_client", lambda: object())
            monkeypatch.setattr(manager, "_handle_chat", _handle_chat)

            reply = await manager._handle_goal_command(self._msg("/goal do X"), "do X")
            assert reply is None
            assert calls[0]["method"] == "put"
            assert calls[0]["url"].endswith("/api/threads/new-thread/goal")
            assert chats[0][0].text == "do X"
            assert chats[0][0].msg_type == InboundMessageType.CHAT

        _run(go())

    def test_set_failure_returns_error_message(self, monkeypatch):
        calls = []
        self._install_mock_httpx(monkeypatch, calls, fail_method="put")

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            reply = await manager._handle_goal_command(self._msg("/goal do X"), "do X")
            assert reply == "Failed to set goal."

        _run(go())

    @pytest.mark.parametrize(("args", "method", "verb"), [("do X", "PUT", "Set"), ("clear", "DELETE", "Clear")])
    @pytest.mark.parametrize(
        ("locale", "status", "payload", "busy"),
        [
            ("en-US", 409, {"detail": "Thread has a run in flight. {verb} the goal after the run finishes."}, True),
            ("zh-CN", 409, {"detail": "Thread has a run in flight. {verb} the goal after the run finishes."}, True),
            ("en-US", 401, {"detail": "Thread has a run in flight. {verb} the goal after the run finishes."}, False),
            ("en-US", 403, {"detail": "Thread has a run in flight. {verb} the goal after the run finishes."}, False),
            ("en-US", 500, {"detail": "Thread has a run in flight. {verb} the goal after the run finishes."}, False),
            ("en-US", 409, {"detail": "private server diagnostic"}, False),
            ("en-US", 409, {"detail": "Thread has a run in flight. {other_verb} the goal after the run finishes."}, False),
            ("en-US", 409, {"detail": ["private server diagnostic"]}, False),
            ("en-US", 409, ["private server diagnostic"], False),
            ("en-US", 409, "not JSON: private server diagnostic", False),
        ],
    )
    def test_goal_mutation_error_feedback(self, monkeypatch, args, method, verb, locale, status, payload, busy):
        """Only known in-flight conflicts get actionable text, never raw Gateway errors."""
        from dataclasses import replace

        calls = []
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            payload = {"detail": payload["detail"].format(verb=verb, other_verb="Clear" if verb == "Set" else "Set")}

        def respond(request):
            calls.append(request)
            return httpx.Response(status, text=payload) if isinstance(payload, str) else httpx.Response(status, json=payload)

        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            "app.channels.manager.httpx.AsyncClient",
            lambda **kw: real_async_client(transport=httpx.MockTransport(respond), **kw),
        )

        async def go():
            resolver = SimpleNamespace(locale_for=AsyncMock(return_value=locale))
            manager = self._make_manager(monkeypatch, thread_id="t-1", reply_locale=resolver)
            chat = AsyncMock()
            monkeypatch.setattr(manager, "_handle_chat", chat)
            replies = []
            manager.bus.subscribe_outbound(AsyncMock(side_effect=replies.append))
            msg = replace(self._msg(f"/goal {args}"), owner_user_id="owner-1", connection_id="connection-1", thread_ts="reply-1")

            await manager._handle_command(msg)

            assert len(replies) == 1
            reply = replies[0]
            expected = "Failed to clear goal." if method == "DELETE" else "Failed to set goal."
            if busy:
                expected = "当前任务仍在运行，请等待结束后再修改目标。" if locale == "zh-CN" else "A task is still running. Wait for it to finish before changing the goal."
            assert reply.text == expected
            assert (reply.channel_name, reply.chat_id, reply.thread_id, reply.thread_ts, reply.connection_id, reply.owner_user_id) == ("slack", "C1", "t-1", "reply-1", "connection-1", "owner-1")
            assert len(calls) == 1  # No retry or follow-up run on rejection.
            assert calls[0].method == method
            chat.assert_not_awaited()
            resolver.locale_for.assert_awaited_once_with("owner-1")

        _run(go())

    @pytest.mark.parametrize("args", ["do X", "clear"])
    def test_goal_mutation_cancellation_is_not_reported_as_failure(self, monkeypatch, args):
        async def cancelled(request):
            raise asyncio.CancelledError

        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            "app.channels.manager.httpx.AsyncClient",
            lambda **kw: real_async_client(transport=httpx.MockTransport(cancelled), **kw),
        )

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")
            chat, reply = AsyncMock(), AsyncMock()
            monkeypatch.setattr(manager, "_handle_chat", chat)
            manager.bus.subscribe_outbound(reply)
            with pytest.raises(asyncio.CancelledError):
                await manager._handle_command(self._msg(f"/goal {args}"))
            chat.assert_not_awaited()
            reply.assert_not_awaited()

        _run(go())

    @pytest.mark.parametrize(
        ("args", "method", "expected_reply"),
        [("finish the work", "PUT", None), ("clear", "DELETE", "Goal cleared.")],
    )
    def test_goal_mutations_pass_gateway_auth_and_csrf_middleware(self, monkeypatch, args, method, expected_reply):
        """Raw-httpx goal writes must carry the double-submit pair the SDK client sends."""
        from dataclasses import replace

        import httpx
        from fastapi import FastAPI

        from app.gateway.auth_middleware import AuthMiddleware
        from app.gateway.csrf_middleware import CSRFMiddleware
        from deerflow.runtime.user_context import get_effective_user_id

        # Same order as app.gateway.app: AuthMiddleware inside CSRFMiddleware.
        gateway = FastAPI()
        gateway.add_middleware(AuthMiddleware)
        gateway.add_middleware(CSRFMiddleware)
        received = []

        @gateway.put("/api/threads/{thread_id}/goal")
        async def put_goal(thread_id: str):
            received.append(("PUT", get_effective_user_id()))
            return {"goal": None}

        @gateway.delete("/api/threads/{thread_id}/goal")
        async def delete_goal(thread_id: str):
            received.append(("DELETE", get_effective_user_id()))
            return {"goal": None}

        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            "app.channels.manager.httpx.AsyncClient",
            lambda *a, **kw: real_async_client(*a, transport=httpx.ASGITransport(app=gateway), **kw),
        )

        async def go():
            manager = self._make_manager(monkeypatch, thread_id="t-1")

            async def _handle_chat(msg, **kwargs):
                return None

            monkeypatch.setattr(manager, "_handle_chat", _handle_chat)

            msg = replace(self._msg(f"/goal {args}"), owner_user_id="owner-1")
            reply = await manager._handle_goal_command(msg, args)
            assert reply == expected_reply
            assert received == [(method, "owner-1")]

        _run(go())


# ---------------------------------------------------------------------------
# _merge_stream_text regression: CJK reduplication, repeated tokens, suffix
# matching tails.  Proves that the fixed function does not drop legitimate
# deltas that happen to match the accumulated buffer or its suffix.
# Import is deferred because app.channels.manager pulls in fastapi.
# ---------------------------------------------------------------------------


def _get_merge_stream_text():
    from app.channels.manager import _merge_stream_text

    return _merge_stream_text


def test_merge_stream_text_cjk_reduplication():
    """Two identical CJK tokens ('谢','谢') -> '谢谢', not '谢'."""
    _merge = _get_merge_stream_text()
    assert _merge("谢", "谢") == "谢谢"


def test_merge_stream_text_repeated_token_append():
    """Identical repeated tokens ('go','go') -> 'gogo', not 'go'."""
    _merge = _get_merge_stream_text()
    assert _merge("go", "go") == "gogo"


def test_merge_stream_text_suffix_tail_not_dropped():
    """Delta equal to buffer suffix ('l' after 'hel') -> 'hell', not 'hel'."""
    _merge = _get_merge_stream_text()
    assert _merge("hel", "l") == "hell"


def test_merge_stream_text_cumulative_strictly_longer_replaces():
    """A strictly longer cumulative snapshot that starts with existing replaces it."""
    _merge = _get_merge_stream_text()
    assert _merge("Hel", "Hel lo world") == "Hel lo world"


def test_merge_stream_text_empty_chunk_noop():
    _merge = _get_merge_stream_text()
    assert _merge("Hello", "") == "Hello"


def test_merge_stream_text_empty_existing_returns_chunk():
    _merge = _get_merge_stream_text()
    assert _merge("", "Hello") == "Hello"


def test_merge_stream_text_newline_split():
    """'\\n\\n' split across two '\\n' deltas accumulates to two newlines."""
    _merge = _get_merge_stream_text()
    assert _merge("\n", "\n") == "\n\n"


def test_merge_stream_text_normal_append():
    _merge = _get_merge_stream_text()
    assert _merge("Hello ", "world") == "Hello world"


# ---------------------------------------------------------------------------
# LIVE-TEST FINDING 1 (critical, data disclosure): _accumulate_stream_text
# decided what streamed payloads become displayable assistant text by REJECTING
# only payloads whose ``type`` contained "tool".  DeerFlow injects hidden
# context -- memory facts (DynamicContextMiddleware) and durable context
# (DurableContextMiddleware) -- as hidden HumanMessages whose ``type`` is
# "human", and DynamicContextMiddleware also rewrites the user's own turn into
# a fresh HumanMessage.  All of those are written to the messages channel, so
# LangGraph fans them out on the ``messages-tuple`` stream and the old denylist
# accumulated them and published them to the IM channel as the assistant's
# reply.  Proved live on a Buzz relay: the connector published
# "<memory>\nFacts:\n- [context | 0.70] ...\n</memory> ▉" and, in another run,
# a verbatim echo of the user's own inbound message.
#
# The filter is now an ALLOWLIST of assistant message types.  These tests pin
# both directions: hidden context never accumulates, and assistant streaming --
# including multi-chunk merging across one message id -- is untouched.
# ---------------------------------------------------------------------------


def _get_accumulate_stream_text():
    from app.channels.manager import _accumulate_stream_text

    return _accumulate_stream_text


_MEMORY_LEAK_TEXT = "<memory>\nFacts:\n- [context | 0.70] User interacts with the assistant through the DeerFlow chat channel.\n</memory>"


def test_accumulate_stream_text_rejects_hidden_memory_human_message():
    """The exact live leak: a hidden HumanMessage carrying a <memory> block."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, message_id = _accumulate(
        buffers,
        None,
        [
            {
                "id": "run-1__memory",
                "type": "human",
                "content": _MEMORY_LEAK_TEXT,
                "additional_kwargs": {"hide_from_ui": True},
            },
            {"langgraph_node": "model_request"},
        ],
    )
    assert text is None
    assert message_id is None
    assert buffers == {}


def test_accumulate_stream_text_rejects_durable_context_human_message():
    """DurableContextMiddleware's hidden <durable_context_data> block."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, _ = _accumulate(
        buffers,
        None,
        [
            {"id": "dc-1", "type": "human", "content": "<durable_context_data>\n## Conversation summary so far\nsecret\n</durable_context_data>"},
            {},
        ],
    )
    assert text is None
    assert buffers == {}


def test_accumulate_stream_text_rejects_echo_of_plain_human_message():
    """DynamicContextMiddleware re-writes the user's own turn as a new
    HumanMessage; echoing it back to the channel as the assistant's reply is
    the second half of the same live leak."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, _ = _accumulate(buffers, None, [{"id": "u-1__user", "type": "human", "content": "what is my deploy status?"}, {}])
    assert text is None
    assert buffers == {}


def test_accumulate_stream_text_rejects_system_message():
    """The <system-reminder> SystemMessage is hidden context too."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, _ = _accumulate(buffers, None, [{"id": "s-1", "type": "system", "content": "<system-reminder>Today is 2026-08-01</system-reminder>"}, {}])
    assert text is None
    assert buffers == {}


def test_accumulate_stream_text_still_rejects_tool_payloads():
    """Pre-existing behavior: tool calls and tool results are never displayable."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    assert _accumulate(buffers, None, [{"id": "t-1", "type": "tool", "content": "bash output"}, {}]) == (None, None)
    assert _accumulate(buffers, None, [{"id": "t-2", "type": "ToolMessageChunk", "content": "more output"}, {}]) == (None, None)
    assert buffers == {}


def test_accumulate_stream_text_rejects_hidden_context_wrapped_in_kwargs_shape():
    """The LangChain ``to_json`` shape the function already reads content from:
    the wrapper's own ``type`` is "constructor", so the real message type has to
    be resolved from ``kwargs``/``id`` or hidden context walks straight through."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, _ = _accumulate(
        buffers,
        None,
        [
            {
                "lc": 1,
                "type": "constructor",
                "id": ["langchain", "schema", "messages", "HumanMessage"],
                "kwargs": {"id": "m-1", "content": _MEMORY_LEAK_TEXT},
            },
            {},
        ],
    )
    assert text is None
    assert buffers == {}


def test_accumulate_stream_text_accepts_assistant_chunk_in_kwargs_shape():
    """...and the same shape must still stream an AIMessageChunk."""
    _accumulate = _get_accumulate_stream_text()
    buffers = {"ai-9": "谢"}
    text, message_id = _accumulate(
        buffers,
        None,
        [
            {
                "lc": 1,
                "type": "constructor",
                "id": ["langchain", "schema", "messages", "AIMessageChunk"],
                "kwargs": {"id": "ai-9", "content": "谢你"},
            },
            {},
        ],
    )
    assert text == "谢谢你"
    assert message_id == "ai-9"


def test_accumulate_stream_text_preserves_cumulative_assistant_snapshots():
    buffers = {"ai-1": "Hel"}
    text, _ = _get_accumulate_stream_text()(buffers, None, [{"type": "ai", "id": "ai-1", "content": "Hello"}, {}])
    assert text == "Hello"


def test_accumulate_stream_text_rejects_untyped_bare_string_payload():
    """A bare ``str`` payload carries no type information at all, so it cannot be
    attributed to the assistant.  Under an allowlist an unattributable payload
    must not be published -- hidden context arriving that way would be
    indistinguishable from assistant output."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    assert _accumulate(buffers, None, "Hello") == (None, None)
    assert _accumulate(buffers, "ai-1", ["raw text", {}]) == (None, "ai-1")
    assert buffers == {}


@pytest.mark.parametrize("payload_type", ["ai", "AIMessageChunk", "AIMessage", "assistant"])
def test_accumulate_stream_text_accepts_every_assistant_type_spelling(payload_type):
    """The literal ``type`` values assistant output actually carries: LangChain
    serializes AIMessage as "ai" and AIMessageChunk as "AIMessageChunk"; the
    OpenAI-style "assistant" spelling is accepted for foreign runtimes."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    text, message_id = _accumulate(buffers, None, [{"id": "ai-1", "content": "Hi", "type": payload_type}, {"langgraph_node": "agent"}])
    assert text == "Hi"
    assert message_id == "ai-1"


def test_accumulate_stream_text_merges_multi_chunk_assistant_stream_across_one_message_id():
    """The function's entire purpose.  Pinned hard so the allowlist can never
    silently kill streaming for Feishu / Telegram / WeCom / Buzz."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    current: str | None = None
    seen = []
    for delta in ("Hello", " ", "world", "!"):
        text, current = _accumulate(buffers, current, [{"id": "ai-1", "content": delta, "type": "AIMessageChunk"}, {"langgraph_node": "agent"}])
        seen.append(text)
    assert seen == ["Hello", None, "Hello world", "Hello world!"]
    assert current == "ai-1"
    assert buffers == {"ai-1": "Hello world!"}


def test_accumulate_stream_text_keeps_separate_buffers_per_message_id():
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    _accumulate(buffers, None, [{"id": "ai-1", "content": "first", "type": "AIMessageChunk"}, {}])
    _accumulate(buffers, "ai-1", [{"id": "ai-2", "content": "second", "type": "AIMessageChunk"}, {}])
    text, current = _accumulate(buffers, "ai-2", [{"id": "ai-1", "content": "-more", "type": "AIMessageChunk"}, {}])
    assert text == "first-more"
    assert current == "ai-1"
    assert buffers == {"ai-1": "first-more", "ai-2": "second"}


def test_accumulate_stream_text_hidden_context_between_assistant_chunks_never_enters_the_buffer():
    """Interleaving is the realistic live shape: the middleware writes its hidden
    HumanMessage in the middle of a turn.  It must neither be published nor
    corrupt the assistant buffer it sits between."""
    _accumulate = _get_accumulate_stream_text()
    buffers: dict[str, str] = {}
    _, current = _accumulate(buffers, None, [{"id": "ai-1", "content": "Deploy ", "type": "AIMessageChunk"}, {}])
    leaked, current_after = _accumulate(buffers, current, [{"id": "mem-1", "type": "human", "content": _MEMORY_LEAK_TEXT}, {}])
    assert leaked is None
    assert current_after == "ai-1"  # the assistant message id is preserved
    text, _ = _accumulate(buffers, current_after, [{"id": "ai-1", "content": "succeeded.", "type": "AIMessageChunk"}, {}])
    assert text == "Deploy succeeded."
    assert buffers == {"ai-1": "Deploy succeeded."}


def test_streaming_chat_never_publishes_hidden_memory_context(monkeypatch, tmp_path):
    """End-to-end through _handle_streaming_chat: the hidden <memory> HumanMessage
    the live relay actually received must reach no outbound message at all."""
    monkeypatch.setattr("app.channels.manager.STREAM_UPDATE_MIN_INTERVAL_SECONDS", 0.0)

    async def go():
        bus, store, manager = _make_channel_manager(tmp_path)
        outbound_received: list[OutboundMessage] = []

        async def capture_outbound(msg):
            outbound_received.append(msg)

        bus.subscribe_outbound(capture_outbound)

        stream_events = [
            _make_stream_part("messages-tuple", [{"id": "u-1__user", "type": "human", "content": "what is my deploy status?"}, {}]),
            _make_stream_part("messages-tuple", [{"id": "u-1__memory", "type": "human", "content": _MEMORY_LEAK_TEXT, "additional_kwargs": {"hide_from_ui": True}}, {}]),
            _make_stream_part("messages-tuple", [{"id": "ai-1", "content": "All green.", "type": "AIMessageChunk"}, {"langgraph_node": "agent"}]),
            _make_stream_part(
                "values",
                {"messages": [{"type": "human", "content": "what is my deploy status?"}, {"type": "ai", "content": "All green."}], "artifacts": []},
            ),
        ]

        mock_client = _make_mock_langgraph_client()
        mock_client.runs.stream = MagicMock(return_value=_make_async_iterator(stream_events))
        manager._client = mock_client
        await manager.start()

        await bus.publish_inbound(InboundMessage(channel_name="buzz", chat_id="chan-1", user_id="pk-1", text="what is my deploy status?", thread_ts=None))
        await _wait_for(lambda: any(m.is_final for m in outbound_received))
        await manager.stop()

        assert outbound_received, "expected at least the final outbound"
        for published in outbound_received:
            assert "<memory>" not in published.text
            assert "what is my deploy status?" not in published.text
        assert [m.text for m in outbound_received] == ["All green. ▉", "All green."]

    _run(go())


# _extract_human_input_payload / clarification metadata passthrough tests


class TestExtractHumanInputPayload:
    def test_returns_payload_from_ask_clarification_artifact(self):
        from app.channels.manager import _extract_human_input_payload

        payload = {
            "version": 1,
            "kind": "human_input_request",
            "source": "ask_clarification",
            "request_id": "clarification:call_1",
            "question": "Pick one",
            "input_mode": "choice_with_other",
            "options": [{"id": "option-1", "label": "Alpha", "value": "Alpha"}],
        }
        result = {
            "messages": [
                {"type": "human", "content": "hi"},
                {
                    "type": "tool",
                    "name": "ask_clarification",
                    "content": "Pick one",
                    "artifact": {"human_input": payload},
                },
            ]
        }
        assert _extract_human_input_payload(result) == payload

    def test_returns_none_without_artifact(self):
        from app.channels.manager import _extract_human_input_payload

        result = {"messages": [{"type": "tool", "name": "ask_clarification", "content": "q"}]}
        assert _extract_human_input_payload(result) is None

    def test_returns_none_for_non_clarification(self):
        from app.channels.manager import _extract_human_input_payload

        result = {"messages": [{"type": "ai", "content": "done"}]}
        assert _extract_human_input_payload(result) is None

    def test_ignores_previous_turn_clarification(self):
        from app.channels.manager import _extract_human_input_payload

        payload = {"kind": "human_input_request", "request_id": "clarification:old"}
        result = {
            "messages": [
                {"type": "tool", "name": "ask_clarification", "content": "old", "artifact": {"human_input": payload}},
                {"type": "human", "content": "answer"},
                {"type": "ai", "content": "next"},
            ]
        }
        assert _extract_human_input_payload(result) is None


class TestResponseMetadataClarificationPassthrough:
    def test_pending_clarification_carries_human_input_payload(self):
        from app.channels.manager import _response_metadata_with_clarification
        from app.channels.message_bus import HUMAN_INPUT_REQUEST_METADATA_KEY, PENDING_CLARIFICATION_METADATA_KEY

        payload = {"kind": "human_input_request", "request_id": "clarification:call_1", "input_mode": "choice_with_other"}
        result = {
            "messages": [
                {"type": "human", "content": "hi"},
                {"type": "tool", "name": "ask_clarification", "content": "q", "artifact": {"human_input": payload}},
            ]
        }
        metadata = _response_metadata_with_clarification(result, {"user_id": "ou_1"}, pending_clarification=True)
        assert metadata[PENDING_CLARIFICATION_METADATA_KEY] is True
        assert metadata[HUMAN_INPUT_REQUEST_METADATA_KEY] == payload
        assert metadata["user_id"] == "ou_1"

    def test_non_clarification_outbound_never_carries_payload(self):
        from app.channels.manager import _response_metadata_with_clarification
        from app.channels.message_bus import HUMAN_INPUT_REQUEST_METADATA_KEY

        result = {"messages": [{"type": "ai", "content": "done"}]}
        metadata = _response_metadata_with_clarification(result, {}, pending_clarification=False)
        assert HUMAN_INPUT_REQUEST_METADATA_KEY not in metadata


class TestHumanInputResponseTranslation:
    """A channel-synthesized human-input answer must land on the run's human
    message as additional_kwargs, hidden from transcripts (Web card parity)."""

    def test_response_metadata_key_is_translated_to_additional_kwargs(self):
        from app.channels.manager import _human_input_message_with_channel_response
        from app.channels.message_bus import HUMAN_INPUT_RESPONSE_METADATA_KEY

        response = {
            "version": 1,
            "kind": "human_input_response",
            "source": "feishu_card",
            "request_id": "clarification:call_1",
            "response_kind": "option",
            "option_id": "option-1",
            "value": "Alpha",
        }
        message = _human_input_message_with_channel_response("Alpha", metadata={HUMAN_INPUT_RESPONSE_METADATA_KEY: response})
        assert message["content"] == "Alpha"
        assert message["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY] == response
        assert message["additional_kwargs"]["hide_from_ui"] is True

    def test_plain_message_unchanged(self):
        from app.channels.manager import _human_input_message_with_channel_response

        message = _human_input_message_with_channel_response("hello", metadata={})
        assert message["content"] == "hello"
        assert "additional_kwargs" not in message


@pytest.mark.parametrize(
    ("gateway_url", "expected_trust_env"),
    [
        ("http://localhost:8001", False),
        ("http://127.0.0.1:8001", False),
        ("http://gateway.example.com", True),
    ],
)
@pytest.mark.asyncio
async def test_gateway_clients_do_not_proxy_local_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_url: str,
    expected_trust_env: bool,
) -> None:
    """Gateway calls are control-plane traffic and must bypass ``HTTP_PROXY``.

    The Gateway runs next to the channel manager (``http://localhost:8001`` by
    default). Inheriting the environment proxy for that hop produces a
    proxy-generated error even though the Gateway is healthy -- the same
    failure ``sandbox_http_trust_env`` already guards against for sandbox
    control-plane calls.
    """
    from app.channels import manager as manager_module
    from app.channels.manager import ChannelManager

    seen_kwargs: list[dict[str, object]] = []

    class _JsonResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ok": True}

    class RecordingClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            seen_kwargs.append(kwargs)

        async def __aenter__(self) -> RecordingClient:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        async def get(self, url: str, **kwargs: object) -> _JsonResponse:
            return _JsonResponse()

        async def put(self, url: str, **kwargs: object) -> _JsonResponse:
            return _JsonResponse()

    monkeypatch.setattr(manager_module.httpx, "AsyncClient", RecordingClient)

    manager = ChannelManager(
        bus=MessageBus(),
        store=JsonChannelStore(path=tmp_path / "store.json"),
        gateway_url=gateway_url,
    )

    await manager._fetch_gateway_json("/api/models")
    await manager._goal_request("put", "thread-1", headers={}, json={"objective": "x"})

    assert len(seen_kwargs) == 2, "both Gateway call sites should build a client"
    assert all(kwargs.get("trust_env") is expected_trust_env for kwargs in seen_kwargs)


@pytest.mark.parametrize("langgraph_url", ["http://localhost:8001/api", "http://127.0.0.1:8001/api"])
def test_run_client_bypasses_env_proxy_for_local_gateway(
    monkeypatch: pytest.MonkeyPatch,
    langgraph_url: str,
) -> None:
    """``runs.wait`` submissions are control-plane traffic too.

    ``langgraph_sdk.get_client()`` builds its own ``httpx.AsyncClient`` with
    ``trust_env`` left at the default ``True`` and exposes no override, so a
    loopback Gateway was still reached through ``HTTP_PROXY`` -- the exact hop
    #7876 reports, and one the Gateway control-plane clients do not cover.
    """
    from app.channels import manager as manager_module

    seen_kwargs: list[dict[str, object]] = []

    class RecordingClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            seen_kwargs.append(kwargs)

    monkeypatch.setattr(manager_module.httpx, "AsyncClient", RecordingClient)

    client = manager_module._make_langgraph_client(langgraph_url, {"X-Internal": "1"})

    assert len(seen_kwargs) == 1, "the SDK client must wrap the client we build"
    client_kwargs = seen_kwargs[0]
    assert client_kwargs["trust_env"] is False
    assert client_kwargs["base_url"] == langgraph_url
    headers = client_kwargs["headers"]
    assert isinstance(headers, dict)
    assert headers["X-Internal"] == "1"
    assert headers["User-Agent"].startswith("langgraph-sdk-py/")
    assert isinstance(client.http.client, RecordingClient)


def test_run_client_keeps_stock_sdk_client_for_external_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """An external Gateway keeps the SDK's own client, proxy settings included."""
    import langgraph_sdk

    from app.channels import manager as manager_module

    calls: list[dict[str, object]] = []
    sentinel = object()

    def fake_get_client(**kwargs: object) -> object:
        calls.append(kwargs)
        return sentinel

    monkeypatch.setattr(langgraph_sdk, "get_client", fake_get_client)

    client = manager_module._make_langgraph_client("http://gateway.example.com/api", {"X-Internal": "1"})

    assert client is sentinel
    assert calls == [{"url": "http://gateway.example.com/api", "headers": {"X-Internal": "1"}}]


def test_channel_manager_builds_run_client_with_internal_auth_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run client carries the same internal auth and CSRF pair as control calls."""
    from app.channels import manager as manager_module
    from app.channels.manager import ChannelManager

    calls: list[tuple[str, dict[str, str]]] = []

    def fake_make_langgraph_client(base_url: str, headers: dict[str, str]) -> object:
        calls.append((base_url, dict(headers)))
        return object()

    monkeypatch.setattr(manager_module, "_make_langgraph_client", fake_make_langgraph_client)

    manager = ChannelManager(
        bus=MessageBus(),
        store=JsonChannelStore(path=tmp_path / "store.json"),
        gateway_url="http://localhost:8001",
    )
    manager._get_client()

    assert len(calls) == 1
    base_url, headers = calls[0]
    assert base_url == manager_module.DEFAULT_LANGGRAPH_URL
    assert manager_module.CSRF_HEADER_NAME in headers


def test_importing_channel_manager_loads_no_sandbox_provider_stack() -> None:
    """The proxy policy must not drag the sandbox package into every Gateway boot."""
    code = "import sys\nimport app.channels.manager\nprint(','.join(sorted(name for name in sys.modules if name.startswith('deerflow.community.aio_sandbox'))))\n"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "", "ChannelManager import pulled in the sandbox provider stack"


# --- Hidden human-input turn boundaries (consolidated from test_channel_hidden_human_input.py) ---


def _hidden_human_input_answer() -> dict:
    return {
        "type": "human",
        "content": "Alpha",
        "additional_kwargs": {
            "hide_from_ui": True,
            "human_input_response": {
                "version": 1,
                "kind": "human_input_response",
                "source": "ask_clarification",
                "request_id": "clarification:call-1",
                "response_kind": "option",
                "option_id": "alpha",
                "value": "Alpha",
            },
        },
    }


def _presented_file_response(content: str, path: str) -> dict:
    return {
        "type": "ai",
        "content": content,
        "tool_calls": [{"name": "present_files", "args": {"filepaths": [path]}}],
    }


class TestHiddenHumanInputTurnBoundaries:
    """Valid hidden human-input answers start a new turn; internal hidden control messages do not."""

    def test_hidden_answer_stops_previous_clarification_text(self) -> None:
        from app.channels.manager import _extract_response_text

        result = {
            "messages": [
                {"type": "human", "content": "Original question"},
                {"type": "tool", "name": "ask_clarification", "content": "Pick one"},
                _hidden_human_input_answer(),
            ]
        }

        assert _extract_response_text(result) == ""

    @pytest.mark.parametrize("response_kind", ["option", "text"])
    def test_hidden_answer_stops_previous_response_and_artifacts(self, response_kind: str) -> None:
        from app.channels.manager import _extract_artifacts, _extract_response_text
        from app.channels.message_bus import HUMAN_INPUT_RESPONSE_METADATA_KEY

        answer = _hidden_human_input_answer()
        response = answer["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY]
        response["response_kind"] = response_kind
        if response_kind == "text":
            response.pop("option_id")
        result = {
            "messages": [
                {"type": "human", "content": "Original question"},
                _presented_file_response("Previous answer", "/old.txt"),
                answer,
            ],
            "artifacts": ["/old.txt"],
        }

        assert _extract_response_text(result) == ""
        assert _extract_artifacts(result) == []

    def test_hidden_answer_keeps_current_response_and_artifacts(self) -> None:
        from app.channels.manager import _extract_artifacts, _extract_response_text

        result = {
            "messages": [
                {"type": "human", "content": "Original question"},
                _presented_file_response("Previous answer", "/old.txt"),
                _hidden_human_input_answer(),
                _presented_file_response("Current answer", "/new.txt"),
                {"type": "human", "content": "Internal context", "additional_kwargs": {"hide_from_ui": True}},
            ]
        }

        assert _extract_response_text(result) == "Current answer"
        assert _extract_artifacts(result) == ["/new.txt"]

    @pytest.mark.parametrize(
        "invalid_response",
        [None, {}, "invalid", {"version": 2}, {"option_id": ""}, {"value": " "}],
    )
    def test_invalid_hidden_answer_remains_a_control_message(self, invalid_response: object) -> None:
        from app.channels.manager import _extract_artifacts, _extract_response_text
        from app.channels.message_bus import HUMAN_INPUT_RESPONSE_METADATA_KEY

        hidden = _hidden_human_input_answer()
        if invalid_response is None:
            hidden["additional_kwargs"].pop(HUMAN_INPUT_RESPONSE_METADATA_KEY)
        elif isinstance(invalid_response, dict):
            hidden["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY].update(invalid_response)
            if not invalid_response:
                hidden["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY] = {}
        else:
            hidden["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY] = invalid_response
        result = {
            "messages": [
                {"type": "human", "content": "Current question"},
                _presented_file_response("Current answer", "/current.txt"),
                hidden,
            ]
        }

        assert _extract_response_text(result) == "Current answer"
        assert _extract_artifacts(result) == ["/current.txt"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed", [False, True])
    async def test_card_answer_without_fresh_ai_preserves_terminal_result(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool) -> None:
        from app.channels.manager import ChannelManager
        from app.channels.message_bus import HUMAN_INPUT_RESPONSE_METADATA_KEY

        monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
        bus = MessageBus()
        store = JsonChannelStore(path=tmp_path / "routing.json")
        await store.set_thread_id("feishu", "chat-1", "thread-1", topic_id="topic-1")
        manager = ChannelManager(bus=bus, store=store)
        inbound = InboundMessage(
            channel_name="feishu",
            chat_id="chat-1",
            user_id="ou-originator",
            topic_id="topic-1",
            text="Alpha",
            metadata={HUMAN_INPUT_RESPONSE_METADATA_KEY: _hidden_human_input_answer()["additional_kwargs"][HUMAN_INPUT_RESPONSE_METADATA_KEY]},
        )
        client = MagicMock()
        client.threads.get = AsyncMock(return_value={"thread_id": "thread-1"})
        client.threads.update = AsyncMock(return_value={"thread_id": "thread-1"})

        async def stream(*_args: object, **kwargs: object):
            answer = dict(kwargs["input"]["messages"][0], type="human")  # type: ignore[index]
            yield SimpleNamespace(
                event="values",
                data={
                    "messages": [
                        {"type": "human", "content": "Original question"},
                        _presented_file_response("Previous answer", "/old.txt"),
                        {"type": "tool", "name": "ask_clarification", "content": "Pick one"},
                        answer,
                    ],
                    "artifacts": ["/old.txt"],
                },
            )
            if failed:
                yield SimpleNamespace(event="error", data={"name": "ModelError", "message": "offline failure"})

        client.runs.stream = MagicMock(side_effect=stream)
        manager._client = client
        outbound: list[OutboundMessage] = []

        async def capture(message: OutboundMessage) -> None:
            outbound.append(message)

        bus.subscribe_outbound(capture)
        await manager._handle_chat(inbound)

        assert len(outbound) == 1
        assert outbound[0].is_final is True
        assert outbound[0].text == ("An error occurred while processing your request. Please try again." if failed else "(No response from agent)")
        assert outbound[0].artifacts == []
        assert outbound[0].attachments == []
