"""Prepare an isolated skill view when an execution first uses a sandbox."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from deerflow.sandbox.exceptions import SandboxNotFoundError, SandboxRuntimeError
from deerflow.sandbox.lease import can_reuse_cached_sandbox, can_reuse_cached_sandbox_async, get_sandbox_lease_manager, run_sync_lifecycle_operation
from deerflow.sandbox.recovery import SandboxInstanceRef, supports_instance_recovery
from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider, get_sandbox_provider

if TYPE_CHECKING:
    from deerflow.config.paths import SkillSandboxScope
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider
    from deerflow.skills.projection import SkillProjectionPaths

logger = logging.getLogger(__name__)

DEFERRED_SKILL_VIEW_KEY = "__deferred_sandbox_skill_view"
SHARED_THREAD_SKILL_VIEW_KEY = "__shared_thread_skill_view"
SHARED_THREAD_SKILL_VIEW_STATE_KEY = "__shared_thread_skill_view"
# The published projection revision behind SHARED_THREAD_SKILL_VIEW_KEY, so
# durable batch items can verify and pin exactly that view later.
SHARED_THREAD_SKILL_VIEW_REVISION_KEY = "__shared_thread_skill_view_revision"
SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY = "__shared_thread_skill_view_revision"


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

    def _bound_sandbox(self) -> tuple[SandboxProvider, SandboxInstanceRef] | None:
        sandbox = self.sandbox
        if sandbox is None:
            return None
        provider = get_initialized_sandbox_provider()
        if provider is None or get_sandbox_lease_manager(provider).binding_for(self.owner_id) != sandbox.id:
            return None
        return (provider, SandboxInstanceRef(sandbox.id, sandbox)) if provider.get(sandbox.id) is sandbox else None

    def _reuse_bound_sandbox(self) -> Sandbox | None:
        if (bound := self._bound_sandbox()) is not None:
            provider, ref = bound
            if can_reuse_cached_sandbox(provider, ref):
                return ref.sandbox
        return None

    async def _reuse_bound_sandbox_async(self) -> Sandbox | None:
        if (bound := self._bound_sandbox()) is not None:
            provider, ref = bound
            if await can_reuse_cached_sandbox_async(provider, ref):
                return ref.sandbox
        return None

    @staticmethod
    def _publish(runtime: Any, sandbox: Sandbox) -> Sandbox:
        runtime.context["sandbox_id"] = sandbox.id
        runtime.state["sandbox"] = {"sandbox_id": sandbox.id}
        return sandbox

    @staticmethod
    def _clear(runtime: Any) -> None:
        runtime.context.pop("sandbox_id", None)
        runtime.state.pop("sandbox", None)

    def _verify_instance(self, provider: SandboxProvider, ref: SandboxInstanceRef) -> None:
        if supports_instance_recovery(provider) and provider.get_scoped(ref.sandbox_id, thread_id=self.scope, user_id=self.user_id) is not ref.sandbox:
            raise SandboxNotFoundError("Sandbox changed while preparing its skill view", sandbox_id=ref.sandbox_id)

    def _rollback(self, provider: SandboxProvider, ref: SandboxInstanceRef) -> None:
        try:
            get_sandbox_lease_manager(provider).release(self.owner_id, expected_ref=ref if supports_instance_recovery(provider) else None)
        except Exception:
            logger.warning("Failed to roll back sandbox acquisition: %s", ref.sandbox_id, exc_info=True)

    async def _rollback_async(self, provider: SandboxProvider, ref: SandboxInstanceRef) -> None:
        try:
            await get_sandbox_lease_manager(provider).release_async(self.owner_id, expected_ref=ref if supports_instance_recovery(provider) else None)
        except Exception:
            logger.warning("Failed to roll back async sandbox acquisition: %s", ref.sandbox_id, exc_info=True)

    def initialize(self, runtime: Any) -> Sandbox:
        if (sandbox := self._reuse_bound_sandbox()) is not None:
            return self._publish(runtime, sandbox)
        with self._sync_lock:
            if (sandbox := self._reuse_bound_sandbox()) is not None:
                return self._publish(runtime, sandbox)
            self.sandbox = None
            self._clear(runtime)
            provider = self._prepare_provider()
            ref = get_sandbox_lease_manager(provider).acquire_ref(self.owner_id, self.scope, user_id=self.user_id)
            try:
                self.sync(provider, ref.sandbox)
                self._verify_instance(provider, ref)
            except BaseException:
                self._rollback(provider, ref)
                raise
            self.sandbox = ref.sandbox
            return self._publish(runtime, ref.sandbox)

    async def initialize_async(self, runtime: Any) -> Sandbox:
        if (sandbox := await self._reuse_bound_sandbox_async()) is not None:
            return self._publish(runtime, sandbox)
        async with self._get_async_lock():
            if (sandbox := await self._reuse_bound_sandbox_async()) is not None:
                return self._publish(runtime, sandbox)
            self.sandbox = None
            self._clear(runtime)
            provider = await run_sync_lifecycle_operation(self._prepare_provider)
            ref = await get_sandbox_lease_manager(provider).acquire_ref_async(self.owner_id, self.scope, user_id=self.user_id)
            try:
                await run_sync_lifecycle_operation(self.sync, provider, ref.sandbox)
                self._verify_instance(provider, ref)
            except BaseException:
                await self._rollback_async(provider, ref)
                raise
            self.sandbox = ref.sandbox
            return self._publish(runtime, ref.sandbox)
