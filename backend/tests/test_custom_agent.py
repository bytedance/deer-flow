"""Tests for custom agent support."""

from __future__ import annotations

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

    def test_subagent_policy_validates_each_optional_limit(self):
        from deerflow.config.agents_config import AgentConfig

        cfg = AgentConfig(
            name="bounded-agent",
            subagent_policy={"max_concurrent": 4, "max_total": 12},
        )
        assert cfg.subagent_policy.max_concurrent == 4
        assert cfg.subagent_policy.max_total == 12

        partial = AgentConfig(name="partial-agent", subagent_policy={"max_total": 8})
        assert partial.subagent_policy.max_concurrent is None
        assert partial.subagent_policy.max_total == 8

    @pytest.mark.parametrize(
        "policy",
        [
            {"max_concurrent": 0},
            {"max_concurrent": 65},
            {"max_total": 0},
            {"max_total": 51},
            {"max_concurrent": True},
            {"max_total": True},
            {"max_total": 2.5},
            {"max_totl": 5},
        ],
    )
    def test_subagent_policy_rejects_out_of_range_and_boolean_limits(self, policy):
        from pydantic import ValidationError

        from deerflow.config.agents_config import AgentConfig

        with pytest.raises(ValidationError):
            AgentConfig(name="invalid-agent", subagent_policy=policy)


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

    app = make_authed_test_app()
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
            "subagent_policy": {"max_concurrent": 4, "max_total": 12},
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

    def test_agent_package_round_trips_partial_subagent_policy(self, agent_client):
        payload = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {
                "name": "partial-agent",
                "subagent_policy": {"max_total": 8},
                "soul": "Delegate carefully.",
            },
        }

        imported = agent_client.post("/api/agents/import", json=payload)
        assert imported.status_code == 201, imported.text
        assert imported.json()["subagent_policy"] == {"max_concurrent": None, "max_total": 8}
        exported = agent_client.get("/api/agents/partial-agent/export")
        assert exported.status_code == 200
        assert exported.json()["agent"]["subagent_policy"] == {"max_total": 8}

    def test_invalid_policy_is_rejected_before_writes(self, agent_client):
        caps = {"max_total": True}
        invalid = agent_client.post("/api/agents", json={"name": "invalid", "subagent_policy": caps})
        assert invalid.status_code == 422
        assert agent_client.get("/api/agents").json()["agents"] == []

        valid = {"max_concurrent": 2, "max_total": 5}
        created = agent_client.post("/api/agents", json={"name": "reviewer", "subagent_policy": valid})
        assert created.status_code == 201
        invalid_update = agent_client.put("/api/agents/reviewer", json={"subagent_policy": caps})
        assert invalid_update.status_code == 422
        assert agent_client.get("/api/agents/reviewer").json()["subagent_policy"] == valid

    @pytest.mark.skipif(os.name != "nt", reason="Windows does not replace a file open without delete sharing")
    def test_subagent_policy_update_can_retry_after_config_file_is_released(self, agent_client, tmp_path):
        created = agent_client.post("/api/agents", json={"name": "reviewer", "subagent_policy": {"max_total": 6}, "soul": "Review.\n报告。\n"})
        assert created.status_code == 201
        agent_dir = tmp_path / "users" / "test-user-autouse" / "agents" / "reviewer"
        config_path = agent_dir / "config.yaml"
        original = config_path.read_bytes()
        update = {"subagent_policy": {"max_concurrent": 2}}

        with config_path.open("rb"):
            assert agent_client.put("/api/agents/reviewer", json=update).status_code == 500
        assert config_path.read_bytes() == original
        assert list(agent_dir.glob("*.tmp")) == []

        retry = agent_client.put("/api/agents/reviewer", json=update)
        assert retry.status_code == 200
        assert retry.json()["subagent_policy"] == {"max_concurrent": 2, "max_total": 6}
        assert (agent_dir / "SOUL.md").read_bytes() == "Review.\n报告。\n".encode()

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
        from deerflow.persistence.agents.sql import SqlAgentStore
        from deerflow.persistence.models import AgentRow, AgentShareRow, UserGroupRow, UserRow

        url = f"sqlite:///{tmp_path}/agents.db"
        engine = create_engine(url)
        for table in (UserRow, UserGroupRow, AgentRow, AgentShareRow):
            table.__table__.create(engine)
        engine.dispose()
        store = SqlAgentStore(url)
        package = {
            "format": "deerflow.custom-agent",
            "version": 1,
            "agent": {"name": "database-agent", "description": "shared backend", "soul": "database soul", "subagent_policy": {"max_concurrent": 3, "max_total": 7}},
        }

        with (
            patch.object(agents_router, "get_agent_store", return_value=store),
            patch("deerflow.persistence.agents.get_agent_store", return_value=store),
        ):
            imported = agent_client.post("/api/agents/import", json=package)
            updated = agent_client.put("/api/agents/database-agent", json={"subagent_policy": {"max_total": None}})
            listed = agent_client.get("/api/agents")
            exported = agent_client.get("/api/agents/database-agent/export")

        assert imported.status_code == 201
        assert imported.json()["subagent_policy"] == {"max_concurrent": 3, "max_total": 7}
        assert updated.status_code == 200
        assert listed.json()["agents"][0]["subagent_policy"] == {"max_concurrent": 3, "max_total": None}
        assert exported.status_code == 200
        assert exported.json()["agent"] == {
            "name": "database-agent",
            "subagent_policy": {"max_concurrent": 3},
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
