import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace as dc_replace
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, override

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.graph import END
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command, Overwrite

from deerflow.agents.human_input import extract_unanswered_human_input_request, read_human_input_response
from deerflow.agents.interaction_policy import resolve_run_interaction_policy
from deerflow.agents.thread_state import SandboxStateField, ThreadDataStateField, sandbox_replacement_update
from deerflow.authz.sandbox_authz import (
    authorize_sandbox_execution,
    authorize_sandbox_execution_async,
    safe_app_config,
    safe_app_config_async,
)
from deerflow.config.paths import SkillSandboxScope
from deerflow.runtime.user_context import resolve_runtime_user_id, runtime_authorization_context
from deerflow.sandbox import get_sandbox_provider
from deerflow.sandbox.exceptions import SandboxAuthorizationError, SandboxRuntimeError
from deerflow.sandbox.identity import SKILL_SANDBOX_SCOPE_KEY, sandbox_thread_id
from deerflow.sandbox.lease import (
    ensure_sandbox_lease_owner,
    get_sandbox_lease_manager,
    run_sync_lifecycle_operation,
    sandbox_lease_owner,
    sandbox_prewarm_cleanup_registered,
    sandbox_tool_lease_scope,
    sandbox_tool_lease_scope_async,
)
from deerflow.sandbox.overwrite import unwrap_sandbox
from deerflow.sandbox.prewarm import close_sandbox_prewarm, start_sandbox_prewarm
from deerflow.sandbox.recovery import SandboxInstanceRef, supports_instance_recovery
from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider
from deerflow.sandbox.skill_view import (
    DEFERRED_SKILL_VIEW_KEY,
    SHARED_THREAD_SKILL_VIEW_KEY,
    SHARED_THREAD_SKILL_VIEW_REVISION_KEY,
    SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY,
    SHARED_THREAD_SKILL_VIEW_STATE_KEY,
    DeferredSkillView,
)
from deerflow.utils.file_io import await_drained

if TYPE_CHECKING:
    from deerflow.skills.projection import ThreadSkillViewRevision
    from deerflow.skills.storage.skill_storage import SkillStorage

logger = logging.getLogger(__name__)

NETWORK_POLICY_HUMAN_INPUT_SOURCE = "sandbox_network"
_NETWORK_POLICY_DECISIONS = frozenset({"deny", "allow_temporary", "allow_sandbox"})


def _network_approval_is_non_interactive(context: Mapping[str, object]) -> bool:
    return not resolve_run_interaction_policy({"context": context}).allows_clarification


def _result_asks_for_human_input(result: ToolMessage | Command) -> bool:
    """Whether the tool result already carries an unanswered human-input request.

    A ``Command`` whose update holds several messages counts as pending when any
    of them asks for input: the run ends on every message, so consuming an event
    here would drop it behind the pending question.
    """
    if isinstance(result, ToolMessage):
        messages: list[Any] = [result]
    elif isinstance(result, Command):
        update = result.update
        raw_messages = update.get("messages") if isinstance(update, dict) else None
        if isinstance(raw_messages, ToolMessage):
            messages = [raw_messages]
        elif isinstance(raw_messages, (list, tuple)):
            messages = list(raw_messages)
        else:
            messages = []
    else:
        return False
    return extract_unanswered_human_input_request(messages) is not None


def _append_network_note(content: object, note: str) -> object:
    """Append *note* to a tool result's content without dropping the result."""
    if isinstance(content, str):
        return f"{content}\n\n{note}" if content.strip() else note
    if isinstance(content, list):
        return [*content, {"type": "text", "text": note}]
    return note


def _single_tool_message(result: ToolMessage | Command) -> ToolMessage | None:
    """Return the tool message a result carries, or None when it is ambiguous."""
    if not isinstance(result, (ToolMessage, Command)):
        return None
    if isinstance(result, ToolMessage):
        return result
    update = result.update
    messages = update.get("messages") if isinstance(update, dict) else None
    if isinstance(messages, ToolMessage):
        return messages
    if isinstance(messages, (list, tuple)) and len(messages) == 1 and isinstance(messages[0], ToolMessage):
        return messages[0]
    return None


def _network_approval_payload(
    request_id: str,
    host: str,
    port: int,
    tool_call_id: str,
    ttl_label: str,
) -> dict[str, object]:
    return {
        "version": 1,
        "kind": "human_input_request",
        "source": NETWORK_POLICY_HUMAN_INPUT_SOURCE,
        "request_id": request_id,
        "tool_call_id": tool_call_id,
        "clarification_type": "risk_confirmation",
        "title": "Sandbox network access",
        "question": f"A sandbox network request to {host}:{port} was blocked. Allow this sandbox to connect to {host}:{port}?",
        "context": "Private, loopback, link-local, multicast, and cloud metadata addresses can never be approved.",
        "input_mode": "single_choice",
        "options": [
            {"id": "deny", "label": "Deny", "value": "Deny network access"},
            {"id": "allow_temporary", "label": f"Allow for {ttl_label}", "value": f"Allow network access for {ttl_label}"},
            {"id": "allow_sandbox", "label": "Allow for this sandbox", "value": "Allow network access for this sandbox"},
        ],
    }


class SandboxMiddlewareState(AgentState):
    """Compatible with the `ThreadState` schema."""

    sandbox: SandboxStateField
    thread_data: ThreadDataStateField
    # Checkpointed copy of the shared thread skill view. Kept out of the agent
    # input/output schemas: it is middleware bookkeeping, not conversation data.
    shared_thread_skill_view: NotRequired[Annotated[tuple[str, ...] | None, PrivateStateAttr]]
    # The revision that view was published as, in the same JSON shape as the
    # live context, so a resumed run can verify the view before reusing it.
    shared_thread_skill_view_revision: NotRequired[Annotated[dict[str, object] | None, PrivateStateAttr]]


class SandboxMiddleware(AgentMiddleware[SandboxMiddlewareState]):
    """Create a sandbox environment and assign it to an agent.

    Lifecycle Management:
    - With lazy_init=True (default): Sandbox is acquired on first tool call
    - With lazy_init=False: Sandbox is acquired on first agent invocation (before_agent)
    - Concurrent lead/subagent executions hold independent process-local leases
    - Only the final execution release parks a remote sandbox in its warm pool
    - Provider shutdown remains the terminal cleanup boundary
    """

    state_schema = SandboxMiddlewareState

    def __init__(
        self,
        lazy_init: bool = True,
        *,
        available_skills: set[str] | None = None,
        owns_agent_skill_projection: bool = True,
        skill_storage: "SkillStorage | None" = None,
        isolate_skill_files: bool = False,
        app_config: Any | None = None,
    ):
        """Initialize sandbox middleware.

        Args:
            lazy_init: If True, defer sandbox acquisition until first tool call.
                      If False, acquire sandbox eagerly in before_agent().
                      Default is True for optimal performance.
            owns_agent_skill_projection: Whether this middleware may create or
                rebuild the thread's physical skill projection.
            skill_storage: Explicit catalog for the skill projection.
            isolate_skill_files: Use a separate provider scope for this skill
                allowlist while keeping the thread's data directories shared.
            app_config: Explicit AppConfig for skill storage resolution.
        """
        super().__init__()
        self._lazy_init = lazy_init
        self._available_skills = set(available_skills) if available_skills is not None else None
        self._owns_agent_skill_projection = owns_agent_skill_projection
        self._skill_storage = skill_storage
        if isolate_skill_files and available_skills is None:
            raise ValueError("An isolated sandbox skill view requires an explicit allowlist")
        self._isolate_skill_files = isolate_skill_files
        self._app_config = app_config

    def _bind_skill_scope(self, runtime: Runtime) -> str | None:
        context = runtime.context
        thread_id = (context or {}).get("thread_id")
        if isinstance(context, dict):
            context.pop(SHARED_THREAD_SKILL_VIEW_KEY, None)
            context.pop(SHARED_THREAD_SKILL_VIEW_REVISION_KEY, None)
        if not self._isolate_skill_files:
            if isinstance(context, dict):
                context.pop(SKILL_SANDBOX_SCOPE_KEY, None)
                context.pop(DEFERRED_SKILL_VIEW_KEY, None)
            return thread_id
        if not isinstance(context, dict) or not thread_id:
            raise SandboxRuntimeError("An isolated sandbox skill view requires a thread ID")
        assert self._available_skills is not None
        scope = SkillSandboxScope(thread_id, self._available_skills)
        context[SKILL_SANDBOX_SCOPE_KEY] = scope
        return scope

    def _record_shared_thread_skill_view(
        self,
        runtime: Runtime,
        shared_view: tuple[str, ...] | None,
        revision: "ThreadSkillViewRevision | None" = None,
    ) -> None:
        if not isinstance(runtime.context, dict):
            return
        if shared_view is None:
            runtime.context.pop(SHARED_THREAD_SKILL_VIEW_KEY, None)
            runtime.context.pop(SHARED_THREAD_SKILL_VIEW_REVISION_KEY, None)
            return
        runtime.context[SHARED_THREAD_SKILL_VIEW_KEY] = shared_view
        if revision is None:
            runtime.context.pop(SHARED_THREAD_SKILL_VIEW_REVISION_KEY, None)
            return
        runtime.context[SHARED_THREAD_SKILL_VIEW_REVISION_KEY] = revision

    @staticmethod
    def _shared_thread_skill_view_update(
        state: SandboxMiddlewareState,
        shared_view: tuple[str, ...] | None,
        revision: "ThreadSkillViewRevision | None" = None,
    ) -> dict | None:
        """Persist this run's shared view and revision so a resumed run can verify it.

        ``before_agent`` does not run when a run continues from a checkpoint
        (for example after a Gateway restart), so the in-process context alone
        loses the view. The update is only emitted when it changes something:
        a run without a shared view clears a value an earlier run on the same
        thread left behind, so a restricted subagent can never inherit it.
        The revision is written (or cleared) alongside the names, so a stale
        revision can never be paired with a newer view.
        """
        revision_json = revision.to_json() if revision is not None else None
        if shared_view is None and state.get(SHARED_THREAD_SKILL_VIEW_STATE_KEY) is None and state.get(SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY) is None:
            return None
        update = {SHARED_THREAD_SKILL_VIEW_STATE_KEY: shared_view}
        # Only carry the revision key when there is one to record or the state already has one to
        # clear; a run that never had a revision keeps the exact update it had before.
        if revision_json is not None or SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY in state:
            update[SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY] = revision_json
        return update

    @staticmethod
    def _merge_state_update(update: dict | None, shared_view_update: dict | None) -> dict | None:
        if shared_view_update is None:
            return update
        return {**(update or {}), **shared_view_update}

    def _prepare_projection_and_shared_view(
        self,
        thread_id: str,
        *,
        user_id: str,
    ) -> tuple[object, tuple[str, ...] | None, "ThreadSkillViewRevision | None"]:
        projection = self._prepare_agent_skill_projection(thread_id, user_id=user_id)
        # Request-scoped stores may resolve the same names to different files.
        if projection is None or self._isolate_skill_files or self._skill_storage is not None or self._available_skills is None:
            return projection, None, None
        from deerflow.skills.projection import SkillProjectionPaths, read_published_thread_skill_view, thread_projection_skill_names

        if not isinstance(projection, SkillProjectionPaths):
            return projection, tuple(sorted(self._available_skills)), None
        if not get_sandbox_provider().supports_skill_view_pinning:
            # Only a pinning provider lets durable batch items share this view
            # later, so only it needs the revision, read under the lock.
            if not self._available_skills:
                return projection, (), None
            projected_names = thread_projection_skill_names(projection, app_config=self._app_config)
            return projection, tuple(sorted(self._available_skills & projected_names)), None
        projected_names, revision = read_published_thread_skill_view(projection, self._available_skills, app_config=self._app_config)
        return projection, tuple(sorted(self._available_skills & projected_names)), revision

    def _defer_isolated_view(self, state: SandboxMiddlewareState, runtime: Runtime, scope: SkillSandboxScope) -> dict | None:
        user_id = resolve_runtime_user_id(runtime)
        owner_id = ensure_sandbox_lease_owner(runtime.context)
        if owner_id is None:
            raise SandboxRuntimeError("An isolated sandbox skill view requires an execution owner")
        runtime.context[DEFERRED_SKILL_VIEW_KEY] = DeferredSkillView(scope, user_id, owner_id, partial(self._prepare_agent_skill_projection, scope, user_id=user_id))
        # A child may start with the parent's checkpointed sandbox. Drop that
        # reference before the model or any middleware can use it.
        runtime.context.pop("sandbox_id", None)
        if state.get("sandbox") is not None:
            return {"sandbox": Overwrite(None)}
        return None

    def _prepare_agent_skill_projection(
        self,
        thread_id: str,
        *,
        user_id: str,
    ):
        """Build the run's physical skill view before any sandbox is reused."""
        if not self._owns_agent_skill_projection and not isinstance(thread_id, SkillSandboxScope):
            return None

        from deerflow.config.paths import get_paths

        # Preserve the zero-copy shared view for ordinary threads. A thread
        # that previously used a restricted Agent keeps its stable mount root;
        # an unrestricted run repopulates that root with all enabled skills.
        if self._skill_storage is None and self._available_skills is None and not get_paths().thread_skills_view_dir(thread_id, user_id=user_id).exists():
            return None

        provider = get_sandbox_provider()
        if isinstance(thread_id, SkillSandboxScope) and not self._lazy_init:
            provider.require_isolated_skill_scope()
        if not provider.supports_agent_skill_isolation:
            if self._available_skills is not None or self._skill_storage is not None:
                raise SandboxRuntimeError(f"Sandbox provider {provider.__class__.__name__} cannot enforce per-Agent skill filesystem isolation")
            # The thread projection may have been created under a different
            # provider. An unrestricted run does not need that policy view and
            # may safely use this provider's ordinary shared skill behavior.
            return None

        from deerflow.config import get_app_config
        from deerflow.skills.projection import SkillViewPinnedError, ensure_thread_skill_projection
        from deerflow.skills.storage import get_or_new_user_skill_storage

        app_config = self._app_config if self._app_config is not None else get_app_config()
        try:
            if self._skill_storage is not None:
                from deerflow.skills.storage.skill_storage import validate_injected_skill_storage

                validate_injected_skill_storage(self._skill_storage, container_root=app_config.skills.container_path, user_id=user_id)
                return ensure_thread_skill_projection(self._skill_storage, thread_id, self._available_skills, projection_user_id=user_id)
            storage = get_or_new_user_skill_storage(user_id, app_config=app_config)
            return ensure_thread_skill_projection(storage, thread_id, self._available_skills)
        except SkillViewPinnedError as exc:
            # Running durable batch items share this thread's view.
            raise SandboxRuntimeError(f"{exc} Running durable batch items share it: retry after they finish, or cancel the batch.") from exc

    @staticmethod
    def _require_projection_support(provider, projection) -> None:
        if projection is not None and not provider.supports_agent_skill_isolation:
            raise SandboxRuntimeError(f"Sandbox provider {provider.__class__.__name__} cannot enforce per-Agent skill filesystem isolation")

    def _can_defer_sandbox_acquisition(self, state: SandboxMiddlewareState, runtime: Runtime, projection) -> bool:
        if not self._lazy_init:
            return False
        if projection is None:
            return True
        # Existing or fork-restored state must still be rebound before tools
        # can reuse a sandbox that had a different Agent skill policy.
        if state.get("sandbox") is not None or (runtime.context or {}).get("sandbox_id") is not None:
            return False
        provider = get_sandbox_provider()
        self._require_projection_support(provider, projection)
        # Providers that install the view during acquire may defer, unless
        # the provider needs to refresh an active or initializing remote.
        if not provider.supports_lazy_agent_skill_isolation:
            return False
        context = runtime.context or {}
        thread_id = sandbox_thread_id(context.get("thread_id"), context)
        return not provider.requires_eager_agent_skill_sync(thread_id, user_id=resolve_runtime_user_id(runtime))

    def _acquire_sandbox(
        self,
        thread_id: str,
        *,
        user_id: str,
        owner_id: str | None,
    ) -> str | SandboxInstanceRef:
        provider = get_sandbox_provider()
        if supports_instance_recovery(provider):
            if owner_id is None:
                raise SandboxRuntimeError("Eager sandbox acquisition requires a mutable run context")
            return get_sandbox_lease_manager(provider).acquire_ref(owner_id, thread_id, user_id=user_id)
        if owner_id is None:
            sandbox_id = provider.acquire(thread_id, user_id=user_id)
        else:
            sandbox_id = get_sandbox_lease_manager(provider).acquire(
                owner_id,
                thread_id,
                user_id=user_id,
            )
        logger.info(f"Acquiring sandbox {sandbox_id}")
        return sandbox_id

    async def _acquire_sandbox_async(
        self,
        thread_id: str,
        *,
        user_id: str,
        owner_id: str | None,
    ) -> str | SandboxInstanceRef:
        provider = get_sandbox_provider()
        if supports_instance_recovery(provider):
            if owner_id is None:
                raise SandboxRuntimeError("Eager sandbox acquisition requires a mutable run context")
            return await get_sandbox_lease_manager(provider).acquire_ref_async(owner_id, thread_id, user_id=user_id)
        if owner_id is None:
            sandbox_id = await provider.acquire_async(thread_id, user_id=user_id)
        else:
            sandbox_id = await get_sandbox_lease_manager(provider).acquire_async(
                owner_id,
                thread_id,
                user_id=user_id,
            )
        logger.info(f"Acquiring sandbox {sandbox_id}")
        return sandbox_id

    @staticmethod
    def _retain_existing_sandbox(
        state: SandboxMiddlewareState,
        *,
        thread_id: str,
        user_id: str,
        owner_id: str | None,
    ) -> str | None:
        if owner_id is None:
            return None
        sandbox, fork_restored = unwrap_sandbox(state.get("sandbox"))
        if not isinstance(sandbox, dict) or fork_restored:
            return None
        sandbox_id = sandbox.get("sandbox_id")
        if isinstance(sandbox_id, str):
            provider = get_sandbox_provider()
            sandbox_id = get_sandbox_lease_manager(provider).reuse_or_acquire(
                owner_id,
                sandbox_id,
                thread_id=thread_id,
                user_id=user_id,
            )
            return sandbox_id
        return None

    @staticmethod
    async def _retain_existing_sandbox_async(
        state: SandboxMiddlewareState,
        *,
        thread_id: str,
        user_id: str,
        owner_id: str | None,
    ) -> str | None:
        if owner_id is None:
            return None
        sandbox, fork_restored = unwrap_sandbox(state.get("sandbox"))
        if not isinstance(sandbox, dict) or fork_restored:
            return None
        sandbox_id = sandbox.get("sandbox_id")
        if isinstance(sandbox_id, str):
            provider = get_sandbox_provider()
            sandbox_id = await get_sandbox_lease_manager(provider).reuse_or_acquire_async(
                owner_id,
                sandbox_id,
                thread_id=thread_id,
                user_id=user_id,
            )
            return sandbox_id
        return None

    async def _release_sandbox_async(
        self,
        sandbox_id: str,
        *,
        owner_id: str | None,
    ) -> None:
        provider = get_sandbox_provider()
        if owner_id is not None:
            await get_sandbox_lease_manager(provider).release_async(owner_id)
            return
        if not supports_instance_recovery(provider):
            await await_drained(asyncio.to_thread(provider.release, sandbox_id))

    @override
    def before_agent(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        thread_id = self._bind_skill_scope(runtime)
        if thread_id is None:
            return self._merge_state_update(super().before_agent(state, runtime), self._shared_thread_skill_view_update(state, None))
        if isinstance(thread_id, SkillSandboxScope) and self._lazy_init:
            return self._merge_state_update(self._defer_isolated_view(state, runtime, thread_id), self._shared_thread_skill_view_update(state, None))
        if not self._isolate_skill_files:
            self._apply_network_policy_response(state, runtime)
        user_id = resolve_runtime_user_id(runtime)
        projection, shared_view, revision = self._prepare_projection_and_shared_view(thread_id, user_id=user_id)
        self._record_shared_thread_skill_view(runtime, shared_view, revision)
        shared_view_update = self._shared_thread_skill_view_update(state, shared_view, revision)
        owner_id = ensure_sandbox_lease_owner(runtime.context)

        if self._can_defer_sandbox_acquisition(state, runtime, projection):
            # Bind the execution lease only when a sandbox-backed tool actually
            # touches the persisted sandbox. Runs that only answer or return a
            # terminal Command must not leave an unused owner behind when the
            # graph bypasses after_agent.
            return self._merge_state_update(super().before_agent(state, runtime), shared_view_update)

        existing_sandbox_id = self._read_sandbox_id_from_state(state)
        if existing_sandbox_id is None or projection is not None:
            # Phase 3: enforce sandbox:execute authorization before acquiring
            # (eager path). On deny, skip the eager acquisition instead of
            # raising: an exception here is outside any tool call, so it would
            # surface as a run-level graph error rather than the RFC §9
            # friendly ToolMessage. Shared-view runs skip and defer to the lazy
            # gate inside ``ensure_sandbox_initialized``. Policy-scoped runs
            # abort here because retaining an older checkpointed sandbox would
            # bypass the new filesystem view.
            try:
                authorize_sandbox_execution(
                    context=runtime_authorization_context(runtime),
                    app_config=safe_app_config(),
                )
            except SandboxAuthorizationError:
                if projection is not None:
                    # An explicit skill policy cannot leave a checkpointed,
                    # previously shared sandbox reusable by downstream tools.
                    # Abort this run before the model can reach that state.
                    raise
                logger.info("Sandbox execution denied for this role; skipping eager sandbox acquisition (thread_id=%s)", thread_id)
                return shared_view_update
            provider = get_sandbox_provider()
            self._require_projection_support(provider, projection)
            acquired = self._acquire_sandbox(
                thread_id,
                user_id=user_id,
                owner_id=owner_id,
            )
            ref = acquired if isinstance(acquired, SandboxInstanceRef) else None
            sandbox_id = ref.sandbox_id if ref is not None else acquired
            if runtime.context is not None:
                runtime.context["sandbox_id"] = sandbox_id
            try:
                if projection is not None:
                    provider.sync_agent_skills(
                        sandbox_id,
                        thread_id=thread_id,
                        user_id=user_id,
                        projection=projection,
                    )
            except BaseException:
                if ref is not None:
                    if owner_id is None:
                        provider.release_instance(ref)
                    else:
                        get_sandbox_lease_manager(provider).release(owner_id, expected_ref=ref)
                elif owner_id is not None:
                    get_sandbox_lease_manager(provider).release(owner_id)
                else:
                    provider.release(sandbox_id)
                if runtime.context is not None:
                    runtime.context.pop("sandbox_id", None)
                raise
            logger.info(f"Assigned sandbox {sandbox_id} to thread {thread_id}")
            if existing_sandbox_id == sandbox_id:
                return self._merge_state_update(super().before_agent(state, runtime), shared_view_update)
            if existing_sandbox_id is not None:
                return self._merge_state_update({"sandbox": Overwrite({"sandbox_id": sandbox_id})}, shared_view_update)
            return self._merge_state_update({"sandbox": {"sandbox_id": sandbox_id}}, shared_view_update)
        retained_id = self._retain_existing_sandbox(
            state,
            thread_id=thread_id,
            user_id=user_id,
            owner_id=owner_id,
        )
        if retained_id is not None:
            if runtime.context is not None:
                runtime.context["sandbox_id"] = retained_id
            if retained_id != existing_sandbox_id:
                return self._merge_state_update({"sandbox": Overwrite({"sandbox_id": retained_id})}, shared_view_update)
        return self._merge_state_update(super().before_agent(state, runtime), shared_view_update)

    def _apply_network_policy_response(self, state: SandboxMiddlewareState, runtime: Runtime) -> None:
        sandbox_id = self._read_sandbox_id_from_state(state)
        if sandbox_id is None:
            return
        messages = state.get("messages", [])
        response = None
        for message in reversed(messages):
            if not isinstance(message, HumanMessage):
                continue
            candidate = read_human_input_response(message.additional_kwargs)
            # A network decision is actionable only when it is the current
            # user turn. Stop at the newest HumanMessage so an older persisted
            # card response cannot be re-applied after ordinary conversation.
            if candidate is None or candidate["source"] != NETWORK_POLICY_HUMAN_INPUT_SOURCE:
                return
            response = candidate
            break
        if response is None or response["response_kind"] != "option":
            return
        decision = response["option_id"]
        if decision not in _NETWORK_POLICY_DECISIONS:
            raise SandboxRuntimeError("Invalid sandbox network approval response")
        context = runtime.context or {}
        applied = context.setdefault("sandbox_network_decisions_applied", set())
        marker = (sandbox_id, response["request_id"], decision)
        if marker in applied:
            return
        provider = get_sandbox_provider()
        if provider.sandbox_network_mode() != "allowlist":
            return
        if not provider.decide_network_policy_request(sandbox_id, response["request_id"], decision):
            raise SandboxRuntimeError("The sandbox network decision could not be confirmed: it may be stale, may already have taken effect, or the sandbox control plane may be unavailable")
        applied.add(marker)

    @override
    async def abefore_agent(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        thread_id = self._bind_skill_scope(runtime)
        if thread_id is None:
            return self._merge_state_update(await super().abefore_agent(state, runtime), self._shared_thread_skill_view_update(state, None))
        if isinstance(thread_id, SkillSandboxScope) and self._lazy_init:
            return self._merge_state_update(self._defer_isolated_view(state, runtime, thread_id), self._shared_thread_skill_view_update(state, None))
        if not self._isolate_skill_files:
            await run_sync_lifecycle_operation(self._apply_network_policy_response, state, runtime)
        user_id = resolve_runtime_user_id(runtime)
        projection, shared_view, revision = await run_sync_lifecycle_operation(self._prepare_projection_and_shared_view, thread_id, user_id=user_id)
        self._record_shared_thread_skill_view(runtime, shared_view, revision)
        shared_view_update = self._shared_thread_skill_view_update(state, shared_view, revision)
        owner_id = ensure_sandbox_lease_owner(runtime.context)

        if self._can_defer_sandbox_acquisition(state, runtime, projection):
            return self._merge_state_update(await super().abefore_agent(state, runtime), shared_view_update)

        existing_sandbox_id = self._read_sandbox_id_from_state(state)
        if existing_sandbox_id is None or projection is not None:
            # Phase 3: enforce sandbox:execute authorization before acquiring
            # (eager path, async counterpart of the gate in before_agent). On
            # deny, shared-view runs skip and defer to the lazy tool gate;
            # policy-scoped runs abort before an older sandbox can be reused.
            try:
                await authorize_sandbox_execution_async(
                    context=runtime_authorization_context(runtime),
                    app_config=await safe_app_config_async(),
                )
            except SandboxAuthorizationError:
                if projection is not None:
                    raise
                logger.info("Sandbox execution denied for this role; skipping eager sandbox acquisition (thread_id=%s)", thread_id)
                return shared_view_update
            provider = get_sandbox_provider()
            self._require_projection_support(provider, projection)
            acquired = await self._acquire_sandbox_async(
                thread_id,
                user_id=user_id,
                owner_id=owner_id,
            )
            ref = acquired if isinstance(acquired, SandboxInstanceRef) else None
            sandbox_id = ref.sandbox_id if ref is not None else acquired
            if runtime.context is not None:
                runtime.context["sandbox_id"] = sandbox_id
            try:
                if projection is not None:
                    await provider.sync_agent_skills_async(
                        sandbox_id,
                        thread_id=thread_id,
                        user_id=user_id,
                        projection=projection,
                    )
            except BaseException:
                if ref is not None and owner_id is None:
                    await run_sync_lifecycle_operation(provider.release_instance, ref)
                elif ref is not None:
                    await get_sandbox_lease_manager(provider).release_async(owner_id, expected_ref=ref)
                else:
                    await self._release_sandbox_async(sandbox_id, owner_id=owner_id)
                if runtime.context is not None:
                    runtime.context.pop("sandbox_id", None)
                raise
            logger.info(f"Assigned sandbox {sandbox_id} to thread {thread_id}")
            if existing_sandbox_id == sandbox_id:
                return self._merge_state_update(await super().abefore_agent(state, runtime), shared_view_update)
            if existing_sandbox_id is not None:
                return self._merge_state_update({"sandbox": Overwrite({"sandbox_id": sandbox_id})}, shared_view_update)
            return self._merge_state_update({"sandbox": {"sandbox_id": sandbox_id}}, shared_view_update)
        retained_id = await self._retain_existing_sandbox_async(
            state,
            thread_id=thread_id,
            user_id=user_id,
            owner_id=owner_id,
        )
        if retained_id is not None:
            if runtime.context is not None:
                runtime.context["sandbox_id"] = retained_id
            if retained_id != existing_sandbox_id:
                return self._merge_state_update({"sandbox": Overwrite({"sandbox_id": retained_id})}, shared_view_update)
        return self._merge_state_update(await super().abefore_agent(state, runtime), shared_view_update)

    @override
    def before_model(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        # LangChain registers both halves of this hook as one graph node. An
        # async-only override would make compiled invoke()/stream() fail even
        # with prewarm disabled. Sync runs retain ordinary lazy acquisition.
        return super().before_model(state, runtime)

    @override
    async def abefore_model(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        # This deliberately starts but does not await acquisition. The model's
        # first response then overlaps Docker startup; the first sandbox tool
        # claims the same task through ensure_sandbox_initialized_async().
        if self._lazy_init and not self._isolate_skill_files and state.get("sandbox") is None:
            start_sandbox_prewarm(state, runtime)
        return await super().abefore_model(state, runtime)

    @override
    def after_agent(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        sandbox, fork_restored = unwrap_sandbox(state.get("sandbox"))
        if sandbox is not None:
            sandbox_id = sandbox["sandbox_id"]
            owner_id = sandbox_lease_owner(runtime.context)
            if fork_restored:
                # The wrapped value replays the parent thread's sandbox state;
                # an unowned run must not park the parent's warm sandbox, while
                # a leased execution still releases its own holder (cleaning its
                # command scope or releasing an owned replacement without
                # parking a borrowed parent).
                if owner_id is not None:
                    provider = get_initialized_sandbox_provider()
                    if provider is not None:
                        get_sandbox_lease_manager(provider).release(owner_id)
                else:
                    logger.info(f"Not releasing fork-restored sandbox {sandbox_id}")
                return None
            logger.info(f"Releasing sandbox {sandbox_id}")
            provider = get_sandbox_provider()
            if owner_id is not None:
                get_sandbox_lease_manager(provider).release(owner_id)
            elif not supports_instance_recovery(provider):
                provider.release(sandbox_id)
            return None

        if (runtime.context or {}).get("sandbox_id") is not None:
            sandbox_id = runtime.context.get("sandbox_id")
            logger.info(f"Releasing sandbox {sandbox_id} from context")
            provider = get_sandbox_provider()
            owner_id = sandbox_lease_owner(runtime.context)
            if owner_id is not None:
                get_sandbox_lease_manager(provider).release(owner_id)
            elif not supports_instance_recovery(provider):
                provider.release(sandbox_id)
            return None

        # No sandbox to release
        return super().after_agent(state, runtime)

    @override
    async def aafter_agent(self, state: SandboxMiddlewareState, runtime: Runtime) -> dict | None:
        await close_sandbox_prewarm(runtime)
        if sandbox_prewarm_cleanup_registered(runtime.context):
            # The existing outer execution fence retains this holder through
            # cancellation and finalization, then performs the ordinary release.
            return await super().aafter_agent(state, runtime)
        sandbox, fork_restored = unwrap_sandbox(state.get("sandbox"))
        if sandbox is not None:
            sandbox_id = sandbox["sandbox_id"]
            owner_id = sandbox_lease_owner(runtime.context)
            if fork_restored:
                if owner_id is not None:
                    provider = get_initialized_sandbox_provider()
                    if provider is not None:
                        await get_sandbox_lease_manager(provider).release_async(owner_id)
                else:
                    logger.info(f"Not releasing fork-restored sandbox {sandbox_id}")
                return None
            logger.info(f"Releasing sandbox {sandbox_id}")
            await self._release_sandbox_async(
                sandbox_id,
                owner_id=owner_id,
            )
            return None

        if (runtime.context or {}).get("sandbox_id") is not None:
            sandbox_id = runtime.context.get("sandbox_id")
            logger.info(f"Releasing sandbox {sandbox_id} from context")
            await self._release_sandbox_async(
                sandbox_id,
                owner_id=sandbox_lease_owner(runtime.context),
            )
            return None

        # No sandbox to release
        return await super().aafter_agent(state, runtime)

    # ------------------------------------------------------------------
    # Tool-call wrappers: persist lazily-acquired sandbox state into the
    # graph state via Command(update=...).
    #
    # Background:
    #   ``ensure_sandbox_initialized*`` in ``deerflow.sandbox.tools`` mutates
    #   ``runtime.state["sandbox"]`` directly. That mutation is local to the
    #   current tool invocation and is NOT picked up by LangGraph's channel
    #   reducer, so subsequent graph steps (and downstream consumers such as
    #   ``ToolOutputBudgetMiddleware`` and the sub-agent ``task_tool``)
    #   cannot observe the sandbox id. Wrapping the tool call lets us detect
    #   a fresh lazy init by diffing the state snapshot before/after the
    #   handler and emit a proper state update via ``Command``.
    # ------------------------------------------------------------------

    @staticmethod
    def _read_sandbox_id_from_state(state: object) -> str | None:
        if not isinstance(state, dict):
            return None
        sandbox_state, _ = unwrap_sandbox(state.get("sandbox"))
        if not isinstance(sandbox_state, dict):
            return None
        sandbox_id = sandbox_state.get("sandbox_id")
        return sandbox_id if isinstance(sandbox_id, str) else None

    @staticmethod
    def _attach_sandbox_update(
        result: ToolMessage | Command,
        sandbox_id: str,
        *,
        replaces_sandbox_id: str | None = None,
        replace: bool = False,
    ) -> ToolMessage | Command:
        """Wrap or merge ``result`` so that ``sandbox.sandbox_id`` is persisted.

        - ``ToolMessage`` -> ``Command(update={"sandbox": ..., "messages": [msg]})``
        - ``Command`` with dict update -> merge ``sandbox`` key, preserve all
          existing fields (``messages``, ``goto``, ``graph``, ``resume``, ...).
        - ``Command`` with non-dict / None update -> leave it untouched to
          avoid silent data loss on unknown update shapes.
        """
        sandbox_value: object = (
            sandbox_replacement_update(
                sandbox_id,
                replaces_sandbox_id=replaces_sandbox_id,
            )
            if replace
            else {"sandbox_id": sandbox_id}
        )
        sandbox_update = {"sandbox": sandbox_value}

        if isinstance(result, ToolMessage):
            return Command(update={**sandbox_update, "messages": [result]})

        existing_update = result.update
        if isinstance(existing_update, dict):
            merged_update = {**existing_update, **sandbox_update}
            return dc_replace(result, update=merged_update)
        return result

    @staticmethod
    def _read_sandbox_id_from_request(request: ToolCallRequest) -> str | None:
        """Read sandbox_id from runtime.state (where ensure_sandbox_initialized writes)."""
        runtime = request.runtime
        if runtime is None or runtime.state is None:
            return None
        return SandboxMiddleware._read_sandbox_id_from_state(runtime.state)

    @staticmethod
    def _read_sandbox_state_from_request(request: ToolCallRequest) -> tuple[str | None, bool]:
        """Read ``(sandbox_id, fork_restored)`` from ``runtime.state``."""
        runtime = request.runtime
        if runtime is None or not isinstance(runtime.state, dict):
            return None, False
        sandbox_state, fork_restored = unwrap_sandbox(runtime.state.get("sandbox"))
        if not isinstance(sandbox_state, dict):
            return None, fork_restored
        sandbox_id = sandbox_state.get("sandbox_id")
        return (sandbox_id if isinstance(sandbox_id, str) else None), fork_restored

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        with sandbox_tool_lease_scope(request.runtime):
            prev_sandbox_id, prev_fork_restored = self._read_sandbox_state_from_request(request)
            result = handler(request)
            curr_sandbox_id, curr_fork_restored = self._read_sandbox_state_from_request(request)
            if curr_sandbox_id is not None and (curr_sandbox_id != prev_sandbox_id or (prev_fork_restored and not curr_fork_restored)):
                result = self._attach_sandbox_update(
                    result,
                    curr_sandbox_id,
                    replaces_sandbox_id=prev_sandbox_id,
                    replace=prev_sandbox_id is not None or prev_fork_restored,
                )
            return self._maybe_request_network_approval(request, result, curr_sandbox_id or prev_sandbox_id)

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        async with sandbox_tool_lease_scope_async(request.runtime) as lease:
            prev_sandbox_id, prev_fork_restored = self._read_sandbox_state_from_request(request)
            operation = handler(request)
            if lease is not None:
                result = await lease.run_tool(operation)
            else:
                result = await operation
            curr_sandbox_id, curr_fork_restored = self._read_sandbox_state_from_request(request)
            if curr_sandbox_id is not None and (curr_sandbox_id != prev_sandbox_id or (prev_fork_restored and not curr_fork_restored)):
                result = self._attach_sandbox_update(
                    result,
                    curr_sandbox_id,
                    replaces_sandbox_id=prev_sandbox_id,
                    replace=prev_sandbox_id is not None or prev_fork_restored,
                )
            sandbox_id = curr_sandbox_id or prev_sandbox_id
            if sandbox_id is None:
                return result
            context = getattr(request.runtime, "context", None) or {}
            provider = get_initialized_sandbox_provider()
            if provider is None:
                return result
            if provider.sandbox_network_mode() != "allowlist":
                return result
            if _network_approval_is_non_interactive(context) or context.get("is_subagent"):
                if not await provider.deny_pending_network_policy_events_async(sandbox_id):
                    logger.warning("Failed to drain sandbox network policy events for non-interactive sandbox %s", sandbox_id)
                return result
            if _result_asks_for_human_input(result):
                # Keep the queued denial pending so a later poll can surface it
                # without overwriting this clarification's card.
                return result
            events = await provider.consume_network_policy_events_async(sandbox_id)
            return self._network_approval_result(request, result, sandbox_id, events)

    def _maybe_request_network_approval(
        self,
        request: ToolCallRequest,
        result: ToolMessage | Command,
        sandbox_id: str | None,
    ) -> ToolMessage | Command:
        if sandbox_id is None:
            return result
        context = getattr(request.runtime, "context", None) or {}
        provider = get_initialized_sandbox_provider()
        if provider is None:
            return result
        if provider.sandbox_network_mode() != "allowlist":
            return result
        if _network_approval_is_non_interactive(context) or context.get("is_subagent"):
            if not provider.deny_pending_network_policy_events(sandbox_id):
                logger.warning("Failed to drain sandbox network policy events for non-interactive sandbox %s", sandbox_id)
            return result
        if _result_asks_for_human_input(result):
            # Keep the queued denial pending so a later poll can surface it
            # without overwriting this clarification's card.
            return result
        events = provider.consume_network_policy_events(sandbox_id)
        return self._network_approval_result(request, result, sandbox_id, events)

    def _merge_network_approval_result(
        self,
        result: ToolMessage | Command,
        sandbox_id: str,
        *,
        request_id: str,
        host: str,
        port: int,
        tool_call_id: str,
        ttl_label: str,
    ) -> Command | None:
        """Keep the tool result and attach the approval card to the same message.

        A second ``ToolMessage`` for one tool call would duplicate the
        ``tool_call_id`` that model providers require to be unique, so the card
        rides on the tool's own message. That message keeps its id, name, status
        and artifact; only its content gains a note and its artifact gains the
        ``human_input`` request.
        """
        target = _single_tool_message(result)
        if target is None:
            return None
        note = (
            f"A separate sandbox network request to {host}:{port} was blocked and is waiting for the user to decide whether this destination should be available; "
            "it may have come from this command or an earlier one. If the tool result above succeeded, do not repeat it. "
            "Retry the blocked command after the decision if appropriate."
        )
        if isinstance(target.artifact, Mapping):
            artifact = dict(target.artifact)
        elif target.artifact is not None:
            artifact = {"tool_result_artifact": target.artifact}
        else:
            artifact = {}
        artifact["human_input"] = _network_approval_payload(
            request_id,
            host,
            port,
            str(target.tool_call_id or tool_call_id),
            ttl_label,
        )
        merged = target.model_copy(update={"content": _append_network_note(target.content, note), "artifact": artifact})
        update: dict = {"messages": [merged], "sandbox": {"sandbox_id": sandbox_id}}
        if isinstance(result, Command) and isinstance(result.update, dict):
            update = {**result.update, "messages": [merged]}
            update.setdefault("sandbox", {"sandbox_id": sandbox_id})
        return Command(update=update, goto=END)

    def _network_approval_result(
        self,
        request: ToolCallRequest,
        result: ToolMessage | Command,
        sandbox_id: str,
        events: list[dict[str, object]],
    ) -> ToolMessage | Command:
        if not events:
            return result
        event = events[0]
        request_id = event.get("request_id")
        host = event.get("host")
        port = event.get("port")
        if not isinstance(request_id, str) or not isinstance(host, str) or not isinstance(port, int):
            logger.warning("Ignoring malformed trusted sandbox network event: %r", event)
            return result
        tool_call_id = str(request.tool_call.get("id") or "")
        tool_name = str(request.tool_call.get("name") or "sandbox")
        ttl_seconds = get_sandbox_provider().sandbox_network_temporary_grant_ttl()
        ttl_label = f"{ttl_seconds // 60} minutes" if ttl_seconds % 60 == 0 else f"{ttl_seconds} seconds"
        merged = self._merge_network_approval_result(
            result,
            sandbox_id,
            request_id=request_id,
            host=host,
            port=port,
            tool_call_id=tool_call_id,
            ttl_label=ttl_label,
        )
        if merged is not None:
            return merged
        # A result that carries several messages cannot host the card without
        # duplicating a tool_call_id, so fall back to the card-only shape.
        message = ToolMessage(
            id=f"sandbox-network:{request_id}",
            content=(f"Sandbox network policy blocked {host}:{port}, so the command was not retried. Decide whether this destination should be available, then ask the agent to retry if appropriate."),
            tool_call_id=tool_call_id,
            name=tool_name,
            artifact={"human_input": _network_approval_payload(request_id, host, port, tool_call_id, ttl_label)},
        )
        update: dict = {"messages": [message], "sandbox": {"sandbox_id": sandbox_id}}
        if isinstance(result, Command) and isinstance(result.update, dict):
            update = {**result.update, "messages": [message]}
            update.setdefault("sandbox", {"sandbox_id": sandbox_id})
        return Command(update=update, goto=END)
