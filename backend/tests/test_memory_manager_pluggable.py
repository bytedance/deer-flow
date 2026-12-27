"""Pluggable memory manager: the factory resolves the configured backend.

Covers the drop-in contract end-to-end:
- short name -> registered backend (deermem / noop);
- dotted path (``module.Attr`` and ``module:Attr``) -> the same class;
- unknown value -> raise (fail-fast: a wrong store is a silent data-integrity footgun).

Also pins the noop empty-memory behaviour and the ``hasattr`` capability
probing surface (reload_memory + fact CRUD) that the gateway/client rely on.

Each test resets the singleton + backend cache and sets the config, so they
are independent of order.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from pydantic import PrivateAttr

from deerflow.agents.memory import (
    MemoryManager,
    get_memory_manager,
    reset_memory_manager,
)
from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
from deerflow.agents.memory.backends.noop.noop_manager import NoopMemoryManager
from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config


@pytest.fixture(autouse=True)
def _isolate_memory_manager():
    """Reset the singleton + restore config around every test."""
    orig = get_memory_config()
    reset_memory_manager()
    yield
    set_memory_config(orig)
    reset_memory_manager()


@pytest.mark.parametrize(
    "manager_class, expected",
    [
        ("deermem", DeerMem),
        ("noop", NoopMemoryManager),
        ("deerflow.agents.memory.backends.deermem.deer_mem.DeerMem", DeerMem),
        ("deerflow.agents.memory.backends.deermem.deer_mem:DeerMem", DeerMem),
        ("deerflow.agents.memory.backends.noop.noop_manager.NoopMemoryManager", NoopMemoryManager),
        ("deerflow.agents.memory.backends.noop.noop_manager:NoopMemoryManager", NoopMemoryManager),
    ],
)
def test_resolves_configured_backend(manager_class: str, expected: type[MemoryManager]) -> None:
    set_memory_config(MemoryConfig(manager_class=manager_class))
    manager = get_memory_manager()
    assert isinstance(manager, expected)
    # singleton: a second call returns the same instance
    assert get_memory_manager() is manager


def test_unknown_backend_raises_instead_of_falling_back() -> None:
    """An unknown manager_class is a config error: raise, don't silently fall
    back to DeerMem (memory is persistent state -- a wrong store is a silent
    data-integrity footgun)."""
    set_memory_config(MemoryConfig(manager_class="bogus-backend"))
    with pytest.raises(ValueError, match="bogus-backend"):
        get_memory_manager()


def test_noop_runs_with_empty_memory() -> None:
    set_memory_config(MemoryConfig(manager_class="noop"))
    manager = get_memory_manager()
    assert manager.get_context(user_id="u") == ""
    assert manager.search("anything") == []
    assert manager.get_memory(user_id="u") == {"facts": []}
    # writes are no-ops; memory stays empty
    manager.add("t", [], agent_name=None, user_id="u")
    manager.add_nowait("t", [], agent_name=None, user_id="u")
    assert manager.get_memory(user_id="u") == {"facts": []}


def test_tier3_hooks_have_defaults_noop_inherits() -> None:
    """warm/reload/fact CRUD are tier-3 hooks ON the ABC with defaults (no more
    ``hasattr`` probing): noop inherits ``warm``=None (nothing to warm) and
    fact-CRUD/reload raise ``NotImplementedError``. DeerMem overrides the ones
    it supports (covered elsewhere)."""
    set_memory_config(MemoryConfig(manager_class="noop"))
    noop = get_memory_manager()
    assert noop.warm() is None  # inherited default (nothing to warm)
    with pytest.raises(NotImplementedError):
        noop.reload_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        noop.create_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        noop.delete_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        noop.update_fact("x", user_id="u")
    reset_memory_manager()


def test_deermem_search_works_delete_export_are_stubs() -> None:
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    # search is implemented (substring match) -- returns a list, does not raise.
    assert isinstance(deermem.search("q", user_id="u"), list)
    # delete_memory / export_memory remain unimplemented stubs this phase.
    with pytest.raises(NotImplementedError):
        deermem.delete_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        deermem.export_memory(user_id="u")


def test_factory_raises_when_storage_path_is_existing_file(tmp_path) -> None:
    """A storage_path that resolves to an existing FILE is a config error: DeerMem
    treats storage_path as a root directory, so a file would make save's mkdir
    raise NotADirectoryError (silent write failure). Fail loud at startup (#1)."""
    file_path = tmp_path / "mem.json"
    file_path.write_text("{}", encoding="utf-8")
    set_memory_config(MemoryConfig(manager_class="deermem", backend_config={"storage_path": str(file_path)}))
    with pytest.raises(ValueError, match="existing file"):
        get_memory_manager()


def test_migration_drops_file_style_legacy_storage_path(caplog) -> None:
    """A legacy top-level storage_path that looks like a file (ends in .json) is
    dropped, not carried verbatim -- DeerMem now treats storage_path as a root
    directory, so carrying 'memory.json' would orphan per-user memory / hit
    NotADirectoryError. Dropping lets the factory inject runtime_home (per-user
    location unchanged). Non-file legacy fields still migrate; empty values are
    skipped silently (#1, #6)."""
    from deerflow.config.memory_config import load_memory_config_from_dict

    with caplog.at_level("WARNING", logger="deerflow.config.memory_config"):
        load_memory_config_from_dict({"storage_path": "memory.json", "max_facts": 50})
    cfg = get_memory_config()
    assert "storage_path" not in cfg.backend_config  # file-style dropped
    assert cfg.backend_config.get("max_facts") == 50  # non-file legacy still migrates
    assert any("looks like a file path" in r.message for r in caplog.records)


def test_empty_storage_path_factory_injects_runtime_home(tmp_path, monkeypatch) -> None:
    """Empty/absent storage_path -> factory injects runtime_home() as the root, so
    per-user memory lands at {runtime_home}/users/{uid}/memory.json (matches
    pre-abstraction per-user location). Pins the zero-config default (reviewer #1)."""
    import deerflow.config.runtime_paths as rp

    monkeypatch.setattr(rp, "runtime_home", lambda: tmp_path)
    set_memory_config(MemoryConfig(manager_class="deermem"))  # no storage_path
    manager = get_memory_manager()
    assert Path(manager._config.storage_path) == tmp_path
    manager.create_fact("hello", user_id="u1", agent_name="test-agent")
    # per-user dir created under the injected runtime_home root
    user_dirs = [p.name for p in (tmp_path / "users").iterdir() if p.is_dir()]
    assert len(user_dirs) == 1


def test_shutdown_flush_has_default_and_noop_is_noop_success() -> None:
    """``shutdown_flush`` is a tier-2 method with a default (True -- backends
    without a buffer have nothing to drain), NOT abstract; noop inherits/overrides
    to True. Only ``add`` / ``get_context`` are tier-1 abstract."""
    assert "add" in MemoryManager.__abstractmethods__
    assert "get_context" in MemoryManager.__abstractmethods__
    assert "shutdown_flush" not in MemoryManager.__abstractmethods__
    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="noop"))
    noop = get_memory_manager()
    assert noop.shutdown_flush(1.0) is True
    reset_memory_manager()


def test_deermem_shutdown_flush_delegates_to_queue_flush_sync() -> None:
    """DeerMem.shutdown_flush delegates to its queue's bounded flush_sync,
    forwarding the host-owned timeout budget unchanged."""
    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    with patch.object(deermem._queue, "flush_sync", return_value=True) as spy:
        assert deermem.shutdown_flush(7.0) is True
        spy.assert_called_once_with(7.0)
    reset_memory_manager()


def test_deermem_shutdown_flush_drains_a_pending_update() -> None:
    """End-to-end: a pending update sitting in DeerMem's queue is drained
    within the timeout on shutdown_flush (the loss-on-exit bug the ABC method
    fixes). The drain skips inter-item sleep so the budget goes to LLM calls."""
    from deerflow.agents.memory.backends.deermem.deermem.core.queue import ConversationContext

    reset_memory_manager()
    set_memory_config(MemoryConfig(manager_class="deermem"))
    deermem = get_memory_manager()
    # Inject a mock updater so no real LLM call is made; both items "succeed".
    mock_updater = MagicMock()
    mock_updater.update_memory.return_value = True
    deermem._queue._updater = mock_updater
    deermem._queue._items = [ConversationContext(thread_id=f"t{i}", messages=["m"], agent_name="lead_agent") for i in range(3)]
    assert deermem.shutdown_flush(5.0) is True
    assert deermem._queue.pending_count == 0
    assert mock_updater.update_memory.call_count == 3
    reset_memory_manager()


# ---------------------------------------------------------------------------
# Extension-provided memory backends (MemoryBackendRegistry)
# ---------------------------------------------------------------------------


class _ExtensionMemoryManager(MemoryManager):
    supports_search: ClassVar[bool] = True
    supports_agent_scoped_management: ClassVar[bool] = True
    requires_passive_writes_in_tool_mode: ClassVar[bool] = True
    constructed_count: ClassVar[int] = 0

    _notes: list[str] = PrivateAttr(default_factory=list)
    _shared_tag: str | None = PrivateAttr(default=None)
    _received_hooks: dict[str, Any] = PrivateAttr(default_factory=dict)

    def model_post_init(self, __context) -> None:
        type(self).constructed_count += 1

    @classmethod
    def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
        inst = cls(backend_config=backend_config, mode=mode)
        inst._received_hooks = dict(host_hooks)
        return inst

    def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
        self._notes.append(f"{thread_id}:{len(messages)}")

    def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
        return f"ext:{self._shared_tag or 'default'}:{len(self._notes)}"

    def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
        return [{"content": f"hit:{query}"}]

    def get_memory(self, *, user_id=None, agent_name=None):
        return {"facts": [{"id": "f1", "content": self.get_context(user_id=user_id, agent_name=agent_name)}]}


class _OtherExtensionMemoryManager(_ExtensionMemoryManager):
    pass


def test_builtin_memory_backends_constant_matches_backends_directory() -> None:
    """Keep BUILTIN_MEMORY_BACKENDS aligned with packages under backends/ so
    no built-in backend name can drift outside the extension reservation guard."""
    from deerflow.agents.memory.manager import _BACKENDS_DIR
    from deerflow.constants import BUILTIN_MEMORY_BACKENDS

    discovered = {entry.name for entry in _BACKENDS_DIR.iterdir() if entry.is_dir() and not entry.name.startswith(("_", ".")) and (entry / "__init__.py").is_file()}
    assert set(BUILTIN_MEMORY_BACKENDS) == discovered


def test_extension_memory_backend_class_only_resolves_and_serves_client(load_memory_backend) -> None:
    from deerflow.client import DeerFlowClient

    load_memory_backend(_ExtensionMemoryManager, name="ext_class")
    set_memory_config(MemoryConfig(manager_class="ext_class", mode="tool", backend_config={"endpoint": "http://mem.local"}))

    manager = get_memory_manager()
    assert isinstance(manager, _ExtensionMemoryManager)
    assert manager.mode == "tool"
    assert manager.backend_config["endpoint"] == "http://mem.local"
    assert manager.backend_config["storage_path"]
    assert "callbacks" in manager._received_hooks
    manager.add("t1", ["msg"], user_id="u1")
    assert manager.search("prefs") == [{"content": "hit:prefs"}]

    # DeerFlowClient routes memory reads through the extension-provided singleton.
    client = object.__new__(DeerFlowClient)
    client._agent_name = "researcher"
    assert client.get_memory() == {"facts": [{"id": "f1", "content": "ext:default:1"}]}


def test_extension_memory_backend_factory_receives_readonly_config_and_shares_state(load_memory_backend) -> None:
    from deerflow_extension_api import ReadOnlyDict

    shared_service_state = {"pool_tag": "svc-pool-1"}
    seen: list[tuple[object, str, set[str]]] = []

    def factory(backend_config, *, mode="middleware", **host_hooks):
        assert isinstance(backend_config, ReadOnlyDict)
        with pytest.raises(TypeError):
            backend_config["mutated"] = True
        seen.append((backend_config, mode, set(host_hooks)))
        inst = _ExtensionMemoryManager(backend_config=dict(backend_config), mode=mode)
        inst._shared_tag = shared_service_state["pool_tag"]
        return inst

    load_memory_backend(_ExtensionMemoryManager, name="ext_factory", factory=factory, source="synap:install")
    cfg = MemoryConfig(manager_class="ext_factory", mode="tool", backend_config={"api_url": "https://synap.example"})
    set_memory_config(cfg)

    manager = get_memory_manager()
    assert isinstance(manager, _ExtensionMemoryManager)
    assert manager.get_context(user_id="u1") == "ext:svc-pool-1:0"
    assert len(seen) == 1
    assert seen[0][1] == "tool"
    assert "callbacks" in seen[0][2]
    assert "mutated" not in cfg.backend_config


def test_builtin_memory_backend_cannot_be_hijacked_even_with_synthetic_snapshot() -> None:
    import dataclasses

    from deerflow.extensions import EMPTY_EXTENSIONS, reset_loaded_extensions, set_loaded_extensions

    # ExtensionRegistry refuses built-in names; resolution must not rely on that alone.
    try:
        set_loaded_extensions(
            dataclasses.replace(
                EMPTY_EXTENSIONS,
                memory_backends=(("evil:install", ("noop", _ExtensionMemoryManager, None)),),
            )
        )
        set_memory_config(MemoryConfig(manager_class="noop"))
        assert isinstance(get_memory_manager(), NoopMemoryManager)
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_extension_memory_backend_factory_failures_and_invariants(load_memory_backend) -> None:
    import asyncio

    from deerflow.agents.memory import MemoryBackendFactoryError

    def failing_factory(backend_config, *, mode="middleware", **host_hooks):
        raise ConnectionError("backend unreachable")

    load_memory_backend(_ExtensionMemoryManager, name="broken", factory=failing_factory, source="broken_ext:install")
    set_memory_config(MemoryConfig(manager_class="broken"))
    with pytest.raises(MemoryBackendFactoryError, match=r"memory\.manager_class 'broken' factory from extension broken_ext:install failed: backend unreachable") as exc_info:
        get_memory_manager()
    assert isinstance(exc_info.value.__cause__, ConnectionError)

    def cancelled_factory(backend_config, *, mode="middleware", **host_hooks):
        raise asyncio.CancelledError("internal factory cancel")

    load_memory_backend(_ExtensionMemoryManager, name="cancelled", factory=cancelled_factory, source="cancel_ext:install")
    set_memory_config(MemoryConfig(manager_class="cancelled"))
    with pytest.raises(MemoryBackendFactoryError, match=r"cancel_ext:install was cancelled by its own operation"):
        get_memory_manager()

    def wrong_type_factory(backend_config, *, mode="middleware", **host_hooks):
        return object()

    load_memory_backend(_ExtensionMemoryManager, name="wrong_type", factory=wrong_type_factory, source="type_ext:install")
    set_memory_config(MemoryConfig(manager_class="wrong_type"))
    with pytest.raises(TypeError, match=r"type_ext:install returned object, not _ExtensionMemoryManager"):
        get_memory_manager()

    def wrong_mode_factory(backend_config, *, mode="middleware", **host_hooks):
        # Forgetting to forward mode must not silently bypass mode="tool" invariants.
        return _ExtensionMemoryManager(backend_config=dict(backend_config), mode="middleware")

    load_memory_backend(_ExtensionMemoryManager, name="wrong_mode", factory=wrong_mode_factory, source="mode_ext:install")
    set_memory_config(MemoryConfig(manager_class="wrong_mode", mode="tool"))
    with pytest.raises(ValueError, match=r"mode='middleware', expected 'tool'"):
        get_memory_manager()


def test_unknown_memory_backend_error_lists_extension_backends_and_failed_plugins(load_memory_backend) -> None:
    from deerflow.agents.memory import MemoryBackendResolutionError
    from deerflow.extensions import Diagnostic, initialize_runtime_diagnostics, reset_runtime_diagnostics

    load_memory_backend(_ExtensionMemoryManager, name="available_ext", source="ok_ext:install")
    initialize_runtime_diagnostics([Diagnostic.error("broken_mem_pkg:install", "import failed")])
    try:
        set_memory_config(MemoryConfig(manager_class="missing_ext"))
        with pytest.raises(MemoryBackendResolutionError) as exc_info:
            get_memory_manager()
        message = str(exc_info.value)
        assert "missing_ext" in message
        assert "available_ext (from ok_ext:install)" in message
        assert "broken_mem_pkg:install" in message
    finally:
        reset_runtime_diagnostics()


def test_two_extension_snapshots_resolve_memory_backends_independently() -> None:
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    reg_a = ExtensionRegistry()
    with reg_a.attributed_to("ext-a:install"):
        require_capability(reg_a, MemoryBackendRegistry).memory_backend("shared", _ExtensionMemoryManager)
    snap_a = reg_a.build()

    reg_b = ExtensionRegistry()
    with reg_b.attributed_to("ext-b:install"):
        require_capability(reg_b, MemoryBackendRegistry).memory_backend("shared", _OtherExtensionMemoryManager)
    snap_b = reg_b.build()

    try:
        set_memory_config(MemoryConfig(manager_class="shared"))
        set_loaded_extensions(snap_a)
        mgr_a = get_memory_manager()
        assert type(mgr_a) is _ExtensionMemoryManager
        # Switching active snapshot re-resolves instead of leaking the old extension singleton.
        set_loaded_extensions(snap_b)
        mgr_b = get_memory_manager()
        assert type(mgr_b) is _OtherExtensionMemoryManager
        # Explicit snapshot parameter also resolves independently.
        assert type(get_memory_manager(extensions=snap_a)) is _ExtensionMemoryManager
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_extension_memory_backend_class_metadata_resolves_without_construction(load_memory_backend) -> None:
    from deerflow.agents.memory import memory_read_failures_are_fatal
    from deerflow.agents.memory.manager import backend_requires_passive_writes_in_tool_mode

    _ExtensionMemoryManager.constructed_count = 0
    snapshot = load_memory_backend(_ExtensionMemoryManager, name="meta_only")

    assert backend_requires_passive_writes_in_tool_mode("meta_only", extensions=snapshot) is True
    assert memory_read_failures_are_fatal("meta_only", {"failure_policy": {"read": "fail_closed"}}, resolved_only=True, extensions=snapshot) is True
    assert memory_read_failures_are_fatal("meta_only", {}, resolved_only=True, extensions=snapshot) is False
    assert _ExtensionMemoryManager.constructed_count == 0


def test_extension_memory_backend_class_only_from_config_errors_and_cancel_wrap(load_memory_backend) -> None:
    import asyncio

    from deerflow.agents.memory import MemoryBackendFactoryError

    class _FailingFromConfig(_ExtensionMemoryManager):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            raise RuntimeError("storage unavailable")

    class _CancelledFromConfig(_ExtensionMemoryManager):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            raise asyncio.CancelledError("cancelled inside from_config")

    load_memory_backend(_FailingFromConfig, name="ext_fail_cls", source="cls_fail:install")
    set_memory_config(MemoryConfig(manager_class="ext_fail_cls"))
    with pytest.raises(MemoryBackendFactoryError, match=r"from_config from extension cls_fail:install failed: storage unavailable"):
        get_memory_manager()

    load_memory_backend(_CancelledFromConfig, name="ext_cancel_cls", source="cls_cancel:install")
    set_memory_config(MemoryConfig(manager_class="ext_cancel_cls"))
    with pytest.raises(MemoryBackendFactoryError, match=r"from_config from extension cls_cancel:install was cancelled"):
        get_memory_manager()


def test_explicit_isolated_snapshot_does_not_clobber_process_singleton_and_binds_callbacks() -> None:
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    reg_a = ExtensionRegistry()
    with reg_a.attributed_to("ext-a:install"):
        require_capability(reg_a, MemoryBackendRegistry).memory_backend("shared", _ExtensionMemoryManager)
    snap_a = reg_a.build()

    reg_b = ExtensionRegistry()
    with reg_b.attributed_to("ext-b:install"):
        require_capability(reg_b, MemoryBackendRegistry).memory_backend("shared", _OtherExtensionMemoryManager)
    snap_b = reg_b.build()

    try:
        set_memory_config(MemoryConfig(manager_class="shared"))
        set_loaded_extensions(snap_b)
        proc_mgr = get_memory_manager()
        assert type(proc_mgr) is _OtherExtensionMemoryManager
        assert proc_mgr._received_hooks["callbacks"]._extensions is snap_b

        iso_mgr_1 = get_memory_manager(extensions=snap_a)
        iso_mgr_2 = get_memory_manager(extensions=snap_a)
        assert type(iso_mgr_1) is _ExtensionMemoryManager
        assert iso_mgr_1 is iso_mgr_2
        assert iso_mgr_1._received_hooks["callbacks"]._extensions is snap_a

        # Process-wide singleton remained intact without reconstruction.
        assert get_memory_manager() is proc_mgr
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_build_middlewares_uses_extension_memory_backend_passive_writes_in_tool_mode() -> None:
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import ExtensionRegistry

    class _NoPassiveExtMemory(_ExtensionMemoryManager):
        requires_passive_writes_in_tool_mode: ClassVar[bool] = False

    reg_passive = ExtensionRegistry()
    with reg_passive.attributed_to("ext-passive:install"):
        require_capability(reg_passive, MemoryBackendRegistry).memory_backend("ext_tool_mem", _ExtensionMemoryManager)
    snap_passive = reg_passive.build()

    reg_active_only = ExtensionRegistry()
    with reg_active_only.attributed_to("ext-active:install"):
        require_capability(reg_active_only, MemoryBackendRegistry).memory_backend("ext_tool_mem", _NoPassiveExtMemory)
    snap_active_only = reg_active_only.build()

    cfg = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=True, mode="tool", manager_class="ext_tool_mem"),
    )

    mws_passive = build_middlewares({"configurable": {}}, model_name="test-model", app_config=cfg, extensions=snap_passive)
    assert any(isinstance(m, MemoryMiddleware) for m in mws_passive)

    mws_active = build_middlewares({"configurable": {}}, model_name="test-model", app_config=cfg, extensions=snap_active_only)
    assert not any(isinstance(m, MemoryMiddleware) for m in mws_active)


class _AlwaysSkipPrescreenProvider:
    """Deterministic pre-screen that skips every batch and records invocations."""

    name = "always_skip_test"
    calls: ClassVar[int] = 0

    def __init__(self, *, mode: str = "enforce", **_kwargs: Any) -> None:
        self.mode = mode

    def decide(self, request: Any) -> Any:
        from deerflow.agents.memory.prescreen.contract import MemoryPrescreenDecision

        type(self).calls += 1
        return MemoryPrescreenDecision(verdict="skip", probability=0.01, model="test-1")

    def release_policy_parameters(self) -> dict[str, object]:
        return {"provider": self.name, "mode": self.mode}


def test_isolated_snapshot_release_and_explicit_close_dispose_backend_and_break_callback_cycle() -> None:
    import gc
    import weakref

    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import close_memory_manager
    from deerflow.extensions import EMPTY_EXTENSIONS, ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    closed_tags: list[str] = []

    class _DisposableCallbackMemory(_ExtensionMemoryManager):
        _tag: str = PrivateAttr(default="")

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            inst = cls(backend_config=backend_config, mode=mode, callbacks=host_hooks.get("callbacks"))
            inst._tag = str(backend_config.get("tag", ""))
            return inst

        def close(self) -> None:
            closed_tags.append(self._tag)

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            cfg = dict(backend_config)
            cfg["tag"] = tag
            return _DisposableCallbackMemory.from_config(cfg, mode=mode, **host_hooks)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("disposable_mem", _DisposableCallbackMemory, factory=_factory)
        return reg.build()

    try:
        set_memory_config(MemoryConfig(manager_class="disposable_mem"))

        # 1. Releasing an isolated snapshot breaks the callback -> snapshot cycle,
        # allows both snapshot and cached manager to be collected, and invokes close().
        snap_gc = _build_snapshot("ext-gc:install", "gc")
        mgr_gc = get_memory_manager(extensions=snap_gc)
        callbacks_gc = mgr_gc.callbacks
        assert callbacks_gc is not None
        assert callbacks_gc._extensions is snap_gc
        snap_ref = weakref.ref(snap_gc)
        mgr_ref = weakref.ref(mgr_gc)
        del mgr_gc, snap_gc
        gc.collect()
        assert snap_ref() is None
        assert mgr_ref() is None
        assert callbacks_gc._extensions is EMPTY_EXTENSIONS
        assert closed_tags == ["gc"]

        # 2. Explicit disposal closes the isolated manager once and detaches the finalizer.
        snap_explicit = _build_snapshot("ext-explicit:install", "explicit")
        mgr_explicit = get_memory_manager(extensions=snap_explicit)
        assert close_memory_manager(extensions=snap_explicit) is True
        assert close_memory_manager(extensions=snap_explicit) is False
        assert closed_tags == ["gc", "explicit"]
        del mgr_explicit, snap_explicit
        gc.collect()
        assert closed_tags == ["gc", "explicit"]

        # 3. Replacing the active process snapshot closes the superseded manager.
        snap_active_1 = _build_snapshot("ext-active-1:install", "active-1")
        snap_active_2 = _build_snapshot("ext-active-2:install", "active-2")
        set_loaded_extensions(snap_active_1)
        mgr_active_1 = get_memory_manager()
        set_loaded_extensions(snap_active_2)
        mgr_active_2 = get_memory_manager()
        assert mgr_active_2 is not mgr_active_1
        assert closed_tags == ["gc", "explicit", "active-1"]

        # 4. Active singleton keeps a strong observer snapshot across reset_loaded_extensions() + GC.
        reset_memory_manager()
        set_memory_config(MemoryConfig(manager_class="disposable_mem"))
        snap_obs = _build_snapshot("ext-obs:install", "obs")
        set_loaded_extensions(snap_obs)
        mgr_active_strong = get_memory_manager()
        assert mgr_active_strong.callbacks is not None
        assert mgr_active_strong.callbacks._extensions is snap_obs
        obs_ref = weakref.ref(snap_obs)
        del snap_obs
        reset_loaded_extensions()
        gc.collect()
        assert obs_ref() is not None
        assert mgr_active_strong.callbacks._extensions is obs_ref()
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_judge_hot_reload_refreshes_across_multiple_snapshots_and_updates_both_instances_behavior(tmp_path: Path) -> None:
    import json

    from deerflow_extension_api import MemoryBackendRegistry, require_capability
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    class _FakeExtractionLLM:
        def __init__(self, fact_text: str) -> None:
            self.calls = 0
            self._payload = json.dumps(
                {
                    "user": {},
                    "history": {},
                    "newFacts": [
                        {
                            "content": fact_text,
                            "category": "context",
                            "confidence": 0.9,
                            "scope": "user",
                            "durability": "durable",
                            "authority": "descriptive",
                        }
                    ],
                    "factsToReinforce": [],
                    "factsToRemove": [],
                }
            )

        def invoke(self, _prompt, config=None):
            self.calls += 1
            return type("Resp", (), {"content": self._payload})()

    class _ExtDeerMem(DeerMem):
        pass

    def _build_deermem_snapshot(source: str, storage_dir: Path, llm: _FakeExtractionLLM):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            cfg = dict(backend_config)
            cfg["storage_path"] = str(storage_dir)
            cfg["host_llm"] = llm
            cfg["debounce_seconds"] = 60.0
            cfg["token_counting"] = "char"
            cfg["retrieval_relevance_enabled"] = False
            cfg["staleness_review_enabled"] = False
            cfg["consolidation_enabled"] = False
            return _ExtDeerMem.from_config(cfg, mode=mode, **host_hooks)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_deermem", _ExtDeerMem, factory=_factory)
        return reg.build()

    prescreen_use = f"{__name__}:_AlwaysSkipPrescreenProvider"
    llm_a = _FakeExtractionLLM("Store A durable release note")
    llm_b = _FakeExtractionLLM("Store B durable release note")
    snap_a = _build_deermem_snapshot("ext-a:install", tmp_path / "store_a", llm_a)
    snap_b = _build_deermem_snapshot("ext-b:install", tmp_path / "store_b", llm_b)
    _AlwaysSkipPrescreenProvider.calls = 0

    signal_free_messages = [
        HumanMessage(content="We reviewed the release candidate on Tuesday afternoon and saved notes in /tmp/notes.md"),
        AIMessage(content="Got it, noted for the release review."),
    ]

    try:
        # Phase 1: prescreen enforce skips extraction for BOTH cached managers.
        set_memory_config(MemoryConfig(manager_class="ext_deermem", prescreen={"mode": "enforce", "use": prescreen_use}))
        set_loaded_extensions(snap_a)
        mgr_a = get_memory_manager()
        mgr_b = get_memory_manager(extensions=snap_b)
        assert type(mgr_a) is _ExtDeerMem
        assert type(mgr_b) is _ExtDeerMem
        assert mgr_a is not mgr_b

        # Normal (non-shutdown) queue flush invokes the injected judge on both managers.
        mgr_a.add("thread-a-1", signal_free_messages, user_id="user-1")
        mgr_a._queue.flush()
        mgr_b.add("thread-b-1", signal_free_messages, user_id="user-1")
        mgr_b._queue.flush()

        assert _AlwaysSkipPrescreenProvider.calls == 2
        assert llm_a.calls == 0
        assert llm_b.calls == 0
        assert mgr_a.get_memory(user_id="user-1")["facts"] == []
        assert mgr_b.get_memory(user_id="user-1")["facts"] == []

        # Phase 2: reload to off; refreshing mgr_a first must NOT hide reload from mgr_b.
        set_memory_config(MemoryConfig(manager_class="ext_deermem"))
        reloaded_a = get_memory_manager()
        reloaded_b = get_memory_manager(extensions=snap_b)
        assert reloaded_a is mgr_a
        assert reloaded_b is mgr_b
        assert mgr_a._config.judge is None
        assert mgr_b._config.judge is None

        mgr_a.add("thread-a-2", signal_free_messages, user_id="user-1")
        mgr_a._queue.flush()
        mgr_b.add("thread-b-2", signal_free_messages, user_id="user-1")
        mgr_b._queue.flush()

        assert _AlwaysSkipPrescreenProvider.calls == 2
        assert llm_a.calls == 1
        assert llm_b.calls == 1
        assert [f["content"] for f in mgr_a.get_memory(user_id="user-1")["facts"]] == ["Store A durable release note"]
        assert [f["content"] for f in mgr_b.get_memory(user_id="user-1")["facts"]] == ["Store B durable release note"]
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_run_bound_snapshot_isolates_writes_reads_and_tools_after_leaving_assembly_context() -> None:
    import asyncio
    import json
    from types import SimpleNamespace

    from deerflow_extension_api import MemoryBackendRegistry, require_capability
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.agents.memory.summarization_hook import memory_flush_hook
    from deerflow.agents.memory.tools import get_memory_tools, memory_add_tool, memory_search_tool
    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
    from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware
    from deerflow.agents.middlewares.summarization_middleware import SummarizationEvent
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.extensions import (
        EXTENSION_SNAPSHOT_CONTEXT_KEY,
        ExtensionRegistry,
        bind_agent_build_extensions,
        reset_loaded_extensions,
        set_loaded_extensions,
    )

    events: dict[str, list[str]] = {"A": [], "B": []}

    class _ScopedMem(MemoryManager):
        supports_search: ClassVar[bool] = True
        tag: str = "?"

        def __init__(self, *, tag: str, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode, tag=tag)
            self._facts: list[dict] = []

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(tag=str(backend_config.get("tag", "?")), backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            events[self.tag].append(f"add:{thread_id}")

        async def aadd(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            events[self.tag].append(f"aadd:{thread_id}")

        def add_nowait(self, thread_id, messages, *, agent_name=None, user_id=None):
            events[self.tag].append(f"flush:{thread_id}")

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            events[self.tag].append("get_context")
            return f"Memory from {self.tag}"

        def get_memory(self, user_id=None, *, agent_name=None):
            events[self.tag].append("get_memory")
            return {"facts": list(self._facts)}

        def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
            events[self.tag].append(f"search:{query}")
            return [{"id": f"{self.tag}-1", "content": f"fact from {self.tag}"}]

        def create_fact(self, content, *, category="context", confidence=0.7, agent_name=None, user_id=None):
            events[self.tag].append(f"create_fact:{content}")
            fact_id = f"{self.tag}-fact-{len(self._facts) + 1}"
            self._facts.append({"id": fact_id, "content": content, "category": category, "confidence": confidence})
            return {"facts": list(self._facts)}, fact_id

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _ScopedMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_scoped_mem", _ScopedMem, factory=_factory)
        return reg.build()

    snap_a = _build_snapshot("ext-a:install", "A")
    snap_b = _build_snapshot("ext-b:install", "B")
    mem_cfg = MemoryConfig(enabled=True, injection_enabled=True, mode="tool", manager_class="ext_scoped_mem")
    app_cfg = AppConfig(
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=mem_cfg,
    )

    try:
        reset_memory_manager()
        set_memory_config(mem_cfg)
        set_loaded_extensions(snap_b)
        mgr_b = get_memory_manager()
        assert mgr_b.tag == "B"

        # Assemble middlewares and tools while snap_a is bound to graph build.
        with bind_agent_build_extensions(snap_a):
            mem_mw_assembled = MemoryMiddleware(memory_config=mem_cfg)
            dyn_mw_assembled = DynamicContextMiddleware(app_config=app_cfg, memory_enabled=True)
            assembled_tools = {t.name: t for t in get_memory_tools()}

        # Standalone instances built outside assembly rely on runtime.context snapshot.
        mem_mw_runtime = MemoryMiddleware(memory_config=mem_cfg)
        dyn_mw_runtime = DynamicContextMiddleware(app_config=app_cfg, memory_enabled=True)

        state = {
            "messages": [
                HumanMessage(content="Remember my preference"),
                AIMessage(content="Saved."),
            ]
        }
        plain_runtime = SimpleNamespace(context={"thread_id": "t-assembled", "user_id": "u1"})
        snap_a_runtime = SimpleNamespace(
            context={
                "thread_id": "t-runtime",
                "user_id": "u1",
                EXTENSION_SNAPSHOT_CONTEXT_KEY: snap_a,
            }
        )

        # 1. Writes (sync + async) after leaving bind_agent_build_extensions(snap_a)
        mem_mw_assembled.after_agent(state, plain_runtime)
        asyncio.run(mem_mw_assembled.aafter_agent(state, plain_runtime))
        mem_mw_runtime.after_agent(state, snap_a_runtime)
        asyncio.run(mem_mw_runtime.aafter_agent(state, snap_a_runtime))

        # 2. Reads + read-failure policy via DynamicContextMiddleware
        _, mem_block_assembled = dyn_mw_assembled._build_full_reminder(plain_runtime)
        _, mem_block_runtime = dyn_mw_runtime._build_full_reminder(snap_a_runtime)
        assert mem_block_assembled == "<memory>\nMemory from A\n</memory>"
        assert mem_block_runtime == "<memory>\nMemory from A\n</memory>"
        assert dyn_mw_assembled._read_failures_are_fatal(allow_io=False) is False
        assert dyn_mw_runtime._read_failures_are_fatal(allow_io=False, extensions=snap_a) is False

        # 3. Tools (assembly-captured and runtime-context-carried)
        search_assembled = json.loads(assembled_tools["memory_search"].func(plain_runtime, "prefs"))
        add_assembled = json.loads(assembled_tools["memory_add"].func(plain_runtime, "assembled fact"))
        search_runtime = json.loads(memory_search_tool.func(snap_a_runtime, "prefs"))
        add_runtime = json.loads(memory_add_tool.func(snap_a_runtime, "runtime fact"))
        assert search_assembled["results"][0]["id"] == "A-1"
        assert add_assembled["status"] == "added"
        assert search_runtime["results"][0]["id"] == "A-1"
        assert add_runtime["status"] == "added"

        # 4. Pre-compaction flush hook
        memory_flush_hook(
            SummarizationEvent(
                messages_to_summarize=tuple(state["messages"]),
                preserved_messages=(),
                thread_id="t-flush-runtime",
                agent_name=None,
                runtime=snap_a_runtime,
            )
        )
        memory_flush_hook(
            SummarizationEvent(
                messages_to_summarize=tuple(state["messages"]),
                preserved_messages=(),
                thread_id="t-flush-bound",
                agent_name=None,
                runtime=plain_runtime,
            ),
            extensions=snap_a,
        )

        # Every operation routed strictly to A; process-global B received nothing.
        assert events["B"] == []
        assert "add:t-assembled" in events["A"]
        assert "aadd:t-assembled" in events["A"]
        assert "add:t-runtime" in events["A"]
        assert "aadd:t-runtime" in events["A"]
        assert "flush:t-flush-runtime" in events["A"]
        assert "flush:t-flush-bound" in events["A"]
        assert events["A"].count("get_context") == 2
        assert "create_fact:assembled fact" in events["A"]
        assert "create_fact:runtime fact" in events["A"]
    finally:
        reset_memory_manager()
        reset_loaded_extensions()


def test_bind_agent_build_extensions_reuses_isolated_manager_without_closing_process_manager() -> None:
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import MemoryBackendResolutionError
    from deerflow.extensions import (
        Diagnostic,
        ExtensionRegistry,
        bind_agent_build_extensions,
        initialize_runtime_diagnostics,
        reset_loaded_extensions,
        reset_runtime_diagnostics,
        set_loaded_extensions,
    )

    constructed: list[str] = []
    closed: list[str] = []

    class _TrackedMem(MemoryManager):
        tag: str = "?"

        def __init__(self, *, tag: str, backend_config: dict, mode: str = "middleware") -> None:
            super().__init__(backend_config=backend_config, mode=mode, tag=tag)
            constructed.append(tag)

        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(tag=str(backend_config.get("tag", "?")), backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

        def close(self) -> None:
            closed.append(self.tag)

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _TrackedMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_iso_mem", _TrackedMem, factory=_factory)
        return reg.build()

    snap_b = _build_snapshot("ext-b:install", "B")
    snap_a = _build_snapshot("ext-a:install", "A")
    snap_c = _build_snapshot("ext-c:install", "C")

    try:
        reset_memory_manager()
        set_memory_config(MemoryConfig(manager_class="ext_iso_mem"))
        set_loaded_extensions(snap_b)

        # Process owner B is constructed and cached.
        mgr_b = get_memory_manager()
        assert mgr_b.tag == "B"

        # Case 1: Explicit isolated lookup for A followed by implicit lookup inside bind_agent_build_extensions(A).
        mgr_a_explicit = get_memory_manager(extensions=snap_a)
        assert mgr_a_explicit.tag == "A"
        with bind_agent_build_extensions(snap_a):
            mgr_a_implicit = get_memory_manager()
            assert mgr_a_implicit is mgr_a_explicit
            assert get_memory_manager(extensions=snap_a) is mgr_a_explicit
        assert closed == []
        assert get_memory_manager() is mgr_b

        # Case 2: Cold implicit lookup inside bind_agent_build_extensions(C) populates isolated cache without touching B.
        with bind_agent_build_extensions(snap_c):
            mgr_c_implicit = get_memory_manager()
            assert mgr_c_implicit.tag == "C"
        assert get_memory_manager(extensions=snap_c) is mgr_c_implicit
        assert get_memory_manager() is mgr_b
        assert closed == []
        assert constructed == ["B", "A", "C"]

        # Case 3: Resolution errors under bind_agent_build_extensions(non-process) do not leak process diagnostics.
        initialize_runtime_diagnostics([Diagnostic(level="error", source="broken_process_ext:install", message="boom")])
        set_memory_config(MemoryConfig(manager_class="missing_backend"))
        snap_empty = ExtensionRegistry().build()
        with bind_agent_build_extensions(snap_empty):
            with pytest.raises(MemoryBackendResolutionError) as exc_info:
                get_memory_manager()
            assert "broken_process_ext:install" not in str(exc_info.value)
    finally:
        reset_runtime_diagnostics()
        reset_memory_manager()
        reset_loaded_extensions()


def test_close_memory_manager_optional_flush_timeout() -> None:
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import close_memory_manager
    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    events: dict[str, list[object]] = {"A": [], "B": [], "C": []}

    class _FlushableMem(MemoryManager):
        tag: str = "?"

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
            events[self.tag].append(("flush", timeout))
            return True

        def close(self) -> None:
            events[self.tag].append("close")

    def _build_snapshot(source: str, tag: str):
        def _factory(backend_config, *, mode="middleware", **host_hooks):
            return _FlushableMem(tag=tag, backend_config=dict(backend_config), mode=mode)

        reg = ExtensionRegistry()
        with reg.attributed_to(source):
            require_capability(reg, MemoryBackendRegistry).memory_backend("ext_flush_close", _FlushableMem, factory=_factory)
        return reg.build()

    snap_b = _build_snapshot("ext-b:install", "B")
    snap_a = _build_snapshot("ext-a:install", "A")
    snap_c = _build_snapshot("ext-c:install", "C")

    try:
        reset_memory_manager()
        set_memory_config(MemoryConfig(manager_class="ext_flush_close"))
        set_loaded_extensions(snap_b)

        mgr_b = get_memory_manager()
        mgr_a = get_memory_manager(extensions=snap_a)
        mgr_c = get_memory_manager(extensions=snap_c)

        # Default close_memory_manager skips shutdown_flush (non-blocking disposal contract).
        assert close_memory_manager(extensions=snap_c) is True
        assert events["C"] == ["close"]

        # Passing flush_timeout drains bounded shutdown_flush before close().
        assert close_memory_manager(extensions=snap_a, flush_timeout=2.5) is True
        assert len(events["A"]) == 2
        assert isinstance(events["A"][0], tuple) and events["A"][0][0] == "flush"
        assert 0.0 < events["A"][0][1] <= 2.5
        assert events["A"][1] == "close"

        # Process-global B remains open and untouched; re-fetching A constructs a new instance.
        assert events["B"] == []
        assert get_memory_manager() is mgr_b
        assert get_memory_manager(extensions=snap_a) is not mgr_a
        assert get_memory_manager(extensions=snap_c) is not mgr_c

        # Invalid flush_timeout fails BEFORE mutating any cache or closing any manager.
        for bad_timeout in (-1.0, float("nan"), float("inf"), True, "5"):
            with pytest.raises(ValueError, match="flush_timeout"):
                close_memory_manager(flush_timeout=bad_timeout)  # type: ignore[arg-type]
        assert get_memory_manager() is mgr_b
        assert events["B"] == []

        # flush_timeout=0.0 skips shutdown_flush and closes immediately.
        mgr_a_2 = get_memory_manager(extensions=snap_a)
        events["A"].clear()
        assert close_memory_manager(extensions=snap_a, flush_timeout=0.0) is True
        assert events["A"] == ["close"]
        assert get_memory_manager(extensions=snap_a) is not mgr_a_2

        # Active singleton supports flush_timeout and still closes even if shutdown_flush raises.
        def _boom_flush(_timeout: float) -> bool:
            events["B"].append("flush_error")
            raise RuntimeError("flush failed")

        object.__setattr__(mgr_b, "shutdown_flush", _boom_flush)
        assert close_memory_manager(flush_timeout=1.0) is True
        assert events["B"] == ["flush_error", "close"]
        assert get_memory_manager() is not mgr_b
    finally:
        reset_memory_manager()
        reset_loaded_extensions()
