from pydantic import BaseModel, Field, ValidationInfo, field_validator

from deerflow.config._boolean_guards import reject_boolean


def positive_recursion_limit(value: object) -> int | None:
    """Accept only positive integer step limits, excluding booleans."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class LeadAgentConfig(BaseModel):
    """Operator-owned budget for Lead Agent runs."""

    max_turns: int | None = Field(
        default=50,
        ge=1,
        description=(
            "Default turn budget for Lead Agent runs (one turn = one model call plus the tools it runs). "
            "The runtime converts it into LangGraph super-steps from the assembled middleware chain. "
            "Set null to use the top-level recursion_limit as a raw super-step default instead."
        ),
    )

    @field_validator("max_turns", mode="before")
    @classmethod
    def _reject_boolean_max_turns(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")
