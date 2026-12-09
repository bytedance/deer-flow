"""``FlooSandbox`` — DeerFlow :class:`Sandbox` backed by a Floo sandbox.

Floo's Python SDK (the ``floo-sandbox`` distribution, module ``floo_sandbox``)
mirrors Modal's ``Sandbox`` API: ``Sandbox.exec`` runs a command on a micro-VM
that attaches only while a command runs, and ``Sandbox.filesystem`` answers
file calls from the sandbox's workspace, so reading and editing files needs
no machine. This adapter maps DeerFlow's contract onto those two surfaces:
commands go through ``exec``, file reads and writes go through
``filesystem.read_bytes`` / ``write_bytes``, and directory and content search
(``list_dir`` / ``glob`` / ``grep``) shells out to ``find`` / ``grep`` and is
parsed with the shared ``deerflow.sandbox.search`` helpers, the same approach
as ``community/tenki``.

The Floo SDK is not imported at module load (only its exception *class names*
are matched, as strings), so importing this package never requires
``floo-sandbox`` to be installed — it is needed only once the provider is
selected and a sandbox is actually created.
"""

from __future__ import annotations

import errno
import logging
import posixpath
import re
import shlex
import threading
from typing import TYPE_CHECKING, Any

from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT as _MAX_DOWNLOAD_SIZE
from deerflow.sandbox.download import download_limit
from deerflow.sandbox.read_file_contract import split_file_lines
from deerflow.sandbox.remote_list_dir import parse_remote_list_dir_output, remote_list_dir_command
from deerflow.sandbox.remote_search import parse_remote_search_output, remote_search_command
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.search import GrepMatch, is_user_data_path, path_matches, should_ignore_path_under_root, truncate_line

if TYPE_CHECKING:
    from collections.abc import Callable

    from floo_sandbox import Sandbox as FlooClientSandbox

logger = logging.getLogger(__name__)

# Floo sandboxes run as root, but DeerFlow's ``/mnt/user-data`` virtual prefix
# is still remapped under a dedicated home directory (mirroring
# ``community/tenki`` and ``community/e2b_sandbox``); the provider best-effort
# symlinks /mnt/user-data to it so agent shell commands using the documented
# ``/mnt/...`` paths still work.
DEFAULT_FLOO_HOME_DIR = "/home/floo"

# Floo SDK exception *class names* that mean the sandbox is gone for good —
# matched as strings so this module imports without ``floo_sandbox``.
_TERMINAL_ERROR_NAMES = frozenset(
    {
        "SandboxTerminatedError",
        "SandboxTimeoutError",
        "NotFoundError",
    }
)


class FlooSandbox(Sandbox):
    """DeerFlow Sandbox adapter that delegates to a live Floo sandbox.

    Args:
        id: DeerFlow-side sandbox id (the provider's cache key).
        sandbox: A live ``floo_sandbox.Sandbox``. The provider owns its
            lifecycle; this adapter terminates it on :meth:`close`.
        default_env: Static environment merged into every command, overridden
            per-call by the ``env`` passed to :meth:`execute_command`
            (request-scoped secrets).
        home_dir: Writable directory that backs the ``VIRTUAL_PATH_PREFIX``
            (``/mnt/user-data``) prefix inside the sandbox.
        on_terminal_failure: Optional callback ``(sandbox_id, reason)``
            invoked when an operation fails with a terminal Floo error, so
            the provider can evict the dead sandbox.
    """

    #: Every call is a fresh ``sh -lc`` exec in the sandbox — no shell state
    #: survives into the next command.
    persistent_shell_sessions = False

    def __init__(
        self,
        id: str,
        sandbox: FlooClientSandbox,
        *,
        default_env: dict[str, str] | None = None,
        home_dir: str = DEFAULT_FLOO_HOME_DIR,
        on_terminal_failure: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(id)
        self._sandbox = sandbox
        self._default_env = dict(default_env or {})
        self._home_dir = home_dir.rstrip("/") or "/"
        self._on_terminal_failure = on_terminal_failure
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = False

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @staticmethod
    def _is_terminal_failure(error: Exception) -> bool:
        if isinstance(error, (BrokenPipeError, ConnectionError, EOFError)):
            return True
        return type(error).__name__ in _TERMINAL_ERROR_NAMES

    def close(self) -> None:
        """Terminate the underlying Floo sandbox (idempotent)."""
        with self._lock:
            if self._closed:
                return
            try:
                self._sandbox.terminate()
            except Exception as e:
                if type(e).__name__ not in {"SandboxTerminatedError", "NotFoundError"}:
                    logger.error("Error terminating Floo sandbox %s: %s", self.id, e)
                    raise
                logger.info("Floo sandbox %s was already gone at close: %s", self.id, e)
            self._closed = True

    # ── bridge helpers ──────────────────────────────────────────────────

    def _note_failure(self, error: Exception) -> None:
        """Evict this sandbox when an operation failed with a terminal error."""
        if self._on_terminal_failure is None or not self._is_terminal_failure(error):
            return
        try:
            self._on_terminal_failure(self.id, str(error))
        except Exception:
            logger.exception("Terminal Floo failure callback errored for %s", self.id)

    def _run(self, *argv: str, env: dict[str, str] | None = None, timeout: float | None = None) -> tuple[str, str, int | None]:
        """Run one command and return ``(stdout, stderr, exit_code)``."""
        with self._lock:
            if self._closed:
                raise RuntimeError("sandbox has been closed")
            sandbox = self._sandbox
        try:
            process = sandbox.exec(*argv, env=env, timeout=int(timeout) if timeout is not None else None)
            stdout = process.stdout.read() or ""
            stderr = process.stderr.read() or ""
            exit_code = process.wait()
        except Exception as e:
            self._note_failure(e)
            raise
        return stdout, stderr, exit_code

    def _sh(self, script: str, env: dict[str, str] | None = None, timeout: float | None = None) -> tuple[str, str, int | None]:
        return self._run("sh", "-lc", script, env=env, timeout=timeout)

    def _fs_read(self, resolved: str) -> bytes:
        with self._lock:
            if self._closed:
                raise RuntimeError("sandbox has been closed")
            fs = self._sandbox.filesystem
        try:
            return fs.read_bytes(resolved)
        except Exception as e:
            self._note_failure(e)
            raise

    def _fs_write(self, resolved: str, data: bytes) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("sandbox has been closed")
            fs = self._sandbox.filesystem
        try:
            # write_bytes creates the file's parents, per the SDK contract.
            fs.write_bytes(data, resolved)
        except Exception as e:
            self._note_failure(e)
            raise

    # ── path safety (mirrors community/tenki) ───────────────────────────

    @staticmethod
    def _guard_traversal(path: str) -> str:
        if not path:
            raise ValueError("path must be a non-empty string")
        normalized = path.replace("\\", "/")
        for segment in normalized.split("/"):
            if segment == "..":
                raise PermissionError(f"Access denied: path traversal detected in '{path}'")
        return normalized

    @property
    def artifact_root(self) -> str:
        return self._home_dir

    def _resolve_path(self, path: str) -> str:
        """Map DeerFlow virtual paths into the writable sandbox home dir."""
        normalized = self._guard_traversal(path)
        if normalized == VIRTUAL_PATH_PREFIX or normalized.startswith(f"{VIRTUAL_PATH_PREFIX}/"):
            tail = normalized[len(VIRTUAL_PATH_PREFIX) :].lstrip("/")
            return f"{self._home_dir}/{tail}".rstrip("/") if tail else self._home_dir
        return normalized

    def _virtual_path(self, resolved: str) -> str:
        """Inverse of :meth:`_resolve_path` — the form callers gave us."""
        if resolved == self._home_dir:
            return VIRTUAL_PATH_PREFIX
        if resolved.startswith(f"{self._home_dir}/"):
            return f"{VIRTUAL_PATH_PREFIX}/{resolved[len(self._home_dir) :].lstrip('/')}"
        return resolved

    def resolve_access_control_path(self, path: str) -> str:
        return self._resolve_path(path)

    # ── command execution ───────────────────────────────────────────────

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Run ``command`` through a shell in the Floo sandbox and return output."""
        _validate_extra_env(env)  # POSIX env-var key rule; raises ValueError on a bad key
        if self.is_closed:
            return "Error: sandbox has been closed"
        merged_env = {**self._default_env, **(env or {})} or None
        try:
            stdout, stderr, exit_code = self._sh(command, env=merged_env, timeout=timeout)
        except Exception as e:
            logger.error("Failed to execute command in Floo sandbox %s: %s", self.id, e)
            return f"Error: {e}"

        if stdout and stderr:
            output = f"{stdout}\n{stderr}"
        else:
            output = stdout or stderr
        if exit_code not in (0, None):
            output = f"{output}\nExit Code: {exit_code}" if output else f"Command exited with code {exit_code}"
        return output if output else "(no output)"

    # ── file operations ─────────────────────────────────────────────────

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        resolved = self._resolve_path(path)
        try:
            content = self._fs_read(resolved).decode("utf-8")
        except UnicodeDecodeError:
            raise
        except Exception as e:
            logger.error("read_file %s failed: %s", resolved, e)
            return f"Error: {e}"
        if start_line is None and end_line is None:
            return content
        lines = split_file_lines(content or "")
        start = max(start_line or 1, 1)
        end = max(end_line, 0) if end_line is not None else len(lines)
        return "\n".join(lines[start - 1 : end])

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        self._write_bytes(self._resolve_path(path), content.encode("utf-8"), append=append)

    def update_file(self, path: str, content: bytes) -> None:
        self._write_bytes(self._resolve_path(path), content, append=False)

    def _write_bytes(self, resolved: str, data: bytes, *, append: bool) -> None:
        if not append:
            self._fs_write(resolved, data)
            return
        # The Floo filesystem has no append mode, so read-modify-write like
        # community/tenki; _write_lock makes the sequence atomic.
        with self._write_lock:
            try:
                data = self._fs_read(resolved) + data
            except Exception as e:
                if type(e).__name__ not in {"SandboxFilesystemNotFoundError", "FileNotFoundError"}:
                    raise
            self._fs_write(resolved, data)

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        limit = download_limit(max_bytes, _MAX_DOWNLOAD_SIZE)
        normalized = self._guard_traversal(path)
        stripped = normalized.lstrip("/")
        allowed = VIRTUAL_PATH_PREFIX.lstrip("/")
        if stripped != allowed and not stripped.startswith(f"{allowed}/"):
            raise PermissionError(f"Access denied: path must be under '{VIRTUAL_PATH_PREFIX}': '{path}'")
        data = self._fs_read(self._resolve_path(path))
        if len(data) > limit:
            raise OSError(errno.EFBIG, f"file exceeds download limit of {limit} bytes: '{path}'")
        return data

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        user_data = is_user_data_path(path)
        resolved = self._resolve_path(path)
        stdout, _stderr, exit_code = self._sh(remote_list_dir_command(resolved, max_depth, user_data=user_data))
        entries = parse_remote_list_dir_output(
            stdout or "",
            resolved,
            pipeline_exit_code=exit_code,
            user_data=user_data,
        )
        return [self._virtual_path(line) for line in entries]

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        user_data = is_user_data_path(path)
        resolved = self._resolve_path(path)
        types = ("f", "d") if include_dirs else ("f",)
        type_expr = " -o ".join(f"-type {t}" for t in types)
        hard_limit = max(max_results * 4, max_results + 50)
        search = f"find -H {shlex.quote(resolved)} \\( {type_expr} \\) -print 2>/dev/null"
        stdout, _stderr, _exit = self._sh(remote_search_command(search, resolved, limit=hard_limit))
        output = parse_remote_search_output(stdout, resolved, tool="find", limit=hard_limit)

        matches: list[str] = []
        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        for entry in output.text.split("\n"):
            if not entry or (entry != root and not entry.startswith(root_prefix)):
                continue
            if should_ignore_path_under_root(entry, root, glob=pattern, user_data=user_data):
                continue
            rel_path = entry[len(root) :].lstrip("/")
            if not rel_path:
                continue
            if path_matches(pattern, rel_path):
                matches.append(self._virtual_path(entry))
                if len(matches) > max_results:
                    return matches[:max_results], True
        return matches, output.truncated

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
        if not literal:
            re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)

        user_data = is_user_data_path(path)
        resolved = self._resolve_path(path)
        flags = ["-r", "-H", "-n", "-I"]
        if not case_sensitive:
            flags.append("-i")
        flags.append("-F" if literal else "-E")
        total_cap = max(max_results * 4, max_results + 50)
        search = "grep " + " ".join(flags) + f" -e {shlex.quote(pattern)} {shlex.quote(resolved)} 2>/dev/null"
        stdout, _stderr, _exit = self._sh(remote_search_command(search, resolved, limit=total_cap))
        output = parse_remote_search_output(stdout, resolved, tool="grep", limit=total_cap)

        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        matches: list[GrepMatch] = []
        truncated = output.truncated
        for raw in output.text.split("\n"):
            try:
                file_path, line_no_str, line_text = raw.split(":", 2)
            except ValueError:
                continue
            try:
                line_number = int(line_no_str)
            except ValueError:
                continue
            if should_ignore_path_under_root(file_path, root, glob=glob, user_data=user_data):
                continue
            if glob is not None:
                if file_path != root and not file_path.startswith(root_prefix):
                    continue
                rel_path = posixpath.basename(file_path) if file_path == root else file_path[len(root) :].lstrip("/")
                if not path_matches(glob, rel_path):
                    continue
            matches.append(GrepMatch(path=self._virtual_path(file_path), line_number=line_number, line=truncate_line(line_text)))
            if len(matches) > max_results:
                return matches[:max_results], True
        return matches, truncated
