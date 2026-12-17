"""Pinned, SHA-256-verified installer and lazy loader for the MIT cua-driver wheel."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import shutil
import stat
import sys
import tempfile
import threading
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import ModuleType
from uuid import uuid4

import httpx

from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.config.paths import get_paths
from deerflow.utils.atomic_write import publish_bytes_atomically
from deerflow.utils.file_lock import exclusive_file_lock

PINNED_CUA_DRIVER_VERSION = "0.68.0"
WHEEL_PATH_ENV_VAR = "DEER_FLOW_CUA_DRIVER_WHEEL_PATH"

_MAX_UNPACKED_BYTES = 512 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_PYPI_PREFIX = "https://files.pythonhosted.org/packages/"
_SDK_LOAD_LOCK = threading.Lock()


@dataclass(frozen=True)
class WheelAsset:
    filename: str
    url: str
    sha256: str
    size: int


_MACOS_WHEEL = WheelAsset(
    filename="cua_driver-0.68.0-py3-none-macosx_13_0_universal2.whl",
    url=f"{_PYPI_PREFIX}73/4c/b5f83b91d4326529d1eb7736aad8c80f8126bc0b4053918e676727aae310/cua_driver-0.68.0-py3-none-macosx_13_0_universal2.whl",
    sha256="1f143eca75eebb93f2509aa18e872a41aa1e5d623f7bf833f5f3c14b1fbdc1c1",
    size=42119883,
)

PINNED_WHEELS: Mapping[tuple[str, str], WheelAsset] = {
    ("darwin", "arm64"): _MACOS_WHEEL,
    ("darwin", "x86_64"): _MACOS_WHEEL,
    ("linux", "x86_64"): WheelAsset(
        filename="cua_driver-0.68.0-py3-none-manylinux_2_31_x86_64.whl",
        url=f"{_PYPI_PREFIX}f7/c0/37e27fd7da051bb981c1a5bff928e554d1d3cf093e450e7d0e942169bdb2/cua_driver-0.68.0-py3-none-manylinux_2_31_x86_64.whl",
        sha256="56252c3a271d0a5d306b29b5600deb4e5caa4d659a243df9a39e94e06156810b",
        size=29207577,
    ),
    ("linux", "aarch64"): WheelAsset(
        filename="cua_driver-0.68.0-py3-none-manylinux_2_31_aarch64.whl",
        url=f"{_PYPI_PREFIX}6a/c5/20e6c3f7b8bc54cc771fb2412ee36d6a6e2a78be23648616c33b5c01ebe5/cua_driver-0.68.0-py3-none-manylinux_2_31_aarch64.whl",
        sha256="504605ee901e0dc2232f1faa9fc14fc90b2e571a5442eb2f3ec9fcf4604abce8",
        size=27205091,
    ),
    ("win32", "amd64"): WheelAsset(
        filename="cua_driver-0.68.0-py3-none-win_amd64.whl",
        url=f"{_PYPI_PREFIX}54/aa/2cc205712b095a0364b7d23e4b28d76c8cac0dd975f06ae997a3ee5c74fb/cua_driver-0.68.0-py3-none-win_amd64.whl",
        sha256="5445d66033204bb244e68ed8cdb569d8df7c51f65160dddcdae34600f3891358",
        size=30521817,
    ),
    ("win32", "arm64"): WheelAsset(
        filename="cua_driver-0.68.0-py3-none-win_arm64.whl",
        url=f"{_PYPI_PREFIX}cc/be/9056916fd97a887eef392bba12acb049e1f00c0bdadda563895cf7849337/cua_driver-0.68.0-py3-none-win_arm64.whl",
        sha256="7bf9d14ea0ed390b830cd148f173f5403158fb9b69e800acf0d92ce7bf22a9f9",
        size=28212183,
    ),
}


class CuaInstallError(RuntimeError):
    """Structured installation failure with a stable error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class InstalledDriver:
    version: str
    site_dir: Path
    sha256: str


def resolve_wheel_asset(platform_name: str | None = None, machine: str | None = None) -> WheelAsset:
    """Resolve the pinned wheel asset for the given or current platform and architecture."""
    plat = (sys.platform if platform_name is None else platform_name).lower()
    if plat.startswith("linux"):
        plat = "linux"
    mach = (platform.machine() if machine is None else machine).lower()
    if plat == "linux":
        if mach == "amd64":
            mach = "x86_64"
        elif mach == "arm64":
            mach = "aarch64"
    elif plat == "win32":
        if mach == "x86_64":
            mach = "amd64"
        elif mach == "aarch64":
            mach = "arm64"
    asset = PINNED_WHEELS.get((plat, mach))
    if asset is None:
        raise CuaInstallError("UNSUPPORTED_PLATFORM", f"No pinned cua-driver wheel for {plat}/{mach}")
    return asset


def cua_driver_root() -> Path:
    """Return the DeerFlow data directory holding the managed cua-driver installation."""
    return get_paths().base_dir / "integrations" / "cua-driver"


def installed_driver() -> InstalledDriver | None:
    """Return metadata for a valid pinned installation on disk, without importing native code."""
    try:
        asset = resolve_wheel_asset()
    except CuaInstallError:
        return None
    root = cua_driver_root()
    manifest_path = root / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    version = manifest.get("version")
    sha256 = manifest.get("sha256")
    if version != PINNED_CUA_DRIVER_VERSION or sha256 != asset.sha256:
        return None
    site_dir = root / version / "site"
    if not (site_dir / "cua_driver" / "__init__.py").is_file():
        return None
    return InstalledDriver(version=version, site_dir=site_dir, sha256=sha256)


def _write_verified_stream(chunks: Iterable[bytes], destination: Path, asset: WheelAsset) -> None:
    hasher = hashlib.sha256()
    total_bytes = 0
    with destination.open("wb") as handle:
        for chunk in chunks:
            if not chunk:
                continue
            total_bytes += len(chunk)
            if total_bytes > asset.size:
                raise CuaInstallError("SIZE_MISMATCH", "Downloaded wheel exceeded expected size")
            hasher.update(chunk)
            handle.write(chunk)
    if total_bytes != asset.size:
        raise CuaInstallError("SIZE_MISMATCH", "Wheel size did not match pinned metadata")
    if hasher.hexdigest().lower() != asset.sha256.lower():
        raise CuaInstallError("CHECKSUM_MISMATCH", "Wheel SHA-256 did not match pinned digest")


def _iter_local_wheel_chunks(source: Path) -> Iterable[bytes]:
    with source.open("rb") as handle:
        while True:
            data = handle.read(_CHUNK_SIZE)
            if not data:
                break
            yield data


def _fetch_verified_wheel(wheel_dest: Path, asset: WheelAsset, *, transport: httpx.BaseTransport | None) -> None:
    override_raw = os.environ.get(WHEEL_PATH_ENV_VAR, "").strip()
    if override_raw:
        override_path = Path(override_raw)
        if not override_path.is_absolute():
            raise CuaInstallError("WHEEL_SOURCE_INVALID", f"{WHEEL_PATH_ENV_VAR} must be an absolute path")
        try:
            st = os.lstat(override_path)
        except OSError as exc:
            raise CuaInstallError("WHEEL_SOURCE_INVALID", f"{WHEEL_PATH_ENV_VAR} is not readable") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise CuaInstallError("WHEEL_SOURCE_INVALID", f"{WHEEL_PATH_ENV_VAR} must point to a regular non-symlink file")
        try:
            _write_verified_stream(_iter_local_wheel_chunks(override_path), wheel_dest, asset)
        except OSError as exc:
            raise CuaInstallError("INSTALL_IO_ERROR", "Failed reading local wheel override") from exc
        return

    try:
        with httpx.Client(timeout=httpx.Timeout(60.0), follow_redirects=False, transport=transport) as client:
            with client.stream("GET", asset.url) as response:
                if response.status_code != 200:
                    raise CuaInstallError("DOWNLOAD_FAILED", f"Wheel download returned HTTP {response.status_code}")
                _write_verified_stream(response.iter_bytes(chunk_size=_CHUNK_SIZE), wheel_dest, asset)
    except CuaInstallError:
        raise
    except httpx.HTTPError as exc:
        raise CuaInstallError("DOWNLOAD_FAILED", f"Wheel download failed: {type(exc).__name__}") from exc


def _unpack_verified_wheel(wheel_path: Path, site_dir: Path) -> None:
    allowed_prefixes = ("cua_driver/", f"cua_driver-{PINNED_CUA_DRIVER_VERSION}.dist-info/")
    site_dir.mkdir(parents=True, exist_ok=True)
    resolved_site = site_dir.resolve()
    unpacked_bytes = 0

    try:
        with zipfile.ZipFile(wheel_path, "r") as archive:
            for info in archive.infolist():
                member = info.filename
                if "\\" in member or member.startswith("/"):
                    raise CuaInstallError("UNSAFE_ARCHIVE", "Archive member uses unsafe path syntax")
                posix_member = PurePosixPath(member)
                if posix_member.is_absolute() or ".." in posix_member.parts:
                    raise CuaInstallError("UNSAFE_ARCHIVE", "Archive member escapes destination directory")
                mode_bits = info.external_attr >> 16
                if stat.S_ISLNK(mode_bits):
                    raise CuaInstallError("UNSAFE_ARCHIVE", "Archive member is a symlink")
                if not any(member.startswith(prefix) for prefix in allowed_prefixes):
                    raise CuaInstallError("UNSAFE_ARCHIVE", "Archive member outside allowed top-level directories")

                target = (site_dir / Path(*posix_member.parts)).resolve()
                if target != resolved_site and resolved_site not in target.parents:
                    raise CuaInstallError("UNSAFE_ARCHIVE", "Archive member resolves outside site directory")

                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as src, target.open("wb") as dst:
                    while True:
                        block = src.read(_CHUNK_SIZE)
                        if not block:
                            break
                        unpacked_bytes += len(block)
                        if unpacked_bytes > _MAX_UNPACKED_BYTES:
                            raise CuaInstallError("UNSAFE_ARCHIVE", "Unpacked wheel exceeded size limit")
                        dst.write(block)

                if os.name != "nt":
                    file_mode = 0o755 if (mode_bits & 0o111) else 0o644
                    os.chmod(target, file_mode)
    except CuaInstallError:
        raise
    except zipfile.BadZipFile as exc:
        raise CuaInstallError("UNSAFE_ARCHIVE", "Downloaded wheel is not a valid zip archive") from exc


def install_cua_driver(*, force: bool = False, transport: httpx.BaseTransport | None = None) -> InstalledDriver:
    """Download (or read offline override), verify SHA-256, and atomically unpack the pinned cua-driver wheel."""
    asset = resolve_wheel_asset()
    root = cua_driver_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CuaInstallError("INSTALL_IO_ERROR", "Could not create cua-driver directory") from exc

    with exclusive_file_lock(root / ".install.lock"):
        if not force:
            existing = installed_driver()
            if existing is not None:
                return existing

        try:
            staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
        except OSError as exc:
            raise CuaInstallError("INSTALL_IO_ERROR", "Could not create staging directory") from exc

        old_dir: Path | None = None
        target_dir = root / PINNED_CUA_DRIVER_VERSION
        try:
            wheel_path = staging / "wheel.whl"
            _fetch_verified_wheel(wheel_path, asset, transport=transport)
            site_dir = staging / "site"
            _unpack_verified_wheel(wheel_path, site_dir)
            wheel_path.unlink(missing_ok=True)

            if target_dir.exists():
                old_dir = root / f".old-{uuid4().hex}"
                os.replace(target_dir, old_dir)
            os.replace(staging, target_dir)
            manifest_payload = {
                "version": PINNED_CUA_DRIVER_VERSION,
                "wheel": asset.filename,
                "sha256": asset.sha256,
                "installed_at": datetime.now(UTC).isoformat(),
            }
            publish_bytes_atomically(
                root / "manifest.json",
                json.dumps(manifest_payload, indent=2).encode("utf-8"),
            )
            if old_dir is not None:
                shutil.rmtree(old_dir, ignore_errors=True)
            return InstalledDriver(
                version=PINNED_CUA_DRIVER_VERSION,
                site_dir=target_dir / "site",
                sha256=asset.sha256,
            )
        except CuaInstallError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            if old_dir is not None and old_dir.exists() and not target_dir.exists():
                try:
                    os.replace(old_dir, target_dir)
                except OSError:
                    pass
            raise CuaInstallError("INSTALL_IO_ERROR", "Failed installing cua-driver files") from exc


def load_cua_driver_sdk() -> ModuleType:
    """Lazily load the pinned ``cua_driver`` package from DeerFlow's managed data directory."""
    with _SDK_LOAD_LOCK:
        existing = sys.modules.get("cua_driver")
        if existing is not None:
            if getattr(existing, "__version__", None) == PINNED_CUA_DRIVER_VERSION:
                return existing
            raise ComputerError(ComputerErrorCode.DRIVER_NOT_INSTALLED)

        installed = installed_driver()
        if installed is None:
            raise ComputerError(ComputerErrorCode.DRIVER_NOT_INSTALLED)

        pkg_dir = installed.site_dir / "cua_driver"
        init_file = pkg_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            "cua_driver",
            init_file,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ComputerError(ComputerErrorCode.DRIVER_NOT_INSTALLED)
        module = importlib.util.module_from_spec(spec)
        sys.modules["cua_driver"] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop("cua_driver", None)
            raise
        return module
