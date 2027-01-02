import asyncio
import logging
import math
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, suppress
from typing import Any

from deerflow_extension_api import (
    EXTENSION_PLUGIN_AUTHZ_RESOLVER_ASYNC_KEY,
    EXTENSION_PLUGIN_AUTHZ_RESOLVER_KEY,
    EXTENSION_PRINCIPAL_RESOLVER_KEY,
    RUN_EVIDENCE_READER_RESOLVER_KEY,
    ExtensionPrincipal,
)
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL, AUTH_SOURCE_PAT, warn_if_auth_disabled_enabled
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.browser_capability import ensure_browser_runtime_available
from app.gateway.computer_capability import warn_if_computer_use_unavailable, warn_raw_cua_driver_mcp
from app.gateway.config import get_gateway_config
from app.gateway.csrf_middleware import CORS_EXPOSED_HEADERS, CSRFMiddleware, get_configured_cors_origins
from app.gateway.deps import (
    _bind_gateway_sandbox_config,
    _GatewaySandboxBindState,
    _load_and_bind_gateway_startup_config,
    _rollback_gateway_sandbox_bind,
    langgraph_runtime,
    multi_process_deployment,
)
from app.gateway.health import READINESS_CHECKPOINTER_CONFIG_ATTR, READINESS_PROVISIONER_URL_ATTR, readiness_payload
from app.gateway.lifecycle import GatewayLifecycle
from app.gateway.routers import (
    agents,
    artifacts,
    assistants_compat,
    auth,
    browser,
    capabilities,
    channel_connections,
    channels,
    computer,
    console,
    coordination,
    features,
    feedback,
    github_webhooks,
    im_notification_preferences,
    input_polish,
    integrations,
    knowledge,
    lifecycle,
    mcp,
    mcp_agent_auth,
    mcp_tasks,
    mcp_user_oauth,
    memory,
    models,
    personal_mcp,
    plugins,
    project_documents,
    project_thread_files,
    projects,
    runs,
    scheduled_tasks,
    search,
    shares,
    skill_mutations,
    skills,
    subagent_batches,
    subagents,
    suggestions,
    thread_activity,
    thread_runs,
    threads,
    trash,
    uploads,
    user_preferences,
    voice_input,
)
from app.gateway.trace_middleware import TraceMiddleware
from deerflow.config import app_config as deerflow_app_config
from deerflow.logging_config import DEFAULT_LOG_DATE_FORMAT, DEFAULT_LOG_FORMAT, configure_logging
from deerflow.sandbox.sandbox_provider import get_sandbox_provider, hold_sandbox_shutdown_ownership
from deerflow.tracing.monocle import setup_monocle_tracing_if_enabled
from deerflow.uploads.manager import cleanup_stale_upload_staging_files
from deerflow.utils.file_io import await_drained

AppConfig = deerflow_app_config.AppConfig
get_app_config = deerflow_app_config.get_app_config

# Default logging; lifespan overrides from config.yaml log_level.
logging.basicConfig(
    level=logging.INFO,
    format=DEFAULT_LOG_FORMAT,
    datefmt=DEFAULT_LOG_DATE_FORMAT,
)

logger = logging.getLogger(__name__)

# Grace budget (seconds) lifespan shutdown hooks get for ordinary completion.
# Hooks that own uncancellable executor work may spend additional time draining
# already-started work after cancellation rather than detach it from teardown.
_SHUTDOWN_HOOK_TIMEOUT_SECONDS = 5.0

# The retrieval index is derived state, so shutdown only waits briefly for its
# startup rebuild. The canonical memory flush keeps its full configured budget.
_RETRIEVAL_WARM_SHUTDOWN_TIMEOUT_SECONDS = 1.0


def _has_loaded_extension_contributions(loaded: Any) -> bool:
    """Return True when *loaded* carries any registered extension contributions."""
    return bool(
        loaded.middleware_contributors
        or loaded.task_lifecycle
        or loaded.system_model_observers
        or loaded.agent_assembly_observers
        or loaded.context_compaction_observers
        or loaded.services
        or loaded.routers
        or loaded.plugins
        or loaded.knowledge_providers
        or loaded.workspace_search_providers
        or loaded.run_event_store_factories
        or loaded.document_converters
        or loaded.memory_backends
        or loaded.documentation
    )


def _installed_plugin_namespace(request: Request, namespace: str) -> bool:
    """True when *namespace* is a plugin installed for this app instance."""
    state = getattr(getattr(request, "app", None), "state", None)
    loaded = getattr(state, "extensions", None)
    for _, plugin in getattr(loaded, "plugins", ()):
        if plugin.namespace == namespace:
            return True
    return False


def _resolve_extension_plugin_management(request: Request, namespace: str, scope: str = "read") -> bool | None:
    """Answer a contributed route's ``plugin_management`` question (sync callers).

    ``None`` means the host cannot answer — an unknown plugin or an anonymous
    caller — and the public helper turns that into a denial. ``True``/``False``
    are decisions: ``True`` when authorization is disabled, so a deployment that
    turns authorization off does not start 403-ing enterprise routes, and
    ``False`` for a policy denial or a configuration that cannot be read (that
    resolution layer is fail-closed).

    Runs in the caller's thread: a FastAPI ``def`` endpoint is executed in the
    thread pool, which is where a synchronous caller legitimately lives. An
    async endpoint must use :func:`_resolve_extension_plugin_management_async`.
    """
    from app.gateway.authz import _PluginAuthorizationUnavailable, resolve_plugin_authorization
    from deerflow.authz.plugin_authz import PluginAuthorizationError, enforce_plugin_management

    if not _installed_plugin_namespace(request, namespace):
        return None
    try:
        provider, principal, app_config = resolve_plugin_authorization(request)
    except _PluginAuthorizationUnavailable as unavailable:
        return not unavailable.fail_closed
    if provider is None:
        return True
    if principal is None:
        return None
    try:
        enforce_plugin_management(
            principal=principal,
            app_config=app_config,
            namespace=namespace,
            write=scope == "write",
            provider=provider,
        )
    except PluginAuthorizationError:
        return False
    return True


async def _resolve_extension_plugin_management_async(request: Request, namespace: str, scope: str = "read") -> bool | None:
    """Async counterpart of :func:`_resolve_extension_plugin_management`."""
    from app.gateway.authz import _PluginAuthorizationUnavailable, aresolve_plugin_authorization
    from deerflow.authz.plugin_authz import PluginAuthorizationError, aenforce_plugin_management

    if not _installed_plugin_namespace(request, namespace):
        return None
    try:
        provider, principal, app_config = await aresolve_plugin_authorization(request)
    except _PluginAuthorizationUnavailable as unavailable:
        return not unavailable.fail_closed
    if provider is None:
        return True
    if principal is None:
        return None
    try:
        await aenforce_plugin_management(
            principal=principal,
            app_config=app_config,
            namespace=namespace,
            write=scope == "write",
            provider=provider,
        )
    except PluginAuthorizationError:
        return False
    return True


async def _ensure_admin_user(app: FastAPI) -> None:
    """Startup hook: handle first boot and migrate orphan threads otherwise.

    After admin creation, migrate orphan threads from the LangGraph
    store (metadata.user_id unset) to the admin account. This is the
    "no-auth → with-auth" upgrade path: users who ran DeerFlow without
    authentication have existing LangGraph thread data that needs an
    owner assigned.
        First boot (no admin exists):
            - Does NOT create any user accounts automatically.
            - The operator must visit ``/setup`` to create the first admin.

    Subsequent boots (admin already exists):
      - Runs the one-time "no-auth → with-auth" orphan thread migration for
        existing LangGraph thread metadata that has no user_id.

    No SQL persistence migration is needed: the four user_id columns
    (threads_meta, runs, run_events, feedback) only come into existence
    alongside the auth module via create_all, so freshly created tables
    never contain NULL-owner rows.
    """
    from sqlalchemy import select

    from app.gateway.deps import get_local_provider
    from deerflow.persistence.engine import get_session_factory
    from deerflow.persistence.user.model import UserRow

    try:
        provider = get_local_provider()
    except RuntimeError:
        # Auth persistence may not be initialized in some test/boot paths.
        # Skip admin migration work rather than failing gateway startup.
        logger.warning("Auth persistence not ready; skipping admin bootstrap check")
        return

    sf = get_session_factory()
    if sf is None:
        return

    admin_count = await provider.count_admin_users()

    if admin_count == 0:
        logger.info("=" * 60)
        logger.info("  First boot detected — no admin account exists.")
        logger.info("  Visit /setup to complete admin account creation.")
        logger.info("=" * 60)
        return

    # Admin already exists — run orphan thread migration for any
    # LangGraph thread metadata that pre-dates the auth module.
    async with sf() as session:
        stmt = select(UserRow).where(UserRow.system_role == "admin").limit(1)
        row = (await session.execute(stmt)).scalar_one_or_none()

    if row is None:
        return  # Should not happen (admin_count > 0 above), but be safe.

    admin_id = str(row.id)

    # LangGraph store orphan migration — non-fatal.
    # This covers the "no-auth → with-auth" upgrade path for users
    # whose existing LangGraph thread metadata has no user_id set.
    store = getattr(app.state, "store", None)
    if store is not None:
        try:
            migrated = await _migrate_orphaned_threads(store, admin_id)
            if migrated:
                logger.info("Migrated %d orphan LangGraph thread(s) to admin", migrated)
        except Exception:
            logger.exception("LangGraph thread migration failed (non-fatal)")


async def _iter_store_items(store, namespace, *, page_size: int = 500):
    """Paginated async iterator over a LangGraph store namespace.

    Replaces the old hardcoded ``limit=1000`` call with a cursor-style
    loop so that environments with more than one page of orphans do
    not silently lose data. Terminates when a page is empty OR when a
    short page arrives (indicating the last page).
    """
    offset = 0
    while True:
        batch = await store.asearch(namespace, limit=page_size, offset=offset)
        if not batch:
            return
        for item in batch:
            yield item
        if len(batch) < page_size:
            return
        offset += page_size


async def _migrate_orphaned_threads(store, admin_user_id: str) -> int:
    """Migrate LangGraph store threads with no user_id to the given admin.

    Uses cursor pagination so all orphans are migrated regardless of
    count. Returns the number of rows migrated.
    """
    migrated = 0
    async for item in _iter_store_items(store, ("threads",)):
        metadata = item.value.get("metadata", {})
        if not metadata.get("user_id"):
            metadata["user_id"] = admin_user_id
            item.value["metadata"] = metadata
            await store.aput(("threads",), item.key, item.value)
            migrated += 1
    return migrated


async def _warm_memory_retrieval(manager) -> None:
    """Rebuild the derived retrieval index without delaying Gateway readiness."""
    try:
        rebuilt = await asyncio.to_thread(manager.warm_retrieval)
        if rebuilt:
            logger.info("Memory retrieval index rebuilt successfully")
        else:
            logger.warning("Memory retrieval index rebuild failed; scoped searches will retry lazily")
    except Exception:
        logger.warning("Memory retrieval index rebuild skipped", exc_info=True)


async def _shutdown_runs_and_memory(*, drain_runs: Callable[[], Awaitable[None]] | None, retrieval_warm_finished: bool, lifecycle: GatewayLifecycle | None = None) -> None:
    if drain_runs is not None:
        try:
            await drain_runs()
        except Exception:
            logger.exception("Failed to drain in-flight runs before memory shutdown")

    # Keep observations active for finalizing runs, but not for detached
    # system-model callbacks triggered by the memory flush.
    try:
        from deerflow.extensions.notify import suspend_extension_system_observations

        suspend_extension_system_observations()
    except Exception:
        logger.debug("Failed to suspend extension system observations (non-fatal)", exc_info=True)

    await _shutdown_memory_backend(retrieval_warm_finished=retrieval_warm_finished, lifecycle=lifecycle)


def _close_idle_memory_backend(manager) -> None:
    """Close *manager* unless its own workers may still use the storage.

    A flush timeout only ends the wait: the daemon thread keeps running. Queued
    updates count as well, because a flush thread or timer can still pick them up.
    An unreadable state is treated as busy.
    """
    snapshot = manager.drain_snapshot()
    if snapshot.is_processing or snapshot.processing_updates or snapshot.pending_updates:
        logger.warning(
            "Memory updates still running after the shutdown budget (processing=%d, pending=%d); leaving backend open",
            snapshot.processing_updates,
            snapshot.pending_updates,
        )
        return
    from deerflow.agents.memory import detach_memory_manager

    # A later lifespan in this process must not reuse the closed instance.
    detach_memory_manager(manager)
    manager.close()


async def _shutdown_memory_backend(*, retrieval_warm_finished: bool, lifecycle: GatewayLifecycle | None = None) -> None:
    """Resolve, drain, and close memory within the caller's cancellation shield.

    The loaded backends decide, not ``memory.enabled``: a reload that disables
    memory leaves queued updates behind. A process without a backend builds none.
    ``get_memory_manager`` then applies reloaded judging settings before the flush.

    Drains and closes both the active process-wide singleton and any cached
    isolated-snapshot managers within the shared ``shutdown_flush`` budget.
    Isolated managers are atomically detached before flushing so concurrent GC
    finalizers cannot close them mid-flush or double-close them. Backend
    ``close()`` overrides must be quick or internally bounded: unlike
    ``shutdown_flush``, close has no host timeout and is drained even on cancellation.
    """
    manager = None
    isolated_managers: list[Any] = []
    try:
        app_cfg: AppConfig = await asyncio.to_thread(get_app_config)
        from deerflow.agents.memory import get_memory_manager, peek_memory_manager
        from deerflow.agents.memory.manager import detach_isolated_memory_managers

        flush_timeout = app_cfg.memory.shutdown_flush_timeout_seconds
        drain_finished = True
        if lifecycle is not None:
            remaining_timeout = await lifecycle.join_memory_flush(flush_timeout)
            drain_finished = remaining_timeout is not None
            flush_timeout = remaining_timeout if drain_finished else 0.0
        budget = float(flush_timeout) if isinstance(flush_timeout, (int, float)) and not isinstance(flush_timeout, bool) and math.isfinite(flush_timeout) else None
        deadline = (time.monotonic() + max(0.0, budget)) if budget is not None else None

        if not drain_finished:
            logger.warning("Memory drain still running at shutdown deadline; leaving backend open")
        elif peek_memory_manager() is not None:
            try:
                manager = await asyncio.to_thread(get_memory_manager)
            except Exception:
                logger.exception("Failed to flush memory queue on shutdown")

        # Atomically claim exclusive ownership of any isolated-snapshot
        # managers BEFORE the primary flush begins so snapshot GC during the
        # flush window cannot close them out from under shutdown.
        isolated_managers = await asyncio.to_thread(detach_isolated_memory_managers, exclude=manager)

        if manager is not None:
            try:
                completed = await asyncio.to_thread(manager.shutdown_flush, flush_timeout)
                if completed:
                    logger.info("Memory queue flush completed within %.1fs", flush_timeout)
                else:
                    logger.warning(
                        "Memory queue flush did not finish (budget %.1fs); remaining updates may be lost",
                        flush_timeout,
                    )
            except Exception:
                logger.exception("Failed to flush memory queue on shutdown")

        for iso_manager in isolated_managers:
            remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0
            if remaining <= 0.0:
                logger.warning(
                    "Memory queue flush budget exhausted before flushing isolated backend %s; remaining updates may be lost",
                    type(iso_manager).__name__,
                )
                continue
            try:
                completed = await asyncio.to_thread(iso_manager.shutdown_flush, remaining)
                if not completed:
                    logger.warning(
                        "Isolated memory backend %s queue flush did not finish (budget %.1fs); remaining updates may be lost",
                        type(iso_manager).__name__,
                        remaining,
                    )
            except Exception:
                logger.exception("Failed to flush isolated memory backend %s on shutdown", type(iso_manager).__name__)
    except Exception:
        logger.exception("Failed to flush memory queue on shutdown")
    finally:
        if callable(getattr(manager, "close", None)) and retrieval_warm_finished:
            try:
                await asyncio.to_thread(_close_idle_memory_backend, manager)
            except Exception:
                logger.exception("Failed to close memory backend on shutdown")

        for iso_manager in isolated_managers:
            if not callable(getattr(iso_manager, "close", None)):
                continue
            try:
                await asyncio.to_thread(_close_idle_memory_backend, iso_manager)
            except Exception:
                logger.exception("Failed to close isolated memory backend %s on shutdown", type(iso_manager).__name__)


async def _run_startup_trash_sweep(app: FastAPI, startup_config) -> None:
    """One trash retention sweep at gateway startup (Phase-2 spec §8.3).

    Runs beside the lazy trigger on the trash listing — no daemon, no
    scheduler (§15.9). Sweeps every user (``user_id=None``) with the
    configured retention window, including the full reconciliation. A sweep
    failure is logged and never blocks gateway readiness; on shutdown the
    lifespan gives it a bounded graceful-completion budget, then cancels an
    overrun while draining any already-started file reconciliation before
    teardown continues.
    """
    try:
        from deerflow.config.paths import get_paths
        from deerflow.config.projects_config import ProjectsConfig
        from deerflow.projects.trash import run_trash_retention_sweep

        project_document_repo = getattr(app.state, "project_document_repo", None)
        if project_document_repo is None:
            return
        projects_config = getattr(startup_config, "projects", None)
        retention_days = projects_config.trash_retention_days if projects_config is not None else ProjectsConfig().trash_retention_days
        sweep_report = await run_trash_retention_sweep(project_document_repo, get_paths(), retention_days=retention_days, user_id=None)
        if sweep_report.purged or sweep_report.orphans_removed or sweep_report.staging_removed or sweep_report.content_missing:
            logger.info(
                "Trash retention sweep: purged=%d failures=%d orphans=%d staging=%d content_missing=%d",
                sweep_report.purged,
                sweep_report.purge_failures,
                sweep_report.orphans_removed,
                sweep_report.staging_removed,
                len(sweep_report.content_missing),
            )
    except Exception:
        logger.warning("Trash retention sweep skipped", exc_info=True)


async def _run_startup_queued_upload_sweep(app: FastAPI) -> None:
    try:
        from app.gateway.run_input_cleanup import cleanup_abandoned_queued_uploads
        from deerflow.config.paths import get_paths

        store = getattr(app.state, "run_store", None)
        if store is not None:
            removed = await cleanup_abandoned_queued_uploads(store, get_paths())
            if removed:
                logger.info("Removed %d abandoned queued upload stage(s)", removed)
    except Exception:
        logger.warning("Queued upload stage cleanup skipped", exc_info=True)


async def _run_startup_storage_sweeps(app: FastAPI, startup_config) -> None:
    await asyncio.gather(_run_startup_trash_sweep(app, startup_config), _run_startup_queued_upload_sweep(app))


async def _shutdown_startup_trash_sweep(app: FastAPI) -> None:
    """Grace-budgeted shutdown for the background startup sweep (§8.3).

    Waits ``_SHUTDOWN_HOOK_TIMEOUT_SECONDS`` for graceful completion, then
    cancels an overrun. That budget is not a hard upper bound for this hook:
    reconciliation runs in executor threads that cannot be safely killed, so
    cancellation drains any already-started filesystem worker before returning.
    This keeps the sweep's file ownership intact until the teardown below can
    safely dispose the document repo and DB engine.
    """
    task = getattr(app.state, "startup_trash_sweep_task", None)
    if task is None or task.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS)
    except TimeoutError:
        # Cancellation prevents later sweep stages from starting, but an
        # executor-backed reconciliation that already started drains before
        # ``CancelledError`` reaches this task. The final await may therefore
        # exceed the graceful-completion budget; detaching that worker would
        # reintroduce teardown/file-mutation overlap. A ``cancel()`` that
        # returns False means the sweep finished inside the window between the
        # deadline firing and this call — report that as the late finish it is.
        cancelled = task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if cancelled:
            logger.warning(
                "Startup trash sweep exceeded %.1fs during shutdown; cancelled and drained before proceeding with worker exit.",
                _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        else:
            logger.info(
                "Startup trash sweep finished just after the %.1fs shutdown budget; proceeding with worker exit.",
                _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
    except Exception:
        logger.exception("Startup trash sweep failed during shutdown")


async def _shutdown_scheduled_task_service(app: FastAPI) -> None:
    """Bound scheduler stop so a stuck poll cannot block Gateway exit.

    ``asyncio.wait_for`` cancels the ``stop()`` coroutine at the deadline.
    If the scheduler is already stuck inside an iteration, its owned poll task
    may remain pending until event-loop teardown; this helper bounds Gateway
    shutdown latency rather than promising completion of stuck scheduler work.
    """
    service = getattr(app.state, "scheduled_task_service", None)
    if service is None:
        return
    try:
        await asyncio.wait_for(service.stop(), timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Scheduled task service shutdown exceeded %.1fs; proceeding with worker exit.",
            _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.exception("Failed to stop scheduled task service")


async def _shutdown_subagent_batch_service(app: FastAPI) -> None:
    """Bound durable subagent batch stop so Gateway exit cannot hang forever."""
    service = getattr(app.state, "subagent_batch_service", None)
    if service is None:
        return
    app.state.subagent_batches_available = False
    try:
        await asyncio.wait_for(service.stop(), timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Subagent batch service shutdown exceeded %.1fs; proceeding with worker exit.",
            _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.exception("Failed to stop subagent batch service")
    finally:
        from deerflow.subagents.batch_runtime import set_subagent_batch_submitter

        set_subagent_batch_submitter(None)


async def _load_credentials_cipher(startup_config: AppConfig):
    """Load the at-rest credentials cipher when an enabled feature stores credentials, else ``None``.

    Without ``DEER_FLOW_CREDENTIALS_KEY`` the first load creates
    ``{base_dir}/.credentials_key``, so it runs in a worker thread. The startup
    gate has already refused a malformed environment key; a key file that
    cannot be read or created leaves stored credentials unavailable (the
    behaviour before the key existed) instead of failing the Gateway.
    """
    from app.gateway.deps import credentials_key_consumers

    if not credentials_key_consumers(startup_config):
        return None
    from deerflow.config import credentials_key

    try:
        return await asyncio.to_thread(credentials_key.get_credentials_cipher)
    except Exception:
        logger.exception("Failed to load the credentials encryption key; stored channel connection credentials stay unavailable")
        return None


def _scheduled_task_notification_repos(startup_config: AppConfig, credentials_cipher=None):
    """Return ``(connection_repo, notification_repo)`` for the scheduled-run outbox (issue #4254).

    Both are None unless channel connections are enabled, because the completion
    hook resolves the task owner's bound IM identities through them.
    """
    connection_config = getattr(startup_config, "channel_connections", None)
    if connection_config is None or not getattr(connection_config, "enabled", False):
        return None, None

    from deerflow.persistence.channel_connections import ChannelConnectionRepository
    from deerflow.persistence.engine import get_session_factory
    from deerflow.persistence.notification_deliveries import NotificationDeliveryRepository

    session_factory = get_session_factory()
    if session_factory is None:
        return None, None
    return ChannelConnectionRepository(session_factory, cipher=credentials_cipher), NotificationDeliveryRepository(session_factory)


async def _start_scheduled_task_notification_delivery(app: FastAPI, startup_config: AppConfig, notification_repo, connection_repo) -> None:
    """Start the delivery side of the scheduled-run outbox, or switch its enqueue side off.

    The scheduler only enqueues; this worker polls due rows and pushes them through
    the owning channel's proactive send path. Enqueue and delivery stay active
    together: writing outbox rows with no worker or channel service would leave a
    silent backlog, so the enqueue side is detached when delivery cannot start.
    """
    scheduled_task_service = getattr(app.state, "scheduled_task_service", None)
    if notification_repo is None:
        return

    from app.channels.service import get_channel_service

    channel_service = get_channel_service()
    if channel_service is None:
        logger.warning("channel_connections.enabled but no channel service is running; disabling scheduled-task IM notification enqueue to avoid a write-only outbox")
        if scheduled_task_service is not None:
            scheduled_task_service.detach_notification_outbox()
        return

    try:
        from app.scheduler.notification_delivery import NotificationDeliveryWorker
        from deerflow.persistence.engine import get_session_factory
        from deerflow.persistence.run import RunRepository
        from deerflow.persistence.user.im_notifications import ImNotificationPreferencesRepository

        run_repo = RunRepository(get_session_factory())

        async def resolve_run_summary(run_id: str, user_id: str | None) -> str | None:
            # Scoped to the outbox row's owner so a stale row
            # can never pull another user's run content.
            row = await run_repo.get(run_id, user_id=user_id)
            return row.get("last_ai_message") if row else None

        async def resolve_human_input_pending(delivery: dict[str, Any]) -> bool | None:
            payload = delivery.get("payload") or {}
            thread_id = payload.get("thread_id")
            request_id = payload.get("request_id")
            owner_user_id = delivery.get("owner_user_id")
            if not isinstance(thread_id, str) or not thread_id:
                return False
            thread_store = getattr(app.state, "thread_store", None)
            if thread_store is not None and owner_user_id:
                thread_meta = await thread_store.get(thread_id, user_id=owner_user_id)
                if thread_meta is None:
                    return False
            checkpointer = getattr(app.state, "checkpointer", None)
            if checkpointer is None:
                return True
            from types import SimpleNamespace

            from app.gateway.context_usage import _load_checkpoint_messages
            from app.gateway.services import build_thread_checkpoint_state_accessor
            from deerflow.agents.human_input import extract_unanswered_human_input_request
            from deerflow.runtime.user_context import reset_current_user, set_current_user

            owner_token = set_current_user(SimpleNamespace(id=owner_user_id)) if isinstance(owner_user_id, str) and owner_user_id else None
            try:
                accessor, checkpoint_config = await build_thread_checkpoint_state_accessor(
                    SimpleNamespace(app=app, headers={}, state=SimpleNamespace(), cookies={}),
                    thread_id=thread_id,
                )
                messages = await _load_checkpoint_messages(accessor, checkpoint_config)
            finally:
                if owner_token is not None:
                    reset_current_user(owner_token)
            current_request = extract_unanswered_human_input_request(messages)
            if current_request is None:
                return False
            if isinstance(request_id, str) and request_id and current_request.get("request_id") != request_id:
                return False
            return True

        prefs_repo = ImNotificationPreferencesRepository(get_session_factory())
        coordination = getattr(app.state, "coordination_workers", None)
        worker = NotificationDeliveryWorker(
            delivery_repo=notification_repo,
            resolve_channel=channel_service.get_channel,
            resolve_run_summary=resolve_run_summary,
            # Delivery can run up to a day after enqueue; the worker re-checks
            # that the target is still one of the owner's connected identities.
            # Both repositories come from the same session factory, so the
            # connection repository is present whenever the outbox one is.
            resolve_connections=connection_repo.list_connections,
            # Under channels.leader_lease, rows for a provider whose transport
            # another instance holds are left to that instance.
            excluded_providers=getattr(channel_service, "notification_excluded_providers", None),
            resolve_notification_preferences=prefs_repo.get,
            resolve_notification_event_preferences=prefs_repo.get_event_preferences,
            resolve_human_input_pending=resolve_human_input_pending,
            read_coordination_artifact=coordination.repo.read_artifact if coordination is not None else None,
            poll_interval_seconds=startup_config.scheduler.poll_interval_seconds,
            # Language of notices whose owner has no UI language preference.
            default_locale=startup_config.channel_connections.notification_locale,
        )
        await worker.start()
    except Exception:
        if scheduled_task_service is not None:
            scheduled_task_service.detach_notification_outbox()
        raise
    app.state.notification_delivery_worker = worker


async def _close_computer_sessions() -> None:
    try:
        from deerflow.computer import get_computer_session_manager

        closed = await get_computer_session_manager().close_all()
        if closed:
            logger.info("Closed %d computer session(s)", closed)
    except Exception:
        logger.exception("Failed to close computer sessions")


@asynccontextmanager
async def _scoped_pending_extensions(app: FastAPI) -> AsyncGenerator[None, None]:
    """Scope Gateway startup services to candidate extensions before global publish."""
    if getattr(app.state, "_extensions_pending_publish", False):
        from deerflow.extensions import bind_agent_build_extensions

        with bind_agent_build_extensions(app.state.extensions):
            yield
    else:
        yield


def _commit_gateway_startup(app: FastAPI, bind_state: _GatewaySandboxBindState) -> None:
    """Publish deferred extensions and confirm provisional sandbox adoption once startup succeeds."""
    if getattr(app.state, "_extensions_pending_publish", False):
        from deerflow.extensions import initialize_runtime_diagnostics, set_loaded_extensions

        set_loaded_extensions(app.state.extensions)
        app.state.extension_diagnostics = initialize_runtime_diagnostics(list(app.state.extension_diagnostics))
        app.state._extensions_pending_publish = False
    if bind_state.adopted_here and bind_state.binding is not None:
        from deerflow.sandbox.sandbox_provider import _confirm_sandbox_binding_adoption

        _confirm_sandbox_binding_adoption(bind_state.binding)
        bind_state.adopted_here = False
    bind_state.startup_committed = True


async def _warm_gateway_memory(startup_config: AppConfig, *, app: FastAPI | None = None) -> asyncio.Task[None] | None:
    """Kick off background retrieval warm-up and tiktoken warm-up."""
    retrieval_warm_task: asyncio.Task[None] | None = None
    startup_memory_manager = None
    memory_cfg = getattr(startup_config, "memory", None)
    memory_enabled = getattr(memory_cfg, "enabled", False)
    pending_extensions = None
    if app is not None and getattr(app.state, "_extensions_pending_publish", False):
        from deerflow.extensions import LoadedExtensions

        candidate = getattr(app.state, "extensions", None)
        manager_class = getattr(memory_cfg, "manager_class", None)
        if isinstance(candidate, LoadedExtensions) and isinstance(manager_class, str) and any(name == manager_class for _, (name, _, _) in candidate.memory_backends):
            pending_extensions = candidate

    if memory_enabled is True:
        from deerflow.agents.memory import (
            MemoryBackendFactoryError,
            MemoryBackendResolutionError,
            get_memory_manager,
        )

        # An explicit, unresolvable memory backend (or a failing/misconfigured
        # backend factory or from_config) stops startup: memory is persistent
        # state, so booting with a broken backend selector would only fail
        # mid-conversation. Operational warm-up errors below stay non-fatal warnings.
        try:
            if pending_extensions is not None:
                startup_memory_manager = await asyncio.to_thread(get_memory_manager, extensions=pending_extensions)
            else:
                startup_memory_manager = await asyncio.to_thread(get_memory_manager)
        except (MemoryBackendResolutionError, MemoryBackendFactoryError, TypeError, ValueError) as exc:
            app_state = getattr(app, "state", None)
            failed = sorted({d.source for d in getattr(app_state, "extension_diagnostics", None) or () if d.level == "error"})
            detail = f"; extensions that failed to load: {', '.join(failed)}" if failed and "extensions that failed to load:" not in str(exc) else ""
            raise RuntimeError(f"Gateway startup stopped: {exc}{detail}") from exc
        except Exception:
            startup_memory_manager = None
            logger.warning("Memory retrieval index rebuild skipped", exc_info=True)

        if startup_memory_manager is not None:
            try:
                warm_retrieval = getattr(startup_memory_manager, "warm_retrieval", None)
                if callable(warm_retrieval):
                    retrieval_warm_task = asyncio.create_task(
                        _warm_memory_retrieval(startup_memory_manager),
                        name="memory-retrieval-warm-up",
                    )
            except Exception:
                logger.warning("Memory retrieval index rebuild skipped", exc_info=True)
    elif memory_enabled:
        # Preserve non-fatal behavior for minimal test stubs (e.g. MagicMock
        # startup_config whose .memory.enabled is truthy rather than True).
        try:
            from deerflow.agents.memory import get_memory_manager

            startup_memory_manager = await asyncio.to_thread(get_memory_manager)
            warm_retrieval = getattr(startup_memory_manager, "warm_retrieval", None)
            if callable(warm_retrieval):
                retrieval_warm_task = asyncio.create_task(
                    _warm_memory_retrieval(startup_memory_manager),
                    name="memory-retrieval-warm-up",
                )
        except Exception:
            logger.warning("Memory retrieval index rebuild skipped", exc_info=True)
    else:
        logger.info("Memory is disabled; skipping retrieval index rebuild")

    # Pre-warm tiktoken encoding cache so the first memory-injection request
    # never blocks on the BPE data download (which hits an OpenAI/Azure URL
    # that may be unreachable in restricted networks — see issue #3402).
    # Warm-up runs via the manager's `warm()` tier-3 hook. DeerMem.warm re-checks
    # token_counting=="char" and returns early, so char-mode backends never touch
    # tiktoken (avoids even the 5s probe in network-restricted deployments - see
    # issue #3429). A backend with nothing to warm (e.g. noop) returns None from
    # the base default -- log "skipping" instead of the misleading "warmed
    # successfully" so the log reflects what actually happened.
    if memory_enabled and startup_memory_manager is not None:
        try:
            warmed = await asyncio.wait_for(
                asyncio.to_thread(startup_memory_manager.warm),
                timeout=5,
            )
            if warmed is None:
                logger.info("Memory backend %s has nothing to warm; skipping tiktoken warm-up", type(startup_memory_manager).__name__)
            elif warmed:
                logger.info("tiktoken encoding cache warmed successfully")
            else:
                logger.warning("tiktoken encoding cache warm-up failed; token counting will use character-based fallback until tiktoken loads successfully")
        except TimeoutError:
            logger.warning("tiktoken encoding cache warm-up timed out; token counting will use character-based fallback until tiktoken loads successfully")
        except Exception:
            logger.warning("tiktoken warm-up skipped", exc_info=True)
        except BaseException:
            if retrieval_warm_task is not None and not retrieval_warm_task.done():
                retrieval_warm_task.cancel()
                with suppress(BaseException):
                    await retrieval_warm_task
            raise

    return retrieval_warm_task


@asynccontextmanager
async def _runtime_with_mcp_pool_shutdown(
    app: FastAPI,
    startup_config: AppConfig,
    *,
    bind_state: _GatewaySandboxBindState | None = None,
    defer_startup_commit: bool = False,
) -> AsyncGenerator[Callable[[], Awaitable[None]] | None, None]:
    """Bind startup sandbox config, then close MCP transports and initialized sandboxes on shutdown."""
    signal_handlers = ExitStack()
    if bind_state is None:
        bind_state = _GatewaySandboxBindState()
    bind_state.runtime_entered = True
    try:
        if bind_state.completed:
            sandbox_binding = bind_state.binding
        else:
            sandbox_binding, _installed = await _bind_gateway_sandbox_config(
                app,
                startup_config,
                state=bind_state,
                provisional_reuse=True,
            )
        if sandbox_binding is not None:
            logger.info(
                "Bound sandbox provider=%s factory=%s capabilities=(isolated_bash=%s, prewarm=%s, lark_cli=%s)",
                sandbox_binding.provider_id or "custom",
                sandbox_binding.factory_path,
                sandbox_binding.capabilities.supports_isolated_bash,
                sandbox_binding.capabilities.supports_prewarm,
                sandbox_binding.capabilities.lark_cli_runtime_mode,
            )
        ownership = getattr(getattr(startup_config, "sandbox", None), "ownership", None)
        if ownership is not None and ownership.redis_mode == "cluster":
            # Discover Redis slots before async request handlers can cold-start the provider.
            from deerflow.sandbox import sandbox_provider as _sandbox_provider_mod

            warmup_fn = _sandbox_provider_mod._get_sandbox_provider_for_host_warmup if get_sandbox_provider is _sandbox_provider_mod.get_sandbox_provider else get_sandbox_provider
            provider = await await_drained(asyncio.to_thread(warmup_fn))
            signal_handlers.enter_context(provider.gateway_signal_handlers())
        async with langgraph_runtime(app, startup_config) as drain_runs:
            if not defer_startup_commit:
                _commit_gateway_startup(app, bind_state)
            yield drain_runs
    finally:
        # Only close shared session pools and unconditionally shut down the
        # process-wide sandbox provider once startup has committed (for direct
        # callers when ``langgraph_runtime`` yields; for ``_gateway_lifespan``
        # once all startup services succeed right before serving). If startup
        # fails or is cancelled earlier:
        # - if this Gateway installed a brand-new binding, atomically check
        #   pending/confirmed adopters under ``_provider_lock`` via
        #   ``_shutdown_unadopted_sandbox_binding()`` so an embedded client that
        #   adopted the binding (and may have already constructed the provider)
        #   keeps both intact, while an unadopted binding/provider is cleanly
        #   torn down;
        # - if this Gateway provisionally reused an existing binding, release
        #   that adoption only so the running host keeps its provider, binding,
        #   and shared sessions intact;
        # - a rejected bind leaves everything untouched.
        should_close_sessions = bind_state.startup_committed
        should_shutdown_sandbox = bind_state.startup_committed
        should_cleanup_failed_install = not bind_state.startup_committed and bind_state.installed_here and bind_state.binding is not None
        should_release_adoption = not bind_state.startup_committed and not bind_state.installed_here and bind_state.adopted_here and bind_state.binding is not None
        try:
            if should_close_sessions:
                # RunManager drains active graph tasks by the time langgraph_runtime exits.
                # Those tasks can still acquire new MCP sessions during earlier
                # shutdown hooks, so closing the pool inside the runtime leaves fresh
                # owner tasks and transports alive after the only close pass.
                try:
                    from deerflow.mcp.session_pool import get_session_pool

                    async def _close_mcp_sessions() -> None:
                        try:
                            await get_session_pool().close_all()
                        except Exception:
                            logger.error("Failed to close MCP sessions", exc_info=True)

                    await asyncio.wait_for(
                        asyncio.gather(
                            _close_mcp_sessions(),
                            _close_computer_sessions(),
                            return_exceptions=True,
                        ),
                        timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    logger.warning(
                        "MCP and computer session shutdown exceeded %.1fs; proceeding with worker exit.",
                        _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
                    )
                except Exception:
                    logger.exception("Failed to close MCP sessions")
        finally:
            # Lazy tool initialization may run off the main thread, where a
            # provider cannot install signal handlers. Sync
            # ``app.state.sandbox_binding`` in ``finally`` so cancellation after
            # ``await_drained`` completes never leaves a stale state reference
            # while preserving retry state on shutdown failure.
            try:
                if should_shutdown_sandbox:
                    from deerflow.sandbox.sandbox_provider import shutdown_sandbox_provider

                    await await_drained(asyncio.to_thread(shutdown_sandbox_provider))
                elif should_cleanup_failed_install:
                    from deerflow.sandbox.sandbox_provider import _shutdown_unadopted_sandbox_binding

                    binding = bind_state.binding
                    bind_state.installed_here = False
                    assert binding is not None
                    await await_drained(asyncio.to_thread(_shutdown_unadopted_sandbox_binding, binding))
                elif should_release_adoption:
                    await _rollback_gateway_sandbox_bind(app, bind_state)
            except Exception:
                logger.exception("Failed to shut down sandbox provider")
            finally:
                if should_shutdown_sandbox:
                    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

                    active = get_active_sandbox_binding()
                    if active is not bind_state.binding:
                        app.state.sandbox_binding = None
                        app.state._sandbox_binding_source = None
                    elif bind_state.binding is not None:
                        app.state.sandbox_binding = bind_state.binding
                elif should_cleanup_failed_install:
                    if getattr(app.state, "sandbox_binding", None) is bind_state.binding:
                        app.state.sandbox_binding = None
                        app.state._sandbox_binding_source = None
                signal_handlers.close()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    # Claim sandbox shutdown before any startup step can build a provider: a
    # provider built on the event-loop thread would otherwise install SIGTERM/
    # SIGINT handlers that destroy every sandbox before uvicorn starts the run
    # drain. `_runtime_with_mcp_pool_shutdown` closes the provider afterwards.
    bind_state = _GatewaySandboxBindState()
    with hold_sandbox_shutdown_ownership():
        try:
            async with _gateway_lifespan(app, bind_state=bind_state):
                yield
        finally:
            if not bind_state.runtime_entered:
                await _rollback_gateway_sandbox_bind(app, bind_state)


@asynccontextmanager
async def _gateway_lifespan(
    app: FastAPI,
    *,
    bind_state: _GatewaySandboxBindState | None = None,
) -> AsyncGenerator[None, None]:
    if bind_state is None:
        bind_state = _GatewaySandboxBindState()
    # Load config, bind startup sandbox config before committing singletons or
    # mutating process-wide capacity, and check necessary environment variables
    # at startup.
    # `startup_config` is a local snapshot used only for one-shot bootstrap
    # work (logging level, langgraph_runtime engines, channels). Request-time
    # config resolution always routes through `get_app_config()` in
    # `app/gateway/deps.py::get_config()` so `config.yaml` edits become
    # visible without a process restart. We deliberately do NOT cache this
    # snapshot on `app.state` to keep that contract enforceable.
    try:
        startup_config = await _load_and_bind_gateway_startup_config(
            app,
            load_config=get_app_config,
            state=bind_state,
        )
        from deerflow.config.subagent_batches_config import SubagentBatchesConfig
        from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
        from deerflow.subagents.capacity import configure_subagent_execution_capacity

        subagent_runtime_config = getattr(startup_config, "subagent_runtime", None)
        if not isinstance(subagent_runtime_config, SubagentRuntimeConfig):
            subagent_runtime_config = SubagentRuntimeConfig()
        subagent_batches_config = getattr(startup_config, "subagent_batches", None)
        if not isinstance(subagent_batches_config, SubagentBatchesConfig):
            subagent_batches_config = SubagentBatchesConfig()
        configure_subagent_execution_capacity(subagent_runtime_config)
        configure_logging(startup_config)
        ensure_browser_runtime_available(startup_config)
        logger.info("Configuration loaded successfully")
        warn_if_auth_disabled_enabled()
        hitl_approval = getattr(startup_config, "hitl_approval", None)
        if getattr(hitl_approval, "enabled", False) is not True:
            logger.warning("hitl_approval is not enabled. Tool calls can execute without runtime human review. Set hitl_approval.enabled to true in config.yaml to enable tool approvals. See docs/guide/skills-and-tools.md.")
        warn_if_computer_use_unavailable(startup_config)
        extensions = getattr(startup_config, "extensions", None)
        if extensions is not None:
            warn_raw_cua_driver_mcp(extensions.get_enabled_mcp_servers(), source="config")
    except Exception as e:
        from deerflow.runtime.checkpoint_mode import CheckpointModeReconfigurationError

        if isinstance(e, CheckpointModeReconfigurationError):
            raise
        error_msg = f"Failed to load configuration during gateway startup: {e}"
        logger.exception(error_msg)
        raise RuntimeError(error_msg) from e
    config = get_gateway_config()
    logger.info(f"Starting API Gateway on {config.host}:{config.port}")

    from deerflow.skills.projection import ensure_public_skill_projection

    public_projection_ready = await asyncio.to_thread(ensure_public_skill_projection, app_config=startup_config)
    if public_projection_ready:
        logger.info("Ensured the public skill projection; user projections repair lazily on sandbox acquire")

    # Agent observability (Monocle). Off by default; enabled with
    # MONOCLE_TRACING. Initialized here at startup — not at import time — so a
    # plain `import deerflow.agents` never installs a process-global tracer.
    # Unlike LangSmith/Langfuse, whose validation failures abort the agent run,
    # a bad Monocle config only logs: the Gateway keeps serving without tracing.
    try:
        setup_monocle_tracing_if_enabled()
    except Exception:  # observability must never break startup
        logger.exception("Monocle tracing setup failed; continuing without it")

    # Warm memory manager BEFORE starting background services (scheduler,
    # channels, MCP tasks, subagent batches) so cancellation during warm-up
    # never leaves started services unstopped. LangfuseMemoryCallbacks reads
    # get_loaded_extensions() dynamically, so both new and pre-existing cached
    # managers observe deferred extensions immediately once startup commits.
    retrieval_warm_task = await _warm_gateway_memory(startup_config, app=app)

    try:
        removed_upload_staging_files = await asyncio.to_thread(cleanup_stale_upload_staging_files)
        if removed_upload_staging_files:
            logger.info("Removed %d stale upload staging file(s)", removed_upload_staging_files)
    except Exception:
        logger.warning("Upload staging file cleanup skipped", exc_info=True)

    # Initialize LangGraph runtime components (StreamBridge, RunManager, checkpointer, store)
    from app.gateway.mcp_oauth_tokens import mcp_oauth_token_persistence
    from app.gateway.personal_mcp_access import personal_mcp_authority

    async with (
        personal_mcp_authority(),
        mcp_oauth_token_persistence(startup_config),
        _scoped_pending_extensions(app),
        _runtime_with_mcp_pool_shutdown(app, startup_config, bind_state=bind_state, defer_startup_commit=True) as drain_runs,
    ):
        logger.info("LangGraph runtime initialised")

        # Check admin bootstrap state and migrate orphan threads after admin exists.
        # Must run AFTER langgraph_runtime so app.state.store is available for thread migration
        await _ensure_admin_user(app)

        # Run both storage sweeps after their repositories are ready, without
        # delaying gateway readiness. Shutdown drains in-flight writes before
        # tearing the runtime down.
        app.state.startup_trash_sweep_task = asyncio.create_task(_run_startup_storage_sweeps(app, startup_config))

        # Best-effort per-document summary generation.
        # Workers start only when projects.summaries_enabled is true; the
        # write routes' enqueue is a no-op otherwise. Needs the session
        # factory and paths, both ready after langgraph_runtime.
        try:
            from deerflow.config.paths import get_paths
            from deerflow.persistence.engine import get_session_factory
            from deerflow.projects.summaries import init_summary_generator

            _summary_sf = get_session_factory()
            if _summary_sf is not None:
                summary_generator = init_summary_generator(session_factory=_summary_sf, paths=get_paths(), app_config=startup_config)
                await summary_generator.start()
                app.state.summary_generator = summary_generator
        except Exception:
            logger.exception("Failed to start summary generation workers")

        # At-rest credentials cipher (DEER_FLOW_CREDENTIALS_KEY) shared by every
        # ChannelConnectionRepository this process builds; None when no enabled
        # feature stores credentials.
        credentials_cipher = await _load_credentials_cipher(startup_config)
        app.state.credentials_cipher = credentials_cipher

        # Enqueue side of the scheduled-run notification outbox (issue #4254).
        # It only needs the durable table, so it is wired with the scheduler;
        # the delivery worker starts after the channel service, further down.
        notification_connection_repo = scheduled_notification_repo = None
        try:
            notification_connection_repo, scheduled_notification_repo = _scheduled_task_notification_repos(startup_config, credentials_cipher)
        except Exception:
            logger.exception("Failed to prepare the scheduled-task notification outbox")

        try:
            from app.gateway.services import launch_scheduled_thread_run
            from app.scheduler import ScheduledTaskService

            if getattr(app.state, "scheduled_task_repo", None) is not None and getattr(app.state, "scheduled_task_run_repo", None) is not None:
                scheduled_task_service = ScheduledTaskService(
                    task_repo=app.state.scheduled_task_repo,
                    task_run_repo=app.state.scheduled_task_run_repo,
                    launch_run=lambda **kwargs: launch_scheduled_thread_run(app=app, **kwargs),
                    poll_interval_seconds=startup_config.scheduler.poll_interval_seconds,
                    lease_seconds=startup_config.scheduler.lease_seconds,
                    max_concurrent_runs=startup_config.scheduler.max_concurrent_runs,
                    max_concurrent_runs_per_user=startup_config.scheduler.max_concurrent_runs_per_user,
                    queue_timeout_seconds=startup_config.scheduler.queue_timeout_seconds,
                    multi_instance=startup_config.scheduler.multi_instance,
                    run_lease_grace_seconds=startup_config.run_ownership.grace_seconds,
                    connection_repo=notification_connection_repo,
                    notification_repo=scheduled_notification_repo,
                )
                app.state.scheduled_task_service = scheduled_task_service
                if startup_config.scheduler.enabled:
                    await scheduled_task_service.start()
        except Exception:
            logger.exception("Failed to initialize scheduled task service")
            # If an enabled scheduler rejects start(), keep that rejection as a
            # lifespan failure instead of exposing a half-started service.
            if startup_config.scheduler.enabled:
                raise

        # Start IM channel service only after scheduler recovery succeeds, so a
        # fail-closed scheduler startup cannot strand channel-owned tasks before
        # the lifespan reaches its normal shutdown boundary.
        try:
            from app.channels.service import start_channel_service

            # Closure over `app` (mirrors ScheduledTaskService's `launch_run`
            # above) rather than resolving `app.state.stream_bridge` here
            # directly: `stream_bridge` is a STARTUP_ONLY_FIELDS singleton set
            # once, above, by `langgraph_runtime(app, startup_config)`, so
            # either shape is safe by construction — the closure is just the
            # more defensive/consistent-with-precedent form, and it is what
            # ChannelManager's follow-up-drain watcher (issue #4121 Slice 2)
            # uses to reach the same StreamBridge every other run consumer
            # goes through `get_stream_bridge(request)` for.
            coordination = getattr(app.state, "coordination_workers", None)
            channel_service = await start_channel_service(
                startup_config,
                get_stream_bridge=lambda: getattr(app.state, "stream_bridge", None),
                dispatch_coordination_task=coordination.dispatch_bound_channel if coordination is not None and scheduled_notification_repo is not None else None,
                credentials_cipher=credentials_cipher,
                # channels.leader_lease: auto follows the same multi-process
                # signal the startup gate used; the lease owner is this
                # instance's run worker id, so lease and run logs line up.
                multi_process=multi_process_deployment(startup_config),
                lease_owner_id=getattr(getattr(app.state, "run_manager", None), "worker_id", None),
            )
            logger.info("Channel service started: %s", channel_service.get_status())
        except Exception:
            logger.exception("No IM channels configured or channel service failed to start")

        # Delivery side of the scheduled-run notification outbox (issue #4254).
        # It starts here rather than next to the scheduler: the scheduler starts
        # before the channel service, and delivery needs that service running.
        try:
            await _start_scheduled_task_notification_delivery(app, startup_config, scheduled_notification_repo, notification_connection_repo)
        except Exception:
            logger.exception("Failed to start scheduled-task IM notification delivery")

        from app.gateway.services import launch_mcp_task_notification_run
        from app.mcp_tasks import McpTaskService
        from deerflow.config.extensions_config import ExtensionsConfig
        from deerflow.config.mcp_tasks_config import McpTasksConfig
        from deerflow.mcp.task_tool_caller import McpTaskToolCaller
        from deerflow.mcp.tasks import (
            ORDINARY_MCP_TASK_DRIVER,
            McpTaskDriverRegistry,
            OrdinaryMcpTaskDriver,
        )
        from deerflow.mcp.tasks.runtime import (
            set_mcp_task_config_snapshot,
            set_mcp_task_submitter,
            validate_mcp_task_runtime_configuration,
        )

        task_extensions_config = ExtensionsConfig.from_file()
        mcp_tasks_config = getattr(startup_config, "mcp_tasks", McpTasksConfig())
        mcp_task_repo = getattr(app.state, "mcp_task_repo", None)
        app.state.mcp_tasks_available = False
        set_mcp_task_submitter(None)
        set_mcp_task_config_snapshot(task_extensions_config)
        validate_mcp_task_runtime_configuration(
            mcp_tasks_config=mcp_tasks_config,
            extensions_config=task_extensions_config,
            repository_available=mcp_task_repo is not None,
        )
        if mcp_task_repo is not None:
            mcp_task_drivers = McpTaskDriverRegistry()
            mcp_task_drivers.register(
                ORDINARY_MCP_TASK_DRIVER,
                OrdinaryMcpTaskDriver(McpTaskToolCaller(task_extensions_config)),
            )
            mcp_task_service = McpTaskService(
                repository=mcp_task_repo,
                drivers=mcp_task_drivers,
                poll_interval_seconds=mcp_tasks_config.poll_interval_seconds,
                lease_seconds=mcp_tasks_config.lease_seconds,
                max_concurrent_polls=mcp_tasks_config.max_concurrent_polls,
                max_poll_backoff_seconds=mcp_tasks_config.max_poll_backoff_seconds,
                input_required_poll_interval_seconds=mcp_tasks_config.input_required_poll_interval_seconds,
                tracking_degraded_after_errors=mcp_tasks_config.tracking_degraded_after_errors,
                max_result_bytes=mcp_tasks_config.max_result_bytes,
                result_preview_max_chars=mcp_tasks_config.result_preview_max_chars,
                launch_notification=lambda **kwargs: launch_mcp_task_notification_run(app=app, **kwargs),
                get_run=lambda run_id, **kwargs: app.state.run_manager.get(
                    run_id,
                    raise_on_store_error=True,
                    **kwargs,
                ),
            )
            app.state.mcp_task_drivers = mcp_task_drivers
            app.state.mcp_task_service = mcp_task_service
            if mcp_tasks_config.enabled:
                await mcp_task_service.start()
                set_mcp_task_submitter(mcp_task_service)
                app.state.mcp_tasks_available = True

        from app.subagent_batches import SubagentBatchService
        from deerflow.subagents.batch_runtime import set_subagent_batch_submitter

        batch_repo = getattr(app.state, "subagent_batch_repo", None)
        app.state.subagent_batches_available = False
        set_subagent_batch_submitter(None)
        if subagent_batches_config.enabled and batch_repo is None:
            raise RuntimeError("subagent_batches.enabled requires database.backend sqlite or postgres")
        if batch_repo is not None:
            from app.subagent_batches.continuation import BatchContinuations
            from app.subagent_batches.identity import resolve_batch_principal

            continuations = BatchContinuations(app)
            app.state.batch_continuations = continuations
            batch_service = SubagentBatchService(
                repository=batch_repo,
                config=subagent_batches_config,
                runtime_config=subagent_runtime_config,
                extensions=getattr(app.state, "extensions", None),
                prepare_continuation=continuations.prepare,
                dispatch_continuation=continuations.dispatch,
                cancel_continuation=continuations.cancel,
                resolve_principal=lambda batch: resolve_batch_principal(batch, load_user=app.state.agent_runs_host.load_user),
            )
            app.state.subagent_batch_service = batch_service
            if subagent_batches_config.enabled:
                await batch_service.start()
                set_subagent_batch_submitter(batch_service)
                app.state.subagent_batches_available = True

        from deerflow.coordination_runtime import set_coordination_task_runtime

        workers = getattr(app.state, "coordination_workers", None)
        lifecycle = getattr(app.state, "lifecycle", None)
        try:
            if workers is not None:
                workers.start_recovery()
                set_coordination_task_runtime(workers)
            # Final synchronous commit immediately before yield: zero awaits
            # remain between committing adoption/extensions and serving traffic.
            _commit_gateway_startup(app, bind_state)
            yield
        finally:
            if lifecycle is not None:
                lifecycle.begin_drain()
            if workers is not None:
                set_coordination_task_runtime(None)
                await workers.close()

        await _shutdown_startup_trash_sweep(app)
        try:
            from deerflow.projects.summaries import get_summary_generator, reset_summary_generator

            _generator = get_summary_generator()
            if _generator is not None:
                await _generator.stop()
            reset_summary_generator()
        except Exception:
            logger.exception("Failed to stop summary generation workers")

        try:
            await auth.close_oidc_service()
        except Exception:
            logger.exception("Failed to close OIDC service")

        # Stop the notification delivery worker BEFORE the channel service: it
        # sends through running channels, so letting channels die first would
        # turn every in-flight delivery into a spurious failure/retry.
        if getattr(app.state, "notification_delivery_worker", None) is not None:
            try:
                await asyncio.wait_for(
                    app.state.notification_delivery_worker.stop(),
                    timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning(
                    "Notification delivery worker shutdown exceeded %.1fs; proceeding with worker exit.",
                    _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.exception("Failed to stop notification delivery worker")

        # Stop channel service on shutdown (bounded to prevent worker hang)
        try:
            from app.channels.service import stop_channel_service

            await asyncio.wait_for(
                stop_channel_service(),
                timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Channel service shutdown exceeded %.1fs; proceeding with worker exit.",
                _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Failed to stop channel service")

        await _shutdown_scheduled_task_service(app)

        if getattr(app.state, "mcp_task_service", None) is not None:
            app.state.mcp_tasks_available = False
            try:
                await app.state.mcp_task_service.stop()
            except Exception:
                logger.exception("Failed to stop MCP task service")
            finally:
                from deerflow.mcp.tasks.runtime import set_mcp_task_submitter

                set_mcp_task_submitter(None)
        from deerflow.mcp.tasks.runtime import set_mcp_task_config_snapshot

        set_mcp_task_config_snapshot(None)

        await _shutdown_subagent_batch_service(app)

        # Browser sessions have their own bounded teardown. MCP sessions close
        # after the runtime drains runs, since those runs may still call tools.
        try:
            from deerflow.community.browser_automation import get_browser_session_manager

            closed = await asyncio.wait_for(
                get_browser_session_manager().close_all_sessions(),
                timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
            if closed:
                logger.info("Closed %d browser session(s)", closed)
        except TimeoutError:
            logger.warning(
                "Browser session shutdown exceeded %.1fs; proceeding with worker exit.",
                _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Failed to close browser sessions")

        # Let finalizing runs enqueue memory before the backend snapshots its
        # queue. Updates from runs that outlive the five-second drain limit
        # remain best-effort.
        #
        # No host-level pending/processing guard: ``shutdown_flush``
        # short-circuits on a truly idle buffer (returns True immediately), so
        # calling it unconditionally is cheap and keeps the in-flight-worker
        # race entirely inside the backend (where the buffer lives) -- the host
        # cannot "forget" that case the way a ``pending_count > 0``-only guard
        # would (review #6 on the original PR).
        #
        # K8s caveat: ``shutdown_flush_timeout_seconds`` must fit inside the
        # pod's ``terminationGracePeriodSeconds`` (channel stop + browser
        # session close + retrieval-warm wait + run drain + config/backend
        # resolution + this drain + backend close + buffer),
        # set on the gateway Helm deployment -- or K8s SIGKILLs the drain
        # mid-flight and the loss this is fixing is silently re-introduced.
        # Backend close has no host timeout: overrides must be quick or
        # internally bounded, since cancellation waits for that worker too.
        # The retrieval index is derived from canonical memory files, so its
        # wait is independently capped and never consumes the flush budget.
        retrieval_warm_finished = True
        if retrieval_warm_task is not None and not retrieval_warm_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(retrieval_warm_task),
                    timeout=min(
                        _RETRIEVAL_WARM_SHUTDOWN_TIMEOUT_SECONDS,
                        startup_config.memory.shutdown_flush_timeout_seconds,
                    ),
                )
            except TimeoutError:
                retrieval_warm_finished = False
                logger.warning("Memory retrieval index rebuild is still running; leaving its connection open during shutdown")

        # Cancelling a to_thread awaiter leaves the worker running. Shield the
        # entire sequence so teardown cannot race a run, flush, or close.
        await await_drained(
            _shutdown_runs_and_memory(
                lifecycle=lifecycle,
                drain_runs=drain_runs,
                retrieval_warm_finished=retrieval_warm_finished,
            )
        )

    logger.info("Shutting down API Gateway")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Returns:
        Configured FastAPI application instance.
    """
    config = get_gateway_config()
    docs_url = "/docs" if config.enable_docs else None
    redoc_url = "/redoc" if config.enable_docs else None
    openapi_url = "/openapi.json" if config.enable_docs else None

    app = FastAPI(
        title="DeerFlow API Gateway",
        description="""
## DeerFlow API Gateway

API Gateway for DeerFlow - A LangGraph-based AI agent backend with sandbox execution capabilities.

### Features

- **Models Management**: Query and retrieve available AI models
- **MCP Configuration**: Manage Model Context Protocol (MCP) server configurations
- **Memory Management**: Access and manage global memory data for personalized conversations
- **Skills Management**: Query and manage skills and their enabled status
- **Artifacts**: Access thread artifacts and generated files
- **Health Monitoring**: System health check endpoints

### Architecture

LangGraph-compatible requests are routed through nginx to this gateway.
This gateway provides runtime endpoints for agent runs plus custom endpoints for models, MCP configuration, skills, and artifacts.
        """,
        version="0.1.0",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        openapi_tags=[
            {
                "name": "models",
                "description": "Operations for querying available AI models and their configurations",
            },
            {
                "name": "mcp",
                "description": "Manage Model Context Protocol (MCP) server configurations",
            },
            {
                "name": "memory",
                "description": "Access and manage global memory data for personalized conversations",
            },
            {
                "name": "skills",
                "description": "Manage skills and their configurations",
            },
            {
                "name": "artifacts",
                "description": "Access and download thread artifacts and generated files",
            },
            {
                "name": "uploads",
                "description": "Upload and manage user files for threads",
            },
            {
                "name": "threads",
                "description": "Manage DeerFlow thread-local filesystem data",
            },
            {
                "name": "agents",
                "description": "Create and manage custom agents with per-agent config and prompts",
            },
            {
                "name": "suggestions",
                "description": "Generate follow-up question suggestions for conversations",
            },
            {
                "name": "input-polish",
                "description": "Polish composer draft input before sending",
            },
            {
                "name": "channels",
                "description": "Manage IM channel integrations (Feishu, Slack, Telegram)",
            },
            {
                "name": "assistants-compat",
                "description": "LangGraph Platform-compatible assistants API (stub)",
            },
            {
                "name": "runs",
                "description": "LangGraph Platform-compatible runs lifecycle (create, stream, cancel)",
            },
            {
                "name": "health",
                "description": "Health check and system status endpoints",
            },
        ],
    )

    # Auth: reject unauthenticated requests to non-public paths (fail-closed safety net)
    app.add_middleware(AuthMiddleware)

    # Give contributed routers a neutral way to ask "is this caller an admin"
    # without importing app.gateway.deps, which would pin them to an
    # unpublished internal layer and defeat independent distribution. The
    # resolver mirrors require_admin_user's primary path (deps.py): it reads
    # request.state.user, which AuthMiddleware stamps before any router runs,
    # rather than the async get_current_user_from_request/get_optional_user_from_request
    # accessors that exist for tests and alternative ASGI compositions. Staying
    # synchronous keeps resolve_principal/require_admin usable from both sync
    # and async route handlers.
    def _resolve_extension_principal(request):
        """Project the host's auth context into the neutral extension shape.

        Deliberately a projection, not a handle: an extension gets the
        questions it may ask (who, is that an admin, and what role they
        hold), not the host's AuthContext, which would pin every extension to
        its internals.
        """
        user = getattr(request.state, "user", None)
        if user is None:
            return None
        system_role = getattr(user, "system_role", None)
        # PAT credentials never carry admin capability (#5041): suppress every
        # admin signal — both ``is_admin`` and the ``admin`` role — so an
        # admin-owned PAT cannot regain admin through extension-side
        # require_admin, mirroring deps.is_admin_user's PAT guard.
        auth_source = getattr(request.state, "auth_source", None)
        is_pat = auth_source == AUTH_SOURCE_PAT
        is_admin = system_role == "admin" and not is_pat
        roles = () if is_pat and system_role == "admin" else (system_role,) if isinstance(system_role, str) and system_role else ()
        return ExtensionPrincipal(
            user_id=str(user.id),
            is_admin=is_admin,
            is_internal=auth_source == AUTH_SOURCE_INTERNAL,
            # The host's only role concept is the single system_role column
            # (e.g. "admin", "user") — there is no multi-role system to
            # project, so a set role becomes the one-element tuple rather
            # than reading a "roles" attribute the user model never had.
            roles=roles,
        )

    setattr(app.state, EXTENSION_PRINCIPAL_RESOLVER_KEY, _resolve_extension_principal)

    # Contributed management routes ask the same provider the tool path uses,
    # through a neutral ``bool | None`` answer. The host owns plugin-namespace
    # validation and the request-scoped provider; the handler only asks.
    setattr(app.state, EXTENSION_PLUGIN_AUTHZ_RESOLVER_KEY, _resolve_extension_plugin_management)
    setattr(app.state, EXTENSION_PLUGIN_AUTHZ_RESOLVER_ASYNC_KEY, _resolve_extension_plugin_management_async)

    def _resolve_extension_run_evidence_reader(request):
        """Bind evidence access to the principal stamped by AuthMiddleware."""
        principal = _resolve_extension_principal(request)
        auth = getattr(request.state, "auth", None)
        if principal is None or not principal.user_id or auth is None or not auth.has_permission("runs", "read"):
            raise PermissionError("run evidence requires an authenticated user with runs:read")
        factory = getattr(app.state, "run_evidence_reader_factory", None)
        if factory is None:
            return None
        return factory.for_principal(principal)

    setattr(app.state, RUN_EVIDENCE_READER_RESOLVER_KEY, _resolve_extension_run_evidence_reader)

    from deerflow_extension_api.agent_runs import AGENT_RUNS_RESOLVER_KEY

    def _resolve_extension_agent_runs(request):
        host = getattr(app.state, "agent_runs_host", None)
        return host.bind(request) if host is not None else None

    setattr(app.state, AGENT_RUNS_RESOLVER_KEY, _resolve_extension_agent_runs)

    # CSRF: Double Submit Cookie pattern for state-changing requests
    app.add_middleware(CSRFMiddleware)

    # CORS: the unified nginx endpoint is same-origin by default. Split-origin
    # browser clients must opt in with this explicit Gateway allowlist so CORS
    # and CSRF origin checks share the same source of truth. They also need the
    # run id the Gateway returns in a non-safelisted response header; without
    # exposing it the SDK never reports a created run, so a new thread keeps its
    # placeholder route and every action gated on an established thread stays
    # hidden until the page is reloaded.
    cors_origins = sorted(get_configured_cors_origins())
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=list(CORS_EXPOSED_HEADERS),
        )

    # Request trace correlation: bind one trace id per Gateway HTTP request
    # and write it to the response start headers. Ungated, so it works without
    # a config.yaml and needs no restart; logging.enhance.enabled only decides
    # whether that id is printed into log records.
    app.add_middleware(TraceMiddleware)

    # Python extensions load once while the Gateway app is constructed. Agent
    # middleware builders consume the same immutable set through the process
    # singleton; app.state exposes it to the Gateway runtime.
    from deerflow.extensions import (
        EMPTY_EXTENSIONS,
        ExtensionLoadError,
        get_loaded_extensions,
        initialize_runtime_diagnostics,
        load_extensions,
        record_runtime_diagnostics,
        set_loaded_extensions,
    )

    # Resolving the configured plugin list is deliberately outside the
    # fail-open guard below: a config.yaml that exists but cannot be parsed or
    # validated is a configuration failure, not an extension failure. Reporting
    # it as the latter would silently drop a `required: true` extension instead
    # of failing the boot. Only an absent config.yaml is tolerated — create_app()
    # runs at import time, and lifespan still performs strict config loading
    # before serving.
    with deerflow_app_config.defer_app_config_commit():
        try:
            # Read plugins and load extensions without publishing a reloaded
            # AppConfig or applying its singletons before lifespan validates
            # startup sandbox compatibility.
            configured_plugins = get_app_config().plugins
        except FileNotFoundError:
            logger.debug("config.yaml not found while constructing Gateway app; loading no extensions for this app instance")
            configured_plugins = []

        try:
            loaded_extensions, extension_diagnostics = load_extensions(configured_plugins)
        except ExtensionLoadError:
            # `required: true` makes the extension part of the startup contract.
            # Booting without it would silently change configured behaviour.
            raise
        except Exception:
            logger.exception("Extension loading failed; continuing with no extensions")
            loaded_extensions, extension_diagnostics = EMPTY_EXTENSIONS, []
    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

    defer_extension_publish = get_active_sandbox_binding() is not None or _has_loaded_extension_contributions(get_loaded_extensions())
    app.state.extensions = loaded_extensions
    if defer_extension_publish:
        # Another host/client already owns the active sandbox binding or has
        # already published loaded extensions in this process. Keep candidate
        # extensions and diagnostics local to this app until lifespan validates
        # compatibility and enters serving state so a rejected Gateway cannot
        # clobber the running host's extensions.
        app.state.extension_diagnostics = list(extension_diagnostics)
        app.state._extensions_pending_publish = True
    else:
        set_loaded_extensions(loaded_extensions)
        app.state.extension_diagnostics = initialize_runtime_diagnostics(extension_diagnostics)
        app.state._extensions_pending_publish = False

    # Include routers
    # Models API is mounted at /api/models
    from app.gateway.routers import managed_models

    app.include_router(managed_models.router)
    app.include_router(lifecycle.router)
    app.include_router(models.router)

    # Features API is mounted at /api/features
    app.include_router(features.router)

    # Console API (cross-thread observability) is mounted at /api/console
    app.include_router(console.router)

    # Admin user management (list + role assignment; RFC #4063 / #3462 gap 2).
    # Registered only when auth is enabled — the surface is meaningless (and
    # the guards unreachable) without authenticated callers.
    from app.gateway.routers import admin_users

    app.include_router(admin_users.router)

    # MCP API is mounted at /api/mcp
    app.include_router(capabilities.router)
    # Runtime MCP agent credential grants (admin) at /api/mcp/agent-auth
    app.include_router(mcp_agent_auth.router)
    app.include_router(mcp.router)
    app.include_router(personal_mcp.router)
    app.include_router(mcp_user_oauth.router)

    # Durable MCP tasks are scoped to their owning thread.
    app.include_router(mcp_tasks.router)
    app.include_router(coordination.router)
    app.include_router(subagent_batches.router)

    # Memory API is mounted at /api/memory
    app.include_router(memory.router)

    # Skills API is mounted at /api/skills
    app.include_router(skills.router)
    app.include_router(skill_mutations.router)

    # First-party integrations API is mounted at /api/integrations
    app.include_router(integrations.router)

    # Read-only RAGFlow catalog for chat knowledge-scope selection.
    app.include_router(knowledge.router)

    # Artifacts API is mounted at /api/threads/{thread_id}/artifacts
    app.include_router(artifacts.router)

    # Browser API is mounted at /api/threads/{thread_id}/browser
    app.include_router(browser.router)

    # Computer Use API is mounted at /api/threads/{thread_id}/computer
    app.include_router(computer.router)

    # Uploads API is mounted at /api/threads/{thread_id}/uploads
    app.include_router(uploads.router)

    # Thread cleanup API is mounted at /api/threads/{thread_id}
    app.include_router(search.router)
    app.include_router(threads.router)
    app.include_router(shares.router)

    # Per-user activity feed (own prefix, so /api/threads/{thread_id} never captures it)
    app.include_router(thread_activity.router)

    # Scheduled tasks API is mounted at /api/scheduled-tasks
    app.include_router(scheduled_tasks.router)

    # Agents API is mounted at /api/agents
    app.include_router(agents.router)
    # Projects API is mounted at /api/projects
    app.include_router(projects.router)
    # Project document shelf API is mounted at /api/projects/{id}/documents
    app.include_router(project_documents.router)
    # Project conversation-files view is mounted at /api/projects/{id}/thread-files
    app.include_router(project_thread_files.router)
    # Trash API is mounted at /api/trash
    app.include_router(trash.router)

    # Deployment-level subagent catalog and admin management.
    app.include_router(subagents.router)

    # Suggestions API is mounted at /api/threads/{thread_id}/suggestions
    app.include_router(suggestions.router)

    # Input polishing API is mounted at /api/input-polish
    app.include_router(input_polish.router)
    app.include_router(voice_input.router)

    # User-facing IM channel connection API is mounted at /api/channels
    app.include_router(channel_connections.router)

    # Channels API is mounted at /api/channels
    app.include_router(channels.router)

    # Assistants compatibility API (LangGraph Platform stub)
    app.include_router(assistants_compat.router)

    app.include_router(plugins.router)

    # Auth API is mounted at /api/v1/auth
    app.include_router(auth.router)
    app.include_router(user_preferences.router)
    app.include_router(im_notification_preferences.router)

    # Feedback API is mounted at /api/threads/{thread_id}/runs/{run_id}/feedback
    app.include_router(feedback.router)

    # Thread Runs API (LangGraph Platform-compatible runs lifecycle)
    app.include_router(thread_runs.router)

    # Stateless Runs API (stream/wait without a pre-existing thread)
    app.include_router(runs.router)

    # GitHub webhooks API is mounted at /api/webhooks/github
    # Exempt from auth and CSRF middleware (see auth_middleware._PUBLIC_PATH_PREFIXES
    # and csrf_middleware.should_check_csrf); authenticity is enforced via the
    # X-Hub-Signature-256 HMAC against GITHUB_WEBHOOK_SECRET.
    # Including this router transitively imports app.gateway.github, which
    # registers the GitHub channel's ChannelRunPolicy as an import side-effect.
    #
    # Fail-closed: only mount the route when a webhook secret is configured
    # (or when the explicit DEER_FLOW_ALLOW_UNVERIFIED_GITHUB_WEBHOOKS=1
    # dev opt-in is set). A misconfigured deployment without a secret cannot
    # serve forged deliveries because the URL responds 404 — there is no
    # handler to reach.
    if github_webhooks.is_route_enabled():
        app.include_router(github_webhooks.router)
        logger.info("GitHub webhooks route mounted at /api/webhooks/github")
    else:
        logger.warning("GitHub webhooks route NOT mounted: GITHUB_WEBHOOK_SECRET unset and DEER_FLOW_ALLOW_UNVERIFIED_GITHUB_WEBHOOKS not set. /api/webhooks/github will respond 404. Configure either env var to enable the route.")

    @app.get("/health", tags=["health"])
    async def health_check() -> dict[str, str]:
        """Health check endpoint.

        Returns:
            Service health status information.
        """
        return {"status": "healthy", "service": "deer-flow-gateway"}

    @app.get("/health/ready", tags=["health"])
    async def readiness_check(request: Request, response: Response) -> dict[str, str]:
        """Readiness endpoint: 200 when the backends behind agent runs are reachable.

        Probes the ORM engine behind ``database:``, the effective LangGraph
        checkpointer/Store backend (legacy ``checkpointer:`` section, otherwise
        derived from ``database:``) and the stream bridge's Redis backend
        concurrently beneath one bounded deadline, and reports the sandbox
        provisioner's own ``/health`` without gating on it. Targets come from
        the startup snapshot recorded by ``langgraph_runtime`` (never
        hot-reloaded config), so orchestrators can gate on the gateway actually
        being ready rather than merely alive. Returns 503 with
        ``status: degraded`` when a gating probe fails or a startup target
        cannot be resolved; the provisioner verdict is informational because
        every replica shares one provisioner.
        """
        state = request.app.state
        status_code, payload = await readiness_payload(
            getattr(state, READINESS_CHECKPOINTER_CONFIG_ATTR, None),
            admission=state.lifecycle.admission if hasattr(state, "lifecycle") else "open",
            stream_bridge=getattr(state, "stream_bridge", None),
            provisioner_url=getattr(state, READINESS_PROVISIONER_URL_ATTR, None),
        )
        response.status_code = status_code
        return payload

    # Extension routes are deliberately last: FastAPI/Starlette dispatches in
    # registration order, so every host route (including conditional routes
    # and /health) keeps precedence. Definite shadows are rejected with an
    # attributed diagnostic while unrelated extension routers still mount.
    from deerflow.extensions.gateway import include_contributed_routers

    router_diagnostics = include_contributed_routers(app, loaded_extensions)
    if defer_extension_publish:
        app.state.extension_diagnostics.extend(router_diagnostics)
    else:
        record_runtime_diagnostics(router_diagnostics)

    return app


# Create app instance for uvicorn
app = create_app()
