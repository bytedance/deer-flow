"""Local single-user Cua driver backend running a bounded embedded driver child process."""

from __future__ import annotations

import asyncio
import base64
import csv
import inspect
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import Any

import yaml

from deerflow.community.cua.driver_calls import (
    REQUIRED_DRIVER_TOOLS,
    CuaDriverBackend,
    DriverCallResult,
    extract_windows_list,
    map_driver_error_code,
)
from deerflow.community.cua.installer import cua_driver_root, load_cua_driver_sdk
from deerflow.computer.backend import BackendCapabilities, Frame, Observation
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.policy import local_driver_refusal
from deerflow.config.computer_use_config import ComputerLocalAppGrant
from deerflow.utils.atomic_write import publish_bytes_atomically
from deerflow.utils.file_lock import retry_until_locked

logger = logging.getLogger(__name__)

_MANIFEST_TOOLS = [
    "list_windows",
    "get_window_state",
    "click",
    "type_text",
    "press_key",
    "scroll",
    "drag",
]
_ACTION_DRIVER_TOOLS = frozenset({"click", "type_text", "press_key", "scroll", "drag"})
_PID_DISCOVERY_TIMEOUT_SECONDS = 3.0
_LSAPPINFO_HEADER_RE = re.compile(r'^\s*\d+\)\s+"(.*)"\s+ASN:')
_LSAPPINFO_BUNDLE_RE = re.compile(r'^\s*bundleID="([^"]+)"')
_LSAPPINFO_EXEC_RE = re.compile(r'^\s*executable path="([^"]+)"')
_LSAPPINFO_PID_RE = re.compile(r"^\s*pid\s*=\s*(\d+)\b")


def _safe_realpath(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _parse_macos_lsappinfo(output: str, apps: Sequence[ComputerLocalAppGrant]) -> list[int]:
    matched: set[int] = set()
    app_name: str | None = None
    bundle_id: str | None = None
    exec_path: str | None = None
    pid: int | None = None

    def _flush() -> None:
        if pid is None or pid <= 0:
            return
        exec_real = _safe_realpath(exec_path) if exec_path else None
        exec_base_cf = PurePosixPath(exec_path).name.casefold() if exec_path else None
        bundle_cf = bundle_id.casefold() if bundle_id else None
        name_cf = app_name.casefold() if app_name else None
        for grant in apps:
            if grant.bundle_id is not None:
                target_cf = grant.bundle_id.casefold()
                if bundle_cf == target_cf or name_cf == target_cf or exec_base_cf == target_cf:
                    matched.add(pid)
                    return
            elif grant.executable is not None and exec_path is not None:
                if exec_path == grant.executable or exec_real == _safe_realpath(grant.executable):
                    matched.add(pid)
                    return

    for line in output.splitlines():
        header = _LSAPPINFO_HEADER_RE.match(line)
        if header is not None:
            _flush()
            app_name = header.group(1)
            bundle_id = None
            exec_path = None
            pid = None
            continue
        if app_name is None:
            continue
        bundle_match = _LSAPPINFO_BUNDLE_RE.match(line)
        if bundle_match is not None:
            bundle_id = bundle_match.group(1)
            continue
        exec_match = _LSAPPINFO_EXEC_RE.match(line)
        if exec_match is not None:
            exec_path = exec_match.group(1)
            continue
        pid_match = _LSAPPINFO_PID_RE.match(line)
        if pid_match is not None:
            try:
                pid = int(pid_match.group(1))
            except ValueError:
                pid = None

    _flush()
    return sorted(matched)


def _parse_macos_ps(output: str, apps: Sequence[ComputerLocalAppGrant]) -> list[int]:
    matched: set[int] = set()
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid <= 0:
            continue
        comm = parts[1].strip()
        if not comm:
            continue
        comm_real = _safe_realpath(comm) if "/" in comm else None
        comm_base_cf = PurePosixPath(comm).name.casefold()
        for grant in apps:
            if grant.executable is not None:
                target = grant.executable
                target_name = PurePosixPath(target).name
                if comm == target or (comm_real is not None and comm_real == _safe_realpath(target)) or ("/" not in comm and comm == target_name):
                    matched.add(pid)
                    break
            elif grant.bundle_id is not None and "." not in grant.bundle_id:
                target_cf = grant.bundle_id.casefold()
                if comm_base_cf == target_cf or comm.casefold() == target_cf:
                    matched.add(pid)
                    break
    return sorted(matched)


def _resolve_pids_macos(
    apps: Sequence[ComputerLocalAppGrant],
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[int]:
    matched: set[int] = set()
    lsappinfo_ok = False
    try:
        proc = run_command(
            ["lsappinfo", "list"],
            capture_output=True,
            text=True,
            timeout=_PID_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and proc.stdout:
            lsappinfo_ok = True
            matched.update(_parse_macos_lsappinfo(proc.stdout, apps))
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("macOS lsappinfo PID discovery failed: %s", type(exc).__name__)

    need_ps = not lsappinfo_ok or any(grant.executable is not None for grant in apps) or any(grant.bundle_id is not None and "." not in grant.bundle_id for grant in apps)
    if need_ps:
        try:
            proc = run_command(
                ["ps", "-axo", "pid=,comm="],
                capture_output=True,
                text=True,
                timeout=_PID_DISCOVERY_TIMEOUT_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and proc.stdout:
                matched.update(_parse_macos_ps(proc.stdout, apps))
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("macOS ps PID discovery failed: %s", type(exc).__name__)

    return sorted(matched)


def _resolve_pids_linux(
    apps: Sequence[ComputerLocalAppGrant],
    *,
    proc_root: Path = Path("/proc"),
) -> list[int]:
    matched: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 0:
            continue

        exe_path: str | None = None
        try:
            raw_exe = os.readlink(entry / "exe")
            exe_path = raw_exe.removesuffix(" (deleted)") or None
        except OSError:
            exe_path = None

        comm: str | None = None
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip() or None
        except OSError:
            comm = None

        argv0: str | None = None
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
            first = raw_cmd.split(b"\x00", 1)[0]
            if first:
                argv0 = first.decode("utf-8", errors="replace").strip() or None
        except OSError:
            argv0 = None

        exe_real = _safe_realpath(exe_path) if exe_path else None
        argv0_real = _safe_realpath(argv0) if argv0 and argv0.startswith("/") else None

        for grant in apps:
            if grant.executable is not None:
                target = grant.executable
                target_real = _safe_realpath(target)
                target_name = PurePosixPath(target).name
                if exe_path is not None:
                    if exe_path == target or exe_real == target_real or argv0 == target or (argv0_real is not None and argv0_real == target_real):
                        matched.add(pid)
                        break
                else:
                    if argv0 is not None:
                        if argv0 == target or (argv0_real is not None and argv0_real == target_real) or (not argv0.startswith("/") and PurePosixPath(argv0).name == target_name):
                            matched.add(pid)
                            break
                    elif comm is not None and comm in {target_name, target_name[:15]}:
                        matched.add(pid)
                        break
            elif grant.bundle_id is not None:
                target_cf = grant.bundle_id.casefold()
                if (
                    (comm is not None and comm.casefold() in {target_cf, target_cf[:15]})
                    or (argv0 is not None and PurePosixPath(argv0).name.casefold() == target_cf)
                    or (exe_path is not None and PurePosixPath(exe_path).name.casefold() == target_cf)
                ):
                    matched.add(pid)
                    break
    return sorted(matched)


def _parse_windows_tasklist(output: str, apps: Sequence[ComputerLocalAppGrant]) -> list[int]:
    matched: set[int] = set()
    for row in csv.reader(output.splitlines()):
        if len(row) < 2:
            continue
        image_name = row[0].strip()
        if not image_name:
            continue
        try:
            pid = int(row[1].strip())
        except ValueError:
            continue
        if pid <= 0:
            continue
        image_cf = image_name.casefold()
        for grant in apps:
            if grant.executable is not None:
                target_name = PureWindowsPath(grant.executable).name.casefold()
                if image_cf == target_name or (not target_name.endswith(".exe") and image_cf == f"{target_name}.exe"):
                    matched.add(pid)
                    break
            elif grant.bundle_id is not None:
                target_cf = grant.bundle_id.casefold()
                if image_cf in {target_cf, f"{target_cf}.exe"}:
                    matched.add(pid)
                    break
    return sorted(matched)


def _resolve_pids_windows(
    apps: Sequence[ComputerLocalAppGrant],
    *,
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[int]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": _PID_DISCOVERY_TIMEOUT_SECONDS,
        "check": False,
        "stdin": subprocess.DEVNULL,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    try:
        proc = run_command(["tasklist", "/FO", "CSV", "/NH"], **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Windows tasklist PID discovery failed: %s", type(exc).__name__)
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    return _parse_windows_tasklist(proc.stdout, apps)


def _resolve_allowed_pids_sync(
    apps: Sequence[ComputerLocalAppGrant],
    *,
    platform_name: str | None = None,
) -> list[int]:
    if not apps:
        return []
    plat = sys.platform if platform_name is None else platform_name
    if plat == "darwin":
        return _resolve_pids_macos(apps)
    if plat.startswith("linux"):
        return _resolve_pids_linux(apps)
    if plat == "win32":
        return _resolve_pids_windows(apps)
    return []


class _LocalFileResources:
    """One-shot, thread-safe owner of the per-session manifest file and OS desktop lock fd."""

    def __init__(self, manifest_path: Path | None, lock_fd: int | None) -> None:
        self._lock = threading.Lock()
        self.manifest_path = manifest_path
        self.lock_fd = lock_fd
        self._cleaned = False

    def cleanup(self) -> None:
        with self._lock:
            if self._cleaned:
                return
            self._cleaned = True
            manifest_path = self.manifest_path
            lock_fd = self.lock_fd
            self.manifest_path = None
            self.lock_fd = None
        if manifest_path is not None:
            try:
                manifest_path.unlink(missing_ok=True)
            except Exception:
                pass
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except Exception:
                pass


def _acquire_desktop_lock(lock_path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            def _acquire() -> None:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def _acquire() -> None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        retry_until_locked(_acquire, deadline=time.monotonic())
        return fd
    except TimeoutError:
        os.close(fd)
        raise ComputerError(ComputerErrorCode.DESKTOP_BUSY) from None
    except BaseException:
        os.close(fd)
        raise


def _build_manifest_payload(
    *,
    apps: Sequence[ComputerLocalAppGrant],
    ttl_seconds: int,
    idle_timeout_seconds: int,
) -> dict[str, Any]:
    app_entries: list[dict[str, Any]] = []
    for grant in apps:
        if grant.bundle_id is not None:
            app_entries.append({"bundle_id": grant.bundle_id, "launch": False, "windows": "all"})
        elif grant.executable is not None:
            app_entries.append({"executable": grant.executable, "launch": False, "windows": "all"})
    expires_minutes = max(1, math.ceil(ttl_seconds / 60))
    idle_minutes = min(expires_minutes, max(1, math.ceil(idle_timeout_seconds / 60)))
    return {
        "version": 3,
        "expires_after": f"{expires_minutes}m",
        "idle_timeout": f"{idle_minutes}m",
        "allow": {"tools": list(_MANIFEST_TOOLS)},
        "resources": {
            "apps": app_entries,
            "desktop": {"display": False},
        },
    }


def _extract_listed_tool_names(raw_json: object) -> set[str]:
    if not isinstance(raw_json, str):
        return set()
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return set()
    if isinstance(parsed, list):
        entries = parsed
    elif isinstance(parsed, Mapping) and isinstance(parsed.get("tools"), list):
        entries = parsed["tools"]
    else:
        return set()
    return {item["name"] for item in entries if isinstance(item, Mapping) and isinstance(item.get("name"), str) and item["name"]}


class CuaLocalDriverBackend(CuaDriverBackend):
    """Local bounded cua-driver backend (single-user local mode only)."""

    def __init__(
        self,
        *,
        config: object,
        apps: Sequence[ComputerLocalAppGrant],
        lease_id: str,
        ttl_seconds: int,
        idle_timeout_seconds: int,
        sdk_loader: Callable[[], ModuleType] = load_cua_driver_sdk,
    ) -> None:
        super().__init__()
        self._config = config
        self._apps = tuple(apps)
        self._lease_id = lease_id
        self._ttl_seconds = ttl_seconds
        self._idle_timeout_seconds = idle_timeout_seconds
        self._sdk_loader = sdk_loader
        self._capabilities = BackendCapabilities(human_input=False, stream=False)
        self._sdk: ModuleType | None = None
        self._resources: _LocalFileResources | None = None
        self._host: Any | None = None
        self._driver: Any | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._pending_stop: tuple[Any | None, _LocalFileResources | None] | None = None
        self._late_cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def _manifest_path(self) -> Path | None:
        return self._resources.manifest_path if self._resources is not None else None

    @property
    def _lock_fd(self) -> int | None:
        return self._resources.lock_fd if self._resources is not None else None

    @property
    def name(self) -> str:
        return "local_cua_driver"

    @property
    def target_id(self) -> str:
        return "local"

    @property
    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    @property
    def supports_in_place_renewal(self) -> bool:
        return False

    def _prepare_host_sync(self, aborted: threading.Event | None = None) -> tuple[ModuleType, _LocalFileResources, Any]:
        if local_driver_refusal(self._config) is not None:
            raise ComputerError(ComputerErrorCode.LOCAL_BACKEND_REFUSED)

        env_perm_mode = os.environ.get("CUA_DRIVER_PERMISSION_MODE")
        if env_perm_mode is not None and env_perm_mode.strip() != "bounded":
            raise ComputerError(ComputerErrorCode.LOCAL_BACKEND_REFUSED)
        if "CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS" in os.environ:
            raise ComputerError(ComputerErrorCode.LOCAL_BACKEND_REFUSED)

        sdk = self._sdk_loader()

        root = cua_driver_root()
        root.mkdir(parents=True, exist_ok=True)
        lock_fd = _acquire_desktop_lock(root / "desktop.lock")
        resources = _LocalFileResources(None, lock_fd)
        try:
            sessions_dir = root / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(sessions_dir, 0o700)
            manifest_path = sessions_dir / f"{self._lease_id}.yaml"
            resources.manifest_path = manifest_path
            manifest_data = _build_manifest_payload(
                apps=self._apps,
                ttl_seconds=self._ttl_seconds,
                idle_timeout_seconds=self._idle_timeout_seconds,
            )
            publish_bytes_atomically(
                manifest_path,
                yaml.safe_dump(manifest_data, sort_keys=False).encode("utf-8"),
            )
            options = sdk.EmbeddedDriverHostOptions(
                binary_path=str(sdk.get_binary_path()),
                host_bundle_id="org.deerflow.gateway",
                socket_path=None,
                startup_timeout_ms=15000,
                shutdown_timeout_ms=3000,
                permission_mode=sdk.EmbeddedPermissionMode.BOUNDED,
                capability_manifest_path=str(manifest_path),
                approve_capability_manifest=True,
                session_policy_path=None,
                approve_session_policy=False,
                dangerously_bypass_approvals=False,
                environment=[
                    sdk.EmbeddedEnvironmentVariable(
                        name="CUA_DRIVER_RS_TELEMETRY_ENABLED",
                        value="false",
                    )
                ],
                inherit_stderr=False,
                no_overlay=False,
                capture_stderr=True,
            )
            host = sdk.EmbeddedCuaDriverHost.with_options(options)
            if aborted is not None and aborted.is_set():
                resources.cleanup()
                raise asyncio.CancelledError()
            return sdk, resources, host
        except BaseException:
            resources.cleanup()
            raise

    def _sdk_error_types(self, sdk: ModuleType) -> tuple[type[BaseException], ...]:
        types: list[type[BaseException]] = []
        for attr in ("DriverError", "EmbeddedDriverError"):
            candidate = getattr(sdk, attr, None)
            if isinstance(candidate, type) and issubclass(candidate, BaseException):
                types.append(candidate)
        return tuple(types)

    async def open(self) -> None:
        aborted = threading.Event()
        loop = asyncio.get_running_loop()
        prepare_future = loop.run_in_executor(None, self._prepare_host_sync, aborted)

        def _cleanup_aborted_prepare(fut: asyncio.Future[tuple[ModuleType, _LocalFileResources, Any]]) -> None:
            if fut.cancelled():
                return
            try:
                _sdk, res, _host = fut.result()
            except BaseException:
                return
            try:
                loop.run_in_executor(None, res.cleanup)
            except RuntimeError:
                res.cleanup()

        try:
            sdk, resources, host = await asyncio.shield(prepare_future)
        except BaseException:
            aborted.set()
            if prepare_future.done():
                _cleanup_aborted_prepare(prepare_future)
            else:
                prepare_future.add_done_callback(_cleanup_aborted_prepare)
            raise

        self._sdk = sdk
        self._resources = resources
        self._host = host
        sdk_errors = self._sdk_error_types(sdk)

        try:
            conn = await host.start()
            connect_future = loop.run_in_executor(None, sdk.CuaDriver.connect, conn.socket_path)

            def _cleanup_aborted_connect(fut: asyncio.Future[Any]) -> None:
                if fut.cancelled():
                    return
                try:
                    late_driver = fut.result()
                except BaseException:
                    return
                if late_driver is None:
                    return
                shutdown_fn = getattr(late_driver, "shutdown", None)
                if not callable(shutdown_fn):
                    return
                try:
                    maybe_coro = shutdown_fn()
                    if inspect.isawaitable(maybe_coro):

                        async def _run_shutdown(coro: Any) -> None:
                            try:
                                await coro
                            except Exception:
                                pass

                        try:
                            task = loop.create_task(_run_shutdown(maybe_coro))
                        except RuntimeError:
                            if inspect.iscoroutine(maybe_coro):
                                maybe_coro.close()
                        else:
                            self._late_cleanup_tasks.add(task)
                            task.add_done_callback(self._late_cleanup_tasks.discard)
                except Exception:
                    pass

            try:
                driver = await asyncio.shield(connect_future)
            except BaseException:
                if connect_future.done():
                    _cleanup_aborted_connect(connect_future)
                else:
                    connect_future.add_done_callback(_cleanup_aborted_connect)
                raise

            self._driver = driver
            tools_json = await driver.list_tools_json()
            tool_names = _extract_listed_tool_names(tools_json)
            if not REQUIRED_DRIVER_TOOLS.issubset(tool_names):
                raise ComputerError(ComputerErrorCode.BACKEND_INCOMPATIBLE)
        except ComputerError:
            await self.close()
            raise
        except BaseException as exc:
            await self.close()
            if sdk_errors and isinstance(exc, sdk_errors):
                logger.warning("Local Cua driver startup failed: %s", type(exc).__name__)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
            raise

    def _resolve_allowed_pids(self) -> list[int]:
        return _resolve_allowed_pids_sync(self._apps)

    async def _list_windows_observation(self) -> Observation:
        pids = await asyncio.to_thread(self._resolve_allowed_pids)
        if not pids:
            return Observation(
                kind="windows",
                text="",
                element_count=0,
                truncated=False,
                frame=None,
                window_id=None,
                backend_ref=None,
            )

        aggregated_windows: list[dict[str, Any]] = []
        seen_window_ids: set[int] = set()
        fallback_texts: list[str] = []

        for pid in pids:
            try:
                result = await self._invoke("list_windows", {"pid": pid}, viewer=False, is_action=False)
            except ComputerError as exc:
                if exc.code in {
                    ComputerErrorCode.BACKEND_UNAVAILABLE,
                    ComputerErrorCode.NO_SESSION,
                    ComputerErrorCode.INTERNAL,
                }:
                    raise
                logger.debug("Skipping local list_windows for one PID due to %s", exc.code.value)
                continue

            windows = extract_windows_list(result)
            if isinstance(windows, list):
                for entry in windows:
                    if not isinstance(entry, Mapping):
                        continue
                    wid = entry.get("window_id")
                    if isinstance(wid, int) and not isinstance(wid, bool):
                        if wid in seen_window_ids:
                            continue
                        seen_window_ids.add(wid)
                    if "pid" in entry:
                        aggregated_windows.append(dict(entry))
                    else:
                        aggregated_windows.append({**entry, "pid": pid})
            elif result.text:
                fallback_texts.append(result.text)

        if aggregated_windows or not fallback_texts:
            lines = self._update_window_pids(aggregated_windows)
            return Observation(
                kind="windows",
                text="\n".join(lines),
                element_count=len(lines),
                truncated=False,
                frame=None,
                window_id=None,
                backend_ref=None,
            )

        text = "\n".join(fallback_texts)
        line_count = len([line for line in text.splitlines() if line.strip()])
        return Observation(
            kind="windows",
            text=text,
            element_count=line_count,
            truncated=False,
            frame=None,
            window_id=None,
            backend_ref=None,
        )

    async def _call(self, tool: str, arguments: dict[str, Any], *, viewer: bool = False) -> DriverCallResult:
        if viewer:
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
        driver = self._driver
        sdk = self._sdk
        if driver is None or sdk is None:
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)

        driver_error_cls = getattr(sdk, "DriverError", None)
        tool_error_cls = getattr(driver_error_cls, "Tool", None) if driver_error_cls is not None else None
        sdk_errors = self._sdk_error_types(sdk)

        try:
            result = await driver.call_tool(tool, json.dumps(arguments))
        except BaseException as exc:
            if isinstance(tool_error_cls, type) and issubclass(tool_error_cls, BaseException) and isinstance(exc, tool_error_cls):
                raw_code = getattr(exc, "error_code", None)
                raise ComputerError(map_driver_error_code(raw_code if isinstance(raw_code, str) else None, is_action=tool in _ACTION_DRIVER_TOOLS)) from None
            if sdk_errors and isinstance(exc, sdk_errors):
                logger.warning("Local Cua driver call failed: %s", type(exc).__name__)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
            raise

        images: list[Frame] = []
        for img in getattr(result, "images", ()) or ():
            data_b64 = getattr(img, "data_base64", None)
            mime = getattr(img, "mime_type", None) or "image/png"
            if isinstance(data_b64, str):
                try:
                    images.append(Frame(data=base64.b64decode(data_b64), mime_type=mime))
                except ValueError:
                    continue

        structured_raw = getattr(result, "structured_json", None)
        structured: Mapping[str, Any] = {}
        if isinstance(structured_raw, str) and structured_raw:
            try:
                parsed = json.loads(structured_raw)
                if isinstance(parsed, Mapping):
                    structured = parsed
            except ValueError:
                structured = {}

        return DriverCallResult(
            text=str(getattr(result, "text", "") or ""),
            images=tuple(images),
            structured=structured,
            is_error=getattr(result, "is_error", False) is True,
            error_code=getattr(result, "error_code", None),
        )

    async def _stop_host_and_cleanup(
        self,
        host: Any | None,
        resources: _LocalFileResources | None,
    ) -> None:
        try:
            if host is not None:
                try:
                    await host.stop()
                except Exception:
                    pass
        finally:
            if resources is not None:
                try:
                    await asyncio.to_thread(resources.cleanup)
                except BaseException:
                    resources.cleanup()
                    raise

    async def close(self) -> None:
        driver = self._driver
        self._driver = None
        if self._close_task is None and self._pending_stop is None:
            host = self._host
            resources = self._resources
            self._host = None
            self._resources = None
            self._sdk = None
            if host is not None or resources is not None:
                self._pending_stop = (host, resources)

        cancellation: asyncio.CancelledError | None = None
        if driver is not None:
            try:
                await driver.shutdown()
            except asyncio.CancelledError as exc:
                cancellation = exc
            except Exception:
                pass

        if self._close_task is None and self._pending_stop is not None:
            host, resources = self._pending_stop
            self._pending_stop = None
            self._close_task = asyncio.create_task(self._stop_host_and_cleanup(host, resources))

        if self._close_task is not None:
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc

        if cancellation is not None:
            raise cancellation
