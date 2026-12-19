"""Cua Computer Use backend factory."""

from __future__ import annotations

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.computer.backend import ComputerBackend
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.session import ComputerLease
from deerflow.config.computer_use_config import ComputerUseConfig


def create_computer_backend(
    cfg: ComputerUseConfig,
    lease: ComputerLease,
    *,
    config: object,
) -> ComputerBackend:
    """Construct the configured Cua backend for one consent lease without performing I/O."""
    ttl_seconds = max(1, int(lease.expires_at - lease.issued_at))
    if cfg.backend == "remote_cua":
        if cfg.remote.base_url is None:
            raise ComputerError(ComputerErrorCode.BACKEND_NOT_CONFIGURED)
        from deerflow.community.cua.remote_backend import CuaRemoteBackend

        token = resolve_api_key(cfg.remote.token)
        return CuaRemoteBackend(
            base_url=cfg.remote.base_url,
            token=token,
            timeout_seconds=cfg.remote.timeout_seconds,
            session_label=f"df-{lease.lease_id[:24]}",
            stream_enabled=cfg.stream.enabled,
            stream_max_image_dimension=cfg.stream.max_image_dimension,
        )
    if cfg.backend == "local_cua_driver":
        from deerflow.community.cua.local_backend import CuaLocalDriverBackend

        return CuaLocalDriverBackend(
            config=config,
            apps=cfg.local_driver.apps,
            lease_id=lease.lease_id,
            ttl_seconds=ttl_seconds,
            idle_timeout_seconds=cfg.idle_timeout_seconds,
        )
    raise ComputerError(ComputerErrorCode.BACKEND_NOT_CONFIGURED)
