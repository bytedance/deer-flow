"""Compatibility re-export shim for ``deerflow_sandbox_api.acquire_serialization``."""

from deerflow_sandbox_api.acquire_serialization import (
    DEFAULT_MAX_WORKERS as DEFAULT_MAX_WORKERS,
)
from deerflow_sandbox_api.acquire_serialization import (
    AcquireSerializer as AcquireSerializer,
)
from deerflow_sandbox_api.acquire_serialization import (
    AcquireSerializerClosed as AcquireSerializerClosed,
)
from deerflow_sandbox_api.acquire_serialization import (
    _AsyncAcquire as _AsyncAcquire,
)
from deerflow_sandbox_api.acquire_serialization import (
    _Entry as _Entry,
)

__all__ = [
    "AcquireSerializer",
    "AcquireSerializerClosed",
    "DEFAULT_MAX_WORKERS",
]
