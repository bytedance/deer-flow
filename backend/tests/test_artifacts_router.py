import asyncio
import hashlib
import logging
import os
import stat
import threading
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from _router_auth_helpers import call_unwrapped, make_authed_test_app
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import FileResponse

import app.gateway.routers.artifacts as artifacts_router
from app.gateway.artifact_archive import build_artifact_archive
from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE
from deerflow.config.paths import Paths, make_safe_user_id
from deerflow.sandbox.lease import get_sandbox_lease_manager

# Browsers render any XML MIME type as a document, so an XHTML-namespaced
# script in a plain .xml file runs in the application origin as well.
XHTML_SCRIPT_XML = '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><script>alert("xss")</script></html>'

ACTIVE_ARTIFACT_CASES = [
    ("poc.html", "<html><body><script>alert('xss')</script></body></html>"),
    ("page.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>hello</body></html>'),
    ("image.svg", '<svg xmlns="http://www.w3.org/2000/svg"><script>alert("xss")</script></svg>'),
    ("report.xml", XHTML_SCRIPT_XML),
    ("transform.xsl", XHTML_SCRIPT_XML),
    ("graph.rdf", XHTML_SCRIPT_XML),
]


def _make_request(query_string: bytes = b"") -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": query_string})


def test_get_artifact_reads_utf8_text_file_on_windows_locale(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    text = "Curly quotes: \u201cutf8\u201d"
    artifact_path.write_text(text, encoding="utf-8")

    original_read_text = Path.read_text

    def reject_artifact_read_text(self, *args, **kwargs):
        if self == artifact_path:
            pytest.fail("text files must stream")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_artifact_read_text)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt")

    assert response.text == text
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["accept-ranges"] == "bytes"


def test_get_artifact_reads_shared_viewed_image_blob_when_local_path_is_missing(tmp_path, monkeypatch) -> None:
    """A second Gateway can serve an image from its shared blob ref without the writer's disk."""
    from deerflow.storage import BlobRef

    image_bytes = b"\x89PNG\r\n\x1a\nimage"
    virtual_path = "/mnt/user-data/outputs/chart.png"
    digest = hashlib.sha256(image_bytes).hexdigest()
    blob_ref = BlobRef(sha256=digest, size=len(image_bytes), kind="viewed-image", content_type="image/png")
    absent_on_reader = tmp_path / "writer-only" / "chart.png"
    monkeypatch.setattr(
        artifacts_router,
        "resolve_thread_virtual_path",
        lambda _thread_id, _path, user_id=None: absent_on_reader,
    )

    from app.gateway import services

    class Accessor:
        async def aget(self, _config):
            return SimpleNamespace(
                values={
                    "viewed_images": {
                        virtual_path: {
                            "actual_path": str(absent_on_reader),
                            "mime_type": "image/png",
                            "size": len(image_bytes),
                            "sha256": digest,
                            "blob_ref": blob_ref.model_dump(mode="json"),
                        }
                    }
                }
            )

    async def build_accessor(_request, *, thread_id):
        assert thread_id == "thread-1"
        return Accessor(), {"configurable": {"thread_id": thread_id}}

    monkeypatch.setattr(services, "build_thread_checkpoint_state_accessor", build_accessor)

    class SharedStore:
        def get_bytes(self, requested_ref):
            assert requested_ref == blob_ref
            return image_bytes

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: SharedStore())

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = f"/api/threads/thread-1/artifacts/{virtual_path.lstrip('/')}"
    with TestClient(app) as client:
        response = client.get(url)

    assert response.status_code == 200
    assert response.content == image_bytes
    assert response.headers["content-type"] == "image/png"
    assert response.headers["ETag"] == f'"{digest}"'

    with TestClient(app) as client:
        ranged = client.get(url, headers={"Range": "bytes=1-3", "If-Range": f'"{digest}"'})
    assert ranged.status_code == 206
    assert ranged.content == image_bytes[1:4]
    assert ranged.headers["Content-Range"] == f"bytes 1-3/{len(image_bytes)}"


def test_get_artifact_rejects_checkpoint_image_blob_metadata_mismatch(tmp_path, monkeypatch) -> None:
    from deerflow.storage import BlobRef

    image_bytes = b"\x89PNG\r\n\x1a\nimage"
    virtual_path = "/mnt/user-data/outputs/chart.png"
    actual_digest = hashlib.sha256(image_bytes).hexdigest()
    wrong_digest = hashlib.sha256(b"different bytes").hexdigest()
    blob_ref = BlobRef(sha256=actual_digest, size=len(image_bytes), kind="viewed-image", content_type="image/png")
    absent_on_reader = tmp_path / "writer-only" / "chart.png"
    monkeypatch.setattr(
        artifacts_router,
        "resolve_thread_virtual_path",
        lambda _thread_id, _path, user_id=None: absent_on_reader,
    )

    from app.gateway import services

    class Accessor:
        async def aget(self, _config):
            return SimpleNamespace(
                values={
                    "viewed_images": {
                        virtual_path: {
                            "mime_type": "image/png",
                            "size": len(image_bytes),
                            "sha256": wrong_digest,
                            "blob_ref": blob_ref.model_dump(mode="json"),
                        }
                    }
                }
            )

    async def build_accessor(_request, *, thread_id):
        return Accessor(), {"configurable": {"thread_id": thread_id}}

    monkeypatch.setattr(services, "build_thread_checkpoint_state_accessor", build_accessor)

    class MustNotReadStore:
        def get_bytes(self, _requested_ref):
            pytest.fail("checkpoint metadata must be validated before reading a blob")

    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", lambda: MustNotReadStore())

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get(f"/api/threads/thread-1/artifacts/{virtual_path.lstrip('/')}")
    assert response.status_code == 404
    assert "Artifact not found" in response.json()["detail"]


@pytest.mark.parametrize(
    ("record_state", "internal", "owner_header", "expected_status"),
    [
        ("owned", False, None, 200),
        ("foreign", False, None, 404),
        ("deleted", False, None, 404),
        ("missing", False, None, 404),
        ("deleted", True, "owner", 404),
        ("foreign", True, "owner", 200),
        ("foreign", False, "owner", 404),
        ("shared", False, None, 200),
    ],
)
def test_shared_image_blob_requires_existing_thread_access(tmp_path, monkeypatch, record_state, internal, owner_header, expected_status):
    from langgraph.store.memory import InMemoryStore

    from app.gateway import services
    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
    from deerflow.storage import BlobRef

    image_bytes = b"\x89PNG\r\n\x1a\nprivate image"
    virtual_path = "/mnt/user-data/outputs/private.png"
    ref = BlobRef(sha256=hashlib.sha256(image_bytes).hexdigest(), size=len(image_bytes), kind="viewed-image", content_type="image/png")
    thread_store = MemoryThreadMetaStore(InMemoryStore())
    if record_state != "missing":
        owner = "reader" if record_state == "owned" else None if record_state == "shared" else "owner"
        asyncio.run(thread_store.create("thread-1", user_id=owner))
        if record_state == "deleted":
            # Checkpoint cleanup can fail independently of metadata deletion.
            asyncio.run(thread_store.delete("thread-1", user_id=owner))

    metadata_reads, blob_reads, store_probes = [], [], []

    class Accessor:
        async def aget(self, _config):
            metadata_reads.append(True)
            return SimpleNamespace(values={"viewed_images": {virtual_path: {"mime_type": "image/png", "size": len(image_bytes), "sha256": ref.sha256, "blob_ref": ref.model_dump(mode="json")}}})

    async def build_accessor(_request, *, thread_id):
        assert thread_id == "thread-1"
        return Accessor(), {"configurable": {"thread_id": thread_id}}

    class SharedStore:
        def get_bytes(self, requested_ref):
            blob_reads.append(requested_ref)
            return image_bytes

    def get_store():
        store_probes.append(True)
        return SharedStore()

    monkeypatch.setattr(services, "build_thread_checkpoint_state_accessor", build_accessor)
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", get_store)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda *_args, **_kwargs: tmp_path / "absent.png")
    user = SimpleNamespace(id="reader", system_role=INTERNAL_SYSTEM_ROLE if internal else "user")
    app = make_authed_test_app(user_factory=lambda: user)
    app.state.thread_store = thread_store
    app.include_router(artifacts_router.router)
    headers = {INTERNAL_OWNER_USER_ID_HEADER_NAME: owner_header} if owner_header else {}
    with TestClient(app) as client:
        response = client.get(f"/api/threads/thread-1/artifacts/{virtual_path.lstrip('/')}", headers=headers)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.content == image_bytes
        assert blob_reads == [ref]
        assert metadata_reads == [True]
        assert store_probes == [True]
    else:
        assert not metadata_reads
        assert not blob_reads
        assert not store_probes


@pytest.fixture
def shared_image_blob_request(tmp_path, monkeypatch):
    from app.gateway import services
    from deerflow.storage import BlobRef

    payload = b"\x89PNG\r\n\x1a\nimage"
    virtual_path = "/mnt/user-data/outputs/chart.png"
    ref = BlobRef(sha256=hashlib.sha256(payload).hexdigest(), size=len(payload), kind="viewed-image", content_type="image/png")
    metadata = {"mime_type": "image/png", "size": len(payload), "sha256": ref.sha256, "blob_ref": ref.model_dump(mode="json")}
    accessor = SimpleNamespace(aget=AsyncMock(return_value=SimpleNamespace(values={"viewed_images": {virtual_path: metadata}})))
    build_accessor = AsyncMock(return_value=(accessor, {"configurable": {"thread_id": "thread-1"}}))
    monkeypatch.setattr(services, "build_thread_checkpoint_state_accessor", build_accessor)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda *_args, **_kwargs: tmp_path / "absent.png")
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, url=f"/api/threads/thread-1/artifacts/{virtual_path.lstrip('/')}", build_accessor=build_accessor, accessor=accessor, ref=ref, payload=payload)


def test_disabled_blob_storage_skips_checkpoint_reads(shared_image_blob_request, monkeypatch):
    scenario = shared_image_blob_request
    get_store = Mock(return_value=None)
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", get_store)

    response = scenario.client.get(scenario.url)

    assert response.status_code == 404
    assert "Artifact not found" in response.json()["detail"]
    get_store.assert_called_once_with()
    scenario.build_accessor.assert_not_awaited()
    scenario.accessor.aget.assert_not_awaited()


@pytest.mark.parametrize("failure_stage", ["initialize", "read"])
def test_shared_image_blob_store_failures_warn_without_details(shared_image_blob_request, monkeypatch, caplog, failure_stage):
    from deerflow.storage import BlobReadError

    scenario = shared_image_blob_request
    private_detail = "sensitive-backend-detail-not-for-logs"
    error = RuntimeError(private_detail) if failure_stage == "initialize" else BlobReadError(private_detail)
    read_blob = Mock(side_effect=error)
    get_store = Mock(side_effect=error) if failure_stage == "initialize" else Mock(return_value=SimpleNamespace(get_bytes=read_blob))
    monkeypatch.setattr("deerflow.storage.get_blob_store_if_enabled", get_store)

    with caplog.at_level(logging.WARNING, logger=artifacts_router.__name__):
        response = scenario.client.get(scenario.url)

    assert response.status_code == 404
    records = [record for record in caplog.records if record.name == artifacts_router.__name__ and record.levelno == logging.WARNING]
    assert len(records) == 1
    assert records[0].getMessage() == f"Could not resolve viewed-image blob for thread artifact ({type(error).__name__})"
    assert private_detail not in caplog.text
    assert private_detail not in response.text
    get_store.assert_called_once_with()
    if failure_stage == "initialize":
        scenario.build_accessor.assert_not_awaited()
    else:
        read_blob.assert_called_once_with(scenario.ref)


def test_local_artifact_keeps_legacy_missing_thread_access(tmp_path, monkeypatch):
    from langgraph.store.memory import InMemoryStore

    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore

    local_file = tmp_path / "legacy.txt"
    local_file.write_text("legacy local artifact", encoding="utf-8")
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda *_args, **_kwargs: local_file)
    app = make_authed_test_app()
    app.state.thread_store = MemoryThreadMetaStore(InMemoryStore())
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get("/api/threads/legacy-thread/artifacts/mnt/user-data/outputs/legacy.txt")
    assert response.status_code == 200
    assert response.text == "legacy local artifact"


@asynccontextmanager
async def _allow_artifact_write(*_args, **_kwargs):
    yield


class _MountedSandboxProvider:
    uses_thread_data_mounts = True


class _RemoteSandbox:
    def __init__(self, *, fail_next_update: bool = False) -> None:
        self.updates: list[tuple[str, bytes]] = []
        self.fail_next_update = fail_next_update
        self.released_scopes: list[str] = []

    def update_file(self, path: str, content: bytes) -> None:
        if self.fail_next_update:
            self.fail_next_update = False
            raise RuntimeError("sandbox sync failed")
        self.updates.append((path, content))

    def release_command_scope(self, scope_id: str) -> None:
        self.released_scopes.append(scope_id)


class _RemoteSandboxProvider:
    uses_thread_data_mounts = False

    def __init__(self, *, fail_next_update: bool = False) -> None:
        self.sandbox = _RemoteSandbox(fail_next_update=fail_next_update)
        self.released: list[str] = []

    async def acquire_async(self, _thread_id: str, *, user_id: str | None = None) -> str:
        return "sandbox-1"

    def get(self, sandbox_id: str):
        assert sandbox_id == "sandbox-1"
        return self.sandbox

    def release(self, sandbox_id: str) -> None:
        self.released.append(sandbox_id)


def _artifact_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("mutation", ["grow", "replace"])
def test_load_editable_artifact_bounds_read_after_size_probe(tmp_path, monkeypatch, mutation) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"before")
    limit = artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES
    oversized = b"x" * (2 * limit)
    replacement_path = tmp_path / "replacement.txt"
    replacement_path.write_bytes(oversized)
    original_lstat = os.lstat
    original_open = Path.open
    read_calls = []
    handles = []

    def mutate_after_size_probe(path, *args, **kwargs):
        file_stat = original_lstat(path, *args, **kwargs)
        if Path(path) == artifact_path:
            if mutation == "grow":
                artifact_path.write_bytes(oversized)
            else:
                os.replace(replacement_path, artifact_path)
        return file_stat

    class RecordingReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            content = self.handle.read(size)
            read_calls.append((size, len(content)))
            return content

    def record_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        if path == artifact_path and mode == "rb":
            handles.append(handle)
            return RecordingReader(handle)
        return handle

    monkeypatch.setattr(os, "lstat", mutate_after_size_probe)
    monkeypatch.setattr(Path, "open", record_open)
    with pytest.raises(HTTPException) as exc_info:
        artifacts_router._load_editable_artifact(artifact_path, "mnt/user-data/outputs/note.txt", _artifact_sha256("before"))

    assert exc_info.value.status_code == 413
    assert read_calls == [(limit + 1, limit + 1)]
    assert all(handle.closed for handle in handles)


@pytest.mark.parametrize("size", [0, 6, artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES])
def test_load_editable_artifact_accepts_text_up_to_size_limit(tmp_path, size) -> None:
    artifact_path = tmp_path / "note.txt"
    content = b"x" * size
    artifact_path.write_bytes(content)

    loaded, file_stat = artifacts_router._load_editable_artifact(artifact_path, "mnt/user-data/outputs/note.txt", hashlib.sha256(content).hexdigest())

    assert loaded == content
    assert file_stat.st_size == size


def _patch_artifact_update_dependencies(monkeypatch, artifact_path: Path, provider=None) -> None:
    monkeypatch.setattr(artifacts_router, "resolve_outputs_confined_path", lambda _thread_id, _path, user_id=None: artifact_path)
    monkeypatch.setattr(artifacts_router, "reserve_artifact_write", _allow_artifact_write)
    monkeypatch.setattr(artifacts_router, "get_sandbox_provider", lambda: provider or _MountedSandboxProvider())


def test_update_artifact_replaces_utf8_text_atomically(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    artifact_path.chmod(0o600)
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)

    response = asyncio.run(
        call_unwrapped(
            artifacts_router.update_artifact,
            "thread-1",
            "mnt/user-data/outputs/note.txt",
            artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
            _make_request(),
        )
    )

    assert artifact_path.read_text(encoding="utf-8") == "after"
    assert response.path == "/mnt/user-data/outputs/note.txt"
    assert response.sha256 == _artifact_sha256("after")
    assert response.size == len(b"after")
    if hasattr(artifacts_router.os, "fchmod"):
        replacement_mode = stat.S_IMODE(artifact_path.stat().st_mode)
        assert replacement_mode == 0o660
        assert not replacement_mode & stat.S_IWOTH


def test_update_artifact_replaces_when_fchmod_is_unavailable(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)
    monkeypatch.delattr(artifacts_router.os, "fchmod", raising=False)

    response = asyncio.run(
        call_unwrapped(
            artifacts_router.update_artifact,
            "thread-1",
            "mnt/user-data/outputs/note.txt",
            artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
            _make_request(),
        )
    )

    assert artifact_path.read_text(encoding="utf-8") == "after"
    assert response.sha256 == _artifact_sha256("after")


def test_update_artifact_rejects_stale_revision_without_changing_file(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("agent version", encoding="utf-8")
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="user version", expected_sha256=_artifact_sha256("old version")),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 412
    assert artifact_path.read_text(encoding="utf-8") == "agent version"


def test_update_artifact_rejects_non_output_path(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/workspace/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 400
    assert artifact_path.read_text(encoding="utf-8") == "before"


_REAL_PATHS_THREAD_ID = "thread-1"
_REAL_PATHS_USER_ID = "user-1"


def _patch_real_thread_paths(monkeypatch, tmp_path: Path, provider=None) -> tuple[Path, Path]:
    """Route ``update_artifact`` through the real virtual-path resolver rooted at *tmp_path*.

    The other update tests stub ``resolve_outputs_confined_path`` so they never
    exercise the outputs confinement; these tests need the real thread layout.
    Returns the thread's ``outputs`` and ``uploads`` host directories.
    """
    paths = Paths(tmp_path)
    monkeypatch.setattr("app.gateway.path_utils.get_paths", lambda: paths)
    monkeypatch.setattr(artifacts_router, "get_effective_user_id", lambda: _REAL_PATHS_USER_ID)
    monkeypatch.setattr(artifacts_router, "get_trusted_internal_owner_user_id", lambda _request: None)
    monkeypatch.setattr(artifacts_router, "reserve_artifact_write", _allow_artifact_write)
    monkeypatch.setattr(artifacts_router, "get_sandbox_provider", lambda: provider or _MountedSandboxProvider())

    outputs = paths.sandbox_outputs_dir(_REAL_PATHS_THREAD_ID, user_id=_REAL_PATHS_USER_ID)
    uploads = paths.sandbox_uploads_dir(_REAL_PATHS_THREAD_ID, user_id=_REAL_PATHS_USER_ID)
    outputs.mkdir(parents=True)
    uploads.mkdir(parents=True)
    return outputs, uploads


def _update_artifact_via_handler(path: str, *, current: str, content: str):
    return asyncio.run(
        call_unwrapped(
            artifacts_router.update_artifact,
            _REAL_PATHS_THREAD_ID,
            path,
            artifacts_router.ArtifactUpdateRequest(content=content, expected_sha256=_artifact_sha256(current)),
            _make_request(),
        )
    )


def test_update_artifact_rejects_dot_dot_escape_from_outputs(tmp_path, monkeypatch) -> None:
    # The outputs-only guard used to be a string-prefix check on the raw path,
    # so ``outputs/../uploads/...`` passed it and the resolver only confines to
    # ``user-data/`` — letting PUT overwrite a sibling upload.
    _, uploads = _patch_real_thread_paths(monkeypatch, tmp_path)
    victim = uploads / "victim.txt"
    victim.write_text("before", encoding="utf-8")

    with pytest.raises(HTTPException) as exc_info:
        _update_artifact_via_handler("mnt/user-data/outputs/../uploads/victim.txt", current="before", content="after")

    assert exc_info.value.status_code == 400
    assert victim.read_text(encoding="utf-8") == "before"


def test_update_artifact_rejects_percent_encoded_dot_dot_over_http(tmp_path, monkeypatch) -> None:
    # Browsers and HTTP clients collapse a literal ``..`` before sending, but
    # ``%2e%2e`` reaches the route intact and Starlette decodes it to ``..``.
    _, uploads = _patch_real_thread_paths(monkeypatch, tmp_path)
    victim = uploads / "victim.txt"
    victim.write_text("before", encoding="utf-8")

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.put(
            f"/api/threads/{_REAL_PATHS_THREAD_ID}/artifacts/mnt/user-data/outputs/%2e%2e/uploads/victim.txt",
            json={"content": "after", "expected_sha256": _artifact_sha256("before")},
        )

    assert response.status_code == 400
    assert victim.read_text(encoding="utf-8") == "before"


def test_update_artifact_rejects_symlink_escaping_outputs(tmp_path, monkeypatch) -> None:
    outputs, uploads = _patch_real_thread_paths(monkeypatch, tmp_path)
    victim = uploads / "victim.txt"
    victim.write_text("before", encoding="utf-8")
    link = outputs / "linked.txt"
    try:
        link.symlink_to(victim)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")

    with pytest.raises(HTTPException) as exc_info:
        _update_artifact_via_handler("mnt/user-data/outputs/linked.txt", current="before", content="after")

    assert exc_info.value.status_code == 400
    assert victim.read_text(encoding="utf-8") == "before"


def test_update_artifact_normalizes_dot_segments_before_syncing(tmp_path, monkeypatch) -> None:
    provider = _RemoteSandboxProvider()
    outputs, _ = _patch_real_thread_paths(monkeypatch, tmp_path, provider=provider)
    artifact_path = outputs / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")

    response = _update_artifact_via_handler("mnt/user-data/outputs/./nested/../note.txt", current="before", content="after")

    assert artifact_path.read_text(encoding="utf-8") == "after"
    assert response.path == "/mnt/user-data/outputs/note.txt"
    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"after")]


def test_update_artifact_rejects_binary_file(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "blob.bin"
    artifact_path.write_bytes(b"before\x00binary")
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/blob.bin",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=hashlib.sha256(b"before\x00binary").hexdigest()),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 415


def test_update_artifact_syncs_non_mounted_sandbox(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider()
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    asyncio.run(
        call_unwrapped(
            artifacts_router.update_artifact,
            "thread-1",
            "mnt/user-data/outputs/note.txt",
            artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
            _make_request(),
        )
    )

    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"after")]
    assert provider.released == ["sandbox-1"]
    assert artifact_path.read_text(encoding="utf-8") == "after"


def test_update_artifact_does_not_release_under_active_execution_lease(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider()
    manager = get_sandbox_lease_manager(provider)
    manager.retain(
        "active-agent",
        "sandbox-1",
        thread_id="thread-1",
        user_id="default",
    )
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    asyncio.run(
        call_unwrapped(
            artifacts_router.update_artifact,
            "thread-1",
            "mnt/user-data/outputs/note.txt",
            artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
            _make_request(),
        )
    )

    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"after")]
    assert manager.binding_for("active-agent") == "sandbox-1"
    assert provider.released == []

    manager.release("active-agent")
    assert provider.released == ["sandbox-1"]


def test_update_artifact_releases_sandbox_when_initial_sync_fails(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider(fail_next_update=True)
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 500
    assert provider.released == ["sandbox-1"]
    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"before")]
    assert artifact_path.read_text(encoding="utf-8") == "before"


def test_update_artifact_rolls_back_remote_when_local_replace_fails(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider()
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    def fail_replace(*_args, **_kwargs) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(artifacts_router, "_replace_artifact_atomically", fail_replace)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 500
    assert provider.sandbox.updates == [
        ("/mnt/user-data/outputs/note.txt", b"after"),
        ("/mnt/user-data/outputs/note.txt", b"before"),
    ]
    assert provider.released == ["sandbox-1"]
    assert artifact_path.read_text(encoding="utf-8") == "before"


def test_update_artifact_cancellation_drains_remote_sync_before_releasing_write(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider()
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    sync_started = threading.Event()
    allow_sync = threading.Event()
    sync_finished = threading.Event()
    original_sync = artifacts_router._sync_artifact_to_sandbox

    def blocking_sync(sandbox, virtual_path: str, content: bytes) -> None:
        if content == b"after":
            sync_started.set()
            assert allow_sync.wait(timeout=10)
        try:
            original_sync(sandbox, virtual_path, content)
        finally:
            if content == b"after":
                sync_finished.set()

    monkeypatch.setattr(artifacts_router, "_sync_artifact_to_sandbox", blocking_sync)

    async def run_cancelled_update() -> None:
        task = asyncio.create_task(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )
        assert await asyncio.to_thread(sync_started.wait, 10)
        task.cancel()
        allow_sync.set()
        assert await asyncio.to_thread(sync_finished.wait, 10)
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_cancelled_update())

    # The coherent final remote/host state is the regression oracle. Merely
    # observing that the task is still pending after one loop turn is not:
    # the old rollback/release path also needed additional scheduling turns.
    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"after")]
    assert artifact_path.read_text(encoding="utf-8") == "after"


def test_update_artifact_logs_primary_failure_when_cancelled_commit_fails(tmp_path, monkeypatch, caplog) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    provider = _RemoteSandboxProvider()
    _patch_artifact_update_dependencies(monkeypatch, artifact_path, provider)

    sync_started = threading.Event()
    allow_sync = threading.Event()
    original_sync = artifacts_router._sync_artifact_to_sandbox

    def blocking_failing_sync(sandbox, virtual_path: str, content: bytes) -> None:
        if content == b"after":
            sync_started.set()
            assert allow_sync.wait(timeout=10)
            raise RuntimeError("sandbox sync failed after cancellation")
        original_sync(sandbox, virtual_path, content)

    monkeypatch.setattr(artifacts_router, "_sync_artifact_to_sandbox", blocking_failing_sync)
    caplog.set_level("ERROR", logger=artifacts_router.logger.name)

    async def run_cancelled_failure() -> None:
        task = asyncio.create_task(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )
        assert await asyncio.to_thread(sync_started.wait, 10)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()

        allow_sync.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_cancelled_failure())

    assert provider.sandbox.updates == [("/mnt/user-data/outputs/note.txt", b"before")]
    assert provider.released == ["sandbox-1"]
    assert artifact_path.read_text(encoding="utf-8") == "before"
    assert any("Failed to commit artifact update before rollback" in record.getMessage() and record.exc_info is not None for record in caplog.records)


def test_update_artifact_rejects_oversized_content(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(
                    content="x" * (artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES + 1),
                    expected_sha256=_artifact_sha256("before"),
                ),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 413
    assert artifact_path.read_text(encoding="utf-8") == "before"


def test_update_artifact_reports_active_run_conflict(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("before", encoding="utf-8")
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    @asynccontextmanager
    async def reject_artifact_write(*_args, **_kwargs):
        raise artifacts_router.ConflictError("active run")
        yield

    monkeypatch.setattr(artifacts_router, "reserve_artifact_write", reject_artifact_write)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            call_unwrapped(
                artifacts_router.update_artifact,
                "thread-1",
                "mnt/user-data/outputs/note.txt",
                artifacts_router.ArtifactUpdateRequest(content="after", expected_sha256=_artifact_sha256("before")),
                _make_request(),
            )
        )

    assert exc_info.value.status_code == 409
    assert artifact_path.read_text(encoding="utf-8") == "before"


def test_get_artifact_text_preview_supports_bounded_range_requests(tmp_path, monkeypatch) -> None:
    payload = ("0123456789abcdef" * 131_072).encode()
    artifact_path = tmp_path / "large.txt"
    artifact_path.write_bytes(payload)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        preview = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/large.txt",
            headers={"Range": "bytes=0-1048575"},
        )
        invalid = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/large.txt",
            headers={"Range": f"bytes={len(payload)}-"},
        )

    assert preview.status_code == 206
    assert preview.content == payload[:1_048_576]
    assert preview.headers["content-range"] == f"bytes 0-1048575/{len(payload)}"
    assert preview.headers["content-disposition"].startswith("inline;")
    assert preview.headers["x-content-type-options"] == "nosniff"
    assert invalid.status_code == 416
    assert invalid.headers["content-range"] == f"bytes */{len(payload)}"


def test_get_artifact_inline_text_returns_sha256_etag(tmp_path, monkeypatch) -> None:
    payload = b"hello artifact world"
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(payload)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt")

    assert response.status_code == 200
    expected = hashlib.sha256(payload).hexdigest()
    assert response.headers.get("etag") == f'"{expected}"'


def _replace_preserving_artifact_mtime(path: Path, content: bytes) -> None:
    before = path.stat()
    staged = path.with_name("replacement.part")
    staged.write_bytes(content)
    os.utime(staged, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(staged, path)
    after = path.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_ino != before.st_ino


@pytest.mark.parametrize(
    ("filename", "query", "request_headers", "disposition", "expected_status"),
    [
        ("note.txt", "", {}, "inline", 200),
        ("note.txt", "", {"Range": "bytes=0-2"}, "inline", 206),
        ("note.txt", "?download=true", {}, "attachment", 200),
        ("page.html", "", {}, "attachment", 200),
    ],
)
def test_artifact_etag_tracks_external_atomic_replacement(tmp_path, monkeypatch, filename, query, request_headers, disposition, expected_status) -> None:
    artifact_path = tmp_path / filename
    old, new = b"old report", b"new report"
    artifact_path.write_bytes(old)
    artifacts_router._sha256_of_file_cached.cache_clear()
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = f"/api/threads/thread-1/artifacts/mnt/user-data/outputs/{filename}{query}"

    with TestClient(app) as client:
        first = client.get(url)
        assert first.content == old
        assert first.headers["etag"] == f'"{hashlib.sha256(old).hexdigest()}"'
        _replace_preserving_artifact_mtime(artifact_path, new)
        second = client.get(url, headers=request_headers)

    assert second.status_code == expected_status
    assert second.content == (new[:3] if request_headers else new)
    assert second.headers["etag"] == f'"{hashlib.sha256(new).hexdigest()}"'
    assert second.headers["content-disposition"].startswith(f"{disposition};")
    if request_headers:
        assert second.headers["content-range"] == f"bytes 0-2/{len(new)}"


def test_refreshed_artifact_etag_can_be_used_to_save(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"old report")
    artifacts_router._sha256_of_file_cached.cache_clear()
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt"

    with TestClient(app) as client:
        previous = client.get(url)
        _replace_preserving_artifact_mtime(artifact_path, b"new report")
        refreshed = client.get(url)
        rejected = client.put(url, json={"content": "user edit", "expected_sha256": previous.headers["etag"].strip('"')})
        saved = client.put(url, json={"content": "user edit", "expected_sha256": refreshed.headers["etag"].strip('"')})

    assert rejected.status_code == 412
    assert saved.status_code == 200
    assert artifact_path.read_bytes() == b"user edit"
    assert saved.json()["sha256"] == hashlib.sha256(b"user edit").hexdigest()


def test_replaced_artifact_rejects_previous_if_range_validator(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"old report")
    artifacts_router._sha256_of_file_cached.cache_clear()
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt"

    with TestClient(app) as client:
        first = client.get(url)
        _replace_preserving_artifact_mtime(artifact_path, b"new report")
        response = client.get(url, headers={"Range": "bytes=0-2", "If-Range": first.headers["etag"]})

    assert response.status_code == 200
    assert response.content == b"new report"
    assert "content-range" not in response.headers
    assert response.headers["etag"] == f'"{hashlib.sha256(b"new report").hexdigest()}"'


@pytest.mark.parametrize("ranges", ["bytes=4-9", "bytes=0-1,4-5"], ids=["single", "multipart"])
@pytest.mark.parametrize(
    "copy_before_stream",
    [pytest.param(False, marks=pytest.mark.skipif(os.name == "nt", reason="Windows requires a private response copy")), True],
    ids=["descriptor", "private-copy"],
)
def test_if_range_stream_keeps_the_validated_artifact_generation(tmp_path, monkeypatch, ranges, copy_before_stream) -> None:
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    artifact_path = outputs / "note.txt"
    original = b"old lesson"
    artifact_path.write_bytes(original)
    artifacts_router._sha256_of_file_cached.cache_clear()
    monkeypatch.setattr(artifacts_router, "_ARTIFACT_COPY_BEFORE_STREAM", copy_before_stream)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt"

    replace_after_headers = False
    replacement_confirmed = False

    async def replace_between_headers_and_body(scope, receive, send):
        async def send_and_replace(message):
            nonlocal replacement_confirmed
            await send(message)
            if replace_after_headers and message["type"] == "http.response.start":
                archive = await asyncio.to_thread(build_artifact_archive, outputs, ["mnt/user-data/outputs/note.txt"], user_data_dir=tmp_path)
                with archive.file, zipfile.ZipFile(archive.file) as zipped:
                    assert zipped.read("note.txt") == original
                _replace_preserving_artifact_mtime(artifact_path, b"new slides")
                replacement_confirmed = True

        await app(scope, receive, send_and_replace)

    with TestClient(replace_between_headers_and_body) as client:
        first = client.get(url)
        replace_after_headers = True
        resumed = client.get(url, headers={"Range": ranges, "If-Range": first.headers["etag"]})

    assert replacement_confirmed
    assert artifact_path.read_bytes() == b"new slides"
    assert resumed.status_code == 206
    assert resumed.headers["etag"] == first.headers["etag"]
    assert int(resumed.headers["content-length"]) == len(resumed.content)
    if ranges == "bytes=4-9":
        assert resumed.content == b"lesson"
        assert resumed.headers["content-range"] == "bytes 4-9/10"
    else:
        media_type, _, boundary = resumed.headers["content-type"].partition("; boundary=")
        assert media_type == "multipart/byteranges" and boundary
        parts = []
        for start, end in [(0, 2), (4, 6)]:
            part_header = f"--{boundary}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Range: bytes {start}-{end - 1}/10\r\n\r\n"
            parts.append(part_header.encode("ascii") + original[start:end] + b"\r\n")
        assert resumed.content == b"".join(parts) + f"--{boundary}--".encode("ascii")
    assert list(outputs.iterdir()) == [artifact_path]


@pytest.mark.parametrize("stage", ["_prepare_artifact_stream", "_copy_artifact_ranges"])
def test_cancelled_artifact_response_drains_file_ownership(tmp_path, monkeypatch, stage) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"original")
    monkeypatch.setattr(artifacts_router, "_ARTIFACT_COPY_BEFORE_STREAM", True)
    worker = getattr(artifacts_router, stage)
    release_worker = threading.Event()
    handles = []

    async def exercise():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        finished = asyncio.Event()

        def gated_worker(*args):
            result = worker(*args)
            handles.append(result[0] if stage == "_prepare_artifact_stream" else result)
            loop.call_soon_threadsafe(started.set)
            try:
                assert release_worker.wait(5)
                return result
            finally:
                loop.call_soon_threadsafe(finished.set)

        async def send(_message):
            pytest.fail("Cancellation before preparation completes must send no headers or body")

        monkeypatch.setattr(artifacts_router, stage, gated_worker)
        response = artifacts_router._ArtifactFileResponse(artifact_path)
        scope = {"type": "http", "method": "GET", "headers": [(b"range", b"bytes=1-2")]}
        task = asyncio.create_task(response(scope, AsyncMock(), send))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release_worker.set()
            if started.is_set():
                await asyncio.wait_for(finished.wait(), timeout=5)
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert len(handles) == 1 and handles[0].closed
        assert artifact_path.stat().st_nlink == 1

    asyncio.run(exercise())


def test_pinned_digest_cannot_populate_another_artifacts_cache_key(tmp_path, monkeypatch) -> None:
    first = tmp_path / "first.txt"
    other = tmp_path / "other.txt"
    first.write_bytes(b"first file")
    other.write_bytes(b"other file")
    cached = artifacts_router._sha256_of_file_cached
    cached.cache_clear()

    def nested_lookup(path, *metadata):
        if path == str(first):
            assert artifacts_router._sha256_of_file(other) == hashlib.sha256(b"other file").hexdigest()
        return cached(path, *metadata)

    monkeypatch.setattr(artifacts_router, "_sha256_of_file_cached", nested_lookup)
    with first.open("rb") as handle:
        handle.seek(2)
        assert artifacts_router._artifact_etag_from_handle(first, handle, os.fstat(handle.fileno())) == f'"{hashlib.sha256(b"first file").hexdigest()}"'
        assert handle.tell() == 2
    assert artifacts_router._sha256_of_file(other) == hashlib.sha256(b"other file").hexdigest()


@pytest.mark.parametrize("changed_field", ["st_dev", "st_ino", "st_ctime_ns"])
def test_artifact_digest_invalidates_when_file_identity_changes(tmp_path, monkeypatch, changed_field) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"old report")
    actual_stat = artifact_path.stat()
    metadata = {field: getattr(actual_stat, field) for field in ("st_dev", "st_ino", "st_ctime_ns", "st_mtime_ns", "st_size")}
    original_stat = Path.stat

    def controlled_stat(path, *args, **kwargs):
        return SimpleNamespace(**metadata) if path == artifact_path else original_stat(path, *args, **kwargs)

    # Control the metadata rather than depending on filesystem clock resolution
    # or treating Windows creation time as a POSIX change time.
    monkeypatch.setattr(Path, "stat", controlled_stat)
    artifacts_router._sha256_of_file_cached.cache_clear()
    assert artifacts_router._sha256_of_file(artifact_path) == hashlib.sha256(b"old report").hexdigest()
    artifact_path.write_bytes(b"new report")
    metadata[changed_field] += 1
    assert artifacts_router._sha256_of_file(artifact_path) == hashlib.sha256(b"new report").hexdigest()


def test_unchanged_artifact_digest_is_reused_without_rereading(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"unchanged report")
    expected = hashlib.sha256(b"unchanged report").hexdigest()
    artifacts_router._sha256_of_file_cached.cache_clear()
    assert artifacts_router._sha256_of_file(artifact_path) == expected

    def unexpected_open(*_args, **_kwargs):
        pytest.fail("An unchanged artifact must not be rehashed for each preview")

    monkeypatch.setattr(artifacts_router, "open", unexpected_open, raising=False)
    assert artifacts_router._sha256_of_file(artifact_path) == expected


def test_artifact_digest_cache_separates_paths_with_matching_metadata(tmp_path, monkeypatch) -> None:
    paths = [tmp_path / "first.txt", tmp_path / "second.txt"]
    contents = [b"old report", b"new report"]
    for path, content in zip(paths, contents, strict=True):
        path.write_bytes(content)
    metadata = SimpleNamespace(st_dev=1, st_ino=2, st_ctime_ns=3, st_mtime_ns=4, st_size=10)
    original_stat = Path.stat

    def controlled_stat(path, *args, **kwargs):
        return metadata if path in paths else original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", controlled_stat)
    artifacts_router._sha256_of_file_cached.cache_clear()
    for path, content in zip(paths, contents, strict=True):
        assert artifacts_router._sha256_of_file(path) == hashlib.sha256(content).hexdigest()


def test_get_skill_archive_preview_supports_bounded_range_requests(tmp_path, monkeypatch) -> None:
    payload = ("skill preview \u4e2d\u6587\n" * 100_000).encode()
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_ref:
        zip_ref.writestr("SKILL.md", payload)

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        preview = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill/SKILL.md",
            headers={"Range": "bytes=0-1048575"},
        )
        invalid = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill/SKILL.md",
            headers={"Range": f"bytes={len(payload)}-"},
        )

    assert preview.status_code == 206
    assert preview.content == payload[:1_048_576]
    assert preview.headers["accept-ranges"] == "bytes"
    assert preview.headers["content-range"] == f"bytes 0-1048575/{len(payload)}"
    assert invalid.status_code == 416
    assert invalid.headers["content-range"] == f"bytes */{len(payload)}"


def test_get_skill_archive_inline_returns_sha256_etag(tmp_path, monkeypatch) -> None:
    payload = ("skill preview \u4e2d\u6587\n" * 100).encode()
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_ref:
        zip_ref.writestr("SKILL.md", payload)

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill/SKILL.md")

    assert response.status_code == 200
    expected = hashlib.sha256(payload).hexdigest()
    assert response.headers.get("etag") == f'"{expected}"'
    assert response.headers["x-content-type-options"] == "nosniff"


def test_get_skill_archive_trailing_slash_returns_404(tmp_path, monkeypatch) -> None:
    # skills/export.py writes an explicit directory entry for each folder, so
    # a trailing ".skill/" used to fall through the archive lookup's fallback
    # match and answer 200 with the directory's empty body (#8500).
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_ref:
        zip_ref.writestr("skills/", b"")
        zip_ref.writestr("skills/SKILL.md", b"# Sample\n")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill/")

    assert response.status_code == 404


def test_get_skill_archive_member_resolves_below_one_top_level_directory(tmp_path, monkeypatch) -> None:
    # `zip -r` writes members in directory-read order, so an eval fixture's
    # nested SKILL.md can precede the skill's own. A member path names the file
    # at the archive root or under the skill's single top-level directory, as
    # the installer resolves it; a deeper entry that only shares the trailing
    # path is a different file, and a directory entry has no content to serve.
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_ref:
        zip_ref.writestr("demo/", b"")
        zip_ref.writestr("demo/evals/fixtures/case/SKILL.md", b"# Fixture\n")
        zip_ref.writestr("demo/evals/fixtures/case/notes.md", b"# Fixture notes\n")
        zip_ref.writestr("demo/SKILL.md", b"# Demo\n")
        zip_ref.writestr("demo/references/", b"")
        zip_ref.writestr("demo/references/guide.md", b"# Guide\n")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    base = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill"
    with TestClient(app) as client:
        skill_md = client.get(f"{base}/SKILL.md")
        guide = client.get(f"{base}/references/guide.md")
        directory = client.get(f"{base}/references/")
        nested_only = client.get(f"{base}/notes.md")

    assert (skill_md.status_code, skill_md.content) == (200, b"# Demo\n")
    assert (guide.status_code, guide.content) == (200, b"# Guide\n")
    assert directory.status_code == 404
    assert nested_only.status_code == 404

    # Some archivers store "./"-prefixed names; the installer normalizes them.
    with zipfile.ZipFile(skill_path, "w") as zip_ref:
        zip_ref.writestr("./demo/SKILL.md", b"# Demo\n")
    with TestClient(app) as client:
        dotted = client.get(f"{base}/SKILL.md")
    assert (dotted.status_code, dotted.content) == (200, b"# Demo\n")


def _write_demo_skill_archive(skill_path: Path) -> None:
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_ref:
        zip_ref.writestr("demo/", b"")
        zip_ref.writestr("demo/SKILL.md", b"# Demo\n")
        zip_ref.writestr("demo/references/", b"")
        zip_ref.writestr("demo/references/guide.md", b"# Guide\n")


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        ("./SKILL.md", b"# Demo\n"),
        ("references/../SKILL.md", b"# Demo\n"),
        ("demo//SKILL.md", b"# Demo\n"),
        ("references//guide.md", b"# Guide\n"),
    ],
)
def test_get_skill_archive_member_normalizes_requested_path(tmp_path, monkeypatch, member: str, expected: bytes) -> None:
    # A browser collapses dot segments before the request is sent, but a direct
    # API caller does not (httpx in TestClient normalizes them too, so call the
    # handler directly). The requested member is normalized the same way as the
    # archive's member names, so both sides compare equal.
    skill_path = tmp_path / "sample.skill"
    _write_demo_skill_archive(skill_path)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    response = asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", f"mnt/user-data/outputs/sample.skill/{member}", _make_request()))

    assert response.status_code == 200
    assert bytes(response.body) == expected


@pytest.mark.parametrize("member", ["./", ".", "references/..", "..", "../SKILL.md", "references/../../SKILL.md"])
def test_get_skill_archive_member_rejects_paths_normalizing_outside_a_member(tmp_path, monkeypatch, member: str) -> None:
    # After normalization these name the archive root or climb above it, which
    # is never a member to serve.
    skill_path = tmp_path / "sample.skill"
    _write_demo_skill_archive(skill_path)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", f"mnt/user-data/outputs/sample.skill/{member}", _make_request()))

    assert exc_info.value.status_code == 404


@pytest.mark.parametrize(("filename", "content"), ACTIVE_ARTIFACT_CASES)
def test_get_artifact_forces_download_for_active_content(tmp_path, monkeypatch, filename: str, content: str) -> None:
    artifact_path = tmp_path / filename
    artifact_path.write_text(content, encoding="utf-8")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    response = asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", f"mnt/user-data/outputs/{filename}", _make_request()))

    assert isinstance(response, FileResponse)
    assert response.headers.get("content-disposition", "").startswith("attachment;")
    assert response.headers.get("x-content-type-options") == "nosniff"
    # The forced-download branch must carry a real SHA-256 ETag so the
    # frontend can enable inline editing (see issue #4864 review feedback).
    assert response.headers.get("etag") == f'"{hashlib.sha256(content.encode()).hexdigest()}"'


@pytest.mark.parametrize(("filename", "content"), ACTIVE_ARTIFACT_CASES)
def test_get_artifact_forces_download_for_active_content_in_skill_archive(tmp_path, monkeypatch, filename: str, content: str) -> None:
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w") as zip_ref:
        zip_ref.writestr(filename, content)

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    response = asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", f"mnt/user-data/outputs/sample.skill/{filename}", _make_request()))

    assert response.headers.get("content-disposition", "").startswith("attachment;")
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert bytes(response.body) == content.encode("utf-8")


@pytest.mark.parametrize("in_skill_archive", [False, True])
def test_get_artifact_forces_download_for_any_xml_subtype(tmp_path, monkeypatch, in_skill_archive: bool) -> None:
    # Whether .rss guesses to application/rss+xml depends on the host's
    # mime.types file, so pin the guess to exercise the +xml rule on both paths.
    content = '<?xml version="1.0"?><rss><x:script xmlns:x="http://www.w3.org/1999/xhtml">alert("xss")</x:script></rss>'
    monkeypatch.setattr(artifacts_router.mimetypes, "guess_type", lambda *_args, **_kwargs: ("application/rss+xml", None))
    if in_skill_archive:
        artifact_path = tmp_path / "sample.skill"
        with zipfile.ZipFile(artifact_path, "w") as zip_ref:
            zip_ref.writestr("feed.rss", content)
        path = "mnt/user-data/outputs/sample.skill/feed.rss"
    else:
        artifact_path = tmp_path / "feed.rss"
        artifact_path.write_text(content, encoding="utf-8")
        path = "mnt/user-data/outputs/feed.rss"
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    response = asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", path, _make_request()))

    assert response.headers.get("content-disposition", "").startswith("attachment;")


@pytest.mark.parametrize(
    "mime_type",
    [
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "image/svg",
        "text/xml",
        "application/xml",
        "text/xsl",
        "application/rss+xml",
        "application/atom+xml",
        "application/xslt+xml",
        "TEXT/XML",
    ],
)
def test_is_active_content_mime_type_covers_html_and_xml_documents(mime_type: str) -> None:
    # MIME guesses depend on the host database (Windows uses image/svg), so
    # classification is pinned on MIME types directly.
    assert artifacts_router._is_active_content_mime_type(mime_type)


@pytest.mark.parametrize(
    "mime_type",
    [None, "text/plain", "text/markdown", "text/csv", "application/json", "application/pdf", "image/png", "application/xml-dtd"],
)
def test_is_active_content_mime_type_keeps_passive_types_inline(mime_type: str | None) -> None:
    assert not artifacts_router._is_active_content_mime_type(mime_type)


def test_get_artifact_xml_download_supports_bounded_range_requests(tmp_path, monkeypatch) -> None:
    # The artifacts panel previews .xml as code through a Range fetch, so
    # forcing the attachment disposition must keep the bounded preview.
    payload = ('<?xml version="1.0"?><items>' + "<item>0123456789</item>" * 50_000 + "</items>").encode()
    artifact_path = tmp_path / "large.xml"
    artifact_path.write_bytes(payload)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        preview = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/large.xml",
            headers={"Range": "bytes=0-1048575"},
        )

    assert preview.status_code == 206
    assert preview.content == payload[:1_048_576]
    assert preview.headers["content-range"] == f"bytes 0-1048575/{len(payload)}"
    assert preview.headers["content-disposition"].startswith("attachment;")
    assert preview.headers["x-content-type-options"] == "nosniff"


def test_get_artifact_download_false_does_not_force_attachment(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_text("hello", encoding="utf-8")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)

    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt?download=false")

    assert response.status_code == 200
    assert response.text == "hello"
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["x-content-type-options"] == "nosniff"


def test_get_artifact_binary_preview_is_inline_file_response(tmp_path, monkeypatch) -> None:
    # Binary (non-text, non-active-content) artifacts must go through the
    # "inline_file" plan so get_artifact serves them via FileResponse.
    artifact_path = tmp_path / "clip.mp3"
    artifact_path.write_bytes(b"\x00\x01ID3fakeaudiobytes")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    response = asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/clip.mp3", _make_request()))

    assert isinstance(response, FileResponse)
    assert response.media_type == "audio/mpeg"
    assert response.headers.get("content-disposition", "").startswith("inline;")


def test_get_artifact_binary_preview_supports_range_requests(tmp_path, monkeypatch) -> None:
    # Regression test for #3240: dragging an audio/video artifact's seek bar
    # reset playback to the start because the binary-preview branch used to
    # buffer the whole file into a plain Response, which ignores byte-Range
    # requests entirely (always 200 + full body, never 206). Browsers fall
    # back to restarting playback from byte 0 when a seek's Range request
    # doesn't come back as 206. FileResponse (used for the "file" plan
    # already) handles Range/If-Range natively, so switching the binary
    # branch to FileResponse fixes seeking for free.
    # Cycle through all 256 byte values (incl. \x00) so is_text_file_by_content
    # correctly sniffs this as binary, same as a real audio file would be -- an
    # all-printable-ASCII payload would (correctly) be sniffed as text and miss
    # the branch this test targets.
    payload = bytes(i % 256 for i in range(1_000_000))
    artifact_path = tmp_path / "clip.mp3"
    artifact_path.write_bytes(payload)

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)

    with TestClient(app) as client:
        full = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/clip.mp3")
        seek = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/clip.mp3",
            headers={"Range": "bytes=500000-"},
        )

    assert full.status_code == 200
    assert full.headers.get("accept-ranges") == "bytes"
    assert full.content == payload

    assert seek.status_code == 206
    assert seek.headers.get("content-range") == f"bytes 500000-999999/{len(payload)}"
    assert seek.content == payload[500000:]
    assert seek.headers.get("content-disposition", "").startswith("inline;")


def test_get_artifact_download_true_forces_attachment_for_skill_archive(tmp_path, monkeypatch) -> None:
    skill_path = tmp_path / "sample.skill"
    with zipfile.ZipFile(skill_path, "w") as zip_ref:
        zip_ref.writestr("notes.txt", "hello")

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: skill_path)

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)

    with TestClient(app) as client:
        response = client.get("/api/threads/thread-1/artifacts/mnt/user-data/outputs/sample.skill/notes.txt?download=true")

    assert response.status_code == 200
    assert response.text == "hello"
    assert response.headers.get("content-disposition", "").startswith("attachment;")


def _make_internal_request(owner: str | None, *, system_role: str = INTERNAL_SYSTEM_ROLE) -> Request:
    """A request as it arrives from a trusted internal caller.

    ``system_role`` is stamped onto ``request.state.user`` the way
    ``AuthMiddleware`` does after validating the internal token. When *owner*
    is given it is carried in the owner-user-id header.
    """
    headers: list[tuple[bytes, bytes]] = []
    if owner is not None:
        headers.append((INTERNAL_OWNER_USER_ID_HEADER_NAME.lower().encode(), owner.encode()))
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "query_string": b""})
    request.state.user = SimpleNamespace(id="default", system_role=system_role)
    return request


def _capture_resolved_user_id(monkeypatch, tmp_path) -> dict:
    """Patch resolve_thread_virtual_path to record the user_id it is called with."""
    artifact_path = tmp_path / "index.html"
    artifact_path.write_text("<html>", encoding="utf-8")
    seen: dict = {}

    def fake_resolve(_thread_id, _path, user_id=None):
        seen["user_id"] = user_id
        return artifact_path

    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", fake_resolve)
    return seen


def test_get_artifact_scopes_to_trusted_owner_header(tmp_path, monkeypatch) -> None:
    # An internal caller acting for an owner must resolve the artifact under
    # that owner's storage, not the synthetic internal user.
    seen = _capture_resolved_user_id(monkeypatch, tmp_path)
    request = _make_internal_request("owner-123")

    asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/index.html", request))

    assert seen["user_id"] == "owner-123"


def test_get_artifact_normalizes_raw_owner_id_from_trusted_header(tmp_path, monkeypatch) -> None:
    # The trusted header carries the raw platform owner id (channel workers
    # send it unsanitized; see ChannelManager._owner_headers), while run files
    # live under the make_safe_user_id bucket — so a raw id with chars outside
    # [A-Za-z0-9_-] must resolve to the normalized bucket, not the raw one.
    seen = _capture_resolved_user_id(monkeypatch, tmp_path)
    raw_owner = "ou_7d8a.6e6d@example:id"
    request = _make_internal_request(raw_owner)

    asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/index.html", request))

    assert seen["user_id"] == make_safe_user_id(raw_owner)
    assert seen["user_id"] != raw_owner


def test_get_artifact_without_owner_header_falls_back_to_effective_user(tmp_path, monkeypatch) -> None:
    # No owner header → no override; resolution falls back to the effective user
    # (user_id=None lets resolve_thread_virtual_path apply its default).
    seen = _capture_resolved_user_id(monkeypatch, tmp_path)
    request = _make_internal_request(None)

    asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/index.html", request))

    assert seen["user_id"] is None


def test_get_artifact_ignores_owner_header_for_non_internal_caller(tmp_path, monkeypatch) -> None:
    # The owner header is only trusted for internal callers; a normal user
    # carrying it must not be able to read another user's storage.
    seen = _capture_resolved_user_id(monkeypatch, tmp_path)
    request = _make_internal_request("owner-123", system_role="user")

    asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/index.html", request))

    assert seen["user_id"] is None


def test_skill_archive_preview_rejects_oversized_member_before_decompression(tmp_path) -> None:
    skill_path = tmp_path / "sample.skill"
    payload = b"A" * (artifacts_router.MAX_SKILL_ARCHIVE_MEMBER_BYTES + 1)
    with zipfile.ZipFile(skill_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zip_ref:
        zip_ref.writestr("SKILL.md", payload)

    assert skill_path.stat().st_size < artifacts_router.MAX_SKILL_ARCHIVE_MEMBER_BYTES

    with pytest.raises(HTTPException) as exc_info:
        artifacts_router._extract_file_from_skill_archive(skill_path, "SKILL.md")

    assert exc_info.value.status_code == 413


def test_get_artifact_large_text_skips_content_hashing(tmp_path, monkeypatch) -> None:
    # A text artifact larger than MAX_EDITABLE_ARTIFACT_BYTES must not be hashed
    # on every GET / Range request (performance P1 from review). The response
    # still streams with an opaque metadata validator, not an editable digest.
    payload = b"a" * (artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES + 1)
    artifact_path = tmp_path / "large.txt"
    artifact_path.write_bytes(payload)
    monkeypatch.setattr(
        artifacts_router,
        "resolve_thread_virtual_path",
        lambda _thread_id, _path, user_id=None: artifact_path,
    )

    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    with TestClient(app) as client:
        response = client.get(
            "/api/threads/thread-1/artifacts/mnt/user-data/outputs/large.txt",
        )

    assert response.status_code == 200
    assert response.headers["etag"].startswith('"stat-')
    assert response.content == payload


def test_get_artifact_large_active_content_skips_content_hashing(tmp_path, monkeypatch) -> None:
    # Active content (e.g. .html) is force-downloaded. A large active file must
    # still force a download but skip the full-file SHA-256 pass (performance P1).
    payload = "<html>" + ("a" * (artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES + 1)) + "</html>"
    artifact_path = tmp_path / "large.html"
    artifact_path.write_text(payload, encoding="utf-8")
    monkeypatch.setattr(
        artifacts_router,
        "resolve_thread_virtual_path",
        lambda _thread_id, _path, user_id=None: artifact_path,
    )

    response = asyncio.run(
        call_unwrapped(
            artifacts_router.get_artifact,
            "thread-1",
            "mnt/user-data/outputs/large.html",
            _make_request(),
        )
    )

    assert isinstance(response, FileResponse)
    assert response.headers.get("content-disposition", "").startswith("attachment;")
    assert response.headers["etag"].startswith('"stat-')


@pytest.mark.parametrize(
    ("filename", "query", "disposition"),
    [
        ("large.txt", "", "inline"),
        ("large.txt", "?download=true", "attachment"),
        ("large.html", "", "attachment"),
        ("large.bin", "", "inline"),
    ],
)
@pytest.mark.parametrize("validator_header", ["etag", "last-modified"])
def test_large_artifact_replacement_rejects_stale_if_range(tmp_path, monkeypatch, filename, query, disposition, validator_header) -> None:
    artifact_path = tmp_path / filename
    prefix = b"\x00" if filename.endswith(".bin") else b"a"
    old = prefix + b"a" * artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES
    new = prefix + b"b" * artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES
    artifact_path.write_bytes(old)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    def unexpected_hash(*_args, **_kwargs):
        pytest.fail("Oversized artifacts must not be read in full to generate an ETag")

    monkeypatch.setattr(artifacts_router, "_sha256_of_file", unexpected_hash)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = f"/api/threads/thread-1/artifacts/mnt/user-data/outputs/{filename}{query}"

    with TestClient(app) as client:
        first = client.get(url)
        assert first.content == old
        matching = client.get(url, headers={"Range": "bytes=0-2", "If-Range": first.headers["etag"]})
        assert matching.status_code == 206
        assert matching.content == old[:3]
        _replace_preserving_artifact_mtime(artifact_path, new)
        stale = client.get(url, headers={"Range": "bytes=0-2", "If-Range": first.headers[validator_header]})
        assert stale.status_code == 200
        assert stale.content == new
        assert "content-range" not in stale.headers
        assert stale.headers["etag"] != first.headers["etag"]
        assert stale.headers["last-modified"] == first.headers["last-modified"]
        assert stale.headers["etag"].startswith('"stat-')
        assert stale.headers["content-disposition"].startswith(f"{disposition};")
        current = client.get(url, headers={"Range": "bytes=0-2", "If-Range": stale.headers["etag"]})
        ordinary = client.get(url, headers={"Range": "bytes=0-2"})

    for response in (current, ordinary):
        assert response.status_code == 206
        assert response.content == new[:3]
        assert response.headers["content-range"] == f"bytes 0-2/{len(new)}"
        assert response.headers["etag"] == stale.headers["etag"]


@pytest.mark.parametrize("changed_field", ["st_dev", "st_ino", "st_ctime_ns", "st_mtime_ns", "st_size"])
@pytest.mark.parametrize("download", [False, True])
def test_large_artifact_validator_tracks_metadata_without_reading(tmp_path, monkeypatch, changed_field, download) -> None:
    artifact_path = tmp_path / "large.txt"
    artifact_path.write_bytes(b"a" * (artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES + 1))
    file_stat = artifact_path.stat()
    metadata = {field: getattr(file_stat, field) for field in ("st_dev", "st_ino", "st_ctime_ns", "st_mtime_ns", "st_size", "st_mode", "st_mtime")}
    original_stat = Path.stat
    original_open = Path.open

    def controlled_stat(path, *args, **kwargs):
        return SimpleNamespace(**metadata) if path == artifact_path else original_stat(path, *args, **kwargs)

    def unexpected_open(path, *args, **kwargs):
        if path == artifact_path:
            pytest.fail("Planning an oversized text response must only read metadata")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", controlled_stat)
    monkeypatch.setattr(Path, "open", unexpected_open)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)

    def plan_response():
        return asyncio.run(call_unwrapped(artifacts_router.get_artifact, "thread-1", "mnt/user-data/outputs/large.txt", _make_request(), download=download))

    first = plan_response()
    unchanged = plan_response()
    assert first.headers["etag"] == unchanged.headers["etag"]
    assert first.headers["etag"].startswith('"stat-')
    metadata[changed_field] += 1
    changed = plan_response()
    assert changed.headers["etag"] != first.headers["etag"]


def test_small_artifact_replacement_rejects_date_if_range(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "note.txt"
    artifact_path.write_bytes(b"old report")
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/note.txt"

    with TestClient(app) as client:
        first = client.get(url)
        _replace_preserving_artifact_mtime(artifact_path, b"new report")
        response = client.get(url, headers={"Range": "bytes=0-2", "If-Range": first.headers["last-modified"]})

    assert response.status_code == 200
    assert response.content == b"new report"
    assert "content-range" not in response.headers
    assert response.headers["etag"] == f'"{hashlib.sha256(b"new report").hexdigest()}"'


def test_artifact_at_editing_size_limit_keeps_a_saveable_content_revision(tmp_path, monkeypatch) -> None:
    artifact_path = tmp_path / "limit.txt"
    payload = b"a" * artifacts_router.MAX_EDITABLE_ARTIFACT_BYTES
    artifact_path.write_bytes(payload)
    monkeypatch.setattr(artifacts_router, "resolve_thread_virtual_path", lambda _thread_id, _path, user_id=None: artifact_path)
    _patch_artifact_update_dependencies(monkeypatch, artifact_path)
    app = make_authed_test_app()
    app.include_router(artifacts_router.router)
    url = "/api/threads/thread-1/artifacts/mnt/user-data/outputs/limit.txt"

    with TestClient(app) as client:
        preview = client.get(url)
        assert preview.headers["etag"] == f'"{hashlib.sha256(payload).hexdigest()}"'
        saved = client.put(url, json={"content": "edited", "expected_sha256": preview.headers["etag"].strip('"')})

    assert saved.status_code == 200
    assert artifact_path.read_bytes() == b"edited"
