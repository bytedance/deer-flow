"""Regression tests for the config reload boundary registry.

Bytedance/deer-flow issue #3144: the hot-reload boundary is the contract
between gateway dependencies that resolve ``AppConfig`` every request and the
infrastructure that captures the snapshot once at startup. The registry in
``deerflow.config.reload_boundary`` is the machine-readable source of truth;
these tests pin the registry against the actual Pydantic schema so a future
field rename / addition / boundary change cannot silently drift.
"""

from __future__ import annotations

from deerflow.config.app_config import AppConfig
from deerflow.config.reload_boundary import (
    STARTUP_ONLY_FIELDS,
    STARTUP_ONLY_PREFIX,
    format_field_description,
    iter_startup_only_field_paths,
)


def test_iter_startup_only_field_paths_matches_registry():
    """Iterator stays in sync with the registry mapping."""
    assert sorted(iter_startup_only_field_paths()) == sorted(STARTUP_ONLY_FIELDS)


def test_format_field_description_prefixes_with_marker():
    """The formatter produces a description that machine-readable tooling can
    pivot on (drift tests, future "needs-restart" scanners)."""
    for field_path in STARTUP_ONLY_FIELDS:
        text = format_field_description(field_path)
        assert text.startswith(STARTUP_ONLY_PREFIX), text
        # The reason is appended after the prefix; the formatter must not
        # silently drop it.
        assert STARTUP_ONLY_FIELDS[field_path] in text


def test_appconfig_descriptions_retain_original_field_documentation():
    """``AppConfig.model_fields[name].description`` for restart-required
    fields should still carry the original human-facing field doc so IDE
    hover documents what the field is *and* why a restart is needed."""
    descriptions = {
        "log_level": "debug/info/warning/error",
        "logging": "Structured logging settings: whether request trace ids appear in log records, and in which format.",
        "database": "memory, sqlite, or postgres",
        "sandbox": "Sandbox provider",
        "run_events": "memory for dev",
        "checkpointer": "state-persistence checkpointer",
        "stream_bridge": "Stream bridge",
        "channel_connections": "IM channel connection",
    }
    for field_name, expected_substring in descriptions.items():
        description = AppConfig.model_fields[field_name].description or ""
        assert description.startswith(STARTUP_ONLY_PREFIX), f"AppConfig.{field_name} missing startup-only marker"
        assert expected_substring in description, f"AppConfig.{field_name} description lost original field doc; got {description!r}"


def test_no_appconfig_field_uses_prefix_without_registration():
    """Reverse drift check: if a future schema edit adds the
    ``startup-only:`` prefix to a new field, the registry must list it.

    This catches the silent-drift case where someone marks a field
    restart-required in the schema but forgets to update the registry
    that the operator-facing scanners and docs consume.
    """
    for name, info in AppConfig.model_fields.items():
        description = info.description or ""
        if not description.startswith(STARTUP_ONLY_PREFIX):
            continue
        assert name in STARTUP_ONLY_FIELDS, f"AppConfig.{name} schema description starts with {STARTUP_ONLY_PREFIX!r} but the field is not listed in reload_boundary.STARTUP_ONLY_FIELDS — update the registry."
