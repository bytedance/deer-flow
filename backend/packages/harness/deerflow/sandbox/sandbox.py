"""Compatibility re-export shim for ``deerflow_sandbox_api.sandbox``."""

from deerflow_sandbox_api.command_scope import CommandScopes as CommandScopes
from deerflow_sandbox_api.sandbox import (
    _ENV_NAME_PATTERN as _ENV_NAME_PATTERN,
)
from deerflow_sandbox_api.sandbox import (
    CommandOutput as CommandOutput,
)
from deerflow_sandbox_api.sandbox import (
    Sandbox as Sandbox,
)
from deerflow_sandbox_api.sandbox import (
    _validate_extra_env as _validate_extra_env,
)
from deerflow_sandbox_api.sandbox import (
    validate_extra_env as validate_extra_env,
)
from deerflow_sandbox_api.search import GrepMatch as GrepMatch

__all__ = [
    "CommandOutput",
    "Sandbox",
    "validate_extra_env",
]
