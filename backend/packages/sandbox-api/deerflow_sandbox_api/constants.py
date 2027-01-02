"""Shared constants for ``deerflow-sandbox-api``."""

from __future__ import annotations

#: Contract version. Before 1.0, minors may break and patches are additive.
#: From 1.0 on, bump the major for breaking changes.
SANDBOX_API_VERSION = "0.1.0"

#: Virtual path prefix seen by agents inside the sandbox.
VIRTUAL_PATH_PREFIX = "/mnt/user-data"

__all__ = [
    "SANDBOX_API_VERSION",
    "VIRTUAL_PATH_PREFIX",
]
