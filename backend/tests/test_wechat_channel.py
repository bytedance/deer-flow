"""Tests for the WeChat IM channel."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

import pytest

from app.channels.message_bus import InboundMessageType, MessageBus, OutboundMessage

_POSIX_MODE_BITS_REASON = "Windows chmod only toggles the read-only bit, so the 0o600 mode asserted here is never observable"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _MockResponse:
    def __init__(self, payload: dict[str, Any], content: bytes | None = None):
        self._payload = payload
        self.content = content or b""
        self.headers = payload.get("headers", {}) if isinstance(payload, dict) else {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _MockAsyncClient:
    def __init__(
        self,
        responses: list[dict[str, Any]] | None = None,
        post_calls: list[dict[str, Any]] | None = None,
        get_calls: list[dict[str, Any]] | None = None,
        put_calls: list[dict[str, Any]] | None = None,
        get_responses: list[dict[str, Any]] | None = None,
        post_responses: list[dict[str, Any]] | None = None,
        put_responses: list[dict[str, Any]] | None = None,
        **kwargs,
    ):
        self._responses = list(responses or [])
        self._post_responses = list(post_responses or self._responses)
        self._get_responses = list(get_responses or [])
        self._put_responses = list(put_responses or [])
        self._post_calls = post_calls
        self._get_calls = get_calls
        self._put_calls = put_calls
        self.kwargs = kwargs

    async def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        **kwargs,
    ):
        if self._post_calls is not None:
            self._post_calls.append({"url": url, "json": json or {}, "headers": headers or {}, **kwargs})
        payload = self._post_responses.pop(0) if self._post_responses else {"ret": 0}
        return _MockResponse(payload)

    async def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, Any] | None = None, **kwargs):
        if self._get_calls is not None:
            self._get_calls.append({"url": url, "params": params or {}, "headers": headers or {}, **kwargs})
        payload = self._get_responses.pop(0) if self._get_responses else {"ret": 0}
        return _MockResponse(payload)

    async def put(self, url: str, content: bytes, headers: dict[str, Any] | None = None, **kwargs):
        if self._put_calls is not None:
            self._put_calls.append({"url": url, "content": content, "headers": headers or {}, **kwargs})
        payload = self._put_responses.pop(0) if self._put_responses else {"ret": 0}
        return _MockResponse(payload)

    async def aclose(self) -> None:
        return None


def test_timing_config_requires_positive_finite_values():
    from app.channels.wechat import WechatChannel

    timing_defaults = {
        "polling_timeout": WechatChannel.DEFAULT_POLLING_TIMEOUT,
        "polling_retry_delay": WechatChannel.DEFAULT_RETRY_DELAY,
        "qrcode_poll_interval": WechatChannel.DEFAULT_QRCODE_POLL_INTERVAL,
        "qrcode_poll_timeout": WechatChannel.DEFAULT_QRCODE_POLL_TIMEOUT,
    }
    attributes = {
        "polling_timeout": "_polling_timeout",
        "polling_retry_delay": "_retry_delay",
        "qrcode_poll_interval": "_qrcode_poll_interval",
        "qrcode_poll_timeout": "_qrcode_poll_timeout",
    }

    for invalid in (0, -1, float("nan"), float("inf"), float("-inf"), 10**1000, True, False):
        channel = WechatChannel(
            bus=MessageBus(),
            config={"bot_token": "test-token", **dict.fromkeys(timing_defaults, invalid)},
        )
        assert {key: getattr(channel, attributes[key]) for key in timing_defaults} == timing_defaults

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", "polling_retry_delay": "0.25"})
    assert channel._retry_delay == 0.25


def test_byte_limit_config_rejects_values_that_are_not_counts():
    from app.channels.wechat import WechatChannel

    limit_defaults = {
        "max_inbound_image_bytes": WechatChannel.DEFAULT_MAX_IMAGE_BYTES,
        "max_outbound_image_bytes": WechatChannel.DEFAULT_MAX_OUTBOUND_IMAGE_BYTES,
        "max_inbound_file_bytes": WechatChannel.DEFAULT_MAX_INBOUND_FILE_BYTES,
        "max_outbound_file_bytes": WechatChannel.DEFAULT_MAX_OUTBOUND_FILE_BYTES,
    }

    # A bool is an int subclass, so a bare int() turns `true` into a one-byte
    # limit that drops every attachment; `.inf` used to raise OverflowError out
    # of the constructor and stop the channel from starting at all.
    for invalid in (True, False, 3.5, float("nan"), float("inf"), float("-inf"), "abc", None):
        channel = WechatChannel(
            bus=MessageBus(),
            config={"bot_token": "test-token", **dict.fromkeys(limit_defaults, invalid)},
        )
        assert {key: getattr(channel, f"_{key}") for key in limit_defaults} == limit_defaults

    # A literal 0 stays "no limit" and integral shapes are still read.
    channel = WechatChannel(
        bus=MessageBus(),
        config={"bot_token": "test-token", **dict.fromkeys(limit_defaults, 0)},
    )
    assert {key: getattr(channel, f"_{key}") for key in limit_defaults} == dict.fromkeys(limit_defaults, 0)

    channel = WechatChannel(
        bus=MessageBus(),
        config={"bot_token": "test-token", "max_inbound_image_bytes": "2048", "max_outbound_file_bytes": 4096.0},
    )
    assert channel._max_inbound_image_bytes == 2048
    assert channel._max_outbound_file_bytes == 4096


def test_qrcode_bot_type_shares_the_integer_coercer():
    """The second caller of ``_coerce_int`` has no "0 = no limit" sentinel.

    ``qrcode_bot_type`` reads through the same helper as the byte limits, so
    tightening it applies here too: a bool used to become bot type 1 and a
    fractional float was truncated to 1, both of which reach the API as a bot
    type the operator never configured. Neither shape is documented for this
    key, so the default bot type is the honest answer.
    """
    from app.channels.wechat import WechatChannel

    for invalid in (True, False, 1.5, float("nan"), float("inf"), "abc", None):
        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", "qrcode_bot_type": invalid})
        assert channel._qrcode_bot_type == WechatChannel.DEFAULT_QRCODE_BOT_TYPE

    # Integral shapes still read through unchanged. A literal `0` is kept even
    # though `False` falls back above: this key has no "0 = no limit" sentinel,
    # so an explicit `0` is an operator's choice rather than an absent value and
    # it goes out as-is (wechat.py:925). The asymmetry is deliberate.
    for value, expected in ((1, 1), ("2", 2), (4.0, 4), (0, 0)):
        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", "qrcode_bot_type": value})
        assert channel._qrcode_bot_type == expected


def test_qrcode_status_uses_dedicated_request_timeout():
    from app.channels.wechat import WechatChannel

    async def go():
        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "test-token"})
        request = AsyncMock(return_value={"status": "wait"})
        channel._request_public_get_json = request  # type: ignore[method-assign]

        await channel.request_login_status("qr-token")

        request.assert_awaited_once_with(
            "/ilink/bot/get_qrcode_status",
            params={"qrcode": "qr-token"},
            timeout=WechatChannel.DEFAULT_QRCODE_STATUS_TIMEOUT,
        )

    _run(go())


def test_qrcode_poll_request_timeout_is_bounded_by_remaining_deadline(monkeypatch):
    from app.channels import wechat as wechat_module
    from app.channels.wechat import WechatChannel

    async def go():
        channel = WechatChannel(
            bus=MessageBus(),
            config={"bot_token": "test-token", "qrcode_poll_timeout": 10},
        )
        channel.request_login_qrcode = AsyncMock(return_value={"qrcode": "qr-token"})  # type: ignore[method-assign]
        channel.request_login_status = AsyncMock(  # type: ignore[method-assign]
            return_value={"status": "confirmed", "bot_token": "bound-token"}
        )
        channel._save_auth_state_drained = AsyncMock(return_value={"status": "confirmed"})  # type: ignore[method-assign]

        monotonic_values = iter([0.0, 9.0])
        monkeypatch.setattr(wechat_module, "_monotonic", lambda: next(monotonic_values))

        result = await channel._bind_via_qrcode()

        assert result == {"status": "confirmed"}
        channel.request_login_status.assert_awaited_once_with("qr-token", timeout=1.0)

    _run(go())


def test_qrcode_poll_request_is_cancelled_at_total_deadline(monkeypatch):
    from app.channels import wechat as wechat_module
    from app.channels.wechat import WechatChannel

    async def go():
        channel = WechatChannel(
            bus=MessageBus(),
            config={"bot_token": "test-token", "qrcode_poll_timeout": 1},
        )
        channel.request_login_qrcode = AsyncMock(return_value={"qrcode": "qr-token"})  # type: ignore[method-assign]

        async def request_status(_qrcode, **_kwargs):
            await asyncio.sleep(10)

        channel.request_login_status = request_status  # type: ignore[method-assign]
        save_auth_state = AsyncMock(return_value={"status": "timeout"})
        channel._save_auth_state_drained = save_auth_state  # type: ignore[method-assign]

        monotonic_values = iter([0.0, 0.0])
        monkeypatch.setattr(wechat_module, "_monotonic", lambda: next(monotonic_values))

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(channel._bind_via_qrcode(), timeout=2)

        assert save_auth_state.await_args_list[-1].kwargs["status"] == "timeout"

    _run(go())


def test_handle_update_publishes_private_chat_message():
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token"})
        await channel._handle_update(
            {
                "message_type": 1,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-1",
                "item_list": [{"type": 1, "text_item": {"text": "hello from wechat"}}],
            }
        )

        assert len(published) == 1
        inbound = published[0]
        assert inbound.chat_id == "wx-user-1"
        assert inbound.user_id == "wx-user-1"
        assert inbound.text == "hello from wechat"
        assert inbound.msg_type == InboundMessageType.CHAT
        assert inbound.topic_id is None
        assert inbound.metadata["context_token"] == "ctx-1"
        assert channel._context_tokens_by_chat["wx-user-1"] == "ctx-1"

    _run(go())


def test_handle_update_downloads_inbound_image(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"fake-image-bytes"
        aes_key = b"1234567890abcdef"

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_image_file"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 101,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-img-1",
                "item_list": [
                    {
                        "type": 2,
                        "image_item": {
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/image.bin"},
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        inbound = published[0]
        assert inbound.text == ""
        assert len(inbound.files) == 1
        file_info = inbound.files[0]
        assert file_info["source"] == "wechat"
        assert file_info["message_item_type"] == 2
        stored = Path(file_info["path"])
        assert stored.exists()
        assert stored.read_bytes() == plaintext

    _run(go())


def test_handle_update_downloads_inbound_png_with_png_extension(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"\x89PNG\r\n\x1a\n" + b"png-body"
        aes_key = b"1234567890abcdef"

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_image_file"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 303,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-img-png",
                "item_list": [
                    {
                        "type": 2,
                        "image_item": {
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/image.bin"},
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        file_info = published[0].files[0]
        assert file_info["filename"].endswith(".png")
        assert file_info["mime_type"] == "image/png"

    _run(go())


def test_handle_update_preserves_text_and_ref_msg_with_image(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"img-2"
        aes_key = b"1234567890abcdef"
        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_image_file"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 202,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-img-2",
                "item_list": [
                    {"type": 1, "text_item": {"text": "look at this"}},
                    {
                        "type": 2,
                        "ref_msg": {"title": "quoted", "message_item": {"type": 1}},
                        "image_item": {
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/image2.bin"},
                        },
                    },
                ],
            }
        )

        assert len(published) == 1
        inbound = published[0]
        assert inbound.text == "look at this"
        assert len(inbound.files) == 1
        assert inbound.metadata["ref_msg"]["title"] == "quoted"

    _run(go())


def test_handle_update_skips_image_without_url_or_key(tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})

        await channel._handle_update(
            {
                "message_type": 1,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-img-3",
                "item_list": [
                    {
                        "type": 2,
                        "image_item": {"media": {}},
                    }
                ],
            }
        )

        assert published == []

    _run(go())


def test_handle_update_routes_slash_command_as_command():
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token"})
        await channel._handle_update(
            {
                "message_type": 1,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-2",
                "item_list": [{"type": 1, "text_item": {"text": "/status"}}],
            }
        )

        assert len(published) == 1
        assert published[0].msg_type == InboundMessageType.COMMAND

    _run(go())


def test_allowed_users_filter_blocks_non_whitelisted_sender():
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "allowed_users": ["allowed-user"]})
        await channel._handle_update(
            {
                "message_type": 1,
                "from_user_id": "blocked-user",
                "context_token": "ctx-3",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
            }
        )

        assert published == []

    _run(go())


class TestWechatAllowedUsers:
    """A restriction the operator configured must never silently open the bot."""

    @staticmethod
    def _channel(config_extra: dict) -> Any:
        from app.channels.wechat import WechatChannel

        return WechatChannel(bus=MessageBus(), config={"bot_token": "test-token", **config_extra})

    @pytest.mark.parametrize(
        "config_extra",
        [{}, {"allowed_users": None}, {"allowed_users": []}, {"allowed_users": ()}, {"allowed_users": set()}, {"allowed_users": frozenset()}, {"allowed_users": " "}],
    )
    def test_unset_or_empty_allowlist_allows_everyone_without_warning(self, config_extra, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
            channel = self._channel(config_extra)

        assert channel._check_user("wxid-alice")
        assert channel._check_user("wxid-bob")
        assert caplog.records == []

    @pytest.mark.parametrize("collection", [list, tuple, set, frozenset])
    def test_listed_ids_are_allowed_and_others_denied(self, collection):
        channel = self._channel({"allowed_users": collection(["wxid-alice", "wxid-bob"])})

        assert channel._check_user("wxid-alice")
        assert channel._check_user("wxid-bob")
        assert not channel._check_user("wxid-stranger")

    @pytest.mark.parametrize("allowed_users", ["wxid-alice", 12345], ids=["str", "int"])
    def test_scalar_user_id_is_one_entry_not_its_characters(self, allowed_users):
        channel = self._channel({"allowed_users": allowed_users})

        expected = str(allowed_users)
        assert channel._check_user(expected)
        assert not channel._check_user(expected[0])

    @pytest.mark.parametrize("bad_entry", ["", "   ", None, True, 1.5, float("nan"), {"wxid-bob": True}])
    def test_unparseable_entry_is_dropped_with_warning(self, bad_entry, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
            channel = self._channel({"allowed_users": ["wxid-alice", bad_entry]})

        assert channel._check_user("wxid-alice")
        assert not channel._check_user("wxid-stranger")
        assert repr(bad_entry) in caplog.text

    @pytest.mark.parametrize(
        "allowed_users",
        [[""], [None], [True], ["   "], 1.5, True, {"wxid-alice": True}, {}, float("nan"), float("inf"), float("-inf")],
    )
    def test_allowlist_without_a_parseable_entry_denies_everyone(self, allowed_users, caplog):
        with caplog.at_level(logging.ERROR, logger="app.channels.wechat"):
            channel = self._channel({"allowed_users": allowed_users})

        assert not channel._check_user("wxid-alice")
        assert not channel._check_user("wxid-bob")
        assert any(record.levelno == logging.ERROR for record in caplog.records)

    def test_scalar_allowlist_admits_the_id_and_not_a_character(self):
        from app.channels.wechat import WechatChannel

        async def go():
            bus = MessageBus()
            published = []

            async def capture(msg):
                published.append(msg)

            bus.publish_inbound = capture  # type: ignore[method-assign]
            channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "allowed_users": "wxid-alice"})
            await channel._handle_update(
                {
                    "message_type": 1,
                    "from_user_id": "w",
                    "context_token": "ctx-char",
                    "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
                }
            )
            await channel._handle_update(
                {
                    "message_type": 1,
                    "from_user_id": "wxid-alice",
                    "context_token": "ctx-user",
                    "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
                }
            )
            assert [msg.user_id for msg in published] == ["wxid-alice"]

        _run(go())

    def test_padded_id_matches_the_stripped_value(self):
        channel = self._channel({"allowed_users": ["  wxid-alice  "]})

        assert channel._check_user("wxid-alice")
        assert not channel._check_user("wxid-stranger")

    def test_integer_valued_float_is_integer_text_and_numeric_strings_stay_literal(self):
        number = self._channel({"allowed_users": 12345.0})
        assert number._check_user("12345")
        assert not number._check_user("12345.0")
        assert not number._check_user("1")

        literal = self._channel({"allowed_users": "12345.0"})
        assert literal._check_user("12345.0")
        assert not literal._check_user("12345")

        nan_text = self._channel({"allowed_users": "nan"})
        assert nan_text._check_user("nan")

    def test_set_of_ids_allows_members_and_mapping_does_not_allow_its_keys(self):
        listed = self._channel({"allowed_users": {"wxid-alice"}})
        assert listed._check_user("wxid-alice")
        assert not listed._check_user("wxid-stranger")

        mapping = self._channel({"allowed_users": {"wxid-alice": True}})
        assert mapping._allowed_users == frozenset()
        assert not mapping._check_user("wxid-alice")

    @pytest.mark.parametrize("separator", [",", ", ", " ", "\t", "\n", "\u2003"])
    def test_scalar_ids_with_separators_warn_but_remain_one_id(self, separator, caplog):
        literal_id = f"wxid-alice{separator}wxid-bob"
        with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
            channel = self._channel({"allowed_users": literal_id})

        assert channel._check_user(literal_id)
        assert not channel._check_user("wxid-alice")
        assert not channel._check_user("wxid-bob")
        assert not channel._check_user("w")
        assert "one literal user ID" in caplog.text
        assert "YAML list" in caplog.text
        assert "wxid-alice" not in caplog.text
        assert "wxid-bob" not in caplog.text

    @pytest.mark.parametrize("user_id", ["wxid-alice", " \twxid-alice\n "])
    def test_scalar_id_padding_does_not_warn(self, user_id, caplog):
        with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
            channel = self._channel({"allowed_users": user_id})

        assert channel._check_user("wxid-alice")
        assert caplog.records == []

    def test_gate_uses_ilink_user_id_and_skips_media_for_strangers(self):
        async def go():
            bus = MessageBus()
            published = []

            async def capture(msg):
                published.append(msg)

            bus.publish_inbound = capture  # type: ignore[method-assign]
            channel = self._channel({"allowed_users": ["wxid-alice"]})
            channel.bus = bus
            channel._extract_inbound_files = AsyncMock(return_value=[])  # type: ignore[method-assign]
            stranger = {
                "message_type": 1,
                "ilink_user_id": "wxid-stranger",
                "context_token": "ctx-stranger",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}, {"type": 2, "image_item": {"media": {}}}],
            }
            member = {
                "message_type": 1,
                "ilink_user_id": "wxid-alice",
                "context_token": "ctx-alice",
                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
            }
            await channel._handle_update(stranger)
            await channel._handle_update(member)

            assert [msg.user_id for msg in published] == ["wxid-alice"]
            channel._extract_inbound_files.assert_awaited_once_with(member)

        _run(go())

    def test_unreadable_allowlist_drops_chat_and_command_before_media_download(self):
        async def go():
            bus = MessageBus()
            published = []

            async def capture(msg):
                published.append(msg)

            bus.publish_inbound = capture  # type: ignore[method-assign]
            channel = self._channel({"allowed_users": [""]})
            channel.bus = bus
            channel._extract_inbound_files = AsyncMock(return_value=[{"name": "pic"}])  # type: ignore[method-assign]
            for text in ("hello", "/status"):
                await channel._handle_update(
                    {
                        "message_type": 1,
                        "from_user_id": "wxid-stranger",
                        "context_token": "ctx-denied",
                        "item_list": [{"type": 1, "text_item": {"text": text}}, {"type": 2, "image_item": {"media": {}}}],
                    }
                )

            assert published == []
            channel._extract_inbound_files.assert_not_awaited()

        _run(go())

    def test_connect_code_is_consumed_when_allowlist_denies_everyone(self):
        async def go():
            bus = MessageBus()
            published = []

            async def capture(msg):
                published.append(msg)

            bus.publish_inbound = capture  # type: ignore[method-assign]
            channel = self._channel({"allowed_users": [""], "connection_repo": object()})
            channel.bus = bus
            channel._bind_connection_from_connect_code = AsyncMock(return_value=True)  # type: ignore[method-assign]
            channel._extract_inbound_files = AsyncMock(return_value=[{"name": "pic"}])  # type: ignore[method-assign]
            await channel._handle_update(
                {
                    "message_type": 1,
                    "from_user_id": "wxid-stranger",
                    "context_token": "ctx-connect",
                    "msg_id": "wx-message",
                    "item_list": [{"type": 1, "text_item": {"text": "/connect one-time-fixture"}}],
                }
            )

            channel._bind_connection_from_connect_code.assert_awaited_once_with(
                chat_id="wxid-stranger",
                context_token="ctx-connect",
                message_id="wx-message",
                code="one-time-fixture",
            )
            channel._extract_inbound_files.assert_not_awaited()
            assert published == []

        _run(go())


def test_connect_code_bypasses_allowed_users_filter(tmp_path: Path):
    from app.channels.wechat import WechatChannel
    from deerflow.persistence.channel_connections import ChannelConnectionRepository, ChannelCredentialCipher
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine

    async def go():
        from datetime import UTC, datetime, timedelta

        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'wechat.db'}", sqlite_dir=str(tmp_path))
        try:
            repo = ChannelConnectionRepository(
                get_session_factory(),
                cipher=ChannelCredentialCipher.from_key("wechat-secret"),
            )
            code = "wechat-bind-code"
            await repo.create_oauth_state(
                owner_user_id="deerflow-user-1",
                provider="wechat",
                state=code,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )

            bus = MessageBus()
            published = []

            async def capture(msg):
                published.append(msg)

            bus.publish_inbound = capture  # type: ignore[method-assign]

            # The newcomer ("blocked-user") is not in allowed_users yet, but a valid
            # /connect code must still bootstrap their first bind.
            channel = WechatChannel(
                bus=bus,
                config={"bot_token": "test-token", "allowed_users": ["allowed-user"], "connection_repo": repo},
            )
            channel._send_connection_reply = AsyncMock()  # type: ignore[method-assign]

            await channel._handle_update(
                {
                    "message_type": 1,
                    "from_user_id": "blocked-user",
                    "context_token": "ctx-connect",
                    "item_list": [{"type": 1, "text_item": {"text": f"/connect {code}"}}],
                }
            )

            connections = await repo.list_connections("deerflow-user-1")
            assert len(connections) == 1
            assert connections[0]["provider"] == "wechat"
            assert connections[0]["external_account_id"] == "blocked-user"
            # The connect-code reply was sent and no normal inbound was published.
            channel._send_connection_reply.assert_awaited_once()
            assert published == []
        finally:
            await close_engine()

    _run(go())


def test_send_uses_cached_context_token(monkeypatch):
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(responses=[{"ret": 0}], post_calls=post_calls, **kwargs)

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"

        await channel.send(
            OutboundMessage(
                channel_name="wechat",
                chat_id="wx-user-1",
                thread_id="thread-1",
                text="reply text",
            )
        )

        assert len(post_calls) == 1
        assert post_calls[0]["url"].endswith("/ilink/bot/sendmessage")
        assert post_calls[0]["json"]["msg"]["to_user_id"] == "wx-user-1"
        assert post_calls[0]["json"]["msg"]["context_token"] == "ctx-send"
        assert post_calls[0]["headers"]["Authorization"] == "Bearer bot-token"
        assert post_calls[0]["headers"]["AuthorizationType"] == "ilink_bot_token"
        assert "X-WECHAT-UIN" in post_calls[0]["headers"]
        assert "iLink-App-ClientVersion" in post_calls[0]["headers"]

    _run(go())


def test_send_rejects_a_nonzero_errcode_even_when_ret_is_zero():
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ret": 0, "errcode": 40001, "errmsg": "context-token-leaked"})

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"
        try:
            with pytest.raises(RuntimeError, match=r"iLink sendmessage was not acknowledged \(ret=0 errcode=40001\)") as excinfo:
                await channel.send(
                    OutboundMessage(
                        channel_name="wechat",
                        chat_id="wx-user-1",
                        thread_id="thread-1",
                        text="reply text",
                    ),
                    _max_retries=1,
                )
        finally:
            await channel._client.aclose()

        assert len(requests) == 1
        assert requests[0].url.path.endswith("/ilink/bot/sendmessage")
        # The provider's errmsg can echo context credentials; it must not reach
        # the exception that the retry helper logs.
        assert "context-token-leaked" not in str(excinfo.value)

    _run(go())


def test_send_does_not_put_a_malformed_ack_code_into_the_error():
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        def handler(_request: httpx.Request) -> httpx.Response:
            # A malformed code is provider-controlled text and can echo a
            # context credential.
            return httpx.Response(200, json={"ret": "ctx-secret", "errcode": 40001})

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"
        try:
            with pytest.raises(RuntimeError) as excinfo:
                await channel.send(
                    OutboundMessage(
                        channel_name="wechat",
                        chat_id="wx-user-1",
                        thread_id="thread-1",
                        text="reply text",
                    ),
                    _max_retries=1,
                )
        finally:
            await channel._client.aclose()

        assert "ctx-secret" not in str(excinfo.value)
        assert "ret=<str>" in str(excinfo.value)
        assert "errcode=40001" in str(excinfo.value)

    _run(go())


@pytest.mark.parametrize("payload", [{"ret": 0}, {"ret": 0, "errcode": 0}, {"ret": None, "errcode": 0}])
def test_send_accepts_omitted_and_zero_success_codes(payload):
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=payload)

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"
        try:
            await channel.send(
                OutboundMessage(
                    channel_name="wechat",
                    chat_id="wx-user-1",
                    thread_id="thread-1",
                    text="reply text",
                ),
                _max_retries=1,
            )
        finally:
            await channel._client.aclose()

        assert len(requests) == 1
        body = json.loads(requests[0].content)
        assert body["msg"]["to_user_id"] == "wx-user-1"
        assert body["msg"]["context_token"] == "ctx-send"

    _run(go())


@pytest.mark.parametrize("body", [b"null", b"[]", b'"text"'])
def test_send_rejects_a_non_object_acknowledgement(body):
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body, headers={"content-type": "application/json"})

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"
        try:
            with pytest.raises(RuntimeError, match="iLink response is not a JSON object"):
                await channel.send(
                    OutboundMessage(
                        channel_name="wechat",
                        chat_id="wx-user-1",
                        thread_id="thread-1",
                        text="reply text",
                    ),
                    _max_retries=1,
                )
        finally:
            await channel._client.aclose()

    _run(go())


def test_send_retries_a_rejected_acknowledgement_and_delivers():
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        responses = iter([{"ret": 0, "errcode": 40001}, {"ret": 0}])
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=next(responses))

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-send"
        channel._outbound_retry_delay = lambda attempt, exc: 0  # type: ignore[method-assign]
        try:
            await channel.send(
                OutboundMessage(
                    channel_name="wechat",
                    chat_id="wx-user-1",
                    thread_id="thread-1",
                    text="reply text",
                ),
                _max_retries=2,
            )
        finally:
            await channel._client.aclose()

        assert len(requests) == 2
        assert json.loads(requests[1].content)["msg"]["context_token"] == "ctx-send"

    _run(go())


def test_send_skips_when_context_token_missing(monkeypatch):
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(responses=[{"ret": 0}], post_calls=post_calls, **kwargs)

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        await channel.send(
            OutboundMessage(
                channel_name="wechat",
                chat_id="wx-user-1",
                thread_id="thread-1",
                text="reply text",
            )
        )

        assert post_calls == []

    _run(go())


def test_protocol_helpers_build_expected_values():
    from app.channels.wechat import (
        MessageItemType,
        UploadMediaType,
        _build_ilink_client_version,
        _build_wechat_uin,
        _encrypted_size_for_aes_128_ecb,
    )

    assert int(MessageItemType.TEXT) == 1
    assert int(UploadMediaType.FILE) == 3
    assert _build_ilink_client_version("1.0.11") == str((1 << 16) | 11)

    encoded = _build_wechat_uin()
    decoded = base64.b64decode(encoded).decode("utf-8")
    assert decoded.isdigit()

    assert _encrypted_size_for_aes_128_ecb(0) == 16
    assert _encrypted_size_for_aes_128_ecb(1) == 16
    assert _encrypted_size_for_aes_128_ecb(16) == 32


def test_aes_roundtrip_encrypts_and_decrypts():
    from app.channels.wechat import _decrypt_aes_128_ecb, _encrypt_aes_128_ecb

    key = b"1234567890abcdef"
    plaintext = b"hello-wechat-media"

    encrypted = _encrypt_aes_128_ecb(plaintext, key)
    assert encrypted != plaintext

    decrypted = _decrypt_aes_128_ecb(encrypted, key)
    assert decrypted == plaintext


def test_build_upload_request_supports_no_need_thumb():
    from app.channels.wechat import UploadMediaType, WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
    payload = channel._build_upload_request(
        filekey="file-key-1",
        media_type=UploadMediaType.IMAGE,
        to_user_id="wx-user-1",
        plaintext=b"image-bytes",
        aes_key=b"1234567890abcdef",
        no_need_thumb=True,
    )

    assert payload["filekey"] == "file-key-1"
    assert payload["media_type"] == 1
    assert payload["to_user_id"] == "wx-user-1"
    assert payload["rawsize"] == len(b"image-bytes")
    assert payload["filesize"] >= len(b"image-bytes")
    assert payload["no_need_thumb"] is True
    assert payload["aeskey"] == b"1234567890abcdef".hex()


def test_send_file_uploads_and_sends_image(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []
        put_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                put_calls=put_calls,
                post_responses=[
                    {
                        "ret": 0,
                        "upload_param": "enc-query-original",
                        "thumb_upload_param": "enc-query-thumb",
                        "upload_full_url": "https://cdn.example/upload-original",
                    },
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        image_path = tmp_path / "chart.png"
        image_path.write_bytes(b"png-binary-data")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-image-send"

        ok = await channel.send_file(
            OutboundMessage(
                channel_name="wechat",
                chat_id="wx-user-1",
                thread_id="thread-1",
                text="reply text",
            ),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/chart.png",
                actual_path=image_path,
                filename="chart.png",
                mime_type="image/png",
                size=image_path.stat().st_size,
                is_image=True,
            ),
        )

        assert ok is True
        assert len(post_calls) == 3
        assert post_calls[0]["url"].endswith("/ilink/bot/getuploadurl")
        assert post_calls[0]["json"]["media_type"] == 1
        assert post_calls[0]["json"]["no_need_thumb"] is True
        assert len(put_calls) == 0
        assert post_calls[1]["url"] == "https://cdn.example/upload-original"
        assert post_calls[2]["url"].endswith("/ilink/bot/sendmessage")
        image_item = post_calls[2]["json"]["msg"]["item_list"][0]["image_item"]
        assert image_item["media"]["encrypt_query_param"] == "enc-query-original"
        assert image_item["media"]["encrypt_type"] == 1
        assert image_item["mid_size"] > 0
        assert "thumb_media" not in image_item
        assert "aeskey" not in image_item
        assert base64.b64decode(image_item["media"]["aes_key"]).decode("utf-8") == post_calls[0]["json"]["aeskey"]

    _run(go())


def test_send_file_returns_false_without_upload_full_url(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                post_responses=[
                    {"ret": 0, "upload_param": "enc-query-only"},
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        image_path = tmp_path / "chart.png"
        image_path.write_bytes(b"png-binary-data")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-image-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/chart.png",
                actual_path=image_path,
                filename="chart.png",
                mime_type="image/png",
                size=image_path.stat().st_size,
                is_image=True,
            ),
        )

        assert ok is True
        assert len(post_calls) == 3
        assert post_calls[1]["url"].startswith("https://novac2c.cdn.weixin.qq.com/c2c/upload?")
        assert post_calls[2]["url"].endswith("/ilink/bot/sendmessage")
        image_item = post_calls[2]["json"]["msg"]["item_list"][0]["image_item"]
        assert image_item["media"]["encrypt_query_param"] == "enc-query-only"
        assert image_item["media"]["encrypt_type"] == 1

    _run(go())


def test_send_file_prefers_cdn_response_header_for_image(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                post_responses=[
                    {"ret": 0, "upload_param": "enc-query-original", "thumb_upload_param": "enc-query-thumb"},
                    {"ret": 0, "headers": {"x-encrypted-param": "enc-query-downloaded"}},
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        image_path = tmp_path / "chart.png"
        image_path.write_bytes(b"png-binary-data")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-image-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/chart.png",
                actual_path=image_path,
                filename="chart.png",
                mime_type="image/png",
                size=image_path.stat().st_size,
                is_image=True,
            ),
        )

        assert ok is True
        assert post_calls[1]["url"].startswith("https://novac2c.cdn.weixin.qq.com/c2c/upload?")
        image_item = post_calls[2]["json"]["msg"]["item_list"][0]["image_item"]
        assert image_item["media"]["encrypt_query_param"] == "enc-query-downloaded"
        assert image_item["media"]["encrypt_type"] == 1
        assert "thumb_media" not in image_item
        assert "aeskey" not in image_item

    _run(go())


def test_send_file_skips_non_image(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(post_calls=post_calls, **kwargs)

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        file_path = tmp_path / "notes.txt"
        file_path.write_text("hello")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/notes.txt",
                actual_path=file_path,
                filename="notes.txt",
                mime_type="text/plain",
                size=file_path.stat().st_size,
                is_image=False,
            ),
        )

        assert ok is False
        assert post_calls == []

    _run(go())


def test_send_file_uploads_and_sends_regular_file(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []
        put_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                put_calls=put_calls,
                post_responses=[
                    {
                        "ret": 0,
                        "upload_param": "enc-query-file",
                        "upload_full_url": "https://cdn.example/upload-file",
                    },
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        file_path = tmp_path / "report.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-file-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/report.pdf",
                actual_path=file_path,
                filename="report.pdf",
                mime_type="application/pdf",
                size=file_path.stat().st_size,
                is_image=False,
            ),
        )

        assert ok is True
        assert len(post_calls) == 3
        assert post_calls[0]["url"].endswith("/ilink/bot/getuploadurl")
        assert post_calls[0]["json"]["media_type"] == 3
        assert post_calls[0]["json"]["no_need_thumb"] is True
        assert len(put_calls) == 0
        assert post_calls[1]["url"] == "https://cdn.example/upload-file"
        assert post_calls[2]["url"].endswith("/ilink/bot/sendmessage")
        file_item = post_calls[2]["json"]["msg"]["item_list"][0]["file_item"]
        assert file_item["media"]["encrypt_query_param"] == "enc-query-file"
        assert file_item["file_name"] == "report.pdf"
        assert file_item["media"]["encrypt_type"] == 1
        assert base64.b64decode(file_item["media"]["aes_key"]).decode("utf-8") == post_calls[0]["json"]["aeskey"]

    _run(go())


def test_send_regular_file_uses_cdn_upload_fallback_when_upload_full_url_missing(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                post_responses=[
                    {"ret": 0, "upload_param": "enc-query-file"},
                    {"ret": 0, "headers": {"x-encrypted-param": "enc-query-file-final"}},
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        file_path = tmp_path / "report.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-file-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/report.pdf",
                actual_path=file_path,
                filename="report.pdf",
                mime_type="application/pdf",
                size=file_path.stat().st_size,
                is_image=False,
            ),
        )

        assert ok is True
        assert post_calls[1]["url"].startswith("https://novac2c.cdn.weixin.qq.com/c2c/upload?")
        assert post_calls[2]["url"].endswith("/ilink/bot/sendmessage")
        file_item = post_calls[2]["json"]["msg"]["item_list"][0]["file_item"]
        assert file_item["media"]["encrypt_query_param"] == "enc-query-file-final"
        assert file_item["media"]["encrypt_type"] == 1

    _run(go())


def test_send_image_uses_post_even_when_upload_full_url_present(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []
        put_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                put_calls=put_calls,
                post_responses=[
                    {
                        "ret": 0,
                        "upload_param": "enc-query-original",
                        "thumb_upload_param": "enc-query-thumb",
                        "upload_full_url": "https://cdn.example/upload-original",
                    },
                    {"ret": 0, "headers": {"x-encrypted-param": "enc-query-downloaded"}},
                    {"ret": 0},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        image_path = tmp_path / "chart.png"
        image_path.write_bytes(b"png-binary-data")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-image-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/chart.png",
                actual_path=image_path,
                filename="chart.png",
                mime_type="image/png",
                size=image_path.stat().st_size,
                is_image=True,
            ),
        )

        assert ok is True
        assert len(put_calls) == 0
        assert post_calls[1]["url"] == "https://cdn.example/upload-original"

    _run(go())


def test_send_file_blocks_disallowed_regular_file(monkeypatch, tmp_path: Path):
    from app.channels.message_bus import ResolvedAttachment
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(post_calls=post_calls, **kwargs)

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        file_path = tmp_path / "malware.exe"
        file_path.write_bytes(b"MZ")

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._context_tokens_by_chat["wx-user-1"] = "ctx-file-send"

        ok = await channel.send_file(
            OutboundMessage(channel_name="wechat", chat_id="wx-user-1", thread_id="thread-1", text="reply text"),
            ResolvedAttachment(
                virtual_path="/mnt/user-data/outputs/malware.exe",
                actual_path=file_path,
                filename="malware.exe",
                mime_type="application/octet-stream",
                size=file_path.stat().st_size,
                is_image=False,
            ),
        )

        assert ok is False
        assert post_calls == []

    _run(go())


def test_handle_update_downloads_inbound_file(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"hello,file"
        aes_key = b"1234567890abcdef"

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_file_item"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 303,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-file-1",
                "item_list": [
                    {
                        "type": 4,
                        "file_item": {
                            "file_name": "report.pdf",
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/report.bin"},
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        inbound = published[0]
        assert inbound.text == ""
        assert len(inbound.files) == 1
        file_info = inbound.files[0]
        assert file_info["message_item_type"] == 4
        stored = Path(file_info["path"])
        assert stored.exists()
        assert stored.read_bytes() == plaintext

    _run(go())


@pytest.mark.parametrize("separate_updates", [False, True])
@pytest.mark.parametrize("filename", ["report.pdf", "报告.pdf"])
def test_handle_update_preserves_same_name_attachments(tmp_path: Path, monkeypatch, separate_updates, filename):
    from app.channels.manager import _ingest_inbound_files
    from app.channels.wechat import WechatChannel, _encrypt_aes_128_ecb
    from deerflow.config.paths import Paths

    upload_paths = Paths(tmp_path / "owner-data")
    monkeypatch.setattr("deerflow.uploads.manager.get_paths", lambda: upload_paths)

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]
        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        aes_key = b"1234567890abcdef"
        payloads = [b"FIRST ATTACHMENT", b"SECOND ATTACHMENT"]
        encrypted = {f"https://cdn.weixin.qq.com/file-{index}.bin": _encrypt_aes_128_ecb(payload, aes_key) for index, payload in enumerate(payloads)}

        async def download(url, **kwargs):
            return encrypted[url]

        channel._download_cdn_bytes = download  # type: ignore[method-assign]
        items = [{"type": 4, "file_item": {"file_name": filename, "aeskey": aes_key.hex(), "media": {"full_url": url}}} for url in encrypted]
        batches = [[item] for item in items] if separate_updates else [items]
        for index, batch in enumerate(batches):
            await channel._handle_update({"message_type": 1, "message_id": 303 + index, "from_user_id": "wx-user-1", "context_token": "ctx-file", "item_list": batch})

        assert len(published) == len(batches)
        files = [file for msg in published for file in msg.files]
        assert len(files) == 2
        paths = [Path(file["path"]) for file in files]
        assert len(set(paths)) == 2
        assert [path.read_bytes() for path in paths] == payloads
        assert [file["filename"] for file in files] == [filename, filename]
        assert [file["size"] for file in files] == [len(payload) for payload in payloads]

        created = []
        for msg in published:
            created.extend(await _ingest_inbound_files("wechat-thread", msg, user_id="owner-1"))
        saved_names = [filename, f"{Path(filename).stem}_1.pdf"]
        assert [file["filename"] for file in created] == saved_names
        target = upload_paths.sandbox_uploads_dir("wechat-thread", user_id="owner-1")
        assert [(target / name).read_bytes() for name in saved_names] == payloads
        assert not upload_paths.sandbox_uploads_dir("wechat-thread").exists()
        assert all(not path.parent.exists() for path in paths)

    _run(go())


def test_concurrent_download_staging_preserves_each_payload(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor

    from app.channels.wechat import WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"state_dir": str(tmp_path)})
    payloads = [f"ATTACHMENT {index}".encode() for index in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(lambda payload: channel._stage_downloaded_file("report.pdf", payload), payloads))

    assert all(path is not None for path in paths)
    assert len(set(paths)) == len(payloads)
    assert [path.name for path in paths] == ["report.pdf"] * len(payloads)
    assert [path.read_bytes() for path in paths] == payloads


def test_failed_download_staging_cleans_only_its_own_files(tmp_path: Path, monkeypatch, caplog):
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"state_dir": str(tmp_path)})
    first = channel._stage_downloaded_file("report.pdf", b"FIRST ATTACHMENT")
    before = set(tmp_path.rglob("*"))
    real_write = Path.write_bytes

    def fail_write(path, content):
        real_write(path, content[:3])
        (path.parent / "partial").mkdir()
        real_write(path.parent / "partial" / "chunk", b"partial write")
        raise OSError("simulated disk failure")

    monkeypatch.setattr(Path, "write_bytes", fail_write)
    with caplog.at_level(logging.ERROR):
        second = channel._stage_downloaded_file("report.pdf", b"SECOND ATTACHMENT")

    assert second is None
    assert first.read_bytes() == b"FIRST ATTACHMENT"
    assert set(tmp_path.rglob("*")) == before
    assert "failed to persist inbound media file" in caplog.text


def test_download_staging_allocation_failure_is_reported(tmp_path: Path, monkeypatch, caplog):
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"state_dir": str(tmp_path)})

    def fail_allocate(**kwargs):
        raise OSError("simulated directory allocation failure")

    monkeypatch.setattr("app.channels.wechat.tempfile.mkdtemp", fail_allocate)
    with caplog.at_level(logging.ERROR):
        assert channel._stage_downloaded_file("report.pdf", b"ATTACHMENT") is None
    assert list((tmp_path / "downloads").iterdir()) == []
    assert "failed to persist inbound media file" in caplog.text


def test_handle_update_downloads_inbound_file_with_media_aeskey_hex(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"hello,file"
        aes_key = b"1234567890abcdef"

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_file_item"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 304,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-file-1b",
                "item_list": [
                    {
                        "type": 4,
                        "file_item": {
                            "file_name": "report.pdf",
                            "media": {
                                "full_url": "https://cdn.weixin.qq.com/report.bin",
                                "aeskey": aes_key.hex(),
                            },
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        assert published[0].files[0]["filename"] == "report.pdf"

    _run(go())


def test_handle_update_downloads_inbound_file_with_unpadded_item_aes_key(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"hello,file"
        aes_key = b"1234567890abcdef"
        encoded_key = base64.b64encode(aes_key).decode("utf-8").rstrip("=")

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_file_item"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 305,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-file-1c",
                "item_list": [
                    {
                        "type": 4,
                        "aesKey": encoded_key,
                        "file_item": {
                            "file_name": "report.pdf",
                            "media": {"full_url": "https://cdn.weixin.qq.com/report.bin"},
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        assert published[0].files[0]["filename"] == "report.pdf"

    _run(go())


def test_handle_update_downloads_inbound_file_with_media_aes_key_base64_of_hex(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"hello,file"
        aes_key = b"1234567890abcdef"
        encoded_hex_key = base64.b64encode(aes_key.hex().encode("utf-8")).decode("utf-8")

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_file_item"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 306,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-file-1d",
                "item_list": [
                    {
                        "type": 4,
                        "file_item": {
                            "file_name": "report.pdf",
                            "media": {
                                "full_url": "https://cdn.weixin.qq.com/report.bin",
                                "aes_key": encoded_hex_key,
                            },
                        },
                    }
                ],
            }
        )

        assert len(published) == 1
        assert published[0].files[0]["filename"] == "report.pdf"

    _run(go())


def test_handle_update_skips_disallowed_inbound_file(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        plaintext = b"MZ"
        aes_key = b"1234567890abcdef"

        channel = WechatChannel(bus=bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        encrypted = channel.__class__.__dict__["_extract_file_item"].__globals__["_encrypt_aes_128_ecb"](plaintext, aes_key)

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None):
            return encrypted

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 404,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-file-2",
                "item_list": [
                    {
                        "type": 4,
                        "file_item": {
                            "file_name": "malware.exe",
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/bad.bin"},
                        },
                    }
                ],
            }
        )

        assert published == []

    _run(go())


def test_poll_loop_updates_server_timeout(monkeypatch):
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                post_responses=[
                    {
                        "ret": 0,
                        "msgs": [
                            {
                                "message_type": 1,
                                "from_user_id": "wx-user-1",
                                "context_token": "ctx-1",
                                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
                            }
                        ],
                        "get_updates_buf": "cursor-next",
                        "longpolling_timeout_ms": 42000,
                    }
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._running = True

        async def _fake_handle_update(_raw):
            channel._running = False
            return None

        channel._handle_update = _fake_handle_update  # type: ignore[method-assign]

        await channel._poll_loop()

        assert channel._get_updates_buf == "cursor-next"
        assert channel._server_longpoll_timeout_seconds == 42.0
        assert post_calls[0]["url"].endswith("/ilink/bot/getupdates")

    _run(go())


@pytest.mark.parametrize(
    "value",
    [
        10**400,
        float("inf"),
        float("-inf"),
        float("nan"),
        "1e400",
        "Infinity",
        "-Infinity",
        "NaN",
        -1.0,
        0.0,
        1,
        999.999,
        300_000.001,
        10**300,
        1e308,
    ],
)
@pytest.mark.parametrize("previous_timeout", [None, 42.0])
def test_update_longpoll_timeout_ignores_invalid_server_value(value, previous_timeout):
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token", "polling_timeout": 37})
    channel._server_longpoll_timeout_seconds = previous_timeout

    channel._update_longpoll_timeout({"longpolling_timeout_ms": value})

    assert channel._server_longpoll_timeout_seconds == previous_timeout
    assert channel._current_longpoll_timeout_seconds() == (37.0 if previous_timeout is None else previous_timeout)


@pytest.mark.parametrize(("value", "expected"), [(1_000, 1.0), ("42000", 42.0), (300_000, 300.0)])
def test_update_longpoll_timeout_accepts_values_in_range(value, expected):
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})

    channel._update_longpoll_timeout({"longpolling_timeout_ms": value})

    assert channel._current_longpoll_timeout_seconds() == expected


def test_update_longpoll_timeout_respects_opt_out():
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(
        bus=MessageBus(),
        config={"bot_token": "bot-token", "polling_timeout": 37, "respect_server_longpoll_timeout": False},
    )

    channel._update_longpoll_timeout({"longpolling_timeout_ms": 42_000})

    assert channel._server_longpoll_timeout_seconds is None
    assert channel._current_longpoll_timeout_seconds() == 37.0


@pytest.mark.parametrize("invalid_timeout", [10**400, 1e308, 1], ids=["overflow", "huge-finite", "too-short"])
def test_poll_loop_ignores_invalid_server_timeout(monkeypatch, invalid_timeout):
    """Process the batch and reuse the last valid timeout on the next request."""
    from app.channels.wechat import WechatChannel

    async def go():
        post_calls: list[dict[str, Any]] = []
        handled: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_calls=post_calls,
                post_responses=[
                    {
                        "ret": 0,
                        "msgs": [],
                        "get_updates_buf": "cursor-1",
                        "longpolling_timeout_ms": 42000,
                    },
                    {
                        "ret": 0,
                        "msgs": [
                            {
                                "message_type": 1,
                                "message_id": "msg-1",
                                "from_user_id": "wx-user-1",
                                "context_token": "ctx-1",
                                "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
                            }
                        ],
                        "get_updates_buf": "cursor-2",
                        "longpolling_timeout_ms": invalid_timeout,
                    },
                    {"ret": 0, "msgs": [{"message_id": "stop"}]},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        channel = WechatChannel(bus=MessageBus(), config={"bot_token": "bot-token"})
        channel._running = True

        async def _fake_handle_update(raw):
            handled.append(raw)
            if raw["message_id"] == "stop":
                channel._running = False

        channel._handle_update = _fake_handle_update  # type: ignore[method-assign]

        await asyncio.wait_for(channel._poll_loop(), 3.0)

        assert [message["message_id"] for message in handled] == ["msg-1", "stop"]
        assert channel._get_updates_buf == "cursor-2"
        assert channel._server_longpoll_timeout_seconds == 42.0
        assert [call["json"]["get_updates_buf"] for call in post_calls] == ["", "cursor-1", "cursor-2"]
        assert [call["timeout"] for call in post_calls] == [40.0, 47.0, 47.0]

    _run(go())


def test_poll_loop_one_bad_message_does_not_permanently_lose_its_siblings(monkeypatch, tmp_path: Path, caplog):
    """A single message that fails to process must not sink the rest of its batch.

    Regression test for a permanent message-loss bug: the long-poll cursor was
    persisted for the *whole* batch before the per-message loop ran, and the loop
    had no per-message error isolation, so one bad message (e.g. an attachment
    that fails to decrypt) aborted processing of every message after it in the
    same batch. Because the cursor had already advanced past the whole batch,
    the next poll would never re-fetch the unprocessed tail -- silent, permanent
    loss of every message after the first failure in a batch.

    This test sends a real 3-message batch through the *real* (unstubbed)
    ``_handle_update`` -- message 1 is fine, message 2 is a WeChat image item
    whose "encrypted" bytes are deliberately not a multiple of the AES block
    size, so ``_decrypt_aes_128_ecb`` raises a genuine ``cryptography`` library
    ``ValueError`` (matching how a real corrupt/undecryptable attachment would
    fail), and message 3 is fine again. The fix must:
      - still deliver message 1 and message 3 to the bus despite message 2's
        failure (per-message isolation instead of one bad apple aborting the
        for loop), and
      - log message 2's failure instead of swallowing it silently, and
      - only advance/persist the cursor once the whole batch has been
        attempted (so a crash mid-batch re-delivers rather than silently
        drops).
    """
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published: list[Any] = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        aes_key = b"1234567890abcdef"
        non_block_aligned_ciphertext = b"\x01\x02\x03\x04\x05"  # 5 bytes: not a multiple of 16

        msg_good_1 = {
            "message_type": 1,
            "message_id": "msg-1-good",
            "from_user_id": "wx-user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "message one"}}],
        }
        msg_bad_2 = {
            "message_type": 1,
            "message_id": "msg-2-bad",
            "from_user_id": "wx-user-1",
            "context_token": "ctx-2",
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "aeskey": aes_key.hex(),
                        "media": {"full_url": "https://cdn.weixin.qq.com/corrupt-attachment.bin"},
                    },
                }
            ],
        }
        msg_good_3 = {
            "message_type": 1,
            "message_id": "msg-3-good",
            "from_user_id": "wx-user-1",
            "context_token": "ctx-3",
            "item_list": [{"type": 1, "text_item": {"text": "message three"}}],
        }

        state_dir = tmp_path / "wechat-state"

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                post_responses=[
                    {
                        "ret": 0,
                        "msgs": [msg_good_1, msg_bad_2, msg_good_3],
                        "get_updates_buf": "cursor-after-batch",
                    }
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        channel = WechatChannel(
            bus=bus,
            config={"bot_token": "test-token", "state_dir": str(state_dir), "polling_retry_delay": 0.001},
        )

        async def _fake_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None) -> bytes:
            return non_block_aligned_ciphertext

        channel._download_cdn_bytes = _fake_download  # type: ignore[method-assign]

        # _handle_update is intentionally left as the REAL implementation so
        # message 2 hits the genuine cryptography ValueError. To keep the test
        # deterministic without depending on the bug/fix under test, force the
        # poll loop to stop after exactly one getupdates cycle via
        # _ensure_authenticated (called at the top of every iteration, before
        # any message is processed) rather than via message content.
        real_ensure_authenticated = channel._ensure_authenticated
        auth_calls = {"n": 0}

        async def _ensure_auth_then_stop() -> bool:
            auth_calls["n"] += 1
            if auth_calls["n"] > 1:
                channel._running = False
                return False
            return await real_ensure_authenticated()

        channel._ensure_authenticated = _ensure_auth_then_stop  # type: ignore[method-assign]
        channel._running = True

        with caplog.at_level(logging.INFO, logger="app.channels.wechat"):
            await channel._poll_loop()

        # Message 1 and message 3 must both survive message 2's failure.
        assert [m.text for m in published] == ["message one", "message three"]

        # Message 2's failure must be logged, not silently swallowed.
        messages = [record.getMessage() for record in caplog.records]
        assert any("msg-2-bad" in message for message in messages)

        # The cursor must reflect that the whole batch was attempted -- both
        # in memory and in the persisted state file used to resume polling.
        assert channel._get_updates_buf == "cursor-after-batch"
        persisted = json.loads((state_dir / "wechat-getupdates.json").read_text(encoding="utf-8"))
        assert persisted["get_updates_buf"] == "cursor-after-batch"

    _run(go())


def test_state_cursor_is_loaded_from_disk(tmp_path: Path):
    from app.channels.wechat import WechatChannel

    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "wechat-getupdates.json").write_text(
        json.dumps({"get_updates_buf": "cursor-123"}, ensure_ascii=False),
        encoding="utf-8",
    )

    channel = WechatChannel(
        bus=MessageBus(),
        config={"bot_token": "bot-token", "state_dir": str(state_dir)},
    )
    # State load moved out of __init__ (it does filesystem IO that would block
    # the async path); mirror start() by loading explicitly here.
    channel._load_state()

    assert channel._get_updates_buf == "cursor-123"


def test_auth_state_is_loaded_from_disk(tmp_path: Path):
    from app.channels.wechat import WechatChannel

    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "wechat-auth.json").write_text(
        json.dumps({"status": "confirmed", "bot_token": "saved-token", "ilink_bot_id": "bot-1"}, ensure_ascii=False),
        encoding="utf-8",
    )

    channel = WechatChannel(
        bus=MessageBus(),
        config={"state_dir": str(state_dir), "qrcode_login_enabled": True},
    )
    # State load moved out of __init__ (it does filesystem IO that would block
    # the async path); mirror start() by loading explicitly here.
    channel._load_state()

    assert channel._bot_token == "saved-token"
    assert channel._ilink_bot_id == "bot-1"


def test_qrcode_login_binds_and_persists_auth_state(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        get_calls: list[dict[str, Any]] = []

        def _client_factory(*args, **kwargs):
            return _MockAsyncClient(
                get_calls=get_calls,
                get_responses=[
                    {"qrcode": "qr-123", "qrcode_img_content": "https://example.com/qr.png"},
                    {"status": "confirmed", "bot_token": "bound-token", "ilink_bot_id": "bot-99"},
                ],
                **kwargs,
            )

        monkeypatch.setattr("app.channels.wechat.httpx.AsyncClient", _client_factory)

        state_dir = tmp_path / "wechat-state"
        channel = WechatChannel(
            bus=MessageBus(),
            config={
                "state_dir": str(state_dir),
                "qrcode_login_enabled": True,
                "qrcode_poll_interval": 0.01,
                "qrcode_poll_timeout": 1,
            },
        )

        ok = await channel._ensure_authenticated()

        assert ok is True
        assert channel._bot_token == "bound-token"
        assert channel._ilink_bot_id == "bot-99"
        assert get_calls[0]["url"].endswith("/ilink/bot/get_bot_qrcode")
        assert get_calls[1]["url"].endswith("/ilink/bot/get_qrcode_status")

        auth_state = json.loads((state_dir / "wechat-auth.json").read_text(encoding="utf-8"))
        assert auth_state["status"] == "confirmed"
        assert auth_state["bot_token"] == "bound-token"
        assert auth_state["ilink_bot_id"] == "bot-99"
        if os.name == "nt":
            pytest.skip(_POSIX_MODE_BITS_REASON)
        assert ((state_dir / "wechat-auth.json").stat().st_mode & 0o777) == 0o600

    _run(go())


@pytest.mark.asyncio
async def test_qrcode_confirmation_drains_auth_persistence_across_cancellation(monkeypatch, tmp_path: Path):
    from app.channels.wechat import WechatChannel

    state_dir = tmp_path / "wechat-state"
    channel = WechatChannel(
        bus=MessageBus(),
        config={
            "state_dir": str(state_dir),
            "qrcode_login_enabled": True,
            "qrcode_poll_interval": 0.01,
            "qrcode_poll_timeout": 1,
        },
    )
    started = threading.Event()
    release = threading.Event()
    original_save_auth_state = channel._save_auth_state

    async def request_qrcode():
        return {"qrcode": "qr-cancel"}

    async def request_status(_qrcode, **_kwargs):
        return {"status": "confirmed", "bot_token": "durable-token", "ilink_bot_id": "bot-cancel"}

    def blocking_save_auth_state(**kwargs):
        if kwargs.get("status") == "confirmed":
            started.set()
            assert release.wait(timeout=5)
        return original_save_auth_state(**kwargs)

    monkeypatch.setattr(channel, "request_login_qrcode", request_qrcode)
    monkeypatch.setattr(channel, "request_login_status", request_status)
    monkeypatch.setattr(channel, "_save_auth_state", blocking_save_auth_state)

    task = asyncio.create_task(channel._bind_via_qrcode())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert channel._bot_token == "durable-token"

        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    auth_state = json.loads((state_dir / "wechat-auth.json").read_text(encoding="utf-8"))
    assert auth_state["status"] == "confirmed"
    assert auth_state["bot_token"] == "durable-token"
    assert auth_state["ilink_bot_id"] == "bot-cancel"


def test_save_auth_state_tightens_preexisting_loose_file(tmp_path: Path):
    """A world-readable auth file is replaced by an owner-only one, atomically.

    The bot_token must never be observable at loose permissions: the atomic
    0o600-temp + ``Path.replace`` path swaps in a fresh owner-only inode rather
    than truncating the existing 0o644 file in place. Seeding the destination at
    0o644 first means a regression back to ``write_text`` + late ``chmod`` would
    leave a detectable window (and, here, the temp-file artifact behind).
    """
    from app.channels.wechat import WechatChannel

    state_dir = tmp_path / "wechat-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    auth_path = state_dir / "wechat-auth.json"
    auth_path.write_text(json.dumps({"status": "pending"}), encoding="utf-8")
    auth_path.chmod(0o644)

    channel = WechatChannel(
        bus=MessageBus(),
        config={"state_dir": str(state_dir), "qrcode_login_enabled": True},
    )
    channel._save_auth_state(status="confirmed", bot_token="bound-token", ilink_bot_id="bot-1")

    assert json.loads(auth_path.read_text(encoding="utf-8"))["bot_token"] == "bound-token"
    # Atomic write leaves no temp-file residue behind.
    assert list(state_dir.glob("*.tmp")) == []
    # Keep the platform-independent half running on Windows; only the mode-bit
    # half of the "owner-only inode" contract is unobservable there.
    if os.name == "nt":
        pytest.skip(_POSIX_MODE_BITS_REASON)
    assert (auth_path.stat().st_mode & 0o777) == 0o600


def test_save_auth_state_chmod_failure_is_logged_not_warned(tmp_path: Path, caplog):
    """A chmod failure on a perms-less filesystem must not look like a persist failure.

    With the post-replace chmod split into its own try/except, a chmod ``OSError``
    is logged at debug while the JSON is genuinely on disk — operators must not see
    the misleading ``failed to persist`` warning that the shared try/except produced.
    """
    from app.channels.wechat import WechatChannel

    state_dir = tmp_path / "wechat-state"
    channel = WechatChannel(
        bus=MessageBus(),
        config={"state_dir": str(state_dir), "qrcode_login_enabled": True},
    )

    real_chmod = Path.chmod

    def chmod_spy(self: Path, mode: int, *args, **kwargs):
        if self.suffix == ".json":
            raise OSError("chmod unsupported on this filesystem")
        return real_chmod(self, mode, *args, **kwargs)

    with caplog.at_level(logging.DEBUG, logger="app.channels.wechat"), mock.patch.object(Path, "chmod", chmod_spy):
        channel._save_auth_state(status="confirmed", bot_token="bound-token")

    auth_path = state_dir / "wechat-auth.json"
    assert json.loads(auth_path.read_text(encoding="utf-8"))["bot_token"] == "bound-token"
    messages = [record.getMessage() for record in caplog.records]
    assert any("unable to chmod auth state" in message for message in messages)
    assert not any("failed to persist auth state" in message for message in messages)


# ---------------------------------------------------------------------------
# Inbound media download cap + destination allowlist
# ---------------------------------------------------------------------------


def test_is_allowed_media_url_suffix_boundaries():
    from app.channels.wechat import WechatChannel

    channel = WechatChannel(MessageBus(), config={"bot_token": "test-token"})

    # Platform CDN defaults (plus the configured cdn_base_url host) are allowed.
    assert channel._is_allowed_media_url("https://novac2c.cdn.weixin.qq.com/c2c/x?token=1")
    assert channel._is_allowed_media_url("https://cdn.weixin.qq.com/image.bin")
    # Dot-boundary suffix matching: lookalike hosts never match.
    assert not channel._is_allowed_media_url("https://notqq.com/image.bin")
    assert not channel._is_allowed_media_url("https://qq.com.evil.io/image.bin")
    assert not channel._is_allowed_media_url("https://cdn.example/image.bin")
    # Loopback/private targets and non-HTTP schemes are rejected outright.
    assert not channel._is_allowed_media_url("http://127.0.0.1:8001/api/user")
    assert not channel._is_allowed_media_url("http://169.254.169.254/latest/meta-data")
    assert not channel._is_allowed_media_url("file:///etc/passwd")

    # Operator suffixes extend the allowlist; the configured cdn_base_url host
    # is admitted automatically so a custom CDN endpoint keeps working. A
    # leading ``*.`` (DNS habit) normalizes to the bare suffix.
    custom = WechatChannel(
        MessageBus(),
        config={
            "bot_token": "test-token",
            "cdn_base_url": "https://media.internal.example/c2c",
            "allowed_media_hosts": ["cdn.example", "*.wild.example"],
        },
    )
    assert custom._is_allowed_media_url("https://media.internal.example/c2c/x")
    assert custom._is_allowed_media_url("https://a.cdn.example/image.bin")
    assert custom._is_allowed_media_url("https://cdn.weixin.qq.com/image.bin")
    assert custom._is_allowed_media_url("https://b.wild.example/image.bin")


def test_handle_update_skips_media_from_disallowed_host(tmp_path: Path):
    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})

        async def _forbidden_download(_url: str, *, timeout: float | None = None, max_bytes: int | None = None) -> bytes:
            raise AssertionError("download must not be attempted for a disallowed media host")

        channel._download_cdn_bytes = _forbidden_download  # type: ignore[method-assign]

        await channel._handle_update(
            {
                "message_type": 1,
                "message_id": 201,
                "from_user_id": "wx-user-1",
                "context_token": "ctx-evil-1",
                "item_list": [
                    {
                        "type": 2,
                        "image_item": {
                            "aeskey": b"1234567890abcdef".hex(),
                            "media": {"full_url": "https://evil.example/image.bin"},
                        },
                    }
                ],
            }
        )

        # The image is dropped and, with no text either, nothing is published.
        assert published == []
        downloads_dir = tmp_path / "downloads"
        assert not downloads_dir.exists() or not list(downloads_dir.iterdir())

    _run(go())


def test_handle_update_http_download_failure_is_sanitized_not_raised(tmp_path: Path, caplog):
    """An HTTP failure during the media download drops that attachment with a
    sanitized log instead of escaping to the polling loop's logger.exception.

    httpx.HTTPStatusError formats the signed URL (path + query credentials)
    into its message, so letting it propagate would render the URL in the
    per-message traceback. Reproduced with a real 403 mock transport.
    """
    import httpx

    from app.channels.wechat import WechatChannel

    async def go():
        bus = MessageBus()
        published = []

        async def capture(msg):
            published.append(msg)

        bus.publish_inbound = capture  # type: ignore[method-assign]

        channel = WechatChannel(bus, config={"bot_token": "test-token", "state_dir": str(tmp_path)})
        channel._client = httpx.AsyncClient(  # type: ignore[assignment]
            transport=httpx.MockTransport(lambda _request: httpx.Response(403))
        )
        try:
            await channel._handle_update(
                {
                    "message_type": 1,
                    "message_id": 202,
                    "from_user_id": "wx-user-1",
                    "context_token": "ctx-403-1",
                    "item_list": [
                        {
                            "type": 2,
                            "image_item": {
                                "aeskey": b"1234567890abcdef".hex(),
                                "media": {"full_url": "https://cdn.weixin.qq.com/private/BearerSecret?token=QuerySecret"},
                            },
                        }
                    ],
                }
            )
        finally:
            await channel._client.aclose()

        # The image is dropped and, with no text either, nothing is published.
        assert published == []

    with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
        _run(go())

    assert "BearerSecret" not in caplog.text
    assert "QuerySecret" not in caplog.text
    assert "/private/" not in caplog.text
    # The operator still sees what failed and for which host.
    assert "HTTPStatusError (403)" in caplog.text
    assert "cdn.weixin.qq.com" in caplog.text


class _FakeStreamResponse:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        return None

    # Deliberately no aiter_bytes: the reader must consume undecoded bytes, so
    # an accidental switch back to the decoding iterator fails loudly here.
    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class _FakeStreamContext:
    def __init__(self, response: _FakeStreamResponse):
        self._response = response

    async def __aenter__(self) -> _FakeStreamResponse:
        return self._response

    async def __aexit__(self, *exc_info) -> bool:
        return False


class _FakeStreamingClient:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    def stream(self, _method: str, _url: str, timeout: float | None = None, **_kwargs) -> _FakeStreamContext:
        return _FakeStreamContext(_FakeStreamResponse(self._chunks))


def test_download_cdn_bytes_aborts_when_stream_exceeds_cap():
    from app.channels.wechat import WechatChannel

    async def go():
        channel = WechatChannel(MessageBus(), config={"bot_token": "test-token"})
        channel._client = _FakeStreamingClient([b"abc", b"def"])  # type: ignore[assignment]

        # 6 bytes total vs a 5-byte cap: aborted mid-stream before full read.
        assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=5) is None
        # At/under the cap and with the cap disabled the chunks are joined as before.
        assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=6) == b"abcdef"
        assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=None) == b"abcdef"
        assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=0) == b"abcdef"

    _run(go())


def test_download_cdn_bytes_rejects_compressed_response_before_decode(caplog):
    """aiter_bytes() would transparently decode Content-Encoding, allocating the
    whole decompressed body before the cap sees a byte — an ~8 KB gzip wire
    chunk decoding to 8 MiB (reproduced here) bypasses max_bytes entirely. The
    download must request identity and refuse a residual encoding before
    reading, even with the cap disabled."""
    import gzip

    import httpx

    from app.channels.wechat import WechatChannel

    class _AsyncChunks(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_AsyncChunks([gzip.compress(b"\x00" * (8 * 1024 * 1024))]),
        )

    async def go():
        channel = WechatChannel(MessageBus(), config={"bot_token": "test-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[assignment]
        try:
            # Cap disabled: the old aiter_bytes() code path would happily
            # return the 8 MiB decompressed payload here.
            assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=None) is None
            # With a cap in place the rejection still happens for the encoding,
            # before any decode/size accounting.
            assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x", max_bytes=1024 * 1024) is None
        finally:
            await channel._client.aclose()

    with caplog.at_level(logging.WARNING, logger="app.channels.wechat"):
        _run(go())

    assert "Content-Encoding" in caplog.text
    assert "exceeds" not in caplog.text  # rejected for the encoding, not the size
    assert seen_requests[0].headers.get("accept-encoding") == "identity"


def test_download_cdn_bytes_streams_identity_response():
    """An unencoded response still round-trips through a real httpx transport."""
    import httpx

    from app.channels.wechat import WechatChannel

    class _AsyncChunks(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_AsyncChunks([b"abcdef"]))

    async def go():
        channel = WechatChannel(MessageBus(), config={"bot_token": "test-token"})
        channel._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[assignment]
        try:
            assert await channel._download_cdn_bytes("https://cdn.weixin.qq.com/x") == b"abcdef"
        finally:
            await channel._client.aclose()

    _run(go())


def test_boundary_sized_inbound_image_survives_pkcs7_padding(tmp_path: Path):
    """A valid attachment whose plaintext is exactly the configured limit must load.

    The limit bounds plaintext, but the stream measures ciphertext — AES-128-ECB
    with PKCS#7 pads 32 plaintext bytes to 48 — so the stream cap must be the
    padded size of exactly-limit plaintext, not the plaintext limit itself.
    Exercises the real streaming download (no _download_cdn_bytes stub).
    """
    from app.channels.wechat import WechatChannel, _encrypt_aes_128_ecb

    async def go():
        channel = WechatChannel(
            MessageBus(),
            config={"bot_token": "test-token", "state_dir": str(tmp_path), "max_inbound_image_bytes": 32},
        )
        aes_key = b"1234567890abcdef"
        plaintext = b"\x89PNG\r\n\x1a\n" + b"x" * 24  # exactly 32 bytes, valid PNG magic
        encrypted = _encrypt_aes_128_ecb(plaintext, aes_key)  # 48 bytes > 32-byte limit
        assert len(encrypted) == 48
        channel._client = _FakeStreamingClient([encrypted])  # type: ignore[assignment]

        assert channel._stream_cap_for(32) == 48
        assert channel._stream_cap_for(0) is None

        files = await channel._extract_inbound_files(
            {
                "message_id": 301,
                "item_list": [
                    {
                        "type": 2,
                        "image_item": {
                            "aeskey": aes_key.hex(),
                            "media": {"full_url": "https://cdn.weixin.qq.com/image.bin"},
                        },
                    }
                ],
            }
        )

        assert len(files) == 1
        assert files[0]["type"] == "image"
        assert files[0]["size"] == 32
        assert Path(files[0]["path"]).read_bytes() == plaintext

    _run(go())
