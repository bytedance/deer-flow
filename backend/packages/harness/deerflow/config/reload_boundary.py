"""Single source of truth for the config hot-reload boundary.

Bytedance/deer-flow issue #3144: gateway request dependencies resolve
``AppConfig`` through ``get_app_config()`` on every request, so per-run
fields take effect on the next message without restarting the gateway.
The fields listed in this module are the **infrastructure** subset that
the gateway captures once at startup — engines, singletons, IM clients,
the logging handler — and that therefore require a process restart to
change at runtime.

The registry covers two kinds of entries:

- ``AppConfig`` fields and explicitly registered nested fields (``database``, ``checkpointer``,
  ``run_events``, ``stream_bridge``, ``sandbox``, ``log_level``). For
  these, :func:`format_field_description` produces the standardised
  ``"startup-only: ..."`` prefix that the matching Pydantic
  ``Field(description=...)`` carries, so the boundary surfaces in IDE
  hover next to the field itself.
- Top-level ``config.yaml`` sections that are not part of the
  ``AppConfig`` schema (``channels``). These cannot be standardised at
  the schema level, so the registry is their only canonical location.

Any future "needs restart" scanner — operator tooling, lint hooks, doc
generators — should drive off this registry rather than re-parsing
prose.
"""

from __future__ import annotations

from collections.abc import Iterator

#: The standardised prefix every restart-required field description starts
#: with. ``test_reload_boundary`` enforces both directions: registered
#: fields must use this prefix in the schema, and any schema field using
#: this prefix must be in the registry.
STARTUP_ONLY_PREFIX = "startup-only:"


#: Restart-required field paths mapped to the human-readable reason.
#:
#: The reason text is what surfaces in ``Field(description=...)``, so it
#: must explain *what* code captures the snapshot — not just that the
#: field is restart-required — so an operator changing the value knows
#: which subsystem to restart.
STARTUP_ONLY_FIELDS: dict[str, str] = {
    "plugins": ("load_extensions() runs once during create_app() and the process-wide middleware registry is not rebuilt on config.yaml edits; adding, removing or reconfiguring a plugin requires a restart."),
    "database": ("init_engine_from_config() runs once during langgraph_runtime() startup; the SQLAlchemy engine holds the connection pool and is not rebuilt on config.yaml edits."),
    "checkpointer": ("make_checkpointer() binds the persistent checkpointer once at startup, including SQLite WAL / busy_timeout settings."),
    "run_events": ("make_run_event_store() picks the run-event store backend (built-in or extension-provided) at startup and is frozen onto app.state.run_events_config to stay paired with the underlying event store."),
    "agent_storage": ("langgraph_runtime() validates agent_storage.backend against database.backend once at startup, and the db backend's synchronous SQLAlchemy engine is process-cached on first use; switching backend needs a restart."),
    "stream_bridge": ("make_stream_bridge() constructs the stream-bridge singleton once during startup."),
    "sandbox": (
        "Gateway startup, DeerFlowClient initialization, and unbound cold get_sandbox_provider() validate and bind one process-wide "
        "EffectiveSandboxBindingSpec (get_active_sandbox_binding()) alongside the cached provider singleton (_default_sandbox_provider); "
        "bare AppConfig.from_file() does not invoke the validator automatically. After hot-reloading config.yaml, "
        "get_app_config().sandbox reflects disk state while the active binding, cold-start provider class (factory_path), and any "
        "already-constructed provider singleton remain pinned to startup until process restart (existing built-in providers still "
        "read their settings from get_app_config() if lazy construction happens after a disk edit)."
    ),
    "sandbox.auto_restart": "AioSandboxProvider captures its cached-container liveness setting when the provider starts.",
    "sandbox.options": (
        "resolve_and_validate_sandbox_config() validates and binds provider-specific sandbox.options once at Gateway startup, "
        "DeerFlowClient initialization, and unbound cold get_sandbox_provider() (bare AppConfig.from_file() does not invoke the validator automatically); "
        "after hot-reloading config.yaml, get_app_config().sandbox reflects disk state while the active binding (get_active_sandbox_binding()), "
        "cold-start provider class, and any already-constructed provider singleton remain pinned until process restart (existing built-in providers "
        "still read their settings from get_app_config() if lazy construction happens after a disk edit)."
    ),
    "skills.container_path": (
        "AioSandboxProvider and E2BSandboxProvider normalize and capture the skills mount root when their provider singleton starts; "
        "sandbox identity, mounts, remote metadata, and skill synchronization must keep using that one root until the Gateway restarts."
    ),
    "log_level": (
        "apply_logging_level() runs only during app.py startup; it sets the deerflow/app logger levels and may lower root handler thresholds so configured messages can propagate. A freshly reloaded AppConfig does not retrigger it."
    ),
    "logging": (
        "configure_logging() runs only during app.py startup; it installs/removes the trace-context filter and the enhanced formatter on root handlers, "
        "and a freshly reloaded AppConfig does not retrigger it, so a runtime edit to logging.enhance.* needs a Gateway restart. Only log output is "
        "affected: trace ids are issued unconditionally and always returned in the X-Trace-Id response header, whatever this setting says."
    ),
    # Not part of the AppConfig Pydantic schema — channel credentials are
    # consumed directly by ``start_channel_service()`` once at lifespan
    # startup and the live channel clients are not rebuilt on
    # config.yaml edits.
    "channels": ("start_channel_service() is invoked once during startup; the live IM channel clients (Feishu, Slack, Telegram, DingTalk) are not rebuilt when channels.* changes."),
    "channels.leader_lease": (
        "the multi-process startup gate (_enforce_postgres_for_multi_worker) evaluates channels.leader_lease once at startup, and ChannelService captures enabled / lease_seconds / grace_seconds "
        "when it is constructed by start_channel_service(); the lease is not re-read on config.yaml edits, so changing it needs a restart of every Gateway instance together."
    ),
    "channel_connections": (
        "start_channel_service() wires the connection repository and channel workers once at startup, and the channel-connections router caches the merged provider config on app.state; "
        "the scheduled-task notification delivery worker and ChannelService (for the IM /connect and /goal replies) capture channel_connections.notification_locale when they start. channel_connections.* edits need a restart."
    ),
    "scheduler": (
        "ScheduledTaskService is constructed and started once during Gateway lifespan startup; enabled, poll_interval_seconds, lease_seconds, "
        "max_concurrent_runs, max_concurrent_runs_per_user, queue_timeout_seconds, and multi_instance are captured into the service instance and the background poller task is not rebuilt on config.yaml edits. "
        "Changing multi-instance recovery prerequisites or lease behavior requires restarting every Gateway Pod together. "
        "scheduler.recursion_limit is not captured there: launch_scheduled_thread_run reads it from get_app_config() on each dispatch, so a YAML edit applies to the next scheduled run without a Gateway restart."
    ),
    "mcp_tasks": (
        "McpTaskService is constructed and started once during Gateway lifespan startup; enabled, poll_interval_seconds, lease_seconds, "
        "and max_concurrent_polls are captured into the service instance and the background poller task is not rebuilt on config.yaml edits."
    ),
    "subagent_runtime": (
        "the shared native-subagent admission controller, isolated execution loop, and optional checkpoint saver are configured once during Gateway lifespan startup; "
        "changing checkpoint persistence, process slots, queue policy, or queue bounds requires a restart."
    ),
    "subagent_batches": ("the durable subagent batch service is constructed and started once during Gateway lifespan startup; scheduler limits, leases, and recovery behavior are captured by that service instance."),
    "deployment": (
        "langgraph_runtime() evaluates deployment.multi_instance once at startup inside the multi-process safety gate (_enforce_postgres_for_multi_worker); "
        "the gate never re-runs on config.yaml edits, so declaring or withdrawing a multi-instance topology needs a Gateway restart on every instance."
    ),
    "run_ownership": (
        "RunOwnershipConfig is captured once into RunManager at langgraph_runtime() startup; the lease heartbeat background task is created and "
        "started there, and heartbeat_enabled / lease_seconds / grace_seconds are not re-read on config.yaml edits."
    ),
    "dedupe_storage": (
        "make_inbound_dedupe_store() resolves the inbound dedupe store once when ChannelService is constructed at startup; the store "
        "(in-process memory or shared Postgres) is captured onto ChannelManager and is not rebuilt on config.yaml edits."
    ),
    "auth.local.throttle_storage": (
        "langgraph_runtime() resolves the login throttle store once at startup from this selector and the persistence engine "
        "(app.gateway.auth.login_throttle); the store (in-process counter or the shared login_throttle table) is not rebuilt on "
        "config.yaml edits, so switching it needs a Gateway restart. auth.local.max_login_attempts and lockout_seconds stay live-read."
    ),
    "projects.summaries_enabled": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
    "projects.summary_max_bytes": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
    "projects.summary_model_name": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
    "projects.summary_concurrency": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
    "projects.summary_queue_size": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
    "projects.summary_timeout_seconds": (
        "SummaryGenerator is constructed and its worker pool started once during Gateway lifespan startup; the enable switch, queue shape and model settings are captured into the instance and are not re-read on config.yaml edits."
    ),
}


def iter_startup_only_field_paths() -> Iterator[str]:
    """Yield every registered restart-required field path."""
    return iter(STARTUP_ONLY_FIELDS)


def is_startup_only_field(field_path: str) -> bool:
    """Return ``True`` when *field_path* is registered as restart-required.

    Most entries are top-level paths (``"database"``, ``"sandbox"`` etc.).
    A nested path is registered only when one leaf has a different reload
    boundary from the rest of its section, such as ``skills.container_path``.
    """
    return field_path in STARTUP_ONLY_FIELDS


def format_field_description(field_path: str, *, field_doc: str | None = None) -> str:
    """Build the standardised description for a registered field.

    Used inside ``AppConfig`` ``Field(description=...)`` so the hover
    text in IDEs matches the registry and the drift tests can pin one
    side against the other.

    Args:
        field_path: A registered field path (e.g. ``"log_level"`` or
            ``"skills.container_path"``).
        field_doc: Optional human-facing description for the field itself
            (allowed values, semantics, etc.). When supplied, it is
            appended after the ``startup-only:`` marker block separated by
            a blank line so IDE hover shows both the restart-required
            reason *and* the field's normal documentation. Composition
            keeps the marker as the leading token machine-readable tooling
            pivots on while restoring the prose that ``Field(description=)``
            used to carry before the registry took over.

    Raises:
        KeyError: when *field_path* is not registered. This is deliberate
            — silently returning a placeholder would let a typo bypass
            the drift coverage.
    """
    reason = STARTUP_ONLY_FIELDS[field_path]
    header = f"{STARTUP_ONLY_PREFIX} {reason}"
    if field_doc is None:
        return header
    return f"{header}\n\n{field_doc.strip()}"
