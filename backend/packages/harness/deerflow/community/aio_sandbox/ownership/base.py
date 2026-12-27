"""Compatibility shim: the ownership contract now lives in ``deerflow.sandbox.ownership.base``."""

from deerflow.sandbox.ownership.base import OwnershipBackendError as OwnershipBackendError
from deerflow.sandbox.ownership.base import RenewOutcome as RenewOutcome
from deerflow.sandbox.ownership.base import SandboxOwnershipStore as SandboxOwnershipStore

__all__ = [
    "OwnershipBackendError",
    "RenewOutcome",
    "SandboxOwnershipStore",
]
