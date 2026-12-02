"""Readiness and setup status inspection for Computer Use."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from deerflow.community.cua.installer import (
    PINNED_CUA_DRIVER_VERSION,
    CuaInstallError,
    installed_driver,
    load_cua_driver_sdk,
    resolve_wheel_asset,
)
from deerflow.computer.policy import ComputerBlocker, local_driver_refusal, registration_blockers
from deerflow.config.computer_use_config import ComputerUseConfig

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class ComputerSetupStatus:
    enabled: bool
    backend: str | None
    installed: bool
    ready: bool
    blockers: tuple[ComputerBlocker, ...]
    driver_version: str | None
    pinned_driver_version: str
    install_allowed: bool
    install_refusal: str | None
    permissions: Mapping[str, bool | None]


def readiness_blockers(config: object) -> tuple[ComputerBlocker, ...]:
    """Return backend-specific readiness blockers for an enabled Computer Use config."""
    cfg = getattr(config, "computer_use", None)
    if not (isinstance(cfg, ComputerUseConfig) and cfg.enabled is True):
        return ()

    blockers: list[ComputerBlocker] = []
    if cfg.backend == "remote_cua":
        base_url = cfg.remote.base_url
        if base_url is None:
            blockers.append(
                ComputerBlocker(
                    "REMOTE_NOT_CONFIGURED",
                    "Set computer_use.remote.base_url to the desktop runtime endpoint.",
                )
            )
        else:
            parsed = urlsplit(base_url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS and not cfg.remote.allow_insecure_http:
                blockers.append(
                    ComputerBlocker(
                        "REMOTE_INSECURE_URL",
                        "computer_use.remote.base_url would send the runtime token over plain HTTP; use HTTPS or set allow_insecure_http: true.",
                    )
                )
        return tuple(blockers)

    refusal = local_driver_refusal(config)
    if refusal is not None:
        blockers.append(refusal)
    try:
        resolve_wheel_asset()
    except CuaInstallError:
        blockers.append(
            ComputerBlocker(
                "LOCAL_UNSUPPORTED_PLATFORM",
                "This platform has no pinned cua-driver build.",
            )
        )
    if not cfg.local_driver.apps:
        blockers.append(
            ComputerBlocker(
                "LOCAL_APPS_NOT_CONFIGURED",
                "List the applications the agent may control in computer_use.local_driver.apps.",
            )
        )
    if installed_driver() is None:
        blockers.append(
            ComputerBlocker(
                "LOCAL_DRIVER_NOT_INSTALLED",
                "Install the pinned cua-driver runtime via POST /api/capabilities/installations (plugin_id 'computer-use') or approve computer_install.",
            )
        )
    return tuple(blockers)


def _probe_macos_permissions() -> dict[str, bool | None]:
    result: dict[str, bool | None] = {"accessibility": None, "screen_recording": None}
    try:
        sdk = load_cua_driver_sdk()
        raw = sdk.current_mac_os_permission_status()
    except Exception:
        return result
    if isinstance(raw, Mapping):
        acc = raw.get("accessibility")
        scr = raw.get("screen_recording")
    else:
        acc = getattr(raw, "accessibility", None)
        scr = getattr(raw, "screen_recording", None)
    if isinstance(acc, bool):
        result["accessibility"] = acc
    if isinstance(scr, bool):
        result["screen_recording"] = scr
    return result


def computer_setup_status(config: object, *, probe_permissions: bool = True) -> ComputerSetupStatus:
    """Compute consolidated Computer Use setup and readiness status."""
    raw_cfg = getattr(config, "computer_use", None)
    cfg = raw_cfg if isinstance(raw_cfg, ComputerUseConfig) else None
    enabled = cfg is not None and cfg.enabled is True
    backend = cfg.backend if cfg is not None else None

    driver = installed_driver() if backend == "local_cua_driver" else None
    if backend == "local_cua_driver":
        installed = driver is not None
        driver_version = driver.version if driver is not None else None
    elif backend == "remote_cua":
        installed = cfg is not None and cfg.remote.base_url is not None
        driver_version = None
    else:
        installed = False
        driver_version = None

    reg_blockers = registration_blockers(config)
    if not enabled:
        blockers = reg_blockers
    else:
        blockers = reg_blockers + readiness_blockers(config)

    if backend != "local_cua_driver":
        install_allowed = False
        install_refusal: str | None = "BACKEND_NOT_LOCAL"
    elif cfg is None or not cfg.local_driver.allow_agent_install:
        install_allowed = False
        install_refusal = "AGENT_INSTALL_DISABLED"
    else:
        refusal = local_driver_refusal(config)
        if refusal is not None:
            install_allowed = False
            install_refusal = refusal.code
        else:
            install_allowed = True
            install_refusal = None

    permissions: dict[str, bool | None] = {"accessibility": None, "screen_recording": None}
    if probe_permissions and backend == "local_cua_driver" and installed and sys.platform == "darwin":
        permissions = _probe_macos_permissions()

    return ComputerSetupStatus(
        enabled=enabled,
        backend=backend,
        installed=installed,
        ready=not blockers,
        blockers=blockers,
        driver_version=driver_version,
        pinned_driver_version=PINNED_CUA_DRIVER_VERSION,
        install_allowed=install_allowed,
        install_refusal=install_refusal,
        permissions=permissions,
    )
