"""Session-scoped narrowing of the skills and MCP capabilities a run may use.

The globally enabled set is the outer bound; a thread's scope can only remove
entries from it. Each category is independent:

- ``None`` — no narrowing for the category (inherit the global/custom-agent set)
- an explicit empty collection — no entries of the category

The scope is persisted in thread metadata and resolved by the Gateway at run
admission. It is a narrowing layer for user intent, not an authorization
system: skill visibility/activation policy and MCP credential policy still
apply, and the effective set is recomputed on every turn so permission or
enable-state changes take effect without rewriting stored scopes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

logger = logging.getLogger(__name__)

# Thread metadata key holding the persisted scope. Keep in sync with the
# Gateway thread metadata reserved-key set, which refuses client writes.
THREAD_CAPABILITY_SCOPE_METADATA_KEY: Final[str] = "deerflow_capability_scope"

# Server-owned run-config key. Gateway admission resolves the thread's stored
# scope into both ``configurable`` and ``context``; clients never supply it.
CAPABILITY_SCOPE_CONTEXT_KEY: Final[str] = "__deerflow_capability_scope"

_KNOWN_CATEGORIES: Final[frozenset[str]] = frozenset({"skills", "mcp_plugins"})
_MAX_ENTRIES: Final[int] = 512
_MAX_ENTRY_CHARS: Final[int] = 256


class _InvalidCapabilityScope(ValueError):
    """A stored or injected scope is structurally invalid."""


@dataclass(frozen=True)
class CapabilityScope:
    """A narrowing selection: ``None`` inherit, empty deny, otherwise subset."""

    skills: frozenset[str] | None = None
    mcp_plugins: frozenset[str] | None = None

    def narrow_skills(self, available: set[str] | None) -> set[str] | None:
        """Intersect an agent's skill allowlist (``None`` = all) with the scope."""
        if self.skills is None:
            return available
        if available is None:
            return set(self.skills)
        return available & self.skills

    def narrow_mcp_plugins(self, available: list[str] | None) -> list[str] | None:
        """Intersect an agent's MCP installation selection (``None`` = all)."""
        if self.mcp_plugins is None:
            return available
        if available is None:
            return sorted(self.mcp_plugins)
        return [item for item in available if item in self.mcp_plugins]

    def narrow_skill_list(self, available: list[str] | None) -> list[str] | None:
        """List form of :meth:`narrow_skills` for callers that preserve order."""
        if self.skills is None:
            return available
        if available is None:
            return sorted(self.skills)
        return [item for item in available if item in self.skills]

    def to_metadata(self) -> dict[str, list[str] | None]:
        """Return the canonical JSON-safe metadata form (stable ordering)."""
        return {
            "skills": sorted(self.skills) if self.skills is not None else None,
            "mcp_plugins": sorted(self.mcp_plugins) if self.mcp_plugins is not None else None,
        }


def _parse_category(value: object) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise _InvalidCapabilityScope("a capability scope category must be a list or null")
    if len(value) > _MAX_ENTRIES:
        raise _InvalidCapabilityScope("a capability scope category has too many entries")
    selected: set[str] = set()
    for entry in value:
        if not isinstance(entry, str) or not entry or len(entry) > _MAX_ENTRY_CHARS:
            raise _InvalidCapabilityScope("a capability scope entry is not a bounded non-empty string")
        selected.add(entry)
    return frozenset(selected)


def _parse_scope(value: object) -> CapabilityScope:
    if not isinstance(value, Mapping):
        raise _InvalidCapabilityScope("a capability scope must be an object")
    unknown = set(value) - _KNOWN_CATEGORIES
    if unknown:
        # Refuse unknown categories instead of ignoring them: a mistyped key
        # would otherwise silently widen the run to the global set.
        raise _InvalidCapabilityScope("a capability scope has unknown categories")
    return CapabilityScope(
        skills=_parse_category(value.get("skills")),
        mcp_plugins=_parse_category(value.get("mcp_plugins")),
    )


def parse_capability_scope(value: object) -> CapabilityScope:
    """Parse an injected scope, failing closed when it is malformed.

    A malformed value is treated as an explicit empty selection for both
    categories. It is never treated as "no narrowing", because that would
    silently widen a narrowed run.
    """
    try:
        return _parse_scope(value)
    except _InvalidCapabilityScope as exc:
        logger.warning("Ignoring malformed capability scope (%s); denying selected capabilities", exc)
        return CapabilityScope(skills=frozenset(), mcp_plugins=frozenset())


def scope_from_run_config(cfg: Mapping[str, Any]) -> CapabilityScope | None:
    """Read the server-owned scope from a merged run config, if present."""
    if CAPABILITY_SCOPE_CONTEXT_KEY not in cfg:
        return None
    value = cfg[CAPABILITY_SCOPE_CONTEXT_KEY]
    if value is None:
        return None
    return parse_capability_scope(value)


def scope_from_thread_metadata(metadata: object) -> CapabilityScope | None:
    """Read the persisted scope from a thread metadata mapping, if present."""
    if not isinstance(metadata, Mapping) or THREAD_CAPABILITY_SCOPE_METADATA_KEY not in metadata:
        return None
    return parse_capability_scope(metadata[THREAD_CAPABILITY_SCOPE_METADATA_KEY])


def normalize_scope_selection(skills: Iterable[str] | None, mcp_plugins: Iterable[str] | None) -> CapabilityScope:
    """Build a scope from API input, rejecting duplicate or unbounded entries.

    The Gateway validates names against the live catalog before calling this;
    this function only enforces the storage shape shared by every writer.
    """
    return _parse_scope({"skills": None if skills is None else list(skills), "mcp_plugins": None if mcp_plugins is None else list(mcp_plugins)})


async def resolve_thread_capability_scope(thread_store: Any, thread_id: str) -> dict[str, list[str] | None] | None:
    """Resolve a thread's persisted scope into its JSON-safe run-config form.

    ``None`` means the thread has no stored scope (the common case). A storage
    failure logs and proceeds unscoped: the scope narrows user intent, while
    permission enforcement stays in the skill/MCP authorization paths, so an
    infrastructure error must not fail an otherwise admissible run.
    """
    if thread_store is None:
        return None
    try:
        record = await thread_store.get(thread_id)
    except Exception:
        logger.warning("Failed to read capability scope for thread %s; run proceeds unscoped", thread_id, exc_info=True)
        return None
    scope = scope_from_thread_metadata(record.get("metadata") if isinstance(record, Mapping) else None)
    return None if scope is None else scope.to_metadata()
