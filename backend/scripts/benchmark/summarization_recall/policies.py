"""Compaction policy matrix for DeerFlow summarization recall."""

from __future__ import annotations

from typing import Any

POLICIES: dict[str, dict[str, Any]] = {
    # Shipping behavior: whatever config.yaml says.
    "current": {},
    # Count-based tail.
    "msgs10": {"keep": ("messages", 10)},
    "msgs20": {"keep": ("messages", 20)},
    # Token-based tail.
    "tok8k": {"keep": ("tokens", 8_000)},
    "tok16k": {"keep": ("tokens", 16_000)},
}
