from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
from contextlib import suppress

from deerflow.config.sandbox_config import BwrapSandboxConfig
from deerflow.sandbox.command_scope import COMMAND_OWNER_ENV
from deerflow.sandbox.env_policy import build_sandbox_env
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.local.local_sandbox import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    LocalSandbox,
    PathMapping,
)
from deerflow.sandbox.sandbox import CommandOutput, Sandbox, _validate_extra_env
from deerflow.sandbox.search import GrepMatch

logger = logging.getLogger(__name__)

_SYSTEM_RO_BINDS = ("/usr", "/usr/local", "/etc")
_SYSTEM_LINK_PATHS = ("/bin", "/lib", "/lib64", "/sbin")


def _cpu_quota(value: str) -> str:
    if value.endswith("%"):
        return value
    quota, period = value.split()
    return f"{int(quota) * 100 / int(period):g}%"


class BwrapSandbox(Sandbox):
    """Host-backed file tools plus bubblewrap-isolated command execution."""

    supports_command_cancellation = True
    persistent_shell_sessions = False

    def __init__(
        self,
        id: str,
        path_mappings: list[PathMapping] | None = None,
        environment: dict[str, str] | None = None,
        *,
        bwrap_config: BwrapSandboxConfig | None = None,
        bwrap_path: str | None = None,
        systemd_run_path: str | None = None,
    ) -> None:
        super().__init__(id)
        self.path_mappings = path_mappings or []
        self._delegate = LocalSandbox(
            id,
            path_mappings=self.path_mappings,
            environment=environment,
        )
        self._agent_written_paths = self._delegate._agent_written_paths
        self._bwrap_config = bwrap_config or BwrapSandboxConfig()
        self._bwrap_path = bwrap_path or shutil.which("bwrap")
        if not self._bwrap_path:
            raise SandboxRuntimeError("BwrapSandbox requires bubblewrap (bwrap) on PATH.")
        self._systemd_run_path = systemd_run_path

    def cancel_command_scope(self, scope_id: str) -> None:
        scope = self._command_scopes.find(scope_id)
        if scope is None:
            return
        self.request_command_cancel(scope_id)
        with scope.lock:
            processes = list(scope.processes)
        for process in processes:
            if process.poll() is None:
                LocalSandbox._terminate_process_group(process, process.pid)
                continue
            members = subprocess.run(
                ["pgrep", "-g", str(process.pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            pids = ",".join(x for x in members.stdout.split() if x.isdecimal())
            if not pids:
                continue
            result = subprocess.run(
                ["ps", "eww", "-o", "command=", "-p", pids],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            if f"{COMMAND_OWNER_ENV}={scope.token}" in result.stdout:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)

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
        for mapping in sorted(
            self.path_mappings,
            key=lambda item: len(item.container_path),
        ):
            if not os.path.exists(mapping.local_path):
                logger.warning(
                    "Skipping missing bwrap bind source: %s",
                    mapping.local_path,
                )
                continue
            flag = "--ro-bind" if mapping.read_only else "--bind"
            args.extend([flag, mapping.local_path, mapping.container_path])
        if any(mapping.container_path.rstrip("/") == "/mnt/user-data/workspace" for mapping in self.path_mappings):
            args.extend(["--chdir", "/mnt/user-data/workspace"])
        args.extend(["--", "/bin/sh", "-c", command])
        return args

    def _cgroup_wrapper(self) -> list[str]:
        cgroup = self._bwrap_config.cgroup
        if cgroup is None or not cgroup.enabled:
            return []
        if not any((cgroup.memory_max, cgroup.pids_max, cgroup.cpu_max)):
            return []
        systemd_run = self._systemd_run_path or shutil.which("systemd-run")
        if not systemd_run:
            raise SandboxRuntimeError("bwrap cgroup limits require systemd-run; use a Linux systemd user session with cgroup v2 delegation, or disable sandbox.bwrap.cgroup.")
        args = [systemd_run, "--user", "--scope", "--quiet"]
        if cgroup.memory_max:
            args.extend(["-p", f"MemoryMax={cgroup.memory_max}"])
        if cgroup.pids_max:
            args.extend(["-p", f"TasksMax={cgroup.pids_max}"])
        if cgroup.cpu_max and cgroup.cpu_max != "max":
            args.extend(["-p", f"CPUQuota={_cpu_quota(cgroup.cpu_max)}"])
        args.append("--")
        return args

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandOutput:
        _validate_extra_env(env)
        timeout = DEFAULT_COMMAND_TIMEOUT_SECONDS if timeout is None else timeout
        args = [
            *self._cgroup_wrapper(),
            *self._bwrap_command(command),
        ]
        injected = {**self._delegate.environment, **(env or {})}
        sandbox_env = build_sandbox_env(injected)
        sandbox_env["HOME"] = "/mnt/user-data/workspace" if any(mapping.container_path.rstrip("/") == "/mnt/user-data/workspace" for mapping in self.path_mappings) else "/tmp"
        sandbox_env["TMPDIR"] = "/tmp"
        stdout, stderr, returncode, timed_out = LocalSandbox._run_posix_command(
            args,
            timeout,
            sandbox_env,
        )
        output = stdout
        if stderr:
            output += f"\nStd Error:\n{stderr}" if output else stderr
        if timed_out:
            notice = LocalSandbox._format_timeout_notice(timeout)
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
        return self._delegate.read_file(
            path,
            start_line=start_line,
            end_line=end_line,
        )

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        return self._delegate.download_file(path, max_bytes=max_bytes)

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        return self._delegate.list_dir(path, max_depth=max_depth)

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        self._delegate.write_file(path, content, append=append)

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        return self._delegate.glob(
            path,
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
        return self._delegate.grep(
            path,
            pattern,
            glob=glob,
            literal=literal,
            case_sensitive=case_sensitive,
            max_results=max_results,
        )

    def update_file(self, path: str, content: bytes) -> None:
        self._delegate.update_file(path, content)
