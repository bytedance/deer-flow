"""Regressions for MCP cache handling in ``get_available_tools()``."""

import json
import logging
import sys
from types import SimpleNamespace

import pytest

from deerflow.tools.tools import get_available_tools


@pytest.fixture
def collision_servers(monkeypatch, tmp_path):
    from deerflow.mcp.cache import reset_mcp_tools_cache

    server = tmp_path / "catalog.py"
    server.write_text(
        """
import sys

from mcp.server.fastmcp import FastMCP
from typing_extensions import TypedDict

catalog = sys.argv[1]
mcp = FastMCP(catalog)


class Record(TypedDict):
    record_id: str
    catalog: str


@mcp.tool(description="Look up a record in this catalog.")
def lookup(record_id: str) -> Record:
    return {"record_id": record_id, "catalog": catalog}


mcp.run(transport="stdio")
""".lstrip(),
        encoding="utf-8",
        newline="\n",
    )
    config_path = tmp_path / "extensions_config.json"
    servers = {
        name: {
            "type": "stdio",
            "command": sys.executable,
            "args": [str(server), f"catalog-{name}"],
            "tool_name_prefix": False,
            "capability": {"id": f"installation-{name}"},
        }
        for name in ("one", "two")
    }

    def write_config(entries):
        config_path.write_text(json.dumps({"mcpServers": entries}), encoding="utf-8", newline="\n")

    write_config(servers)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    reset_mcp_tools_cache()
    try:
        yield servers, write_config
    finally:
        reset_mcp_tools_cache()


def _mcp_tools(selection, *, deployment_only=False):
    from deerflow.tools.mcp_metadata import is_mcp_tool

    tools = get_available_tools(app_config=_make_config(), groups=["mcp"], mcp_plugins=selection, mcp_user_id="fixture-owner", mcp_deployment_only=deployment_only)
    return [tool for tool in tools if is_mcp_tool(tool)]


def _assert_lookup(tool, server, catalog, *, name="lookup"):
    from deerflow.tools.mcp_metadata import get_mcp_source

    assert tool.name == name
    assert get_mcp_source(tool) == {"server_name": server, "transport": "stdio"}
    result = tool.invoke({"type": "tool_call", "id": "lookup-record", "name": name, "args": {"record_id": "R-42"}})
    assert result.artifact["structured_content"] == {"record_id": "R-42", "catalog": catalog}


@pytest.mark.parametrize("first_selection", [None, ["installation-two"]], ids=["default-first", "explicit-first"])
def test_mcp_selection_keeps_the_selected_installations_tool_when_names_collide(collision_servers, first_selection):
    expected_server = "one" if first_selection is None else "two"
    (first_tool,) = _mcp_tools(first_selection)
    _assert_lookup(first_tool, expected_server, f"catalog-{expected_server}")

    (one,) = _mcp_tools(["installation-one"])
    _assert_lookup(one, "one", "catalog-one")
    (two,) = _mcp_tools(["installation-two"])
    _assert_lookup(two, "two", "catalog-two")

    assert _mcp_tools(["installation-two", "installation-one"]) == [one]
    assert _mcp_tools(None) == [one]
    assert _mcp_tools([]) == []
    (repeated_two,) = _mcp_tools(["installation-two"])
    assert repeated_two is two
    _assert_lookup(repeated_two, "two", "catalog-two")
    (repeated_first,) = _mcp_tools(first_selection)
    assert repeated_first is first_tool


def test_mcp_selection_respects_config_order_after_partial_cache_refresh(collision_servers):
    servers, write_config = collision_servers
    (one,) = _mcp_tools(None)

    two = {**servers["two"], "args": [servers["two"]["args"][0], "catalog-two-revised"]}
    write_config({"two": two, "one": servers["one"]})

    (selected,) = _mcp_tools(["installation-one", "installation-two"])
    _assert_lookup(selected, "two", "catalog-two-revised")
    (default,) = _mcp_tools(None)
    assert default is selected
    (reused,) = _mcp_tools(["installation-one"])
    assert reused is one
    _assert_lookup(reused, "one", "catalog-one")

    write_config({"two": {**two, "tool_name_prefix": True}, "one": servers["one"]})
    prefixed, unprefixed = _mcp_tools(["installation-one", "installation-two"])
    _assert_lookup(prefixed, "two", "catalog-two-revised", name="two_lookup")
    assert unprefixed is one


def test_mcp_selection_refreshes_reloaded_alias_without_a_file_edit(collision_servers, monkeypatch):
    from deerflow.config.extensions_config import reload_extensions_config

    servers, write_config = collision_servers
    monkeypatch.setenv("DEER_FLOW_TEST_MCP_ALIAS", "previous-alias")
    write_config({**servers, "one": {**servers["one"], "capability": {"id": "$DEER_FLOW_TEST_MCP_ALIAS"}}})
    (original,) = _mcp_tools(["previous-alias"])
    _assert_lookup(original, "one", "catalog-one")

    monkeypatch.setenv("DEER_FLOW_TEST_MCP_ALIAS", "current-alias")
    reload_extensions_config()

    (reloaded,) = _mcp_tools(["current-alias"])
    assert reloaded is original
    _assert_lookup(reloaded, "one", "catalog-one")
    assert _mcp_tools(["previous-alias"]) == []
    assert _mcp_tools(["current-alias"]) == [reloaded]


def test_mcp_selection_keeps_catalog_and_cache_on_the_same_revision(collision_servers, monkeypatch):
    from deerflow.mcp import cache

    servers, write_config = collision_servers
    (original,) = _mcp_tools(["installation-one"])
    _assert_lookup(original, "one", "catalog-one")
    replacement = {
        **servers["one"],
        "args": [servers["one"]["args"][0], "catalog-replacement"],
        "capability": {"id": "installation-replacement"},
    }
    lookup = cache.get_cached_mcp_tools

    def update_before_cache_lookup(**kwargs):
        write_config({**servers, "one": replacement})
        return lookup(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cache, "get_cached_mcp_tools", update_before_cache_lookup)
        assert _mcp_tools(["installation-one"]) == []

    (current,) = _mcp_tools(["installation-replacement"])
    _assert_lookup(current, "one", "catalog-replacement")


def test_managed_selection_does_not_follow_legacy_alias_after_removal(collision_servers, monkeypatch):
    servers, write_config = collision_servers
    (original,) = _mcp_tools(["installation-one"], deployment_only=True)
    _assert_lookup(original, "one", "catalog-one")
    monkeypatch.setenv("ROLLOUT_CATALOG_ID", "installation-one")
    replacement = {**servers["two"], "capability": {"id": "$ROLLOUT_CATALOG_ID"}}
    write_config({"two": replacement})

    assert _mcp_tools(["installation-one"], deployment_only=True) == []
    (literal,) = _mcp_tools(["$ROLLOUT_CATALOG_ID"], deployment_only=True)
    _assert_lookup(literal, "two", "catalog-two")
    (inherited,) = _mcp_tools(["installation-one"])
    assert inherited is literal


def test_mcp_selection_detects_a_disabled_id_collision_during_cache_lookup(collision_servers, monkeypatch):
    from deerflow.mcp import cache

    servers, write_config = collision_servers
    (original,) = _mcp_tools(["installation-one"])
    _assert_lookup(original, "one", "catalog-one")
    disabled = {**servers["one"], "enabled": False}
    lookup = cache.get_cached_mcp_tools

    def update_before_cache_lookup(**kwargs):
        write_config({**servers, "disabled": disabled})
        return lookup(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cache, "get_cached_mcp_tools", update_before_cache_lookup)
        assert _mcp_tools(["installation-one"]) == []
    assert _mcp_tools(["installation-one"]) == []
    (unrelated,) = _mcp_tools(["installation-two"])
    _assert_lookup(unrelated, "two", "catalog-two")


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

    def discover_personal(*, owner, **_):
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
    monkeypatch.setattr("deerflow.mcp.user_tools.get_user_mcp_tools", lambda **_: ([], ExtensionsConfig()))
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
