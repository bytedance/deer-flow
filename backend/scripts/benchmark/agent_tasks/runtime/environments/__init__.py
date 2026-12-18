"""Adapter selection is owned by the runner, never by a serialized class path."""

import uuid

from ...core.environment import FrozenEnvironment
from .aio_docker import AioDocker
from .base import EnvironmentAdapter
from .local import LocalFiles


def adapter_for(profile: FrozenEnvironment) -> EnvironmentAdapter:
    return {"local": LocalFiles, "aio-docker": AioDocker}[profile.provider](profile)


def new_prefix() -> str:
    """Preview only. Trial prefixes use the attempt's own identity."""
    return "dfbench" + uuid.uuid4().hex


def worker_env(environment: FrozenEnvironment, container_prefix: str | None) -> dict[str, str]:
    return adapter_for(environment).worker_env(container_prefix)


def preflight(environment: FrozenEnvironment) -> FrozenEnvironment:
    return adapter_for(environment).preflight()
