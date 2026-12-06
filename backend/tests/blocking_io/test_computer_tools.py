"""Strict Blockbuster blocking-IO tests for Computer Use tools and local backend."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from deerflow.community.cua import installer
from deerflow.community.cua import tools as cua_tools_module
from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.installer import PINNED_CUA_DRIVER_VERSION, WheelAsset, install_cua_driver
from deerflow.community.cua.local_backend import CuaLocalDriverBackend
from deerflow.community.cua.tools import build_computer_tools
from deerflow.computer import reset_computer_session_manager
from deerflow.computer.middleware import COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY
from deerflow.config import paths as paths_module
from deerflow.config.app_config import AppConfig
from deerflow.config.computer_use_config import ComputerLocalAppGrant, ComputerLocalDriverConfig, ComputerUseConfig
from deerflow.config.deployment_config import DeploymentConfig
from deerflow.config.hitl_approval_config import HitlApprovalConfig
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY


def _make_wheel_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cua_driver/__init__.py", f'__version__ = "{PINNED_CUA_DRIVER_VERSION}"\n')
        zf.writestr(f"cua_driver-{PINNED_CUA_DRIVER_VERSION}.dist-info/METADATA", "Name: cua-driver\n")
    return buf.getvalue()


def _make_fake_sdk() -> ModuleType:
    class DriverError(Exception):
        pass

    class EmbeddedDriverError(Exception):
        pass

    class EmbeddedPermissionMode:
        BOUNDED = "bounded"

    class EmbeddedEnvironmentVariable:
        def __init__(self, *, name: str, value: str) -> None:
            self.name = name
            self.value = value

    class EmbeddedDriverHostOptions:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

    class FakeDriver:
        async def list_tools_json(self) -> str:
            return json.dumps([{"name": n} for n in REQUIRED_DRIVER_TOOLS])

        async def call_tool(self, tool: str, _args_json: str):
            return SimpleNamespace(
                text="",
                images=[],
                structured_json=json.dumps({"windows": []}) if tool == "list_windows" else json.dumps({}),
                is_error=False,
                error_code=None,
            )

        async def shutdown(self) -> None:
            pass

    class FakeHost:
        @classmethod
        def with_options(cls, _options):
            return cls()

        async def start(self):
            return SimpleNamespace(socket_path="/tmp/fake-bio.sock")

        async def stop(self) -> None:
            pass

    class CuaDriver:
        @staticmethod
        def connect(_socket_path: str):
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
    return mod


@pytest.fixture
def _local_bio_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> httpx.MockTransport:
    reset_computer_session_manager()
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEER_FLOW_AUTH_DISABLED", "1")
    monkeypatch.delenv("DEER_FLOW_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("GATEWAY_WORKERS", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    monkeypatch.delenv("DEER_FLOW_CUA_DRIVER_WHEEL_PATH", raising=False)
    monkeypatch.setattr(paths_module, "_paths", Paths(tmp_path / "home"))

    wheel_bytes = _make_wheel_bytes()
    asset = WheelAsset(
        filename=f"cua_driver-{PINNED_CUA_DRIVER_VERSION}-py3-none-any.whl",
        url="https://files.pythonhosted.org/packages/test/cua_driver.whl",
        sha256=hashlib.sha256(wheel_bytes).hexdigest(),
        size=len(wheel_bytes),
    )
    monkeypatch.setattr(installer, "resolve_wheel_asset", lambda platform_name=None, machine=None: asset)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=wheel_bytes))
    monkeypatch.setattr(cua_tools_module, "install_cua_driver", lambda: install_cua_driver(transport=transport))
    try:
        yield transport
    finally:
        reset_computer_session_manager()


@pytest.mark.asyncio
async def test_computer_tools_and_local_backend_do_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    _local_bio_env: httpx.MockTransport,
):
    _ = _local_bio_env
    fake_sdk = _make_fake_sdk()
    cfg = AppConfig(
        models=[],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        hitl_approval=HitlApprovalConfig(
            enabled=True,
            always_ask_tools=["computer_session_start", "computer_install"],
        ),
        computer_use=ComputerUseConfig(
            enabled=True,
            backend="local_cua_driver",
            local_driver=ComputerLocalDriverConfig(
                allow_agent_install=True,
                apps=[ComputerLocalAppGrant(bundle_id="com.apple.TextEdit")],
            ),
        ),
        deployment=DeploymentConfig(multi_instance=False),
    )
    runtime = SimpleNamespace(
        context={
            "user_id": "u-bio",
            "thread_id": "t-bio",
            THREAD_INCARNATION_CONTEXT_KEY: "inc-bio",
        },
        config={},
        server_info=None,
    )

    tools = {t.name: t for t in build_computer_tools(cfg, accepts_images=True, groups=None)}

    # 1. computer_setup_status (reads disk off-loop)
    status_res = json.loads(await tools["computer_setup_status"].coroutine(runtime=runtime))
    assert status_res["installed"] is False

    # 2. computer_install (downloads & unpacks wheel off-loop)
    install_res = json.loads(await tools["computer_install"].coroutine(runtime=runtime))
    assert install_res["installed"] is True

    # 3. computer_session_start (runs real readiness_blockers disk reads + CuaLocalDriverBackend.open off-loop)
    monkeypatch.setattr(
        cua_tools_module,
        "_create_backend",
        lambda config, cu_cfg, lease: CuaLocalDriverBackend(
            config=config,
            apps=cu_cfg.local_driver.apps,
            lease_id=lease.lease_id,
            ttl_seconds=int(lease.expires_at - lease.issued_at),
            idle_timeout_seconds=cu_cfg.idle_timeout_seconds,
            sdk_loader=lambda: fake_sdk,
        ),
    )
    start_res = json.loads(await tools["computer_session_start"].coroutine(runtime=runtime))
    assert start_res["status"] == "started"

    # 4. computer_observe (resolves local allowed PIDs off-loop via asyncio.to_thread)
    observe_msg = await tools["computer_observe"].coroutine(runtime=runtime, tool_call_id="tc-bio-obs")
    observe_res = json.loads(observe_msg.content)
    assert observe_res["kind"] == "windows"
    assert observe_msg.additional_kwargs[COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY] == observe_res["snapshot_id"]

    close_res = json.loads(await tools["computer_session_close"].coroutine(runtime=runtime))
    assert close_res == {"closed": True}
