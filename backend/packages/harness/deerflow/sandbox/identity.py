"""Shared sandbox scope-token derivation and host skill-scope resolution (RFC #4741)."""

from __future__ import annotations

from collections.abc import Mapping

from deerflow.config.paths import SkillSandboxScope
from deerflow_sandbox_api.identity import (
    _TOKEN_HEX_LEN as _TOKEN_HEX_LEN,
)
from deerflow_sandbox_api.identity import (
    _TOKEN_RE as _TOKEN_RE,
)
from deerflow_sandbox_api.identity import (
    SANDBOX_ID_VERSION as SANDBOX_ID_VERSION,
)
from deerflow_sandbox_api.identity import (
    derive_sandbox_scope_token as derive_sandbox_scope_token,
)
from deerflow_sandbox_api.identity import (
    is_sandbox_scope_token as is_sandbox_scope_token,
)

SKILL_SANDBOX_SCOPE_KEY = "__skill_sandbox_scope"


def sandbox_thread_id(thread_id: str | None, context: Mapping[str, object]) -> str | None:
    """Use only an internal scope constructed for this execution's thread."""
    scope = context.get(SKILL_SANDBOX_SCOPE_KEY)
    if isinstance(scope, SkillSandboxScope) and scope.data_thread_id == thread_id:
        return scope
    return thread_id
