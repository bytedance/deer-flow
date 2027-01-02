import ctypes
import errno
import hashlib
import locale
import logging
import ntpath
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.command_scope import COMMAND_OWNER_ENV, current_command_scope
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT, download_limit
from deerflow.sandbox.env_policy import build_sandbox_env
from deerflow.sandbox.local.list_dir import list_dir
from deerflow.sandbox.path_patterns import PATH_START_BOUNDARY, replace_output_path_matches
from deerflow.sandbox.sandbox import CommandOutput, Sandbox, _validate_extra_env
from deerflow.sandbox.search import GrepCoverage, GrepMatch, find_glob_matches, find_grep_matches, is_user_data_path, path_matches
from deerflow.utils.atomic_write import publish_bytes_atomically

logger = logging.getLogger(__name__)


# Default wall-clock timeout (seconds) for a single host bash command. A
# blocking foreground command (for example a server started without
# backgrounding) is terminated after this long so the agent's turn cannot hang
# indefinitely. Overridable per call via ``execute_command(timeout=...)`` and,
# for the bash tool, via ``sandbox.bash_command_timeout`` in config.yaml.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 600
_COMMAND_CAPTURE_LIMIT_BYTES = 10 * 1024 * 1024
_PIPE_DRAIN_JOIN_TIMEOUT_SECONDS = 0.2


#: Script suffixes a host interpreter opens by path but the shared skill-package
#: classifier does not list. ``awk -f``, ``sed -f``, ``lua``, ``Rscript``, and
#: ``tclsh`` all read the file named on the command line, so container paths
#: inside it need the same translation as ``.py``/``.sh``. The shared set is
#: left alone: it also decides what SkillScan and the installer treat as
#: package code, which is a separate contract from what the host shell runs.
_INTERPRETER_SCRIPT_SUFFIXES = frozenset({".awk", ".lua", ".r", ".sed", ".tcl"})


def _existing_regular_file_head(path: str) -> bytes:
    """Return the first two bytes of an existing regular file, else ``b""``.

    ``write_file(append=True)`` asks this for the interpreter line of an
    extensionless destination. Only a regular file may be opened: opening a
    FIFO for reading blocks until the other end connects, which would turn an
    append that used to complete into a hang. ``O_NONBLOCK`` keeps the open
    itself from waiting, and the ``fstat`` check rejects the handle before any
    read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b""
        return os.read(fd, 2)
    except OSError:
        return b""
    finally:
        with suppress(OSError):
            os.close(fd)


def _open_regular_file(path: str, flags: int) -> int:
    """Give ``open`` a checked regular-file descriptor without waiting on FIFOs.

    ``open()`` on a FIFO blocks in the kernel until the other end connects,
    which pins the calling thread forever; ``O_NONBLOCK`` keeps the open
    itself from waiting. The handle is checked with ``fstat`` before any read,
    so the check and the read use the same descriptor. On POSIX a directory
    keeps raising ``IsADirectoryError`` so the tools keep their existing
    message; on Windows ``os.open`` rejects it first with ``PermissionError``,
    as ``open()`` did. Other special files raise ``EINVAL``, except a device
    the OS refuses to open, which fails with its own error.
    """
    fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        file_mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(file_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
        if not stat.S_ISREG(file_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    return fd


def _content_path_translation_applies(path: str, content: str, *, append: bool, resolved_path: str) -> bool:
    """Whether container paths inside ``content`` are translated to host paths.

    The translation exists so a script the agent wrote can run under a host
    interpreter (PR #1935). Documents, data files, and configs are not
    executed, so their bytes are stored verbatim: rewriting them put host
    paths into deliverables while ``read_file`` masked the rewrite back to
    virtual paths (#7461).

    A suffix settles the classification by itself, so only an extensionless
    destination is inspected for a shebang. That keeps named files free of
    I/O and leaves an append to a pipe or device untouched.
    """
    from deerflow.skills.package_files import is_code_file, is_code_path

    posix = PurePosixPath(path.replace("\\", "/"))
    if is_code_path(path) or posix.suffix.lower() in _INTERPRETER_SCRIPT_SUFFIXES:
        return True
    if posix.suffix:
        # A non-script suffix settles it: a shebang cannot make ``.md`` a program.
        return False
    head = content[:2].encode("utf-8", "surrogatepass")
    if append and not head.startswith(b"#!"):
        # An extensionless script's interpreter line sits at the top of the
        # existing file, not in the text being appended.
        head = _existing_regular_file_head(resolved_path) or head
    return is_code_file(path, head)


def _publish_file_revision(path: str, content: str) -> None:
    target = Path(os.path.realpath(path))
    # Rename checks the parent, not the target's write permission. Check the
    # existing file without truncating it before staging a replacement inode.
    try:
        fd = os.open(target, os.O_WRONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        fd = None
    try:
        if fd is not None:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "Text revisions require a regular file", path)
        publish_bytes_atomically(target, content.encode("utf-8"), temporary_prefix=".deerflow-write-", preserve_metadata_from=fd)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                with suppress(Exception):
                    logger.warning("Failed to close file revision source descriptor for %s", target, exc_info=True)


class _BoundedPipeCapture:
    """Drain a subprocess pipe while keeping only bounded output in memory."""

    def __init__(
        self,
        *,
        limit_bytes: int = _COMMAND_CAPTURE_LIMIT_BYTES,
        encoding: str = "utf-8",
        fallback_encoding: str | None = None,
        normalize_newlines: bool = False,
    ) -> None:
        self._limit_bytes = limit_bytes
        self._encoding = encoding
        self._fallback_encoding = fallback_encoding
        self._normalize_newlines = normalize_newlines
        self._chunks: list[bytes] = []
        self._kept_bytes = 0
        self._total_bytes = 0
        # Set when the child may have been killed mid-write (timeout path): the
        # capture may end in a partial multi-byte sequence that the strict
        # retry is allowed to trim. A complete buffer — no byte-cap cut, no
        # kill — never trims, so a valid locale-encoded tail (e.g. cp1252
        # ``b'caf\xe9'``) reaches the fallback with every byte intact.
        self._split_tail = False
        self._lock = threading.Lock()

    def mark_split_tail(self) -> None:
        """Authorize the trim retry because the child may have been killed
        mid-write, leaving a partial multi-byte sequence at the buffer end."""
        with self._lock:
            self._split_tail = True

    def _decode(self, data: bytes, *, allow_trim: bool) -> str:
        """Decode captured bytes, preferring the primary encoding when valid.

        A forced ``encoding`` describes the shell's *own* output. Windows-native
        children (``python.exe``, CLI shims) inherit the pipe and keep writing the
        host code page, which is not valid in the forced encoding. Rather than
        replacing every such byte with U+FFFD, retry the whole buffer with
        ``fallback_encoding`` (the locale) when the primary decode fails. Only a
        capture that may have been cut mid-character (a byte-cap cut or a
        timeout kill, signalled via ``allow_trim``) retries the strict attempt
        without the trailing partial sequence; a complete buffer — even one
        that merely *ends* in a byte shaped like a bare UTF-8 lead — goes to
        the fallback untouched so no locale-encoded tail byte is dropped.
        """
        if self._fallback_encoding is None:
            return data.decode(self._encoding, errors="replace")
        try:
            return data.decode(self._encoding)
        except UnicodeDecodeError:
            pass
        if allow_trim and self._encoding.replace("_", "-").lower() == "utf-8":
            # The capture may have been cut mid-character (capture-cap
            # boundary or a timeout kill). Retry the strict attempt without
            # that tail so one split character cannot cascade the whole
            # buffer to the fallback; a tail that survives the trim still
            # fails the retried attempt and reaches the fallback untouched.
            trimmed = _trim_trailing_partial_utf8(data)
            if len(trimmed) != len(data):
                try:
                    return trimmed.decode(self._encoding)
                except UnicodeDecodeError:
                    pass
        return data.decode(self._fallback_encoding, errors="replace")

    def append(self, chunk: bytes) -> None:
        with self._lock:
            self._total_bytes += len(chunk)
            if self._kept_bytes >= self._limit_bytes:
                return
            remaining = self._limit_bytes - self._kept_bytes
            kept = chunk[:remaining]
            self._chunks.append(kept)
            self._kept_bytes += len(kept)

    def read(self) -> str:
        with self._lock:
            data = b"".join(self._chunks)
            truncated = self._total_bytes > self._kept_bytes
            split_tail = self._split_tail
            total_bytes = self._total_bytes
            kept_bytes = self._kept_bytes

        # Trimming is only justified on a capture that may have been cut
        # mid-character — a byte-cap cut or a timeout kill. A complete buffer
        # goes to the fallback with every byte intact.
        output = self._decode(data, allow_trim=truncated or split_tail)
        if self._normalize_newlines:
            # Match ``subprocess.run(..., text=True)``: text streams use universal
            # newlines, translating both CRLF and bare CR to LF.
            output = output.replace("\r\n", "\n").replace("\r", "\n")
        if truncated:
            notice = f"\n... [output truncated after {kept_bytes} of {total_bytes} bytes; remaining output discarded] ..."
            output += notice
        return output


def _trim_trailing_partial_utf8(data: bytes) -> bytes:
    """Strip an incomplete multi-byte UTF-8 sequence from the end of ``data``.

    A bounded capture can stop mid-character: the byte cap may cut between a
    lead byte and its continuations, and a timeout kill can interrupt the
    child mid-write. Only invoked when the caller has signalled such a cut
    (``allow_trim``) — a complete buffer is never trimmed, so a locale-encoded
    tail that merely *looks* like a bare UTF-8 lead (for example the ``E9``
    byte of a cp1252 ``café``) reaches the locale fallback with every byte
    intact instead of being dropped as an incomplete sequence.
    """
    for offset in range(min(len(data), 4)):
        byte = data[len(data) - 1 - offset]
        if byte < 0x80 or 0xC0 <= byte <= 0xC1 or byte > 0xF4:
            # ASCII or an invalid byte: whatever precedes it is either complete
            # or unrecoverable either way; stop without trimming.
            break
        if byte >= 0xC2:  # lead byte found
            expected = 2 if byte < 0xE0 else (3 if byte < 0xF0 else 4)
            if offset + 1 < expected:
                return data[: len(data) - 1 - offset]
            break
    return data


def _preserve_trailing_slash(original: str, resolved: str) -> str:
    """A script may concatenate a filename onto a directory string."""
    if original.endswith("/") and not resolved.endswith("/"):
        return resolved + "/"
    return resolved


def _match_ends_before_a_colon(match: re.Match) -> bool:
    """Whether the subject continues with a ``:`` right after ``match``.

    The forward path-tail patterns stop at ``:`` so substitution resumes at
    every entry of a colon-joined list, but such a match can also be a
    truncated component of one POSIX filename (``cache:old.txt``) — the
    caller must not canonicalize the truncated prefix, because it can be an
    unrelated symlink (``cache -> data``) and the reassembled path would name
    a different file (``data:old.txt``).
    """
    return match.end() < len(match.string) and match.string[match.end()] == ":"


@dataclass(frozen=True)
class PathMapping:
    """A path mapping from a container path to a local path with optional read-only flag."""

    container_path: str
    local_path: str
    read_only: bool = False


class ResolvedPath(NamedTuple):
    path: str
    mapping: PathMapping | None


class _TranslatedRange(NamedTuple):
    """A byte range inside an agent-written file this sandbox translated.

    ``write_file`` rewrites container paths to host paths only in executable
    content; the recorded ranges are the exact byte spans that rewrite touched,
    each with a SHA-256 fingerprint. Reads restore virtual paths only inside
    ranges whose fingerprint still matches the bytes on disk.
    """

    start: int
    #: Byte offset in the file, inclusive.
    end: int
    #: Byte offset in the file, exclusive.
    digest: bytes
    #: SHA-256 fingerprint of the translated bytes in this range.


class _AgentWrittenRevision(NamedTuple):
    # ``(st_dev, st_ino)`` identifies the file itself; content integrity is
    # carried by the range fingerprints, so incidental metadata changes
    # (mtime, size from a later append) do not invalidate verified ranges.
    identity: tuple[int, int]
    ranges: tuple[_TranslatedRange, ...]


_POWERSHELL_QUOTE_TRANSLATION = str.maketrans("\u2018\u2019\u201c\u201d", "''\"\"")


def escape_powershell_single_quoted(value: str) -> str:
    """Escape text inside a PowerShell single-quoted string."""
    return re.sub(r"['\u2018\u2019]", lambda char: char.group() * 2, value)


def escape_powershell_path(match: re.Match[str], path: str) -> str:
    """Keep mapped paths literal in the caller's quote context, preserving wildcards."""
    quote = None
    escaped = False
    subexpressions: list[str | None] = []
    prefix = match.string[: match.start()]
    index = 0
    while index < len(prefix):
        char = prefix[index].translate(_POWERSHELL_QUOTE_TRANSLATION)
        if escaped:
            escaped = False
        elif char == "`" and quote != "'":
            escaped = True
        elif quote is None and prefix[index : index + 2] == "<#":
            end = prefix.find("#>", index + 2)
            index = len(prefix) if end < 0 else end + 1
        elif quote is None and char == "#" and (index == 0 or prefix[index - 1].isspace() or prefix[index - 1] in ";|&(){}="):
            end = prefix.find("\n", index)
            index = len(prefix) if end < 0 else end
        elif quote is None and prefix[index : index + 2] in ("@'", '@"'):
            delimiter = prefix[index + 1]
            end = re.search(rf"(?m)^{delimiter}@", prefix[index + 2 :])
            if end is None:
                if delimiter == "'":
                    return path
                quote = '@"'
                index += 1
            else:
                index += end.end() + 1
        elif char == "$" and prefix[index : index + 2] == "$(" and quote != "'":
            subexpressions.append(quote)
            quote = None
            index += 1
        elif char in "\"'" and quote in (None, char):
            quote = None if quote else char
        elif quote is None and char == "(":
            subexpressions.append(None)
        elif quote is None and char == ")" and subexpressions:
            quote = subexpressions.pop()
        index += 1
    # The path matcher includes a caller's closing smart quote in its tail.
    closing_quote = path[-1:] if quote in ("'", '"') and match.group()[-1:].translate(_POWERSHELL_QUOTE_TRANSLATION) == quote else ""
    if closing_quote:
        path = path[:-1]
    if quote == "'":
        return escape_powershell_single_quoted(path) + closing_quote
    characters = r'[`$"\u201c\u201d]' if quote is not None else r"[ \t`$'\";&,()@{}#\u2018\u2019\u201c\u201d]"
    return re.sub(characters, lambda char: "`" + char.group(), path) + closing_quote


class LocalSandbox(Sandbox):
    supports_command_cancellation = os.name == "posix"

    def cancel_command_scope(self, scope_id: str) -> None:
        scope = self._command_scopes.find(scope_id)
        if scope is None:
            return
        self.request_command_cancel(scope_id)
        with scope.lock:
            processes = list(scope.processes)
        for process in processes:
            if process.poll() is None:
                self._terminate_process_group(process, process.pid)
                continue
            # A returned shell may leave nohup children. Verify the execution
            # marker in this recorded group before signalling a recycled PGID.
            members = subprocess.run(["pgrep", "-g", str(process.pid)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
            pids = ",".join(x for x in members.stdout.split() if x.isdecimal())
            if not pids:
                continue
            result = subprocess.run(["ps", "eww", "-o", "command=", "-p", pids], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
            if f"{COMMAND_OWNER_ENV}={scope.token}" in result.stdout:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)

    #: Every call is a fresh ``subprocess.run([shell, "-c", ...])`` process —
    #: no shell state survives into the next command.
    persistent_shell_sessions = False

    @staticmethod
    def _shell_name(shell: str) -> str:
        """Return the executable name for a shell path or command."""
        return shell.replace("\\", "/").rsplit("/", 1)[-1].lower()

    @staticmethod
    def _is_powershell(shell: str) -> bool:
        """Return whether the selected shell is a PowerShell executable."""
        return LocalSandbox._shell_name(shell) in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}

    @staticmethod
    def _is_cmd_shell(shell: str) -> bool:
        """Return whether the selected shell is cmd.exe."""
        return LocalSandbox._shell_name(shell) in {"cmd", "cmd.exe"}

    @staticmethod
    def _is_msys_shell(shell: str) -> bool:
        """Return whether the selected shell is a Git Bash/MSYS shell."""
        normalized = shell.replace("\\", "/").lower()
        shell_name = LocalSandbox._shell_name(shell)
        return shell_name in {"sh.exe", "bash.exe"} and any(part in normalized for part in ("/git/", "/mingw", "/msys"))

    def _msys_path_conversion_exclusions(self) -> str:
        """Return the MSYS argument prefixes owned by this sandbox.

        The blanket conversion disable introduced for #2765 also affects child
        processes launched by Git Bash, including Windows-native CLI shims that
        need normal MSYS path conversion for their own installation paths.
        Excluding only the configured virtual roots preserves DeerFlow path
        arguments without changing unrelated child-process behavior. Root and
        values containing MSYS exclusion syntax are omitted because they would
        broaden the exclusion beyond one virtual path prefix.
        """
        safe_roots: dict[str, None] = {}
        for mapping in self.path_mappings:
            root = mapping.container_path.rstrip("/")
            if not root or not root.startswith("/") or ";" in root or "*" in root:
                continue
            safe_roots[root] = None
        return ";".join(safe_roots)

    @staticmethod
    def _find_first_available_shell(candidates: tuple[str, ...]) -> str | None:
        """Return the first executable shell path or command found from candidates."""
        for shell in candidates:
            if os.path.isabs(shell):
                if os.path.isfile(shell) and os.access(shell, os.X_OK):
                    return shell
                continue

            shell_from_path = shutil.which(shell)
            if shell_from_path is not None:
                return shell_from_path

        return None

    @staticmethod
    def _format_timeout_duration(timeout: float) -> str:
        seconds = float(timeout)
        if seconds.is_integer():
            amount = str(int(seconds))
        else:
            amount = f"{seconds:g}"
        unit = "second" if seconds == 1 else "seconds"
        return f"{amount} {unit}"

    @staticmethod
    def _format_timeout_notice(timeout: float) -> str:
        return (
            f"Command timed out after {LocalSandbox._format_timeout_duration(timeout)} and was terminated. "
            "To run a long-lived process such as a web server, start it in the background "
            "and redirect its output, e.g. `your-command > /mnt/user-data/workspace/server.log 2>&1 &`."
        )

    @staticmethod
    def _drain_pipe(fd: int, capture: _BoundedPipeCapture) -> None:
        try:
            while chunk := os.read(fd, 8192):
                capture.append(chunk)
        except OSError:
            logger.debug("Subprocess output pipe closed while draining", exc_info=True)
        finally:
            try:
                os.close(fd)
            except OSError:
                # The fd may already be closed during pipe teardown; cleanup is best-effort.
                pass

    @staticmethod
    def _start_pipe_drain(
        fd: int,
        name: str,
        *,
        encoding: str = "utf-8",
        fallback_encoding: str | None = None,
        normalize_newlines: bool = False,
    ) -> tuple[_BoundedPipeCapture, threading.Thread]:
        capture = _BoundedPipeCapture(encoding=encoding, fallback_encoding=fallback_encoding, normalize_newlines=normalize_newlines)
        thread = threading.Thread(target=LocalSandbox._drain_pipe, args=(fd, capture), name=name, daemon=True)
        thread.start()
        return capture, thread

    @staticmethod
    def _process_group_exists(pgid: int | None) -> bool:
        if pgid is None:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def __init__(
        self,
        id: str,
        path_mappings: list[PathMapping] | None = None,
        environment: dict[str, str] | None = None,
    ):
        """
        Initialize local sandbox with optional path mappings.

        Args:
            id: Sandbox identifier
            path_mappings: List of path mappings with optional read-only flag.
                          Skills directory is read-only by default.
            environment: Operator-authorized variables (``sandbox.environment``
                          in config.yaml, ``$VAR`` refs already resolved) layered
                          into every subprocess even when the env-policy scrubber
                          would drop them from inherited ``os.environ`` — the
                          same injection channel as request-scoped secrets, so
                          an entry here is trusted like a declared
                          ``required-secrets`` value.
        """
        super().__init__(id)
        self.path_mappings = path_mappings or []
        environment = dict(environment) if environment else {}
        # Config-derived keys flow into every subprocess's Popen(env=...); a
        # bad name (``"MY=KEY"``, empty) must fail at construction — a clear
        # startup error — instead of on the first command execution.
        _validate_extra_env(environment)
        self.environment: dict[str, str] = environment
        # Track files written through write_file (path -> revision holding the
        # byte ranges this sandbox translated). read_file/download_file only
        # reverse-resolve those exact ranges: an external replacement changes
        # the revision and is returned verbatim, and verbatim writes are not
        # tracked at all so their literal bytes survive untouched.
        self._agent_written_paths: dict[str, _AgentWrittenRevision] = {}

    # ``path_mappings`` is set once in ``__init__`` and never mutated, so the
    # sorted views and resolved roots below are stable for the sandbox's
    # lifetime. Caching them avoids repeated filesystem resolution and sorting
    # on every bash/read_file/write_file call (the agent's hot path).

    @cached_property
    def _command_pattern(self) -> re.Pattern[str] | None:
        """Compiled matcher for container paths in shell commands (shell-aware boundaries)."""
        mappings = sorted(self.path_mappings, key=lambda m: len(m.container_path), reverse=True)
        if not mappings:
            return None
        # The lookahead (?=/|$|...) ensures we only match at a path-segment boundary,
        # preventing /mnt/skills from matching inside /mnt/skills-extra.
        #
        # The tail ends at ":" as well (mirroring path_patterns._PATH_TAIL):
        # substitution resumes after a match, so a tail that ran through a
        # ":"-joined list ($PATH, $PYTHONPATH) swallowed every later entry and
        # left those container paths unresolved.
        patterns = [PATH_START_BOUNDARY + re.escape(m.container_path) + r"(?=/|$|[\s\"';&|<>()])(?:/[^\s\"';&|<>():,]*)?" for m in mappings]
        return re.compile("|".join(f"({p})" for p in patterns))

    @cached_property
    def _content_pattern(self) -> re.Pattern[str] | None:
        """Compiled matcher for container paths in plain file content (text boundaries)."""
        mappings = sorted(self.path_mappings, key=lambda m: len(m.container_path), reverse=True)
        if not mappings:
            return None
        # The tail ends at ":" for the same reason as _command_pattern above:
        # write_file content regularly stores PATH-style exports, and a tail
        # that ran through the ":" left the later list entries virtual in the
        # host file (read_file masked them back, so the corruption was hidden).
        patterns = [PATH_START_BOUNDARY + re.escape(m.container_path) + r"(?=/|$|[^\w./-])(?:/[^\s\"';&|<>():,]*)?" for m in mappings]
        return re.compile("|".join(f"({p})" for p in patterns))

    @cached_property
    def _resolved_local_paths(self) -> dict[PathMapping, str]:
        """Filesystem-resolved local root per mapping, computed once."""
        return {m: os.path.realpath(m.local_path) for m in self.path_mappings}

    @cached_property
    def _mappings_by_container_specificity(self) -> list[PathMapping]:
        """Mappings ordered most-specific-container-first (for forward resolution)."""
        return sorted(self.path_mappings, key=lambda m: len(m.container_path.rstrip("/") or "/"), reverse=True)

    @cached_property
    def _mappings_by_local_specificity(self) -> list[PathMapping]:
        """Mappings ordered longest-local-path-first (for reverse resolution)."""
        return sorted(self.path_mappings, key=lambda m: len(m.local_path), reverse=True)

    def _is_read_only_path(self, resolved_path: str) -> bool:
        """Check if a resolved path is under a read-only mount.

        When multiple mappings match (nested mounts), prefer the most specific
        mapping (i.e. the one whose local_path is the longest prefix of the
        resolved path), similar to how ``_resolve_path`` handles container paths.
        """
        resolved = os.path.realpath(resolved_path)

        best_mapping: PathMapping | None = None
        best_prefix_len = -1

        for mapping in self.path_mappings:
            local_resolved = self._resolved_local_paths[mapping]
            if resolved == local_resolved or resolved.startswith(local_resolved + os.sep):
                prefix_len = len(local_resolved)
                if prefix_len > best_prefix_len:
                    best_prefix_len = prefix_len
                    best_mapping = mapping

        if best_mapping is None:
            return False

        return best_mapping.read_only

    def _is_user_data_path(self, path: str) -> bool:
        """Whether *path* is the user's own files rather than repository noise.

        The public ls/glob/grep tools resolve ``/mnt/user-data/...`` to host
        paths before they call a provider, so the virtual prefix alone would miss
        every real entry point. Ask the mount table instead: a container path
        under ``/mnt/user-data``, or a host path inside the local root of that
        mapping.
        """
        mapping = self._find_path_mapping(path)
        if mapping is not None:
            return is_user_data_path(mapping[0].container_path)
        resolved = os.path.realpath(path)
        for candidate in self._mappings_by_local_specificity:
            root = self._resolved_local_paths[candidate]
            if resolved == root or resolved.startswith(root + os.sep):
                return is_user_data_path(candidate.container_path)
        return False

    def _find_path_mapping(self, path: str) -> tuple[PathMapping, str] | None:
        path_str = str(path)

        for mapping in self._mappings_by_container_specificity:
            container_path = mapping.container_path.rstrip("/") or "/"
            if container_path == "/":
                if path_str.startswith("/"):
                    return mapping, path_str.lstrip("/")
                continue

            if path_str == container_path or path_str.startswith(container_path + "/"):
                relative = path_str[len(container_path) :].lstrip("/")
                return mapping, relative

        return None

    def _resolve_path_with_mapping(self, path: str) -> ResolvedPath:
        """
        Resolve container path to actual local path using mappings.

        Args:
            path: Path that might be a container path

        Returns:
            Resolved local path and the matched mapping, if any
        """
        path_str = str(path)

        mapping_match = self._find_path_mapping(path_str)
        if mapping_match is None:
            return ResolvedPath(path_str, None)

        mapping, relative = mapping_match
        local_root = self._resolved_local_paths[mapping]
        resolved_path = os.path.realpath(os.path.join(local_root, relative)) if relative else local_root
        try:
            inside_root = os.path.normcase(os.path.commonpath([local_root, resolved_path])) == os.path.normcase(local_root)
        except ValueError:
            inside_root = False
        if not inside_root:
            raise PermissionError(errno.EACCES, "Access denied: path escapes mounted directory", path_str)

        return ResolvedPath(resolved_path, mapping)

    def _resolve_path(self, path: str) -> str:
        return self._resolve_path_with_mapping(path).path

    def _resolve_path_textually(self, path: str) -> str:
        """Resolve ``path``'s mapped root while keeping its original tail spelling.

        ``_resolve_path`` canonicalizes the joined path, which is right for a
        complete path but wrong for one truncated right before a ``:`` that
        belongs to a single POSIX filename (``cache:old.txt``): following an
        unrelated symlink at the truncated prefix (``cache -> data``)
        reassembles a path that names a different file (``data:old.txt``).
        Substitute only the mapped root and keep the matched tail verbatim.
        """
        # The canonical resolution still runs so its containment check keeps
        # rejecting ``..`` escapes exactly like ``_resolve_path``; only its
        # spelling is discarded.
        self._resolve_path(path)
        mapping_match = self._find_path_mapping(path)
        if mapping_match is None:
            return path
        mapping, relative = mapping_match
        root = self._resolved_local_paths[mapping]
        return f"{root}/{relative}" if relative else root

    def _is_resolved_path_read_only(self, resolved: ResolvedPath) -> bool:
        return bool(resolved.mapping and resolved.mapping.read_only) or self._is_read_only_path(resolved.path)

    def _reverse_resolve_path(self, path: str) -> str:
        """
        Reverse resolve local path back to container path using mappings.

        Args:
            path: Local path that might need to be mapped to container path

        Returns:
            Container path if mapping exists, otherwise original path
        """
        normalized_path = path.replace("\\", "/")
        path_str = os.path.realpath(normalized_path)

        container_path = self._container_path_for_local(path_str)
        if container_path is None:
            # A symlink under a mount can resolve outside every mount. Its own
            # spelling still names a path inside the mount, so translate that
            # rather than hand the model the link target's host path. ``normpath``
            # keeps ``mount/../x`` from passing as inside the mount.
            container_path = self._container_path_for_local(os.path.normpath(normalized_path))
        if container_path is not None:
            return container_path

        # No mapping found, return original path
        return path_str

    def _container_path_for_local(self, local_path: str) -> str | None:
        """Translate a native-separated host path under a mount, or return ``None``."""
        # Try each mapping (longest local path first for more specific matches)
        for mapping in self._mappings_by_local_specificity:
            local_path_resolved = self._resolved_local_paths[mapping]
            # ``Path.resolve()`` always renders with the native separator
            # (backslash on Windows), regardless of the caller's forward-slash
            # normalization, so the containment check must compare with
            # ``os.sep`` here too -- mirroring ``_is_read_only_path`` -- instead
            # of a hardcoded "/". A hardcoded "/" can never match a
            # backslash-joined nested path on Windows, so every nested path
            # silently fell through to the "no mapping found" fallback and
            # leaked the raw host path (real username, full directory tree).
            if local_path == local_path_resolved or local_path.startswith(local_path_resolved + os.sep):
                # Replace the local path prefix with container path. Container
                # paths are always POSIX-style, so the extracted relative
                # portion (native-separated on Windows) is normalized to
                # forward slashes before being spliced in.
                relative = local_path[len(local_path_resolved) :].lstrip(os.sep).replace(os.sep, "/")
                return f"{mapping.container_path}/{relative}" if relative else mapping.container_path
        return None

    def _reverse_resolve_paths_in_output(self, output: str, *, preserve_trailing_slash: bool = False) -> str:
        """
        Reverse resolve local paths back to container paths in output string.

        Args:
            output: Output string that may contain local paths
            preserve_trailing_slash: Keep directory separators in script literals.

        Returns:
            Output with local paths resolved to container paths
        """

        def restore_script_path(path: str) -> str:
            return _preserve_trailing_slash(path, self._reverse_resolve_path(path))

        # Scan directly instead of compiling one regex per thread root. Python's
        # global regex caches outlive an evicted LocalSandbox and otherwise keep
        # high-cardinality thread paths resident.
        #
        # The base is resolved with native separators, but forward resolution
        # emits forward-slash spellings in commands and file content (see
        # ``_resolve_paths_in_command``), so matching must accept both
        # separators or the model sees raw host paths that no container path
        # maps back to.
        result = output
        for mapping in self._mappings_by_local_specificity:
            result = replace_output_path_matches(
                result,
                self._resolved_local_paths[mapping],
                restore_script_path if preserve_trailing_slash else self._reverse_resolve_path,
                separator_agnostic=True,
            )

        return result

    @staticmethod
    def _stat_identity(st: os.stat_result) -> tuple[int, int]:
        """File identity from an already-open descriptor's stat result."""
        return (st.st_dev, st.st_ino)

    @staticmethod
    def _descriptor_identity(fileobj) -> tuple[int, int] | None:
        """Identity of an open file's descriptor, or ``None`` when unavailable.

        File-like test doubles (``io.BytesIO``) have no OS file descriptor;
        ``fileno()`` then raises and no recorded range can be verified, so
        nothing is restored.
        """
        try:
            return LocalSandbox._stat_identity(os.fstat(fileobj.fileno()))
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    @staticmethod
    def _agent_written_identity(resolved_path: str) -> tuple[int, int] | None:
        """Return the filesystem identity of the current file at ``resolved_path``."""
        try:
            return LocalSandbox._stat_identity(os.stat(resolved_path))
        except OSError:
            return None

    def _remember_agent_written_revision(self, resolved_path: str, ranges: tuple[_TranslatedRange, ...]) -> None:
        identity = self._agent_written_identity(resolved_path)
        if identity is None:
            self._agent_written_paths.pop(resolved_path, None)
        else:
            self._agent_written_paths[resolved_path] = _AgentWrittenRevision(identity, ranges)

    def _verified_translated_ranges(
        self,
        resolved_path: str,
        data: bytes,
        identity: tuple[int, int] | None = None,
    ) -> list[_TranslatedRange]:
        """Return the recorded translated ranges still intact inside ``data``.

        A range is verified only when the file identity matches and the range's
        SHA-256 fingerprint matches the bytes at its recorded offset. The
        ``identity`` of the descriptor that produced ``data`` is preferred:
        reopening the path could observe a replaced file with no byte limit
        (review P2). Ranges extending past ``data`` cannot be verified within
        the read budget and are skipped, so a sliced read restores only the
        verified prefix.
        """
        recorded_map = getattr(self, "_agent_written_paths", None)
        if not recorded_map:
            return []
        recorded = recorded_map.get(resolved_path)
        if recorded is None:
            return []
        if identity is None:
            identity = self._agent_written_identity(resolved_path)
        if identity is None or identity != recorded.identity:
            return []
        verified: list[_TranslatedRange] = []
        for rng in recorded.ranges:
            if rng.start >= rng.end or rng.end > len(data):
                continue
            if hashlib.sha256(data[rng.start : rng.end]).digest() == rng.digest:
                verified.append(rng)
        return verified

    def _restore_agent_written_bytes(
        self,
        data: bytes,
        resolved_path: str,
        identity: tuple[int, int] | None = None,
    ) -> bytes:
        """Reverse-resolve host paths inside the verified translated ranges.

        ``read_file`` and ``download_file`` both go through this helper so the
        model sees the same virtual paths whichever route it reads through.
        Only byte ranges this sandbox forward-translated are restored; the
        surrounding bytes (user uploads, external output, literal paths in
        verbatim documents) pass through untouched. Verified ranges hold the
        UTF-8 bytes ``write_file`` stored, so a failed decode is a defensive
        guard against corrupted tracking state rather than a normal path.
        """
        ranges = self._verified_translated_ranges(resolved_path, data, identity)
        if not ranges:
            return data
        restored = bytearray(data)
        # Splice from the end: restoring a range changes its byte length, and
        # earlier splices must not shift the offsets of ranges still to apply.
        for rng in sorted(ranges, key=lambda r: r.start, reverse=True):
            chunk = bytes(restored[rng.start : rng.end])
            try:
                text = chunk.decode("utf-8")
            except UnicodeDecodeError:
                continue
            restored_text = self._reverse_resolve_paths_in_output(text, preserve_trailing_slash=True)
            if restored_text != text:
                restored[rng.start : rng.end] = restored_text.encode("utf-8")
        return bytes(restored)

    def _resolve_paths_in_command(self, command: str, *, shell: str | None = None) -> str:
        """
        Resolve container paths to local paths in a command string.

        Args:
            command: Command string that may contain container paths
            shell: Execution shell, or None for unescaped path resolution

        Returns:
            Command with container paths resolved to local paths
        """
        pattern = self._command_pattern
        if pattern is None:
            return command

        def replace_match(match: re.Match) -> str:
            matched_path = match.group(0)
            if _match_ends_before_a_colon(match):
                # The match may be a truncated component of one POSIX
                # filename (``cache:old.txt``), not a complete list entry:
                # canonicalizing the truncated prefix would follow an
                # unrelated symlink and reassemble a path to a different
                # file, so substitute textually there.
                resolved = self._resolve_path_textually(matched_path).replace("\\", "/")
            else:
                resolved = self._resolve_path(matched_path).replace("\\", "/")
            # Normalize to forward slashes so bash doesn't interpret Windows
            # backslash sequences (\\U, \\a, \\d, \\s, \\n, \\t) as escapes.
            if self._is_powershell(shell or ""):
                return escape_powershell_path(match, resolved)
            return resolved

        return pattern.sub(replace_match, command)

    def _resolve_paths_in_content(self, content: str) -> str:
        """Resolve container paths to local paths in arbitrary file content.

        Unlike ``_resolve_paths_in_command`` which uses shell-aware boundary
        characters, this method treats the content as plain text and resolves
        every occurrence of a container path prefix.  Resolved paths are
        normalized to forward slashes to avoid backslash-escape issues on
        Windows hosts (e.g. ``C:\\Users\\..`` breaking Python string literals).

        Args:
            content: File content that may contain container paths.

        Returns:
            Content with container paths resolved to local paths (forward slashes).
        """
        pattern = self._content_pattern
        if pattern is None:
            return content

        def replace_match(match: re.Match) -> str:
            matched_path = match.group(0)
            if _match_ends_before_a_colon(match):
                # Same truncated-component case as ``_resolve_paths_in_command``:
                # a ``:`` can sit inside one POSIX filename (``cache:old.txt``),
                # and canonicalizing the truncated prefix follows an unrelated
                # symlink, so the stored file would point at a different one.
                resolved = self._resolve_path_textually(matched_path)
            else:
                resolved = self._resolve_path(matched_path)
            # Normalize to forward slashes so that Windows backslash paths
            # don't create invalid escape sequences in source files.
            return _preserve_trailing_slash(matched_path, resolved.replace("\\", "/"))

        return pattern.sub(replace_match, content)

    @staticmethod
    def _get_cmd_output_encoding() -> str:
        """Select cmd builtins' console page, or the OEM default without a console."""
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            for name in ("GetConsoleOutputCP", "GetOEMCP"):
                get_code_page = getattr(kernel32, name)
                get_code_page.argtypes = []
                get_code_page.restype = ctypes.c_uint
                code_page = get_code_page()
                if code_page:
                    return f"cp{code_page}"
        except (AttributeError, OSError):
            pass
        # Last resort when the Windows APIs are unavailable. Unlike
        # getpreferredencoding(), this remains independent of Python UTF-8 mode.
        return locale.getencoding()

    @staticmethod
    def _get_shell() -> str:
        """Detect available shell executable with fallback."""
        shell = LocalSandbox._find_first_available_shell(("/bin/zsh", "/bin/bash", "/bin/sh", "sh"))
        if shell is not None:
            return shell

        if os.name == "nt":
            system_root = os.environ.get("SystemRoot", r"C:\Windows")
            shell = LocalSandbox._find_first_available_shell(
                (
                    "pwsh",
                    "pwsh.exe",
                    "powershell",
                    "powershell.exe",
                    ntpath.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
                    "cmd.exe",
                )
            )
            if shell is not None:
                return shell

            raise RuntimeError("No suitable shell executable found. Tried /bin/zsh, /bin/bash, /bin/sh, `sh` on PATH, then PowerShell and cmd.exe fallbacks for Windows.")

        raise RuntimeError("No suitable shell executable found. Tried /bin/zsh, /bin/bash, /bin/sh, and `sh` on PATH.")

    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        *,
        cwd: str | None = None,
    ) -> CommandOutput:
        # Validate ``env`` keys against the POSIX env-var rule. Defense in
        # depth: ``subprocess.run(env=...)`` does not go through a shell so a
        # metachar in a key here would not actually inject — but the public
        # ``Sandbox.execute_command`` contract is shared with the AIO sandbox,
        # which DOES splice keys into ``export <k>=<v>``. Enforcing the same
        # rule on both implementations keeps the contract consistent and forces
        # any new caller to use safe key names.
        _validate_extra_env(env)
        # Resolve container paths in command before execution
        shell = self._get_shell()
        if cwd is not None and (os.name != "nt" or not self._is_cmd_shell(shell)):
            raise ValueError("A process working directory is only supported for the cmd.exe fallback")
        resolved_command = self._resolve_paths_in_command(command, shell=shell)
        if timeout is None:
            timeout = DEFAULT_COMMAND_TIMEOUT_SECONDS

        # Inherit os.environ minus platform secrets, then layer injected
        # request-scoped secrets on top (#3861). Operator-configured
        # ``sandbox.environment`` entries ride the same authorized injection
        # channel (and lose to request-scoped values on key collision), so
        # platform credentials still never leak into skill subprocesses.
        injected = {**self.environment, **(env or {})}
        sandbox_env = build_sandbox_env(injected)
        timed_out = False
        if os.name == "nt":
            if self._is_powershell(shell):
                # Pair PowerShell's output encoding with the pipe decoder.
                # Console setters can fail without an attached console; guard
                # them independently so setup errors do not pollute tool output.
                utf8_preamble = "try{[Console]::InputEncoding=[System.Text.Encoding]::UTF8}catch{};try{[Console]::OutputEncoding=[System.Text.Encoding]::UTF8}catch{};$OutputEncoding=[System.Text.Encoding]::UTF8;"
                args = [shell, "-NoProfile", "-Command", utf8_preamble + resolved_command]
            elif self._is_cmd_shell(shell):
                args = [shell, "/c", resolved_command]
                if cwd is not None:
                    if ntpath.splitdrive(cwd)[0].startswith(("\\\\", "//")):
                        raise ValueError("cmd.exe requires a workspace on a local or mapped drive")
                    # /d disables AutoRun (which could change cwd). /s strips
                    # the outer quotes and preserves the command's own quotes.
                    args = f'{subprocess.list2cmdline([shell])} /d /s /c "{resolved_command}"'
            else:
                args = [shell, "-c", resolved_command]
                if self._is_msys_shell(shell):
                    exclusions = self._msys_path_conversion_exclusions()
                    if exclusions:
                        sandbox_env = {
                            **sandbox_env,
                            "MSYS2_ARG_CONV_EXCL": exclusions,
                        }

            if self._is_msys_shell(shell):
                # Git Bash/MSYS writes its own output as UTF-8, so the host code
                # page (GBK on zh-CN) must not decode it. Windows-native children
                # it spawns (python.exe, CLI shims) inherit the pipe and keep
                # writing the host code page, so a buffer that is not valid UTF-8
                # falls back to the locale instead of being replaced wholesale.
                stdout, stderr, returncode, timed_out = self._run_windows_command(
                    args,
                    timeout,
                    sandbox_env,
                    encoding="utf-8",
                    # ``locale.getencoding()`` (3.11+, repo floor is 3.12)
                    # deliberately ignores Python UTF-8 mode and returns the code
                    # page the child's CRT actually used — ``getpreferredencoding``
                    # would report ``"utf-8"`` on hosts running under
                    # ``PYTHONUTF8=1``, silently making this fallback a no-op.
                    fallback_encoding=locale.getencoding(),
                )
            elif self._is_powershell(shell):
                # PowerShell is pinned to UTF-8 by the preamble above, so its own
                # output must be decoded as UTF-8: any other code page (GBK on
                # zh-CN) mangles non-ASCII output because the pipe decoder
                # replaces instead of raising. Native children PowerShell runs
                # (python.exe, CLI shims) inherit the pipe and keep writing the
                # host code page, so a buffer that is not valid UTF-8 falls back
                # to the locale instead of being replaced wholesale — the same
                # guard the MSYS branch above already applies.
                stdout, stderr, returncode, timed_out = self._run_windows_command(
                    args,
                    timeout,
                    sandbox_env,
                    encoding="utf-8",
                    # ``locale.getencoding()`` (3.11+, repo floor is 3.12)
                    # deliberately ignores Python UTF-8 mode and returns the code
                    # page the child's CRT actually used — ``getpreferredencoding``
                    # would report ``"utf-8"`` on hosts running under
                    # ``PYTHONUTF8=1``, silently making this fallback a no-op.
                    fallback_encoding=locale.getencoding(),
                )
            elif self._is_cmd_shell(shell):
                # cmd builtins use the console output page, which can differ
                # from ANSI (e.g. cp437 vs cp1252) or be UTF-8 after chcp 65001.
                # Native children can choose their own encoding; configure
                # those tools explicitly when it differs from the console.
                # Keep the encoding=None default's Python text-mode contract
                # unchanged and override it only for this shell.
                stdout, stderr, returncode, timed_out = self._run_windows_command(
                    args,
                    timeout,
                    sandbox_env,
                    encoding=self._get_cmd_output_encoding(),
                    cwd=cwd,
                )
            else:
                stdout, stderr, returncode, timed_out = self._run_windows_command(args, timeout, sandbox_env)
        else:
            args = [shell, "-c", resolved_command]
            stdout, stderr, returncode, timed_out = self._run_posix_command(args, timeout, sandbox_env)

        output = stdout
        if stderr:
            output += f"\nStd Error:\n{stderr}" if output else stderr
        if timed_out:
            notice = self._format_timeout_notice(timeout)
            output += f"\n{notice}" if output else notice
            # A timeout is a failed execution: mark it authoritatively (the
            # coreutils ``timeout`` convention) so exit-status evidence
            # consumers cannot read partial output as success.
            output += "\nExit Code: 124"
        elif returncode != 0:
            output += f"\nExit Code: {returncode}"

        final_output = output if output else "(no output)"
        # Reverse resolve local paths back to container paths in output
        return CommandOutput(self._reverse_resolve_paths_in_output(final_output), 124 if timed_out else returncode)

    @staticmethod
    def _run_windows_command(
        args: list[str] | str,
        timeout: float,
        env: dict[str, str] | None = None,
        *,
        encoding: str | None = None,
        fallback_encoding: str | None = None,
        cwd: str | None = None,
    ) -> tuple[str, str, int, bool]:
        """Run with bounded capture, a process-tree timeout, and locale decoding unless overridden."""
        timed_out = False
        stdout_read_fd, stdout_write_fd = os.pipe()
        stderr_read_fd, stderr_write_fd = os.pipe()
        process = None
        try:
            process = subprocess.Popen(
                args,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=stdout_write_fd,
                stderr=stderr_write_fd,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                env=env,
                cwd=cwd,
            )
        except BaseException:
            # Include interruptions during and after Popen; the read ends have
            # no drain-thread owner yet. The finally block owns the write ends.
            for fd in (stdout_read_fd, stderr_read_fd):
                try:
                    os.close(fd)
                except OSError:
                    # Preserve the original startup failure; fd cleanup is best-effort.
                    pass
            if process is not None:
                # Cleanup must not replace the startup error, even on another
                # interruption. Reap independently if killing the child fails.
                with suppress(BaseException):
                    process.kill()
                with suppress(BaseException):
                    process.wait(timeout=10)
            raise
        finally:
            # A single owner prevents a second close from hitting a recycled fd.
            for fd in (stdout_write_fd, stderr_write_fd):
                try:
                    os.close(fd)
                except OSError:
                    # Closing is best-effort; preserve the command's result or startup error.
                    pass

        if encoding is None:
            encoding = locale.getpreferredencoding(False)
        stdout_capture, stdout_thread = LocalSandbox._start_pipe_drain(
            stdout_read_fd,
            "deerflow-bash-stdout-drain",
            encoding=encoding,
            fallback_encoding=fallback_encoding,
            normalize_newlines=True,
        )
        stderr_capture, stderr_thread = LocalSandbox._start_pipe_drain(
            stderr_read_fd,
            "deerflow-bash-stderr-drain",
            encoding=encoding,
            fallback_encoding=fallback_encoding,
            normalize_newlines=True,
        )

        try:
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                LocalSandbox._terminate_windows_process_tree(process)
                # The kill can interrupt the child mid-write, leaving a partial
                # multi-byte sequence at the capture end; authorize the trim
                # retry so the valid prefix survives the strict decode.
                stdout_capture.mark_split_tail()
                stderr_capture.mark_split_tail()
            returncode = process.returncode if process.returncode is not None else 0
        finally:
            join_timeout = 10 if timed_out else _PIPE_DRAIN_JOIN_TIMEOUT_SECONDS
            for thread in (stdout_thread, stderr_thread):
                thread.join(timeout=join_timeout)
                if thread.is_alive():
                    logger.debug("Subprocess output drain thread still active after command returned")

        return stdout_capture.read(), stderr_capture.read(), returncode, timed_out

    @staticmethod
    def _terminate_windows_process_tree(process: subprocess.Popen) -> None:
        """Terminate a Windows shell and all descendants, then reap it."""
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        taskkill = ntpath.join(system_root, "System32", "taskkill.exe")
        try:
            result = subprocess.run(
                [taskkill, "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if result.returncode != 0 and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    logger.debug("Windows process %s exited before fallback kill", process.pid)
        except (OSError, subprocess.TimeoutExpired):
            logger.debug("Failed to terminate Windows process tree for pid %s", process.pid, exc_info=True)
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    logger.debug("Windows process %s exited before fallback kill", process.pid)

        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("Process tree for pid %s did not exit after taskkill", process.pid)

    @staticmethod
    def _run_posix_command(
        args: list[str],
        timeout: float,
        env: dict[str, str] | None = None,
    ) -> tuple[str, str, int, bool]:
        """Run a command on POSIX with bounded pipe capture.

        ``subprocess.communicate()`` cannot be used here: a backgrounded
        long-lived process (``server &``) inherits stdout/stderr and keeps the
        pipes open, so ``communicate()`` would block until timeout even though
        the foreground shell already returned. Instead, daemon drain threads
        keep the pipes flowing while retaining only bounded output in memory.
        This lets the call return as soon as the foreground shell exits without
        handing backgrounded processes anonymous temp files that can grow
        invisibly. ``stdin`` is taken from ``/dev/null`` so commands that read
        stdin get immediate EOF, and ``start_new_session`` puts the command in
        its own process group so a genuinely blocking foreground command can be
        killed in full (children included) when it times out.

        ``env`` is forwarded to :class:`subprocess.Popen`; ``None`` means
        inherit the current process environment (the common case).

        Returns ``(stdout, stderr, returncode, timed_out)``.
        """
        scope = current_command_scope()
        if scope is not None:
            scope.check()
            env = {**(os.environ if env is None else env), COMMAND_OWNER_ENV: scope.token}
        timed_out = False
        stdout_read_fd, stdout_write_fd = os.pipe()
        stderr_read_fd, stderr_write_fd = os.pipe()
        process = None
        try:
            with scope.lock if scope is not None else nullcontext():
                if scope is not None:
                    scope.check()
                process = subprocess.Popen(
                    args,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_write_fd,
                    stderr=stderr_write_fd,
                    start_new_session=True,
                    env=env,
                )
                if scope is not None:
                    scope.processes.append(process)
            # With start_new_session=True, the new process is also the
            # process-group leader, so its PID is the stable group identifier.
            process_group_id = process.pid
        except BaseException:
            # Include interruptions during and after Popen; the read ends have
            # no drain-thread owner yet. The finally block owns the write ends.
            for fd in (stdout_read_fd, stderr_read_fd):
                try:
                    os.close(fd)
                except OSError:
                    # Preserve the original startup failure; fd cleanup is best-effort.
                    pass
            if process is not None:
                # Cleanup must not replace the startup error, even on another
                # interruption. Reap independently if killing the child fails.
                with suppress(BaseException):
                    process.kill()
                with suppress(BaseException):
                    process.wait(timeout=10)
            raise
        finally:
            # A single owner prevents a second close from hitting a recycled fd.
            for fd in (stdout_write_fd, stderr_write_fd):
                try:
                    os.close(fd)
                except OSError:
                    # Closing is best-effort; preserve the command's result or startup error.
                    pass

        stdout_capture, stdout_thread = LocalSandbox._start_pipe_drain(stdout_read_fd, "deerflow-bash-stdout-drain")
        stderr_capture, stderr_thread = LocalSandbox._start_pipe_drain(stderr_read_fd, "deerflow-bash-stderr-drain")
        try:
            try:
                if scope is None:
                    process.wait(timeout=timeout)
                else:
                    deadline = time.monotonic() + timeout
                    while process.poll() is None:
                        if scope.cancelled.is_set():
                            LocalSandbox._terminate_process_group(process, process_group_id)
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(args, timeout)
                        with suppress(subprocess.TimeoutExpired):
                            process.wait(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                timed_out = True
                LocalSandbox._terminate_process_group(process, process_group_id)
            returncode = process.returncode if process.returncode is not None else 0
        finally:
            join_timeout = 10 if timed_out or not LocalSandbox._process_group_exists(process_group_id) else _PIPE_DRAIN_JOIN_TIMEOUT_SECONDS
            for thread in (stdout_thread, stderr_thread):
                thread.join(timeout=join_timeout)
                if thread.is_alive():
                    logger.debug("Subprocess output drain thread still active after command returned")

        stdout = stdout_capture.read()
        stderr = stderr_capture.read()
        return stdout, stderr, returncode, timed_out

    @staticmethod
    def _terminate_process_group(process: subprocess.Popen, process_group_id: int) -> None:
        """Kill the command's whole process group, then reap it.

        Falls back to killing just the direct child if the group is already
        gone (e.g. the command exited between the timeout and this call).
        """
        try:
            os.killpg(process_group_id, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            # The process group is already gone (the command exited in the race
            # between the timeout and this call); fall back to killing just the
            # direct child.
            try:
                process.kill()
            except OSError:
                # Direct child already reaped too — nothing left to kill.
                logger.debug("Process %s already exited before fallback kill", process.pid)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("Process group for pid %s did not exit after SIGKILL", process.pid)

    @staticmethod
    def _join_container_path(base: str, relative: str) -> str:
        base = base.rstrip("/")
        relative = relative.strip("/")
        if not base:
            return f"/{relative}" if relative else "/"
        if not relative:
            return base
        return f"{base}/{relative}"

    def _nested_mounts_under(self, container_path: str) -> list[tuple[str, PathMapping]]:
        """Return topmost mappings strictly below ``container_path``.

        A more specific mapping shadows the same virtual subtree in its parent
        mount. Only the closest mounted ancestors are returned; deeper nested
        mounts are discovered when that ancestor is walked in turn.
        """
        base = container_path.rstrip("/") or "/"
        candidates: list[tuple[str, PathMapping]] = []
        seen: set[str] = set()
        for mapping in self.path_mappings:
            mapping_path = mapping.container_path.rstrip("/") or "/"
            if mapping_path == base:
                continue
            if base == "/":
                if not mapping_path.startswith("/"):
                    continue
                relative = mapping_path.lstrip("/")
            else:
                if not mapping_path.startswith(base + "/"):
                    continue
                relative = mapping_path[len(base) + 1 :]
            if not relative or relative in seen:
                continue
            seen.add(relative)
            candidates.append((relative, mapping))
        return [(relative, mapping) for relative, mapping in candidates if not any(other != relative and relative.startswith(other + "/") for other, _ in candidates)]

    def _nested_search_mounts(self, container_path: str) -> list[tuple[str, PathMapping]]:
        nested = self._nested_mounts_under(container_path)
        for _, mapping in nested:
            root = Path(self._resolved_local_paths[mapping])
            try:
                if not stat.S_ISDIR(root.stat().st_mode):
                    raise NotADirectoryError(mapping.container_path)
            except OSError:
                logger.warning("Could not search nested mount %s", mapping.container_path, exc_info=True)
                raise
        return nested

    def _list_mapped_tree(self, container_path: str, resolved_path: str | Path, max_depth: int, *, user_data: bool) -> list[str]:
        container_path = container_path.rstrip("/") or "/"
        nested = self._nested_mounts_under(container_path)
        exclude_prefixes = tuple(relative for relative, _ in nested)
        entries = list_dir(str(resolved_path), max_depth, user_data=user_data, exclude_prefixes=exclude_prefixes)
        result: list[str] = []
        for entry in entries:
            is_dir = entry.endswith(("/", "\\"))
            reversed_entry = self._reverse_resolve_path(entry.rstrip("/\\")) if is_dir else self._reverse_resolve_path(entry)
            result.append(f"{reversed_entry}/" if is_dir and not reversed_entry.endswith("/") else reversed_entry)
        for relative, mapping in nested:
            depth = relative.count("/") + 1
            if depth > max_depth:
                continue
            mount_root = Path(self._resolved_local_paths[mapping])
            if not os.path.isdir(mount_root):
                continue
            virtual_dir = self._join_container_path(container_path, relative)
            result.append(f"{virtual_dir}/")
            if max_depth > depth:
                result.extend(
                    self._list_mapped_tree(
                        mapping.container_path,
                        mount_root,
                        max_depth - depth,
                        user_data=user_data,
                    )
                )
        return result

    def list_dir(self, path: str, max_depth=2) -> list[str]:
        user_data = self._is_user_data_path(path)
        if self._find_path_mapping(path) is not None:
            try:
                result = self._list_mapped_tree(path, self._resolve_path(path), max_depth, user_data=user_data)
            except OSError as e:
                if e.filename is None:
                    raise
                filename = self._reverse_resolve_path(os.fsdecode(e.filename))
                filename2 = self._reverse_resolve_path(os.fsdecode(e.filename2)) if e.filename2 is not None else None
                raise type(e)(e.errno, e.strerror, filename, getattr(e, "winerror", None), filename2) from None
            return sorted(result)

        resolved_path = self._resolve_path(path)
        container_path = path.rstrip("/")
        virtual_children: list[PathMapping] = []
        for mapping in self.path_mappings:
            if not mapping.container_path.startswith(container_path + "/"):
                continue
            child_rel = mapping.container_path[len(container_path) + 1 :]
            if "/" in child_rel:
                continue
            try:
                if os.path.isdir(self._resolved_local_paths[mapping]):
                    virtual_children.append(mapping)
            except OSError:
                pass

        try:
            entries = list_dir(resolved_path, max_depth, user_data=user_data)
        except FileNotFoundError:
            # The requested path may exist only in the container, as the
            # parent of mounted sub-directories (e.g. /mnt/skills with only
            # per-category mounts and no aggregate root mapping). Continue
            # with virtual children only when the resolved host path is
            # missing. An existing file is not a directory and must still
            # raise, as must a path without direct virtual children.
            if not virtual_children or os.path.exists(resolved_path):
                raise
            entries = []
        except OSError as e:
            if e.filename is None:
                raise
            # Keep custom-mount host paths out of public listing errors.
            filename = self._reverse_resolve_path(os.fsdecode(e.filename))
            filename2 = self._reverse_resolve_path(os.fsdecode(e.filename2)) if e.filename2 is not None else None
            raise type(e)(e.errno, e.strerror, filename, getattr(e, "winerror", None), filename2) from None
        # Reverse resolve local paths back to container paths and preserve
        # list_dir's trailing "/" marker for directories.
        result: list[str] = []
        for entry in entries:
            is_dir = entry.endswith(("/", "\\"))
            reversed_entry = self._reverse_resolve_path(entry.rstrip("/\\")) if is_dir else self._reverse_resolve_path(entry)
            result.append(f"{reversed_entry}/" if is_dir and not reversed_entry.endswith("/") else reversed_entry)

        # Virtual sub-directory overlay: when a container path like /mnt/skills
        # has child mappings (public, custom, legacy) whose local_path targets
        # are outside the resolved host directory (symlinks or bind-mount style),
        # the ``list_dir`` utility skips them for security. We patch those
        # missing virtual children back in so the agent can discover them via
        # ``ls /mnt/skills``.
        existing_dirs = {e.rstrip("/") for e in result if e.endswith("/")}
        for mapping in virtual_children:
            # Compare the mapping's full container path -- not the bare child
            # name -- against existing_dirs, which holds full paths (e.g.
            # "/mnt/user-data/workspace"). Comparing the bare name here would
            # never match, so an already-listed mount (the common case: real
            # nested workspace/uploads/outputs subdirectories under
            # /mnt/user-data) would be appended a second time.
            if mapping.container_path.rstrip("/") not in existing_dirs:
                result.append(f"{mapping.container_path}/")

        return sorted(result)

    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        resolved_path = self._resolve_path(path)
        should_slice = start_line is not None or end_line is not None
        limit = DEFAULT_DOWNLOAD_LIMIT

        def check_size(size: int) -> None:
            if size > limit:
                raise OSError(
                    errno.EFBIG,
                    f"File is larger than {limit // (1024 * 1024)} MB; read part of it with bash (head, tail or sed -n)",
                    path,
                )

        try:
            # Reject oversized files before reading and cap reads in case the
            # file grows. The read-before-write gate relies on EFBIG here.
            check_size(os.path.getsize(resolved_path))
            with open(resolved_path, "rb", opener=_open_regular_file) as f:
                if should_slice:
                    start = max(start_line or 1, 1)
                    prefix = bytearray()
                    bytes_read = 0
                    line_number = 1
                    # Binary readline splits only at LF. Count the bytes in
                    # skipped lines and cap even an unterminated line.
                    while end_line is None or line_number <= end_line:
                        line = f.readline(limit - bytes_read + 1)
                        if not line:
                            break
                        prefix += line
                        bytes_read += len(line)
                        check_size(bytes_read)
                        line_number += 1
                    # A short slice may end before the bytes appended by a writer.
                    check_size(os.fstat(f.fileno()).st_size)
                    # Verify the revision on the descriptor that produced the
                    # prefix and restore within the bytes already read: reopening
                    # the path could hash a different revision with no byte
                    # limit (review P2).
                    restored_prefix = self._restore_agent_written_bytes(bytes(prefix), resolved_path, self._descriptor_identity(f))
                    # Split on LF to keep readline's line semantics, then select
                    # and decode as before.
                    raw_lines = restored_prefix.split(b"\n")
                    lines = [piece + b"\n" for piece in raw_lines[:-1]]
                    if raw_lines[-1]:
                        lines.append(raw_lines[-1])
                    selected = [line.decode("utf-8").rstrip("\r\n") for line in lines]
                    content = "\n".join(selected[start - 1 : end_line])
                else:
                    data = f.read(limit + 1)
                    check_size(len(data))
                    # Full reads preserve stored line endings for str_replace.
                    restored = self._restore_agent_written_bytes(data, resolved_path, self._descriptor_identity(f))
                    content = restored.decode("utf-8")
            return content
        except OSError as e:
            # Re-raise with the original path for clearer error messages, hiding internal resolved paths
            raise type(e)(e.errno, e.strerror, path) from None

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        max_download_size = download_limit(max_bytes, DEFAULT_DOWNLOAD_LIMIT)
        normalised = path.replace("\\", "/")
        stripped_path = normalised.lstrip("/")
        allowed_prefix = VIRTUAL_PATH_PREFIX.lstrip("/")
        if stripped_path != allowed_prefix and not stripped_path.startswith(f"{allowed_prefix}/"):
            logger.error("Refused download outside allowed directory: path=%s, allowed_prefix=%s", path, VIRTUAL_PATH_PREFIX)
            raise PermissionError(errno.EACCES, f"Access denied: path must be under '{VIRTUAL_PATH_PREFIX}'", path)

        resolved_path = self._resolve_path(path)
        try:
            file_size = os.path.getsize(resolved_path)
            if file_size > max_download_size:
                raise OSError(errno.EFBIG, f"File exceeds maximum download size of {max_download_size} bytes", path)
            with open(resolved_path, "rb", opener=_open_regular_file) as f:
                # Verify the revision on the descriptor that produces ``data``:
                # reopening the path could hash a different revision (review P2).
                file_identity = self._descriptor_identity(f)
                data = f.read(max_download_size + 1)
            if len(data) > max_download_size:
                raise OSError(errno.EFBIG, f"File exceeds maximum download size of {max_download_size} bytes", path)
            # Mirror read_file for agent-written files: restore the virtual
            # paths the agent originally wrote inside the byte ranges this
            # sandbox translated, instead of leaking host paths in the
            # downloaded bytes (issue #8259). Non-agent files, verbatim
            # documents, and bytes outside the translated ranges pass through
            # untouched.
            restored = self._restore_agent_written_bytes(data, resolved_path, file_identity)
            # A short host path can stand in for a longer virtual path, so the
            # caller's byte ceiling applies to the bytes actually returned.
            if len(restored) > max_download_size:
                raise OSError(errno.EFBIG, f"File exceeds maximum download size of {max_download_size} bytes", path)
            return restored
        except OSError as e:
            # Re-raise with the original path for clearer error messages, hiding internal resolved paths
            raise type(e)(e.errno, e.strerror, path) from None

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        resolved = self._resolve_path_with_mapping(path)
        resolved_path = resolved.path
        if self._is_resolved_path_read_only(resolved):
            raise OSError(errno.EROFS, "Read-only file system", path)
        try:
            dir_path = os.path.dirname(resolved_path)
            if dir_path:
                os.makedirs(dir_path, exist_ok=True)
            # Resolve container paths in content to local paths, but only for
            # executable content: a script needs host-resolvable paths when
            # bash runs it, while a document's bytes must survive the write.
            translate_paths = _content_path_translation_applies(path, content, append=append, resolved_path=resolved_path)
            resolved_content = self._resolve_paths_in_content(content) if translate_paths else content
            encoded_content = resolved_content.encode("utf-8")
            track_write = translate_paths
            if append:
                with open(resolved_path, "a", encoding="utf-8", newline="") as f:
                    # The append lands at the end of the file; the offset turns it
                    # into a recorded byte range for read_file/download_file.
                    # FIFO and device destinations have no addressable offset and
                    # can never be read back through this sandbox, so they stay
                    # untracked (``tell`` also raises on them).
                    track_write = track_write and stat.S_ISREG(os.fstat(f.fileno()).st_mode)
                    range_offset = f.tell() if track_write else 0
                    f.write(resolved_content)
            elif sys.platform in {"darwin", "linux"}:
                _publish_file_revision(resolved_path, resolved_content)
                range_offset = 0
            else:
                # Keep in-place writes and ACLs, but encode before opening truncates the file.
                with open(resolved_path, "wb") as f:
                    track_write = track_write and stat.S_ISREG(os.fstat(f.fileno()).st_mode)
                    f.write(encoded_content)
                range_offset = 0
            # Record the translated byte range and its fingerprint so reads restore
            # only the bytes this sandbox rewrote. An append keeps the previously
            # recorded ranges, so its content verification survives alongside the
            # new one (review P2). Verbatim writes (documents, data, configs) are
            # not tracked at all, so their literal bytes are never rewritten on
            # the way back (review P2).
            if track_write:
                previous = self._agent_written_paths.get(resolved_path)
                ranges = previous.ranges if append and previous is not None else ()
                ranges = ranges + (_TranslatedRange(range_offset, range_offset + len(encoded_content), hashlib.sha256(encoded_content).digest()),)
                self._remember_agent_written_revision(resolved_path, ranges)
            else:
                self._agent_written_paths.pop(resolved_path, None)
        except OSError as e:
            # Re-raise with the original path for clearer error messages, hiding internal resolved paths
            raise type(e)(e.errno, e.strerror, path) from None

    def _virtual_search_mounts(self, path: str) -> list[tuple[str, Path]] | None:
        """Search only mounted children of an unmapped virtual parent.

        Default skills have four category mounts, not an aggregate host root.
        Never substitute an incidental host directory for that virtual view.
        Mapped roots (including policy-scoped skill views) keep their normal walk.
        """
        if self._find_path_mapping(path) is not None:
            return None
        prefix = path.rstrip("/") + "/"
        mounts = None
        for mapping in self.path_mappings:
            if not mapping.container_path.startswith(prefix):
                continue
            child = mapping.container_path[len(prefix) :]
            if not child or "/" in child:
                continue
            if mounts is None:
                mounts = []
            # Explicit mounts stay visible; ignore rules apply within each mount.
            root = Path(self._resolved_local_paths[mapping])
            # A broken mount is an error, not permission to walk the host parent.
            try:
                if not stat.S_ISDIR(root.stat().st_mode):
                    raise NotADirectoryError(mapping.container_path)
            except OSError:
                logger.warning("Could not search virtual mount %s", mapping.container_path, exc_info=True)
                raise
            mounts.append((child, root))
        if mounts is not None:
            # As with list_dir, an existing host file is not a virtual directory.
            try:
                mode = Path(path).stat().st_mode
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISDIR(mode):
                    raise NotADirectoryError(path)
        return mounts

    def _glob_mapped_tree(
        self,
        container_path: str,
        pattern: str,
        *,
        include_dirs: bool,
        max_results: int,
        user_data: bool,
        relative_prefix: str,
    ) -> tuple[list[str], bool]:
        container_path = container_path.rstrip("/") or "/"
        nested = self._nested_search_mounts(container_path)
        exclude_prefixes = tuple(relative for relative, _ in nested)
        lookahead = max_results + 1
        matches, _ = find_glob_matches(
            Path(self._resolve_path(container_path)),
            pattern,
            include_dirs=include_dirs,
            max_results=lookahead,
            relative_prefix=relative_prefix,
            user_data=user_data,
            exclude_prefixes=exclude_prefixes,
        )
        results = [self._reverse_resolve_path(match) for match in matches]
        if len(results) >= lookahead:
            return results[:max_results], True
        for relative, mapping in nested:
            nested_prefix = f"{relative_prefix}/{relative}" if relative_prefix else relative
            if include_dirs and path_matches(pattern, nested_prefix):
                results.append(self._join_container_path(container_path, relative))
                if len(results) >= lookahead:
                    return results[:max_results], True
            remaining = max_results - len(results)
            nested_matches, nested_truncated = self._glob_mapped_tree(
                mapping.container_path,
                pattern,
                include_dirs=include_dirs,
                max_results=remaining,
                user_data=user_data,
                relative_prefix=nested_prefix,
            )
            results.extend(nested_matches)
            if nested_truncated:
                return results, True
        return results, False

    def _grep_mapped_tree(
        self,
        container_path: str,
        pattern: str,
        *,
        glob_pattern: str | None,
        literal: bool,
        case_sensitive: bool,
        max_results: int,
        user_data: bool,
        coverage: GrepCoverage | None,
        relative_prefix: str,
    ) -> tuple[list[GrepMatch], bool]:
        container_path = container_path.rstrip("/") or "/"
        nested = self._nested_search_mounts(container_path)
        exclude_prefixes = tuple(relative for relative, _ in nested)
        lookahead = max_results + 1
        matches, _ = find_grep_matches(
            Path(self._resolve_path(container_path)),
            pattern,
            glob_pattern=glob_pattern,
            literal=literal,
            case_sensitive=case_sensitive,
            max_results=lookahead,
            relative_prefix=relative_prefix,
            user_data=user_data,
            display_line=self._grep_line_with_virtual_paths,
            coverage=coverage,
            exclude_prefixes=exclude_prefixes,
        )
        results = [
            GrepMatch(
                path=self._reverse_resolve_path(match.path),
                line_number=match.line_number,
                line=match.line,
            )
            for match in matches
        ]
        if len(results) >= lookahead:
            return results[:max_results], True
        for relative, mapping in nested:
            nested_prefix = f"{relative_prefix}/{relative}" if relative_prefix else relative
            remaining = max_results - len(results)
            nested_matches, nested_truncated = self._grep_mapped_tree(
                mapping.container_path,
                pattern,
                glob_pattern=glob_pattern,
                literal=literal,
                case_sensitive=case_sensitive,
                max_results=remaining,
                user_data=user_data,
                coverage=coverage,
                relative_prefix=nested_prefix,
            )
            results.extend(nested_matches)
            if nested_truncated:
                return results, True
        return results, False

    def glob(self, path: str, pattern: str, *, include_dirs: bool = False, max_results: int = 200) -> tuple[list[str], bool]:
        # /mnt/user-data is the user's own files: their ``*.log`` upload is
        # content, not repository noise, even if the host path sits in a checkout.
        user_data = self._is_user_data_path(path)
        try:
            mounts = self._virtual_search_mounts(path)
            if mounts is not None:
                results = []
                for child, root in mounts:
                    virtual_dir = f"{path.rstrip('/')}/{child}"
                    if include_dirs and path_matches(pattern, child):
                        results.append(virtual_dir)
                    if len(results) <= max_results:
                        # One lookahead match proves whether the combined view
                        # exceeds the cap, without collecting a cap per mount.
                        matches, _ = find_glob_matches(
                            root,
                            pattern,
                            include_dirs=include_dirs,
                            max_results=max_results - len(results) + 1,
                            relative_prefix=child,
                            user_data=user_data,
                        )
                        results.extend(f"{virtual_dir}/{Path(match).relative_to(root).as_posix()}" for match in matches)
                    if len(results) > max_results:
                        return results[:max_results], True
                return results, False
            if self._find_path_mapping(path) is not None:
                return self._glob_mapped_tree(
                    path,
                    pattern,
                    include_dirs=include_dirs,
                    max_results=max_results,
                    user_data=user_data,
                    relative_prefix="",
                )
            resolved_path = Path(self._resolve_path(path))
            matches, truncated = find_glob_matches(resolved_path, pattern, include_dirs=include_dirs, max_results=max_results, user_data=user_data)
        except OSError as e:
            if e.filename is None:
                raise
            # Keep custom-mount host paths out of public search errors.
            filename = self._reverse_resolve_path(os.fsdecode(e.filename))
            filename2 = self._reverse_resolve_path(os.fsdecode(e.filename2)) if e.filename2 is not None else None
            raise type(e)(e.errno, e.strerror, filename, getattr(e, "winerror", None), filename2) from None
        return [self._reverse_resolve_path(match) for match in matches], truncated

    def _grep_line_with_virtual_paths(self, line: str) -> str:
        """Show the mount roots in a matched line as virtual paths, spelled as stored.

        write_file stores host paths in code files. Matched lines show virtual
        paths for every file, as bash output does: the record of agent-written
        files that read_file consults does not survive a restart. The output
        scanner stops at punctuation such as ``:`` that can belong to one
        filename (``cache:old.txt``), so the tail is kept verbatim instead of
        canonicalized: following an unrelated symlink at the cut-off prefix
        (``cache -> data``) would name a different file (``data:old.txt``).
        """
        for mapping in self._mappings_by_local_specificity:
            root = self._resolved_local_paths[mapping]

            def display_path(path: str) -> str:
                return mapping.container_path + path[len(root) :].replace("\\", "/")

            line = replace_output_path_matches(line, root, display_path, separator_agnostic=True)
        return line

    def grep(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        literal: bool = False,
        case_sensitive: bool = False,
        max_results: int = 100,
        coverage: GrepCoverage | None = None,
    ) -> tuple[list[GrepMatch], bool]:
        user_data = self._is_user_data_path(path)
        try:
            mounts = self._virtual_search_mounts(path)
            if mounts is not None:
                results = []
                for child, root in mounts:
                    matches, _ = find_grep_matches(
                        root,
                        pattern,
                        glob_pattern=glob,
                        literal=literal,
                        case_sensitive=case_sensitive,
                        max_results=max_results - len(results) + 1,
                        relative_prefix=child,
                        user_data=user_data,
                        display_line=self._grep_line_with_virtual_paths,
                        coverage=coverage,
                    )
                    results.extend(GrepMatch(path=f"{path.rstrip('/')}/{child}/{Path(match.path).relative_to(root).as_posix()}", line_number=match.line_number, line=match.line) for match in matches)
                    if len(results) > max_results:
                        return results[:max_results], True
                return results, False
            if self._find_path_mapping(path) is not None:
                return self._grep_mapped_tree(
                    path,
                    pattern,
                    glob_pattern=glob,
                    literal=literal,
                    case_sensitive=case_sensitive,
                    max_results=max_results,
                    user_data=user_data,
                    coverage=coverage,
                    relative_prefix="",
                )
            resolved_path = Path(self._resolve_path(path))
            matches, truncated = find_grep_matches(
                resolved_path,
                pattern,
                glob_pattern=glob,
                literal=literal,
                case_sensitive=case_sensitive,
                max_results=max_results,
                user_data=user_data,
                display_line=self._grep_line_with_virtual_paths,
                coverage=coverage,
            )
        except OSError as e:
            if e.filename is None:
                raise
            # Keep custom-mount host paths out of public search errors.
            filename = self._reverse_resolve_path(os.fsdecode(e.filename))
            filename2 = self._reverse_resolve_path(os.fsdecode(e.filename2)) if e.filename2 is not None else None
            raise type(e)(e.errno, e.strerror, filename, getattr(e, "winerror", None), filename2) from None
        return [
            GrepMatch(
                path=self._reverse_resolve_path(match.path),
                line_number=match.line_number,
                line=match.line,
            )
            for match in matches
        ], truncated

    def update_file(self, path: str, content: bytes) -> None:
        resolved = self._resolve_path_with_mapping(path)
        resolved_path = resolved.path
        if self._is_resolved_path_read_only(resolved):
            raise OSError(errno.EROFS, "Read-only file system", path)
        try:
            dir_path = os.path.dirname(resolved_path)
            if dir_path:
                os.makedirs(dir_path, exist_ok=True)
            with open(resolved_path, "wb") as f:
                f.write(content)
        except OSError as e:
            # Re-raise with the original path for clearer error messages, hiding internal resolved paths
            raise type(e)(e.errno, e.strerror, path) from None
