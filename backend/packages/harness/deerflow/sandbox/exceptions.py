"""Compatibility re-export shim for ``deerflow_sandbox_api.exceptions``."""

from deerflow_sandbox_api.exceptions import (
    RegexSearchTimeoutError as RegexSearchTimeoutError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxAuthorizationError as SandboxAuthorizationError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxCapacityExceededError as SandboxCapacityExceededError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxCommandError as SandboxCommandError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxError as SandboxError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxFileError as SandboxFileError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxFileNotFoundError as SandboxFileNotFoundError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxNotFoundError as SandboxNotFoundError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxPermissionError as SandboxPermissionError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxRecoveryDeferredError as SandboxRecoveryDeferredError,
)
from deerflow_sandbox_api.exceptions import (
    SandboxRuntimeError as SandboxRuntimeError,
)

__all__ = [
    "RegexSearchTimeoutError",
    "SandboxAuthorizationError",
    "SandboxCapacityExceededError",
    "SandboxCommandError",
    "SandboxError",
    "SandboxFileError",
    "SandboxFileNotFoundError",
    "SandboxNotFoundError",
    "SandboxPermissionError",
    "SandboxRecoveryDeferredError",
    "SandboxRuntimeError",
]
