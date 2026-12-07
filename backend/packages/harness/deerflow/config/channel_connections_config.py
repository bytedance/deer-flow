"""Configuration for user-owned IM channel connections."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# Languages of DeerFlow's own IM texts (scheduled-task notices, /connect and
# /goal replies): the web UI's languages.
NotificationLocale = Literal["en-US", "zh-CN"]


class BindingCodeChannelConnectionConfig(BaseModel):
    enabled: bool = False

    @property
    def configured(self) -> bool:
        return True


class SlackChannelConnectionConfig(BindingCodeChannelConnectionConfig):
    pass


class TelegramChannelConnectionConfig(BindingCodeChannelConnectionConfig):
    bot_username: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.bot_username)


class DiscordChannelConnectionConfig(BindingCodeChannelConnectionConfig):
    pass


class ChannelConnectionsConfig(BaseModel):
    """Top-level config for browser-connectable IM channels."""

    # The host catalog decides which providers are available. Keep the typed
    # legacy fields and allow other catalog entries to use the same YAML shape.
    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    require_bound_identity: bool = True
    # Language of scheduled-task IM notices and the /connect and /goal replies
    # for an owner who has no UI language preference (auth disabled, or never
    # signed in to the web app), and for replies with no known owner (an invalid
    # connect code). The owner's own preference, which the web app keeps in sync
    # with its UI language, wins.
    notification_locale: NotificationLocale = "en-US"
    slack: SlackChannelConnectionConfig = Field(default_factory=SlackChannelConnectionConfig)
    telegram: TelegramChannelConnectionConfig = Field(default_factory=TelegramChannelConnectionConfig)
    discord: DiscordChannelConnectionConfig = Field(default_factory=DiscordChannelConnectionConfig)
    feishu: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)
    dingtalk: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)
    wechat: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)
    wecom: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)
    buzz: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)
    qq: BindingCodeChannelConnectionConfig = Field(default_factory=BindingCodeChannelConnectionConfig)

    def provider_config(self, provider: str) -> BindingCodeChannelConnectionConfig:
        config = self.__dict__.get(provider)
        if isinstance(config, BindingCodeChannelConnectionConfig):
            return config
        config = (self.model_extra or {}).get(provider)
        if isinstance(config, dict):
            try:
                return BindingCodeChannelConnectionConfig.model_validate(config)
            except ValidationError:
                pass
        return BindingCodeChannelConnectionConfig()

    def provider_status(self, provider: str) -> dict[str, bool]:
        config = self.provider_config(provider)
        return {
            "enabled": config.enabled,
            "configured": config.enabled and config.configured,
        }
