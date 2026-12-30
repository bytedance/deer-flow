"""Restored tool outputs retain the mounted sandbox's file access contract."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.agents.middlewares import tool_output_budget_middleware as mw


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not available on Windows")
@pytest.mark.parametrize("mask", [0o000, 0o022, 0o002, 0o077], ids=["unmasked", "default", "group-shared", "private"])
@pytest.mark.parametrize("hook", ["sync", "async"])
def test_blob_restore_keeps_outputs_owner_only(tmp_path, mask, hook):
    # umask is process-global: isolate changes from middleware worker threads.
    script = """
import asyncio
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import ToolMessage
from deerflow.agents.middlewares import tool_output_budget_middleware as mw
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.storage.backends.local_fs import LocalFsBlobStore

root = Path(sys.argv[1])
os.umask(int(sys.argv[2]))
store = LocalFsBlobStore(root / "blobs")
mw.get_blob_store_if_enabled = lambda: store
content = "complete tool output\\n" * 2000
producer_outputs = root / "gateway-a" / "outputs"
runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(producer_outputs)}}, context={"thread_id": "thread-1"}, config={})
tool_request = SimpleNamespace(tool_call={"name": "remote_executor", "id": "call-1"}, runtime=runtime)
middleware = mw.ToolOutputBudgetMiddleware(config=ToolOutputConfig(max_chars=1000, externalize_min_chars=1000))
message = middleware.wrap_tool_call(tool_request, lambda request: ToolMessage(content=content, name="remote_executor", tool_call_id="call-1"))
assert mw.TOOL_OUTPUT_BLOB_KEY in message.additional_kwargs
payload = message.additional_kwargs[mw.TOOL_OUTPUT_BLOB_KEY]
relative = Path(payload["storage_subdir"]) / payload["virtual_path"].rsplit("/", 1)[1]
original = producer_outputs / relative
assert original.read_bytes() == content.encode()
modes = [stat.S_IMODE(original.stat().st_mode)]
# Recover only the checkpointed message and a shared real blob store.
restored_message = ToolMessage.model_validate_json(message.model_dump_json())
for scenario in ("missing", "mismatched"):
    outputs = root / scenario / "outputs"
    destination = outputs / relative
    if scenario == "mismatched":
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"stale output")
    request = ModelRequest(model=None, messages=[restored_message], tools=[], state={"thread_data": {"outputs_path": str(outputs)}})
    def handler(prepared):
        assert destination.read_bytes() == content.encode()
        modes.append(stat.S_IMODE(destination.stat().st_mode))
        return []
    if sys.argv[3] == "async":
        async def async_handler(prepared):
            return handler(prepared)
        asyncio.run(middleware.awrap_model_call(request, async_handler))
    else:
        middleware.wrap_model_call(request, handler)
    assert list(destination.parent.iterdir()) == [destination]
print(json.dumps({"modes": modes}))
"""
    completed = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(mask), hook], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(completed.stdout)["modes"] == [0o600] * 3


def test_restore_creation_collision_preserves_other_writers_temp(tmp_path, monkeypatch):
    destination = tmp_path / "output.txt"
    destination.write_bytes(b"previous complete output")
    other_temp = tmp_path / ".tool-output-collision.tmp"
    other_temp.write_bytes(b"another writer's pending output")
    monkeypatch.setattr(mw, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="collision")))

    assert mw._write_restored_output(str(destination), b"replacement") is False

    assert destination.read_bytes() == b"previous complete output"
    assert other_temp.read_bytes() == b"another writer's pending output"
    assert set(tmp_path.iterdir()) == {destination, other_temp}


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_restore_failure_preserves_published_output_and_cleans_owned_temp(tmp_path, monkeypatch, operation):
    destination = tmp_path / "output.txt"
    destination.write_bytes(b"previous complete output")

    def fail(*args, **kwargs):
        raise OSError("storage unavailable")

    monkeypatch.setattr(mw.os, operation, fail)

    assert mw._write_restored_output(str(destination), b"replacement") is False

    assert destination.read_bytes() == b"previous complete output"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.skipif(not hasattr(os, "fchown"), reason="POSIX file ownership is required")
@pytest.mark.parametrize("operation", ["externalize", "restore"])
def test_output_owner_mapping_uses_private_staging_descriptor(tmp_path, monkeypatch, operation):
    reader_uid = os.getuid() + 1
    monkeypatch.setenv("DEER_FLOW_TOOL_OUTPUT_OWNER_UID", str(reader_uid))
    data = b"complete tool output"
    calls = []

    def transfer_owner(fd, uid, gid):
        info = os.fstat(fd)
        assert stat.S_ISREG(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_size == len(data)
        assert uid == reader_uid
        assert gid == -1
        calls.append(uid)

    monkeypatch.setattr(os, "fchown", transfer_owner)
    if operation == "externalize":
        path = mw._externalize(data.decode(), tool_name="example", tool_call_id="call", outputs_path=str(tmp_path), storage_subdir=".tool-results")
        assert path is not None
        saved = tmp_path / ".tool-results" / path.rsplit("/", 1)[1]
    else:
        saved = tmp_path / ".tool-results" / "restored.txt"
        assert mw._write_restored_output(str(saved), data)
    assert calls == [reader_uid]
    assert saved.read_bytes() == data
    assert list(saved.parent.iterdir()) == [saved]


@pytest.mark.skipif(not hasattr(os, "fchown"), reason="POSIX file ownership is required")
@pytest.mark.parametrize("operation", ["externalize", "restore"])
def test_owner_mapping_failure_never_publishes_unreadable_output(tmp_path, monkeypatch, operation):
    monkeypatch.setenv("DEER_FLOW_TOOL_OUTPUT_OWNER_UID", str(os.getuid() + 1))

    def deny_transfer(*args):
        raise PermissionError("cannot map sandbox UID")

    monkeypatch.setattr(os, "fchown", deny_transfer)
    storage = tmp_path / ".tool-results"
    storage.mkdir()
    previous = storage / "previous.txt"
    previous.write_text("previous complete output")
    if operation == "externalize":
        assert mw._externalize("new output", tool_name="example", tool_call_id="call", outputs_path=str(tmp_path), storage_subdir=storage.name) is None
    else:
        assert mw._write_restored_output(str(previous), b"new output") is False
    assert previous.read_text() == "previous complete output"
    assert list(storage.iterdir()) == [previous]


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0, reason="requires Linux with root and multiple mapped UIDs")
def test_mapped_reader_can_read_new_and_blob_restored_output(monkeypatch):
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.messages import ToolMessage

    from deerflow.config.tool_output_config import ToolOutputConfig
    from deerflow.storage.backends.local_fs import LocalFsBlobStore

    # pytest's per-user temporary-directory ancestors are owner-only; use a
    # disposable traversable directory so we test the output permissions.
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        root.chmod(0o755)
        producer = root / "producer"
        consumer = root / "consumer"
        for outputs in (producer, consumer):
            (outputs / ".tool-results").mkdir(parents=True)
            outputs.chmod(0o755)
            (outputs / ".tool-results").chmod(0o755)
        store = LocalFsBlobStore(root / "blobs")
        monkeypatch.setattr(mw, "get_blob_store_if_enabled", lambda: store)
        monkeypatch.setenv("DEER_FLOW_TOOL_OUTPUT_OWNER_UID", "1000")
        content = "complete tool output\n" * 1000
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(producer)}}, context={"thread_id": "thread-1"}, config={})
        request = SimpleNamespace(tool_call={"name": "example", "id": "call-1"}, runtime=runtime)
        middleware = mw.ToolOutputBudgetMiddleware(config=ToolOutputConfig(externalize_min_chars=1000))
        message = middleware.wrap_tool_call(request, lambda _: ToolMessage(content=content, name="example", tool_call_id="call-1"))
        payload = message.additional_kwargs[mw.TOOL_OUTPUT_BLOB_KEY]
        relative = Path(payload["storage_subdir"]) / payload["virtual_path"].rsplit("/", 1)[1]
        middleware.wrap_model_call(ModelRequest(model=None, messages=[message], tools=[], state={"thread_data": {"outputs_path": str(consumer)}}), lambda _: [])
        for saved in (producer / relative, consumer / relative):
            info = saved.stat()
            assert info.st_uid == 1000
            assert stat.S_IMODE(info.st_mode) == 0o600
            for uid in (1000, 1001):
                result = subprocess.run(["cat", str(saved)], user=uid, group=uid, extra_groups=[], capture_output=True, check=False)
                if uid == 1000:
                    assert result.returncode == 0, result.stderr
                    assert result.stdout == content.encode()
                else:
                    assert result.returncode != 0
                    assert not result.stdout


@pytest.mark.skipif(not hasattr(os, "fchown"), reason="POSIX file ownership is required")
def test_restore_republishes_verified_bytes_instead_of_chowning_existing_inode(tmp_path, monkeypatch):
    from langchain_core.messages import ToolMessage

    from deerflow.storage import BlobRef

    content = b"verified complete output"
    storage = tmp_path / ".tool-results"
    storage.mkdir()
    existing = storage / "result.txt"
    existing.write_bytes(content)
    existing.chmod(0o600)
    other_link = tmp_path / "other-link.txt"
    os.link(existing, other_link)
    old_inode = existing.stat().st_ino
    ref = BlobRef(sha256=hashlib.sha256(content).hexdigest(), size=len(content), kind=mw._TOOL_OUTPUT_BLOB_KIND, content_type=mw._TOOL_OUTPUT_CONTENT_TYPE)
    message = ToolMessage(
        content="preview",
        tool_call_id="call",
        additional_kwargs={mw.TOOL_OUTPUT_BLOB_KEY: {"version": 1, "encoding": "utf-8", "ref": ref.model_dump(mode="json"), "virtual_path": "/mnt/user-data/outputs/.tool-results/result.txt", "storage_subdir": ".tool-results"}},
    )
    reader_uid = os.getuid() + 1
    monkeypatch.setenv("DEER_FLOW_TOOL_OUTPUT_OWNER_UID", str(reader_uid))
    transferred = []

    def transfer_owner(fd, uid, gid):
        info = os.fstat(fd)
        assert info.st_ino != old_inode
        assert info.st_size == len(content)
        assert stat.S_IMODE(info.st_mode) == 0o600
        transferred.append((uid, gid))

    def blob_store_unnecessary():
        raise AssertionError("verified local bytes do not require remote blob access")

    monkeypatch.setattr(os, "fchown", transfer_owner)
    monkeypatch.setattr(mw, "get_blob_store_if_enabled", blob_store_unnecessary)
    mw._restore_tool_output_blobs([message], outputs_path=str(tmp_path))
    assert transferred == [(reader_uid, -1)]
    assert existing.stat().st_ino != old_inode
    assert other_link.stat().st_ino == old_inode
    assert existing.read_bytes() == other_link.read_bytes() == content


@pytest.mark.parametrize("uid", ["-1", "invalid", "4294967295"])
def test_invalid_output_owner_mapping_fails_closed(tmp_path, monkeypatch, uid):
    monkeypatch.setenv("DEER_FLOW_TOOL_OUTPUT_OWNER_UID", uid)
    assert mw._externalize("content", tool_name="example", tool_call_id="call", outputs_path=str(tmp_path), storage_subdir=".tool-results") is None
    assert not list((tmp_path / ".tool-results").iterdir())
