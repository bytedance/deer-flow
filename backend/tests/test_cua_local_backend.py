"""Tests for CuaLocalDriverBackend safety gates, file locking, manifest, and SDK lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from deerflow.community.cua import local_backend as local_backend_module
from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.installer import cua_driver_root
from deerflow.community.cua.local_backend import (
    CuaLocalDriverBackend,
    _build_manifest_payload,
    _parse_macos_lsappinfo,
    _parse_macos_ps,
    _parse_windows_tasklist,
    _resolve_pids_linux,
    _resolve_pids_macos,
    _resolve_pids_windows,
)
from deerflow.computer.backend import ActionRequest, ObserveRequest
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


def test_p1_2_manifest_clamps_idle_timeout_to_expires_after():
    apps = [ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]

    short_lease = _build_manifest_payload(apps=apps, ttl_seconds=300, idle_timeout_seconds=900)
    assert short_lease["expires_after"] == "5m"
    assert short_lease["idle_timeout"] == "5m"
    assert short_lease["resources"]["desktop"] == {"display": False}

    sub_minute = _build_manifest_payload(apps=apps, ttl_seconds=30, idle_timeout_seconds=600)
    assert sub_minute["expires_after"] == "1m"
    assert sub_minute["idle_timeout"] == "1m"

    normal_lease = _build_manifest_payload(apps=apps, ttl_seconds=900, idle_timeout_seconds=120)
    assert normal_lease["expires_after"] == "15m"
    assert normal_lease["idle_timeout"] == "2m"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_tools_json", ["[]", "{}", "not-valid-json", json.dumps([{"name": "list_windows"}])])
async def test_p2_15_local_backend_fails_closed_on_empty_or_invalid_tools_json(raw_tools_json: str):
    sdk, events, _opts = _make_fake_sdk()
    orig_connect = sdk.CuaDriver.connect

    def _connect_bad_tools(socket_path: str):
        driver = orig_connect(socket_path)

        async def _bad_list_tools_json() -> str:
            return raw_tools_json

        driver.list_tools_json = _bad_list_tools_json
        return driver

    sdk.CuaDriver.connect = staticmethod(_connect_bad_tools)

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-bad-tools",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    with pytest.raises(ComputerError) as exc_info:
        await backend.open()
    assert exc_info.value.code is ComputerErrorCode.BACKEND_INCOMPATIBLE
    assert "host.stop" in events
    assert backend._lock_fd is None
    assert not (cua_driver_root() / "sessions" / "lease-bad-tools.yaml").exists()


def test_p0_1_pid_resolution_macos_lsappinfo_and_ps():
    lsappinfo_output = """
 1) "Finder" ASN:0x0-0x1001:
    bundleID="com.apple.finder"
    bundle path="/System/Library/CoreServices/Finder.app"
    executable path="/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"
    pid = 100 token=[sess=100022 pid=100] type="Foreground"
 2) "TextEdit" ASN:0x0-0x2002: (in front)
    bundleID="com.apple.TextEdit"
    bundle path="/System/Applications/TextEdit.app"
    executable path="/System/Applications/TextEdit.app/Contents/MacOS/TextEdit"
    pid = 200 token=[sess=100022 pid=200] type="Foreground"
 3) "TextEdit" ASN:0x0-0x3003:
    bundleID="com.apple.TextEdit"
    bundle path="/System/Applications/TextEdit.app"
    executable path="/System/Applications/TextEdit.app/Contents/MacOS/TextEdit"
    pid = 205 token=[sess=100022 pid=205] type="Foreground"
 4) "CustomTool" ASN:0x0-0x4004:
    bundleID=[ NULL ]
    executable path="/opt/custom/bin/custom-tool"
    pid = 300 token=[sess=100022 pid=300] type="BackgroundOnly"
"""
    assert _parse_macos_lsappinfo(lsappinfo_output, [ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]) == [200, 205]
    assert _parse_macos_lsappinfo(lsappinfo_output, [ComputerLocalAppGrant(bundle_id="COM.APPLE.TEXTEDIT")]) == [200, 205]
    assert _parse_macos_lsappinfo(lsappinfo_output, [ComputerLocalAppGrant(bundle_id="TextEdit")]) == [200, 205]
    assert _parse_macos_lsappinfo(lsappinfo_output, [ComputerLocalAppGrant(executable="/opt/custom/bin/custom-tool")]) == [300]
    assert _parse_macos_lsappinfo(lsappinfo_output, [ComputerLocalAppGrant(bundle_id="com.apple.Safari")]) == []

    ps_output = """
  200 /System/Applications/TextEdit.app/Contents/MacOS/TextEdit
  301 /opt/custom/bin/custom-tool
  400 /usr/sbin/syslogd
  bad not-a-pid
"""
    assert _parse_macos_ps(ps_output, [ComputerLocalAppGrant(executable="/opt/custom/bin/custom-tool")]) == [301]
    assert _parse_macos_ps(ps_output, [ComputerLocalAppGrant(bundle_id="TextEdit")]) == [200]
    assert _parse_macos_ps(ps_output, [ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")]) == []

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "lsappinfo":
            return subprocess.CompletedProcess(cmd, 0, stdout=lsappinfo_output, stderr="")
        if cmd[0] == "ps":
            return subprocess.CompletedProcess(cmd, 0, stdout=ps_output, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    pids = _resolve_pids_macos(
        [
            ComputerLocalAppGrant(bundle_id="com.apple.TextEdit"),
            ComputerLocalAppGrant(executable="/opt/custom/bin/custom-tool"),
        ],
        run_command=_fake_run,
    )
    assert pids == [200, 205, 300, 301]
    assert calls == [["lsappinfo", "list"], ["ps", "-axo", "pid=,comm="]]


@pytest.mark.skipif(os.name == "nt", reason="POSIX /proc symlink fixture")
def test_p0_1_pid_resolution_linux_proc(tmp_path: Path):
    proc = tmp_path / "proc"
    proc.mkdir()

    # Non-PID directory should be ignored
    (proc / "self").mkdir()

    # PID 101: exact exe symlink
    p101 = proc / "101"
    p101.mkdir()
    os.symlink("/usr/bin/gnome-calculator", p101 / "exe")
    (p101 / "comm").write_text("gnome-calculato\n", encoding="utf-8")
    (p101 / "cmdline").write_bytes(b"/usr/bin/gnome-calculator\x00--mode=basic\x00")

    # PID 102: deleted exe symlink suffix stripped
    p102 = proc / "102"
    p102.mkdir()
    os.symlink("/usr/bin/gnome-calculator (deleted)", p102 / "exe")

    # PID 103: no exe symlink, matched by cmdline argv0
    p103 = proc / "103"
    p103.mkdir()
    (p103 / "cmdline").write_bytes(b"/usr/bin/gnome-calculator\x00")

    # PID 104: no exe/cmdline, matched by 15-char comm
    p104 = proc / "104"
    p104.mkdir()
    (p104 / "comm").write_text("gnome-calculato\n", encoding="utf-8")

    # PID 105: unrelated app
    p105 = proc / "105"
    p105.mkdir()
    os.symlink("/usr/bin/other-app", p105 / "exe")
    (p105 / "comm").write_text("other-app\n", encoding="utf-8")

    assert _resolve_pids_linux([ComputerLocalAppGrant(executable="/usr/bin/gnome-calculator")], proc_root=proc) == [101, 102, 103, 104]
    assert _resolve_pids_linux([ComputerLocalAppGrant(bundle_id="other-app")], proc_root=proc) == [105]
    assert _resolve_pids_linux([ComputerLocalAppGrant(executable="/usr/bin/missing-app")], proc_root=proc) == []


def test_p0_1_pid_resolution_windows_tasklist():
    tasklist_csv = "\n".join(
        [
            '"System Idle Process","0","Services","0","8 K"',
            '"notepad.exe","4120","Console","1","12,000 K"',
            '"Notepad.EXE","4128","Console","1","14,000 K"',
            '"calc.exe","5000","Console","1","9,000 K"',
            '"malformed-row"',
        ]
    )
    assert _parse_windows_tasklist(tasklist_csv, [ComputerLocalAppGrant(executable=r"C:\Windows\System32\notepad.exe")]) == [4120, 4128]
    assert _parse_windows_tasklist(tasklist_csv, [ComputerLocalAppGrant(bundle_id="calc")]) == [5000]
    assert _parse_windows_tasklist(tasklist_csv, [ComputerLocalAppGrant(executable=r"C:\Windows\System32\mspaint.exe")]) == []

    def _fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        assert cmd == ["tasklist", "/FO", "CSV", "/NH"]
        return subprocess.CompletedProcess(cmd, 0, stdout=tasklist_csv, stderr="")

    assert _resolve_pids_windows([ComputerLocalAppGrant(executable=r"C:\Windows\System32\notepad.exe")], run_command=_fake_run) == [4120, 4128]


@pytest.mark.asyncio
async def test_p0_1_bounded_observe_and_first_window_observe_use_per_pid_list_windows(
    monkeypatch: pytest.MonkeyPatch,
):
    sdk, _events, _opts = _make_fake_sdk()
    tool_calls: list[tuple[str, dict]] = []
    orig_connect = sdk.CuaDriver.connect

    def _connect_bounded(socket_path: str):
        driver = orig_connect(socket_path)

        async def _call_tool(tool: str, args_json: str):
            args = json.loads(args_json)
            tool_calls.append((tool, args))
            if tool == "list_windows":
                # Mirror real cua-driver 0.68.0 BOUNDED + desktop.display=False:
                # list_windows({}) and list_windows({"app": ...}) are rejected.
                if "pid" not in args:
                    raise sdk.DriverError.Tool("bounded_resource_outside_manifest")
                pid = args["pid"]
                if pid == 1001:
                    return SimpleNamespace(
                        text="",
                        images=[],
                        structured_json=json.dumps(
                            {
                                "windows": [
                                    {"window_id": 42, "pid": 1001, "app_name": "TextEdit", "title": "Draft", "is_on_screen": True},
                                    {"window_id": 43, "pid": 1001, "app_name": "TextEdit", "title": "Hidden", "is_on_screen": False},
                                ]
                            }
                        ),
                        is_error=False,
                        error_code=None,
                    )
                if pid == 1002:
                    # Simulate a PID that exited or was outside manifest
                    raise sdk.DriverError.Tool("bounded_resource_outside_manifest")
                if pid == 1003:
                    return SimpleNamespace(
                        text="",
                        images=[],
                        structured_json=json.dumps(
                            {
                                "windows": [
                                    {"window_id": 77, "app_name": "Calculator", "title": "Calc", "is_on_screen": True},
                                ]
                            }
                        ),
                        is_error=False,
                        error_code=None,
                    )
            if tool == "get_window_state":
                assert args["pid"] == 1001
                assert args["window_id"] == 42
                return SimpleNamespace(
                    text="snapshot_id=s00000042\n[0] TextArea Draft",
                    images=[],
                    structured_json=json.dumps(
                        {
                            "snapshot_id": "s00000042",
                            "tree_markdown": "[0] TextArea Draft",
                            "returned_element_count": 1,
                            "truncated": False,
                        }
                    ),
                    is_error=False,
                    error_code=None,
                )
            raise AssertionError(f"Unexpected tool call: {tool} {args}")

        driver.call_tool = _call_tool
        return driver

    sdk.CuaDriver.connect = staticmethod(_connect_bounded)
    monkeypatch.setattr(local_backend_module, "_resolve_allowed_pids_sync", lambda _apps: [1001, 1002, 1003])

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[
            ComputerLocalAppGrant(bundle_id="com.apple.TextEdit"),
            ComputerLocalAppGrant(executable="/usr/bin/gnome-calculator"),
        ],
        lease_id="lease-p0-1",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await backend.open()
    try:
        # Verify desktop.display stays False in manifest
        assert backend._manifest_path is not None
        manifest = yaml.safe_load(backend._manifest_path.read_text(encoding="utf-8"))
        assert manifest["resources"]["desktop"] == {"display": False}

        # 1. First-call computer_observe(window_id=42) with cold _window_pids succeeds
        obs_window = await backend.observe(ObserveRequest(42, None, False, False, 250, 1280))
        assert obs_window.kind == "window"
        assert obs_window.window_id == 42
        assert obs_window.backend_ref == "s00000042"
        assert obs_window.text == "[0] TextArea Draft"
        assert backend._window_pids == {42: 1001, 77: 1003}

        # 2. computer_observe() aggregates across PIDs and tolerates single-PID failure (1002)
        obs_list = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert obs_list.kind == "windows"
        assert obs_list.element_count == 2
        assert 'window_id=42 pid=1001 app="TextEdit" title="Draft"' in obs_list.text
        assert 'window_id=77 pid=1003 app="Calculator" title="Calc"' in obs_list.text
        assert "Hidden" not in obs_list.text

        # Confirm list_windows was NEVER called without a pid
        list_window_calls = [args for tool, args in tool_calls if tool == "list_windows"]
        assert list_window_calls
        assert all("pid" in args for args in list_window_calls)
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p0_1_empty_pids_and_driver_crash_behavior(monkeypatch: pytest.MonkeyPatch):
    sdk, _events, _opts = _make_fake_sdk()
    orig_connect = sdk.CuaDriver.connect
    list_calls: list[dict] = []
    fail_mode: list[str] = ["none"]

    def _connect_custom(socket_path: str):
        driver = orig_connect(socket_path)

        async def _call_tool(tool: str, args_json: str):
            args = json.loads(args_json)
            if tool == "list_windows":
                list_calls.append(args)
                if fail_mode[0] == "crash":
                    raise sdk.DriverError("socket closed")
                if fail_mode[0] == "vanished":
                    raise sdk.DriverError.Tool("window_id_not_found")
            return SimpleNamespace(text="", images=[], structured_json=json.dumps({"windows": []}), is_error=False, error_code=None)

        driver.call_tool = _call_tool
        return driver

    sdk.CuaDriver.connect = staticmethod(_connect_custom)
    resolved_pids: list[int] = []
    monkeypatch.setattr(local_backend_module, "_resolve_allowed_pids_sync", lambda _apps: list(resolved_pids))

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-p0-1-edge",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await backend.open()
    try:
        # No matching processes -> empty observation without calling list_windows
        obs_empty = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert obs_empty.kind == "windows"
        assert obs_empty.text == ""
        assert obs_empty.element_count == 0
        assert list_calls == []

        # Single PID vanished -> empty observation cleanly
        resolved_pids[:] = [5555]
        fail_mode[0] = "vanished"
        obs_vanished = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert obs_vanished.kind == "windows"
        assert obs_vanished.text == ""
        assert obs_vanished.element_count == 0
        assert list_calls == [{"pid": 5555}]

        # Driver crash -> raises BACKEND_UNAVAILABLE
        fail_mode[0] = "crash"
        with pytest.raises(ComputerError) as exc_crash:
            await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert exc_crash.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p2_8_tree_diff_and_nested_action_refusal_and_error_codes(monkeypatch: pytest.MonkeyPatch):
    sdk, _events, _opts = _make_fake_sdk()
    orig_connect = sdk.CuaDriver.connect
    responses: list[SimpleNamespace] = []

    def _connect_p2_8(socket_path: str):
        driver = orig_connect(socket_path)

        async def _call_tool(_tool: str, _args_json: str):
            return responses.pop(0)

        driver.call_tool = _call_tool
        return driver

    sdk.CuaDriver.connect = staticmethod(_connect_p2_8)
    monkeypatch.setattr(local_backend_module, "_resolve_allowed_pids_sync", lambda _apps: [1001])

    backend = CuaLocalDriverBackend(
        config=_local_config(),
        apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
        lease_id="lease-p2-8",
        ttl_seconds=600,
        idle_timeout_seconds=600,
        sdk_loader=lambda: sdk,
    )
    await backend.open()
    backend._window_pids[42] = 1001
    try:
        # 1. since="latest" with tree_markdown="" and non-empty tree_diff (cua-driver 0.68.0 WindowStateOutput)
        responses.append(
            SimpleNamespace(
                text="snapshot_id=s00000099\n+ [1] Button Save",
                images=[],
                structured_json=json.dumps(
                    {
                        "snapshot_id": "s00000099",
                        "tree_markdown": "",
                        "tree_diff": "+ [1] Button Save",
                        "since_status": "changed",
                        "returned_element_count": 1,
                    }
                ),
                is_error=False,
                error_code=None,
            )
        )
        obs_diff = await backend.observe(ObserveRequest(42, None, True, False, 250, 1280))
        assert obs_diff.text == "+ [1] Button Save\nsince_status: changed"
        assert "s00000099" not in obs_diff.text
        assert obs_diff.backend_ref == "s00000099"

        # 2. since="latest" unchanged with null tree_markdown/tree_diff does not leak result.text
        responses.append(
            SimpleNamespace(
                text="snapshot_id=s00000100\nunchanged",
                images=[],
                structured_json=json.dumps(
                    {
                        "snapshot_id": "s00000100",
                        "tree_markdown": None,
                        "tree_diff": None,
                        "since_status": "unchanged",
                    }
                ),
                is_error=False,
                error_code=None,
            )
        )
        obs_unchanged = await backend.observe(ObserveRequest(42, None, True, False, 250, 1280))
        assert obs_unchanged.text == "since_status: unchanged"
        assert "s00000100" not in obs_unchanged.text

        # 3. Nested action.effect == "refused" + nested action.error.code
        responses.append(
            SimpleNamespace(
                text="refused",
                images=[],
                structured_json=json.dumps(
                    {
                        "action": {
                            "effect": "refused",
                            "error": {"code": "stale_element_token", "message": "token expired"},
                        }
                    }
                ),
                is_error=False,
                error_code=None,
            )
        )
        with pytest.raises(ComputerError) as exc_stale:
            await backend.act(ActionRequest(kind="click", window_id=42, backend_ref="s00000099", element_index=1))
        assert exc_stale.value.code is ComputerErrorCode.STALE_SNAPSHOT

        # 4. Top-level error.code extraction
        responses.append(
            SimpleNamespace(
                text="err",
                images=[],
                structured_json=json.dumps({"error": {"code": "window_id_not_found"}}),
                is_error=True,
                error_code=None,
            )
        )
        with pytest.raises(ComputerError) as exc_win:
            await backend.act(ActionRequest(kind="click", window_id=42, backend_ref="s00000099", element_index=1))
        assert exc_win.value.code is ComputerErrorCode.WINDOW_NOT_FOUND

        # 5. Nested action.effect == "refused" without error code -> ACTION_REFUSED
        responses.append(
            SimpleNamespace(
                text="refused",
                images=[],
                structured_json=json.dumps({"action": {"effect": "refused"}}),
                is_error=False,
                error_code=None,
            )
        )
        with pytest.raises(ComputerError) as exc_refused:
            await backend.act(ActionRequest(kind="click", window_id=42, backend_ref="s00000099", element_index=1))
        assert exc_refused.value.code is ComputerErrorCode.ACTION_REFUSED
    finally:
        await backend.close()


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
