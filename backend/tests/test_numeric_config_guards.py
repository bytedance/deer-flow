"""Numeric bounds and YAML boolean-coercion rejection guards across configuration models."""

import pytest
from pydantic import ValidationError

from deerflow.config.acp_config import ACPAgentConfig
from deerflow.config.app_config import AppConfig, CircuitBreakerConfig, LlmCallConfig
from deerflow.config.extensions_config import McpOAuthConfig, McpServerConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.run_events_config import RunEventsConfig
from deerflow.config.sandbox_config import SandboxConfig, SandboxOwnershipConfig
from deerflow.config.scheduler_config import SchedulerConfig
from deerflow.config.subagents_config import CustomSubagentConfig, SubagentOverrideConfig, SubagentsAppConfig
from deerflow.config.summarization_config import SummarizationConfig

# --- test_boolean_guards ---


# --- test_app_config_boolean_thresholds ---

LLM_CALL_INT_FIELDS = (
    "max_concurrent_calls",
    "retry_max_attempts",
    "retry_base_delay_ms",
    "retry_cap_delay_ms",
    "burst_retry_base_delay_ms",
)


def _app_config(**overrides: object) -> AppConfig:
    return AppConfig(sandbox=SandboxConfig(use="local"), **overrides)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", LLM_CALL_INT_FIELDS)
def test_llm_call_config_rejects_boolean_integers(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        LlmCallConfig(**{field: value})


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", ["recursion_limit", "max_recursion_limit"])
def test_recursion_limits_reject_booleans(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        _app_config(**{field: value})


@pytest.mark.parametrize("value", [True, False])
def test_lead_agent_max_turns_rejects_booleans(value: bool) -> None:
    from deerflow.config.lead_agent_config import LeadAgentConfig

    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        LeadAgentConfig(max_turns=value)


def test_lead_agent_max_turns_defaults_to_fifty_turns() -> None:
    config = _app_config()
    assert config.lead_agent.max_turns == 50


def test_lead_agent_max_turns_accepts_null_and_positive_integers() -> None:
    from deerflow.config.lead_agent_config import LeadAgentConfig

    assert LeadAgentConfig(max_turns=None).max_turns is None
    assert LeadAgentConfig(max_turns="25").max_turns == 25
    with pytest.raises(ValidationError):
        LeadAgentConfig(max_turns=0)


# --- test_scheduler_config_boolean_integers ---

SCHEDULER_INT_FIELDS = (
    "poll_interval_seconds",
    "lease_seconds",
    "max_concurrent_runs",
    "max_concurrent_runs_per_user",
    "queue_timeout_seconds",
    "min_once_delay_seconds",
    "recursion_limit",
)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", SCHEDULER_INT_FIELDS)
def test_scheduler_config_rejects_boolean_integers(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        SchedulerConfig(**{field: value})


# --- test_subagents_acp_boolean_backstops ---

BACKSTOP_FIELDS = ("timeout_seconds", "max_turns")


GLOBAL_INT_FIELDS = ("timeout_seconds", "max_turns", "max_total_per_run")


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", BACKSTOP_FIELDS)
def test_override_backstops_reject_booleans(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        SubagentOverrideConfig(**{field: value})


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", BACKSTOP_FIELDS)
def test_custom_backstops_reject_booleans(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        CustomSubagentConfig(description="d", system_prompt="s", **{field: value})


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("field", GLOBAL_INT_FIELDS)
def test_global_backstops_reject_booleans(field: str, value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        SubagentsAppConfig(**{field: value})


@pytest.mark.parametrize("value", [True, False])
def test_acp_timeout_rejects_booleans(value: bool) -> None:
    with pytest.raises(ValidationError, match="must be an integer, not a boolean"):
        ACPAgentConfig(command="cmd", description="d", timeout_seconds=value)


# --- test_numeric_config_guards ---


class TestCircuitBreakerGuards:
    def test_defaults_pass(self) -> None:
        config = CircuitBreakerConfig()
        assert config.failure_threshold == 5
        assert config.recovery_timeout_sec == 60

    @pytest.mark.parametrize("field", ["failure_threshold", "recovery_timeout_sec"])
    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_rejects_non_positive_and_boolean(self, field: str, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            CircuitBreakerConfig(**{field: bad})


class TestMcpTimeoutGuards:
    @pytest.mark.parametrize("field", ["tool_call_timeout", "session_init_timeout"])
    @pytest.mark.parametrize("bad", [0, -1.0, True])
    def test_rejects_non_positive_and_boolean(self, field: str, bad: float | bool) -> None:
        with pytest.raises(ValidationError):
            McpServerConfig(**{field: bad})

    @pytest.mark.parametrize("bad", [-1, True])
    def test_refresh_skew_rejects_negative_and_boolean(self, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            McpOAuthConfig(token_url="https://sso.example.org/token", refresh_skew_seconds=bad)


class TestStreamChunkTimeoutGuard:
    @pytest.mark.parametrize("bad", [0, -1.0, True])
    def test_rejects_non_positive_and_boolean(self, bad: float | bool) -> None:
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", stream_chunk_timeout=bad)


class TestMaxTraceContentGuard:
    def test_default_passes(self) -> None:
        assert RunEventsConfig().max_trace_content == 10240

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_rejects_non_positive_and_boolean(self, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            RunEventsConfig(**{"max_trace_content": bad})


class TestSandboxPortAndIdleTimeoutGuards:
    def test_zero_idle_timeout_is_documented_valid(self) -> None:
        assert SandboxConfig(use="local", idle_timeout=0).idle_timeout == 0

    @pytest.mark.parametrize("bad", [0, 65536, -1, True])
    def test_port_rejects_out_of_range_and_boolean(self, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", port=bad)

    @pytest.mark.parametrize("bad", [-1, True])
    def test_idle_timeout_rejects_negative_and_boolean(self, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", idle_timeout=bad)


class TestSiblingBoolRejection:
    """Same-class siblings with bounds but no boolean rejection, flagged in review."""

    def test_sandbox_numeric_fields_reject_booleans(self) -> None:
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", replicas=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", acquire_timeout=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", burst_limit=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", health_check_skip_seconds=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", bash_output_max_chars=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", read_file_output_max_chars=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", ls_output_max_chars=True)
        with pytest.raises(ValidationError):
            SandboxConfig(use="local", bash_command_timeout=True)
        with pytest.raises(ValidationError):
            SandboxOwnershipConfig(renewal_interval_seconds=True)
        with pytest.raises(ValidationError):
            SandboxOwnershipConfig(ttl_multiplier=True)

    def test_ownership_defaults_still_pass(self) -> None:
        config = SandboxOwnershipConfig()
        assert config.renewal_interval_seconds == 30.0
        assert config.ttl_multiplier == 4.0

    def test_context_window_rejects_booleans_and_nonpositive(self) -> None:
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", context_window=True)
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", context_window=0)
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", context_window=-1)

    def test_allow_inf_nan_rejection(self) -> None:
        with pytest.raises(ValidationError):
            McpServerConfig(tool_call_timeout=float("inf"))
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", stream_chunk_timeout=float("inf"))
        with pytest.raises(ValidationError):
            ModelConfig(name="m", use="default", model="gpt-x", stream_chunk_timeout=float("nan"))


class TestTrimTokensToSummarizeGuard:
    def test_default_and_none_pass(self) -> None:
        assert SummarizationConfig().trim_tokens_to_summarize == 4000
        assert SummarizationConfig(trim_tokens_to_summarize=None).trim_tokens_to_summarize is None

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_rejects_non_positive_and_boolean(self, bad: int | bool) -> None:
        with pytest.raises(ValidationError):
            SummarizationConfig(**{"trim_tokens_to_summarize": bad})
