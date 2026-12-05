"""One operator-installed extension with the original knowledge contracts."""

from collections.abc import Mapping
from typing import Any

from deerflow_extension_api import ExtensionRegistry, extension
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import browser, management, platform, retrieval
from .retrieval.config import Settings as RetrievalSettings


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    management_enabled: StrictBool = False
    retrieval: RetrievalSettings = Field(default_factory=lambda: RetrievalSettings(use_platform_catalog=True))


@extension(api="0.2.9", name="knowledge-suite")
def install(registry: ExtensionRegistry, config: Mapping[str, Any]) -> None:
    settings = Settings.model_validate(dict(config))
    # Construct before registration. The host also rolls all contributions
    # from this install back together if a legacy namespace collides.
    provider = retrieval.WeKnoraProvider(settings.retrieval.model_dump(exclude_unset=True))
    platform.register(registry, management_enabled=settings.management_enabled)
    if settings.management_enabled:
        management.register(registry)
    browser.register(registry)
    retrieval.register(registry, provider)
