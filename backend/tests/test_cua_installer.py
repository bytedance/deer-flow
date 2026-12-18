"""Tests for the pinned, SHA-256-verified cua-driver installer and SDK loader."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from deerflow.community.cua import installer
from deerflow.community.cua.installer import (
    PINNED_CUA_DRIVER_VERSION,
    PINNED_WHEELS,
    WHEEL_PATH_ENV_VAR,
    CuaInstallError,
    WheelAsset,
    cua_driver_root,
    install_cua_driver,
    installed_driver,
    load_cua_driver_sdk,
    resolve_wheel_asset,
)
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.config import paths as paths_module
from deerflow.config.paths import Paths


def _build_fake_wheel_bytes(
    *,
    extra_entries: list[tuple[zipfile.ZipInfo | str, bytes]] | None = None,
    version: str = PINNED_CUA_DRIVER_VERSION,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        init_info = zipfile.ZipInfo("cua_driver/__init__.py")
        init_info.external_attr = 0o100644 << 16
        zf.writestr(init_info, f'__version__ = "{version}"\nMARKER = "loaded-from-managed-dir"\n'.encode())

        bin_info = zipfile.ZipInfo("cua_driver/bin/cua-driver")
        bin_info.external_attr = 0o100755 << 16
        zf.writestr(bin_info, b"#!/bin/sh\necho ok\n")

        meta_info = zipfile.ZipInfo(f"cua_driver-{PINNED_CUA_DRIVER_VERSION}.dist-info/METADATA")
        meta_info.external_attr = 0o100644 << 16
        zf.writestr(meta_info, f"Name: cua-driver\nVersion: {version}\n".encode())

        for entry, data in extra_entries or []:
            zf.writestr(entry, data)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolated_paths_and_modules(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(WHEEL_PATH_ENV_VAR, raising=False)
    monkeypatch.setattr(paths_module, "_paths", Paths(tmp_path / "home"))
    saved_mod = sys.modules.pop("cua_driver", None)
    try:
        yield
    finally:
        sys.modules.pop("cua_driver", None)
        if saved_mod is not None:
            sys.modules["cua_driver"] = saved_mod


def _pin_current_platform(monkeypatch: pytest.MonkeyPatch, wheel_bytes: bytes, *, sha_override: str | None = None, size_override: int | None = None) -> WheelAsset:
    current = resolve_wheel_asset()
    digest = sha_override if sha_override is not None else hashlib.sha256(wheel_bytes).hexdigest()
    size = size_override if size_override is not None else len(wheel_bytes)
    asset = WheelAsset(
        filename=current.filename,
        url=current.url,
        sha256=digest,
        size=size,
    )
    monkeypatch.setattr(installer, "resolve_wheel_asset", lambda platform_name=None, machine=None: asset)
    return asset


def test_pinned_wheels_table_integrity():
    unique_assets = set(PINNED_WHEELS.values())
    assert len(unique_assets) == 5
    digests = {asset.sha256 for asset in unique_assets}
    assert len(digests) == 5
    for asset in unique_assets:
        assert len(asset.sha256) == 64
        assert all(ch in "0123456789abcdef" for ch in asset.sha256)
        parsed = urlsplit(asset.url)
        assert parsed.scheme == "https"
        assert parsed.hostname == "files.pythonhosted.org"
        assert PINNED_CUA_DRIVER_VERSION in asset.filename
        assert asset.size > 0


def test_resolve_wheel_asset_normalization_matrix():
    assert resolve_wheel_asset("darwin", "arm64") == resolve_wheel_asset("darwin", "x86_64")
    assert resolve_wheel_asset("linux2", "amd64") == resolve_wheel_asset("linux", "x86_64")
    assert resolve_wheel_asset("linux", "arm64") == resolve_wheel_asset("linux", "aarch64")
    assert resolve_wheel_asset("win32", "x86_64") == resolve_wheel_asset("win32", "amd64")
    assert resolve_wheel_asset("win32", "aarch64") == resolve_wheel_asset("win32", "arm64")
    with pytest.raises(CuaInstallError) as exc_info:
        resolve_wheel_asset("freebsd14", "x86_64")
    assert exc_info.value.code == "UNSUPPORTED_PLATFORM"


def test_install_from_http_verifies_unpacks_restores_exec_bit_and_loads_sdk(monkeypatch: pytest.MonkeyPatch):
    wheel_bytes = _build_fake_wheel_bytes()
    asset = _pin_current_platform(monkeypatch, wheel_bytes)
    requests_seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        return httpx.Response(200, content=wheel_bytes)

    transport = httpx.MockTransport(_handler)
    result = install_cua_driver(transport=transport)

    assert result.version == PINNED_CUA_DRIVER_VERSION
    assert result.sha256 == asset.sha256
    assert len(requests_seen) == 1
    assert (cua_driver_root() / "manifest.json").is_file()
    manifest = json.loads((cua_driver_root() / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == PINNED_CUA_DRIVER_VERSION
    assert manifest["sha256"] == asset.sha256

    if os.name != "nt":
        bin_mode = stat.S_IMODE((result.site_dir / "cua_driver" / "bin" / "cua-driver").stat().st_mode)
        init_mode = stat.S_IMODE((result.site_dir / "cua_driver" / "__init__.py").stat().st_mode)
        assert bin_mode == 0o755
        assert init_mode == 0o644

    # Second call is idempotent with zero HTTP calls
    result2 = install_cua_driver(transport=transport)
    assert result2 == result
    assert len(requests_seen) == 1

    # force=True reinstalls
    result3 = install_cua_driver(force=True, transport=transport)
    assert result3 == result
    assert len(requests_seen) == 2

    sdk = load_cua_driver_sdk()
    assert sdk.__version__ == PINNED_CUA_DRIVER_VERSION
    assert sdk.MARKER == "loaded-from-managed-dir"


def test_install_rejects_bad_checksum_size_and_http_status_without_leaving_files(monkeypatch: pytest.MonkeyPatch):
    wheel_bytes = _build_fake_wheel_bytes()

    # Checksum mismatch
    _pin_current_platform(monkeypatch, wheel_bytes, sha_override="0" * 64)
    with pytest.raises(CuaInstallError) as exc_sha:
        install_cua_driver(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=wheel_bytes)))
    assert exc_sha.value.code == "CHECKSUM_MISMATCH"
    assert not (cua_driver_root() / PINNED_CUA_DRIVER_VERSION).exists()
    assert installed_driver() is None

    # Size exceeded
    _pin_current_platform(monkeypatch, wheel_bytes, size_override=len(wheel_bytes) - 1)
    with pytest.raises(CuaInstallError) as exc_size:
        install_cua_driver(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=wheel_bytes)))
    assert exc_size.value.code == "SIZE_MISMATCH"
    assert not (cua_driver_root() / PINNED_CUA_DRIVER_VERSION).exists()

    # Non-200 HTTP response
    _pin_current_platform(monkeypatch, wheel_bytes)
    with pytest.raises(CuaInstallError) as exc_http:
        install_cua_driver(transport=httpx.MockTransport(lambda _r: httpx.Response(503)))
    assert exc_http.value.code == "DOWNLOAD_FAILED"
    assert not (cua_driver_root() / PINNED_CUA_DRIVER_VERSION).exists()


def test_install_offline_wheel_override_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    wheel_bytes = _build_fake_wheel_bytes()
    _pin_current_platform(monkeypatch, wheel_bytes)

    local_whl = tmp_path / "local.whl"
    local_whl.write_bytes(wheel_bytes)
    monkeypatch.setenv(WHEEL_PATH_ENV_VAR, str(local_whl))

    transport_calls = 0

    def _fail_transport(_req: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        raise AssertionError("HTTP transport must not be called for offline wheel")

    installed = install_cua_driver(transport=httpx.MockTransport(_fail_transport))
    assert installed.version == PINNED_CUA_DRIVER_VERSION
    assert transport_calls == 0

    # Mutating one byte fails checksum
    tampered = tmp_path / "tampered.whl"
    mutated = bytearray(wheel_bytes)
    mutated[-1] ^= 0xFF
    tampered.write_bytes(bytes(mutated))
    monkeypatch.setenv(WHEEL_PATH_ENV_VAR, str(tampered))
    with pytest.raises(CuaInstallError) as exc_tampered:
        install_cua_driver(force=True, transport=httpx.MockTransport(_fail_transport))
    assert exc_tampered.value.code == "CHECKSUM_MISMATCH"

    # Relative path rejected
    monkeypatch.setenv(WHEEL_PATH_ENV_VAR, "relative/wheel.whl")
    with pytest.raises(CuaInstallError) as exc_rel:
        install_cua_driver(force=True, transport=httpx.MockTransport(_fail_transport))
    assert exc_rel.value.code == "WHEEL_SOURCE_INVALID"

    # Symlink rejected
    if os.name != "nt":
        link_path = tmp_path / "link.whl"
        link_path.symlink_to(local_whl)
        monkeypatch.setenv(WHEEL_PATH_ENV_VAR, str(link_path))
        with pytest.raises(CuaInstallError) as exc_sym:
            install_cua_driver(force=True, transport=httpx.MockTransport(_fail_transport))
        assert exc_sym.value.code == "WHEEL_SOURCE_INVALID"


@pytest.mark.parametrize(
    "bad_entry",
    [
        ("cua_driver/../../escape.py", b"bad"),
        ("/etc/passwd", b"bad"),
        ("other_pkg/__init__.py", b"bad"),
    ],
)
def test_install_rejects_unsafe_archive_entries(monkeypatch: pytest.MonkeyPatch, bad_entry: tuple[str, bytes]):
    wheel_bytes = _build_fake_wheel_bytes(extra_entries=[bad_entry])
    _pin_current_platform(monkeypatch, wheel_bytes)
    with pytest.raises(CuaInstallError) as exc_info:
        install_cua_driver(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=wheel_bytes)))
    assert exc_info.value.code == "UNSAFE_ARCHIVE"
    assert not (cua_driver_root() / PINNED_CUA_DRIVER_VERSION).exists()


def test_install_rejects_symlink_member_in_archive(monkeypatch: pytest.MonkeyPatch):
    sym_info = zipfile.ZipInfo("cua_driver/link.py")
    sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    wheel_bytes = _build_fake_wheel_bytes(extra_entries=[(sym_info, b"/etc/passwd")])
    _pin_current_platform(monkeypatch, wheel_bytes)
    with pytest.raises(CuaInstallError) as exc_info:
        install_cua_driver(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=wheel_bytes)))
    assert exc_info.value.code == "UNSAFE_ARCHIVE"


def test_load_cua_driver_sdk_raises_when_not_installed():
    with pytest.raises(ComputerError) as exc_info:
        load_cua_driver_sdk()
    assert exc_info.value.code is ComputerErrorCode.DRIVER_NOT_INSTALLED
