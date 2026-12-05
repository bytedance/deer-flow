"""Regressions for MCP cache handling in ``get_available_tools()``."""

import json
import logging
from types import SimpleNamespace

from deerflow.tools.tools import get_available_tools


def test_stdio_assembly_uses_explicit_owner_and_keeps_the_deployment_cache_private(monkeypatch):
    from langchain_core.tools import StructuredTool

    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.tools.mcp_metadata import get_mcp_source, tag_mcp_tool

    config = ExtensionsConfig.model_validate({"mcpServers": {"shared": {"type": "stdio", "command": "python", "user_auth": {"env_var": "SERVICE_TOKEN", "users": {"alice": "alice-secret", "bob": "bob-secret"}}}}})
    shared_tool = StructuredTool.from_function(lambda: "shared", name="shared_tool", description="Shared tool")
    cache = [shared_tool]
    owners = []
    personal_owners = []

    async def discover(_config, user_id, selected, discovery_status=None):
        owners.append((user_id, selected))
        tool = StructuredTool.from_function(lambda: user_id, name="private_tool", description="Private tool")
        tag_mcp_tool(tool, server_name="shared", transport="stdio")
        return [tool]

    def discover_personal(*, owner):
        personal_owners.append(owner)
        return [], ExtensionsConfig()

    monkeypatch.setattr(ExtensionsConfig, "from_file", classmethod(lambda cls, config_path=None: config))
    monkeypatch.setattr("deerflow.mcp.cache.get_cached_mcp_tools", lambda: cache)
    monkeypatch.setattr("deerflow.mcp.user_tools.get_user_mcp_tools", discover_personal)
    monkeypatch.setattr("deerflow.mcp.tools.get_user_scoped_stdio_mcp_tools", discover)
    monkeypatch.setattr("deerflow.tools.tools.resolve_variable", lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"))
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", _make_config)

    for owner in ("alice", "bob", "alice"):
        tools = get_available_tools(mcp_user_id=owner)
        private = next(tool for tool in tools if get_mcp_source(tool) and tool.name == "private_tool")
        assert private.invoke({}) == owner
        assert cache == [shared_tool]
    assert owners == [("alice", None), ("bob", None), ("alice", None)]
    assert personal_owners == ["alice", "bob", "alice"]


def _make_config():
    return SimpleNamespace(
        tools=[
            SimpleNamespace(name="bash", group="bash", use="deerflow.sandbox.tools:bash_tool"),
            SimpleNamespace(name="ls", group="file:read", use="tests:ls_tool"),
        ],
        models=[],
        sandbox=SimpleNamespace(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False),
        tool_search=SimpleNamespace(enabled=False),
        get_model_config=lambda name: None,
    )


def test_tool_assembly_refreshes_cache_when_no_server_is_enabled(monkeypatch):
    from deerflow.config.extensions_config import ExtensionsConfig

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )
    monkeypatch.setattr(
        ExtensionsConfig,
        "from_file",
        classmethod(lambda cls, config_path=None: ExtensionsConfig(mcp_servers={}, skills={})),
    )

    calls: list[str] = []
    monkeypatch.setattr(
        "deerflow.mcp.cache.refresh_mcp_cache_if_active",
        lambda: calls.append("refresh") or False,
    )

    get_available_tools(include_mcp=True, subagent_enabled=False)

    assert calls == ["refresh"]


def test_tool_assembly_does_not_leak_credentials_on_malformed_config(monkeypatch, tmp_path, caplog):
    """A malformed config must not echo resolved $VAR secrets into the log."""
    cfg = tmp_path / "extensions_config.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("MCP_SECRET", "TOPSECRET123")
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "srv1": {"enabled": True, "type": "stdio", "command": "npx", "headers": "$MCP_SECRET"},
                },
                "skills": {},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )

    with caplog.at_level(logging.WARNING):
        get_available_tools(include_mcp=True, subagent_enabled=False)

    assert "TOPSECRET123" not in caplog.text
    mcp_records = [record for record in caplog.records if "MCP" in record.getMessage()]
    assert any("Failed to load MCP extensions config" in record.getMessage() for record in mcp_records)
    assert all(record.exc_info is None for record in mcp_records)


def test_tool_assembly_logs_diagnostics_for_non_config_failures(monkeypatch, caplog):
    """Only config-load failures are sanitized; other MCP errors keep diagnostics."""
    from deerflow.config.extensions_config import ExtensionsConfig

    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config())
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )
    monkeypatch.setattr(
        ExtensionsConfig,
        "from_file",
        classmethod(
            lambda cls, config_path=None: ExtensionsConfig.model_validate(
                {
                    "mcpServers": {"srv1": {"enabled": True, "type": "stdio", "command": "npx"}},
                    "skills": {},
                }
            )
        ),
    )

    def _boom():
        raise RuntimeError("retired pool close failed: pipe still open")

    monkeypatch.setattr("deerflow.mcp.cache.get_cached_mcp_tools", _boom)

    with caplog.at_level(logging.ERROR):
        get_available_tools(include_mcp=True, subagent_enabled=False)

    assert "retired pool close failed: pipe still open" in caplog.text
    assert any(record.exc_info is not None for record in caplog.records)


def test_browser_oauth_discovery_requires_lead_owner(monkeypatch):
    from langchain_core.tools import StructuredTool

    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.tools.mcp_metadata import tag_mcp_tool

    config = ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "deployment-service": {
                    "type": "http",
                    "url": "https://tools.example.com/mcp",
                    "capability": {"id": "installation-id"},
                    "user_oauth": {
                        "issuer": "https://auth.example.com",
                        "client_id": "deerflow",
                        "redirect_uri": "https://app.example.com/api/mcp/user-oauth/callback",
                    },
                },
            }
        }
    )
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda: config)
    monkeypatch.setattr("deerflow.mcp.cache.refresh_mcp_cache_if_active", lambda: False)
    monkeypatch.setattr("deerflow.mcp.user_tools.get_user_mcp_tools", lambda: ([], ExtensionsConfig()))
    browser_tool = tag_mcp_tool(
        StructuredTool.from_function(lambda: "result", name="browser_tool", description="Fixture tool"),
        server_name="deployment-service",
        transport="http",
    )
    calls = []

    async def discover(config_arg, owner, selection):
        calls.append((config_arg, owner, selection))
        return [browser_tool]

    monkeypatch.setattr("deerflow.mcp.tools.get_browser_mcp_tools", discover)
    options = {"app_config": _make_config(), "groups": ["mcp"], "mcp_plugins": ["installation-id"], "subagent_enabled": False}
    assert browser_tool not in get_available_tools(**options)
    assert calls == []
    assert browser_tool in get_available_tools(mcp_browser_user="owner", **options)
    assert calls == [(config, "owner", {"deployment-service"})]
