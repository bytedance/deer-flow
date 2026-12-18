"""Trusted, shared execution profiles. Archive validation never probes a host."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

import yaml
from pydantic import ConfigDict, Field, model_validator

from .spec import ROOT, EnvironmentSpec, PlanRefused

PROFILES_DIR = ROOT / "environments"
DEFAULT_PROFILE = "local-files-v1"
_ImageID = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_Image = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?$")]


class FrozenEnvironment(EnvironmentSpec):
    """A reviewed profile, plus the physical image IDs resolved before assembly."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    provider: Literal["local", "aio-docker"]
    network: Literal["none", "isolated"]
    capabilities: list[str]
    image: _Image | None = None
    proxy_image: _Image | None = None
    cpus: int | None = Field(default=None, gt=0)
    memory: str | None = Field(default=None, pattern=r"^[1-9][0-9]*[mg]$")
    image_id: _ImageID | None = None
    proxy_image_id: _ImageID | None = None

    @model_validator(mode="after")
    def check_profile(self) -> FrozenEnvironment:
        resources = (self.image, self.proxy_image, self.memory, self.cpus)
        if self.profile == DEFAULT_PROFILE:
            if self.provider != "local" or self.network != "none" or self.capabilities != ["files"] or any((*resources, self.image_id, self.proxy_image_id)):
                raise ValueError("invalid local-files-v1 environment")
        else:
            if self.provider != "aio-docker" or self.network != "isolated" or not all(resources):
                raise ValueError("data-analysis-v1 requires isolated AIO Docker with both images and resource limits")
            if self.capabilities != ["files", "shell", "python", "python.duckdb", "python.openpyxl"]:
                raise ValueError("invalid data-analysis-v1 capabilities")
            if (self.image_id is None) != (self.proxy_image_id is None):
                raise ValueError("both physical image IDs are required together")
        return self

    def require_resolved(self) -> None:
        if self.provider == "aio-docker" and not (self.image_id and self.proxy_image_id):
            raise ValueError("the environment has no resolved Docker image IDs")


def load_profile(selection: EnvironmentSpec | None) -> FrozenEnvironment:
    """Only the runner supplies image references, limits and capabilities."""
    name = selection.profile if selection else DEFAULT_PROFILE
    path = PROFILES_DIR / name / "profile.yaml"
    try:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("linked profile")
        profile = FrozenEnvironment.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        if profile.profile != name or profile.image_id is not None:
            raise ValueError("profile name or runtime IDs")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PlanRefused(f"invalid environment profile {name}") from exc
    return profile


def validate_binding(spec: dict[str, Any], frozen: FrozenEnvironment | None) -> None:
    """Legacy plans omit both fields. Explicit selections always require their receipt."""
    if "environment" not in spec and frozen is None:
        return
    selection = EnvironmentSpec.model_validate(spec.get("environment", {"profile": DEFAULT_PROFILE}))
    if frozen is None or frozen.profile != selection.profile:
        raise ValueError("missing or inconsistent frozen environment")
    frozen.require_resolved()


def checked_resources(environment: FrozenEnvironment, receipt: dict[str, Any], identity: dict[str, Any]) -> tuple[str, ...]:
    """Offline validation. Return only identities which must be unique across this execution."""
    expected = {**identity, "provider": environment.provider, "profile": environment.profile}
    if not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError("environment receipt belongs to another trial")
    attempt_id = receipt.get("attempt_id")
    if not isinstance(attempt_id, str) or not re.fullmatch(r"[a-f0-9]{32}", attempt_id):
        raise ValueError("invalid environment attempt")
    cleanup = receipt.get("cleanup")
    if receipt.get("isolation_verified") is not True or not isinstance(cleanup, dict) or cleanup.get("status") != "confirmed" or cleanup.get("recovered"):
        raise ValueError("trial isolation or clean shutdown unconfirmed")
    if environment.provider == "local":
        return (attempt_id,)
    if receipt.get("prefix") != "dfbench" + attempt_id or not receipt.get("daemon_id"):
        raise ValueError("unverified Docker attempt")
    if any(receipt.get(k) != getattr(environment, k) for k in ("image_id", "proxy_image_id", "network", "cpus", "memory")):
        raise ValueError("Docker settings differ from the frozen environment")
    resources = tuple(receipt.get(k) for k in ("container_id", "proxy_id", "network_id", "egress_id"))
    if any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in resources) or len(set(resources)) != len(resources):
        raise ValueError("invalid Docker resource identity")
    return (attempt_id, *resources)
