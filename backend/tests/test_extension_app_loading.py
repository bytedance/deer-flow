"""Gateway app-construction wiring for configured Python extensions."""

from __future__ import annotations

import pytest

from deerflow.extensions import reset_loaded_extensions, reset_runtime_diagnostics
from deerflow.extensions.loader import ExtensionLoadError, ExtensionSpec
from deerflow.extensions.registry import ExtensionRegistry


@pytest.fixture(autouse=True)
def _reset_extension_process_state():
    reset_loaded_extensions()
    reset_runtime_diagnostics()
    yield
    reset_runtime_diagnostics()
    reset_loaded_extensions()


@pytest.fixture(autouse=True)
def stub_app_config(monkeypatch):
    """Keep ``create_app()`` independent of a real ``config.yaml``.

    The repo-root ``config.yaml`` is gitignored and absent on CI runners, so
    reading it here would make these tests pass locally and fail on every run
    in CI. Tests that need a specific plugin list copy this config instead of
    loading one from disk.
    """
    import app.gateway.app as app_module
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    config = AppConfig(sandbox=SandboxConfig(use="test"))
    monkeypatch.setattr(app_module, "get_app_config", lambda: config)
    return config


def test_create_app_exposes_loaded_extensions_on_app_state_and_process_singleton(monkeypatch):
    import deerflow.extensions as extensions_module

    loaded = ExtensionRegistry().build()
    monkeypatch.setattr(
        extensions_module,
        "load_extensions",
        lambda plugins: (loaded, []),
    )

    from app.gateway.app import create_app

    app = create_app()

    assert app.state.extensions is loaded
    assert extensions_module.get_loaded_extensions() is loaded


def test_create_app_exposes_one_canonical_live_diagnostics_list(monkeypatch):
    import deerflow.extensions as extensions_module

    loaded = ExtensionRegistry().build()
    load_diagnostic = extensions_module.Diagnostic.warning(
        "demo:install",
        "optional extension was skipped",
    )
    monkeypatch.setattr(
        extensions_module,
        "load_extensions",
        lambda plugins: (loaded, [load_diagnostic]),
    )

    from app.gateway.app import create_app

    first_app = create_app()
    second_app = create_app()
    runtime_diagnostic = extensions_module.Diagnostic.error(
        "demo:install",
        "middleware observation failed",
    )
    extensions_module.record_runtime_diagnostic(runtime_diagnostic)

    assert first_app.state.extension_diagnostics is second_app.state.extension_diagnostics
    assert first_app.state.extension_diagnostics == [
        load_diagnostic,
        runtime_diagnostic,
    ]


def test_create_app_mounts_extension_routers_after_all_host_routes(monkeypatch):
    from fastapi import APIRouter
    from fastapi.testclient import TestClient

    import deerflow.extensions as extensions_module

    conflict = APIRouter()
    good = APIRouter()

    @conflict.get("/health")
    async def shadow_health():
        return {"status": "extension"}

    @good.get("/api/extension-test/ping")
    async def ping():
        return {"ok": True}

    registry = ExtensionRegistry()
    with registry.attributed_to("router:install"):
        registry.routers((conflict, good))
    loaded = registry.build()
    monkeypatch.setattr(
        extensions_module,
        "load_extensions",
        lambda plugins: (loaded, []),
    )

    from app.gateway.app import create_app

    app = create_app()
    paths = [getattr(route, "path", None) for route in app.routes]

    assert paths.count("/health") == 1
    assert "/api/extension-test/ping" in paths
    assert len(app.state.extension_diagnostics) == 1
    assert app.state.extension_diagnostics == extensions_module.get_runtime_diagnostics()
    assert app.state.extension_diagnostics[0].source == "router:install"
    assert "host" in app.state.extension_diagnostics[0].message

    client = TestClient(app)
    assert client.get("/health").json() == {
        "status": "healthy",
        "service": "deer-flow-gateway",
    }
    assert client.get("/api/extension-test/ping").status_code == 401


def test_create_app_fails_open_when_extension_loading_raises_unexpectedly(monkeypatch):
    import deerflow.extensions as extensions_module

    def _raise_unexpectedly(plugins):
        raise RuntimeError("malformed plugins configuration")

    monkeypatch.setattr(extensions_module, "load_extensions", _raise_unexpectedly)

    from app.gateway.app import create_app

    app = create_app()

    assert app.state.extensions is extensions_module.EMPTY_EXTENSIONS
    assert extensions_module.get_loaded_extensions() is extensions_module.EMPTY_EXTENSIONS
    assert app.state.extension_diagnostics == []


def test_create_app_fails_closed_when_a_required_extension_cannot_load(monkeypatch):
    import deerflow.extensions as extensions_module
    from app.gateway.app import create_app

    def _raise_required(plugins):
        raise extensions_module.ExtensionLoadError("required extension acme_policy:install failed to install")

    monkeypatch.setattr(extensions_module, "load_extensions", _raise_required)

    with pytest.raises(extensions_module.ExtensionLoadError):
        create_app()


def test_create_app_tolerates_a_missing_config_file_and_loads_no_extensions(monkeypatch):
    """``create_app()`` runs at import time, so an absent config.yaml must not break it.

    Only an absent config.yaml is tolerated; lifespan still performs strict
    config loading before the Gateway serves traffic.
    """
    import app.gateway.app as app_module
    import deerflow.extensions as extensions_module

    def _missing_config():
        raise FileNotFoundError("`config.yaml` file not found in the project root or legacy backend/repository root locations")

    monkeypatch.setattr(app_module, "get_app_config", _missing_config)

    observed_plugins = []
    loaded = ExtensionRegistry().build()

    def _record(plugins):
        observed_plugins.append(plugins)
        return loaded, []

    monkeypatch.setattr(extensions_module, "load_extensions", _record)

    app = app_module.create_app()

    assert observed_plugins == [[]]
    assert app.state.extensions is loaded


def test_create_app_propagates_config_failures_instead_of_blaming_extension_loading(monkeypatch):
    """A parseable-but-broken config.yaml must not be swallowed by the fail-open guard.

    Extension loading is fail-open for unexpected errors, but resolving the
    plugin list is not part of it: degrading to zero extensions there would
    drop a ``required: true`` extension without failing the boot.
    """
    import app.gateway.app as app_module
    import deerflow.extensions as extensions_module

    def _broken_config():
        raise ValueError("config.yaml failed validation")

    monkeypatch.setattr(app_module, "get_app_config", _broken_config)

    def _must_not_run(plugins):
        raise AssertionError("load_extensions must not run when the plugin list cannot be resolved")

    monkeypatch.setattr(extensions_module, "load_extensions", _must_not_run)

    with pytest.raises(ValueError, match="config.yaml failed validation"):
        app_module.create_app()


def test_create_app_fails_closed_for_required_extension_with_malformed_api_marker(monkeypatch, stub_app_config):
    import app.gateway.app as app_module
    from extension_test_fixtures import demo_extensions

    class _ExplodingAPIMarker:
        def split(self, separator: str) -> list[str]:
            raise RuntimeError("API marker split exploded")

        def __str__(self) -> str:
            return "exploding non-string marker"

    monkeypatch.setattr(
        demo_extensions.install_ok,
        "__deerflow_api__",
        _ExplodingAPIMarker(),
        raising=False,
    )

    config = stub_app_config.model_copy(
        update={
            "plugins": [
                ExtensionSpec(
                    use="extension_test_fixtures.demo_extensions:install_ok",
                    required=True,
                )
            ]
        }
    )
    monkeypatch.setattr(app_module, "get_app_config", lambda: config)

    with pytest.raises(ExtensionLoadError, match="declares invalid api marker"):
        app_module.create_app()


@pytest.mark.asyncio
async def test_gateway_lifespan_stops_startup_when_configured_memory_extension_failed_to_load(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    import app.gateway.app as app_module
    from deerflow.agents.memory import reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import load_extensions

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    loaded, diagnostics = load_extensions([ExtensionSpec(use="missing_memory_provider_pkg:install")])
    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, manager_class="missing_ext_memory"),
    )
    app = app_module.FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = diagnostics
    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        with pytest.raises(RuntimeError) as exc_info:
            async with app_module.lifespan(app):
                pytest.fail("Gateway startup must stop when configured memory backend is unresolved")
        message = str(exc_info.value)
        assert "Gateway startup stopped:" in message
        assert "missing_ext_memory" in message
        assert "missing_memory_provider_pkg:install" in message
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()


@pytest.mark.asyncio
async def test_gateway_lifespan_starts_and_drains_extension_memory_backend(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import set_loaded_extensions

    events: list[str] = []

    class _LifecycleMemoryBackend(MemoryManager):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def warm(self):
            events.append("warm")
            return True

        def shutdown_flush(self, timeout: float = 30.0) -> bool:
            events.append("flush")
            return True

        def close(self) -> None:
            events.append("close")

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    registry = ExtensionRegistry()
    with registry.attributed_to("ext_lifecycle:install"):
        require_capability(registry, MemoryBackendRegistry).memory_backend("ext_lifecycle", _LifecycleMemoryBackend)
    loaded = registry.build()
    set_loaded_extensions(loaded)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, manager_class="ext_lifecycle"),
    )
    app = app_module.FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = []
    fake_channel_service = MagicMock()
    fake_channel_service.get_status.return_value = {}

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())
    monkeypatch.setattr("app.channels.service.start_channel_service", AsyncMock(return_value=fake_channel_service))
    monkeypatch.setattr("app.channels.service.stop_channel_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        async with app_module.lifespan(app):
            assert "warm" in events
        assert events == ["warm", "flush", "close"]
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_case", ["factory_error", "from_config_error", "wrong_type", "wrong_mode"])
async def test_gateway_lifespan_stops_on_extension_memory_backend_construction_failures(
    monkeypatch: pytest.MonkeyPatch,
    failure_case: str,
) -> None:
    """Gateway startup must stop when an enabled extension memory backend fails
    in factory/from_config or returns the wrong type or mode."""
    from typing import ClassVar
    from unittest.mock import MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    class _BaseExtMem(MemoryManager):
        supports_search: ClassVar[bool] = True

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
            return []

    class _BrokenFromConfigExtMem(_BaseExtMem):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            raise RuntimeError("from_config boom")

    factory = None
    backend_cls: type[MemoryManager] = _BaseExtMem
    if failure_case == "factory_error":

        def factory(*_args, **_kwargs):
            raise RuntimeError("factory boom")
    elif failure_case == "from_config_error":
        backend_cls = _BrokenFromConfigExtMem
    elif failure_case == "wrong_type":

        def factory(*_args, **_kwargs):
            return object()
    elif failure_case == "wrong_mode":

        def factory(backend_config, *, mode="middleware", **host_hooks):
            return _BaseExtMem(backend_config=dict(backend_config), mode="middleware")

    orig_mem = get_memory_config()
    registry = ExtensionRegistry()
    with registry.attributed_to("ext_bad:install"):
        require_capability(registry, MemoryBackendRegistry).memory_backend("ext_bad", backend_cls, factory=factory)
    loaded = registry.build()
    set_loaded_extensions(loaded)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, mode="tool", manager_class="ext_bad"),
    )
    app = app_module.FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = []

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        with pytest.raises(RuntimeError, match=r"Gateway startup stopped:") as exc_info:
            async with app_module.lifespan(app):
                pass
        assert "ext_bad:install" in str(exc_info.value)
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()


@pytest.mark.asyncio
async def test_gateway_lifespan_skips_memory_backend_factory_and_warm_when_memory_disabled(monkeypatch) -> None:
    """When memory.enabled is False, Gateway startup must neither construct the
    configured extension memory backend nor invoke warm()."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import reset_loaded_extensions, set_loaded_extensions

    factory_calls = 0
    warm_calls = 0

    class _DisabledExtMem(MemoryManager):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def warm(self):
            nonlocal warm_calls
            warm_calls += 1
            return True

    def _factory(backend_config, *, mode="middleware", **host_hooks):
        nonlocal factory_calls
        factory_calls += 1
        return _DisabledExtMem(backend_config=dict(backend_config), mode=mode)

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    registry = ExtensionRegistry()
    with registry.attributed_to("ext_disabled:install"):
        require_capability(registry, MemoryBackendRegistry).memory_backend("ext_disabled", _DisabledExtMem, factory=_factory)
    loaded = registry.build()
    set_loaded_extensions(loaded)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=False, manager_class="ext_disabled"),
    )
    app = app_module.FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = []
    fake_channel_service = MagicMock()
    fake_channel_service.get_status.return_value = {}

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())
    monkeypatch.setattr("app.channels.service.start_channel_service", AsyncMock(return_value=fake_channel_service))
    monkeypatch.setattr("app.channels.service.stop_channel_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        async with app_module.lifespan(app):
            pass
        assert factory_calls == 0
        assert warm_calls == 0
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()


@pytest.mark.asyncio
async def test_gateway_consecutive_lifespans_evict_closed_manager_and_construct_distinct_instances(monkeypatch) -> None:
    """Gateway shutdown must evict the closed singleton so a second lifespan in
    the same process with the same extension snapshot constructs a fresh manager."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, get_memory_manager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import reset_loaded_extensions, set_loaded_extensions

    instances: list[_RecreateMemoryBackend] = []

    class _RecreateMemoryBackend(MemoryManager):
        warm_calls: int = 0
        flush_calls: int = 0
        close_calls: int = 0
        closed: bool = False

        def __init__(self, *, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode)
            instances.append(self)

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def warm(self):
            assert not self.closed, "warm() called on an already-closed memory manager"
            self.warm_calls += 1
            return True

        def shutdown_flush(self, timeout: float = 30.0) -> bool:
            assert not self.closed, "shutdown_flush() called on an already-closed memory manager"
            self.flush_calls += 1
            return True

        def close(self) -> None:
            self.close_calls += 1
            self.closed = True

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    registry = ExtensionRegistry()
    with registry.attributed_to("ext_recreate:install"):
        require_capability(registry, MemoryBackendRegistry).memory_backend("ext_recreate", _RecreateMemoryBackend)
    loaded = registry.build()
    set_loaded_extensions(loaded)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, manager_class="ext_recreate"),
    )
    fake_channel_service = MagicMock()
    fake_channel_service.get_status.return_value = {}

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())
    monkeypatch.setattr("app.channels.service.start_channel_service", AsyncMock(return_value=fake_channel_service))
    monkeypatch.setattr("app.channels.service.stop_channel_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)

        for _ in range(2):
            app = app_module.FastAPI()
            app.state.extensions = loaded
            app.state.extension_diagnostics = []
            async with app_module.lifespan(app):
                pass

        assert len(instances) == 2
        assert instances[0] is not instances[1]
        for inst in instances:
            assert inst.warm_calls == 1
            assert inst.flush_calls == 1
            assert inst.close_calls == 1
            assert inst.closed is True

        # A post-shutdown lookup constructs a fresh instance rather than reusing the closed one.
        fresh = get_memory_manager()
        assert fresh is not instances[1]
        assert fresh.closed is False
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()


@pytest.mark.asyncio
async def test_gateway_lifespan_shutdown_flushes_and_closes_isolated_snapshot_managers(monkeypatch) -> None:
    """Gateway shutdown must drain and close cached isolated-snapshot managers
    alongside the process-wide singleton within the shared flush timeout budget."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, get_memory_manager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import reset_loaded_extensions, set_loaded_extensions

    events: dict[str, list[object]] = {"primary": [], "isolated": []}

    class _TrackedShutdownMem(MemoryManager):
        tag: str = "?"
        closed: bool = False

        def __init__(self, *, tag: str, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode, tag=tag)

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(tag=str(backend_config.get("tag", "?")), backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def warm(self):
            events[self.tag].append("warm")
            return True

        def shutdown_flush(self, timeout: float = 30.0) -> bool:
            assert not self.closed, "shutdown_flush called after close"
            events[self.tag].append(("flush", timeout))
            return True

        def close(self) -> None:
            self.closed = True
            events[self.tag].append("close")

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _TrackedShutdownMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_iso_shutdown", _TrackedShutdownMem, factory=_factory)
        return reg.build()

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    snap_primary = _build_snapshot("ext-primary:install", "primary")
    snap_isolated = _build_snapshot("ext-isolated:install", "isolated")
    set_loaded_extensions(snap_primary)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, manager_class="ext_iso_shutdown", shutdown_flush_timeout_seconds=5.0),
    )
    app = app_module.FastAPI()
    app.state.extensions = snap_primary
    app.state.extension_diagnostics = []
    fake_channel_service = MagicMock()
    fake_channel_service.get_status.return_value = {}

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())
    monkeypatch.setattr("app.channels.service.start_channel_service", AsyncMock(return_value=fake_channel_service))
    monkeypatch.setattr("app.channels.service.stop_channel_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        async with app_module.lifespan(app):
            mgr_primary = get_memory_manager()
            mgr_isolated = get_memory_manager(extensions=snap_isolated)
            assert mgr_primary.tag == "primary"
            assert mgr_isolated.tag == "isolated"

        assert events["primary"][0] == "warm"
        assert isinstance(events["primary"][1], tuple) and events["primary"][1][0] == "flush"
        assert events["primary"][2] == "close"

        assert len(events["isolated"]) == 2
        assert isinstance(events["isolated"][0], tuple) and events["isolated"][0][0] == "flush"
        assert 0.0 < events["isolated"][0][1] <= 5.0
        assert events["isolated"][1] == "close"

        assert mgr_primary.closed is True
        assert mgr_isolated.closed is True
        assert get_memory_manager() is not mgr_primary
        assert get_memory_manager(extensions=snap_isolated) is not mgr_isolated
    finally:
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()


@pytest.mark.asyncio
async def test_gateway_shutdown_detaches_isolated_manager_before_primary_flush_preventing_gc_double_close(monkeypatch) -> None:
    """If an isolated snapshot is garbage-collected while the primary manager's
    shutdown_flush is running, shutdown must still flush it once and close it
    exactly once (never flush-after-close or double-close)."""
    import gc
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    import app.gateway.app as app_module
    from deerflow.agents.memory import MemoryManager, get_memory_manager, reset_memory_manager
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import reset_loaded_extensions, set_loaded_extensions

    iso_holder: list[object] = []
    iso_events: list[str] = []

    class _RaceTestMem(MemoryManager):
        tag: str = "?"
        closed: bool = False

        def __init__(self, *, tag: str, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode, tag=tag)

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(tag=str(backend_config.get("tag", "?")), backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def shutdown_flush(self, timeout: float = 30.0) -> bool:
            if self.tag == "primary":
                # Drop the last strong reference to the isolated snapshot mid-flush and force GC.
                iso_holder.clear()
                gc.collect()
            else:
                assert not self.closed, "isolated manager was closed by GC before shutdown_flush ran"
                iso_events.append("flush")
            return True

        def close(self) -> None:
            if self.tag == "isolated":
                assert not self.closed, "isolated manager was double-closed"
                iso_events.append("close")
            self.closed = True

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _RaceTestMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_gc_race", _RaceTestMem, factory=_factory)
        return reg.build()

    @asynccontextmanager
    async def _noop_runtime(_app, _cfg):
        yield

    orig_mem = get_memory_config()
    snap_primary = _build_snapshot("ext-primary:install", "primary")
    iso_holder.append(_build_snapshot("ext-isolated:install", "isolated"))
    set_loaded_extensions(snap_primary)

    startup_config = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, manager_class="ext_gc_race", shutdown_flush_timeout_seconds=5.0),
    )
    app = app_module.FastAPI()
    app.state.extensions = snap_primary
    app.state.extension_diagnostics = []
    fake_channel_service = MagicMock()
    fake_channel_service.get_status.return_value = {}

    monkeypatch.setattr("deerflow.config.app_config._app_config", None)
    monkeypatch.setattr(app_module, "get_app_config", lambda: startup_config)
    monkeypatch.setattr(app_module, "get_gateway_config", lambda: MagicMock(host="127.0.0.1", port=0))
    monkeypatch.setattr(app_module, "langgraph_runtime", _noop_runtime)
    monkeypatch.setattr("deerflow.skills.projection.ensure_public_skill_projection", lambda **_kw: False)
    monkeypatch.setattr(app_module.auth, "close_oidc_service", AsyncMock())
    monkeypatch.setattr("app.channels.service.start_channel_service", AsyncMock(return_value=fake_channel_service))
    monkeypatch.setattr("app.channels.service.stop_channel_service", AsyncMock())

    try:
        reset_memory_manager()
        set_memory_config(startup_config.memory)
        async with app_module.lifespan(app):
            get_memory_manager(extensions=iso_holder[0])
        assert iso_events == ["flush", "close"]
    finally:
        iso_holder.clear()
        set_memory_config(orig_mem)
        reset_memory_manager()
        reset_loaded_extensions()
