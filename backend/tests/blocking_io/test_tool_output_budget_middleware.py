"""Blocking-IO runtime anchors for ToolOutputBudgetMiddleware async hooks.

Guards the offload boundaries in ``awrap_tool_call`` (oversized output
externalization and temp-file cleanup) and ``awrap_model_call`` (durable blob
restoration and mismatched-copy cleanup) under conftest's strict Blockbuster
gate.
"""

from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from deerflow.agents.middlewares import tool_output_budget_middleware as mod
from deerflow.agents.middlewares.tool_output_budget_middleware import (
    TOOL_OUTPUT_BLOB_KEY,
    ToolOutputBudgetMiddleware,
)
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.storage import BlobRef, BlobStoreError

pytestmark = pytest.mark.asyncio


def _make_tool_request(*, outputs_path: str, tool_name: str = "custom_tool", tool_call_id: str = "tc-1") -> ToolCallRequest:
    state = {"thread_data": {"outputs_path": outputs_path}}
    return ToolCallRequest(
        tool_call={"name": tool_name, "args": {"command": "echo hi"}, "id": tool_call_id},
        tool=None,
        state=state,
        runtime=SimpleNamespace(state=state, context={"thread_id": "blocking-io-thread"}, config={}),
    )


def _make_blob_model_request(outputs_path: str, data: bytes, *, filename: str = "remote_executor-tc-1.txt") -> SimpleNamespace:
    digest = hashlib.sha256(data).hexdigest()
    ref = BlobRef(
        backend="memory",
        key=f"tool-outputs/{digest}",
        sha256=digest,
        size=len(data),
        content_type="text/plain; charset=utf-8",
        kind="tool-output",
    )
    virtual_path = f"/mnt/user-data/outputs/.tool-results/{filename}"
    message = ToolMessage(
        content=f"preview\nAccess: {virtual_path}",
        tool_call_id="tc-1",
        name="bash",
        additional_kwargs={
            TOOL_OUTPUT_BLOB_KEY: {
                "version": 1,
                "encoding": "utf-8",
                "virtual_path": virtual_path,
                "storage_subdir": ".tool-results",
                "ref": ref.model_dump(mode="json"),
            }
        },
    )
    return SimpleNamespace(
        messages=[message],
        state={"thread_data": {"outputs_path": outputs_path}},
        override=lambda **kwargs: SimpleNamespace(
            messages=kwargs.get("messages", [message]),
            state={"thread_data": {"outputs_path": outputs_path}},
        ),
    )


async def test_awrap_tool_call_externalizes_large_output_off_event_loop(tmp_path):
    """Oversized tool output writes (.tool-results mkdir/open/os.replace) stay off the loop."""
    outputs_dir = tmp_path / "outputs"
    outputs_dir.mkdir()
    mw = ToolOutputBudgetMiddleware(
        config=ToolOutputConfig(
            externalize_min_chars=200,
            preview_head_chars=50,
            preview_tail_chars=50,
        )
    )
    oversized = "\n".join(f"log line {idx}: payload data" for idx in range(600))
    msg = ToolMessage(content=oversized, tool_call_id="tc-1", name="custom_tool")

    async def handler(_request):
        return msg

    result = await mw.awrap_tool_call(_make_tool_request(outputs_path=str(outputs_dir)), handler)

    assert "/mnt/user-data/outputs/.tool-results/" in str(result.content)
    written = list((outputs_dir / ".tool-results").iterdir())
    assert len(written) == 1
    assert written[0].read_text(encoding="utf-8") == oversized


async def test_awrap_tool_call_externalize_failure_cleans_up_temp_file_off_event_loop(monkeypatch, tmp_path):
    """Temp-file unlink on failed os.replace stays off the event loop."""
    outputs_dir = tmp_path / "outputs"
    outputs_dir.mkdir()
    mw = ToolOutputBudgetMiddleware(
        config=ToolOutputConfig(
            externalize_min_chars=200,
            preview_head_chars=50,
            preview_tail_chars=50,
        )
    )
    oversized = "\n".join(f"log line {idx}: payload data" for idx in range(600))
    msg = ToolMessage(content=oversized, tool_call_id="tc-1", name="custom_tool")

    def fail_replace(*_args, **_kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(mod.os, "replace", fail_replace)

    async def handler(_request):
        return msg

    result = await mw.awrap_tool_call(_make_tool_request(outputs_path=str(outputs_dir)), handler)

    assert isinstance(result, ToolMessage)
    tool_results_dir = outputs_dir / ".tool-results"
    assert tool_results_dir.is_dir()
    assert list(tool_results_dir.iterdir()) == []


async def test_awrap_model_call_restores_externalized_blob_off_event_loop(monkeypatch, tmp_path):
    """Historical blob restoration (_write_restored_output: open/os.replace) stays off the loop."""
    data = b"restored cross-gateway tool output\n" * 20
    request = _make_blob_model_request(str(tmp_path), data)

    class _FakeBlobStore:
        def get_bytes(self, _ref: BlobRef) -> bytes:
            return data

    monkeypatch.setattr(mod, "get_blob_store_if_enabled", lambda: _FakeBlobStore())
    destination = tmp_path / ".tool-results" / "remote_executor-tc-1.txt"
    called: list[object] = []

    async def handler(prepared):
        called.append(prepared)
        return []

    await ToolOutputBudgetMiddleware().awrap_model_call(request, handler)

    assert len(called) == 1
    assert destination.read_bytes() == data


async def test_awrap_model_call_discards_mismatched_local_blob_off_event_loop(monkeypatch, tmp_path):
    """Corrupt local copy inspection and unlink (_discard_mismatched_output) stay off the loop."""
    data = b"expected canonical blob payload"
    request = _make_blob_model_request(str(tmp_path), data)
    destination = tmp_path / ".tool-results" / "remote_executor-tc-1.txt"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"corrupt local copy")

    class _FailingBlobStore:
        def get_bytes(self, _ref: BlobRef) -> bytes:
            raise BlobStoreError("blob backend unavailable")

    monkeypatch.setattr(mod, "get_blob_store_if_enabled", lambda: _FailingBlobStore())
    called: list[object] = []

    async def handler(prepared):
        called.append(prepared)
        return []

    await ToolOutputBudgetMiddleware().awrap_model_call(request, handler)

    assert len(called) == 1
    assert not os.path.exists(destination)
