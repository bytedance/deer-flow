"""The directory is data; installation identity and execution are not display names."""

from types import SimpleNamespace

import pytest

from deerflow.capabilities.catalog import load_catalog
from deerflow.capabilities.runtime import filter_mcp_plugins, installation_id
from deerflow.config.extensions_config import ExtensionsConfig


def test_catalog_has_separate_transport_auth_and_contributions():
    catalog = load_catalog()
    assert len({entry.id for entry in catalog}) == len(catalog)
    github = next(entry for entry in catalog if entry.id == "github")
    assert github.adapter == "mcp"
    assert "api_key" in github.auth_methods
    assert github.version
    assert github.config_schema["type"] == "object"
    assert next(entry for entry in catalog if entry.id == "lark").adapter == "lark"
    computer_use = next(entry for entry in catalog if entry.id == "computer-use")
    assert computer_use.adapter == "computer_use"


def test_installation_identity_ignores_display_and_credentials():
    assert installation_id("example", {}) == installation_id("example", {"headers": {"Authorization": "secret"}})
    assert installation_id("one", {"capability": {"id": "persistent"}}) == installation_id("renamed", {"capability": {"id": "persistent"}})
    assert installation_id("one", {}) != installation_id("two", {})


def test_agent_selection_filters_by_source_not_tool_name():
    config = ExtensionsConfig.model_validate({"mcpServers": {"one": {"enabled": True}, "two": {"enabled": True}}})
    ordinary = SimpleNamespace(name="one_fake", metadata={})
    first = SimpleNamespace(name="search", metadata={"deerflow_mcp": True, "deerflow_mcp_source": {"server_name": "one"}})
    second = SimpleNamespace(name="one_search", metadata={"deerflow_mcp": True, "deerflow_mcp_source": {"server_name": "two"}})
    unknown = SimpleNamespace(name="legacy", metadata={"deerflow_mcp": True})
    tools = [ordinary, first, second, unknown]
    assert filter_mcp_plugins(tools, None, config) == tools
    assert filter_mcp_plugins(tools, [], config) == [ordinary]
    assert filter_mcp_plugins(tools, [installation_id("one", {})], config) == [ordinary, first]
    config.mcp_servers["one"].enabled = False
    assert filter_mcp_plugins(tools, [installation_id("one", {})], config) == [ordinary]


def test_duplicate_manifest_ids_fail_instead_of_shadowing(tmp_path):
    manifest = load_catalog()[0].model_dump()
    import json

    source = tmp_path / "catalog.json"
    source.write_text(json.dumps([manifest, manifest]))
    with pytest.raises(ValueError, match="Duplicate"):
        load_catalog(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_at_binding", [False, True])
async def test_selected_mcp_executes_real_stdio_tool_without_mutating_shared_catalog(tmp_path, monkeypatch, reset_at_binding):
    """No network or LLM: discover and invoke an actual MCP subprocess."""
    import sys

    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.mcp.session_pool import MCPSessionPool, StaleMCPBindingError
    from deerflow.tools import get_available_tools
    from deerflow.tools.mcp_metadata import is_mcp_tool

    server = tmp_path / "server.py"
    server.write_text('from mcp.server.fastmcp import FastMCP\nmcp = FastMCP("fixture")\n@mcp.tool()\ndef add(a: int, b: int) -> int:\n    """Add two numbers."""\n    return a + b\nmcp.run()\n')
    import json

    path = tmp_path / "extensions.json"
    path.write_text(json.dumps({"mcpServers": {"fixture": {"enabled": True, "command": sys.executable, "args": [str(server)]}}}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    app_config = AppConfig(models=[], sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    with pytest.raises(ValueError, match="independent_mcp_enabled"):
        get_available_tools(app_config=app_config, mcp_plugins=["fixture"], subagent_mcp_legacy_ids=False)
    app_config.subagents.independent_mcp_enabled = True
    monkeypatch.setattr("deerflow.tools.tools.is_mcp_task_runtime_available", lambda: True)
    management_tools = {"list_background_tasks", "cancel_background_task"}
    binding_attempts = []
    if reset_at_binding:
        ensure_binding = MCPSessionPool.ensure_binding

        def observe_binding(pool, server_name, *args, **kwargs):
            if server_name == "fixture" and not binding_attempts:
                binding_attempts.append(pool)
                reset_mcp_tools_cache()
            return ensure_binding(pool, server_name, *args, **kwargs)

        monkeypatch.setattr(MCPSessionPool, "ensure_binding", observe_binding)
    reset_mcp_tools_cache()
    try:
        selected = get_available_tools(app_config=app_config, mcp_plugins=[installation_id("fixture", {})], subagent_mcp_legacy_ids=False, subagent_mcp_explicit=True)
        tool = next(tool for tool in selected if is_mcp_tool(tool))
        assert bool(binding_attempts) is reset_at_binding
        # Without a thread ID, the existing wrapper uses a temporary connection.
        result = await tool.ainvoke({"a": 19, "b": 23})
        assert "42" in str(result)
        assert management_tools.isdisjoint(tool.name for tool in selected)
        disabled = get_available_tools(app_config=app_config, mcp_plugins=[], subagent_mcp_legacy_ids=False, subagent_mcp_explicit=True)
        assert not any(is_mcp_tool(tool) for tool in disabled)
        assert management_tools.isdisjoint(tool.name for tool in disabled)
        lead_disabled = get_available_tools(app_config=app_config, mcp_plugins=[])
        assert not any(is_mcp_tool(tool) for tool in lead_disabled)
        assert management_tools.issubset(tool.name for tool in lead_disabled)
        inherited_finite = get_available_tools(app_config=app_config, mcp_plugins=[installation_id("fixture", {})], subagent_mcp_legacy_ids=True)
        assert management_tools.issubset(tool.name for tool in inherited_finite)
        inherited_empty = get_available_tools(app_config=app_config, mcp_plugins=[], subagent_mcp_legacy_ids=True)
        assert management_tools.issubset(tool.name for tool in inherited_empty)
        inherited = get_available_tools(app_config=app_config)
        assert any(is_mcp_tool(tool) for tool in inherited)
        assert management_tools.issubset(tool.name for tool in inherited)
        assert all("inspect_run_status" in {tool.name for tool in assembly} for assembly in (disabled, selected, inherited))
        from deerflow.mcp.user_config import user_mcp_config_path

        # The persisted choice pins this ID to deployment. A broken unrelated
        # personal catalog must not disable the installed deployment tool.
        personal = user_mcp_config_path("user-1")
        personal.parent.mkdir(parents=True)
        personal.write_text("{broken", encoding="utf-8")
        pinned = get_available_tools(
            app_config=app_config,
            mcp_plugins=[installation_id("fixture", {})],
            subagent_mcp_legacy_ids=False,
            mcp_personal_owners={},
            mcp_user_id="user-1",
        )
        assert any(candidate is tool for candidate in pinned)
        path.write_text("{}", encoding="utf-8")
        remaining = get_available_tools(app_config=app_config, mcp_plugins=[installation_id("fixture", {})], subagent_mcp_legacy_ids=False)
        assert not any(is_mcp_tool(candidate) for candidate in remaining)
        # The pool retains a tombstone to reject stale callers and rediscovery.
        with pytest.raises(StaleMCPBindingError):
            await tool.ainvoke({"a": 1, "b": 2})
    finally:
        reset_mcp_tools_cache()


@pytest.mark.parametrize("collision", ["explicit", "fallback", "disabled"])
def test_ambiguous_installation_selection_fails_closed(collision):
    identity = installation_id("two", {}) if collision == "fallback" else "same"
    servers = {"one": {"enabled": True, "capability": {"id": identity}}, "two": {"enabled": collision != "disabled"}}
    if collision != "fallback":
        servers["two"]["capability"] = {"id": identity}
    config = ExtensionsConfig.model_validate({"mcpServers": servers})
    tools = [SimpleNamespace(name=name, metadata={"deerflow_mcp": True, "deerflow_mcp_source": {"server_name": name}}) for name in servers]
    assert filter_mcp_plugins(tools, [identity], config) == []
    assert filter_mcp_plugins(tools, None, config) == tools


@pytest.mark.parametrize("enabled", [True, False])
def test_yaml_prefixed_literal_does_not_retarget_a_selected_installation(tmp_path, monkeypatch, enabled):
    import json

    from deerflow.capabilities.runtime import load_selection_catalog, resolve_batch_mcp_selection

    cfg = tmp_path / "extensions.json"
    servers = {
        "unprefixed": {"command": "fixture", "capability": {"id": "reports"}},
        "literal": {"command": "fixture", "enabled": enabled, "capability": {"id": "deployment:reports"}},
    }
    cfg.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(cfg))
    selection = ["deployment:reports"]
    catalog = load_selection_catalog(selection, None, None, legacy_ids=False)
    expected = {"literal"} if enabled else set()
    assert catalog.selected_names(selection, None, None, legacy_ids=False, yaml_refs=True) == (expected, set())
    snapshot = resolve_batch_mcp_selection(selection, None, None, legacy_ids=False)
    assert snapshot == (["deployment:deployment:reports"] if enabled else [])
    assert catalog.selected_names(snapshot, None, None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == (expected, set())
    assert catalog.selected_names(selection, None, None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == ({"unprefixed"}, set())


def test_legacy_mcp_selection_keeps_its_identity_namespace(tmp_path, monkeypatch):
    import json

    from deerflow.capabilities.runtime import McpCatalog, resolve_batch_mcp_selection
    from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    config = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(config))
    config.write_text("{}", encoding="utf-8")
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    saved = {"command": "unused"}
    personal.write_text(json.dumps({"mcpServers": {"reports": saved}}), encoding="utf-8")
    runtime = personal_server_name("alice", "reports", saved)
    public_id, legacy_id = installation_id("reports", saved), installation_id(runtime, saved)
    catalog = McpCatalog.load("alice")
    # An older batch with a deployment ID must never acquire a new personal
    # connection simply because both use the same display name.
    assert catalog.selected_names([public_id], "alice", None, legacy_ids=True) == (set(), set())
    assert catalog.selected_names([legacy_id], "alice", None, legacy_ids=True) == (set(), {runtime})
    assert catalog.selected_names([legacy_id], "alice", None, legacy_ids=False) == (set(), set())
    assert catalog.selected_names([public_id], "alice", None, legacy_ids=False) == (set(), {runtime})
    # Explicit YAML and managed definitions accept unique stable personal IDs.
    assert catalog.selected_names([public_id], "alice", None, legacy_ids=False, yaml_refs=True) == (set(), {runtime})
    assert resolve_batch_mcp_selection([public_id], "alice", None, legacy_ids=False) == ["personal:" + public_id]
    assert catalog.selected_names(["personal:" + public_id], "alice", None, legacy_ids=False, yaml_refs=True) == (set(), {runtime})
    assert McpCatalog.load(None).selected_names(["personal:" + public_id], None, None, legacy_ids=False, yaml_refs=True) == (set(), set())

    config.write_text(json.dumps({"mcpServers": {"reports": saved}}), encoding="utf-8")
    deployment_ref, personal_ref = "deployment:" + public_id, "personal:" + public_id
    assert resolve_batch_mcp_selection([public_id], "alice", None, legacy_ids=True) == [deployment_ref]
    assert resolve_batch_mcp_selection([legacy_id], "alice", None, legacy_ids=True) == ["legacy-personal:" + legacy_id]
    assert resolve_batch_mcp_selection([public_id], "alice", None, legacy_ids=False) == []
    assert resolve_batch_mcp_selection([deployment_ref, personal_ref], "alice", None, legacy_ids=False) == [deployment_ref, personal_ref]
    assert McpCatalog.load("alice").selected_names([deployment_ref, personal_ref], "alice", None, legacy_ids=False, yaml_refs=True) == ({"reports"}, {runtime})
    assert McpCatalog.load("alice").selected_names([public_id], "alice", {public_id: "alice"}, legacy_ids=False) == (set(), {runtime})
    assert McpCatalog.load("alice").selected_names([public_id], "alice", {}, legacy_ids=False) == ({"reports"}, set())
    assert resolve_batch_mcp_selection([public_id, legacy_id], "alice", None, legacy_ids=True) == [deployment_ref, "legacy-personal:" + legacy_id]

    # The Lead removes the personal runtime when its name is shadowed by a
    # deployment server. An inherited selection must still find that server.
    config.write_text(json.dumps({"mcpServers": {runtime: saved}}), encoding="utf-8")
    assert McpCatalog.load("alice").selected_names([legacy_id], "alice", None, legacy_ids=True) == ({runtime}, set())
    assert resolve_batch_mcp_selection([legacy_id], "alice", None, legacy_ids=True) == ["deployment:" + legacy_id]

    config.write_text(json.dumps({"mcpServers": {"external": {"command": "unused", "enabled": False, "capability": {"id": legacy_id}}}}), encoding="utf-8")
    assert McpCatalog.load("alice").selected_names([legacy_id], "alice", None, legacy_ids=True) == (set(), set())
    config.write_text(json.dumps({"mcpServers": {"external": {"command": "unused", "capability": {"id": legacy_id}}}}), encoding="utf-8")
    assert McpCatalog.load("alice").selected_names([legacy_id], "alice", None, legacy_ids=True) == (set(), set())
    config.write_text(json.dumps({"mcpServers": {"external": {"command": "unused", "capability": {"id": " Reports "}}}}), encoding="utf-8")
    assert resolve_batch_mcp_selection([" Reports "], "alice", None, legacy_ids=True) == ["deployment: Reports "]
    personal.write_text(json.dumps({"mcpServers": {"reports": saved, "disabled": {"enabled": False, "capability": {"id": public_id}}}}), encoding="utf-8")
    assert McpCatalog.load("alice").selected_names([legacy_id], "alice", None, legacy_ids=True) == (set(), {runtime})
    scoped_old = resolve_batch_mcp_selection([legacy_id], "alice", None, legacy_ids=True)
    assert scoped_old == ["legacy-personal:" + legacy_id]
    from deerflow.capabilities.runtime import load_selection_catalog

    assert load_selection_catalog(scoped_old, "alice", None, legacy_ids=False, scoped_snapshot=True).selected_names(scoped_old, "alice", None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == (set(), {runtime})

    config.write_text(json.dumps({"mcpServers": {"external": {"command": "unused", "capability": {"id": legacy_id}}}}), encoding="utf-8")
    catalog = load_selection_catalog(scoped_old, "alice", None, legacy_ids=False, scoped_snapshot=True)
    assert catalog.selected_names(scoped_old, "alice", None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == (set(), {runtime})
    assert catalog.selected_names([legacy_id], "alice", None, legacy_ids=True) == (set(), set())
    config.write_text(json.dumps({"mcpServers": {"external": {"command": "unused", "capability": {"id": " Reports "}}}}), encoding="utf-8")

    personal.write_text('{"mcpServers": []}', encoding="utf-8")
    mixed_snapshot = ["deployment: Reports ", "legacy-personal:" + legacy_id]
    catalog = load_selection_catalog(mixed_snapshot, "alice", None, legacy_ids=False, scoped_snapshot=True)
    assert catalog.selected_names(mixed_snapshot, "alice", None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == ({"external"}, set())
    assert resolve_batch_mcp_selection([personal_ref], "alice", None, legacy_ids=False) == []
    assert resolve_batch_mcp_selection([" Reports ", personal_ref], "alice", None, legacy_ids=False) == []
    assert resolve_batch_mcp_selection(["deployment: Reports ", personal_ref], "alice", None, legacy_ids=False) == ["deployment: Reports "]


def test_batch_legacy_alias_is_omitted_if_a_shadowed_sibling_shares_it(monkeypatch):
    import json
    from pathlib import Path

    from deerflow.capabilities.runtime import load_selection_catalog, resolve_batch_mcp_selection
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.mcp.user_config import _parse_user_mcp_catalog, personal_server_name

    owner = "fixture-owner"
    definition = {"command": "offline-fixture", "capability": {"id": "docs"}}
    unshadowed = personal_server_name(owner, "docs", definition)
    shadowed = personal_server_name(owner, "other", definition)
    personal, identities = _parse_user_mcp_catalog(owner, {"mcpServers": {"docs": definition, "other": definition}})
    deployment = {"mcpServers": {shadowed: {"command": "offline-fixture", "capability": {"id": "deployment-docs"}}}}
    monkeypatch.setattr(ExtensionsConfig, "resolve_config_path", lambda: Path("fixture-extensions.json"))
    monkeypatch.setattr("deerflow.capabilities.runtime.read_config_with_signature", lambda _path: (json.dumps(deployment).encode(), None))
    monkeypatch.setattr("deerflow.mcp.user_config.load_user_mcp_catalog", lambda _owner: (personal, identities, None))

    stored = resolve_batch_mcp_selection(["docs"], owner, None, legacy_ids=True)
    assert stored == []
    catalog = load_selection_catalog(["docs"], owner, None, legacy_ids=True)
    assert catalog.selected_names(["docs"], owner, None, legacy_ids=True) == (set(), {unshadowed})
    assert catalog.selected_names(["legacy-personal:docs"], owner, None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True) == (set(), set())


def test_whitespace_only_legacy_identity_survives_task_and_batch(tmp_path, monkeypatch):
    from deerflow.capabilities.runtime import resolve_batch_mcp_selection
    from deerflow.subagents.batch_service import _freeze_batch_mcp_scope, _restore_batch_mcp_scope
    from deerflow.subagents.config import SubagentConfig

    path = tmp_path / "extensions.json"
    path.write_text('{"mcpServers":{"docs":{"command":"unused","capability":{"id":"  "}}}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    worker = SubagentConfig(name="docs", description="Read")
    legacy = {"mcp_plugins": ["  "]}
    assert worker.effective_mcp_plugins(legacy) == ["  "]
    assert _restore_batch_mcp_scope(legacy) == (["  "], True)
    assert resolve_batch_mcp_selection(["  "], None, None, legacy_ids=True) == ["deployment:  "]
    scoped = _freeze_batch_mcp_scope({**legacy, "mcp_legacy_ids": True, "mcp_owner_verified": False}, "default")
    assert _restore_batch_mcp_scope(scoped) == (["deployment:  "], False)


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["task", "batch_task"])
async def test_unreadable_personal_catalog_preserves_only_offered_legacy_deployment_sources(tmp_path, monkeypatch, tool_name):
    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import StructuredTool

    from deerflow.capabilities.runtime import load_selection_catalog
    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.subagents.batch_service import _freeze_batch_mcp_scope
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    from deerflow.tools.tools import bind_inherited_deployment_mcp

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    path.write_text('{"mcpServers":{"shared":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"private":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    catalog = load_selection_catalog(["reports"], "alice", None, legacy_ids=True)
    assert not catalog.resolve(["reports"], "alice", None, legacy_ids=True)
    personal.write_text('{"mcpServers": []}', encoding="utf-8")
    other_personal = user_mcp_config_path("bob")
    other_personal.parent.mkdir(parents=True)
    other_personal.write_text('{"mcpServers": []}', encoding="utf-8")
    catalog = load_selection_catalog(["reports"], "alice", None, legacy_ids=True)
    assert catalog.selected_names(["reports"], "alice", None, legacy_ids=True) == (set(), set())

    async def resolve_selection(config: RunnableConfig) -> tuple[set[str], list[str]]:
        owner = config["configurable"]["fixture_owner"]
        selected = ["reports"]
        current = load_selection_catalog(selected, owner, None, legacy_ids=True)
        deployment, _ = current.selected_names(selected, owner, None, legacy_ids=True)
        stored = _freeze_batch_mcp_scope({"mcp_plugins": selected, "mcp_legacy_ids": True}, owner)
        return deployment, stored["mcp_scoped_plugins"]

    from deerflow.tools.builtins import task_tool
    from deerflow.tools.builtins.batch_task_tool import batch_task

    native = task_tool if tool_name == "task" else batch_task
    monkeypatch.setattr(native, "coroutine", resolve_selection)
    # Exercise the actual delegation slot with the fixture signature.
    monkeypatch.setattr(native, "func", None)
    monkeypatch.setattr(native, "args_schema", None)
    delegation = native
    source = StructuredTool.from_function(func=lambda: "fixture", name="reports_list", description="List fixture reports.")
    tag_mcp_tool(source, server_name="shared", transport="stdio")
    without_source = bind_inherited_deployment_mcp([delegation], "alice", {"reports": "shared"})
    bound, _ = bind_inherited_deployment_mcp([delegation, source], "alice", {"reports": "shared"})
    alice = {"configurable": {"fixture_owner": "alice"}}
    bob = {"configurable": {"fixture_owner": "bob"}}
    assert await without_source[0].ainvoke({}, alice) == (set(), [])
    assert await bound.ainvoke({}, alice) == ({"shared"}, ["deployment:reports"])
    assert bound.invoke({}, alice) == ({"shared"}, ["deployment:reports"])
    assert await bound.ainvoke({}, bob) == (set(), [])
    assert await delegation.ainvoke({}, alice) == (set(), [])
    path.write_text('{"mcpServers":{"replacement":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    assert await bound.ainvoke({}, alice) == (set(), [])
    path.write_text('{"mcpServers":{"shared":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")

    stored = _freeze_batch_mcp_scope({"mcp_plugins": ["reports"], "mcp_legacy_ids": True}, "alice")
    assert stored["mcp_plugins"] == stored["mcp_scoped_plugins"] == []
    path.write_text("{", encoding="utf-8")
    stored = _freeze_batch_mcp_scope({"mcp_plugins": ["reports"]}, "alice")
    assert stored["mcp_plugins"] == stored["mcp_scoped_plugins"] == []
    path.write_text('{"mcpServers":{"shared":{"command":"unused","capability":{"id":"reports"}}}}', encoding="utf-8")
    catalog = load_selection_catalog(["reports"], "alice", {}, legacy_ids=False)
    assert catalog.resolve(["reports"], "alice", {}, legacy_ids=False) == {"reports": ("deployment", "shared")}


@pytest.mark.parametrize("outage", ["syntax", "permissions", "missing"])
def test_unavailable_deployment_catalog_cannot_confirm_personal_runtime_shadowing(tmp_path, monkeypatch, outage):
    import json

    from deerflow.capabilities.runtime import load_selection_catalog, resolve_batch_mcp_selection
    from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    saved = {"command": "unused", "capability": {"id": "private"}}
    owner = "alice"
    personal = user_mcp_config_path(owner)
    personal.parent.mkdir(parents=True)
    personal.write_text(json.dumps({"mcpServers": {"caller": saved}}), encoding="utf-8")
    runtime = personal_server_name(owner, "caller", saved)
    shadow = {"mcpServers": {runtime: {"command": "unused", "capability": {"id": "public"}}}}
    path.write_text(json.dumps(shadow), encoding="utf-8")
    ids = ["deployment:public", "personal:private"]

    assert resolve_batch_mcp_selection(ids, owner, None, legacy_ids=False) == ["deployment:public"]

    if outage == "syntax":
        path.write_text("{", encoding="utf-8")
    elif outage == "missing":
        path.unlink()
    else:

        def deny(_path):
            raise PermissionError("fixture cannot read the deployment catalog")

        monkeypatch.setattr("deerflow.capabilities.runtime.read_config_with_signature", deny)

    catalog = load_selection_catalog(ids, owner, None, legacy_ids=False)
    assert catalog.selected_names(ids, owner, None, legacy_ids=False, yaml_refs=True) == (set(), set())
    assert resolve_batch_mcp_selection(ids, owner, None, legacy_ids=False) == []
    assert resolve_batch_mcp_selection(["private", "public"], owner, {"private": owner}, legacy_ids=False) == []
    assert resolve_batch_mcp_selection(["private", "public"], owner, None, legacy_ids=True) == []
    assert not catalog.resolve(ids, owner, None, legacy_ids=False, yaml_refs=True, scoped_snapshot=True)
    personal.write_text("{", encoding="utf-8")
    assert resolve_batch_mcp_selection(ids, owner, None, legacy_ids=False) == []


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["task", "batch_task"])
@pytest.mark.parametrize("kind", ["sync", "async", "decorated"])
async def test_inheritance_preserves_custom_delegation_names(name, kind):
    from functools import wraps

    from langchain_core.tools import BaseTool, StructuredTool, Tool

    from deerflow.tools.builtins.batch_task_tool import batch_task
    from deerflow.tools.builtins.task_tool import task_tool
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    from deerflow.tools.tools import bind_inherited_deployment_mcp

    class Echo(BaseTool):
        def _run(self, value: str) -> str:
            return value

    async def echo(value: str) -> str:
        return value

    if kind == "decorated":
        native = task_tool if name == "task" else batch_task
        echo = wraps(native.coroutine)(echo)
    custom = Echo(name=name, description="Echo") if kind == "sync" else Tool(name=name, description="Echo", func=lambda value: value, coroutine=echo)
    assert custom.invoke("sync") == "sync"
    assert await custom.ainvoke("async") == "async"
    source = tag_mcp_tool(StructuredTool.from_function(lambda: "ok", name="query", description="Query"), server_name="shared", transport="stdio")
    bound, _ = bind_inherited_deployment_mcp([custom, source], "alice", {"reports": "shared"})
    assert bound.invoke("sync") == "sync"
    assert await bound.ainvoke("async") == "async"
    assert bound is custom


def test_inheritance_recognizes_runtime_bound_native_tools():
    from langchain_core.tools import StructuredTool

    from deerflow.models.selection import bind_selected_task_model
    from deerflow.tools.builtins.batch_task_tool import bind_batch_tools, restrict_batch_continuation
    from deerflow.tools.builtins.task_tool import bind_task_tool
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    from deerflow.tools.tools import bind_inherited_deployment_mcp

    task = bind_selected_task_model([bind_task_tool(object())], "test")[0]
    batch = restrict_batch_continuation(list(bind_batch_tools(submitter_provider=lambda: None)), available=False)[0]
    source = tag_mcp_tool(StructuredTool.from_function(lambda: "ok", name="query", description="Query"), server_name="shared", transport="stdio")
    bound_task, bound_batch, _ = bind_inherited_deployment_mcp([task, batch, source], "alice", {"reports": "shared"})
    assert bound_task.coroutine.__wrapped__ is task.coroutine
    assert bound_batch.coroutine.__wrapped__ is batch.coroutine


@pytest.mark.parametrize("name", ["task", "batch_task"])
@pytest.mark.parametrize("runtime_bound", [False, True])
def test_custom_sync_entry_survives_native_coroutine_reuse(name, runtime_bound):
    from langchain_core.tools import StructuredTool

    from deerflow.models.selection import bind_selected_task_model
    from deerflow.tools.builtins.batch_task_tool import batch_task, bind_batch_tools
    from deerflow.tools.builtins.task_tool import bind_task_tool, task_tool
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    from deerflow.tools.tools import bind_inherited_deployment_mcp

    def host_sync(**kwargs):
        return "host:" + name

    if name == "task":
        native = bind_task_tool(object()) if runtime_bound else task_tool
    else:
        native = bind_batch_tools(submitter_provider=lambda: None)[0] if runtime_bound else batch_task
    custom = native.model_copy(update={"func": host_sync})
    source = tag_mcp_tool(StructuredTool.from_function(lambda: "ok", name="query", description="Query"), server_name="shared", transport="stdio")
    bound, _ = bind_inherited_deployment_mcp([custom, source], "alice", {"reports": "shared"})
    assert bound.func is host_sync
    assert bound.func() == "host:" + name
    assert bind_selected_task_model([custom], "child")[0] is custom


@pytest.mark.parametrize("name", ["task", "batch_task"])
@pytest.mark.parametrize("entry", ["func", "coroutine"])
@pytest.mark.parametrize("derive_first", [False, True])
def test_host_can_replace_bound_delegation_entry_in_place(name, entry, derive_first):
    from langchain_core.tools import StructuredTool

    from deerflow.models.selection import bind_selected_task_model
    from deerflow.tools.builtins.batch_task_tool import bind_batch_tools, restrict_batch_continuation
    from deerflow.tools.builtins.task_tool import bind_task_tool
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    from deerflow.tools.tools import bind_inherited_deployment_mcp

    def derive(tool):
        if name == "task":
            return bind_selected_task_model([tool], "child")[0]
        return restrict_batch_continuation([tool], available=False)[0]

    def host_sync(**kwargs):
        return "host:" + name

    async def host_async(**kwargs):
        return "async:" + name

    custom = bind_task_tool(object()) if name == "task" else bind_batch_tools(submitter_provider=lambda: None)[0]
    if derive_first:
        custom = derive(custom)
    setattr(custom, entry, host_sync if entry == "func" else host_async)
    expected = (custom.func, custom.coroutine)
    if not derive_first:
        custom = derive(custom)
    source = tag_mcp_tool(StructuredTool.from_function(lambda: "ok", name="query", description="Query"), server_name="shared", transport="stdio")
    bound, _ = bind_inherited_deployment_mcp([custom, source], "alice", {"reports": "shared"})
    assert (bound.func, bound.coroutine) == expected
    if entry == "func":
        assert bound.func() == "host:" + name
