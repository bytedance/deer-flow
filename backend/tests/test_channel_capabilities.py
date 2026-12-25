"""Catalog capabilities match the channel adapters without loading their SDKs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.channels.base import Channel
from app.channels.capabilities import (
    supports_proactive_group_notifications,
    supports_proactive_notifications,
)
from app.channels.catalog import CHANNEL_DEFINITIONS
from deerflow.persistence.user.im_notifications import IM_NOTIFICATION_PROVIDERS
from deerflow.reflection import resolve_class

_BACKEND_DIR = Path(__file__).resolve().parents[1]
# Third-party modules the channel implementations import at module level.
_CHANNEL_SDK_MODULES = ("lark_oapi", "slack_sdk", "telegram", "discord", "dingtalk_stream", "aibot", "websockets", "cryptography", "markdown_to_mrkdwn")


def test_catalog_covers_all_transports_and_preserves_the_webhook_boundary():
    assert set(CHANNEL_DEFINITIONS) == {"buzz", "dingtalk", "discord", "feishu", "github", "qq", "slack", "telegram", "wechat", "wecom"}
    github = CHANNEL_DEFINITIONS["github"]
    assert github.bind_mode is None
    assert github.uses_transport_lease is False
    for provider, definition in CHANNEL_DEFINITIONS.items():
        assert all(isinstance(value, bool) for value in (definition.supports_streaming, definition.proactive_notifications, definition.proactive_group_notifications)), provider
        assert not definition.proactive_group_notifications or definition.proactive_notifications
        assert len({field.name for field in definition.credential_fields}) == len(definition.credential_fields)


def test_catalog_separates_transport_credentials_from_setup_fields():
    telegram = CHANNEL_DEFINITIONS["telegram"]
    assert telegram.bind_mode == "deep_link"
    assert [field.name for field in telegram.credential_fields] == ["bot_token", "bot_username"]
    assert [field.name for field in telegram.credential_fields if field.transport_required] == ["bot_token"]
    buzz = CHANNEL_DEFINITIONS["buzz"]
    assert [field.name for field in buzz.credential_fields if field.transport_required] == ["relay_url", "private_key"]
    assert [field.name for field in buzz.credential_fields if field.counts_as_credential] == ["private_key"]
    assert CHANNEL_DEFINITIONS["wechat"].setup_mode == "wechat_qr"


def test_supported_notification_channels_push_proactively():
    push_providers = {provider for provider, entry in CHANNEL_DEFINITIONS.items() if entry.proactive_notifications}
    assert push_providers == {"wecom", "feishu", "wechat", "qq", "dingtalk"}
    assert push_providers == set(IM_NOTIFICATION_PROVIDERS)
    for provider in ("wecom", "feishu", "wechat", "qq", "dingtalk"):
        assert supports_proactive_notifications(provider) is True


def test_supported_group_notification_channels():
    assert {provider for provider, entry in CHANNEL_DEFINITIONS.items() if entry.proactive_group_notifications} == {"wecom", "feishu", "qq"}
    for provider in ("wecom", "feishu", "qq"):
        assert supports_proactive_group_notifications(provider) is True
    assert supports_proactive_group_notifications("wechat") is False


@pytest.mark.parametrize("provider", ["", "unknown", "WeCom", None, 1])
def test_unknown_provider_has_no_proactive_push(provider):
    assert supports_proactive_notifications(provider) is False
    assert supports_proactive_group_notifications(provider) is False


def _missing_optional_module(exc: BaseException) -> str | None:
    """The third-party module a resolution failure is missing, or None for any other failure."""
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ModuleNotFoundError):
            name = current.name or ""
            return name if name and name != "app" and not name.startswith("app.") else None
        current = current.__cause__ or current.__context__
    return None


@pytest.mark.parametrize("provider", sorted(CHANNEL_DEFINITIONS))
def test_proactive_flag_matches_send_notification_override(provider):
    # Resolved exactly as the channel service starts a channel.
    try:
        cls = resolve_class(CHANNEL_DEFINITIONS[provider].adapter, base_class=None)
    except ImportError as exc:
        missing = _missing_optional_module(exc)
        if missing is None or provider == "wecom":
            # wecom imports no SDK at module level, so it must always resolve.
            raise
        pytest.skip(f"{provider}: optional SDK {missing} not installed")
    overrides = cls.send_notification is not Channel.send_notification
    assert CHANNEL_DEFINITIONS[provider].proactive_notifications is overrides
    group_overrides = cls.send_group_notification_for_owner is not Channel.send_group_notification_for_owner
    assert CHANNEL_DEFINITIONS[provider].proactive_group_notifications is group_overrides


def test_importing_capabilities_loads_no_channel_sdk():
    code = (
        "import sys\n"
        "import app.channels.capabilities\n"
        f"sdk = {_CHANNEL_SDK_MODULES!r}\n"
        f"providers = {tuple(sorted(CHANNEL_DEFINITIONS))!r}\n"
        "loaded = sorted(name for name in sys.modules if name.split('.')[0] in sdk or name in {'app.channels.' + p for p in providers})\n"
        "print(','.join(loaded))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=_BACKEND_DIR, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == ""


def test_qq_streaming_is_unchanged_by_its_new_entry():
    from app.channels.manager import ChannelManager

    # No running channel service: the manager falls back to the static table,
    # which says False for qq, as the missing entry did before.
    assert ChannelManager._channel_supports_streaming("qq") is False
