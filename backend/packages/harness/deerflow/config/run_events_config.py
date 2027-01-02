"""Run event storage configuration.

Controls where run events (messages + execution traces) are persisted.

Backends:
- memory: In-memory storage, data lost on restart. Suitable for
  development and testing.
- db: SQL database via SQLAlchemy ORM. Provides full query capability.
  Suitable for production deployments.
- jsonl: Append-only JSONL files. Lightweight alternative for
  single-node deployments that need persistence without a database.
- any other name: an extension-provided store. Config load checks only the
  name's syntax, because extensions load after config; the Gateway resolves the
  name against its loaded extensions at startup and refuses to start when no
  loaded extension provides it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from deerflow.config._boolean_guards import reject_boolean, yaml_off_as_off_mode
from deerflow.constants import RUN_EVENTS_BACKEND_PATTERN


class RunEventsConfig(BaseModel):
    producer_fencing: Literal["off", "strict"] = "off"
    producer_cutover_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("producer_fencing", mode="before")
    @classmethod
    def _read_yaml_off(cls, value: object) -> object:
        """Accept the unquoted YAML ``off`` (see :func:`yaml_off_as_off_mode`)."""
        return yaml_off_as_off_mode(value)

    @model_validator(mode="after")
    def _validate_producer_fencing(self):
        if self.producer_fencing == "strict" and (self.backend != "db" or self.producer_cutover_id is None):
            raise ValueError("Strict producer fencing requires backend=db and an explicit offline cutover ID")
        return self

    backend: str = Field(
        default="db",
        pattern=RUN_EVENTS_BACKEND_PATTERN,
        description=(
            "Storage backend for chat history and execution traces. 'db' uses the configured database (default), 'memory' loses events on restart, 'jsonl' provides single-node file storage, "
            "or the name of a store an enabled extension registers (resolved at Gateway startup)."
        ),
    )
    max_trace_content: int = Field(
        default=10240,
        ge=1,
        description="Maximum trace content size in bytes before truncation (db backend only).",
    )

    @field_validator("max_trace_content", mode="before")
    @classmethod
    def _reject_boolean_max_trace_content(cls, value: object, info: ValidationInfo) -> object:
        return reject_boolean(value, info, kind="an integer")

    track_token_usage: bool = Field(
        default=True,
        description="Whether RunJournal should accumulate token counts to RunRow.",
    )
