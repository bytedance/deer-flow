"""Isolation and rotation tests for shared stdio MCP credentials."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.tools import StructuredTool, ToolException
from mcp.types import CallToolResult
from pydantic import BaseModel, ValidationError

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig, McpUserScopedAuthConfig
from deerflow.mcp.lifecycle import _stdio_fingerprints
from deerflow.mcp.session_pool import MCPSessionPool, normalized_connection_fingerprint
from deerflow.mcp.tools import _make_session_pool_tool, _prepare_server_discovery


def _config(users: dict[str, str]) -> ExtensionsConfig:
    return ExtensionsConfig(
        mcp_servers={
            "shared": McpServerConfig(
                type="stdio",
                command="python",
                args=["-m", "sample_server"],
                env={"service_token": "deployment-token"},
                user_auth=McpUserScopedAuthConfig(env_var="SERVICE_TOKEN", users=users),
            ),
        },
        skills={},
    )


def test_stdio_user_auth_requires_an_environment_mapping_and_fail_closed_policy():
    with pytest.raises(ValidationError, match="requires an env_var"):
        McpServerConfig(type="stdio", command="python", user_auth=McpUserScopedAuthConfig(users={"alice": "secret"}))

    with pytest.raises(ValidationError, match="on_missing='deny'"):
        McpServerConfig(
            type="stdio",
            command="python",
            user_auth=McpUserScopedAuthConfig(env_var="API_TOKEN", on_missing="passthrough"),
        )


def test_stdio_user_discovery_uses_caller_credential_with_shared_binding():
    pool = MCPSessionPool()
    config = _config({"alice": "alice-secret", "bob": "bob-secret"})

    alice = _prepare_server_discovery(
        config,
        server_names=None,
        personal_user_id=None,
        stdio_user_id="alice",
        session_pool=pool,
    )
    bob = _prepare_server_discovery(
        config,
        server_names=None,
        personal_user_id=None,
        stdio_user_id="bob",
        session_pool=pool,
    )

    assert alice is not None and bob is not None
    assert alice.connections["shared"]["env"]["SERVICE_TOKEN"] == "alice-secret"
    assert bob.connections["shared"]["env"]["SERVICE_TOKEN"] == "bob-secret"
    assert "service_token" not in alice.connections["shared"]["env"]
    assert alice.bindings["shared"] is bob.bindings["shared"]
    assert alice.bindings["shared"].fingerprint == _stdio_fingerprints(config)["shared"]
    assert "deployment-token" not in str(alice.connections["shared"])


@pytest.mark.asyncio
async def test_stdio_tool_applies_rotated_credentials_and_denies_removed_credentials(monkeypatch, tmp_path):
    from deerflow.mcp import tools as mcp_tools

    class EmptyArgs(BaseModel):
        pass

    class RecordingPool:
        def __init__(self):
            self.calls = []

        async def get_session(self, server_name, scope_key, connection, *, binding):
            self.calls.append((server_name, scope_key, connection))
            return object()

    pool = RecordingPool()
    current = _config({"alice": "old-secret"})
    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: current))
    monkeypatch.setattr(mcp_tools, "get_paths", lambda: SimpleNamespace())
    monkeypatch.setattr(mcp_tools, "_prepare_stdio_workspace", lambda *_args, **_kwargs: (tmp_path, tmp_path, {}))
    monkeypatch.setattr(mcp_tools, "call_pooled_session_tool", AsyncMock(return_value=CallToolResult(content=[], isError=False)))

    tool = StructuredTool(name="shared_read", description="read", args_schema=EmptyArgs, coroutine=AsyncMock())
    discovery_connection = {
        "transport": "stdio",
        "command": "python",
        "args": ["-m", "sample_server"],
        "env": {"SERVICE_TOKEN": "old-secret"},
    }
    base_connection = {**discovery_connection, "env": {}}
    pool_binding = MCPSessionPool().ensure_binding("shared", normalized_connection_fingerprint(base_connection))
    wrapped = _make_session_pool_tool(
        tool,
        "shared",
        discovery_connection,
        pool=pool,
        binding=pool_binding,
        stdio_user_id="alice",
        stdio_user_auth_env_var="SERVICE_TOKEN",
    )
    runtime = SimpleNamespace(context={"thread_id": "thread-1", "thread_incarnation": None, "user_id": "alice"}, config={})

    await wrapped.coroutine(deerflow_runtime=runtime)
    current = _config({"alice": "rotated-secret"})
    await wrapped.coroutine(deerflow_runtime=runtime)

    assert [call[2]["env"]["SERVICE_TOKEN"] for call in pool.calls] == ["old-secret", "rotated-secret"]
    assert pool.calls[0][1] != pool.calls[1][1]
    assert all(secret not in call[1] for call in pool.calls for secret in ("old-secret", "rotated-secret"))

    current = _config({})
    with pytest.raises(ToolException, match="No credential is configured"):
        await wrapped.coroutine(deerflow_runtime=runtime)
    assert len(pool.calls) == 2
