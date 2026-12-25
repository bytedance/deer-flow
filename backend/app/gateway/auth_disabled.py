"""Shared helpers for local/E2E auth-disabled mode."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from deerflow.config.deployment_config import (
    AUTH_DISABLED_ENV_VAR,
    is_auth_disabled,
)
from deerflow.config.deployment_config import (
    is_auth_disabled_requested as is_auth_disabled_requested,
)
from deerflow.config.deployment_config import (
    is_explicit_production_environment as is_explicit_production_environment,
)
from deerflow.runtime.user_context import DEFAULT_USER_ID

AUTH_DISABLED_USER_ID = DEFAULT_USER_ID
AUTH_DISABLED_USER_EMAIL = "default@test.local"

AUTH_SOURCE_SESSION = "session"
AUTH_SOURCE_INTERNAL = "internal"
AUTH_SOURCE_PAT = "pat"
AUTH_SOURCE_AUTH_DISABLED = "auth_disabled"

logger = logging.getLogger(__name__)


def warn_if_auth_disabled_enabled() -> None:
    if not is_auth_disabled():
        return

    logger.warning(
        "%s=1 is active: authentication is bypassed and anonymous requests run as synthetic admin user %r. Do not enable this in shared or production deployments.",
        AUTH_DISABLED_ENV_VAR,
        AUTH_DISABLED_USER_ID,
    )


def get_auth_disabled_user():
    return SimpleNamespace(
        id=AUTH_DISABLED_USER_ID,
        email=AUTH_DISABLED_USER_EMAIL,
        password_hash=None,
        system_role="admin",
        needs_setup=False,
        token_version=0,
        oauth_provider=None,
    )
