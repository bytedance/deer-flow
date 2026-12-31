"""Tests for config version check and upgrade logic."""

from __future__ import annotations

import logging
import os
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from support.shell import find_script_bash

from deerflow.config.app_config import AppConfig, _legacy_config_candidates
from deerflow.config.knowledge_base_config import KnowledgeBaseConfig
from deerflow.tools.tools import get_available_tools


def test_knowledge_base_config_is_provider_agnostic() -> None:
    assert set(KnowledgeBaseConfig.model_fields) == {"enabled", "scope_selection_enabled"}
    config = KnowledgeBaseConfig.model_validate(
        {
            "enabled": True,
            "scope_selection_enabled": True,
            "base_url": "http://legacy-ragflow.test",
            "api_key": "legacy-secret",
        }
    )
    assert config.model_dump() == {"enabled": True, "scope_selection_enabled": True}


# Only the upgrade-script test shells out; it needs Git Bash on Windows (the
# WSL launcher and Store alias stubs cannot run the repo scripts).
SCRIPT_BASH = find_script_bash()


def _make_config_files(tmpdir: Path, user_config: dict, example_config: dict) -> Path:
    """Write user config.yaml and config.example.yaml to a temp dir, return config path."""
    config_path = tmpdir / "config.yaml"
    example_path = tmpdir / "config.example.yaml"

    # Minimal valid config needs sandbox
    defaults = {
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    }
    for cfg in (user_config, example_config):
        for k, v in defaults.items():
            cfg.setdefault(k, v)

    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(user_config, f)
    with open(example_path, "w", encoding="utf-8") as f:
        yaml.dump(example_config, f)

    return config_path


def test_missing_version_treated_as_zero(caplog):
    """Config without config_version should be treated as version 0."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={},  # no config_version
            example_config={"config_version": 1},
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version(
                {"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}},
                config_path,
            )
        assert "outdated" in caplog.text
        assert "version 0" in caplog.text
        assert "version is 1" in caplog.text


def test_matching_version_no_warning(caplog):
    """Config with matching version should not emit a warning."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": 1},
            example_config={"config_version": 1},
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version(
                {"config_version": 1},
                config_path,
            )
        assert "outdated" not in caplog.text


def test_outdated_version_emits_warning(caplog):
    """Config with lower version should emit a warning."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": 1},
            example_config={"config_version": 2},
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version(
                {"config_version": 1},
                config_path,
            )
        assert "outdated" in caplog.text
        assert "version 1" in caplog.text
        assert "version is 2" in caplog.text


def test_no_example_file_no_warning(caplog):
    """If config.example.yaml doesn't exist, no warning should be emitted."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = Path(tmpdir) / "config.yaml"
        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump({"sandbox": {"use": "test"}}, f)
        # No config.example.yaml created

        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version({}, config_path)
        assert "outdated" not in caplog.text


def test_string_config_version_does_not_raise_type_error(caplog):
    """config_version stored as a YAML string should not raise TypeError on comparison."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": "1"},  # string, as YAML can produce
            example_config={"config_version": 2},
        )
        # Must not raise TypeError: '<' not supported between instances of 'str' and 'int'
        AppConfig._check_config_version({"config_version": "1"}, config_path)


def test_newer_user_version_no_warning(caplog):
    """If user has a newer version than example (edge case), no warning."""
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": 3},
            example_config={"config_version": 2},
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version(
                {"config_version": 3},
                config_path,
            )
        assert "outdated" not in caplog.text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_26_config_upgrades_to_checkpoint_channel_mode(tmp_path, caplog):
    """A v26 user config must be flagged outdated and merge the new persisted field.

    `database.checkpoint_channel_mode` shipped with config_version 27; the
    upgrade path must add it with the safe default (``full``) without touching
    the user's existing database backend settings. Uses the repository's real
    config.example.yaml and the real config-upgrade script.
    """
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    example_data = yaml.safe_load(example_src.read_text(encoding="utf-8"))
    expected_version = example_data["config_version"]
    assert expected_version > 26, "config.example.yaml must be bumped past 26 for checkpoint_channel_mode"

    config_path = tmp_path / "config.yaml"
    (tmp_path / "config.example.yaml").write_text(example_src.read_text(encoding="utf-8"), encoding="utf-8")
    user_config = {
        "config_version": 26,
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "database": {"backend": "sqlite", "sqlite_dir": "custom-data"},
    }
    config_path.write_text(yaml.dump(user_config), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
        AppConfig._check_config_version(dict(user_config), config_path)
    assert "outdated" in caplog.text
    assert "(version 26)" in caplog.text

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert upgraded["database"]["checkpoint_channel_mode"] == "full"
    assert upgraded["database"]["backend"] == "sqlite"
    assert upgraded["database"]["sqlite_dir"] == "custom-data"
    assert upgraded["verification"]["receipts_enabled"] is True
    assert upgraded["verification"]["receipts_render_mode"] == "delegation_only"
    assert upgraded["verification"]["judge_enabled"] is False
    assert upgraded["verification"]["judge_model_name"] is None


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_41_config_moves_legacy_ragflow_settings_to_tool(tmp_path):
    """The v46 migration keeps provider settings on the RAGFlow tool entry."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version >= 46

    config_path = tmp_path / "config.yaml"
    legacy = {
        "config_version": 41,
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "knowledge_base": {
            "enabled": True,
            "scope_selection_enabled": True,
            "base_url": "http://legacy-ragflow:9380",
            "api_key": "$LEGACY_RAGFLOW_API_KEY",
            "page_size": 12,
        },
        "tools": [
            {
                "name": "knowledge_search",
                "group": "knowledge",
                "use": "deerflow.community.ragflow.tools:knowledge_search_tool",
                # Explicit tool values win over the legacy global value.
                "api_key": "$CURRENT_RAGFLOW_API_KEY",
            }
        ],
    }
    config_path.write_text(yaml.dump(legacy), encoding="utf-8")

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version, result.stdout + result.stderr
    assert upgraded["knowledge_base"] == {
        "enabled": True,
        "scope_selection_enabled": True,
    }
    tool = upgraded["tools"][0]
    assert tool["base_url"] == "http://legacy-ragflow:9380"
    assert tool["page_size"] == 12
    assert tool["api_key"] == "$CURRENT_RAGFLOW_API_KEY"


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_41_tools_only_ragflow_config_enables_knowledge_capability(tmp_path):
    """Tools-only legacy configs must not be disabled by the new capability gate."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version >= 46

    config_path = tmp_path / "config.yaml"
    legacy = {
        "config_version": 41,
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        # This was the documented enablement path before knowledge_base existed.
        "tools": [
            {
                "name": "knowledge_search",
                "group": "knowledge",
                "use": "deerflow.community.ragflow.tools:knowledge_search_tool",
                "base_url": "http://legacy-ragflow:9380",
                "api_key": "$RAGFLOW_API_KEY",
            }
        ],
    }
    config_path.write_text(yaml.dump(legacy), encoding="utf-8")

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "knowledge_base.enabled set to true" in result.stdout

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert upgraded["knowledge_base"] == {
        "enabled": True,
        "scope_selection_enabled": False,
    }
    assert upgraded["tools"][0]["base_url"] == "http://legacy-ragflow:9380"


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_45_tools_only_ragflow_config_runs_knowledge_migration(tmp_path):
    """The knowledge migration must run for configs at the former base version."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version > 45

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.dump(
            {
                "config_version": 45,
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "tools": [
                    {
                        "name": "knowledge_search",
                        "group": "knowledge",
                        "use": "deerflow.community.ragflow.tools:knowledge_search_tool",
                        "base_url": "http://legacy-ragflow:9380",
                        "api_key": "$RAGFLOW_API_KEY",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "knowledge_base.enabled set to true" in result.stdout

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert upgraded["knowledge_base"] == {
        "enabled": True,
        "scope_selection_enabled": False,
    }
    assert upgraded["tools"][0]["base_url"] == "http://legacy-ragflow:9380"


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_45_tools_only_lightrag_config_keeps_knowledge_tool_available(tmp_path):
    """Upgrading a configured LightRAG provider must enable the new knowledge gate."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version > 45

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.dump(
            {
                "config_version": 45,
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "tools": [
                    {
                        "name": "knowledge_search",
                        "group": "knowledge",
                        "use": "deerflow.community.lightrag.tools:knowledge_search_tool",
                        "base_url": "http://legacy-lightrag:9621",
                        "api_key": "$LIGHTRAG_API_KEY",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "knowledge_base.enabled set to true" in result.stdout

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert upgraded["knowledge_base"] == {
        "enabled": True,
        "scope_selection_enabled": False,
    }

    app_config = AppConfig.model_validate(upgraded)
    tools = get_available_tools(
        groups=["knowledge"],
        include_mcp=False,
        include_upload_tool=False,
        app_config=app_config,
    )
    assert "knowledge_search" in {tool.name for tool in tools}


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_45_lightrag_config_preserves_explicit_disabled_gate(tmp_path):
    """Migration must not override an operator's explicit knowledge gate value."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.dump(
            {
                "config_version": 45,
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "knowledge_base": {"enabled": False},
                "tools": [
                    {
                        "name": "knowledge_search",
                        "group": "knowledge",
                        "use": "deerflow.community.lightrag.tools:knowledge_search_tool",
                        "base_url": "http://legacy-lightrag:9621",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["knowledge_base"]["enabled"] is False

    app_config = AppConfig.model_validate(upgraded)
    tools = get_available_tools(
        groups=["knowledge"],
        include_mcp=False,
        include_upload_tool=False,
        app_config=app_config,
    )
    assert "knowledge_search" not in {tool.name for tool in tools}


def _load_repo_example() -> dict:
    """Load the real repo config.example.yaml (first-run template)."""
    example_path = Path(__file__).resolve().parents[2] / "config.example.yaml"
    with open(example_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _merge_missing(target: dict, source: dict) -> None:
    """Add-missing-keys-only recursive merge mirroring scripts/config-upgrade.sh."""
    for key, value in source.items():
        if key not in target:
            import copy

            target[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(target[key], dict):
            _merge_missing(target[key], value)


@pytest.mark.parametrize(
    ("provider", "legacy_opt_in", "warns"),
    [
        ("local", True, True),
        ("local", False, False),
        ("deerflow.sandbox.local:LocalSandboxProvider", True, True),
        ("deerflow.sandbox.local.local_sandbox_provider:LocalSandboxProvider", "$ENABLE_LEGACY_BASH", True),
        ("deerflow.sandbox.local:LocalSandboxProvider", False, False),
        ("aio", True, False),
        ("deerflow.community.aio_sandbox:AioSandboxProvider", True, False),
    ],
)
def test_load_config_warns_only_for_legacy_local_bash(tmp_path, monkeypatch, caplog, provider, legacy_opt_in, warns):
    monkeypatch.setenv("ENABLE_LEGACY_BASH", "true")
    extensions_path = tmp_path / "extensions_config.json"
    extensions_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions_path))
    config_path = _make_config_files(
        tmp_path,
        {"config_version": 67, "sandbox": {"use": provider, "allow_host_bash": legacy_opt_in}},
        _load_repo_example(),
    )

    config = AppConfig.from_file(str(config_path))

    assert config.sandbox.use == provider
    assert ("allow_host_bash" in caplog.text) is warns
    assert ("isolated sandbox provider" in caplog.text) is warns
    assert "outdated" in caplog.text


def test_security_fail_closed_bumped_config_version():
    """The example must ship security_fail_closed under a version > 26 so v26 configs upgrade."""
    example = _load_repo_example()
    assert example.get("config_version", 0) >= 27
    assert example["skill_evolution"]["security_fail_closed"] is True


def test_version_26_config_reported_outdated_against_example(caplog):
    """A version-26 user config is flagged outdated against the real example version."""
    example = _load_repo_example()
    example_version = example["config_version"]
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": 26},
            example_config=example,
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version({"config_version": 26}, config_path)
        assert "outdated" in caplog.text
        assert "version 26" in caplog.text
        assert f"version is {example_version}" in caplog.text


def test_config_upgrade_adds_security_fail_closed_preserving_user_values():
    """config-upgrade merges security_fail_closed: true without touching existing skill_evolution values."""
    example = _load_repo_example()
    # A version-26 user who customized skill_evolution but predates the new field.
    user = {
        "config_version": 26,
        "skill_evolution": {
            "enabled": True,
            "moderation_model_name": "custom-moderation-model",
        },
    }

    _merge_missing(user, example)
    user["config_version"] = example["config_version"]

    # New persisted field is merged in with the example's fail-closed default.
    assert user["skill_evolution"]["security_fail_closed"] is True
    # The user's existing skill_evolution values are preserved unchanged.
    assert user["skill_evolution"]["enabled"] is True
    assert user["skill_evolution"]["moderation_model_name"] == "custom-moderation-model"
    assert user["config_version"] == example["config_version"]


def test_version_46_pii_enabled_config_reported_outdated_against_example(caplog):
    """token_secret became mandatory for enabled redaction in v47; a v46
    deployment with redaction on must be flagged outdated so the upgrade
    warning fires instead of a raw startup validation error with no guidance."""
    example = _load_repo_example()
    example_version = example["config_version"]
    assert example_version >= 47, "config.example.yaml must be bumped past 46 for the mandatory token_secret"
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = _make_config_files(
            Path(tmpdir),
            user_config={"config_version": 46, "pii_redaction": {"enabled": True}},
            example_config=example,
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.config.app_config"):
            AppConfig._check_config_version({"config_version": 46}, config_path)
        assert "outdated" in caplog.text
        assert "(version 46)" in caplog.text
        assert f"version is {example_version}" in caplog.text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_46_pii_enabled_config_upgrade_generates_token_secret(tmp_path):
    """Upgrading a v46 config with redaction enabled persists a generated
    token_secret, leaving the deployment startable under the v47 mandatory
    validation instead of failing startup after the version bump."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version >= 47

    config_path = tmp_path / "config.yaml"
    (tmp_path / "config.example.yaml").write_text(example_src.read_text(encoding="utf-8"), encoding="utf-8")
    config_path.write_text(
        yaml.dump(
            {
                "config_version": 46,
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "pii_redaction": {"enabled": True},
            }
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "token_secret generated" in result.stdout

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert upgraded["pii_redaction"]["enabled"] is True
    secret = upgraded["pii_redaction"]["token_secret"]
    assert isinstance(secret, str) and len(secret) >= 16

    # The upgraded deployment passes the now-mandatory validation.
    app_config = AppConfig.model_validate(upgraded)
    assert app_config.pii_redaction.token_secret == secret


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_version_46_pii_disabled_config_upgrade_skips_token_secret(tmp_path):
    """The migration must not invent a secret when redaction is off."""
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    example_src = repo_root / "config.example.yaml"
    expected_version = yaml.safe_load(example_src.read_text(encoding="utf-8"))["config_version"]
    assert expected_version >= 47

    config_path = tmp_path / "config.yaml"
    (tmp_path / "config.example.yaml").write_text(example_src.read_text(encoding="utf-8"), encoding="utf-8")
    config_path.write_text(
        yaml.dump(
            {
                "config_version": 46,
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "pii_redaction": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )

    env = {**os.environ, "DEER_FLOW_CONFIG_PATH": str(config_path)}
    result = subprocess.run(
        [SCRIPT_BASH, str(repo_root / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert "token_secret" not in upgraded["pii_redaction"]
    AppConfig.model_validate(upgraded)


def _run_config_upgrade_in_checkout(checkout: Path, **env_overrides: str):
    """Run a copy of scripts/config-upgrade.sh from a throwaway checkout.

    The script resolves the checkout from its own location, so the copy sees
    ``checkout`` as the repository root while ``UV_PROJECT`` keeps its
    ``uv run`` on the real backend environment. Resolution overrides are
    cleared so the developer's shell cannot pick the file under test.

    The harness's legacy fallback is anchored to its install location, which
    here is the real repository, so a run may only reach it when no legacy
    candidate exists: otherwise the script would upgrade the developer's own
    ``config.yaml``.
    """
    import shutil
    import subprocess

    project_root = Path(env_overrides.get("DEER_FLOW_PROJECT_ROOT", checkout))
    if "DEER_FLOW_CONFIG_PATH" not in env_overrides and project_root.is_dir() and not (project_root / "config.yaml").is_file():
        assert not any(path.exists() for path in _legacy_config_candidates()), "would fall back to the real repository's config.yaml"

    repo_root = Path(__file__).resolve().parents[2]
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "backend").mkdir(exist_ok=True)
    shutil.copy2(repo_root / "scripts" / "config-upgrade.sh", checkout / "scripts" / "config-upgrade.sh")
    shutil.copy2(repo_root / "config.example.yaml", checkout / "config.example.yaml")

    env = {key: value for key, value in os.environ.items() if key not in {"DEER_FLOW_CONFIG_PATH", "DEER_FLOW_PROJECT_ROOT", "DEER_FLOW_ENV_FILE"}}
    env["UV_PROJECT"] = str(repo_root / "backend")
    env.update(env_overrides)
    return subprocess.run(
        [SCRIPT_BASH, str(checkout / "scripts" / "config-upgrade.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _write_outdated_config(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.dump({"config_version": 1, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    path.write_text(text, encoding="utf-8")
    return text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
@pytest.mark.parametrize("tools", [None, [], [{"name": "web_search", "group": "web", "use": "deerflow.community.ddg_search.tools:web_search_tool", "backend": "brave"}]])
def test_config_upgrade_preserves_saved_web_search_and_offline_config(tmp_path, tools):
    config_path = tmp_path / "config.yaml"
    example_path = Path(__file__).resolve().parents[2] / "config.example.yaml"
    example_version = yaml.safe_load(example_path.read_text(encoding="utf-8"))["config_version"]
    config = {"config_version": example_version - 1}
    if tools is not None:
        config["tools"] = tools
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = _run_config_upgrade_in_checkout(tmp_path)

    assert result.returncode == 0, result.stderr
    upgraded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert upgraded["config_version"] == example_version
    assert upgraded.get("tools") == tools


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_targets_checkout_config_over_legacy_backend_copy(tmp_path):
    """With both copies present, upgrade the checkout config.yaml that `make dev` loads."""
    checkout = tmp_path / "checkout"
    _write_outdated_config(checkout / "config.yaml")
    legacy_text = _write_outdated_config(checkout / "backend" / "config.yaml")

    result = _run_config_upgrade_in_checkout(checkout)
    assert result.returncode == 0, result.stdout + result.stderr

    expected_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
    upgraded = yaml.safe_load((checkout / "config.yaml").read_text(encoding="utf-8"))
    assert upgraded["config_version"] == expected_version
    assert (checkout / "backend" / "config.yaml").read_text(encoding="utf-8") == legacy_text
    assert not (checkout / "backend" / "config.yaml.bak").exists()


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_honors_deer_flow_project_root(tmp_path):
    """An exported DEER_FLOW_PROJECT_ROOT decides the file, as it does for the Gateway."""
    checkout = tmp_path / "checkout"
    project_root = tmp_path / "project"
    checkout_text = _write_outdated_config(checkout / "config.yaml")
    _write_outdated_config(project_root / "config.yaml")

    result = _run_config_upgrade_in_checkout(checkout, DEER_FLOW_PROJECT_ROOT=str(project_root))
    assert result.returncode == 0, result.stdout + result.stderr

    upgraded = yaml.safe_load((project_root / "config.yaml").read_text(encoding="utf-8"))
    assert upgraded["config_version"] > 1
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_fails_on_missing_deer_flow_config_path(tmp_path):
    """A missing explicit config stops the Gateway, so no fallback file is upgraded instead."""
    checkout = tmp_path / "checkout"
    checkout_text = _write_outdated_config(checkout / "config.yaml")
    legacy_text = _write_outdated_config(checkout / "backend" / "config.yaml")
    missing = tmp_path / "missing" / "config.yaml"

    result = _run_config_upgrade_in_checkout(checkout, DEER_FLOW_CONFIG_PATH=str(missing))
    assert result.returncode != 0
    assert "DEER_FLOW_CONFIG_PATH" in result.stderr
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text
    assert (checkout / "backend" / "config.yaml").read_text(encoding="utf-8") == legacy_text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_reports_invalid_deer_flow_project_root(tmp_path):
    """A project root the Gateway rejects fails with its message, not a traceback."""
    checkout = tmp_path / "checkout"
    checkout_text = _write_outdated_config(checkout / "config.yaml")

    result = _run_config_upgrade_in_checkout(checkout, DEER_FLOW_PROJECT_ROOT=str(tmp_path / "missing"))
    assert result.returncode != 0
    assert "DEER_FLOW_PROJECT_ROOT is set to" in result.stderr
    assert "Traceback" not in result.stderr
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_honors_deer_flow_config_path_from_dotenv(tmp_path):
    """`make config-upgrade` does not source .env, but the Gateway loads it; follow the Gateway."""
    checkout = tmp_path / "checkout"
    live = tmp_path / "live" / "config.yaml"
    checkout_text = _write_outdated_config(checkout / "config.yaml")
    _write_outdated_config(live)
    (checkout / ".env").write_text(f"DEER_FLOW_CONFIG_PATH={live}\n", encoding="utf-8")

    result = _run_config_upgrade_in_checkout(checkout)
    assert result.returncode == 0, result.stdout + result.stderr

    assert yaml.safe_load(live.read_text(encoding="utf-8"))["config_version"] > 1
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_resolves_relative_deer_flow_config_path_from_backend(tmp_path):
    """The Gateway runs from backend/, so a relative DEER_FLOW_CONFIG_PATH is relative to it."""
    checkout = tmp_path / "checkout"
    checkout_text = _write_outdated_config(checkout / "config.yaml")
    _write_outdated_config(checkout / "backend" / "custom.yaml")

    result = _run_config_upgrade_in_checkout(checkout, DEER_FLOW_CONFIG_PATH="custom.yaml")
    assert result.returncode == 0, result.stdout + result.stderr

    upgraded = yaml.safe_load((checkout / "backend" / "custom.yaml").read_text(encoding="utf-8"))
    assert upgraded["config_version"] > 1
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_creates_checkout_config_when_none_exists(tmp_path):
    """With no config anywhere, the resolver miss is not an error: the example seeds <checkout>/config.yaml."""
    if any(path.exists() for path in _legacy_config_candidates()):
        pytest.skip("the resolver's legacy fallback would find this repository's own config.yaml")
    checkout = tmp_path / "checkout"

    result = _run_config_upgrade_in_checkout(checkout)
    assert result.returncode == 0, result.stdout + result.stderr

    assert "creating from example" in result.stdout
    assert (checkout / "config.yaml").read_bytes() == (checkout / "config.example.yaml").read_bytes()


def test_config_upgrade_feeds_inline_python_on_stdin():
    """The upgrade script must not pass its inline Python via a `python -c` argv payload.

    On Windows setups where python/uv resolve through shim layers that reparse
    arguments with cmd.exe (e.g. pyenv-win), multi-line argv payloads get
    mangled mid-flight (observed as `IndentationError: unexpected indent` on
    `|| goto :error`) and `make dev` fails before the Gateway starts. Feeding
    the payload on stdin is safe across every spawn chain.
    """
    repo_root = Path(__file__).resolve().parents[2]
    script = (repo_root / "scripts" / "config-upgrade.sh").read_text(encoding="utf-8")
    assert 'python -c "' not in script
    assert script.count("<<'DEERFLOW_UPGRADE_PY'") == 2


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_honors_deer_flow_env_file_over_checkout_dotenv(tmp_path):
    """An explicit DEER_FLOW_ENV_FILE selection must win over the checkout .env.

    The Gateway loads the selected env file and upgrades the config it points
    at; this script must not pre-load the checkout .env first, or its values
    would shadow the selected file's (load_dotenv uses override=False).
    """
    checkout = tmp_path / "checkout"
    live = tmp_path / "live" / "config.yaml"
    other = tmp_path / "other" / "config.yaml"
    _write_outdated_config(checkout / "config.yaml")
    _write_outdated_config(live)
    _write_outdated_config(other)
    (checkout / ".env").write_text(f"DEER_FLOW_CONFIG_PATH={other}\n", encoding="utf-8")
    stage = checkout / "stage.env"
    stage.write_text(f"DEER_FLOW_CONFIG_PATH={live}\n", encoding="utf-8")

    result = _run_config_upgrade_in_checkout(checkout, DEER_FLOW_ENV_FILE=str(stage))
    assert result.returncode == 0, result.stdout + result.stderr

    assert yaml.safe_load(live.read_text(encoding="utf-8"))["config_version"] > 1
    assert yaml.safe_load(other.read_text(encoding="utf-8"))["config_version"] == 1


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_checkout_helper_ignores_inherited_env_file(tmp_path, monkeypatch):
    """A developer's exported selector must not redirect a fixture's upgrade."""
    checkout = tmp_path / "checkout"
    _write_outdated_config(checkout / "config.yaml")
    developer_config = tmp_path / "developer" / "config.yaml"
    developer_text = _write_outdated_config(developer_config)
    developer_env = tmp_path / "developer.env"
    developer_env.write_text(f"DEER_FLOW_CONFIG_PATH={developer_config}\n", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_ENV_FILE", str(developer_env))

    result = _run_config_upgrade_in_checkout(checkout)
    assert result.returncode == 0, result.stdout + result.stderr

    assert developer_config.read_text(encoding="utf-8") == developer_text
    assert not developer_config.with_suffix(".yaml.bak").exists()
    expected_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
    assert yaml.safe_load((checkout / "config.yaml").read_text(encoding="utf-8"))["config_version"] == expected_version


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_skips_index_resolution_under_restricting_mirror(tmp_path):
    """Config upgrade must use the installed environment without querying uv package indexes."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests_seen: list[str] = []

    class _RestrictingMirrorHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests_seen.append(self.path)
            self.send_response(403)
            self.end_headers()
            try:
                self.wfile.write(b"Forbidden")
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            return

    class _QuietThreadingHTTPServer(ThreadingHTTPServer):
        def handle_error(self, request: object, client_address: object) -> None:
            return

    server = _QuietThreadingHTTPServer(("127.0.0.1", 0), _RestrictingMirrorHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        mirror_url = f"http://127.0.0.1:{server.server_address[1]}/simple"
        checkout = tmp_path / "checkout"
        _write_outdated_config(checkout / "config.yaml")

        result = _run_config_upgrade_in_checkout(
            checkout,
            UV_DEFAULT_INDEX=mirror_url,
            UV_INDEX_URL=mirror_url,
            UV_INDEX=mirror_url,
            UV_EXTRA_INDEX_URL=mirror_url,
            UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        )
        assert result.returncode == 0, result.stdout + result.stderr

        expected_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
        upgraded = yaml.safe_load((checkout / "config.yaml").read_text(encoding="utf-8"))
        assert upgraded["config_version"] == expected_version
        assert requests_seen == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
def test_config_upgrade_fails_loudly_when_backend_environment_is_missing(tmp_path):
    """Standalone config-upgrade must fail and keep config untouched when the backend venv is absent."""
    checkout = tmp_path / "checkout"
    checkout_text = _write_outdated_config(checkout / "config.yaml")

    result = _run_config_upgrade_in_checkout(
        checkout,
        UV_PROJECT_ENVIRONMENT=str(tmp_path / "missing-venv"),
    )
    assert result.returncode != 0
    assert "cd backend && uv sync --locked" in result.stderr
    assert "Traceback" not in result.stderr
    assert (checkout / "config.yaml").read_text(encoding="utf-8") == checkout_text


def _upgrade_limits_config(checkout: Path, config_version: int, limits: dict, **env: str):
    """Upgrade a minimal config carrying *limits*; return the script result and the upgraded data."""
    config_path = checkout / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.dump({"config_version": config_version, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, **limits}), encoding="utf-8")

    result = _run_config_upgrade_in_checkout(checkout, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result, yaml.safe_load(config_path.read_text(encoding="utf-8"))


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_config_upgrade_preserves_custom_limit_with_probe_line_endings(tmp_path, newline):
    # Exercise the Python probe output with either line ending on every host.
    (tmp_path / "sitecustomize.py").write_text(f"import sys\nsys.stdout.reconfigure(newline={newline!r})\n", encoding="utf-8", newline="\n")
    _, upgraded = _upgrade_limits_config(tmp_path / "checkout", 71, {"recursion_limit": 23}, PYTHONPATH=str(tmp_path))

    assert upgraded["recursion_limit"] == 23
    assert upgraded["lead_agent"]["max_turns"] is None


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
@pytest.mark.parametrize(
    ("trigger", "env", "expected_limit"),
    [
        ({"type": "fraction", "value": 0.8}, {}, None),
        ([{"type": "messages", "value": 50}, {"type": "fraction", "value": 0.8}], {}, None),
        ([{"type": "$SUM_TYPE", "value": 0.8}], {"SUM_TYPE": "fraction"}, None),
        ([{"type": "$SUM_TYPE", "value": 0.8}], {}, None),  # set for the Gateway only
        ([{"type": "tokens", "value": 32000}], {}, 160000),  # has no effect on a trigger in tokens
    ],
)
def test_config_upgrade_puts_no_limit_on_an_existing_fraction_trigger(tmp_path, trigger, env, expected_limit):
    _, upgraded = _upgrade_limits_config(tmp_path / "checkout", 72, {"summarization": {"enabled": True, "trigger": trigger}}, **env)

    assert upgraded["summarization"]["trigger"] == trigger
    assert upgraded["summarization"]["max_trigger_tokens"] == expected_limit


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
@pytest.mark.parametrize("config_version", [70, 71])
@pytest.mark.parametrize(
    ("limits", "expected_max_turns"),
    [
        ({"recursion_limit": 100, "max_recursion_limit": 1000}, 50),
        ({"recursion_limit": 30, "max_recursion_limit": 50}, None),
    ],
)
def test_config_upgrade_adds_the_turn_budget_only_to_default_limits(tmp_path, config_version, limits, expected_max_turns):
    """v72 adds lead_agent.max_turns without replacing custom raw limits.

    An installation that already upgraded to v71 must reach the migration too.
    """
    checkout = tmp_path / "checkout"
    _, upgraded = _upgrade_limits_config(checkout, config_version, limits)

    expected_version = yaml.safe_load((checkout / "config.example.yaml").read_text(encoding="utf-8"))["config_version"]
    assert expected_version >= 72
    assert upgraded["config_version"] == expected_version
    assert upgraded["lead_agent"]["max_turns"] == expected_max_turns
    assert upgraded["recursion_limit"] == limits["recursion_limit"]
    assert upgraded["max_recursion_limit"] == limits["max_recursion_limit"]
    AppConfig.model_validate(upgraded)


@pytest.mark.skipif(SCRIPT_BASH is None, reason="repo shell-script tests need Git Bash on Windows")
@pytest.mark.parametrize(
    ("limits", "env", "expected_max_turns"),
    [
        # A default written as a quoted string is still the default.
        ({"recursion_limit": "100", "max_recursion_limit": "1000"}, {}, 50),
        ({"recursion_limit": "100.0", "max_recursion_limit": "1000.00"}, {}, 50),
        # So is one behind an environment reference.
        ({"recursion_limit": "$UPGRADE_RECURSION_LIMIT", "max_recursion_limit": "1000"}, {"UPGRADE_RECURSION_LIMIT": "100"}, 50),
        ({"recursion_limit": "$UPGRADE_RECURSION_LIMIT", "max_recursion_limit": "1000"}, {"UPGRADE_RECURSION_LIMIT": "300"}, None),
        # An unset reference cannot be judged at upgrade time: keep the raw limits.
        ({"recursion_limit": "$UPGRADE_RECURSION_LIMIT_UNSET", "max_recursion_limit": "1000"}, {}, None),
    ],
)
def test_config_upgrade_judges_the_limits_as_the_loader_does(tmp_path, monkeypatch, limits, env, expected_max_turns):
    """The script and the loader must reach one verdict on the same file."""
    result, upgraded = _upgrade_limits_config(tmp_path / "checkout", 71, limits, **env)

    assert upgraded["lead_agent"]["max_turns"] == expected_max_turns
    # Only the verdict uses resolved values; the file keeps what the operator wrote.
    assert upgraded["recursion_limit"] == limits["recursion_limit"]
    assert upgraded["max_recursion_limit"] == limits["max_recursion_limit"]
    if "UNSET" in limits["recursion_limit"]:
        assert "is unset here" in result.stdout

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("UPGRADE_RECURSION_LIMIT_UNSET", raising=False)
    if "UNSET" in limits["recursion_limit"]:
        # The loader cannot judge it either: startup would fail on the same reference.
        with pytest.raises(ValueError, match="UPGRADE_RECURSION_LIMIT_UNSET"):
            AppConfig.has_custom_recursion_limits(limits)
    else:
        assert AppConfig.has_custom_recursion_limits(limits) is (expected_max_turns is None)


@pytest.mark.parametrize("config_version", [71, 72])
@pytest.mark.parametrize(
    ("limits", "env", "expected_recursion_limit", "expected_max_turns"),
    [
        ({"recursion_limit": 20, "max_recursion_limit": 30}, {}, 20, None),
        ({"recursion_limit": 100, "max_recursion_limit": 1000}, {}, 100, 50),
        # Quoted and environment-backed defaults are defaults, not customized limits.
        ({"recursion_limit": "100", "max_recursion_limit": "1000"}, {}, 100, 50),
        ({"recursion_limit": "100.0", "max_recursion_limit": "1000.00"}, {}, 100, 50),
        ({"recursion_limit": "$UNMIGRATED_RECURSION_LIMIT", "max_recursion_limit": 1000}, {"UNMIGRATED_RECURSION_LIMIT": "100"}, 100, 50),
        ({"recursion_limit": "$UNMIGRATED_RECURSION_LIMIT", "max_recursion_limit": 1000}, {"UNMIGRATED_RECURSION_LIMIT": "20"}, 20, None),
        ({"recursion_limit": 20, "max_recursion_limit": 30, "lead_agent": {"max_turns": 5}}, {}, 20, 5),
    ],
)
def test_unmigrated_config_load_preserves_custom_recursion_limits(tmp_path, monkeypatch, config_version, limits, env, expected_recursion_limit, expected_max_turns):
    """Direct startup without config-upgrade must not let the new default override custom limits."""
    config_path = tmp_path / "config.yaml"
    extensions_path = tmp_path / "extensions_config.json"
    extensions_path.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions_path))
    monkeypatch.delenv("UNMIGRATED_RECURSION_LIMIT", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config_data = {
        "config_version": config_version,
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        **limits,
    }
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")

    config = AppConfig.from_file(str(config_path))

    assert config.lead_agent.max_turns == expected_max_turns
    assert config.recursion_limit == expected_recursion_limit
    assert config.max_recursion_limit == Decimal(limits["max_recursion_limit"])
