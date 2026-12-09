"""Gateway catalog visibility and administrator write boundaries."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.gateway.auth_disabled import AUTH_SOURCE_SESSION
from app.gateway.routers import subagents as router
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.subagents_config import CustomSubagentConfig, SubagentsAppConfig
from deerflow.persistence.base import Base
from deerflow.persistence.managed_subagents.file import FileManagedSubagentStore
from deerflow.persistence.managed_subagents.model import ManagedSubagentRow
from deerflow.persistence.managed_subagents.sql import SqlManagedSubagentStore

pytestmark = pytest.mark.asyncio


def _request(role: str):
    return SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="test-user", system_role=role), auth_source=AUTH_SOURCE_SESSION))


@pytest.fixture(autouse=True)
def _environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    set_app_config(AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider")))
    store = FileManagedSubagentStore()
    monkeypatch.setattr(router, "get_managed_subagent_store", lambda *_: store)
    yield
    reset_app_config()


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
async def test_managed_subagent_writes_route_through_mutation_drain(monkeypatch, operation):
    definition = router.ManagedSubagentDefinition(
        name="planner",
        description="Plans work",
        system_prompt="Plan the work.",
    )

    class Store:
        def create(self, value):
            return value

        def get(self, name):
            assert name == "planner"
            return definition

        def update_with(self, name, transform):
            return transform(self.get(name))

        def delete(self, name):
            assert name == "planner"
            return True

    store = Store()
    calls: list[tuple[object, tuple[object, ...]]] = []

    async def drained(action, func, expected_errors=(), /, *args, **kwargs):
        calls.append((func, args))
        return func(*args, **kwargs)

    monkeypatch.setattr(router, "get_managed_subagent_store", lambda *_: store)
    monkeypatch.setattr(router, "run_drained_write", drained)

    if operation == "create":
        await router.create_managed_subagent(
            _request("admin"),
            router.ManagedSubagentCreateRequest(
                name="planner",
                description="Plans work",
                system_prompt="Plan the work.",
            ),
        )
        expected = store.create
    elif operation == "update":
        await router.update_managed_subagent(
            "planner",
            _request("admin"),
            router.ManagedSubagentUpdateRequest(enabled=False),
        )
        expected = store.update_with
    else:
        await router.delete_managed_subagent("planner", _request("admin"))
        expected = store.delete

    assert len(calls) == 1
    assert calls[0][0] == expected


async def test_create_managed_subagent_drains_started_write_across_repeated_cancellation(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class Store:
        def create(self, _definition):
            started.set()
            assert release.wait(timeout=2)

    monkeypatch.setattr(router, "get_managed_subagent_store", lambda *_: Store())

    task = asyncio.create_task(
        router.create_managed_subagent(
            _request("admin"),
            router.ManagedSubagentCreateRequest(
                name="planner",
                description="Plans work",
                system_prompt="Plan the work.",
            ),
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_admin_can_create_update_and_delete_managed_subagent():
    created = await router.create_managed_subagent(
        _request("admin"),
        router.ManagedSubagentCreateRequest(
            name="planner",
            description="Plans creative work",
            system_prompt="You are a creative planner.",
            thinking_enabled=True,
            reasoning_effort="xhigh",
        ),
    )
    assert created.source == "managed"
    assert created.system_prompt == "You are a creative planner."
    assert created.thinking_enabled is True
    assert created.reasoning_effort == "xhigh"

    updated = await router.update_managed_subagent(
        "planner",
        _request("admin"),
        router.ManagedSubagentUpdateRequest(enabled=False, thinking_enabled=False, reasoning_effort=None),
    )
    assert updated.enabled is False
    assert updated.thinking_enabled is False
    assert updated.reasoning_effort is None

    await router.delete_managed_subagent("planner", _request("admin"))
    with pytest.raises(HTTPException) as excinfo:
        await router.delete_managed_subagent("planner", _request("admin"))
    assert excinfo.value.status_code == 404


async def test_ordinary_user_can_list_but_cannot_read_prompts_or_write():
    set_app_config(
        AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            subagents=SubagentsAppConfig(
                custom_agents={
                    "config-worker": CustomSubagentConfig(
                        description="Configured worker",
                        system_prompt="Secret config prompt.",
                    )
                }
            ),
        )
    )
    await router.create_managed_subagent(
        _request("admin"),
        router.ManagedSubagentCreateRequest(
            name="writer",
            description="Writes copy",
            system_prompt="Secret worker prompt.",
        ),
    )

    catalog = await router.list_subagents(_request("user"))
    assert {item.source for item in catalog.subagents} == {
        "builtin",
        "config",
        "managed",
    }
    assert all(item.system_prompt is None for item in catalog.subagents)

    with pytest.raises(HTTPException) as excinfo:
        await router.update_managed_subagent(
            "writer",
            _request("user"),
            router.ManagedSubagentUpdateRequest(enabled=False),
        )
    assert excinfo.value.status_code == 403

    with pytest.raises(HTTPException) as excinfo:
        await router.create_managed_subagent(
            _request("user"),
            router.ManagedSubagentCreateRequest(
                name="planner",
                description="Plans work",
                system_prompt="Plan the work.",
            ),
        )
    assert excinfo.value.status_code == 403

    with pytest.raises(HTTPException) as excinfo:
        await router.delete_managed_subagent("writer", _request("user"))
    assert excinfo.value.status_code == 403


async def test_read_redaction_and_write_authorization_share_admin_fallback(monkeypatch):
    await router.create_managed_subagent(
        _request("admin"),
        router.ManagedSubagentCreateRequest(
            name="writer",
            description="Writes copy",
            system_prompt="Admin-visible worker prompt.",
        ),
    )
    request_without_middleware_user = SimpleNamespace(state=SimpleNamespace())

    async def resolve_admin(_request):
        return SimpleNamespace(id="test-admin", system_role="admin")

    monkeypatch.setattr("app.gateway.deps.get_current_user_from_request", resolve_admin)

    catalog = await router.list_subagents(request_without_middleware_user)
    writer = next(item for item in catalog.subagents if item.name == "writer")
    assert writer.system_prompt == "Admin-visible worker prompt."

    updated = await router.update_managed_subagent(
        "writer",
        request_without_middleware_user,
        router.ManagedSubagentUpdateRequest(enabled=False),
    )
    assert updated.enabled is False


async def test_builtin_name_is_rejected_at_create():
    with pytest.raises(HTTPException) as excinfo:
        await router.create_managed_subagent(
            _request("admin"),
            router.ManagedSubagentCreateRequest(
                name="general-purpose",
                description="Duplicate",
                system_prompt="Duplicate.",
            ),
        )
    assert excinfo.value.status_code == 409


async def test_config_name_is_rejected_at_create():
    set_app_config(
        AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            subagents=SubagentsAppConfig(
                custom_agents={
                    "planner": CustomSubagentConfig(
                        description="Config planner",
                        system_prompt="Config owns this name.",
                    )
                }
            ),
        )
    )

    with pytest.raises(HTTPException) as excinfo:
        await router.create_managed_subagent(
            _request("admin"),
            router.ManagedSubagentCreateRequest(
                name="planner",
                description="Duplicate",
                system_prompt="Duplicate.",
            ),
        )
    assert excinfo.value.status_code == 409


async def test_catalog_marks_config_definition_shadowed_by_builtin_as_conflict():
    set_app_config(
        AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            subagents=SubagentsAppConfig(
                custom_agents={
                    "general-purpose": CustomSubagentConfig(
                        description="Shadowed config worker",
                        system_prompt="This definition must not win.",
                    )
                }
            ),
        )
    )

    catalog = await router.list_subagents(_request("admin"))
    same_name = [item for item in catalog.subagents if item.name == "general-purpose"]

    assert [(item.source, item.conflict) for item in same_name] == [
        ("builtin", False),
        ("config", True),
    ]


@pytest.mark.parametrize("operation", ["update", "delete"])
async def test_invalid_path_name_returns_422(operation: str):
    with pytest.raises(HTTPException) as excinfo:
        if operation == "update":
            await router.update_managed_subagent(
                "../planner",
                _request("admin"),
                router.ManagedSubagentUpdateRequest(enabled=False),
            )
        else:
            await router.delete_managed_subagent("../planner", _request("admin"))
    assert excinfo.value.status_code == 422


@pytest.mark.parametrize("name", ["nul", "NUL", "Nul", "con", "prn", "aux", "com1", "lpt9"])
async def test_create_managed_subagent_rejects_windows_reserved_names(name: str):
    with pytest.raises(HTTPException) as excinfo:
        await router.create_managed_subagent(
            _request("admin"),
            router.ManagedSubagentCreateRequest(
                name=name,
                description="Reserved name",
                system_prompt="Should fail.",
            ),
        )
    assert excinfo.value.status_code == 422
    assert "reserved Windows device name" in str(excinfo.value.detail)


@pytest.mark.parametrize("name", ["nul", "con", "com1"])
async def test_delete_managed_subagent_allows_windows_reserved_names(name: str):
    with pytest.raises(HTTPException) as excinfo:
        await router.delete_managed_subagent(name, _request("admin"))
    assert excinfo.value.status_code == 404


@pytest.mark.parametrize("map_key", ["mcpServers", "mcp_servers", "both"])
async def test_managed_mcp_binding_http_transitions_and_validation(tmp_path, monkeypatch, map_key):
    from deerflow.capabilities.runtime import installation_id, selected_mcp_server_names
    from deerflow.config.extensions_config import ExtensionsConfig
    from deerflow.config.subagents_config import SubagentOverrideConfig

    path = tmp_path / "extensions_config.json"
    servers = {
        "legacy": {"enabled": "$TEST_MANAGED_MCP_ENABLED", "command": "fixture"},
        "declared": {"enabled": True, "command": "fixture", "capability": {"id": "$TEST_MCP_INSTALLATION_ID"}},
        "disabled": {"enabled": False, "command": "fixture", "capability": {"id": "disabled-id", "plugin_id": "manifest-id"}},
        "first": {"enabled": True, "command": "fixture", "capability": {"id": "ambiguous-id"}},
        "second": {"enabled": False, "command": "fixture", "capability": {"id": "ambiguous-id"}},
        "browser": {
            "type": "http",
            "url": "https://tools.example.com/mcp",
            "capability": {"id": "browser-id"},
            "user_oauth": {
                "issuer": "https://auth.example.com",
                "client_id": "deerflow",
                "redirect_uri": "https://app.example.com/api/mcp/user-oauth/callback",
            },
        },
    }
    servers["browser-off"] = {
        **servers["browser"],
        "capability": {"id": "browser-off-id"},
        "user_oauth": {**servers["browser"]["user_oauth"], "enabled": "$TEST_BROWSER_OAUTH_ENABLED"},
    }
    monkeypatch.setenv("TEST_MANAGED_MCP_ENABLED", "true")
    monkeypatch.setenv("TEST_BROWSER_OAUTH_ENABLED", "false")
    monkeypatch.setenv("TEST_MCP_INSTALLATION_ID", "ordinary-fixture-id")
    document = {map_key if map_key != "both" else "mcpServers": servers}
    if map_key == "both":
        document["mcp_servers"] = {"ignored": {"enabled": True, "command": "fixture", "capability": {"id": "ignored-id"}}}
    path.write_text(json.dumps(document), encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    set_app_config(
        AppConfig(
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            subagents=SubagentsAppConfig(agents={"planner": SubagentOverrideConfig(mcp_plugins=[])}),
        )
    )
    app = FastAPI()

    @app.middleware("http")
    async def provide_test_identity(request: Request, call_next):
        request.state.user = SimpleNamespace(id="admin", system_role=request.headers.get("x-test-role", "admin"))
        request.state.auth_source = AUTH_SOURCE_SESSION
        return await call_next(request)

    app.include_router(router.router)
    root = "/api/subagents"
    body = {"name": "planner", "description": "Planner", "system_prompt": "Plan."}
    stable_id = installation_id("legacy", {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for invalid in ("manifest-id", "legacy", "ambiguous-id", "unknown", "ignored-id"):
            response = await client.post(root, json={**body, "mcp_plugins": [invalid]})
            assert response.status_code == 422
        for selection in (["browser-id"], [stable_id, "browser-id"]):
            response = await client.post(root, json={**body, "mcp_plugins": selection})
            assert response.status_code == 422, response.text
            assert "lead agent" in response.json()["detail"]
        assert all(item["name"] != "planner" for item in (await client.get(root)).json()["subagents"])

        for fields, selection in (
            ({}, None),
            ({"mcp_plugins": None}, None),
            ({"mcp_plugins": []}, []),
            ({"mcp_plugins": ["$TEST_MCP_INSTALLATION_ID"]}, ["$TEST_MCP_INSTALLATION_ID"]),
            ({"mcp_plugins": [stable_id, stable_id]}, [stable_id, stable_id]),
            ({"mcp_plugins": [stable_id, "disabled-id"]}, [stable_id, "disabled-id"]),
        ):
            response = await client.post(root, json={**body, **fields})
            assert response.status_code == 201, response.text
            assert response.json()["mcp_plugins"] == selection
            if selection == ["$TEST_MCP_INSTALLATION_ID"]:
                assert selected_mcp_server_names(selection, ExtensionsConfig.from_file(str(path))) == {"declared"}
            if selection != [stable_id, "disabled-id"]:
                assert (await client.delete(f"{root}/planner")).status_code == 204

        for selection in (["unknown"], ["browser-id"], [stable_id, "browser-id"]):
            response = await client.put(f"{root}/planner", json={"mcp_plugins": selection})
            assert response.status_code == 422, response.text
        item = next(item for item in (await client.get(root)).json()["subagents"] if item["name"] == "planner")
        assert item["mcp_plugins"] == [stable_id, "disabled-id"]
        assert item["config_overrides"]["mcp_plugins"] == []
        assert (await client.put(f"{root}/planner", json={"mcp_plugins": []}, headers={"x-test-role": "member"})).status_code == 403

        del servers["legacy"]
        path.write_text(json.dumps(document), encoding="utf-8", newline="\n")
        for changes, expected in (
            ({"description": "Renamed"}, [stable_id, "disabled-id"]),
            ({"mcp_plugins": None}, None),
            ({"mcp_plugins": ["disabled-id", "browser-off-id"]}, ["disabled-id", "browser-off-id"]),
            ({"mcp_plugins": []}, []),
        ):
            response = await client.put(f"{root}/planner", json=changes)
            assert response.status_code == 200, response.text
            assert response.json()["mcp_plugins"] == expected


async def test_managed_binding_saves_personal_installations_for_the_request_owner(tmp_path, monkeypatch):
    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.user_config import user_mcp_config_path

    deployment = tmp_path / "extensions.json"
    deployment.write_text(json.dumps({"mcpServers": {"shared": {"command": "fixture"}}}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    for owner in ("alice", "bob"):
        path = user_mcp_config_path(owner)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {"private": {"command": "fixture"}, owner: {"command": "fixture"}}}), encoding="utf-8")

    app = FastAPI()

    @app.middleware("http")
    async def provide_test_identity(request: Request, call_next):
        request.state.user = SimpleNamespace(id=request.headers.get("x-test-owner", "alice"), system_role="admin")
        request.state.auth_source = AUTH_SOURCE_SESSION
        return await call_next(request)

    app.include_router(router.router)
    root = "/api/subagents"
    body = {"name": "planner", "description": "Planner", "system_prompt": "Plan."}
    shared_id, private_id = (installation_id(name, {}) for name in ("shared", "private"))
    selection = [shared_id, private_id, installation_id("alice", {})]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        invalid = await client.post(root, json={**body, "mcp_plugins": [installation_id("bob", {})]})
        assert invalid.status_code == 422
        created = await client.post(root, json={**body, "mcp_plugins": selection})
        assert created.status_code == 201, created.text
        assert created.json()["mcp_plugins"] == selection

        updated = await client.put(f"{root}/planner", json={"description": "Updated"}, headers={"x-test-owner": "bob"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["mcp_plugins"] == [shared_id]
        listed = await client.get(root)
        planner = next(item for item in listed.json()["subagents"] if item["name"] == "planner")
        assert planner["mcp_plugins"] == selection
        assert "mcp_personal_bindings" not in planner

        for replacement in ([private_id], [], None):
            updated = await client.put(f"{root}/planner", json={"mcp_plugins": replacement})
            assert updated.status_code == 200, updated.text
            assert updated.json()["mcp_plugins"] == replacement

        user_mcp_config_path("alice").write_text('{"mcpServers":[]}', encoding="utf-8")
        invalid = await client.put(f"{root}/planner", json={"mcp_plugins": [private_id]})
        assert invalid.status_code == 400
        unchanged = await client.put(f"{root}/planner", json={"mcp_plugins": [shared_id]})
        assert unchanged.status_code == 200, unchanged.text


async def test_managed_binding_rejects_an_ambiguous_personal_catalog_id(tmp_path, monkeypatch):
    from app.gateway.routers import capabilities, personal_mcp
    from deerflow.capabilities.runtime import installation_id, selected_mcp_server_names
    from deerflow.mcp.user_config import load_user_mcp_config, personal_server_name, user_mcp_config_path

    deployment = tmp_path / "extensions.json"
    deployment.write_text('{"mcpServers": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    legacy = {"type": "http", "url": "https://example.invalid/legacy"}
    identity = installation_id("legacy", legacy)
    declared = {"type": "http", "url": "https://example.invalid/declared", "enabled": False, "capability": {"id": identity}}
    path = user_mcp_config_path("alice")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcpServers": {"legacy": legacy, "declared": declared}}), encoding="utf-8")
    app = FastAPI()

    @app.middleware("http")
    async def provide_test_identity(request: Request, call_next):
        request.state.user = SimpleNamespace(id="alice", system_role="admin")
        request.state.auth_source = AUTH_SOURCE_SESSION
        return await call_next(request)

    for module in (router, capabilities, personal_mcp):
        app.include_router(module.router)
    root = "/api/subagents"
    body = {"name": "planner", "description": "Planner", "system_prompt": "Plan."}
    runtime_name = personal_server_name("alice", "legacy", legacy)
    runtime_alias = installation_id(runtime_name, legacy)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        catalog = await client.get("/api/capabilities/installations/mcp?scope=user")
        assert catalog.status_code == 200, catalog.text
        assert {item["name"]: (item["selectable"], item["health"]) for item in catalog.json()["items"]} == {
            "legacy": (False, "ambiguous"),
            "declared": (False, "ambiguous"),
        }
        created = await client.post(root, json={**body, "mcp_plugins": [identity]})
        assert created.status_code == 422
        assert (await client.post(root, json=body)).status_code == 201
        updated = await client.put(f"{root}/planner", json={"mcp_plugins": [identity]})
        assert updated.status_code == 422
        assert router.get_managed_subagent_store().get("planner").mcp_plugins is None
        config = load_user_mcp_config("alice")
        assert selected_mcp_server_names([identity], config, canonical_only=True) == set()
        assert selected_mcp_server_names([identity], config) == set()
        assert selected_mcp_server_names([runtime_alias], config) == {runtime_name}

        deleted = await client.delete("/api/mcp/personal/config/servers/declared")
        assert deleted.status_code == 200, deleted.text
        assert router.get_managed_subagent_store().get("planner").mcp_plugins is None
        saved = await client.put(f"{root}/planner", json={"mcp_plugins": [identity]})
        assert saved.status_code == 200, saved.text
        definition = router.get_managed_subagent_store().get("planner")
        assert definition.mcp_personal_bindings == {identity: "alice"}
        assert selected_mcp_server_names(definition.mcp_plugins, load_user_mcp_config("alice"), canonical_only=True) == {runtime_name}


@pytest.mark.parametrize("backend", ["file", "sqlite"])
@pytest.mark.parametrize("delete_first", [False, True], ids=["partial-update", "delete"])
async def test_managed_update_reads_current_definition_under_the_write_lock(tmp_path, monkeypatch, backend, delete_first):
    if backend == "sqlite":
        store = SqlManagedSubagentStore(f"sqlite:///{tmp_path}/managed.db")
        engine = store._Session.kw["bind"]
        Base.metadata.create_all(engine, tables=[ManagedSubagentRow.__table__])
        monkeypatch.setattr(router, "get_managed_subagent_store", lambda *_: store)
    else:
        store = router.get_managed_subagent_store()

    request = _request("admin")
    await router.create_managed_subagent(request, router.ManagedSubagentCreateRequest(name="planner", description="Original", system_prompt="Plan."))
    reached_write = asyncio.Event()
    release_write = asyncio.Event()
    drained = router.run_drained_write

    async def pause_first_write(action, func, expected_errors=(), /, *args, **kwargs):
        if asyncio.current_task() is pending:
            assert action == "Update managed subagent"
            reached_write.set()
            await release_write.wait()
        return await drained(action, func, expected_errors, *args, **kwargs)

    monkeypatch.setattr(router, "run_drained_write", pause_first_write)
    pending = asyncio.create_task(router.update_managed_subagent("planner", request, router.ManagedSubagentUpdateRequest(description="Updated")))
    try:
        await asyncio.wait_for(reached_write.wait(), timeout=5)
        if delete_first:
            await router.delete_managed_subagent("planner", request)
        else:
            saved = await router.update_managed_subagent("planner", request, router.ManagedSubagentUpdateRequest(mcp_plugins=[]))
            assert saved.mcp_plugins == []
    finally:
        release_write.set()
        outcomes = await asyncio.gather(pending, return_exceptions=True)

    (outcome,) = outcomes
    if delete_first:
        assert isinstance(outcome, HTTPException)
        assert outcome.status_code == 404
        assert store.list() == []
    else:
        assert outcome.description == "Updated"
        assert outcome.mcp_plugins == []
        persisted = store.get("planner")
        assert persisted.description == "Updated"
        assert persisted.mcp_plugins == []
