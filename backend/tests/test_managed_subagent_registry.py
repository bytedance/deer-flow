"""Runtime precedence and caller filtering for managed subagents."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from deerflow.config.subagents_config import CustomSubagentConfig, SubagentOverrideConfig, SubagentsAppConfig
from deerflow.persistence.managed_subagents import ManagedSubagentDefinition
from deerflow.subagents import registry


def _managed(name: str, *, enabled: bool = True) -> ManagedSubagentDefinition:
    return ManagedSubagentDefinition(
        name=name,
        description=f"Managed {name}",
        system_prompt=f"You are {name}.",
        enabled=enabled,
    )


def test_enabled_managed_definitions_join_runtime_catalog(monkeypatch):
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [_managed("planner"), _managed("disabled", enabled=False)])
    config = SubagentsAppConfig()

    assert "planner" in registry.get_subagent_names(app_config=config)
    assert "disabled" not in registry.get_subagent_names(app_config=config)
    assert registry.get_subagent_config("planner", app_config=config).system_prompt == "You are planner."


def test_default_lead_catalog_preserves_builtin_defaults(monkeypatch):
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [_managed("planner")])
    config = SubagentsAppConfig()

    assert registry.get_subagent_names(app_config=config) == ["general-purpose", "bash", "planner"]

    general = registry.get_subagent_config("general-purpose", app_config=config)
    assert general is not None
    assert general.tools is None
    assert set(general.disallowed_tools or []) == {"task", "ask_clarification", "present_files"}
    assert general.model == "inherit"
    assert general.max_turns == 150
    assert general.timeout_seconds == 1800

    bash = registry.get_subagent_config("bash", app_config=config)
    assert bash is not None
    assert bash.tools == ["bash", "ls", "read_file", "write_file", "str_replace"]
    assert set(bash.disallowed_tools or []) == {"task", "ask_clarification", "present_files"}
    assert bash.model == "inherit"
    assert bash.max_turns == 60
    assert bash.timeout_seconds == 1800


def test_builtin_and_config_definitions_win_name_conflicts(monkeypatch):
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [_managed("general-purpose"), _managed("reviewer")])
    config = SubagentsAppConfig(
        custom_agents={
            "reviewer": CustomSubagentConfig(description="Config reviewer", system_prompt="Config wins."),
        }
    )

    names = registry.get_subagent_names(app_config=config)
    assert names.count("general-purpose") == 1
    assert names.count("reviewer") == 1
    assert registry.get_subagent_config("reviewer", app_config=config).system_prompt == "Config wins."


def test_allowed_subagents_is_a_hard_runtime_filter(monkeypatch):
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [_managed("planner"), _managed("writer")])
    config = SubagentsAppConfig()

    assert registry.get_subagent_names(app_config=config, allowed_subagents=[]) == []
    assert registry.get_subagent_names(app_config=config, allowed_subagents=["planner"]) == ["planner"]


def test_config_yaml_overrides_remain_explicitly_higher_priority(monkeypatch):
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [_managed("planner")])
    config = SubagentsAppConfig(
        agents={"planner": SubagentOverrideConfig(model="configured-model", max_turns=12)},
    )

    resolved = registry.get_subagent_config("planner", app_config=config)
    assert resolved.model == "configured-model"
    assert resolved.max_turns == 12


def test_managed_definitions_cache_reuses_and_invalidates_store_snapshot(monkeypatch):
    class FakeStore:
        def __init__(self):
            self.revision = 1
            self.definitions = [_managed("planner")]
            self.signature_calls = 0
            self.list_calls = 0

        def signature(self):
            self.signature_calls += 1
            return self.revision

        def cache_identity(self):
            return "fake-managed-subagent-store"

        def list(self):
            self.list_calls += 1
            return self.definitions

    store = FakeStore()
    config = SubagentsAppConfig()
    now = [100.0]
    registry._clear_managed_definitions_cache()
    monkeypatch.setattr(registry, "get_managed_subagent_store", lambda *_: store)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    assert "planner" in registry.get_subagent_names(app_config=config)
    assert registry.get_subagent_config("planner", app_config=config).description == "Managed planner"
    assert store.signature_calls == 1
    assert store.list_calls == 1

    store.revision = 2
    store.definitions = [_managed("writer")]
    now[0] += registry._MANAGED_SIGNATURE_TTL_SECONDS

    assert "writer" in registry.get_subagent_names(app_config=config)
    assert "planner" not in registry.get_subagent_names(app_config=config)
    assert store.signature_calls == 2
    assert store.list_calls == 2


def test_list_subagents_checks_managed_signature_once_per_ttl_window(monkeypatch):
    class FakeStore:
        def __init__(self):
            self.signature_calls = 0
            self.list_calls = 0
            self.definitions = [_managed(f"worker-{index}") for index in range(25)]

        def signature(self):
            self.signature_calls += 1
            return 1

        def cache_identity(self):
            return "signature-ttl-managed-subagent-store"

        def list(self):
            self.list_calls += 1
            return self.definitions

    store = FakeStore()
    config = SubagentsAppConfig()
    registry._clear_managed_definitions_cache()
    monkeypatch.setattr(registry, "get_managed_subagent_store", lambda *_: store)
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)

    configs = registry.list_subagents(app_config=config)

    assert len(configs) == 27
    assert store.signature_calls == 1
    assert store.list_calls == 1


def test_managed_definitions_cache_serializes_concurrent_first_load(monkeypatch):
    class FakeStore:
        def __init__(self):
            self.signature_calls = 0
            self.list_calls = 0

        def signature(self):
            self.signature_calls += 1
            return 1

        def cache_identity(self):
            return "concurrent-managed-subagent-store"

        def list(self):
            self.list_calls += 1
            return [_managed("planner")]

    store = FakeStore()
    config = SubagentsAppConfig()
    registry._clear_managed_definitions_cache()
    monkeypatch.setattr(registry, "get_managed_subagent_store", lambda *_: store)
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: registry.get_subagent_names(app_config=config), range(16)))

    assert all("planner" in names for names in results)
    assert store.signature_calls == 1
    assert store.list_calls == 1


def test_mcp_selection_follows_definition_and_override_precedence(monkeypatch):
    from deerflow.config.subagents_config import SubagentOverrideConfig

    managed = _managed("planner").model_copy(update={"mcp_plugins": ["planner-id"]})
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [managed])
    raw = {
        "custom_agents": {"custom": {"description": "Custom", "system_prompt": "Work.", "mcp_plugins": ["custom-id"]}},
        "agents": {"general-purpose": {"mcp_plugins": []}, "custom": {"mcp_plugins": None}, "planner": {"mcp_plugins": ["override-id"]}},
    }
    config = SubagentsAppConfig.model_validate(raw)
    config = SubagentsAppConfig.model_validate_json(config.model_dump_json(exclude_unset=True))

    assert registry.get_subagent_config("general-purpose", app_config=config).mcp_plugins == []
    assert registry.get_subagent_config("custom", app_config=config).mcp_plugins is None
    assert registry.get_subagent_config("planner", app_config=config).mcp_plugins == ["override-id"]
    assert registry.get_subagent_config("planner", app_config=SubagentsAppConfig()).mcp_plugins == ["planner-id"]
    config.agents["custom"] = SubagentOverrideConfig()
    assert registry.get_subagent_config("custom", app_config=config).mcp_plugins == ["custom-id"]
    assert registry.BUILTIN_SUBAGENTS["general-purpose"].mcp_plugins is None


def test_managed_mcp_selection_scope_follows_the_effective_binding(monkeypatch):
    managed = _managed("planner").model_copy(update={"mcp_plugins": ["deployment-id", "personal-id"], "mcp_personal_bindings": {"personal-id": "owner"}})
    monkeypatch.setattr(registry, "_managed_definitions", lambda **_: [managed])
    config = SubagentsAppConfig.model_validate({"custom_agents": {"yaml-agent": {"description": "Agent", "system_prompt": "Work.", "mcp_plugins": ["personal-id"]}}})
    planner = registry.get_subagent_config("planner", app_config=config)
    assert planner.mcp_plugins == ["deployment-id", "personal-id"]
    assert planner.mcp_deployment_only is True
    assert planner.mcp_personal_bindings == {"personal-id": "owner"}
    assert registry.get_subagent_config("yaml-agent", app_config=config).mcp_deployment_only is False

    for selection in (None, [], ["personal-id"]):
        config = SubagentsAppConfig.model_validate({"agents": {"planner": {"mcp_plugins": selection}}})
        planner = registry.get_subagent_config("planner", app_config=config)
        assert planner.mcp_plugins == selection
        assert planner.mcp_deployment_only is False
        assert planner.mcp_personal_bindings == {}


def test_yaml_mcp_selection_preserves_literal_catalog_ids(tmp_path, monkeypatch):
    from deerflow.capabilities.runtime import selected_mcp_server_names
    from deerflow.config.app_config import AppConfig
    from deerflow.config.extensions_config import ExtensionsConfig

    extensions = tmp_path / "extensions_config.json"
    extensions.write_text(
        '{"mcpServers":{"literal":{"command":"fixture","capability":{"id":"$TEST_LITERAL_MCP_ID"}},"configured":{"command":"fixture","capability":{"id":"configured-id"}}}}',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    monkeypatch.delenv("TEST_LITERAL_MCP_ID", raising=False)
    monkeypatch.setenv("TEST_MCP_REFERENCE", "configured-id")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n"
        "subagents:\n  custom_agents:\n    reader:\n"
        "      description: Reader\n      system_prompt: Read.\n"
        "      mcp_plugins: ['$$TEST_LITERAL_MCP_ID', '$TEST_MCP_REFERENCE']\n"
        "  agents:\n    general-purpose:\n      mcp_plugins: ['$$TEST_LITERAL_MCP_ID']\n",
        encoding="utf-8",
        newline="\n",
    )
    config = AppConfig.from_file(str(config_path))
    deployment = ExtensionsConfig.from_file()
    assert selected_mcp_server_names(registry.get_subagent_config("reader", app_config=config).mcp_plugins, deployment) == {"literal", "configured"}
    assert selected_mcp_server_names(registry.get_subagent_config("general-purpose", app_config=config).mcp_plugins, deployment) == {"literal"}

    monkeypatch.setenv("TEST_LITERAL_MCP_ID", "configured-id")
    config = AppConfig.from_file(str(config_path))
    assert registry.get_subagent_config("general-purpose", app_config=config).mcp_plugins == ["$TEST_LITERAL_MCP_ID"]

    extensions.write_text('{"mcpServers":{"configured":{"command":"fixture","capability":{"id":"configured-id"}}}}', encoding="utf-8", newline="\n")
    config = AppConfig.from_file(str(config_path))
    deployment = ExtensionsConfig.from_file()
    selection = registry.get_subagent_config("general-purpose", app_config=config).mcp_plugins
    assert selection == ["$TEST_LITERAL_MCP_ID"]
    assert selected_mcp_server_names(selection, deployment) == set()
    assert selected_mcp_server_names(registry.get_subagent_config("reader", app_config=config).mcp_plugins, deployment) == {"configured"}
