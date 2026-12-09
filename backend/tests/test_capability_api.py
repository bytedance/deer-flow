"""Exercise catalog installation through HTTP and the existing on-disk MCP store."""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.gateway import capabilities
from app.gateway.deps import get_config
from app.gateway.routers import capabilities as router
from app.gateway.routers import mcp
from deerflow.config.extensions_config import ExtensionsConfig


@pytest.fixture
def capability_client(tmp_path, monkeypatch):
    path = tmp_path / "extensions_config.json"
    path.write_text(json.dumps({"mcpServers": {"legacy": {"enabled": True, "type": "http", "url": "https://private.example/mcp", "headers": {"Authorization": "Bearer private-secret"}, "capability": {"plugin_id": 42}}}, "skills": {}}))
    monkeypatch.setattr(ExtensionsConfig, "resolve_config_path", lambda *args: path)
    monkeypatch.setattr(mcp, "reload_extensions_config", lambda: None)
    monkeypatch.setattr(mcp, "reset_mcp_tools_cache", lambda: None)
    app = FastAPI()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.user = SimpleNamespace(system_role=request.headers.get("test-role", "admin"))
        return await call_next(request)

    app.include_router(router.router)
    app.include_router(mcp.router)
    with TestClient(app) as client:
        yield client, path


def test_discovery_never_exposes_connection_secrets_and_tolerates_legacy_extras(capability_client):
    client, _ = capability_client
    result = client.get("/api/capabilities/installations/mcp", headers={"test-role": "user"})
    assert result.status_code == 200
    assert result.json()["can_manage"] is False
    item = result.json()["items"][0]
    assert item["id"] and item["plugin_id"] is None
    assert item["auth_status"] == "configured" and item["health"] == "unknown"
    for excluded in ("private-secret", "private.example", "Authorization", "headers"):
        assert excluded not in result.text


def test_catalog_install_edit_disable_delete_preserves_existing_store_and_identity(capability_client):
    client, path = capability_client
    body = {"plugin_id": "github", "name": "team-code", "configuration": {"enabled": True, "type": "http", "url": "https://example.test/mcp", "headers": {"Authorization": "Bearer team-secret"}}}
    response = client.post("/api/capabilities/installations", json=body)
    assert response.status_code == 200, response.text
    installed = next(item for item in response.json()["items"] if item["name"] == "team-code")
    identity = installed["id"]
    assert installed["plugin_id"] == "github"
    raw = json.loads(path.read_text())
    assert raw["mcpServers"]["legacy"]["headers"]["Authorization"] == "Bearer private-secret"
    assert raw["mcpServers"]["team-code"]["headers"]["Authorization"] == "Bearer team-secret"
    # Old clients do not know about capability metadata; editing must retain identity.
    result = client.put("/api/mcp/config/server", json={"server_name": "team-code", "server": {"enabled": False, "type": "http", "url": "https://example.test/new", "headers": {"Authorization": "***"}}})
    assert result.status_code == 200, result.text
    saved = json.loads(path.read_text())["mcpServers"]["team-code"]
    assert saved["capability"]["id"] == identity
    assert saved["capability"]["plugin_id"] == "github"
    assert saved["headers"]["Authorization"] == "Bearer team-secret"
    assert saved["enabled"] is False
    duplicate = client.post("/api/capabilities/installations", json=body)
    assert duplicate.status_code == 409
    assert client.delete("/api/mcp/config/servers/team-code").status_code == 200
    assert set(json.loads(path.read_text())["mcpServers"]) == {"legacy"}
    recreated = client.post("/api/capabilities/installations", json=body)
    replacement = next(item for item in recreated.json()["items"] if item["name"] == "team-code")
    assert replacement["id"] != identity


def test_only_admin_may_install_and_bad_configuration_is_422(capability_client):
    client, path = capability_client
    before = path.read_bytes()
    payload = {"plugin_id": "github", "name": "new", "configuration": {"headers": "invalid-secret"}}
    assert client.post("/api/capabilities/installations", json=payload, headers={"test-role": "user"}).status_code == 403
    invalid = client.post("/api/capabilities/installations", json=payload)
    assert invalid.status_code == 422
    assert "invalid-secret" not in invalid.text
    assert path.read_bytes() == before


def test_adapter_failure_is_isolated_and_lark_configured_is_not_verified(capability_client, monkeypatch):
    client, _ = capability_client
    monkeypatch.setattr(capabilities, "get_lark_integration_status", lambda *args: SimpleNamespace(installed=True, manifest_version="1", auth=SimpleNamespace(status="authenticated", verified=False)))
    assert client.get("/api/capabilities/installations/lark").json()["items"][0]["auth_status"] == "configured"
    assert client.get("/api/capabilities/installations/unknown").status_code == 422
    assert client.get("/api/capabilities/catalog").status_code == 200
    assert client.get("/api/capabilities/installations/mcp").status_code == 200


def test_computer_use_adapter_list_and_install_guards(monkeypatch):
    from deerflow.computer.policy import ComputerBlocker
    from deerflow.config.computer_use_config import ComputerLocalDriverConfig, ComputerUseConfig

    current_config = SimpleNamespace(computer_use=ComputerUseConfig(enabled=False))
    app = FastAPI()
    app.dependency_overrides[get_config] = lambda: current_config

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.user = SimpleNamespace(id="admin-1", system_role=request.headers.get("test-role", "admin"))
        return await call_next(request)

    app.include_router(router.router)

    status_obj = SimpleNamespace(
        enabled=True,
        backend="local_cua_driver",
        installed=True,
        ready=False,
        blockers=(ComputerBlocker("LOCAL_APPS_NOT_CONFIGURED", "List the applications the agent may control in computer_use.local_driver.apps."),),
        driver_version="0.68.0",
        pinned_driver_version="0.68.0",
        install_allowed=False,
        install_refusal="AGENT_INSTALL_DISABLED",
        permissions={"accessibility": None, "screen_recording": None},
    )
    status_calls: list[dict[str, object]] = []

    def fake_status(cfg, *, probe_permissions=True):
        status_calls.append({"probe_permissions": probe_permissions})
        return status_obj

    monkeypatch.setattr(capabilities, "computer_setup_status", fake_status)
    install_calls = 0

    def fake_install():
        nonlocal install_calls
        install_calls += 1
        return SimpleNamespace(version="0.68.0")

    monkeypatch.setattr(capabilities, "install_cua_driver", fake_install)

    with TestClient(app) as client:
        listed = client.get("/api/capabilities/installations/computer_use")
        assert listed.status_code == 200
        assert status_calls[-1] == {"probe_permissions": False}
        item = listed.json()["items"][0]
        assert item["id"] == "computer-use"
        assert item["plugin_id"] == "computer-use"
        assert item["adapter"] == "computer_use"
        assert item["scope"] == "user"
        assert item["installed"] is True
        assert item["enabled"] is True
        assert item["auth_status"] == "required"
        assert item["health"] == "unknown"
        assert item["description"] == "List the applications the agent may control in computer_use.local_driver.apps."
        assert item["version"] == "0.68.0"
        assert item["computer_use"] == {
            "backend": "local_cua_driver",
            "ready": False,
            "blockers": [{"code": "LOCAL_APPS_NOT_CONFIGURED", "message": "List the applications the agent may control in computer_use.local_driver.apps."}],
            "pinned_driver_version": "0.68.0",
            # The panel's install gate follows install() (config is disabled here), not the agent's install_allowed.
            "host_install_available": False,
            "host_install_refusal": "DISABLED",
            "permissions": {"accessibility": None, "screen_recording": None},
        }

        def listed_projection():
            response = client.get("/api/capabilities/installations/computer_use")
            assert response.status_code == 200
            return response.json()["items"][0]["computer_use"]

        # Single-user local mode with no driver yet: the Install button is offered.
        status_obj.installed = False
        status_obj.driver_version = None
        current_config.computer_use = ComputerUseConfig(enabled=True, backend="local_cua_driver", local_driver=ComputerLocalDriverConfig())
        monkeypatch.setattr(capabilities, "local_driver_refusal", lambda _cfg: None)
        assert (listed_projection()["host_install_available"], listed_projection()["host_install_refusal"]) == (True, None)

        # A refused deployment reports the policy code instead.
        monkeypatch.setattr(capabilities, "local_driver_refusal", lambda _cfg: ComputerBlocker("LOCAL_MULTI_USER", "refused"))
        assert (listed_projection()["host_install_available"], listed_projection()["host_install_refusal"]) == (False, "LOCAL_MULTI_USER")

        # An unsupported platform is refused before the user clicks.
        monkeypatch.setattr(capabilities, "local_driver_refusal", lambda _cfg: None)
        status_obj.blockers = (ComputerBlocker("LOCAL_UNSUPPORTED_PLATFORM", "This platform has no pinned cua-driver build."),)
        assert (listed_projection()["host_install_available"], listed_projection()["host_install_refusal"]) == (False, "LOCAL_UNSUPPORTED_PLATFORM")

        # Already installed: nothing to install and no refusal to explain.
        status_obj.installed = True
        assert (listed_projection()["host_install_available"], listed_projection()["host_install_refusal"]) == (False, None)

        # Remote runtime: nothing is installed on the Gateway host.
        current_config.computer_use = ComputerUseConfig(enabled=True, backend="remote_cua")
        assert listed_projection()["host_install_refusal"] == "BACKEND_NOT_LOCAL"
        current_config.computer_use = ComputerUseConfig(enabled=False)

        install_body = {"plugin_id": "computer-use", "name": "computer-use", "configuration": {}}

        # Non-admin gets 403
        assert client.post("/api/capabilities/installations", json=install_body, headers={"test-role": "user"}).status_code == 403

        # 409 when disabled
        resp_disabled = client.post("/api/capabilities/installations", json=install_body)
        assert resp_disabled.status_code == 409
        assert "disabled" in resp_disabled.json()["detail"].lower()

        # 409 when remote backend
        current_config.computer_use = ComputerUseConfig(enabled=True, backend="remote_cua")
        resp_remote = client.post("/api/capabilities/installations", json=install_body)
        assert resp_remote.status_code == 409
        assert "remote" in resp_remote.json()["detail"].lower()

        # 409 when local driver refused (e.g. auth not disabled / multi-user)
        current_config.computer_use = ComputerUseConfig(enabled=True, backend="local_cua_driver", local_driver=ComputerLocalDriverConfig())
        monkeypatch.setattr(capabilities, "local_driver_refusal", lambda _cfg: ComputerBlocker("LOCAL_MULTI_USER", "refused"))
        resp_refused = client.post("/api/capabilities/installations", json=install_body)
        assert resp_refused.status_code == 409
        assert install_calls == 0

        # 422 when platform is unsupported
        monkeypatch.setattr(capabilities, "local_driver_refusal", lambda _cfg: None)

        def fail_platform():
            raise capabilities.CuaInstallError("UNSUPPORTED_PLATFORM", "unsupported")

        monkeypatch.setattr(capabilities, "install_cua_driver", fail_platform)
        resp_platform = client.post("/api/capabilities/installations", json=install_body)
        assert resp_platform.status_code == 422

        # Success calls installer once
        monkeypatch.setattr(capabilities, "install_cua_driver", fake_install)
        resp_ok = client.post("/api/capabilities/installations", json=install_body)
        assert resp_ok.status_code == 200
        assert install_calls == 1


@pytest.mark.parametrize(
    "provider,credentials",
    [
        ("dingtalk", {"access_token": "robot-token", "sign_secret": "SEC-secret"}),
        ("wecom", {"webhook_key": "webhook-secret"}),
        ("hubspot", {"access_token": "private-token"}),
    ],
)
def test_business_install_uses_existing_mcp_lifecycle(capability_client, provider, credentials):
    client, path = capability_client
    payload = {"plugin_id": provider, "name": "team-" + provider, "configuration": credentials}
    assert client.post("/api/capabilities/installations", json=payload, headers={"test-role": "user"}).status_code == 403
    response = client.post("/api/capabilities/installations", json=payload)
    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 1
    installed = response.json()["items"][0]
    assert installed["adapter"] == "mcp" and installed["plugin_id"] == provider
    saved = json.loads(path.read_text())["mcpServers"][payload["name"]]
    assert saved["args"][-1] == provider
    assert set(saved["env"].values()) == set(credentials.values())
    for secret in credentials.values():
        assert secret not in response.text
        assert secret not in client.get("/api/mcp/config").text
    # Masked edits and toggles must continue to work without opening Python execution.
    masked = client.get("/api/mcp/config").json()["mcp_servers"][payload["name"]]
    masked["enabled"] = False
    assert client.put("/api/mcp/config/server", json={"server_name": payload["name"], "server": masked}).status_code == 200
    masked["enabled"] = True
    assert client.put("/api/mcp/config/server", json={"server_name": payload["name"], "server": masked}).status_code == 200
    assert client.delete("/api/mcp/config/servers/" + payload["name"]).status_code == 200
    assert set(json.loads(path.read_text())["mcpServers"]) == {"legacy"}


def test_business_config_rejects_arbitrary_execution_and_preserves_store(capability_client):
    from deerflow.capabilities.business import connection_config

    client, path = capability_client
    before = path.read_bytes()
    payload = {"plugin_id": "hubspot", "name": "bad", "configuration": {"access_token": "private-token", "command": "evil"}}
    assert client.post("/api/capabilities/installations", json=payload).status_code == 422
    definition = connection_config("hubspot", {"access_token": "private-token"})
    for change in ({"args": ["-c", "print(1)"]}, {"args": ["-I", "-m", "other.module", "hubspot"]}, {"env": {**definition["env"], "PYTHONPATH": "/tmp"}}):
        response = client.post("/api/mcp/config/servers", json={"mcp_servers": {"bad": {**definition, **change}}})
        assert response.status_code == 400
    assert path.read_bytes() == before


@pytest.mark.parametrize("configuration", [{"type": "http"}, {"type": "http", "url": ""}, {"type": "http", "url": "file:///tmp/a"}, {"type": "http", "url": "https://user:secret@example.test"}, {"type": "http", "url": "not-a-url"}])
def test_catalog_rejects_incomplete_or_unsafe_http_configuration(capability_client, configuration):
    client, path = capability_client
    before = path.read_bytes()
    response = client.post("/api/capabilities/installations", json={"plugin_id": "github", "name": "bad", "configuration": configuration})
    assert response.status_code == 422
    assert "secret" not in response.text
    assert path.read_bytes() == before


@pytest.mark.parametrize("route", ["/api/mcp/config/servers", "/api/mcp/config"])
@pytest.mark.parametrize("fallback", [False, True])
def test_mcp_writes_reject_colliding_installation_ids(capability_client, route, fallback):
    from deerflow.capabilities.runtime import installation_id

    client, path = capability_client
    raw = json.loads(path.read_text())
    identity = installation_id("legacy", {}) if fallback else "shared"
    if not fallback:
        raw["mcpServers"]["legacy"]["capability"] = {"id": identity}
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    method = client.post if route.endswith("/servers") else client.put
    candidate = {"other": {"type": "http", "url": "https://example.test", "capability": {"id": identity}}}
    if route == "/api/mcp/config":
        candidate["legacy"] = raw["mcpServers"]["legacy"]
    response = method(route, json={"mcp_servers": candidate})
    assert response.status_code == 400
    assert path.read_bytes() == before


def test_targeted_edit_enable_and_delete_handle_identity_collisions(capability_client):
    from deerflow.capabilities.runtime import installation_id

    client, path = capability_client
    raw = json.loads(path.read_text())
    raw["mcpServers"]["second"] = {"type": "http", "url": "https://example.test", "enabled": False}
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    response = client.put("/api/mcp/config/server", json={"server_name": "second", "server": {"type": "http", "url": "https://example.test", "capability": {"id": installation_id("legacy", {})}}})
    assert response.status_code == 400
    assert path.read_bytes() == before
    raw["mcpServers"]["second"]["capability"] = {"id": installation_id("legacy", {})}
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    response = client.patch("/api/mcp/config", json={"server_name": "second", "enabled": True})
    assert response.status_code == 400
    assert path.read_bytes() == before
    discovery = client.get("/api/capabilities/installations/mcp").json()["items"]
    assert len({item["id"] for item in discovery}) == 2
    assert all(item["selectable"] is False for item in discovery)
    assert client.delete("/api/mcp/config/servers/second").status_code == 200
    assert client.get("/api/capabilities/installations/mcp").json()["items"][0]["selectable"] is True


@pytest.mark.parametrize("provider", ["dingtalk", "wecom", "hubspot"])
def test_stale_bundled_interpreter_can_be_repaired_without_reinstall(capability_client, provider):
    import sys

    from deerflow.capabilities.business import CREDENTIALS, connection_config

    client, path = capability_client
    configuration = connection_config(provider, {field: "private-token" for field in CREDENTIALS[provider]})
    configuration.update(command="/removed/venv/bin/python", enabled=False, capability={"id": "keep-agent-selection", "plugin_id": provider, "version": "2"})
    raw = json.loads(path.read_text())
    raw["mcpServers"]["team"] = configuration
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    response = client.patch("/api/mcp/config", json={"server_name": "team", "enabled": True})
    assert response.status_code == 400
    assert "different Python interpreter" in response.json()["detail"]
    assert sys.executable in response.json()["detail"]
    assert "private-token" not in response.text
    assert path.read_bytes() == before
    masked = client.get("/api/mcp/config").json()["mcp_servers"]["team"]
    assert set(masked["env"].values()) == {"***"}
    masked.update(command=sys.executable, enabled=True)
    response = client.put("/api/mcp/config/server", json={"server_name": "team", "server": masked})
    assert response.status_code == 200
    repaired = json.loads(path.read_text())["mcpServers"]["team"]
    assert repaired["capability"] == configuration["capability"]
    assert repaired["env"] == configuration["env"]
    assert repaired["command"] == sys.executable
    assert client.patch("/api/mcp/config", json={"server_name": "team", "enabled": True}).status_code == 200


def test_delete_recovers_multiple_legacy_identity_collisions(capability_client):
    from deerflow.capabilities.runtime import installation_id

    client, path = capability_client
    raw = json.loads(path.read_text())
    raw["mcpServers"].update(
        {
            "legacy-peer": {"type": "http", "url": "https://example.test", "capability": {"id": installation_id("legacy", {})}},
            "pair-two-a": {"type": "http", "url": "https://example.test", "capability": {"id": "pair-two"}},
            "pair-two-b": {"type": "http", "url": "https://example.test", "capability": {"id": "pair-two"}, "enabled": False},
            "unrelated": {"type": "http", "url": "https://example.test"},
        }
    )
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    assert client.delete("/api/mcp/config/servers/legacy-peer", headers={"test-role": "user"}).status_code == 403
    assert path.read_bytes() == before
    for removed in ["unrelated", "legacy-peer", "pair-two-b"]:
        before_raw = json.loads(path.read_text())
        assert client.delete(f"/api/mcp/config/servers/{removed}").status_code == 200
        del before_raw["mcpServers"][removed]
        written = json.loads(path.read_text())
        assert written["mcpServers"] == before_raw["mcpServers"]
        assert written.get("skills") == before_raw.get("skills")
        # The controlled writer commits the shared lifecycle ledger in the same write; every
        # server here is HTTP, so there are no stdio entries and it stays empty.
        assert written.get("mcpLifecycle") == {"version": 1, "servers": {}}
        items = client.get("/api/capabilities/installations/mcp").json()["items"]
        ambiguous = [item for item in items if not item["selectable"]]
        assert len(ambiguous) == {"unrelated": 4, "legacy-peer": 2, "pair-two-b": 0}[removed]
    assert client.patch("/api/mcp/config", json={"server_name": "legacy", "enabled": False}).status_code == 200
    assert client.post("/api/mcp/config/servers", json={"mcp_servers": {"recovered": {"type": "http", "url": "https://example.test"}}}).status_code == 200
