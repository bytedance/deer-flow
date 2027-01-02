"""Tests for custom agent support."""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient

from app.gateway.routers.agents import AGENT_NAME_PATTERN as GATEWAY_AGENT_NAME_PATTERN
from deerflow.agents.memory.backends.deermem.deermem.core.paths import AGENT_NAME_PATTERN as DEERMEM_AGENT_NAME_PATTERN
from deerflow.agents.memory.backends.deermem.deermem.core.paths import DEFAULT_AGENT_BUCKET, agent_facts_directory, validate_agent_name
from deerflow.config.agents_api_config import AgentsApiConfig, get_agents_api_config, set_agents_api_config
from deerflow.persistence.agents.file import FileAgentStore

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_reserved_memory_bucket_stays_outside_both_public_agent_patterns() -> None:
    assert GATEWAY_AGENT_NAME_PATTERN.fullmatch(DEFAULT_AGENT_BUCKET) is None
    assert DEERMEM_AGENT_NAME_PATTERN.fullmatch(DEFAULT_AGENT_BUCKET) is None
    validate_agent_name(DEFAULT_AGENT_BUCKET)  # Internal storage sentinel remains usable.


@pytest.mark.parametrize("name", ["reviewer\n", "reviewer \n"])
def test_agent_name_validation_rejects_trailing_newline(name: str) -> None:
    """``$`` in ``^[A-Za-z0-9-]+$`` also matches before a final newline.

    Only ``fullmatch`` anchors it, so DeerMem's inlined copy of the host's
    agent-name grammar accepted ``"reviewer\\n"`` and used it as a directory
    name — which the host's own strict validator then refuses forever.

    ``"reviewer \\n"`` was already rejected by ``.match`` (the space falls
    outside the class, so the match never reaches ``$``); it is parametrized
    here to pin the grammar, not because it regressed.
    """
    with pytest.raises(ValueError, match="Invalid agent name"):
        validate_agent_name(name)
    with pytest.raises(ValueError, match="Invalid agent name"):
        agent_facts_directory(Path("memory.json"), name)


_RESERVED_AGENT_NAMES = ["NUL", "nul", "CON", "PRN", "AUX", "COM1", "LPT9"]


@pytest.mark.parametrize("name", ["reviewer", "a1-b2", "COM10", "NULL"])
def test_validate_agent_name_still_accepts_ordinary_names(name: str) -> None:
    from deerflow.config.agents_config import validate_agent_name as validate_host_agent_name

    assert validate_host_agent_name(name) == name
    assert validate_host_agent_name(name, for_creation=True) == name


@pytest.mark.parametrize("name", _RESERVED_AGENT_NAMES)
def test_validate_agent_name_rejects_reserved_names_only_when_creating(name: str) -> None:
    """``^[A-Za-z0-9-]+$`` admits Windows device names. Creation must refuse them.

    A name an older POSIX release already stored stays readable, so the reserved
    check is limited to ``for_creation``.
    """
    from deerflow.config.agents_config import validate_agent_name as validate_host_agent_name

    assert validate_host_agent_name(name) == name
    with pytest.raises(ValueError, match="reserved Windows device name"):
        validate_host_agent_name(name, for_creation=True)


def _make_paths(base_dir: Path):
    """Return a Paths instance pointing to base_dir."""
    from deerflow.config.paths import Paths

    return Paths(base_dir=base_dir)


def _write_agent(base_dir: Path, name: str, config: dict, soul: str = "You are helpful.") -> None:
    """Write an agent directory with config.yaml and SOUL.md."""
    agent_dir = base_dir / "agents" / name
    agent_dir.mkdir(parents=True, exist_ok=True)

    config_copy = dict(config)
    if "name" not in config_copy:
        config_copy["name"] = name

    with open(agent_dir / "config.yaml", "w") as f:
        yaml.dump(config_copy, f)

    (agent_dir / "SOUL.md").write_text(soul, encoding="utf-8")


# ===========================================================================
# 1. Paths class – agent path methods
# ===========================================================================


class TestPaths:
    def test_agents_dir(self, tmp_path):
        paths = _make_paths(tmp_path)
        assert paths.agents_dir == tmp_path / "agents"

    def test_agent_dir(self, tmp_path):
        paths = _make_paths(tmp_path)
        assert paths.agent_dir("code-reviewer") == tmp_path / "agents" / "code-reviewer"

    def test_agent_memory_file(self, tmp_path):
        paths = _make_paths(tmp_path)
        assert paths.agent_memory_file("code-reviewer") == tmp_path / "agents" / "code-reviewer" / "memory.json"

    def test_user_md_file(self, tmp_path):
        paths = _make_paths(tmp_path)
        assert paths.user_md_file("alice") == tmp_path / "users" / "alice" / "USER.md"
        assert paths.user_md_file("bob") != paths.user_md_file("alice")

    def test_paths_are_different_from_global(self, tmp_path):
        paths = _make_paths(tmp_path)
        assert paths.memory_file != paths.agent_memory_file("my-agent")
        assert paths.memory_file == tmp_path / "memory.json"
        assert paths.agent_memory_file("my-agent") == tmp_path / "agents" / "my-agent" / "memory.json"


# ===========================================================================
# 2. AgentConfig – Pydantic parsing
# ===========================================================================


class TestAgentConfig:
    def test_minimal_config(self):
        from deerflow.config.agents_config import AgentConfig

        cfg = AgentConfig(name="my-agent")
        assert cfg.name == "my-agent"
        assert cfg.description == ""
        assert cfg.model is None
        assert cfg.tool_groups is None

    def test_full_config(self):
        from deerflow.config.agents_config import AgentConfig

        cfg = AgentConfig(
            name="code-reviewer",
            description="Specialized for code review",
            model="deepseek-v3",
            tool_groups=["file:read", "bash"],
        )
        assert cfg.name == "code-reviewer"
        assert cfg.model == "deepseek-v3"
        assert cfg.tool_groups == ["file:read", "bash"]

    def test_config_from_dict(self):
        from deerflow.config.agents_config import AgentConfig

        data = {"name": "test-agent", "description": "A test", "model": "gpt-4"}
        cfg = AgentConfig(**data)
        assert cfg.name == "test-agent"
        assert cfg.model == "gpt-4"
        assert cfg.tool_groups is None


# ===========================================================================
# 3. load_agent_config
# ===========================================================================


class TestLoadAgentConfig:
    def test_load_valid_config(self, tmp_path):
        config_dict = {"name": "code-reviewer", "description": "Code review agent", "model": "deepseek-v3"}
        _write_agent(tmp_path, "code-reviewer", config_dict)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("code-reviewer")

        assert cfg.name == "code-reviewer"
        assert cfg.description == "Code review agent"
        assert cfg.model == "deepseek-v3"

    def test_load_missing_agent_raises(self, tmp_path):
        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            with pytest.raises(FileNotFoundError):
                load_agent_config("nonexistent-agent")

    def test_load_missing_config_yaml_raises(self, tmp_path):
        # Create directory without config.yaml
        (tmp_path / "agents" / "broken-agent").mkdir(parents=True)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            with pytest.raises(FileNotFoundError):
                load_agent_config("broken-agent")

    def test_load_config_infers_name_from_dir(self, tmp_path):
        """Config without 'name' field should use directory name."""
        agent_dir = tmp_path / "agents" / "inferred-name"
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text("description: My agent\n")
        (agent_dir / "SOUL.md").write_text("Hello")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("inferred-name")

        assert cfg.name == "inferred-name"

    def test_load_config_with_tool_groups(self, tmp_path):
        config_dict = {"name": "restricted", "tool_groups": ["file:read", "file:write"]}
        _write_agent(tmp_path, "restricted", config_dict)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("restricted")

        assert cfg.tool_groups == ["file:read", "file:write"]

    def test_load_config_with_skills_empty_list(self, tmp_path):
        config_dict = {"name": "no-skills-agent", "skills": []}
        _write_agent(tmp_path, "no-skills-agent", config_dict)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("no-skills-agent")

        assert cfg.skills == []

    def test_load_config_with_skills_omitted(self, tmp_path):
        config_dict = {"name": "default-skills-agent"}
        _write_agent(tmp_path, "default-skills-agent", config_dict)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("default-skills-agent")

        assert cfg.skills is None

    def test_legacy_prompt_file_field_ignored(self, tmp_path):
        """Unknown fields like the old prompt_file should be silently ignored."""
        agent_dir = tmp_path / "agents" / "legacy-agent"
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text("name: legacy-agent\nprompt_file: system.md\n")
        (agent_dir / "SOUL.md").write_text("Soul content")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("legacy-agent")

        assert cfg.name == "legacy-agent"


# ===========================================================================
# 3b. resolve_agent_dir — memory-only directory fallback (#3390)
# ===========================================================================


class TestResolveAgentDirMemoryOnlyFallback:
    """Regression tests for #3390.

    When memory is enabled, the first conversation creates a user-isolated
    agent directory containing only ``memory.json`` (no ``config.yaml``).
    On the next turn ``resolve_agent_dir`` must fall through to the legacy
    shared layout instead of returning the incomplete user directory.
    """

    def test_user_dir_with_only_memory_falls_back_to_legacy(self, tmp_path):
        """User dir has memory.json but no config.yaml → use legacy dir."""
        from deerflow.config.agents_config import resolve_agent_dir

        # Legacy agent with full config
        legacy_dir = tmp_path / "agents" / "my-agent"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.yaml").write_text("name: my-agent\n", encoding="utf-8")
        (legacy_dir / "SOUL.md").write_text("legacy soul", encoding="utf-8")

        # User dir created by memory write — no config.yaml
        user_dir = tmp_path / "users" / "u1" / "agents" / "my-agent"
        user_dir.mkdir(parents=True)
        (user_dir / "memory.json").write_text("{}", encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="u1"):
            result = resolve_agent_dir("my-agent", user_id="u1")

        assert result == legacy_dir

    def test_user_dir_with_config_takes_priority(self, tmp_path):
        """User dir with config.yaml should still win over legacy."""
        from deerflow.config.agents_config import resolve_agent_dir

        # Legacy
        legacy_dir = tmp_path / "agents" / "my-agent"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.yaml").write_text("name: my-agent\n", encoding="utf-8")

        # User dir with full config (migrated)
        user_dir = tmp_path / "users" / "u1" / "agents" / "my-agent"
        user_dir.mkdir(parents=True)
        (user_dir / "config.yaml").write_text("name: my-agent\nmodel: gpt-4\n", encoding="utf-8")
        (user_dir / "memory.json").write_text("{}", encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="u1"):
            result = resolve_agent_dir("my-agent", user_id="u1")

        assert result == user_dir

    def test_load_config_falls_back_when_user_dir_is_memory_only(self, tmp_path):
        """End-to-end: load_agent_config works when user dir only has memory.json."""
        config_dict = {"name": "my-agent", "description": "Legacy agent", "model": "deepseek-v3"}
        _write_agent(tmp_path, "my-agent", config_dict)

        # Simulate memory write creating user dir without config
        user_dir = tmp_path / "users" / "u1" / "agents" / "my-agent"
        user_dir.mkdir(parents=True)
        (user_dir / "memory.json").write_text("{}", encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="u1"):
            from deerflow.config.agents_config import load_agent_config

            cfg = load_agent_config("my-agent", user_id="u1")

        assert cfg.name == "my-agent"
        assert cfg.model == "deepseek-v3"


# ===========================================================================
# 4. load_agent_soul
# ===========================================================================


class TestLoadAgentSoul:
    def test_reads_soul_file(self, tmp_path):
        expected_soul = "You are a specialized code review expert."
        _write_agent(tmp_path, "code-reviewer", {"name": "code-reviewer"}, soul=expected_soul)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import AgentConfig, load_agent_soul

            cfg = AgentConfig(name="code-reviewer")
            soul = load_agent_soul(cfg.name)

        assert soul == expected_soul

    def test_strips_a_leading_bom_from_named_agent_soul(self, tmp_path):
        """A SOUL.md saved by a Windows editor keeps a UTF-8 BOM.

        ``str.strip()`` does not remove U+FEFF, so without normalization the mark
        becomes the first character of the text injected into the lead agent's
        ``<soul>`` block. SOUL.md is edited outside DeerFlow (Notepad, PowerShell
        5.1), which is exactly where a BOM comes from.
        """
        expected_soul = "You are a specialized code review expert."
        _write_agent(tmp_path, "code-reviewer", {"name": "code-reviewer"}, soul="\ufeff" + expected_soul)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import AgentConfig, load_agent_soul

            cfg = AgentConfig(name="code-reviewer")
            soul = load_agent_soul(cfg.name)

        assert soul == expected_soul

    def test_strips_a_leading_bom_from_the_default_agent_soul(self, tmp_path):
        """The default agent reads ``{base_dir}/SOUL.md`` directly — a second read site."""
        expected_soul = "You are the default agent."
        (tmp_path / "SOUL.md").write_text("\ufeff" + expected_soul, encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import load_agent_soul

            soul = load_agent_soul(None)

        assert soul == expected_soul

    def test_missing_soul_file_returns_none(self, tmp_path):
        agent_dir = tmp_path / "agents" / "no-soul"
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text("name: no-soul\n")
        # No SOUL.md created

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import AgentConfig, load_agent_soul

            cfg = AgentConfig(name="no-soul")
            soul = load_agent_soul(cfg.name)

        assert soul is None

    def test_empty_soul_file_returns_none(self, tmp_path):
        agent_dir = tmp_path / "agents" / "empty-soul"
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text("name: empty-soul\n")
        (agent_dir / "SOUL.md").write_text("   \n   ")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import AgentConfig, load_agent_soul

            cfg = AgentConfig(name="empty-soul")
            soul = load_agent_soul(cfg.name)

        assert soul is None

    def test_loads_soul_without_config_yaml(self, tmp_path):
        """SOUL.md should load even when the agent dir has no config.yaml (#4135)."""
        agent_dir = tmp_path / "agents" / "soul-only"
        agent_dir.mkdir(parents=True)
        # Deliberately no config.yaml – the agent is configured externally
        (agent_dir / "SOUL.md").write_text("You are a brave agent.", encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="default"):
            from deerflow.config.agents_config import load_agent_soul

            soul = load_agent_soul("soul-only")

        assert soul == "You are a brave agent."

    def test_loads_soul_from_user_dir_without_config_yaml(self, tmp_path):
        """Fallback should find SOUL.md when resolver returns a default dir without it (#4135).

        Setup: per-user agent 'foo' exists as a memory-only directory
        (no config.yaml, no SOUL.md). Legacy agent 'foo' has SOUL.md but
        no config.yaml. resolve_agent_dir returns the per-user path as
        default (neither dir has config.yaml). The fallback then finds
        SOUL.md in the legacy directory.
        """
        # Per-user dir: memory-only (no config.yaml, no SOUL.md)
        user_dir = tmp_path / "users" / "test-user" / "agents" / "foo"
        user_dir.mkdir(parents=True)
        (user_dir / "memory.json").write_text("{}", encoding="utf-8")

        # Legacy dir: has SOUL.md but no config.yaml
        legacy_dir = tmp_path / "agents" / "foo"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "SOUL.md").write_text("You are a legacy agent.", encoding="utf-8")

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="test-user"):
            from deerflow.config.agents_config import load_agent_soul

            soul = load_agent_soul("foo")

        assert soul == "You are a legacy agent."

    def test_soul_not_leaked_from_legacy_when_per_user_has_config(self, tmp_path):
        """Per-user agent with config.yaml but no SOUL.md should NOT fall back to legacy SOUL.md.

        This verifies the gated condition: fallback only fires when the
        resolved dir lacks config.yaml. A properly-resolved per-user agent
        that simply has no SOUL.md returns None, preserving the
        "per-user entries fully shadow legacy entries" invariant.
        """
        # Legacy dir: has SOUL.md
        legacy_dir = tmp_path / "agents" / "foo"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.yaml").write_text("name: foo\n")
        (legacy_dir / "SOUL.md").write_text("You are a legacy agent.", encoding="utf-8")

        # Per-user dir: has config.yaml (resolver returns this) but no SOUL.md
        user_dir = tmp_path / "users" / "test-user" / "agents" / "foo"
        user_dir.mkdir(parents=True)
        (user_dir / "config.yaml").write_text("name: foo\n")
        # No SOUL.md in per-user dir

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)), patch("deerflow.config.agents_config.get_effective_user_id", return_value="test-user"):
            from deerflow.config.agents_config import load_agent_soul

            soul = load_agent_soul("foo")

        assert soul is None


# ===========================================================================
# 5. list_custom_agents
# ===========================================================================


class TestListCustomAgents:
    def test_empty_when_no_agents_dir(self, tmp_path):
        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import list_custom_agents

            agents = list_custom_agents()

        assert agents == []

    def test_discovers_multiple_agents(self, tmp_path):
        _write_agent(tmp_path, "agent-a", {"name": "agent-a"})
        _write_agent(tmp_path, "agent-b", {"name": "agent-b", "description": "B"})

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import list_custom_agents

            agents = list_custom_agents()

        names = [a.name for a in agents]
        assert "agent-a" in names
        assert "agent-b" in names

    def test_skips_dirs_without_config_yaml(self, tmp_path):
        # Valid agent
        _write_agent(tmp_path, "valid-agent", {"name": "valid-agent"})
        # Invalid dir (no config.yaml)
        (tmp_path / "agents" / "invalid-dir").mkdir(parents=True)

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import list_custom_agents

            agents = list_custom_agents()

        assert len(agents) == 1
        assert agents[0].name == "valid-agent"

    def test_skips_non_directory_entries(self, tmp_path):
        # Create the agents dir with a file (not a dir)
        agents_dir = tmp_path / "agents"
        agents_dir.mkdir(parents=True)
        (agents_dir / "not-a-dir.txt").write_text("hello")
        _write_agent(tmp_path, "real-agent", {"name": "real-agent"})

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import list_custom_agents

            agents = list_custom_agents()

        assert len(agents) == 1
        assert agents[0].name == "real-agent"

    def test_returns_sorted_by_name(self, tmp_path):
        _write_agent(tmp_path, "z-agent", {"name": "z-agent"})
        _write_agent(tmp_path, "a-agent", {"name": "a-agent"})
        _write_agent(tmp_path, "m-agent", {"name": "m-agent"})

        with patch("deerflow.config.agents_config.get_paths", return_value=_make_paths(tmp_path)):
            from deerflow.config.agents_config import list_custom_agents

            agents = list_custom_agents()

        names = [a.name for a in agents]
        assert names == sorted(names)


# ===========================================================================
# 7. Memory isolation: _get_memory_file_path
# ===========================================================================


class TestMemoryFilePath:
    def test_global_memory_path(self, tmp_path, monkeypatch):
        """None agent_name should return global memory file."""
        from deerflow.agents.memory.backends.deermem.deermem.config import DeerMemConfig
        from deerflow.agents.memory.backends.deermem.deermem.core.storage import FileMemoryStorage

        monkeypatch.setenv("DEERMEM_DATA_DIR", str(tmp_path))
        storage = FileMemoryStorage(DeerMemConfig())
        path = storage._get_memory_file_path(None)
        assert path == tmp_path / "memory.json"

    def test_agent_memory_path(self, tmp_path, monkeypatch):
        """All agents share the user-global summary JSON path."""
        from deerflow.agents.memory.backends.deermem.deermem.config import DeerMemConfig
        from deerflow.agents.memory.backends.deermem.deermem.core.storage import FileMemoryStorage

        monkeypatch.setenv("DEERMEM_DATA_DIR", str(tmp_path))
        storage = FileMemoryStorage(DeerMemConfig())
        path = storage._get_memory_file_path("code-reviewer")
        assert path == tmp_path / "memory.json"

    def test_agents_share_summary_path(self, tmp_path, monkeypatch):
        from deerflow.agents.memory.backends.deermem.deermem.config import DeerMemConfig
        from deerflow.agents.memory.backends.deermem.deermem.core.storage import FileMemoryStorage

        monkeypatch.setenv("DEERMEM_DATA_DIR", str(tmp_path))
        storage = FileMemoryStorage(DeerMemConfig())
        path_global = storage._get_memory_file_path(None)
        path_a = storage._get_memory_file_path("agent-a")
        path_b = storage._get_memory_file_path("agent-b")

        assert path_global == path_a == path_b


# ===========================================================================
# 8. Gateway API – Agents endpoints
# ===========================================================================


# Model names the agents API tests may send in a create/update payload. The
# router validates `model` against the app config, so the fixture pins a stub
# config exposing exactly these instead of leaving the assertion at the mercy
# of whatever `config.yaml` happens to sit in the repo root: CI has none (the
# validation is skipped and the request passes), a real dev checkout does (an
# unlisted model name yields 422 and the test fails).
_KNOWN_TEST_MODELS = frozenset({"deepseek-v3"})


def _stub_app_config():
    """App config that knows only ``_KNOWN_TEST_MODELS``."""
    return SimpleNamespace(get_model_config=lambda name: SimpleNamespace(name=name) if name in _KNOWN_TEST_MODELS else None)


def _make_test_app(tmp_path: Path):
    """Create a FastAPI app with the agents router, patching paths to tmp_path.

    Uses the stub-auth helper so the ``@require_permission`` decorators on the
    agents routes see an authenticated user with all permissions (mirroring
    what ``AuthMiddleware`` does in the real gateway).
    """
    from _router_auth_helpers import make_authed_test_app

    from app.gateway.routers.agents import router
    from deerflow.runtime import RunManager
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    app = make_authed_test_app()
    app.state.run_manager = RunManager(store=MemoryRunStore())
    app.include_router(router)
    return app


@pytest.fixture()
def agent_client(tmp_path):
    """TestClient with agents router, using tmp_path as base_dir."""
    import app.gateway.routers.agents as agents_router

    paths_instance = _make_paths(tmp_path)
    previous_config = AgentsApiConfig(**get_agents_api_config().model_dump())

    with (
        patch("deerflow.config.agents_config.get_paths", return_value=paths_instance),
        patch.object(agents_router, "get_paths", return_value=paths_instance),
        patch.object(agents_router, "get_app_config", _stub_app_config),
    ):
        set_agents_api_config(AgentsApiConfig(enabled=True))
        try:
            app = _make_test_app(tmp_path)
            with TestClient(app) as client:
                client._tmp_path = tmp_path  # type: ignore[attr-defined]
                yield client
        finally:
            set_agents_api_config(previous_config)


@pytest.fixture()
def disabled_agent_client(tmp_path):
    """TestClient with agents router while the management API is disabled."""
    import app.gateway.routers.agents as agents_router

    paths_instance = _make_paths(tmp_path)
    previous_config = AgentsApiConfig(**get_agents_api_config().model_dump())

    with patch("deerflow.config.agents_config.get_paths", return_value=paths_instance), patch.object(agents_router, "get_paths", return_value=paths_instance):
        set_agents_api_config(AgentsApiConfig(enabled=False))
        try:
            app = _make_test_app(tmp_path)
            with TestClient(app) as client:
                yield client
        finally:
            set_agents_api_config(previous_config)


class TestAgentsAPI:
    def test_agent_package_round_trip_preserves_portable_behavior(self, agent_client):
        payload = {
            "name": "research-lead",
            "display_name": "Research Lead",
            "description": "Coordinates a research team",
            "model": "deepseek-v3",
            "tool_groups": ["web", "file:read"],
            "mcp_plugins": ["papers"],
            "skills": ["literature-review"],
            "allowed_subagents": ["researcher", "reporter"],
            "model_settings": {"temperature": 0.2, "max_tokens": 12000},
            "thinking_enabled": True,
            "reasoning_effort": "high",
            "soul": "Delegate independent searches, then synthesize evidence.",
        }
        assert agent_client.post("/api/agents", json=payload).status_code == 201

        exported = agent_client.get("/api/agents/research-lead/export")

        assert exported.status_code == 200
        assert exported.headers["content-disposition"] == 'attachment; filename="research-lead.deerflow-agent.json"'
        package = exported.json()
        assert package == {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {**payload, "memory_enabled": True},
        }

        imported = agent_client.post(
            "/api/agents/import",
            params={"name": "research-lead-copy"},
            json=package,
        )
        assert imported.status_code == 201
        assert imported.json() == {**payload, "name": "research-lead-copy", "knowledge_scope": None, "shared": False}

    def test_agent_package_excludes_runtime_state_and_operator_github_binding(self, agent_client, tmp_path):
        assert agent_client.post("/api/agents", json={"name": "portable", "soul": "Portable soul"}).status_code == 201
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "portable"
        config_file = agent_dir / "config.yaml"
        config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        config["memory_enabled"] = False
        config["github"] = {
            "installation_id": 12345,
            "bot_login": "private-bot",
            "bindings": [{"repo": "private/repository"}],
        }
        config_file.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        (agent_dir / "memory.json").write_text('{"secret": "remembered"}', encoding="utf-8")

        package = agent_client.get("/api/agents/portable/export").json()

        assert package["agent"]["memory_enabled"] is False
        assert "github" not in package["agent"]
        assert "memory" not in package
        assert "memory" not in package["agent"]
        assert "secret" not in str(package)

    @pytest.mark.parametrize(
        "package",
        [
            {"agent": {"name": "bad", "soul": "x"}},
            {"format": "deerflow.custom-agent", "agent": {"name": "bad", "soul": "x"}},
            {"format": "deerflow.custom-agent", "version": 2, "agent": {"name": "bad", "soul": "x"}},
            {"format": "unknown", "version": 1, "agent": {"name": "bad", "soul": "x"}},
            {
                "format": "deerflow.custom-agent",
                "version": 1,
                "agent": {"name": "bad", "soul": "x", "github": {"installation_id": 1}},
            },
            {"format": "deerflow.custom-agent", "version": 1, "agent": {"name": "bad name", "soul": "x"}},
        ],
    )
    def test_agent_package_import_rejects_unsupported_or_unsafe_documents(self, agent_client, package):
        response = agent_client.post("/api/agents/import", json=package)
        assert response.status_code == 422
        assert agent_client.get("/api/agents").json()["agents"] == []

    def test_agent_package_import_conflicts_explicitly_and_never_overwrites(self, agent_client):
        assert agent_client.post("/api/agents", json={"name": "reviewer", "soul": "original"}).status_code == 201
        package = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {"name": "reviewer", "description": "incoming", "soul": "replacement"},
        }

        response = agent_client.post("/api/agents/import", json=package)

        assert response.status_code == 409
        assert agent_client.get("/api/agents/reviewer").json()["soul"] == "original"

    def test_agent_package_import_is_scoped_to_current_user(self, agent_client, tmp_path):
        import app.gateway.routers.agents as agents_router

        package = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {"name": "shared-agent", "description": "shared definition", "soul": "shared soul"},
        }

        with patch.object(agents_router, "get_effective_user_id", return_value="alice"):
            assert agent_client.post("/api/agents/import", json=package).status_code == 201
        with patch.object(agents_router, "get_effective_user_id", return_value="bob"):
            assert agent_client.post("/api/agents/import", json=package).status_code == 201

        alice_dir = tmp_path / "users" / "alice" / "agents" / "shared-agent"
        bob_dir = tmp_path / "users" / "bob" / "agents" / "shared-agent"
        assert (alice_dir / "SOUL.md").read_text(encoding="utf-8") == "shared soul"
        assert (bob_dir / "SOUL.md").read_text(encoding="utf-8") == "shared soul"
        assert alice_dir != bob_dir

    def test_agent_package_round_trip_uses_configured_store_abstraction(self, agent_client, tmp_path):
        from sqlalchemy import create_engine

        import app.gateway.routers.agents as agents_router
        from deerflow.persistence.agents.model import AgentRow
        from deerflow.persistence.agents.sql import SqlAgentStore
        from deerflow.persistence.base import Base

        url = f"sqlite:///{tmp_path}/agents.db"
        engine = create_engine(url)
        Base.metadata.create_all(engine, tables=[AgentRow.__table__])
        engine.dispose()
        store = SqlAgentStore(url)
        package = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {"name": "database-agent", "description": "shared backend", "soul": "database soul"},
        }

        with (
            patch.object(agents_router, "get_agent_store", return_value=store),
            patch("deerflow.persistence.agents.get_agent_store", return_value=store),
        ):
            imported = agent_client.post("/api/agents/import", json=package)
            exported = agent_client.get("/api/agents/database-agent/export")

        assert imported.status_code == 201
        assert exported.status_code == 200
        assert exported.json()["agent"] == {
            "name": "database-agent",
            "description": "shared backend",
            "memory_enabled": True,
            "soul": "database soul",
        }

    @pytest.fixture()
    def shared_agent(self, agent_client, tmp_path):
        """The caller belongs to ``/team``, which gets ``reviewer`` from admin ``owner``."""
        from sqlalchemy import create_engine

        import app.gateway.routers.agents as agents_router
        from deerflow.persistence.agents import AgentShare
        from deerflow.persistence.agents.sql import SqlAgentStore
        from deerflow.persistence.models import AgentRow, AgentShareRow, UserGroupRow, UserRow

        url = f"sqlite:///{tmp_path}/shared.db"
        engine = create_engine(url)
        for table in (UserRow, UserGroupRow, AgentRow, AgentShareRow):
            table.__table__.create(engine)
        engine.dispose()
        store = SqlAgentStore(url)
        with store._Session.begin() as session:
            session.add_all([UserRow(id="owner", email="o@example.com", system_role="admin"), UserRow(id="test-user-autouse", email="m@example.com")])
            session.flush()
            session.add(UserGroupRow(user_id="test-user-autouse", provider="keycloak", group_name="/team"))
        store.create("reviewer", {"description": "shared"}, "Soul", user_id="owner")
        store.set_shares("reviewer", [AgentShare("keycloak", "/team")], user_id="owner")
        with patch.object(agents_router, "get_agent_store", return_value=store), patch("deerflow.persistence.agents.get_agent_store", return_value=store):
            yield store

    def test_shared_agent_is_readable_but_not_changeable(self, agent_client, shared_agent):
        agent_client.post("/api/agents", json={"name": "own", "soul": ""})
        listed = {agent["name"]: agent["shared"] for agent in agent_client.get("/api/agents").json()["agents"]}
        assert listed == {"own": False, "reviewer": True}
        assert agent_client.get("/api/agents/reviewer").json()["shared"] is True

        assert agent_client.put("/api/agents/reviewer", json={"soul": "mine"}).status_code == 403
        assert agent_client.delete("/api/agents/reviewer").status_code == 403
        # Neither attempt changed the shared agent or forked a private copy.
        assert shared_agent.get_soul("reviewer", user_id="owner") == "Soul"
        assert not shared_agent.exists("reviewer", user_id="test-user-autouse")
        assert agent_client.put("/api/agents/own", json={"soul": "mine"}).status_code == 200

        # Creating one of the same name is a deliberate own agent, which wins.
        assert agent_client.post("/api/agents", json={"name": "reviewer", "soul": "mine"}).status_code == 201
        assert agent_client.get("/api/agents/reviewer").json()["shared"] is False

    @pytest.mark.parametrize("path", ["/api/agents", "/api/agents/reviewer", "/api/agents/reviewer/export"])
    def test_responses_describe_one_definition(self, agent_client, shared_agent, path):
        from sqlalchemy import event

        before = agent_client.get(path).json()
        pending = [True]

        # The owner stops sharing right after the first share query.
        def unshare(_conn, _cursor, statement, *_):
            if pending and "agent_shares" in statement:
                pending.clear()
                shared_agent.set_shares("reviewer", [], user_id="owner")

        event.listen(shared_agent._Session.kw["bind"], "after_cursor_execute", unshare)
        assert agent_client.get(path).json() == before
        assert not pending

    @pytest.mark.parametrize("through_tool", [False, True])
    def test_a_share_during_an_edit_never_creates_a_private_copy(self, agent_client, shared_agent, through_tool):
        from sqlalchemy import event

        from deerflow.persistence.agents import AgentShare
        from deerflow.tools.builtins import update_agent_tool

        shared_agent.set_shares("reviewer", [], user_id="owner")
        pending = [True]

        # The owner shares right after the edit found no share.
        def share(_conn, _cursor, statement, *_):
            if pending and "agent_shares" in statement:
                pending.clear()
                shared_agent.set_shares("reviewer", [AgentShare("keycloak", "/team")], user_id="owner")

        event.listen(shared_agent._Session.kw["bind"], "after_cursor_execute", share)
        if through_tool:
            with patch.object(update_agent_tool, "get_agent_store", return_value=shared_agent):
                result = update_agent_tool.update_agent.func(runtime=SimpleNamespace(context={"agent_name": "reviewer"}, tool_call_id="call"), soul="mine")
            assert "does not exist" in result.update["messages"][0].content
            with patch.object(update_agent_tool, "get_agent_store", return_value=shared_agent):
                result = update_agent_tool.update_agent.func(runtime=SimpleNamespace(context={"agent_name": "reviewer"}, tool_call_id="call"), soul="mine")
            assert "only be changed by its owner" in result.update["messages"][0].content
        else:
            assert agent_client.put("/api/agents/reviewer", json={"soul": "mine"}).status_code == 404
            assert agent_client.put("/api/agents/reviewer", json={"soul": "mine"}).status_code == 403
        assert not pending
        assert not shared_agent.exists("reviewer", user_id="test-user-autouse")

    @pytest.mark.parametrize("backend", ["file", "db"])
    def test_update_does_not_recreate_an_agent_deleted_meanwhile(self, agent_client, request, backend):
        import app.gateway.routers.agents as agents_router

        if backend == "db":
            request.getfixturevalue("shared_agent")
        agent_client.post("/api/agents", json={"name": "own", "soul": ""})
        store = agents_router.get_agent_store()
        update = store.update

        def delete_first(name, *args, **kwargs):
            store.delete(name, user_id=kwargs["user_id"])
            return update(name, *args, **kwargs)

        with patch.object(agents_router, "get_agent_store", return_value=store), patch.object(store, "update", delete_first):
            assert agent_client.put("/api/agents/own", json={"soul": "mine"}).status_code == 404
        assert agent_client.get("/api/agents/own").status_code == 404

    def test_only_admins_share_their_own_agents(self, agent_client, shared_agent):
        import app.gateway.routers.agents as agents_router
        from app.gateway.deps import get_config

        providers = {"keycloak": SimpleNamespace(groups_claim="groups"), "plain": SimpleNamespace(groups_claim=None)}
        agent_client.app.dependency_overrides[get_config] = lambda: SimpleNamespace(auth=SimpleNamespace(oidc=SimpleNamespace(providers=providers)))
        agent_client.post("/api/agents", json={"name": "own", "soul": ""})
        body = {"shares": [{"provider": "keycloak", "group": "/other"}]}

        with patch("app.gateway.deps.is_admin_user", AsyncMock(return_value=False)):
            assert agent_client.put("/api/agents/own/shares", json=body).status_code == 403
            assert agent_client.get("/api/agents/own/shares").status_code == 403

        with patch("app.gateway.deps.is_admin_user", AsyncMock(return_value=True)):
            assert agent_client.put("/api/agents/own/shares", json=body).json() == body
            assert agent_client.get("/api/agents/own/shares").json() == body
            # An admin still shares only what they own.
            assert agent_client.put("/api/agents/reviewer/shares", json=body).status_code == 404
            for provider in ("plain", "unknown"):
                rejected = agent_client.put("/api/agents/own/shares", json={"shares": [{"provider": provider, "group": "/other"}]})
                assert rejected.status_code == 422
            # A group no login can belong to is refused before the current shares are replaced.
            for group in ("   ", "/te\x00am"):
                assert agent_client.put("/api/agents/own/shares", json={"shares": [{"provider": "keycloak", "group": group}]}).status_code == 422
            assert agent_client.get("/api/agents/own/shares").json() == body
            padded = {"shares": [{"provider": "keycloak", "group": " /Other "}]}
            assert agent_client.put("/api/agents/own/shares", json=padded).json() == padded
            taken = agent_client.post("/api/agents", json={"name": "reviewer", "soul": ""}), agent_client.put("/api/agents/reviewer/shares", json={"shares": [{"provider": "keycloak", "group": "/team"}]})
            assert [response.status_code for response in taken] == [201, 409]

            with patch.object(agents_router, "get_agent_store", return_value=FileAgentStore()):
                assert agent_client.put("/api/agents/own/shares", json=body).status_code == 409

    @pytest.mark.parametrize("display_name", ["x" * 150, 123, "\u200b" * 3])
    def test_invalid_stored_display_name_falls_back_in_api(self, agent_client, display_name):
        from deerflow.persistence.agents.file import FileAgentStore

        FileAgentStore().create("reviewer", {"display_name": display_name, "description": "healthy"}, "Soul")
        response = agent_client.get("/api/agents/reviewer")
        assert response.status_code == 200
        assert response.json()["display_name"] is None
        assert response.json()["description"] == "healthy"
        assert agent_client.get("/api/agents").json()["agents"][0]["name"] == "reviewer"
        response = agent_client.put("/api/agents/reviewer", json={"display_name": "已修复"})
        assert response.status_code == 200
        assert response.json()["display_name"] == "已修复"

    @pytest.mark.parametrize("display_name", ["a\u202eb", "line1\nline2", "z\x00ero", "\u200b" * 3, "a\u200fb", "a\u2028b", "\u200c\u200d"])
    def test_invalid_display_name_cannot_be_persisted(self, agent_client, display_name):
        assert agent_client.post("/api/agents", json={"name": "reviewer", "display_name": display_name}).status_code == 422
        assert agent_client.get("/api/agents").json()["agents"] == []
        assert agent_client.post("/api/agents", json={"name": "reviewer", "display_name": "🦌" * 100}).status_code == 201
        assert agent_client.put("/api/agents/reviewer", json={"display_name": display_name}).status_code == 422
        assert agent_client.get("/api/agents/reviewer").json()["display_name"] == "🦌" * 100

    @pytest.mark.parametrize("name", ["reviewer\n", "reviewer\n\n"])
    def test_trailing_newline_in_agent_name_is_rejected(self, agent_client, name):
        """The router's ``AGENT_NAME_PATTERN.match`` accepted ``"reviewer\\n"`` and the store 500'd.

        ``$`` matches before a single trailing newline, so that one param reached
        the file store, which validates the same grammar with ``fullmatch``.
        ``"reviewer\\n\\n"`` was already rejected by ``.match`` on main; it is
        parametrized to pin the grammar, not because it regressed.
        """
        assert agent_client.post("/api/agents", json={"name": name}).status_code == 422
        assert agent_client.get("/api/agents").json()["agents"] == []

    @pytest.mark.parametrize("name", ["NUL", "nul", "CON", "COM1", "LPT9"])
    def test_reserved_agent_name_is_rejected_before_create(self, agent_client, tmp_path, name):
        """Creating a Windows device name used to fail with a 500 on Windows hosts,
        and to silently create a directory POSIX hosts can create but Windows cannot open.
        """
        created = agent_client.post("/api/agents", json={"name": name, "soul": "x"})
        assert created.status_code == 422
        assert "reserved Windows device name" in created.json()["detail"]

        checked = agent_client.get("/api/agents/check", params={"name": name})
        assert checked.status_code == 422

        imported = agent_client.post(
            "/api/agents/import",
            json={"format": "deerflow.custom-agent", "version": 1, "agent": {"name": name, "soul": "x"}},
        )
        assert imported.status_code == 422

        # PUT does not mint. A reserved name nobody owns is a missing agent,
        # and the refused create must not have left a directory behind.
        updated = agent_client.put(f"/api/agents/{name}", json={"description": "nope"})
        assert updated.status_code == 404
        assert agent_client.get("/api/agents").json()["agents"] == []
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / name.lower()
        assert not agent_dir.exists()

    def test_ordinary_agent_names_are_still_accepted(self, agent_client):
        for name in ("reviewer", "a1-b2"):
            assert agent_client.get("/api/agents/check", params={"name": name}).json()["available"] is True
            assert agent_client.post("/api/agents", json={"name": name, "soul": "x"}).status_code == 201

    @pytest.mark.skipif(os.name == "nt", reason="A reserved device name can only have been stored as a directory on POSIX.")
    def test_legacy_reserved_agent_stays_editable_and_deletable(self, agent_client, tmp_path):
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "nul"
        agent_dir.mkdir(parents=True)
        (agent_dir / "config.yaml").write_text("name: nul\ndescription: legacy\n", encoding="utf-8")
        (agent_dir / "SOUL.md").write_text("old soul", encoding="utf-8")

        loaded = agent_client.get("/api/agents/nul")
        assert loaded.status_code == 200
        assert loaded.json()["soul"] == "old soul"

        updated = agent_client.put("/api/agents/nul", json={"soul": "new soul"})
        assert updated.status_code == 200
        assert agent_client.get("/api/agents/nul").json()["soul"] == "new soul"

        assert agent_client.delete("/api/agents/nul").status_code == 204
        assert not agent_dir.exists()

    @pytest.mark.skipif(os.name == "nt", reason="A reserved device name can only have been stored as a directory on POSIX.")
    def test_memory_only_reserved_bucket_is_not_minted(self, agent_client, tmp_path):
        from deerflow.persistence.agents.file import FileAgentStore

        bucket = tmp_path / "users" / "test-user-autouse" / "agents" / "nul"
        bucket.mkdir(parents=True)
        memory = bucket / "memory.json"
        memory.write_text("{}", encoding="utf-8")

        with pytest.raises(ValueError, match="reserved Windows device name"):
            FileAgentStore().update("nul", {"name": "nul", "description": "minted"}, "soul", user_id="test-user-autouse")

        assert memory.read_text(encoding="utf-8") == "{}"
        assert not (bucket / "config.yaml").exists()

    def test_memory_only_ordinary_bucket_still_accepts_a_definition(self, agent_client, tmp_path):
        from deerflow.persistence.agents.file import FileAgentStore

        bucket = tmp_path / "users" / "test-user-autouse" / "agents" / "reviewer"
        bucket.mkdir(parents=True)
        (bucket / "memory.json").write_text("{}", encoding="utf-8")

        FileAgentStore().update("reviewer", {"name": "reviewer", "description": "from memory"}, "soul", user_id="test-user-autouse")

        assert (bucket / "config.yaml").is_file()
        assert (bucket / "memory.json").read_text(encoding="utf-8") == "{}"

    def test_display_name_round_trip_keeps_stable_identity(self, agent_client):
        response = agent_client.post("/api/agents", json={"name": "code-reviewer", "display_name": "  代码审查助手  "})
        assert response.status_code == 201
        assert response.json()["display_name"] == "代码审查助手"
        assert response.json()["name"] == "code-reviewer"
        assert agent_client.get("/api/agents").json()["agents"][0]["display_name"] == "代码审查助手"
        response = agent_client.put("/api/agents/code-reviewer", json={"description": "Updated"})
        assert response.json()["display_name"] == "代码审查助手"
        response = agent_client.put("/api/agents/code-reviewer", json={"display_name": "审查员 🦌"})
        assert response.json()["display_name"] == "审查员 🦌"
        assert agent_client.get("/api/agents/code-reviewer").json()["display_name"] == "审查员 🦌"
        response = agent_client.put("/api/agents/code-reviewer", json={"display_name": None})
        assert response.json()["display_name"] is None
        assert response.json()["name"] == "code-reviewer"

    def test_display_name_validation_does_not_relax_agent_identifier(self, agent_client):
        assert agent_client.post("/api/agents", json={"name": "中文"}).status_code == 422
        assert agent_client.post("/api/agents", json={"name": "reviewer", "display_name": "名" * 101}).status_code == 422
        assert agent_client.post("/api/agents", json={"name": "reviewer", "display_name": "名" * 100}).status_code == 201
        assert agent_client.put("/api/agents/reviewer", json={"display_name": "名" * 101}).status_code == 422
        assert agent_client.get("/api/agents/reviewer").json()["display_name"] == "名" * 100

    def test_list_agents_empty(self, agent_client):
        response = agent_client.get("/api/agents")
        assert response.status_code == 200
        data = response.json()
        assert data["agents"] == []

    def test_create_agent(self, agent_client):
        payload = {
            "name": "code-reviewer",
            "description": "Reviews code",
            "soul": "You are a code reviewer.",
        }
        response = agent_client.post("/api/agents", json=payload)
        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "code-reviewer"
        assert data["description"] == "Reviews code"
        assert data["soul"] == "You are a code reviewer."

    def test_create_agent_invalid_name(self, agent_client):
        payload = {"name": "Code Reviewer!", "soul": "test"}
        response = agent_client.post("/api/agents", json=payload)
        assert response.status_code == 422

    def test_create_duplicate_agent_409(self, agent_client):
        payload = {"name": "my-agent", "soul": "test"}
        agent_client.post("/api/agents", json=payload)

        # Second create should fail
        response = agent_client.post("/api/agents", json=payload)
        assert response.status_code == 409

    def test_list_agents_after_create(self, agent_client):
        agent_client.post("/api/agents", json={"name": "agent-one", "soul": "p1"})
        agent_client.post("/api/agents", json={"name": "agent-two", "soul": "p2"})

        response = agent_client.get("/api/agents")
        assert response.status_code == 200
        names = [a["name"] for a in response.json()["agents"]]
        assert "agent-one" in names
        assert "agent-two" in names

    def test_list_agents_includes_soul(self, agent_client):
        agent_client.post("/api/agents", json={"name": "soul-agent", "soul": "My soul content"})

        response = agent_client.get("/api/agents")
        assert response.status_code == 200
        agents = response.json()["agents"]
        soul_agent = next(a for a in agents if a["name"] == "soul-agent")
        assert soul_agent["soul"] == "My soul content"

    def test_get_agent(self, agent_client):
        agent_client.post("/api/agents", json={"name": "test-agent", "soul": "Hello world"})

        response = agent_client.get("/api/agents/test-agent")
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "test-agent"
        assert data["soul"] == "Hello world"

    def test_get_missing_agent_404(self, agent_client):
        response = agent_client.get("/api/agents/nonexistent")
        assert response.status_code == 404

    def test_update_agent_soul(self, agent_client):
        agent_client.post("/api/agents", json={"name": "update-me", "soul": "original"})

        response = agent_client.put("/api/agents/update-me", json={"soul": "updated"})
        assert response.status_code == 200
        assert response.json()["soul"] == "updated"

    def test_update_agent_description(self, agent_client):
        agent_client.post("/api/agents", json={"name": "desc-agent", "description": "old desc", "soul": "p"})

        response = agent_client.put("/api/agents/desc-agent", json={"description": "new desc"})
        assert response.status_code == 200
        assert response.json()["description"] == "new desc"

    def test_update_agent_description_null_resets_to_empty(self, agent_client):
        """An explicit null description stores the default, not a null the loader rejects.

        ``AgentUpdateRequest.description`` accepts null but ``AgentConfig.description``
        is a ``str``: the route used to persist ``description: null`` and then fail
        to read it back, so the PUT, every later GET and repair PUT returned 500.
        """
        agent_client.post("/api/agents", json={"name": "desc-agent", "description": "old desc", "soul": "p"})

        response = agent_client.put("/api/agents/desc-agent", json={"description": None})
        assert response.status_code == 200, response.text
        assert response.json()["description"] == ""

        tmp_path: Path = agent_client._tmp_path  # type: ignore[attr-defined]
        stored = yaml.safe_load((tmp_path / "users" / "test-user-autouse" / "agents" / "desc-agent" / "config.yaml").read_text(encoding="utf-8"))
        assert stored["description"] == ""
        assert agent_client.get("/api/agents/desc-agent").json()["description"] == ""
        assert [agent["name"] for agent in agent_client.get("/api/agents").json()["agents"]] == ["desc-agent"]

    def test_stored_null_description_loads_as_empty_and_can_be_repaired(self, agent_client):
        """A null already in storage (this bug, or a bare ``description:`` in YAML) reads as empty."""
        from deerflow.persistence.agents.file import FileAgentStore

        FileAgentStore().create("reviewer", {"description": None}, "Soul")

        response = agent_client.get("/api/agents/reviewer")
        assert response.status_code == 200, response.text
        assert response.json()["description"] == ""
        assert [agent["name"] for agent in agent_client.get("/api/agents").json()["agents"]] == ["reviewer"]
        response = agent_client.put("/api/agents/reviewer", json={"description": "repaired"})
        assert response.status_code == 200, response.text
        assert response.json()["description"] == "repaired"
        assert response.json()["soul"] == "Soul"

    def test_update_agent_preserves_hand_authored_non_managed_fields(self, agent_client):
        """Hand-authored ``github:`` and ``memory_enabled`` fields must survive PATCH.

        The HTTP route does not expose ``github`` as an editable field
        (and rightly so — the GitHub App credentials and binding triggers
        are operator-authored, not end-user-editable). But it MUST carry
        the block forward when rewriting ``config.yaml`` for a description /
        model / tool_groups / skills change, otherwise an operator who
        edits the agent's description from the Web UI silently strips the
        binding and the next webhook delivery silently no-ops.

        Mirrors the same property the harness ``update_agent`` tool enforces
        via ``preserve_non_managed_fields``; both surfaces share the helper.
        """
        # Create an agent through the API, then hand-author a github: block
        # into its config.yaml — exactly the workflow an operator would
        # follow when wiring a new repo binding.
        agent_client.post("/api/agents", json={"name": "github-agent", "description": "old desc", "soul": "p"})

        tmp_path: Path = agent_client._tmp_path  # type: ignore[attr-defined]
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "github-agent"
        config_file = agent_dir / "config.yaml"
        config_data = yaml.safe_load(config_file.read_text())
        config_data["github"] = {
            "installation_id": 99999,
            "bot_login": "github-agent-bot",
            "bindings": [
                {
                    "repo": "acme/widget",
                    "triggers": {"pull_request": {"actions": ["opened"]}},
                }
            ],
        }
        config_data["memory_enabled"] = False
        config_file.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")

        # PATCH only the description.
        response = agent_client.put("/api/agents/github-agent", json={"description": "new desc"})
        assert response.status_code == 200

        # github: block must survive verbatim.
        reloaded = yaml.safe_load(config_file.read_text())
        assert reloaded["description"] == "new desc"
        assert reloaded["memory_enabled"] is False
        assert reloaded["github"] == {
            "installation_id": 99999,
            "bot_login": "github-agent-bot",
            "bindings": [
                {
                    "repo": "acme/widget",
                    "triggers": {"pull_request": {"actions": ["opened"]}},
                }
            ],
        }

    def test_update_memory_only_user_dir_with_legacy_agent_returns_409(self, agent_client, tmp_path):
        """Regression for #3390's PUT /api/agents/{name} guard.

        A per-user agent directory can exist containing only memory.json
        (written the first time this user chats with a legacy shared
        agent). The stale guard checked bare directory existence and
        missed this case, letting the route silently fork a brand-new
        config.yaml/SOUL.md into the memory-only directory instead of
        blocking with the migration-script guidance.
        """
        legacy_dir = tmp_path / "agents" / "legacy-agent"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.yaml").write_text("name: legacy-agent\ndescription: legacy\n", encoding="utf-8")
        (legacy_dir / "SOUL.md").write_text("legacy soul", encoding="utf-8")

        user_agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "legacy-agent"
        user_agent_dir.mkdir(parents=True)
        (user_agent_dir / "memory.json").write_text("{}", encoding="utf-8")

        response = agent_client.put("/api/agents/legacy-agent", json={"soul": "should not write"})

        assert response.status_code == 409
        assert not (user_agent_dir / "config.yaml").exists()
        assert not (user_agent_dir / "SOUL.md").exists()
        assert (user_agent_dir / "memory.json").exists(), "the user's existing memory must be left untouched"

    def test_update_missing_agent_404(self, agent_client):
        response = agent_client.put("/api/agents/ghost-agent", json={"soul": "new"})
        assert response.status_code == 404

    def test_delete_agent(self, agent_client):
        agent_client.post("/api/agents", json={"name": "del-me", "soul": "bye"})

        response = agent_client.delete("/api/agents/del-me")
        assert response.status_code == 204

        # Verify it's gone
        response = agent_client.get("/api/agents/del-me")
        assert response.status_code == 404

    def test_delete_missing_agent_404(self, agent_client):
        response = agent_client.delete("/api/agents/does-not-exist")
        assert response.status_code == 404

    def test_delete_rejects_memory_only_directory_without_removing_facts(self, agent_client, tmp_path):
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "lead-agent"
        facts_dir = agent_dir / "facts"
        facts_dir.mkdir(parents=True)
        fact_path = facts_dir / "fact_keep.md"
        fact_path.write_text("memory data", encoding="utf-8")

        response = agent_client.delete("/api/agents/lead-agent")

        assert response.status_code == 409
        assert fact_path.read_text(encoding="utf-8") == "memory data"

    def test_reserved_default_bucket_cannot_be_created_as_custom_agent(self, agent_client):
        response = agent_client.post("/api/agents", json={"name": "__default__", "soul": "must fail"})
        assert response.status_code == 422

    def test_create_agent_with_model_and_tool_groups(self, agent_client):
        payload = {
            "name": "specialized",
            "description": "Specialized agent",
            "model": "deepseek-v3",
            "tool_groups": ["file:read", "bash"],
            "soul": "You are specialized.",
        }
        response = agent_client.post("/api/agents", json=payload)
        assert response.status_code == 201
        data = response.json()
        assert data["model"] == "deepseek-v3"
        assert data["tool_groups"] == ["file:read", "bash"]

    def test_create_persists_files_on_disk(self, agent_client, tmp_path):
        agent_client.post("/api/agents", json={"name": "disk-check", "soul": "disk soul"})

        # tests/conftest.py installs an autouse fixture that sets the
        # contextvar to "test-user-autouse", so the agent is persisted under
        # users/test-user-autouse/agents/ rather than the legacy shared dir.
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "disk-check"
        assert agent_dir.exists()
        assert (agent_dir / "config.yaml").exists()
        assert (agent_dir / "SOUL.md").exists()
        assert (agent_dir / "SOUL.md").read_text() == "disk soul"

    def test_delete_removes_files_from_disk(self, agent_client, tmp_path):
        agent_client.post("/api/agents", json={"name": "remove-me", "soul": "bye"})
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "remove-me"
        assert agent_dir.exists()

        agent_client.delete("/api/agents/remove-me")
        assert not agent_dir.exists()

    def test_create_rejects_legacy_name_collision(self, agent_client, tmp_path):
        """An unmigrated legacy agent must still block name collision so that
        running the migration script later won't shadow the legacy entry."""
        legacy_dir = tmp_path / "agents" / "legacy-agent"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.yaml").write_text("name: legacy-agent\n", encoding="utf-8")
        (legacy_dir / "SOUL.md").write_text("legacy soul", encoding="utf-8")

        response = agent_client.post("/api/agents", json={"name": "legacy-agent", "soul": "x"})
        assert response.status_code == 409


# ===========================================================================
# 9. Gateway API – User Profile endpoints
# ===========================================================================


class TestUserProfileAPI:
    def test_get_user_profile_empty(self, agent_client):
        response = agent_client.get("/api/user-profile")
        assert response.status_code == 200
        assert response.json()["content"] is None

    def test_put_user_profile(self, agent_client, tmp_path):
        content = "# User Profile\n\nI am a developer."
        response = agent_client.put("/api/user-profile", json={"content": content})
        assert response.status_code == 200
        assert response.json()["content"] == content

        # File should be written to the caller's per-user bucket. The autouse
        # _auto_user_context fixture in conftest.py sets user
        # "test-user-autouse", so that is the effective id here.
        user_md = tmp_path / "users" / "test-user-autouse" / "USER.md"
        assert user_md.exists()
        assert user_md.read_text(encoding="utf-8") == content

    def test_user_profile_is_isolated_per_user(self, agent_client, tmp_path):
        """A legacy global USER.md must never leak into a user's profile read.

        Pre-fix behavior: GET/PUT /api/user-profile read and wrote the shared
        ``{base_dir}/USER.md`` singleton, so any authenticated user could
        overwrite the prompt context injected for every other user.
        """
        legacy_global = tmp_path / "USER.md"
        legacy_global.write_text("# injected by another user", encoding="utf-8")

        got = agent_client.get("/api/user-profile")
        assert got.status_code == 200
        # Per-user file does not exist yet and the legacy global file is not
        # consulted as a fallback.
        assert got.json()["content"] is None

    def test_get_user_profile_after_put(self, agent_client):
        content = "# Profile\n\nI work on data science."
        agent_client.put("/api/user-profile", json={"content": content})

        response = agent_client.get("/api/user-profile")
        assert response.status_code == 200
        assert response.json()["content"] == content

    def test_put_empty_user_profile_returns_none(self, agent_client):
        response = agent_client.put("/api/user-profile", json={"content": ""})
        assert response.status_code == 200
        assert response.json()["content"] is None


class TestAgentsAPIErrorDetail:
    """Unexpected-failure responses must not echo the exception text.

    Agent config parse errors and filesystem ``OSError``s name absolute host
    paths under ``users/<user_id>/``; they belong in the server log only.
    """

    def _user_dir(self, tmp_path: Path) -> Path:
        return tmp_path / "users" / "test-user-autouse"

    def _break_agent_config(self, agent_client, tmp_path: Path) -> Path:
        assert agent_client.post("/api/agents", json={"name": "broken", "soul": "x"}).status_code == 201
        config_file = self._user_dir(tmp_path) / "agents" / "broken" / "config.yaml"
        config_file.write_text("name: broken\n  bad: [\n", encoding="utf-8")
        return config_file

    def test_get_agent_with_unparsable_config_returns_fixed_500(self, agent_client, tmp_path, caplog):
        config_file = self._break_agent_config(agent_client, tmp_path)

        response = agent_client.get("/api/agents/broken")

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to get agent"}
        assert str(config_file) in caplog.text

    def test_update_agent_with_unparsable_config_returns_fixed_500(self, agent_client, tmp_path, caplog):
        config_file = self._break_agent_config(agent_client, tmp_path)

        response = agent_client.put("/api/agents/broken", json={"description": "new"})

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to update agent"}
        assert str(config_file) in caplog.text

    def test_list_agents_os_error_returns_fixed_500(self, agent_client, tmp_path, caplog):
        agents_root = self._user_dir(tmp_path) / "agents"
        agents_root.parent.mkdir(parents=True)
        agents_root.write_text("not a directory", encoding="utf-8")

        response = agent_client.get("/api/agents")

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to list agents"}
        assert str(agents_root) in caplog.text

    def test_create_agent_os_error_returns_fixed_500(self, agent_client, tmp_path, caplog):
        agents_root = self._user_dir(tmp_path) / "agents"
        agents_root.parent.mkdir(parents=True)
        agents_root.write_text("not a directory", encoding="utf-8")

        response = agent_client.post("/api/agents", json={"name": "fresh", "soul": "x"})

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to create agent"}
        assert str(agents_root) in caplog.text

    def test_delete_agent_os_error_returns_fixed_500(self, agent_client, tmp_path, caplog):
        from deerflow.persistence.agents.file import FileAgentStore

        assert agent_client.post("/api/agents", json={"name": "locked", "soul": "x"}).status_code == 201
        agent_dir = self._user_dir(tmp_path) / "agents" / "locked"
        denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(agent_dir))

        with patch.object(FileAgentStore, "delete", side_effect=denied):
            response = agent_client.delete("/api/agents/locked")

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to delete agent"}
        assert str(agent_dir) in caplog.text

    @pytest.mark.parametrize(
        ("method", "kwargs", "detail"),
        [
            ("get", {}, "Failed to read user profile"),
            ("put", {"json": {"content": "hi"}}, "Failed to update user profile"),
        ],
    )
    def test_user_profile_os_error_returns_fixed_500(self, agent_client, tmp_path, caplog, method, kwargs, detail):
        user_md = self._user_dir(tmp_path) / "USER.md"
        user_md.mkdir(parents=True)

        response = getattr(agent_client, method)("/api/user-profile", **kwargs)

        assert response.status_code == 500
        assert response.json() == {"detail": detail}
        assert str(user_md) in caplog.text


class TestAgentsApiDisabled:
    def test_agents_list_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.get("/api/agents")
        assert response.status_code == 403
        assert "agents_api.enabled=true" in response.json()["detail"]

    def test_agent_get_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.get("/api/agents/example-agent")
        assert response.status_code == 403

    def test_agent_name_check_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.get("/api/agents/check", params={"name": "example-agent"})
        assert response.status_code == 403

    def test_agent_create_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.post("/api/agents", json={"name": "example-agent", "soul": "blocked"})
        assert response.status_code == 403

    def test_agent_portability_routes_return_403(self, disabled_agent_client):
        package = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {"name": "example-agent", "soul": "blocked"},
        }
        assert disabled_agent_client.post("/api/agents/import", json=package).status_code == 403
        assert disabled_agent_client.get("/api/agents/example-agent/export").status_code == 403

    def test_agent_update_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.put("/api/agents/example-agent", json={"description": "blocked"})
        assert response.status_code == 403

    def test_agent_delete_returns_403(self, disabled_agent_client):
        response = disabled_agent_client.delete("/api/agents/example-agent")
        assert response.status_code == 403

    def test_user_profile_routes_return_403(self, disabled_agent_client):
        get_response = disabled_agent_client.get("/api/user-profile")
        put_response = disabled_agent_client.put("/api/user-profile", json={"content": "blocked"})

        assert get_response.status_code == 403
        assert put_response.status_code == 403


class TestDeleteAgentActiveRunGuard:
    """Acceptance tests for #10135: prevent deleting custom agents while runs are active."""

    @staticmethod
    def _make_start_run_request(
        run_manager,
        *,
        user_id: str,
        app_config=None,
    ):
        from types import SimpleNamespace

        from langgraph.checkpoint.memory import InMemorySaver

        from deerflow.config.app_config import AppConfig
        from deerflow.config.sandbox_config import SandboxConfig
        from deerflow.runtime import MemoryStreamBridge
        from deerflow.runtime.events.store.memory import MemoryRunEventStore
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        class _MemoryThreadStore:
            def __init__(self) -> None:
                self._threads: dict[str, dict] = {}

            async def get(self, thread_id: str, *, user_id: str | None = None):
                return self._threads.get(thread_id)

            async def upsert(self, thread_id: str, **kwargs):
                rec = {"thread_id": thread_id, "incarnation": "inc-1", **kwargs}
                self._threads[thread_id] = rec
                return rec

            async def check_access(self, thread_id: str, user_id: str, *, require_existing: bool = False) -> bool:
                return True

        cfg = app_config or AppConfig(
            models=[],
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        )
        state = SimpleNamespace(
            run_manager=run_manager,
            stream_bridge=MemoryStreamBridge(),
            thread_store=_MemoryThreadStore(),
            run_store=getattr(run_manager, "_store", None) or MemoryRunStore(),
            checkpointer=InMemorySaver(),
            store=None,
            app_config=cfg,
            config=cfg,
            run_event_store=MemoryRunEventStore(),
            extensions=None,
        )
        req_state = SimpleNamespace(
            user=SimpleNamespace(id=user_id, system_role="user", disabled=False),
            auth_source="session",
            auth=None,
        )
        return SimpleNamespace(
            app=SimpleNamespace(state=state),
            state=req_state,
            headers={},
            cookies={},
            _deerflow_test_bypass_auth=True,
        )

    @staticmethod
    async def _setup_backend_env(tmp_path: Path, backend: str, monkeypatch):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from deerflow.config.agent_storage_config import AgentStorageConfig
        from deerflow.config.app_config import AppConfig, set_app_config
        from deerflow.config.database_config import DatabaseConfig
        from deerflow.config.sandbox_config import SandboxConfig
        from deerflow.persistence.bootstrap import bootstrap_schema
        from deerflow.persistence.run.sql import RunRepository

        db_dir = tmp_path / f"db_{backend}"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "deerflow.db"
        async_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

        engine = create_async_engine(async_url)
        await bootstrap_schema(engine, backend="sqlite")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        run_repo = RunRepository(session_factory)

        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
        monkeypatch.setattr("deerflow.config.paths._paths", None)
        app_config = AppConfig(
            models=[],
            sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            database=DatabaseConfig(backend="sqlite", sqlite_dir=str(db_dir)),
            agent_storage=AgentStorageConfig(backend=backend),
        )
        set_app_config(app_config)
        set_agents_api_config(AgentsApiConfig(enabled=True))
        return engine, session_factory, run_repo, app_config

    @staticmethod
    async def _teardown_backend_env(engine, previous_api_config):
        from deerflow.config.app_config import reset_app_config

        set_agents_api_config(previous_api_config)
        reset_app_config()
        await engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    @pytest.mark.parametrize("active_status", ["pending", "running"])
    async def test_delete_rejected_409_while_run_active_or_queued(self, tmp_path: Path, monkeypatch, backend: str, active_status: str):
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.config.paths import get_paths
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("guard-agent", {"description": "active-check"}, "Keep me safe", user_id="alice")
            # Seed a co-located memory file to prove rejected delete does not touch memory.
            mem_dir = get_paths().user_agent_dir("alice", "guard-agent")
            mem_dir.mkdir(parents=True, exist_ok=True)
            mem_file = mem_dir / "memory.json"
            mem_file.write_text('{"facts": ["keep"]}', encoding="utf-8")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            entered = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                if active_status == "running":
                    await mgr.set_status(record.run_id, RunStatus.running)
                entered.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
            ):
                record = await start_run(
                    RunCreateRequest(assistant_id="guard-agent", input={"messages": [{"role": "user", "content": "hi"}]}),
                    f"thread-{backend}-{active_status}",
                    req,
                )
                await asyncio.wait_for(entered.wait(), timeout=5)

                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("guard-agent", req)

                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"
                # Agent config, SOUL, and memory must remain completely intact.
                defn = store.get_definition("guard-agent", user_id="alice")
                assert defn.config.description == "active-check"
                assert defn.soul == "Keep me safe"
                assert mem_file.read_text(encoding="utf-8") == '{"facts": ["keep"]}'
                # Deletion must not silently cancel the active run.
                persisted = await run_repo.get(record.run_id, user_id="alice")
                assert persisted is not None
                assert persisted["status"] == active_status
                assert not record.abort_event.is_set()

                # Once the run settles, deletion succeeds and completed run history stays intact.
                release.set()
                assert record.task is not None
                await asyncio.wait_for(record.task, timeout=5)

                await agents_router.delete_agent("guard-agent", req)
                assert not store.exists("guard-agent", user_id="alice")
                completed = await run_repo.get(record.run_id, user_id="alice")
                assert completed is not None
                assert completed["status"] == "success"
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    @pytest.mark.parametrize("terminal_status", ["success", "error", "interrupted", "timeout", "waiting_for_input"])
    async def test_delete_allowed_when_only_terminal_runs_exist(self, tmp_path: Path, monkeypatch, backend: str, terminal_status: str):
        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("done-agent", {"description": "done"}, "soul", user_id="alice")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
            rec = await run_manager.create_or_reject(
                f"thread-term-{backend}-{terminal_status}",
                "done-agent",
                user_id="alice",
                agent_name="done-agent",
                agent_owner_user_id="alice",
            )
            await run_manager.set_status(rec.run_id, RunStatus(terminal_status))

            await agents_router.delete_agent("done-agent", req)
            assert not store.exists("done-agent", user_id="alice")
            # Completed run history must remain intact.
            row = await run_repo.get(rec.run_id, user_id="alice")
            assert row is not None
            assert row["status"] == terminal_status
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_same_name_agents_owned_by_different_users_are_isolated(self, tmp_path: Path, monkeypatch, backend: str):
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        try:
            store = get_agent_store()
            store.create("planner", {"description": "alice planner"}, "alice soul", user_id="alice")
            store.create("planner", {"description": "bob planner"}, "bob soul", user_id="bob")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            bob_run = await run_manager.create_or_reject(
                f"thread-bob-{backend}",
                "planner",
                user_id="bob",
                agent_name="planner",
                agent_owner_user_id="bob",
            )

            # Alice deleting her own "planner" is NOT blocked by Bob's active run.
            alice_token = set_current_user(SimpleNamespace(id="alice"))
            try:
                alice_req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
                await agents_router.delete_agent("planner", alice_req)
            finally:
                reset_current_user(alice_token)

            assert not store.exists("planner", user_id="alice")
            assert store.exists("planner", user_id="bob")

            # Bob deleting his own "planner" IS blocked by his active run.
            bob_token = set_current_user(SimpleNamespace(id="bob"))
            try:
                bob_req = self._make_start_run_request(run_manager, user_id="bob", app_config=app_config)
                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("planner", bob_req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"
            finally:
                reset_current_user(bob_token)

            assert store.exists("planner", user_id="bob")
            row = await run_repo.get(bob_run.run_id, user_id="bob")
            assert row is not None and row["status"] == "pending"
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_shared_agent_active_run_blocks_owner_delete_and_preserves_member_403(self, tmp_path: Path, monkeypatch):
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import AgentShare, get_agent_store
        from deerflow.persistence.user.model import UserGroupRow, UserRow
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        try:
            async with session_factory() as session:
                session.add_all(
                    [
                        UserRow(id="alice", email="alice@example.com", system_role="admin", disabled=False),
                        UserRow(id="bob", email="bob@example.com", system_role="user", disabled=False),
                        UserGroupRow(user_id="bob", provider="keycloak", group_name="/team"),
                    ]
                )
                await session.commit()

            store = get_agent_store()
            store.create("shared-reviewer", {"description": "admin shared"}, "shared soul", user_id="alice")
            store.set_shares("shared-reviewer", [AgentShare("keycloak", "/team")], user_id="alice")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            entered = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                entered.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            # Bob starts a run on Alice's shared agent.
            bob_token = set_current_user(SimpleNamespace(id="bob"))
            try:
                bob_req = self._make_start_run_request(run_manager, user_id="bob", app_config=app_config)
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
                ):
                    record = await start_run(
                        RunCreateRequest(assistant_id="shared-reviewer", input={"messages": [{"role": "user", "content": "review"}]}),
                        "thread-shared-bob",
                        bob_req,
                    )
                    await asyncio.wait_for(entered.wait(), timeout=5)

                # Run row records the resolved owner (alice), not just the caller (bob).
                row = await run_repo.get(record.run_id, user_id="bob")
                assert row is not None
                assert row["agent_name"] == "shared-reviewer"
                assert row["agent_owner_user_id"] == "alice"

                # Member Bob still gets 403 (authorization check runs before active-run check).
                with pytest.raises(HTTPException) as member_exc:
                    await agents_router.delete_agent("shared-reviewer", bob_req)
                assert member_exc.value.status_code == 403
            finally:
                reset_current_user(bob_token)

            # Owner Alice gets 409 while Bob's shared-agent run is active.
            alice_token = set_current_user(SimpleNamespace(id="alice"))
            try:
                alice_req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
                with pytest.raises(HTTPException) as owner_exc:
                    await agents_router.delete_agent("shared-reviewer", alice_req)
                assert owner_exc.value.status_code == 409
                assert owner_exc.value.detail["code"] == "agent_has_active_runs"
                assert store.exists("shared-reviewer", user_id="alice")

                # Once Bob's run completes, Alice can delete her shared agent.
                release.set()
                assert record.task is not None
                await asyncio.wait_for(record.task, timeout=5)

                await agents_router.delete_agent("shared-reviewer", alice_req)
                assert not store.exists("shared-reviewer", user_id="alice")
            finally:
                reset_current_user(alice_token)
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_concurrent_delete_and_run_admission_across_two_gateways(self, tmp_path: Path, monkeypatch, backend: str):
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            gateway_a = RunManager(store=run_repo, worker_id="gw-a")
            gateway_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gateway_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gateway_b, user_id="alice", app_config=app_config)

            # Case 1: Gateway A holds the durable agent_delete reservation; Gateway B
            # cannot admit a new run for that agent in the middle of deletion.
            store.create("race-a", {"description": "race"}, "soul", user_id="alice")
            delete_entered = threading.Event()
            release_delete = threading.Event()
            real_cancel = agents_router._cancel_pending_memory_for_agent

            def paused_cancel(name, user_id):
                delete_entered.set()
                assert release_delete.wait(timeout=5)
                real_cancel(name, user_id)

            monkeypatch.setattr(agents_router, "_cancel_pending_memory_for_agent", paused_cancel)
            delete_task = asyncio.create_task(agents_router.delete_agent("race-a", req_a))
            try:
                assert await asyncio.to_thread(delete_entered.wait, 5)
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=AssertionError("worker must not launch during delete")),
                    pytest.raises(HTTPException) as admit_exc,
                ):
                    await start_run(
                        RunCreateRequest(assistant_id="race-a", input={"messages": [{"role": "user", "content": "hi"}]}),
                        f"thread-race-a-{backend}",
                        req_b,
                    )
                assert admit_exc.value.status_code == 409
                assert admit_exc.value.detail["code"] == "agent_deletion_in_progress"
            finally:
                release_delete.set()
                await delete_task
            monkeypatch.setattr(agents_router, "_cancel_pending_memory_for_agent", real_cancel)
            assert not store.exists("race-a", user_id="alice")
            assert await run_repo.list_by_thread(f"thread-race-a-{backend}", user_id="alice") == []

            # Case 2: Gateway B passes early config load, Gateway A deletes the agent
            # completely before Gateway B reaches durable admission; Gateway B's
            # admission recheck cancels/avoids the unborn run and rejects with 409.
            store.create("race-b", {"description": "race"}, "soul", user_id="alice")
            from app.gateway import services as gw_services

            real_load = gw_services._load_scope_agent_target
            load_done = asyncio.Event()
            resume_b = asyncio.Event()

            async def paused_load(*args, **kwargs):
                result = await real_load(*args, **kwargs)
                load_done.set()
                await resume_b.wait()
                return result

            worker_called = False

            async def unexpected_worker(*_args, **_kwargs):
                nonlocal worker_called
                worker_called = True

            with (
                patch.object(gw_services, "_load_scope_agent_target", side_effect=paused_load),
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=unexpected_worker),
            ):
                run_task = asyncio.create_task(
                    start_run(
                        RunCreateRequest(assistant_id="race-b", input={"messages": [{"role": "user", "content": "hi"}]}),
                        f"thread-race-b-{backend}",
                        req_b,
                    )
                )
                await asyncio.wait_for(load_done.wait(), timeout=5)
                await agents_router.delete_agent("race-b", req_a)
                assert not store.exists("race-b", user_id="alice")
                resume_b.set()

                with pytest.raises(HTTPException) as late_exc:
                    await run_task
                assert late_exc.value.status_code == 409
                assert late_exc.value.detail["code"] == "agent_deleted"
            assert not worker_called
            # No pending/running run may remain after the aborted admission.
            rows = await run_repo.list_by_thread(f"thread-race-b-{backend}", user_id="alice")
            assert all(row["status"] not in ("pending", "running") for row in rows)
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_mixed_case_and_context_agent_name_routing_blocks_delete(self, tmp_path: Path, monkeypatch, backend: str):
        """Runs routed via context['agent_name'] (assistant_id='lead_agent') and mixed case still block DELETE."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("my-planner", {"description": "case"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            entered = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                entered.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
            ):
                rec = await start_run(
                    RunCreateRequest(
                        assistant_id="lead_agent",
                        context={"agent_name": "My-Planner"},
                        input={"messages": [{"role": "user", "content": "hi"}]},
                    ),
                    f"thread-ctx-{backend}",
                    req,
                )
                await asyncio.wait_for(entered.wait(), timeout=5)

                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("MY-PLANNER", req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"

                release.set()
                assert rec.task is not None
                await asyncio.wait_for(rec.task, timeout=5)

            await agents_router.delete_agent("MY-PLANNER", req)
            assert not store.exists("my-planner", user_id="alice")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_multiple_threads_keep_delete_blocked_until_all_settle(self, tmp_path: Path, monkeypatch, backend: str):
        """Completing one thread's run does not allow deletion while another thread still runs the agent."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("multi-agent", {"description": "multi"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            r1 = await run_manager.create_or_reject(
                f"t1-{backend}",
                "multi-agent",
                user_id="alice",
                agent_name="multi-agent",
                agent_owner_user_id="alice",
            )
            r2 = await run_manager.create_or_reject(
                f"t2-{backend}",
                "multi-agent",
                user_id="alice",
                agent_name="multi-agent",
                agent_owner_user_id="alice",
            )
            await run_manager.set_status(r1.run_id, RunStatus.success)

            # r2 is still pending -> delete must still fail with 409.
            with pytest.raises(HTTPException) as exc_info:
                await agents_router.delete_agent("multi-agent", req)
            assert exc_info.value.status_code == 409
            assert exc_info.value.detail["code"] == "agent_has_active_runs"

            await run_manager.set_status(r2.run_id, RunStatus.error, error="boom")
            await agents_router.delete_agent("multi-agent", req)
            assert not store.exists("multi-agent", user_id="alice")
            # Both historical run records remain intact.
            assert (await run_repo.get(r1.run_id, user_id="alice"))["status"] == "success"
            assert (await run_repo.get(r2.run_id, user_id="alice"))["status"] == "error"
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_default_lead_agent_and_bootstrap_runs_do_not_block_custom_agent_delete(self, tmp_path: Path, monkeypatch):
        """Default lead_agent runs and is_bootstrap runs never falsely block deleting custom agent 'lead-agent'."""
        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("lead-agent", {"description": "custom named lead-agent"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            entered_default = asyncio.Event()
            entered_bootstrap = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                if record.thread_id == "t-default":
                    entered_default.set()
                else:
                    entered_bootstrap.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
            ):
                r_default = await start_run(
                    RunCreateRequest(assistant_id="lead_agent", input={"messages": [{"role": "user", "content": "hi"}]}),
                    "t-default",
                    req,
                )
                r_boot = await start_run(
                    RunCreateRequest(
                        assistant_id="lead_agent",
                        context={"agent_name": "lead-agent", "is_bootstrap": True},
                        input={"messages": [{"role": "user", "content": "create"}]},
                    ),
                    "t-bootstrap",
                    req,
                )
                await asyncio.wait_for(entered_default.wait(), timeout=5)
                await asyncio.wait_for(entered_bootstrap.wait(), timeout=5)

                # Neither default lead_agent nor bootstrap run records custom agent ownership.
                assert (await run_repo.get(r_default.run_id, user_id="alice"))["agent_name"] is None
                assert (await run_repo.get(r_boot.run_id, user_id="alice"))["agent_name"] is None

                await agents_router.delete_agent("lead-agent", req)
                assert not store.exists("lead-agent", user_id="alice")

                release.set()
                await asyncio.gather(r_default.task, r_boot.task)
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_shared_agent_shadowing_revocation_and_multi_member_runs(self, tmp_path: Path, monkeypatch):
        """Cover private shadowing of a shared agent, share revocation mid-run, and multiple group members."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import AgentShare, get_agent_store
        from deerflow.persistence.user.model import UserGroupRow, UserRow
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        try:
            async with session_factory() as session:
                session.add_all(
                    [
                        UserRow(id="alice", email="alice@example.com", system_role="admin", disabled=False),
                        UserRow(id="bob", email="bob@example.com", system_role="user", disabled=False),
                        UserRow(id="charlie", email="charlie@example.com", system_role="user", disabled=False),
                        UserGroupRow(user_id="bob", provider="keycloak", group_name="/team"),
                        UserGroupRow(user_id="charlie", provider="keycloak", group_name="/team"),
                    ]
                )
                await session.commit()

            store = get_agent_store()
            run_manager = RunManager(store=run_repo, worker_id="gw-1")

            # 1) Shadowing: Alice shares 'shadowed', Bob creates his own private 'shadowed' and runs it.
            store.create("shadowed", {"description": "alice shared"}, "alice soul", user_id="alice")
            store.set_shares("shadowed", [AgentShare("keycloak", "/team")], user_id="alice")
            store.create("shadowed", {"description": "bob private"}, "bob soul", user_id="bob")

            bob_entered = asyncio.Event()
            bob_release = asyncio.Event()

            async def bob_worker(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                bob_entered.set()
                await bob_release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            bob_token = set_current_user(SimpleNamespace(id="bob"))
            try:
                bob_req = self._make_start_run_request(run_manager, user_id="bob", app_config=app_config)
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=bob_worker),
                ):
                    bob_rec = await start_run(
                        RunCreateRequest(assistant_id="shadowed", input={"messages": [{"role": "user", "content": "hi"}]}),
                        "t-bob-shadow",
                        bob_req,
                    )
                    await asyncio.wait_for(bob_entered.wait(), timeout=5)
                assert (await run_repo.get(bob_rec.run_id, user_id="bob"))["agent_owner_user_id"] == "bob"
            finally:
                reset_current_user(bob_token)

            # Alice CAN delete her shared 'shadowed' because Bob is running his own private copy.
            alice_token = set_current_user(SimpleNamespace(id="alice"))
            try:
                alice_req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
                await agents_router.delete_agent("shadowed", alice_req)
                assert not store.exists("shadowed", user_id="alice")
            finally:
                reset_current_user(alice_token)

            bob_release.set()
            assert bob_rec.task is not None
            await asyncio.wait_for(bob_rec.task, timeout=5)

            # 2) Multi-member + share revocation mid-run: Bob and Charlie both run Alice's shared 'team-bot'.
            store.create("team-bot", {"description": "team"}, "team soul", user_id="alice")
            store.set_shares("team-bot", [AgentShare("keycloak", "/team")], user_id="alice")

            entered_map = {"t-team-bob": asyncio.Event(), "t-team-charlie": asyncio.Event()}
            release_map = {"t-team-bob": asyncio.Event(), "t-team-charlie": asyncio.Event()}

            async def team_worker(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                entered_map[record.thread_id].set()
                await release_map[record.thread_id].wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=team_worker),
            ):
                bt = set_current_user(SimpleNamespace(id="bob"))
                try:
                    rec_bob = await start_run(
                        RunCreateRequest(assistant_id="team-bot", input={"messages": [{"role": "user", "content": "b"}]}),
                        "t-team-bob",
                        self._make_start_run_request(run_manager, user_id="bob", app_config=app_config),
                    )
                finally:
                    reset_current_user(bt)

                ct = set_current_user(SimpleNamespace(id="charlie"))
                try:
                    rec_charlie = await start_run(
                        RunCreateRequest(assistant_id="team-bot", input={"messages": [{"role": "user", "content": "c"}]}),
                        "t-team-charlie",
                        self._make_start_run_request(run_manager, user_id="charlie", app_config=app_config),
                    )
                finally:
                    reset_current_user(ct)

                await asyncio.wait_for(entered_map["t-team-bob"].wait(), timeout=5)
                await asyncio.wait_for(entered_map["t-team-charlie"].wait(), timeout=5)

            # Even after Alice revokes shares AND Bob finishes, Charlie's in-flight run still blocks deletion.
            store.set_shares("team-bot", [], user_id="alice")
            release_map["t-team-bob"].set()
            assert rec_bob.task is not None
            await asyncio.wait_for(rec_bob.task, timeout=5)

            alice_token = set_current_user(SimpleNamespace(id="alice"))
            try:
                alice_req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("team-bot", alice_req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"

                release_map["t-team-charlie"].set()
                assert rec_charlie.task is not None
                await asyncio.wait_for(rec_charlie.task, timeout=5)

                await agents_router.delete_agent("team-bot", alice_req)
                assert not store.exists("team-bot", user_id="alice")
            finally:
                reset_current_user(alice_token)
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_internal_owner_header_run_blocks_owner_delete(self, tmp_path: Path, monkeypatch):
        """Scheduled/channel runs admitted via internal auth + owner header block that owner's DELETE."""
        from fastapi import HTTPException

        from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE
        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        try:
            store = get_agent_store()
            store.create("cron-agent", {"description": "scheduled"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")

            internal_req = self._make_start_run_request(run_manager, user_id="internal", app_config=app_config)
            internal_req.state.user = SimpleNamespace(id="internal", system_role=INTERNAL_SYSTEM_ROLE, disabled=False)
            internal_req.state.auth_source = AUTH_SOURCE_INTERNAL
            internal_req.headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: "alice"}

            entered = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                entered.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
                patch("app.gateway.services.resolve_trusted_internal_owner_for_attribution", new=AsyncMock(return_value=SimpleNamespace(id="alice", disabled=False))),
            ):
                rec = await start_run(
                    RunCreateRequest(assistant_id="cron-agent", input={"messages": [{"role": "user", "content": "tick"}]}),
                    "t-cron-alice",
                    internal_req,
                )
                await asyncio.wait_for(entered.wait(), timeout=5)

            alice_token = set_current_user(SimpleNamespace(id="alice"))
            try:
                alice_req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("cron-agent", alice_req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"

                release.set()
                assert rec.task is not None
                await asyncio.wait_for(rec.task, timeout=5)
                await agents_router.delete_agent("cron-agent", alice_req)
                assert not store.exists("cron-agent", user_id="alice")
            finally:
                reset_current_user(alice_token)
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_concurrent_duplicate_deletes_and_idempotent_retry_during_delete(self, tmp_path: Path, monkeypatch):
        """Second concurrent DELETE returns 409; idempotent retry of an existing run still replays while delete is active."""
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run_reporting_reuse
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("idem-agent", {"description": "idem"}, "soul", user_id="alice")
            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            # Create and complete an idempotent run on Gateway A.
            body = RunCreateRequest(assistant_id="idem-agent", input={"messages": [{"role": "user", "content": "once"}]})
            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", new=AsyncMock()),
            ):
                first = await start_run_reporting_reuse(body, "t-idem", req_a, idempotency_key="http:alice:t-idem:k1")
                await gw_a.set_status(first.record.run_id, RunStatus.success)

            # Hold delete in flight on Gateway A.
            entered = threading.Event()
            release = threading.Event()
            real_cancel = agents_router._cancel_pending_memory_for_agent

            def paused_cancel(name, user_id):
                entered.set()
                assert release.wait(timeout=5)
                real_cancel(name, user_id)

            monkeypatch.setattr(agents_router, "_cancel_pending_memory_for_agent", paused_cancel)
            delete_task = asyncio.create_task(agents_router.delete_agent("idem-agent", req_a))
            try:
                assert await asyncio.to_thread(entered.wait, 5)

                # Concurrent second DELETE gets 409 agent_deletion_in_progress.
                with pytest.raises(HTTPException) as dup_exc:
                    await agents_router.delete_agent("idem-agent", req_b)
                assert dup_exc.value.status_code == 409
                assert dup_exc.value.detail["code"] == "agent_deletion_in_progress"

                # Idempotent retry of the ALREADY-ADMITTED run replays cleanly instead of 409ing.
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=AssertionError("retry must not launch worker")),
                ):
                    replayed = await start_run_reporting_reuse(body, "t-idem", req_b, idempotency_key="http:alice:t-idem:k1")
                assert replayed.reused is True
                assert replayed.record.run_id == first.record.run_id

                # Brand-new idempotency key is rejected with 409 agent_deletion_in_progress.
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=AssertionError("must not launch")),
                    pytest.raises(HTTPException) as new_exc,
                ):
                    await start_run_reporting_reuse(body, "t-idem", req_b, idempotency_key="http:alice:t-idem:k2")
                assert new_exc.value.status_code == 409
                assert new_exc.value.detail["code"] == "agent_deletion_in_progress"
            finally:
                release.set()
                await delete_task
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store_kind", ["memory", "sqlite", "none"])
    async def test_interrupt_strategy_rejected_during_agent_delete_without_disrupting_existing_run(self, tmp_path: Path, monkeypatch, store_kind: str):
        """A run with multitask_strategy='interrupt' targeting a deleting agent fails without interrupting the thread's live run."""
        from deerflow.runtime import AgentDeletionInProgressError, RunManager, RunStatus
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        engine = None
        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        try:
            if store_kind == "sqlite":
                engine, _sf, store, _cfg = await self._setup_backend_env(tmp_path, "file", monkeypatch)
            elif store_kind == "memory":
                store = MemoryRunStore()
            else:
                store = None

            mgr = RunManager(store=store, worker_id="gw-1")
            live = await mgr.create_or_reject("t-live", "lead_agent", user_id="alice")
            await mgr.set_status(live.run_id, RunStatus.running)

            async with mgr.reserve_agent_deletion("doomed", owner_user_id="alice"):
                with pytest.raises(AgentDeletionInProgressError):
                    await mgr.create_or_reject(
                        "t-live",
                        "doomed",
                        user_id="alice",
                        multitask_strategy="interrupt",
                        agent_name="doomed",
                        agent_owner_user_id="alice",
                    )

            # The live run on t-live must remain completely untouched.
            current = await mgr.get(live.run_id, user_id="alice")
            assert current is not None
            assert current.status == RunStatus.running
        finally:
            if engine is not None:
                await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_reservation_released_after_failed_or_cancelled_delete_and_recreate_cycle(self, tmp_path: Path, monkeypatch):
        """Failed delete (500), cancelled delete, and delete->recreate->run cycles never leave wedged reservations."""
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("phoenix", {"description": "v1"}, "soul1", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            # 1) store.delete raises OSError -> 500, reservation MUST be released.
            store_cls = type(store)
            real_delete = store_cls.delete
            with patch.object(store_cls, "delete", side_effect=OSError("disk busy")):
                with pytest.raises(HTTPException) as err_exc:
                    await agents_router.delete_agent("phoenix", req)
                assert err_exc.value.status_code == 500

            # Immediate new run succeeds after the failed delete.
            rec1 = await run_manager.create_or_reject("t-p1", "phoenix", user_id="alice", agent_name="phoenix", agent_owner_user_id="alice")
            await run_manager.set_status(rec1.run_id, RunStatus.success)

            # 2) Repeated cancellation mid-delete drains write AND releases reservation.
            started = threading.Event()
            release = threading.Event()

            def slow_delete(self_store, name, *, user_id=None):
                started.set()
                assert release.wait(timeout=5)
                return real_delete(self_store, name, user_id=user_id)

            monkeypatch.setattr(store_cls, "delete", slow_delete)
            task = asyncio.create_task(agents_router.delete_agent("phoenix", req))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                task.cancel()
                await asyncio.sleep(0.02)
                task.cancel()
                await asyncio.sleep(0.02)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                monkeypatch.setattr(store_cls, "delete", real_delete)

            assert not store.exists("phoenix", user_id="alice")

            # 3) Recreate with same name, start active run -> blocked with 409 -> complete -> 204.
            store.create("phoenix", {"description": "v2"}, "soul2", user_id="alice")
            rec2 = await run_manager.create_or_reject("t-p2", "phoenix", user_id="alice", agent_name="phoenix", agent_owner_user_id="alice")
            with pytest.raises(HTTPException) as active_exc:
                await agents_router.delete_agent("phoenix", req)
            assert active_exc.value.status_code == 409
            assert active_exc.value.detail["code"] == "agent_has_active_runs"

            await run_manager.set_status(rec2.run_id, RunStatus.success)
            await agents_router.delete_agent("phoenix", req)
            assert not store.exists("phoenix", user_id="alice")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_expired_peer_agent_delete_reservation_reclaimed_while_live_peer_blocks(self, tmp_path: Path, monkeypatch):
        """A crashed peer's expired agent_delete row does not wedge runs/deletes; a live peer lease still blocks."""
        from datetime import UTC, datetime, timedelta

        from deerflow.runtime import AgentDeletionInProgressError, RunManager
        from deerflow.runtime.runs.manager import agent_delete_operation_thread_id

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, _app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        try:
            live_peer = RunManager(store=run_repo, worker_id="gw-live")

            # 1) Live peer lease in the future -> blocks both run admission and delete on gw-live.
            future_lease = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
            live_res_tid = agent_delete_operation_thread_id("alice", "live-lock")
            await run_repo.put(
                "res-live",
                thread_id=live_res_tid,
                user_id="alice",
                status="pending",
                operation_kind="agent_delete",
                owner_worker_id="gw-other",
                lease_expires_at=future_lease,
                agent_name="live-lock",
                agent_owner_user_id="alice",
            )
            with pytest.raises(AgentDeletionInProgressError):
                await live_peer.create_or_reject("t-blocked", "live-lock", user_id="alice", agent_name="live-lock", agent_owner_user_id="alice")
            with pytest.raises(AgentDeletionInProgressError):
                async with live_peer.reserve_agent_deletion("live-lock", owner_user_id="alice"):
                    pass

            # 2) Expired peer lease from crashed worker -> gw-live reclaims and admits cleanly.
            expired_lease = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
            exp_res_tid = agent_delete_operation_thread_id("alice", "crashed-lock")
            await run_repo.put(
                "res-expired",
                thread_id=exp_res_tid,
                user_id="alice",
                status="pending",
                operation_kind="agent_delete",
                owner_worker_id="gw-crashed",
                lease_expires_at=expired_lease,
                agent_name="crashed-lock",
                agent_owner_user_id="alice",
            )
            async with live_peer.reserve_agent_deletion("crashed-lock", owner_user_id="alice"):
                pass
            reclaimed = await run_repo.get("res-expired", user_id="alice")
            assert reclaimed is not None and reclaimed["status"] == "interrupted"

            # 3) Startup orphan reconciliation cleans up an expired agent_delete row without crashing.
            exp_res_tid2 = agent_delete_operation_thread_id("alice", "orphan-lock")
            await run_repo.put(
                "res-orphan",
                thread_id=exp_res_tid2,
                user_id="alice",
                status="pending",
                operation_kind="agent_delete",
                owner_worker_id="gw-crashed",
                lease_expires_at=expired_lease,
                agent_name="orphan-lock",
                agent_owner_user_id="alice",
            )
            recovered = await live_peer.reconcile_orphaned_inflight_runs(error="orphan cleanup")
            # Non-run reservations are cleaned up in the DB without emitting run-recovery notifications.
            assert all(r.run_id != "res-orphan" for r in recovered)
            orphan_row = await run_repo.get("res-orphan", user_id="alice")
            assert orphan_row is not None and orphan_row["status"] == "error"
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    def test_http_delete_wire_contract_and_fail_closed_503_without_run_manager(self, agent_client, tmp_path):
        """End-to-end HTTP TestClient verifies 409 JSON envelope and 503 fail-closed when run_manager is missing."""
        from _router_auth_helpers import make_authed_test_app

        from app.gateway.routers.agents import router
        from deerflow.runtime.user_context import get_effective_user_id

        assert agent_client.post("/api/agents", json={"name": "http-busy", "soul": "busy"}).status_code == 201
        user_id = get_effective_user_id()
        run_manager = agent_client.app.state.run_manager
        asyncio.run(
            run_manager.create_or_reject(
                "t-http-busy",
                "http-busy",
                user_id=user_id,
                agent_name="http-busy",
                agent_owner_user_id=user_id,
            )
        )

        resp = agent_client.delete("/api/agents/http-busy")
        assert resp.status_code == 409
        body = resp.json()
        assert body["detail"]["code"] == "agent_has_active_runs"
        assert "http-busy" in body["detail"]["message"]

        # Fail closed (503) if an app mounts the agents router without run_manager.
        bare_app = make_authed_test_app()
        bare_app.include_router(router)
        with TestClient(bare_app) as bare_client:
            fail_closed = bare_client.delete("/api/agents/http-busy")
            assert fail_closed.status_code == 503

    def test_postgres_advisory_lock_key_and_partial_index_compilation(self):
        """Verify PostgreSQL advisory lock key bounds/uniqueness and partial index DDL compilation."""
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.schema import CreateIndex

        from deerflow.persistence.run.model import RunRow
        from deerflow.persistence.run.sql import _agent_pg_advisory_lock_key

        k_lower = _agent_pg_advisory_lock_key("alice", "planner")
        k_upper = _agent_pg_advisory_lock_key("alice", "PLANNER")
        k_other_owner = _agent_pg_advisory_lock_key("bob", "planner")
        k_concat_a = _agent_pg_advisory_lock_key("a", "bc")
        k_concat_b = _agent_pg_advisory_lock_key("ab", "c")

        for k in (k_lower, k_upper, k_other_owner, k_concat_a, k_concat_b):
            assert -(2**63) <= k < 2**63
        assert k_lower == k_upper
        assert k_lower != k_other_owner
        assert k_concat_a != k_concat_b

        idx = next(i for i in RunRow.__table__.indexes if i.name == "ix_runs_agent_active")
        ddl = str(CreateIndex(idx).compile(dialect=postgresql.dialect()))
        assert "ix_runs_agent_active" in ddl
        assert "WHERE status IN ('pending', 'running') AND operation_kind IN ('run', 'agent_delete', 'agent_run_hold') AND agent_name IS NOT NULL" in ddl

    @pytest.mark.asyncio
    @pytest.mark.parametrize("yaml_name", ["helper", "Research Helper"])
    async def test_file_agent_with_mismatched_or_spaced_yaml_name_is_guarded_by_dir_key(self, tmp_path: Path, monkeypatch, yaml_name: str):
        """Regression for P1-2: guard keys off the directory name, not config.yaml's `name:` field."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.config.paths import get_paths
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            agent_dir = get_paths().user_agent_dir("alice", "ag")
            agent_dir.mkdir(parents=True, exist_ok=True)
            (agent_dir / "config.yaml").write_text(f"name: {yaml_name}\ndescription: test\n", encoding="utf-8")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            entered = asyncio.Event()
            release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                entered.set()
                await release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
            ):
                rec = await start_run(
                    RunCreateRequest(assistant_id="ag", input={"messages": [{"role": "user", "content": "hi"}]}),
                    f"t-yaml-name-{yaml_name.replace(' ', '_')}",
                    req,
                )
                await asyncio.wait_for(entered.wait(), timeout=5)

                row = await run_repo.get(rec.run_id, user_id="alice")
                assert row is not None
                assert row["agent_name"] == "ag"
                assert row["agent_owner_user_id"] == "alice"

                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("ag", req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_has_active_runs"

                release.set()
                assert rec.task is not None
                await asyncio.wait_for(rec.task, timeout=5)

            await agents_router.delete_agent("ag", req)
            assert not agent_dir.exists()
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_cancelled_agent_delete_after_store_commit_before_local_register_does_not_wedge(self, tmp_path: Path, monkeypatch):
        """Regression for P1-3: cancelling DELETE between DB commit and local registration cleans up the row."""
        from deerflow.runtime import RunManager

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, _app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        try:
            mgr = RunManager(store=run_repo, worker_id="gw-1")
            real_create = run_repo.create_thread_operation_atomic
            committed = asyncio.Event()
            proceed = asyncio.Event()

            async def delayed_after_commit(*args, **kwargs):
                result = await real_create(*args, **kwargs)
                committed.set()
                await proceed.wait()
                return result

            monkeypatch.setattr(run_repo, "create_thread_operation_atomic", delayed_after_commit)

            async def run_reserve():
                async with mgr.reserve_agent_deletion("wedge-test", owner_user_id="alice"):
                    pass

            task = asyncio.create_task(run_reserve())
            await asyncio.wait_for(committed.wait(), timeout=5)
            task.cancel()
            proceed.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            monkeypatch.setattr(run_repo, "create_thread_operation_atomic", real_create)
            # Neither a subsequent run nor a subsequent delete may be wedged.
            rec = await mgr.create_or_reject("t-after-cancel", "wedge-test", user_id="alice", agent_name="wedge-test", agent_owner_user_id="alice")
            assert rec.status.value == "pending"
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_interrupt_strategy_does_not_kill_existing_run_when_target_agent_already_deleted(self, tmp_path: Path, monkeypatch, backend: str):
        """Regression for P1-4: interrupt/rollback on a just-deleted agent must not kill the thread's live run."""
        from fastapi import HTTPException

        from app.gateway import services as gw_services
        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import AgentDeletedError, RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("doomed-int", {"description": "doomed"}, "soul", user_id="alice")

            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            # Seed an active lead_agent run on the thread.
            live = await gw_b.create_or_reject(f"t-int-{backend}", "lead_agent", user_id="alice")
            await gw_b.set_status(live.run_id, RunStatus.running)

            real_load = gw_services._load_scope_agent_target
            loaded = asyncio.Event()
            resume = asyncio.Event()

            async def paused_load(*args, **kwargs):
                res = await real_load(*args, **kwargs)
                loaded.set()
                await resume.wait()
                return res

            with (
                patch.object(gw_services, "_load_scope_agent_target", side_effect=paused_load),
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=AssertionError("worker must not start")),
            ):
                t = asyncio.create_task(
                    start_run(
                        RunCreateRequest(
                            assistant_id="doomed-int",
                            multitask_strategy="interrupt",
                            input={"messages": [{"role": "user", "content": "hi"}]},
                        ),
                        f"t-int-{backend}",
                        req_b,
                    )
                )
                await asyncio.wait_for(loaded.wait(), timeout=5)
                await agents_router.delete_agent("doomed-int", req_a)
                resume.set()
                with pytest.raises(HTTPException) as exc_info:
                    await t
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_deleted"

            # The thread's existing live run must NOT have been interrupted.
            current = await run_repo.get(live.run_id, user_id="alice")
            assert current is not None and current["status"] == "running"

            # Also prove DB-level atomic AgentRow check protects against racing past pre-check.
            if backend == "db":
                with pytest.raises(AgentDeletedError):
                    await gw_b.create_or_reject(
                        f"t-int-{backend}",
                        "doomed-int",
                        user_id="alice",
                        multitask_strategy="interrupt",
                        agent_name="doomed-int",
                        agent_owner_user_id="alice",
                        agent_caller_user_id="alice",
                    )
                still_live = await run_repo.get(live.run_id, user_id="alice")
                assert still_live is not None and still_live["status"] == "running"
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_lease_loss_before_vs_during_delete_reports_accurate_outcome(self, tmp_path: Path, monkeypatch):
        """Regression for P2-1: lease loss before delete aborts safely (409); lease loss *during* an already-started delete reports 204."""
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            # 1) Lease lost BEFORE delete starts -> 409 and agent is NOT deleted.
            store.create("lease-before", {"description": "keep"}, "soul", user_id="alice")
            with patch.object(run_manager, "owns_active_admission", new=AsyncMock(return_value=False)):
                with pytest.raises(HTTPException) as exc_info:
                    await agents_router.delete_agent("lease-before", req)
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_delete_conflict"
            assert store.exists("lease-before", user_id="alice")

            # 2) Lease lost *during* store.delete (setting abort_event AND cancelling the
            # request task while run_drained_write drains the worker thread) -> reports
            # the real 204 deletion outcome instead of a misleading 409.
            store.create("lease-during", {"description": "gone"}, "soul", user_id="alice")
            delete_entered = threading.Event()
            release_delete = threading.Event()
            store_cls = type(store)
            real_delete = store_cls.delete

            def paused_delete(self_store, name, *, user_id=None):
                delete_entered.set()
                assert release_delete.wait(timeout=5)
                return real_delete(self_store, name, user_id=user_id)

            monkeypatch.setattr(store_cls, "delete", paused_delete)
            delete_task = asyncio.create_task(agents_router.delete_agent("lease-during", req))
            try:
                assert await asyncio.to_thread(delete_entered.wait, 5)
                # Simulate heartbeat lease loss: set abort_event and cancel the reservation task.
                reservations = [r for r in run_manager._runs.values() if r.operation_kind.value == "agent_delete" and r.agent_name == "lease-during"]
                assert len(reservations) == 1
                reservations[0].abort_event.set()
                delete_task.cancel()
                await asyncio.sleep(0.02)
                release_delete.set()
                # Must return cleanly (None -> HTTP 204), not raise HTTP 409.
                assert await delete_task is None
            finally:
                release_delete.set()
                monkeypatch.setattr(store_cls, "delete", real_delete)
            assert not store.exists("lease-during", user_id="alice")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_legacy_and_memory_only_delete_rejections_do_not_cancel_buffered_memory(self, tmp_path: Path, monkeypatch, backend: str):
        """Regression for P2-2 + Nit 2: rejecting legacy or memory-only dirs on file or db stores preserves buffered memory."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.agents.memory.manager import get_memory_manager, reset_memory_manager
        from deerflow.config.memory_config import MemoryConfig, get_memory_config, set_memory_config
        from deerflow.config.paths import get_paths
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        orig_mem = get_memory_config()
        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        reset_memory_manager()
        set_memory_config(MemoryConfig(enabled=True, manager_class="deermem", backend_config={"storage_path": str(tmp_path / "mem")}))
        try:
            paths = get_paths()
            mem_only_dir = paths.user_agent_dir("alice", "mem-only")
            mem_only_dir.mkdir(parents=True, exist_ok=True)
            (mem_only_dir / "memory.json").write_text('{"facts": []}', encoding="utf-8")

            manager = get_memory_manager()
            with patch.object(manager._queue, "_schedule_timer"):
                manager._queue.add(thread_id="t2", messages=["m"], agent_name="mem-only", user_id="alice")
                if backend == "file":
                    legacy_dir = paths.agent_dir("legacy-bot")
                    legacy_dir.mkdir(parents=True, exist_ok=True)
                    (legacy_dir / "config.yaml").write_text("name: legacy-bot\n", encoding="utf-8")
                    manager._queue.add(thread_id="t1", messages=["m"], agent_name="legacy-bot", user_id="alice")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            if backend == "file":
                with pytest.raises(HTTPException) as legacy_exc:
                    await agents_router.delete_agent("legacy-bot", req)
                assert legacy_exc.value.status_code == 409

            with pytest.raises(HTTPException) as mem_exc:
                await agents_router.delete_agent("mem-only", req)
            assert mem_exc.value.status_code == 409

            assert manager._queue.pending_count == (2 if backend == "file" else 1)
        finally:
            set_memory_config(orig_mem)
            reset_memory_manager()
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_shared_agent_shadowed_mid_admission_reports_agent_target_changed(self, tmp_path: Path, monkeypatch):
        """Regression for Nit #2: shadowing a shared agent before admission reports agent_target_changed, not agent_deleted."""
        from fastapi import HTTPException

        from app.gateway import services as gw_services
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import AgentShare, get_agent_store
        from deerflow.persistence.user.model import UserGroupRow, UserRow
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        try:
            async with session_factory() as session:
                session.add_all(
                    [
                        UserRow(id="alice", email="alice@example.com", system_role="admin", disabled=False),
                        UserRow(id="bob", email="bob@example.com", system_role="user", disabled=False),
                        UserGroupRow(user_id="bob", provider="keycloak", group_name="/team"),
                    ]
                )
                await session.commit()

            store = get_agent_store()
            store.create("shared-change", {"description": "alice"}, "soul", user_id="alice")
            store.set_shares("shared-change", [AgentShare("keycloak", "/team")], user_id="alice")

            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            bob_req = self._make_start_run_request(run_manager, user_id="bob", app_config=app_config)

            real_load = gw_services._load_scope_agent_target
            loaded = asyncio.Event()
            resume = asyncio.Event()

            async def paused_load(*args, **kwargs):
                res = await real_load(*args, **kwargs)
                loaded.set()
                await resume.wait()
                return res

            bob_token = set_current_user(SimpleNamespace(id="bob"))
            try:
                with (
                    patch.object(gw_services, "_load_scope_agent_target", side_effect=paused_load),
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", side_effect=AssertionError("must not start")),
                ):
                    t = asyncio.create_task(
                        start_run(
                            RunCreateRequest(assistant_id="shared-change", input={"messages": [{"role": "user", "content": "hi"}]}),
                            "t-shadow-change",
                            bob_req,
                        )
                    )
                    await asyncio.wait_for(loaded.wait(), timeout=5)
                    # Bob creates a private agent of the same name before admission completes.
                    store.create("shared-change", {"description": "bob private"}, "bob soul", user_id="bob")
                    resume.set()
                    with pytest.raises(HTTPException) as exc_info:
                        await t
                    assert exc_info.value.status_code == 409
                    assert exc_info.value.detail["code"] == "agent_target_changed"
            finally:
                reset_current_user(bob_token)
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_file_agent_deleted_just_before_admission_preserves_existing_run_and_idempotency_key(
        self,
        tmp_path: Path,
        monkeypatch,
    ):
        """Two-Gateway SQLite regression: deleting a file-backed agent right before
        an interrupt run enters admission must neither interrupt the existing run
        nor consume the caller's fresh Idempotency-Key."""
        from contextlib import asynccontextmanager

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("ephemeral-file", {"description": "file agent"}, "soul", user_id="alice")
            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            lead_entered = asyncio.Event()
            lead_release = asyncio.Event()
            second_entered = asyncio.Event()
            second_release = asyncio.Event()

            async def fake_run_agent(_bridge, mgr, record, **_kwargs):
                await mgr.set_status(record.run_id, RunStatus.running)
                if record.assistant_id == "lead_agent":
                    lead_entered.set()
                    await lead_release.wait()
                else:
                    second_entered.set()
                    await second_release.wait()
                await mgr.set_status(record.run_id, RunStatus.success)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=fake_run_agent),
            ):
                # 1) Start an active lead_agent run on Gateway B.
                lead_run = await start_run(
                    RunCreateRequest(assistant_id="lead_agent", input={"messages": [{"role": "user", "content": "keep alive"}]}),
                    "t-file-race",
                    req_b,
                )
                await asyncio.wait_for(lead_entered.wait(), timeout=5)

                # 2) Pause Gateway B right before acquiring deletion exclusion.
                before_hold = asyncio.Event()
                resume_b = asyncio.Event()
                real_reserve = gw_b.reserve_agent_admission
                paused_once = False

                @asynccontextmanager
                async def paused_reserve(*args, **kwargs):
                    nonlocal paused_once
                    if not paused_once:
                        paused_once = True
                        before_hold.set()
                        await resume_b.wait()
                    async with real_reserve(*args, **kwargs) as hold:
                        yield hold

                monkeypatch.setattr(gw_b, "reserve_agent_admission", paused_reserve)

                idem_key = "idem-file-race-recreate"
                req_b_idem = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)
                req_b_idem.headers = {"Idempotency-Key": idem_key}

                b_task = asyncio.create_task(
                    start_run(
                        RunCreateRequest(
                            assistant_id="ephemeral-file",
                            multitask_strategy="interrupt",
                            input={"messages": [{"role": "user", "content": "run custom"}]},
                        ),
                        "t-file-race",
                        req_b_idem,
                    )
                )
                await asyncio.wait_for(before_hold.wait(), timeout=5)

                # 3) Gateway A completes DELETE while Gateway B is paused before admission.
                await agents_router.delete_agent("ephemeral-file", req_a)
                assert not store.exists("ephemeral-file", user_id="alice")

                # 4) Resume Gateway B: must return 409 agent_deleted with zero side effects.
                resume_b.set()
                with pytest.raises(HTTPException) as exc_info:
                    await b_task
                assert exc_info.value.status_code == 409
                assert exc_info.value.detail["code"] == "agent_deleted"

                # Existing lead_agent run must still be running (NOT interrupted).
                lead_row = await run_repo.get(lead_run.run_id, user_id="alice")
                assert lead_row is not None and lead_row["status"] == "running"
                assert not lead_run.abort_event.is_set()

                # Fresh Idempotency-Key must NOT have been consumed.
                assert await run_repo.find_idempotent_run(idem_key, user_id="alice") is None

                # 5) Recreate the agent and retry with the same Idempotency-Key: must admit cleanly.
                store.create("ephemeral-file", {"description": "recreated"}, "soul", user_id="alice")
                lead_release.set()
                assert lead_run.task is not None
                await asyncio.wait_for(lead_run.task, timeout=5)

                retry_start = await start_run(
                    RunCreateRequest(
                        assistant_id="ephemeral-file",
                        multitask_strategy="interrupt",
                        input={"messages": [{"role": "user", "content": "run custom"}]},
                    ),
                    "t-file-race",
                    req_b_idem,
                )
                assert retry_start.idempotency_reused is False
                await asyncio.wait_for(second_entered.wait(), timeout=5)
                second_release.set()
                assert retry_start.task is not None
                await asyncio.wait_for(retry_start.task, timeout=5)
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_cancel_during_admission_hold_release_closes_admitted_run(self, tmp_path: Path, monkeypatch):
        """Cancelling while the hold is released must not strand the admitted run without a worker."""
        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("hold-cancel", {"description": "x"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)

            releasing = asyncio.Event()
            resume = asyncio.Event()
            real_release = run_repo.delete_thread_operation

            async def paused_release(run_id, *, user_id):
                releasing.set()
                await resume.wait()
                await real_release(run_id, user_id=user_id)

            monkeypatch.setattr(run_repo, "delete_thread_operation", paused_release)
            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=AssertionError("must not start")),
            ):
                task = asyncio.create_task(
                    start_run(
                        RunCreateRequest(assistant_id="hold-cancel", input={"messages": [{"role": "user", "content": "hi"}]}),
                        "t-hold-cancel",
                        req,
                    )
                )
                await asyncio.wait_for(releasing.wait(), timeout=5)
                task.cancel()
                await asyncio.sleep(0)
                resume.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

            rows = await run_repo.list_by_thread("t-hold-cancel", user_id="alice")
            assert [row["status"] for row in rows] == ["interrupted"]
            await agents_router.delete_agent("hold-cancel", req)
            assert not store.exists("hold-cancel", user_id="alice")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_delete_retries_failed_admission_hold_release(self, tmp_path: Path, monkeypatch):
        """A hold whose release failed must not block deletion once the store recovers."""
        from deerflow.runtime import AgentActiveRunsConflictError, RunManager

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, _app_config = await self._setup_backend_env(tmp_path, "file", monkeypatch)
        try:
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            with patch.object(run_repo, "delete_thread_operation", side_effect=RuntimeError("db down")):
                async with run_manager.reserve_agent_admission("hold-leak", owner_user_id="alice"):
                    pass
                # While the store still fails, the leftover hold keeps blocking.
                with pytest.raises(AgentActiveRunsConflictError):
                    async with run_manager.reserve_agent_deletion("hold-leak", owner_user_id="alice"):
                        pass

            async with run_manager.reserve_agent_deletion("hold-leak", owner_user_id="alice"):
                pass
            assert run_manager._pending_operation_releases == {}
            assert await run_repo.list_inflight() == []
        finally:
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_concurrent_delete_returns_same_conflict_code_on_same_and_peer_gateway(
        self,
        tmp_path: Path,
        monkeypatch,
        backend: str,
    ):
        """Regression: same-worker and peer concurrent DELETE must both return agent_deletion_in_progress."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("same-code-bot", {"description": "bot"}, "soul", user_id="alice")
            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            async with gw_a.reserve_agent_deletion("same-code-bot", owner_user_id="alice"):
                with pytest.raises(HTTPException) as same_exc:
                    await agents_router.delete_agent("same-code-bot", req_a)
                assert same_exc.value.status_code == 409
                assert same_exc.value.detail["code"] == "agent_deletion_in_progress"

                with pytest.raises(HTTPException) as peer_exc:
                    await agents_router.delete_agent("same-code-bot", req_b)
                assert peer_exc.value.status_code == 409
                assert peer_exc.value.detail["code"] == "agent_deletion_in_progress"
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @staticmethod
    async def _expire_lease(session_factory, run_id: str) -> None:
        from datetime import UTC, datetime, timedelta

        from sqlalchemy import update

        from deerflow.persistence.run.model import RunRow

        async with session_factory() as session:
            await session.execute(update(RunRow).where(RunRow.run_id == run_id).values(lease_expires_at=datetime.now(UTC) - timedelta(minutes=5)))
            await session.commit()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("peer_starts_run", [True, False])
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_stale_delete_keeps_agent_after_lease_expires_during_memory_cancellation(self, tmp_path: Path, monkeypatch, backend: str, peer_starts_run: bool):
        """A delete whose reservation expired, reclaimed by a peer or not, must not reach the store."""
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        entered = threading.Event()
        resume = threading.Event()
        try:
            store = get_agent_store()
            store.create("stale-delete", {"description": "keep"}, "keep soul", user_id="alice")
            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            def paused_cancel(_name, _user_id):
                entered.set()
                assert resume.wait(timeout=10)

            monkeypatch.setattr(agents_router, "_cancel_pending_memory_for_agent", paused_cancel)
            delete_task = asyncio.create_task(agents_router.delete_agent("stale-delete", req_a))
            assert await asyncio.to_thread(entered.wait, 5)
            reservation = next(r for r in gw_a._runs.values() if r.operation_kind.value == "agent_delete")
            await self._expire_lease(session_factory, reservation.run_id)

            if peer_starts_run:
                with (
                    patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                    patch("app.gateway.services.run_agent", new=AsyncMock()),
                ):
                    record = await start_run(
                        RunCreateRequest(assistant_id="stale-delete", input={"messages": [{"role": "user", "content": "hi"}]}),
                        f"t-stale-{backend}",
                        req_b,
                    )
                await gw_b.set_status(record.run_id, RunStatus.running)

            resume.set()
            with pytest.raises(HTTPException) as exc_info:
                await delete_task
            assert exc_info.value.status_code == 409
            assert exc_info.value.detail["code"] == "agent_delete_conflict"
            assert store.get_definition("stale-delete", user_id="alice").soul == "keep soul"
        finally:
            resume.set()
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["file", "db"])
    async def test_peer_run_waits_for_fenced_delete_on_sqlite(self, tmp_path: Path, monkeypatch, backend: str):
        """The fence holds the SQLite writer, so a peer cannot admit a run until the delete finished."""
        import shutil
        import threading

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.config.paths import get_paths
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        entered = threading.Event()
        resume = threading.Event()
        real_rmtree = shutil.rmtree
        try:
            store = get_agent_store()
            store.create("fenced", {"description": "gone"}, "soul", user_id="alice")
            agent_dir = get_paths().user_agent_dir("alice", "fenced")
            agent_dir.mkdir(parents=True, exist_ok=True)
            gw_a = RunManager(store=run_repo, worker_id="gw-a")
            gw_b = RunManager(store=run_repo, worker_id="gw-b")
            req_a = self._make_start_run_request(gw_a, user_id="alice", app_config=app_config)
            req_b = self._make_start_run_request(gw_b, user_id="alice", app_config=app_config)

            def paused_rmtree(path, *args, **kwargs):
                if Path(path) == agent_dir:
                    entered.set()
                    assert resume.wait(timeout=10)
                return real_rmtree(path, *args, **kwargs)

            monkeypatch.setattr(shutil, "rmtree", paused_rmtree)
            delete_task = asyncio.create_task(agents_router.delete_agent("fenced", req_a))
            assert await asyncio.to_thread(entered.wait, 5)

            with (
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=AssertionError("must not start")),
            ):
                run_task = asyncio.create_task(
                    start_run(
                        RunCreateRequest(assistant_id="fenced", input={"messages": [{"role": "user", "content": "hi"}]}),
                        f"t-fenced-{backend}",
                        req_b,
                    )
                )
                done, _ = await asyncio.wait({run_task}, timeout=0.3)
                assert not done
                resume.set()
                await delete_task
                with pytest.raises(HTTPException) as exc_info:
                    await run_task
            assert exc_info.value.status_code == 409
            assert exc_info.value.detail["code"] in ("agent_deleted", "agent_deletion_in_progress")
            assert not store.exists("fenced", user_id="alice")
            assert await run_repo.list_inflight() == []
        finally:
            resume.set()
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_failed_file_removal_keeps_db_agent(self, tmp_path: Path, monkeypatch):
        """The row delete and the file removal succeed or fail together."""
        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.config.paths import get_paths
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("sticky", {"description": "x"}, "soul", user_id="alice")
            get_paths().user_agent_dir("alice", "sticky").mkdir(parents=True)
            req = self._make_start_run_request(RunManager(store=run_repo, worker_id="gw-1"), user_id="alice", app_config=app_config)
            with patch("deerflow.persistence.agents.sql.shutil.rmtree", side_effect=OSError("busy")), pytest.raises(HTTPException) as exc_info:
                await agents_router.delete_agent("sticky", req)
            assert exc_info.value.status_code == 500
            assert store.exists("sticky", user_id="alice")
            await agents_router.delete_agent("sticky", req)
            assert not store.exists("sticky", user_id="alice")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_memory_store_fence_blocks_reclaim_and_rejects_lost_reservation(self):
        from datetime import UTC, datetime, timedelta

        from deerflow.runtime import AgentDeletionInProgressError, ConflictError, RunManager
        from deerflow.runtime.runs.store.memory import MemoryRunStore

        store = MemoryRunStore()
        gw_a = RunManager(store=store, worker_id="gw-a")
        gw_b = RunManager(store=store, worker_id="gw-b")
        expired = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        run = {"user_id": "alice", "agent_name": "mem", "agent_owner_user_id": "alice"}

        async with gw_a.reserve_agent_deletion("mem", owner_user_id="alice") as reservation:
            async with gw_a.fence_agent_deletion(reservation):
                store._runs[reservation.run_id]["lease_expires_at"] = expired
                with pytest.raises(AgentDeletionInProgressError):
                    await gw_b.create_or_reject("t-mem", "mem", **run)
            await gw_b.create_or_reject("t-mem", "mem", **run)
            with pytest.raises(ConflictError):
                async with gw_a.fence_agent_deletion(reservation):
                    pytest.fail("a reclaimed reservation must not reach the delete")

    @staticmethod
    async def _share_writer_from_alice_and_sally(session_factory):
        """Bob gets a ``writer`` from Alice and, once hers is gone, one from Sally."""
        from deerflow.persistence.agents import AgentShare, get_agent_store
        from deerflow.persistence.user.model import UserGroupRow, UserRow

        async with session_factory() as session:
            session.add_all(
                [
                    UserRow(id="alice", email="alice@example.com", system_role="admin", disabled=False),
                    UserRow(id="sally", email="sally@example.com", system_role="admin", disabled=False),
                    UserRow(id="bob", email="bob@example.com", system_role="user", disabled=False),
                    UserGroupRow(user_id="bob", provider="keycloak", group_name="/alice-team"),
                    UserGroupRow(user_id="bob", provider="keycloak", group_name="/sally-team"),
                ]
            )
            await session.commit()
        store = get_agent_store()
        for owner in ("alice", "sally"):
            store.create("writer", {"description": owner}, f"{owner} soul", user_id=owner)
            store.set_shares("writer", [AgentShare("keycloak", f"/{owner}-team")], user_id=owner)
        return store

    @pytest.mark.asyncio
    @pytest.mark.parametrize("change", ["other_share", "own_agent", "no_share"])
    async def test_share_change_after_target_check_rejects_before_side_effects(self, tmp_path: Path, monkeypatch, change: str):
        """The admission transaction checks the caller's target, not only that the admitted row exists."""
        from fastapi import HTTPException

        from app.gateway import services as gw_services
        from app.gateway.routers.thread_runs import RunCreateRequest
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        token = set_current_user(SimpleNamespace(id="bob"))
        try:
            store = await self._share_writer_from_alice_and_sally(session_factory)
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            live = await run_manager.create_or_reject("t-writer", "lead_agent", user_id="bob")
            await run_manager.set_status(live.run_id, RunStatus.running)
            real_check = gw_services._check_agent_run_target_status

            async def check_then_change(**kwargs):
                status = await real_check(**kwargs)
                if change == "own_agent":
                    store.create("writer", {"description": "bob"}, "bob soul", user_id="bob")
                else:
                    store.set_shares("writer", [], user_id="alice")
                    if change == "no_share":
                        store.set_shares("writer", [], user_id="sally")
                return status

            with (
                patch.object(gw_services, "_check_agent_run_target_status", side_effect=check_then_change),
                patch("app.gateway.services.resolve_agent_factory", return_value=object()),
                patch("app.gateway.services.run_agent", side_effect=AssertionError("must not start")),
                pytest.raises(HTTPException) as exc_info,
            ):
                await gw_services.start_run_reporting_reuse(
                    RunCreateRequest(assistant_id="writer", multitask_strategy="interrupt", input={"messages": [{"role": "user", "content": "hi"}]}),
                    "t-writer",
                    self._make_start_run_request(run_manager, user_id="bob", app_config=app_config),
                    idempotency_key="http:bob:t-writer:k1",
                )
            assert exc_info.value.status_code == 409
            assert exc_info.value.detail["code"] == ("agent_deleted" if change == "no_share" else "agent_target_changed")
            assert (await run_repo.get(live.run_id, user_id="bob"))["status"] == "running"
            assert await run_repo.find_idempotent_run("http:bob:t-writer:k1", user_id="bob") is None
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    async def test_share_change_after_admission_stops_run_before_loading_other_owner(self, tmp_path: Path, monkeypatch):
        """A run admitted for Alice's agent must fail instead of running Sally's."""
        from app.gateway import services as gw_services
        from app.gateway.routers.thread_runs import RunCreateRequest
        from deerflow.agents.lead_agent import agent as lead_agent_module
        from deerflow.runtime import RunManager, RunStatus
        from deerflow.runtime.runs import worker as worker_module
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, session_factory, run_repo, app_config = await self._setup_backend_env(tmp_path, "db", monkeypatch)
        token = set_current_user(SimpleNamespace(id="bob"))
        loaded: list[str] = []
        real_load = lead_agent_module.load_agent_definition

        def tracked_load(*args, **kwargs):
            definition = real_load(*args, **kwargs)
            loaded.append(definition.owner_user_id)
            return definition

        try:
            store = await self._share_writer_from_alice_and_sally(session_factory)
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            real_run_agent = worker_module.run_agent

            async def change_then_run(*args, **kwargs):
                store.set_shares("writer", [], user_id="alice")
                await real_run_agent(*args, **kwargs)

            monkeypatch.setattr(lead_agent_module, "load_agent_definition", tracked_load)
            with patch("app.gateway.services.run_agent", side_effect=change_then_run):
                record = await gw_services.start_run(
                    RunCreateRequest(
                        assistant_id="writer",
                        input={"messages": [{"role": "user", "content": "hi"}]},
                        # A client cannot choose the owner.
                        context={"__deerflow_agent_owner": "sally"},
                        config={"context": {"__deerflow_agent_owner": "sally"}},
                    ),
                    "t-writer-late",
                    self._make_start_run_request(run_manager, user_id="bob", app_config=app_config),
                )
                await asyncio.wait_for(record.task, timeout=20)
            assert record.agent_owner_user_id == "alice"
            assert loaded == ["sally"]
            assert record.status == RunStatus.error
            assert "changed ownership or sharing" in record.error
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.parametrize("backend", ["file", "db"])
    def test_agent_definition_names_its_owner(self, tmp_path: Path, monkeypatch, backend: str):
        """File and DB definitions carry the owner that admission records, ``None`` for a legacy agent."""
        from deerflow.config.agents_config import load_agent_config_with_owner, load_agent_definition

        async def setup():
            return await self._setup_backend_env(tmp_path, backend, monkeypatch)

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, *_ = asyncio.run(setup())
        try:
            from deerflow.persistence.agents import get_agent_store

            if backend == "file":
                legacy = tmp_path / "agents" / "mine"
                legacy.mkdir(parents=True)
                (legacy / "config.yaml").write_text("name: mine\n", encoding="utf-8")
                assert load_agent_definition("mine", user_id="alice").owner_user_id is None
            # ``create`` refuses a name that the legacy layout already uses.
            get_agent_store().update("mine", {"name": "mine"}, "soul", user_id="alice")
            assert load_agent_definition("mine", user_id="alice").owner_user_id == "alice" == load_agent_config_with_owner("mine", user_id="alice")[1]
        finally:
            asyncio.run(self._teardown_backend_env(engine, previous_api_config))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("backend", "expected_status"), [("file", 204), ("db", 500)])
    async def test_fence_commit_failure_reports_whether_agent_is_gone(self, tmp_path: Path, monkeypatch, backend: str, expected_status: int):
        """Removed files stay removed, while the DB row comes back with the rollback."""
        from contextlib import asynccontextmanager

        from fastapi import HTTPException

        from app.gateway.routers import agents as agents_router
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            store = get_agent_store()
            store.create("lost-commit", {"description": "x"}, "soul", user_id="alice")
            run_manager = RunManager(store=run_repo, worker_id="gw-1")
            req = self._make_start_run_request(run_manager, user_id="alice", app_config=app_config)
            real_fence = run_repo.fence_agent_deletion

            @asynccontextmanager
            async def failing_commit(*args, **kwargs):
                async with real_fence(*args, **kwargs) as session:
                    yield session
                    raise OSError("connection lost")

            with patch.object(run_repo, "fence_agent_deletion", failing_commit):
                if expected_status == 204:
                    assert await agents_router.delete_agent("lost-commit", req) is None
                else:
                    with pytest.raises(HTTPException) as exc_info:
                        await agents_router.delete_agent("lost-commit", req)
                    assert exc_info.value.status_code == expected_status
            assert store.exists("lost-commit", user_id="alice") is (expected_status == 500)
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("header_owner", [None, "im-user"])
    @pytest.mark.parametrize(("backend", "other"), [("file", "default"), ("db", "default"), ("file", "legacy"), ("db", None)])
    async def test_channel_run_guards_the_agent_it_executes(self, tmp_path: Path, monkeypatch, backend: str, other: str | None, header_owner: str | None):
        """Admission resolves the agent for the channel user that assembly uses, bound or not."""
        from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
        from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, get_internal_user
        from app.gateway.routers.thread_runs import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.agents.lead_agent import agent as lead_agent_module
        from deerflow.persistence.agents import get_agent_store
        from deerflow.runtime import RunManager
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        previous_api_config = AgentsApiConfig(**get_agents_api_config().model_dump())
        engine, _sf, run_repo, app_config = await self._setup_backend_env(tmp_path, backend, monkeypatch)
        internal_user = get_internal_user()
        token = set_current_user(internal_user)
        loaded: list[str | None] = []
        real_load = lead_agent_module.load_agent_definition

        def tracked_load(*args, **kwargs):
            definition = real_load(*args, **kwargs)
            loaded.append(definition.soul)
            return definition

        try:
            store = get_agent_store()
            store.create("writer", {"description": "im"}, "im soul", user_id="im-user")
            if other == "default":
                store.create("writer", {"description": "default"}, "default soul", user_id="default")
            elif other == "legacy":
                legacy = tmp_path / "agents" / "writer"
                legacy.mkdir(parents=True)
                (legacy / "config.yaml").write_text("name: writer\n", encoding="utf-8")
            monkeypatch.setattr(lead_agent_module, "load_agent_definition", tracked_load)
            req = self._make_start_run_request(RunManager(store=run_repo, worker_id="gw-1"), user_id="default", app_config=app_config)
            req.state.user = internal_user
            req.state.auth_source = AUTH_SOURCE_INTERNAL
            if header_owner is not None:
                req.headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: header_owner}
            record = await start_run(
                RunCreateRequest(
                    assistant_id="lead_agent",
                    input={"messages": [{"role": "user", "content": "hi"}]},
                    context={"agent_name": "writer", "user_id": "im-user"},
                ),
                "t-channel",
                req,
            )
            await asyncio.wait_for(record.task, timeout=20)
            assert record.agent_owner_user_id == "im-user"
            assert loaded == ["im soul"]
            # No model is configured, so the run still ends in an error, but a later one.
            assert "changed ownership" not in (record.error or "")
        finally:
            reset_current_user(token)
            await self._teardown_backend_env(engine, previous_api_config)
