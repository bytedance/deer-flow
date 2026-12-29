"""Conformance tests for the MemoryManager interface contract.

Pins the three-tier ABC + from_config + invariant validator + async a* +
callbacks surface so the contract stays stable as backends are added. The
centerpiece is ``_MinimalBackend`` (implements ONLY from_config + add +
get_context) -- it instantiates via the factory and runs with everything else
inherited, proving a new backend needs nothing else. That is the direct
evidence the optimization lowered onboarding cost (no full method surface, no
factory edit).

Each test resets the singleton + restores config so they are order-independent.
"""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest
from pydantic import PrivateAttr

from deerflow.agents.memory import (
    MemoryManager,
    get_memory_manager,
    memory_read_failures_are_fatal,
    reset_memory_manager,
)
from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config


class _MinimalBackend(MemoryManager):
    """Implements ONLY tier-1 (add/get_context) + from_config.

    Everything else inherits base defaults -- the minimal onboarding surface a
    new memory system needs. (No search, no management ops, no fact CRUD, no
    cache reload; ``supports_search`` stays False, so it cannot run in tool mode.)
    """

    _adds: list = PrivateAttr(default_factory=list)

    def add(self, thread_id, messages, *, agent_name=None, user_id=None, trace_id=None) -> None:
        self._adds.append((thread_id, user_id))

    def get_context(self, user_id, *, agent_name=None, thread_id=None, query=None) -> str:
        return f"ctx:{user_id}"

    @classmethod
    def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
        # Consumes nothing from host_hooks -- a truly minimal backend.
        return cls(backend_config=backend_config or {}, mode=mode)


@pytest.fixture(autouse=True)
def _isolate_memory_manager():
    orig = get_memory_config()
    reset_memory_manager()
    yield
    set_memory_config(orig)
    reset_memory_manager()


def test_minimal_backend_onboards_via_factory_with_only_add_get_context():
    """Centerpiece: a backend implementing ONLY from_config + add + get_context
    instantiates via the factory and runs -- all else inherits defaults. Direct
    evidence that onboarding cost dropped (no full method surface, no factory
    edit)."""
    set_memory_config(MemoryConfig(manager_class=f"{__name__}:_MinimalBackend"))
    manager = get_memory_manager()
    assert isinstance(manager, _MinimalBackend)

    # tier-1 works
    manager.add("t1", [], user_id="u1")
    assert manager._adds == [("t1", "u1")]
    assert manager.get_context("u1") == "ctx:u1"

    # tier-2 inherits defaults: add_nowait delegates to add; shutdown_flush=True;
    # the rest raise NotImplementedError.
    manager.add_nowait("t1", [], user_id="u1")
    assert manager._adds[-1] == ("t1", "u1")
    assert manager.shutdown_flush(1.0) is True
    with pytest.raises(NotImplementedError):
        manager.search("q")
    with pytest.raises(NotImplementedError):
        manager.get_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        manager.clear_memory(user_id="u")
    assert manager.cancel_by_agent("x", user_id="u") == 0
    with pytest.raises(NotImplementedError):
        manager.import_memory({}, user_id="u")
    with pytest.raises(NotImplementedError):
        manager.export_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        manager.delete_memory(user_id="u")

    # tier-3 inherits defaults: warm=None (nothing to warm); B-class no-op;
    # A-class (excl. warm) raise.
    assert manager.warm() is None
    assert manager.on_pre_compress([]) == ""
    assert manager.on_turn_start(1, None) is None
    with pytest.raises(NotImplementedError):
        manager.reload_memory(user_id="u")
    with pytest.raises(NotImplementedError):
        manager.create_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        manager.delete_fact("x", user_id="u")
    with pytest.raises(NotImplementedError):
        manager.update_fact("x", user_id="u")


def test_invariant_tool_mode_requires_search():
    """mode='tool' + a non-search backend raises at instantiation (the agent
    calls memory_search in tool mode, so a non-search backend is a
    misconfiguration -- fail fast). Middleware mode is fine for any backend."""
    with pytest.raises(ValueError):
        _MinimalBackend(backend_config={}, mode="tool")
    assert _MinimalBackend(backend_config={}, mode="middleware").mode == "middleware"


def test_invariant_tool_mode_factory_path_raises():
    """The invariant also fires on the factory path (mode='tool' + non-search
    backend configured via manager_class)."""
    set_memory_config(MemoryConfig(manager_class=f"{__name__}:_MinimalBackend", mode="tool"))
    with pytest.raises(ValueError):
        get_memory_manager()


class _SearchOverrideForgotFlag(_MinimalBackend):
    """Overrides search() but forgets supports_search=True (flag/impl drift)."""

    def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
        return []


class _FlagWithoutSearchOverride(_MinimalBackend):
    """Sets supports_search=True without overriding search() (flag/impl drift)."""

    supports_search = True


class _ConsistentSearchBackend(_MinimalBackend):
    """Overrides search() AND sets supports_search=True -- consistent, tool-OK."""

    supports_search = True

    def search(self, query, top_k=5, *, user_id=None, agent_name=None, category=None):
        return []


def test_invariant_supports_search_flag_must_match_override():
    """supports_search (ClassVar) must match whether search() is overridden, so
    the flag can't drift from the implementation -- caught at instantiation, not
    as a misleading tool-mode rejection (override-but-forgot-flag) or a runtime
    NotImplementedError on the first memory_search call (flag-without-override)."""
    with pytest.raises(ValueError, match="inconsistent"):
        _SearchOverrideForgotFlag(backend_config={})
    with pytest.raises(ValueError, match="inconsistent"):
        _FlagWithoutSearchOverride(backend_config={})


def test_invariant_consistent_search_backend_runs_in_tool_mode():
    """A backend that overrides search() AND sets supports_search=True is
    consistent and may run in tool mode (the override is the real capability;
    the flag agrees with it)."""
    manager = _ConsistentSearchBackend(backend_config={}, mode="tool")
    assert manager.mode == "tool"
    assert manager.search("q") == []


def test_async_defaults_delegate_to_sync():
    """a* methods default to the sync path (no concurrency benefit); a future
    async LLM client overrides without changing the contract."""
    manager = _MinimalBackend(backend_config={})
    asyncio.run(manager.aadd("t", [], user_id="u"))
    assert manager._adds == [("t", "u")]
    assert asyncio.run(manager.aget_context("u")) == "ctx:u"
    # asearch delegates to search -> raises (default) just like search.
    with pytest.raises(NotImplementedError):
        asyncio.run(manager.asearch("q"))


@pytest.mark.parametrize(
    ("backend_config", "expected"),
    [
        (None, False),
        ({}, False),
        ({"failure_policy": {"read": "fail_closed"}}, True),
        ({"failure_policy": {"read": "fail_open"}}, False),
        ({"failure_policy": {"read": "raise"}}, False),
        ({"failure_policy": None}, False),
        ({"failure_policy": "fail_closed"}, False),
        ({"failure_policy": []}, False),
    ],
)
def test_base_read_failure_policy_preserves_legacy_config(backend_config, expected):
    """A backend without a policy override keeps the prompt's legacy semantics."""
    assert _MinimalBackend(backend_config=backend_config).read_failures_are_fatal is expected
    assert memory_read_failures_are_fatal(f"{__name__}:_MinimalBackend", backend_config, resolved_only=True) is expected


def test_read_failure_capability_uses_requested_backend_config(
    monkeypatch: pytest.MonkeyPatch,
):
    set_memory_config(MemoryConfig(manager_class=f"{__name__}:_MinimalBackend"))
    manager = get_memory_manager()
    monkeypatch.setenv("OPENVIKING_API_KEY", "test-key")

    assert isinstance(manager, _MinimalBackend)
    assert (
        memory_read_failures_are_fatal(
            "openviking",
            {
                "owner_user_id": "alice",
                "failure_policy": {"read": "raise"},
            },
        )
        is True
    )


@pytest.mark.parametrize("selector", [f"{__name__}:_MinimalBackend", f"{__name__}._MinimalBackend", "not_loaded.backend:Manager"])
def test_resolved_policy_does_not_scan_or_import_backends(selector):
    """Loaded dotted backends work; unknown ones remain unknown without imports."""
    with (
        mock.patch("deerflow.agents.memory.manager._scan_backends") as scan,
        mock.patch("deerflow.agents.memory.manager.importlib.import_module") as import_module,
    ):
        result = memory_read_failures_are_fatal(selector, {}, resolved_only=True)
    assert result is (None if selector.startswith("not_loaded") else False)
    scan.assert_not_called()
    import_module.assert_not_called()


def test_resolved_policy_tracks_current_config_without_caching_boolean(monkeypatch):
    monkeypatch.setenv("OPENVIKING_API_KEY", "test-key")
    config = {"owner_user_id": "alice", "failure_policy": {"read": "fail_open"}}
    assert memory_read_failures_are_fatal("openviking", config, resolved_only=True) is None
    assert memory_read_failures_are_fatal("openviking", config) is False
    with mock.patch("deerflow.agents.memory.manager._scan_backends") as scan:
        assert memory_read_failures_are_fatal("openviking", config, resolved_only=True) is False
        config["failure_policy"]["read"] = "raise"
        assert memory_read_failures_are_fatal("openviking", config, resolved_only=True) is True
    scan.assert_not_called()


@pytest.mark.parametrize(
    ("manager_class", "backend_config", "api_key"),
    [
        pytest.param(
            "openviking",
            {
                "owner_user_id": "alice",
                "failure_policy": {"read": "raise"},
            },
            None,
            id="missing_openviking_api_key",
        ),
        pytest.param(
            "openviking",
            {
                "owner_user_id": "alice",
                "failure_policy": {"read": "invalid"},
            },
            "test-key",
            id="invalid_backend_config",
        ),
        pytest.param(
            "missing.backend:Manager",
            {},
            None,
            id="unknown_manager_class",
        ),
    ],
)
def test_read_failure_capability_fails_closed_when_policy_cannot_be_resolved(
    monkeypatch: pytest.MonkeyPatch,
    manager_class: str,
    backend_config: dict,
    api_key: str | None,
) -> None:
    if api_key is None:
        monkeypatch.delenv("OPENVIKING_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENVIKING_API_KEY", api_key)

    assert (
        memory_read_failures_are_fatal(
            manager_class,
            backend_config,
        )
        is True
    )
