"""Gateway catalog visibility and administrator write boundaries."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.gateway.routers import subagents as router
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.subagents_config import CustomSubagentConfig, SubagentsAppConfig
from deerflow.persistence.managed_subagents.file import FileManagedSubagentStore

pytestmark = pytest.mark.asyncio


def _request(role: str):
    return SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(system_role=role)))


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

        def update_with(self, name, change):
            return change(self.get(name))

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


async def test_read_redaction_and_write_authorization_share_admin_fallback(monkeypatch, tmp_path):
    router.get_app_config().subagents.independent_mcp_enabled = True
    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.user_config import user_mcp_config_path

    catalog = tmp_path / "extensions.json"
    catalog.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(catalog))
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"report":{"command":"unused"}}}', encoding="utf-8")
    key = installation_id("report", {})
    request_without_middleware_user = SimpleNamespace(state=SimpleNamespace())

    async def resolve_admin(_request):
        return SimpleNamespace(id="alice", system_role="admin")

    monkeypatch.setattr("app.gateway.deps.get_current_user_from_request", resolve_admin)
    created = await router.create_managed_subagent(
        request_without_middleware_user,
        router.ManagedSubagentCreateRequest(
            name="writer",
            description="Writes copy",
            system_prompt="Admin-visible worker prompt.",
            mcp_plugins=[key],
        ),
    )
    assert created.mcp_plugins == [key]
    catalog = await router.list_subagents(request_without_middleware_user)
    writer = next(item for item in catalog.subagents if item.name == "writer")
    assert writer.mcp_plugins == [key]
    assert writer.system_prompt == "Admin-visible worker prompt."

    updated = await router.update_managed_subagent(
        "writer",
        request_without_middleware_user,
        router.ManagedSubagentUpdateRequest(enabled=False),
    )
    assert updated.enabled is False
    assert updated.mcp_plugins == [key]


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
    assert isinstance(excinfo.value.detail, list) and excinfo.value.detail[0]["loc"] == ["name"]
    assert "../planner" not in str(excinfo.value.detail)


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


async def test_independent_mcp_is_opt_in_and_rollback_keeps_stored_selection():
    app = router.get_app_config()
    assert app.subagents.independent_mcp_enabled is False
    admin = _request("admin")
    create = router.ManagedSubagentCreateRequest(name="reader", description="Read", system_prompt="Read", mcp_plugins=[])
    with pytest.raises(HTTPException) as disabled:
        await router.create_managed_subagent(admin, create)
    assert disabled.value.status_code == 422
    assert "independent_mcp_enabled" in str(disabled.value.detail)
    await router.create_managed_subagent(admin, create.model_copy(update={"mcp_plugins": None}))
    update = router.ManagedSubagentUpdateRequest
    with pytest.raises(HTTPException) as disabled:
        await router.update_managed_subagent("reader", admin, update(mcp_plugins=["private-input"]))
    assert disabled.value.status_code == 422
    assert "private-input" not in str(disabled.value.detail)
    app.subagents.independent_mcp_enabled = True
    saved = await router.update_managed_subagent("reader", admin, update(mcp_plugins=[]))
    assert saved.mcp_plugins == [] and not saved.mcp_plugins_hidden
    app.subagents.independent_mcp_enabled = False
    assert (await router.update_managed_subagent("reader", admin, update(description="Edited"))).mcp_plugins == []
    assert (await router.update_managed_subagent("reader", admin, update(mcp_plugins=None))).mcp_plugins is None


async def test_managed_mcp_crud_and_validation(tmp_path, monkeypatch):
    router.get_app_config().subagents.independent_mcp_enabled = True
    import json

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    path = tmp_path / "extensions.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    servers = {name: {"command": "unused", "enabled": name != "disabled", "capability": {"id": identity}} for name, identity in (("one", "A"), ("two", "B"), ("disabled", "D"), ("three", "C"), ("four", "C"))}
    monkeypatch.setenv("EXAMPLE_INSTALLATION", "runtime-only")
    servers["literal"] = {"command": "unused", "capability": {"id": "$EXAMPLE_INSTALLATION"}}
    servers["browser"] = {
        "type": "http",
        "url": "https://monitor.example/mcp",
        "enabled": True,
        "capability": {"id": "web"},
        "user_oauth": {"client_id": "monitor", "issuer": "https://login.example", "redirect_uri": "https://example.com/api/mcp/user-oauth/callback", "scope": "logs:read"},
    }
    servers["padded"] = {"command": "unused", "capability": {"id": " Reports "}}
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="\n")
    app = FastAPI()
    app.include_router(router.router)

    @app.middleware("http")
    async def admin(request, call_next):
        request.state.user = SimpleNamespace(id="alice", system_role="admin")
        return await call_next(request)

    body = {"name": "reader", "description": "Read", "system_prompt": "Read", "mcp_plugins": ["A"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/subagents/") as client:
        assert (await client.put("reader", json={"mcp_plugins": ["missing"]})).status_code == 404
        for invalid in (["web"], ["runtime-only"], ["one"], ["C"], ["D"], ["missing"], ["A", "A"], [" "], [1], "A"):
            assert (await client.post("", json={**body, "mcp_plugins": invalid}, follow_redirects=True)).status_code == 422
        response = await client.post("", json=body, follow_redirects=True)
        assert response.status_code == 201
        assert response.json()["mcp_plugins"] == ["A"]
        assert (await client.put("reader", json={"mcp_plugins": ["missing"]})).status_code == 422
        assert (await client.get("reader")).status_code == 405
        for changes in (
            {"max_turns": 0, "timeout_seconds": 0},
            {"max_turns": None, "timeout_seconds": None, "system_prompt": " "},
            {"model": "private-input"},
            {"mcp_plugins": ["private-input"]},
            {"mcp_plugins": ["private-input", "private-input"]},
            {"skills": [" "]},
        ):
            response = await client.put("reader", json=changes)
            assert response.status_code == 422
            detail = response.json()["detail"]
            assert "private-input" not in response.text
            assert {error["loc"][-1] for error in detail} == set(changes)
            assert all(set(error) == {"loc", "type", "msg"} for error in detail)
        assert FileManagedSubagentStore().get("reader").mcp_plugins == ["A"]
        for changes, expected in [
            ({"description": "New"}, ["A"]),
            ({"mcp_plugins": ["$EXAMPLE_INSTALLATION"]}, ["$EXAMPLE_INSTALLATION"]),
            ({"mcp_plugins": [" Reports "]}, [" Reports "]),
            ({"mcp_plugins": []}, []),
            ({"mcp_plugins": ["B"]}, ["B"]),
            ({"mcp_plugins": None}, None),
        ]:
            response = await client.put("reader", json=changes)
            assert response.status_code == 200
            assert response.json()["mcp_plugins"] == expected
            catalog = (await client.get("", follow_redirects=True)).json()["subagents"]
            assert next(item for item in catalog if item["name"] == "reader")["mcp_plugins"] == expected


async def test_managed_personal_installation_is_owner_bound_and_redacted(tmp_path, monkeypatch):
    router.get_app_config().subagents.independent_mcp_enabled = True
    import json

    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path

    path = tmp_path / "extensions.json"
    path.write_text('{"mcpServers": {}}', encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    personal = user_mcp_config_path("alice")
    personal.parent.mkdir(parents=True)
    personal.write_text(json.dumps({"mcpServers": {"my-service": {"command": "unused", "env": {"TEST": "private-value"}}}}), encoding="utf-8", newline="\n")
    key = installation_id("my-service", {})
    alice = _request("admin")
    alice.state.user.id = "alice"
    peer = _request("member")
    peer.state.user.id = "bob"
    body = router.ManagedSubagentCreateRequest(name="reader", description="Read", system_prompt="Read", mcp_plugins=[key])
    runtime_name = personal_server_name("alice", "my-service", json.loads(personal.read_text(encoding="utf-8"))["mcpServers"]["my-service"])
    alias = installation_id(runtime_name, {})
    for invalid in ([alias], [key, alias]):
        with pytest.raises(HTTPException) as error:
            await router.create_managed_subagent(alice, body.model_copy(update={"mcp_plugins": invalid}))
        assert error.value.status_code == 422
    assert (await router.create_managed_subagent(alice, body)).mcp_plugins == [key]
    listed = await router.list_subagents(peer)
    assert next(item for item in listed.subagents if item.name == "reader").mcp_plugins == []
    assert not any(item.mcp_plugins_hidden for item in listed.subagents)
    assert key not in listed.model_dump_json()
    assert "alice" not in listed.model_dump_json()
    bob = _request("admin")
    bob.state.user.id = "bob"
    update = router.ManagedSubagentUpdateRequest
    visible = next(item for item in (await router.list_subagents(bob)).subagents if item.name == "reader")
    assert visible.mcp_plugins == [] and visible.mcp_plugins_hidden
    assert key not in visible.model_dump_json()
    for selection in (visible.mcp_plugins, None, [key]):
        with pytest.raises(HTTPException) as conflict:
            await router.update_managed_subagent("reader", bob, update(mcp_plugins=selection, description="Rejected"))
        assert conflict.value.status_code == 409
        assert key not in str(conflict.value.detail)
    assert FileManagedSubagentStore().get("reader").description == "Read"
    path.write_text(json.dumps({"mcpServers": {"shared": {"command": "unused", "capability": {"id": "public"}}}}), encoding="utf-8")
    await router.update_managed_subagent("reader", alice, update(mcp_plugins=["public", key]))
    mixed = next(item for item in (await router.list_subagents(bob)).subagents if item.name == "reader")
    assert mixed.mcp_plugins == ["public"] and mixed.mcp_plugins_hidden
    with pytest.raises(HTTPException) as conflict:
        await router.update_managed_subagent("reader", bob, update(mcp_plugins=mixed.mcp_plugins))
    assert conflict.value.status_code == 409
    assert FileManagedSubagentStore().get("reader").mcp_plugins == ["public", key]
    await router.update_managed_subagent("reader", alice, update(mcp_plugins=[key]))
    personal.unlink()
    await asyncio.gather(
        router.update_managed_subagent("reader", bob, update(description="Bob")),
        router.update_managed_subagent("reader", alice, update(max_turns=17)),
    )
    saved = FileManagedSubagentStore().get("reader")
    assert (saved.description, saved.max_turns, saved.mcp_personal_owners) == ("Bob", 17, {key: "alice"})
    personal.write_text(json.dumps({"mcpServers": {"my-service": {"command": "unused"}}}), encoding="utf-8")
    assert (await router.update_managed_subagent("reader", alice, router.ManagedSubagentUpdateRequest(description="Updated"))).mcp_plugins == [key]
    stored = FileManagedSubagentStore().get("reader")
    assert "private-value" not in stored.model_dump_json()
    assert stored.mcp_personal_owners == {key: "alice"}
    path.write_text(json.dumps({"mcpServers": {"same": {"command": "unused", "capability": {"id": key}}}}), encoding="utf-8", newline="\n")
    with pytest.raises(HTTPException) as error:
        await router.update_managed_subagent("reader", alice, router.ManagedSubagentUpdateRequest(mcp_plugins=[key]))
    assert error.value.status_code == 422
    await router.update_managed_subagent("reader", alice, router.ManagedSubagentUpdateRequest(mcp_plugins=None))
    assert FileManagedSubagentStore().get("reader").mcp_personal_owners == {}


async def test_managed_get_resolves_sqlite_off_the_event_loop(tmp_path, monkeypatch):
    from pathlib import Path

    from deerflow.config.database_config import DatabaseConfig
    from deerflow.persistence.base import Base
    from deerflow.persistence.managed_subagents import ManagedSubagentRow, make_managed_subagent_store

    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "agent_storage": {"backend": "db"},
            "database": DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path)),
        }
    )
    config.subagents.independent_mcp_enabled = True
    store = make_managed_subagent_store(config)
    engine = store._Session.kw["bind"]
    Base.metadata.create_all(engine, tables=[ManagedSubagentRow.__table__])
    store.create(router.ManagedSubagentDefinition(name="reader", description="Read", system_prompt="Read", mcp_plugins=[]))
    set_app_config(config)
    monkeypatch.setattr(router, "get_managed_subagent_store", make_managed_subagent_store)
    main = threading.get_ident()
    resolutions = []
    resolve = Path.resolve

    def tracked_resolve(path, *args, **kwargs):
        if path == tmp_path:
            resolutions.append(threading.get_ident())
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", tracked_resolve)
    try:
        catalog = await router.list_subagents(_request("admin"))
        definition = next(item for item in catalog.subagents if item.name == "reader")
        assert definition.mcp_plugins == []
        assert resolutions and main not in resolutions

        # Loading a catalog may block on another filesystem. A concurrent
        # writer must still be able to commit before the PUT checks ownership.
        loading, release = threading.Event(), threading.Event()

        def load(owner):
            loading.set()
            assert release.wait(timeout=10)
            return SimpleNamespace(installations={"shared": ("deployment", "reports")})

        monkeypatch.setattr(router.McpCatalog, "load", load)
        bob = _request("admin")
        bob.state.user.id = "bob"
        update = asyncio.create_task(router.update_managed_subagent("reader", bob, router.ManagedSubagentUpdateRequest(mcp_plugins=["shared"])))
        try:
            assert await asyncio.to_thread(loading.wait, 5)
            alice = router.ManagedSubagentDefinition(name="reader", description="Alice", system_prompt="Read", mcp_plugins=["private"], mcp_personal_owners={"private": "alice"})
            await asyncio.to_thread(store.update, alice)
        finally:
            release.set()
            with pytest.raises(HTTPException) as conflict:
                await update
        assert conflict.value.status_code == 409
        assert store.get("reader") == alice
    finally:
        engine.dispose()
