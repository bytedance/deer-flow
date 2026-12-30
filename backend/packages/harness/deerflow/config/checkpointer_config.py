"""Configuration for LangGraph checkpointer."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from deerflow.config.database_config import SqliteSynchronous
from deerflow.config.postgres_schema import POSTGRES_SCHEMA_PATTERN, validate_postgres_schema

CheckpointerType = Literal["memory", "sqlite", "postgres"]


class CheckpointerConfig(BaseModel):
    """Configuration for LangGraph state persistence checkpointer."""

    type: CheckpointerType = Field(
        description="Checkpointer backend type. "
        "'memory' is in-process only (lost on restart). "
        "'sqlite' persists to a local file (requires langgraph-checkpoint-sqlite). "
        "'postgres' persists to PostgreSQL (install with deerflow-harness[postgres])."
    )
    connection_string: str | None = Field(
        default=None,
        description="Connection string for sqlite (file path) or postgres (DSN). "
        "Optional for sqlite and defaults to 'store.db' when omitted. "
        "Required for postgres. "
        "For sqlite, use a file path like '.deer-flow/checkpoints.db' or ':memory:' for in-memory; "
        "SQLite 'file:' URIs are rejected. "
        "For postgres, use a DSN like 'postgresql://user:pass@localhost:5432/db'.",
    )
    postgres_schema: str = Field(
        default="",
        description=(f"PostgreSQL schema for legacy checkpointer/store tables (postgres only). Empty string keeps the server default search_path (usually 'public'). Only plain identifiers are allowed: {POSTGRES_SCHEMA_PATTERN}."),
    )
    sqlite_synchronous: SqliteSynchronous | None = Field(
        default=None,
        description="Commit durability of the SQLite checkpointer and Store connections (sqlite only). Inherits database.sqlite_synchronous when unset.",
    )

    @field_validator("postgres_schema")
    @classmethod
    def _validate_postgres_schema(cls, value: str) -> str:
        return validate_postgres_schema(value)


def inherit_sqlite_synchronous(config: CheckpointerConfig, app_config: Any) -> CheckpointerConfig:
    """Return *config* with the level of ``database.sqlite_synchronous``, unless it sets its own.

    The legacy section can name another SQLite file. Without this, its connections
    would skip the configured level silently.
    """
    level = getattr(getattr(app_config, "database", None), "sqlite_synchronous", None)
    if level is None or config.sqlite_synchronous is not None:
        return config
    return config.model_copy(update={"sqlite_synchronous": level})


# Global configuration instance — None means no checkpointer is configured.
_checkpointer_config: CheckpointerConfig | None = None


def get_checkpointer_config() -> CheckpointerConfig | None:
    """Get the current checkpointer configuration, or None if not configured."""
    return _checkpointer_config


def set_checkpointer_config(config: CheckpointerConfig | None) -> None:
    """Set the checkpointer configuration."""
    global _checkpointer_config
    _checkpointer_config = config


def ensure_config_loaded() -> None:
    """Lazily load app config when checkpointer config has not been initialized."""
    from deerflow.config.app_config import _app_config, get_app_config

    config = get_checkpointer_config()
    if config is not None or _app_config is not None:
        return

    try:
        get_app_config()
    except FileNotFoundError:
        pass


def load_checkpointer_config_from_dict(config_dict: dict | None) -> None:
    """Load checkpointer configuration from a dictionary."""
    global _checkpointer_config
    if config_dict is None:
        _checkpointer_config = None
        return
    _checkpointer_config = CheckpointerConfig(**config_dict)
