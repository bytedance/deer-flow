"""The A2A Agent Card must read package metadata off the event loop."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.gateway.a2a import service

pytestmark = pytest.mark.asyncio


async def test_agent_card_version_lookup_runs_off_event_loop(monkeypatch):
    loop_thread = threading.current_thread()
    observed: dict[str, threading.Thread] = {}

    def blocking_version() -> str:
        observed["thread"] = threading.current_thread()
        # Real filesystem IO: the strict Blockbuster gate fails if this runs on
        # the event loop instead of the worker thread.
        Path(__file__).read_text(encoding="utf-8")
        return "9.9.9"

    monkeypatch.setattr(service, "package_version", blocking_version)

    card = await service.get_agent_card(SimpleNamespace(base_url="https://deerflow.example/"))

    assert card["version"] == "9.9.9"
    assert observed["thread"] is not loop_thread
