"""``RenderSandbox`` — DeerFlow :class:`Sandbox` backed by a Render sandbox.

The Render SDK (the ``render`` distribution) addresses a sandbox by ID through
one ``SyncSandboxClient``: ``exec`` streams the output of a ``bash -c`` command,
and ``copy_to`` / ``copy_from`` move files in and out. Exec output arrives as
text, so file *contents* always travel through the binary-safe copy endpoints,
staged through a local temporary directory. Directory and content *search*
(``list_dir`` / ``glob`` / ``grep``) shells out to ``find`` / ``grep`` and is
parsed with the shared ``deerflow.sandbox`` helpers, as ``community/tenki`` does.

Render's default sandbox image runs as root with a writable ``/mnt``, so
DeerFlow's ``/mnt/user-data`` virtual prefix is used as is; no home-directory
remap is needed.

The Render SDK is not imported at module load (only its exception *class names*
are matched, as strings), so importing this package never requires ``render``
to be installed.
"""

from __future__ import annotations

import errno
import logging
import os
import posixpath
import queue
import re
import shlex
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT as _MAX_DOWNLOAD_SIZE
from deerflow.sandbox.download import download_limit, read_download_stream
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.read_file_contract import split_file_lines
from deerflow.sandbox.remote_list_dir import parse_remote_list_dir_output, remote_list_dir_command
from deerflow.sandbox.remote_search import parse_remote_search_output, remote_search_command
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.search import GrepMatch, is_user_data_path, path_matches, should_ignore_path_under_root, truncate_line

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from render.sandbox.client_sync import SyncSandboxClient

logger = logging.getLogger(__name__)

# Seconds between SIGTERM and SIGKILL when a command passes its timeout.
_KILL_GRACE_SECONDS = 5
# Exit codes `timeout` reports: 124 after SIGTERM, 137 after the SIGKILL grace.
_TIMEOUT_EXIT_CODES = frozenset({124, 137})
# Seconds the client waits past the in-sandbox timeout and its kill grace before
# it stops reading an exec stream that has not ended.
_WATCHDOG_SLACK_SECONDS = 30
# Marker _bounded_events yields when the client-side deadline passes.
_WATCHDOG_EXPIRED = object()
# Chunk size for reading a staged download back through read_download_stream.
_READ_CHUNK = 1024 * 1024

# Render SDK exception class names that mean the sandbox is gone for good.
# Matched as strings so this module imports without ``render``. The provider
# evicts the adapter and the next acquire creates a new sandbox. Transport
# errors (httpx timeouts, resets) are not terminal: they surface to the caller
# and the sandbox stays in place, because a suspended Render sandbox resumes on
# the next request and a one-off network failure should not discard its files.
_TERMINAL_ERROR_NAMES = frozenset(
    {
        "SandboxNotFoundError",
        "SandboxEndedError",
        "SandboxNotRunningError",
    }
)


@dataclass(frozen=True)
class ExecResult:
    """Collected output of one exec stream."""

    stdout_text: str
    stderr_text: str
    exit_code: int | None
    timed_out: bool = False


def _build_command(script: str, env: dict[str, str] | None, timeout: float | None) -> str:
    """Wrap ``script`` for the SDK's ``bash -c`` with env exports and a timeout.

    The exec API takes neither environment nor timeout, so both are applied in
    the sandbox. Keys were validated as POSIX names, and values are quoted.
    The timeout runs inside the sandbox with ``timeout -k`` so a runaway command
    is killed there, not just abandoned by the client.
    """
    lines = [f"export {key}={shlex.quote(value)}" for key, value in (env or {}).items()]
    if timeout is not None and timeout > 0:
        seconds = max(1, int(-(-timeout // 1)))  # ceil without importing math
        lines.append(f"exec timeout -k {_KILL_GRACE_SECONDS}s {seconds}s bash -c {shlex.quote(script)}")
    else:
        lines.append(script)
    return "\n".join(lines)


def _bounded_events(events: Iterable[Any], deadline_seconds: float) -> Iterator[Any]:
    """Yield ``events`` until they end or ``deadline_seconds`` pass.

    The in-sandbox ``timeout`` signals only the command's process group, so a
    grandchild that left it (``setsid cmd &``) can keep the exec stream open.
    The SDK's 45 s read timeout does not end such a stream, because Render sends
    a keep-alive every 15 s. A daemon thread drains the stream, and this
    generator stops waiting at the deadline and yields ``_WATCHDOG_EXPIRED``.
    The abandoned thread ends when the stream ends or the sandbox is terminated.
    Errors from the stream are raised here, in the caller's thread.
    """
    inbox: queue.Queue[tuple[str, Any]] = queue.Queue()

    def drain() -> None:
        try:
            for event in events:
                inbox.put(("event", event))
        except BaseException as e:  # re-raised in the caller's thread
            inbox.put(("error", e))
        else:
            inbox.put(("end", None))

    threading.Thread(target=drain, name="render-exec-drain", daemon=True).start()
    deadline = time.monotonic() + deadline_seconds
    while True:
        try:
            kind, value = inbox.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            yield _WATCHDOG_EXPIRED
            return
        if kind == "end":
            return
        if kind == "error":
            raise value
        yield value


def _iter_file(path: str) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        while chunk := fh.read(_READ_CHUNK):
            yield chunk


class RenderSandbox(Sandbox):
    """DeerFlow Sandbox adapter that delegates to a live Render sandbox.

    Args:
        id: DeerFlow-side sandbox id (the provider's cache key).
        client: The Render SDK's ``SyncSandboxClient`` (``Render().sandboxes``).
        remote_id: The Render sandbox ID (``sbx-...``). The provider owns its
            lifecycle; this adapter terminates it on :meth:`close`.
        default_env: Static environment merged into every command, overridden
            per call by the ``env`` passed to :meth:`execute_command`.
        on_terminal_failure: Optional callback ``(sandbox_id, reason)`` invoked
            when an operation fails with a terminal Render error, so the
            provider can evict the dead sandbox.
    """

    #: Every call is a fresh ``bash -c`` exec — no shell state carries over.
    persistent_shell_sessions = False
    marks_read_failures = True
    artifact_root = VIRTUAL_PATH_PREFIX

    def __init__(
        self,
        id: str,
        client: SyncSandboxClient,
        remote_id: str,
        *,
        default_env: dict[str, str] | None = None,
        on_terminal_failure: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(id)
        self._client = client
        self._remote_id = remote_id
        self._default_env = dict(default_env or {})
        self._on_terminal_failure = on_terminal_failure
        self._lock = threading.Lock()
        # Keeps appends to the same sandbox in call order.
        self._write_lock = threading.Lock()
        self._closed = False

    @property
    def remote_id(self) -> str:
        return self._remote_id

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @staticmethod
    def _is_terminal_failure(error: BaseException) -> bool:
        return type(error).__name__ in _TERMINAL_ERROR_NAMES

    def close(self) -> None:
        """Terminate the Render sandbox (idempotent).

        Marked closed only after the terminate request succeeds or Render
        reports the sandbox as already gone, so a failed request stays
        retryable instead of abandoning a running, billed sandbox.
        """
        with self._lock:
            if self._closed:
                return
            try:
                self._client.terminate(self._remote_id)
            except Exception as e:
                if type(e).__name__ != "SandboxNotFoundError":
                    logger.error("Error terminating Render sandbox %s (%s): %s", self.id, self._remote_id, e)
                    raise
                logger.info("Render sandbox %s (%s) was already gone at close", self.id, self._remote_id)
            self._closed = True

    # ── SDK helpers ─────────────────────────────────────────────────────

    def _check_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("sandbox has been closed")

    def _note_failure(self, error: BaseException) -> None:
        """Evict this sandbox when an operation failed with a terminal error."""
        if self._on_terminal_failure is None or not self._is_terminal_failure(error):
            return
        try:
            self._on_terminal_failure(self.id, str(error))
        except Exception:
            logger.exception("Terminal Render failure callback errored for %s", self.id)

    def _call(self, op: Callable[[], Any]) -> Any:
        """Run one SDK call, evicting the sandbox on a terminal error.

        The SDK's HTTP client is thread-safe, so calls are not serialized here.
        The adapter lock only guards ``_closed``; ``_note_failure`` reaches back
        into the provider and must not run under it.
        """
        self._check_open()
        try:
            return op()
        except Exception as e:
            self._note_failure(e)
            raise

    def _sh(self, script: str, env: dict[str, str] | None = None, timeout: float | None = None) -> ExecResult:
        """Run ``script`` and collect its output.

        No auto-retry: exec is not idempotent, so a transport error after the
        command started could run it twice.
        """
        command = _build_command(script, env, timeout)
        has_timeout = timeout is not None and timeout > 0

        def run() -> ExecResult:
            stdout: list[str] = []
            stderr: list[str] = []
            exit_code: int | None = None
            events = self._client.exec(self._remote_id, command)
            if has_timeout:
                events = _bounded_events(events, timeout + _KILL_GRACE_SECONDS + _WATCHDOG_SLACK_SECONDS)
            for event in events:
                if event is _WATCHDOG_EXPIRED:
                    logger.warning(
                        "Render exec in sandbox %s outlived its %ss timeout; returning without waiting for the stream to end",
                        self.id,
                        timeout,
                    )
                    return ExecResult("".join(stdout), "".join(stderr), None, timed_out=True)
                if hasattr(event, "exit_code"):
                    exit_code = event.exit_code
                elif getattr(event, "stream", None) == "stderr":
                    stderr.append(event.data)
                else:
                    stdout.append(event.data)
            timed_out = has_timeout and exit_code in _TIMEOUT_EXIT_CODES
            return ExecResult("".join(stdout), "".join(stderr), exit_code, timed_out)

        return self._call(run)

    def _copy_from(self, remote_path: str, local_path: str) -> str:
        return self._call(lambda: self._client.copy_from(self._remote_id, remote_path, local_path))

    def _copy_to(self, local_path: str, remote_path: str) -> None:
        self._call(lambda: self._client.copy_to(self._remote_id, local_path, remote_path))

    # ── path safety ─────────────────────────────────────────────────────

    @staticmethod
    def _guard_traversal(path: str) -> str:
        if not path:
            raise ValueError("path must be a non-empty string")
        normalized = path.replace("\\", "/")
        for segment in normalized.split("/"):
            if segment == "..":
                raise PermissionError(f"Access denied: path traversal detected in '{path}'")
        return normalized

    def _resolve_path(self, path: str) -> str:
        return self._guard_traversal(path)

    # ── command execution ───────────────────────────────────────────────

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Run ``command`` through ``bash -c`` in the Render sandbox.

        Per-call ``env`` is layered over the static config environment and
        scoped to this command only.
        """
        _validate_extra_env(env)
        if self.is_closed:
            return "Error: sandbox has been closed"
        merged_env = {**self._default_env, **(env or {})}
        try:
            result = self._sh(command, env=merged_env, timeout=timeout)
        except Exception as e:
            logger.error("Failed to execute command in Render sandbox %s: %s", self.id, e)
            return f"Error: {e}"

        stdout = result.stdout_text
        stderr = result.stderr_text
        if stdout and stderr:
            output = f"{stdout}\n{stderr}"
        else:
            output = stdout or stderr
        if result.timed_out:
            message = "Error: command timed out\nExit Code: 124"
            return f"{output}\n{message}" if output else message
        if result.exit_code not in (0, None):
            output = f"{output}\nExit Code: {result.exit_code}" if output else f"Command exited with code {result.exit_code}"
        return output if output else "(no output)"

    # ── file operations ─────────────────────────────────────────────────

    def _read_bytes(self, resolved: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="deerflow-render-") as tmp:
            written = self._copy_from(resolved, os.path.join(tmp, "file"))
            if os.path.isdir(written):
                raise IsADirectoryError(errno.EISDIR, "Is a directory", resolved)
            with open(written, "rb") as fh:
                return fh.read()

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        resolved = self._resolve_path(path)
        try:
            data = self._read_bytes(resolved)
        except Exception as e:
            logger.error("read_file %s failed: %s", resolved, e)
            return ReadFailureText(f"Error: {e}")
        # Strict decode outside the try: a non-UTF-8 file raises, as on the
        # other providers, so str_replace cannot write replacement characters.
        content = data.decode("utf-8")
        if start_line is None and end_line is None:
            return content
        lines = split_file_lines(content)
        start = max(start_line or 1, 1)
        end = max(end_line, 0) if end_line is not None else len(lines)
        return "\n".join(lines[start - 1 : end])

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        self._write_bytes(self._resolve_path(path), content.encode("utf-8"), append=append)

    def update_file(self, path: str, content: bytes) -> None:
        self._write_bytes(self._resolve_path(path), content, append=False)

    def _write_bytes(self, resolved: str, data: bytes, *, append: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="deerflow-render-") as tmp:
            local = os.path.join(tmp, "file")
            with open(local, "wb") as fh:
                fh.write(data)
            if not append:
                # copy_to creates missing parent directories.
                self._copy_to(local, resolved)
                return
            # Upload beside the target, then append in the sandbox, so no
            # read-modify-write round trip can drop a concurrent change.
            staged = f"/tmp/.deerflow-append-{uuid.uuid4().hex}"
            with self._write_lock:
                self._copy_to(local, staged)
                parent = posixpath.dirname(resolved) or "/"
                script = f"mkdir -p {shlex.quote(parent)} && cat {shlex.quote(staged)} >> {shlex.quote(resolved)}; rc=$?; rm -f {shlex.quote(staged)}; exit $rc"
                result = self._sh(script)
            if result.exit_code not in (0, None):
                raise OSError(f"append to '{resolved}' failed: {(result.stderr_text or result.stdout_text).strip()}")

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        limit = download_limit(max_bytes, _MAX_DOWNLOAD_SIZE)
        normalized = self._guard_traversal(path)
        stripped = normalized.lstrip("/")
        allowed = VIRTUAL_PATH_PREFIX.lstrip("/")
        if stripped != allowed and not stripped.startswith(f"{allowed}/"):
            raise PermissionError(f"Access denied: path must be under '{VIRTUAL_PATH_PREFIX}': '{path}'")
        resolved = self._resolve_path(path)

        # copy_from has no size limit, so copy at most limit + 1 bytes to a
        # staging file in the sandbox first. read_download_stream then enforces
        # the cap on the bytes actually received, so a file that grows during
        # the transfer still cannot pass it.
        quoted = shlex.quote(resolved)
        # The filename reaches the shell only as a quoted operand, so a quote or
        # a "$(...)" in it is data, never syntax.
        stage = f'[ -f {quoted} ] || {{ printf \'No such file: %s\\n\' {quoted} >&2; exit 3; }}; t=$(mktemp /tmp/.deerflow-dl.XXXXXX) && head -c {limit + 1} -- {quoted} > "$t" && printf %s "$t"'
        try:
            result = self._sh(stage)
        except Exception as e:
            raise OSError(f"cannot read '{path}' from sandbox: {e}") from e
        staged = result.stdout_text.strip()
        if result.exit_code not in (0, None) or not staged:
            raise OSError(errno.ENOENT, (result.stderr_text or "download staging failed").strip(), path)
        try:
            with tempfile.TemporaryDirectory(prefix="deerflow-render-") as tmp:
                try:
                    written = self._copy_from(staged, os.path.join(tmp, "file"))
                except Exception as e:
                    raise OSError(f"cannot read '{path}' from sandbox: {e}") from e
                return read_download_stream(_iter_file(written), limit, path)
        finally:
            try:
                self._sh(f"rm -f {shlex.quote(staged)}")
            except Exception as e:
                logger.warning("Could not remove download staging file in Render sandbox %s: %s", self.id, e)

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        user_data = is_user_data_path(path)
        resolved = self._resolve_path(path)
        r = self._sh(remote_list_dir_command(resolved, max_depth, user_data=user_data))
        return parse_remote_list_dir_output(
            r.stdout_text,
            resolved,
            pipeline_exit_code=r.exit_code,
            user_data=user_data,
        )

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
        # -H follows a symlinked search root, as list_dir does.
        search = f"find -H {shlex.quote(resolved)} \\( {type_expr} \\) -print 2>/dev/null"
        r = self._sh(remote_search_command(search, resolved, limit=hard_limit))
        # A missing root or a failed find must not read as "no files matched".
        output = parse_remote_search_output(r.stdout_text, resolved, tool="find", limit=hard_limit)

        matches: list[str] = []
        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        # Records are LF-delimited; other splitlines() boundaries can be path characters.
        for entry in output.text.split("\n"):
            # Do not strip: trailing whitespace can be part of the filename.
            if not entry or (entry != root and not entry.startswith(root_prefix)):
                continue
            if should_ignore_path_under_root(entry, root, glob=pattern, user_data=user_data):
                continue
            rel_path = entry[len(root) :].lstrip("/")
            if not rel_path:
                continue
            if path_matches(pattern, rel_path):
                matches.append(entry)
                # Look one match past the cap, so an exhausted tree holding
                # exactly max_results is not reported as truncated.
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
        # -H always prints the filename, so a single-file root still parses as
        # file:line:text. --include and -m are omitted for busybox portability
        # (custom images); glob scoping and the cap are applied below.
        flags = ["-r", "-H", "-n", "-I"]
        if not case_sensitive:
            flags.append("-i")
        flags.append("-F" if literal else "-E")
        total_cap = max(max_results * 4, max_results + 50)
        search = "grep " + " ".join(flags) + f" -e {shlex.quote(pattern)} {shlex.quote(resolved)} 2>/dev/null"
        r = self._sh(remote_search_command(search, resolved, limit=total_cap))
        output = parse_remote_search_output(r.stdout_text, resolved, tool="grep", limit=total_cap)

        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        matches: list[GrepMatch] = []
        for raw in output.text.split("\n"):
            try:
                file_path, line_no_str, line_text = raw.split(":", 2)
                line_number = int(line_no_str)
            except ValueError:
                continue
            if should_ignore_path_under_root(file_path, root, glob=glob, user_data=user_data):
                continue
            if glob is not None:
                # Match relative to the search root, as glob() does, so
                # "src/*.js" does not broaden to every *.js in the tree.
                if file_path != root and not file_path.startswith(root_prefix):
                    continue
                rel_path = posixpath.basename(file_path) if file_path == root else file_path[len(root) :].lstrip("/")
                if not path_matches(glob, rel_path):
                    continue
            matches.append(GrepMatch(path=file_path, line_number=line_number, line=truncate_line(line_text)))
            if len(matches) > max_results:
                return matches[:max_results], True
        return matches, output.truncated
