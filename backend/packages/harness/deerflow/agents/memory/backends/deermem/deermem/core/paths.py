"""DeerMem's own storage path resolution (no deer-flow ``get_paths`` / ``AGENT_NAME_PATTERN``).

The host no longer dictates where DeerMem stores data. Root = ``config.storage_path``
(if set, absolute or relative) or ``$DEERMEM_DATA_DIR`` or ``~/.deermem/``.
Each user has one global ``memory.json`` for project-independent summaries.
Agent-specific facts live below ``agents/{agent_name}/facts`` and never add a
fact index to that JSON document.

user_id is sanitized in-process (``[A-Za-z0-9_-]`` + SHA-256 digest for lossy
ids) and agent_name validated against an inlined pattern -- DeerMem does not
import the host's ``make_safe_user_id`` / ``_validate_user_id`` /
``AGENT_NAME_PATTERN``.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import DeerMemConfig

# user_id charset + sanitization (mirrors the host's make_safe_user_id so
# existing per-user buckets line up after migration).
_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
_UNSAFE_USER_ID_CHAR_RE = re.compile(r"[^A-Za-z0-9_\-]")
_SAFE_USER_ID_DIGEST_HEX_LEN = 16

# agent_name validation (inlined; was deer-flow's AGENT_NAME_PATTERN).
AGENT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")
# Internal bucket used when callers omit ``agent_name``.  The underscores keep
# it outside the public custom-agent namespace accepted by AGENT_NAME_PATTERN.
DEFAULT_AGENT_BUCKET = "__default__"


def safe_user_id(raw: str) -> str:
    """Normalize an external identity into the user-id charset (``[A-Za-z0-9_-]``).

    Idempotent: already-safe ids pass through; lossy ones get a short SHA-256
    digest suffix so two distinct inputs never share a bucket. Mirrors the
    host's ``make_safe_user_id`` so existing per-user buckets line up after
    migration.
    """
    if not raw:
        raise ValueError("user_id must be a non-empty string.")
    sanitized = _UNSAFE_USER_ID_CHAR_RE.sub("-", raw)
    if sanitized == raw:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_SAFE_USER_ID_DIGEST_HEX_LEN]
    return f"{sanitized}-{digest}"


def validate_agent_name(name: str) -> None:
    """Validate that the agent name is safe to use in filesystem paths."""
    if not name:
        raise ValueError("Agent name must be a non-empty string.")
    if name != DEFAULT_AGENT_BUCKET and not AGENT_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"Invalid agent name {name!r}: names must match {AGENT_NAME_PATTERN.pattern}")


def _default_root() -> Path:
    """DeerMem's default data root: ``$DEERMEM_DATA_DIR`` or ``~/.deermem/``."""
    env = os.environ.get("DEERMEM_DATA_DIR")
    if env:
        return Path(env)
    return Path.home() / ".deermem"


RETRIEVAL_INDEX_DIRNAME = ".retrieval"


def retrieval_index_directory(storage_path: str | None, retrieval_index_path: str | None = None) -> Path | None:
    """Return the directory of DeerMem's derived SQLite retrieval index.

    ``retrieval_index_path`` wins when set: an absolute path is used as-is and a
    relative one is resolved against the data root (``storage_path``, or the
    default root when that is empty). Otherwise the index lives below
    ``{storage_path}/.retrieval``, and a DeerMem without a storage root keeps it
    in memory (``None``). The index is rebuildable derived data, so instances
    that share ``storage_path`` keep it instance-local through this setting.
    """
    configured = str(retrieval_index_path or "")
    root = Path(storage_path) if storage_path else None
    if configured:
        path = Path(configured)
        if path.is_absolute():
            return path
        return (root if root is not None else _default_root()) / path
    if root is None:
        return None
    return root / RETRIEVAL_INDEX_DIRNAME


def memory_file_path(
    config: DeerMemConfig,
    agent_name: str | None = None,
    *,
    user_id: str | None = None,
) -> Path:
    """Resolve the memory file path under DeerMem's own data root.

    ``config.storage_path`` (absolute or relative) is the root. Empty -> default root
    (``$DEERMEM_DATA_DIR`` / ``~/.deermem/``). The host (deer-flow factory)
    injects an absolute base_dir as ``storage_path`` so memory lands at
    ``{base_dir}/users/{user_id}/memory.json`` (CWD-independent).
    """
    root = Path(config.storage_path) if config.storage_path else _default_root()
    if config.strict_user_scope and user_id is None:
        raise ValueError("user_id is required when strict_user_scope is enabled.")
    manifest_filename = config.manifest_filename
    if Path(manifest_filename).name != manifest_filename or not manifest_filename.endswith(".json"):
        raise ValueError("manifest_filename must be a plain .json filename.")

    if user_id is not None:
        uid = safe_user_id(user_id)
        if agent_name is not None:
            validate_agent_name(agent_name)
        bucket = root / "users" / uid
        return bucket / manifest_filename
    # Legacy: no user_id
    if agent_name is not None:
        validate_agent_name(agent_name)
    bucket = root
    return bucket / manifest_filename


def agent_facts_directory(memory_path: Path, agent_name: str) -> Path:
    """Return the fact root for one required agent below a user's memory file."""
    validate_agent_name(agent_name)
    return memory_path.parent / "agents" / agent_name.lower() / "facts"


def agent_metadata_directory(memory_path: Path, agent_name: str) -> Path:
    """Return the non-canonical usage/audit sidecar root for one agent."""
    validate_agent_name(agent_name)
    return memory_path.parent / "agents" / agent_name.lower() / ".metadata"


def agent_usage_path(memory_path: Path, agent_name: str) -> Path:
    """Return the lightweight query-access sidecar path for one agent."""
    return agent_metadata_directory(memory_path, agent_name) / "fact-usage.json"


def agent_eviction_audit_path(memory_path: Path, agent_name: str) -> Path:
    """Return the bounded metadata-only capacity audit path for one agent."""
    return agent_metadata_directory(memory_path, agent_name) / "eviction-audit.json"


def agent_watermark_path(memory_path: Path, agent_name: str) -> Path:
    """Return the per-thread extraction watermark sidecar path for one agent."""
    return agent_metadata_directory(memory_path, agent_name) / "watermarks.json"


PENDING_EXTRACTIONS_FILENAME = "pending-extractions.json"
PENDING_EXTRACTIONS_STATE_FILENAME = ".pending-extractions.state"


def agent_pending_extractions_path(memory_path: Path, agent_name: str) -> Path:
    """Return the durable pre-compaction extraction sidecar path for one agent."""
    return agent_metadata_directory(memory_path, agent_name) / PENDING_EXTRACTIONS_FILENAME


def pending_extractions_state_path(sidecar: Path) -> Path:
    """Return the cancellation-epoch file stored beside a scope's sidecar."""
    return sidecar.with_name(PENDING_EXTRACTIONS_STATE_FILENAME)


def _pending_sidecars_under(agents_dir: Path) -> list[Path]:
    sidecars = set(agents_dir.glob(f"*/.metadata/{PENDING_EXTRACTIONS_FILENAME}"))
    sidecars.update(path.with_name(PENDING_EXTRACTIONS_FILENAME) for path in agents_dir.glob(f"*/.metadata/{PENDING_EXTRACTIONS_STATE_FILENAME}"))
    return sorted(sidecars)


def iter_pending_extractions_paths(config: DeerMemConfig) -> list[Path]:
    """List every durable pre-compaction extraction sidecar under the data root."""
    root = Path(config.storage_path) if config.storage_path else _default_root()
    paths = set(_pending_sidecars_under(root / "agents"))
    for user_dir in (root / "users").glob("*"):
        paths.update(_pending_sidecars_under(user_dir / "agents"))
    return sorted(paths)


def iter_scope_pending_extractions_paths(
    config: DeerMemConfig,
    *,
    agent_name: str | None,
    user_id: str | None,
    all_agents: bool,
) -> list[Path]:
    """List the extraction sidecars belonging to one cancellation scope.

    A named agent resolves directly to its one sidecar, and ``all_agents``
    enumerates only the requested user's (or legacy root's) agents directory,
    so cancelling one scope never waits on another user's file lock. A scope
    with only its state file still maps to its sidecar path so an in-flight
    fallback snapshot can be cancelled.
    """
    root = Path(config.storage_path) if config.storage_path else _default_root()
    bucket = root / "users" / safe_user_id(user_id) if user_id is not None else root
    if all_agents:
        return _pending_sidecars_under(bucket / "agents")
    agent = agent_name or DEFAULT_AGENT_BUCKET
    return [agent_pending_extractions_path(bucket / "memory.json", agent)]


def fact_file_path(memory_path: Path, fact_id: str, *, agent_name: str) -> Path:
    """Return the sharded Markdown path for one agent-owned fact."""
    if not fact_id or not re.fullmatch(r"[A-Za-z0-9_-]+", fact_id):
        raise ValueError("Fact id may contain only letters, numbers, '_' and '-'.")
    prefix = hashlib.sha256(fact_id.encode("utf-8")).hexdigest()[:2]
    return agent_facts_directory(memory_path, agent_name) / prefix / f"{fact_id}.md"
