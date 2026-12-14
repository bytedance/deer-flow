"""ACP (Agent Client Protocol) agent configuration loaded from config.yaml."""

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from deerflow.config._boolean_guards import reject_boolean


class ACPAgentConfig(BaseModel):
    """Configuration for a single ACP-compatible agent."""

    command: str = Field(description="Command to launch the ACP agent subprocess")
    args: list[str] = Field(default_factory=list, description="Additional command arguments")
    env: dict[str, str] = Field(default_factory=dict, description="Environment variables to inject into the agent subprocess. Values starting with $ are resolved from host environment variables when config is loaded.")
    description: str = Field(description="Description of the agent's capabilities (shown in tool description)")
    model: str | None = Field(default=None, description="Model hint passed to the agent (optional)")
    auto_approve_permissions: bool = Field(
        default=False,
        description=(
            "When True, DeerFlow automatically approves all ACP permission requests from this agent "
            "(allow_once preferred over allow_always). When False (default), all permission requests "
            "are denied — the agent must be configured to operate without requesting permissions."
        ),
    )
    timeout_seconds: int = Field(
        default=1800,
        ge=1,
        description=(
            "Shared time budget in seconds for initialization, session creation, and prompt during one "
            "invoke_acp_agent call, starting after the subprocess is launched. On timeout, the invocation "
            "is aborted and the subprocess is terminated. Workspace/MCP preparation and subprocess cleanup "
            "are outside this budget. Mirrors subagents.timeout_seconds (default: 1800 = 30 minutes)."
        ),
    )

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def _reject_boolean_timeout(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")
