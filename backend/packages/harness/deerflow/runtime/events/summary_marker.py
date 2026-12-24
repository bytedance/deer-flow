"""Durable summary-compaction event contract and history projection."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

SUMMARY_EVENT_TYPE = "middleware:summarize"
SUMMARY_EVENT_CATEGORY = "middleware"
SUMMARY_MARKER_MESSAGE_TYPE = "summary_marker"


def new_summary_marker_changes(
    *,
    summary: str | None,
    compacted_message_count: int,
    **telemetry: Any,
) -> dict[str, Any]:
    """Build the persisted fields shared by automatic and manual compaction."""

    changes = {
        **telemetry,
        "marker_id": f"summary-marker-{uuid.uuid4()}",
        "summarized_message_count": max(0, int(compacted_message_count)),
    }
    if summary is not None:
        changes["summary"] = summary
    return changes


def summary_event_content(*, name: str, hook: str, changes: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "hook": hook,
        "action": "summary_result",
        "changes": changes,
    }


def is_conversation_history_event(event: Mapping[str, Any]) -> bool:
    return event.get("category") == "message" or event.get("event_type") == SUMMARY_EVENT_TYPE


def project_summary_marker_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a redacted message-shaped marker, or ``None`` for malformed events."""

    if event.get("event_type") != SUMMARY_EVENT_TYPE:
        return deepcopy(dict(event))
    content = event.get("content")
    changes = content.get("changes") if isinstance(content, Mapping) else None
    if not isinstance(changes, Mapping):
        return None
    marker_id = changes.get("marker_id")
    count = changes.get("summarized_message_count")
    summary = changes.get("summary")
    if not isinstance(marker_id, str) or not marker_id or not isinstance(count, int) or isinstance(count, bool) or count < 0 or (summary is not None and not isinstance(summary, str)):
        return None
    return {
        "thread_id": event.get("thread_id"),
        "run_id": event.get("run_id"),
        "event_type": "summary.marker",
        "category": "message",
        "content": {
            "id": marker_id,
            "type": SUMMARY_MARKER_MESSAGE_TYPE,
            "content": summary or "",
            "additional_kwargs": {"compacted_message_count": count},
        },
        # Middleware metadata is internal. The public projection is deliberately
        # an allowlist so future telemetry fields cannot leak through history.
        "metadata": {},
        "seq": event.get("seq"),
        "created_at": event.get("created_at"),
    }
