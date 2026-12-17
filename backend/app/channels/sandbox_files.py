"""Shared lifecycle-safe synchronization for inbound channel attachments."""

from __future__ import annotations

import logging

from deerflow.sandbox.lease import acquire_sandbox_client_lease
from deerflow.uploads.manager import get_uploads_dir, upload_copy_lock

logger = logging.getLogger(__name__)


async def sync_file_to_thread_sandbox(
    sandbox_provider,
    *,
    thread_id: str,
    user_id: str,
    virtual_path: str,
    content: bytes,
    owner_prefix: str,
    release_on_last: bool = False,
) -> bool:
    """Copy one attachment while holding a sandbox client lease.

    Thread-data mount providers already see the persisted upload. Other
    providers need a unique holder so a parallel run cannot close their client
    during ``update_file``. The blocking transport worker is drained even when
    the channel handler is repeatedly cancelled, and only then is the holder
    released. ``release_on_last=True`` also parks a standalone temporary
    sandbox once all execution holders have finished. The copy holds the
    thread's upload copy lock, like Gateway publication, so an upload DELETE
    of the same name never removes this replacement from the sandbox.
    """
    if getattr(sandbox_provider, "uses_thread_data_mounts", False):
        return True

    lease = await acquire_sandbox_client_lease(
        sandbox_provider,
        thread_id,
        user_id=user_id,
        owner_prefix=owner_prefix,
        release_on_last=release_on_last,
    )
    try:
        if lease.sandbox_id == "local" or lease.sandbox_id.startswith("local:"):
            return True
        if lease.sandbox is None:
            return False
        sandbox = lease.sandbox

        def copy() -> None:
            uploads_dir = get_uploads_dir(thread_id, user_id=user_id)
            if not uploads_dir.is_dir():
                sandbox.update_file(virtual_path, content)
                return
            with upload_copy_lock(uploads_dir):
                sandbox.update_file(virtual_path, content)

        await lease.run_sync(copy)
        return True
    finally:
        try:
            await lease.release()
        except Exception:
            logger.warning("Failed to release sandbox %s after file sync", lease.sandbox_id, exc_info=True)
