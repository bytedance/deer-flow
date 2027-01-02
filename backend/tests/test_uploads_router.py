import asyncio
import errno
import json
import os
import shlex
import stat
import subprocess
import sys
import threading
import time
from datetime import timedelta
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _router_auth_helpers import call_unwrapped, make_authed_test_app
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from app.gateway import run_input_files, upload_ingestion
from app.gateway.auth.models import User
from app.gateway.deps import get_config
from app.gateway.routers import uploads
from deerflow.config.paths import Paths
from deerflow.sandbox.lease import get_sandbox_lease_manager
from deerflow.sandbox.sandbox import CommandOutput
from deerflow.uploads.companions import resolve_companion
from deerflow.uploads.manager import cleanup_stale_upload_staging_files


class ChunkedUpload:
    def __init__(self, filename: str, chunks: list[bytes]):
        self.filename = filename
        self._chunks = list(chunks)
        self.read_calls: list[int | None] = []

    async def read(self, size: int | None = None) -> bytes:
        self.read_calls.append(size)
        if size is None:
            raise AssertionError("upload must be read with an explicit chunk size")
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def _mounted_provider() -> MagicMock:
    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    return provider


def _remote_upload_sandbox(root: Path) -> MagicMock:
    sandbox = MagicMock()
    remote_uploads = root / "uploads"
    remote_uploads.mkdir(parents=True)
    sandbox.artifact_root = root.as_posix()
    sandbox.update_file.side_effect = lambda path, content: (remote_uploads / PurePosixPath(path).name).write_bytes(content)

    def execute(command, *, timeout):
        interpreter, *args = shlex.split(command)
        assert interpreter == "python3"
        result = subprocess.run([sys.executable, *args], check=False, capture_output=True, text=True, timeout=timeout)
        return CommandOutput(result.stdout + result.stderr, result.returncode)

    sandbox.execute_command.side_effect = execute
    return sandbox


def _symlink_to_or_skip(link_path: Path, target_path: Path) -> None:
    try:
        link_path.symlink_to(target_path)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege is not available")
        raise


def test_upload_files_writes_thread_storage_and_skips_local_sandbox_sync(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.acquire.return_value = "local"
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert len(result.files) == 1
    assert result.files[0].filename == "notes.txt"
    assert result.files[0].size == len(b"hello uploads")
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"hello uploads"

    sandbox.update_file.assert_not_called()
    provider.release.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mounted", "release_error"), [(True, None), (False, None), (False, OSError("lease close failed"))])
async def test_queued_upload_companion_stays_valid_after_staging_removal(tmp_path, monkeypatch, mounted, release_error):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    provider = _mounted_provider()
    provider.uses_thread_data_mounts = mounted
    monkeypatch.setattr(uploads, "get_sandbox_provider", lambda: provider)
    remote = tmp_path / "remote"
    sandbox = MagicMock() if mounted else _remote_upload_sandbox(remote)
    release = AsyncMock(side_effect=release_error)
    acquire = AsyncMock(return_value=SimpleNamespace(sandbox=sandbox, denied=False, release=release))
    monkeypatch.setattr(uploads, "try_acquire_sandbox_for_request", acquire)
    config = SimpleNamespace(uploads={"auto_convert_documents": True})
    thread_id, user_id = "thread-queue", "user-queue"
    destination = paths.sandbox_uploads_dir(thread_id, user_id=user_id)
    attachments = [
        UploadFile(filename="report.pdf", file=BytesIO(b"%PDF queued upload")),
        UploadFile(filename="report.md", file=BytesIO(b"# User's notes\n")),
    ]
    stage_id, files = await run_input_files.stage_input_files(thread_id, user_id, attachments, config)

    async def convert(source, output_path):
        assert source.suffix == ".pdf"
        assert source.read_bytes() == b"%PDF queued upload"
        assert not destination.exists()
        output_path.write_text("# Converted\n", encoding="utf-8")
        return output_path

    monkeypatch.setattr(uploads, "convert_file_to_markdown", convert)
    metadata = await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=MagicMock(), config=config)
    assert [item["filename"] for item in metadata] == ["report.pdf", "report.md"]
    original = destination / metadata[0]["filename"]
    assert (destination / "report.md").read_bytes() == b"# User's notes\n"
    companion = resolve_companion(original)
    assert companion is not None
    assert companion.name == "report_1.md"
    assert companion.read_text(encoding="utf-8") == "# Converted\n"
    assert list((paths.thread_dir(thread_id, user_id=user_id) / ".queued-uploads").iterdir()) == []
    if mounted:
        acquire.assert_not_awaited()
        sandbox.update_file.assert_not_called()
    else:
        acquire.assert_awaited_once()
        assert sandbox.update_file.call_count == 3
        assert {path.name: path.read_bytes() for path in (remote / "uploads").iterdir()} == {
            original.name: b"%PDF queued upload",
            "report.md": b"# User's notes\n",
            companion.name: b"# Converted\n",
        }
        release.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["probe", "copy", "promotion", "lost_ack", "cleanup_unreachable"])
async def test_failed_queued_upload_cleans_remote_copies_before_pooling(tmp_path, monkeypatch, failure):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    remote = tmp_path / "remote"
    sandbox = _remote_upload_sandbox(remote)
    provider.get.return_value = sandbox
    monkeypatch.setattr(uploads, "get_sandbox_provider", lambda: provider)
    config = SimpleNamespace()
    thread_id, user_id = "thread-queue", "user-queue"
    destination = paths.sandbox_uploads_dir(thread_id, user_id=user_id)

    async def acquire(*_args, **_kwargs):
        # Upload-based providers can bootstrap from the host's uploads on acquire.
        assert not destination.exists()
        return "remote"

    provider.acquire_async = AsyncMock(side_effect=acquire)
    attachments = [
        UploadFile(filename="first 'image'.png", file=BytesIO(b"first attachment")),
        UploadFile(filename="second.png", file=BytesIO(b"second attachment")),
    ]
    stage_id, files = await run_input_files.stage_input_files(thread_id, user_id, attachments, config)

    existing = {"older.png": b"earlier upload", "first 'image'.png": b"remote-only file with the same name"}
    remote_uploads = remote / "uploads"
    for filename, content in existing.items():
        (remote_uploads / filename).write_bytes(content)
    if failure == "promotion":
        (remote_uploads / "second.png").mkdir()
    parked = []

    def copy(path, content):
        resolved = remote_uploads / PurePosixPath(path).name
        resolved.write_bytes(content)
        if failure in {"copy", "cleanup_unreachable"} and content == b"second attachment":
            resolved.write_bytes(b"partial copy")
            raise OSError("temporary remote transfer failure")

    execute = sandbox.execute_command.side_effect

    def run_command(command, *, timeout):
        action, *_ = json.loads(shlex.split(command)[-1])
        if action == "probe":
            return "Error: python3 not found" if failure == "probe" else execute(command, timeout=timeout)
        if failure == "cleanup_unreachable":
            raise OSError("remote cleanup transport unavailable")
        output = execute(command, timeout=timeout)
        if action == "promote":
            if failure == "lost_ack":
                assert output.exit_code == 0
                assert (remote_uploads / "first 'image'.png").read_bytes() == b"first attachment"
                assert execute(command, timeout=timeout).exit_code == 0
                return "Error: lost remote promotion acknowledgement"
            if failure == "promotion":
                assert output.exit_code == 1
                assert (remote_uploads / "first 'image'.png").read_bytes() == existing["first 'image'.png"]
        return output

    sandbox.update_file.side_effect = copy
    sandbox.execute_command.side_effect = run_command
    provider.release.side_effect = lambda _sandbox_id: parked.append({path.name: path.read_bytes() for path in remote_uploads.iterdir() if path.is_file()})
    expected_error = {
        "probe": "does not support queued upload publication with Python 3",
        "copy": "temporary remote transfer failure",
        "cleanup_unreachable": "temporary remote transfer failure",
    }.get(failure, "reconciliation was not acknowledged")
    with pytest.raises(OSError, match=expected_error):
        await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=None, config=config)

    assert sandbox.update_file.call_count == (0 if failure == "probe" else 2)
    (pooled_files,) = parked
    if failure == "cleanup_unreachable":
        assert sandbox.execute_command.call_count == 3
        staged = {name: data for name, data in pooled_files.items() if name.startswith(".upload-") and name.endswith(".part")}
        assert sorted(staged.values()) == [b"first attachment", b"partial copy"]
        assert {name: data for name, data in pooled_files.items() if name not in staged} == existing
    else:
        assert pooled_files == existing
    assert list(destination.iterdir()) == []
    stage = paths.thread_dir(thread_id, user_id=user_id) / ".queued-uploads" / stage_id
    assert [(stage / str(index)).read_bytes() for index in range(2)] == [b"first attachment", b"second attachment"]


@pytest.mark.asyncio
async def test_queued_upload_retry_preserves_a_file_that_claimed_its_destination(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr(uploads, "get_sandbox_provider", _mounted_provider)
    config = SimpleNamespace()
    thread_id, user_id = "thread-queue", "user-queue"
    destination = paths.sandbox_uploads_dir(thread_id, user_id=user_id)
    file = UploadFile(filename="chart.png", file=BytesIO(b"queued image"))
    stage_id, files = await run_input_files.stage_input_files(thread_id, user_id, [file], config)

    async def fail_during_preparation(published_paths):
        assert published_paths == [destination / "chart.png"]
        published_paths[0].unlink()
        published_paths[0].write_bytes(b"another upload")
        raise OSError("temporary file preparation failure")

    monkeypatch.setattr(run_input_files, "prepare_published_uploads", fail_during_preparation)

    with pytest.raises(OSError, match="temporary file preparation failure"):
        await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=MagicMock(), config=config)

    original = destination / "chart.png"
    assert original.read_bytes() == b"another upload"
    monkeypatch.setattr(run_input_files, "prepare_published_uploads", upload_ingestion.prepare_published_uploads)

    metadata = await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=MagicMock(), config=config)

    assert metadata[0]["filename"] == "chart_1.png"
    assert original.read_bytes() == b"another upload"
    assert (destination / "chart_1.png").read_bytes() == b"queued image"


def test_upload_and_list_response_models_expose_size_as_int(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "notes.txt").write_bytes(b"hello uploads")

    paths = MagicMock()
    paths.sandbox_uploads_dir.return_value = thread_uploads_dir

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_paths", return_value=paths),
    ):
        result = asyncio.run(call_unwrapped(uploads.list_uploaded_files, "thread-local", request=MagicMock()))

    assert result.count == 1
    assert result.files[0].filename == "notes.txt"
    assert result.files[0].size == len(b"hello uploads")


def test_upload_openapi_schema_exposes_file_size_as_integer():
    upload_schema = uploads.UploadResponse.model_json_schema()
    list_schema = uploads.UploadListResponse.model_json_schema()

    assert upload_schema["$defs"]["UploadedFileInfo"]["properties"]["size"]["type"] == "integer"
    assert list_schema["$defs"]["UploadedFileInfo"]["properties"]["size"]["type"] == "integer"


def test_upload_files_auto_renames_duplicate_form_filenames(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="data.txt", file=BytesIO(b"first")),
                    UploadFile(filename="data.txt", file=BytesIO(b"second")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert [file_info.filename for file_info in result.files] == ["data.txt", "data_1.txt"]
    assert result.files[0].original_filename is None
    assert result.files[1].original_filename == "data.txt"
    assert (thread_uploads_dir / "data.txt").read_bytes() == b"first"
    assert (thread_uploads_dir / "data_1.txt").read_bytes() == b"second"


def test_upload_files_deduplicates_case_variants_across_requests(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    user = User(email="upload-test@example.com")
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.include_router(uploads.router)
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()

    claims = []
    real_claim = uploads.claim_unique_filename

    def capture_claim(name, seen):
        claims.append((name, set(seen)))
        return real_claim(name, seen)

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "claim_unique_filename", side_effect=capture_claim),
        TestClient(app) as client,
    ):
        first = client.post("/api/threads/thread-local/uploads", files={"files": ("Report.txt", b"first")})
        assert first.status_code == 200
        assert first.json()["success"] is True
        assert [entry["filename"] for entry in first.json()["files"]] == ["Report.txt"]

        second = client.post("/api/threads/thread-local/uploads", files={"files": ("report.txt", b"second")})

    assert second.status_code == 200
    assert second.json()["success"] is True
    assert [entry["filename"] for entry in second.json()["files"]] == ["report_1.txt"]
    assert second.json()["files"][0]["original_filename"] == "report.txt"
    assert (thread_uploads_dir / first.json()["files"][0]["filename"]).read_bytes() == b"first"
    assert (thread_uploads_dir / second.json()["files"][0]["filename"]).read_bytes() == b"second"
    assert {path.name for path in thread_uploads_dir.iterdir()} == {"Report.txt", "report_1.txt"}
    # On case-insensitive hosts the link retry can hide a missing disk seed.
    # Observe the real claim inputs so this invariant is checked on every host.
    assert claims == [("Report.txt", set()), ("report.txt", {"Report.txt"})]


def test_upload_files_deduplicates_max_length_filenames_without_failing_the_batch(tmp_path):
    # A 255-byte filename is the longest normalize_filename accepts. Before
    # the byte-budget truncation in claim_unique_filename, deduplicating a
    # duplicate at that length produced a 257-byte name that the write path
    # rejected, failing the whole request with a 500 and rolling back files
    # that had already been written.
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    max_length_name = "a" * 251 + ".txt"

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="innocent.txt", file=BytesIO(b"kept")),
                    UploadFile(filename=max_length_name, file=BytesIO(b"first")),
                    UploadFile(filename=max_length_name, file=BytesIO(b"second")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert len(result.files) == 3
    deduped_name = result.files[2].filename
    assert deduped_name != max_length_name
    assert deduped_name.endswith("_1.txt")
    assert len(deduped_name.encode("utf-8")) <= 255
    assert (thread_uploads_dir / "innocent.txt").read_bytes() == b"kept"
    assert (thread_uploads_dir / max_length_name).read_bytes() == b"first"
    assert (thread_uploads_dir / deduped_name).read_bytes() == b"second"


def test_upload_files_skips_acquire_when_thread_data_is_mounted(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.acquire_async = AsyncMock()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-mounted", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"hello uploads"
    provider.acquire.assert_not_called()
    provider.acquire_async.assert_not_awaited()
    provider.get.assert_not_called()


def test_upload_files_does_not_auto_convert_documents_by_default(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.acquire.return_value = "local"
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=False),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()) as convert_mock,
    ):
        file = UploadFile(filename="report.pdf", file=BytesIO(b"pdf-bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert len(result.files) == 1
    assert result.files[0].filename == "report.pdf"
    assert result.files[0].markdown_file is None
    convert_mock.assert_not_called()
    assert not (thread_uploads_dir / "report.md").exists()


def test_upload_files_syncs_non_local_sandbox_and_marks_markdown_file(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    async def fake_convert(file_path: Path, output_path: Path | None = None) -> Path:
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_text("converted", encoding="utf-8")
        return md_path

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=fake_convert)),
    ):
        file = UploadFile(filename="report.pdf", file=BytesIO(b"pdf-bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert len(result.files) == 1
    file_info = result.files[0]
    assert file_info.filename == "report.pdf"
    assert file_info.markdown_file == "report.md"

    assert (thread_uploads_dir / "report.pdf").read_bytes() == b"pdf-bytes"
    assert (thread_uploads_dir / "report.md").read_text(encoding="utf-8") == "converted"
    assert resolve_companion(thread_uploads_dir / "report.pdf") == thread_uploads_dir / "report.md"

    sandbox.update_file.assert_any_call("/mnt/user-data/uploads/report.pdf", b"pdf-bytes")
    sandbox.update_file.assert_any_call("/mnt/user-data/uploads/report.md", b"converted")


def test_upload_sync_holds_non_releasing_lease_while_active_agent_finishes(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    update_started = threading.Event()
    allow_update = threading.Event()

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()

    def blocking_update(*_args) -> None:
        update_started.set()
        assert allow_update.wait(timeout=10)

    sandbox.update_file.side_effect = blocking_update
    provider.get.return_value = sandbox
    manager = get_sandbox_lease_manager(provider)
    manager.retain(
        "active-agent",
        "aio-1",
        thread_id="thread-aio",
        user_id="user-1",
    )
    results = []
    errors: list[BaseException] = []

    def run_upload() -> None:
        try:
            file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
            results.append(
                asyncio.run(
                    call_unwrapped(
                        uploads.upload_files,
                        "thread-aio",
                        request=MagicMock(),
                        files=[file],
                        config=SimpleNamespace(),
                    )
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    with (
        patch.object(uploads, "get_effective_user_id", return_value="user-1"),
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        upload_thread = threading.Thread(target=run_upload)
        upload_thread.start()
        assert update_started.wait(timeout=10)

        manager.release("active-agent")
        provider.release.assert_not_called()

        allow_update.set()
        upload_thread.join(timeout=2)

    assert not upload_thread.is_alive()
    assert errors == []
    assert len(results) == 1
    assert results[0].success is True
    provider.release.assert_called_once_with("aio-1")
    assert sandbox.release_command_scope.call_count == 2
    request_scope_id = sandbox.release_command_scope.call_args_list[-1].args[0]
    assert request_scope_id.startswith("gateway:upload:")


def test_upload_files_makes_non_local_files_sandbox_writable(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    async def fake_convert(file_path: Path, output_path: Path | None = None) -> Path:
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_text("converted", encoding="utf-8")
        return md_path

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=fake_convert)),
        patch.object(uploads, "_make_file_sandbox_writable") as make_writable,
    ):
        file = UploadFile(filename="report.pdf", file=BytesIO(b"pdf-bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    make_writable.assert_any_call(thread_uploads_dir / "report.pdf")
    make_writable.assert_any_call(thread_uploads_dir / "report.md")


def test_upload_files_removes_the_staged_part_when_the_platform_blocks_an_open_unlink(tmp_path, monkeypatch):
    """A staged ``.part`` that is still open must neither fail the upload nor leak.

    Windows refuses to remove a file that still has an open handle, and the
    conversion path deliberately holds a descriptor on the staged inode across
    the link commit (that descriptor is what keeps conversion reading the bytes
    this request wrote). Reproduce the resulting sharing violation portably by
    pinning the staged name for as long as the descriptor lives: the commit's
    own removal attempt would raise ``PermissionError``, and the deferred one
    after the descriptor is released succeeds.
    """
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    async def fake_convert(file_path: Path, output_path: Path | None = None) -> Path:
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_text("converted", encoding="utf-8")
        return md_path

    pinned: set[str] = set()
    real_unlink = os.unlink
    real_prepare_upload_destination = uploads._prepare_upload_destination
    real_copy_fd_to_path = upload_ingestion._copy_fd_to_path

    def prepare_upload_destination(uploads_dir, display_filename):
        upload_temp = real_prepare_upload_destination(uploads_dir, display_filename)
        pinned.add(str(upload_temp.temp_path))
        return upload_temp

    def copy_fd_to_path(fd: int, dest: Path) -> None:
        try:
            real_copy_fd_to_path(fd, dest)
        finally:
            # The descriptor is gone: the staged inode is removable again.
            pinned.clear()

    def unlink(path, *args, **kwargs):
        if str(path) in pinned:
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(uploads, "_prepare_upload_destination", prepare_upload_destination)
    monkeypatch.setattr(upload_ingestion, "_copy_fd_to_path", copy_fd_to_path)
    monkeypatch.setattr(os, "unlink", unlink)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=fake_convert)),
        patch.object(uploads, "_make_file_sandbox_writable"),
    ):
        file = UploadFile(filename="report.pdf", file=BytesIO(b"pdf-bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert result.files[0].filename == "report.pdf"
    assert result.files[0].markdown_file == "report.md"
    assert (thread_uploads_dir / "report.pdf").read_bytes() == b"pdf-bytes"
    assert (thread_uploads_dir / "report.md").read_text(encoding="utf-8") == "converted"
    assert not list(thread_uploads_dir.glob(f"{uploads.UPLOAD_STAGING_PREFIX}*{uploads.UPLOAD_STAGING_SUFFIX}"))


@pytest.mark.parametrize("filename", ["notes.txt", "report.pdf"])
@pytest.mark.parametrize("simulate_sharing_violation", [False, True])
def test_upload_files_preserves_link_error_and_cleans_staging_after_closing_conversion_fd(tmp_path, monkeypatch, caplog, filename, simulate_sharing_violation):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    conversion_fds: set[int] = set()
    duplicated_fds: list[int] = []
    blocked_unlinks: list[str] = []
    real_dup = upload_ingestion._dup_for_conversion
    real_close = upload_ingestion._close_fd
    real_unlink = os.unlink

    async def dup_for_conversion(fd):
        duplicate = await real_dup(fd)
        conversion_fds.add(duplicate)
        duplicated_fds.append(duplicate)
        return duplicate

    def close_fd(fd):
        real_close(fd)
        conversion_fds.discard(fd)

    def unlink(path, *args, **kwargs):
        # Simulate Windows sharing violations on every platform, while keeping
        # the real conversion descriptor and the production abort path.
        if simulate_sharing_violation and conversion_fds and str(path).endswith(uploads.UPLOAD_STAGING_SUFFIX):
            blocked_unlinks.append(str(path))
            raise PermissionError("conversion descriptor is still open")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(upload_ingestion, "_dup_for_conversion", dup_for_conversion)
    monkeypatch.setattr(upload_ingestion, "_close_fd", close_fd)
    monkeypatch.setattr(os, "unlink", unlink)
    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(os, "link", side_effect=OSError(errno.EIO, "original link failure")),
    ):
        file = UploadFile(filename=filename, file=BytesIO(b"upload bytes"))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-link-error", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == f"Failed to upload {filename}."
    # The logged cause is the link failure, not a later cleanup error.
    assert "original link failure" in caplog.text
    assert not blocked_unlinks
    assert not conversion_fds
    assert len(duplicated_fds) == (1 if filename == "report.pdf" else 0)
    assert list(thread_uploads_dir.iterdir()) == []


def test_upload_files_succeeds_when_published_staging_cleanup_fails(tmp_path, monkeypatch, caplog):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if str(path).endswith(uploads.UPLOAD_STAGING_SUFFIX):
            raise PermissionError("staged cleanup failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=False),
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"published bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-cleanup-error", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"published bytes"
    # The hidden staging name is left for the startup sweep, not reported as a
    # failed upload after the destination has already been published.
    staged_paths = list(thread_uploads_dir.glob(".upload-*.part"))
    assert len(staged_paths) == 1
    assert "Failed to remove staged upload file" in caplog.text


def test_link_staged_preserves_original_error_when_cleanup_fails(tmp_path):
    staged_path = tmp_path / "upload.part"
    staged_path.write_bytes(b"upload bytes")
    original_error = OSError(errno.EIO, "original link failure")
    with (
        patch.object(os, "link", side_effect=original_error),
        patch.object(os, "unlink", side_effect=PermissionError("cleanup failure")) as unlink,
        pytest.raises(OSError) as exc_info,
    ):
        uploads._link_staged_no_overwrite(staged_path, tmp_path, "report.pdf")

    assert exc_info.value is original_error
    unlink.assert_called_once_with(staged_path)
    assert staged_path.read_bytes() == b"upload bytes"
    assert not (tmp_path / "report.pdf").exists()


def test_link_staged_failure_leaves_staged_file_for_caller_when_not_owning(tmp_path):
    staged_path = tmp_path / "upload.part"
    staged_path.write_bytes(b"upload bytes")
    original_error = OSError(errno.EIO, "original link failure")
    with (
        patch.object(os, "link", side_effect=original_error),
        patch.object(uploads, "_remove_staged_file") as remove_mock,
        pytest.raises(OSError) as exc_info,
    ):
        uploads._link_staged_no_overwrite(staged_path, tmp_path, "report.pdf", unlink_staged=False)

    assert exc_info.value is original_error
    remove_mock.assert_not_called()
    assert staged_path.read_bytes() == b"upload bytes"


def test_upload_files_does_not_adjust_permissions_for_local_sandbox(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.needs_upload_permission_adjustment = False
    provider.acquire.return_value = "local"
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_make_file_sandbox_writable") as make_writable,
        patch.object(uploads, "_make_file_sandbox_readable") as make_readable,
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    make_writable.assert_not_called()
    # Readable adjustment is now always applied regardless of sandbox type
    make_readable.assert_called_once()
    called_path = make_readable.call_args[0][0]
    assert called_path.name == "notes.txt"


def test_upload_files_acquires_non_local_sandbox_before_writing(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    def acquire_before_writes(thread_id: str, *, user_id: str | None = None) -> str:
        assert list(thread_uploads_dir.iterdir()) == []
        assert user_id == "owner-upload"
        return "aio-1"

    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(side_effect=acquire_before_writes)

    with (
        patch.object(uploads, "get_effective_user_id", return_value="owner-upload"),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    provider.acquire.assert_not_called()
    provider.acquire_async.assert_awaited_once_with("thread-aio", user_id="owner-upload")
    sandbox.update_file.assert_called_once_with("/mnt/user-data/uploads/notes.txt", b"hello uploads")
    provider.release.assert_called_once_with("aio-1")


def test_upload_files_fails_before_writing_when_non_local_sandbox_unavailable(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(side_effect=RuntimeError("sandbox unavailable"))
    file = ChunkedUpload("notes.txt", [b"hello uploads"])

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        with pytest.raises(RuntimeError, match="sandbox unavailable"):
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert list(thread_uploads_dir.iterdir()) == []
    assert file.read_calls == []
    provider.acquire.assert_not_called()
    provider.get.assert_not_called()
    provider.release.assert_not_called()


def test_upload_files_rejects_too_many_files_before_writing(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=1, max_file_size=10, max_total_size=20)),
    ):
        files = [
            ChunkedUpload("one.txt", [b"one"]),
            ChunkedUpload("two.txt", [b"two"]),
        ]
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=SimpleNamespace()))

    assert exc_info.value.status_code == 413
    assert list(thread_uploads_dir.iterdir()) == []
    assert files[0].read_calls == []
    assert files[1].read_calls == []


def test_upload_files_releases_partial_lease_when_acquired_sandbox_is_missing(tmp_path):
    """open() acquires the sandbox request lease and THEN raises when the
    lease yields no sandbox; setup runs inside the cleanup scope, so the
    partially acquired holder is released."""
    from app.gateway.authz import SandboxRequestLease

    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    lost_lease = SandboxRequestLease(sandbox=None, sandbox_id="aio-1", denied=False, owner_id="gateway:upload:x", provider=provider)
    file = ChunkedUpload("notes.txt", [b"hello uploads"])

    with (
        patch.object(SandboxRequestLease, "release", AsyncMock()) as release,
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "try_acquire_sandbox_for_request", AsyncMock(return_value=lost_lease)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 500
    release.assert_awaited_once()
    assert list(thread_uploads_dir.iterdir()) == []
    assert file.read_calls == []


def test_upload_files_in_flight_upload_is_invisible_to_listings(tmp_path):
    """Before the atomic link commit, only the hidden ``.upload-*.part``
    staging file exists: listings expose no zero-byte or partial final name,
    and no placeholder sits at the destination."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = _mounted_provider()
    real_write = uploads._write_upload_chunk
    write_started = threading.Event()
    release_write = threading.Event()

    def gated_write(upload_temp, chunk) -> None:
        write_started.set()
        assert release_write.wait(timeout=10)
        real_write(upload_temp, chunk)

    results = []

    def run_upload() -> None:
        file = ChunkedUpload("notes.txt", [b"hello"])
        results.append(asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace())))

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_write_upload_chunk", side_effect=gated_write),
    ):
        upload_thread = threading.Thread(target=run_upload)
        upload_thread.start()
        assert write_started.wait(timeout=10)
        # Mid-upload: the final name is absent and listings expose nothing —
        # only the hidden staging part is on disk.
        assert not (thread_uploads_dir / "notes.txt").exists()
        assert uploads.list_files_in_dir(thread_uploads_dir)["files"] == []
        staged = [p.name for p in thread_uploads_dir.iterdir()]
        assert len(staged) == 1 and staged[0].startswith(".upload-") and staged[0].endswith(".part")
        release_write.set()
        upload_thread.join(timeout=15)

    assert not upload_thread.is_alive()
    assert results[0].success is True
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"hello"
    # Commit consumed the staged part; nothing transient remains.
    assert [p.name for p in thread_uploads_dir.iterdir()] == ["notes.txt"]


def test_orphaned_staging_part_is_hidden_from_listings_and_swept(tmp_path):
    """A crashed upload leaves only a hidden ``.upload-*.part`` file: the
    listing never exposes it and, once it is older than the in-flight guard,
    the startup cleanup removes it."""
    thread_uploads_dir = tmp_path / "threads" / "t1" / "user-data" / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    orphan = thread_uploads_dir / ".upload-crashed.part"
    orphan.write_bytes(b"partial")
    stale = time.time() - timedelta(days=2).total_seconds()
    os.utime(orphan, (stale, stale))
    visible = thread_uploads_dir / "kept.txt"
    visible.write_bytes(b"kept")

    listing = uploads.list_files_in_dir(thread_uploads_dir)
    assert [f["filename"] for f in listing["files"]] == ["kept.txt"]
    assert cleanup_stale_upload_staging_files(tmp_path) == 1
    assert not orphan.exists()
    assert visible.read_bytes() == b"kept"


def test_startup_cleanup_reclaims_a_published_staging_alias_immediately(tmp_path):
    """A Gateway that dies after the commit's ``os.link`` but before the staged
    name is removed leaves ``notes.txt`` and its ``.upload-*.part`` alias on one
    inode. The next startup must reclaim the alias at once: left in place, the
    destination fails the multi-link check on its next replacement upload."""
    from deerflow.uploads.manager import validate_upload_destination

    thread_uploads_dir = tmp_path / "threads" / "thread-local" / "user-data" / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    provider = _mounted_provider()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        # The crash: the staged name is never removed after the link publishes the bytes.
        patch.object(uploads, "_remove_staged_file"),
    ):
        file = ChunkedUpload("notes.txt", [b"hello"])
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    names = sorted(p.name for p in thread_uploads_dir.iterdir())
    assert names[-1] == "notes.txt" and len(names) == 2 and names[0].startswith(".upload-") and names[0].endswith(".part")
    if os.name != "nt":
        # ``st_nlink`` is authoritative only where the OS decrements it; Windows
        # keeps a published-then-unlinked upload at 2, so the multi-link rejection
        # is asserted on POSIX and the sweep below covers the Windows path.
        assert os.lstat(thread_uploads_dir / "notes.txt").st_nlink == 2
        with pytest.raises(ValueError, match="multiple links"):
            validate_upload_destination(thread_uploads_dir, "notes.txt")

    assert cleanup_stale_upload_staging_files(tmp_path) == 1

    assert [p.name for p in thread_uploads_dir.iterdir()] == ["notes.txt"]
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"hello"
    assert validate_upload_destination(thread_uploads_dir, "notes.txt") == thread_uploads_dir / "notes.txt"


def test_startup_cleanup_keeps_an_in_flight_upload_on_a_shared_volume(tmp_path):
    """Several Gateway replicas can share one home volume. A replica starting
    while another one is still writing a ``.upload-*.part`` must not sweep it:
    that upload would lose its staged bytes at the atomic link and fail."""
    thread_uploads_dir = tmp_path / "threads" / "thread-local" / "user-data" / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = _mounted_provider()
    real_write = uploads._write_upload_chunk
    write_started = threading.Event()
    release_write = threading.Event()

    def gated_write(upload_temp, chunk) -> None:
        write_started.set()
        assert release_write.wait(timeout=10)
        real_write(upload_temp, chunk)

    results = []

    def run_upload() -> None:
        file = ChunkedUpload("notes.txt", [b"hello"])
        try:
            results.append(asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace())))
        except BaseException as exc:  # noqa: BLE001 - surfaced through the assertions below
            results.append(exc)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_write_upload_chunk", side_effect=gated_write),
    ):
        upload_thread = threading.Thread(target=run_upload)
        upload_thread.start()
        assert write_started.wait(timeout=10)
        staged = [p.name for p in thread_uploads_dir.iterdir()]
        assert len(staged) == 1 and staged[0].startswith(".upload-") and staged[0].endswith(".part")

        # Another replica starts up mid-upload and runs its staging sweep.
        assert cleanup_stale_upload_staging_files(tmp_path) == 0
        assert [p.name for p in thread_uploads_dir.iterdir()] == staged

        release_write.set()
        upload_thread.join(timeout=15)

    assert not upload_thread.is_alive()
    assert not isinstance(results[0], BaseException), results[0]
    assert results[0].success is True
    assert (thread_uploads_dir / "notes.txt").read_bytes() == b"hello"
    assert [p.name for p in thread_uploads_dir.iterdir()] == ["notes.txt"]


def test_upload_files_rejects_oversized_single_file_and_removes_partial_file(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = _mounted_provider()
    file = ChunkedUpload("big.txt", [b"123456"])

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=10, max_file_size=5, max_total_size=20)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 413
    assert not (thread_uploads_dir / "big.txt").exists()
    assert file.read_calls == [8192]
    provider.acquire.assert_not_called()


def test_upload_files_rejects_total_size_over_limit_and_cleans_request_files(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=10, max_file_size=10, max_total_size=5)),
    ):
        files = [
            ChunkedUpload("first.txt", [b"123"]),
            ChunkedUpload("second.txt", [b"456"]),
        ]
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=SimpleNamespace()))

    assert exc_info.value.status_code == 413
    assert not (thread_uploads_dir / "first.txt").exists()
    assert not (thread_uploads_dir / "second.txt").exists()


def _restrict_parent_lock_create(parent: Path, uploads_dir: Path):
    """Make the lock sidecar uncreatable while keeping *uploads_dir* writable."""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or os.getlogin()
        subprocess.run(["icacls", str(parent), "/deny", f"{user}:(WD,AD,WEA,WA)"], check=True, capture_output=True, text=True)
        subprocess.run(["icacls", str(uploads_dir), "/grant", f"{user}:(OI)(CI)F"], check=True, capture_output=True, text=True)

        def restore() -> None:
            subprocess.run(["icacls", str(parent), "/remove:d", user], check=False, capture_output=True, text=True)

        return restore

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses directory write bits")
    parent.chmod(0o555)
    uploads_dir.chmod(0o755)

    def restore() -> None:
        parent.chmod(0o755)

    return restore


def test_rejected_batch_cleans_when_parent_cannot_create_copy_lock(tmp_path):
    """A rejected batch must not leave files if rollback cannot open the copy lock.

    The lock sidecar lives beside ``uploads/``. A writable upload directory on a
    parent that cannot create that sidecar used to publish ``first.txt``, return
    413, then skip cleanup when opening the lock failed.
    """
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    restore = _restrict_parent_lock_create(tmp_path, thread_uploads_dir)
    try:
        probe = thread_uploads_dir / "writable.txt"
        probe.write_bytes(b"ok")
        probe.unlink()
        lock_path = tmp_path / ".upload-copy.lock"
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            pass
        else:
            os.close(fd)
            lock_path.unlink(missing_ok=True)
            pytest.skip("parent still allows creating the upload copy lock")

        with (
            patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
            patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
            patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=10, max_file_size=10, max_total_size=5)),
        ):
            files = [
                ChunkedUpload("first.txt", [b"123"]),
                ChunkedUpload("second.txt", [b"456"]),
            ]
            with pytest.raises(HTTPException) as rejected:
                asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=SimpleNamespace()))

        assert rejected.value.status_code == 500
        assert rejected.value.detail == "Failed to prepare upload storage."
        assert not (thread_uploads_dir / "first.txt").exists()
        assert not (thread_uploads_dir / "second.txt").exists()
    finally:
        restore()


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot unlink the open copy-lock sidecar")
def test_rejected_batch_reuses_copy_lock_opened_before_publication(tmp_path):
    """Rollback must keep using the lock descriptor opened before publication.

    After the first file is visible, the sidecar is removed and the parent is
    made unable to recreate it. Cleanup still has to reclaim the rejected
    batch through the retained descriptor.
    """
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    lock_path = tmp_path / ".upload-copy.lock"
    restore_holder: dict[str, object] = {"restore": lambda: None}

    class SecondFile(ChunkedUpload):
        async def read(self, size):
            if lock_path.exists():
                lock_path.unlink()
            restore_holder["restore"] = _restrict_parent_lock_create(tmp_path, thread_uploads_dir)
            return await super().read(size)

    try:
        with (
            patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
            patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
            patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=10, max_file_size=10, max_total_size=5)),
        ):
            files = [
                ChunkedUpload("first.txt", [b"123"]),
                SecondFile("second.txt", [b"456"]),
            ]
            with pytest.raises(HTTPException) as rejected:
                asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=SimpleNamespace()))

        assert rejected.value.status_code == 413
        assert not (thread_uploads_dir / "first.txt").exists()
        assert not (thread_uploads_dir / "second.txt").exists()
    finally:
        restore = restore_holder["restore"]
        if callable(restore):
            restore()


@pytest.mark.parametrize("filename", ["report.txt", "report.pdf"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["over-limit", "cancelled"])
def test_rejected_batch_keeps_later_same_name_upload(tmp_path, filename, cancelled):
    """A rejected batch must not delete a later upload that reused the name.

    The first request publishes ``filename``, then pauses before the last part.
    Another request deletes that name and uploads a replacement. Rolling the
    first request back must keep the replacement, including a converted
    Markdown companion.
    """
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    config = SimpleNamespace(uploads={"max_total_size": 5, "auto_convert_documents": True})

    async def convert(source, output_path):
        output_path.write_bytes(source.read_bytes())
        return output_path

    async def upload(*files):
        return await call_unwrapped(uploads.upload_files, "thread-a", request=MagicMock(), files=list(files), config=config)

    class LastPart(ChunkedUpload):
        async def read(self, size):
            await call_unwrapped(uploads.delete_uploaded_file, "thread-a", filename, request=MagicMock())
            if filename.endswith(".pdf"):
                await call_unwrapped(uploads.delete_uploaded_file, "thread-a", "report.md", request=MagicMock())
            other = await upload(ChunkedUpload(filename, [b"new"]))
            assert other.success and other.files[0].filename == filename
            if cancelled:
                raise asyncio.CancelledError
            return await super().read(size)

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "convert_file_to_markdown", side_effect=convert),
    ):
        with pytest.raises(asyncio.CancelledError if cancelled else HTTPException) as rejected:
            asyncio.run(upload(ChunkedUpload(filename, [b"old"]), ChunkedUpload("own.txt", [b"1"]), LastPart("last.txt", [b"23"])))

    if not cancelled:
        assert rejected.value.status_code == 413
    assert not (thread_uploads_dir / "own.txt").exists()
    assert not (thread_uploads_dir / "last.txt").exists()
    assert (thread_uploads_dir / filename).read_bytes() == b"new"
    if filename.endswith(".pdf"):
        assert (thread_uploads_dir / "report.md").read_bytes() == b"new"
        assert resolve_companion(thread_uploads_dir / filename) == thread_uploads_dir / "report.md"


def test_cleanup_uploaded_paths_skips_replaced_file(tmp_path):
    owned = tmp_path / "report.txt"
    owned.write_bytes(b"old")
    published = {owned: owned.lstat()}
    owned.unlink()
    owned.write_bytes(b"new")

    uploads._cleanup_uploaded_paths(published)

    assert owned.read_bytes() == b"new"


def test_upload_files_does_not_sync_non_local_sandbox_when_total_size_exceeds_limit(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_effective_user_id", return_value="owner-upload"),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_get_upload_limits", return_value=uploads.UploadLimits(max_files=10, max_file_size=10, max_total_size=5)),
    ):
        files = [
            ChunkedUpload("first.txt", [b"123"]),
            ChunkedUpload("second.txt", [b"456"]),
        ]
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=files, config=SimpleNamespace()))

    assert exc_info.value.status_code == 413
    provider.acquire.assert_not_called()
    provider.acquire_async.assert_awaited_once_with("thread-aio", user_id="owner-upload")
    assert all(call.args == ("aio-1",) for call in provider.get.call_args_list)
    sandbox.release_command_scope.assert_called_once()
    assert get_sandbox_lease_manager(provider).binding_for(sandbox.release_command_scope.call_args.args[0]) is None
    provider.release.assert_called_once_with("aio-1")
    sandbox.update_file.assert_not_called()
    assert not (thread_uploads_dir / "first.txt").exists()
    assert not (thread_uploads_dir / "second.txt").exists()


def test_upload_files_does_not_sync_non_local_sandbox_when_conversion_fails(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire.side_effect = AssertionError("upload route should use acquire_async")
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_effective_user_id", return_value="owner-upload"),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=RuntimeError("conversion failed"))),
    ):
        file = UploadFile(filename="report.pdf", file=BytesIO(b"pdf-bytes"))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 500
    provider.acquire.assert_not_called()
    provider.acquire_async.assert_awaited_once_with("thread-aio", user_id="owner-upload")
    assert all(call.args == ("aio-1",) for call in provider.get.call_args_list)
    sandbox.release_command_scope.assert_called_once()
    assert get_sandbox_lease_manager(provider).binding_for(sandbox.release_command_scope.call_args.args[0]) is None
    provider.release.assert_called_once_with("aio-1")
    sandbox.update_file.assert_not_called()
    assert not (thread_uploads_dir / "report.pdf").exists()


@pytest.mark.parametrize("failure", ["lookup", "sync"])
def test_upload_files_releases_non_local_sandbox_when_sync_fails(tmp_path, failure):
    provider = MagicMock()
    provider.uses_thread_data_mounts = False
    provider.acquire_async = AsyncMock(return_value="aio-1")
    sandbox = provider.get.return_value
    if failure == "lookup":
        provider.get.return_value = None
    else:
        sandbox.update_file.side_effect = RuntimeError("sync failed")
    file = ChunkedUpload("notes.txt", [b"hello uploads"])

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        with pytest.raises(HTTPException if failure == "lookup" else RuntimeError):
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    provider.release.assert_called_once_with("aio-1")
    if failure == "lookup":
        assert file.read_calls == []
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("run_finishes_during_sync", [False, True])
def test_upload_files_keeps_active_run_sandbox_until_last_holder_finishes(tmp_path, run_finishes_during_sync):
    from deerflow.sandbox.lease import discard_sandbox_lease_manager, get_sandbox_lease_manager

    async def go():
        provider = MagicMock()
        provider.uses_thread_data_mounts = False
        provider.acquire_async = AsyncMock(return_value="aio-1")
        sandbox = provider.get.return_value
        manager = get_sandbox_lease_manager(provider)
        await manager.acquire_async("active-run", "thread-aio", user_id="owner-upload")

        def sync_file(path, content):
            assert path == "/mnt/user-data/uploads/notes.txt"
            assert content == b"hello uploads"
            if run_finishes_during_sync:
                manager.release("active-run")
            provider.release.assert_not_called()

        sandbox.update_file.side_effect = sync_file
        try:
            with (
                patch.object(uploads, "get_effective_user_id", return_value="owner-upload"),
                patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
                patch.object(uploads, "get_sandbox_provider", return_value=provider),
            ):
                file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
                result = await call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace())

            assert result.success
            if not run_finishes_during_sync:
                provider.release.assert_not_called()
                assert manager.binding_for("active-run") == "aio-1"
                await manager.release_async("active-run")
            provider.release.assert_called_once_with("aio-1")
        finally:
            await manager.release_async("active-run")
            discard_sandbox_lease_manager(provider)

    asyncio.run(go())


def test_make_file_sandbox_writable_adds_write_bits_for_regular_files(tmp_path):
    file_path = tmp_path / "report.pdf"
    file_path.write_bytes(b"pdf-bytes")
    os_chmod_mode = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
    file_path.chmod(os_chmod_mode)

    uploads._make_file_sandbox_writable(file_path)

    updated_mode = stat.S_IMODE(file_path.stat().st_mode)
    assert updated_mode & stat.S_IWUSR
    assert updated_mode & stat.S_IWGRP
    assert updated_mode & stat.S_IWOTH


def test_make_file_sandbox_writable_skips_symlinks(tmp_path):
    file_path = tmp_path / "target-link.txt"
    file_path.write_text("hello", encoding="utf-8")
    symlink_stat = MagicMock(st_mode=stat.S_IFLNK)

    with (
        patch.object(uploads.os, "lstat", return_value=symlink_stat),
        patch.object(uploads.os, "chmod") as chmod,
    ):
        uploads._make_file_sandbox_writable(file_path)

    chmod.assert_not_called()


def test_make_file_sandbox_readable_adds_read_bits_for_regular_files(tmp_path):
    file_path = tmp_path / "data.csv"
    file_path.write_bytes(b"csv-data")
    # Simulate the 0o600 permissions set by open_upload_file_no_symlink
    file_path.chmod(0o600)

    uploads._make_file_sandbox_readable(file_path)

    updated_mode = stat.S_IMODE(file_path.stat().st_mode)
    assert updated_mode & stat.S_IRUSR
    assert updated_mode & stat.S_IRGRP
    assert updated_mode & stat.S_IROTH


def test_make_file_sandbox_readable_skips_symlinks(tmp_path):
    file_path = tmp_path / "target-link.txt"
    file_path.write_text("hello", encoding="utf-8")
    symlink_stat = MagicMock(st_mode=stat.S_IFLNK)

    with (
        patch.object(uploads.os, "lstat", return_value=symlink_stat),
        patch.object(uploads.os, "chmod") as chmod,
    ):
        uploads._make_file_sandbox_readable(file_path)

    chmod.assert_not_called()


def test_upload_files_adjusts_read_permissions_for_mounted_non_local_sandbox(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    # AIO sandbox with LocalContainerBackend: uses_thread_data_mounts=True
    # but needs_upload_permission_adjustment=True (default)
    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.needs_upload_permission_adjustment = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_make_file_sandbox_readable") as make_readable,
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-aio", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    make_readable.assert_called_once()
    called_path = make_readable.call_args[0][0]
    assert called_path.name == "notes.txt"


@pytest.mark.parametrize("filename", [".upload-notes.part", ".upload-.part", "folder/.upload-notes.part"])
@pytest.mark.parametrize("batch", ["single", "reserved_first", "reserved_last"])
def test_upload_files_rejects_reserved_names_before_starting_batch(tmp_path, filename, batch):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    existing = thread_uploads_dir / "existing.txt"
    existing.write_bytes(b"existing document")
    app = make_authed_test_app()
    app.include_router(uploads.router)
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()

    reserved = ("files", (filename, b"reserved document"))
    normal = ("files", ("normal.txt", b"normal document"))
    files = [reserved] if batch == "single" else [reserved, normal] if batch == "reserved_first" else [normal, reserved]
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir) as ensure_dir,
        patch.object(uploads, "get_sandbox_provider") as get_provider,
        TestClient(app) as client,
    ):
        response = client.post("/api/threads/thread-local/uploads", files=files)

    assert response.status_code == 400
    assert "reserved upload staging" in response.json()["detail"]
    assert "Rename" in response.json()["detail"]
    ensure_dir.assert_not_called()
    get_provider.assert_not_called()
    assert [path.name for path in thread_uploads_dir.iterdir()] == ["existing.txt"]
    assert existing.read_bytes() == b"existing document"


@pytest.mark.parametrize("filename", [r"folder\.upload-notes.part", r"C:\users\.upload-notes.part"])
@pytest.mark.parametrize("batch", ["single", "reserved_first", "reserved_last"])
def test_upload_files_rejects_windows_reserved_names_with_posix_basename_rules(tmp_path, monkeypatch, filename, batch):
    # Emulate Linux basename parsing only for the multipart filename; keep
    # native filesystem paths for ingestion and the test fixtures.
    monkeypatch.setattr(uploads, "Path", lambda value: PurePosixPath(value) if value == filename else Path(value))
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    existing = thread_uploads_dir / "existing.txt"
    existing.write_bytes(b"existing document")
    reserved = ChunkedUpload(filename, [b"reserved document"])
    normal = ChunkedUpload("normal.txt", [b"normal document"])
    files = [reserved] if batch == "single" else [reserved, normal] if batch == "reserved_first" else [normal, reserved]

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir) as ensure_dir,
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()) as get_provider,
        pytest.raises(HTTPException) as exc_info,
    ):
        asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=SimpleNamespace()))

    assert exc_info.value.status_code == 400
    assert "reserved upload staging" in exc_info.value.detail
    assert "Rename" in exc_info.value.detail
    ensure_dir.assert_not_called()
    get_provider.assert_not_called()
    assert all(file.read_calls == [] for file in files)
    assert [path.name for path in thread_uploads_dir.iterdir()] == ["existing.txt"]
    assert existing.read_bytes() == b"existing document"


@pytest.mark.parametrize("filename", [".upload-notes.txt", "notes.part", ".env"])
def test_upload_files_accepts_names_near_reserved_pattern(tmp_path, filename):
    app = make_authed_test_app()
    app.include_router(uploads.router)
    app.dependency_overrides[get_config] = lambda: SimpleNamespace()
    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=tmp_path),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        TestClient(app) as client,
    ):
        response = client.post("/api/threads/thread-local/uploads", files={"files": (filename, b"user document")})

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert [entry["filename"] for entry in response.json()["files"]] == [filename]
    assert (tmp_path / filename).read_bytes() == b"user document"


def test_upload_files_rejects_dotdot_and_dot_filenames(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.acquire.return_value = "local"
    sandbox = MagicMock()
    provider.get.return_value = sandbox

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        # These filenames must be rejected outright
        for bad_name in ["..", "."]:
            file = UploadFile(filename=bad_name, file=BytesIO(b"data"))
            result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))
            # Nothing was stored, so the batch must not report success: the
            # #7122 frontend gate keys on it, and a silent success let a chat
            # send proceed without the attachment (#7160).
            assert result.success is False
            assert result.files == [], f"Expected no files for unsafe filename {bad_name!r}"
            assert result.skipped_files == [bad_name]

        # Path-traversal prefixes are stripped to the basename and accepted safely
        file = UploadFile(filename="../etc/passwd", file=BytesIO(b"data"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))
        assert result.success is True
        assert len(result.files) == 1
        assert result.files[0].filename == "passwd"

    # Only the safely normalised file should exist
    assert [f.name for f in thread_uploads_dir.iterdir()] == ["passwd"]


def test_upload_files_skips_nul_filename_without_rolling_back_valid_file(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir()
    provider = _mounted_provider()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="valid.txt", file=BytesIO(b"kept")),
                    UploadFile(filename="report\x00.pdf", file=BytesIO(b"invalid")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert [file.filename for file in result.files] == ["valid.txt"]
    assert (thread_uploads_dir / "valid.txt").read_bytes() == b"kept"


def test_upload_files_rejects_preexisting_symlink_destination(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("protected", encoding="utf-8")
    _symlink_to_or_skip(thread_uploads_dir / "victim.txt", outside_file)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="victim.txt", file=BytesIO(b"attacker upload"))
        result = asyncio.run(uploads.upload_files("thread-local", files=[file]))

    assert result.success is False
    assert result.files == []
    assert result.skipped_files == ["victim.txt"]
    assert "skipped 1 unsafe file" in result.message
    assert outside_file.read_text(encoding="utf-8") == "protected"
    assert (thread_uploads_dir / "victim.txt").is_symlink()


def test_upload_files_rejects_dangling_symlink_destination(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    missing_target = tmp_path / "missing-target.txt"
    _symlink_to_or_skip(thread_uploads_dir / "victim.txt", missing_target)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="victim.txt", file=BytesIO(b"attacker upload"))
        result = asyncio.run(uploads.upload_files("thread-local", files=[file]))

    assert result.success is False
    assert result.files == []
    assert result.skipped_files == ["victim.txt"]
    assert not missing_target.exists()
    assert (thread_uploads_dir / "victim.txt").is_symlink()


def test_upload_files_never_writes_through_a_hardlinked_destination(tmp_path):
    """A same-named upload against a hardlinked destination is DIVERTED, not
    written through: the hardlink appears in the seeded listing like any
    regular file, so the upload claims ``victim_1.txt`` and the hardlinked
    victim (and its outside source) keep their bytes. Unlike a symlink — an
    un-listed unsafe name the destination validator still rejects — a
    hardlink is indistinguishable from a legitimate existing file, and the
    unique-name mechanism makes writing through it structurally impossible."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("protected", encoding="utf-8")
    os.link(outside_file, thread_uploads_dir / "victim.txt")

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="victim.txt", file=BytesIO(b"attacker upload"))
        result = asyncio.run(uploads.upload_files("thread-local", files=[file]))

    assert result.success is True
    assert [file_info.filename for file_info in result.files] == ["victim_1.txt"]
    assert outside_file.read_text(encoding="utf-8") == "protected"
    assert (thread_uploads_dir / "victim.txt").read_text(encoding="utf-8") == "protected"
    assert (thread_uploads_dir / "victim_1.txt").read_bytes() == b"attacker upload"


def test_upload_files_unique_names_a_same_name_reupload(tmp_path):
    """A same-name re-upload never replaces the existing file: the ingestion
    service seeds claimed names from the thread's current uploads and
    reserves destinations atomically, so the re-upload lands as
    ``notes_1.txt`` with the original bytes intact. (In-place update is the
    artifacts PUT endpoint's job, never the uploads endpoint's.)"""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    existing_file = thread_uploads_dir / "notes.txt"
    existing_file.write_bytes(b"old upload")
    assert existing_file.stat().st_nlink == 1

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"new upload"))
        result = asyncio.run(uploads.upload_files("thread-local", files=[file]))

    assert result.success is True
    assert [file_info.filename for file_info in result.files] == ["notes_1.txt"]
    assert result.files[0].original_filename == "notes.txt"
    assert existing_file.read_bytes() == b"old upload"
    assert existing_file.stat().st_nlink == 1
    assert (thread_uploads_dir / "notes_1.txt").read_bytes() == b"new upload"


def test_upload_files_oversized_replacement_preserves_existing_regular_file(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    existing_file = thread_uploads_dir / "a.txt"
    existing_file.write_bytes(b"original bytes")

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
    ):
        file = ChunkedUpload("a.txt", [b"tiny", b"x" * 8])

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                call_unwrapped(
                    uploads.upload_files,
                    "thread-local",
                    request=MagicMock(),
                    files=[file],
                    config=SimpleNamespace(uploads={"max_file_size": 10}),
                )
            )

    assert exc_info.value.status_code == 413
    assert existing_file.read_bytes() == b"original bytes"
    assert [path.name for path in thread_uploads_dir.iterdir()] == ["a.txt"]


def test_upload_files_converts_the_bytes_it_wrote_not_the_committed_name(tmp_path):
    """A sandbox swapping the landed upload must not redirect conversion at a host file."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    host_file = tmp_path / "host-secret.pdf"
    host_file.write_bytes(b"HOST SECRET")

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    async def racing_convert(file_path: Path, output_path: Path | None = None) -> Path:
        # The sandbox wins the race: the committed name now points outside uploads.
        landed = thread_uploads_dir / "report.pdf"
        if landed.exists() and not landed.is_symlink():
            landed.unlink()
            _symlink_to_or_skip(landed, host_file)
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_bytes(b"CONVERTED:" + file_path.read_bytes())
        return md_path

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=racing_convert)),
    ):
        file = ChunkedUpload("report.pdf", [b"pdf-bytes"])
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-race", request=MagicMock(), files=[file], config=SimpleNamespace()))

    companion = thread_uploads_dir / result.files[0].markdown_file
    assert companion.read_bytes() == b"CONVERTED:pdf-bytes"
    assert b"HOST SECRET" not in companion.read_bytes()


def test_upload_files_conversion_source_survives_a_swap_before_it_is_read(tmp_path):
    """The swap lands after the upload commits and before conversion reads it."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    host_file = tmp_path / "host-secret.pdf"
    host_file.write_bytes(b"HOST SECRET")

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    real_mkdtemp = upload_ingestion.tempfile.mkdtemp

    def swap_then_mkdtemp(*args, **kwargs):
        # Runs between the link-commit and the read of the staged bytes.
        landed = thread_uploads_dir / "report.pdf"
        if landed.exists() and not landed.is_symlink():
            landed.unlink()
            _symlink_to_or_skip(landed, host_file)
        return real_mkdtemp(*args, **kwargs)

    async def fake_convert(file_path: Path, output_path: Path | None = None) -> Path:
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_bytes(b"CONVERTED:" + file_path.read_bytes())
        return md_path

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=fake_convert)),
        patch.object(upload_ingestion.tempfile, "mkdtemp", side_effect=swap_then_mkdtemp),
    ):
        file = ChunkedUpload("report.pdf", [b"pdf-bytes"])
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-race2", request=MagicMock(), files=[file], config=SimpleNamespace()))

    companion = thread_uploads_dir / result.files[0].markdown_file
    assert companion.read_bytes() == b"CONVERTED:pdf-bytes"
    assert b"HOST SECRET" not in companion.read_bytes()


def test_upload_files_closes_conversion_descriptor_when_private_dir_fails(tmp_path):
    """A failed temp-dir creation must not strand the duplicated descriptor."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    duplicated: list[int] = []
    closed: list[int] = []
    real_dup, real_close = os.dup, os.close

    def tracking_dup(fd: int) -> int:
        new_fd = real_dup(fd)
        duplicated.append(new_fd)
        return new_fd

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()),
        patch.object(upload_ingestion.os, "dup", side_effect=tracking_dup),
        patch.object(upload_ingestion.os, "close", side_effect=tracking_close),
        patch.object(upload_ingestion.tempfile, "mkdtemp", side_effect=OSError("No space left on device")),
    ):
        file = ChunkedUpload("report.pdf", [b"pdf-bytes"])
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-fd", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 500
    assert len(duplicated) == 1
    assert duplicated[0] in closed


def test_upload_files_keeps_os_error_text_out_of_500(tmp_path, caplog):
    """A staging OSError names its host path, so it stays in the server log."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    staged_path = thread_uploads_dir / ".upload-abc123.part"
    disk_full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(staged_path))

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_prepare_upload_destination", side_effect=disk_full),
    ):
        file = ChunkedUpload("report.txt", [b"bytes"])
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to upload report.txt."
    assert str(staged_path) in caplog.text


def test_upload_files_closes_conversion_descriptor_when_ingestion_is_cancelled(tmp_path):
    """Cancelling mid-duplication must not strand the descriptor the worker still produces."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    started = threading.Event()
    release = threading.Event()
    duplicated: list[int] = []
    closed: list[int] = []
    real_dup, real_close = os.dup, os.close

    def slow_dup(fd: int) -> int:
        # Allocate first, then stall: the descriptor exists while the caller
        # is cancelled, which is exactly what must not be abandoned.
        new_fd = real_dup(fd)
        duplicated.append(new_fd)
        started.set()
        release.wait(5)
        return new_fd

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    async def scenario() -> None:
        service = upload_ingestion.ThreadUploadIngestionService(request=None, thread_id="thread-cancel", user_id="u", app_config=SimpleNamespace())
        await service.open()

        async def chunks():
            yield b"pdf-bytes"

        task = asyncio.create_task(service.ingest_chunks(chunks(), display_name="report.pdf"))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The worker cannot be interrupted; it finishes after the cancellation.
        release.set()
        for _ in range(100):
            if duplicated and duplicated[0] in closed:
                break
            await asyncio.sleep(0.05)
        await service.aclose()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()),
        patch.object(upload_ingestion.os, "dup", side_effect=slow_dup),
        patch.object(upload_ingestion.os, "close", side_effect=tracking_close),
    ):
        asyncio.run(scenario())

    assert len(duplicated) == 1, "the duplication worker must have run"
    assert duplicated[0] in closed, "the abandoned descriptor was never closed"


def test_upload_files_closes_conversion_descriptor_when_cancelled_during_commit(tmp_path):
    """Cancellation after the descriptor is owned must still close it."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    started = threading.Event()
    release = threading.Event()
    duplicated: list[int] = []
    closed: list[int] = []
    real_dup, real_close = os.dup, os.close
    real_commit = uploads._commit_upload_temp_no_overwrite

    def tracking_dup(fd: int) -> int:
        new_fd = real_dup(fd)
        duplicated.append(new_fd)
        return new_fd

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def slow_commit(*args, **kwargs):
        started.set()
        release.wait(5)
        return real_commit(*args, **kwargs)

    async def scenario() -> None:
        service = upload_ingestion.ThreadUploadIngestionService(request=None, thread_id="thread-cancel-commit", user_id="u", app_config=SimpleNamespace())
        await service.open()

        async def chunks():
            yield b"pdf-bytes"

        task = asyncio.create_task(service.ingest_chunks(chunks(), display_name="report.pdf"))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        # An admitted commit is drained, so cancellation waits for its worker.
        done, _ = await asyncio.wait({task}, timeout=0.05)
        assert not done
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(100):
            if duplicated and duplicated[0] in closed:
                break
            await asyncio.sleep(0.05)
        await service.aclose()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()),
        patch.object(uploads, "_commit_upload_temp_no_overwrite", side_effect=slow_commit),
        patch.object(upload_ingestion.os, "dup", side_effect=tracking_dup),
        patch.object(upload_ingestion.os, "close", side_effect=tracking_close),
    ):
        asyncio.run(scenario())

    assert len(duplicated) == 1
    assert duplicated[0] in closed, "the owned descriptor was not closed on cancellation"


def test_upload_files_closes_conversion_descriptor_when_cancelled_while_copy_is_queued(tmp_path):
    """A copy job cancelled before its worker starts must not strand the descriptor."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True

    duplicated: list[int] = []
    closed: list[int] = []
    real_dup, real_close = os.dup, os.close
    real_run_file_io = upload_ingestion.run_file_io
    state: dict[str, object] = {}

    def tracking_dup(fd: int) -> int:
        new_fd = real_dup(fd)
        duplicated.append(new_fd)
        return new_fd

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    async def queueing_run_file_io(func, *args, **kwargs):
        if func is not upload_ingestion._copy_fd_to_path:
            return await real_run_file_io(func, *args, **kwargs)
        # The pool is busy: the job is queued, not running.
        state["queued"].set()
        await state["release"].wait()
        # Only a job that was never cancelled reaches its worker.
        return func(*args, **kwargs)

    async def scenario() -> None:
        state["queued"] = asyncio.Event()
        state["release"] = asyncio.Event()
        service = upload_ingestion.ThreadUploadIngestionService(request=None, thread_id="thread-cancel-copy", user_id="u", app_config=SimpleNamespace())
        await service.open()

        async def chunks():
            yield b"pdf-bytes"

        task = asyncio.create_task(service.ingest_chunks(chunks(), display_name="report.pdf"))
        await asyncio.wait_for(state["queued"].wait(), 5)
        task.cancel()
        state["release"].set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(100):
            if duplicated and duplicated[0] in closed:
                break
            await asyncio.sleep(0.05)
        await service.aclose()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()),
        patch.object(upload_ingestion, "run_file_io", side_effect=queueing_run_file_io),
        patch.object(upload_ingestion.os, "dup", side_effect=tracking_dup),
        patch.object(upload_ingestion.os, "close", side_effect=tracking_close),
    ):
        asyncio.run(scenario())

    assert len(duplicated) == 1
    assert duplicated[0] in closed, "the descriptor handed to the queued copy was never closed"


def test_delete_uploaded_file_keeps_the_converted_markdown(tmp_path):
    """The .md next to a document may belong to another document, or to the user."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "report.docx").write_bytes(b"docx-bytes")
    (thread_uploads_dir / "report.md").write_text("converted from the docx", encoding="utf-8")
    (thread_uploads_dir / "report.pdf").write_bytes(b"pdf-bytes")
    (thread_uploads_dir / "report_1.md").write_text("converted from the pdf", encoding="utf-8")

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir):
        result = asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-aio", "report.pdf", request=MagicMock()))

    assert result == {"success": True, "message": "Deleted report.pdf"}
    assert not (thread_uploads_dir / "report.pdf").exists()
    # report.md belongs to report.docx; deleting report.pdf used to remove it.
    assert (thread_uploads_dir / "report.md").read_text(encoding="utf-8") == "converted from the docx"
    assert (thread_uploads_dir / "report_1.md").read_text(encoding="utf-8") == "converted from the pdf"


def test_delete_uploaded_file_drops_the_sandbox_copy(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "report.pdf").write_bytes(b"pdf-bytes")
    provider = MagicMock(uses_thread_data_mounts=False)

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir), patch.object(uploads, "get_sandbox_provider", return_value=provider):
        result = asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-remote", "report.pdf", request=MagicMock()))

    assert result == {"success": True, "message": "Deleted report.pdf"}
    provider.delete_thread_upload.assert_called_once()
    assert provider.delete_thread_upload.call_args.args[:2] == ("thread-remote", "report.pdf")


@pytest.mark.skipif(os.name == "nt", reason="Observes POSIX advisory lock acquisition")
@pytest.mark.asyncio
async def test_delete_uploaded_file_preserves_a_concurrent_same_name_replacement(tmp_path, monkeypatch):
    import fcntl

    host = tmp_path / "host" / "uploads"
    host.mkdir(parents=True)
    (host / "report.txt").write_bytes(b"previous")
    remote = tmp_path / "remote"
    sandbox = _remote_upload_sandbox(remote)
    remote_file = remote / "uploads" / "report.txt"
    remote_file.write_bytes(b"previous")
    delete_started = threading.Event()
    replacement_sync_reached = threading.Event()
    allow_remote_delete = threading.Event()
    provider = MagicMock(uses_thread_data_mounts=False)
    remote_operations = []

    def drop_remote_copy(thread_id, filename, *, user_id):
        delete_started.set()
        assert allow_remote_delete.wait(5), "test did not release remote deletion"
        (remote_file.parent / filename).unlink()
        remote_operations.append("delete")

    def sync_remote_copy(path, content):
        remote_file.write_bytes(content)
        remote_operations.append("sync")
        replacement_sync_reached.set()

    # A replacement either reaches the lock, or writes immediately if the
    # lock is missing. Both outcomes let the test release the paused delete.
    flock = fcntl.flock

    def observe_flock(fd, operation):
        if operation == fcntl.LOCK_EX and delete_started.is_set():
            replacement_sync_reached.set()
        return flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observe_flock)
    provider.delete_thread_upload.side_effect = drop_remote_copy
    sandbox.update_file.side_effect = sync_remote_copy
    monkeypatch.setattr(uploads, "get_uploads_dir", lambda *args, **kwargs: host)
    monkeypatch.setattr(uploads, "ensure_uploads_dir", lambda *args, **kwargs: host)
    monkeypatch.setattr(uploads, "get_sandbox_provider", lambda: provider)
    lease = SimpleNamespace(sandbox=sandbox, denied=False, release=AsyncMock())
    monkeypatch.setattr(uploads, "try_acquire_sandbox_for_request", AsyncMock(return_value=lease))

    delete = asyncio.create_task(call_unwrapped(uploads.delete_uploaded_file, "thread-remote", "report.txt", request=MagicMock()))
    replacement = None
    try:
        assert await asyncio.to_thread(delete_started.wait, 5)
        file = UploadFile(filename="report.txt", file=BytesIO(b"replacement"))
        replacement = asyncio.create_task(call_unwrapped(uploads.upload_files, "thread-remote", request=MagicMock(), files=[file], config=SimpleNamespace()))
        assert await asyncio.to_thread(replacement_sync_reached.wait, 5)
    finally:
        allow_remote_delete.set()
        result = await delete
        if replacement is not None:
            uploaded = await replacement

    assert result["success"]
    assert [file.filename for file in uploaded.files] == ["report.txt"]
    assert (host / "report.txt").read_bytes() == b"replacement"
    assert remote_operations == ["delete", "sync"]
    assert remote_file.read_bytes() == b"replacement"


def test_delete_uploaded_file_leaves_mounted_sandboxes_alone(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "report.pdf").write_bytes(b"pdf-bytes")
    provider = MagicMock(uses_thread_data_mounts=True)

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir), patch.object(uploads, "get_sandbox_provider", return_value=provider):
        asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-mounted", "report.pdf", request=MagicMock()))

    provider.delete_thread_upload.assert_not_called()


def test_delete_uploaded_file_forwards_the_stored_name_on_a_case_insensitive_filesystem(tmp_path, monkeypatch):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "Report.txt").write_bytes(b"report")
    real_lstat = Path.lstat

    def case_insensitive_lstat(self, *args, **kwargs):
        # The request spelling resolves to the stored entry, as on macOS or Windows.
        if self.name == "report.txt":
            self = self.with_name("Report.txt")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", case_insensitive_lstat)
    provider = MagicMock(uses_thread_data_mounts=False)

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir), patch.object(uploads, "get_sandbox_provider", return_value=provider):
        result = asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-remote", "report.txt", request=MagicMock()))

    assert result == {"success": True, "message": "Deleted Report.txt"}
    assert not (thread_uploads_dir / "Report.txt").exists()
    # The case-sensitive remote copy is removed under its published name.
    assert provider.delete_thread_upload.call_args.args[:2] == ("thread-remote", "Report.txt")


def test_stored_upload_name_matches_when_dir_entries_report_no_inode(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    (uploads_dir / "Report.txt").write_bytes(b"report")
    real_lstat = Path.lstat
    real_scandir = os.scandir

    def case_insensitive_lstat(self, *args, **kwargs):
        if self.name == "report.txt":
            self = self.with_name("Report.txt")
        return real_lstat(self, *args, **kwargs)

    class WindowsDirEntry:
        # On Windows a DirEntry stat reports zero st_dev and st_ino.
        def __init__(self, entry):
            self.name, self.path, self._entry = entry.name, entry.path, entry

        def stat(self, *, follow_symlinks=True):
            st = self._entry.stat(follow_symlinks=follow_symlinks)
            return os.stat_result((st.st_mode, 0, 0, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

    class WindowsScandir:
        def __init__(self, path):
            self._scandir = real_scandir(path)

        def __enter__(self):
            return (WindowsDirEntry(entry) for entry in self._scandir)

        def __exit__(self, *exc):
            self._scandir.close()

    monkeypatch.setattr(Path, "lstat", case_insensitive_lstat)
    # uploads.os is the global os module, so this patches os.scandir process-wide for the test.
    monkeypatch.setattr(uploads.os, "scandir", WindowsScandir)

    assert uploads._stored_upload_name(uploads_dir, "report.txt") == "Report.txt"


def test_delete_uploaded_file_succeeds_when_the_sandbox_copy_cannot_be_dropped(tmp_path, caplog):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    (thread_uploads_dir / "report.pdf").write_bytes(b"pdf-bytes")
    provider = MagicMock(uses_thread_data_mounts=False)
    provider.delete_thread_upload.side_effect = RuntimeError("remote unreachable")

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir), patch.object(uploads, "get_sandbox_provider", return_value=provider):
        result = asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-remote", "report.pdf", request=MagicMock()))

    # The Gateway copy is gone; a later sandbox drops its copy on start.
    assert result == {"success": True, "message": "Deleted report.pdf"}
    assert not (thread_uploads_dir / "report.pdf").exists()
    assert "Failed to delete the sandbox copy" in caplog.text


def test_delete_uploaded_file_rejects_symlink_to_sibling_upload(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    victim = thread_uploads_dir / "victim.pdf"
    victim.write_bytes(b"pdf-bytes")
    (thread_uploads_dir / "victim.md").write_text("converted", encoding="utf-8")
    _symlink_to_or_skip(thread_uploads_dir / "alias.pdf", victim)

    with patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-local", "alias.pdf", request=MagicMock()))

    assert exc_info.value.status_code == 404
    assert victim.read_bytes() == b"pdf-bytes"
    assert (thread_uploads_dir / "victim.md").exists()
    assert (thread_uploads_dir / "alias.pdf").is_symlink()


def test_delete_uploaded_file_keeps_os_error_text_out_of_500(tmp_path, caplog):
    """An unlink OSError names its host path, so it stays in the server log."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    file_path = thread_uploads_dir / "report.pdf"
    denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(file_path))

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "delete_file_safe", side_effect=denied),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.delete_uploaded_file, "thread-local", "report.pdf", request=MagicMock()))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to delete report.pdf."
    assert str(file_path) in caplog.text


def test_auto_convert_documents_enabled_defaults_to_false_on_config_errors():
    class BrokenConfig:
        def __getattribute__(self, name):
            if name == "uploads":
                raise RuntimeError("boom")
            return super().__getattribute__(name)

    assert uploads._auto_convert_documents_enabled(BrokenConfig()) is False


def test_auto_convert_documents_enabled_reads_dict_backed_uploads_config():
    cfg = MagicMock()
    cfg.uploads = {"auto_convert_documents": True}

    assert uploads._auto_convert_documents_enabled(cfg) is True


def test_auto_convert_documents_enabled_accepts_boolean_and_string_truthy_values():
    false_cfg = MagicMock()
    false_cfg.uploads = MagicMock(auto_convert_documents=False)

    true_cfg = MagicMock()
    true_cfg.uploads = MagicMock(auto_convert_documents=True)

    string_true_cfg = MagicMock()
    string_true_cfg.uploads = MagicMock(auto_convert_documents="YES")

    string_false_cfg = MagicMock()
    string_false_cfg.uploads = MagicMock(auto_convert_documents="false")

    assert uploads._auto_convert_documents_enabled(false_cfg) is False
    assert uploads._auto_convert_documents_enabled(true_cfg) is True
    assert uploads._auto_convert_documents_enabled(string_true_cfg) is True
    assert uploads._auto_convert_documents_enabled(string_false_cfg) is False


def test_upload_limits_endpoint_reads_uploads_config():
    cfg = MagicMock()
    cfg.uploads = {
        "max_files": 15,
        "max_file_size": "1048576",
        "max_total_size": 2097152,
    }

    result = asyncio.run(call_unwrapped(uploads.get_upload_limits, "thread-local", request=MagicMock(), config=cfg))

    assert result.max_files == 15
    assert result.max_file_size == 1048576
    assert result.max_total_size == 2097152


def test_upload_limits_endpoint_requires_thread_access():
    cfg = MagicMock()
    cfg.uploads = {}
    app = make_authed_test_app(owner_check_passes=False)
    app.state.config = cfg
    app.dependency_overrides[get_config] = lambda: cfg
    app.include_router(uploads.router)

    with TestClient(app) as client:
        response = client.get("/api/threads/thread-local/uploads/limits")

    assert response.status_code == 404


def test_upload_limits_accept_legacy_config_keys():
    cfg = MagicMock()
    cfg.uploads = {
        "max_file_count": 7,
        "max_single_file_size": 123,
        "max_total_size": 456,
    }

    limits = uploads._get_upload_limits(cfg)

    assert limits == uploads.UploadLimits(max_files=7, max_file_size=123, max_total_size=456)


@pytest.mark.parametrize(
    ("key", "default"),
    [
        ("max_files", uploads.DEFAULT_MAX_FILES),
        ("max_file_size", uploads.DEFAULT_MAX_FILE_SIZE),
        ("max_total_size", uploads.DEFAULT_MAX_TOTAL_SIZE),
    ],
)
def test_upload_limits_reject_boolean_values(key, default):
    cfg = MagicMock()
    cfg.uploads = {key: True}

    limits = uploads._get_upload_limits(cfg)

    assert getattr(limits, key) == default


def test_upload_files_uses_configured_file_count_limit(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    cfg = MagicMock()
    cfg.uploads = {"max_files": 1}

    with (
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
    ):
        files = [
            ChunkedUpload("one.txt", [b"one"]),
            ChunkedUpload("two.txt", [b"two"]),
        ]
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=files, config=cfg))

    assert exc_info.value.status_code == 413


def _fake_convert_honoring_output_path(content_by_source: dict[str, str] | None = None):
    """Mimic convert_file_to_markdown, including optional output_path."""

    async def fake_convert(file_path: Path, output_path: Path | None = None) -> Path:
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        if content_by_source is not None and file_path.name in content_by_source:
            text = content_by_source[file_path.name]
        else:
            text = f"converted-from:{file_path.name}"
        md_path.write_text(text, encoding="utf-8")
        return md_path

    return fake_convert


def test_upload_files_converted_markdown_does_not_overwrite_user_markdown(tmp_path):
    """Companion .md from auto-convert must not clobber a same-request .md upload.

    Declared invariant (upload_files): filenames within one request must not
    silently truncate each other. convert_file_to_markdown used to write
    stem.md unconditionally, bypassing claim_unique_filename.
    """
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(
            uploads,
            "convert_file_to_markdown",
            AsyncMock(side_effect=_fake_convert_honoring_output_path({"notes.docx": "FROM_DOCX"})),
        ),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="notes.md", file=BytesIO(b"USER_MARKDOWN")),
                    UploadFile(filename="notes.docx", file=BytesIO(b"DOCX")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert [f.filename for f in result.files] == ["notes.md", "notes.docx"]
    # User upload preserved
    assert (thread_uploads_dir / "notes.md").read_bytes() == b"USER_MARKDOWN"
    # Converted companion got a unique name instead of overwriting
    assert result.files[1].markdown_file == "notes_1.md"
    assert (thread_uploads_dir / "notes_1.md").read_text(encoding="utf-8") == "FROM_DOCX"
    assert not (thread_uploads_dir / "notes.md").read_text(encoding="utf-8") == "FROM_DOCX"


def test_upload_files_two_convertibles_get_distinct_markdown_companions(tmp_path):
    """Two convertible files sharing a stem must not share one .md path."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(
            uploads,
            "convert_file_to_markdown",
            AsyncMock(side_effect=_fake_convert_honoring_output_path({"a.docx": "FROM_DOCX", "a.pdf": "FROM_PDF"})),
        ),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="a.docx", file=BytesIO(b"DOCX")),
                    UploadFile(filename="a.pdf", file=BytesIO(b"PDF")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert result.files[0].markdown_file == "a.md"
    assert result.files[1].markdown_file == "a_1.md"
    assert (thread_uploads_dir / "a.md").read_text(encoding="utf-8") == "FROM_DOCX"
    assert (thread_uploads_dir / "a_1.md").read_text(encoding="utf-8") == "FROM_PDF"
    # Each response entry points at content that belongs to that source
    assert (thread_uploads_dir / result.files[0].markdown_file).read_text(encoding="utf-8") == "FROM_DOCX"
    assert (thread_uploads_dir / result.files[1].markdown_file).read_text(encoding="utf-8") == "FROM_PDF"


def test_upload_files_converts_a_suffix_registered_by_an_extension(tmp_path, load_document_converter):
    """The real conversion path: only the extension's converter is a stand-in."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    load_document_converter(lambda path: f"# {path.name}: {path.read_bytes().decode()}")

    def upload(auto_convert: bool):
        with (
            patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
            patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
            patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
            patch.object(uploads, "_auto_convert_documents_enabled", return_value=auto_convert),
        ):
            return asyncio.run(
                call_unwrapped(
                    uploads.upload_files,
                    "thread-local",
                    request=MagicMock(),
                    files=[
                        UploadFile(filename="report.hwp", file=BytesIO(b"hangul")),
                        UploadFile(filename="notes.odt", file=BytesIO(b"no converter")),
                    ],
                    config=SimpleNamespace(),
                )
            )

    result = upload(auto_convert=True)
    assert result.success is True
    assert [file.filename for file in result.files] == ["report.hwp", "notes.odt"]
    assert result.files[0].markdown_file == "report.md"
    assert (thread_uploads_dir / "report.md").read_text(encoding="utf-8") == "# report.hwp: hangul"
    assert result.files[1].markdown_file is None

    # The operator's switch still decides whether anything is converted.
    result = upload(auto_convert=False)
    assert [file.markdown_file for file in result.files] == [None, None]


def _converter_cancelled_by_its_own_operation(path):
    raise asyncio.CancelledError


def _converter_that_fails(path):
    raise RuntimeError("damaged document")


@pytest.mark.parametrize("convert", [_converter_that_fails, _converter_cancelled_by_its_own_operation])
def test_upload_keeps_the_original_when_an_extension_converter_fails(tmp_path, load_document_converter, convert):
    """A converter's own cancellation is a failed conversion, not a cancelled upload."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    load_document_converter(convert)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[UploadFile(filename="report.hwp", file=BytesIO(b"hangul")), UploadFile(filename="notes.txt", file=BytesIO(b"plain"))],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert [(file.filename, file.markdown_file) for file in result.files] == [("report.hwp", None), ("notes.txt", None)]
    assert (thread_uploads_dir / "report.hwp").read_bytes() == b"hangul"
    assert sorted(path.name for path in thread_uploads_dir.iterdir()) == ["notes.txt", "report.hwp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("staged_with_converter", [True, False])
async def test_queued_upload_survives_a_converter_installed_or_removed_before_publish(tmp_path, monkeypatch, load_document_converter, staged_with_converter):
    """A restart can change the convertible suffixes between staging and publishing."""
    from deerflow.extensions import reset_loaded_extensions

    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr(uploads, "get_sandbox_provider", lambda: _mounted_provider())
    config = SimpleNamespace(uploads={"auto_convert_documents": True})
    thread_id, user_id = "thread-queue", "user-queue"
    attachments = [UploadFile(filename="report.hwp", file=BytesIO(b"hangul")), UploadFile(filename="notes.md", file=BytesIO(b"# Notes\n"))]

    def install() -> None:
        load_document_converter(lambda path: "# Converted\n")

    install() if staged_with_converter else reset_loaded_extensions()
    stage_id, files = await run_input_files.stage_input_files(thread_id, user_id, attachments, config)
    staging = paths.thread_dir(thread_id, user_id=user_id) / ".queued-uploads" / stage_id
    assert sorted(entry.name for entry in staging.iterdir()) == (["0.hwp", "1"] if staged_with_converter else ["0", "1"])

    reset_loaded_extensions() if staged_with_converter else install()
    metadata = await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=MagicMock(), config=config)

    destination = paths.sandbox_uploads_dir(thread_id, user_id=user_id)
    assert [item["filename"] for item in metadata] == ["report.hwp", "notes.md"]
    assert (destination / "report.hwp").read_bytes() == b"hangul"
    assert (destination / "notes.md").read_bytes() == b"# Notes\n"
    # Published as stored: the batch is not converted under a name it was not staged with.
    assert resolve_companion(destination / "report.hwp") is None


def test_staged_original_is_never_looked_up_under_its_companion_name(tmp_path):
    (tmp_path / "0.md").write_text("# companion of another batch layout", encoding="utf-8")
    assert run_input_files._existing_staged_file(tmp_path, 0, "notes.md") == tmp_path / "0"
    (tmp_path / "1.txt").write_text("staged while .txt had a converter", encoding="utf-8")
    assert run_input_files._existing_staged_file(tmp_path, 1, "notes.txt") == tmp_path / "1.txt"


@pytest.mark.asyncio
async def test_queued_upload_is_converted_by_an_extension_converter(tmp_path, monkeypatch, load_document_converter):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr(uploads, "get_sandbox_provider", lambda: _mounted_provider())
    load_document_converter(lambda path: f"# {path.suffix}: {path.read_bytes().decode()}\n")
    config = SimpleNamespace(uploads={"auto_convert_documents": True})
    thread_id, user_id = "thread-queue", "user-queue"
    stage_id, files = await run_input_files.stage_input_files(thread_id, user_id, [UploadFile(filename="report.hwp", file=BytesIO(b"hangul"))], config)
    metadata = await run_input_files.publish_input_files(thread_id, user_id, stage_id, files, request=MagicMock(), config=config)
    destination = paths.sandbox_uploads_dir(thread_id, user_id=user_id)
    companion = resolve_companion(destination / metadata[0]["filename"])
    assert companion is not None
    assert companion.read_text(encoding="utf-8") == "# .hwp: hangul\n"


def test_upload_files_user_markdown_after_convertible_is_renamed_not_overwritten(tmp_path):
    """If convert claims stem.md first, a later same-request .md is renamed."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(
            uploads,
            "convert_file_to_markdown",
            AsyncMock(side_effect=_fake_convert_honoring_output_path({"notes.docx": "FROM_DOCX"})),
        ),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="notes.docx", file=BytesIO(b"DOCX")),
                    UploadFile(filename="notes.md", file=BytesIO(b"USER_MARKDOWN")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert result.files[0].filename == "notes.docx"
    assert result.files[0].markdown_file == "notes.md"
    assert result.files[1].filename == "notes_1.md"
    assert result.files[1].original_filename == "notes.md"
    assert (thread_uploads_dir / "notes.md").read_text(encoding="utf-8") == "FROM_DOCX"
    assert (thread_uploads_dir / "notes_1.md").read_bytes() == b"USER_MARKDOWN"


def test_upload_files_failed_conversion_releases_the_claimed_markdown_name(tmp_path):
    """A conversion that writes nothing must not reserve stem.md against later uploads."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(return_value=None)),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="notes.docx", file=BytesIO(b"DOCX")),
                    UploadFile(filename="notes.md", file=BytesIO(b"USER_MARKDOWN")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert result.files[0].markdown_file is None
    assert result.files[1].filename == "notes.md"
    assert result.files[1].original_filename is None
    assert (thread_uploads_dir / "notes.md").read_bytes() == b"USER_MARKDOWN"
    assert not (thread_uploads_dir / "notes_1.md").exists()


def test_upload_files_failed_conversion_does_not_push_the_next_companion_to_suffix(tmp_path):
    """The second victim of a stale claim: a later convertible's companion."""
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    async def convert_failing_on_docx(file_path: Path, output_path: Path | None = None) -> Path | None:
        if file_path.suffix.lower() == ".docx":
            return None
        md_path = output_path if output_path is not None else file_path.with_suffix(".md")
        md_path.write_text(f"FROM:{file_path.name}", encoding="utf-8")
        return md_path

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=_mounted_provider()),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock(side_effect=convert_failing_on_docx)),
    ):
        result = asyncio.run(
            call_unwrapped(
                uploads.upload_files,
                "thread-local",
                request=MagicMock(),
                files=[
                    UploadFile(filename="notes.docx", file=BytesIO(b"DOCX")),
                    UploadFile(filename="notes.pdf", file=BytesIO(b"PDF")),
                ],
                config=SimpleNamespace(),
            )
        )

    assert result.success is True
    assert result.files[0].markdown_file is None
    assert result.files[1].markdown_file == "notes.md"
    assert (thread_uploads_dir / "notes.md").read_text(encoding="utf-8") == "FROM:notes.pdf"
    assert not (thread_uploads_dir / "notes_1.md").exists()


def test_upload_legacy_doc_stays_raw_even_when_conversion_is_enabled(tmp_path):
    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)

    provider = MagicMock()
    provider.uses_thread_data_mounts = True
    provider.acquire.return_value = "local"
    provider.get.return_value = MagicMock()

    with (
        patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        patch.object(uploads, "get_sandbox_provider", return_value=provider),
        patch.object(uploads, "_auto_convert_documents_enabled", return_value=True),
        patch.object(uploads, "convert_file_to_markdown", AsyncMock()) as convert_mock,
    ):
        file = UploadFile(filename="legacy.doc", file=BytesIO(b"legacy-word-bytes"))
        result = asyncio.run(call_unwrapped(uploads.upload_files, "thread-local", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert result.success is True
    assert result.files[0].markdown_file is None
    convert_mock.assert_not_called()
    assert (thread_uploads_dir / "legacy.doc").read_bytes() == b"legacy-word-bytes"
    assert not (thread_uploads_dir / "legacy.md").exists()


def test_upload_files_returns_500_without_leaking_invalid_server_sandbox_selector(tmp_path, monkeypatch):
    """Invalid server-side ``sandbox.use`` must fail as HTTP 500 without echoing the selector."""
    from deerflow.sandbox import sandbox_provider as sandbox_provider_module

    thread_uploads_dir = tmp_path / "uploads"
    thread_uploads_dir.mkdir(parents=True)
    invalid_selector = "secret-misconfigured-provider"
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(
        sandbox_provider_module,
        "get_app_config",
        lambda: SimpleNamespace(sandbox=SimpleNamespace(use=invalid_selector)),
    )

    try:
        with (
            patch.object(uploads, "get_uploads_dir", return_value=thread_uploads_dir),
            patch.object(uploads, "ensure_uploads_dir", return_value=thread_uploads_dir),
        ):
            file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(call_unwrapped(uploads.upload_files, "thread-valid", request=MagicMock(), files=[file], config=SimpleNamespace()))

        assert exc_info.value.status_code == 500
        assert invalid_selector not in str(exc_info.value.detail)
        assert exc_info.value.detail == "Failed to initialize sandbox provider"
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_upload_files_still_returns_400_for_invalid_client_thread_id():
    """Client-side ``ValueError`` from thread-id validation still maps to HTTP 400."""
    with patch.object(uploads, "ensure_uploads_dir", side_effect=ValueError("Invalid thread_id")):
        file = UploadFile(filename="notes.txt", file=BytesIO(b"hello uploads"))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(call_unwrapped(uploads.upload_files, "thread-bad", request=MagicMock(), files=[file], config=SimpleNamespace()))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Invalid thread_id"
