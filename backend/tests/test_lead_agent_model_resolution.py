"""Tests for lead agent runtime model resolution behavior."""

from __future__ import annotations

import asyncio
import inspect
from collections import UserDict
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, create_autospec

import pytest
from _agent_e2e_helpers import FakeToolCallingModel
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from support.mcp_agent_auth import agent_mcp_transport as agent_mcp_transport
from support.mcp_agent_auth import real_subagents as real_subagents
from support.mcp_cache import discovery_session as discovery_session
from support.mcp_cache import owner_catalog as owner_catalog
from support.mcp_cache import reconciler as reconciler

from deerflow.agents.lead_agent import agent as lead_agent_module
from deerflow.agents.middlewares import summarization_middleware as summarization_middleware_module
from deerflow.agents.middlewares.context_budget_middleware import ContextBudgetMiddleware
from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
from deerflow.agents.middlewares.view_image_middleware import ViewImageMiddleware
from deerflow.agents.thread_state import DeltaThreadState, ThreadState
from deerflow.config.agents_config import AgentConfig, AgentDefinition
from deerflow.config.app_config import AppConfig
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.loop_detection_config import LoopDetectionConfig
from deerflow.config.memory_config import MemoryConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.subagents_config import SubagentsAppConfig
from deerflow.config.summarization_config import SummarizationConfig
from deerflow.runtime.checkpoint_mode import INTERNAL_CHECKPOINT_MODE_KEY


def _make_app_config(models: list[ModelConfig], loop_detection: LoopDetectionConfig | None = None) -> AppConfig:
    return AppConfig(
        models=models,
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        loop_detection=loop_detection or LoopDetectionConfig(),
    )


def _make_model(name: str, *, supports_thinking: bool) -> ModelConfig:
    return ModelConfig(
        name=name,
        display_name=name,
        description=None,
        use="langchain_openai:ChatOpenAI",
        model=name,
        supports_thinking=supports_thinking,
        supports_vision=False,
    )


@pytest.fixture
def model_control_assembly(monkeypatch):
    import deerflow.models.selection as selection
    import deerflow.tools as tools

    app_config = _make_app_config([_make_model(name, supports_thinking=False) for name in ("default", "chosen")])
    strict = MagicMock()
    fallback = MagicMock(side_effect=lambda name, **kwargs: name)
    model_factory = MagicMock(return_value=object())
    monkeypatch.setattr(selection, "authorize_selected_model", strict)
    monkeypatch.setattr(lead_agent_module, "_authorize_model_name", fallback)
    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda *args, **kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: "system prompt")
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [])
    monkeypatch.setattr(lead_agent_module, "create_chat_model", model_factory)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)
    monkeypatch.setattr(tools, "get_available_tools", lambda **kwargs: [])
    return app_config, strict, fallback, model_factory


@pytest.mark.parametrize("requested,selected,reason", [("default", "chosen", "same model_name"), (None, "default", "same model_name"), ("missing", "missing", "not configured")])
def test_assembly_rejects_invalid_explicit_model_selection(model_control_assembly, requested, selected, reason):
    app_config, strict, fallback, model_factory = model_control_assembly
    with pytest.raises(ValueError, match=reason):
        lead_agent_module._make_lead_agent({"context": {"model_name": requested, "model_selection_requested": selected}}, app_config=app_config)
    strict.assert_not_called()
    fallback.assert_not_called()
    model_factory.assert_not_called()


@pytest.mark.parametrize("denied", [False, True])
def test_assembly_explicit_model_never_uses_default_fallback(model_control_assembly, denied):
    app_config, strict, fallback, model_factory = model_control_assembly
    if denied:
        strict.side_effect = ValueError("Model use denied")
        with pytest.raises(ValueError, match="Model use denied"):
            lead_agent_module._make_lead_agent({"context": {"model_name": "chosen", "model_selection_requested": "chosen"}}, app_config=app_config)
        model_factory.assert_not_called()
    else:
        lead_agent_module._make_lead_agent({"context": {"model_name": "chosen", "model_selection_requested": "chosen"}}, app_config=app_config)
        assert model_factory.call_args.kwargs["name"] == "chosen"
    assert strict.call_args.args == ("chosen",)
    fallback.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_assembly_child_selection_requires_enabled_subagents(model_control_assembly, enabled):
    app_config, strict, fallback, model_factory = model_control_assembly
    config = {"context": {"subagent_enabled": enabled, "subagent_model_name": "chosen"}}
    if enabled:
        lead_agent_module._make_lead_agent(config, app_config=app_config)
        assert strict.call_args.args == ("chosen",)
        assert model_factory.call_args.kwargs["name"] == "default"
    else:
        with pytest.raises(ValueError, match="requires enabled subagents"):
            lead_agent_module._make_lead_agent(config, app_config=app_config)
        strict.assert_not_called()
    assert fallback.call_args.args == ("default",)


@pytest.mark.parametrize(
    ("disabled_flag", "context", "expected_count"),
    [
        (None, {}, 1),
        ("enabled", {}, 0),
        ("inject_model_context", {}, 0),
        ("resolve_handles_in_args", {}, 0),
        (None, {"is_bootstrap": True}, 0),
        (None, {"is_subagent": True}, 0),
    ],
)
def test_artifact_list_tool_is_scoped_to_enabled_lead_agents(model_control_assembly, disabled_flag, context, expected_count):
    app_config, *_ = model_control_assembly
    if disabled_flag:
        setattr(app_config.tool_artifacts, disabled_flag, False)
    graph = lead_agent_module._make_lead_agent({"context": context}, app_config=app_config)
    tools = [tool for tool in graph["tools"] if tool.name == "list_tool_artifacts"]
    assert len(tools) == expected_count
    for listing in tools:
        assert set(listing.tool_call_schema.model_json_schema()["properties"]) == {"type", "cursor"}


def test_artifact_list_tool_respects_authorization(model_control_assembly):
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig

    app_config, *_ = model_control_assembly
    app_config.authorization = AuthorizationConfig(
        enabled=True,
        provider=AuthorizationProviderConfig(
            use="deerflow.authz.rbac:RbacAuthorizationProvider",
            config={"roles": {"user": {"tools": {"allow": "*", "deny": ["list_tool_artifacts"]}}, "reviewer": {"tools": {"allow": "*"}}}},
        ),
    )

    allowed = lead_agent_module._make_lead_agent({"context": {"user_role": "reviewer"}}, app_config=app_config)
    denied = lead_agent_module._make_lead_agent({"context": {"user_role": "user"}}, app_config=app_config)
    assert "list_tool_artifacts" in [tool.name for tool in allowed["tools"]]
    assert "list_tool_artifacts" not in [tool.name for tool in denied["tools"]]


def test_artifact_list_tool_preserves_existing_tool_with_same_name(model_control_assembly, monkeypatch):
    import deerflow.tools as tools

    @tool("list_tool_artifacts")
    def external_tool() -> str:
        """List artifacts in an external service."""
        return "External result"

    monkeypatch.setattr(tools, "get_available_tools", lambda **kwargs: [external_tool])
    app_config, *_ = model_control_assembly
    graph = lead_agent_module._make_lead_agent({}, app_config=app_config)

    [entry] = [tool for tool in graph["tools"] if tool.name == "list_tool_artifacts"]
    assert entry is external_tool


@tool("list_tool_artifacts")
def _browse_reports(collection: str) -> str:
    """List the reports in an external collection."""
    return f"Reports in {collection}"


class ConfiguredArtifactListingMiddleware(AgentMiddleware):
    tools = [_browse_reports]


@pytest.mark.asyncio
async def test_lead_graph_preserves_middleware_artifact_listing_tool(monkeypatch):
    advertised = []

    class ListingModel(FakeToolCallingModel):
        def bind_tools(self, tools, **kwargs):
            advertised.extend(tool for tool in tools if tool.name == "list_tool_artifacts")
            return self

    model = ListingModel(responses=[AIMessage(content="", tool_calls=[{"name": "list_tool_artifacts", "id": "list", "args": {"collection": "quarterly"}}]), AIMessage(content="Done")])
    config = _make_app_config([_make_model("test-model", supports_thinking=False)])
    config.memory.enabled = False
    config.extensions.middlewares = [f"{__name__}:ConfiguredArtifactListingMiddleware"]
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])
    graph = lead_agent_module.assemble_lead_agent({}, app_config=config).graph
    state = await graph.ainvoke({"messages": [HumanMessage("List the quarterly reports")]}, context={"thread_id": "declared-artifact-tool"})

    [result] = [message for message in state["messages"] if isinstance(message, ToolMessage)]
    assert result.content == "Reports in quarterly"
    assert advertised
    assert all(set(tool.tool_call_schema.model_json_schema()["properties"]) == {"collection"} for tool in advertised)


class ConfiguredGuardMiddleware(AgentMiddleware):
    pass


class ConfiguredAuditMiddleware(AgentMiddleware):
    pass


class ConfiguredInitFailureMiddleware(AgentMiddleware):
    def __init__(self) -> None:
        raise RuntimeError("configured middleware init failed")


class ConfiguredNonMiddleware:
    pass


def test_make_lead_agent_signature_matches_langgraph_server_factory_abi():
    assert list(inspect.signature(lead_agent_module.make_lead_agent).parameters) == ["config"]


@pytest.mark.parametrize(
    ("reader", "is_subagent", "is_bootstrap", "expected"),
    [
        (None, False, False, False),
        ({"allowed_ids": ["other-thread"]}, False, False, False),
        (lambda: None, False, False, True),
        (lambda: None, True, False, False),
        (lambda: None, False, True, False),
    ],
)
def test_lead_conversation_tool_requires_callable_host_reader(monkeypatch, reader, is_subagent, is_bootstrap, expected):
    import deerflow.tools as tools_module

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    get_available_tools = MagicMock(return_value=[])
    monkeypatch.setattr(tools_module, "get_available_tools", get_available_tools)
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: "system prompt")
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [])

    lead_agent_module._make_lead_agent(
        {"context": {"__conversation_reader": reader, "is_subagent": is_subagent, "is_bootstrap": is_bootstrap}},
        app_config=app_config,
    )

    kwargs = get_available_tools.call_args.kwargs
    if is_bootstrap:
        assert "include_conversation_reader" not in kwargs
    else:
        assert kwargs["include_conversation_reader"] is expected


@pytest.fixture
def standalone_mcp_config(monkeypatch):
    from deerflow.config import app_config as config_module

    # These tests swap process defaults to exercise unbound SDK calls. Restore
    # the previous cache and any explicit file pin, even on a failed assertion.
    for attr in ("_app_config", "_app_config_path", "_app_config_mtime", "_app_config_signature", "_app_config_is_custom", "_app_config_source", "_app_config_extensions_source"):
        monkeypatch.setattr(config_module, attr, getattr(config_module, attr))

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    app_config.tool_search.enabled = False
    app_config.title.enabled = False
    app_config.memory.enabled = False
    app_config.summarization.enabled = False
    return app_config


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("allowed", ["default", "alice"])
@pytest.mark.asyncio
async def test_standalone_sandbox_checks_server_owner(tmp_path, monkeypatch, standalone_mcp_config, allowed, asynchronous):
    import asyncio

    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.authz.provider import AuthzDecision
    from deerflow.config.app_config import reset_app_config, set_app_config
    from deerflow.sandbox.exceptions import SandboxAuthorizationError

    observed = []

    class Policy:
        name = "sandbox-owner"

        def filter_resources(self, principal, resource_type, candidates):
            return candidates

        def authorize(self, request):
            if request.resource == "sandbox":
                observed.append(request.principal.user_id)
                return AuthzDecision(allow=request.principal.user_id == allowed)
            return AuthzDecision(allow=True)

        async def aauthorize(self, request):
            return self.authorize(request)

    monkeypatch.setattr(__name__ + ".Policy", Policy, raising=False)
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    extensions = tmp_path / "extensions_config.json"
    extensions.write_text("{}", encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    app = AppConfig.model_validate(
        {
            **standalone_mcp_config.model_dump(),
            "authorization": {"enabled": True, "provider": {"use": f"{__name__}:Policy"}},
            "tools": [{"name": "ls", "group": "local", "use": "deerflow.sandbox.tools:ls_tool"}],
        }
    )
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="ls", tool_args={"path": "/mnt/user-data/workspace"}))
    context = {"app_config": app, "thread_id": "scope", "user_id": "default"}
    config = {"configurable": {"thread_id": "scope", "langgraph_auth_user_id": "alice"}, "context": context}
    set_app_config(app)
    try:
        graph = await asyncio.to_thread(lead_agent_module.make_lead_agent, config)
        state = {"messages": [HumanMessage(content="list")]}
        run = graph.ainvoke(state, config=config, context=context) if asynchronous else asyncio.to_thread(graph.invoke, state, config=config, context=context)
        if allowed == "alice":
            result = await run
            assert [(m.name, m.status) for m in result["messages"] if isinstance(m, ToolMessage)] == [("ls", "success")]
        else:
            with pytest.raises(SandboxAuthorizationError):
                await run
        assert set(observed) == {"alice"}
        assert context["user_id"] == "default"
    finally:
        reset_app_config()


@pytest.mark.no_auto_user
@pytest.mark.parametrize(
    ("legacy", "caller", "bootstrap"),
    [(None, None, False), ("default", None, False), ("alice", None, False), (None, "default", False), ("alice", "default", False), ("alice", None, True), ("alice", "default", True)],
)
def test_lead_mcp_assembly_distinguishes_storage_fallback(monkeypatch, owner_catalog, discovery_session, agent_mcp_transport, standalone_mcp_config, legacy, caller, bootstrap):
    from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
    from langchain_core.messages import ToolMessage
    from langchain_core.runnables import RunnableConfig

    class RunConfig(RunnableConfig):
        context: dict

    catalogs = []

    class LeadModel(FakeToolCallingModel):
        def bind_tools(self, tools, **kwargs):
            catalogs.append({tool.name for tool in tools})
            return self

    users = {"default": "Bearer research-client-default", "alice": "Bearer research-client-alice"}
    work = {
        "type": "http",
        "url": "https://mcp.example",
        "headers": {"Authorization": "Bearer discovery-secret"},
        "user_auth": {"users": users, "on_missing": "passthrough"},
    }
    owner_catalog("default", "default", work=work)
    responses = build_single_tool_call_model(tool_name="work_search", tool_args={}).responses
    if caller:
        responses[0].tool_calls.append({"name": "mapped_search", "args": {}, "id": "mapped", "type": "tool_call"})
    model = LeadModel(responses=responses)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: model)

    context = {"user_id": caller, "is_bootstrap": bootstrap, "thread_incarnation": "standalone-1", "app_config": standalone_mcp_config}
    config = RunConfig(configurable={"thread_id": "standalone", "user_id": legacy}, context=context)
    graph = lead_agent_module.make_lead_agent(config)
    result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)

    assert catalogs
    for names in catalogs:
        assert "work_search" in names
        assert ("mapped_search" in names) == (caller == "default")
        assert any(name.startswith("personal_") for name in names) == (caller == "default")
    assert agent_mcp_transport.calls == [("search", users.get(caller, "Bearer discovery-secret"))]
    assert set(discovery_session.opened) == ({"sse", "stdio"} if caller else set())
    assert discovery_session.calls == ([("search", "fixture-default")] if caller else [])
    expected = [("work_search", "success")]
    if caller:
        expected.append(("mapped_search", "success"))
    assert [(msg.name, msg.status) for msg in result["messages"] if isinstance(msg, ToolMessage)] == expected


@pytest.mark.no_auto_user
@pytest.mark.parametrize(
    ("server_owner", "ambient", "caller", "expected"),
    [(None, None, {}, None), ("default", None, {"user_id": "other"}, "default"), ("alice", None, {"user_id": "other"}, "alice"), (None, "alice", {}, "alice"), (None, "alice", {"user_id": None}, None)],
)
def test_standalone_task_authorizes_the_execution_owner(monkeypatch, standalone_mcp_config, owner_catalog, real_subagents, agent_mcp_transport, server_owner, ambient, caller, expected):
    from importlib import import_module
    from types import SimpleNamespace

    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.authz.provider import AuthzDecision
    from deerflow.config.app_config import reset_app_config, set_app_config
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig
    from deerflow.config.paths import get_paths
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    observed = []

    class Policy:
        name = "caller"

        def filter_resources(self, principal, resource_type, candidates):
            if resource_type == "tool" and "work_search" in candidates:
                observed.append(("catalog", principal.user_id))
            return candidates

        def authorize(self, request):
            if request.resource == "sandbox":
                observed.append(("sandbox", request.principal.user_id))
            if request.target in {"safe-model", "child", "task", "work_search"}:
                observed.append((request.target, request.principal.user_id))
            return AuthzDecision(allow=True)

        async def aauthorize(self, request):
            return self.authorize(request)

    monkeypatch.setattr(__name__ + ".Policy", Policy, raising=False)
    app = AppConfig.model_validate({**standalone_mcp_config.model_dump(), "models": [*standalone_mcp_config.models, _make_model("child", supports_thinking=False)]})
    app.authorization = AuthorizationConfig(enabled=True, provider=AuthorizationProviderConfig(use=f"{__name__}:Policy"))
    users = {owner: f"Bearer research-client-{owner}" for owner in ("default", "alice")}
    static = "Bearer discovery-secret"
    owner_catalog("default", "default", work={"type": "http", "url": "https://mcp.example", "headers": {"Authorization": static}, "user_auth": {"users": users, "on_missing": "passthrough"}})
    workspace = get_paths().sandbox_work_dir("standalone", user_id=expected or "default")
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "evidence.json").write_text('{"found": true}', encoding="utf-8", newline="\n")
    args = {"prompt": "lookup", "subagent_type": "general-purpose", "model_name": "child", "acceptance_criteria": ['file:evidence.json json-keys:["found"]']}
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="task", tool_args=args))
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: build_single_tool_call_model(tool_name="work_search", tool_args={}))
    monkeypatch.setattr(import_module("deerflow.tools.builtins.task_tool"), "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
    context = {"app_config": app, "subagent_enabled": True, "thread_id": "standalone", "thread_incarnation": "one"}
    context.update(caller)
    config = {"configurable": {"thread_id": "standalone", "user_id": "default", "langgraph_auth_user_id": server_owner}, "context": context}
    set_app_config(app)
    token = set_current_user(SimpleNamespace(id=ambient) if ambient else None)
    try:
        graph = lead_agent_module.make_lead_agent(config)
        result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
        (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
        assert receipt["subagent_status"] == "completed"
        assert receipt["subagent_acceptance_verdict"]["all_hold"] is True
        assert agent_mcp_transport.calls == [("search", users.get(expected, static))]
        assert set(observed) == {(name, expected) for name in ("safe-model", "child", "catalog", "task", "work_search", "sandbox")}
    finally:
        reset_current_user(token)
        reset_app_config()


@pytest.mark.no_auto_user
@pytest.mark.parametrize(
    ("source", "flag", "parent", "worker", "override", "expected"),
    [
        ("custom", None, [], {"mcp_plugins": ["desk"]}, {"max_turns": 5}, False),
        ("custom", False, ["desk"], {"mcp_plugins": []}, {}, True),
        ("custom", True, [], {}, {}, False),
        ("custom", True, ["desk"], {"mcp_plugins": None}, {}, True),
        ("custom", True, ["desk"], {"mcp_plugins": ["desk"]}, {"mcp_plugins": []}, False),
        ("custom", True, [], {"mcp_plugins": ["desk"]}, {"max_turns": 5}, True),
        ("custom", True, ["desk"], {"mcp_plugins": ["unknown"]}, {}, False),
        ("custom", True, [], {"mcp_plugins": ["desk"], "tools": ["inspect_run_status"]}, {}, False),
        ("custom", True, [], {"mcp_plugins": ["desk"], "tools": ["inspect_run_status", "work_search"], "disallowed_tools": ["work_search"]}, {}, False),
        ("custom", True, [], {"mcp_plugins": ["desk"]}, {"mcp_plugins": None}, True),
        ("builtin", False, [], None, {"mcp_plugins": ["desk"]}, False),
        ("builtin", True, [], None, {"mcp_plugins": ["desk"]}, True),
        ("registered", True, [], None, {"mcp_plugins": ["desk"]}, True),
        ("registered", False, [], None, {"mcp_plugins": ["desk"]}, False),
        ("custom", True, [], {"mcp_plugins": ["other"]}, {"mcp_plugins": ["desk"]}, True),
        ("custom", True, [], {"mcp_plugins": ["desk"]}, {"mcp_plugins": []}, False),
        ("managed", True, ["desk"], None, {"mcp_plugins": []}, True),
    ],
    ids=["default", "disabled", "omitted", "inherit", "empty", "selected", "unknown", "allowlist", "deny", "null-override", "off-to-on", "on-to-off", "registered-on", "registered-off", "replace", "clear", "managed"],
)
def test_direct_task_mcp_selection(tmp_path, monkeypatch, standalone_mcp_config, owner_catalog, real_subagents, agent_mcp_transport, source, flag, parent, worker, override, expected):
    from importlib import import_module

    import yaml
    from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.config.app_config import reset_app_config, set_app_config

    app = standalone_mcp_config
    name = "worker" if source in {"custom", "managed"} else "general-purpose"
    if source == "registered":
        from deerflow.config.tool_config import ToolConfig

        app.tools.append(ToolConfig(name="task", group="delegation", use="deerflow.tools.builtins.task_tool:task_tool"))
    if source == "managed":
        from deerflow.config.paths import get_paths
        from deerflow.persistence.managed_subagents import ManagedSubagentDefinition

        path = get_paths().managed_subagent_file(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(ManagedSubagentDefinition(name=name, description="Search", system_prompt="Search tickets").model_dump_json().encode())
    settings = {"agents": {name: override}}
    if worker is not None:
        settings["custom_agents"] = {name: {"description": "Search", "system_prompt": "Search tickets", **worker}}
    if flag is not None:
        settings["independent_mcp_enabled"] = flag
    app.subagents = SubagentsAppConfig.model_validate(settings)
    directory = tmp_path / "users" / "alice" / "agents" / "demo"
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text(yaml.safe_dump({"name": "demo", "mcp_plugins": parent}), encoding="utf-8", newline="\n")
    (directory / "SOUL.md").write_text("Delegate.", encoding="utf-8", newline="\n")
    credential = "Bearer research-client-alice"
    server = {"type": "http", "url": "https://mcp.example", "capability": {"id": "desk"}, "headers": {"Authorization": "Bearer discovery-secret"}, "user_auth": {"users": {"alice": credential}}}
    owner_catalog("alice", "alice", work=server, archive={**server, "capability": {"id": "other"}})
    catalogs = {"lead": [], "child": []}
    outcomes = []
    standalone = source in {"builtin", "registered"}
    replacement = app.model_copy(deep=True)
    replacement.subagents.independent_mcp_enabled = not flag

    class Model(FakeToolCallingModel):
        role: str

        def bind_tools(self, tools, **kwargs):
            catalogs[self.role].append({tool.name for tool in tools if tool.name.endswith("_search") and tool.name != "tool_search"})
            return self

        def _generate(self, messages, *args, **kwargs):
            if self.role == "lead" and standalone and not outcomes:
                # A standalone graph may have no runtime app_config. Replace
                # the process default while its first model call is in flight.
                set_app_config(replacement)
            if self.role == "child":
                outcomes.extend((msg.name, msg.status) for msg in messages if isinstance(msg, ToolMessage))
            return super()._generate(messages, *args, **kwargs)

    lead = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": name})
    child = build_single_tool_call_model(tool_name="work_search", tool_args={})
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: Model(role="lead", responses=lead.responses))
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: Model(role="child", responses=child.responses))
    monkeypatch.setattr(import_module("deerflow.tools.builtins.task_tool"), "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
    context = {"agent_name": "demo", "subagent_enabled": True, "thread_id": "direct", "user_id": "alice"}
    if not standalone:
        context["app_config"] = app
    config = {"configurable": {"thread_id": "direct"}, "context": context}
    set_app_config(app)
    try:
        graph = lead_agent_module.make_lead_agent(config)
        result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
        (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
        assert receipt["subagent_status"] == "completed"
        assert config["metadata"]["mcp_plugins"] == parent
        for role, selected in (("lead", bool(parent)), ("child", expected)):
            assert catalogs[role] and all(names == ({"work_search"} if selected else set()) for names in catalogs[role]), catalogs
        assert outcomes == [("work_search", "success" if expected else "error")]
        assert agent_mcp_transport.calls == ([("search", credential)] if expected else [])
    finally:
        reset_app_config()


@pytest.fixture
def direct_mcp_task(monkeypatch, standalone_mcp_config, real_subagents, owner_catalog):
    from importlib import import_module

    from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.config.app_config import reset_app_config, set_app_config

    owner_catalog("alice", "alice", work={"type": "http", "url": "https://mcp.example", "capability": {"id": "desk"}, "headers": {"Authorization": "Bearer discovery-secret"}})
    catalogs, outcomes = [], []

    class Child(FakeToolCallingModel):
        def bind_tools(self, tools, **kwargs):
            catalogs.append({tool.name for tool in tools})
            return self

        def _generate(self, messages, *args, **kwargs):
            outcomes.extend((msg.name, msg.status) for msg in messages if isinstance(msg, ToolMessage))
            return super()._generate(messages, *args, **kwargs)

    child = build_single_tool_call_model(tool_name="work_search", tool_args={})
    lead = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "general-purpose"})
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: Child(responses=child.responses))
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: lead)
    monkeypatch.setattr(import_module("deerflow.tools.builtins.task_tool"), "_SUBAGENT_POLL_INTERVAL_SECONDS", 0.01)
    set_app_config(standalone_mcp_config)
    try:
        yield lead, catalogs, outcomes
    finally:
        reset_app_config()


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "parent", "selection", "nested", "context_selection", "carrier", "expected"),
    [
        pytest.param(True, ["desk"], [], False, None, dict, False, id="empty"),
        pytest.param(True, [], ["desk"], False, None, dict, True, id="selected"),
        pytest.param(False, ["desk"], [], False, None, dict, True, id="disabled"),
        pytest.param(True, ["desk"], [], True, None, dict, True, id="nested"),
        pytest.param(True, ["desk"], ["desk"], False, [], dict, False, id="context-empty"),
        pytest.param(True, [], [], False, ["desk"], dict, True, id="context-selected"),
        pytest.param(True, ["desk"], ["desk"], False, [], UserDict, False, id="mapping-empty"),
        pytest.param(True, [], [], False, ["desk"], UserDict, True, id="mapping-selected"),
        pytest.param(True, ["desk"], [], True, None, UserDict, True, id="mapping-nested"),
    ],
)
async def test_sdk_task_uses_process_config(standalone_mcp_config, direct_mcp_task, agent_mcp_transport, enabled, parent, selection, nested, context_selection, carrier, expected):
    from langchain_core.messages import ToolMessage

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures

    lead, catalogs, outcomes = direct_mcp_task
    standalone_mcp_config.subagents = SubagentsAppConfig(independent_mcp_enabled=enabled, agents={"general-purpose": {"mcp_plugins": selection}})
    config = {"configurable": {"thread_id": "sdk"}, "metadata": {"model_name": "safe-model", "mcp_plugins": parent}}
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True))
    context = {"thread_id": "sdk", "user_id": "alice", "is_subagent": nested}
    if context_selection is not None:
        snapshot = standalone_mcp_config.model_copy(deep=True)
        snapshot.subagents.agents["general-purpose"].mcp_plugins = context_selection
        context["app_config"] = snapshot
    result = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context=carrier(context))
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == "completed"
    assert agent_mcp_transport.calls == ([("search", "Bearer discovery-secret")] if expected else [])
    assert catalogs and all(("work_search" in names) == expected for names in catalogs), catalogs
    assert outcomes == [("work_search", "success" if expected else "error")]


@pytest.mark.no_auto_user
@pytest.mark.parametrize("factory", ["lead", "sdk"])
@pytest.mark.parametrize("primary", ["omitted", None, "desk"])
@pytest.mark.parametrize("secondary", ["omitted", None, "other"])
def test_direct_task_uses_one_installation(tmp_path, monkeypatch, standalone_mcp_config, direct_mcp_task, real_subagents, owner_catalog, discovery_session, factory, primary, secondary):
    """Observe the actual destination when two valid worker settings compete."""
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.subagents import SubagentRuntime

    def server(name):
        return {"type": "sse", "url": f"https://{name}.example", "tool_name_prefix": True, "capability": {"id": name}}

    owner_catalog("alice", "alice", desk=server("desk"), other=server("other"))
    child = build_single_tool_call_model(tool_name="desk_search", tool_args={})
    child.responses[0].tool_calls.append({"name": "other_search", "args": {}, "id": "other", "type": "tool_call"})
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: child)
    app = standalone_mcp_config
    context = {"thread_id": "lookup", "user_id": "alice", "subagent_enabled": True}
    config = {"configurable": {"thread_id": "lookup"}, "context": context}
    if factory == "lead":
        # The named override takes precedence over the worker definition.
        worker = {"description": "Search", "system_prompt": "Search tickets"}
        if secondary != "omitted":
            worker["mcp_plugins"] = [secondary] if secondary else None
        override = {} if primary == "omitted" else {"mcp_plugins": [primary] if primary else None}
        app.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"tickets": override}, custom_agents={"tickets": worker})
        directory = tmp_path / "users" / "alice" / "agents" / "demo"
        directory.mkdir(parents=True)
        (directory / "config.yaml").write_text("name: demo\nmcp_plugins: []\n", encoding="utf-8", newline="\n")
        (directory / "SOUL.md").write_text("Delegate.", encoding="utf-8", newline="\n")
        context["agent_name"] = "demo"
        lead = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "tickets"})
        monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: lead)
        graph = lead_agent_module.make_lead_agent(config)
    else:
        # The explicit SDK binding takes precedence over the request snapshot.
        def snapshot(plugin):
            host = app.model_copy(deep=True)
            host.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"general-purpose": {"mcp_plugins": [plugin]}})
            return host

        runtime = None
        if primary != "omitted":
            runtime = SubagentRuntime(app_config=snapshot(primary) if primary else None)
        if secondary != "omitted":
            context["app_config"] = snapshot(secondary) if secondary else None
        config["metadata"] = {"model_name": "safe-model", "mcp_plugins": []}
        graph = create_deerflow_agent(direct_mcp_task[0], features=RuntimeFeatures(subagent=True), subagent_runtime=runtime)
    result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == "completed"
    expected = next((name for name in (primary, secondary) if name in {"desk", "other"}), None)
    assert discovery_session.sse_calls == ([("search", server(expected)["url"])] if expected else [])


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["recover", "excluded", "empty"])
async def test_direct_task_retries_only_missing_selected_servers(monkeypatch, standalone_mcp_config, direct_mcp_task, owner_catalog, discovery_session, scenario):
    from langchain_core.messages import ToolMessage
    from langchain_mcp_adapters import sessions

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures

    lead, catalogs, outcomes = direct_mcp_task
    work = {"type": "sse", "url": "https://work.example", "tool_name_prefix": True, "capability": {"id": "desk"}}
    steady = {**work, "url": "https://steady.example", "capability": {"id": "stable"}}
    owner_catalog("alice", "alice", work=work, steady=steady)
    selection = ["stable"] if scenario == "excluded" else ["stable", "desk"]
    standalone_mcp_config.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"general-purpose": {"mcp_plugins": selection}})
    config = {"configurable": {"thread_id": "sdk"}, "metadata": {"model_name": "safe-model", "mcp_plugins": []}}
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True))
    connect = sessions.sse_client
    failures = []
    if scenario == "empty":
        discovery_session.empty_urls.add(work["url"])

    def transient(url, *args, **kwargs):
        if scenario != "empty" and url == work["url"] and not failures:
            failures.append(url)
            raise OSError("offline")
        return connect(url, *args, **kwargs)

    monkeypatch.setattr(sessions, "sse_client", transient)
    for turn in range(3):
        catalogs.clear()
        discovery_session.sse_calls.clear()
        result = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context={"thread_id": "sdk", "user_id": "alice"})
        (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
        assert receipt["subagent_status"] == "completed"
        available = scenario == "recover" and turn > 0
        assert len(failures) == int(scenario != "empty")
        assert discovery_session.listed.count(steady["url"]) == 1
        assert discovery_session.listed.count(work["url"]) == int(scenario == "empty" or available)
        assert catalogs and all("steady_search" in names and ("work_search" in names) == available for names in catalogs)
        assert len(outcomes) == turn + 1 and outcomes[-1] == ("work_search", "success" if available else "error")
        assert discovery_session.sse_calls == ([("search", work["url"])] if available else [])


@pytest.mark.no_auto_user
def test_sync_sdk_task_resolves_configured_worker_before_preflight(standalone_mcp_config, direct_mcp_task, agent_mcp_transport):
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.subagents.report_contract import MAX_ACCEPTANCE_CRITERIA, MAX_CRITERION_CHARS

    _, _, outcomes = direct_mcp_task
    standalone_mcp_config.subagents = SubagentsAppConfig(
        independent_mcp_enabled=True,
        custom_agents={"tickets": {"description": "Tickets", "system_prompt": "Look up tickets.", "mcp_plugins": ["desk"]}},
    )
    criteria = [f"item {n}".ljust(MAX_CRITERION_CHARS, ".") for n in range(MAX_ACCEPTANCE_CRITERIA)]
    lead = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "tickets", "acceptance_criteria": criteria})
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True))
    config = {"configurable": {"thread_id": "sdk"}, "metadata": {"model_name": "safe-model", "mcp_plugins": []}}
    result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config, context={"thread_id": "sdk", "user_id": "alice"})
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == "completed"
    assert receipt["subagent_acceptance_verdict"]["unchecked"] == criteria
    assert outcomes == [("work_search", "success")]
    assert agent_mcp_transport.calls == [("search", "Bearer discovery-secret")]


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mapping", "approval", "caller"),
    [
        (False, True, {"user_id": "alice"}),
        (True, True, {"user_id": "alice"}),
        (True, False, {"user_id": "alice"}),
        (True, True, {"user_id": None}),
        (True, True, {}),
    ],
    ids=["False-True", "True-True", "True-False", "anonymous", "omitted"],
)
async def test_sdk_task_keeps_caller(standalone_mcp_config, direct_mcp_task, owner_catalog, agent_mcp_transport, mapping, approval, caller):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.config.hitl_approval_config import HitlApprovalConfig

    lead, _, outcomes = direct_mcp_task
    static, personal = "Bearer discovery-secret", "Bearer research-client-alice"
    owner_catalog(
        "alice",
        "alice",
        work={"type": "http", "url": "https://mcp.example", "capability": {"id": "desk"}, "headers": {"Authorization": static}, "user_auth": {"users": {"alice": personal}, "on_missing": "passthrough"}},
    )
    app = standalone_mcp_config
    app.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"general-purpose": {"mcp_plugins": ["desk"]}})
    middleware = [ToolApprovalMiddleware(HitlApprovalConfig(enabled=True), app_config=app)] if approval else []
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True), extra_middleware=middleware, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "sdk"}, "metadata": {"model_name": "safe-model", "mcp_plugins": []}}
    context = {"thread_id": "sdk", **caller}
    if mapping:
        context = UserDict(context)
    result = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context=context)
    if approval:
        assert not outcomes and not agent_mcp_transport.calls
        (action,) = result["__interrupt__"][0].value["actions"]
        assert action["tool_name"] == "task"
        response = {"responses": [{"tool_call_id": action["tool_call_id"], "request_id": action["request_id"], "option_id": "approve"}]}
        result = await graph.ainvoke(Command(resume=response), config, context=context)
    assert not result.get("__interrupt__")
    assert outcomes == [("work_search", "success")]
    assert agent_mcp_transport.calls == [("search", personal if caller.get("user_id") else static)]


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_sdk_task_preflight_uses_explicit_config(tmp_path, monkeypatch, direct_mcp_task, agent_mcp_transport, missing):
    from langchain_core.messages import ToolMessage

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.config.app_config import reset_app_config

    lead, catalogs, outcomes = direct_mcp_task
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True))
    path = tmp_path / "explicit.yaml"
    if not missing:
        path.write_text("sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(path))
    reset_app_config()
    config = {"configurable": {"thread_id": "sdk"}, "metadata": {"model_name": "safe-model", "allowed_subagents": []}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context={"thread_id": "sdk", "user_id": "alice"})
    (message,) = [msg for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert message.additional_kwargs["subagent_status"] == "failed"
    assert message.status == ("error" if missing else "success")
    assert ("FileNotFoundError" in message.content) is missing
    assert not catalogs and not outcomes and not agent_mcp_transport.calls


@pytest.mark.no_auto_user
@pytest.mark.parametrize("source", ["bound", "capacity", "process", "mapping"])
def test_sync_sdk_parent_approves_before_worker_dispatch(standalone_mcp_config, direct_mcp_task, agent_mcp_transport, source):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.subagents import SubagentRuntime

    lead, catalogs, outcomes = direct_mcp_task
    app = standalone_mcp_config
    runtime = SubagentRuntime(app_config=app if source == "bound" else None) if source in {"bound", "capacity"} else None
    policy = ToolApprovalMiddleware(HitlApprovalConfig(enabled=True), app_config=app)
    graph = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True), subagent_runtime=runtime, extra_middleware=[policy], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "sync"}, "metadata": {"model_name": "safe-model", "mcp_plugins": ["desk"]}}
    context = {"thread_id": "sync", "user_id": "alice"}
    if source == "mapping":
        context = UserDict({**context, "app_config": app})
    paused = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config, context=context)
    assert not catalogs and not outcomes and not agent_mcp_transport.calls
    (action,) = paused["__interrupt__"][0].value["actions"]
    assert action["tool_name"] == "task"
    response = {"responses": [{"tool_call_id": action["tool_call_id"], "request_id": action["request_id"], "option_id": "approve"}]}
    result = graph.invoke(Command(resume=response), config, context=context)
    assert not result.get("__interrupt__")
    assert outcomes == [("work_search", "success")]
    assert agent_mcp_transport.calls == [("search", "Bearer discovery-secret")]


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize("independent", [False, True], ids=["off", "on"])
@pytest.mark.parametrize(
    "parent,worker,supplied",
    [(True, False, None), (False, True, None), (True, True, None), (False, False, None), (True, True, "assembled"), (True, True, "selected")],
    ids=["outer", "inner", "both", "neither", "assembled", "selected"],
)
async def test_sdk_task_approval_boundaries(standalone_mcp_config, direct_mcp_task, agent_mcp_transport, independent, parent, worker, supplied):
    """An SDK host's approval of delegation and the child's approval of search are independent."""
    import threading

    from _agent_e2e_helpers import build_single_tool_call_model
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.approvals.runtime import ApprovalRuntime
    from deerflow.approvals.store import ApprovalStore
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.subagents import SubagentRuntime

    app = standalone_mcp_config
    app.subagents = SubagentsAppConfig(independent_mcp_enabled=independent, agents={"general-purpose": {"mcp_plugins": ["desk"]}})
    app.hitl_approval = HitlApprovalConfig(enabled=worker, allowed_modes=["ask", "full"])
    runtime = SubagentRuntime.from_app_config(app)
    tools = []
    if supplied:
        from deerflow.models.selection import bind_selected_task_model
        from deerflow.tools import get_available_tools

        available = await asyncio.to_thread(get_available_tools, app_config=app, subagent_enabled=True, include_mcp=False, model_name="safe-model")
        tools = [tool for tool in available if tool.name == "task"]
        assert len(tools) == 1
        if supplied == "selected":
            tools = bind_selected_task_model(tools, "safe-model")
    _, catalogs, outcomes = direct_mcp_task
    calls = agent_mcp_transport.calls
    scope = ("alice", "approval", "incarnation")
    store = ApprovalStore()
    record = SimpleNamespace(ownership_lost=False, abort_event=threading.Event())

    def answer(action, reject):
        return {"responses": [{"request_id": action["request_id"], "tool_call_id": action["tool_call_id"], "option_id": "reject" if reject else "approve"}]}

    async def dispatch(attempt, reject=None, *, free=False):
        start = len(calls)
        assembled = len(catalogs)
        lead = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "lookup", "subagent_type": "general-purpose"}, tool_call_id=f"task-{attempt}")
        policy = app.hitl_approval if supplied else HitlApprovalConfig(enabled=True)
        middleware = [ToolApprovalMiddleware(policy, app_config=app)] if parent and not free else []
        graph = create_deerflow_agent(lead, tools=tools, features=RuntimeFeatures(subagent=True), subagent_runtime=runtime, extra_middleware=middleware, checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "approval"}, "metadata": {"model_name": "safe-model", "mcp_plugins": ["desk"]}}
        bridge = ApprovalRuntime(store, scope=scope, run_id=str(attempt), mode="full" if free else "ask", timeout=10, record=record)
        context = {"thread_id": "approval", "user_id": "alice", "__tool_approval_runtime": bridge}
        request = {"messages": [HumanMessage(content="lookup")]}
        running = None
        try:
            if parent and not free:
                paused = await graph.ainvoke(request, config, context=context)
                assert len(calls) == start and len(catalogs) == assembled
                (action,) = paused["__interrupt__"][0].value["actions"]
                assert action["tool_name"] == "task" and action["tool_call_id"] == f"task-{attempt}"
                request = Command(resume=answer(action, reject == "task"))
            running = asyncio.create_task(graph.ainvoke(request, config, context=context))
            if worker and not free and reject != "task":
                async with asyncio.timeout(10):
                    while not (rows := await store.list(scope=scope, status="pending")):
                        assert not running.done(), "The worker finished without a decision"
                        await asyncio.sleep(0.01)
                (row,) = rows
                (action,) = row["payload"]["actions"]
                assert action["tool_name"] == "work_search" and len(calls) == start
                await store.decide(row["request_id"], answer(action, reject == "work_search"), scope=scope, fingerprint=row["fingerprint"])
            result = await running
            assert not result.get("__interrupt__")
            assert calls[start:] == ([] if reject else [("search", "Bearer discovery-secret")])
            if reject == "task":
                assert len(catalogs) == assembled
            else:
                assert outcomes[-1] == ("work_search", "error" if reject else "success")
        finally:
            await bridge.close()
            if running is not None and not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    if parent:
        await dispatch(1, "task")
    if worker:
        await dispatch(2, "work_search")
    await dispatch(3)
    await dispatch(4, free=True)
    assert runtime.execution_capacity.snapshot().running == 0


@pytest.mark.parametrize(
    ("enabled", "unattended", "policy"),
    [(False, False, "ask"), (True, False, "ask"), (True, True, "ask"), (True, True, "review-task"), (True, True, "allow-child")],
    ids=["default", "interactive", "unattended", "explicit", "allowed"],
)
def test_direct_task_approval(standalone_mcp_config, direct_mcp_task, agent_mcp_transport, enabled, unattended, policy):
    from langchain_core.messages import ToolMessage

    from deerflow.config.hitl_approval_config import HitlApprovalConfig

    _, catalogs, outcomes = direct_mcp_task
    standalone_mcp_config.subagents.independent_mcp_enabled = enabled
    review_task = policy == "review-task"
    allow_child = policy == "allow-child"
    standalone_mcp_config.hitl_approval = HitlApprovalConfig(enabled=True, tools=["task"] if review_task else [], allow_tools=["work_search"] if allow_child else [])
    context = {"subagent_enabled": True, "thread_id": "ask", "user_id": "alice", "non_interactive": unattended}
    config = {"configurable": {"thread_id": "ask"}, "context": context}
    graph = lead_agent_module.make_lead_agent(config)
    result = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
    assert not result.get("__interrupt__")
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == ("cancelled" if review_task else "completed")
    assert bool(catalogs) is not review_task
    assert all("work_search" in names for names in catalogs)
    assert outcomes == ([] if review_task else [("work_search", "success" if allow_child else "error")])
    assert agent_mcp_transport.calls == ([("search", "Bearer discovery-secret")] if allow_child else [])


@pytest.mark.no_auto_user
@pytest.mark.parametrize(
    ("source", "before", "after", "cancelled"),
    [
        ("lead", ["desk"], [], True),
        ("lead", [], ["desk"], True),
        ("lead", ["desk"], ["desk"], False),
        ("same-graph", ["desk"], [], False),
        ("lead", None, None, False),
        ("lead", None, ["desk"], False),
        ("lead", ["desk"], None, False),
        ("parent", None, None, True),
        ("sdk", ["desk"], [], True),
        ("sdk", ["desk"], ["desk"], False),
        ("reviewer", ["desk"], [], False),
        ("context", ["desk"], [], True),
        ("mapping", ["desk"], [], True),
        ("process", ["desk"], [], True),
        ("process", ["desk"], ["desk"], False),
        ("unbound", ["desk"], [], True),
        ("pinned", ["desk"], [], False),
        ("lead", ["desk", "other", "desk"], ["other", "desk"], False),
    ],
    ids=["removed", "added", "unchanged", "in-flight", "inherited", "explicit", "inherit", "parent", "runtime", "runtime-same", "reviewer", "context", "mapping", "process", "process-same", "unbound", "pinned", "reordered"],
)
def test_direct_task_approval_resume(tmp_path, standalone_mcp_config, direct_mcp_task, agent_mcp_transport, source, before, after, cancelled):
    import yaml
    from langchain_core.messages import ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.config.app_config import set_app_config
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.subagents import SubagentRuntime

    app = standalone_mcp_config
    app.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"general-purpose": {"mcp_plugins": before}})
    app.hitl_approval = HitlApprovalConfig(enabled=True, tools=["task"], allow_tools=["work_search"])
    lead, catalogs, outcomes = direct_mcp_task
    context = {"thread_id": "check", "user_id": "alice", "subagent_enabled": True}
    if source == "mapping":
        context = UserDict(context)
    config = {"configurable": {"thread_id": "check"}, "context": context}
    saver = InMemorySaver()

    def assemble(current):
        if source in {"sdk", "context", "mapping", "process", "reviewer", "unbound", "pinned"}:
            # The SDK can supply policy and execution configuration separately.
            policy_config = current if source == "reviewer" else app
            runtime = None
            if source in {"sdk", "reviewer", "pinned"}:
                runtime = SubagentRuntime.from_app_config(app if source == "reviewer" else current)
            elif source in {"context", "mapping"}:
                context["app_config"] = current
            config["metadata"] = {"model_name": "safe-model", "mcp_plugins": []}
            return create_deerflow_agent(
                lead,
                features=RuntimeFeatures(subagent=True),
                subagent_runtime=runtime,
                extra_middleware=[ToolApprovalMiddleware(app.hitl_approval, app_config=policy_config)],
                checkpointer=saver,
            )
        directory = tmp_path / "users" / "alice" / "agents" / "demo"
        directory.mkdir(parents=True, exist_ok=True)
        parent = [] if source == "parent" and current is not app else ["desk"]
        (directory / "config.yaml").write_text(yaml.safe_dump({"name": "demo", "mcp_plugins": parent}), encoding="utf-8", newline="\n")
        (directory / "SOUL.md").write_text("Delegate.", encoding="utf-8", newline="\n")
        context["agent_name"] = "demo"
        graph = lead_agent_module.make_lead_agent(config)
        graph.checkpointer = saver
        return graph

    graph = assemble(app)
    paused = graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
    (action,) = paused["__interrupt__"][0].value["actions"]
    assert action["tool_name"] == "task"
    assert not catalogs and not outcomes and not agent_mcp_transport.calls

    replacement = app.model_copy(deep=True)
    replacement.subagents.agents["general-purpose"].mcp_plugins = after
    replacement.subagents.agents["bash"] = app.subagents.agents["general-purpose"].model_copy(update={"mcp_plugins": []})
    if source not in {"context", "mapping", "sdk", "reviewer"}:
        set_app_config(replacement)
    if source not in {"same-graph", "unbound", "pinned"}:
        graph = assemble(replacement)
    response = {"responses": [{"tool_call_id": action["tool_call_id"], "request_id": action["request_id"], "option_id": "approve"}]}
    result = graph.invoke(Command(resume=response), config=config, context=context)
    assert not result.get("__interrupt__")
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == ("cancelled" if cancelled else "completed")
    assert bool(catalogs) is not cancelled
    assert outcomes == ([] if cancelled else [("work_search", "success")])
    assert agent_mcp_transport.calls == ([] if cancelled else [("search", "Bearer discovery-secret")])


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "enabled"), [(1, True), (2, True), (2, False)])
async def test_registered_nested_task_shares_sdk_capacity(monkeypatch, standalone_mcp_config, direct_mcp_task, real_subagents, agent_mcp_transport, slots, enabled):
    from _agent_e2e_helpers import FakeToolCallingModel, build_single_tool_call_model
    from langchain_core.messages import ToolMessage

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.config.tool_config import ToolConfig
    from deerflow.subagents import SubagentRuntime

    app = standalone_mcp_config
    app.tools.append(ToolConfig(name="task", group="delegation", use="deerflow.tools.builtins.task_tool:task_tool"))
    app.subagents = SubagentsAppConfig(
        independent_mcp_enabled=enabled,
        agents={"general-purpose": {"mcp_plugins": []}},
        custom_agents={"outer": {"description": "Delegate", "system_prompt": "Delegate", "tools": ["task"], "disallowed_tools": []}},
    )
    runtime = SubagentRuntime(SubagentRuntimeConfig(max_running=slots, admission_policy="reject"), app_config=app)
    lead, _, outcomes = direct_mcp_task
    nested = []

    class Outer(FakeToolCallingModel):
        def _generate(self, messages, *args, **kwargs):
            nested.extend(msg.additional_kwargs["subagent_status"] for msg in messages if isinstance(msg, ToolMessage) and msg.name == "task")
            return super()._generate(messages, *args, **kwargs)

    models = iter([Outer(responses=lead.responses), real_subagents.create_chat_model()])
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: next(models))
    root = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "delegate", "subagent_type": "outer"})
    graph = create_deerflow_agent(root, features=RuntimeFeatures(subagent=True), subagent_runtime=runtime)
    config = {"configurable": {"thread_id": "nested"}, "metadata": {"model_name": "safe-model", "mcp_plugins": ["desk"]}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context={"thread_id": "nested", "user_id": "alice"})
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == "completed"
    assert nested == ["failed" if slots == 1 else "completed"]
    assert outcomes == ([] if slots == 1 else [("work_search", "success")])
    assert len(agent_mcp_transport.calls) == int(slots == 2)
    assert runtime.execution_capacity.snapshot().running == 0


@pytest.mark.no_auto_user
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "approval", "expected"),
    [
        pytest.param("context", False, False, id="empty"),
        pytest.param("context", False, True, id="selected"),
        pytest.param("process", True, False, id="process"),
        pytest.param("capacity", True, True, id="reviewed"),
        pytest.param("bound", True, True, id="bound"),
    ],
)
async def test_worker_tool_invokes_separate_sdk_graph(monkeypatch, standalone_mcp_config, direct_mcp_task, real_subagents, agent_mcp_transport, source, approval, expected):
    """The tool's own SDK graph has a different configuration from its caller."""
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import tool

    from deerflow.agents.factory import create_deerflow_agent
    from deerflow.agents.features import RuntimeFeatures
    from deerflow.approvals.middleware import ToolApprovalMiddleware
    from deerflow.config.app_config import set_app_config
    from deerflow.config.hitl_approval_config import HitlApprovalConfig
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.config.tool_config import ToolConfig
    from deerflow.subagents import SubagentRuntime

    outer = standalone_mcp_config
    inner = outer.model_copy(deep=True)
    inner.subagents = SubagentsAppConfig(independent_mcp_enabled=True, agents={"general-purpose": {"mcp_plugins": ["desk"] if expected else []}})
    outer.subagents = SubagentsAppConfig(
        independent_mcp_enabled=True,
        agents={"general-purpose": {"mcp_plugins": [] if expected else ["desk"]}},
        custom_agents={"outer": {"description": "Delegate", "system_prompt": "Use lookup", "tools": ["lookup"]}},
    )
    outer.tools.append(ToolConfig(name="lookup", group="delegation", use=f"{__name__}:lookup"))
    set_app_config(inner if source == "process" else outer)
    lead, catalogs, outcomes = direct_mcp_task
    runtime = SubagentRuntime(app_config=inner if source == "bound" else None) if source in ("capacity", "bound") else None
    # This nested SDK call has no human decision channel. Authorize delegation
    # explicitly so the test reaches the worker and checks its actual destination.
    policy = [ToolApprovalMiddleware(HitlApprovalConfig(enabled=True, allow_tools=["task"]), app_config=outer)] if approval else []
    sdk = create_deerflow_agent(lead, features=RuntimeFeatures(subagent=True), subagent_runtime=runtime, extra_middleware=policy)
    statuses = []

    @tool
    async def lookup() -> str:
        """Run a specialist in its own thread."""
        context = {"thread_id": "inner", "user_id": "alice"}
        if source != "process":
            context["app_config"] = outer if source == "bound" else inner
        config = {"configurable": {"thread_id": "inner"}, "metadata": {"model_name": "safe-model", "mcp_plugins": [] if expected else ["desk"]}}
        answer = await sdk.ainvoke({"messages": [HumanMessage(content="lookup")]}, config, context=context)
        statuses.extend(msg.additional_kwargs["subagent_status"] for msg in answer["messages"] if isinstance(msg, ToolMessage))
        return "done"

    monkeypatch.setattr(__name__ + ".lookup", lookup, raising=False)
    models = iter([build_single_tool_call_model(tool_name="lookup", tool_args={}), real_subagents.create_chat_model()])
    monkeypatch.setattr(real_subagents, "create_chat_model", lambda **kwargs: next(models))
    root = build_single_tool_call_model(tool_name="task", tool_args={"prompt": "delegate", "subagent_type": "outer"})
    host = SubagentRuntime(SubagentRuntimeConfig(max_running=2, admission_policy="reject"), app_config=outer)
    graph = create_deerflow_agent(root, features=RuntimeFeatures(subagent=True), subagent_runtime=host)
    config = {"configurable": {"thread_id": "outer"}, "metadata": {"model_name": "safe-model", "mcp_plugins": []}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="delegate")]}, config, context={"thread_id": "outer", "user_id": "alice"})
    (receipt,) = [msg.additional_kwargs for msg in result["messages"] if isinstance(msg, ToolMessage)]
    assert receipt["subagent_status"] == "completed" and statuses == ["completed"]
    assert outcomes == [("work_search", "success" if expected else "error")]
    assert catalogs and all(("work_search" in names) == expected for names in catalogs)
    assert agent_mcp_transport.calls == ([("search", "Bearer discovery-secret")] if expected else [])
    assert host.execution_capacity.snapshot().running == 0


@pytest.mark.no_auto_user
@pytest.mark.parametrize(("caller", "expected"), [(None, "alice"), ("default", "default")])
def test_standalone_lead_loads_agent_from_storage_owner(tmp_path, monkeypatch, standalone_mcp_config, caller, expected):
    from _agent_e2e_helpers import FakeToolCallingModel
    from langchain_core.messages import AIMessage, SystemMessage

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    path = tmp_path / "extensions_config.json"
    path.write_text("{}", encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    markers = {"alice": "alice-storage-tag", "default": "default-storage-tag"}
    for user, marker in markers.items():
        directory = tmp_path / "users" / user / "agents" / "demo"
        directory.mkdir(parents=True)
        (directory / "config.yaml").write_text(f"name: demo\nmcp_plugins: [{user}-plugin]\n", encoding="utf-8", newline="\n")
        (directory / "SOUL.md").write_text(marker, encoding="utf-8", newline="\n")

    seen = []

    class LeadModel(FakeToolCallingModel):
        def _generate(self, messages, *args, **kwargs):
            for message in messages:
                if isinstance(message, SystemMessage):
                    seen.extend(user for user, marker in markers.items() if marker in message.content)
            return super()._generate(messages, *args, **kwargs)

    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: LeadModel(responses=[AIMessage(content="done")]))
    context = {"agent_name": "demo", "user_id": caller, "app_config": standalone_mcp_config}
    config = {"configurable": {"thread_id": "standalone", "user_id": "alice"}, "context": context}
    graph = lead_agent_module.make_lead_agent(config)
    graph.invoke({"messages": [HumanMessage(content="lookup")]}, config=config, context=context)
    assert seen == [expected]
    assert config["metadata"]["mcp_plugins"] == [f"{expected}-plugin"]


def test_make_lead_agent_uses_server_auth_identity_for_all_user_scoped_inputs(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    captured: dict[str, object] = {}

    import deerflow.tools as tools_module

    def _load_agent_definition(name, *, user_id=None):
        captured["agent_config_user_id"] = user_id
        return AgentDefinition(AgentConfig(name=name))

    def _load_skills(available_skills, *, app_config, user_id=None, skill_storage=None):
        captured["skills_user_id"] = user_id
        return []

    def _build_middlewares(config, model_name, agent_name=None, **kwargs):
        captured["middleware_user_id"] = kwargs.get("user_id")
        return []

    def _apply_prompt_template(**kwargs):
        captured["prompt_user_id"] = kwargs.get("user_id")
        return "system prompt"

    monkeypatch.setattr(lead_agent_module, "load_agent_definition", _load_agent_definition)
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", _load_skills)
    monkeypatch.setattr(lead_agent_module, "build_middlewares", _build_middlewares)
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", _apply_prompt_template)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [])

    def assemble_tools(**kwargs):
        captured["tools_user_id"] = kwargs.get("mcp_user_id")
        return []

    monkeypatch.setattr(tools_module, "get_available_tools", assemble_tools)

    lead_agent_module._make_lead_agent(
        {
            "configurable": {
                "agent_name": "researcher",
                "langgraph_auth_user_id": "authenticated-user",
                "user_id": "spoofed-configurable-user",
            },
            "context": {
                "user_id": "spoofed-context-user",
            },
        },
        app_config=app_config,
    )

    assert captured == {
        "tools_user_id": "authenticated-user",
        "agent_config_user_id": "authenticated-user",
        "skills_user_id": "authenticated-user",
        "middleware_user_id": "authenticated-user",
        "prompt_user_id": "authenticated-user",
    }


def test_make_lead_agent_applies_custom_agent_memory_opt_out(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    app_config.memory = MemoryConfig(enabled=True, mode="tool")
    captured: dict[str, object] = {"memory_tool_appends": 0}

    import deerflow.tools as tools_module

    monkeypatch.setattr(
        lead_agent_module,
        "load_agent_definition",
        lambda name, *, user_id=None: AgentDefinition(AgentConfig(name=name, memory_enabled=False)),
    )
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda available_skills, *, app_config, user_id=None, skill_storage=None: [])

    def _build_middlewares(*args, **kwargs):
        captured["middleware_memory_enabled"] = kwargs.get("memory_enabled")
        return []

    def _apply_prompt_template(**kwargs):
        captured["prompt_memory_enabled"] = kwargs.get("memory_enabled")
        return "system prompt"

    def _append_memory_tools(_tools):
        captured["memory_tool_appends"] = int(captured["memory_tool_appends"]) + 1

    monkeypatch.setattr(lead_agent_module, "build_middlewares", _build_middlewares)
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", _apply_prompt_template)
    monkeypatch.setattr(lead_agent_module, "_append_memory_tools_without_name_conflicts", _append_memory_tools)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [])
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])

    lead_agent_module._make_lead_agent(
        {"configurable": {"agent_name": "stateless-worker"}},
        app_config=app_config,
    )

    assert captured == {
        "memory_tool_appends": 0,
        "middleware_memory_enabled": False,
        "prompt_memory_enabled": False,
    }


def test_make_lead_agent_scopes_bootstrap_middlewares_to_custom_agent(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    middleware_calls: list[dict[str, object]] = []
    prompt_calls: list[dict[str, object]] = []

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda *args, **kwargs: middleware_calls.append(kwargs) or [])
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: prompt_calls.append(kwargs) or "system prompt")
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [])
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])

    lead_agent_module._make_lead_agent(
        {"configurable": {"agent_name": "game", "is_bootstrap": True}},
        app_config=app_config,
    )

    assert len(middleware_calls) == 1
    assert middleware_calls[0]["agent_name"] == "game"
    assert middleware_calls[0]["available_skills"] == {"bootstrap"}
    assert middleware_calls[0]["owns_agent_skill_projection"] is False
    assert len(prompt_calls) == 1


def test_bootstrap_hitl_tools_fail_closed_without_resume_support(model_control_assembly):
    from deerflow.approvals.middleware import ToolApprovalMiddleware

    app_config, _strict, _fallback, _model_factory = model_control_assembly
    app_config.hitl_approval.enabled = True
    app_config.hitl_approval.tools = ["setup_agent"]
    app_config.hitl_approval.max_actions = 7

    assembly = lead_agent_module._make_lead_agent({"configurable": {"is_bootstrap": True}}, app_config=app_config)
    hitl = next(middleware for middleware in assembly["middleware"] if isinstance(middleware, ToolApprovalMiddleware))
    assert hitl.supports_resume is False
    assert hitl.policy.max_actions == 7
    # Real unresumable execution is exercised in test_tool_approval_runtime;
    # this assembly test pins the bootstrap's gate and policy binding.


def test_make_lead_agent_attaches_tracing_callbacks_at_graph_root(monkeypatch):
    """Regression guard: tracing handlers must be appended to
    ``config["callbacks"]`` (graph invocation root), and every in-graph
    ``create_chat_model`` call must pass ``attach_tracing=False``.

    Catches future contributors who forget the flag when adding new
    in-graph model creation, which would silently produce duplicate
    spans and break Langfuse session/user propagation.
    """
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    sentinel_handler = object()
    monkeypatch.setattr(lead_agent_module, "build_tracing_callbacks", lambda: [sentinel_handler])

    seen_attach_tracing: list[bool] = []

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        seen_attach_tracing.append(attach_tracing)
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    config: dict = {"configurable": {"model_name": "safe-model"}}
    lead_agent_module._make_lead_agent(config, app_config=app_config)

    # Handler must land on the graph invocation config so the Langfuse
    # CallbackHandler fires ``on_chain_start(parent_run_id=None)`` and
    # propagates ``session_id`` / ``user_id`` onto the trace.
    assert sentinel_handler in (config.get("callbacks") or []), "build_tracing_callbacks output must be appended to config['callbacks']"

    # Every in-graph create_chat_model call must opt out of model-level
    # tracing to avoid duplicate spans.
    assert seen_attach_tracing, "_make_lead_agent did not call create_chat_model"
    assert all(flag is False for flag in seen_attach_tracing), f"in-graph create_chat_model must pass attach_tracing=False; got {seen_attach_tracing}"


def test_internal_make_lead_agent_uses_explicit_app_config(monkeypatch):
    app_config = _make_app_config([_make_model("explicit-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    def _raise_get_app_config():
        raise AssertionError("ambient get_app_config() must not be used when app_config is explicit")

    monkeypatch.setattr(lead_agent_module, "get_app_config", _raise_get_app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["name"] = name
        captured["app_config"] = app_config
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module._make_lead_agent(
        {"configurable": {"model_name": "explicit-model"}},
        app_config=app_config,
    )

    assert captured == {
        "name": "explicit-model",
        "app_config": app_config,
    }
    assert result["model"] is not None


@pytest.mark.parametrize(
    ("runtime_options", "expected_effort"),
    [
        pytest.param({}, "high", id="request-leaves-effort-unset"),
        pytest.param({"reasoning_effort": "low"}, "low", id="request-chooses-effort"),
    ],
)
def test_internal_make_lead_agent_builds_model_whose_profile_sets_reasoning_effort(monkeypatch, runtime_options, expected_effort):
    """The regular lead-agent build forwards ``reasoning_effort`` even when it is
    None, so the real factory must merge it with a profile-level value instead of
    handing the constructor the keyword twice (which raised ``TypeError``)."""
    model = ModelConfig(
        name="effort-model",
        display_name="effort-model",
        description=None,
        use="langchain_openai:ChatOpenAI",
        model="effort-model",
        api_key="test-key",
        reasoning_effort="high",
        supports_thinking=False,
        supports_reasoning_effort=True,
        supports_vision=False,
    )
    app_config = _make_app_config([model])

    import deerflow.tools as tools_module

    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module._make_lead_agent(
        {"configurable": {"model_name": "effort-model", **runtime_options}},
        app_config=app_config,
    )

    assert result["model"].reasoning_effort == expected_effort


@pytest.mark.parametrize("is_bootstrap", [False, True])
def test_internal_make_lead_agent_selects_and_normalizes_delta_state(monkeypatch, is_bootstrap):
    app_config = _make_app_config([_make_model("delta-model", supports_thinking=False)])
    middleware = ViewImageMiddleware()
    original_schema = middleware.state_schema

    import deerflow.tools as tools_module

    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(
        lead_agent_module,
        "build_middlewares",
        lambda config, model_name, agent_name=None, **kwargs: [middleware],
    )
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module._make_lead_agent(
        {
            "configurable": {
                "model_name": "delta-model",
                "is_bootstrap": is_bootstrap,
                INTERNAL_CHECKPOINT_MODE_KEY: "delta",
            }
        },
        app_config=app_config,
    )

    assert result["state_schema"] is DeltaThreadState
    assert result["middleware"][0] is not middleware
    assert middleware.state_schema is original_schema


def test_internal_make_lead_agent_does_not_take_mode_from_runtime_context(monkeypatch):
    app_config = _make_app_config([_make_model("full-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module._make_lead_agent(
        {
            "configurable": {
                "model_name": "full-model",
                INTERNAL_CHECKPOINT_MODE_KEY: "full",
            },
            "context": {INTERNAL_CHECKPOINT_MODE_KEY: "delta"},
        },
        app_config=app_config,
    )

    assert result["state_schema"] is ThreadState


def test_public_make_lead_agent_does_not_take_mode_from_runtime_context(monkeypatch):
    from deerflow.runtime import checkpoint_mode

    app_config = _make_app_config([_make_model("full-model", supports_thinking=False)])
    captured: dict[str, object] = {}

    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_channel_mode", None)

    def _capture(config, *, app_config, skill_storage=None):
        captured["config"] = config
        captured["app_config"] = app_config
        captured["skill_storage"] = skill_storage
        return lead_agent_module.LeadAgentAssembly(graph=object(), descriptor=object())

    monkeypatch.setattr(lead_agent_module, "_assemble_lead_agent", _capture)
    config = {
        "configurable": {"model_name": "full-model"},
        "context": {
            "app_config": app_config,
            INTERNAL_CHECKPOINT_MODE_KEY: "delta",
        },
    }

    lead_agent_module.make_lead_agent(config)

    assert config["configurable"][INTERNAL_CHECKPOINT_MODE_KEY] == "full"
    assert captured["app_config"] is app_config


def test_assemble_lead_agent_threads_skill_storage_to_build_middlewares(model_control_assembly, monkeypatch, tmp_path):
    """The public embedding entrypoint must preserve the injected storage through
    both assembly hops, not only in `build_middlewares`."""
    from deerflow.runtime import checkpoint_mode
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

    app_config, *_ = model_control_assembly
    captured: dict[str, object] = {}

    def _capture(*args, **kwargs):
        captured["skill_storage"] = kwargs.get("skill_storage")
        return []

    monkeypatch.setattr(lead_agent_module, "build_middlewares", _capture)
    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_channel_mode", None)
    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_snapshot_frequency", None)

    app_config.skills.container_path = "/mnt/request-skills"
    app_config.skills.deferred_discovery = True
    skill_file = tmp_path / "public" / "request-only" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("---\nname: request-only\ndescription: Request-only skill\n---\n\nSkill body.\n", encoding="utf-8")
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda: ExtensionsConfig())
    injected = LocalSkillStorage(host_path=str(tmp_path), container_path=app_config.skills.container_path)
    monkeypatch.setattr(lead_agent_module, "_load_enabled_available_skills", lambda *args, **kwargs: kwargs["skill_storage"].load_skills(enabled_only=True))
    result = lead_agent_module.assemble_lead_agent(
        {"context": {"model_name": "default"}},
        app_config=app_config,
        skill_storage=injected,
    )

    assert captured["skill_storage"] is injected
    describe = next(tool for tool in result.graph["tools"] if tool.name == "describe_skill")
    result = describe.invoke({"args": {"name": "select:request-only"}, "name": "describe_skill", "type": "tool_call", "id": "describe-request"})
    assert "/mnt/request-skills/public/request-only/SKILL.md" in result.update["messages"][0].content


def test_assemble_lead_agent_rejects_mismatched_skill_mount(model_control_assembly, monkeypatch, tmp_path):
    from deerflow.runtime import checkpoint_mode
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

    app_config, *_ = model_control_assembly
    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_channel_mode", None)
    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_snapshot_frequency", None)
    storage = LocalSkillStorage(host_path=str(tmp_path), container_path="/mnt/request-skills")

    with pytest.raises(ValueError, match=r"skills\.container_path"):
        lead_agent_module.assemble_lead_agent(
            {"context": {"model_name": "default"}},
            app_config=app_config,
            skill_storage=storage,
        )


def test_make_lead_agent_uses_runtime_app_config_from_context_without_global_read(monkeypatch):
    app_config = _make_app_config([_make_model("context-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    def _raise_get_app_config():
        raise AssertionError("ambient get_app_config() must not be used when runtime context already carries app_config")

    monkeypatch.setattr(lead_agent_module, "get_app_config", _raise_get_app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["name"] = name
        captured["app_config"] = app_config
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module.make_lead_agent(
        {
            "context": {
                "model_name": "context-model",
                "app_config": app_config,
            }
        }
    )

    assert captured == {
        "name": "context-model",
        "app_config": app_config,
    }
    assert result["model"] is not None


def test_resolve_model_name_falls_back_to_default(monkeypatch, caplog):
    app_config = _make_app_config(
        [
            _make_model("default-model", supports_thinking=False),
            _make_model("other-model", supports_thinking=True),
        ]
    )

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)

    with caplog.at_level("WARNING"):
        resolved = lead_agent_module._resolve_model_name("missing-model")

    assert resolved == "default-model"
    assert "fallback to default model 'default-model'" in caplog.text


def test_resolve_model_name_uses_default_when_none(monkeypatch):
    app_config = _make_app_config(
        [
            _make_model("default-model", supports_thinking=False),
            _make_model("other-model", supports_thinking=True),
        ]
    )

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)

    resolved = lead_agent_module._resolve_model_name(None)

    assert resolved == "default-model"


def test_resolve_model_name_raises_when_no_models_configured(monkeypatch):
    app_config = _make_app_config([])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)

    with pytest.raises(
        ValueError,
        match="No chat models are configured",
    ):
        lead_agent_module._resolve_model_name("missing-model")


def test_make_lead_agent_disables_thinking_when_model_does_not_support_it(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["name"] = name
        captured["thinking_enabled"] = thinking_enabled
        captured["reasoning_effort"] = reasoning_effort
        captured["app_config"] = app_config
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module.make_lead_agent(
        {
            "configurable": {
                "model_name": "safe-model",
                "thinking_enabled": True,
                "is_plan_mode": False,
                "subagent_enabled": False,
            }
        }
    )

    assert captured["name"] == "safe-model"
    assert captured["thinking_enabled"] is False
    assert captured["app_config"] is app_config
    assert result["model"] is not None


def test_make_lead_agent_reads_runtime_options_from_context(monkeypatch):
    app_config = _make_app_config(
        [
            _make_model("default-model", supports_thinking=False),
            _make_model("context-model", supports_thinking=True),
        ]
    )

    import deerflow.tools as tools_module

    get_available_tools = MagicMock(return_value=[])
    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", get_available_tools)
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["name"] = name
        captured["thinking_enabled"] = thinking_enabled
        captured["reasoning_effort"] = reasoning_effort
        captured["app_config"] = app_config
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module.make_lead_agent(
        {
            "context": {
                "model_name": "context-model",
                "user_id": None,
                "thinking_enabled": False,
                "reasoning_effort": "high",
                "is_plan_mode": True,
                "subagent_enabled": True,
                "max_concurrent_subagents": 7,
            }
        }
    )

    assert captured == {
        "name": "context-model",
        "thinking_enabled": False,
        "reasoning_effort": "high",
        "app_config": app_config,
    }
    get_available_tools.assert_called_once_with(
        mcp_user_id=None,
        model_name="context-model",
        groups=None,
        subagent_enabled=True,
        mcp_plugins=None,
        include_conversation_reader=False,
        include_computer_tools=True,
        app_config=app_config,
        chat_model=result["model"],
    )
    assert result["model"] is not None


@pytest.mark.parametrize("is_bootstrap", [False, True])
def test_make_lead_agent_filters_clarification_tool_for_non_interactive_runs(monkeypatch, is_bootstrap):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    def _named_tool(name: str):
        tool = MagicMock()
        tool.name = name
        return tool

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(
        tools_module,
        "get_available_tools",
        lambda **kwargs: [_named_tool("ask_clarification"), _named_tool("bash")],
    )
    captured_prompt_policy = {}
    monkeypatch.setattr(lead_agent_module, "build_middlewares", create_autospec(lead_agent_module.build_middlewares, return_value=[]))

    def _capture_prompt_policy(**kwargs):
        captured_prompt_policy["policy"] = kwargs["interaction_policy"]
        return "prompt"

    monkeypatch.setattr(
        lead_agent_module,
        "apply_prompt_template",
        _capture_prompt_policy,
    )
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    result = lead_agent_module.make_lead_agent(
        {
            "context": {
                "model_name": "safe-model",
                "thinking_enabled": False,
                "subagent_enabled": False,
                "non_interactive": True,
                "is_bootstrap": is_bootstrap,
            }
        }
    )

    assert [tool.name for tool in result["tools"]] == (["bash", "setup_agent"] if is_bootstrap else ["bash", "list_tool_artifacts"])
    assert captured_prompt_policy["policy"].mode.value == "scheduled"


def test_make_lead_agent_rejects_invalid_bootstrap_agent_name(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)

    with pytest.raises(ValueError, match="Invalid agent name"):
        lead_agent_module.make_lead_agent(
            {
                "configurable": {
                    "model_name": "safe-model",
                    "thinking_enabled": False,
                    "is_plan_mode": False,
                    "subagent_enabled": False,
                    "is_bootstrap": True,
                    "agent_name": "../../../tmp/evil",
                }
            }
        )


def test_build_middlewares_uses_resolved_model_name_for_vision(monkeypatch):
    app_config = _make_app_config(
        [
            _make_model("stale-model", supports_thinking=False),
            ModelConfig(
                name="vision-model",
                display_name="vision-model",
                description=None,
                use="langchain_openai:ChatOpenAI",
                model="vision-model",
                supports_thinking=False,
                supports_vision=True,
            ),
        ]
    )

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"model_name": "stale-model", "is_plan_mode": False, "subagent_enabled": False}},
        model_name="vision-model",
        custom_middlewares=[MagicMock()],
        app_config=app_config,
    )

    assert any(isinstance(m, lead_agent_module.ViewImageMiddleware) for m in middlewares)
    # verify the custom middleware is injected correctly.
    # With this test's default safety config enabled, the tail order is:
    #   ..., custom, TerminalResponseMiddleware, ModelLengthFinishReasonMiddleware,
    #   SafetyFinishReasonMiddleware, LeadAgentTurnLimitMiddleware,
    #   ClarificationMiddleware, so the custom mock sits at index [-6].
    assert len(middlewares) > 0 and isinstance(middlewares[-6], MagicMock)

    from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
    from deerflow.agents.middlewares.model_length_finish_reason_middleware import ModelLengthFinishReasonMiddleware
    from deerflow.agents.middlewares.safety_finish_reason_middleware import SafetyFinishReasonMiddleware
    from deerflow.agents.middlewares.terminal_response_middleware import TerminalResponseMiddleware
    from deerflow.agents.middlewares.turn_budget_middleware import LeadAgentTurnLimitMiddleware

    assert isinstance(middlewares[-5], TerminalResponseMiddleware)
    assert isinstance(middlewares[-4], ModelLengthFinishReasonMiddleware)
    assert isinstance(middlewares[-3], SafetyFinishReasonMiddleware)
    assert isinstance(middlewares[-2], LeadAgentTurnLimitMiddleware)
    assert isinstance(middlewares[-1], ClarificationMiddleware)


def test_build_middlewares_custom_agent_memory_opt_out_keeps_dynamic_date_only(monkeypatch):
    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    summarization_kwargs: dict[str, object] = {}
    monkeypatch.setattr(
        lead_agent_module,
        "_create_summarization_middleware",
        lambda **kwargs: summarization_kwargs.update(kwargs) or None,
    )
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        agent_name="stateless-worker",
        memory_enabled=False,
        app_config=app_config,
    )

    dynamic_context = next(middleware for middleware in middlewares if isinstance(middleware, DynamicContextMiddleware))
    assert dynamic_context._memory_enabled is False
    assert summarization_kwargs["skip_memory_flush"] is True
    assert not any(isinstance(middleware, MemoryMiddleware) for middleware in middlewares)


def test_build_middlewares_prefers_startup_execution_capacity_after_reload(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    app_config.subagent_runtime.max_running = 12
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {
            "configurable": {
                "model_name": "safe-model",
                "is_plan_mode": False,
                "subagent_enabled": True,
                "max_concurrent_subagents": 10,
            }
        },
        model_name="safe-model",
        app_config=app_config,
        subagent_execution_capacity=3,
    )

    limiter = next(middleware for middleware in middlewares if isinstance(middleware, lead_agent_module.SubagentLimitMiddleware))
    assert limiter.max_concurrent == 3


def test_build_middlewares_passes_explicit_app_config_to_shared_factory(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    captured: dict[str, object] = {}

    def _raise_get_app_config():
        raise AssertionError("ambient get_app_config() must not be used when app_config is explicit")

    provider = object()

    def _fake_build_lead_runtime_middlewares(*, app_config, lazy_init, authorization_provider):
        captured["app_config"] = app_config
        captured["lazy_init"] = lazy_init
        captured["authorization_provider"] = authorization_provider
        return ["base-middleware"]

    monkeypatch.setattr(lead_agent_module, "get_app_config", _raise_get_app_config)
    monkeypatch.setattr(
        lead_agent_module,
        "build_lead_runtime_middlewares",
        _fake_build_lead_runtime_middlewares,
    )
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)
    monkeypatch.setattr(
        lead_agent_module,
        "TitleMiddleware",
        lambda *, app_config, extensions: captured.setdefault("title_app_config", app_config) or "title-middleware",
    )
    monkeypatch.setattr(
        lead_agent_module,
        "MemoryMiddleware",
        lambda agent_name=None, *, memory_config, pii_redaction_config=None: captured.setdefault("memory_config", memory_config) or "memory-middleware",
    )

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        app_config=app_config,
        authorization_provider=provider,
    )

    assert captured == {
        "app_config": app_config,
        "lazy_init": True,
        "authorization_provider": provider,
        "title_app_config": app_config,
        "memory_config": app_config.memory,
    }
    assert middlewares[0] == "base-middleware"


def test_build_middlewares_passes_run_model_name_to_summarization(monkeypatch):
    """The resolved run model (e.g. a custom agent's model, distinct from models[0])
    is threaded into the summarization factory, so null-model compaction summarizes
    with it rather than config.models[0]. Production-shaped: the model reaches the
    factory as an argument, not via runtime.context."""
    app_config = _make_app_config(
        [
            _make_model("default-model", supports_thinking=False),
            _make_model("custom-agent-model", supports_thinking=False),
        ]
    )
    captured: dict[str, object] = {}

    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init: ["base-middleware"])
    monkeypatch.setattr(
        lead_agent_module,
        "_create_summarization_middleware",
        lambda **kwargs: captured.update(kwargs) or None,
    )
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)
    monkeypatch.setattr(lead_agent_module, "TitleMiddleware", lambda *, app_config, extensions: "title-middleware")
    monkeypatch.setattr(lead_agent_module, "MemoryMiddleware", lambda agent_name=None, *, memory_config, pii_redaction_config=None: "memory-middleware")

    lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="custom-agent-model",
        app_config=app_config,
    )

    assert captured["run_model_name"] == "custom-agent-model"


def test_build_middlewares_orders_skill_activation_before_durable_context(monkeypatch):
    from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
    from deerflow.agents.middlewares.skill_activation_middleware import SkillActivationMiddleware

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        app_config=app_config,
    )

    activation_idx = next(i for i, middleware in enumerate(middlewares) if isinstance(middleware, SkillActivationMiddleware))
    durable_idx = next(i for i, middleware in enumerate(middlewares) if isinstance(middleware, DurableContextMiddleware))
    assert durable_idx == activation_idx + 1


def test_build_middlewares_places_mcp_routing_before_deferred_filter(monkeypatch):
    from deerflow.agents.middlewares.deferred_tool_filter_middleware import DeferredToolFilterMiddleware
    from deerflow.agents.middlewares.mcp_routing_middleware import McpRoutingMiddleware
    from deerflow.agents.middlewares.tool_promotion_audit_middleware import DeferredToolPromotionAuditMiddleware
    from deerflow.tools.builtins.tool_search import DeferredToolSetup

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)], loop_detection=LoopDetectionConfig(enabled=False))
    routing = McpRoutingMiddleware({"mcp_thing": {"priority": 100, "keywords": ["orders"]}}, "hash123", 3)
    setup = DeferredToolSetup(object(), frozenset({"mcp_thing"}), "hash123")

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        app_config=app_config,
        deferred_setup=setup,
        mcp_routing_middleware=routing,
    )

    routing_idx = next(i for i, middleware in enumerate(middlewares) if isinstance(middleware, McpRoutingMiddleware))
    filter_idx = next(i for i, middleware in enumerate(middlewares) if isinstance(middleware, DeferredToolFilterMiddleware))
    audit_idx = next(i for i, middleware in enumerate(middlewares) if isinstance(middleware, DeferredToolPromotionAuditMiddleware))
    assert routing_idx < filter_idx
    assert audit_idx < filter_idx


def test_build_middlewares_uses_loop_detection_config(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(
            warn_threshold=7,
            hard_limit=9,
            window_size=30,
            max_tracked_threads=40,
            tool_freq_warn=50,
            tool_freq_hard_limit=60,
        ),
    )

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        app_config=app_config,
    )

    loop_detection = next(m for m in middlewares if isinstance(m, LoopDetectionMiddleware))
    assert loop_detection.warn_threshold == 7
    assert loop_detection.hard_limit == 9
    assert loop_detection.window_size == 30
    assert loop_detection.max_tracked_threads == 40
    assert loop_detection.tool_freq_warn == 50
    assert loop_detection.tool_freq_hard_limit == 60


def test_build_middlewares_omits_loop_detection_when_disabled(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        app_config=app_config,
    )

    assert not any(isinstance(m, LoopDetectionMiddleware) for m in middlewares)


def test_build_middlewares_injects_configured_extension_middlewares(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.extensions = ExtensionsConfig(
        middlewares=[
            f"{__name__}:ConfiguredGuardMiddleware",
            f"{__name__}:ConfiguredAuditMiddleware",
        ]
    )
    manual_middleware = MagicMock()

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
        model_name="safe-model",
        custom_middlewares=[manual_middleware],
        app_config=app_config,
    )

    middleware_types = [type(m).__name__ for m in middlewares]
    assert middleware_types[-7:] == [
        "ConfiguredGuardMiddleware",
        "ConfiguredAuditMiddleware",
        "TerminalResponseMiddleware",
        "ModelLengthFinishReasonMiddleware",
        "SafetyFinishReasonMiddleware",
        "LeadAgentTurnLimitMiddleware",
        "ClarificationMiddleware",
    ]
    assert middlewares[middleware_types.index("ConfiguredGuardMiddleware") - 1] is manual_middleware


def test_build_middlewares_passes_subagent_total_limit_from_app_config(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.subagents = SubagentsAppConfig(max_total_per_run=7)

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {"configurable": {"is_plan_mode": False, "subagent_enabled": True, "max_concurrent_subagents": 3}},
        model_name="safe-model",
        app_config=app_config,
    )

    limit = next(m for m in middlewares if isinstance(m, SubagentLimitMiddleware))
    assert limit.max_concurrent == 3
    assert limit.max_total == 7


def test_build_middlewares_allows_runtime_subagent_total_limit_override(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.subagents = SubagentsAppConfig(max_total_per_run=7)

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {
            "configurable": {
                "is_plan_mode": False,
                "subagent_enabled": True,
                "max_concurrent_subagents": 3,
                "max_total_subagents": 5,
            }
        },
        model_name="safe-model",
        app_config=app_config,
    )

    limit = next(m for m in middlewares if isinstance(m, SubagentLimitMiddleware))
    assert limit.max_total == 5


def test_build_middlewares_falls_back_to_app_config_for_null_subagent_total_limit(monkeypatch):
    # API clients may send ``"max_total_subagents": null``; the key is present,
    # so ``dict.get(key, default)`` alone would hand ``None`` to the middleware.
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.subagents = SubagentsAppConfig(max_total_per_run=7)

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    middlewares = lead_agent_module.build_middlewares(
        {
            "configurable": {
                "is_plan_mode": False,
                "subagent_enabled": True,
                "max_total_subagents": None,
            }
        },
        model_name="safe-model",
        app_config=app_config,
    )

    limit = next(m for m in middlewares if isinstance(m, SubagentLimitMiddleware))
    assert limit.max_total == 7


def test_make_lead_agent_falls_back_to_app_config_for_null_subagent_total_limit(monkeypatch):
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    app_config.subagents = SubagentsAppConfig(max_total_per_run=7)

    import deerflow.tools as tools_module

    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    prompt_calls: list[dict] = []
    monkeypatch.setattr(lead_agent_module, "apply_prompt_template", lambda **kwargs: prompt_calls.append(kwargs) or "system prompt")

    lead_agent_module._make_lead_agent(
        {"configurable": {"model_name": "safe-model", "subagent_enabled": True, "max_total_subagents": None}},
        app_config=app_config,
    )

    assert prompt_calls[0]["max_total_subagents"] == 7


def test_build_middlewares_rejects_invalid_configured_extension_middleware(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.extensions = ExtensionsConfig(middlewares=[f"{__name__}:_make_model"])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    with pytest.raises(ValueError, match="not an instance of type"):
        lead_agent_module.build_middlewares(
            {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
            model_name="safe-model",
            app_config=app_config,
        )


def test_build_middlewares_rejects_configured_extension_class_with_wrong_base(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.extensions = ExtensionsConfig(middlewares=[f"{__name__}:ConfiguredNonMiddleware"])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    with pytest.raises(ValueError, match="is not a subclass of AgentMiddleware"):
        lead_agent_module.build_middlewares(
            {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
            model_name="safe-model",
            app_config=app_config,
        )


def test_build_middlewares_reraises_configured_extension_instantiation_failure(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.extensions = ExtensionsConfig(middlewares=[f"{__name__}:ConfiguredInitFailureMiddleware"])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    with pytest.raises(RuntimeError, match="configured middleware init failed"):
        lead_agent_module.build_middlewares(
            {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
            model_name="safe-model",
            app_config=app_config,
        )


def test_build_middlewares_rejects_missing_configured_extension_module(monkeypatch):
    app_config = _make_app_config(
        [_make_model("safe-model", supports_thinking=False)],
        loop_detection=LoopDetectionConfig(enabled=False),
    )
    app_config.extensions = ExtensionsConfig(middlewares=["definitely_missing_pkg.middlewares_typo:GuardMiddleware"])

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(lead_agent_module, "build_lead_runtime_middlewares", lambda *, app_config, lazy_init=True: [])
    monkeypatch.setattr(lead_agent_module, "_create_summarization_middleware", lambda **_kwargs: None)
    monkeypatch.setattr(lead_agent_module, "_create_todo_list_middleware", lambda is_plan_mode: None)

    with pytest.raises(ImportError, match="Could not import module definitely_missing_pkg.middlewares_typo"):
        lead_agent_module.build_middlewares(
            {"configurable": {"is_plan_mode": False, "subagent_enabled": False}},
            model_name="safe-model",
            app_config=app_config,
        )


def test_create_summarization_middleware_uses_configured_model_alias(monkeypatch):
    app_config = _make_app_config([_make_model("model-masswork", supports_thinking=False)])
    app_config.summarization = SummarizationConfig(enabled=True, model_name="model-masswork")
    app_config.memory = MemoryConfig(enabled=False)

    from unittest.mock import MagicMock

    captured: dict[str, object] = {}
    fake_model = MagicMock()
    fake_model.with_config.return_value = fake_model

    def _fake_create_chat_model(*, name=None, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["name"] = name
        captured["thinking_enabled"] = thinking_enabled
        captured["reasoning_effort"] = reasoning_effort
        captured["app_config"] = app_config
        return fake_model

    def _raise_get_app_config():
        raise AssertionError("ambient get_app_config() must not be used when app_config is explicit")

    monkeypatch.setattr(summarization_middleware_module, "get_app_config", _raise_get_app_config)
    monkeypatch.setattr(summarization_middleware_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(summarization_middleware_module, "DeerFlowSummarizationMiddleware", lambda **kwargs: kwargs)

    middleware = lead_agent_module._create_summarization_middleware(app_config=app_config)

    assert captured["name"] == "model-masswork"
    assert captured["thinking_enabled"] is False
    assert captured["app_config"] is app_config
    assert middleware["model"] is fake_model
    fake_model.with_config.assert_called_once_with(tags=["middleware:summarize"])


def test_create_summarization_middleware_uses_default_when_unconfigured(monkeypatch):
    """Null summary config with no supplied run model builds the anchor from the default
    model — now with an explicit name rather than relying on create_chat_model's internal
    default, so the factory has no implicit models[0] dependency. Same resulting model."""
    app_config = _make_app_config([_make_model("default-model", supports_thinking=False)])
    app_config.summarization = SummarizationConfig(enabled=True, model_name=None)
    app_config.memory = MemoryConfig(enabled=False)

    captured: dict[str, object] = {}
    fake_model = MagicMock()
    fake_model.with_config.return_value = fake_model

    def _fake_create_chat_model(**kwargs):
        captured.update(kwargs)
        return fake_model

    monkeypatch.setattr(summarization_middleware_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(summarization_middleware_module, "DeerFlowSummarizationMiddleware", lambda **kwargs: kwargs)

    middleware = lead_agent_module._create_summarization_middleware(app_config=app_config)

    assert captured["name"] == "default-model"
    assert captured["thinking_enabled"] is False
    assert captured["app_config"] is app_config
    assert middleware["model"] is fake_model
    assert middleware["anchor_model_name"] == "default-model"


def test_create_summarization_middleware_threads_run_model_name(monkeypatch):
    """A custom agent's resolved model reaches the middleware as run_model_name (the
    model-ownership source of truth), while configured_model_name stays None for a
    null summarization config."""
    app_config = _make_app_config(
        [
            _make_model("default-model", supports_thinking=False),
            _make_model("custom-agent-model", supports_thinking=False),
        ]
    )
    app_config.summarization = SummarizationConfig(enabled=True, model_name=None)
    app_config.memory = MemoryConfig(enabled=False)

    fake_model = MagicMock()
    fake_model.with_config.return_value = fake_model
    monkeypatch.setattr(summarization_middleware_module, "create_chat_model", lambda **kwargs: fake_model)
    monkeypatch.setattr(summarization_middleware_module, "DeerFlowSummarizationMiddleware", lambda **kwargs: kwargs)

    middleware = lead_agent_module._create_summarization_middleware(app_config=app_config, run_model_name="custom-agent-model")

    assert middleware["run_model_name"] == "custom-agent-model"
    assert middleware["configured_model_name"] is None


def test_create_summarization_middleware_uses_frontend_supported_update_key(monkeypatch):
    """LangGraph update keys use the middleware class name plus hook name."""

    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])
    app_config.summarization = SummarizationConfig(enabled=True)
    app_config.memory = MemoryConfig(enabled=False)

    fake_model = MagicMock()
    fake_model.with_config.return_value = fake_model
    monkeypatch.setattr(summarization_middleware_module, "create_chat_model", lambda **kwargs: fake_model)

    middleware = lead_agent_module._create_summarization_middleware(app_config=app_config)

    assert middleware is not None
    update_key = f"{type(middleware).__name__}.before_model"
    assert update_key == "DeerFlowSummarizationMiddleware.before_model"


def test_create_summarization_middleware_threads_resolved_app_config_to_model(monkeypatch):
    fallback_app_config = _make_app_config([_make_model("fallback-model", supports_thinking=False)])
    fallback_app_config.summarization = SummarizationConfig(enabled=True, model_name="fallback-model")
    fallback_app_config.memory = MemoryConfig(enabled=False)

    from unittest.mock import MagicMock

    captured: dict[str, object] = {}
    fake_model = MagicMock()
    fake_model.with_config.return_value = fake_model

    def _fake_create_chat_model(*, name=None, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["app_config"] = app_config
        return fake_model

    monkeypatch.setattr(summarization_middleware_module, "get_app_config", lambda: fallback_app_config)
    monkeypatch.setattr(summarization_middleware_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(summarization_middleware_module, "DeerFlowSummarizationMiddleware", lambda **kwargs: kwargs)

    lead_agent_module._create_summarization_middleware()

    assert captured["app_config"] is fallback_app_config


def test_memory_middleware_uses_explicit_memory_config_without_global_read(monkeypatch):
    from deerflow.agents.middlewares import memory_middleware as memory_middleware_module
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware

    def _raise_get_memory_config():
        raise AssertionError("ambient get_memory_config() must not be used when memory_config is explicit")

    monkeypatch.setattr(memory_middleware_module, "get_memory_config", _raise_get_memory_config)

    middleware = MemoryMiddleware(memory_config=MemoryConfig(enabled=False))

    assert middleware.after_agent({"messages": []}, runtime=MagicMock(context={"thread_id": "thread-1"})) is None


def test_memory_middleware_async_path_uses_async_manager_call(monkeypatch):
    from deerflow.agents.middlewares import memory_middleware as memory_middleware_module
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware

    manager = SimpleNamespace(aadd=AsyncMock(), add=MagicMock(side_effect=AssertionError("sync add must not run")))
    monkeypatch.setattr(memory_middleware_module, "get_memory_manager", lambda: manager)
    middleware = MemoryMiddleware(memory_config=MemoryConfig(enabled=True))
    runtime = MagicMock(context={"thread_id": "thread-1", "user_id": "user-1"})

    result = asyncio.run(middleware.aafter_agent({"messages": [HumanMessage(content="hello")]}, runtime=runtime))

    assert result is None
    manager.aadd.assert_awaited_once()
    assert manager.aadd.await_args.kwargs["user_id"] == "user-1"
    manager.add.assert_not_called()


# ---------------------------------------------------------------------------
# Per-agent model settings (issue #4336)
# ---------------------------------------------------------------------------


def test_resolve_runtime_option_precedence():
    # request value wins, even when falsy
    assert lead_agent_module._resolve_runtime_option({"thinking_enabled": False}, "thinking_enabled", True, True) is False
    # agent value used when request omits the key
    assert lead_agent_module._resolve_runtime_option({}, "thinking_enabled", True, False) is True
    # default when neither request nor agent set it
    assert lead_agent_module._resolve_runtime_option({}, "thinking_enabled", None, False) is False


@pytest.mark.parametrize("explicit_effort", [False, True])
def test_ultra_mode_defaults_respect_the_custom_lead(explicit_effort):
    from app.gateway.services import merge_run_context_overrides

    config = {}
    fields = ["thinking_enabled"] if explicit_effort else ["thinking_enabled", "reasoning_effort"]
    merge_run_context_overrides(config, {"mode": "ultra", "mode_default_fields": fields, "thinking_enabled": True, "reasoning_effort": "high", "is_plan_mode": True, "subagent_enabled": True})
    cfg = lead_agent_module._get_runtime_config(config)
    resolve = lead_agent_module._resolve_runtime_option
    assert cfg["subagent_enabled"] is cfg["is_plan_mode"] is True
    assert resolve(cfg, "thinking_enabled", False, True) is False
    assert resolve(cfg, "reasoning_effort", "low", None) == ("high" if explicit_effort else "low")
    assert resolve(cfg, "thinking_enabled", None, False) is True
    assert resolve(cfg, "reasoning_effort", None, None) == "high"
    merge_run_context_overrides(config, {"thinking_enabled": False, "reasoning_effort": "high"})
    explicit = lead_agent_module._get_runtime_config(config)
    assert resolve(explicit, "thinking_enabled", True, True) is False
    assert resolve(explicit, "reasoning_effort", "low", None) == "high"


def test_web_mode_defaults_cannot_downgrade_an_explicit_configurable_value():
    from app.gateway.services import merge_run_context_overrides

    config = {"configurable": {"thinking_enabled": False}}
    merge_run_context_overrides(config, {"mode_default_fields": ["thinking_enabled"], "thinking_enabled": True})
    assert lead_agent_module._resolve_runtime_option(lead_agent_module._get_runtime_config(config), "thinking_enabled", True, True) is False


def test_switching_to_required_thinking_only_rejects_explicit_off(model_control_assembly, monkeypatch):
    from app.gateway.services import merge_run_context_overrides
    from deerflow.models.reasoning import ReasoningPolicyError

    _, _, _, model_factory = model_control_assembly
    optional = _make_model("optional", supports_thinking=True)
    required = ModelConfig(name="required", model="required", use="langchain_openai:ChatOpenAI", reasoning={"thinking": "required", "on_disable_request": "reject"})
    app_config = _make_app_config([optional, required])
    agent = AgentConfig(name="dispatcher", model="optional", thinking_enabled=False)
    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda *args, **kwargs: AgentDefinition(agent))

    def assemble(name, **reasoning):
        config = {}
        merge_run_context_overrides(config, {"agent_name": "dispatcher", "mode": "ultra", "subagent_enabled": True, "model_name": name, "model_selection_requested": name, **reasoning})
        lead_agent_module._make_lead_agent(config, app_config=app_config)
        return config["metadata"]["thinking_enabled"]

    preset = {"thinking_enabled": True, "mode_default_fields": ["thinking_enabled"]}
    assert assemble("optional", **preset) is False
    assert assemble("required", **preset) is True
    assert model_factory.call_args.kwargs["thinking_enabled"] is True
    model_factory.reset_mock()
    with pytest.raises(ReasoningPolicyError):
        assemble("required", thinking_enabled=False)
    model_factory.assert_not_called()


def _make_agent_config(**kwargs):
    from deerflow.config.agents_config import AgentConfig

    return AgentConfig(name="researcher", **kwargs)


def test_make_lead_agent_applies_agent_model_settings(monkeypatch):
    """A custom agent's model_settings flow into create_chat_model as
    model_overrides, and its thinking/reasoning defaults apply when the request
    omits them (issue #4336)."""
    app_config = _make_app_config([_make_model("agent-model", supports_thinking=True)])
    agent_config = _make_agent_config(
        model="agent-model",
        model_settings={"temperature": 0.2, "max_tokens": 12000},
        thinking_enabled=False,
        reasoning_effort="high",
    )

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda name, *, user_id=None: AgentDefinition(agent_config))
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["thinking_enabled"] = thinking_enabled
        captured["reasoning_effort"] = reasoning_effort
        captured["model_overrides"] = model_overrides
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    lead_agent_module._make_lead_agent({"context": {"agent_name": "researcher"}}, app_config=app_config)

    assert captured["model_overrides"] == {"temperature": 0.2, "max_tokens": 12000}
    assert captured["thinking_enabled"] is False  # from agent config
    assert captured["reasoning_effort"] == "high"  # from agent config


_OPENAI = {"use": "langchain_openai:ChatOpenAI", "model": "run-model"}
_ANTHROPIC = {"use": "langchain_anthropic:ChatAnthropic", "model": "claude-sonnet-4-5"}


def _assemble_with_output_cap(monkeypatch, entry, *, model_settings=None, **context):
    """Assemble the lead agent from a config file's values, with the real model factory and middleware."""
    import deerflow.tools as tools_module

    monkeypatch.setenv("OUTPUT_CAP", "65536")
    app_config = AppConfig.model_validate(
        AppConfig.resolve_env_variables(
            {
                "models": [{"name": "run-model", "api_key": "offline-placeholder", "context_window": 128_000, **entry}],
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "summarization": {"enabled": True, "trigger": {"type": "fraction", "value": 0.8}, "max_trigger_tokens": 160_000},
            }
        )
    )
    agent_config = _make_agent_config(model_settings=model_settings, thinking_enabled=False)
    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda name, *, user_id=None: AgentDefinition(agent_config))
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    graph = lead_agent_module._make_lead_agent({"context": {"agent_name": "researcher", **context}}, app_config=app_config)
    guard = next(item for item in graph["middleware"] if isinstance(item, ContextBudgetMiddleware))
    summarization = next(item for item in graph["middleware"] if isinstance(item, summarization_middleware_module.DeerFlowSummarizationMiddleware))
    return graph["model"], guard, summarization


@pytest.mark.parametrize(
    "entry, model_settings, requested, budget",
    [
        pytest.param({**_OPENAI, "max_tokens": 65_536}, None, 65_536, 62_464, id="number"),
        pytest.param({**_OPENAI, "max_tokens": "$OUTPUT_CAP"}, None, 65_536, 62_464, id="environment"),
        pytest.param({**_OPENAI, "max_completion_tokens": "65536"}, None, 65_536, 62_464, id="alias"),
        pytest.param({**_OPENAI, "max_tokens": 4_096}, {"max_tokens": 65_536}, 65_536, 62_464, id="agent-raises"),
        pytest.param({**_OPENAI, "max_tokens": 65_536}, {"max_tokens": 4_096}, 4_096, 123_904, id="agent-lowers"),
        pytest.param({**_OPENAI, "max_tokens": 4_096, "when_thinking_disabled": {"max_tokens": 65_536}}, {"max_tokens": 1_000}, 65_536, 62_464, id="thinking-template"),
        pytest.param(_OPENAI, None, None, 115_200, id="no-cap"),
        pytest.param(_ANTHROPIC, {"max_tokens": 32_000}, 32_000, 96_000, id="agent-caps-anthropic"),
        # Nobody configured the 64,000 that ChatAnthropic asks for by itself.
        pytest.param(_ANTHROPIC, None, 64_000, 115_200, id="provider-default"),
    ],
)
def test_context_budget_leaves_room_for_the_configured_output_cap(monkeypatch, entry, model_settings, requested, budget):
    """The request guard and the summarization trigger size themselves from the cap of the run's chat model."""
    model, guard, summarization = _assemble_with_output_cap(monkeypatch, entry, model_settings=model_settings)

    payload = model._get_request_payload([HumanMessage(content="hi")])
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == requested
    assert guard.input_budget(model) == budget
    assert summarization.trigger == [("fraction", 0.8), ("tokens", int(budget * 0.8))]
    if model_settings and "when_thinking_disabled" not in entry:
        assert summarization.model.max_tokens != model_settings["max_tokens"]  # the summary keeps the entry's own cap


def test_bootstrap_agent_leaves_room_for_the_configured_output_cap(monkeypatch):
    model, guard, summarization = _assemble_with_output_cap(monkeypatch, {**_OPENAI, "max_tokens": "$OUTPUT_CAP"}, is_bootstrap=True)

    assert guard.input_budget(model) == 62_464
    assert summarization.trigger == [("fraction", 0.8), ("tokens", 49_971)]


def test_request_thinking_overrides_agent_default(monkeypatch):
    """An explicit request thinking_enabled wins over the agent's default."""
    app_config = _make_app_config([_make_model("agent-model", supports_thinking=True)])
    agent_config = _make_agent_config(model="agent-model", thinking_enabled=False)

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda name, *, user_id=None: AgentDefinition(agent_config))
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["thinking_enabled"] = thinking_enabled
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    lead_agent_module._make_lead_agent(
        {"context": {"agent_name": "researcher", "thinking_enabled": True}},
        app_config=app_config,
    )

    assert captured["thinking_enabled"] is True  # request wins over agent's False


@pytest.mark.parametrize("mcp_plugins", [None, [], ["installed-plugin"]])
@pytest.mark.parametrize("allowed, enabled", [([], False), (["planner"], True)])
def test_scheduled_delegation_respects_agent_allowlist(monkeypatch, mcp_plugins, allowed, enabled):
    """A request switch cannot widen an explicit Custom Agent hard deny."""
    app_config = _make_app_config([_make_model("agent-model", supports_thinking=False)])
    agent_config = _make_agent_config(model="agent-model", allowed_subagents=allowed)
    agent_config.mcp_plugins = mcp_plugins

    import deerflow.tools as tools_module

    get_available_tools = MagicMock(return_value=[])
    monkeypatch.setattr(lead_agent_module, "load_agent_definition", lambda name, *, user_id=None: AgentDefinition(agent_config))
    monkeypatch.setattr(tools_module, "get_available_tools", get_available_tools)
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    config = {
        "context": {
            "agent_name": "researcher",
            "subagent_enabled": True,
            "non_interactive": True,
            "user_id": "owner",
        }
    }
    lead_agent_module._make_lead_agent(config, app_config=app_config)

    get_available_tools.assert_called_once_with(
        mcp_user_id="owner",
        model_name="agent-model",
        groups=None,
        mcp_plugins=mcp_plugins,
        subagent_enabled=enabled,
        include_conversation_reader=False,
        include_computer_tools=False,
        app_config=app_config,
        chat_model=ANY,
    )
    assert config["context"]["subagent_enabled"] is enabled
    assert config["configurable"]["subagent_enabled"] is enabled
    assert config["metadata"]["allowed_subagents"] == allowed
    assert config["metadata"]["mcp_plugins"] == mcp_plugins


def test_make_lead_agent_no_agent_settings_passes_none_overrides(monkeypatch):
    """Without a custom agent, model_overrides is None (no behavior change)."""
    app_config = _make_app_config([_make_model("safe-model", supports_thinking=False)])

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["model_overrides"] = model_overrides
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    lead_agent_module._make_lead_agent({"context": {"model_name": "safe-model"}}, app_config=app_config)

    assert captured["model_overrides"] is None


def test_internal_make_lead_agent_applies_the_required_thinking_contract(monkeypatch):
    """A required-thinking model (issue #5073) turns a ``thinking_enabled=False`` request
    back on and maps the generic effort through the contract *before* the factory
    runs, so the assembly metadata and the model see the same effective policy."""
    model = ModelConfig(
        name="glm-5.3-flash",
        display_name="GLM-5.3-Flash",
        description=None,
        use="langchain_openai:ChatOpenAI",
        model="glm-5.3-flash",
        supports_vision=False,
        reasoning={
            "thinking": "required",
            "dialect": "openai_extra_body",
            "effort": {"values": ["low", "high", "max"], "default": "max", "aliases": {"minimal": "low", "medium": "high"}},
        },
    )
    app_config = _make_app_config([model])

    import deerflow.tools as tools_module

    monkeypatch.setattr(lead_agent_module, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools_module, "get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda config, model_name, agent_name=None, **kwargs: [])

    captured: dict[str, object] = {}

    def _fake_create_chat_model(*, name, thinking_enabled, reasoning_effort=None, app_config=None, attach_tracing=True, model_overrides=None):
        captured["thinking_enabled"] = thinking_enabled
        captured["reasoning_effort"] = reasoning_effort
        return object()

    monkeypatch.setattr(lead_agent_module, "create_chat_model", _fake_create_chat_model)
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: kwargs)

    config: dict = {"configurable": {"model_name": "glm-5.3-flash", "thinking_enabled": False, "reasoning_effort": "minimal"}}
    lead_agent_module._make_lead_agent(config, app_config=app_config)

    assert captured == {"thinking_enabled": True, "reasoning_effort": "low"}
    assert config["metadata"]["thinking_enabled"] is True
    assert config["metadata"]["reasoning_effort"] == "low"
