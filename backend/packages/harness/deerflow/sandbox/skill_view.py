"""Prepare an isolated skill view when an execution first uses a sandbox."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from deerflow.sandbox.exceptions import SandboxNotFoundError, SandboxRuntimeError
from deerflow.sandbox.lease import get_sandbox_lease_manager, run_sync_lifecycle_operation
from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider, get_sandbox_provider

if TYPE_CHECKING:
    from deerflow.config.paths import SkillSandboxScope
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider
    from deerflow.skills.projection import SkillProjectionPaths

logger = logging.getLogger(__name__)

DEFERRED_SKILL_VIEW_KEY = "__deferred_sandbox_skill_view"
SHARED_THREAD_SKILL_VIEW_KEY = "__shared_thread_skill_view"


class DeferredSkillView:
    """Share preparation across one agent execution's parallel tool calls."""

    def __init__(
        self,
        scope: SkillSandboxScope,
        user_id: str,
        owner_id: str,
        prepare: Callable[[], SkillProjectionPaths | None],
    ) -> None:
        self.scope = scope
        self.user_id = user_id
        self.owner_id = owner_id
        self._prepare = prepare
        self._projection: SkillProjectionPaths | None = None
        self.sandbox: Sandbox | None = None
        self._sync_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None

    def _get_async_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def prepare(self) -> None:
        if self._projection is None:
            self._projection = self._prepare()
            if self._projection is None:
                raise SandboxRuntimeError("The isolated sandbox skill projection is missing")

    def sync(self, provider: SandboxProvider, sandbox: Sandbox) -> None:
        projection = self._projection
        if projection is None:
            raise SandboxRuntimeError("The isolated sandbox skill projection is missing")
        provider.sync_agent_skills(sandbox.id, thread_id=self.scope, user_id=self.user_id, projection=projection)

    def _prepare_provider(self) -> SandboxProvider:
        provider = get_sandbox_provider()
        provider.require_isolated_skill_scope()
        self.prepare()
        return provider

    def _bound_sandbox(self) -> Sandbox | None:
        sandbox = self.sandbox
        if sandbox is None:
            return None
        provider = get_initialized_sandbox_provider()
        if provider is None or get_sandbox_lease_manager(provider).binding_for(self.owner_id) != sandbox.id:
            return None
        return sandbox if provider.get(sandbox.id) is sandbox else None

    @staticmethod
    def _publish(runtime: Any, sandbox: Sandbox) -> Sandbox:
        runtime.context["sandbox_id"] = sandbox.id
        runtime.state["sandbox"] = {"sandbox_id": sandbox.id}
        return sandbox

    @staticmethod
    def _clear(runtime: Any) -> None:
        runtime.context.pop("sandbox_id", None)
        runtime.state.pop("sandbox", None)

    def _rollback(self, provider: SandboxProvider, sandbox_id: str) -> None:
        try:
            get_sandbox_lease_manager(provider).release(self.owner_id)
        except Exception:
            logger.warning("Failed to roll back sandbox acquisition: %s", sandbox_id, exc_info=True)

    async def _rollback_async(self, provider: SandboxProvider, sandbox_id: str) -> None:
        try:
            await get_sandbox_lease_manager(provider).release_async(self.owner_id)
        except Exception:
            logger.warning("Failed to roll back async sandbox acquisition: %s", sandbox_id, exc_info=True)

    def initialize(self, runtime: Any) -> Sandbox:
        if (sandbox := self._bound_sandbox()) is not None:
            return self._publish(runtime, sandbox)
        with self._sync_lock:
            if (sandbox := self._bound_sandbox()) is not None:
                return self._publish(runtime, sandbox)
            self.sandbox = None
            self._clear(runtime)
            provider = self._prepare_provider()
            sandbox_id = get_sandbox_lease_manager(provider).acquire(self.owner_id, self.scope, user_id=self.user_id)
            try:
                sandbox = provider.get(sandbox_id)
                if sandbox is None:
                    raise SandboxNotFoundError("Sandbox not found after acquisition", sandbox_id=sandbox_id)
                self.sync(provider, sandbox)
            except BaseException:
                self._rollback(provider, sandbox_id)
                raise
            self.sandbox = sandbox
            return self._publish(runtime, sandbox)

    async def initialize_async(self, runtime: Any) -> Sandbox:
        if (sandbox := self._bound_sandbox()) is not None:
            return self._publish(runtime, sandbox)
        async with self._get_async_lock():
            if (sandbox := self._bound_sandbox()) is not None:
                return self._publish(runtime, sandbox)
            self.sandbox = None
            self._clear(runtime)
            provider = await run_sync_lifecycle_operation(self._prepare_provider)
            sandbox_id = await get_sandbox_lease_manager(provider).acquire_async(self.owner_id, self.scope, user_id=self.user_id)
            try:
                sandbox = provider.get(sandbox_id)
                if sandbox is None:
                    raise SandboxNotFoundError("Sandbox not found after acquisition", sandbox_id=sandbox_id)
                await run_sync_lifecycle_operation(self.sync, provider, sandbox)
            except BaseException:
                await self._rollback_async(provider, sandbox_id)
                raise
            self.sandbox = sandbox
            return self._publish(runtime, sandbox)
