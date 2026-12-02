"""Tests for CuaLocalDriverBackend safety gates, file locking, manifest, and SDK lifecycle."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.installer import cua_driver_root
from deerflow.community.cua.local_backend import CuaLocalDriverBackend
from deerflow.computer.backend import ObserveRequest
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.session import ComputerScope, ComputerSessionKey, ComputerSessionManager, StoredObservation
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
async def test_b7_open_cancellation_during_prepare_cleans_manifest_and_lock():
    sdk, _events, _opts = _make_fake_sdk()
    prepare_entered = threading.Event()
    prepare_release = threading.Event()
    orig_with_options = sdk.EmbeddedCuaDriverHost.with_options

    def _blocking_with_options(options):
        prepare_entered.set()
        prepare_release.wait(timeout=5.0)
        return orig_with_options(options)

    sdk.EmbeddedCuaDriverHost.with_options = staticmethod(_blocking_with_options)

    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-cancel-open",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    open_task = asyncio.create_task(b1.open())
    while not prepare_entered.is_set():
        await asyncio.sleep(0.01)

    open_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await open_task

    prepare_release.set()
    await asyncio.sleep(0.05)

    manifest_file = cua_driver_root() / "sessions" / "lease-cancel-open.yaml"
    assert not manifest_file.exists()

    # A subsequent backend can acquire the OS file lock cleanly
    sdk_ok, _, _ = _make_fake_sdk()
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-after-open-cancel",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_ok,
    )
    await b2.open()
    await b2.close()


@pytest.mark.asyncio
async def test_b7_close_cancellation_during_shutdown_still_stops_host_and_releases_lock():
    sdk, events, _opts = _make_fake_sdk()
    shutdown_entered = asyncio.Event()
    orig_connect = sdk.CuaDriver.connect

    def _connect_with_blocking_shutdown(socket_path: str):
        driver = orig_connect(socket_path)

        async def _blocking_shutdown() -> None:
            events.append("driver.shutdown.start")
            shutdown_entered.set()
            await asyncio.sleep(30.0)

        driver.shutdown = _blocking_shutdown
        return driver

    sdk.CuaDriver.connect = staticmethod(_connect_with_blocking_shutdown)

    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-cancel-close",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await b1.open()
    manifest_path = b1._manifest_path
    assert manifest_path is not None and manifest_path.is_file()

    close_task = asyncio.create_task(b1.close())
    await shutdown_entered.wait()
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert "host.stop" in events
    assert not manifest_path.exists()

    # Subsequent session can acquire the desktop lock
    sdk_ok, _, _ = _make_fake_sdk()
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-after-close-cancel",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_ok,
    )
    await b2.open()
    await b2.close()


@pytest.mark.asyncio
async def test_b8_local_renewal_reopens_host_with_updated_manifest_and_invalidates_snapshot():
    sdk, events, captured_options = _make_fake_sdk()
    cfg = _local_config()
    apps = [ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]
    manager = ComputerSessionManager()
    key = ComputerSessionKey(user_id="u1", thread_id="t1", thread_incarnation="inc1")

    def _factory(lease, idle_timeout: int):
        return CuaLocalDriverBackend(
            config=cfg,
            apps=apps,
            lease_id=lease.lease_id,
            ttl_seconds=max(1, int(lease.expires_at - lease.issued_at)),
            idle_timeout_seconds=idle_timeout,
            sdk_loader=lambda: sdk,
        )

    s1, renewed1 = await manager.start(
        key,
        backend_factory=lambda lease: _factory(lease, 30),
        backend_name="local_cua_driver",
        scope=ComputerScope.FULL,
        ttl_seconds=60,
        idle_timeout_seconds=30,
        target_id="local",
    )
    assert renewed1 is False
    assert s1.backend.supports_in_place_renewal is False
    old_manifest = Path(captured_options[0]["capability_manifest_path"])
    assert yaml.safe_load(old_manifest.read_text(encoding="utf-8"))["expires_after"] == "1m"
    assert yaml.safe_load(old_manifest.read_text(encoding="utf-8"))["idle_timeout"] == "1m"

    # Record a snapshot on the first session
    s1.record(
        StoredObservation(
            snapshot_id="obs_old",
            tool_call_id="tc1",
            kind="window",
            text="old",
            truncated=False,
            frame=None,
            window_id=1,
            backend_ref="s1",
            epoch=s1.controller.epoch,
            created_at=1.0,
        )
    )
    assert s1.window_snapshot is not None

    # Renew to 600s / 600s: must reopen native host with new manifest and drop old snapshot
    s2, renewed2 = await manager.start(
        key,
        backend_factory=lambda lease: _factory(lease, 600),
        backend_name="local_cua_driver",
        scope=ComputerScope.FULL,
        ttl_seconds=600,
        idle_timeout_seconds=600,
        target_id="local",
    )
    assert renewed2 is True
    assert s2 is not s1
    assert s2.window_snapshot is None
    assert not old_manifest.exists()
    assert "host.stop" in events
    assert len(captured_options) == 2

    new_manifest = Path(captured_options[1]["capability_manifest_path"])
    assert new_manifest.is_file()
    new_payload = yaml.safe_load(new_manifest.read_text(encoding="utf-8"))
    assert new_payload["expires_after"] == "10m"
    assert new_payload["idle_timeout"] == "10m"

    await manager.close_all()
    assert not new_manifest.exists()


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


@pytest.mark.asyncio
async def test_f4_close_cancellation_during_host_stop_keeps_lock_until_host_stops():
    sdk, events, _opts = _make_fake_sdk()
    stop_entered = asyncio.Event()
    stop_release = asyncio.Event()
    orig_with_options = sdk.EmbeddedCuaDriverHost.with_options

    def _with_blocking_stop(options):
        host = orig_with_options(options)

        async def _blocking_stop() -> None:
            events.append("host.stop.start")
            stop_entered.set()
            await stop_release.wait()
            events.append("host.stop.done")

        host.stop = _blocking_stop
        return host

    sdk.EmbeddedCuaDriverHost.with_options = staticmethod(_with_blocking_stop)

    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-stop-cancel",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await b1.open()
    manifest_path = b1._manifest_path
    assert manifest_path is not None and manifest_path.is_file()

    close_task = asyncio.create_task(b1.close())
    await stop_entered.wait()
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    # Native host is still stopping: manifest and OS lock must NOT be released yet.
    assert manifest_path.is_file()
    sdk_contender, _, _ = _make_fake_sdk()
    contender = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-contender-while-stopping",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_contender,
    )
    with pytest.raises(ComputerError) as exc_busy:
        await contender.open()
    assert exc_busy.value.code is ComputerErrorCode.DESKTOP_BUSY

    # Unblock host.stop() and await the idempotent second close() call.
    stop_release.set()
    await b1.close()
    assert "host.stop.done" in events
    assert not manifest_path.exists()

    # Now the lock is released and a new session can open.
    sdk_ok, _, _ = _make_fake_sdk()
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-after-stop-done",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_ok,
    )
    await b2.open()
    await b2.close()


@pytest.mark.asyncio
async def test_f4_open_cancellation_during_connect_shuts_down_late_driver_and_releases_lock():
    sdk, events, _opts = _make_fake_sdk()
    connect_entered = threading.Event()
    connect_release = threading.Event()
    late_driver_shutdown = asyncio.Event()
    orig_connect = sdk.CuaDriver.connect

    def _blocking_connect(socket_path: str):
        connect_entered.set()
        connect_release.wait(timeout=5.0)
        driver = orig_connect(socket_path)
        orig_shutdown = driver.shutdown

        async def _tracked_shutdown() -> None:
            await orig_shutdown()
            events.append("late_driver.shutdown")
            late_driver_shutdown.set()

        driver.shutdown = _tracked_shutdown
        return driver

    sdk.CuaDriver.connect = staticmethod(_blocking_connect)

    b1 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-connect-cancel",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    open_task = asyncio.create_task(b1.open())
    assert await asyncio.to_thread(connect_entered.wait, 5.0)
    manifest_path = b1._manifest_path
    assert manifest_path is not None and manifest_path.is_file()

    open_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await open_task

    # Host stopped and lock/manifest cleaned up on cancellation.
    assert "host.stop" in events
    assert not manifest_path.exists()

    # Release the background connect thread; the late driver must be shut down automatically.
    connect_release.set()
    await asyncio.wait_for(late_driver_shutdown.wait(), timeout=5.0)
    assert "late_driver.shutdown" in events

    # Subsequent session can acquire the desktop lock.
    sdk_ok, _, _ = _make_fake_sdk()
    b2 = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-after-connect-cancel",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk_ok,
    )
    await b2.open()
    await b2.close()
