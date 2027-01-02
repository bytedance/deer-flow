"""Upload limits shared by clarification forms and Gateway admission."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from deerflow.config.app_config import AppConfig

logger = logging.getLogger(__name__)

DEFAULT_MAX_FILES = 10


def get_uploads_config_value(app_config: AppConfig | None, key: str, default: object) -> Any:
    """Read a value from the uploads config, supporting dict and attribute access."""
    uploads_cfg = getattr(app_config, "uploads", None)
    if isinstance(uploads_cfg, dict):
        return uploads_cfg.get(key, default)
    return getattr(uploads_cfg, key, default)


def get_upload_limit(app_config: AppConfig | None, key: str, default: int, *, legacy_key: str | None = None) -> int:
    try:
        value = get_uploads_config_value(app_config, key, None)
        if value is None and legacy_key is not None:
            value = get_uploads_config_value(app_config, legacy_key, None)
        if value is None:
            value = default
        if isinstance(value, bool):
            raise ValueError
        limit = int(value)
        if limit <= 0:
            raise ValueError
        return limit
    except Exception:
        logger.warning("Invalid uploads.%s value, falling back to %d", key, default)
        return default


def max_upload_files(app_config: AppConfig | None) -> int:
    return get_upload_limit(app_config, "max_files", DEFAULT_MAX_FILES, legacy_key="max_file_count")
