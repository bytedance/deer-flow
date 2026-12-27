from pydantic import BaseModel, Field


class SuggestionsConfig(BaseModel):
    """Configuration for inline next-message suggestions."""

    enabled: bool = Field(default=True, description="Suggest an editable next message after a successful reply")
