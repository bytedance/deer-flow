"""Reading a verified file reply must stay off the Gateway event loop."""

import asyncio
import hashlib

import pytest
from deerflow_extension_api import AdmittedFile

# Imported here because a cold import reads package metadata, which the gate rejects on the loop.
from app.gateway.clarification_uploads import AdmittedFileReply
from deerflow.uploads.manager import ensure_uploads_dir


@pytest.mark.asyncio
async def test_read_file_reply_does_not_block_event_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    data = b'[{"order":42}]'
    await asyncio.to_thread(lambda: (ensure_uploads_dir("thread", user_id="alice") / "orders.json").write_bytes(data))
    file = AdmittedFile("orders", "orders.json", "/mnt/user-data/uploads/orders.json", len(data), hashlib.sha256(data).hexdigest())
    reply = AdmittedFileReply("alice", "thread", "card", (file,), replay=False, run_id="run", message_id="answer")
    with reply.for_invocation("alice", "thread", "run") as file_input:
        assert await file_input.read("orders") == data
