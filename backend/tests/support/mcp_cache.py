"""Isolate deployment MCP discovery for offline cache and client tests."""

import threading

import pytest

import deerflow.mcp.cache as cache_module
from deerflow.mcp import session_pool as session_pool_module
from deerflow.mcp.tasks import runtime as task_runtime


@pytest.fixture
def reconciler(monkeypatch):
    """Keep cached wrappers paired with the session pool that owns them."""
    monkeypatch.setattr(session_pool_module, "_pool", None)
    monkeypatch.setattr(task_runtime, "_task_server_config_snapshot", None)
    monkeypatch.setattr(task_runtime, "_task_oauth_token_manager", None)
    monkeypatch.setattr(cache_module, "_init_lock", threading.RLock())
    monkeypatch.setattr(cache_module, "_init_condition", threading.Condition(cache_module._init_lock))
    monkeypatch.setattr(cache_module, "_cache_initialized", False)
    monkeypatch.setattr(cache_module, "_initialized_without_config", False)
    monkeypatch.setattr(cache_module, "_cache_generation", 0)
    monkeypatch.setattr(cache_module, "_server_tool_cache", {})
    for name in (
        "_mcp_tools_cache",
        "_initializing_generation",
        "_config_path",
        "_config_signature",
        "_mcp_config_snapshot",
        "_cache_reset_marker_signature",
        "_applied_mcp_revision",
    ):
        monkeypatch.setattr(cache_module, name, None)
    try:
        yield
    finally:
        pool = session_pool_module.reset_session_pool()
        if pool is not None:
            pool.close_all_sync()
