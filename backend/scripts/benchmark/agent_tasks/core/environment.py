"""Trusted, shared execution profiles. Archive validation never probes a host."""

from __future__ import annotations

import keyword
import re
from typing import Annotated, Any, Literal

import yaml
from pydantic import ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from .spec import ROOT, EnvironmentSpec, PlanRefused

PROFILES_DIR = ROOT / "environments"
DEFAULT_PROFILE = "local-files-v1"
PROFILE_CONTRACT = 2
_ImageID = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_Image = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?$")]


def is_python_capability(name: str) -> bool:
    """Profiles name one public import, never an import expression or a path."""
    if name == "python":
        return True
    match = re.fullmatch(r"python\.([A-Za-z][A-Za-z0-9_]{0,127})", name)
    return match is not None and not keyword.iskeyword(match[1])


def known_capability(name: str) -> bool:
    return name in {"files", "shell"} or is_python_capability(name)


class FrozenEnvironment(EnvironmentSpec):
    """A reviewed profile, plus the physical image IDs resolved before assembly."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    contract: int = Field(default=1, ge=1, exclude_if=lambda v: v == 1)
    provider: Literal["local", "aio-docker"]
    network: Literal["none", "isolated"]
    capabilities: list[str]
    versions: dict[str, Annotated[str, Field(min_length=1)]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    image: _Image | None = None
    proxy_image: _Image | None = None
    cpus: int | None = Field(default=None, gt=0)
    memory: str | None = Field(default=None, pattern=r"^[1-9][0-9]*[mg]$")
    image_id: _ImageID | None = None
    proxy_image_id: _ImageID | None = None

    @property
    def sandbox(self) -> Literal["local", "docker"]:
        return "docker" if self.provider == "aio-docker" else "local"

    @field_validator("contract")
    @classmethod
    def supported_contract(cls, value: int) -> int:
        if value > PROFILE_CONTRACT:
            raise PydanticCustomError("runner_too_old", "runner is too old for this environment contract")
        return value

    @field_validator("capabilities")
    @classmethod
    def canonical_capabilities(cls, names: list[str], info: ValidationInfo) -> list[str]:
        return sorted(set(names)) if info.data.get("contract") == 2 else names

    @model_validator(mode="after")
    def check_profile(self) -> FrozenEnvironment:
        if self.contract == 1:
            if "versions" in self.model_fields_set:
                raise ValueError("contract 1 has no versions field")
            if self.profile not in {"local-files-v1", "data-analysis-v1"}:
                raise ValueError("unknown contract 1 environment")
            return self._check_profile_v1()

        for name in self.capabilities:
            if not known_capability(name):
                raise ValueError(f"unsupported capability for {self.provider}: {name}")
            if name.startswith("python.") and "python" not in self.capabilities:
                raise ValueError(f"capability {name} requires its parent")
        if any(name not in self.capabilities or not is_python_capability(name) for name in self.versions):
            raise ValueError("versions require a declared versioned capability")
        resources = (self.image, self.proxy_image, self.memory, self.cpus)
        if self.provider == "local":
            if self.network != "none" or self.capabilities != ["files"] or any((*resources, self.image_id, self.proxy_image_id)):
                raise ValueError("local requires files only, with no network or Docker settings")
        else:
            if self.network != "isolated" or not all(resources) or not {"files", "shell"}.issubset(self.capabilities):
                raise ValueError("AIO Docker requires isolated networking, both images, limits, files and shell")
            if (self.image_id is None) != (self.proxy_image_id is None):
                raise ValueError("both physical image IDs are required together")
        return self

    def _check_profile_v1(self) -> FrozenEnvironment:
        """Preserve the two original profiles, including their capability order."""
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
        if profile.contract != PROFILE_CONTRACT or profile.profile != name or profile.image_id is not None:
            raise ValueError("profile contract, name or runtime IDs")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        if isinstance(exc, ValidationError) and any(error["type"] == "runner_too_old" for error in exc.errors(include_input=False)):
            raise PlanRefused("runner is too old for this environment contract") from exc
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
