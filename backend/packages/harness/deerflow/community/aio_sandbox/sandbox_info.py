"""Sandbox metadata for cross-process discovery and state persistence."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from deerflow.sandbox.recovery import SandboxFailureEvidence


def apple_launch_generation(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None


@dataclass
class PendingRecovery:
    """One process-local observation; identity detects failures arriving during a probe."""

    evidence: SandboxFailureEvidence
    retry_after: float = 0.0
    ownership_lost: bool = False


@dataclass
class SandboxInfo:
    """Persisted sandbox metadata that enables cross-process discovery.

    This dataclass holds all the information needed to reconnect to an
    existing sandbox from a different process (e.g., gateway vs langgraph,
    multiple workers, or across K8s pods with shared storage).
    """

    sandbox_id: str
    sandbox_url: str  # e.g. http://localhost:8080 or http://k3s:30001
    container_name: str | None = None  # Only for local container backend
    container_id: str | None = None  # Docker ID, Pod UID, or Apple run's caller-selected name
    created_at: float = field(default_factory=time.time)
    # Ephemeral control-plane credentials reconstructed from local Docker
    # discovery. Intentionally excluded from to_dict() and repr so they cannot
    # leak through metadata persistence or routine lifecycle logs.
    request_headers: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    # Discovery-only lifecycle signal. A backend may report a running sandbox
    # whose persisted provisioning policy is incompatible with this process,
    # but it must not destroy that sandbox while merely enumerating it. The
    # provider consumes this flag and performs replacement only after obtaining
    # its local teardown reservation and cross-instance teardown lease.
    requires_replacement: bool = field(default=False, repr=False, compare=False)
    # None means an older remote provisioner did not attest its actual mode.
    lark_cli_broker: bool | None = False
    # Apple Container can attest this launch label but only accepts names for stop.
    apple_generation: str | None = None

    # Guarded by the provider registry lock. Never exported as runtime identity.
    pending_recovery: PendingRecovery | None = field(default=None, init=False, repr=False, compare=False)
    # True after the provider commits to tearing down this quarantined Pod.
    recovery_teardown_started: bool = field(default=False, init=False, repr=False, compare=False)

    @property
    def generation(self) -> str | None:
        """Identity for comparisons and fences, independent of the CLI stop target."""
        return self.apple_generation or self.container_id

    def to_dict(self) -> dict:
        data = {
            "sandbox_id": self.sandbox_id,
            "sandbox_url": self.sandbox_url,
            "container_name": self.container_name,
            "container_id": self.container_id,
            "created_at": self.created_at,
            "lark_cli_broker": self.lark_cli_broker,
        }
        if self.apple_generation is not None:
            data["apple_generation"] = self.apple_generation
        return data

    @classmethod
    def from_dict(cls, data: dict) -> SandboxInfo:
        return cls(
            sandbox_id=data["sandbox_id"],
            sandbox_url=data.get("sandbox_url", data.get("base_url", "")),
            container_name=data.get("container_name"),
            container_id=data.get("container_id"),
            created_at=data.get("created_at", time.time()),
            lark_cli_broker=data.get("lark_cli_broker"),  # Missing attestation stays unverified (None), never silently attested non-broker.
            apple_generation=apple_launch_generation(data.get("apple_generation")),
        )
