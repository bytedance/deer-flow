"""The saved capability preferences for a thread and their run context."""

from collections.abc import Collection, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

THREAD_SCOPE_CONTEXT_KEY = "__thread_capability_scope"
CHECKPOINT_SCOPE_METADATA_KEY = "deerflow_run_capability_scope"
_SCOPE_METADATA_KEYS = {
    "skills": "deerflow_thread_skills",
    "mcp_servers": "deerflow_thread_mcp_servers",
}
THREAD_SCOPE_METADATA_KEYS = frozenset(_SCOPE_METADATA_KEYS.values())
CapabilityReference = Annotated[str, Field(min_length=1, max_length=256)]
_stored_selection = TypeAdapter(list[CapabilityReference] | None, config=ConfigDict(strict=True))


class ThreadCapabilityScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skills: list[CapabilityReference] | None = Field(default=None, description="Skill names. Null inherits defaults; an empty list disables all Skills.")
    mcp_servers: list[CapabilityReference] | None = Field(default=None, description="MCP installation IDs. Null inherits defaults; an empty list disables all MCP servers.")

    @field_validator("skills", "mcp_servers")
    @classmethod
    def _deduplicate(cls, values: list[str] | None) -> list[str] | None:
        return None if values is None else sorted(set(values))

    @classmethod
    def from_thread_metadata(cls, metadata: Mapping[str, Any]) -> "ThreadCapabilityScope":
        values = {}
        for field, key in _SCOPE_METADATA_KEYS.items():
            if key in metadata:
                try:
                    values[field] = _stored_selection.validate_python(metadata[key])
                except ValidationError:
                    # Older versions allowed arbitrary metadata. A malformed
                    # reserved field must never expand the run to every capability.
                    values[field] = []
        return cls.model_validate(values)

    @classmethod
    def from_checkpoint_value(cls, value: object) -> "ThreadCapabilityScope":
        if isinstance(value, str):
            try:
                scope = cls.model_validate_json(value)
            except ValidationError:
                pass
            else:
                # Unlike a patch, a checkpoint records both selections.
                if scope.model_fields_set == _SCOPE_METADATA_KEYS.keys():
                    return scope
        # An unreadable snapshot cannot authorize capabilities added after the pause.
        return cls(skills=[], mcp_servers=[])

    def metadata_patch(self) -> dict[str, Any]:
        return {_SCOPE_METADATA_KEYS[field]: value for field, value in self.model_dump(exclude_unset=True).items()}


def narrow_selection(available: Collection[str] | None, selected: Collection[str]) -> list[str]:
    return sorted(set(selected) if available is None else set(available).intersection(selected))
