"""Prepare an isolated skill view when an execution first uses a sandbox."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from deerflow.sandbox.exceptions import SandboxNotFoundError, SandboxRuntimeError
from deerflow.sandbox.lease import can_reuse_cached_sandbox, can_reuse_cached_sandbox_async, get_sandbox_lease_manager, run_sync_lifecycle_operation
from deerflow.sandbox.recovery import SandboxInstanceRef, supports_instance_recovery
from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider, get_sandbox_provider

if TYPE_CHECKING:
    from deerflow.config.paths import SkillSandboxScope
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider
    from deerflow.skills.projection import SkillProjectionPaths, ThreadSkillViewRevision

logger = logging.getLogger(__name__)

DEFERRED_SKILL_VIEW_KEY = "__deferred_sandbox_skill_view"
SHARED_THREAD_SKILL_VIEW_KEY = "__shared_thread_skill_view"
# The published projection revision behind SHARED_THREAD_SKILL_VIEW_KEY, so
# durable batch items can verify and pin exactly that view later.
SHARED_THREAD_SKILL_VIEW_REVISION_KEY = "__shared_thread_skill_view_revision"
# Private agent-state channel mirroring SHARED_THREAD_SKILL_VIEW_KEY. The live
# context dies with the process; a run continued from a checkpoint (input=None)
# resumes at the pending tool node without running ``before_agent``, so the
# checkpointed copy is the only view the resumed ``task`` call can read.
SHARED_THREAD_SKILL_VIEW_STATE_KEY = "shared_thread_skill_view"
# The published revision behind the checkpointed view, in the same JSON shape
# as the live context (``ThreadSkillViewRevision.to_json``). A resumed run
# verifies it before reusing the lead's sandbox; an older checkpoint has no
# revision and therefore keeps the isolated path.
SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY = "shared_thread_skill_view_revision"


def normalize_shared_thread_skill_view(value: object) -> tuple[str, ...] | None:
    """Return ``value`` as a skill-view tuple, or ``None`` when it is not one.

    Checkpointers round-trip the tuple as a list, so both shapes are accepted;
    a mixed or malformed sequence is treated as no view at all.
    """
    if isinstance(value, tuple):
        return value if all(isinstance(name, str) for name in value) else None
    if isinstance(value, list):
        return tuple(value) if all(isinstance(name, str) for name in value) else None
    return None


def normalize_shared_thread_skill_view_revision(value: object) -> ThreadSkillViewRevision | None:
    """Return ``value`` as a published revision, or ``None`` when it is not one.

    ``ThreadSkillViewRevision.to_json()`` survives a checkpoint as a plain
    dict; the live context carries the object. Malformed values mean the view
    cannot be verified, not that an older revision should be assumed.
    """
    from deerflow.skills.projection import ThreadSkillViewRevision

    if isinstance(value, ThreadSkillViewRevision):
        return value
    return ThreadSkillViewRevision.from_json(value)


class SharedThreadSkillViewSnapshot(NamedTuple):
    """The shared view and the revision it was published as.

    ``from_checkpoint`` is true when the snapshot came from graph state rather
    than the live run context. A resumed run must verify that revision before
    reusing the lead's thread sandbox; a live run just prepared it.
    """

    skills: tuple[str, ...]
    revision: ThreadSkillViewRevision | None
    from_checkpoint: bool


def resolve_shared_thread_skill_view_snapshot(context: object, state: object) -> SharedThreadSkillViewSnapshot | None:
    """Read the shared view and its paired revision from one source.

    ``SandboxMiddleware.before_agent`` publishes the view on both channels. A
    run continued from a checkpoint skips that hook, so the private state
    channel is the fallback. The live context wins when both carry a value.
    Names and revision are always read together from the same channel so a
    stale checkpointed revision cannot be paired with a freshly prepared view.
    """
    if isinstance(context, dict):
        view = normalize_shared_thread_skill_view(context.get(SHARED_THREAD_SKILL_VIEW_KEY))
        if view is not None:
            return SharedThreadSkillViewSnapshot(view, normalize_shared_thread_skill_view_revision(context.get(SHARED_THREAD_SKILL_VIEW_REVISION_KEY)), False)
    if isinstance(state, dict):
        view = normalize_shared_thread_skill_view(state.get(SHARED_THREAD_SKILL_VIEW_STATE_KEY))
        if view is not None:
            return SharedThreadSkillViewSnapshot(view, normalize_shared_thread_skill_view_revision(state.get(SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY)), True)
    return None


def resolve_shared_thread_skill_view(context: object, state: object) -> tuple[str, ...] | None:
    """Read the lead's shared skill view, from the live run context or the checkpoint.

    ``SandboxMiddleware.before_agent`` publishes the view on both channels. A
    run continued from a checkpoint skips that hook, so the private state
    channel is the fallback that keeps a matching subagent on the thread
    sandbox. The live context wins when both carry a value.
    """
    snapshot = resolve_shared_thread_skill_view_snapshot(context, state)
    return snapshot.skills if snapshot is not None else None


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
