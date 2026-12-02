"""Tests for CuaLocalDriverBackend safety gates, file locking, manifest, and SDK lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.local_backend import CuaLocalDriverBackend
from deerflow.computer.backend import ObserveRequest
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.config import paths as paths_module
from deerflow.config.computer_use_config import ComputerLocalAppGrant, ComputerLocalDriverConfig, ComputerUseConfig
from deerflow.config.deployment_config import DeploymentConfig
from deerflow.config.paths import Paths


def _make_fake_sdk(*, fail_start: bool = False, tools: list[str] | None = None):
    events: list[str] = []
    captured_options: list[dict] = []

    class DriverError(Exception):
        class Tool(Exception):
            def __init__(self, error_code: str) -> None:
                self.error_code = error_code
                super().__init__(error_code)

    class EmbeddedDriverError(Exception):
        pass

    class EmbeddedPermissionMode:
        STANDARD = "standard"
        BOUNDED = "bounded"
        UNRESTRICTED = "unrestricted"

    class EmbeddedEnvironmentVariable:
        def __init__(self, *, name: str, value: str) -> None:
            self.name = name
            self.value = value

    class EmbeddedDriverHostOptions:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            captured_options.append(kwargs)

    class FakeDriver:
        async def list_tools_json(self) -> str:
            names = list(REQUIRED_DRIVER_TOOLS) if tools is None else tools
            return json.dumps([{"name": n} for n in names])

        async def call_tool(self, tool: str, args_json: str):
            events.append(f"call:{tool}")
            return SimpleNamespace(
                text="",
                images=[],
                structured_json=json.dumps({"windows": []}),
                is_error=False,
                error_code=None,
            )

        async def shutdown(self) -> None:
            events.append("driver.shutdown")

    class FakeHost:
        @classmethod
        def with_options(cls, options: EmbeddedDriverHostOptions):
            events.append("host.with_options")
            return cls()

        async def start(self):
            events.append("host.start")
            if fail_start:
                raise EmbeddedDriverError("failed to boot")
            return SimpleNamespace(socket_path="/tmp/fake-cua.sock")

        async def stop(self) -> None:
            events.append("host.stop")

    class CuaDriver:
        @staticmethod
        def connect(socket_path: str):
            events.append(f"driver.connect:{socket_path}")
            return FakeDriver()

    mod = ModuleType("cua_driver")
    mod.DriverError = DriverError  # type: ignore[attr-defined]
    mod.EmbeddedDriverError = EmbeddedDriverError  # type: ignore[attr-defined]
    mod.EmbeddedPermissionMode = EmbeddedPermissionMode  # type: ignore[attr-defined]
    mod.EmbeddedEnvironmentVariable = EmbeddedEnvironmentVariable  # type: ignore[attr-defined]
    mod.EmbeddedDriverHostOptions = EmbeddedDriverHostOptions  # type: ignore[attr-defined]
    mod.EmbeddedCuaDriverHost = FakeHost  # type: ignore[attr-defined]
    mod.CuaDriver = CuaDriver  # type: ignore[attr-defined]
    mod.get_binary_path = lambda: "/managed/cua-driver"  # type: ignore[attr-defined]
    return mod, events, captured_options


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    monkeypatch.delenv("CUA_DRIVER_PERMISSION_MODE", raising=False)
    monkeypatch.delenv("CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS", raising=False)
    monkeypatch.setattr(paths_module, "_paths", Paths(tmp_path / "home"))
    yield


def _local_config(*, multi_instance: bool = False):
    return SimpleNamespace(
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="local_cua_driver",
            local_driver=ComputerLocalDriverConfig(
                apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
            ),
        ),
        deployment=DeploymentConfig(multi_instance=multi_instance),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_updates",
    [
        {"DEER_FLOW_ENV": "production"},
        {"DEER_FLOW_AUTH_DISABLED": "0"},
        {"GATEWAY_WORKERS": "2"},
        {"CUA_DRIVER_PERMISSION_MODE": "unrestricted"},
        {"CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS": "1"},
    ],
)
async def test_local_backend_refused_in_disallowed_deployments_without_loading_sdk(
    monkeypatch: pytest.MonkeyPatch,
    env_updates: dict[str, str],
):
    for key, val in env_updates.items():
        monkeypatch.setenv(key, val)
    sdk_loaded = False

    def _loader():
        nonlocal sdk_loaded
        sdk_loaded = True
        raise AssertionError("SDK must not be loaded when refused")

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-refused",
        ttl_seconds=900,
        idle_timeout_seconds=600,
        sdk_loader=_loader,
    )
    assert backend.capabilities.human_input is False
    assert backend.capabilities.stream is False

    with pytest.raises(ComputerError) as exc_info:
        await backend.open()
    assert exc_info.value.code is ComputerErrorCode.LOCAL_BACKEND_REFUSED
    assert sdk_loaded is False


@pytest.mark.asyncio
async def test_local_backend_raises_driver_not_installed_when_loader_fails():
    def _missing():
        raise ComputerError(ComputerErrorCode.DRIVER_NOT_INSTALLED)

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-missing",
        ttl_seconds=900,
        idle_timeout_seconds=600,
        sdk_loader=_missing,
    )
    with pytest.raises(ComputerError) as exc_info:
        await backend.open()
    assert exc_info.value.code is ComputerErrorCode.DRIVER_NOT_INSTALLED


@pytest.mark.asyncio
async def test_local_backend_manifest_options_lock_exclusivity_viewer_rejection_and_close_order():
    sdk, events, captured_options = _make_fake_sdk()
    apps = [
        ComputerLocalAppGrant(bundle_id="com.apple.TextEdit"),
        ComputerLocalAppGrant(executable="/usr/bin/gnome-calculator"),
    ]
    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=apps,
        lease_id="lease-one",
        ttl_seconds=905,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await b1.open()

    # Verify manifest content matches A9 schema exactly
    manifest_path = b1._manifest_path
    assert manifest_path is not None and manifest_path.is_file()
    loaded_manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert loaded_manifest == {
        "version": 3,
        "expires_after": "16m",
        "idle_timeout": "10m",
        "allow": {"tools": ["list_windows", "get_window_state", "click", "type_text", "press_key", "scroll", "drag"]},
        "resources": {
            "apps": [
                {"bundle_id": "com.apple.TextEdit", "launch": False, "windows": "all"},
                {"executable": "/usr/bin/gnome-calculator", "launch": False, "windows": "all"},
            ],
            "desktop": {"display": False},
        },
    }

    # Verify EmbeddedDriverHostOptions kwargs
    assert len(captured_options) == 1
    opts = captured_options[0]
    assert opts["binary_path"] == "/managed/cua-driver"
    assert opts["host_bundle_id"] == "org.deerflow.gateway"
    assert opts["permission_mode"] == "bounded"
    assert opts["approve_capability_manifest"] is True
    assert opts["approve_session_policy"] is False
    assert opts["dangerously_bypass_approvals"] is False
    assert opts["shutdown_timeout_ms"] == 3000
    assert opts["environment"][0].name == "CUA_DRIVER_RS_TELEMETRY_ENABLED"
    assert opts["environment"][0].value == "false"

    # Second backend hits DESKTOP_BUSY file lock
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=apps,
        lease_id="lease-two",
        ttl_seconds=900,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    with pytest.raises(ComputerError) as exc_busy:
        await b2.open()
    assert exc_busy.value.code is ComputerErrorCode.DESKTOP_BUSY

    # viewer=True is rejected
    with pytest.raises(ComputerError) as exc_viewer:
        await b1._call("get_desktop_state", {}, viewer=True)
    assert exc_viewer.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE

    # Observe works
    obs = await b1.observe(ObserveRequest(None, None, False, False, 250, 1280))
    assert obs.kind == "windows"

    # Close removes manifest and releases lock in exact order
    await b1.close()
    assert not manifest_path.exists()
    assert events.index("driver.shutdown") < events.index("host.stop")

    # After close, b2 can open
    await b2.open()
    await b2.close()


@pytest.mark.asyncio
async def test_local_backend_rolls_back_on_host_start_failure():
    sdk, events, _ = _make_fake_sdk(fail_start=True)
    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-fail",
        ttl_seconds=900,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    with pytest.raises(ComputerError) as exc_info:
        await b1.open()
    assert exc_info.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
    assert "host.stop" in events
    assert b1._lock_fd is None

    # Lock was released, so a healthy backend can now open
    sdk_ok, _, _ = _make_fake_sdk(fail_start=False)
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-ok",
        ttl_seconds=900,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_ok,
    )
    await b2.open()
    await b2.close()
