"""Unit tests for the session capability scope contract."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from deerflow.capabilities.scope import (
    CAPABILITY_SCOPE_CONTEXT_KEY,
    THREAD_CAPABILITY_SCOPE_METADATA_KEY,
    CapabilityScope,
    normalize_scope_selection,
    parse_capability_scope,
    resolve_thread_capability_scope,
    scope_from_run_config,
    scope_from_thread_metadata,
)


def test_absent_metadata_means_no_scope() -> None:
    assert scope_from_thread_metadata({}) is None
    assert scope_from_thread_metadata(None) is None
    assert scope_from_thread_metadata("not-a-mapping") is None
    assert scope_from_run_config({}) is None
    assert scope_from_run_config({CAPABILITY_SCOPE_CONTEXT_KEY: None}) is None


def test_none_categories_inherit_the_available_set() -> None:
    scope = CapabilityScope()
    assert scope.narrow_skills(None) is None
    assert scope.narrow_skills({"a", "b"}) == {"a", "b"}
    assert scope.narrow_mcp_plugins(None) is None
    assert scope.narrow_mcp_plugins(["m1", "m2"]) == ["m1", "m2"]


def test_explicit_empty_categories_deny_everything() -> None:
    scope = CapabilityScope(skills=frozenset(), mcp_plugins=frozenset())
    assert scope.narrow_skills(None) == set()
    assert scope.narrow_skills({"a"}) == set()
    assert scope.narrow_mcp_plugins(None) == []
    assert scope.narrow_mcp_plugins(["m1"]) == []


def test_scope_intersects_the_agent_allowlist() -> None:
    scope = CapabilityScope(skills=frozenset({"b", "c"}), mcp_plugins=frozenset({"m2", "m3"}))
    assert scope.narrow_skills({"a", "b"}) == {"b"}
    assert scope.narrow_skills(None) == {"b", "c"}
    assert scope.narrow_mcp_plugins(["m1", "m2"]) == ["m2"]
    assert scope.narrow_mcp_plugins(None) == ["m2", "m3"]


def test_metadata_round_trip_is_canonical_and_json_safe() -> None:
    scope = CapabilityScope(skills=frozenset({"b", "a"}), mcp_plugins=None)
    assert scope.to_metadata() == {"skills": ["a", "b"], "mcp_plugins": None}
    parsed = scope_from_thread_metadata({THREAD_CAPABILITY_SCOPE_METADATA_KEY: scope.to_metadata()})
    assert parsed == CapabilityScope(skills=frozenset({"a", "b"}), mcp_plugins=None)


def test_run_config_scope_is_read_from_the_server_owned_key() -> None:
    parsed = scope_from_run_config({CAPABILITY_SCOPE_CONTEXT_KEY: {"skills": ["a"], "mcp_plugins": []}})
    assert parsed == CapabilityScope(skills=frozenset({"a"}), mcp_plugins=frozenset())


@pytest.mark.parametrize(
    "value",
    [
        "not-an-object",
        ["skills"],
        {"skills": "a"},
        {"skills": ["a", 3]},
        {"skills": [""]},
        {"skills": ["x" * 257]},
        {"skills": [f"s{i}" for i in range(513)]},
        # A mistyped category must not silently widen to the global set.
        {"skill": ["a"]},
    ],
)
def test_malformed_scope_fails_closed(value) -> None:
    scope = parse_capability_scope(value)
    assert scope == CapabilityScope(skills=frozenset(), mcp_plugins=frozenset())


def test_malformed_scope_logs_without_echoing_the_value(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        parse_capability_scope({"skills": ["secret-value", 1]})
    assert "secret-value" not in caplog.text


def test_malformed_stored_scope_fails_closed_through_metadata() -> None:
    scope = scope_from_thread_metadata({THREAD_CAPABILITY_SCOPE_METADATA_KEY: {"skills": "oops"}})
    assert scope == CapabilityScope(skills=frozenset(), mcp_plugins=frozenset())


def test_normalize_scope_selection_deduplicates_and_bounds() -> None:
    selection = normalize_scope_selection(["a", "a", "b"], ["m1", "m1"])
    assert selection == CapabilityScope(skills=frozenset({"a", "b"}), mcp_plugins=frozenset({"m1"}))
    assert normalize_scope_selection(None, None) == CapabilityScope()
    with pytest.raises(ValueError):
        normalize_scope_selection([f"s{i}" for i in range(513)], None)


@pytest.mark.asyncio
async def test_resolver_reads_the_thread_record() -> None:
    store = SimpleNamespace(get=AsyncMock(return_value={"metadata": {THREAD_CAPABILITY_SCOPE_METADATA_KEY: {"skills": ["a"], "mcp_plugins": None}}}))
    assert await resolve_thread_capability_scope(store, "thread-1") == {"skills": ["a"], "mcp_plugins": None}
    store.get.assert_awaited_once_with("thread-1")


@pytest.mark.asyncio
async def test_resolver_returns_none_for_an_unscoped_thread() -> None:
    store = SimpleNamespace(get=AsyncMock(return_value={"metadata": {}}))
    assert await resolve_thread_capability_scope(store, "thread-1") is None


@pytest.mark.asyncio
async def test_resolver_degrades_on_storage_failure(caplog) -> None:
    store = SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("database unavailable")))
    with caplog.at_level(logging.WARNING):
        assert await resolve_thread_capability_scope(store, "thread-1") is None
    assert "thread-1" in caplog.text
