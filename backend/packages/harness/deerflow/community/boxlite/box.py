"""``BoxliteBox`` — DeerFlow :class:`Sandbox` backed by a BoxLite micro-VM.

DeerFlow's ``Sandbox`` contract is synchronous; BoxLite's SDK is async-native and
its box handles are event-loop-affine. The provider (:mod:`.provider`) owns one
private asyncio loop on a daemon thread and injects a ``run`` callable that
marshals each coroutine onto it via ``run_coroutine_threadsafe`` — so every op
runs on the loop the box was started on, and stays safe no matter which
``asyncio.to_thread`` worker DeerFlow invokes us from.

Every operation is a shell command run inside the box (``cat`` / ``find`` /
``grep`` / chunked ``base64``), parsed with the shared ``deerflow.sandbox.search``
helpers — the same exec-driven approach as ``community/e2b_sandbox``. Commands
use only busybox-portable flags so any OCI image works.
"""

from __future__ import annotations

import base64
import errno
import logging
import posixpath
import re
import shlex
import threading
from typing import TYPE_CHECKING, TypeVar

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

    from boxlite import SimpleBox

logger = logging.getLogger(__name__)

T = TypeVar("T")

# One base64 chunk stays well under Linux MAX_ARG_STRLEN (128 KiB per argv entry),
# and 60000 is a multiple of 4 so each chunk is a self-contained base64 unit whose
# decoded bytes concatenate losslessly.
_B64_CHUNK = 60000

# base64 output is wrapped, so strip its whitespace in one translate pass. A
# split()/join() pair would allocate one Python string per line of a large log.
_B64_WHITESPACE = str.maketrans("", "", " \t\r\n")

# SimpleBox.exec keeps every stdout line in memory, so a read must bound what
# the box sends and how long it may take, as the local and boxd sandboxes do.
_MAX_READ_FILE_SIZE = _MAX_DOWNLOAD_SIZE
_READ_TIMEOUT_SECONDS = 120.0
_READ_STATUS_TAG = "__DF_READ_STATUS__:"
_READ_STATUS_MARKER = f"\n{_READ_STATUS_TAG}"
_NOT_REGULAR_STATUS = "not-regular"
_DIRECTORY_STATUS = "directory"
_TOO_LARGE_STATUS = "too-large"


def _bounded_read_script(path: str, limit: int, *, encode: bool) -> str:
    """Return a shell script that prints at most ``limit + 1`` bytes of ``path``.

    The byte past the cap tells an oversized file apart from one that fits.
    A FIFO or device is refused before it is opened: ``open`` on a FIFO
    without a writer waits forever and ``/dev/zero`` never ends. The exec
    deadline covers a path swapped between the check and the read. A
    directory gets its own status because ``head`` implementations word that
    error differently. A file whose size already exceeds the cap is refused
    without sending it: base64 through SimpleBox.exec holds several times the
    payload in Gateway memory. ``head`` stays the bound for a file that grows
    after the check. ``sh`` has no pipefail, so the read status travels after
    the payload.
    """
    quoted = shlex.quote(path)
    # find has no "--": a relative path such as "-delete" would parse as an action.
    operand = shlex.quote(path if path.startswith("/") else f"./{path}")
    oversized = f'[ -n "$(find -H {operand} -prune -size +{limit}c 2>/dev/null)" ]'
    checks = f"if [ -d {quoted} ]; then s={_DIRECTORY_STATUS}; elif [ -e {quoted} ] && [ ! -f {quoted} ]; then s={_NOT_REGULAR_STATUS}; elif {oversized}; then s={_TOO_LARGE_STATUS}"
    read = f"head -c {limit + 1} -- {quoted}"
    script = f"{{ {checks}; else {read}; s=$?; fi; printf '\\n{_READ_STATUS_TAG}%s\\n' \"$s\"; }}"
    return f"{script} | base64" if encode else script


def _raise_for_file_type(status: str, path: str) -> None:
    """Raise LocalSandbox's errors for a directory or a FIFO, socket or device."""
    if status == _DIRECTORY_STATUS:
        raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
    if status == _NOT_REGULAR_STATUS:
        raise OSError(errno.EINVAL, "Not a regular file", path)


class BoxliteBox(Sandbox):
    """Adapter that delegates to a running BoxLite ``SimpleBox``.

    Args:
        id: DeerFlow-side sandbox id (the BoxLite box id).
        box: A started async ``SimpleBox``. The provider owns its lifecycle; this
            adapter stops it on :meth:`close`.
        run: Runs a coroutine on the provider's private loop, returning its result
            (blocking the caller thread).
        default_env: Static environment merged into every command, overridden by
            per-call ``env`` (request-scoped secrets).
    """

    #: Every call is a fresh ``sh -lc`` exec in the box — no shell state
    #: survives into the next command.
    persistent_shell_sessions = False
    artifact_root = "/mnt/user-data"
    #: ``read_file`` raises on a failed read, so every string it returns is
    #: file content, even when that content starts with ``"Error:"``.
    marks_read_failures = True

    TERMINAL_ERROR_MARKERS = (
        "vsock",
        "disconnected",
        "broken pipe",
        "connection reset",
        "connection refused",
        "no such box",
        "box has been stopped",
        "engine reported an error",
    )
    RETRYABLE_ERROR_MARKERS = (
        "transport not ready",
        "retry later",
        "temporarily unavailable",
        "resource busy",
    )

    def __init__(
        self,
        id: str,
        box: SimpleBox,
        run: Callable[..., T],
        *,
        default_env: dict[str, str] | None = None,
        on_terminal_failure: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(id)
        self._box = box
        self._run = run
        self._default_env = dict(default_env or {})
        self._on_terminal_failure = on_terminal_failure
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def _is_terminal_box_failure(cls, error: Exception) -> bool:
        if isinstance(error, (BrokenPipeError, ConnectionError, EOFError)):
            return True
        if not isinstance(error, RuntimeError | OSError):
            return False
        msg = str(error).lower()
        if any(marker in msg for marker in cls.RETRYABLE_ERROR_MARKERS):
            return False
        return any(marker in msg for marker in cls.TERMINAL_ERROR_MARKERS)

    # ── bridge helpers ──────────────────────────────────────────────────

    def _exec(
        self,
        *argv: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ):
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("sandbox has been closed")
                box = self._box
            return self._run(box.exec(*argv, env=env, timeout=timeout), timeout=timeout)
        except Exception as e:
            if self._on_terminal_failure is not None and self._is_terminal_box_failure(e):
                try:
                    self._on_terminal_failure(self.id, str(e))
                except Exception:
                    logger.exception("Terminal BoxLite failure callback errored for %s", self.id)
            raise

    def _sh(
        self,
        script: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ):
        return self._exec("sh", "-lc", script, env=env, timeout=timeout)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._run(self._box.stop())
        except Exception as e:
            logger.warning("Error stopping BoxLite box %s: %s", self.id, e)

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    # ── path safety (mirrors community/e2b_sandbox) ─────────────────────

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
        # The provider materialises the /mnt/user-data prefix on the box rootfs,
        # so DeerFlow's virtual paths are used as-is; we only reject traversal.
        return self._guard_traversal(path)

    # ── command execution ───────────────────────────────────────────────

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Run ``command`` through a shell in the box and return its output.

        DeerFlow passes a bash command *string*; BoxLite's ``exec`` takes argv, so
        it runs through ``sh -lc``. Per-call ``env`` is layered over the static
        config environment and scoped to this command only.

        *timeout* bounds both layers: BoxLite's SDK ``exec(timeout=...)`` handles
        command timeout inside the VM, and the event-loop bridge receives the
        same value so ``run_coroutine_threadsafe(...).result(timeout)`` cannot
        block the caller forever if the SDK future itself never resolves.
        The bridge deadline produces exit code 124. SDK wait failures returned
        as ``ExecResult(exit_code=-1)`` retain -1 if they reach us first.
        """
        _validate_extra_env(env)  # POSIX env-var key rule; raises ValueError on a bad key
        if self.is_closed:
            return "Error: sandbox has been closed"
        merged_env = {**self._default_env, **(env or {})} or None
        try:
            result = self._exec("sh", "-lc", command, env=merged_env, timeout=timeout)
        except TimeoutError:
            # The loop bridge raises builtin TimeoutError on its deadline.
            # SimpleBox.exec converts SDK wait failures to exit_code=-1;
            # those returned results use the nonzero-exit branch below.
            # Match Local/AIO/Tenki's marker for the bridge timeout outcome.
            return "Error: command timed out\nExit Code: 124"
        except Exception as e:
            logger.error("Failed to execute command in BoxLite box %s: %s", self.id, e)
            return f"Error: {e}"

        stdout = result.stdout or ""
        stderr = result.stderr or ""
        if stdout and stderr:
            output = f"{stdout}\n{stderr}"
        else:
            output = stdout or stderr
        if result.exit_code not in (0, None):
            # Mirror LocalSandbox: preserve a nonzero exit in the output text
            # even when the command produced output (see e2b_sandbox).
            output = f"{output}\nExit Code: {result.exit_code}" if output else f"Command exited with code {result.exit_code}"
        return output if output else "(no output)"

    # ── file operations ─────────────────────────────────────────────────

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        resolved = self._resolve_path(path)
        content = self._read_text(resolved)
        if start_line is None and end_line is None:
            return content
        lines = split_file_lines(content)
        # Clamp like LocalSandbox.read_file: a negative start would otherwise
        # wrap around through Python's negative-index slicing.
        start = max(start_line or 1, 1)
        end = max(end_line, 0) if end_line is not None else len(lines)
        return "\n".join(lines[start - 1 : end])

    def _read_text(self, resolved: str) -> str:
        script = _bounded_read_script(resolved, _MAX_READ_FILE_SIZE, encode=True)
        try:
            # Base64 keeps the bytes intact: SimpleBox.exec decodes stdout with
            # errors="replace", so a plain read would already carry U+FFFD here.
            result = self._exec_read(script, resolved)
        except TimeoutError:
            raise
        except Exception:
            # Do not classify from the message: the plain read is safe for
            # valid UTF-8, and its failure classifies the file below.
            return self._read_text_via_cat(resolved)

        if result.exit_code not in (0, None):
            # Without pipefail this is base64's status, so the image lacks it.
            return self._read_text_via_cat(resolved)

        try:
            payload = base64.b64decode((result.stdout or "").translate(_B64_WHITESPACE), validate=True)
        except Exception as exc:
            raise OSError(errno.EIO, f"cannot decode base64 read of '{resolved}'") from exc
        data, marker, status = payload.rpartition(_READ_STATUS_MARKER.encode("ascii"))
        self._check_read_status(resolved, bool(marker), status.decode("ascii", errors="replace"), result.stderr)
        if len(data) > _MAX_READ_FILE_SIZE:
            raise self._read_too_large(resolved)
        # Strict decode: a UnicodeDecodeError must reach the tool layer and the
        # read-before-write gate instead of becoming a lossy "Error: ..." string.
        return data.decode("utf-8")

    def _read_text_via_cat(self, resolved: str) -> str:
        """Read when the image has no base64 command."""
        try:
            result = self._exec_read(_bounded_read_script(resolved, _MAX_READ_FILE_SIZE, encode=False), resolved)
        except TimeoutError:
            raise
        except Exception as exc:
            raise self._read_failure(resolved, str(exc)) from exc
        if result.exit_code not in (0, None):
            raise self._read_failure(resolved, (result.stderr or "").strip())
        text, marker, status = (result.stdout or "").rpartition(_READ_STATUS_MARKER)
        self._check_read_status(resolved, bool(marker), status, result.stderr)
        # Check the size before the replacement character: a cut through a
        # multibyte character at the cap would otherwise read as non-UTF-8.
        # Each U+FFFD encodes to at least as many bytes as it replaced, so an
        # oversized file is never missed. shortcut: a non-UTF-8 file just under
        # the cap can report as oversized; both outcomes refuse the read.
        if len(text.encode("utf-8")) > _MAX_READ_FILE_SIZE:
            raise self._read_too_large(resolved)
        if "\N{REPLACEMENT CHARACTER}" in text:
            # SimpleBox.exec already decoded stdout with errors="replace", so a
            # replacement character means the original bytes were not UTF-8.
            # shortcut: a valid UTF-8 file literally containing U+FFFD is also
            # rejected; upgrade when the image guarantees a byte-faithful tool.
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "file is not valid UTF-8; base64 is unavailable in this image")
        return text

    def _exec_read(self, script: str, path: str):
        """Run a bounded read with a deadline that also bounds the loop bridge."""
        try:
            return self._sh(script, timeout=_READ_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise TimeoutError(errno.ETIMEDOUT, f"Timed out after {_READ_TIMEOUT_SECONDS:g} seconds reading the file", path) from exc

    def _check_read_status(self, resolved: str, found: bool, status: str, stderr: str | None) -> None:
        status = status.rstrip("\n")
        if not found:
            raise OSError(errno.EIO, f"incomplete read of '{resolved}'", resolved)
        _raise_for_file_type(status, resolved)
        if status == _TOO_LARGE_STATUS:
            raise self._read_too_large(resolved)
        if status != "0":
            raise self._read_failure(resolved, (stderr or "").strip())

    @staticmethod
    def _read_too_large(path: str) -> OSError:
        # Raise instead of returning an error string: only a raised error makes
        # the read-before-write gate block writes to this file.
        return OSError(
            errno.EFBIG,
            f"File is larger than {_MAX_READ_FILE_SIZE // (1024 * 1024)} MB; read part of it with bash (head, tail or sed -n)",
            path,
        )

    def _read_failure(self, resolved: str, detail: str) -> Exception:
        """Classify a failed read so the write gate can allow creation but not overwrite."""
        text = (detail or "").strip()
        # A filename can contain a diagnostic phrase, e.g. "Permission denied.log":
        # drop the echoed path before matching so a missing file still probes.
        diagnostic = text.replace(resolved, "") if resolved else text
        lowered = diagnostic.lower()
        if "permission denied" in lowered:
            return PermissionError(errno.EACCES, text or "permission denied", resolved)
        if "is a directory" in lowered:
            return IsADirectoryError(errno.EISDIR, text or "is a directory", resolved)
        # "No such file or directory" can describe the command (execvp) rather
        # than the file, so probe before allowing the gate to create it.
        if self._path_missing(resolved):
            return FileNotFoundError(resolved)
        return OSError(errno.EIO, text or f"cannot read '{resolved}'", resolved)

    def _path_missing(self, resolved: str) -> bool:
        try:
            probe = self._sh(f"test -e {shlex.quote(resolved)}")
        except Exception:
            return False
        return probe.exit_code == 1

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        self._write_bytes(self._resolve_path(path), content.encode("utf-8"), append=append)

    def update_file(self, path: str, content: bytes) -> None:
        self._write_bytes(self._resolve_path(path), content, append=False)

    def _write_bytes(self, resolved: str, data: bytes, *, append: bool) -> None:
        parent = posixpath.dirname(resolved)
        if parent:
            mk = self._sh(f"mkdir -p {shlex.quote(parent)}")
            if mk.exit_code not in (0, None):
                raise OSError(f"cannot create parent of '{resolved}': {(mk.stderr or '').strip()}")

        b64 = base64.b64encode(data).decode("ascii")
        if not b64:  # empty file — create/truncate without piping
            r = self._sh(f": {'>>' if append else '>'} {shlex.quote(resolved)}")
            if r.exit_code not in (0, None):
                raise OSError(f"write '{resolved}' failed: {(r.stderr or '').strip()}")
            return

        first = True
        for i in range(0, len(b64), _B64_CHUNK):
            chunk = b64[i : i + _B64_CHUNK]
            redir = ">>" if (append or not first) else ">"
            r = self._sh(f"printf %s {shlex.quote(chunk)} | base64 -d {redir} {shlex.quote(resolved)}")
            if r.exit_code not in (0, None):
                raise OSError(f"write '{resolved}' failed: {(r.stderr or '').strip()}")
            first = False

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        limit = download_limit(max_bytes, _MAX_DOWNLOAD_SIZE)
        normalized = self._guard_traversal(path)
        stripped = normalized.lstrip("/")
        allowed = VIRTUAL_PATH_PREFIX.lstrip("/")
        if stripped != allowed and not stripped.startswith(f"{allowed}/"):
            raise PermissionError(f"Access denied: path must be under '{VIRTUAL_PATH_PREFIX}': '{path}'")

        # Limit the remote read itself, including a one-byte overflow probe.
        r = self._exec_read(_bounded_read_script(normalized, limit, encode=True), path)
        if r.exit_code not in (0, None):
            raise OSError(f"cannot read '{path}' from box: {(r.stderr or '').strip()}")
        try:
            decoded = base64.b64decode((r.stdout or "").translate(_B64_WHITESPACE), validate=True)
        except Exception as e:
            raise OSError(f"failed to decode '{path}' from box: {e}") from e
        data, marker, status = decoded.rpartition(_READ_STATUS_MARKER.encode("ascii"))
        if marker:
            _raise_for_file_type(status.decode("ascii", errors="replace").rstrip("\n"), path)
        if len(data) > limit or status == f"{_TOO_LARGE_STATUS}\n".encode("ascii"):
            raise OSError(errno.EFBIG, f"File exceeds maximum download size of {limit} bytes", path)
        if not marker or status != b"0\n":
            raise OSError(f"cannot read '{path}' from box: {(r.stderr or '').strip() or 'incomplete read'}")
        return data

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        resolved = self._resolve_path(path)
        user_data = is_user_data_path(resolved)
        r = self._sh(remote_list_dir_command(resolved, max_depth, user_data=user_data))
        return parse_remote_list_dir_output(r.stdout, resolved, pipeline_exit_code=r.exit_code, user_data=user_data)

    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        resolved = self._resolve_path(path)
        types = ("f", "d") if include_dirs else ("f",)
        type_expr = " -o ".join(f"-type {t}" for t in types)
        hard_limit = max(max_results * 4, max_results + 50)
        # -H follows a symlinked search root, as list_dir does.
        search = f"find -H {shlex.quote(resolved)} \\( {type_expr} \\) -print 2>/dev/null"
        r = self._sh(remote_search_command(search, resolved, limit=hard_limit))
        # A missing root or a failed find must not read as "no files matched" (#5376).
        output = parse_remote_search_output(r.stdout, resolved, tool="find", limit=hard_limit)

        matches: list[str] = []
        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        user_data = is_user_data_path(root)
        # Records are LF-delimited; other splitlines() boundaries can be path characters.
        for entry in output.text.split("\n"):
            # Do NOT strip: trailing whitespace can be part of the filename.
            if not entry or (entry != root and not entry.startswith(root_prefix)):
                continue
            if should_ignore_path_under_root(entry, root, glob=pattern, user_data=user_data):
                continue
            rel_path = entry[len(root) :].lstrip("/")
            if not rel_path:
                continue
            if path_matches(pattern, rel_path):
                matches.append(entry)
                # Look one match past the cap before deciding: returning on the
                # max-th match cannot tell a search that held exactly
                # ``max_results`` from one that held more, so an exhausted tree
                # was reported as truncated.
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
        # Sanity-check a regex pattern as a Python regex at the boundary (grep uses
        # POSIX ERE, but this catches gross errors); a literal needs no validation.
        # grep receives the RAW pattern: -F matches it literally, -E as a regex.
        if not literal:
            re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)

        resolved = self._resolve_path(path)
        # busybox+GNU-portable flags: -r recursive, -H always print the filename
        # (including when path is a single file), -n line numbers, -I skip
        # binary, -E/-F regex vs fixed. --include and -m are omitted for busybox
        # portability; glob-scoping and the result cap are applied in Python.
        flags = ["-r", "-H", "-n", "-I"]
        if not case_sensitive:
            flags.append("-i")
        flags.append("-F" if literal else "-E")
        total_cap = max(max_results * 4, max_results + 50)
        search = "grep " + " ".join(flags) + f" -e {shlex.quote(pattern)} {shlex.quote(resolved)} 2>/dev/null"
        r = self._sh(remote_search_command(search, resolved, limit=total_cap))
        # A missing root, a missing grep or an unreadable tree must not read as "no matches" (#5376).
        output = parse_remote_search_output(r.stdout, resolved, tool="grep", limit=total_cap)

        root = resolved.rstrip("/") or "/"
        root_prefix = root if root == "/" else f"{root}/"
        user_data = is_user_data_path(root)
        matches: list[GrepMatch] = []
        truncated = output.truncated
        # Keep non-LF separators inside filenames and matched text intact.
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
                # Match the caller's real directory scope: a pattern like
                # "src/*.js" must not broaden to every *.js in the tree. Same
                # helper, same relative-to-root semantics as glob() above.
                if file_path != root and not file_path.startswith(root_prefix):
                    continue
                rel_path = posixpath.basename(file_path) if file_path == root else file_path[len(root) :].lstrip("/")
                if not path_matches(glob, rel_path):
                    continue
            matches.append(GrepMatch(path=file_path, line_number=line_number, line=truncate_line(line_text)))
            # Same one-match-past-the-cap rule as glob() above.
            if len(matches) > max_results:
                return matches[:max_results], True
        return matches, truncated
