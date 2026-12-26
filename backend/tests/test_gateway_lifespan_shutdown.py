"""Regression tests for Gateway lifespan shutdown.

These tests guard the invariant that lifespan shutdown is *bounded*: a
misbehaving channel whose ``stop()`` blocks forever must not keep the
uvicorn worker alive. A hung worker is the precondition for the
signal-reentrancy deadlock described in
``app.gateway.app._SHUTDOWN_HOOK_TIMEOUT_SECONDS``.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI


@asynccontextmanager
async def _noop_langgraph_runtime(_app, _startup_config):
    yield


@asynccontextmanager
async def _langgraph_runtime_with_scheduler_repositories(app, _startup_config):
    app.state.scheduled_task_repo = object()
    app.state.scheduled_task_run_repo = object()
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("approval_config", "expected_warnings"),
    [
        pytest.param({}, 1, id="omitted"),
        pytest.param({"hitl_approval": {"enabled": False}}, 1, id="disabled"),
        pytest.param({"hitl_approval": {"enabled": True}}, 0, id="enabled"),
    ],
)
async def test_lifespan_warns_once_when_tool_approval_is_disabled(approval_config, expected_warnings, caplog):
    from app.gateway.app import lifespan
    from deerflow.config.app_config import AppConfig

    startup_config = AppConfig(
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        memory={"enabled": False},
        **approval_config,
    )
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(startup_config):
            stack.enter_context(patcher)
        stack.enter_context(caplog.at_level(logging.WARNING, logger="app.gateway.app"))
        async with lifespan(FastAPI()):
            warnings = [record for record in caplog.records if record.name == "app.gateway.app" and record.levelno == logging.WARNING and "hitl_approval is not enabled" in record.getMessage()]
            assert len(warnings) == expected_warnings


def test_enabled_scheduler_start_failure_aborts_gateway_lifespan():
    """An enabled scheduler must fail lifespan before channel or request admission."""
    from app.gateway.app import lifespan

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        startup_config.scheduler.enabled = True
        startup_config.scheduler.multi_instance = False
        startup_config.scheduler.poll_interval_seconds = 5
        startup_config.scheduler.lease_seconds = 120
        startup_config.scheduler.max_concurrent_runs = 3
        # Set explicitly: a bare MagicMock attribute must never reach the
        # per-owner cap the drain query compares against.
        startup_config.scheduler.max_concurrent_runs_per_user = 2
        startup_config.scheduler.queue_timeout_seconds = 3600
        startup_config.run_ownership.grace_seconds = 10
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        start_channel_service = AsyncMock(return_value=channel_service)
        scheduler_service = MagicMock()
        scheduler_service.start = AsyncMock(side_effect=RuntimeError("scheduled recovery failed"))
        scheduler_service.stop = AsyncMock()

        with (
            patch("app.gateway.app.get_app_config", return_value=startup_config),
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.langgraph_runtime", _langgraph_runtime_with_scheduler_repositories),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", start_channel_service),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("app.scheduler.ScheduledTaskService", return_value=scheduler_service) as service_class,
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
        ):
            with pytest.raises(RuntimeError, match="scheduled recovery failed"):
                async with lifespan(app):
                    pass

        scheduler_service.start.assert_awaited_once()
        start_channel_service.assert_not_awaited()
        # The startup-captured per-owner cap reaches the service unchanged.
        assert service_class.call_args.kwargs["max_concurrent_runs_per_user"] == 2
        assert service_class.call_args.kwargs["max_concurrent_runs"] == 3

    asyncio.run(scenario())


async def _run_lifespan_with_hanging_stop() -> float:
    """Drive the lifespan context with stop_channel_service hanging forever.

    Returns the elapsed wall-clock seconds.
    """
    from app.gateway.app import _SHUTDOWN_HOOK_TIMEOUT_SECONDS, lifespan

    async def hang_forever() -> None:
        await asyncio.sleep(3600)

    app = FastAPI()
    startup_config = MagicMock()
    startup_config.log_level = "INFO"
    # Keep this test focused on the channel-hang timing: skip the memory drain.
    startup_config.memory.enabled = False
    startup_config.memory.shutdown_flush_timeout_seconds = 5.0
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    close_oidc_service = AsyncMock()

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("app.gateway.app.auth.close_oidc_service", close_oidc_service),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", side_effect=hang_forever),
        patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
    ):
        loop = asyncio.get_event_loop()
        start = loop.time()
        async with lifespan(app):
            pass
        elapsed = loop.time() - start

    close_oidc_service.assert_awaited_once()
    assert _SHUTDOWN_HOOK_TIMEOUT_SECONDS < 30.0, "Timeout constant must stay modest"
    return elapsed


def test_shutdown_is_bounded_when_channel_stop_hangs():
    """Lifespan exit must complete near the configured timeout, not hang."""
    from app.gateway.app import _SHUTDOWN_HOOK_TIMEOUT_SECONDS

    elapsed = asyncio.run(_run_lifespan_with_hanging_stop())

    # Generous upper bound: timeout + 2s slack for scheduling overhead.
    assert elapsed < _SHUTDOWN_HOOK_TIMEOUT_SECONDS + 2.0, f"Lifespan shutdown took {elapsed:.2f}s; expected <= {_SHUTDOWN_HOOK_TIMEOUT_SECONDS + 2.0:.1f}s"
    # Lower bound: the wait_for should actually have waited.
    assert elapsed >= _SHUTDOWN_HOOK_TIMEOUT_SECONDS - 0.5, f"Lifespan exited too quickly ({elapsed:.2f}s); wait_for may not have been invoked."


async def _run_lifespan_with_upload_staging_cleanup():
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = SimpleNamespace(log_level="INFO", memory=SimpleNamespace(token_counting="char", enabled=False, shutdown_flush_timeout_seconds=30.0))
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})
    cleanup_upload_staging_files = MagicMock(return_value=2)
    close_oidc_service = AsyncMock()
    stop_channel_service = AsyncMock()

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("app.gateway.app.cleanup_stale_upload_staging_files", cleanup_upload_staging_files),
        patch("app.gateway.app.auth.close_oidc_service", close_oidc_service),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", stop_channel_service),
    ):
        async with lifespan(app):
            pass

    return cleanup_upload_staging_files, close_oidc_service, stop_channel_service


def test_lifespan_sweeps_upload_staging_files_on_startup():
    cleanup_upload_staging_files, close_oidc_service, stop_channel_service = asyncio.run(_run_lifespan_with_upload_staging_cleanup())

    cleanup_upload_staging_files.assert_called_once_with()
    close_oidc_service.assert_awaited_once()
    stop_channel_service.assert_awaited_once()


def test_personal_mcp_authority_spans_runtime_startup_and_shutdown():
    from deerflow.mcp import personal_access

    events = []
    previous = personal_access._admin_checker

    @asynccontextmanager
    async def checked_runtime(_app, _config):
        checker = personal_access._admin_checker
        assert checker is not None and checker is not previous
        events.append("start")
        try:
            yield
        finally:
            assert personal_access._admin_checker is checker
            events.append("stop")

    with patch(f"{__name__}._noop_langgraph_runtime", checked_runtime):
        asyncio.run(_run_lifespan_with_upload_staging_cleanup())

    assert events == ["start", "stop"]
    assert personal_access._admin_checker is previous


def test_mcp_oauth_token_store_spans_runtime_startup_and_shutdown():
    """Runs drain inside the runtime's exit; a refresh there must still reach the shared store."""
    from deerflow.mcp import oauth_store

    events = []
    store = object()
    previous = oauth_store.get_mcp_oauth_token_store()

    @asynccontextmanager
    async def checked_runtime(_app, _config):
        assert oauth_store.get_mcp_oauth_token_store() is store
        events.append("start")
        try:
            yield
        finally:
            assert oauth_store.get_mcp_oauth_token_store() is store
            events.append("stop")

    with (
        patch(f"{__name__}._noop_langgraph_runtime", checked_runtime),
        patch("app.gateway.mcp_oauth_tokens.build_mcp_oauth_token_store", return_value=store),
    ):
        asyncio.run(_run_lifespan_with_upload_staging_cleanup())

    assert events == ["start", "stop"]
    assert oauth_store.get_mcp_oauth_token_store() is previous


async def _run_lifespan_with_mcp_task_config_snapshot() -> None:
    from app.gateway.app import lifespan
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.mcp.tasks.runtime import McpTaskConfigurationError, validate_mcp_task_config_snapshot

    app = FastAPI()
    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(
            token_counting="char",
            enabled=False,
            shutdown_flush_timeout_seconds=30.0,
        ),
    )
    startup_extensions = ExtensionsConfig()
    changed_extensions = ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "reports": {
                    "command": "reports-mcp",
                    "task_toolsets": [
                        {
                            "name": "reports",
                            "submit_tool": "submit_report",
                            "status_tool": "status_report",
                            "cancel_tool": "cancel_report",
                        }
                    ],
                }
            }
        }
    )
    fake_service = MagicMock()
    fake_service.get_status.return_value = {}

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
        patch("deerflow.config.extensions_config.ExtensionsConfig.from_file", return_value=startup_extensions),
    ):
        async with lifespan(app):
            with pytest.raises(McpTaskConfigurationError, match="reports.*restart"):
                validate_mcp_task_config_snapshot(changed_extensions)

    validate_mcp_task_config_snapshot(changed_extensions)


def test_lifespan_sets_and_clears_mcp_task_config_snapshot() -> None:
    asyncio.run(_run_lifespan_with_mcp_task_config_snapshot())


async def _run_lifespan_with_memory_flush(
    *,
    enabled: bool,
    flush_return: bool | Exception,
    shutdown_events: list[str] | None = None,
) -> MagicMock:
    """Drive lifespan with a spied memory manager.shutdown_flush.

    Returns the manager mock so the caller can assert the shutdown flush was
    reached (and with what timeout). The host calls ``shutdown_flush``
    unconditionally when memory is enabled -- there is no host-level
    ``pending_count/is_processing`` gate, because the backend short-circuits on
    an idle buffer and keeping the in-flight race inside the backend means the
    host cannot "forget" it (review #6 on the original PR).
    """
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(
            token_counting="char",
            enabled=enabled,
            shutdown_flush_timeout_seconds=5.0,
        ),
    )
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})
    close_oidc_service = AsyncMock()
    stop_channel_service = AsyncMock()

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    manager = MagicMock()
    if isinstance(flush_return, Exception):
        manager.shutdown_flush.side_effect = flush_return
    elif shutdown_events is not None:

        def record_memory_flush(_timeout: float) -> bool:
            shutdown_events.append("memory_flush_started")
            return flush_return

        manager.shutdown_flush.side_effect = record_memory_flush
    else:
        manager.shutdown_flush.return_value = flush_return

    suspend_system_observations = MagicMock()
    if shutdown_events is not None:
        suspend_system_observations.side_effect = lambda: shutdown_events.append("system_observations_suspended")

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("app.gateway.app.auth.close_oidc_service", close_oidc_service),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", stop_channel_service),
        patch("deerflow.agents.memory.get_memory_manager", return_value=manager),
        patch("deerflow.extensions.notify.suspend_extension_system_observations", suspend_system_observations),
    ):
        async with lifespan(app):
            pass

    return manager


def test_lifespan_drains_memory_on_shutdown_with_configured_timeout(caplog) -> None:
    """When memory is enabled, shutdown calls manager.shutdown_flush with the
    configured timeout (asserts the timeout is forwarded, review #3) and logs
    'completed' at INFO when the drain finishes."""
    caplog.set_level(logging.INFO, logger="app.gateway.app")
    manager = asyncio.run(_run_lifespan_with_memory_flush(enabled=True, flush_return=True))
    manager.shutdown_flush.assert_called_once_with(5.0)
    assert any(r.levelno == logging.INFO and "flush completed" in r.message for r in caplog.records)


def test_lifespan_suspends_system_observations_before_memory_flush() -> None:
    """Shutdown-flushed memory calls cannot enqueue observations onto a dying loop."""
    shutdown_events: list[str] = []

    asyncio.run(
        _run_lifespan_with_memory_flush(
            enabled=True,
            flush_return=True,
            shutdown_events=shutdown_events,
        )
    )

    assert shutdown_events == ["system_observations_suspended", "memory_flush_started"]


def test_lifespan_warns_when_memory_flush_does_not_finish(caplog) -> None:
    """A False return (timeout/failure) is the path operators actually see when
    K8s SIGKILLs the drain; the host must log a WARNING (not 'completed'), so
    the loss risk is visible (review #3 False-branch coverage; review #2/#4
    failed-flush semantics)."""
    caplog.set_level(logging.WARNING, logger="app.gateway.app")
    manager = asyncio.run(_run_lifespan_with_memory_flush(enabled=True, flush_return=False))
    manager.shutdown_flush.assert_called_once_with(5.0)
    assert any(r.levelno == logging.WARNING and "did not finish" in r.message for r in caplog.records)
    assert not any("flush completed" in r.message for r in caplog.records)


def test_lifespan_skips_memory_flush_when_disabled() -> None:
    """memory.enabled=False skips the drain entirely."""
    manager = asyncio.run(_run_lifespan_with_memory_flush(enabled=False, flush_return=True))
    manager.shutdown_flush.assert_not_called()


def test_lifespan_closes_memory_manager_when_flush_raises() -> None:
    """Derived retrieval resources are released even when queue drain fails."""
    manager = asyncio.run(_run_lifespan_with_memory_flush(enabled=True, flush_return=RuntimeError("flush failed")))
    manager.shutdown_flush.assert_called_once_with(5.0)
    manager.close.assert_called_once_with()


# ── startup warm-up log accuracy ────────────────────────────────────────────


async def _run_lifespan_with_warm_return(warm_return: bool | None) -> MagicMock:
    """Drive lifespan with a spied ``manager.warm`` returning ``warm_return``.

    The startup warm block reads the tri-state return: None = nothing to warm
    (logs "skipping"), True = warmed, False = failed (logs WARNING). Returns the
    manager mock so the caller can assert warm was reached.
    """
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(
            token_counting="char",
            enabled=False,
            shutdown_flush_timeout_seconds=5.0,
        ),
    )
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})
    close_oidc_service = AsyncMock()
    stop_channel_service = AsyncMock()

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    manager = MagicMock()
    manager.warm.return_value = warm_return

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("app.gateway.app.auth.close_oidc_service", close_oidc_service),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", stop_channel_service),
        patch("deerflow.agents.memory.get_memory_manager", return_value=manager),
    ):
        async with lifespan(app):
            pass

    return manager


def test_lifespan_logs_skipping_when_backend_has_nothing_to_warm(caplog) -> None:
    """A backend whose warm() returns None (base default -- nothing to warm,
    e.g. noop) logs "skipping" at INFO, not the misleading "warmed successfully"
    (a non-DeerMem backend never touched the tiktoken cache)."""
    caplog.set_level(logging.INFO, logger="app.gateway.app")
    manager = asyncio.run(_run_lifespan_with_warm_return(None))
    manager.warm.assert_called_once_with()
    assert any(r.levelno == logging.INFO and "nothing to warm" in r.message for r in caplog.records)
    assert not any("warmed successfully" in r.message for r in caplog.records)


def test_lifespan_warns_when_warm_returns_false(caplog) -> None:
    """warm()=False means warming was attempted and failed; the host logs a
    WARNING so the operator sees the character-based-fallback degradation."""
    caplog.set_level(logging.WARNING, logger="app.gateway.app")
    manager = asyncio.run(_run_lifespan_with_warm_return(False))
    manager.warm.assert_called_once_with()
    assert any(r.levelno == logging.WARNING and "warm-up failed" in r.message for r in caplog.records)


async def _run_lifespan_with_slow_retrieval_warm() -> float:
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(
            token_counting="char",
            enabled=True,
            shutdown_flush_timeout_seconds=5.0,
        ),
    )
    fake_service = MagicMock()
    fake_service.get_status.return_value = {}
    release_rebuild = threading.Event()
    manager = MagicMock()
    manager.warm_retrieval.side_effect = lambda: release_rebuild.wait(5.0) or True
    manager.warm.return_value = True
    manager.shutdown_flush.return_value = True

    async def fake_start(_startup_config):
        return fake_service

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.agents.memory.get_memory_manager", return_value=manager),
    ):
        context = lifespan(app)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        try:
            await asyncio.wait_for(context.__aenter__(), timeout=1.0)
            startup_elapsed = loop.time() - started_at
        finally:
            release_rebuild.set()
        await context.__aexit__(None, None, None)
    return startup_elapsed


def test_lifespan_does_not_wait_for_retrieval_rebuild_before_serving() -> None:
    assert asyncio.run(_run_lifespan_with_slow_retrieval_warm()) < 1.0


async def _run_shutdown_with_blocked_retrieval_warm() -> tuple[float, MagicMock]:
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(
            token_counting="char",
            enabled=True,
            shutdown_flush_timeout_seconds=5.0,
        ),
    )
    fake_service = MagicMock()
    fake_service.get_status.return_value = {}
    rebuild_started = threading.Event()
    release_rebuild = threading.Event()
    manager = MagicMock()

    def block_rebuild() -> bool:
        rebuild_started.set()
        release_rebuild.wait(5.0)
        return True

    manager.warm_retrieval.side_effect = block_rebuild
    manager.warm.return_value = True
    manager.shutdown_flush.return_value = True

    async def fake_start(_startup_config, **_kwargs):
        return fake_service

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("app.gateway.app._RETRIEVAL_WARM_SHUTDOWN_TIMEOUT_SECONDS", 0.01),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.agents.memory.get_memory_manager", return_value=manager),
    ):
        context = lifespan(app)
        await context.__aenter__()
        assert await asyncio.to_thread(rebuild_started.wait, 1.0)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        try:
            await context.__aexit__(None, None, None)
        finally:
            release_rebuild.set()
        shutdown_elapsed = loop.time() - started_at

    return shutdown_elapsed, manager


def test_lifespan_preserves_flush_budget_when_retrieval_warm_is_still_running() -> None:
    shutdown_elapsed, manager = asyncio.run(_run_shutdown_with_blocked_retrieval_warm())

    assert shutdown_elapsed < 1.0
    manager.shutdown_flush.assert_called_once_with(5.0)
    manager.close.assert_not_called()


@pytest.mark.asyncio
async def test_lifespan_pins_batch_service_to_app_extensions(monkeypatch):
    import deerflow.extensions as extensions
    from app.gateway.app import lifespan
    from deerflow.config.subagent_batches_config import SubagentBatchesConfig
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.extensions.registry import ExtensionRegistry

    app = FastAPI()
    snapshot = ExtensionRegistry().build()
    app.state.extensions = snapshot
    monkeypatch.setattr(extensions, "_loaded", ExtensionRegistry().build())
    startup_config = MagicMock()
    startup_config.log_level = "INFO"
    startup_config.memory.enabled = False
    startup_config.scheduler.enabled = False
    startup_config.mcp_tasks.enabled = False
    startup_config.subagent_batches = SubagentBatchesConfig(enabled=True)
    startup_config.subagent_runtime = SubagentRuntimeConfig()
    channel_service = MagicMock()
    channel_service.get_status.return_value = {}

    @asynccontextmanager
    async def runtime(app, _config):
        app.state.subagent_batch_repo = object()
        yield

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", runtime),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
        patch("deerflow.subagents.batch_service.SubagentBatchService.start", AsyncMock()),
        patch("deerflow.subagents.batch_service.SubagentBatchService.stop", AsyncMock()),
    ):
        async with lifespan(app):
            assert app.state.subagent_batch_service._extensions is snapshot


def _gateway_lifespan_patches(startup_config, *, pool=None, browser_manager=None, computer_manager=None):
    """Common patch set for driving the Gateway lifespan in a unit test."""
    channel_service = MagicMock()
    channel_service.get_status.return_value = {}
    patches = [
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
        patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
        patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
        patch("app.channels.service.stop_channel_service", AsyncMock()),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
    ]
    if pool is not None:
        patches.append(patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool))
    if browser_manager is not None:
        patches.append(
            patch(
                "deerflow.community.browser_automation.get_browser_session_manager",
                return_value=browser_manager,
            )
        )
    if computer_manager is not None:
        patches.append(
            patch(
                "deerflow.computer.get_computer_session_manager",
                return_value=computer_manager,
            )
        )
    return patches


@asynccontextmanager
async def _lifespan_with_run_drain(manager, events, *, finalize=None, enabled=True):
    from app.gateway.app import lifespan
    from deerflow.runtime import RunManager, RunStatus

    runs = RunManager()
    drain_started = asyncio.Event()

    async def finish_run():
        await asyncio.wait_for(drain_started.wait(), timeout=5)
        await finalize()
        events.append("target_enqueued")

    @asynccontextmanager
    async def runtime(_app, _config):
        drained = False

        async def drain_runs():
            nonlocal drained
            if drained:
                return
            drained = True
            events.append("drain_start")
            drain_started.set()
            await runs.shutdown(timeout=1.0)
            events.append("drain_end")

        try:
            yield drain_runs
        finally:
            # Mirror the runtime fallback, including on the old flush-first path.
            await drain_runs()

    config = SimpleNamespace(log_level="INFO", memory=SimpleNamespace(enabled=enabled, token_counting="char", shutdown_flush_timeout_seconds=5.0))
    task = None
    try:
        with ExitStack() as stack:
            for patcher in _gateway_lifespan_patches(config):
                stack.enter_context(patcher)
            stack.enter_context(patch("app.gateway.app.langgraph_runtime", runtime))
            stack.enter_context(patch("deerflow.agents.memory.get_memory_manager", return_value=manager))
            stack.enter_context(patch("deerflow.extensions.notify.suspend_extension_system_observations", side_effect=lambda: events.append("system_observations_suspended")))
            async with lifespan(FastAPI()):
                if finalize is not None:
                    # Terminal workers are still awaited, but not cancelled.
                    record = await runs.create("target")
                    await runs.set_status(record.run_id, RunStatus.success)
                    record.task = task = asyncio.create_task(finish_run())
                yield stack
    finally:
        drain_started.set()
        if task is not None:
            await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_lifespan_drains_inflight_runs_before_memory_flush_and_close(tmp_path, caplog):
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem

    events = []
    seed_extracting = threading.Event()
    release_seed = threading.Event()
    writes_after_close = []
    processing_at_enqueue = []
    config = {"storage_path": str(tmp_path), "debounce_seconds": 300, "token_counting": "char"}

    class ObservedDeerMem(DeerMem):
        def shutdown_flush(self, timeout):
            events.append("flush_start")
            release_seed.set()
            completed = super().shutdown_flush(timeout)
            events.append("flush_end")
            return completed

        def close(self):
            events.append("close")
            super().close()

    manager = ObservedDeerMem(backend_config=config)

    def extract(*, thread_id, messages, **kwargs):
        if thread_id == "seed":
            seed_extracting.set()
            assert release_seed.wait(10), "shutdown never released the seed extraction"
        manager.create_fact(messages[0].content)
        return True

    async def finalize():
        if "close" in events:
            writes_after_close.append("target")
        processing_at_enqueue.append(manager._queue.is_processing)
        await manager.aadd("target", [HumanMessage(content="User prefers cedar"), AIMessage(content="Noted.")])
        assert manager._queue.pending_count == 1

    caplog.set_level(logging.INFO, logger="app.gateway.app")
    with patch.object(manager._updater, "update_memory", side_effect=extract):
        try:
            async with _lifespan_with_run_drain(manager, events, finalize=finalize):
                manager._queue.add_nowait("seed", [HumanMessage(content="User prefers maple")])
                assert await asyncio.to_thread(seed_extracting.wait, 5)
                assert manager._queue.is_processing
        finally:
            release_seed.set()
            if manager._queue.is_processing:
                await asyncio.to_thread(manager._queue.flush_sync, 5.0)
            manager._queue.clear()
            if "close" not in events:
                DeerMem.close(manager)

    assert events == ["drain_start", "target_enqueued", "drain_end", "system_observations_suspended", "flush_start", "flush_end", "close"]
    assert processing_at_enqueue == [True]
    assert not writes_after_close
    assert any(r.levelno == logging.INFO and "flush completed" in r.getMessage() for r in caplog.records)
    assert not any(r.levelno == logging.WARNING and "did not finish" in r.getMessage() for r in caplog.records)
    reopened = DeerMem(backend_config=config)
    try:
        assert {fact["content"] for fact in reopened.get_memory()["facts"]} == {"User prefers maple", "User prefers cedar"}
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_lifespan_drains_runs_before_close_on_flush_memory_backend():
    events = []
    persisted = []
    dropped_after_flush = []

    class CloseOnFlush:
        closed = False

        def warm(self):
            return None

        async def aadd(self, thread_id, messages):
            if self.closed:
                dropped_after_flush.append(thread_id)
                return
            persisted.extend(messages)

        def shutdown_flush(self, timeout):
            events.append("flush_start")
            self.closed = True
            return True

    manager = CloseOnFlush()
    async with _lifespan_with_run_drain(manager, events, finalize=lambda: manager.aadd("target", ["User prefers cedar"])):
        pass

    assert events.count("flush_start") == 1
    assert not dropped_after_flush
    assert persisted == ["User prefers cedar"]
    assert events.index("drain_end") < events.index("flush_start")


@pytest.mark.asyncio
async def test_lifespan_flushes_memory_once_when_run_drain_exhausts_budget(caplog, tmp_path, monkeypatch):
    from deerflow.config.paths import Paths

    monkeypatch.setattr("deerflow.config.paths._paths", Paths(tmp_path))

    from app.gateway import deps
    from app.gateway.app import lifespan
    from deerflow.config.app_config import AppConfig
    from deerflow.runtime import RunStatus

    app = FastAPI()
    config = AppConfig(
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        database={"backend": "memory"},
        memory={"enabled": True, "shutdown_flush_timeout_seconds": 5.0},
    )
    events = []
    release = asyncio.Event()
    manager = MagicMock(warm_retrieval=None)

    def flush(timeout):
        events.append("flush")
        return True

    manager.shutdown_flush.side_effect = flush
    manager.close.side_effect = lambda: events.append("close")

    task = None
    try:
        with ExitStack() as stack:
            for patcher in _gateway_lifespan_patches(config):
                stack.enter_context(patcher)
            stack.enter_context(patch("app.gateway.app.langgraph_runtime", deps.langgraph_runtime))
            stack.enter_context(patch.object(deps, "_RUN_DRAIN_TIMEOUT_SECONDS", 0.01))
            stack.enter_context(patch("deerflow.agents.memory.get_memory_manager", return_value=manager))
            stack.enter_context(patch("deerflow.extensions.notify.suspend_extension_system_observations", side_effect=lambda: events.append("suspend")))
            async with lifespan(app):
                runs = app.state.run_manager
                record = await runs.create("slow-finalizer")
                await runs.set_status(record.run_id, RunStatus.success)
                record.task = task = asyncio.create_task(release.wait())
                shutdown = runs.shutdown

                async def observe_shutdown(*, timeout):
                    await shutdown(timeout=timeout)
                    events.append("drain_end")

                drain = stack.enter_context(patch.object(runs, "shutdown", side_effect=observe_shutdown))

            drain.assert_awaited_once_with(timeout=deps._RUN_DRAIN_TIMEOUT_SECONDS)
            assert "Run drain exceeded" in caplog.text
            assert not task.done()
            assert record.status == RunStatus.success
            assert events[:4] == ["drain_end", "suspend", "flush", "close"]
            manager.shutdown_flush.assert_called_once_with(5.0)
            manager.close.assert_called_once_with()
    finally:
        release.set()
        if task is not None:
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["memory_enabled", "memory_disabled", "config_error", "drain_error", "flush_error", "retrieval_warm_timeout"])
async def test_lifespan_drain_runs_once_across_memory_shutdown_outcomes(case, caplog):
    events = []
    warm_started = asyncio.Event()
    release_warm = asyncio.Event()
    warm_task = None

    async def warm(_manager):
        nonlocal warm_task
        warm_task = asyncio.current_task()
        warm_started.set()
        await asyncio.wait_for(release_warm.wait(), timeout=5)

    def flush(timeout):
        events.append("flush_start")
        if case == "flush_error":
            raise RuntimeError("injected flush error")
        return True

    manager = MagicMock()
    manager.shutdown_flush.side_effect = flush
    if case != "retrieval_warm_timeout":
        manager.warm_retrieval = None
    try:
        with patch("app.gateway.app._warm_memory_retrieval", warm), patch("app.gateway.app._RETRIEVAL_WARM_SHUTDOWN_TIMEOUT_SECONDS", 0):
            async with _lifespan_with_run_drain(manager, events, enabled=case != "memory_disabled") as stack:
                if case == "drain_error":
                    shutdown = stack.enter_context(patch("deerflow.runtime.RunManager.shutdown", side_effect=RuntimeError("injected drain error")))
                    manager.close.side_effect = lambda: events.append("close")
                if case == "config_error":
                    stack.enter_context(patch("app.gateway.app.get_app_config", side_effect=RuntimeError("injected config error")))
                if case == "retrieval_warm_timeout":
                    await asyncio.wait_for(warm_started.wait(), timeout=2)
    finally:
        release_warm.set()
        if warm_task is not None:
            await asyncio.wait_for(warm_task, timeout=2)

    if case == "drain_error":
        shutdown.assert_awaited_once()
        assert "Failed to drain in-flight runs before memory shutdown" in caplog.text
        assert events == ["drain_start", "system_observations_suspended", "flush_start", "close"]
        return
    assert events.count("drain_start") == events.count("drain_end") == 1
    assert events.index("drain_end") < events.index("system_observations_suspended")
    if case in {"config_error", "flush_error"}:
        assert "Failed to flush memory queue on shutdown" in caplog.text
    if case in {"memory_disabled", "config_error"}:
        manager.shutdown_flush.assert_not_called()
        manager.close.assert_not_called()
    else:
        manager.shutdown_flush.assert_called_once_with(5.0)
        assert events.index("drain_end") < events.index("flush_start")
        if case == "retrieval_warm_timeout":
            assert "index rebuild is still running" in caplog.text
            manager.close.assert_not_called()
        else:
            manager.close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_mode", ["cluster", "standalone"])
async def test_lifespan_warms_cluster_sandbox_provider_off_loop(monkeypatch, redis_mode):
    from app.gateway.app import lifespan
    from deerflow.config.sandbox_config import SandboxConfig, SandboxOwnershipConfig
    from deerflow.sandbox import sandbox_provider

    config = MagicMock()
    config.log_level = "INFO"
    config.memory.enabled = False
    config.sandbox = SandboxConfig(use="aio", ownership=SandboxOwnershipConfig(type="redis", redis_mode=redis_mode))
    loop_thread = threading.get_ident()
    construction_threads = []
    provider = MagicMock()

    def build_provider():
        construction_threads.append(threading.get_ident())
        return provider

    monkeypatch.setattr(sandbox_provider, "_default_sandbox_provider", None)
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: config)
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_: build_provider)
    pool = MagicMock(close_all=AsyncMock())
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config, pool=pool):
            stack.enter_context(patcher)
        async with lifespan(FastAPI()):
            if redis_mode == "cluster":
                assert sandbox_provider.get_initialized_sandbox_provider() is provider
                assert sandbox_provider.get_sandbox_provider() is provider
                assert len(construction_threads) == 1
                assert construction_threads[0] != loop_thread
            else:
                assert sandbox_provider.get_initialized_sandbox_provider() is None

    assert provider.shutdown.call_count == (1 if redis_mode == "cluster" else 0)


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="SIGHUP is POSIX-only")
@pytest.mark.parametrize("backend", ["aio", "e2b"])
async def test_cluster_warmup_preserves_sighup_cleanup(monkeypatch, backend):
    from redis import RedisCluster
    from redis.cluster import NodesManager

    from app.gateway.app import lifespan
    from deerflow.community.aio_sandbox import AioSandboxProvider
    from deerflow.community.e2b_sandbox import E2BSandboxProvider
    from deerflow.config.sandbox_config import SandboxConfig, SandboxOwnershipConfig
    from deerflow.sandbox import sandbox_provider

    config = MagicMock()
    config.log_level = "INFO"
    config.memory.enabled = False
    config.sandbox = SandboxConfig(use=backend, ownership=SandboxOwnershipConfig(type="redis", redis_mode="cluster", redis_url="redis://seed:7000/0"))
    discovery_threads = []

    def discover(manager):
        discovery_threads.append(threading.current_thread())
        manager.default_node = next(iter(manager.startup_nodes.values()))

    monkeypatch.setattr(NodesManager, "initialize", discover)
    monkeypatch.setattr(RedisCluster, "command", lambda self: {})
    cls = AioSandboxProvider if backend == "aio" else E2BSandboxProvider
    monkeypatch.setattr(cls, "_load_config", lambda self: dict(ownership=config.sandbox.ownership, idle_timeout=0, replicas=1, overflow_policy="reject", reconciliation_max_seconds=1))
    if backend == "aio":
        monkeypatch.setattr(cls, "_create_backend", lambda self: MagicMock())
        monkeypatch.setattr(cls, "_reconcile_orphans", lambda self: None)
    else:
        monkeypatch.setattr(cls, "_start_maintenance_threads", lambda self: None)
    monkeypatch.setattr(sandbox_provider, "_default_sandbox_provider", None)
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: config)
    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_: cls)

    forwarded = []

    def previous(signum, frame):
        forwarded.append(signum)

    with ExitStack() as stack:
        stack.callback(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, previous))
        stop_handlers = [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)]
        for patcher in _gateway_lifespan_patches(config, pool=MagicMock(close_all=AsyncMock())):
            stack.enter_context(patcher)
        async with lifespan(FastAPI()):
            provider = sandbox_provider.get_sandbox_provider()
            assert discovery_threads and threading.main_thread() not in discovery_threads
            assert [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)] == stop_handlers
            handler = signal.getsignal(signal.SIGHUP)
            assert callable(handler) and handler is not previous
            with patch.object(provider, "shutdown", wraps=provider.shutdown) as shutdown:
                signal.raise_signal(signal.SIGHUP)
                shutdown.assert_called_once_with()
            assert forwarded == [signal.SIGHUP]
        assert signal.getsignal(signal.SIGHUP) is previous


def test_lifespan_closes_pooled_mcp_sessions_on_shutdown():
    """Pooled MCP sessions must be closed while the worker is still shutting down.

    Each pooled session owns a live transport (a stdio subprocess, or an
    SSE/HTTP connection) held by a dedicated owner task. Nothing else can reach
    that task once the event loop stops, so lifespan shutdown is the only place
    its ``__aexit__`` can run. The browser session manager is closed here for
    the same reason; the MCP pool used to be skipped.
    """
    from app.gateway.app import lifespan

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        pool = MagicMock()
        pool.close_all = AsyncMock()

        with ExitStack() as stack:
            for patcher in _gateway_lifespan_patches(startup_config, pool=pool):
                stack.enter_context(patcher)
            async with lifespan(app):
                pass

        pool.close_all.assert_awaited_once()

    asyncio.run(scenario())


def test_lifespan_continues_when_mcp_close_fails():
    """A failing MCP close must not abort the remaining shutdown hooks.

    Shutdown is best-effort by design: every hook is isolated so one broken
    teardown cannot strand the others.
    """
    from app.gateway.app import lifespan

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        pool = MagicMock()
        pool.close_all = AsyncMock(side_effect=RuntimeError("close failed"))
        browser_manager = MagicMock()
        browser_manager.close_all_sessions = AsyncMock(return_value=0)

        with ExitStack() as stack:
            for patcher in _gateway_lifespan_patches(startup_config, pool=pool, browser_manager=browser_manager):
                stack.enter_context(patcher)
            async with lifespan(app):
                pass

        pool.close_all.assert_awaited_once()
        browser_manager.close_all_sessions.assert_awaited_once()

    asyncio.run(scenario())


def test_lifespan_closes_mcp_sessions_created_during_run_drain(tmp_path, monkeypatch):
    """An active run can acquire a session after other shutdown hooks begin."""
    from deerflow.config.paths import Paths

    monkeypatch.setattr("deerflow.config.paths._paths", Paths(tmp_path))

    from app.gateway.app import lifespan
    from deerflow.mcp.session_pool import MCPSessionPool
    from deerflow.runtime import RunManager, RunStatus

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        pool = MCPSessionPool()
        run_manager = RunManager()
        record = await run_manager.create("mcp-shutdown-race")
        await run_manager.set_status(record.run_id, RunStatus.running)
        started = asyncio.Event()
        transport_closed = asyncio.Event()

        class SessionContext:
            async def __aenter__(self):
                self.owner = asyncio.current_task()
                return SimpleNamespace(initialize=AsyncMock())

            async def __aexit__(self, *_args):
                assert asyncio.current_task() is self.owner
                transport_closed.set()

        async def active_run():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await pool.get_session("server", "thread", {"transport": "stdio", "command": "unused"})

        async def drain_runs():
            await run_manager.shutdown(timeout=1.0)

        @asynccontextmanager
        async def runtime(_app, _config):
            record.task = asyncio.create_task(active_run())
            yield drain_runs

        try:
            with ExitStack() as stack:
                for patcher in _gateway_lifespan_patches(startup_config, pool=pool):
                    stack.enter_context(patcher)
                stack.enter_context(patch("app.gateway.app.langgraph_runtime", runtime))
                stack.enter_context(patch("langchain_mcp_adapters.sessions.create_session", side_effect=lambda _connection: SessionContext()))
                async with lifespan(app):
                    await asyncio.wait_for(started.wait(), timeout=2)

            assert record.task is not None and record.task.cancelled()
            assert transport_closed.is_set()
            assert not pool._entries
        finally:
            if record.task is not None and not record.task.done():
                record.task.cancel()
                await asyncio.gather(record.task, return_exceptions=True)
            await pool.close_all()

    asyncio.run(scenario())


def test_lifespan_closes_computer_sessions_and_isolates_mcp_and_computer_failures():
    """Shutdown awaits computer session cleanup even when MCP close fails, and vice versa."""
    from app.gateway.app import lifespan

    async def run_case(*, pool_error: Exception | None, computer_error: Exception | None):
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        pool = MagicMock(close_all=AsyncMock(side_effect=pool_error))
        computer_manager = MagicMock(close_all=AsyncMock(side_effect=computer_error if computer_error is not None else [1]))
        with ExitStack() as stack:
            for patcher in _gateway_lifespan_patches(startup_config, pool=pool, computer_manager=computer_manager):
                stack.enter_context(patcher)
            async with lifespan(app):
                pass
        pool.close_all.assert_awaited_once()
        computer_manager.close_all.assert_awaited_once()

    asyncio.run(run_case(pool_error=None, computer_error=None))
    asyncio.run(run_case(pool_error=RuntimeError("mcp boom"), computer_error=None))
    asyncio.run(run_case(pool_error=None, computer_error=RuntimeError("computer boom")))


def test_lifespan_closes_computer_sessions_created_during_run_drain():
    """A Computer Use session opened while runs drain is still closed during shutdown."""
    from app.gateway.app import lifespan
    from deerflow.computer.fake import FakeComputerBackend
    from deerflow.computer.session import ComputerScope, ComputerSessionKey, ComputerSessionManager
    from deerflow.runtime import RunManager, RunStatus

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0
        manager = ComputerSessionManager()
        backend = FakeComputerBackend(name="remote_cua", target_id="http://drain-box:3211")
        run_manager = RunManager()
        record = await run_manager.create("computer-shutdown-race")
        await run_manager.set_status(record.run_id, RunStatus.running)
        resume = asyncio.Event()
        session_created = asyncio.Event()

        async def active_run():
            await resume.wait()
            await manager.start(
                ComputerSessionKey(user_id="u1", thread_id="t1", thread_incarnation="inc1"),
                backend_factory=lambda _lease: backend,
                backend_name="remote_cua",
                scope=ComputerScope.FULL,
                ttl_seconds=60,
                idle_timeout_seconds=60,
            )
            session_created.set()
            await asyncio.Event().wait()

        @asynccontextmanager
        async def runtime(_app, _config):
            record.task = asyncio.create_task(active_run())
            try:
                yield
            finally:
                await run_manager.shutdown(timeout=1.0)

        async def shutdown_memory_backend(**_kwargs):
            resume.set()
            await asyncio.wait_for(session_created.wait(), timeout=5)

        try:
            with ExitStack() as stack:
                for patcher in _gateway_lifespan_patches(startup_config, pool=MagicMock(close_all=AsyncMock()), computer_manager=manager):
                    stack.enter_context(patcher)
                stack.enter_context(patch("app.gateway.app.langgraph_runtime", runtime))
                stack.enter_context(patch("app.gateway.app._shutdown_memory_backend", shutdown_memory_backend))
                async with lifespan(app):
                    pass

            assert record.task is not None and record.task.done()
            assert backend.closed is True
            assert manager.peek(ComputerSessionKey(user_id="u1", thread_id="t1", thread_incarnation="inc1")) is None
        finally:
            resume.set()
            if record.task is not None and not record.task.done():
                record.task.cancel()
                await asyncio.gather(record.task, return_exceptions=True)
            await manager.close_all()

    asyncio.run(scenario())


def test_lifespan_logs_mcp_close_failure_even_when_computer_close_times_out(caplog, monkeypatch):
    """An immediate MCP close failure must still be logged if computer close exhausts the shared timeout."""
    import app.gateway.app as gateway_app

    monkeypatch.setattr(gateway_app, "_SHUTDOWN_HOOK_TIMEOUT_SECONDS", 0.05)

    async def scenario():
        app = FastAPI()
        startup_config = MagicMock()
        startup_config.log_level = "INFO"
        startup_config.memory.enabled = False
        startup_config.memory.shutdown_flush_timeout_seconds = 5.0

        hang = asyncio.Event()

        async def _slow_computer_close():
            await hang.wait()

        pool = MagicMock(close_all=AsyncMock(side_effect=RuntimeError("mcp immediate boom")))
        computer_manager = MagicMock(close_all=AsyncMock(side_effect=_slow_computer_close))
        try:
            with caplog.at_level("WARNING", logger="app.gateway.app"):
                with ExitStack() as stack:
                    for patcher in _gateway_lifespan_patches(startup_config, pool=pool, computer_manager=computer_manager):
                        stack.enter_context(patcher)
                    async with gateway_app.lifespan(app):
                        pass
        finally:
            hang.set()

    asyncio.run(scenario())

    assert "Failed to close MCP sessions" in caplog.text
    assert "mcp immediate boom" in caplog.text
    assert "MCP and computer session shutdown exceeded" in caplog.text


# ── notification delivery worker wiring (issue #4254) ───────────────────────


@asynccontextmanager
async def _langgraph_with_scheduled_repos(app, _startup_config):
    app.state.scheduled_task_repo = MagicMock()
    app.state.scheduled_task_run_repo = MagicMock()
    yield


def _notification_startup_config(*, channel_connections_enabled: bool = True):
    from deerflow.config.channel_connections_config import ChannelConnectionsConfig

    return SimpleNamespace(
        log_level="INFO",
        memory=SimpleNamespace(token_counting="char", enabled=False, shutdown_flush_timeout_seconds=5.0),
        scheduler=SimpleNamespace(
            enabled=False,
            poll_interval_seconds=5,
            lease_seconds=30,
            max_concurrent_runs=1,
            max_concurrent_runs_per_user=2,
            multi_instance=False,
            queue_timeout_seconds=3600,
        ),
        run_ownership=SimpleNamespace(grace_seconds=30),
        channel_connections=ChannelConnectionsConfig.model_validate({"enabled": channel_connections_enabled}),
    )


async def _run_lifespan_with_notification_worker(*, channel_service_available: bool, visible_only_after_start: bool = False):
    from app.gateway.app import lifespan

    app = FastAPI()
    startup_config = _notification_startup_config()
    close_oidc_service = AsyncMock()
    stop_channel_service = AsyncMock()
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})
    worker_start = AsyncMock()
    worker_stop = AsyncMock()
    worker_instance = MagicMock()
    worker_instance.start = worker_start
    worker_instance.stop = worker_stop
    scheduled_service = MagicMock()
    scheduled_service.start = AsyncMock()
    scheduled_service.stop = AsyncMock()
    session_factory = MagicMock()
    shutdown_events: list[str] = []

    channel_service_started = False

    async def fake_start(_startup_config, **_kwargs):
        nonlocal channel_service_started
        channel_service_started = True
        return fake_service

    def fake_get_channel_service():
        # The real accessor returns None until start_channel_service() has run.
        if not channel_service_available or (visible_only_after_start and not channel_service_started):
            return None
        return fake_service

    async def record_worker_stop():
        shutdown_events.append("worker")

    async def record_channel_stop():
        shutdown_events.append("channels")

    worker_stop.side_effect = record_worker_stop
    stop_channel_service.side_effect = record_channel_stop
    worker_factory = MagicMock(return_value=worker_instance)

    with (
        patch("app.gateway.app.get_app_config", return_value=startup_config),
        patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
        patch("app.gateway.app.langgraph_runtime", _langgraph_with_scheduled_repos),
        patch("app.gateway.app._ensure_admin_user", AsyncMock()),
        patch("deerflow.skills.projection.ensure_public_skill_projection"),
        patch("app.gateway.app.auth.close_oidc_service", close_oidc_service),
        patch("app.channels.service.start_channel_service", side_effect=fake_start),
        patch("app.channels.service.get_channel_service", side_effect=fake_get_channel_service),
        patch("app.channels.service.stop_channel_service", stop_channel_service),
        patch("deerflow.persistence.engine.get_session_factory", return_value=session_factory),
        patch("app.scheduler.ScheduledTaskService", return_value=scheduled_service),
        patch("app.scheduler.notification_delivery.NotificationDeliveryWorker", worker_factory),
        patch("deerflow.persistence.run.RunRepository"),
    ):
        async with lifespan(app):
            worker_on_app = getattr(app.state, "notification_delivery_worker", None)
        worker_instance.factory_kwargs = worker_factory.call_args.kwargs if worker_factory.call_args else None
        return worker_start, worker_stop, stop_channel_service, worker_on_app, shutdown_events, scheduled_service


def test_lifespan_skips_notification_worker_when_channel_service_missing(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="app.gateway.app")
    worker_start, worker_stop, stop_channel_service, worker_on_app, _shutdown_events, scheduled_service = asyncio.run(_run_lifespan_with_notification_worker(channel_service_available=False))

    worker_start.assert_not_awaited()
    assert worker_on_app is None
    assert any("write-only outbox" in record.message for record in caplog.records)
    # The enqueue side was wired with the scheduler; without delivery it is switched off again.
    scheduled_service.detach_notification_outbox.assert_called_once_with()
    stop_channel_service.assert_awaited_once()


def test_lifespan_starts_notification_worker_when_enqueue_and_channel_are_wired() -> None:
    worker_start, worker_stop, stop_channel_service, worker_on_app, shutdown_events, scheduled_service = asyncio.run(_run_lifespan_with_notification_worker(channel_service_available=True))

    worker_start.assert_awaited_once()
    assert worker_on_app is not None
    # The worker re-checks the target's connection at delivery time, so it
    # must be handed the connection repository's lookup, not left unwired.
    resolve_connections = worker_on_app.factory_kwargs["resolve_connections"]
    assert resolve_connections is not None
    assert getattr(resolve_connections, "__name__", None) == "list_connections"
    # Notices of owners without a UI language preference use channel_connections.notification_locale.
    assert worker_on_app.factory_kwargs["default_locale"] == "en-US"
    scheduled_service.detach_notification_outbox.assert_not_called()
    worker_stop.assert_awaited_once()
    stop_channel_service.assert_awaited_once()
    assert shutdown_events.index("worker") < shutdown_events.index("channels")


def test_lifespan_wires_notifications_after_the_channel_service_starts() -> None:
    # The lifespan starts the scheduler before the channel service (#5035), so the
    # outbox has to look the channel service up after that start.
    worker_start, worker_stop, _stop_channel_service, worker_on_app, _shutdown_events, scheduled_service = asyncio.run(_run_lifespan_with_notification_worker(channel_service_available=True, visible_only_after_start=True))

    worker_start.assert_awaited_once()
    assert worker_on_app is not None
    scheduled_service.detach_notification_outbox.assert_not_called()
    worker_stop.assert_awaited_once()


def test_lifespan_detaches_the_outbox_when_the_delivery_worker_cannot_start() -> None:
    from app.gateway.app import lifespan

    app = FastAPI()
    scheduled_service = MagicMock()
    scheduled_service.start = AsyncMock()
    scheduled_service.stop = AsyncMock()
    worker_instance = MagicMock()
    worker_instance.start = AsyncMock(side_effect=RuntimeError("worker cannot start"))
    fake_service = MagicMock()
    fake_service.get_status = MagicMock(return_value={})

    async def run() -> None:
        with (
            patch("app.gateway.app.get_app_config", return_value=_notification_startup_config()),
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.langgraph_runtime", _langgraph_with_scheduled_repos),
            patch("app.gateway.app._ensure_admin_user", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=fake_service)),
            patch("app.channels.service.get_channel_service", return_value=fake_service),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.persistence.engine.get_session_factory", return_value=MagicMock()),
            patch("app.scheduler.ScheduledTaskService", return_value=scheduled_service),
            patch("app.scheduler.notification_delivery.NotificationDeliveryWorker", return_value=worker_instance),
            patch("deerflow.persistence.run.RunRepository"),
        ):
            async with lifespan(app):
                assert getattr(app.state, "notification_delivery_worker", None) is None

    asyncio.run(run())

    # Startup survives, and nothing keeps enqueueing rows that no worker would send.
    scheduled_service.detach_notification_outbox.assert_called_once_with()


@pytest.mark.asyncio
async def test_delegated_restore_waits_for_agent_runs_host_installation(monkeypatch):
    from app.gateway.deps import _agent_runs_host_after_install

    app = SimpleNamespace(state=SimpleNamespace())
    installed = asyncio.Event()
    # Extension services start before the AgentRuns host exists, so a restore
    # issued during that window waits for the installation signal instead of
    # failing the unattended recovery scan outright.
    waiter = asyncio.create_task(_agent_runs_host_after_install(app, installed))
    assert not waiter.done()
    app.state.agent_runs_host = object()
    installed.set()
    assert await asyncio.wait_for(waiter, 1) is app.state.agent_runs_host
    # A startup that never installs the host fails closed per record within
    # the bounded budget; manual recovery stays available.
    monkeypatch.setattr("app.gateway.deps._EXTENSION_RESTORE_READY_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(RuntimeError, match="Agent run host unavailable"):
        await _agent_runs_host_after_install(SimpleNamespace(state=SimpleNamespace()), asyncio.Event())


@pytest.mark.asyncio
async def test_lifespan_rejects_invalid_redis_cluster_sandbox_before_building_provider(monkeypatch):
    """Unified startup binding must reject invalid config BEFORE eager Redis Cluster warmup."""
    from app.gateway.app import lifespan
    from deerflow.config.sandbox_config import SandboxConfig, SandboxOwnershipConfig
    from deerflow.sandbox import sandbox_provider

    config = MagicMock()
    config.log_level = "INFO"
    config.memory.enabled = False
    config.sandbox = SandboxConfig(
        use="aio",
        provisioner_url="http://provisioner:8002",
        ownership=SandboxOwnershipConfig(type="redis", redis_mode="cluster"),
        environment={f"OPERATOR_{index}": "true" for index in range(33)},
    )
    constructor_calls = 0

    def fail_if_constructed():
        nonlocal constructor_calls
        constructor_calls += 1
        return MagicMock()

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_: fail_if_constructed)
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config, pool=MagicMock(close_all=AsyncMock())):
            stack.enter_context(patcher)
        with pytest.raises(SystemExit) as exc_info:
            async with lifespan(FastAPI()):
                pytest.fail("invalid sandbox config must abort before yielding")

    msg = str(exc_info.value)
    assert "sandbox.environment carries 33 entries" in msg
    assert "config.yaml" in msg
    assert constructor_calls == 0
    assert sandbox_provider.get_active_sandbox_binding() is None


@pytest.mark.asyncio
async def test_lifespan_logs_secret_free_sandbox_binding_summary_and_populates_app_state(caplog):
    from app.gateway.app import lifespan
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import sandbox_provider

    secret_api_key = "prov-api-key-secret-777"
    secret_env_val = "env-secret-value-888"
    config = MagicMock()
    config.log_level = "INFO"
    config.memory.enabled = False
    config.sandbox = SandboxConfig(
        use="aio",
        provisioner_url="http://provisioner:8002",
        provisioner_api_key=secret_api_key,
        environment={"APP_TOKEN": secret_env_val},
    )
    app = FastAPI()
    with caplog.at_level("INFO", logger="app.gateway.app"), ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config, pool=MagicMock(close_all=AsyncMock())):
            stack.enter_context(patcher)
        async with lifespan(app):
            binding = app.state.sandbox_binding
            assert binding is not None
            assert binding is sandbox_provider.get_active_sandbox_binding()
            assert binding.provider_id == "aio"
            assert binding.factory_path == "deerflow.community.aio_sandbox:AioSandboxProvider"
            assert binding.capabilities.lark_cli_runtime_mode == "remote_probe"

    assert app.state.sandbox_binding is None
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert "Bound sandbox provider=aio factory=deerflow.community.aio_sandbox:AioSandboxProvider" in caplog.text
    assert secret_api_key not in caplog.text
    assert secret_env_val not in caplog.text


@pytest.mark.asyncio
async def test_lifespan_partial_failure_cleans_binding_and_conflict_preserves_existing():
    from app.gateway.app import lifespan
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import sandbox_provider

    # 1. Partial failure after binding clears the binding so a subsequent lifespan can switch cleanly.
    config_aio = MagicMock()
    config_aio.log_level = "INFO"
    config_aio.memory.enabled = False
    config_aio.sandbox = SandboxConfig(use="aio")

    @asynccontextmanager
    async def failing_runtime(_app, _cfg):
        raise RuntimeError("runtime startup boom")
        yield  # pragma: no cover

    app = FastAPI()
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config_aio, pool=MagicMock(close_all=AsyncMock())):
            stack.enter_context(patcher)
        stack.enter_context(patch("app.gateway.app.langgraph_runtime", failing_runtime))
        with pytest.raises(RuntimeError, match="runtime startup boom"):
            async with lifespan(app):
                pass
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert app.state.sandbox_binding is None

    # Subsequent lifespan with a different provider succeeds cleanly and closes MCP + computer sessions on exit.
    config_local = MagicMock()
    config_local.log_level = "INFO"
    config_local.memory.enabled = False
    config_local.sandbox = SandboxConfig(use="local")
    success_pool = MagicMock(close_all=AsyncMock())
    success_computer = MagicMock(close_all=AsyncMock(return_value=0))
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config_local, pool=success_pool, computer_manager=success_computer):
            stack.enter_context(patcher)
        async with lifespan(app):
            assert app.state.sandbox_binding.provider_id == "local"
    assert sandbox_provider.get_active_sandbox_binding() is None
    success_pool.close_all.assert_awaited_once()
    success_computer.close_all.assert_awaited_once()

    # 2. Conflict against a pre-existing active binding rejects startup WITHOUT wiping
    # the active binding/app.state OR closing shared MCP/computer sessions.
    existing = sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
    conflict_app = FastAPI()
    conflict_app.state.sandbox_binding = existing
    conflict_pool = MagicMock(close_all=AsyncMock())
    conflict_computer = MagicMock(close_all=AsyncMock(return_value=0))
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config_aio, pool=conflict_pool, computer_manager=conflict_computer):
            stack.enter_context(patcher)
        with pytest.raises(SystemExit) as exc_info:
            async with lifespan(conflict_app):
                pytest.fail("conflicting sandbox binding must abort startup")
    assert "config.yaml" in str(exc_info.value)
    assert sandbox_provider.get_active_sandbox_binding() is existing
    assert conflict_app.state.sandbox_binding is existing
    conflict_pool.close_all.assert_not_awaited()
    conflict_computer.close_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_with_mcp_pool_shutdown_skips_shared_session_teardown_on_binding_conflict(monkeypatch):
    """Direct ``_runtime_with_mcp_pool_shutdown`` conflict must skip MCP and computer session close hooks."""
    from app.gateway.app import _runtime_with_mcp_pool_shutdown
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import sandbox_provider

    existing = sandbox_provider.bind_sandbox_config(SandboxConfig(use="local"))
    conflict_app = FastAPI()
    conflict_app.state.sandbox_binding = existing
    pool = MagicMock(close_all=AsyncMock())
    computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
    monkeypatch.setattr("deerflow.mcp.session_pool.get_session_pool", lambda: pool)
    monkeypatch.setattr("deerflow.computer.get_computer_session_manager", lambda: computer_manager)

    conflict_config = AppConfig(sandbox={"use": "aio"}, database={"backend": "memory"})
    with pytest.raises(SystemExit) as exc_info:
        async with _runtime_with_mcp_pool_shutdown(conflict_app, conflict_config):
            pytest.fail("conflicting sandbox binding must abort before entering runtime")

    assert "config.yaml" in str(exc_info.value)
    assert sandbox_provider.get_active_sandbox_binding() is existing
    assert conflict_app.state.sandbox_binding is existing
    pool.close_all.assert_not_awaited()
    computer_manager.close_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_lifespan_conflict_preserves_cached_config_singletons_and_subagent_capacity(tmp_path, monkeypatch):
    """Conflicting Gateway startup (including ``create_app()``) must reject before committing AppConfig, singletons, or shared capacity."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.config.title_config import get_title_config, load_title_config_from_dict
    from deerflow.sandbox import sandbox_provider
    from deerflow.subagents import capacity as capacity_module

    cfg_path = tmp_path / "config.yaml"

    def _write(sandbox_use: str, *, title_enabled: bool, max_running: int) -> None:
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": sandbox_use},
                    "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                    "title": {"enabled": title_enabled},
                    "subagent_runtime": {"max_running": max_running},
                    "memory": {"enabled": False},
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_capacity_state = (capacity_module._config, capacity_module._controller, capacity_module._controller_loop)
    saved_title_config = get_title_config()
    try:
        reset_app_config()
        load_title_config_from_dict({})
        with capacity_module._state_lock:
            capacity_module._config = capacity_module.SubagentRuntimeConfig()
            capacity_module._controller = None
            capacity_module._controller_loop = None

        # 1. Start a local embedded client first.
        _write("local", title_enabled=False, max_running=3)
        DeerFlowClient(config_path=str(cfg_path))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        assert local_binding is not None
        assert local_binding.provider_id == "local"
        assert app_config_module._app_config is not None
        assert app_config_module._app_config.sandbox.use == "local"
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3

        # 2. Edit config.yaml on disk to AIO with different title and subagent capacity settings.
        _write("aio", title_enabled=True, max_running=9)

        # 3. Construct the Gateway app via create_app() and then enter lifespan using real get_app_config().
        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            gateway_app = create_app()
            # create_app() must not publish the conflicting AIO config or mutate title singletons.
            assert app_config_module._app_config is not None
            assert app_config_module._app_config.sandbox.use == "local"
            assert get_title_config().enabled is False

            with pytest.raises(SystemExit) as exc_info:
                async with lifespan(gateway_app):
                    pytest.fail("conflicting AIO gateway startup must abort")

        assert "config.yaml" in str(exc_info.value)
        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert app_config_module._app_config is not None
        assert app_config_module._app_config.sandbox.use == "local"
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()
    finally:
        reset_app_config()
        load_title_config_from_dict(saved_title_config.model_dump())
        with capacity_module._state_lock:
            capacity_module._config, capacity_module._controller, capacity_module._controller_loop = saved_capacity_state


@pytest.mark.asyncio
async def test_lifespan_reuse_preserves_existing_client_provider_and_sessions_when_runtime_gate_fails(tmp_path, monkeypatch):
    """When Gateway reuses an existing client's binding and a startup/runtime gate fails, preserve client config, capacity, provider, and sessions."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.config.title_config import get_title_config, load_title_config_from_dict
    from deerflow.sandbox import sandbox_provider
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError
    from deerflow.subagents import capacity as capacity_module

    local_cfg = tmp_path / "config.yaml"
    aio_cfg = tmp_path / "aio.yaml"

    def _write_local(*, title_enabled: bool, max_running: int) -> None:
        local_cfg.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": "local"},
                    "database": {"backend": "memory"},
                    "memory": {"enabled": False},
                    "title": {"enabled": title_enabled},
                    "subagent_runtime": {"max_running": max_running},
                    "models": [{"name": "local-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )

    aio_cfg.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "aio"},
                "database": {"backend": "memory"},
                "memory": {"enabled": False},
                "models": [{"name": "aio-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_capacity_state = (capacity_module._config, capacity_module._controller, capacity_module._controller_loop)
    saved_title_config = get_title_config()
    try:
        reset_app_config()
        load_title_config_from_dict({})
        with capacity_module._state_lock:
            capacity_module._config = capacity_module.SubagentRuntimeConfig()
            capacity_module._controller = None
            capacity_module._controller_loop = None

        # 1. Initialize a local embedded client (title disabled, capacity 3) and materialize its provider.
        _write_local(title_enabled=False, max_running=3)
        DeerFlowClient(config_path=str(local_cfg))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        local_provider = sandbox_provider.get_sandbox_provider()
        assert local_binding is not None
        assert local_binding.provider_id == "local"
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3

        # 2. Edit config.yaml keeping sandbox=local but changing title=true and capacity=9,
        # then start Gateway with GATEWAY_WORKERS=2 on memory DB.
        _write_local(title_enabled=True, max_running=9)
        monkeypatch.setenv("GATEWAY_WORKERS", "2")
        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        gateway_app = FastAPI()
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            with pytest.raises(SystemExit):
                async with lifespan(gateway_app):
                    pytest.fail("multi-worker gate must reject memory database")

        # Pre-existing local client's config, singletons, capacity, provider, binding, and shared pools must survive intact.
        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        assert app_config_module._app_config is not None
        assert app_config_module._app_config.title.enabled is False
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()

        # 3. Also verify that when startup gates pass and provisional reuse reaches langgraph_runtime(),
        # a later failure inside langgraph_runtime() before yield releases adoption without tearing down
        # the existing client's provider, binding, or shared session pools.
        monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
        _write_local(title_enabled=False, max_running=3)

        @asynccontextmanager
        async def failing_runtime(_app, _cfg):
            raise RuntimeError("late runtime init failure")
            yield  # pragma: no cover

        late_fail_app = FastAPI()
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.langgraph_runtime", failing_runtime),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            with pytest.raises(RuntimeError, match="late runtime init failure"):
                async with lifespan(late_fail_app):
                    pytest.fail("failing runtime must abort startup")

        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        assert late_fail_app.state.sandbox_binding is None
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()

        # 4. A new incompatible AIO client must still be rejected while the original local client is alive.
        with pytest.raises(SandboxConfigBindingError, match="Sandbox configuration conflict"):
            DeerFlowClient(config_path=str(aio_cfg))
        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
    finally:
        reset_app_config()
        load_title_config_from_dict(saved_title_config.model_dump())
        with capacity_module._state_lock:
            capacity_module._config, capacity_module._controller, capacity_module._controller_loop = saved_capacity_state


@pytest.mark.asyncio
async def test_outer_runtime_and_inner_langgraph_runtime_validate_once_and_clean_up_on_exit(monkeypatch):
    """Entering ``_runtime_with_mcp_pool_shutdown`` -> real ``langgraph_runtime`` validates once and cleans up via outer shutdown."""
    from app.gateway.app import _runtime_with_mcp_pool_shutdown
    from deerflow.config.app_config import AppConfig
    from deerflow.sandbox import sandbox_provider

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE"):
        monkeypatch.delenv(name, raising=False)

    validate_calls = 0
    original_validate = sandbox_provider.resolve_and_validate_sandbox_config

    def counted_validate(sandbox_config, *, descriptor=None):
        nonlocal validate_calls
        validate_calls += 1
        return original_validate(sandbox_config, descriptor=descriptor)

    class _StopAfterRuntimeChecks(Exception):
        pass

    monkeypatch.setattr(sandbox_provider, "resolve_and_validate_sandbox_config", counted_validate)
    monkeypatch.setattr("app.gateway.deps._validate_login_throttle_storage", lambda _cfg: (_ for _ in ()).throw(_StopAfterRuntimeChecks()))
    pool = SimpleNamespace(close_all=AsyncMock())
    monkeypatch.setattr("deerflow.mcp.session_pool.get_session_pool", lambda: pool)

    app = FastAPI()
    config = AppConfig(sandbox={"use": "local"}, database={"backend": "memory"})
    with pytest.raises(_StopAfterRuntimeChecks):
        async with _runtime_with_mcp_pool_shutdown(app, config):
            pytest.fail("inner runtime check should have aborted")

    # Outer lifespan validated once; inner langgraph_runtime skipped duplicate validation; outer finally cleaned up.
    assert validate_calls == 1
    assert sandbox_provider.get_active_sandbox_binding() is None
    assert app.state.sandbox_binding is None


@pytest.mark.asyncio
async def test_lifespan_rolls_back_binding_if_startup_fails_before_runtime_entry():
    """If Gateway startup fails after binding sandbox config but before entering runtime, roll back without closing shared pools."""
    from app.gateway.app import lifespan
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import sandbox_provider

    config_aio = MagicMock()
    config_aio.log_level = "INFO"
    config_aio.memory.enabled = False
    config_aio.sandbox = SandboxConfig(use="aio")

    pool = MagicMock(close_all=AsyncMock())
    computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
    app = FastAPI()
    with ExitStack() as stack:
        for patcher in _gateway_lifespan_patches(config_aio, pool=pool, computer_manager=computer_manager):
            stack.enter_context(patcher)
        stack.enter_context(
            patch(
                "app.gateway.app.ensure_browser_runtime_available",
                side_effect=RuntimeError("browser check failed"),
            )
        )
        with pytest.raises(RuntimeError, match="browser check failed"):
            async with lifespan(app):
                pytest.fail("startup must abort on pre-runtime error")

    assert sandbox_provider.get_active_sandbox_binding() is None
    assert app.state.sandbox_binding is None
    pool.close_all.assert_not_awaited()
    computer_manager.close_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_lifespan_failed_db_init_preserves_provider_adopted_by_client_during_startup(tmp_path, monkeypatch):
    """If an embedded client adopts Gateway's binding and builds the provider while DB init is paused, DB failure must keep both."""
    import yaml

    import deerflow.config.app_config as app_config_module
    import deerflow.persistence.engine as persistence_engine
    from app.gateway.app import lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.sandbox import sandbox_provider
    from deerflow.sandbox.sandbox_provider import SandboxConfigBindingError

    local_cfg = tmp_path / "config.yaml"
    aio_cfg = tmp_path / "aio.yaml"
    local_cfg.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "local"},
                "database": {"backend": "memory"},
                "memory": {"enabled": False},
                "models": [{"name": "local-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
            }
        ),
        encoding="utf-8",
    )
    aio_cfg.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "aio"},
                "database": {"backend": "memory"},
                "memory": {"enabled": False},
                "models": [{"name": "aio-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
            }
        ),
        encoding="utf-8",
    )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    entered_db_init = asyncio.Event()
    release_db_init = asyncio.Event()

    async def paused_failing_init_engine(_db_config):
        entered_db_init.set()
        await release_db_init.wait()
        raise RuntimeError("db init boom")

    monkeypatch.setattr(persistence_engine, "init_engine_from_config", paused_failing_init_engine)

    pool = MagicMock(close_all=AsyncMock())
    computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
    channel_service = MagicMock()
    channel_service.get_status.return_value = {}
    gateway_app = FastAPI()

    async def run_gateway():
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            async with lifespan(gateway_app):
                pytest.fail("db init failure must abort lifespan")

    try:
        reset_app_config()
        gateway_task = asyncio.create_task(run_gateway())
        try:
            await asyncio.wait_for(entered_db_init.wait(), timeout=5.0)
            installed_binding = sandbox_provider.get_active_sandbox_binding()
            assert installed_binding is not None
            assert installed_binding.provider_id == "local"

            # Embedded client adopts Gateway's local binding and constructs the provider while DB init is paused.
            await asyncio.to_thread(DeerFlowClient, config_path=str(local_cfg))
            client_provider = await asyncio.to_thread(sandbox_provider.get_sandbox_provider)
            assert sandbox_provider.get_initialized_sandbox_provider() is client_provider

            release_db_init.set()
            with pytest.raises(RuntimeError, match="db init boom"):
                await gateway_task
        finally:
            release_db_init.set()
            if not gateway_task.done():
                gateway_task.cancel()
                await asyncio.gather(gateway_task, return_exceptions=True)

        # Surviving client keeps its binding and provider; failed Gateway app clears its own state and skips shared pools.
        assert sandbox_provider.get_active_sandbox_binding() is installed_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is client_provider
        assert gateway_app.state.sandbox_binding is None
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()

        # Incompatible AIO client is still rejected while the surviving local client is active.
        with pytest.raises(SandboxConfigBindingError, match="Sandbox configuration conflict"):
            DeerFlowClient(config_path=str(aio_cfg))
        assert sandbox_provider.get_active_sandbox_binding() is installed_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is client_provider
    finally:
        reset_app_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch_kind", ["mode", "snapshot_frequency"])
async def test_lifespan_pre_commit_rejects_checkpoint_mismatch_preserving_config_and_capacity(tmp_path, monkeypatch, mismatch_kind):
    """Gateway pre-commit gates must reject frozen checkpoint mode/frequency mismatches before publishing config or capacity."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.config.title_config import get_title_config, load_title_config_from_dict
    from deerflow.runtime import checkpoint_mode
    from deerflow.sandbox import sandbox_provider
    from deerflow.subagents import capacity as capacity_module

    cfg_path = tmp_path / "config.yaml"

    def _write(*, mode: str, freq: int, title_enabled: bool, max_running: int) -> None:
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": "local"},
                    "database": {
                        "backend": "memory",
                        "checkpoint_channel_mode": mode,
                        "checkpoint_delta": {"snapshot_frequency": freq},
                    },
                    "title": {"enabled": title_enabled},
                    "subagent_runtime": {"max_running": max_running},
                    "memory": {"enabled": False},
                    "models": [{"name": "local-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_capacity_state = (capacity_module._config, capacity_module._controller, capacity_module._controller_loop)
    saved_title = get_title_config()
    saved_mode = checkpoint_mode._frozen_checkpoint_channel_mode
    saved_freq = checkpoint_mode._frozen_checkpoint_snapshot_frequency
    try:
        reset_app_config()
        load_title_config_from_dict({})
        checkpoint_mode._frozen_checkpoint_channel_mode = None
        checkpoint_mode._frozen_checkpoint_snapshot_frequency = None
        with capacity_module._state_lock:
            capacity_module._config = capacity_module.SubagentRuntimeConfig()
            capacity_module._controller = None
            capacity_module._controller_loop = None

        _write(mode="full", freq=20, title_enabled=False, max_running=3)
        DeerFlowClient(config_path=str(cfg_path))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        local_provider = sandbox_provider.get_sandbox_provider()
        assert local_binding is not None
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3

        if mismatch_kind == "mode":
            _write(mode="delta", freq=20, title_enabled=True, max_running=9)
        else:
            _write(mode="full", freq=5, title_enabled=True, max_running=9)

        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0)),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            with pytest.raises(checkpoint_mode.CheckpointModeReconfigurationError):
                async with lifespan(FastAPI()):
                    pytest.fail("checkpoint mismatch must abort Gateway startup")

        assert app_config_module._app_config is not None
        assert app_config_module._app_config.database.checkpoint_channel_mode == "full"
        assert app_config_module._app_config.database.checkpoint_delta.snapshot_frequency == 20
        assert get_title_config().enabled is False
        assert capacity_module.configured_subagent_max_running() == 3
        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()
    finally:
        reset_app_config()
        load_title_config_from_dict(saved_title.model_dump())
        checkpoint_mode._frozen_checkpoint_channel_mode = saved_mode
        checkpoint_mode._frozen_checkpoint_snapshot_frequency = saved_freq
        with capacity_module._state_lock:
            capacity_module._config, capacity_module._controller, capacity_module._controller_loop = saved_capacity_state


@pytest.mark.asyncio
async def test_rejected_gateway_create_app_preserves_process_wide_extensions(tmp_path, monkeypatch):
    """A rejected conflicting Gateway constructed via ``create_app()`` must not overwrite existing process-wide extensions."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.extensions import (
        get_agent_build_extensions,
        get_loaded_extensions,
        get_runtime_diagnostics,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )
    from deerflow.sandbox import sandbox_provider

    cfg_path = tmp_path / "config.yaml"

    def _write(*, sandbox_use: str, plugins: list[dict]) -> None:
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": sandbox_use},
                    "plugins": plugins,
                    "memory": {"enabled": False},
                    "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_extensions = get_loaded_extensions()
    saved_diagnostics = get_runtime_diagnostics()
    try:
        reset_app_config()
        reset_loaded_extensions()
        reset_runtime_diagnostics()

        # 1. Start with an app that loads install_ok middleware. Even before a
        # client binds a sandbox, a second create_app() must defer publishing
        # over already-loaded process-wide extensions.
        _write(
            sandbox_use="local",
            plugins=[{"use": "extension_test_fixtures.demo_extensions:install_ok"}],
        )
        with patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])):
            original_app = create_app()
        assert original_app.state.extensions.has_middleware_contributors is True
        assert get_agent_build_extensions().has_middleware_contributors is True

        _write(sandbox_use="aio", plugins=[])
        with patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])):
            unbound_candidate_app = create_app()
        assert unbound_candidate_app.state._extensions_pending_publish is True
        assert get_agent_build_extensions().has_middleware_contributors is True

        _write(
            sandbox_use="local",
            plugins=[{"use": "extension_test_fixtures.demo_extensions:install_ok"}],
        )
        DeerFlowClient(config_path=str(cfg_path))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        assert local_binding is not None

        # 2. Switch config.yaml to AIO with no plugins, construct a second Gateway app, and reject on lifespan.
        _write(sandbox_use="aio", plugins=[])
        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            conflicting_app = create_app()
            assert conflicting_app.state.extensions.has_middleware_contributors is False
            # Candidate extensions remain local to conflicting_app; process-wide middleware stays intact.
            assert get_agent_build_extensions().has_middleware_contributors is True

            with pytest.raises(SystemExit):
                async with lifespan(conflicting_app):
                    pytest.fail("conflicting AIO gateway must abort")

        assert get_agent_build_extensions().has_middleware_contributors is True
        assert original_app.state.extensions.has_middleware_contributors is True
        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()
    finally:
        reset_app_config()
        set_loaded_extensions(saved_extensions)
        initialize_runtime_diagnostics(saved_diagnostics)


@pytest.mark.asyncio
async def test_deferred_extension_publish_memory_manager_captures_published_extensions(tmp_path, monkeypatch):
    """Both pre-existing cached and newly constructed memory managers must observe deferred extensions once published."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.agents.memory import get_memory_manager, reset_memory_manager
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.extensions import (
        get_loaded_extensions,
        get_runtime_diagnostics,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "local"},
                "database": {"backend": "memory"},
                "memory": {"enabled": False},
                "plugins": [{"use": "extension_test_fixtures.demo_extensions:install_ok"}],
                "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
            }
        ),
        encoding="utf-8",
    )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_extensions = get_loaded_extensions()
    saved_diagnostics = get_runtime_diagnostics()
    try:
        reset_app_config()
        reset_loaded_extensions()
        reset_runtime_diagnostics()
        reset_memory_manager()

        # Pre-bind local sandbox via embedded client AND construct the cached memory manager
        # BEFORE Gateway starts, while process-wide extensions are still empty.
        DeerFlowClient(config_path=str(cfg_path))
        assert get_loaded_extensions().has_middleware_contributors is False

        from deerflow.agents.memory.manager import LangfuseMemoryCallbacks

        built_callbacks: list[LangfuseMemoryCallbacks] = []
        original_callbacks_init = LangfuseMemoryCallbacks.__init__

        def record_callbacks_init(self, *, extensions=None) -> None:
            original_callbacks_init(self, extensions=extensions)
            built_callbacks.append(self)

        monkeypatch.setattr(LangfuseMemoryCallbacks, "__init__", record_callbacks_init)
        preexisting_manager = get_memory_manager()
        assert len(built_callbacks) == 1
        assert built_callbacks[0]._extensions.has_middleware_contributors is False

        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
        ):
            gateway_app = create_app()
            assert gateway_app.state._extensions_pending_publish is True
            assert gateway_app.state.extensions.has_middleware_contributors is True
            async with lifespan(gateway_app):
                assert gateway_app.state._extensions_pending_publish is False
                assert get_loaded_extensions() is gateway_app.state.extensions
                # Even the pre-existing cached memory manager now observes gateway_app.state.extensions.
                assert get_memory_manager() is preexisting_manager
                assert built_callbacks[0]._extensions is gateway_app.state.extensions
    finally:
        reset_memory_manager()
        reset_app_config()
        set_loaded_extensions(saved_extensions)
        initialize_runtime_diagnostics(saved_diagnostics)


@pytest.mark.asyncio
async def test_lifespan_late_scheduler_failure_preserves_reused_client_resources_and_extensions(tmp_path, monkeypatch):
    """A post-langgraph_runtime startup failure (e.g., scheduler.start()) must preserve an existing client's provider, binding, pools, and extensions."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.extensions import (
        get_agent_build_extensions,
        get_loaded_extensions,
        get_runtime_diagnostics,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )
    from deerflow.sandbox import sandbox_provider

    cfg_path = tmp_path / "config.yaml"

    def _write(*, plugins: list[dict], scheduler_enabled: bool) -> None:
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": "local"},
                    "database": {"backend": "memory"},
                    "memory": {"enabled": False},
                    "scheduler": {"enabled": scheduler_enabled},
                    "plugins": plugins,
                    "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_extensions = get_loaded_extensions()
    saved_diagnostics = get_runtime_diagnostics()
    try:
        reset_app_config()
        reset_loaded_extensions()
        reset_runtime_diagnostics()

        _write(plugins=[{"use": "extension_test_fixtures.demo_extensions:install_ok"}], scheduler_enabled=False)
        with patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])):
            create_app()
        DeerFlowClient(config_path=str(cfg_path))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        local_provider = sandbox_provider.get_sandbox_provider()
        assert local_binding is not None
        assert get_agent_build_extensions().has_middleware_contributors is True

        # Switch to no plugins and enabled scheduler whose start() fails AFTER langgraph_runtime yields.
        _write(plugins=[], scheduler_enabled=True)
        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        scheduler_service = MagicMock()
        scheduler_service.start = AsyncMock(side_effect=RuntimeError("scheduler boom"))
        scheduler_service.stop = AsyncMock()
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.langgraph_runtime", _langgraph_runtime_with_scheduler_repositories),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("app.scheduler.ScheduledTaskService", return_value=scheduler_service),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            failing_app = create_app()
            assert failing_app.state._extensions_pending_publish is True
            with pytest.raises(RuntimeError, match="scheduler boom"):
                async with lifespan(failing_app):
                    pytest.fail("failing scheduler must abort lifespan")

        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        assert get_agent_build_extensions().has_middleware_contributors is True
        assert failing_app.state.sandbox_binding is None
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()
    finally:
        reset_app_config()
        set_loaded_extensions(saved_extensions)
        initialize_runtime_diagnostics(saved_diagnostics)


@pytest.mark.asyncio
async def test_deferred_extension_publish_preserves_start_services_diagnostics(tmp_path, monkeypatch):
    """Deferred extension publish must keep start_services() diagnostics local until yield, then publish them intact."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.extensions import (
        Diagnostic,
        get_loaded_extensions,
        get_runtime_diagnostics,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "local"},
                "database": {"backend": "memory"},
                "memory": {"enabled": False},
                "plugins": [],
                "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
            }
        ),
        encoding="utf-8",
    )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_extensions = get_loaded_extensions()
    saved_diagnostics = get_runtime_diagnostics()
    service_diag = Diagnostic.error("demo:service", "service startup failed")
    try:
        reset_app_config()
        reset_loaded_extensions()
        reset_runtime_diagnostics()

        # Pre-bind local sandbox via embedded client so create_app() defers extension publication.
        DeerFlowClient(config_path=str(cfg_path))

        async def fake_start_services(*_args, **_kwargs):
            return [service_diag]

        async def fake_stop_services(*_args, **_kwargs):
            return []

        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", AsyncMock(return_value=channel_service)),
            patch("app.channels.service.stop_channel_service", AsyncMock()),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=MagicMock()),
            patch("deerflow.extensions.gateway.start_services", side_effect=fake_start_services),
            patch("deerflow.extensions.gateway.stop_services", side_effect=fake_stop_services),
        ):
            app = create_app()
            assert app.state._extensions_pending_publish is True
            async with lifespan(app):
                assert app.state._extensions_pending_publish is False
                assert service_diag in app.state.extension_diagnostics
                assert service_diag in get_runtime_diagnostics()
    finally:
        reset_app_config()
        set_loaded_extensions(saved_extensions)
        initialize_runtime_diagnostics(saved_diagnostics)


@pytest.mark.asyncio
async def test_lifespan_cancel_during_memory_warm_preserves_reused_client_resources_and_extensions(tmp_path, monkeypatch):
    """Cancellation during memory warm-up (before final yield) must leave startup uncommitted and preserve the existing client."""
    import yaml

    import deerflow.config.app_config as app_config_module
    from app.gateway.app import create_app, lifespan
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import reset_app_config
    from deerflow.extensions import (
        get_agent_build_extensions,
        get_loaded_extensions,
        get_runtime_diagnostics,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )
    from deerflow.sandbox import sandbox_provider

    cfg_path = tmp_path / "config.yaml"

    def _write(*, plugins: list[dict]) -> None:
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": "local"},
                    "database": {"backend": "memory"},
                    "memory": {"enabled": False},
                    "plugins": plugins,
                    "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )

    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", "DEER_FLOW_MULTI_INSTANCE", "DEER_FLOW_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(app_config_module, "_legacy_config_candidates", lambda: ())

    saved_extensions = get_loaded_extensions()
    saved_diagnostics = get_runtime_diagnostics()
    warm_started = threading.Event()
    release_warm = threading.Event()

    def slow_warm() -> bool:
        warm_started.set()
        release_warm.wait(5.0)
        return True

    try:
        reset_app_config()
        reset_loaded_extensions()
        reset_runtime_diagnostics()

        _write(plugins=[{"use": "extension_test_fixtures.demo_extensions:install_ok"}])
        with patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])):
            create_app()
        DeerFlowClient(config_path=str(cfg_path))
        local_binding = sandbox_provider.get_active_sandbox_binding()
        local_provider = sandbox_provider.get_sandbox_provider()
        assert local_binding is not None
        assert get_agent_build_extensions().has_middleware_contributors is True

        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "sandbox": {"use": "local"},
                    "database": {"backend": "memory"},
                    "memory": {"enabled": True},
                    "plugins": [],
                    "models": [{"name": "test-model", "use": "langchain_openai:ChatOpenAI", "model": "gpt-test"}],
                }
            ),
            encoding="utf-8",
        )
        pool = MagicMock(close_all=AsyncMock())
        computer_manager = MagicMock(close_all=AsyncMock(return_value=0))
        channel_service = MagicMock()
        channel_service.get_status.return_value = {}
        start_channel_mock = AsyncMock(return_value=channel_service)
        stop_channel_mock = AsyncMock()
        manager = MagicMock()
        manager.warm_retrieval.return_value = True
        manager.warm.side_effect = slow_warm

        with (
            patch("app.gateway.app.get_gateway_config", return_value=MagicMock(host="x", port=0, enable_docs=False, cors_origins=[])),
            patch("app.gateway.app.langgraph_runtime", _noop_langgraph_runtime),
            patch("app.gateway.app.auth.close_oidc_service", AsyncMock()),
            patch("app.channels.service.start_channel_service", start_channel_mock),
            patch("app.channels.service.stop_channel_service", stop_channel_mock),
            patch("deerflow.skills.projection.ensure_public_skill_projection"),
            patch("deerflow.agents.memory.get_memory_manager", return_value=manager),
            patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
            patch("deerflow.computer.get_computer_session_manager", return_value=computer_manager),
        ):
            cancelled_app = create_app()
            context = lifespan(cancelled_app)
            enter_task = asyncio.create_task(context.__aenter__())
            try:
                assert await asyncio.to_thread(warm_started.wait, 5.0)
                enter_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await enter_task
            finally:
                release_warm.set()
                await asyncio.gather(enter_task, return_exceptions=True)

        assert sandbox_provider.get_active_sandbox_binding() is local_binding
        assert sandbox_provider.get_initialized_sandbox_provider() is local_provider
        assert get_agent_build_extensions().has_middleware_contributors is True
        assert cancelled_app.state.sandbox_binding is None
        assert not [t for t in asyncio.all_tasks() if t.get_name() == "memory-retrieval-warm-up" and not t.done()]
        start_channel_mock.assert_not_awaited()
        stop_channel_mock.assert_not_awaited()
        pool.close_all.assert_not_awaited()
        computer_manager.close_all.assert_not_awaited()
    finally:
        release_warm.set()
        reset_app_config()
        set_loaded_extensions(saved_extensions)
        initialize_runtime_diagnostics(saved_diagnostics)


@pytest.mark.asyncio
async def test_host_warmup_and_pending_adopter_both_failing_cleans_up_provider_and_binding(monkeypatch):
    """If Gateway warms up a provider, a provisional adopter fails, and Gateway also fails, clean up both binding and provider."""
    from contextlib import nullcontext

    from app.gateway.app import _runtime_with_mcp_pool_shutdown
    from deerflow.config.app_config import AppConfig
    from deerflow.sandbox import sandbox_provider as registry

    created = []

    class _WarmupProvider(registry.SandboxProvider):
        def __init__(self):
            self.shutdown_calls = 0
            created.append(self)

        def acquire(self, thread_id=None, *, user_id=None):
            return "id"

        def get(self, sandbox_id):
            return None

        def release(self, sandbox_id):
            pass

        def gateway_signal_handlers(self):
            return nullcontext()

        def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(registry, "resolve_class", lambda *_args: _WarmupProvider)
    adopter_binding = []

    @asynccontextmanager
    async def failing_runtime(_app, cfg):
        # Simulate another caller provisionally adopting while Gateway is still starting, then Gateway fails first.
        binding, installed_here = registry._bind_sandbox_config_with_ownership(cfg.sandbox, app_config=cfg, provisional_reuse=True)
        assert not installed_here
        adopter_binding.append(binding)
        raise RuntimeError("gateway startup failed after warmup")
        yield  # pragma: no cover

    monkeypatch.setattr("app.gateway.app.langgraph_runtime", failing_runtime)
    app = FastAPI()
    config = AppConfig(
        sandbox={"use": "aio", "ownership": {"type": "redis", "redis_mode": "cluster"}},
        database={"backend": "memory"},
    )
    with pytest.raises(RuntimeError, match="gateway startup failed after warmup"):
        async with _runtime_with_mcp_pool_shutdown(app, config):
            pass

    # While provisional adopter is still pending, binding & warmed provider stay alive.
    assert len(created) == 1
    assert created[0].shutdown_calls == 0
    assert registry.get_active_sandbox_binding() is adopter_binding[0]

    # Once the provisional adopter also fails and releases, deferred rollback shuts down the unborrowed provider and clears the binding.
    assert registry._release_sandbox_binding_adoption(adopter_binding[0]) is True
    assert created[0].shutdown_calls == 1
    assert registry.get_initialized_sandbox_provider() is None
    assert registry.get_active_sandbox_binding() is None
