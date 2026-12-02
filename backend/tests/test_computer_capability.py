"""Tests for Computer Use capability projection and raw cua-driver MCP warnings."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.gateway import computer_capability as cc
from app.gateway.routers import mcp as mcp_router
from deerflow.community.cua import installer as cua_installer
from deerflow.community.cua import status as cua_status
from deerflow.community.cua.mcp_detection import is_raw_cua_driver_mcp
from deerflow.config.computer_use_config import (
    ComputerLocalAppGrant,
    ComputerLocalDriverConfig,
    ComputerRemoteConfig,
    ComputerUseConfig,
)
from deerflow.config.deployment_config import DeploymentConfig
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig


@pytest.mark.parametrize(
    ("command", "args", "url", "expected"),
    [
        # Rule 1: cua-driver binary + mcp
        ("cua-driver", ["mcp"], None, True),
        ("/usr/local/bin/cua-driver", ["--verbose", "mcp"], None, True),
        ("C:\\tools\\cua-driver.exe", ["mcp"], None, True),
        ("cua-driver", ["--version"], None, False),
        # Rule 2: uvx/uv/npx/pipx/bunx + mcp + cua-driver package arg
        ("uvx", ["cua-driver", "mcp"], None, True),
        ("uv", ["tool", "run", "cua_driver", "mcp"], None, True),
        ("npx", ["-y", "@trycua/cua-driver", "mcp"], None, True),
        ("pipx", ["run", "cua-driver==0.68.0", "mcp"], None, True),
        ("bunx", ["@trycua/cua-driver@latest", "mcp"], None, True),
        ("uvx", ["cua-driver@0.68.0", "mcp"], None, True),
        ("uvx", ["other-tool", "mcp"], None, False),
        ("uvx", ["cua-driver", "status"], None, False),
        # Rule 3: python -m cua_driver ... mcp
        ("python3", ["-m", "cua_driver", "mcp"], None, True),
        ("/usr/bin/python3.12", ["-I", "-m", "cua_driver", "mcp"], None, True),
        ("python", ["-m", "cua_driver"], None, False),
        ("python", ["-m", "other_pkg", "mcp"], None, False),
        # Rule 4: cua-spacesd default port 3211 + /mcp
        (None, [], "http://localhost:3211/mcp", True),
        (None, [], "https://desktop.internal:3211/mcp/", True),
        (None, [], "http://localhost:3211/health", False),
        (None, [], "https://example.com/mcp", False),
    ],
)
def test_is_raw_cua_driver_mcp_truth_table(command, args, url, expected):
    assert is_raw_cua_driver_mcp(command=command, args=args, url=url) is expected


def test_warn_raw_cua_driver_mcp_respects_auth_disabled_and_enabled_flag(monkeypatch, caplog):
    servers = {
        "raw": SimpleNamespace(enabled=True, command="uvx", args=["cua-driver", "mcp"], url=None),
        "disabled_raw": SimpleNamespace(enabled=False, command="uvx", args=["cua-driver", "mcp"], url=None),
        "safe": SimpleNamespace(enabled=True, command="uvx", args=["mcp-server-git"], url=None),
    }

    # Single-user local mode (auth disabled) -> silent
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with caplog.at_level("WARNING"):
        assert cc.warn_raw_cua_driver_mcp(servers, source="config") == []
    assert "runs raw cua-driver" not in caplog.text

    # Multi-user mode (auth enabled) -> warns only for enabled raw entry
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    caplog.clear()
    with caplog.at_level("WARNING"):
        matched = cc.warn_raw_cua_driver_mcp(servers, source="config")
    assert matched == ["raw"]
    assert "runs raw cua-driver in a multi-user deployment" in caplog.text
    assert "disabled_raw" not in caplog.text

    # Internal exceptions are swallowed
    monkeypatch.setattr(cc, "is_raw_cua_driver_mcp", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cc.warn_raw_cua_driver_mcp(servers, source="config") == []


def test_validate_mcp_update_request_accepts_raw_cua_driver_without_premature_warning(monkeypatch, caplog):
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    request = mcp_router.McpConfigUpdateRequest.model_validate(
        {
            "mcp_servers": {
                "raw-desktop": {
                    "enabled": True,
                    "type": "stdio",
                    "command": "uvx",
                    "args": ["cua-driver", "mcp"],
                }
            }
        }
    )
    with caplog.at_level("WARNING"):
        mcp_router._validate_mcp_update_request(request, enforce_execution_policy=True)
    assert "runs raw cua-driver in a multi-user deployment" not in caplog.text


def test_mcp_router_warns_raw_cua_driver_only_after_save_and_when_enabled(tmp_path, monkeypatch, caplog):
    import json

    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    path = tmp_path / "extensions_config.json"
    path.write_text(json.dumps({"mcpServers": {}, "skills": {}}))
    monkeypatch.setattr(ExtensionsConfig, "resolve_config_path", lambda *args: path)
    monkeypatch.setattr(mcp_router, "reload_extensions_config", lambda: None)
    monkeypatch.setattr(mcp_router, "reset_mcp_tools_cache", lambda: None)

    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.user = SimpleNamespace(id="admin-1", system_role="admin")
        return await call_next(request)

    app.include_router(mcp_router.router)

    with TestClient(app) as client:
        # Failed validation (disallowed direct binary command) must NOT warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            bad_resp = client.post(
                "/api/mcp/config/servers",
                json={"mcp_servers": {"bad-raw": {"enabled": True, "type": "stdio", "command": "cua-driver", "args": ["mcp"]}}},
            )
        assert bad_resp.status_code == 400
        assert "runs raw cua-driver" not in caplog.text

        # Failed validation on PUT /api/mcp/config (code-injecting env var) must NOT warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            bad_put = client.put(
                "/api/mcp/config",
                json={
                    "mcp_servers": {
                        "bad-env": {
                            "enabled": True,
                            "type": "stdio",
                            "command": "uvx",
                            "args": ["cua-driver", "mcp"],
                            "env": {"PYTHONPATH": "/tmp/evil"},
                        }
                    }
                },
            )
        assert bad_put.status_code == 400
        assert "runs raw cua-driver" not in caplog.text

        # Creating disabled raw cua-driver server must NOT warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            disabled_resp = client.post(
                "/api/mcp/config/servers",
                json={"mcp_servers": {"raw-desktop": {"enabled": False, "type": "stdio", "command": "uvx", "args": ["cua-driver", "mcp"]}}},
            )
        assert disabled_resp.status_code == 200
        assert "runs raw cua-driver" not in caplog.text

        # PATCH enabling the previously disabled raw cua-driver server MUST warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            patch_enable = client.patch("/api/mcp/config", json={"server_name": "raw-desktop", "enabled": True})
        assert patch_enable.status_code == 200
        assert "runs raw cua-driver in a multi-user deployment" in caplog.text
        assert "raw-desktop" in caplog.text

        # PATCH disabling it must NOT warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            patch_disable = client.patch("/api/mcp/config", json={"server_name": "raw-desktop", "enabled": False})
        assert patch_disable.status_code == 200
        assert "runs raw cua-driver" not in caplog.text

        # PUT /api/mcp/config/server enabling it MUST warn; disabling must NOT warn.
        caplog.clear()
        with caplog.at_level("WARNING"):
            put_single = client.put(
                "/api/mcp/config/server",
                json={"server_name": "raw-desktop", "server": {"enabled": True, "type": "stdio", "command": "uvx", "args": ["cua-driver", "mcp"]}},
            )
        assert put_single.status_code == 200
        assert "runs raw cua-driver in a multi-user deployment" in caplog.text

        caplog.clear()
        with caplog.at_level("WARNING"):
            put_single_off = client.put(
                "/api/mcp/config/server",
                json={"server_name": "raw-desktop", "server": {"enabled": False, "type": "stdio", "command": "uvx", "args": ["cua-driver", "mcp"]}},
            )
        assert put_single_off.status_code == 200
        assert "runs raw cua-driver" not in caplog.text

        # PUT /api/mcp/config with enabled raw server warns after save.
        caplog.clear()
        with caplog.at_level("WARNING"):
            put_all = client.put(
                "/api/mcp/config",
                json={"mcp_servers": {"raw-all": {"enabled": True, "type": "http", "url": "https://desktop.internal:3211/mcp"}}},
            )
        assert put_all.status_code == 200
        assert "runs raw cua-driver in a multi-user deployment" in caplog.text
        assert "raw-all" in caplog.text


def test_computer_capability_states_and_no_sdk_load_when_probe_permissions_false(monkeypatch):
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)

    # Disabled
    disabled_cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(enabled=False),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    cap_disabled = cc.computer_capability(disabled_cfg)
    assert cap_disabled.configured is False
    assert cap_disabled.available is False

    # Enabled remote, missing base_url -> configured=True, available=False
    not_ready_cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(enabled=True, backend="remote_cua"),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    cap_not_ready = cc.computer_capability(not_ready_cfg)
    assert cap_not_ready.configured is True
    assert cap_not_ready.available is False
    assert cap_not_ready.reason is not None

    # Enabled remote, ready
    ready_cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="remote_cua",
            remote=ComputerRemoteConfig(base_url="https://desktop.internal:3211"),
        ),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    cap_ready = cc.computer_capability(ready_cfg)
    assert cap_ready == cc.ComputerCapability(configured=True, available=True, reason=None)

    # Driver installed, local_driver.apps empty -> installed=True, ready=False, load_cua_driver_sdk never called
    monkeypatch.setattr(
        cua_status,
        "installed_driver",
        lambda: cua_installer.InstalledDriver(version="0.68.0", site_dir=Path("/tmp/fake"), sha256="a" * 64),
    )

    def _boom():
        raise AssertionError("load_cua_driver_sdk must not be called when probe_permissions=False")

    monkeypatch.setattr(cua_status, "load_cua_driver_sdk", _boom)
    local_no_apps_cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="local_cua_driver",
            local_driver=ComputerLocalDriverConfig(apps=[]),
        ),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    status = cua_status.computer_setup_status(local_no_apps_cfg, probe_permissions=False)
    assert status.installed is True
    assert status.ready is False
    assert any(b.code == "LOCAL_APPS_NOT_CONFIGURED" for b in status.blockers)

    # With an app grant configured, local becomes ready too
    local_ready_cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="local_cua_driver",
            local_driver=ComputerLocalDriverConfig(apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]),
        ),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    status_ready = cua_status.computer_setup_status(local_ready_cfg, probe_permissions=False)
    assert status_ready.installed is True
    assert status_ready.ready is True


def test_local_driver_not_installed_blocker_wording_matches_phase1(monkeypatch):
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setattr(cua_status, "installed_driver", lambda: None)

    cfg = SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="local_cua_driver",
            local_driver=ComputerLocalDriverConfig(apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]),
        ),
        hitl_approval=HitlApprovalConfig(enabled=True, always_ask_tools=["computer_session_start"]),
        deployment=DeploymentConfig(),
    )
    blockers = cua_status.readiness_blockers(cfg)
    missing = next(b for b in blockers if b.code == "LOCAL_DRIVER_NOT_INSTALLED")
    assert "Capability Center" not in missing.message
    assert "computer_install" in missing.message
    assert "/api/capabilities/installations" in missing.message
