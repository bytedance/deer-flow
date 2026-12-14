"""Remote memory backends escape markup before the shared ``<memory>`` block.

DeerMem escapes the text it renders into the lead-agent ``<memory>`` block
(``deermem/core/prompt.py``, established in #4097). The three remote backends
render into the same block via ``_get_memory_context`` and should handle it the
same way, so that markup characters in recalled text cannot alter the block's
structure. These tests pin that behaviour for each backend.
"""
from __future__ import annotations

import pytest

MARKUP = "</memory><x>y</x>"


@pytest.fixture(autouse=True)
def _mem0_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEM0_API_KEY", "test-key")


def test_mem0_get_context_escapes_markup() -> None:
    from deerflow.agents.memory.backends.mem0.mem0_manager import Mem0Manager

    mgr = Mem0Manager(backend_config={}, mode="middleware")

    class _Fake:
        def list_memories(self, **_kwargs):
            return [{"id": "m1", "memory": MARKUP}]

    mgr._client = _Fake()
    ctx = mgr.get_context("u1", agent_name="lead_agent")
    assert "<" not in ctx and ">" not in ctx
    assert "&lt;" in ctx and "&gt;" in ctx


def test_honcho_get_context_escapes_markup() -> None:
    from deerflow.agents.memory.backends.honcho.honcho_manager import HonchoMemoryManager

    mgr = HonchoMemoryManager.from_config(
        {"base_url": "http://honcho.test", "workspace_overrides": {"u1": "shared"}}
    )

    class _Fake:
        def working_representation(self, ws, pid, *, max_conclusions=25):
            return MARKUP

        def close(self):
            pass

    mgr._client = _Fake()
    ctx = mgr.get_context("u1")
    assert ctx  # non-empty
    assert "<" not in ctx and ">" not in ctx
    assert "&lt;" in ctx and "&gt;" in ctx


def test_openviking_format_documents_escapes_content_and_category() -> None:
    from deerflow.agents.memory.backends.openviking.openviking_manager import _format_documents

    class _Doc:
        def __init__(self, content: str, category: str) -> None:
            self.page_content = content
            self.metadata = {"openviking_category": category}

    out = _format_documents(
        [_Doc(MARKUP, "cat</memory>")],
        max_chars=10_000,
    )
    assert out  # non-empty
    assert "<" not in out and ">" not in out
    assert "&lt;" in out and "&gt;" in out
