from __future__ import annotations

import logging
import os
import posixpath
import shutil
import subprocess
import threading
import weakref

from deerflow.config.sandbox_config import BwrapSandboxConfig
from deerflow.sandbox.command_scope import command_lock, current_command_scope
from deerflow.sandbox.env_policy import build_sandbox_env
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.local.local_sandbox import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    LocalSandbox,
    PathMapping,
    cancel_command_scope_for,
)
from deerflow.sandbox.sandbox import CommandOutput, Sandbox, _validate_extra_env
from deerflow.sandbox.search import GrepMatch

logger = logging.getLogger(__name__)

_SYSTEM_RO_BINDS = ("/usr", "/usr/local")
_SYSTEM_ETC_RO_BINDS = (
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/hosts",
    "/etc/ssl/certs",
    "/etc/ssl/openssl.cnf",
    "/etc/ca-certificates",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/localtime",
    "/etc/terminfo",
    "/etc/inputrc",
    "/etc/bash.bashrc",
)
_SYSTEM_LINK_PATHS = ("/bin", "/lib", "/lib64", "/sbin")


class _SharedCgroupLock:
    """A weak-referenceable lock shared across sandbox cache replacements."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, timeout: float = -1) -> bool:
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self._lock.release()


_CGROUP_LOCKS: weakref.WeakValueDictionary[str, _SharedCgroupLock] = weakref.WeakValueDictionary()
_CGROUP_LOCKS_GUARD = threading.Lock()


def _cgroup_lock_for(sandbox_id: str) -> _SharedCgroupLock:
    with _CGROUP_LOCKS_GUARD:
        lock = _CGROUP_LOCKS.get(sandbox_id)
        if lock is None:
            lock = _SharedCgroupLock()
            _CGROUP_LOCKS[sandbox_id] = lock
        return lock


def _cpu_limits(value: str) -> tuple[str, str | None]:
    if value.endswith("%"):
        return value, None
    quota, period = value.split()
    return (
        f"{int(quota) * 100 / int(period):g}%",
        f"{int(period) / 1000:g}ms",
    )


def _is_acp_workspace(path: str) -> bool:
    return path == "/mnt/acp-workspace" or path.startswith("/mnt/acp-workspace/")


class BwrapSandbox(Sandbox):
    """Host-backed file tools plus bubblewrap-isolated command execution."""

    supports_command_cancellation = True
    persistent_shell_sessions = False
    marks_read_failures = True

    def __init__(
        self,
        id: str,
        path_mappings: list[PathMapping] | None = None,
        environment: dict[str, str] | None = None,
        *,
        bwrap_config: BwrapSandboxConfig | None = None,
        bwrap_path: str | None = None,
        systemd_run_path: str | None = None,
        validate_cgroup: bool = True,
    ) -> None:
        super().__init__(id)
        self.path_mappings = path_mappings or []
        self._delegate = LocalSandbox(
            id,
            path_mappings=self.path_mappings,
            environment=environment,
            translate_content_paths=False,
        )
        self._agent_written_paths = self._delegate._agent_written_paths
        self._bwrap_config = bwrap_config or BwrapSandboxConfig()
        self._bwrap_path = bwrap_path or shutil.which("bwrap")
        if not self._bwrap_path:
            raise SandboxRuntimeError("BwrapSandbox requires bubblewrap (bwrap) on PATH.")
        self._bash_path = "/bin/bash" if os.path.exists("/bin/bash") else "/usr/bin/bash"
        if not os.path.exists(self._bash_path):
            raise SandboxRuntimeError("BwrapSandbox requires bash inside the Linux runtime.")
        self._systemd_run_path = systemd_run_path
        self._cgroup_lock = _cgroup_lock_for(id)
        if validate_cgroup:
            self._validate_cgroup_limits()

    def cancel_command_scope(self, scope_id: str) -> None:
        cancel_command_scope_for(self, scope_id)

    def _system_ro_binds(self) -> list[str]:
        args: list[str] = []
        for path in _SYSTEM_RO_BINDS:
            if os.path.exists(path):
                args.extend(["--ro-bind", path, path])
        for path in _SYSTEM_LINK_PATHS:
            if os.path.islink(path):
                args.extend(["--symlink", os.readlink(path), path])
            elif os.path.exists(path):
                args.extend(["--ro-bind", path, path])
        return args

    def _system_etc_binds(self) -> list[str]:
        args: list[str] = []
        for path in _SYSTEM_ETC_RO_BINDS:
            if os.path.exists(path):
                args.extend(["--ro-bind", os.path.realpath(path), path])
        resolv_conf = "/etc/resolv.conf"
        if os.path.exists(resolv_conf):
            args.extend(["--ro-bind", os.path.realpath(resolv_conf), resolv_conf])
        return args

    def _normalize_virtual_path(self, path: str) -> str:
        if not isinstance(path, str) or not path.startswith("/"):
            raise PermissionError(f"Sandbox path must be absolute: {path!r}")
        normalized = posixpath.normpath(path.replace("\\", "/"))
        if not normalized.startswith("/"):
            raise PermissionError(f"Sandbox path escapes the virtual root: {path!r}")
        return normalized

    def _virtual_parent_children(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        children: list[str] = []
        for mapping in self.path_mappings:
            if not mapping.container_path.startswith(prefix):
                continue
            child = mapping.container_path[len(prefix) :]
            if not child or "/" in child or not os.path.isdir(mapping.local_path):
                continue
            children.append(f"{path.rstrip('/')}/{child}/")
        return sorted(set(children))

    def _authorize_path(
        self,
        path: str,
        *,
        write: bool = False,
        allow_virtual_parent: bool = False,
    ) -> str:
        normalized = self._normalize_virtual_path(path)
        mapping_match = self._delegate._find_path_mapping(normalized)
        if mapping_match is None:
            if allow_virtual_parent and self._virtual_parent_children(normalized):
                return normalized
            raise PermissionError(f"Path is not within an authorized sandbox mount: {path}")
        resolved = self._delegate._resolve_path_with_mapping(normalized)
        if write and (mapping_match[0].read_only or _is_acp_workspace(normalized) or self._delegate._is_resolved_path_read_only(resolved)):
            raise PermissionError(f"Write access to read-only path is not allowed: {path}")
        return normalized

    def _bwrap_command(self, command: str) -> list[str]:
        args = [
            self._bwrap_path,
            "--die-with-parent",
            "--new-session",
            "--unshare-all",
            "--unshare-user",
            "--unshare-cgroup",
        ]
        if self._bwrap_config.share_network:
            args.append("--share-net")
        args.extend(
            [
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--cap-drop",
                "ALL",
            ]
        )
        args.extend(self._system_ro_binds())
        args.extend(self._system_etc_binds())
        for mapping in sorted(
            self.path_mappings,
            key=lambda item: len(item.container_path),
        ):
            if not os.path.exists(mapping.local_path):
                if mapping.read_only:
                    logger.warning("Skipping missing read-only bwrap bind source: %s", mapping.local_path)
                    continue
                logger.error(
                    "Missing required bwrap bind source: host=%s mount=%s",
                    mapping.local_path,
                    mapping.container_path,
                )
                raise SandboxRuntimeError(f"Required bwrap bind source is missing for virtual mount: {mapping.container_path}")
            flag = "--ro-bind" if mapping.read_only or _is_acp_workspace(mapping.container_path) else "--bind"
            args.extend([flag, mapping.local_path, mapping.container_path])
        if any(mapping.container_path.rstrip("/") == "/mnt/user-data/workspace" for mapping in self.path_mappings):
            args.extend(["--chdir", "/mnt/user-data/workspace"])
        args.extend(["--", self._bash_path, "-c", command])
        return args

    def _cgroup_wrapper(self) -> list[str]:
        cgroup = self._bwrap_config.cgroup
        if cgroup is None or not cgroup.enabled:
            return []
        has_memory = bool(cgroup.memory_max)
        has_pids = bool(cgroup.pids_max)
        has_cpu = bool(cgroup.cpu_max and cgroup.cpu_max != "max")
        if not any((has_memory, has_pids, has_cpu)):
            return []
        systemd_run = self._systemd_run_path or shutil.which("systemd-run")
        if not systemd_run:
            raise SandboxRuntimeError("bwrap cgroup limits require systemd-run; use a Linux systemd user session with cgroup v2 delegation, or disable sandbox.bwrap.cgroup.")
        args = [systemd_run, "--user", "--scope", "--quiet", "--collect"]
        if has_memory:
            args.extend(["-p", f"MemoryMax={cgroup.memory_max}"])
        if has_pids:
            args.extend(["-p", f"TasksMax={cgroup.pids_max}"])
        if has_cpu:
            quota, period = _cpu_limits(cgroup.cpu_max)
            args.extend(["-p", f"CPUQuota={quota}"])
            if period is not None:
                args.extend(["-p", f"CPUQuotaPeriodSec={period}"])
        args.append("--")
        return args

    def _validate_cgroup_limits(self) -> None:
        wrapper = self._cgroup_wrapper()
        if not wrapper:
            return
        try:
            result = subprocess.run(
                [*wrapper, "/bin/true"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxRuntimeError(f"bwrap cgroup validation failed: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.strip() or f"systemd-run exited {result.returncode}"
            raise SandboxRuntimeError(f"bwrap cgroup validation failed: {detail}")

    @staticmethod
    def _timeout_notice(timeout: float) -> str:
        duration = LocalSandbox._format_timeout_duration(timeout)
        return f"Command timed out after {duration} and was terminated. Bwrap runs each command in its own PID namespace; background processes do not survive the command. Run long-lived work as a separate later command."

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandOutput:
        _validate_extra_env(env)
        timeout = DEFAULT_COMMAND_TIMEOUT_SECONDS if timeout is None else timeout
        wrapper = self._cgroup_wrapper()
        args = [*wrapper, *self._bwrap_command(command)]
        injected = {**self._delegate.environment, **(env or {})}
        sandbox_env = build_sandbox_env(injected)
        sandbox_env["HOME"] = "/mnt/user-data/workspace" if any(mapping.container_path.rstrip("/") == "/mnt/user-data/workspace" for mapping in self.path_mappings) else "/tmp"
        sandbox_env["TMPDIR"] = "/tmp"
        if wrapper:
            with command_lock(self._cgroup_lock, current_command_scope(self)):
                stdout, stderr, returncode, timed_out = LocalSandbox._run_posix_command(args, timeout, sandbox_env)
        else:
            stdout, stderr, returncode, timed_out = LocalSandbox._run_posix_command(args, timeout, sandbox_env)
        output = stdout
        if stderr:
            output += f"\nStd Error:\n{stderr}" if output else stderr
        if timed_out:
            notice = self._timeout_notice(timeout)
            output += f"\n{notice}" if output else notice
            output += "\nExit Code: 124"
        elif returncode != 0:
            output += f"\nExit Code: {returncode}"
        final_output = output if output else "(no output)"
        return CommandOutput(final_output, 124 if timed_out else returncode)

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        authorized = self._authorize_path(path)
        return self._delegate.read_file(
            authorized,
            start_line=start_line,
            end_line=end_line,
        )

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        authorized = self._authorize_path(path)
        return self._delegate.download_file(authorized, max_bytes=max_bytes)

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        normalized = self._normalize_virtual_path(path)
        if self._delegate._find_path_mapping(normalized) is None:
            children = self._virtual_parent_children(normalized)
            if children:
                return children
            raise PermissionError(f"Path is not within an authorized sandbox mount: {path}")
        authorized = self._authorize_path(normalized)
        return self._delegate.list_dir(authorized, max_depth=max_depth)

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        authorized = self._authorize_path(path, write=True)
        self._delegate.write_file(authorized, content, append=append)

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        authorized = self._authorize_path(path, allow_virtual_parent=True)
        return self._delegate.glob(
            authorized,
            pattern,
            include_dirs=include_dirs,
            max_results=max_results,
        )

    def grep(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        literal: bool = False,
        case_sensitive: bool = False,
        max_results: int = 100,
    ) -> tuple[list[GrepMatch], bool]:
        authorized = self._authorize_path(path, allow_virtual_parent=True)
        return self._delegate.grep(
            authorized,
            pattern,
            glob=glob,
            literal=literal,
            case_sensitive=case_sensitive,
            max_results=max_results,
        )

    def update_file(self, path: str, content: bytes) -> None:
        authorized = self._authorize_path(path, write=True)
        self._delegate.update_file(authorized, content)
