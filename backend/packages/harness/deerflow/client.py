"""DeerFlowClient — Embedded Python client for DeerFlow agent system.

Provides direct programmatic access to DeerFlow's agent capabilities
without requiring LangGraph Server or Gateway API processes.

Usage:
    from deerflow.client import DeerFlowClient

    client = DeerFlowClient()
    response = client.chat("Analyze this paper for me", thread_id="my-thread")
    print(response)

    # Streaming
    for event in client.stream("hello"):
        print(event)
"""

import asyncio
import concurrent.futures
import copy
import logging
import mimetypes
import os
import tempfile
import uuid
from collections.abc import Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MethodType
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from deerflow.agents.interaction_policy import RunInteractionMode, resolve_run_interaction_policy
from deerflow.agents.lead_agent.agent import _authorize_model_name, _resolve_model_name, build_middlewares
from deerflow.agents.lead_agent.prompt import apply_prompt_template, get_enabled_skills_for_config, has_bash_tool
from deerflow.agents.middlewares.tool_declarations import layer_one_outcome, narrow_declared_tools, verify_declared_tool_view
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.thread_state import get_thread_state_schema, normalize_middleware_state_schemas
from deerflow.authz.principal import build_principal_from_context
from deerflow.config.agents_config import AGENT_NAME_PATTERN, AgentDefinition, load_agent_definition
from deerflow.config.app_config import get_app_config, reload_app_config, validate_app_config_before_commit
from deerflow.config.extensions_config import (
    ExtensionsConfig,
    atomic_write_extensions_config,
    extensions_config_file_lock,
    extensions_config_write_lock,
    get_extensions_config,
    read_raw_extensions_config,
    reload_extensions_config,
    set_raw_skill_enabled,
    validate_raw_extensions_config,
)
from deerflow.config.paths import get_paths
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.mcp.lifecycle import LIFECYCLE_KEY, plan_mcp_lifecycle
from deerflow.mcp.user_config import McpDiscoveryStatus
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.models import create_chat_model
from deerflow.models.factory import configured_output_cap
from deerflow.models.reasoning import reasoning_capabilities_payload, resolve_reasoning_contract
from deerflow.runtime import CheckpointStateAccessor
from deerflow.runtime.checkpoint_mode import (
    check_checkpoint_config_compatible,
    ensure_checkpoint_mode_compatible,
    freeze_checkpoint_channel_mode,
    freeze_checkpoint_snapshot_frequency,
    inject_checkpoint_mode,
)
from deerflow.runtime.goal import DEFAULT_MAX_GOAL_CONTINUATIONS, build_goal_state, goal_thread_lock, read_thread_goal, write_thread_goal
from deerflow.runtime.user_context import DEFAULT_USER_ID, bind_embedded_user, get_authenticated_user_id, get_current_user, get_effective_user_id, resolve_context_owner
from deerflow.sandbox.config_validation import EffectiveSandboxBindingSpec
from deerflow.sandbox.sandbox_provider import (
    _bind_sandbox_config_with_ownership,
    _confirm_sandbox_binding_adoption,
    _release_sandbox_binding_adoption,
    _rollback_sandbox_binding,
    extract_bindable_sandbox_config,
)
from deerflow.sandbox.security import is_host_bash_allowed
from deerflow.skills.describe import build_skill_search_setup
from deerflow.skills.storage import get_or_new_user_skill_storage
from deerflow.subagents.capacity import configure_subagent_execution_capacity
from deerflow.tools.builtins.tool_search import assemble_deferred_tools, build_mcp_routing_middleware, get_mcp_routing_hints_prompt_section
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, bind_trace_id, ensure_trace_id, generate_trace_id, get_current_trace_id, reset_trace_id
from deerflow.tracing import build_tracing_callbacks, inject_langfuse_metadata
from deerflow.uploads.manager import (
    UnsafeUploadPathError,
    claim_unique_filename,
    copy_upload_file_no_symlink,
    delete_file_safe,
    enrich_file_listing,
    ensure_uploads_dir,
    get_uploads_dir,
    list_files_in_dir,
    normalize_filename,
    publish_upload_copy,
    upload_artifact_url,
    upload_virtual_path,
)
from deerflow.utils.thread_id import resolve_thread_id, validate_thread_id

logger = logging.getLogger(__name__)

_DEFAULT_RECURSION_LIMIT = 100


def _normalize_interaction_mode(mode: RunInteractionMode | str) -> RunInteractionMode:
    """Validate and coerce an explicit run interaction mode."""
    try:
        return RunInteractionMode(str(mode))
    except ValueError as exc:
        valid_modes = ", ".join(item.value for item in RunInteractionMode)
        raise ValueError(f"Invalid interaction_mode {mode!r}; expected one of: {valid_modes}") from exc


def _valid_exit_code(value: Any) -> int | None:
    """Return ``value`` as an int exit code, rejecting booleans and non-ints."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


_EMBEDDED_AUTHORIZATION_CONTEXT_KEYS = frozenset(
    {
        "user_id",
        "user_role",
        "oauth_provider",
        "oauth_id",
        "channel_user_id",
        "is_internal",
        "authz_attributes",
    }
)


def _stream_with_sandbox_lease_cleanup(items: Iterator[Any], context: dict[str, Any]) -> Iterator[Any]:
    """Fence an embedded graph iterator with execution-lease cleanup."""
    try:
        yield from items
    finally:
        try:
            from deerflow.sandbox.lease import release_sandbox_execution_lease

            release_sandbox_execution_lease(context)
        except Exception:
            logger.warning("Failed to release embedded sandbox execution lease", exc_info=True)


def _run_async_from_sync(coro):
    """Run an async helper from this synchronous client API."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


StreamEventType = Literal["values", "messages-tuple", "custom", "end"]


@dataclass
class StreamEvent:
    """A single event from the streaming agent response.

    Event types align with the LangGraph SSE protocol:
        - ``"values"``: State snapshot (title, messages, artifacts, summary_text).
        - ``"messages-tuple"``: Per-message update (AI text, tool calls, tool results).
        - ``"end"``: Stream finished.

    Attributes:
        type: Event type.
        data: Event payload. Contents vary by type.
    """

    type: StreamEventType
    data: dict[str, Any] = field(default_factory=dict)


class _AIMessageAccumulator:
    """Accumulate text for the last content-bearing AI message id.

    Metadata-only updates do not select a new id. Both ``chat()`` and the
    headless CLI use this rule to choose the final answer.
    """

    def __init__(self) -> None:
        # Join once at the end to avoid quadratic copying of long responses.
        self._chunks: dict[str, list[str]] = {}
        self.last_id = ""

    def observe(self, event: StreamEvent) -> None:
        if event.type != "messages-tuple" or event.data.get("type") != "ai":
            return
        if delta := event.data.get("content", ""):
            msg_id = event.data.get("id") or ""
            self._chunks.setdefault(msg_id, []).append(delta)
            self.last_id = msg_id

    def answer(self) -> str:
        return "".join(self._chunks.get(self.last_id, ()))


@dataclass(frozen=True)
class _CachedAgent:
    key: tuple
    graph: CompiledStateGraph
    model_name: str | None
    # A host can supply tools without reading the personal catalog. An empty
    # tuple means discovery ran and must still detect the first addition.
    personal_servers: tuple[str, ...] | None = None
    deployment_revision: str | None = None

    def matches_mcp_catalog(self, owner: str | None, plugins: list[str] | None) -> bool:
        if self.personal_servers is None:
            return True
        if plugins == []:
            return not self.personal_servers
        try:
            # Runtime names include the owner and a digest of the literal
            # connection definition, even across equal-size, same-mtime edits.
            from deerflow.mcp.personal_access import authorized_personal_config, requires_admin
            from deerflow.mcp.user_scoped_auth import deployment_catalog_revision
            from deerflow.mcp.user_tools import resolve_mcp_selection
            from deerflow.tools.sync import make_sync_tool_wrapper

            selection = resolve_mcp_selection(owner, ExtensionsConfig.from_file(), plugins)
            if deployment_catalog_revision(selection.deployment, owner, selection.deployment_names) != self.deployment_revision:
                return False
            config = selection.selected_personal
            if any(requires_admin(server) for server in config.get_enabled_mcp_servers().values()):
                config = make_sync_tool_wrapper(authorized_personal_config, "personal MCP access")(owner, config)
            return self.personal_servers == tuple(config.get_enabled_mcp_servers())
        except Exception:
            # Let normal discovery handle an unreadable or invalid file.
            return False


class DeerFlowClient:
    """Embedded Python client for DeerFlow agent system.

    Provides direct programmatic access to DeerFlow's agent capabilities
    without requiring LangGraph Server or Gateway API processes.

    Note:
        Multi-turn conversations require a ``checkpointer``. Without one,
        each ``stream()`` / ``chat()`` call is stateless — ``thread_id``
        is only used for file isolation (uploads / artifacts).

        The system prompt (including date, memory, and skills context) is
        generated when the internal agent is first created and cached until
        the configuration key changes. Call :meth:`reset_agent` to force
        a refresh in long-running processes.

    Example::

        from deerflow.client import DeerFlowClient

        client = DeerFlowClient()

        # Simple one-shot
        print(client.chat("hello"))

        # Streaming
        for event in client.stream("hello"):
            print(event.type, event.data)

        # Configuration queries
        print(client.list_models())
        print(client.list_skills())
    """

    def __init__(
        self,
        config_path: str | None = None,
        checkpointer=None,
        *,
        model_name: str | None = None,
        thinking_enabled: bool = True,
        subagent_enabled: bool = False,
        plan_mode: bool = False,
        agent_name: str | None = None,
        available_skills: set[str] | None = None,
        middlewares: Sequence[AgentMiddleware] | None = None,
        environment: str | None = None,
        system_prompt: str | None = None,
        interaction_mode: RunInteractionMode | str | None = None,
        raise_on_llm_error: bool = False,
    ):
        """Initialize the client.

        Loads configuration but defers agent creation to first use.

        Args:
            config_path: Path to config.yaml. Uses default resolution if None.
            checkpointer: LangGraph checkpointer instance for state persistence.
                Required for multi-turn conversations on the same thread_id.
                Without a checkpointer, each call is stateless.
            model_name: Override the default model name from config.
            thinking_enabled: Enable model's extended thinking.
            subagent_enabled: Enable subagent delegation.
            plan_mode: Enable TodoList middleware for plan mode.
            agent_name: Name of the agent to use.
            available_skills: Optional set of skill names to make available. If None (default), all scanned skills are available.
            middlewares: Optional list of custom middlewares to inject into the agent.
            environment: Deployment environment label that ends up in
                ``langfuse_tags`` (e.g. ``"production"`` / ``"staging"``).
                When ``None`` the worker/client falls back to the
                ``DEER_FLOW_ENV`` or ``ENVIRONMENT`` env vars. Pass an
                explicit value for programmatic callers that do not want
                env-var coupling.
            system_prompt: Optional literal system prompt that bypasses
                ``apply_prompt_template()`` when provided.
            interaction_mode: Optional run interaction mode (e.g.
                ``"autonomous"``, ``"scheduled"``, ``"webhook"``, or
                ``"interactive"``). Non-interactive modes suppress
                ``ask_clarification`` and clarification interrupts, matching
                ``make_lead_agent``.
            raise_on_llm_error: When ``True``, re-raise provider errors after
                retries/recovery are exhausted (and raise
                ``LLMCircuitBreakerOpenError`` when the circuit breaker is
                open) instead of returning a synthetic fallback ``AIMessage``.
                Applies to the lead agent's middleware chain only
                (``build_middlewares`` -> ``build_lead_runtime_middlewares``);
                delegated subagents (``build_subagent_runtime_middlewares``)
                keep the default fallback behavior.
        """
        if agent_name is not None and not AGENT_NAME_PATTERN.fullmatch(agent_name):
            raise ValueError(f"Invalid agent name '{agent_name}'. Must match pattern: {AGENT_NAME_PATTERN.pattern}")
        normalized_available_skills = set(available_skills) if available_skills is not None else None
        normalized_middlewares = list(middlewares) if middlewares else []
        normalized_interaction_mode: RunInteractionMode | None = _normalize_interaction_mode(interaction_mode) if interaction_mode is not None else None

        bound_in_commit = False
        owned_binding: EffectiveSandboxBindingSpec | None = None
        pending_adoption: EffectiveSandboxBindingSpec | None = None

        def _bind_if_present(cfg: Any) -> None:
            nonlocal bound_in_commit, owned_binding, pending_adoption
            # Fail fast on restart-required checkpoint mode mismatches before installing
            # a process-wide sandbox binding or committing AppConfig singletons.
            check_checkpoint_config_compatible(cfg)
            bindable = extract_bindable_sandbox_config(cfg)
            if bindable is not None:
                binding, installed_here = _bind_sandbox_config_with_ownership(
                    bindable,
                    app_config=cfg,
                    provisional_reuse=True,
                )
                if installed_here:
                    if owned_binding is None:
                        owned_binding = binding
                else:
                    if pending_adoption is not None:
                        _release_sandbox_binding_adoption(pending_adoption)
                    pending_adoption = binding
            bound_in_commit = True

        def _rollback_uncommitted(_cfg: Any) -> None:
            # Pure in-memory rollback invoked only if ``_apply_singleton_configs``
            # fails before ``_app_config`` is published.
            nonlocal owned_binding, pending_adoption
            if owned_binding is not None:
                _rollback_sandbox_binding(owned_binding)
                owned_binding = None
            if pending_adoption is not None:
                _release_sandbox_binding_adoption(pending_adoption)
                pending_adoption = None

        fallback_binding: EffectiveSandboxBindingSpec | None = None
        try:
            with validate_app_config_before_commit(_bind_if_present, on_commit_error=_rollback_uncommitted):
                if config_path is not None:
                    self._app_config = reload_app_config(config_path)
                else:
                    self._app_config = get_app_config()

            if not bound_in_commit:
                _bind_if_present(self._app_config)
                fallback_binding = owned_binding

            runtime_config = getattr(self._app_config, "subagent_runtime", None)
            if not isinstance(runtime_config, SubagentRuntimeConfig):
                # Preserve compatibility with lightweight embedded/test configs
                # created before the startup-only section existed.
                runtime_config = SubagentRuntimeConfig()
            configure_subagent_execution_capacity(runtime_config)
            self._subagent_execution_capacity = runtime_config.max_running
            self._checkpoint_channel_mode = freeze_checkpoint_channel_mode(self._app_config.database.checkpoint_channel_mode)
            self._checkpoint_snapshot_frequency = freeze_checkpoint_snapshot_frequency(self._app_config.database.checkpoint_delta.snapshot_frequency)

            self._checkpointer = checkpointer
            self._model_name = model_name
            self._thinking_enabled = thinking_enabled
            self._subagent_enabled = subagent_enabled
            self._plan_mode = plan_mode
            self._agent_name = agent_name
            self._available_skills = normalized_available_skills
            self._middlewares = normalized_middlewares
            self._environment = environment
            self._system_prompt = system_prompt
            self._interaction_mode: RunInteractionMode | None = normalized_interaction_mode
            self._raise_on_llm_error = bool(raise_on_llm_error)
            self._thread_incarnations: dict[str, str] = {}

            # Lazy agent — created on first call, recreated when config changes.
            self._agent_cache: _CachedAgent | None = None
            self._loaded_agent: tuple[tuple[str, str], AgentDefinition | None] | None = None
            if pending_adoption is not None:
                _confirm_sandbox_binding_adoption(pending_adoption)
                pending_adoption = None
        except BaseException:
            # Only roll back a cache-hit fallback binding; a binding installed during
            # a committed ``_load_and_cache_app_config`` stays paired with the
            # published ``_app_config`` (and any uncommitted failure was already
            # rolled back by ``on_commit_error``). Always release any provisional
            # reuse so failed adopters never pin an abandoned binding.
            if fallback_binding is not None:
                _rollback_sandbox_binding(fallback_binding)
                fallback_binding = None
            if pending_adoption is not None:
                _release_sandbox_binding_adoption(pending_adoption)
                pending_adoption = None
            raise

    @property
    def _agent(self) -> CompiledStateGraph | None:
        """Expose the last cached graph for existing diagnostics."""
        cached = self._agent_cache
        return cached.graph if cached is not None else None

    def reset_agent(self) -> None:
        """Force the internal agent to be recreated on the next call.

        Use this after external changes (e.g. memory updates, skill
        installations) that should be reflected in the system prompt
        or tool set.
        """
        self._agent_cache = None
        self._loaded_agent = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _atomic_write_json(path: Path, data: dict) -> None:
        """Write JSON to *path* atomically (temp file + replace)."""
        atomic_write_extensions_config(path, data)

    @classmethod
    def _write_skill_enabled_state(cls, config_path: Path, name: str, enabled: bool) -> None:
        """Persist one skill state and reload; callers hold the extensions config locks.

        Works on the raw file so ``$VAR`` placeholders are never written back as
        resolved secrets.
        """
        config_data = read_raw_extensions_config(config_path)
        set_raw_skill_enabled(config_data, name, enabled)
        validate_raw_extensions_config(config_data)
        cls._atomic_write_json(config_path, config_data)
        reload_extensions_config()

    def _resolve_recursion_limit(self, override: Any = None) -> int:
        """Resolve effective ``recursion_limit`` from overrides and ``AppConfig``.

        Explicit positive integer overrides from trusted in-process CLI and
        embedded callers are passed through unclamped; ``max_recursion_limit``
        caps the configured ``AppConfig.recursion_limit`` default when no
        explicit budget is supplied.
        """
        if isinstance(override, int) and not isinstance(override, bool) and override > 0:
            return override

        raw_default = getattr(self._app_config, "recursion_limit", None)
        default_limit = raw_default if isinstance(raw_default, int) and not isinstance(raw_default, bool) and raw_default > 0 else _DEFAULT_RECURSION_LIMIT
        raw_max = getattr(self._app_config, "max_recursion_limit", None)
        max_limit = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0 else None
        if max_limit is not None and default_limit > max_limit:
            logger.warning(
                "recursion_limit %d exceeds max_recursion_limit %d; clamped to %d",
                default_limit,
                max_limit,
                max_limit,
            )
            default_limit = max_limit
        return default_limit

    def _get_runnable_config(self, thread_id: str, **overrides) -> RunnableConfig:
        """Build a RunnableConfig for agent invocation."""
        configurable = {
            "thread_id": thread_id,
            "model_name": overrides.get("model_name", self._model_name),
            "thinking_enabled": overrides.get("thinking_enabled", self._thinking_enabled),
            "is_plan_mode": overrides.get("plan_mode", self._plan_mode),
            "subagent_enabled": overrides.get("subagent_enabled", self._subagent_enabled),
        }
        if "reasoning_effort" in overrides:
            configurable["reasoning_effort"] = overrides["reasoning_effort"]
        interaction_mode = overrides.get("interaction_mode", getattr(self, "_interaction_mode", None))
        if interaction_mode is not None:
            configurable["interaction_mode"] = _normalize_interaction_mode(interaction_mode).value
        return RunnableConfig(
            configurable=configurable,
            recursion_limit=self._resolve_recursion_limit(overrides.get("recursion_limit")),
        )

    def _ensure_agent(self, config: RunnableConfig, *, context: Mapping[str, Any] | None = None) -> tuple[CompiledStateGraph, str | None]:
        """Return the graph and effective model for this call's configuration."""
        cfg = dict(config.get("configurable", {}) or {})
        if context is not None:
            cfg.update(context)

        # Anonymous and named "default" share storage, but must never share a tool catalog.
        owner = resolve_context_owner(context)
        effective_user_id = owner or DEFAULT_USER_ID
        agent_definition = None
        if self._agent_name is not None:
            loaded_key = (self._agent_name, effective_user_id)
            loaded = getattr(self, "_loaded_agent", None)
            if loaded is not None and loaded[0] == loaded_key:
                agent_definition = loaded[1]
            else:
                try:
                    agent_definition = load_agent_definition(self._agent_name, user_id=effective_user_id)
                except (FileNotFoundError, ValueError):
                    logger.warning(
                        "Unable to load config for named agent %s; using the memory-enabled compatibility default",
                        self._agent_name,
                        exc_info=True,
                    )
                self._loaded_agent = (loaded_key, agent_definition)
        agent_config = agent_definition.config if agent_definition is not None else None
        memory_enabled = getattr(agent_config, "memory_enabled", True) is not False
        mcp_plugins = getattr(agent_config, "mcp_plugins", None)
        tool_groups = getattr(agent_config, "tool_groups", None)
        reasoning_effort = cfg.get("reasoning_effort", getattr(agent_config, "reasoning_effort", None))
        from deerflow.mcp.user_scoped_auth import user_scoped_stdio_catalog_revision

        mcp_catalog_revision = user_scoped_stdio_catalog_revision(owner, mcp_plugins)
        # Delegation reads this run's metadata, including when the graph is cached.
        config.setdefault("metadata", {})["mcp_plugins"] = mcp_plugins
        config["metadata"]["tool_groups"] = tool_groups

        authorization_identity = None
        if self._app_config.authorization.enabled:
            principal = build_principal_from_context(
                cfg,
                default_role=self._app_config.authorization.default_role,
            )
            authorization_identity = (
                principal.user_id,
                principal.role,
                principal.oauth_provider,
                principal.oauth_id,
                principal.channel_user_id,
                principal.is_internal,
                copy.deepcopy(principal.attributes),
            )
        custom_system_prompt = getattr(self, "_system_prompt", None)
        raise_on_llm_error = bool(getattr(self, "_raise_on_llm_error", False))
        interaction_policy = resolve_run_interaction_policy({"configurable": config.get("configurable"), "context": context})
        key = (
            cfg.get("model_name"),
            cfg.get("thinking_enabled"),
            reasoning_effort,
            cfg.get("is_plan_mode"),
            cfg.get("subagent_enabled"),
            cfg.get("max_concurrent_subagents"),
            cfg.get("max_total_subagents"),
            self._agent_name,
            memory_enabled,
            frozenset(mcp_plugins) if mcp_plugins is not None else None,
            frozenset(tool_groups) if tool_groups is not None else None,
            frozenset(self._available_skills) if self._available_skills is not None else None,
            self._checkpoint_channel_mode,
            self._checkpoint_snapshot_frequency,
            owner,
            mcp_catalog_revision,
            authorization_identity,
            is_host_bash_allowed(self._app_config),
            custom_system_prompt,
            interaction_policy.mode,
            raise_on_llm_error,
        )

        # Snapshot the key and graph together; another turn may replace the
        # cache entry without affecting the graph this turn has selected.
        cached = self._agent_cache
        if cached is not None and cached.key == key and cached.matches_mcp_catalog(owner, mcp_plugins):
            return cached.graph, cached.model_name

        thinking_enabled = cfg.get("thinking_enabled", True)
        model_name = cfg.get("model_name")
        if model_name is None:
            model_name = getattr(agent_config, "model", None)
            if model_name is not None:
                model_name = _resolve_model_name(model_name, app_config=self._app_config)
        agent_model_settings = getattr(agent_config, "model_settings", None)
        agent_model_overrides = agent_model_settings.model_dump(exclude_none=True) if agent_model_settings else None
        # Phase 3: enforce model:use authorization on the embedded/library path
        # too, mirroring the Gateway runtime path in ``_make_lead_agent`` so the
        # role-scoped model policy cannot be bypassed by constructing the agent
        # through ``DeerFlowClient``. Resolve the ``None`` default to a concrete
        # name first (what ``create_chat_model(name=None)`` would pick) so the
        # policy covers the implicit default model. ``cfg`` already carries the
        # identity that ``apply_tool_authorization`` reads below.
        if model_name is None and self._app_config.models:
            model_name = self._app_config.models[0].name
        model_name = _authorize_model_name(model_name, context=cfg, app_config=self._app_config)
        # Phase 3: enforce skill authorization (Layer 1) on the embedded path
        # too, mirroring ``_make_lead_agent`` (agent.py:675). Without this, a
        # caller building the agent via ``DeerFlowClient(available_skills=...)``
        # bypasses the role's ``skills`` policy: ``SkillActivationMiddleware``
        # and the catalog/prompt would see the unfiltered set. ``self._available_skills``
        # is left untouched (it feeds the cache key at line 282); the filtered
        # result is a local used for assembly only.
        from deerflow.authz.skill_filter import filter_available_skills_by_authorization, resolve_skill_authorization

        skill_authorization = resolve_skill_authorization(cfg, self._app_config)
        # Resolve the filter's candidate names through the cached catalog
        # loader (same source and same user bucket as ``skills_list`` below)
        # instead of letting the filter rescan storage on every build; only
        # relevant when no agent-level allowlist is set.
        candidate_skill_names = None
        if self._available_skills is None and skill_authorization is not None:
            try:
                candidate_skill_names = [s.name for s in get_enabled_skills_for_config(self._app_config, user_id=effective_user_id)]
            except Exception:
                logger.warning("Failed to pre-load enabled skills for authorization candidates", exc_info=True)
                # Leave None: the filter resolves candidates itself and applies
                # its fail-closed semantics when that resolution also fails.

        available_skills = filter_available_skills_by_authorization(
            self._available_skills,
            context=cfg,
            app_config=self._app_config,
            user_id=effective_user_id,
            candidate_skill_names=candidate_skill_names,
            authorization=skill_authorization,
        )
        subagent_enabled = cfg.get("subagent_enabled", False)
        from deerflow.config.subagents_config import effective_subagent_concurrency, effective_total_subagents_per_run

        # Lightweight integrations and older tests may construct a client via
        # ``__new__`` and inject only ``_app_config``. Production clients keep
        # the startup snapshot set by ``__init__``; the fallback preserves the
        # pre-snapshot construction contract without consulting global state.
        subagent_execution_capacity = getattr(
            self,
            "_subagent_execution_capacity",
            int(getattr(getattr(self._app_config, "subagent_runtime", None), "max_running", 3)),
        )
        max_concurrent_subagents = effective_subagent_concurrency(
            cfg.get("max_concurrent_subagents"),
            self._app_config,
            execution_capacity=subagent_execution_capacity,
        )
        max_total_subagents = effective_total_subagents_per_run(cfg.get("max_total_subagents"), self._app_config)

        # Same assembly-time fallback resolution as the Gateway lead agent.
        from deerflow.models.fallbacks import resolve_model_fallbacks

        model_fallbacks = resolve_model_fallbacks(
            model_name,
            app_config=self._app_config,
            context=cfg,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
        )

        # attach_tracing=False because ``stream()`` injects tracing
        # callbacks at the graph invocation root so a single embedded run
        # produces one trace with correct session_id / user_id propagation.
        # Attaching them again on the model would emit duplicate spans.
        chat_model = create_chat_model(name=model_name, thinking_enabled=thinking_enabled, reasoning_effort=reasoning_effort, app_config=self._app_config, attach_tracing=False, model_overrides=agent_model_overrides)
        mcp_discovery_status: McpDiscoveryStatus = {"complete": True}
        tools = self._get_tools(
            model_name=model_name,
            subagent_enabled=subagent_enabled,
            mcp_plugins=mcp_plugins,
            groups=tool_groups,
            chat_model=chat_model,
            mcp_user_id=owner,
            mcp_discovery_status=mcp_discovery_status,
        )
        if interaction_policy.disabled_tool_names:
            tools = [tool for tool in tools if tool.name not in interaction_policy.disabled_tool_names]

        # Add framework-provided tools before authorization so Layer 1 sees
        # every capability that can become model-visible.
        # Same effective user as the filter/candidates above so the catalog
        # shares the per-user cache bucket and the same skill universe.
        skills_list = get_enabled_skills_for_config(self._app_config, user_id=effective_user_id)
        if available_skills is not None:
            skills_list = [s for s in skills_list if s.name in available_skills]
        skill_setup = build_skill_search_setup(
            skills_list,
            enabled=self._app_config.skills.deferred_discovery,
            container_base_path=self._app_config.skills.container_path,
            skill_authorization=skill_authorization,
        )
        from deerflow.agents.task_continuity.tools import append_task_continuity_tools

        late_tools = []
        append_task_continuity_tools(late_tools, self._app_config, existing_names={tool.name for tool in tools})
        if skill_setup.describe_skill_tool:
            late_tools.append(skill_setup.describe_skill_tool)

        # Apply authorization Layer 1 before deferred assembly.
        from deerflow.authz.tool_filter import apply_tool_authorization

        configured_tool_ids = {id(tool) for tool in tools}
        authorized_tools, _authz_provider = apply_tool_authorization(
            [*tools, *late_tools],
            context=cfg,
            app_config=self._app_config,
        )
        layer_one = layer_one_outcome([*tools, *late_tools], authorized_tools)
        tools = [tool for tool in authorized_tools if id(tool) in configured_tool_ids]
        late_tools = [tool for tool in authorized_tools if id(tool) not in configured_tool_ids]
        final_tools, deferred_setup = assemble_deferred_tools(tools, enabled=self._app_config.tool_search.enabled)
        final_tools.extend(late_tools)
        mcp_routing_middleware = build_mcp_routing_middleware(
            final_tools,
            deferred_setup,
            top_k=self._app_config.tool_search.auto_promote_top_k,
        )
        mcp_routing_hints_section = get_mcp_routing_hints_prompt_section(authorized_tools, deferred_names=deferred_setup.deferred_names)

        middlewares, declared_authorized = narrow_declared_tools(
            build_middlewares(
                config,
                model_name=model_name,
                agent_name=self._agent_name,
                available_skills=available_skills,
                memory_enabled=memory_enabled,
                custom_middlewares=self._middlewares,
                app_config=self._app_config,
                deferred_setup=deferred_setup,
                mcp_routing_middleware=mcp_routing_middleware,
                user_id=effective_user_id,
                authorization_provider=_authz_provider,
                skill_authorization=skill_authorization,
                subagent_execution_capacity=subagent_execution_capacity,
                model_fallbacks=model_fallbacks,
                output_cap=configured_output_cap(chat_model, self._app_config.get_model_config(model_name), agent_model_overrides),
                **({"raise_on_llm_error": True} if raise_on_llm_error else {}),
            ),
            outcome=layer_one,
            context=cfg,
            app_config=self._app_config,
            authorization_provider=_authz_provider,
        )
        bound_middlewares = normalize_middleware_state_schemas(
            middlewares,
            self._checkpoint_channel_mode,
            self._checkpoint_snapshot_frequency,
        )
        verify_declared_tool_view(bound_middlewares, authorized_names=declared_authorized)

        system_prompt = (
            custom_system_prompt
            if custom_system_prompt is not None
            else apply_prompt_template(
                subagent_enabled=subagent_enabled,
                max_concurrent_subagents=max_concurrent_subagents,
                max_total_subagents=max_total_subagents,
                agent_name=self._agent_name,
                agent_soul=(agent_definition.soul or "") if agent_definition is not None else None,
                available_skills=available_skills,
                app_config=self._app_config,
                deferred_names=deferred_setup.deferred_names,
                mcp_routing_hints_section=mcp_routing_hints_section,
                user_id=effective_user_id,
                skill_names=skill_setup.skill_names or None,
                subagent_execution_capacity=subagent_execution_capacity,
                interaction_policy=interaction_policy,
                memory_enabled=memory_enabled,
                bash_available=has_bash_tool(authorized_tools),
            )
        )
        kwargs: dict[str, Any] = {
            "model": chat_model,
            "tools": final_tools,
            "middleware": bound_middlewares,
            "system_prompt": system_prompt,
            "state_schema": get_thread_state_schema(self._checkpoint_channel_mode, self._checkpoint_snapshot_frequency),
        }
        checkpointer = self._checkpointer
        if checkpointer is None:
            from deerflow.runtime.checkpointer import get_checkpointer

            checkpointer = get_checkpointer()
        if checkpointer is not None:
            kwargs["checkpointer"] = checkpointer

        graph = create_agent(**kwargs)
        if mcp_discovery_status["complete"]:
            self._agent_cache = _CachedAgent(key, graph, model_name, mcp_discovery_status.get("personal_servers"), mcp_discovery_status.get("deployment_revision"))
        else:
            # A partial per-user catalog must not become sticky. Leave the
            # graph available for this invocation, then retry discovery on the
            # next one in case a selected server has recovered.
            self._agent_cache = None
            logger.warning("Not caching embedded agent after incomplete user-scoped MCP discovery")
        logger.info("Agent created: agent_name=%s, model=%s, thinking=%s", self._agent_name, model_name, thinking_enabled)
        return graph, model_name

    def _get_tools(
        self,
        *,
        model_name: str | None,
        subagent_enabled: bool,
        chat_model: BaseChatModel,
        mcp_plugins: list[str] | None = None,
        groups: list[str] | None = None,
        mcp_user_id: str | None = None,
        mcp_discovery_status: McpDiscoveryStatus | None = None,
    ):
        """Lazy import to avoid circular dependency at module level."""
        from deerflow.tools import get_available_tools

        return get_available_tools(
            app_config=self._app_config,
            model_name=model_name,
            subagent_enabled=subagent_enabled,
            mcp_plugins=mcp_plugins,
            groups=groups,
            chat_model=chat_model,
            mcp_user_id=mcp_user_id,
            mcp_discovery_status=mcp_discovery_status,
        )

    @staticmethod
    def _serialize_tool_calls(tool_calls) -> list[dict]:
        """Reshape LangChain tool_calls into the wire format used in events."""
        return [{"name": tc["name"], "args": tc["args"], "id": tc.get("id")} for tc in tool_calls]

    @staticmethod
    def _serialize_additional_kwargs(msg) -> dict[str, Any] | None:
        """Copy message additional_kwargs when present."""
        additional_kwargs = getattr(msg, "additional_kwargs", None)
        if isinstance(additional_kwargs, dict) and additional_kwargs:
            return dict(additional_kwargs)
        return None

    @staticmethod
    def _ai_text_event(msg_id: str | None, text: str, usage: dict | None, additional_kwargs: dict[str, Any] | None = None) -> "StreamEvent":
        """Build a ``messages-tuple`` AI text event."""
        data: dict[str, Any] = {"type": "ai", "content": text, "id": msg_id}
        if usage:
            data["usage_metadata"] = usage
        if additional_kwargs:
            data["additional_kwargs"] = additional_kwargs
        return StreamEvent(type="messages-tuple", data=data)

    @staticmethod
    def _ai_tool_calls_event(msg_id: str | None, tool_calls, additional_kwargs: dict[str, Any] | None = None) -> "StreamEvent":
        """Build a ``messages-tuple`` AI tool-calls event."""
        data: dict[str, Any] = {
            "type": "ai",
            "content": "",
            "id": msg_id,
            "tool_calls": DeerFlowClient._serialize_tool_calls(tool_calls),
        }
        if additional_kwargs:
            data["additional_kwargs"] = additional_kwargs
        return StreamEvent(type="messages-tuple", data=data)

    @staticmethod
    def _tool_message_event(msg: ToolMessage) -> "StreamEvent":
        """Build a ``messages-tuple`` tool-result event from a ToolMessage."""
        data: dict[str, Any] = {
            "type": "tool",
            "content": DeerFlowClient._extract_text(msg.content),
            "name": msg.name,
            "tool_call_id": msg.tool_call_id,
            "id": msg.id,
        }
        additional_kwargs = getattr(msg, "additional_kwargs", None)
        tool_meta = additional_kwargs.get(TOOL_META_KEY) if isinstance(additional_kwargs, Mapping) else None
        meta_status = tool_meta.get("status") if isinstance(tool_meta, Mapping) else None
        msg_status = getattr(msg, "status", None)

        status: str | None = meta_status if isinstance(meta_status, str) and meta_status else None
        if msg_status == "error" or status is None:
            if isinstance(msg_status, str) and msg_status:
                status = msg_status
        if status is not None:
            data["status"] = status

        artifact = getattr(msg, "artifact", None)
        exit_code = _valid_exit_code(tool_meta.get("exit_code")) if isinstance(tool_meta, Mapping) else None
        if exit_code is None and isinstance(artifact, Mapping):
            exit_code = _valid_exit_code(artifact.get("exit_code"))
        if exit_code is not None:
            data["exit_code"] = exit_code

        if artifact is not None:
            data["artifact"] = artifact
        return StreamEvent(type="messages-tuple", data=data)

    @staticmethod
    def _serialize_message(msg) -> dict:
        """Serialize a LangChain message to a plain dict for values events."""
        if isinstance(msg, AIMessage):
            d: dict[str, Any] = {"type": "ai", "content": msg.content, "id": getattr(msg, "id", None)}
            if msg.tool_calls:
                d["tool_calls"] = DeerFlowClient._serialize_tool_calls(msg.tool_calls)
            if getattr(msg, "usage_metadata", None):
                d["usage_metadata"] = msg.usage_metadata
            if additional_kwargs := DeerFlowClient._serialize_additional_kwargs(msg):
                d["additional_kwargs"] = additional_kwargs
            return d
        if isinstance(msg, ToolMessage):
            d = {
                "type": "tool",
                "content": DeerFlowClient._extract_text(msg.content),
                "name": getattr(msg, "name", None),
                "tool_call_id": getattr(msg, "tool_call_id", None),
                "id": getattr(msg, "id", None),
            }
            if additional_kwargs := DeerFlowClient._serialize_additional_kwargs(msg):
                d["additional_kwargs"] = additional_kwargs
            if (artifact := getattr(msg, "artifact", None)) is not None:
                d["artifact"] = artifact
            return d
        if isinstance(msg, HumanMessage):
            d = {"type": "human", "content": msg.content, "id": getattr(msg, "id", None)}
            if additional_kwargs := DeerFlowClient._serialize_additional_kwargs(msg):
                d["additional_kwargs"] = additional_kwargs
            return d
        if isinstance(msg, SystemMessage):
            d = {"type": "system", "content": msg.content, "id": getattr(msg, "id", None)}
            if additional_kwargs := DeerFlowClient._serialize_additional_kwargs(msg):
                d["additional_kwargs"] = additional_kwargs
            return d
        return {"type": "unknown", "content": str(msg), "id": getattr(msg, "id", None)}

    @staticmethod
    def _extract_text(content) -> str:
        """Extract plain text from AIMessage content (str or list of blocks).

        String chunks are concatenated without separators to avoid corrupting
        token/character deltas or chunked JSON payloads. Dict-based text blocks
        are treated as full text blocks and joined with newlines to preserve
        readability.
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            if content and all(isinstance(block, str) for block in content):
                chunk_like = len(content) > 1 and all(isinstance(block, str) and len(block) <= 20 and any(ch in block for ch in '{}[]":,') for block in content)
                return "".join(content) if chunk_like else "\n".join(content)

            pieces: list[str] = []
            pending_str_parts: list[str] = []

            def flush_pending_str_parts() -> None:
                if pending_str_parts:
                    pieces.append("".join(pending_str_parts))
                    pending_str_parts.clear()

            for block in content:
                if isinstance(block, str):
                    pending_str_parts.append(block)
                elif isinstance(block, dict):
                    flush_pending_str_parts()
                    text_val = block.get("text")
                    if isinstance(text_val, str):
                        pieces.append(text_val)

            flush_pending_str_parts()
            return "\n".join(pieces) if pieces else ""
        return str(content)

    # ------------------------------------------------------------------
    # Public API — threads
    # ------------------------------------------------------------------

    def _get_thread_checkpointer(self):
        checkpointer = self._checkpointer
        if checkpointer is None:
            from deerflow.runtime.checkpointer.provider import get_checkpointer

            checkpointer = get_checkpointer()
        return checkpointer

    def get_goal(self, thread_id: str) -> dict:
        """Return the active goal for a thread, if any."""
        validate_thread_id(thread_id)
        checkpointer = self._get_thread_checkpointer()
        goal = _run_async_from_sync(read_thread_goal(checkpointer, thread_id))
        return {"goal": goal}

    def set_goal(
        self,
        thread_id: str,
        objective: str,
        *,
        max_continuations: int = DEFAULT_MAX_GOAL_CONTINUATIONS,
    ) -> dict:
        """Set or replace a thread-scoped goal."""
        validate_thread_id(thread_id)
        checkpointer = self._get_thread_checkpointer()
        goal = build_goal_state(objective, max_continuations=max_continuations)

        async def _set_goal() -> None:
            async with goal_thread_lock(thread_id):
                await write_thread_goal(checkpointer, thread_id, goal, create_if_missing=True)

        _run_async_from_sync(_set_goal())
        return {"goal": goal}

    def clear_goal(self, thread_id: str) -> dict:
        """Clear the active goal for a thread."""
        validate_thread_id(thread_id)
        checkpointer = self._get_thread_checkpointer()

        async def _clear_goal() -> None:
            async with goal_thread_lock(thread_id):
                await write_thread_goal(checkpointer, thread_id, None)

        try:
            _run_async_from_sync(_clear_goal())
        except LookupError:
            pass
        return {"goal": None}

    def has_thread(self, thread_id: str) -> bool:
        """Return whether the checkpointer has a root-namespace checkpoint for *thread_id*."""
        validate_thread_id(thread_id)
        checkpointer = self._get_thread_checkpointer()
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        return checkpointer.get_tuple(config) is not None

    def list_threads(self, limit: int = 10, *, sort_by: Literal["created_at", "updated_at"] = "created_at") -> dict:
        """List the recent N threads.

        ``limit`` counts threads, not checkpoints, and only each returned
        thread's first and latest checkpoints are loaded (see
        :mod:`deerflow.runtime.checkpointer.thread_spans`).

        Args:
            limit: Maximum number of threads to return. Default is 10.
            sort_by: ``"created_at"`` (default) orders by each thread's first
                checkpoint, ``"updated_at"`` by its latest. Both follow
                checkpoint write order, which the reported ``ts`` values can
                lag: a goal write keeps the previous checkpoint's ``ts``.

        Returns:
            Dict with "thread_list" key containing list of thread info dicts,
            newest first by ``sort_by``.
        """
        from deerflow.runtime.checkpointer.thread_spans import list_thread_spans

        if sort_by not in ("created_at", "updated_at"):
            raise ValueError(f"sort_by must be 'created_at' or 'updated_at', got {sort_by!r}")
        checkpointer = self._get_thread_checkpointer()
        spans = list_thread_spans(checkpointer, order_by="first" if sort_by == "created_at" else "latest", limit=limit)

        def _checkpoint(thread_id: str, checkpoint_id: str):
            return checkpointer.get_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}})

        threads = []
        for span in spans:
            latest = _checkpoint(span.thread_id, span.latest_checkpoint_id)
            if latest is None:
                continue
            first = latest if span.first_checkpoint_id == span.latest_checkpoint_id else _checkpoint(span.thread_id, span.first_checkpoint_id)
            threads.append(
                {
                    "thread_id": span.thread_id,
                    "created_at": first.checkpoint.get("ts") if first is not None else None,
                    "updated_at": latest.checkpoint.get("ts"),
                    "latest_checkpoint_id": span.latest_checkpoint_id,
                    "title": latest.checkpoint.get("channel_values", {}).get("title"),
                }
            )

        return {"thread_list": threads}

    def get_thread(self, thread_id: str) -> dict:
        """Get the complete materialized checkpoint history for a thread."""
        checkpointer = self._get_thread_checkpointer()
        config = self._get_runnable_config(thread_id)
        agent, _ = self._ensure_agent(config)

        accessor = CheckpointStateAccessor.bind(
            agent,
            checkpointer,
            mode=self._checkpoint_channel_mode,
        )
        # One streaming walk collects pending_writes per checkpoint id; a
        # per-snapshot get_tuple would cost one round-trip per checkpoint.
        pending_writes_by_checkpoint: dict[str, list] = {}
        for raw_tuple in checkpointer.list(config):
            raw_checkpoint_id = raw_tuple.config.get("configurable", {}).get("checkpoint_id")
            if raw_checkpoint_id:
                pending_writes_by_checkpoint[raw_checkpoint_id] = list(getattr(raw_tuple, "pending_writes", ()) or ())

        checkpoints = []
        for snapshot in accessor.history(config):
            values = dict(snapshot.values or {})
            if "messages" in values:
                values["messages"] = [self._serialize_message(message) if hasattr(message, "content") else message for message in values["messages"]]

            snapshot_config = snapshot.config or {}
            configurable = snapshot_config.get("configurable", {})
            parent_config = snapshot.parent_config or {}
            parent_configurable = parent_config.get("configurable", {})
            pending_writes = pending_writes_by_checkpoint.get(configurable.get("checkpoint_id"), [])

            checkpoints.append(
                {
                    "checkpoint_id": configurable.get("checkpoint_id"),
                    "parent_checkpoint_id": parent_configurable.get("checkpoint_id"),
                    "ts": snapshot.created_at,
                    "metadata": snapshot.metadata,
                    "values": values,
                    "pending_writes": [{"task_id": write[0], "channel": write[1], "value": write[2]} for write in pending_writes],
                }
            )

        # Goal writes keep their parent's timestamp but get a new, time-ordered checkpoint ID.
        checkpoints.sort(key=lambda checkpoint: (checkpoint["ts"] or "", checkpoint["checkpoint_id"] or ""))
        return {"thread_id": thread_id, "checkpoints": checkpoints}

    # ------------------------------------------------------------------
    # Public API — conversation
    # ------------------------------------------------------------------

    def stream(
        self,
        message: str,
        *,
        thread_id: str | None = None,
        **kwargs,
    ) -> Generator[StreamEvent, None, None]:
        """Stream a conversation turn with a DeerFlow request trace context.

        The embedded entry point, and like every other one it binds a trace id
        for the turn so logs, Langfuse metadata, and delegated work correlate.
        A caller that opened its own scope with ``request_trace_context`` keeps
        that id; otherwise the turn gets a fresh one.
        """
        yield from self._stream_with_trace(message, thread_id=thread_id, emit_values=True, overrides=kwargs)

    # Keep the built-in implementation identifiable when the public method is replaced.
    _default_stream = stream

    def _stream_with_trace(
        self,
        message: str,
        *,
        thread_id: str | None,
        emit_values: bool,
        overrides: dict[str, Any],
    ) -> Generator[StreamEvent, None, None]:
        # Resolve the id once, without mutating the caller's context.
        trace_id = get_current_trace_id() or generate_trace_id()

        # Bind the trace id only around each ``next()`` step, never across a
        # ``yield``. ``stream()`` is a sync generator, which shares the
        # caller's context — a ``with ensure_trace_context(): yield from ...``
        # would (1) leak the id into the caller's context between yields and
        # (2) risk ``ValueError: Token was created in a different Context``
        # when GC finalizes an abandoned generator in a different context.
        # Per-step set/reset keeps LangGraph node execution and its log
        # records inside the binding while returning control to the caller
        # with the ContextVar restored.
        # Pin even an absent caller. A host can resume this generator under
        # another user between the model response and a delegated tool call.
        caller = get_current_user()
        owner = resolve_context_owner(overrides)
        authenticated_user_id = get_authenticated_user_id()
        inner = self._stream_turn(message, emit_values, thread_id=thread_id, **overrides)
        try:
            while True:
                token = bind_trace_id(trace_id)
                try:
                    with bind_embedded_user(caller, owner, authenticated_user_id):
                        event = next(inner)
                except StopIteration:
                    break
                finally:
                    reset_trace_id(token)
                yield event
        finally:
            # close() drives the inner generator's finally path (GeneratorExit
            # on an abandoned stream), which still logs and fires callbacks --
            # bind the turn's id around it so that cleanup correlates with the
            # turn it belongs to. Set and reset in this same frame, never
            # across a yield, so the per-step cross-context safety holds even
            # when GC closes the generator from another Context.
            token = bind_trace_id(trace_id)
            try:
                with bind_embedded_user(caller, owner, authenticated_user_id):
                    inner.close()
            finally:
                reset_trace_id(token)

    def _stream_turn(
        self,
        message: str,
        emit_values: bool,
        /,
        *,
        thread_id: str | None = None,
        **kwargs,
    ) -> Generator[StreamEvent, None, None]:
        """Stream a conversation turn, yielding events incrementally.

        Each call sends one user message and yields events until the agent
        finishes its turn. A ``checkpointer`` must be provided at init time
        for multi-turn context to be preserved across calls.

        Event types align with the LangGraph SSE protocol so that
        consumers can switch between HTTP streaming and embedded mode
        without changing their event-handling logic.

        Token-level streaming
        ~~~~~~~~~~~~~~~~~~~~~
        This method subscribes to LangGraph's ``messages`` stream mode, so
        ``messages-tuple`` events for AI text are emitted as **deltas** as
        the model generates tokens, not as one cumulative dump at node
        completion.  Each delta carries a stable ``id`` — consumers that
        want the full text must accumulate ``content`` per ``id``.
        ``chat()`` already does this for you.

        Tool calls and tool results are still emitted once per logical
        message. When ``emit_values`` is enabled, ``values`` events carry full
        state snapshots after each graph node finishes. On resumed threads,
        historical messages remain in those snapshots, but are not emitted again
        as per-message events or counted in this turn's usage. AI text already
        delivered via the ``messages`` stream is **not** re-synthesized from the
        snapshot to avoid duplicate deliveries. When a later node appends text
        to an already-delivered AI message under the same id (a guard's stop
        notice), only that text is emitted as a new delta for the same id.
        New ``additional_kwargs`` arrive as a metadata-only follow-up.

        Why not reuse Gateway's ``run_agent``?
        ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
        Gateway (``runtime/runs/worker.py``) has a complete streaming
        pipeline: ``run_agent`` → ``StreamBridge`` → ``sse_consumer``.  It
        looks like this client duplicates that work, but the two paths
        serve different audiences and **cannot** share execution:

        * ``run_agent`` is ``async def`` and uses ``agent.astream()``;
          this method is a sync generator using ``agent.stream()`` so
          callers can write ``for event in client.stream(...)`` without
          touching asyncio.  Bridging the two would require spinning up
          an event loop + thread per call.
        * Gateway events are JSON-serialized by ``serialize()`` for SSE
          wire transmission.  This client yields in-process stream event
          payloads directly as Python data structures (``StreamEvent``
          with ``data`` as a plain ``dict``), without the extra
          JSON/SSE serialization layer used for HTTP delivery.
        * ``StreamBridge`` is an asyncio-queue decoupling producers from
          consumers across an HTTP boundary (``Last-Event-ID`` replay,
          heartbeats, multi-subscriber fan-out).  A single in-process
          caller with a direct iterator needs none of that.

        So ``DeerFlowClient.stream()`` is a parallel, sync, in-process
        consumer of the same ``create_agent()`` factory — not a wrapper
        around Gateway.  The two paths **should** stay in sync on which
        LangGraph stream modes they subscribe to; that invariant is
        enforced by ``tests/test_client.py::test_messages_mode_emits_token_deltas``
        rather than by a shared constant, because the three layers
        (Graph, Platform SDK, HTTP) each use their own naming
        (``messages`` vs ``messages-tuple``) and cannot literally share
        a string.

        Args:
            message: User message text.
            emit_values: Serialize and emit full state snapshots for stream consumers.
            thread_id: Thread ID for conversation context. Auto-generated if None.
            **kwargs: Override client defaults (model_name, thinking_enabled,
                plan_mode, subagent_enabled, recursion_limit). Trusted embedded
                callers may also provide user_id, user_role, oauth_provider,
                oauth_id, channel_user_id, is_internal, and authz_attributes.

        Yields:
            StreamEvent with one of:
            - type="values"          data={"title": str|None, "messages": [...], "artifacts": [...], "summary_text": str|None}
            - type="custom"          data={...}
            - type="messages-tuple"  data={"type": "ai", "content": <delta>, "id": str}
            - type="messages-tuple"  data={"type": "ai", "content": <delta>, "id": str, "usage_metadata": {...}}
            - type="messages-tuple"  data={"type": "ai", "content": "", "id": str, "tool_calls": [...]}
            - type="messages-tuple"  data={"type": "ai", "content": "", "id": str, "additional_kwargs": {...}}
            - type="messages-tuple"  data={"type": "tool", "content": str, "name": str, "tool_call_id": str, "id": str, "status": str}
              Tool results also include ``"exit_code"`` (when present as an integer) and ``"artifact"`` (when non-None).
            - type="end"             data={"usage": {"input_tokens": int, "output_tokens": int, "total_tokens": int}}
        """
        thread_id = resolve_thread_id(thread_id)

        config = self._get_runnable_config(thread_id, **kwargs)
        inject_checkpoint_mode(config, self._checkpoint_channel_mode)
        checkpoint_config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
            }
        }
        checkpointer = self._checkpointer
        if checkpointer is None:
            from deerflow.runtime.checkpointer import get_checkpointer

            checkpointer = get_checkpointer()
        if checkpointer is not None:
            ensure_checkpoint_mode_compatible(
                checkpointer,
                checkpoint_config,
                self._checkpoint_channel_mode,
            )

        # Inject tracing callbacks and Langfuse trace metadata at the graph
        # invocation root so the embedded client matches the gateway worker's
        # behaviour: a single ``stream()`` produces one trace with all node /
        # LLM / tool calls nested under it, and the trace carries the reserved
        # ``langfuse_session_id`` / ``langfuse_user_id`` keys that the Langfuse
        # CallbackHandler lifts onto the root trace's ``sessionId`` / ``userId``.
        tracing_callbacks = build_tracing_callbacks()
        if tracing_callbacks:
            existing_callbacks = list(config.get("callbacks") or [])
            config["callbacks"] = [*existing_callbacks, *tracing_callbacks]

        run_id = str(uuid.uuid4())
        thread_incarnations = getattr(self, "_thread_incarnations", None)
        if thread_incarnations is None:
            thread_incarnations = self._thread_incarnations = {}
        thread_incarnation = thread_incarnations.setdefault(thread_id, uuid.uuid4().hex)
        context: dict[str, Any] = {
            "thread_id": thread_id,
            "run_id": run_id,
            THREAD_INCARNATION_CONTEXT_KEY: thread_incarnation,
        }
        for key in _EMBEDDED_AUTHORIZATION_CONTEXT_KEYS:
            if key in kwargs:
                context[key] = kwargs[key]

        deerflow_trace_id = ensure_trace_id()
        # Carry the caller across worker boundaries. Anonymous storage shares a
        # bucket with the user named "default", but their MCP catalogs differ.
        context["user_id"] = resolve_context_owner(context)
        effective_user_id = context["user_id"] or DEFAULT_USER_ID
        if (interaction_mode := (config.get("configurable") or {}).get("interaction_mode")) is not None:
            context["interaction_mode"] = interaction_mode
        agent, effective_model_name = self._ensure_agent(config, context=context)
        configurable = config.get("configurable") or {}
        inject_langfuse_metadata(
            config,
            thread_id=thread_id,
            user_id=effective_user_id,
            assistant_id=self._agent_name or "lead-agent",
            model_name=effective_model_name or configurable.get("model_name") or self._model_name,
            environment=self._environment or os.environ.get("DEER_FLOW_ENV") or os.environ.get("ENVIRONMENT"),
            deerflow_trace_id=deerflow_trace_id,
        )

        state: dict[str, Any] = {"messages": [HumanMessage(content=message, additional_kwargs={"run_id": run_id})]}
        context[DEERFLOW_TRACE_METADATA_KEY] = deerflow_trace_id
        if self._agent_name:
            context["agent_name"] = self._agent_name

        # Last message object seen per id in ``values`` snapshots. A later node,
        # such as a guard's ``after_model``, can replace a message under the same
        # id, so a different object for a known id is looked at again.
        seen_messages: dict[str, Any] = {}
        # AI text already emitted per id. A replacement that appends to it (a
        # guard's stop notice) only needs the part that was added.
        sent_text_by_id: dict[str, str] = {}
        # Cross-mode handoff: ids already streamed via LangGraph ``messages``
        # mode so the ``values`` path skips re-synthesis of the same message.
        streamed_ids: set[str] = set()
        # A resumed thread's values snapshots include prior turns. They remain
        # in the full-state event, but must not become new deltas or usage.
        historical_message_ids: set[str] = set()
        # AI messages whose tool calls arrived as streamed fragments. The
        # arguments only parse once the message is complete, so their
        # tool_calls event is emitted from the values snapshot instead.
        pending_tool_call_ids: set[str] = set()
        # Chunks carry additive usage; complete messages carry the total.
        # Reconcile that total once, without counting the streamed part again.
        streamed_usage_by_id: dict[str, dict[str, int]] = {}
        counted_usage_ids: set[str] = set()
        sent_additional_kwargs_by_id: dict[str, dict[str, Any]] = {}
        cumulative_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

        def _account_usage(msg_id: str | None, usage: Any, *, is_chunk: bool = False) -> dict | None:
            """Accumulate chunk deltas or reconcile a complete message once.

            ``usage`` is a ``langchain_core.messages.UsageMetadata`` TypedDict
            or ``None``; typed as ``Any`` because TypedDicts are not
            structurally assignable to plain ``dict`` under strict type
            checking.  Returns the newly accounted usage (for attaching
            to an event) when we accepted it, otherwise ``None``.
            """
            if not usage:
                return None
            if msg_id and msg_id in counted_usage_ids:
                return None
            delta = {key: usage.get(key, 0) or 0 for key in cumulative_usage}
            if msg_id:
                if is_chunk:
                    streamed = streamed_usage_by_id.setdefault(msg_id, {})
                    for key, value in delta.items():
                        streamed[key] = streamed.get(key, 0) + value
                else:
                    counted_usage_ids.add(msg_id)
                    streamed = streamed_usage_by_id.pop(msg_id, {})
                    # State rewrites may lower totals; do not retract streamed usage.
                    # Signed provider corrections remain valid in the chunk path.
                    delta = {key: max(value - streamed.get(key, 0), 0) for key, value in delta.items()}
            for key, value in delta.items():
                cumulative_usage[key] += value
            return delta

        def _unsent_additional_kwargs(msg_id: str | None, additional_kwargs: dict[str, Any] | None) -> dict[str, Any] | None:
            if not additional_kwargs:
                return None
            if not msg_id:
                return additional_kwargs

            sent = sent_additional_kwargs_by_id.setdefault(msg_id, {})
            delta = {key: value for key, value in additional_kwargs.items() if sent.get(key) != value}
            if not delta:
                return None

            sent.update(delta)
            return delta

        agent_items = agent.stream(
            state,
            config=config,
            context=context,
            stream_mode=["values", "messages", "custom"],
        )
        for item in _stream_with_sandbox_lease_cleanup(agent_items, context):
            if isinstance(item, tuple) and len(item) == 2:
                mode, chunk = item
                mode = str(mode)
            else:
                mode, chunk = "values", item

            if mode == "custom":
                yield StreamEvent(type="custom", data=chunk)
                continue

            if mode == "messages":
                # LangGraph ``messages`` mode emits ``(message_chunk, metadata)``.
                if isinstance(chunk, tuple) and len(chunk) == 2:
                    msg_chunk, _metadata = chunk
                else:
                    msg_chunk = chunk

                msg_id = getattr(msg_chunk, "id", None)
                if msg_id and msg_id in historical_message_ids:
                    continue

                if isinstance(msg_chunk, AIMessage):
                    text = self._extract_text(msg_chunk.content)
                    additional_kwargs = self._serialize_additional_kwargs(msg_chunk)
                    counted_usage = _account_usage(msg_id, msg_chunk.usage_metadata, is_chunk=isinstance(msg_chunk, AIMessageChunk))
                    sent_additional_kwargs = False

                    if text:
                        if msg_id:
                            streamed_ids.add(msg_id)
                            sent_text_by_id[msg_id] = sent_text_by_id.get(msg_id, "") + text
                        additional_kwargs_delta = _unsent_additional_kwargs(msg_id, additional_kwargs)
                        yield self._ai_text_event(
                            msg_id,
                            text,
                            counted_usage,
                            additional_kwargs_delta,
                        )
                        sent_additional_kwargs = bool(additional_kwargs_delta)

                    # A chunk without an id can't be matched to its values
                    # snapshot, so it keeps the per-chunk event below.
                    if isinstance(msg_chunk, AIMessageChunk) and msg_chunk.tool_call_chunks and msg_id:
                        streamed_ids.add(msg_id)
                        pending_tool_call_ids.add(msg_id)
                    elif msg_chunk.tool_calls:
                        if msg_id:
                            streamed_ids.add(msg_id)
                        additional_kwargs_delta = None if sent_additional_kwargs else _unsent_additional_kwargs(msg_id, additional_kwargs)
                        yield self._ai_tool_calls_event(
                            msg_id,
                            msg_chunk.tool_calls,
                            additional_kwargs_delta,
                        )

                elif isinstance(msg_chunk, ToolMessage):
                    if msg_id:
                        streamed_ids.add(msg_id)
                    yield self._tool_message_event(msg_chunk)
                continue

            # mode == "values"
            messages = chunk.get("messages", [])

            current_user_index = next(
                (index for index, msg in enumerate(messages) if isinstance(msg, HumanMessage) and (getattr(msg, "additional_kwargs", None) or {}).get("run_id") == run_id),
                None,
            )
            if current_user_index is not None:
                historical_message_ids.update(msg_id for msg in messages[:current_user_index] if (msg_id := getattr(msg, "id", None)))

            for index, msg in enumerate(messages):
                msg_id = getattr(msg, "id", None)
                if (current_user_index is not None and index < current_user_index) or (msg_id and msg_id in historical_message_ids):
                    continue
                if msg_id and msg_id in seen_messages:
                    if seen_messages[msg_id] is msg:
                        continue
                    seen_messages[msg_id] = msg
                    if isinstance(msg, AIMessage):
                        # Replaced after it was sent. Emit text appended to what
                        # was already sent, plus any new metadata.
                        text = self._extract_text(msg.content)
                        sent_text = sent_text_by_id.get(msg_id, "")
                        additional_kwargs_delta = _unsent_additional_kwargs(msg_id, self._serialize_additional_kwargs(msg))
                        if len(text) > len(sent_text) and text.startswith(sent_text):
                            sent_text_by_id[msg_id] = text
                            yield self._ai_text_event(msg_id, text[len(sent_text) :], None, additional_kwargs_delta)
                        elif additional_kwargs_delta:
                            yield self._ai_text_event(msg_id, "", None, additional_kwargs_delta)
                    continue
                if msg_id:
                    seen_messages[msg_id] = msg

                # Already streamed via ``messages`` mode; emit only text added
                # before this first snapshot, plus unsent tool calls/metadata.
                if msg_id and msg_id in streamed_ids:
                    if isinstance(msg, AIMessage):
                        _account_usage(msg_id, getattr(msg, "usage_metadata", None))
                        additional_kwargs = self._serialize_additional_kwargs(msg)
                        additional_kwargs_delta = _unsent_additional_kwargs(msg_id, additional_kwargs)
                        text = self._extract_text(msg.content)
                        sent_text = sent_text_by_id.get(msg_id, "")
                        if len(text) > len(sent_text) and text.startswith(sent_text):
                            sent_text_by_id[msg_id] = text
                            yield self._ai_text_event(msg_id, text[len(sent_text) :], None, additional_kwargs_delta)
                            additional_kwargs_delta = None
                        if msg_id in pending_tool_call_ids and msg.tool_calls:
                            pending_tool_call_ids.discard(msg_id)
                            yield self._ai_tool_calls_event(msg_id, msg.tool_calls, additional_kwargs_delta)
                        elif additional_kwargs_delta:
                            # Metadata-only follow-up: ``messages-tuple`` has no
                            # dedicated attribution event, so clients should
                            # merge this empty-content AI event by message id
                            # and ignore it for text rendering.
                            yield self._ai_text_event(msg_id, "", None, additional_kwargs_delta)
                    continue

                if isinstance(msg, AIMessage):
                    counted_usage = _account_usage(msg_id, msg.usage_metadata)
                    additional_kwargs = self._serialize_additional_kwargs(msg)
                    sent_additional_kwargs = False

                    if msg.tool_calls:
                        additional_kwargs_delta = _unsent_additional_kwargs(msg_id, additional_kwargs)
                        yield self._ai_tool_calls_event(
                            msg_id,
                            msg.tool_calls,
                            additional_kwargs_delta,
                        )
                        sent_additional_kwargs = bool(additional_kwargs_delta)

                    text = self._extract_text(msg.content)
                    if text:
                        if msg_id:
                            sent_text_by_id[msg_id] = text
                        additional_kwargs_delta = None if sent_additional_kwargs else _unsent_additional_kwargs(msg_id, additional_kwargs)
                        yield self._ai_text_event(
                            msg_id,
                            text,
                            counted_usage,
                            additional_kwargs_delta,
                        )
                    elif msg_id:
                        additional_kwargs_delta = None if sent_additional_kwargs else _unsent_additional_kwargs(msg_id, additional_kwargs)
                        if not additional_kwargs_delta:
                            continue
                        # See the metadata-only follow-up convention above.
                        yield self._ai_text_event(msg_id, "", None, additional_kwargs_delta)

                elif isinstance(msg, ToolMessage):
                    yield self._tool_message_event(msg)

            if emit_values:
                yield StreamEvent(
                    type="values",
                    data={
                        "title": chunk.get("title"),
                        "summary_text": chunk.get("summary_text"),
                        "messages": [self._serialize_message(m) for m in messages],
                        "artifacts": chunk.get("artifacts", []),
                    },
                )

        yield StreamEvent(type="end", data={"usage": cumulative_usage})

    def chat(self, message: str, *, thread_id: str | None = None, **kwargs) -> str:
        """Send a message and return the final text response.

        Accumulates ``messages-tuple`` deltas per ``id`` and returns the text of
        the **last** AI message to complete. Intermediate AI messages (e.g.
        planner drafts) are discarded — only the final id's accumulated
        text is returned.  Use :meth:`stream` directly if you need every
        delta as it arrives.

        Args:
            message: User message text.
            thread_id: Thread ID for conversation context. Auto-generated if None.
            **kwargs: Override client defaults (same as stream()).

        Returns:
            The accumulated text of the last AI message, or empty string
            if no AI text was produced.
        """
        stream = self.stream
        # Callable wrappers can forward method attributes, including __class__.
        if type(stream) is MethodType and stream.__self__ is self and stream.__func__ is DeerFlowClient._default_stream:
            events = self._stream_with_trace(message, thread_id=thread_id, emit_values=False, overrides=kwargs)
        else:
            events = stream(message, thread_id=thread_id, **kwargs)

        answer = _AIMessageAccumulator()
        for event in events:
            answer.observe(event)
        return answer.answer()

    # ------------------------------------------------------------------
    # Public API — configuration queries
    # ------------------------------------------------------------------

    def list_models(self) -> dict:
        """List available models from configuration.

        Returns:
            Dict with "models" key containing list of model info dicts,
            matching the Gateway API ``ModelsListResponse`` schema.
        """
        token_usage_enabled = getattr(getattr(self._app_config, "token_usage", None), "enabled", False)
        if not isinstance(token_usage_enabled, bool):
            token_usage_enabled = False

        return {
            "models": [
                {
                    "name": model.name,
                    "model": getattr(model, "model", None),
                    "display_name": getattr(model, "display_name", None),
                    "description": getattr(model, "description", None),
                    "supports_thinking": getattr(model, "supports_thinking", False),
                    "supports_reasoning_effort": getattr(model, "supports_reasoning_effort", False),
                    "reasoning": reasoning_capabilities_payload(resolve_reasoning_contract(model)),
                }
                for model in self._app_config.models
            ],
            "token_usage": {"enabled": token_usage_enabled},
        }

    def list_skills(self, enabled_only: bool = False) -> dict:
        """List available skills.

        Args:
            enabled_only: If True, only return enabled skills.

        Returns:
            Dict with "skills" key containing list of skill info dicts,
            matching the Gateway API ``SkillsListResponse`` schema.
        """
        storage = get_or_new_user_skill_storage(get_effective_user_id(), app_config=self._app_config)
        return {
            "skills": [
                {
                    "name": s.name,
                    "description": s.description,
                    "license": s.license,
                    "category": s.category,
                    "enabled": s.enabled,
                }
                for s in storage.load_skills(enabled_only=enabled_only)
            ]
        }

    def _memory_scope_kwargs(self, manager) -> dict[str, str]:
        """Scope a memory management call to this client's named agent.

        A named client's graph stores and reads its memory in that agent's
        bucket: ``MemoryMiddleware`` and the memory tools both pass
        ``agent_name``. A management call that omits it targets the user's
        default bucket instead, so a fact written through the client is never
        injected back into the same client's conversations.

        A backend that accepts ``agent_name`` but ignores it would report
        success while editing the user's default bucket, so a named client
        refuses the call there instead of silently touching that data. The
        Gateway answers the same request with 501.
        """
        if self._agent_name is None:
            return {}
        if getattr(manager, "supports_agent_scoped_management", False) is not True:
            raise NotImplementedError(f"agent-scoped memory management not supported by memory backend {type(manager).__name__}")
        return {"agent_name": self._agent_name}

    def get_memory(self) -> dict:
        """Get current memory data.

        Returns:
            Memory data dict (see src/agents/memory/updater.py for structure).
        """
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.get_memory(user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))

    def export_memory(self) -> dict:
        """Export current memory data for backup or transfer."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.get_memory(user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))

    def import_memory(self, memory_data: dict) -> dict:
        """Import and persist full memory data."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.import_memory(memory_data, user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))

    def get_model(self, name: str) -> dict | None:
        """Get a specific model's configuration by name.

        Args:
            name: Model name.

        Returns:
            Model info dict matching the Gateway API ``ModelResponse``
            schema, or None if not found.
        """
        model = self._app_config.get_model_config(name)
        if model is None:
            return None
        return {
            "name": model.name,
            "model": getattr(model, "model", None),
            "display_name": getattr(model, "display_name", None),
            "description": getattr(model, "description", None),
            "supports_thinking": getattr(model, "supports_thinking", False),
            "supports_reasoning_effort": getattr(model, "supports_reasoning_effort", False),
            "reasoning": reasoning_capabilities_payload(resolve_reasoning_contract(model)),
        }

    # ------------------------------------------------------------------
    # Public API — MCP configuration
    # ------------------------------------------------------------------

    def get_mcp_config(self) -> dict:
        """Get MCP server configurations.

        Returns:
            Dict with "mcp_servers" key mapping server name to config,
            matching the Gateway API ``McpConfigResponse`` schema.
        """
        config = get_extensions_config()
        return {"mcp_servers": {name: server.model_dump() for name, server in config.mcp_servers.items()}}

    def update_mcp_config(self, mcp_servers: dict[str, dict]) -> dict:
        """Update MCP server configurations.

        Writes to extensions_config.json and reloads the cache.

        Args:
            mcp_servers: Dict mapping server name to config dict.
                Each value should contain keys like enabled, type, command, args, env, url, etc.

        Returns:
            Dict with "mcp_servers" key, matching the Gateway API
            ``McpConfigResponse`` schema.

        Raises:
            ValueError: If the resulting config would not load; nothing is written.
            OSError: If the config file cannot be written.
            RuntimeError: If the configuration was saved but local MCP reconciliation or
                teardown failed. The configuration may already have changed on disk, so
                callers must not assume the write failed and blindly retry.
        """
        from deerflow.mcp.cache import (
            fail_mcp_reconciliation,
            finish_mcp_reconciliation,
            prepare_mcp_reconciliation,
        )

        config_path = ExtensionsConfig.resolve_config_path()
        if config_path is None:
            raise FileNotFoundError("Cannot locate extensions_config.json. Set DEER_FLOW_EXTENSIONS_CONFIG_PATH or ensure it exists in the project root.")

        pending = None
        committed_failure = None
        reloaded = None
        with extensions_config_write_lock, extensions_config_file_lock(config_path):
            # The singleton is process-local, so re-read the shared file under
            # the cross-process lock before merging the replacement MCP map.
            # Read it raw so sibling keys keep their $VAR placeholders.
            previous_raw = read_raw_extensions_config(config_path)
            config_data = copy.deepcopy(previous_raw)
            config_data["mcpServers"] = copy.deepcopy(mcp_servers)
            config_data[LIFECYCLE_KEY] = plan_mcp_lifecycle(previous_raw, config_data)

            candidate = validate_raw_extensions_config(config_data)
            self._atomic_write_json(config_path, config_data)
            try:
                reloaded = reload_extensions_config()
                pending = prepare_mcp_reconciliation(candidate, config_path=config_path)
            except Exception as exc:
                # The file is already committed, so detach local state under the
                # cache condition here and finish teardown after the locks are
                # released; never report the write as a clean success.
                committed_failure = (fail_mcp_reconciliation(exc), exc)

        try:
            if committed_failure is not None:
                failed_pending, _failure = committed_failure
                finish_mcp_reconciliation(failed_pending)
            else:
                finish_mcp_reconciliation(pending)
        finally:
            # The config file is already committed, so an agent built from the
            # previous MCP tool set must not survive this call even when local
            # reconciliation or teardown raised.
            self.reset_agent()

        if committed_failure is not None:
            _failed_pending, failure = committed_failure
            raise RuntimeError("MCP configuration was saved, but local cache reconciliation failed; retry or restart DeerFlow before relying on the changed server.") from failure

        return {"mcp_servers": {name: server.model_dump() for name, server in reloaded.mcp_servers.items()}}

    # ------------------------------------------------------------------
    # Public API — skills management
    # ------------------------------------------------------------------

    def _invalidate_skill_caches_for_mutation(self, *, public: bool, user_id: str) -> bool:
        """Retire this process's skill prompt caches after a skill mutation.

        PUBLIC enablement lives in the shared ``extensions_config.json`` and
        affects every user, so changing it retires the whole prompt cache.
        CUSTOM and LEGACY enablement is per-user state, so only the caller's
        entries go.

        Returns whether the local caches were retired. A failure is logged and
        reported as ``False`` rather than raised: the mutation is already
        durable on disk, and the caller still publishes the shared reset. That
        publication then carries ``local_cache_invalidated=False`` so this
        process applies the reset on its next lookup instead of assuming it
        already refreshed itself.
        """
        try:
            from deerflow.agents.lead_agent.prompt import clear_skills_system_prompt_cache, invalidate_user_skill_cache

            if public:
                clear_skills_system_prompt_cache()
            else:
                invalidate_user_skill_cache(user_id)
        except Exception:
            logger.warning("Skill state changed, but local skill cache invalidation failed", exc_info=True)
            return False
        return True

    def _publish_skill_cache_reset(self, *, user_id: str | None, local_cache_invalidated: bool) -> None:
        """Notify peer Gateway processes sharing this config directory.

        The scope mirrors the local invalidation: ``user_id=None`` retires every
        user's caches (PUBLIC and whole-catalog changes), a user id retires that
        one user's custom-skill entries. Peers retire on their next skill lookup
        once they observe the marker, bounded by its poll interval.

        ``local_cache_invalidated=False`` tells the publisher to apply its own
        publication too; that is the recovery path when the local invalidation
        failed, and it keeps the publisher from serving a cache it believes it
        already refreshed.

        A deployment whose extensions config path does not resolve has no shared
        directory to publish into, so the change stays process-local. A failed
        publication is logged and swallowed: the skill state is already durable,
        so a marker that could not be written must not turn an applied mutation
        into an error. The stale window is bounded by the peers' next restart.
        """
        try:
            from deerflow.agents.lead_agent.prompt import publish_skills_cache_reset

            publish_skills_cache_reset(user_id=user_id, local_cache_invalidated=local_cache_invalidated)
        except Exception:
            logger.warning("Skill state changed, but the shared skill cache reset could not be published", exc_info=True)

    def get_skill(self, name: str) -> dict | None:
        """Get a specific skill by name.

        Args:
            name: Skill name.

        Returns:
            Skill info dict, or None if not found.
        """
        storage = get_or_new_user_skill_storage(get_effective_user_id(), app_config=self._app_config)
        skill = next((s for s in storage.load_skills(enabled_only=False) if s.name == name), None)
        if skill is None:
            return None
        return {
            "name": skill.name,
            "description": skill.description,
            "license": skill.license,
            "category": skill.category,
            "enabled": skill.enabled,
        }

    def update_skill(self, name: str, *, enabled: bool) -> dict:
        """Update a skill's enabled status.

        Args:
            name: Skill name.
            enabled: New enabled status.

        Returns:
            Updated skill info dict.

        Raises:
            ValueError: If the skill is not found, or extensions_config.json
                is invalid (nothing is written).
            OSError: If the config file cannot be written.
        """
        user_id = get_effective_user_id()
        storage = get_or_new_user_skill_storage(user_id, app_config=self._app_config)
        skills = storage.load_skills(enabled_only=False)
        skill = next((s for s in skills if s.name == name), None)
        if skill is None:
            raise ValueError(f"Skill '{name}' not found")

        # PUBLIC skills → global extensions_config.json (shared state).
        # CUSTOM / LEGACY skills → per-user _skill_states.json (isolated state).
        from deerflow.skills.types import SkillCategory

        if skill.category == SkillCategory.PUBLIC:
            config_path = ExtensionsConfig.resolve_config_path()
            if config_path is None:
                raise FileNotFoundError("Cannot locate extensions_config.json. Set DEER_FLOW_EXTENSIONS_CONFIG_PATH or ensure it exists in the project root.")

            from deerflow.skills.mutations.guard import managed_global_state_write
            from deerflow.skills.projection import skill_projection_mutation

            removal_names = (name,) if not enabled else ()
            with managed_global_state_write(storage, name), skill_projection_mutation(storage, "public", remove_names=removal_names):
                with extensions_config_write_lock, extensions_config_file_lock(config_path):
                    # The projection lock is cross-process, but the singleton
                    # cache is not. Reload raw from disk under the config lock.
                    self._write_skill_enabled_state(config_path, name, enabled)
        else:
            # CUSTOM / LEGACY: write per-user state
            from deerflow.skills.storage.user_scoped_skill_storage import UserScopedSkillStorage

            if isinstance(storage, UserScopedSkillStorage):
                storage.set_skill_enabled_state(name, enabled)
            else:
                # Fallback for non-user-scoped storage (unlikely in practice)
                from deerflow.skills.mutations.guard import managed_global_state_write

                config_path = ExtensionsConfig.resolve_config_path()
                if config_path is None:
                    raise FileNotFoundError("Cannot locate extensions_config.json. Set DEER_FLOW_EXTENSIONS_CONFIG_PATH or ensure it exists in the project root.")
                with managed_global_state_write(storage, name), extensions_config_write_lock, extensions_config_file_lock(config_path):
                    self._write_skill_enabled_state(config_path, name, enabled)

        # Invalidate the prompt cache for this caller (and for all users if
        # the changed skill is PUBLIC, since PUBLIC state is shared). Mirrors
        # what ``routers/skills.py::update_skill`` does — without this the
        # cached enabled-state would stay stale until process restart. See
        # review feedback on PR #3889.
        #
        # The same scope then goes out to the peer Gateway processes on the
        # shared config directory: the Gateway route publishes that reset
        # marker, and an embedded-SDK toggle that skipped it left peers serving
        # the previous enablement. See issue #9283.
        category_value = skill.category.value if hasattr(skill.category, "value") else skill.category
        is_public = category_value == SkillCategory.PUBLIC.value
        local_cache_invalidated = self._invalidate_skill_caches_for_mutation(public=is_public, user_id=user_id)

        self.reset_agent()

        self._publish_skill_cache_reset(
            user_id=None if is_public else user_id,
            local_cache_invalidated=local_cache_invalidated,
        )

        updated = next((s for s in storage.load_skills(enabled_only=False) if s.name == name), None)
        if updated is None:
            raise RuntimeError(f"Skill '{name}' disappeared after update")
        return {
            "name": updated.name,
            "description": updated.description,
            "license": updated.license,
            "category": updated.category,
            "enabled": updated.enabled,
        }

    def install_skill(self, skill_path: str | Path) -> dict:
        """Install a skill from a .skill archive (ZIP).

        Args:
            skill_path: Path to the .skill file.

        Returns:
            Dict with success, skill_name, message.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If the file is invalid.
        """
        user_id = get_effective_user_id()
        result = get_or_new_user_skill_storage(user_id, app_config=self._app_config).install_skill_from_archive(skill_path)
        if not result.get("success"):
            return result

        # The archive is already installed. A local cache failure must not
        # prevent the graph reset or the notification to other processes: an
        # installed archive is user-scoped state, so the reset retires only this
        # user's entries and the fail-open local result feeds the publication.
        local_cache_invalidated = self._invalidate_skill_caches_for_mutation(public=False, user_id=user_id)
        self.reset_agent()

        self._publish_skill_cache_reset(user_id=user_id, local_cache_invalidated=local_cache_invalidated)
        return result

    # ------------------------------------------------------------------
    # Public API — memory management
    # ------------------------------------------------------------------

    def reload_memory(self) -> dict:
        """Reload memory data from file, forcing cache invalidation.

        Returns:
            The reloaded memory data dict.

        Backends without a reload concept (e.g. noop) fall back to
        ``get_memory``; a backend that exposes neither (a minimal ``add`` +
        ``get_context`` backend) raises ``NotImplementedError`` so the caller
        sees a clean unsupported-op error instead of an uncaught propagation.
        """
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        user_id = get_effective_user_id()
        # Resolved before the fallback below: an unsupported agent scope must
        # not be mistaken for "no reload concept" and retried as a user-wide read.
        scope_kwargs = self._memory_scope_kwargs(manager)
        try:
            return manager.reload_memory(user_id=user_id, **scope_kwargs)
        except NotImplementedError:
            pass  # no reload concept; fall back to current memory below
        try:
            return manager.get_memory(user_id=user_id, **scope_kwargs)
        except NotImplementedError:
            raise NotImplementedError(f"reload_memory not supported by memory backend {type(manager).__name__}: implements neither reload_memory nor get_memory") from None

    def clear_memory(self) -> dict:
        """Clear all persisted memory data."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.clear_memory(user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))

    def create_memory_fact(self, content: str, category: str = "context", confidence: float = 0.5) -> dict:
        """Create a single fact manually."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        memory_data, fact_id = manager.create_fact(content=content, category=category, confidence=confidence, user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))
        if fact_id is None:
            raise ValueError("Fact was not stored because the configured memory.max_facts capacity policy evicted it")
        return memory_data

    def delete_memory_fact(self, fact_id: str) -> dict:
        """Delete a single fact from memory by fact id."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.delete_fact(fact_id, user_id=get_effective_user_id(), **self._memory_scope_kwargs(manager))

    def update_memory_fact(
        self,
        fact_id: str,
        content: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
    ) -> dict:
        """Update a single fact manually, preserving omitted fields."""
        from deerflow.agents.memory import get_memory_manager

        manager = get_memory_manager()
        return manager.update_fact(
            fact_id=fact_id,
            content=content,
            category=category,
            confidence=confidence,
            user_id=get_effective_user_id(),
            **self._memory_scope_kwargs(manager),
        )

    def confirm_memory_fact(
        self,
        fact_id: str,
        *,
        expected_revision: int | None = None,
        expected_content: str | None = None,
    ) -> dict:
        """Record an explicit human confirmation of a saved memory fact.

        ``expected_revision`` and ``expected_content`` are optional so existing
        embedded callers keep the previous ID-only contract. When supplied, a
        mismatch with the stored fact is a conflict and the fact is unchanged.
        """
        from deerflow.agents.memory import get_memory_manager
        from deerflow.agents.memory.manager import confirm_expectation_kwargs

        manager = get_memory_manager()
        return manager.confirm_fact(
            fact_id,
            user_id=get_effective_user_id(),
            **self._memory_scope_kwargs(manager),
            **confirm_expectation_kwargs(
                manager.confirm_fact,
                expected_revision=expected_revision,
                expected_content=expected_content,
            ),
        )

    def get_memory_config(self) -> dict:
        """Get memory system configuration.

        Returns:
            Memory config dict.
        """
        from deerflow.config.memory_config import get_memory_config

        config = get_memory_config()
        return {
            "enabled": config.enabled,
            "mode": config.mode,
            "injection_enabled": config.injection_enabled,
            "shutdown_flush_timeout_seconds": config.shutdown_flush_timeout_seconds,
            "manager_class": config.manager_class,
            "backend_config": config.backend_config,
        }

    def get_memory_status(self) -> dict:
        """Get memory status: config + current data.

        Returns:
            Dict with "config" and "data" keys.
        """
        return {
            "config": self.get_memory_config(),
            "data": self.get_memory(),
        }

    # ------------------------------------------------------------------
    # Public API — file uploads
    # ------------------------------------------------------------------

    def upload_files(self, thread_id: str, files: list[str | Path]) -> dict:
        """Upload local files into a thread's uploads directory.

        For PDF, Excel, PowerPoint (.pptx), and Word (.docx) files, they are also converted to Markdown.

        The uploads directory is writable from inside the sandbox, so neither
        the upload nor its Markdown companion is ever written through an
        existing symlink. As in the Gateway, a file whose destination name is
        a symlink or other non-regular file is skipped and listed in
        ``skipped_files``; a companion with such a name is left out.

        Args:
            thread_id: Target thread ID.
            files: List of local file paths to upload.

        Returns:
            Dict with success, files, message, skipped_files — matching the
            Gateway API ``UploadResponse`` schema.

        Raises:
            FileNotFoundError: If any file does not exist.
            ValueError: If any supplied path exists but is not a regular file,
                or its filename is unsafe or reserved for upload staging.
        """
        validate_thread_id(thread_id)
        from deerflow.projects.documents import auto_convert_documents_enabled
        from deerflow.uploads.companions import invalidate_overwritten_upload, register_companion
        from deerflow.utils.atomic_write import cleanup_failed_atomic_write
        from deerflow.utils.file_conversion import CONVERTIBLE_EXTENSIONS, convert_file_to_markdown, is_convertible_suffix

        def converts(suffix: str) -> bool:
            # DeerFlow's own formats are converted here as before. A converter an
            # extension registered is a third-party parser, so it runs only when the
            # operator opted in with uploads.auto_convert_documents, as in the Gateway.
            if suffix.lower() in CONVERTIBLE_EXTENSIONS:
                return True
            return is_convertible_suffix(suffix) and auto_convert_documents_enabled(self._app_config)

        # Validate all files upfront to avoid partial uploads.
        validated_files = []
        has_convertible_file = False
        for f in files:
            p = Path(f)
            if not p.exists():
                raise FileNotFoundError(f"File not found: {f}")
            if not p.is_file():
                raise ValueError(f"Path is not a file: {f}")
            validated_files.append((p, normalize_filename(p.name)))
            if not has_convertible_file and converts(p.suffix):
                has_convertible_file = True

        uploads_dir = ensure_uploads_dir(thread_id)
        with os.scandir(uploads_dir) as entries:
            seen_names = {entry.name for entry in entries}
        # Reserve all originals before their Markdown companions, including names from earlier requests.
        existing_folded = {name.casefold() for name in seen_names}
        resolved_files = [(p, claim_unique_filename(seed, seen_names), seed) for p, seed in validated_files]
        uploaded_files: list[dict] = []
        skipped_files: list[str] = []

        conversion_pool = None
        if has_convertible_file:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                conversion_pool = None
            else:
                import concurrent.futures

                # Reuse one worker when already inside an event loop to avoid
                # creating a new ThreadPoolExecutor per converted file.
                conversion_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

        def _convert_in_thread(path: Path, output_path: Path | None = None):
            return asyncio.run(convert_file_to_markdown(path, output_path=output_path))

        conversion_sources = None
        capture_names: set[str] = set()
        try:
            for src_path, dest_name, claim_seed in resolved_files:
                try:
                    conversion_source = None
                    if converts(src_path.suffix):
                        if conversion_sources is None:
                            conversion_sources = tempfile.TemporaryDirectory(prefix="deerflow-upload-source-", ignore_cleanup_errors=True)
                        conversion_source = Path(conversion_sources.name) / claim_unique_filename(claim_seed, capture_names)
                    if claim_seed.casefold() in existing_folded:
                        dest = copy_upload_file_no_symlink(uploads_dir, claim_seed, src_path, snapshot_path=conversion_source, reservation=(dest_name, seen_names))
                    else:
                        dest = publish_upload_copy(uploads_dir, dest_name, src_path, claim_seed=claim_seed, seen_names=seen_names, snapshot_path=conversion_source)
                except UnsafeUploadPathError:
                    if conversion_source is not None:
                        # Skipping one unsafe file must survive a failed discard,
                        # or a locked temp turns the skip into a batch failure.
                        cleanup_failed_atomic_write(conversion_source)
                    logger.warning("Skipping upload with unsafe destination: %s", claim_seed)
                    skipped_files.append(claim_seed)
                    continue
                invalidate_overwritten_upload(dest)
                # Same-name collisions land under the next free ``_N`` suffix;
                # report the name the bytes actually landed under, never the
                # requested one (issue #3750).
                resolved_name = dest.name

                info: dict[str, Any] = {
                    "filename": resolved_name,
                    "size": dest.stat().st_size,
                    "path": str(dest),
                    "virtual_path": upload_virtual_path(resolved_name),
                    "artifact_url": upload_artifact_url(thread_id, resolved_name),
                }
                if resolved_name != src_path.name:
                    info["original_filename"] = src_path.name

                if converts(src_path.suffix):
                    # Reserve companion .md name before convert so two stems
                    # that collapse to the same .md (or a prior .md upload)
                    # cannot silently overwrite each other.
                    provisional_md_name = Path(resolved_name).with_suffix(".md").name
                    unique_md_name = claim_unique_filename(provisional_md_name, seen_names)
                    try:
                        # Convert the same private capture used to publish the
                        # original. Neither an external source edit nor a sandbox
                        # replacing the uploaded path can change these input bytes.
                        with tempfile.TemporaryDirectory() as md_dir:
                            md_output = Path(md_dir) / unique_md_name
                            if conversion_pool is not None:
                                converted = conversion_pool.submit(_convert_in_thread, conversion_source, md_output).result()
                            else:
                                converted = asyncio.run(convert_file_to_markdown(conversion_source, output_path=md_output))
                            md_path = None
                            if converted is not None:
                                # copy, not write_bytes: the companion keeps the
                                # converter's permissions, so a sandbox running as
                                # another uid can still read it.
                                # Existing Markdown may be user-authored or owned
                                # by another document from an earlier upload call.
                                md_path = publish_upload_copy(uploads_dir, unique_md_name, converted, claim_seed=provisional_md_name, seen_names=seen_names)
                                unique_md_name = md_path.name
                    except UnsafeUploadPathError:
                        logger.warning("Skipping markdown companion with unsafe destination: %s", unique_md_name)
                        md_path = None
                    except Exception:
                        logger.warning(
                            "Failed to convert %s to markdown",
                            src_path.name,
                            exc_info=True,
                        )
                        md_path = None

                    if md_path is not None:
                        register_companion(dest, md_path)
                        info["markdown_file"] = md_path.name
                        info["markdown_path"] = str(uploads_dir / md_path.name)
                        info["markdown_virtual_path"] = upload_virtual_path(md_path.name)
                        info["markdown_artifact_url"] = upload_artifact_url(thread_id, md_path.name)
                    else:
                        # No companion was written, so release the claim;
                        # holding it would rename a later same-stem upload
                        # against a name this request never filled.
                        seen_names.discard(unique_md_name)

                if conversion_source is not None:
                    # The upload already succeeded; a capture we cannot discard
                    # must not replace that result or drop the later files.
                    cleanup_failed_atomic_write(conversion_source)
                uploaded_files.append(info)
        finally:
            if conversion_pool is not None:
                conversion_pool.shutdown(wait=True)
            if conversion_sources is not None:
                # ignore_cleanup_errors keeps a locked capture from turning a
                # decided batch outcome into a cleanup error.
                conversion_sources.cleanup()

        message = f"Successfully uploaded {len(uploaded_files)} file(s)"
        if skipped_files:
            message += f"; skipped {len(skipped_files)} unsafe file(s)"

        return {
            "success": not skipped_files,
            "files": uploaded_files,
            "message": message,
            "skipped_files": skipped_files,
        }

    def list_uploads(self, thread_id: str) -> dict:
        """List files in a thread's uploads directory.

        Args:
            thread_id: Thread ID.

        Returns:
            Dict with "files" and "count" keys, matching the Gateway API
            ``list_uploaded_files`` response.
        """
        validate_thread_id(thread_id)
        uploads_dir = get_uploads_dir(thread_id)
        result = list_files_in_dir(uploads_dir)
        return enrich_file_listing(result, thread_id)

    def delete_upload(self, thread_id: str, filename: str) -> dict:
        """Delete a file from a thread's uploads directory.

        Args:
            thread_id: Thread ID.
            filename: Filename to delete.

        Returns:
            Dict with success and message, matching the Gateway API
            ``delete_uploaded_file`` response.

        Raises:
            FileNotFoundError: If the file does not exist.
            PermissionError: If path traversal is detected.
        """
        validate_thread_id(thread_id)

        uploads_dir = get_uploads_dir(thread_id)
        return delete_file_safe(uploads_dir, filename)

    # ------------------------------------------------------------------
    # Public API — artifacts
    # ------------------------------------------------------------------

    def get_artifact(self, thread_id: str, path: str) -> tuple[bytes, str]:
        """Read an artifact file produced by the agent.

        Args:
            thread_id: Thread ID.
            path: Virtual path (e.g. "mnt/user-data/outputs/file.txt").

        Returns:
            Tuple of (file_bytes, mime_type).

        Raises:
            FileNotFoundError: If the artifact does not exist.
            ValueError: If the path is invalid.
        """
        validate_thread_id(thread_id)
        try:
            actual = get_paths().resolve_virtual_path(thread_id, path, user_id=get_effective_user_id())
        except ValueError as exc:
            if "traversal" in str(exc):
                from deerflow.uploads.manager import PathTraversalError

                raise PathTraversalError("Path traversal detected") from exc
            raise
        if not actual.exists():
            raise FileNotFoundError(f"Artifact not found: {path}")
        if not actual.is_file():
            raise ValueError(f"Path is not a file: {path}")

        mime_type, _ = mimetypes.guess_type(actual)
        return actual.read_bytes(), mime_type or "application/octet-stream"
