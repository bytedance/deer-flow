"""Channel attachment transfers order with upload deletion."""

from __future__ import annotations

import asyncio
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.channels import sandbox_files


class _Lease:
    def __init__(self, sandbox) -> None:
        self.sandbox_id = "remote-1"
        self.sandbox = sandbox
        self.released = False

    async def run_sync(self, fn, *args):
        return fn(*args)

    async def release(self) -> None:
        self.released = True


@pytest.mark.parametrize("uploads_exist", [True, False])
def test_channel_transfer_holds_the_upload_copy_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, uploads_exist: bool) -> None:
    uploads_dir = tmp_path / "user-data" / "uploads"
    if uploads_exist:
        uploads_dir.mkdir(parents=True)
    held: list[Path] = []
    copies: list[tuple[str, bytes, bool]] = []

    @contextmanager
    def lock(path: Path):
        held.append(path)
        try:
            yield
        finally:
            held.remove(path)

    sandbox = types.SimpleNamespace(update_file=lambda path, content: copies.append((path, content, bool(held))))
    lease = _Lease(sandbox)

    async def acquire(*args, **kwargs):
        return lease

    monkeypatch.setattr(sandbox_files, "acquire_sandbox_client_lease", acquire)
    monkeypatch.setattr(sandbox_files, "get_uploads_dir", lambda thread_id, *, user_id: uploads_dir)
    monkeypatch.setattr(sandbox_files, "upload_copy_lock", lock)

    synced = asyncio.run(
        sandbox_files.sync_file_to_thread_sandbox(
            types.SimpleNamespace(uses_thread_data_mounts=False),
            thread_id="thread-1",
            user_id="user-1",
            virtual_path="/mnt/user-data/uploads/a.txt",
            content=b"a",
            owner_prefix="feishu",
        )
    )

    assert synced and lease.released
    # Without an uploads directory there is no Gateway copy to order against.
    assert copies == [("/mnt/user-data/uploads/a.txt", b"a", uploads_exist)]
