"""Process-local identities and failure evidence for instance-aware providers."""

from dataclasses import dataclass
from enum import StrEnum

from deerflow_sandbox_api.exceptions import SandboxRecoveryDeferredError
from deerflow_sandbox_api.sandbox import Sandbox


@dataclass(frozen=True, slots=True, eq=False)
class SandboxInstanceRef:
    """One concrete client. A replacement can reuse its predecessor's logical ID."""

    sandbox_id: str
    sandbox: Sandbox

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SandboxInstanceRef):
            return NotImplemented
        return self.sandbox_id == other.sandbox_id and self.sandbox is other.sandbox

    def __hash__(self) -> int:
        return hash((self.sandbox_id, id(self.sandbox)))


class SandboxRecoveryDrainRequired(SandboxRecoveryDeferredError):
    """A sealed client can be replaced once its holders release this exact ref."""

    def __init__(self, ref: SandboxInstanceRef):
        super().__init__(ref.sandbox_id, "waiting for holders of the sealed client to release it")
        self.ref = ref


class SandboxFailureEvidence(StrEnum):
    """What the reporting client knows about its own generation."""

    SUSPECT = "suspect"  # A transport failed. The command and runtime may still be running.
    GONE = "gone"  # The provider has affirmative evidence that this generation ended.


def supports_instance_recovery(provider: object) -> bool:
    """Opt in explicitly, including for external providers implementing the legacy API."""
    return getattr(provider, "supports_instance_recovery", False) is True
