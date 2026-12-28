"""Connection binding tests for browser-connectable IM channels beyond Telegram/Slack/Discord."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.channels.base import Channel
from app.channels.commands import extract_connect_code
from app.channels.message_bus import InboundMessage, MessageBus, OutboundMessage
from deerflow.persistence.engine import close_engine


class _StubChannel(Channel):
    """Minimal concrete Channel used to exercise base-class helpers directly."""

    async def start(self) -> None:  # pragma: no cover - not exercised
        pass

    async def stop(self) -> None:  # pragma: no cover - not exercised
        pass

    async def send(self, msg: OutboundMessage) -> None:  # pragma: no cover - not exercised
        pass


def test_pending_connect_code_extracts_code_when_connections_configured():
    channel = _StubChannel(name="stub", bus=MessageBus(), config={"connection_repo": object()})
    # A connect command yields its code; ordinary text does not.
    assert channel._pending_connect_code("/connect abc123") == "abc123"
    assert channel._pending_connect_code("hello world") is None


def test_pending_connect_code_accepts_leading_platform_mentions():
    """Group chats prefix @bot; Feishu/DingTalk leave that noise in the text.

    Slack/Discord strip mentions before this helper; the shared parser must
    still accept the unstripped form so @bot /connect <code> binds.
    """
    assert extract_connect_code("@_user_1 /connect abc123") == "abc123"
    assert extract_connect_code("@bot  /connect code-xyz") == "code-xyz"
    assert extract_connect_code("@bot @_user_2 /connect multi") == "multi"
    # All three Slack/Discord mention forms the _is_leading_mention_token
    # docstring enumerates: plain, ping (<@!id>), and name (<@id|name>).
    assert extract_connect_code("<@U123ABC> /connect slackish") == "slackish"
    assert extract_connect_code("<@!U123ABC> /connect pinged") == "pinged"
    assert extract_connect_code("<@U123ABC|alice> /connect named") == "named"
    # Command match is case-insensitive after the mention prefix.
    assert extract_connect_code("@bot /Connect cased") == "cased"
    # Mentions without a connect command stay non-binding.
    assert extract_connect_code("@_user_1 hello") is None
    # Mention-only / empty input yields no code (boundary guard).
    assert extract_connect_code("@bot") is None
    assert extract_connect_code("") is None
    # Connect not at the command position after mentions does not bind.
    assert extract_connect_code("please @bot /connect leaked") is None
    # Mid-sentence /connect must not bind (unchanged).
    assert extract_connect_code("hi /connect abc123") is None

    channel = _StubChannel(name="stub", bus=MessageBus(), config={"connection_repo": object()})
    assert channel._pending_connect_code("@_user_1 /connect via-base") == "via-base"


def test_bare_connect_without_slash_does_not_bind():
    """A message that merely starts with the word "connect" is normal chat.

    Every other channel control command requires a leading slash
    (``is_known_channel_command`` only matches ``/``-prefixed tokens, and
    ``KNOWN_CHANNEL_COMMANDS`` holds only slash forms), so a bare ``connect``
    must not be treated as ``/connect <code>`` and swallow the next word as a
    bind code — otherwise "connect the database to the api" binds to "the".
    """
    assert extract_connect_code("connect the database to the api") is None
    assert extract_connect_code("connect abc") is None
    assert extract_connect_code("@bot connect abc") is None
    # The real slash command still binds, including after a mention prefix.
    assert extract_connect_code("/connect abc") == "abc"
    assert extract_connect_code("@bot /connect abc") == "abc"


def test_pending_connect_code_is_none_when_connections_disabled():
    # With no connection repo, binding is not configured and connect codes are
    # ignored so the message falls through to normal handling.
    channel = _StubChannel(name="stub", bus=MessageBus(), config={})
    assert channel._pending_connect_code("/connect abc123") is None
    assert channel._pending_connect_code("@bot /connect abc123") is None


async def _make_repo(tmp_path, name: str):
    from deerflow.persistence.channel_connections import ChannelConnectionRepository
    from deerflow.persistence.engine import get_session_factory, init_engine

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / f'{name}.db'}", sqlite_dir=str(tmp_path))
    return ChannelConnectionRepository(get_session_factory())


async def _seed_state(repo, provider: str, state: str, owner_user_id: str = "deerflow-user-1", *, metadata=None) -> None:
    await repo.create_oauth_state(
        owner_user_id=owner_user_id,
        provider=provider,
        state=state,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        metadata=metadata,
    )


@pytest.mark.parametrize(
    ("chat_type", "preferred_name", "expected_name"),
    [("p2p", "Release team", None), ("group", " Release  team ", "Release team"), ("group", None, "Platform group")],
)
def test_feishu_connect_command_binds_identity(tmp_path, chat_type, preferred_name, expected_name):
    import anyio

    from app.channels.feishu import FeishuChannel

    async def go():
        repo = await _make_repo(tmp_path, "feishu")
        state = "feishu-bind-code"
        await _seed_state(repo, "feishu", state, metadata={"notification_group_name": preferred_name} if preferred_name else None)
        channel = FeishuChannel(
            bus=MessageBus(),
            config={"app_id": "app", "app_secret": "secret", "connection_repo": repo},
        )
        channel._reply_card = AsyncMock()
        channel._get_group_name = AsyncMock(return_value="Platform group")

        binding = dict(
            message_id="om-message-1",
            chat_id="oc-chat-1",
            user_id="ou-user-1",
            code=state,
            chat_type=chat_type,
        )
        handled = await channel._bind_connection_from_connect_code(**binding)

        connections = await repo.list_connections("deerflow-user-1")
        assert handled is True
        assert len(connections) == 1
        assert connections[0]["provider"] == "feishu"
        assert await repo.get_binding_connection_id(owner_user_id="deerflow-user-1", provider="feishu", attempt_id=repo.hash_state(state)) == connections[0]["id"]
        assert connections[0]["external_account_id"] == "ou-user-1"
        assert connections[0]["workspace_id"] == "oc-chat-1"
        assert connections[0]["workspace_name"] == expected_name
        assert connections[0]["metadata"] == {"chat_id": "oc-chat-1", "message_id": "om-message-1", "chat_type": chat_type}
        channel._reply_card.assert_awaited_once_with("om-message-1", "Feishu connected to DeerFlow.")
        await channel._bind_connection_from_connect_code(**binding)
        channel._reply_card.assert_awaited_with("om-message-1", "Feishu connection request was already processed.")
        assert channel._get_group_name.await_count == int(chat_type == "group" and preferred_name is None)
        await close_engine()

    anyio.run(go)


def test_feishu_connect_replies_follow_the_code_owner_language(tmp_path, monkeypatch):
    """Success speaks the binding owner's web UI language; an invalid code has no owner yet."""
    import anyio

    from app.channels.feishu import FeishuChannel
    from app.channels.reply_locale import ReplyLocaleResolver

    lookups = []

    class _Preferences:  # stands in for the user_preferences table
        def __init__(self, sessions):
            self.sessions = sessions

        async def get(self, user_id):
            lookups.append((user_id, self.sessions))
            return {"locale": "zh-CN"} if user_id == "deerflow-user-1" else {}

    monkeypatch.setattr("app.channels.reply_locale.UserPreferencesRepository", _Preferences)

    async def go():
        repo = await _make_repo(tmp_path, "feishu-zh")
        state = "feishu-bind-code-zh"
        await _seed_state(repo, "feishu", state)
        channel = FeishuChannel(
            bus=MessageBus(),
            config={
                "app_id": "app",
                "app_secret": "secret",
                "connection_repo": repo,
                # What ChannelService injects: the shared database, configured default en-US.
                "reply_locale": ReplyLocaleResolver(session_factory=repo.session_factory, default_locale="en-US"),
            },
        )
        channel._reply_card = AsyncMock()

        await channel._bind_connection_from_connect_code(message_id="om-1", chat_id="oc-chat-1", user_id="ou-user-1", code=state)
        await channel._bind_connection_from_connect_code(message_id="om-1", chat_id="oc-chat-1", user_id="ou-user-1", code=state)
        await channel._bind_connection_from_connect_code(message_id="om-2", chat_id="oc-chat-1", user_id="ou-user-1", code=state)

        assert [call.args for call in channel._reply_card.await_args_list] == [
            ("om-1", "飞书已连接到 DeerFlow。"),
            ("om-1", "这次飞书绑定请求已处理。"),
            # The code is spent: no owner is known, so the configured default applies.
            ("om-2", "Feishu connection code is invalid or expired."),
        ]
        assert lookups == [("deerflow-user-1", repo.session_factory)] * 2
        await close_engine()

    anyio.run(go)


def test_dingtalk_connect_command_binds_identity(tmp_path):
    import anyio

    from app.channels.dingtalk import _CONVERSATION_TYPE_GROUP, DingTalkChannel

    async def go():
        repo = await _make_repo(tmp_path, "dingtalk")
        state = "dingtalk-bind-code"
        await _seed_state(repo, "dingtalk", state)
        channel = DingTalkChannel(
            bus=MessageBus(),
            config={"client_id": "client", "client_secret": "secret", "connection_repo": repo},
        )
        channel._send_connection_reply = AsyncMock()

        binding = dict(
            conversation_type=_CONVERSATION_TYPE_GROUP,
            sender_staff_id="staff-user-1",
            sender_nick="Alice",
            conversation_id="cid-group-1",
            message_id="ding-message-1",
            code=state,
        )
        handled = await channel._bind_connection_from_connect_code(**binding)

        connections = await repo.list_connections("deerflow-user-1")
        assert handled is True
        assert len(connections) == 1
        assert connections[0]["provider"] == "dingtalk"
        assert await repo.get_binding_connection_id(owner_user_id="deerflow-user-1", provider="dingtalk", attempt_id=repo.hash_state(state)) == connections[0]["id"]
        assert connections[0]["external_account_id"] == "staff-user-1"
        assert connections[0]["external_account_name"] == "Alice"
        assert connections[0]["workspace_id"] == "cid-group-1"
        channel._send_connection_reply.assert_awaited_once()
        await channel._bind_connection_from_connect_code(**binding)
        channel._send_connection_reply.assert_awaited_with(_CONVERSATION_TYPE_GROUP, "staff-user-1", "cid-group-1", "DingTalk connection request was already processed.")
        await close_engine()

    anyio.run(go)


def test_wechat_connect_command_binds_identity(tmp_path):
    import anyio

    from app.channels.wechat import WechatChannel

    async def go():
        repo = await _make_repo(tmp_path, "wechat")
        state = "wechat-bind-code"
        await _seed_state(repo, "wechat", state)
        channel = WechatChannel(
            bus=MessageBus(),
            config={"bot_token": "token", "connection_repo": repo},
        )
        channel._send_connection_reply = AsyncMock()
        channel._remember_notification_context = AsyncMock()

        message = {
            "message_type": 1,
            "message_id": "wechat-message-1",
            "from_user_id": "wx-user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": f"/connect {state}"}}],
        }
        await channel._handle_update(message)

        connections = await repo.list_connections("deerflow-user-1")
        assert len(connections) == 1
        assert connections[0]["provider"] == "wechat"
        assert await repo.get_binding_connection_id(owner_user_id="deerflow-user-1", provider="wechat", attempt_id=repo.hash_state(state)) == connections[0]["id"]
        assert connections[0]["external_account_id"] == "wx-user-1"
        assert connections[0]["workspace_id"] == "wx-user-1"
        channel._send_connection_reply.assert_awaited_once_with("wx-user-1", "ctx-1", "WeChat connected to DeerFlow.")
        assert await repo.disconnect_connection(connection_id=connections[0]["id"], owner_user_id="deerflow-user-1")
        await channel._handle_update(message)
        channel._send_connection_reply.assert_awaited_with("wx-user-1", "ctx-1", "WeChat connection request was already processed.")
        channel._remember_notification_context.assert_awaited_once()
        assert (await repo.list_connections("deerflow-user-1"))[0]["status"] == "revoked"
        await close_engine()

    anyio.run(go)


def test_wecom_connect_command_binds_identity(tmp_path):
    import anyio

    from app.channels.wecom import WeComChannel

    async def go():
        repo = await _make_repo(tmp_path, "wecom")
        state = "wecom-bind-code"
        await _seed_state(repo, "wecom", state)
        channel = WeComChannel(
            bus=MessageBus(),
            config={"bot_id": "bot", "bot_secret": "secret", "connection_repo": repo},
        )
        channel._ws_client = MagicMock()
        channel._ws_client.reply = AsyncMock()
        frame = {"body": {"aibotid": "bot-1", "chattype": "single", "msgid": "wecom-message-1"}}

        handled = await channel._bind_connection_from_connect_code(
            frame=frame,
            user_id="wecom-user-1",
            code=state,
        )

        connections = await repo.list_connections("deerflow-user-1")
        assert handled is True
        assert len(connections) == 1
        assert connections[0]["provider"] == "wecom"
        assert connections[0]["external_account_id"] == "wecom-user-1"
        assert connections[0]["workspace_id"] == "bot-1"
        assert await repo.get_binding_connection_id(owner_user_id="deerflow-user-1", provider="wecom", attempt_id=repo.hash_state(state)) == connections[0]["id"]
        channel._ws_client.reply.assert_awaited_once_with(frame, {"msgtype": "text", "text": {"content": "WeCom connected to DeerFlow."}})
        await channel._bind_connection_from_connect_code(frame=frame, user_id="wecom-user-1", code=state)
        channel._ws_client.reply.assert_awaited_with(frame, {"msgtype": "text", "text": {"content": "WeCom connection request was already processed."}})
        await close_engine()

    anyio.run(go)


def test_additional_channels_attach_owner_identity(tmp_path):
    import anyio

    from app.channels.dingtalk import _CONVERSATION_TYPE_GROUP, DingTalkChannel
    from app.channels.feishu import FeishuChannel
    from app.channels.wechat import WechatChannel
    from app.channels.wecom import WeComChannel

    async def go():
        repo = await _make_repo(tmp_path, "additional-identity")
        await repo.upsert_connection(
            owner_user_id="deerflow-user-1",
            provider="feishu",
            external_account_id="ou-user-1",
            workspace_id="oc-chat-1",
        )
        await repo.upsert_connection(
            owner_user_id="deerflow-user-1",
            provider="dingtalk",
            external_account_id="staff-user-1",
            workspace_id="cid-group-1",
        )
        await repo.upsert_connection(
            owner_user_id="deerflow-user-1",
            provider="wechat",
            external_account_id="wx-user-1",
            workspace_id="wx-user-1",
        )
        await repo.upsert_connection(
            owner_user_id="deerflow-user-1",
            provider="wecom",
            external_account_id="wecom-user-1",
            workspace_id="bot-1",
        )

        cases = [
            (
                FeishuChannel(bus=MessageBus(), config={"connection_repo": repo}),
                InboundMessage(channel_name="feishu", chat_id="oc-chat-1", user_id="ou-user-1", text="hello"),
            ),
            (
                DingTalkChannel(bus=MessageBus(), config={"connection_repo": repo}),
                InboundMessage(
                    channel_name="dingtalk",
                    chat_id="cid-group-1",
                    user_id="staff-user-1",
                    text="hello",
                    metadata={
                        "conversation_type": _CONVERSATION_TYPE_GROUP,
                        "conversation_id": "cid-group-1",
                    },
                ),
            ),
            (
                WechatChannel(bus=MessageBus(), config={"connection_repo": repo}),
                InboundMessage(channel_name="wechat", chat_id="wx-user-1", user_id="wx-user-1", text="hello"),
            ),
            (
                WeComChannel(bus=MessageBus(), config={"connection_repo": repo}),
                InboundMessage(
                    channel_name="wecom",
                    chat_id="wecom-user-1",
                    user_id="wecom-user-1",
                    text="hello",
                    metadata={"aibotid": "bot-1"},
                ),
            ),
        ]

        for channel, inbound in cases:
            attached = await channel._attach_connection_identity(inbound)
            assert attached.owner_user_id == "deerflow-user-1"
            assert attached.connection_id
            assert (
                attached.workspace_id
                == {
                    "feishu": "oc-chat-1",
                    "dingtalk": "cid-group-1",
                    "wechat": "wx-user-1",
                    "wecom": "bot-1",
                }[channel.name]
            )

        await close_engine()

    anyio.run(go)
