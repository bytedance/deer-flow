from __future__ import annotations

import shutil
import sys

from deerflow.config import get_app_config
from deerflow.config.sandbox_config import BwrapSandboxConfig
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.local.local_sandbox import PathMapping
from deerflow.sandbox.local.local_sandbox_provider import (
    DEFAULT_MAX_CACHED_THREAD_SANDBOXES,
    LocalSandboxProvider,
)

from .bwrap_sandbox import BwrapSandbox


class BwrapSandboxProvider(LocalSandboxProvider):
    """Linux-only bubblewrap provider for hosts without Docker or Kubernetes."""

    _sandbox_id_prefix = "bwrap"
    _generic_sandbox_id = "bwrap"

    @property
    def supports_agent_skill_isolation(self) -> bool:
        return True

    def __init__(self, max_cached_threads: int = DEFAULT_MAX_CACHED_THREAD_SANDBOXES):
        super().__init__(max_cached_threads=max_cached_threads)
        self._bwrap_config = self._load_bwrap_config()
        self._require_runtime()

    def _load_bwrap_config(self) -> BwrapSandboxConfig:
        try:
            config = get_app_config()
        except Exception as exc:
            raise SandboxRuntimeError("Failed to load sandbox.bwrap configuration") from exc
        bwrap = getattr(config.sandbox, "bwrap", None)
        if bwrap is None:
            return BwrapSandboxConfig()
        if not isinstance(bwrap, BwrapSandboxConfig):
            raise SandboxRuntimeError("sandbox.bwrap must be a BwrapSandboxConfig mapping")
        return bwrap

    @staticmethod
    def _require_runtime() -> str:
        if not sys.platform.startswith("linux"):
            raise SandboxRuntimeError("BwrapSandboxProvider is Linux-only; bubblewrap requires Linux namespaces.")
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise SandboxRuntimeError("BwrapSandboxProvider requires bubblewrap (bwrap) on PATH.")
        return bwrap

    def _create_sandbox(
        self,
        sandbox_id: str,
        path_mappings: list[PathMapping],
    ) -> BwrapSandbox:
        return BwrapSandbox(
            sandbox_id,
            path_mappings=path_mappings,
            environment=self._environment,
            bwrap_config=self._bwrap_config,
            bwrap_path=self._require_runtime(),
        )

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        self._require_runtime()
        return super().acquire(thread_id, user_id=user_id)
