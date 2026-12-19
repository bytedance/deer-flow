import base64
import hashlib
import importlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.storage import BlobRef, BlobWriteError
from deerflow.tools.builtins.view_image_tool import view_image_tool

view_image_module = importlib.import_module("deerflow.tools.builtins.view_image_tool")

PNG_BYTES = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

# Minimal 1x1 transparent GIF (starts with the "GIF89a" magic bytes).
GIF_BYTES = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


def _make_thread_data(tmp_path: Path) -> dict[str, str]:
    user_data = tmp_path / "threads" / "thread-1" / "user-data"
    workspace = user_data / "workspace"
    uploads = user_data / "uploads"
    outputs = user_data / "outputs"
    for directory in (workspace, uploads, outputs):
        directory.mkdir(parents=True)

    return {
        "workspace_path": str(workspace),
        "uploads_path": str(uploads),
        "outputs_path": str(outputs),
    }


def _make_runtime(thread_data: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        state={"thread_data": thread_data},
        context={"thread_id": "thread-1"},
        config={},
    )


def _message_content(result) -> str:
    return result.update["messages"][0].content


def test_view_image_rejects_external_absolute_path(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    outside_image = tmp_path / "outside.png"
    outside_image.write_bytes(PNG_BYTES)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path=str(outside_image),
        tool_call_id="tc-external",
    )

    assert "Only image paths under /mnt/user-data" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_reads_virtual_uploads_path(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "sample.png"
    image_path.write_bytes(PNG_BYTES)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/sample.png",
        tool_call_id="tc-uploads",
    )

    assert _message_content(result) == "Successfully read image"
    viewed_image = result.update["viewed_images"]["/mnt/user-data/uploads/sample.png"]
    assert viewed_image["mime_type"] == "image/png"
    assert viewed_image["size"] == len(PNG_BYTES)
    assert viewed_image["actual_path"] == str(image_path)


def test_view_image_persists_blob_ref_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "shared.png"
    image_path.write_bytes(PNG_BYTES)
    calls: list[dict] = []

    class RecordingStore:
        def put_bytes(self, data: bytes, **kwargs) -> BlobRef:
            calls.append({"data": data, **kwargs})
            return BlobRef(
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                kind=kwargs["kind"],
                content_type=kwargs["content_type"],
            )

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: RecordingStore())

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/shared.png",
        tool_call_id="tc-shared",
    )

    assert _message_content(result) == "Successfully read image"
    metadata = result.update["viewed_images"]["/mnt/user-data/uploads/shared.png"]
    assert metadata["blob_ref"] == {
        "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
        "size": len(PNG_BYTES),
        "kind": "viewed-image",
        "content_type": "image/png",
    }
    assert calls == [
        {
            "data": PNG_BYTES,
            "kind": "viewed-image",
            "content_type": "image/png",
            "thread_id": "thread-1",
        }
    ]


def test_view_image_does_not_claim_success_when_configured_blob_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "shared.png"
    image_path.write_bytes(PNG_BYTES)

    class FailingStore:
        def put_bytes(self, data: bytes, **kwargs) -> BlobRef:
            raise BlobWriteError("backend detail must not reach the model")

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: FailingStore())

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/shared.png",
        tool_call_id="tc-shared-failure",
    )

    assert _message_content(result) == "Error: Failed to persist image in shared blob storage"
    assert "viewed_images" not in result.update
    assert "backend detail" not in _message_content(result)


def test_view_image_returns_generic_error_when_blob_store_factory_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "shared.png"
    image_path.write_bytes(PNG_BYTES)

    def fail_to_resolve_store():
        raise ValueError("misconfigured backend detail must not reach the model")

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", fail_to_resolve_store)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/shared.png",
        tool_call_id="tc-shared-factory-failure",
    )

    assert _message_content(result) == "Error: Failed to persist image in shared blob storage"
    assert "viewed_images" not in result.update
    assert "misconfigured backend detail" not in _message_content(result)


def test_view_image_returns_generic_error_when_backend_leaks_raw_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "shared.png"
    image_path.write_bytes(PNG_BYTES)

    class FailingStore:
        def put_bytes(self, data: bytes, **kwargs) -> BlobRef:
            raise RuntimeError("raw SDK detail must not reach the model")

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: FailingStore())

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/shared.png",
        tool_call_id="tc-shared-raw-failure",
    )

    assert _message_content(result) == "Error: Failed to persist image in shared blob storage"
    assert "viewed_images" not in result.update
    assert "raw SDK detail" not in _message_content(result)


def test_view_image_reads_gif(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "animation.gif"
    image_path.write_bytes(GIF_BYTES)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/animation.gif",
        tool_call_id="tc-gif",
    )

    assert _message_content(result) == "Successfully read image"
    viewed_image = result.update["viewed_images"]["/mnt/user-data/uploads/animation.gif"]
    assert viewed_image["mime_type"] == "image/gif"
    assert viewed_image["size"] == len(GIF_BYTES)


def test_view_image_rejects_spoofed_extension(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "not-really.png"
    image_path.write_bytes(b"not an image")

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/not-really.png",
        tool_call_id="tc-spoofed",
    )

    assert "contents do not match" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_rejects_mismatched_magic_bytes(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "jpeg-named-png.png"
    image_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/jpeg-named-png.png",
        tool_call_id="tc-mismatch",
    )

    assert "file extension indicates image/png" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_rejects_oversized_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "sample.png"
    image_path.write_bytes(PNG_BYTES)
    monkeypatch.setattr(view_image_module, "_MAX_IMAGE_BYTES", len(PNG_BYTES) - 1)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/sample.png",
        tool_call_id="tc-oversized",
    )

    assert "Image file is too large" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_sanitizes_read_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread_data = _make_thread_data(tmp_path)
    image_path = Path(thread_data["uploads_path"]) / "sample.png"
    image_path.write_bytes(PNG_BYTES)

    def _open(*args, **kwargs):
        raise PermissionError(f"permission denied: {image_path}")

    monkeypatch.setattr("builtins.open", _open)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/sample.png",
        tool_call_id="tc-read-error",
    )

    message = _message_content(result)
    assert "Error reading image file" in message
    assert str(image_path) not in message
    assert str(Path(thread_data["uploads_path"])) not in message
    assert "/mnt/user-data/uploads/sample.png" in message
    assert result.update["messages"][0].status == "error"
    assert "viewed_images" not in result.update


@pytest.mark.skipif(os.name == "nt", reason="symlink semantics differ on Windows")
def test_view_image_rejects_uploads_symlink_escape(tmp_path: Path) -> None:
    thread_data = _make_thread_data(tmp_path)
    outside_image = tmp_path / "outside-target.png"
    outside_image.write_bytes(PNG_BYTES)

    link_path = Path(thread_data["uploads_path"]) / "escape.png"
    try:
        link_path.symlink_to(outside_image)
    except OSError as exc:
        pytest.skip(f"symlink creation failed: {exc}")

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/user-data/uploads/escape.png",
        tool_call_id="tc-symlink",
    )

    assert "path traversal" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_reads_custom_readonly_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "superagent-media"
    media_dir.mkdir()
    media_image = media_dir / "photo.png"
    media_image.write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/superagent-media/photo.png",
        tool_call_id="tc-custom-ro",
    )

    assert _message_content(result) == "Successfully read image"
    viewed_image = result.update["viewed_images"]["/mnt/superagent-media/photo.png"]
    assert viewed_image["mime_type"] == "image/png"
    assert viewed_image["size"] == len(PNG_BYTES)
    assert viewed_image["actual_path"] == str(media_image.resolve())


def test_view_image_reads_custom_readwrite_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "rw-media"
    media_dir.mkdir()
    media_image = media_dir / "diagram.png"
    media_image.write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/rw-media", read_only=False)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/rw-media/diagram.png",
        tool_call_id="tc-custom-rw",
    )

    assert _message_content(result) == "Successfully read image"
    assert result.update["viewed_images"]["/mnt/rw-media/diagram.png"]["actual_path"] == str(media_image.resolve())


def test_view_image_reads_custom_readonly_mount_via_local_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox.local.local_sandbox import LocalSandbox, PathMapping

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "superagent-media"
    media_dir.mkdir()
    media_image = media_dir / "photo.png"
    media_image.write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    sandbox = LocalSandbox(
        "local-1",
        [
            PathMapping(container_path="/mnt/user-data/uploads", local_path=thread_data["uploads_path"], read_only=False),
            PathMapping(container_path="/mnt/superagent-media", local_path=str(media_dir), read_only=True),
        ],
    )
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sid: sandbox if sid == "local-1" else None))

    runtime = SimpleNamespace(
        state={"thread_data": thread_data, "sandbox": {"sandbox_id": "local-1"}},
        context={"thread_id": "thread-1"},
        config={},
    )
    result = view_image_tool.func(
        runtime=runtime,
        image_path="/mnt/superagent-media/photo.png",
        tool_call_id="tc-custom-local-sandbox",
    )

    assert _message_content(result) == "Successfully read image"
    viewed_image = result.update["viewed_images"]["/mnt/superagent-media/photo.png"]
    assert viewed_image["source_sandbox_id"] == "local-1"
    assert viewed_image["actual_path"] == str(media_image.resolve())


def test_view_image_reads_custom_mount_via_remote_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    remote_mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=remote_mounts)),
    )

    downloads: list[str] = []

    class _RemoteSandbox:
        def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
            downloads.append(path)
            return PNG_BYTES

    remote = _RemoteSandbox()
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sid: remote if sid == "remote-1" else None))

    runtime = SimpleNamespace(
        state={"thread_data": thread_data, "sandbox": {"sandbox_id": "remote-1"}},
        context={"thread_id": "thread-1"},
        config={},
    )
    result = view_image_tool.func(
        runtime=runtime,
        image_path="/mnt/remote-media/photo.png",
        tool_call_id="tc-custom-remote",
    )

    assert _message_content(result) == "Successfully read image"
    assert downloads == ["/mnt/remote-media/photo.png"]
    viewed_image = result.update["viewed_images"]["/mnt/remote-media/photo.png"]
    assert viewed_image["source_sandbox_id"] == "remote-1"
    assert viewed_image["actual_path"] == ""


@pytest.mark.skipif(os.name == "nt", reason="symlink semantics differ on Windows")
def test_view_image_keeps_remote_custom_mount_virtual_when_host_path_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Remote sandboxes must resolve custom-mount symlinks in the container namespace, not the Gateway host."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    # Container-namespace symlink: valid inside the container (/mnt/media/original.png),
    # but resolves outside media_dir on the Gateway host.
    link_path = media_dir / "photo.png"
    try:
        link_path.symlink_to("/mnt/media/original.png")
    except OSError as exc:
        pytest.skip(f"symlink creation failed: {exc}")

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts)),
    )

    downloads: list[str] = []

    class _RemoteSandbox:
        def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
            downloads.append(path)
            return PNG_BYTES

    remote = _RemoteSandbox()
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sid: remote if sid == "remote-1" else None))

    runtime = SimpleNamespace(
        state={"thread_data": thread_data, "sandbox": {"sandbox_id": "remote-1"}},
        context={"thread_id": "thread-1"},
        config={},
    )
    result = view_image_tool.func(
        runtime=runtime,
        image_path="/mnt/media/photo.png",
        tool_call_id="tc-remote-container-symlink",
    )

    assert _message_content(result) == "Successfully read image"
    assert downloads == ["/mnt/media/photo.png"]
    viewed_image = result.update["viewed_images"]["/mnt/media/photo.png"]
    assert viewed_image["source_sandbox_id"] == "remote-1"
    assert viewed_image["actual_path"] == ""


def test_view_image_fails_closed_for_missing_remote_sandbox_custom_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When a missing remote sandbox cannot be recovered, custom mounts must not fall back to the Gateway host."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.exceptions import SandboxRuntimeError
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (media_dir / "photo.png").write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts)),
    )

    def _fail_host_resolution(_path: str) -> str:
        raise AssertionError("missing remote sandbox must not resolve the Gateway host custom mount")

    monkeypatch.setattr("deerflow.sandbox.tools.resolve_and_validate_custom_mount_path", _fail_host_resolution)
    acquire_calls: list[str | None] = []

    class _FailingRecoveryProvider(SandboxProvider):
        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(thread_id)
            raise SandboxRuntimeError("remote recovery failed")

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

    set_sandbox_provider(_FailingRecoveryProvider())
    try:
        runtime = SimpleNamespace(
            state={"thread_data": thread_data, "sandbox": {"sandbox_id": "remote-missing"}},
            context={"thread_id": "thread-1", "user_id": "user-1"},
            config={},
        )
        result = view_image_tool.func(
            runtime=runtime,
            image_path="/mnt/media/photo.png",
            tool_call_id="tc-remote-missing",
        )
    finally:
        reset_sandbox_provider()

    message = result.update["messages"][0]
    assert message.status == "error"
    assert "remote recovery failed" in message.content
    assert acquire_calls == ["thread-1"]
    assert "sandbox" not in result.update
    assert "viewed_images" not in result.update


def test_view_image_rejects_custom_mount_dotdot_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (tmp_path / "secret.png").write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/superagent-media/../secret.png",
        tool_call_id="tc-custom-dotdot",
    )

    assert "path traversal" in _message_content(result)
    assert "viewed_images" not in result.update


@pytest.mark.skipif(os.name == "nt", reason="symlink semantics differ on Windows")
def test_view_image_rejects_custom_mount_symlink_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    outside_image = tmp_path / "outside.png"
    outside_image.write_bytes(PNG_BYTES)
    link_path = media_dir / "escape.png"
    try:
        link_path.symlink_to(outside_image)
    except OSError as exc:
        pytest.skip(f"symlink creation failed: {exc}")

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/superagent-media/escape.png",
        tool_call_id="tc-custom-symlink",
    )

    assert "path traversal" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_rejects_unmounted_path_even_with_custom_mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    outside_image = tmp_path / "outside.png"
    outside_image.write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    for disallowed in (str(outside_image), "/mnt/other-media/photo.png", "/mnt/superagent-media-evil/photo.png"):
        result = view_image_tool.func(
            runtime=_make_runtime(thread_data),
            image_path=disallowed,
            tool_call_id="tc-unmounted",
        )
        assert "Only image paths under /mnt/user-data" in _message_content(result)
        assert "viewed_images" not in result.update


def test_view_image_rejects_directory_in_custom_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    (media_dir / "fake.png").mkdir(parents=True)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/superagent-media/fake.png",
        tool_call_id="tc-custom-dir",
    )

    assert "Path is not a file" in _message_content(result)
    assert "viewed_images" not in result.update


def test_view_image_sanitizes_custom_mount_read_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "secret-host-media"
    media_dir.mkdir()
    media_image = media_dir / "photo.png"
    media_image.write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/superagent-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    def _open(*args, **kwargs):
        raise PermissionError(f"permission denied: {media_image.resolve()}")

    monkeypatch.setattr("builtins.open", _open)

    result = view_image_tool.func(
        runtime=_make_runtime(thread_data),
        image_path="/mnt/superagent-media/photo.png",
        tool_call_id="tc-custom-error",
    )

    message = _message_content(result)
    assert "Error reading image file" in message
    assert str(media_dir) not in message
    assert str(media_dir.resolve()) not in message
    assert "/mnt/superagent-media/photo.png" in message
    assert result.update["messages"][0].status == "error"
    assert "viewed_images" not in result.update


def _make_stub_remote_sandbox(
    sandbox_id: str,
    downloads: list[str],
    *,
    files: dict[str, bytes] | None = None,
    download_error: Exception | None = None,
):
    from deerflow.sandbox.sandbox import Sandbox

    class _StubRemoteSandbox(Sandbox):
        def execute_command(self, command: str, env: dict[str, str] | None = None, timeout: float | None = None) -> str:
            raise NotImplementedError

        def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
            raise NotImplementedError

        def glob(self, path: str, pattern: str, *, max_results: int = 200):
            raise NotImplementedError

        def grep(self, path: str, pattern: str, *, glob: str | None = None, literal: bool = False, case_sensitive: bool = False, max_results: int = 100):
            raise NotImplementedError

        def read_file(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
            raise NotImplementedError

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            raise NotImplementedError

        def update_file(self, path: str, content: bytes) -> None:
            raise NotImplementedError

        def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
            downloads.append(path)
            if download_error is not None:
                raise download_error
            if files is not None:
                if path not in files:
                    raise FileNotFoundError(path)
                return files[path]
            return PNG_BYTES

    return _StubRemoteSandbox(sandbox_id)


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_view_image_acquires_remote_sandbox_on_first_call_custom_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_async: bool,
) -> None:
    """First-call view_image on a remote custom mount acquires the sandbox on demand."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    remote_mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=remote_mounts)),
    )
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)

    downloads: list[str] = []
    acquire_calls: list[tuple[str, str | None, str | None]] = []

    class _StubRemoteProvider(SandboxProvider):
        def __init__(self) -> None:
            self._sandbox = _make_stub_remote_sandbox("remote-first-1", downloads)

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(("sync", thread_id, user_id))
            return self._sandbox.id

        async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(("async", thread_id, user_id))
            return self._sandbox.id

        def get(self, sandbox_id: str) -> Sandbox | None:
            return self._sandbox if sandbox_id == self._sandbox.id else None

        def release(self, sandbox_id: str) -> None:
            pass

    set_sandbox_provider(_StubRemoteProvider())
    try:
        runtime = _make_runtime(thread_data)
        runtime.context["user_id"] = "user-1"
        if use_async:
            result = await view_image_tool.coroutine(
                runtime=runtime,
                image_path="/mnt/remote-media/photo.png",
                tool_call_id="tc-first-remote-async",
            )
        else:
            result = view_image_tool.func(
                runtime=runtime,
                image_path="/mnt/remote-media/photo.png",
                tool_call_id="tc-first-remote-sync",
            )
    finally:
        reset_sandbox_provider()

    assert _message_content(result) == "Successfully read image"
    assert acquire_calls == [("async" if use_async else "sync", "thread-1", "user-1")]
    assert downloads == ["/mnt/remote-media/photo.png"]
    assert runtime.state["sandbox"] == {"sandbox_id": "remote-first-1"}
    assert result.update["sandbox"] == {"sandbox_id": "remote-first-1"}
    viewed_image = result.update["viewed_images"]["/mnt/remote-media/photo.png"]
    assert viewed_image["source_sandbox_id"] == "remote-first-1"
    assert viewed_image["actual_path"] == ""
    assert viewed_image["mime_type"] == "image/png"
    assert viewed_image["size"] == len(PNG_BYTES)


def test_view_image_first_call_remote_acquire_failure_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When first-call remote acquisition fails, custom mounts must not fall back to the Gateway host."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.exceptions import SandboxRuntimeError
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (media_dir / "photo.png").write_bytes(PNG_BYTES)

    mounts = [VolumeMountConfig(host_path=str(media_dir), container_path="/mnt/media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts)),
    )

    class _FailingRemoteProvider(SandboxProvider):
        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            raise SandboxRuntimeError("remote daemon unavailable")

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

    set_sandbox_provider(_FailingRemoteProvider())
    try:
        result = view_image_tool.func(
            runtime=_make_runtime(thread_data),
            image_path="/mnt/media/photo.png",
            tool_call_id="tc-first-remote-fail",
        )
    finally:
        reset_sandbox_provider()

    msg = result.update["messages"][0]
    assert msg.status == "error"
    assert "remote daemon unavailable" in msg.content
    assert "viewed_images" not in result.update
    assert "sandbox" not in result.update


def test_view_image_first_call_remote_skips_acquire_for_invalid_path_or_extension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disallowed paths, traversal, and unsupported extensions must not trigger remote acquire."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    remote_mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=remote_mounts)),
    )

    acquire_calls: list[str | None] = []

    class _TrackingRemoteProvider(SandboxProvider):
        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(thread_id)
            return "remote-unexpected"

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

    set_sandbox_provider(_TrackingRemoteProvider())
    try:
        for bad_path, expected_fragment in (
            ("/etc/passwd", "Only image paths under /mnt/user-data"),
            ("/mnt/remote-media/../secret.png", "path traversal"),
            ("/mnt/remote-media/notes.txt", "Unsupported image format"),
        ):
            result = view_image_tool.func(
                runtime=_make_runtime(thread_data),
                image_path=bad_path,
                tool_call_id="tc-skip-acquire",
            )
            assert expected_fragment in _message_content(result)
            assert "viewed_images" not in result.update
    finally:
        reset_sandbox_provider()

    assert acquire_calls == []


def test_deerflow_client_first_call_view_image_on_remote_custom_mount_reaches_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end DeerFlowClient check: view_image as the first tool call acquires a remote sandbox and delivers the image to the model."""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import AppConfig
    from deerflow.config.blob_storage_config import BlobStorageConfig
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    remote_mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    app_config = AppConfig(
        models=[
            ModelConfig(
                name="vision-model",
                display_name="Vision Model",
                use="langchain_openai:ChatOpenAI",
                model="vision-model",
                supports_vision=True,
                supports_thinking=False,
            )
        ],
        sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=remote_mounts),
        database=DatabaseConfig(backend="memory"),
    )
    paths = Paths(tmp_path / "deerflow-home")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.client.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr("deerflow.storage.manager.get_blob_storage_config", lambda: BlobStorageConfig(enabled=False))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    monkeypatch.setattr("deerflow.client.get_enabled_skills_for_config", lambda *args, **kwargs: [])
    monkeypatch.setattr("deerflow.runtime.checkpointer.get_checkpointer", lambda: None)

    acquired: list[str | None] = []
    released: list[str] = []
    downloads: list[str] = []
    model_inputs: list[list] = []

    class _StubRemoteProvider(SandboxProvider):
        def __init__(self) -> None:
            self._sandbox = _make_stub_remote_sandbox("remote-client-1", downloads)

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquired.append(thread_id)
            return self._sandbox.id

        def get(self, sandbox_id: str) -> Sandbox | None:
            return self._sandbox if sandbox_id == self._sandbox.id else None

        def release(self, sandbox_id: str) -> None:
            released.append(sandbox_id)

    class _RecordingVisionModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            model_inputs.append(list(messages))
            return super()._generate(messages, *args, **kwargs)

    fake_model = _RecordingVisionModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "view_image", "args": {"image_path": "/mnt/remote-media/photo.png"}, "id": "call-view-1"}],
            ),
            AIMessage(content="Image received."),
        ]
    )
    monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: fake_model)

    set_sandbox_provider(_StubRemoteProvider())
    try:
        client = DeerFlowClient(
            model_name="vision-model",
            thinking_enabled=False,
            system_prompt="You are a vision test assistant.",
            interaction_mode="autonomous",
        )
        answer = client.chat("Inspect /mnt/remote-media/photo.png", thread_id="thread-remote-first")
    finally:
        reset_sandbox_provider()

    assert answer == "Image received."
    assert acquired == ["thread-remote-first"]
    assert released == ["remote-client-1"]
    assert downloads == ["/mnt/remote-media/photo.png", "/mnt/remote-media/photo.png"]
    assert len(model_inputs) == 2
    injected_blocks = model_inputs[-1][-1].content
    expected_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    assert [b["image_url"]["url"] for b in injected_blocks if isinstance(b, dict) and b.get("type") == "image_url"] == [expected_url]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
async def test_view_image_first_call_uploads_stays_local_with_remote_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_async: bool,
) -> None:
    """First-call view_image on /mnt/user-data/uploads must read thread-local files without acquiring a remote sandbox."""
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    uploaded = Path(thread_data["uploads_path"]) / "uploaded.png"
    uploaded.write_bytes(PNG_BYTES)

    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider")),
    )
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)

    acquire_calls: list[str | None] = []
    downloads: list[str] = []

    class _RemoteWithoutSharedUploads(SandboxProvider):
        def __init__(self) -> None:
            self._sandbox = _make_stub_remote_sandbox("remote-no-uploads", downloads, download_error=FileNotFoundError("not synced"))

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(thread_id)
            return self._sandbox.id

        async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(thread_id)
            return self._sandbox.id

        def get(self, sandbox_id: str):
            return self._sandbox if sandbox_id == self._sandbox.id else None

        def release(self, sandbox_id: str) -> None:
            pass

    set_sandbox_provider(_RemoteWithoutSharedUploads())
    try:
        runtime = _make_runtime(thread_data)
        if use_async:
            result = await view_image_tool.coroutine(
                runtime=runtime,
                image_path="/mnt/user-data/uploads/uploaded.png",
                tool_call_id="tc-upload-first-async",
            )
        else:
            result = view_image_tool.func(
                runtime=runtime,
                image_path="/mnt/user-data/uploads/uploaded.png",
                tool_call_id="tc-upload-first-sync",
            )
    finally:
        reset_sandbox_provider()

    assert _message_content(result) == "Successfully read image"
    assert acquire_calls == []
    assert downloads == []
    assert "sandbox" not in result.update
    viewed = result.update["viewed_images"]["/mnt/user-data/uploads/uploaded.png"]
    assert viewed["actual_path"] == str(uploaded)
    assert "source_sandbox_id" not in viewed


def test_deerflow_client_upload_files_first_call_view_image_reaches_model_with_remote_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Embedded upload_files() followed by first-call view_image delivers the PNG to the model even when a remote provider has no copy."""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import AppConfig
    from deerflow.config.blob_storage_config import BlobStorageConfig
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    app_config = AppConfig(
        models=[
            ModelConfig(
                name="vision-model",
                display_name="Vision Model",
                use="langchain_openai:ChatOpenAI",
                model="vision-model",
                supports_vision=True,
                supports_thinking=False,
            )
        ],
        sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider"),
        database=DatabaseConfig(backend="memory"),
    )
    paths = Paths(tmp_path / "deerflow-home")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.client.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr("deerflow.storage.manager.get_blob_storage_config", lambda: BlobStorageConfig(enabled=False))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    monkeypatch.setattr("deerflow.client.get_enabled_skills_for_config", lambda *args, **kwargs: [])
    monkeypatch.setattr("deerflow.runtime.checkpointer.get_checkpointer", lambda: None)

    acquire_calls: list[str | None] = []
    downloads: list[str] = []
    model_inputs: list[list] = []

    class _RemoteWithoutUploadsProvider(SandboxProvider):
        def __init__(self) -> None:
            self._sandbox = _make_stub_remote_sandbox("remote-missing-upload", downloads, download_error=FileNotFoundError("not in remote"))

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(thread_id)
            return self._sandbox.id

        def get(self, sandbox_id: str):
            return self._sandbox if sandbox_id == self._sandbox.id else None

        def release(self, sandbox_id: str) -> None:
            pass

    class _RecordingVisionModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            model_inputs.append(list(messages))
            return super()._generate(messages, *args, **kwargs)

    src_png = tmp_path / "diagram.png"
    src_png.write_bytes(PNG_BYTES)
    fake_model = _RecordingVisionModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "view_image", "args": {"image_path": "/mnt/user-data/uploads/diagram.png"}, "id": "call-upload-1"}],
            ),
            AIMessage(content="Saw uploaded diagram."),
        ]
    )
    monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: fake_model)

    set_sandbox_provider(_RemoteWithoutUploadsProvider())
    try:
        client = DeerFlowClient(
            model_name="vision-model",
            thinking_enabled=False,
            system_prompt="You are a vision test assistant.",
            interaction_mode="autonomous",
        )
        upload_res = client.upload_files("thread-upload-first", [str(src_png)])
        assert upload_res["success"] is True
        answer = client.chat("Inspect /mnt/user-data/uploads/diagram.png", thread_id="thread-upload-first")
    finally:
        reset_sandbox_provider()

    assert answer == "Saw uploaded diagram."
    assert acquire_calls == []
    assert downloads == []
    assert len(model_inputs) == 2
    injected_blocks = model_inputs[-1][-1].content
    expected_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    assert [b["image_url"]["url"] for b in injected_blocks if isinstance(b, dict) and b.get("type") == "image_url"] == [expected_url]


@pytest.mark.anyio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("reacquired_id", ["remote-warm-1", "remote-replacement-2"], ids=["same-id", "replacement-id"])
async def test_view_image_reacquires_remote_sandbox_when_checkpointed_handle_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_async: bool,
    reacquired_id: str,
) -> None:
    """When a checkpointed remote sandbox ID has no live handle (e.g. warm-pooled), custom-mount view_image reacquires it."""
    from langgraph.types import Overwrite

    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    thread_data = _make_thread_data(tmp_path)
    decoy_dir = tmp_path / "gateway-host-decoy"
    decoy_dir.mkdir()
    (decoy_dir / "photo.png").write_bytes(GIF_BYTES)

    mounts = [VolumeMountConfig(host_path=str(decoy_dir), container_path="/mnt/remote-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts)),
    )
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)

    downloads: list[str] = []
    acquire_calls: list[tuple[str, str | None, str | None]] = []

    class _WarmPoolProvider(SandboxProvider):
        def __init__(self) -> None:
            self._active = None

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(("sync", thread_id, user_id))
            self._active = _make_stub_remote_sandbox(reacquired_id, downloads)
            return self._active.id

        async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquire_calls.append(("async", thread_id, user_id))
            self._active = _make_stub_remote_sandbox(reacquired_id, downloads)
            return self._active.id

        def get(self, sandbox_id: str):
            return self._active if self._active is not None and sandbox_id == self._active.id else None

        def release(self, sandbox_id: str) -> None:
            self._active = None

    set_sandbox_provider(_WarmPoolProvider())
    try:
        runtime = SimpleNamespace(
            state={"thread_data": thread_data, "sandbox": {"sandbox_id": "remote-warm-1"}},
            context={"thread_id": "thread-1", "user_id": "user-1"},
            config={},
        )
        if use_async:
            result = await view_image_tool.coroutine(
                runtime=runtime,
                image_path="/mnt/remote-media/photo.png",
                tool_call_id="tc-reacquire-async",
            )
        else:
            result = view_image_tool.func(
                runtime=runtime,
                image_path="/mnt/remote-media/photo.png",
                tool_call_id="tc-reacquire-sync",
            )
    finally:
        reset_sandbox_provider()

    assert _message_content(result) == "Successfully read image"
    assert acquire_calls == [("async" if use_async else "sync", "thread-1", "user-1")]
    assert downloads == ["/mnt/remote-media/photo.png"]
    assert runtime.state["sandbox"] == {"sandbox_id": reacquired_id}
    if reacquired_id == "remote-warm-1":
        assert result.update["sandbox"] == {"sandbox_id": reacquired_id}
    else:
        assert isinstance(result.update["sandbox"], Overwrite)
        assert result.update["sandbox"].value == {"sandbox_id": reacquired_id}
    viewed = result.update["viewed_images"]["/mnt/remote-media/photo.png"]
    assert viewed["source_sandbox_id"] == reacquired_id
    assert viewed["actual_path"] == ""
    assert viewed["mime_type"] == "image/png"


def test_deerflow_client_two_turn_view_image_reacquires_after_warm_pool_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Across two checkpointed turns with a warm-pool-dropping provider, the second custom-mount image reacquires remotely and never reads the Gateway host decoy."""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import AppConfig
    from deerflow.config.blob_storage_config import BlobStorageConfig
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    # Gateway host directory contains decoy files that must NEVER be opened.
    decoy_dir = tmp_path / "gateway-host-media"
    decoy_dir.mkdir()
    decoy_png = b"\x89PNG\r\n\x1a\n" + b"DECOY-HOST-IMAGE"
    (decoy_dir / "img1.png").write_bytes(decoy_png)
    (decoy_dir / "img2.png").write_bytes(decoy_png)

    # Distinct valid PNG payloads served only by the remote sandbox.
    remote_img1 = PNG_BYTES
    remote_img2 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAEklEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

    mounts = [VolumeMountConfig(host_path=str(decoy_dir), container_path="/mnt/remote-media", read_only=True)]
    app_config = AppConfig(
        models=[
            ModelConfig(
                name="vision-model",
                display_name="Vision Model",
                use="langchain_openai:ChatOpenAI",
                model="vision-model",
                supports_vision=True,
                supports_thinking=False,
            )
        ],
        sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts),
        database=DatabaseConfig(backend="memory"),
    )
    paths = Paths(tmp_path / "deerflow-home")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.client.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)
    monkeypatch.setattr("deerflow.storage.manager.get_blob_storage_config", lambda: BlobStorageConfig(enabled=False))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    monkeypatch.setattr("deerflow.client.get_enabled_skills_for_config", lambda *args, **kwargs: [])

    original_open = open

    def _forbid_decoy_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and Path(file).resolve().is_relative_to(decoy_dir.resolve()):
            raise AssertionError(f"Gateway host decoy file must not be read: {file}")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _forbid_decoy_open)

    acquired: list[str | None] = []
    released: list[str] = []
    downloads: list[str] = []
    model_inputs: list[list] = []
    remote_files = {
        "/mnt/remote-media/img1.png": remote_img1,
        "/mnt/remote-media/img2.png": remote_img2,
    }

    class _WarmPoolDroppingProvider(SandboxProvider):
        def __init__(self) -> None:
            self._active = None

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            acquired.append(thread_id)
            self._active = _make_stub_remote_sandbox("remote-warm-id", downloads, files=remote_files)
            return self._active.id

        def get(self, sandbox_id: str):
            return self._active if self._active is not None and sandbox_id == self._active.id else None

        def release(self, sandbox_id: str) -> None:
            released.append(sandbox_id)
            self._active = None

    class _RecordingVisionModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            model_inputs.append(list(messages))
            return super()._generate(messages, *args, **kwargs)

    fake_model = _RecordingVisionModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "view_image", "args": {"image_path": "/mnt/remote-media/img1.png"}, "id": "call-img-1"}]),
            AIMessage(content="First image seen."),
            AIMessage(content="", tool_calls=[{"name": "view_image", "args": {"image_path": "/mnt/remote-media/img2.png"}, "id": "call-img-2"}]),
            AIMessage(content="Second image seen."),
        ]
    )
    monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: fake_model)

    set_sandbox_provider(_WarmPoolDroppingProvider())
    try:
        client = DeerFlowClient(
            checkpointer=InMemorySaver(),
            model_name="vision-model",
            thinking_enabled=False,
            system_prompt="You are a vision test assistant.",
            interaction_mode="autonomous",
        )
        ans1 = client.chat("Inspect /mnt/remote-media/img1.png", thread_id="thread-warm-pool")
        ans2 = client.chat("Now inspect /mnt/remote-media/img2.png", thread_id="thread-warm-pool")
    finally:
        reset_sandbox_provider()

    assert ans1 == "First image seen."
    assert ans2 == "Second image seen."
    assert acquired == ["thread-warm-pool", "thread-warm-pool"]
    assert released == ["remote-warm-id", "remote-warm-id"]
    assert "/mnt/remote-media/img2.png" in downloads

    expected_img2_url = "data:image/png;base64," + base64.b64encode(remote_img2).decode("ascii")
    second_turn_blocks = model_inputs[-1][-1].content
    second_turn_urls = [b["image_url"]["url"] for b in second_turn_blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert expected_img2_url in second_turn_urls


def test_view_image_remote_download_error_marks_tool_message_status_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing remote sandbox download_file must set status='error' on the returned ToolMessage."""
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig

    thread_data = _make_thread_data(tmp_path)
    mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr(
        "deerflow.config.get_app_config",
        lambda: SimpleNamespace(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts)),
    )

    downloads: list[str] = []
    remote = _make_stub_remote_sandbox("remote-err-1", downloads, download_error=OSError("remote download unavailable"))
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: SimpleNamespace(get=lambda sid: remote if sid == "remote-err-1" else None))

    runtime = SimpleNamespace(
        state={"thread_data": thread_data, "sandbox": {"sandbox_id": "remote-err-1"}},
        context={"thread_id": "thread-1"},
        config={},
    )
    result = view_image_tool.func(
        runtime=runtime,
        image_path="/mnt/remote-media/photo.png",
        tool_call_id="tc-remote-oserror",
    )

    msg = result.update["messages"][0]
    assert msg.status == "error"
    assert "Error reading image file: OSError: remote download unavailable" in msg.content
    assert "viewed_images" not in result.update


def test_deerflow_client_stream_marks_failed_remote_image_download_as_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DeerFlowClient.stream() must emit status='error' on messages-tuple tool events when remote download_file raises OSError."""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import AppConfig
    from deerflow.config.blob_storage_config import BlobStorageConfig
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.paths import Paths
    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig
    from deerflow.sandbox.sandbox_provider import SandboxProvider, reset_sandbox_provider, set_sandbox_provider

    mounts = [VolumeMountConfig(host_path="/nonexistent/docker-host/media", container_path="/mnt/remote-media", read_only=True)]
    app_config = AppConfig(
        models=[
            ModelConfig(
                name="vision-model",
                display_name="Vision Model",
                use="langchain_openai:ChatOpenAI",
                model="vision-model",
                supports_vision=True,
                supports_thinking=False,
            )
        ],
        sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider", mounts=mounts),
        database=DatabaseConfig(backend="memory"),
    )
    paths = Paths(tmp_path / "deerflow-home")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.client.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: [])
    monkeypatch.setattr("deerflow.storage.manager.get_blob_storage_config", lambda: BlobStorageConfig(enabled=False))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: None)
    monkeypatch.setattr("deerflow.client.get_enabled_skills_for_config", lambda *args, **kwargs: [])
    monkeypatch.setattr("deerflow.runtime.checkpointer.get_checkpointer", lambda: None)

    downloads: list[str] = []

    class _FailingDownloadProvider(SandboxProvider):
        def __init__(self) -> None:
            self._sandbox = _make_stub_remote_sandbox("remote-err-stream", downloads, download_error=OSError("remote download unavailable"))

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            return self._sandbox.id

        def get(self, sandbox_id: str):
            return self._sandbox if sandbox_id == self._sandbox.id else None

        def release(self, sandbox_id: str) -> None:
            pass

    class _VisionModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    fake_model = _VisionModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "view_image", "args": {"image_path": "/mnt/remote-media/photo.png"}, "id": "call-err-1"}]),
            AIMessage(content="Could not read image."),
        ]
    )
    monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: fake_model)

    set_sandbox_provider(_FailingDownloadProvider())
    try:
        client = DeerFlowClient(
            model_name="vision-model",
            thinking_enabled=False,
            system_prompt="You are a vision test assistant.",
            interaction_mode="autonomous",
        )
        events = list(client.stream("Inspect /mnt/remote-media/photo.png", thread_id="thread-download-err"))
    finally:
        reset_sandbox_provider()

    tool_events = [e for e in events if e.type == "messages-tuple" and e.data.get("type") == "tool" and e.data.get("name") == "view_image"]
    assert len(tool_events) == 1
    assert tool_events[0].data["status"] == "error"
    assert "Error reading image file: OSError: remote download unavailable" in tool_events[0].data["content"]
