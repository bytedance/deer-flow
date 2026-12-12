"""Unit tests for ACP agent configuration."""

import pytest
from pydantic import ValidationError

from deerflow.config.acp_config import ACPAgentConfig
from deerflow.config.app_config import AppConfig


def test_app_config_parses_acp_agents():
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "acp_agents": {
                "claude_code": {"command": "claude-code-acp", "description": "Claude Code"},
                "codex": {"command": "codex-acp", "description": "Codex CLI", "args": ["--flag"], "env": {"FOO": "bar"}, "timeout_seconds": 60},
            },
        }
    )
    assert config.acp_agents["claude_code"].command == "claude-code-acp"
    codex = config.acp_agents["codex"]
    assert codex.description == "Codex CLI"
    assert codex.args == ["--flag"]
    assert codex.env == {"FOO": "bar"}
    assert codex.timeout_seconds == 60


def test_acp_agent_config_defaults():
    cfg = ACPAgentConfig(command="my-agent", description="My agent")
    assert cfg.args == []
    assert cfg.env == {}
    assert cfg.model is None
    assert cfg.auto_approve_permissions is False


def test_acp_agent_config_env_literal():
    cfg = ACPAgentConfig(command="my-agent", description="desc", env={"OPENAI_API_KEY": "sk-test"})
    assert cfg.env == {"OPENAI_API_KEY": "sk-test"}


def test_acp_agent_config_env_default_is_empty():
    cfg = ACPAgentConfig(command="my-agent", description="desc")
    assert cfg.env == {}


def test_acp_agent_config_with_model():
    cfg = ACPAgentConfig(command="my-agent", description="desc", model="claude-opus-4")
    assert cfg.model == "claude-opus-4"


def test_acp_agent_config_auto_approve_permissions():
    """P1.2: auto_approve_permissions can be explicitly enabled."""
    cfg = ACPAgentConfig(command="my-agent", description="desc", auto_approve_permissions=True)
    assert cfg.auto_approve_permissions is True


def test_acp_agent_config_timeout_seconds_default():
    """Default mirrors subagents.timeout_seconds (1800s = 30 min) so an ACP agent
    subprocess that hangs after initialize/new_session cannot block the tool call
    (and therefore the whole agent turn) indefinitely."""
    cfg = ACPAgentConfig(command="my-agent", description="desc")
    assert cfg.timeout_seconds == 1800


def test_acp_agent_config_timeout_seconds_override():
    cfg = ACPAgentConfig(command="my-agent", description="desc", timeout_seconds=45)
    assert cfg.timeout_seconds == 45


def test_acp_agent_config_timeout_seconds_rejects_non_positive():
    with pytest.raises(ValidationError):
        ACPAgentConfig(command="my-agent", description="desc", timeout_seconds=0)


def test_acp_agent_config_missing_command_raises():
    with pytest.raises(ValidationError):
        ACPAgentConfig(description="No command provided")


def test_acp_agent_config_missing_description_raises():
    with pytest.raises(ValidationError):
        ACPAgentConfig(command="my-agent")
