import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter, ValidationInfo, field_validator, model_validator

from deerflow.config._boolean_guards import reject_boolean
from deerflow.config.acp_config import ACPAgentConfig
from deerflow.config.agent_storage_config import AgentStorageConfig
from deerflow.config.agents_api_config import AgentsApiConfig, load_agents_api_config_from_dict
from deerflow.config.auth_config import AuthAppConfig
from deerflow.config.authorization_config import AuthorizationConfig, load_authorization_config_from_dict
from deerflow.config.blob_storage_config import BlobStorageConfig, load_blob_storage_config_from_dict
from deerflow.config.channel_connections_config import ChannelConnectionsConfig
from deerflow.config.checkpointer_config import CheckpointerConfig, inherit_sqlite_synchronous, load_checkpointer_config_from_dict
from deerflow.config.computer_use_config import ComputerUseConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.dedupe_storage_config import DedupeStorageConfig
from deerflow.config.deployment_config import DeploymentConfig
from deerflow.config.extensions_config import ExtensionsConfig, get_extensions_config
from deerflow.config.file_signature import ConfigSignature as _ConfigSignature
from deerflow.config.file_signature import get_config_signature as _get_config_signature
from deerflow.config.file_signature import read_config_with_signature as _read_config_with_signature
from deerflow.config.guardrails_config import GuardrailsConfig, load_guardrails_config_from_dict
from deerflow.config.harness_guard_config import HarnessGuardConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig
from deerflow.config.input_polish_config import InputPolishConfig
from deerflow.config.knowledge_base_config import KnowledgeBaseConfig
from deerflow.config.lead_agent_config import LeadAgentConfig
from deerflow.config.loop_detection_config import LoopDetectionConfig
from deerflow.config.mcp_agent_auth_config import BindingId, McpAgentCredentialBinding
from deerflow.config.mcp_tasks_config import McpTasksConfig
from deerflow.config.memory_config import MemoryConfig, load_memory_config_from_dict
from deerflow.config.model_config import ModelConfig
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.config.projects_config import ProjectsConfig
from deerflow.config.prompt_overlay import PromptOverlay
from deerflow.config.read_before_write_config import ReadBeforeWriteConfig
from deerflow.config.reload_boundary import format_field_description
from deerflow.config.run_events_config import RunEventsConfig
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.config.runtime_paths import existing_project_file
from deerflow.config.safety_finish_reason_config import SafetyFinishReasonConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.scheduler_config import SchedulerConfig
from deerflow.config.skill_evolution_config import SkillEvolutionConfig
from deerflow.config.skill_scan_config import SkillScanConfig
from deerflow.config.skills_config import SkillsConfig
from deerflow.config.stream_bridge_config import StreamBridgeConfig, load_stream_bridge_config_from_dict
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.config.subagents_config import SubagentsAppConfig, load_subagents_config_from_dict
from deerflow.config.suggestions_config import SuggestionsConfig
from deerflow.config.summarization_config import SummarizationConfig, load_summarization_config_from_dict
from deerflow.config.task_continuity_config import TaskContinuityConfig
from deerflow.config.title_config import TitleConfig, load_title_config_from_dict
from deerflow.config.token_budget_config import TokenBudgetConfig
from deerflow.config.token_usage_config import TokenUsageConfig
from deerflow.config.tool_artifact_config import ToolArtifactConfig
from deerflow.config.tool_config import ToolConfig, ToolGroupConfig
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.config.tool_progress_config import ToolProgressConfig
from deerflow.config.tool_search_config import ToolSearchConfig, load_tool_search_config_from_dict
from deerflow.config.typesafe_config import TypeSafeConfig, load_typesafe_config_from_dict
from deerflow.config.verification_config import VerificationConfig
from deerflow.config.voice_input_config import VoiceInputConfig
from deerflow.env import load_selected_env_file
from deerflow.extensions.loader import ExtensionSpec

if not load_selected_env_file():
    load_dotenv()

logger = logging.getLogger(__name__)

_RECURSION_LIMIT_INT = TypeAdapter(int)


CONFIG_FILE_DATABASE_DEFAULTS = {
    "backend": "sqlite",
    "sqlite_dir": ".deer-flow/data",
}


class CircuitBreakerConfig(BaseModel):
    """Configuration for the LLM Circuit Breaker."""

    failure_threshold: int = Field(
        default=5,
        ge=1,
        description="Number of consecutive failures before tripping the circuit",
    )
    recovery_timeout_sec: int = Field(
        default=60,
        gt=0,
        description="Time in seconds before attempting to recover the circuit",
    )

    @field_validator("failure_threshold", "recovery_timeout_sec", mode="before")
    @classmethod
    def _reject_boolean_circuit_settings(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")


class LlmCallConfig(BaseModel):
    """Configuration for LLM call execution (concurrency / rate shaping).

    Distinct from :class:`CircuitBreakerConfig` (which handles a *failing*
    provider) and from :class:`ModelConfig` (which describes model endpoints):
    these knobs shape how many LLM calls run at once and how the retry/backoff
    loop behaves. Capping concurrency caps the *slope* of the request rate,
    which is what a provider burst-rate (``limit_burst_rate``) limit fires on.
    """

    max_concurrent_calls: int = Field(
        default=0,
        ge=0,
        description=(
            "Process-wide cap on concurrently in-flight LLM calls. 0 disables "
            "the cap (default, preserving existing behavior). Set to a positive "
            "int to smooth provider burst-rate (limit_burst_rate) spikes by "
            "bounding the request-rate slope at the morning peak. Per-process, "
            "not per-cluster: with GATEWAY_WORKERS > 1 the aggregate cap is "
            "effectively max_concurrent_calls * GATEWAY_WORKERS (and a "
            "multi-node rollout multiplies it further), so size the per-process "
            "value accordingly and pair it with an nginx limit_req at the ingress "
            "for a true cluster-wide slope cap. Startup-only: the cap is captured "
            "at the first LLM run and frozen for the process lifetime, so editing "
            "it in config.yaml takes effect only after a gateway restart (the "
            "other llm_call.* knobs remain hot-reloadable). Freezing avoids the "
            "downscale/config-freshness races a runtime-mutable cap would "
            "introduce on a process-wide, cross-loop limiter."
        ),
    )
    retry_max_attempts: int = Field(
        default=3,
        ge=1,
        description="Max LLM call attempts (1 = no retry) for retriable transient errors.",
    )
    retry_base_delay_ms: int = Field(
        default=1000,
        ge=0,
        description="Base (ms) for the decorrelated-jitter retry backoff; seeds the first retry delay.",
    )
    retry_cap_delay_ms: int = Field(
        default=8000,
        ge=0,
        description="Hard cap (ms) on any single retry backoff delay.",
    )
    burst_retry_base_delay_ms: int = Field(
        default=5000,
        ge=0,
        description=(
            "Base (ms) for the backoff when the provider returns a burst-rate "
            "(limit_burst_rate) 429. Higher than retry_base_delay_ms so the "
            "single burst retry lands after the throttle window subsides. "
            "Ignored when the provider sends Retry-After (honored verbatim)."
        ),
    )

    @field_validator(
        "max_concurrent_calls",
        "retry_max_attempts",
        "retry_base_delay_ms",
        "retry_cap_delay_ms",
        "burst_retry_base_delay_ms",
        mode="before",
    )
    @classmethod
    def _reject_boolean_llm_call_settings(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")


class LoggingEnhanceConfig(BaseModel):
    """Request trace logging enhancement settings.

    Trace ids are issued unconditionally (``TraceMiddleware`` for HTTP,
    ``ensure_trace_context`` elsewhere) and always returned in the
    ``X-Trace-Id`` response header. This block decides only whether log
    records carry that id, and in which format.
    """

    enabled: bool = Field(
        default=False,
        description="Print the request trace id into log records. Trace ids are always issued and always returned in the X-Trace-Id response header; this controls log output only.",
    )
    format: Literal["text", "json"] = Field(default="text", description="Enhanced log output format.")


class LoggingConfig(BaseModel):
    """Logging configuration."""

    enhance: LoggingEnhanceConfig = Field(default_factory=LoggingEnhanceConfig, description="Request trace correlation logging settings.")


def _legacy_config_candidates() -> tuple[Path, ...]:
    """Return source-tree config.yaml locations for monorepo compatibility."""
    backend_dir = Path(__file__).resolve().parents[4]
    repo_root = backend_dir.parent
    return (backend_dir / "config.yaml", repo_root / "config.yaml")


def logging_level_from_config(name: str | None) -> int:
    """Map ``config.yaml`` ``log_level`` string to a :mod:`logging` level constant."""
    mapping = logging.getLevelNamesMapping()
    return mapping.get((name or "info").strip().upper(), logging.INFO)


def apply_logging_level(name: str | None) -> None:
    """Resolve *name* to a logging level and apply it to the ``deerflow``/``app`` logger hierarchies.

    Only the ``deerflow`` and ``app`` logger levels are changed so that
    third-party library verbosity (e.g. uvicorn, sqlalchemy) is not
    affected. Root handler levels are lowered (never raised) so that
    messages from the configured loggers can propagate through without
    being filtered, while preserving handler thresholds that may be
    intentionally restrictive for third-party log output.
    """
    level = logging_level_from_config(name)
    for logger_name in ("deerflow", "app"):
        logging.getLogger(logger_name).setLevel(level)
    for handler in logging.root.handlers:
        if level < handler.level:
            handler.setLevel(level)


class AppConfig(BaseModel):
    """Config for the DeerFlow application"""

    lead_prompt_overlay: PromptOverlay = Field(default_factory=PromptOverlay, description="Operator-owned literal prepend/append around the assembled lead-agent system prompt")

    log_level: str = Field(
        default="info",
        description=format_field_description(
            "log_level",
            field_doc="Logging level for deerflow and app modules (debug/info/warning/error); third-party libraries are not affected.",
        ),
    )
    logging: LoggingConfig = Field(
        default_factory=LoggingConfig,
        description=format_field_description(
            "logging",
            field_doc="Structured logging settings: whether request trace ids appear in log records, and in which format.",
        ),
    )
    token_usage: TokenUsageConfig = Field(default_factory=TokenUsageConfig, description="Token usage tracking configuration")
    token_budget: TokenBudgetConfig = Field(default_factory=TokenBudgetConfig, description="Token Budget tracking and limits configuration.")
    plugins: list[ExtensionSpec] = Field(
        default_factory=list,
        description=format_field_description(
            "plugins",
            field_doc=(
                "Extension packages to load at startup, in order. Each entry names an install "
                "entry point as 'module.path:install' and carries its own private config block. "
                "Distinct from the `extensions` field above, which configures MCP servers, skills "
                "and config-declared middlewares and is backed by the HTTP-writable "
                "extensions_config.json."
            ),
        ),
    )
    recursion_limit: int = Field(
        default=100,
        ge=1,
        description=(
            "Fallback raw LangGraph super-step budget for Gateway runs when no lead_agent.max_turns budget applies "
            "(lead_agent.max_turns is null or the run uses a bare graph) and the request does not provide an explicit "
            "recursion_limit. LangGraph counts super-steps (graph node executions), not model/tool turns; one turn "
            "spends one node per middleware hook as well as the model and tools nodes. Capped by max_recursion_limit."
        ),
    )
    max_recursion_limit: int = Field(
        default=1000,
        ge=1,
        description=(
            "Hard server-side ceiling for raw recursion_limit values (the configured fallback and explicit request "
            "values). Values above this are clamped. It does not clamp the super-step budget resolved from "
            "lead_agent.max_turns, which is operator-owned configuration; a resolved budget above this ceiling logs "
            "a warning instead."
        ),
    )
    lead_agent: LeadAgentConfig = Field(
        default_factory=LeadAgentConfig,
        description=("Lead Agent run budget. max_turns is converted to LangGraph super-steps from the assembled middleware chain and is the default budget for Lead Agent runs unless the request supplies an explicit recursion_limit."),
    )

    @field_validator("recursion_limit", "max_recursion_limit", mode="before")
    @classmethod
    def _reject_boolean_recursion_limits(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")

    models: list[ModelConfig] = Field(default_factory=list, description="Available models")
    sandbox: SandboxConfig = Field(
        description=format_field_description(
            "sandbox",
            field_doc="Sandbox provider configuration (local filesystem or Docker-based aio sandbox).",
        ),
    )
    tools: list[ToolConfig] = Field(default_factory=list, description="Available tools")
    tool_groups: list[ToolGroupConfig] = Field(default_factory=list, description="Available tool groups")
    skills: SkillsConfig = Field(default_factory=SkillsConfig, description="Skills configuration")
    skill_scan: SkillScanConfig = Field(default_factory=SkillScanConfig, description="Native deterministic skill safety scanning configuration")
    skill_evolution: SkillEvolutionConfig = Field(default_factory=SkillEvolutionConfig, description="Agent-managed skill evolution configuration")
    extensions: ExtensionsConfig = Field(default_factory=ExtensionsConfig, description="Extensions configuration (MCP servers and skills state)")
    mcp_agent_auth: dict[BindingId, McpAgentCredentialBinding] = Field(default_factory=dict, description="Administrator-granted MCP agent credentials, checked on each call")

    @field_validator("mcp_agent_auth")
    @classmethod
    def _unique_mcp_agent_grants(cls, bindings: dict[str, McpAgentCredentialBinding]) -> dict[str, McpAgentCredentialBinding]:
        subjects: set[tuple[str, str, str]] = set()
        for binding in bindings.values():
            if not binding.enabled:
                continue
            for owner in binding.owners:
                subject = (binding.server, binding.agent, owner)
                if subject in subjects:
                    raise ValueError("MCP agent bindings overlap for the same server, agent and owner")
                subjects.add(subject)
        return bindings

    tool_output: ToolOutputConfig = Field(default_factory=ToolOutputConfig, description="Tool output budget protection configuration")
    tool_artifacts: ToolArtifactConfig = Field(default_factory=ToolArtifactConfig, description="Tool-artifact handle registry configuration (issue #4676)")
    tool_search: ToolSearchConfig = Field(default_factory=ToolSearchConfig, description="Tool search / deferred loading configuration")
    title: TitleConfig = Field(default_factory=TitleConfig, description="Automatic title generation configuration")
    summarization: SummarizationConfig = Field(default_factory=SummarizationConfig, description="Conversation summarization configuration")
    task_continuity: TaskContinuityConfig = Field(default_factory=TaskContinuityConfig, description="Thread-local notes and compacted-source recall")
    memory: MemoryConfig = Field(default_factory=MemoryConfig, description="Memory subsystem configuration")
    blob_storage: BlobStorageConfig = Field(default_factory=BlobStorageConfig, description="Content-addressed blob store configuration")
    knowledge_base: KnowledgeBaseConfig = Field(
        default_factory=KnowledgeBaseConfig,
        description="Provider-agnostic knowledge capability and custom-agent scope-selection configuration",
    )
    agents_api: AgentsApiConfig = Field(default_factory=AgentsApiConfig, description="Custom-agent management API configuration")
    acp_agents: dict[str, ACPAgentConfig] = Field(default_factory=dict, description="ACP-compatible agent configuration")
    subagents: SubagentsAppConfig = Field(default_factory=SubagentsAppConfig, description="Subagent runtime configuration")
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig, description="Guardrail middleware configuration")
    typesafe: TypeSafeConfig = Field(
        default_factory=TypeSafeConfig,
        description="Defaults shared by every TypeSafe (Jev) consumer: connection, model and timeouts. Each consumer overrides what it needs in its own config.",
    )
    authorization: AuthorizationConfig = Field(default_factory=AuthorizationConfig, description="Fine-grained resource authorization configuration (RBAC and beyond)")
    input_polish: InputPolishConfig = Field(default_factory=InputPolishConfig, description="Pre-send input polishing configuration.")
    voice_input: VoiceInputConfig | None = Field(default=None, description="Optional composer transcription service. Omit to hide voice input.")
    suggestions: SuggestionsConfig = Field(default_factory=SuggestionsConfig, description="Follow-up suggestions configuration.")
    sidebar_run_status: bool = Field(default=False, strict=True, description="Show live and finished run status in the workspace sidebar.")
    circuit_breaker: CircuitBreakerConfig = Field(default_factory=CircuitBreakerConfig, description="LLM circuit breaker configuration")
    llm_call: LlmCallConfig = Field(default_factory=LlmCallConfig, description="LLM call execution configuration (concurrency / rate shaping)")
    channel_connections: ChannelConnectionsConfig = Field(
        default_factory=ChannelConnectionsConfig,
        description=format_field_description(
            "channel_connections",
            field_doc="User-facing IM channel connection configuration.",
        ),
    )
    loop_detection: LoopDetectionConfig = Field(default_factory=LoopDetectionConfig, description="Loop detection middleware configuration")
    tool_progress: ToolProgressConfig = Field(default_factory=ToolProgressConfig, description="Tool progress state machine middleware configuration")
    verification: VerificationConfig = Field(default_factory=VerificationConfig, description="Subagent result verification (receipts, checklist, judge)")
    hitl_approval: HitlApprovalConfig = Field(default_factory=HitlApprovalConfig, description="Human-in-the-loop approval for high-risk tool calls")
    computer_use: ComputerUseConfig = Field(default_factory=ComputerUseConfig, description="Optional per-thread Computer Use sidecar (disabled by default)")
    read_before_write: ReadBeforeWriteConfig = Field(default_factory=ReadBeforeWriteConfig, description="Read-before-write file gate middleware configuration")
    harness_guard: HarnessGuardConfig = Field(default_factory=HarnessGuardConfig, description="HarnessGuard tool-loop interceptor middleware configuration")
    projects: ProjectsConfig = Field(default_factory=ProjectsConfig, description="User projects configuration (instructions injection, shelf index, trash retention)")
    pii_redaction: PiiRedactionConfig = Field(default_factory=PiiRedactionConfig, description="PII redaction middleware configuration (issue #3190)")
    safety_finish_reason: SafetyFinishReasonConfig = Field(default_factory=SafetyFinishReasonConfig, description="Provider safety-filter finish_reason interception middleware configuration")
    auth: AuthAppConfig = Field(default_factory=AuthAppConfig, description="Authentication configuration (local + OIDC SSO)")
    # Validation errors are logged at startup and on reload. Resolved inputs can contain secrets.
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)
    database: DatabaseConfig = Field(
        default_factory=DatabaseConfig,
        description=format_field_description(
            "database",
            field_doc="Unified database backend for run/feedback metadata (memory, sqlite, or postgres).",
        ),
    )
    run_events: RunEventsConfig = Field(
        default_factory=RunEventsConfig,
        description=format_field_description(
            "run_events",
            field_doc="Run-event store backend (db by default for chat history and traces, memory for development, jsonl for single-node file storage).",
        ),
    )
    agent_storage: AgentStorageConfig = Field(
        default_factory=AgentStorageConfig,
        description=format_field_description(
            "agent_storage",
            field_doc="Custom-agent and managed-subagent definition storage backend ('file' for on-disk layouts, 'db' to share definitions across nodes via SQL).",
        ),
    )
    scheduler: SchedulerConfig = Field(
        default_factory=SchedulerConfig,
        description=format_field_description(
            "scheduler",
            field_doc="Scheduled task runtime configuration (background poller for one-time, cron, and interval agent runs).",
        ),
    )
    mcp_tasks: McpTasksConfig = Field(
        default_factory=McpTasksConfig,
        description=format_field_description(
            "mcp_tasks",
            field_doc="Long-running MCP task persistence and background polling runtime.",
        ),
    )
    subagent_runtime: SubagentRuntimeConfig = Field(
        default_factory=SubagentRuntimeConfig,
        description=format_field_description(
            "subagent_runtime",
            field_doc="Process-local admission and execution capacity shared by ordinary and batch subagents.",
        ),
    )
    subagent_batches: SubagentBatchesConfig = Field(
        default_factory=SubagentBatchesConfig,
        description=format_field_description(
            "subagent_batches",
            field_doc="Durable native-subagent batch scheduling, lease, and recovery configuration.",
        ),
    )
    checkpointer: CheckpointerConfig | None = Field(
        default=None,
        description=format_field_description(
            "checkpointer",
            field_doc="LangGraph state-persistence checkpointer configuration.",
        ),
    )
    stream_bridge: StreamBridgeConfig | None = Field(
        default=None,
        description=format_field_description(
            "stream_bridge",
            field_doc="Stream bridge connecting agent workers to SSE endpoints.",
        ),
    )
    deployment: DeploymentConfig = Field(
        default_factory=DeploymentConfig,
        description=format_field_description(
            "deployment",
            field_doc="Deployment topology declaration: whether more than one Gateway instance shares this database (drives the multi-process startup safety gate).",
        ),
    )
    run_ownership: RunOwnershipConfig = Field(
        default_factory=RunOwnershipConfig,
        description=format_field_description(
            "run_ownership",
            field_doc="Run ownership and lease configuration for multi-worker deployments.",
        ),
    )
    dedupe_storage: DedupeStorageConfig = Field(
        default_factory=DedupeStorageConfig,
        description=format_field_description(
            "dedupe_storage",
            field_doc="Inbound webhook dedupe storage backend (memory / postgres / auto) for cross-pod redelivery dedup. See issue #4120.",
        ),
    )

    # Name -> config lookup tables, (re)built after validation by
    # ``_build_name_indexes``. They make ``get_model_config`` / ``get_tool_config``
    # / ``get_tool_group_config`` O(1) instead of an O(n) ``next(...)`` scan per
    # call. Private attrs are excluded from serialization.
    _managed_model_names: set[str] = PrivateAttr(default_factory=set)
    _models_by_name: dict[str, ModelConfig] = PrivateAttr(default_factory=dict)
    _tools_by_name: dict[str, ToolConfig] = PrivateAttr(default_factory=dict)
    _tool_groups_by_name: dict[str, ToolGroupConfig] = PrivateAttr(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _drop_null_config_sections(cls, data: Any) -> Any:
        """Treat a present-but-null config section as absent so its default applies.

        Commenting out every entry under a top-level YAML key — e.g. ``models:``
        (a list) or ``memory:`` (an object), with only comments beneath it as
        shipped throughout ``config.example.yaml`` — makes PyYAML parse the value
        as ``None``. Without this, the documented ``cp config.example.yaml
        config.yaml`` first-run flow crashes with an opaque ``Input should be a
        valid list`` / ``valid dictionary`` pydantic error for that section.

        Dropping the ``None`` lets each field fall back to its default: list
        sections become ``[]`` via ``default_factory=list`` and object sections
        get their default config. This generalizes the earlier list-only
        handling to every section that defines a default. The ``database``
        section is independent and still owned by ``_apply_database_defaults``
        (in ``from_file``), which applies concrete defaults beyond null-coercion.
        Required sections without a default (``sandbox``) intentionally still
        error when null — there is nothing to fall back to.
        """
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data

    @classmethod
    def resolve_config_path(cls, config_path: str | None = None) -> Path:
        """Resolve the config file path.

        Priority:
        1. If provided `config_path` argument, use it.
        2. If provided `DEER_FLOW_CONFIG_PATH` environment variable, use it.
        3. Otherwise, search the caller project root.
        4. Finally, search legacy backend/repository-root defaults for monorepo compatibility.
        """
        if config_path:
            path = Path(config_path)
            if not Path.exists(path):
                raise FileNotFoundError(f"Config file specified by param `config_path` not found at {path}")
            return path
        elif os.getenv("DEER_FLOW_CONFIG_PATH"):
            path = Path(os.getenv("DEER_FLOW_CONFIG_PATH"))
            if not Path.exists(path):
                raise FileNotFoundError(f"Config file specified by environment variable `DEER_FLOW_CONFIG_PATH` not found at {path}")
            return path
        else:
            project_config = existing_project_file(("config.yaml",))
            if project_config is not None:
                return project_config

            for path in _legacy_config_candidates():
                if path.exists():
                    return path
            raise FileNotFoundError("`config.yaml` file not found in the project root or legacy backend/repository root locations")

    @classmethod
    def from_file(cls, config_path: str | None = None) -> Self:
        """Load config from YAML file.

        See `resolve_config_path` for more details.

        Args:
            config_path: Path to the config file.

        Returns:
            AppConfig: The loaded config.
        """
        resolved_path = cls.resolve_config_path(config_path)
        with open(resolved_path, encoding="utf-8") as f:
            return cls._from_yaml_text(f.read(), resolved_path)

    @classmethod
    def _from_yaml_text(
        cls,
        text: str,
        resolved_path: Path,
        extensions: ExtensionsConfig | None = None,
        *,
        apply_singletons: bool = True,
    ) -> Self:
        """Build the config from already-read YAML *text* of *resolved_path*.

        Split out of :meth:`from_file` so the process-wide cache can parse the
        exact bytes it signed (see ``_load_and_cache_app_config``) instead of
        reading the file a second time. *extensions* is the already-loaded
        ``extensions_config.json`` to merge; when omitted the file is read.
        """
        config_data = yaml.safe_load(text) or {}

        # Check config version before processing
        cls._check_config_version(config_data, resolved_path)

        # Decide the legacy budget fallback on the raw values: it shares its
        # normalization with the upgrade script, which never sees resolved ones.
        cls._apply_legacy_lead_agent_budget_defaults(config_data)

        config_data = cls.resolve_env_variables(config_data)
        cls._apply_database_defaults(config_data)

        # Load circuit_breaker config if present
        if "circuit_breaker" in config_data:
            config_data["circuit_breaker"] = config_data["circuit_breaker"]

        # Load extensions config separately (it's in a different file), while
        # preserving any config.yaml-backed extension fields. config.yaml wins
        # when it explicitly declares a field because those values are part of
        # the main AppConfig hot-reload contract. The process-wide cache passes
        # its revalidated ``get_extensions_config()`` instance in; a direct
        # ``from_file`` call reads the file itself.
        yaml_extensions = config_data.get("extensions")
        extensions_config = ExtensionsConfig.from_file() if extensions is None else extensions
        extensions_data = extensions_config.model_dump(by_alias=True)
        if isinstance(yaml_extensions, Mapping):
            yaml_extensions_config = ExtensionsConfig.model_validate(yaml_extensions)
            extensions_data.update(yaml_extensions_config.model_dump(by_alias=True, exclude_unset=True))
        config_data["extensions"] = extensions_data

        result = cls.model_validate(config_data)
        if not result.models:
            logger.warning(
                "No models are configured in %s. Add at least one entry under `models:` (see the commented examples in config.example.yaml) or run `make setup`.",
                resolved_path,
            )
        if apply_singletons:
            cls._apply_singleton_configs(result)
        return result

    @classmethod
    def _apply_singleton_configs(cls, config: Self) -> None:
        from deerflow.config.checkpointer_config import get_checkpointer_config

        previous_checkpointer_config = get_checkpointer_config()

        load_title_config_from_dict(config.title.model_dump())
        load_summarization_config_from_dict(config.summarization.model_dump())
        load_memory_config_from_dict(config.memory.model_dump())
        load_blob_storage_config_from_dict(config.blob_storage.model_dump())
        load_agents_api_config_from_dict(config.agents_api.model_dump())
        load_subagents_config_from_dict(config.subagents.model_dump())
        load_tool_search_config_from_dict(config.tool_search.model_dump())
        load_guardrails_config_from_dict(config.guardrails.model_dump())
        load_typesafe_config_from_dict(config.typesafe.model_dump())
        load_authorization_config_from_dict(config.authorization.model_dump())
        load_checkpointer_config_from_dict(config.checkpointer.model_dump() if config.checkpointer is not None else None)
        load_stream_bridge_config_from_dict(config.stream_bridge.model_dump() if config.stream_bridge is not None else None)

        def without_durability(checkpointer: CheckpointerConfig | None) -> dict[str, Any] | None:
            # The level can come from ``database``, which needs a restart (see below).
            return None if checkpointer is None else checkpointer.model_dump(exclude={"sqlite_synchronous"})

        if without_durability(previous_checkpointer_config) != without_durability(config.checkpointer):
            # These runtime singletons derive their backend from checkpointer config.
            # Keep imports local to avoid cycles: both providers import get_app_config.
            #
            # The unified ``database`` section is intentionally NOT handled here.
            # ``database`` is a restart-required field (reload_boundary.STARTUP_ONLY_FIELDS):
            # ``init_engine_from_config()`` builds the ORM engine once at startup and
            # never rebuilds it on a config.yaml edit. Resetting only the sync
            # checkpointer/store singletons on a live ``database``/``postgres_schema``
            # change would half-migrate the deployment -- new checkpoint/store tables
            # would land in the new schema while ORM rows keep landing in the old one,
            # with no error surfaced. Requiring the documented restart keeps the
            # deployment self-consistent.
            from deerflow.runtime.checkpointer import reset_checkpointer
            from deerflow.runtime.store import reset_store

            reset_checkpointer()
            reset_store()

    @classmethod
    def _apply_database_defaults(cls, config_data: dict[str, Any]) -> None:
        """Apply config.yaml defaults for persistence when the section is absent."""
        database_config = config_data.get("database")
        if database_config is None:
            database_config = {}
            config_data["database"] = database_config
        if not isinstance(database_config, dict):
            return
        for key, value in CONFIG_FILE_DATABASE_DEFAULTS.items():
            database_config.setdefault(key, value)

    @classmethod
    def _apply_legacy_lead_agent_budget_defaults(cls, config_data: dict[str, Any]) -> None:
        """Preserve custom raw limits when ``lead_agent.max_turns`` is omitted.

        In any config version, a custom ``recursion_limit`` or
        ``max_recursion_limit`` disables the default turn budget unless
        ``lead_agent.max_turns`` is explicitly set.
        """
        lead_agent = config_data.get("lead_agent")
        if isinstance(lead_agent, Mapping):
            if "max_turns" in lead_agent:
                return
            merged = dict(lead_agent)
        elif lead_agent is None:
            merged = {}
        else:
            return
        if not cls.has_custom_recursion_limits(config_data):
            return
        merged["max_turns"] = None
        config_data["lead_agent"] = merged

    @classmethod
    def has_custom_recursion_limits(cls, config_data: Mapping[str, Any]) -> bool:
        """Whether raw config data sets the recursion limits away from their defaults.

        Takes the values exactly as they appear in ``config.yaml``, unresolved:
        a ``$VAR`` reference is resolved the way :meth:`resolve_env_variables`
        does and numeric strings compare as integers. The loader and the
        upgrade script both decide through this one function, so a quoted
        ``"100"`` or an environment reference that resolves to a default is
        not mistaken for a customized limit. An unset referenced variable
        raises ``ValueError`` here, as it would when the file is loaded.
        """

        def differs(key: str, default: int) -> bool:
            value = cls.resolve_env_variables(config_data.get(key))
            if value is None:
                return False
            try:
                return _RECURSION_LIMIT_INT.validate_python(value) != default
            except ValueError:
                return True

        return differs("recursion_limit", 100) or differs("max_recursion_limit", 1000)

    @classmethod
    def _check_config_version(cls, config_data: dict, config_path: Path) -> None:
        """Check if the user's config.yaml is outdated compared to config.example.yaml.

        Emits a warning if the user's config_version is lower than the example's.
        Missing config_version is treated as version 0 (pre-versioning).
        """
        try:
            user_version = int(config_data.get("config_version", 0))
        except (TypeError, ValueError):
            user_version = 0

        # Find config.example.yaml by searching config.yaml's directory and its parents
        example_path = None
        search_dir = config_path.parent
        for _ in range(5):  # search up to 5 levels
            candidate = search_dir / "config.example.yaml"
            if candidate.exists():
                example_path = candidate
                break
            parent = search_dir.parent
            if parent == search_dir:
                break
            search_dir = parent
        if example_path is None:
            return

        try:
            with open(example_path, encoding="utf-8") as f:
                example_data = yaml.safe_load(f)
            raw = example_data.get("config_version", 0) if example_data else 0
            try:
                example_version = int(raw)
            except (TypeError, ValueError):
                example_version = 0
        except Exception:
            return

        if user_version < example_version:
            logger.warning(
                "Your config.yaml (version %d) is outdated — the latest version is %d. Run `make config-upgrade` to merge new fields into your config.",
                user_version,
                example_version,
            )

    @classmethod
    def resolve_env_variables(cls, config: Any) -> Any:
        """Recursively resolve environment variables in the config.

        Environment variables are resolved using the `os.getenv` function. Example: $OPENAI_API_KEY

        Args:
            config: The config to resolve environment variables in.

        Returns:
            The config with environment variables resolved.
        """
        if isinstance(config, str):
            if config.startswith("$"):
                env_value = os.getenv(config[1:])
                if env_value is None:
                    raise ValueError(f"Environment variable {config[1:]} not found for config value {config}")
                return env_value
            return config
        elif isinstance(config, dict):
            return {k: cls.resolve_env_variables(v) for k, v in config.items()}
        elif isinstance(config, list):
            return [cls.resolve_env_variables(item) for item in config]
        return config

    @model_validator(mode="after")
    def _inherit_sqlite_synchronous(self) -> "AppConfig":
        """Let the legacy ``checkpointer`` section follow ``database.sqlite_synchronous``."""
        if self.checkpointer is not None:
            self.checkpointer = inherit_sqlite_synchronous(self.checkpointer, self)
        return self

    @model_validator(mode="after")
    def _build_name_indexes(self) -> "AppConfig":
        """Build name -> config lookup tables for O(1) ``get_*_config``.

        ``get_tool_config`` runs 2-3x per community-tool invocation (e.g.
        web_search) and ``get_model_config`` several times per agent build, so
        the previous O(n) ``next(...)`` scans sat on hot paths. Rebuilt here so a
        config reload (which constructs a fresh ``AppConfig``) refreshes them.
        ``setdefault`` keeps the first entry on duplicate names, preserving the
        prior ``next(...)`` first-match semantics.
        """
        models_by_name: dict[str, ModelConfig] = {}
        for model in self.models:
            models_by_name.setdefault(model.name, model)
        tools_by_name: dict[str, ToolConfig] = {}
        for tool in self.tools:
            tools_by_name.setdefault(tool.name, tool)
        tool_groups_by_name: dict[str, ToolGroupConfig] = {}
        for group in self.tool_groups:
            tool_groups_by_name.setdefault(group.name, group)
        self._models_by_name = models_by_name
        self._tools_by_name = tools_by_name
        self._tool_groups_by_name = tool_groups_by_name
        return self

    def get_model_config(self, name: str) -> ModelConfig | None:
        """Get the model config by name.

        Args:
            name: The name of the model to get the config for.

        Returns:
            The model config if found, otherwise None.
        """
        return self._models_by_name.get(name)

    def get_tool_config(self, name: str) -> ToolConfig | None:
        """Get the tool config by name.

        Args:
            name: The name of the tool to get the config for.

        Returns:
            The tool config if found, otherwise None.
        """
        return self._tools_by_name.get(name)

    def get_tool_group_config(self, name: str) -> ToolGroupConfig | None:
        """Get the tool group config by name.

        Args:
            name: The name of the tool group to get the config for.

        Returns:
            The tool group config if found, otherwise None.
        """
        return self._tool_groups_by_name.get(name)


# Compatibility singleton layer for code paths that have not yet been
# migrated to explicit ``AppConfig`` threading. New composition roots should
# prefer constructing ``AppConfig`` once and passing it down directly.
# Serialize cache revisions and their source pin across readers and writers.
_app_config_lock = threading.RLock()
_app_config: AppConfig | None = None
_app_config_path: Path | None = None
_app_config_mtime: float | None = None
_app_config_signature: _ConfigSignature | None = None
_app_config_is_custom = False
# The absolute explicit path the cached revision was loaded from, when
# ``reload_app_config(config_path=...)`` chose a file that default resolution
# would not. ``get_app_config()`` follows that file until ``reset_app_config()``,
# ``set_app_config()``, or an argument-less reload; probing default resolution
# instead would either flip the cache back to a sibling default or raise when
# no ambient config exists (discarding the explicit load).
_app_config_source: str | None = None
# The ``get_extensions_config()`` instance the cached AppConfig's ``extensions``
# snapshot was built from. That singleton is replaced only when the shared
# ``extensions_config.json`` changes (or a writer reloads it), so identity is
# the freshness signal for the snapshot.
_app_config_extensions_source: ExtensionsConfig | None = None
_current_app_config: ContextVar[AppConfig | None] = ContextVar("deerflow_current_app_config", default=None)
_current_app_config_stack: ContextVar[tuple[AppConfig | None, ...]] = ContextVar("deerflow_current_app_config_stack", default=())
_app_config_commit_validator: ContextVar[tuple[Callable[[AppConfig], None], Callable[[AppConfig], None] | None] | None] = ContextVar(
    "deerflow_app_config_commit_validator",
    default=None,
)
_pending_commit_app_config: ContextVar[AppConfig | None] = ContextVar(
    "deerflow_pending_commit_app_config",
    default=None,
)
_app_config_skip_commit: ContextVar[bool] = ContextVar(
    "deerflow_app_config_skip_commit",
    default=False,
)


def app_config_commit_pending() -> bool:
    """Whether this context can see a candidate that is unsafe to cache globally."""
    return _pending_commit_app_config.get() is not None or _app_config_skip_commit.get()


@contextmanager
def defer_app_config_commit() -> Iterator[None]:
    """Read ``AppConfig`` without publishing the cache or applying config singletons.

    While active in the current context, a ``get_app_config()`` reload parses
    ``config.yaml`` with ``apply_singletons=False`` and returns the candidate
    ``AppConfig`` without mutating ``_app_config`` or any process singletons.
    """
    token = _app_config_skip_commit.set(True)
    try:
        yield
    finally:
        _app_config_skip_commit.reset(token)


@contextmanager
def validate_app_config_before_commit(
    validator: Callable[[AppConfig], None],
    *,
    on_commit_error: Callable[[AppConfig], None] | None = None,
) -> Iterator[None]:
    """Validate freshly parsed ``AppConfig`` instances before committing cache or singletons.

    While active in the current context, ``_load_and_cache_app_config()`` parses
    ``config.yaml`` without mutating process singletons, runs *validator* on the
    candidate ``AppConfig``, and only applies singletons and publishes the cache
    after *validator* succeeds. If applying singletons raises after *validator*
    succeeds, *on_commit_error* (when supplied) runs before releasing
    ``_app_config_lock``.
    """
    token = _app_config_commit_validator.set((validator, on_commit_error))
    try:
        yield
    finally:
        _app_config_commit_validator.reset(token)


def _get_config_mtime(config_path: Path) -> float | None:
    """Get the modification time of a config file if it exists."""
    try:
        return config_path.stat().st_mtime
    except OSError:
        return None


def _parse_app_config_without_commit(
    config_path: str | None = None,
    *,
    extensions_source: ExtensionsConfig | None = None,
) -> AppConfig:
    """Parse ``config.yaml`` into a candidate ``AppConfig`` without mutating cache or singletons."""
    resolved_path = AppConfig.resolve_config_path(config_path).absolute()
    if extensions_source is None:
        extensions_source = get_extensions_config()
    raw, _signature = _read_config_with_signature(resolved_path)
    return AppConfig._from_yaml_text(
        raw.decode("utf-8"),
        resolved_path,
        extensions_source,
        apply_singletons=False,
    )


def _load_and_cache_app_config(config_path: str | None = None, *, extensions_source: ExtensionsConfig | None = None) -> AppConfig:
    """Load config from disk and refresh cache metadata while the caller holds the cache lock.

    The file is read exactly once and the recorded signature is computed from
    those bytes. Parsing the file and then hashing it again would open a window
    in which a concurrent write leaves the cache holding the older content under
    the newer content's signature — a state ``get_app_config`` can never detect,
    because the on-disk signature already matches, so the edit would only be
    picked up by the *next* edit. Signing the parsed bytes makes any write that
    races the load show up as a signature mismatch on the next call instead.

    The ``extensions`` snapshot comes from the process extensions singleton
    rather than from a second parse of ``extensions_config.json``: that
    singleton revalidates by path and content signature and keeps its
    last-known-good revision while the file is mid-write, so the AppConfig
    cache inherits that policy instead of failing on a revision the singleton
    rejected. It is taken before ``config.yaml`` is read, so it can only be
    older than the YAML it is merged with, never newer; a change in between
    is one extra reload on the next call.
    """
    global _app_config, _app_config_path, _app_config_mtime, _app_config_signature, _app_config_is_custom
    global _app_config_extensions_source

    resolved_path = AppConfig.resolve_config_path(config_path).absolute()
    if extensions_source is None:
        extensions_source = get_extensions_config()
    raw, signature = _read_config_with_signature(resolved_path)
    commit_hook = _app_config_commit_validator.get()
    if commit_hook is None:
        config = AppConfig._from_yaml_text(raw.decode("utf-8"), resolved_path, extensions_source)
    else:
        validator, on_commit_error = commit_hook
        config = AppConfig._from_yaml_text(
            raw.decode("utf-8"),
            resolved_path,
            extensions_source,
            apply_singletons=False,
        )
        pending_token = _pending_commit_app_config.set(config)
        try:
            validator(config)
        finally:
            _pending_commit_app_config.reset(pending_token)
        try:
            AppConfig._apply_singleton_configs(config)
        except BaseException:
            if on_commit_error is not None:
                try:
                    on_commit_error(config)
                except Exception:
                    logger.warning("Failed to roll back app config commit validator", exc_info=True)
            raise
    _app_config = config
    _app_config_path = resolved_path
    _app_config_mtime = signature[0]
    _app_config_signature = signature
    _app_config_is_custom = False
    _app_config_extensions_source = extensions_source
    return _app_config


def get_app_config(*, use_runtime_override: bool = True) -> AppConfig:
    """Get the DeerFlow config instance.

    Returns a cached singleton instance and automatically reloads it when the
    underlying config file path or content signature changes, or when the
    process extensions config (`get_extensions_config()`) was reloaded because
    the shared ``extensions_config.json`` changed, so the ``extensions``
    snapshot follows that file too. When the cache was loaded via an explicit
    ``reload_app_config(config_path)``, that path is preferred over ambient
    resolution. Use `reload_app_config()` to force a reload, or
    `reset_app_config()` to clear the cache.

    Credential grant checks set `use_runtime_override=False` so revocation is
    read from the operator configuration even while a run keeps its snapshot.
    """
    return _get_process_config(include_managed_models=True, use_runtime_override=use_runtime_override)


def _get_process_config(*, include_managed_models: bool, use_runtime_override: bool = False) -> AppConfig:
    """Refresh YAML singletons independently of the optional managed catalog."""
    pending_commit = _pending_commit_app_config.get()
    if pending_commit is not None:
        return pending_commit

    runtime_override = _current_app_config.get() if use_runtime_override else None
    if runtime_override is not None:
        return runtime_override

    with _app_config_lock:
        if _app_config is not None and _app_config_is_custom:
            return _app_config

        resolved_path = AppConfig.resolve_config_path(_app_config_source).absolute()
        current_mtime = _get_config_mtime(resolved_path)
        current_signature = _get_config_signature(resolved_path)
        current_extensions_source = get_extensions_config()

        should_reload = _app_config is None or _app_config_path != resolved_path or _app_config_signature != current_signature or current_extensions_source is not _app_config_extensions_source
        if should_reload:
            if _app_config_skip_commit.get():
                config = _parse_app_config_without_commit(str(resolved_path), extensions_source=current_extensions_source)
            else:
                if _app_config_path == resolved_path and _app_config_mtime is not None and current_mtime is not None and _app_config_mtime != current_mtime:
                    logger.info(
                        "Config file has been modified (mtime: %s -> %s), reloading AppConfig",
                        _app_config_mtime,
                        current_mtime,
                    )
                elif _app_config_path == resolved_path and _app_config_signature != current_signature:
                    logger.info("Config file content signature changed, reloading AppConfig")
                elif _app_config_path == resolved_path:
                    logger.info("Extensions config changed, reloading AppConfig")
                _load_and_cache_app_config(str(resolved_path), extensions_source=current_extensions_source)
                config = _app_config
        else:
            config = _app_config
    if not include_managed_models:
        return config

    from deerflow.config.managed_models import merge_managed_models

    return merge_managed_models(config)


def reload_app_config(config_path: str | None = None) -> AppConfig:
    """Reload the config from file and update the cached instance.

    This is useful when the config file has been modified and you want
    to pick up the changes without restarting the application.

    Args:
        config_path: Optional path to config file. If not provided,
                     uses the default resolution strategy.

    When *config_path* is given, its absolute path is pinned so working-directory
    changes cannot redirect later reads. Later edits are picked up without
    consulting default resolution until
    ``reset_app_config()``, ``set_app_config()``, or an argument-less reload.
    An argument-less call clears any explicit pin before resolving, so ambient
    search is used again even if the previous load was from an explicit path.

    Returns:
        The newly loaded AppConfig instance.
    """
    global _app_config_source
    from deerflow.config.managed_models import merge_managed_models

    with _app_config_lock:
        if config_path is None:
            # Drop the pin before ambient resolve so a subsequent ``get_app_config``
            # does not keep following a discarded explicit file. Failed ambient
            # loads leave the cache content as-is but with no pin.
            _app_config_source = None
        loaded = _load_and_cache_app_config(config_path)
        # Record only after a successful load so a failed explicit reload keeps the
        # prior pin (mirrors ``_extensions_config_source``). Ambient refreshes go
        # through ``get_app_config`` -> ``_load_and_cache_app_config`` and must not
        # pin the resolved path.
        _app_config_source = str(_app_config_path) if config_path else None
    return merge_managed_models(loaded)


def reset_app_config() -> None:
    """Reset the cached config instance.

    This clears the singleton cache, causing the next call to
    `get_app_config()` to reload from file. Useful for testing
    or when switching between different configurations.
    """
    global _app_config, _app_config_path, _app_config_mtime, _app_config_signature, _app_config_is_custom
    global _app_config_source, _app_config_extensions_source
    with _app_config_lock:
        _app_config = None
        _app_config_path = None
        _app_config_mtime = None
        _app_config_signature = None
        _app_config_is_custom = False
        _app_config_source = None
        _app_config_extensions_source = None


def set_app_config(config: AppConfig) -> None:
    """Set a custom config instance.

    This allows injecting a custom or mock config for testing purposes.

    Args:
        config: The AppConfig instance to use.
    """
    global _app_config, _app_config_path, _app_config_mtime, _app_config_signature, _app_config_is_custom
    global _app_config_source, _app_config_extensions_source
    with _app_config_lock:
        _app_config = config
        _app_config_path = None
        _app_config_mtime = None
        _app_config_signature = None
        _app_config_is_custom = True
        _app_config_source = None
        _app_config_extensions_source = None


def peek_current_app_config() -> AppConfig | None:
    """Return the runtime-scoped AppConfig override, if one is active."""
    return _current_app_config.get()


def peek_loaded_app_config(*, use_runtime_override: bool = True) -> AppConfig | None:
    """Return the configuration this process has loaded, without touching the filesystem.

    The runtime-scoped override wins when one is active unless
    ``use_runtime_override=False``; otherwise this is the
    cached singleton ``get_app_config()`` last loaded (or ``set_app_config()``
    installed). ``None`` means no configuration has ever been loaded in this
    process, which is what a host without a ``config.yaml`` looks like — as
    opposed to a host that *is* running on a config and can no longer read the
    file, where callers need the loaded value to tell "unavailable" from
    "never configured".
    """
    override = _current_app_config.get() if use_runtime_override else None
    if override is not None:
        return override
    return _app_config


def push_current_app_config(config: AppConfig) -> None:
    """Push a runtime-scoped AppConfig override for the current execution context."""
    stack = _current_app_config_stack.get()
    _current_app_config_stack.set(stack + (_current_app_config.get(),))
    _current_app_config.set(config)


def pop_current_app_config() -> None:
    """Pop the latest runtime-scoped AppConfig override for the current execution context."""
    stack = _current_app_config_stack.get()
    if not stack:
        _current_app_config.set(None)
        return
    previous = stack[-1]
    _current_app_config_stack.set(stack[:-1])
    _current_app_config.set(previous)
