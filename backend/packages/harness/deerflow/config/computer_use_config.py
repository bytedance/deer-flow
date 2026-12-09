"""Optional per-thread Computer Use sidecar configuration (disabled by default)."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationInfo, field_validator, model_validator

from deerflow.config._boolean_guards import reject_boolean

_BASE_URL_ERROR = "computer_use.remote.base_url must be an HTTP(S) base URL without credentials, query or fragment"

MAX_SECRET_REFS = 32
SECRET_REF_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ENV_VAR_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


class ComputerLeaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    default_ttl_minutes: int = Field(default=15, ge=1, le=60, description="Default consent lease duration in minutes")
    max_ttl_minutes: int = Field(default=60, ge=1, le=60, description="Maximum consent lease duration in minutes")

    @field_validator("default_ttl_minutes", "max_ttl_minutes", mode="before")
    @classmethod
    def _reject_boolean_ttls(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")

    @model_validator(mode="after")
    def _validate_ttl_bounds(self) -> ComputerLeaseConfig:
        if self.default_ttl_minutes > self.max_ttl_minutes:
            raise ValueError("computer_use.lease.default_ttl_minutes must not exceed max_ttl_minutes")
        return self


class ComputerObservationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    max_frames: int = Field(default=2, ge=1, le=2, description="Maximum transient screenshot frames injected per model call")
    max_text_chars: int = Field(default=12000, ge=1000, le=60000, description="Maximum accessibility tree characters per observation")
    max_elements: int = Field(default=250, ge=1, le=2000, description="Maximum accessibility elements requested per observation")
    max_image_dimension: int = Field(default=1280, ge=256, le=2048, description="Maximum pixel dimension for observation screenshots")

    @field_validator("max_frames", "max_text_chars", "max_elements", "max_image_dimension", mode="before")
    @classmethod
    def _reject_boolean_limits(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")


class ComputerStreamConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = Field(default=True, description="Enable live desktop stream WebSocket for remote sessions")
    frame_interval_ms: int = Field(default=1000, ge=200, le=5000, description="Frame polling interval in milliseconds")
    max_image_dimension: int = Field(default=1280, ge=256, le=2048, description="Maximum pixel dimension for streamed frames")

    @field_validator("frame_interval_ms", "max_image_dimension", mode="before")
    @classmethod
    def _reject_boolean_limits(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")


class ComputerRemoteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    base_url: str | None = Field(default=None, description="Operator-supplied desktop runtime HTTP(S) base URL")
    token: SecretStr | None = Field(default=None, description="Optional bearer token; supports $ENV_VAR through AppConfig")
    timeout_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False, description="Per-request HTTP timeout in seconds")
    allow_insecure_http: bool = Field(default=False, description="Allow plain HTTP to non-loopback hosts on a trusted private network")

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _reject_boolean_timeout(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="a number")

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        parsed = urlsplit(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or any(char.isspace() for char in cleaned):
            raise ValueError(_BASE_URL_ERROR)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(_BASE_URL_ERROR) from exc
        if port == 0:
            raise ValueError(_BASE_URL_ERROR)
        return cleaned

    @field_validator("token")
    @classmethod
    def _validate_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if "\r" in raw or "\n" in raw:
            raise ValueError("computer_use.remote.token must not contain CR or LF characters")
        return value


class ComputerLocalAppGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    bundle_id: str | None = Field(default=None, description="macOS bundle identifier allowed under bounded local control")
    executable: str | None = Field(default=None, description="Absolute executable path allowed under bounded local control")

    @model_validator(mode="after")
    def _validate_exclusive_grant(self) -> ComputerLocalAppGrant:
        bundle_id = self.bundle_id.strip() if isinstance(self.bundle_id, str) else None
        executable = self.executable.strip() if isinstance(self.executable, str) else None
        bundle_id = bundle_id or None
        executable = executable or None
        if (bundle_id is None) == (executable is None):
            raise ValueError("computer_use.local_driver.apps entries must specify exactly one of bundle_id or executable")
        if executable is not None and not (PurePosixPath(executable).is_absolute() or PureWindowsPath(executable).is_absolute()):
            raise ValueError("computer_use.local_driver.apps.executable must be an absolute path")
        self.bundle_id = bundle_id
        self.executable = executable
        return self


class ComputerLocalDriverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    allow_agent_install: bool = Field(default=False, description="Allow exposing the approval-gated computer_install tool")
    apps: list[ComputerLocalAppGrant] = Field(default_factory=list, description="Applications allowed under bounded local control")


class ComputerUseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = Field(default=False, description="Enable the optional per-thread Computer Use sidecar")
    backend: Literal["remote_cua", "local_cua_driver"] = Field(default="remote_cua", description="Desktop backend implementation")
    idle_timeout_seconds: int = Field(default=900, ge=60, le=3600, description="Idle lease expiry in seconds")
    lease: ComputerLeaseConfig = Field(default_factory=ComputerLeaseConfig)
    observation: ComputerObservationConfig = Field(default_factory=ComputerObservationConfig)
    stream: ComputerStreamConfig = Field(default_factory=ComputerStreamConfig)
    remote: ComputerRemoteConfig = Field(default_factory=ComputerRemoteConfig)
    local_driver: ComputerLocalDriverConfig = Field(default_factory=ComputerLocalDriverConfig)
    secrets: dict[str, str] = Field(
        default_factory=dict,
        description="Secret references for computer_type_secret: reference name -> environment variable NAME (a bare name, never $NAME or the value). The value is read from the Gateway environment at call time.",
    )

    @field_validator("idle_timeout_seconds", mode="before")
    @classmethod
    def _reject_boolean_idle_timeout(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")

    @field_validator("secrets", mode="before")
    @classmethod
    def _validate_secrets(cls, value: object) -> object:
        # Error messages never echo a mapped value: an operator who writes
        # ``$NAME`` gets the plaintext substituted by AppConfig at load time, so
        # the value seen here may itself be a secret.
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("computer_use.secrets must be a mapping of reference name to environment variable name")
        if len(value) > MAX_SECRET_REFS:
            raise ValueError(f"computer_use.secrets supports at most {MAX_SECRET_REFS} references")
        for ref, env_name in value.items():
            if not isinstance(ref, str) or not SECRET_REF_PATTERN.fullmatch(ref):
                raise ValueError("computer_use.secrets reference names must be 1-64 characters of letters, digits, '_', '.' or '-', starting with a letter or digit")
            if not isinstance(env_name, str) or not _ENV_VAR_NAME_PATTERN.fullmatch(env_name):
                raise ValueError(f"computer_use.secrets.{ref} must be a bare environment variable name (write NAME, not $NAME or the secret value)")
        return value


def get_computer_use_config(config: object) -> ComputerUseConfig | None:
    """Return ``ComputerUseConfig`` when ``config.computer_use`` is an enabled real config instance."""
    cfg = getattr(config, "computer_use", None)
    if isinstance(cfg, ComputerUseConfig) and cfg.enabled is True:
        return cfg
    return None
