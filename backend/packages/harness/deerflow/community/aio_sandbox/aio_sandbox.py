import base64
import errno
import json
import logging
import math
import os
import posixpath
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import wraps

import httpx
from agent_sandbox import Sandbox as AioSandboxClient
from agent_sandbox.core.api_error import ApiError
from pydantic import ValidationError

from deerflow.config.paths import VIRTUAL_PATH_PREFIX, join_host_path
from deerflow.sandbox.command_scope import (
    COMMAND_OWNER_ENV,
    CommandScopeCancelled,
    command_lock,
    current_command_scope,
)
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT as _MAX_DOWNLOAD_SIZE
from deerflow.sandbox.download import download_limit, read_download_stream
from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.read_file_contract import slice_file_lines
from deerflow.sandbox.recovery import SandboxFailureEvidence
from deerflow.sandbox.remote_list_dir import (
    parse_remote_find_output,
    parse_remote_list_dir_output,
    remote_list_dir_command,
)
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.search import (
    GrepMatch,
    is_user_data_path,
    normalize_sandbox_path,
    path_matches,
    should_ignore_path_under_root,
    truncate_line,
)

from .backend import sandbox_http_trust_env
from .command_cleanup import cleanup_command

logger = logging.getLogger(__name__)

_GATEWAY_UNAVAILABLE = (502, 503, 504)
_CONNECTION_FAILURES = (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout)
_ERROR_OBSERVATION_SIGNATURE = "'ErrorObservation' object has no attribute 'exit_code'"

# Env-bearing commands require the bash.exec API (POST /v1/bash/exec), which the
# all-in-one-sandbox image only ships since 1.9.x. Older images (including any
# ``latest`` tag frozen on the 1.0.0.x line) answer 404 for the whole /v1/bash/*
# namespace. That raw 404 is useless to the model (it just retries), so the
# sandbox fails fast with this operator-facing message instead (#3921).
_BASH_EXEC_UNSUPPORTED_ERROR = (
    "Error: this sandbox image does not support per-command environment injection "
    "(POST /v1/bash/exec returned 404), which is required to run skills that declare "
    "required-secrets. This is a deployment issue that retrying cannot fix: upgrade the "
    "sandbox image to all-in-one-sandbox >= 1.9.3 (set `sandbox.image` in config.yaml, "
    "e.g. pin the tag `1.11.0`) and recreate the sandbox container, then try again."
)


def _pattern_name_glob(pattern: str) -> str:
    """Return the basename of a glob pattern for a server-side ``find -name``.

    ``find -name`` tests only the basename, so it is always a superset of the
    anchored :func:`path_matches` semantics — it never drops a path the local
    walk would keep. Brace alternation (``*.{log,txt}``) is NOT expanded by
    ``find`` nor by ``path_matches``, so both agree. The client re-applies
    ``path_matches`` on every returned entry, so this coarse filter only decides
    what transfers, never what matches.
    """
    return pattern.rstrip("/").rsplit("/", 1)[-1] or pattern


@dataclass
class _ScopedShellSession:
    """An execution's command lock and optional persistent shell session."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    session_id: str | None = None
    releasing: bool = False


@dataclass
class _SessionCreationState:
    """Process-local ownership state for one server-side session plane."""

    pending: set[str] = field(default_factory=set)
    ambiguous: set[str] = field(default_factory=set)


class _CommandFailure(Exception):
    """Carry the tool result past the command lock before notifying its provider."""


class _UnknownCommandOutcome(_CommandFailure):
    """The command may have executed, but its completion cannot be confirmed."""


def _sdk_operation(method):
    @wraps(method)
    def observed(self, *args, **kwargs):
        with self._admit_operation() as admitted:
            if not admitted:
                raise SandboxRecoveryDeferredError(self.id, "this client has been retired")
            try:
                return method(self, *args, **kwargs)
            except Exception as error:
                self._report_client_failure(error)
                if isinstance(error, _CommandFailure):
                    return str(error)
                raise

    return observed


class AioSandbox(Sandbox):
    """Sandbox implementation using the agent-infra/sandbox Docker container.

    This sandbox connects to a running AIO sandbox container via HTTP API.
    Lead/direct calls retain the legacy serialized shell. Delegated executions
    receive separate server-side sessions, with commands serialized only inside
    the same execution scope, so parallel subagents cannot corrupt one another's
    shell state (see #1433 and #5128).
    """

    #: The legacy exec path reuses one persistent shell session across calls,
    #: so shell state (exports, cwd, functions) carries from one command into
    #: the next — recorded bash evidence cannot prove a clean environment.
    persistent_shell_sessions = True
    artifact_root = "/mnt/user-data"
    marks_read_failures = True

    supports_command_cancellation = True

    def __init__(
        self,
        id: str,
        base_url: str,
        home_dir: str | None = None,
        request_headers: dict[str, str] | None = None,
        default_command_timeout: float | None = None,
        lark_cli_broker: bool | None = None,
        max_bash_sessions: int = 50,
        on_failure: Callable[["AioSandbox", SandboxFailureEvidence], None] | None = None,
    ):
        """Initialize the AIO sandbox.

        Args:
            id: Unique identifier for this sandbox instance.
            base_url: URL of the sandbox API (e.g., http://localhost:8080).
            home_dir: Home directory inside the sandbox. If None, will be fetched from the sandbox.
            request_headers: Trusted control-plane headers required by a local
                relay. These are never injected into sandbox commands.
            default_command_timeout: Provider-configured command deadline used
                when a command does not provide an explicit timeout.
            lark_cli_broker: Pod-attested Lark broker mode. ``True``/``False``
                are attested states; the ``None`` default keeps an unattested
                sandbox fail-closed, so a construction site that forgets to
                thread the attested value cannot silently authorize the
                plaintext credential-mount overlay.
            on_failure: In-memory notification to the provider about this client.
            max_bash_sessions: Bash admission limit, no greater than the
                admitted runtime's AIO_BASH_MAX_SESSIONS (default 50).
        """
        super().__init__(id)
        self._on_failure = on_failure
        self._admission_lock = threading.Lock()
        self._active_operations = 0
        self._sealed_for_recovery = False
        self._teardown_reserved = False
        if type(max_bash_sessions) is not int or max_bash_sessions <= 0:
            raise ValueError("max_bash_sessions must be a positive integer")
        self._bash_slots = threading.BoundedSemaphore(max_bash_sessions)
        self.lark_cli_broker = lark_cli_broker
        if default_command_timeout is None:
            self._default_command_timeout = self._DEFAULT_HARD_TIMEOUT
        else:
            try:
                resolved_default_timeout = float(default_command_timeout)
            except (TypeError, ValueError) as exc:
                raise ValueError("default_command_timeout must be positive") from exc
            if not math.isfinite(resolved_default_timeout) or resolved_default_timeout <= 0:
                raise ValueError("default_command_timeout must be positive")
            self._default_command_timeout = resolved_default_timeout
        self._base_url = base_url
        client_kwargs = {
            "base_url": base_url,
            "timeout": 600,
        }
        if request_headers:
            client_kwargs["headers"] = dict(request_headers)
        if sandbox_http_trust_env(base_url):
            self._client = AioSandboxClient(**client_kwargs)
        else:
            direct_client = httpx.Client(timeout=600, follow_redirects=True, trust_env=False)
            self._client = AioSandboxClient(**client_kwargs, httpx_client=direct_client)
        self._home_dir = home_dir
        self._lock = threading.Lock()
        self._scope_registry_lock = threading.Lock()
        self._scoped_shell_sessions: dict[str, _ScopedShellSession] = {}
        self._recovery_session_id: str | None = None
        self._default_shell_corrupted = False
        self._closed = False
        self._default_shell_stopped = False
        self._command_cleanup_failed = False
        # Set to True after bash.exec answers 404 (image predates /v1/bash/*),
        # so later env-bearing calls fail fast instead of re-hitting HTTP (#3921).
        self._bash_exec_unsupported = False
        self._session_creation_state_lock = threading.Lock()
        self._shell_session_creation_state = _SessionCreationState()
        self._bash_session_creation_state = _SessionCreationState()
        self._shared_data_scope: str | None = None
        self._shared_mounts: tuple[tuple[str, str], ...] = ()
        self._local_mounts: tuple[tuple[str, str], ...] = ()

    def set_shared_data_scope(
        self,
        scope: str | None,
        *,
        shared_mounts: tuple[tuple[str, str], ...] = (),
        local_mounts: tuple[tuple[str, str], ...] = (),
    ) -> None:
        """Bind this client to shared thread-data and writable host-mount scopes."""
        self._shared_data_scope = scope
        self._shared_mounts = tuple(sorted(shared_mounts, key=lambda item: len(item[0]), reverse=True))
        self._local_mounts = tuple(sorted(local_mounts, key=lambda item: len(item[0]), reverse=True))

    _THREAD_DATA_MOUNT_ROOTS: tuple[str, ...] = (
        f"{VIRTUAL_PATH_PREFIX}/workspace",
        f"{VIRTUAL_PATH_PREFIX}/uploads",
        f"{VIRTUAL_PATH_PREFIX}/outputs",
    )

    @staticmethod
    def _match_mount_prefix(norm_path: str, mounts: tuple[tuple[str, str], ...]) -> tuple[str, str, str] | None:
        for container_root, host_root in mounts:
            if container_root == "/":
                return container_root, host_root, norm_path.lstrip("/")
            if norm_path == container_root:
                return container_root, host_root, ""
            if norm_path.startswith(container_root + "/"):
                return container_root, host_root, norm_path[len(container_root) + 1 :]
        return None

    def _host_path_to_container_path(self, host_path: str) -> str | None:
        normalized_host = os.path.normcase(os.path.normpath(host_path))
        best_match: tuple[int, str] | None = None
        for container_root, local_root in self._local_mounts:
            try:
                real_root = os.path.normcase(os.path.realpath(local_root))
            except (OSError, ValueError):
                real_root = os.path.normcase(os.path.normpath(local_root))
            if normalized_host == real_root:
                candidate = container_root
            elif normalized_host.startswith(real_root + os.sep):
                rel = normalized_host[len(real_root) + 1 :].replace(os.sep, "/")
                candidate = normalize_sandbox_path(posixpath.join(container_root, rel))
            else:
                continue
            if best_match is None or len(real_root) > best_match[0]:
                best_match = (len(real_root), candidate)
        return best_match[1] if best_match is not None else None

    def _canonicalize_lock_path(self, norm_path: str) -> str:
        """Resolve symlink aliases visible through Gateway-local mounts in container path space."""
        if not norm_path or not self._local_mounts:
            return norm_path
        current = norm_path
        for _ in range(40):
            matched = self._match_mount_prefix(current, self._local_mounts)
            if matched is None:
                return current
            container_root, local_root, relative = matched
            parts = [part for part in relative.split("/") if part]
            if not parts:
                return current
            try:
                cur_host = os.path.realpath(local_root)
            except (OSError, ValueError):
                return current
            followed = False
            for idx, part in enumerate(parts):
                candidate_host = os.path.join(cur_host, part)
                try:
                    is_link = os.path.islink(candidate_host)
                except OSError:
                    return current
                if not is_link:
                    cur_host = candidate_host
                    continue
                try:
                    link_target = os.readlink(candidate_host)
                except OSError:
                    return current
                remaining = parts[idx + 1 :]
                if link_target.startswith("/"):
                    next_container = normalize_sandbox_path(posixpath.join(link_target, *remaining))
                    if self._match_mount_prefix(next_container, self._local_mounts) is None:
                        mapped = self._host_path_to_container_path(os.path.join(link_target, *remaining))
                        if mapped is not None:
                            next_container = mapped
                else:
                    cur_container_dir = posixpath.join(container_root, *parts[:idx]) if idx else container_root
                    next_container = normalize_sandbox_path(posixpath.join(cur_container_dir, link_target, *remaining))
                current = next_container
                followed = True
                break
            if not followed:
                return current
        return norm_path

    def file_operation_lock_key(self, path: str) -> tuple[str, str]:
        """Share locks on mounted host paths across sandboxes sharing the same backing files.

        - Symlink aliases visible on Gateway-local mounts are canonicalized in
          container path space before selecting the lock scope so an alias and
          its backing target serialize on the same lock.
        - Writable host mounts (configured ``sandbox.mounts`` and provider-generated
          writable mounts) share ``("aio-mount", backing_path)`` across every
          container mounting that host directory.
        - Built-in per-thread ``/mnt/user-data/{workspace,uploads,outputs}``
          mounts share ``self._shared_data_scope`` across skill-scoped containers
          of one thread and take precedence over a broader ``/mnt/user-data`` mount
          (while more-specific nested custom mounts still win by longest prefix).
        - Container-private paths remain scoped to ``self.id`` so distinct
          containers never contend on unrelated files.
        """
        norm_path = normalize_sandbox_path(path) if path else path
        if norm_path:
            norm_path = self._canonicalize_lock_path(norm_path)
            matched_mount: tuple[str, str] | None = None
            mount_hit = self._match_mount_prefix(norm_path, self._shared_mounts)
            if mount_hit is not None:
                container_root, host_root, relative = mount_hit
                backing_path = join_host_path(host_root, *relative.split("/")) if relative else host_root
                if "\\" in host_root:
                    backing_path = backing_path.lower()
                matched_mount = (container_root, backing_path)

            matched_thread_root_len = 0
            if self._shared_data_scope:
                for thread_root in self._THREAD_DATA_MOUNT_ROOTS:
                    if norm_path == thread_root or norm_path.startswith(thread_root + "/"):
                        matched_thread_root_len = len(thread_root)
                        break

            if matched_mount is not None and len(matched_mount[0]) >= matched_thread_root_len:
                return ("aio-mount", matched_mount[1])
            if self._shared_data_scope and (matched_thread_root_len > 0 or is_user_data_path(norm_path)):
                return (self._shared_data_scope, norm_path)
        sandbox_id = self.id or f"instance:{id(self)}"
        return (sandbox_id, norm_path)

    @contextmanager
    def _admit_operation(self):
        # Callers can already hold a client when its provider removes it from
        # lookup. Admission and sealing must test the same counter atomically.
        with self._admission_lock:
            admitted = not (self._sealed_for_recovery or self._teardown_reserved)
            if admitted:
                self._active_operations += 1
        try:
            yield admitted
        finally:
            if admitted:
                with self._admission_lock:
                    self._active_operations -= 1

    @contextmanager
    def reserve_for_teardown(self):
        """Pause direct SDK operations while Docker teardown claims ownership and journals its target."""
        with self._admission_lock:
            granted = not self._active_operations and not self._teardown_reserved
            if granted:
                self._teardown_reserved = True
        try:
            yield granted
        finally:
            if granted:
                with self._admission_lock:
                    self._teardown_reserved = False

    def try_seal_for_recovery(self) -> bool:
        """Exclude later operations only if all previously admitted work has drained."""
        with self._admission_lock:
            if self._active_operations:
                return False
            self._sealed_for_recovery = True
            return True

    def _report_client_failure(self, error: BaseException | None) -> None:
        # A gateway or transport failure can outlive one request. Only the
        # provider can determine whether the physical container is still alive.
        if self._on_failure is None:
            return
        seen: set[int] = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            if isinstance(error, _CONNECTION_FAILURES) or (isinstance(error, ApiError) and error.status_code in _GATEWAY_UNAVAILABLE):
                try:
                    self._on_failure(self, SandboxFailureEvidence.SUSPECT)
                except Exception:
                    logger.exception("Could not report sandbox connection failure for %s", self.id)
                return
            error = error.__cause__

    @property
    def base_url(self) -> str:
        return self._base_url

    def close(self) -> None:
        with self._admit_operation() as admitted:
            self._close(cleanup_sessions=admitted)

    def close_transport(self) -> None:
        """Retire the old client without contacting a potentially replaced container."""
        with self._admission_lock:
            self._sealed_for_recovery = True
        self._close(cleanup_sessions=False)

    def _close(self, *, cleanup_sessions: bool) -> None:
        """Best-effort close of the host-side HTTP client owned by this sandbox.

        The agent_sandbox SDK is Fern-generated and exposes no ``close()`` /
        ``__exit__``, so we reach the socket-owning ``httpx.Client`` explicitly
        through its attribute chain::

            Sandbox._client_wrapper        -> SyncClientWrapper
                .httpx_client              -> Fern HttpClient (a wrapper, NOT httpx.Client)
                    .httpx_client          -> httpx.Client     <- the real socket owner

        Closing it releases pooled sockets so long-running provider lifecycles
        do not accumulate unreclaimed host-side resources (#2872).

        Resolution is most-specific-first with graceful degradation: if a future
        SDK adds a top-level ``Sandbox.close()`` it is picked up automatically
        without changing this code. Idempotent, thread-safe, and non-fatal:
        failures during teardown are logged and swallowed so provider/backend
        cleanup is never blocked.
        """
        # Close admission for scoped commands before draining their sessions.
        # Keep entries registered while draining so concurrent release still
        # joins their locks and cancellation reaches the admitted command owner.
        # Later calls fail without creating an orphaned registry entry.
        with self._scope_registry_lock:
            if self._closed:
                return
            self._closed = True
            scoped_sessions = list(self._scoped_shell_sessions.items())
        for scope_id, scoped in scoped_sessions:
            with scoped.lock:
                if cleanup_sessions and scoped.session_id is not None and self._client is not None:
                    self._cleanup_session_best_effort(
                        self._client,
                        scoped.session_id,
                        context=f"execution scope {scope_id}",
                        request_options=self._bounded_cleanup_request_options(),
                    )
                    scoped.session_id = None
                with self._scope_registry_lock:
                    if self._scoped_shell_sessions.get(scope_id) is scoped:
                        self._command_scopes.release(scope_id)
                        self._scoped_shell_sessions.pop(scope_id)

        with self._lock:
            if cleanup_sessions and self._recovery_session_id is not None and self._client is not None:
                self._cleanup_session_best_effort(
                    self._client,
                    self._recovery_session_id,
                    context="default recovery session",
                    request_options=self._bounded_cleanup_request_options(),
                )
                self._recovery_session_id = None
            client = self._client
            if cleanup_sessions and client is not None:
                shell_tombstones, bash_tombstones = self._ambiguous_session_creation_snapshot()
                for session_id in shell_tombstones:
                    self._cleanup_session_best_effort(
                        client,
                        session_id,
                        context="ambiguous shell session creation during close",
                        request_options=self._bounded_cleanup_request_options(),
                    )
                for session_id in bash_tombstones:
                    self._cleanup_bash_session_best_effort(
                        client,
                        session_id,
                    )
            # Drop the reference under the lock for use-after-close safety: any
            # later command on this instance fails loudly instead of reusing a
            # half-closed client.
            self._client = None

        if client is None:
            return

        # Walk from the real httpx.Client up to the top-level client, picking the
        # first object that actually exposes close().
        wrapper = getattr(client, "_client_wrapper", None)
        fern_http = getattr(wrapper, "httpx_client", None)
        real_httpx = getattr(fern_http, "httpx_client", None)
        target = next(
            (c for c in (real_httpx, fern_http, client) if c is not None and hasattr(c, "close")),
            None,
        )
        if target is None:
            logger.debug("AioSandbox %s: no closable client found, nothing to release", self.id)
            return

        try:
            target.close()
        except Exception as e:
            logger.warning(f"Error closing AioSandbox client for {self.id}: {e}")

    @staticmethod
    def _cleanup_session_best_effort(
        client,
        session_id: str,
        *,
        context: str,
        request_options: dict[str, int] | None = None,
    ) -> None:
        try:
            client.shell.cleanup_session(
                session_id,
                **({"request_options": request_options} if request_options is not None else {}),
            )
        except Exception as cleanup_error:
            logger.warning(
                "Failed to release shell session %s (%s): %s",
                session_id,
                context,
                cleanup_error,
            )

    @staticmethod
    def _format_shell_result(result) -> tuple[str, int | None, str | None]:
        data = result.data if result else None
        output = data.output if data else ""
        exit_code = getattr(data, "exit_code", None) if data else None
        status = getattr(data, "status", None) if data else None
        return output, exit_code, status

    @staticmethod
    def _is_missing_shell_session_error(error: ApiError) -> bool:
        body = error.body
        if error.status_code != 404 or not isinstance(body, dict):
            return False
        message = body.get("message")
        if not isinstance(message, str):
            return False
        normalized = message.strip().casefold()
        return normalized in {
            "session not found",
            "shell session not found",
        } or normalized.startswith(("session not found:", "shell session not found:"))

    def _cleanup_bash_session_best_effort(self, client, session_id: str, *, may_be_running: bool = False) -> None:
        try:
            result = client.bash.close_session(
                session_id,
                request_options=self._bounded_cleanup_request_options(),
            )
            if getattr(result, "success", None) is False:
                raise RuntimeError("AIO did not confirm bash session closure")
        except Exception as cleanup_error:
            if may_be_running:
                self._command_cleanup_failed = True
            logger.warning(
                "Failed to release transient bash session %s: %s",
                session_id,
                cleanup_error,
            )

    @staticmethod
    def _is_definite_session_creation_failure(error: Exception) -> bool:
        if isinstance(error, httpx.ConnectError):
            return True
        if isinstance(error, ApiError):
            return 400 <= error.status_code < 500
        return False

    def _session_creation_state(self, plane: str) -> _SessionCreationState:
        if plane == "shell":
            return self._shell_session_creation_state
        if plane == "bash":
            return self._bash_session_creation_state
        raise ValueError(f"unknown session creation plane: {plane}")

    def _begin_session_creation(self, plane: str, session_id: str) -> None:
        with self._session_creation_state_lock:
            state = self._session_creation_state(plane)
            if state.ambiguous:
                raise RuntimeError(f"AIO {plane} session creation is quarantined after an earlier ambiguous create outcome; recycle the sandbox before creating another session")
            state.pending.add(session_id)

    def _resolve_session_creation(self, plane: str, session_id: str) -> None:
        with self._session_creation_state_lock:
            self._session_creation_state(plane).pending.discard(session_id)

    def _mark_session_creation_ambiguous(
        self,
        plane: str,
        session_id: str,
    ) -> None:
        with self._session_creation_state_lock:
            state = self._session_creation_state(plane)
            state.pending.discard(session_id)
            state.ambiguous.add(session_id)

    def _ambiguous_session_creation_snapshot(
        self,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        with self._session_creation_state_lock:
            return (
                tuple(self._shell_session_creation_state.ambiguous),
                tuple(self._bash_session_creation_state.ambiguous),
            )

    @property
    def has_pending_session_creates(self) -> bool:
        """Whether a shell/bash create still needs its outcome reconciled."""
        with self._session_creation_state_lock:
            return bool(self._shell_session_creation_state.pending or self._bash_session_creation_state.pending)

    @property
    def requires_container_recycle(self) -> bool:
        with self._session_creation_state_lock:
            shell = self._shell_session_creation_state
            bash = self._bash_session_creation_state
            # The implicit shell cannot be cleaned up by a known session id.
            # Its fence must outlive this client, including release/reclaim.
            # Pending creations are transient in-flight requests, not uncertain
            # outcomes: an unresolved create becomes an ambiguous tombstone
            # before its execution lease ends. Fencing on pending let a
            # concurrent acquire recycle a healthy container that another run
            # was actively using.
            return bool(self._default_shell_corrupted or getattr(self, "_command_cleanup_failed", False) or shell.ambiguous or bash.ambiguous)

    def _create_shell_session(self, client) -> str:
        session_id = str(uuid.uuid4())
        self._begin_session_creation("shell", session_id)

        try:
            client.shell.create_session(
                id=session_id,
                request_options=self._session_create_request_options(),
            )
        except Exception as error:
            if self._is_definite_session_creation_failure(error):
                self._resolve_session_creation("shell", session_id)
                raise

            self._mark_session_creation_ambiguous("shell", session_id)

            # Best effort only. A successful cleanup does NOT clear the tombstone:
            # the original create may still commit after this cleanup returns.
            self._cleanup_session_best_effort(
                client,
                session_id,
                context="ambiguous shell session creation",
                request_options=self._bounded_cleanup_request_options(),
            )
            raise RuntimeError("AIO shell session creation outcome is unknown; the sandbox is quarantined for recycle") from error

        self._resolve_session_creation("shell", session_id)
        return session_id

    def _create_bash_session(self, client) -> str:
        session_id = str(uuid.uuid4())
        self._begin_session_creation("bash", session_id)

        try:
            client.bash.create_session(
                session_id=session_id,
                request_options=self._session_create_request_options(),
            )
        except Exception as error:
            if self._is_definite_session_creation_failure(error):
                self._resolve_session_creation("bash", session_id)
                raise

            self._mark_session_creation_ambiguous("bash", session_id)

            # Same rule as shell: compensation is bounded but cannot prove that
            # the original create will not commit later.
            self._cleanup_bash_session_best_effort(
                client,
                session_id,
            )
            raise RuntimeError("AIO bash session creation outcome is unknown; the sandbox is quarantined for recycle") from error

        self._resolve_session_creation("bash", session_id)
        return session_id

    def _ensure_default_shell_session_id(self, client) -> str | None:
        """Return the session id that may safely receive default-shell work.

        A healthy implicit shell is represented by ``None``. Once that generation
        is fenced, all later shell-backed operations must target an explicit
        recovery session instead of re-entering the implicit shell.

        Caller must hold ``self._lock``.
        """
        if (self._default_shell_corrupted or self._default_shell_stopped) and self._recovery_session_id is None:
            self._recovery_session_id = self._create_shell_session(client)
            self._default_shell_stopped = False
        return self._recovery_session_id

    def _submit_command(self, endpoint, **kwargs):
        # This catch surrounds the execution POST only. Failure to connect while
        # polling an already accepted command has a different outcome.
        try:
            response = endpoint(**kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            raise _CommandFailure("Error: Could not connect to the sandbox; command was not submitted.") from error
        except (ApiError, ValidationError) as error:
            # Fern wraps JSON decode failures in ApiError with the response status.
            if isinstance(error, ApiError) and error.status_code not in range(200, 300):
                raise
            self._command_cleanup_failed = True
            raise _UnknownCommandOutcome("Error: Sandbox returned an invalid command receipt; command outcome is unknown and was not retried.") from error
        if getattr(response, "success", None) is False or getattr(response, "data", None) is None:
            self._command_cleanup_failed = True
            raise _UnknownCommandOutcome("Error: Sandbox did not return a command receipt; command outcome is unknown and was not retried.")
        return response

    def _exec_shell(
        self,
        client,
        command: str,
        *,
        session_id: str | None,
        timeout: float,
    ) -> tuple[str, int | None, str | None]:
        kwargs = {
            # /v1/shell is a persistent PTY. Keep its command and terminal stdin
            # intact; the broker shim already treats a TTY as non-payload input.
            "command": command,
            "no_change_timeout": self._effective_no_change_timeout(timeout),
            "hard_timeout": timeout,
            "request_options": self._command_request_options(timeout),
        }
        if session_id is not None:
            kwargs["id"] = session_id
        scope = current_command_scope(self)
        if scope is not None:
            return self._exec_owned_shell(
                client,
                command,
                session_id=session_id,
                timeout=timeout,
                kwargs=kwargs,
                scope=scope,
            )
        return self._format_shell_result(self._submit_command(client.shell.exec_command, **kwargs))

    def _exec_owned_shell(self, client, command, *, session_id, timeout, kwargs, scope):
        scope.check()
        # Keep the original command at top level; legacy AIO rejects a
        # newline prefix. The last matching console entry belongs to this call.
        prepared = f"export {COMMAND_OWNER_ENV}={scope.token}; {command}"
        started = time.monotonic()
        result = self._submit_command(
            client.shell.exec_command,
            **{
                **kwargs,
                "command": prepared,
                "async_mode": True,
                "request_options": self._bounded_cleanup_request_options(),
            },
        )
        try:
            return self._wait_owned_shell(client, result, prepared, session_id, timeout, scope, started)
        except (ApiError, ValidationError) as error:
            self._command_cleanup_failed = True
            raise _UnknownCommandOutcome("Error: Sandbox command status unavailable after submission; command outcome is unknown and was not retried.") from error

    def _wait_owned_shell(self, client, result, prepared, session_id, timeout, scope, started):
        data = result.data if result else None
        active_id = getattr(data, "session_id", None) or session_id
        if not active_id:
            self._command_cleanup_failed = True
            raise _UnknownCommandOutcome("Error: AIO did not return the command session identity; command outcome is unknown and was not retried.")
        while True:
            if scope.cancelled.is_set():
                self._stop_owned_processes(scope)
                raise CommandScopeCancelled("Sandbox execution was cancelled")
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                client.shell.kill_process(id=active_id, request_options=self._bounded_cleanup_request_options())
                if session_id is None or self._recovery_session_id == active_id:
                    self._recovery_session_id = None
                    self._default_shell_stopped = True
                return "", 124, "hard_timeout"
            wait = client.shell.wait_for_process(id=active_id, seconds=1, max_wait_seconds=1, request_options=self._bounded_cleanup_request_options())
            status = getattr(getattr(wait, "data", None), "status", None)
            if scope.cancelled.is_set():
                continue
            if status == "running":
                continue
            view = client.shell.view(id=active_id, request_options=self._bounded_cleanup_request_options())
            data = view.data if view else None
            if data is None:
                self._command_cleanup_failed = True
                raise _UnknownCommandOutcome("Error: AIO command result is unavailable; command outcome is unknown and was not retried.")
            output = next((entry.output or "" for entry in reversed(data.console or []) if entry.command == prepared), None)
            if output is None:
                self._command_cleanup_failed = True
                raise _UnknownCommandOutcome("Error: AIO did not return this command's console record; command outcome is unknown and was not retried.")
            return (
                output,
                getattr(data, "exit_code", None),
                getattr(data, "status", status),
            )

    def cancel_command_scope(self, scope_id: str) -> None:
        with self._admit_operation() as admitted:
            scope = self._command_scopes.find(scope_id)
            if scope is None:
                return
            self.request_command_cancel(scope_id)
            if admitted:
                self._stop_owned_processes(scope)

    def _stop_owned_processes(self, scope) -> None:
        with scope.lock:
            if scope.cleaned.is_set():
                return
            self._cleanup_owned_processes(scope)

    def _cleanup_owned_processes(self, scope) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("Sandbox client closed before command cleanup")
        session_id = None
        try:
            session_id = self._create_shell_session(client)
            client.shell.exec_command(command=cleanup_command(scope.token), id=session_id, async_mode=True, request_options=self._bounded_cleanup_request_options())
            deadline = time.monotonic() + 5
            while True:
                result = client.shell.view(id=session_id, request_options=self._bounded_cleanup_request_options())
                output, code, status = self._format_shell_result(result)
                if status != "running" and output:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Sandbox process cleanup did not return a result")
                time.sleep(0.1)
            receipt = json.loads(output)
            if code not in (0, None) or status not in (None, "completed") or receipt.get("remaining") != 0:
                raise RuntimeError("Owned sandbox processes did not stop")
            scope.cleaned.set()
        except Exception:
            self._command_cleanup_failed = True
            raise
        finally:
            if session_id is not None:
                self._cleanup_session_best_effort(client, session_id, context="cancelled execution cleanup", request_options=self._bounded_cleanup_request_options())

    def _rotate_and_retry_shell(
        self,
        client,
        command: str,
        *,
        context: str,
        timeout: float,
    ) -> tuple[str, int | None, str | None, str | None]:
        cleanup_options = self._bounded_cleanup_request_options()
        replacement_id = self._create_shell_session(client)
        try:
            output, exit_code, status = self._exec_shell(
                client,
                command,
                session_id=replacement_id,
                timeout=timeout,
            )
        except BaseException:
            self._cleanup_session_best_effort(
                client,
                replacement_id,
                context=f"abandoned replacement for {context}",
                request_options=cleanup_options,
            )
            raise
        if self._is_session_invalidating_shell_status(status):
            if status == "terminated":
                cleanup_context = f"terminated replacement for {context}"
            elif status == "no_change_timeout":
                cleanup_context = f"ambiguous replacement for {context}"
            else:
                cleanup_context = f"unexpected replacement status for {context}"
            self._cleanup_session_best_effort(
                client,
                replacement_id,
                context=cleanup_context,
                request_options=cleanup_options,
            )
            return output, exit_code, status, None
        if status in (None, "completed") and self._ambiguous_shell_output(output, exit_code):
            self._cleanup_session_best_effort(
                client,
                replacement_id,
                context=f"failed replacement for {context}",
                request_options=cleanup_options,
            )
            return output, exit_code, status, None
        return output, exit_code, status, replacement_id

    @_sdk_operation
    def execute_command_in_scope(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        *,
        scope_id: str | None = None,
    ) -> str:
        """Serialize commands within a subagent scope, independently of others.

        Commands within a scope remain serialized, while independent subagents
        use distinct server-side sessions and can execute concurrently. Secret-
        bearing commands keep the per-call fresh ``bash.exec`` session semantics.
        """
        if scope_id is None:
            return self.execute_command(command, env=env, timeout=timeout)
        _validate_extra_env(env)

        try:
            with self._scope_registry_lock:
                if self._closed:
                    raise RuntimeError("sandbox client is closed")
                scoped = self._scoped_shell_sessions.setdefault(
                    scope_id,
                    _ScopedShellSession(),
                )
                if scoped.releasing:
                    raise RuntimeError("sandbox command scope is no longer active")
            with (
                command_lock(scoped.lock, current_command_scope(self)),
                command_lock(self._bash_slots, current_command_scope(self)) if env else nullcontext(),
            ):
                # Registration and command execution are separated by the
                # per-scope wait.  Revalidate identity after that wait so a
                # release/close which removed this exact scope is a hard
                # lifecycle fence: queued callers cannot resurrect a session
                # on an orphaned registry entry.
                with self._scope_registry_lock:
                    if self._closed or scoped.releasing or self._scoped_shell_sessions.get(scope_id) is not scoped:
                        raise RuntimeError("sandbox command scope is no longer active")
                client = self._client
                if client is None:
                    raise RuntimeError("sandbox client is closed")
                if env:
                    # This registry entry also makes close()/scope release drain
                    # fresh bash work. Keep per-call env sessions independent of
                    # the shared implicit shell and of other execution scopes.
                    return self._execute_with_env(command, env, self._effective_command_timeout(timeout), scope_lock_held=True)
                if scoped.session_id is None:
                    scoped.session_id = self._create_shell_session(client)
                try:
                    effective_timeout = self._effective_command_timeout(timeout)
                    output, exit_code, status = self._exec_shell(
                        client,
                        command,
                        session_id=scoped.session_id,
                        timeout=effective_timeout,
                    )
                except (httpx.TransportError, ApiError, _UnknownCommandOutcome) as exc:
                    if not isinstance(exc, ApiError) or exc.status_code in _GATEWAY_UNAVAILABLE:
                        session_id = scoped.session_id
                        scoped.session_id = None
                        if session_id is not None:
                            self._cleanup_session_best_effort(
                                client,
                                session_id,
                                context="execution scope after transport failure",
                                request_options=self._bounded_cleanup_request_options(),
                            )
                        if isinstance(exc, _UnknownCommandOutcome):
                            raise
                        raise _CommandFailure(self._transport_failure_error(exc, effective_timeout)) from exc
                    if not self._is_missing_shell_session_error(exc):
                        raise
                    logger.warning("Execution-scoped sandbox shell session is missing; recreating it once")
                    scoped.session_id = None
                    try:
                        output, exit_code, status, scoped.session_id = self._rotate_and_retry_shell(
                            client,
                            command,
                            context="execution scope after missing session",
                            timeout=effective_timeout,
                        )
                    except httpx.TransportError as exc:
                        raise _CommandFailure(self._transport_failure_error(exc, effective_timeout)) from exc
                if self._is_session_invalidating_shell_status(status):
                    session_id = scoped.session_id
                    scoped.session_id = None
                    if session_id is not None:
                        if status == "terminated":
                            cleanup_context = "execution scope after terminal session loss"
                        elif status == "no_change_timeout":
                            cleanup_context = "execution scope after ambiguous no-change timeout"
                        else:
                            cleanup_context = "execution scope after unexpected status"
                        self._cleanup_session_best_effort(
                            client,
                            session_id,
                            context=cleanup_context,
                            request_options=self._bounded_cleanup_request_options(),
                        )
                if status in (None, "completed") and self._ambiguous_shell_output(output, exit_code):
                    if scoped.session_id is not None:
                        failed_id, scoped.session_id = scoped.session_id, None
                        self._cleanup_session_best_effort(client, failed_id, context="ambiguous execution scope", request_options=self._bounded_cleanup_request_options())
                    return self._unknown_output(output)
                return self._render_shell_output(
                    output,
                    exit_code,
                    status=status,
                    timeout=effective_timeout,
                )
        except _CommandFailure:
            raise
        except Exception as e:
            logger.error(f"Failed to execute command in sandbox: {e}")
            raise _CommandFailure(self._command_api_error(e)) from e

    def release_command_scope(self, scope_id: str) -> None:
        """Fence new commands, drain in-flight work, then release the session.

        Waiting for the scope lock has no separate deadline. An active command
        can hold it for its remaining command timeout (600s by default), plus
        session creation, transport/recovery and cleanup time. Callers holding
        a thread-key serializer must account for this in their release budget.
        Returning early would require retaining ownership until work is drained.
        """
        with self._admit_operation() as admitted:
            if not admitted:
                with self._scope_registry_lock:
                    self._scoped_shell_sessions.pop(scope_id, None)
                self._command_scopes.release(scope_id)
                return
            self._release_open_command_scope(scope_id)

    def _release_open_command_scope(self, scope_id: str) -> None:
        with self._scope_registry_lock:
            scoped = self._scoped_shell_sessions.get(scope_id)
            if scoped is None:
                self._command_scopes.release(scope_id)
                return
            # Keep draining entries visible to close(), while fencing new
            # and already-queued commands before waiting on their lock.
            scoped.releasing = True
        try:
            with scoped.lock:
                if scoped.session_id is None or self._client is None:
                    return
                self._cleanup_session_best_effort(
                    self._client,
                    scoped.session_id,
                    context=f"execution scope {scope_id}",
                    request_options=self._bounded_cleanup_request_options(),
                )
                scoped.session_id = None
        finally:
            with self._scope_registry_lock:
                if self._scoped_shell_sessions.get(scope_id) is scoped:
                    # Keep cancellation routed to the original owner until
                    # execution and cleanup drain. Only this entry may retire it.
                    self._command_scopes.release(scope_id)
                    self._scoped_shell_sessions.pop(scope_id)

    @staticmethod
    def _format_timeout_duration(timeout: float) -> str:
        return f"{timeout:g}"

    @classmethod
    def _format_timeout_notice(cls, timeout: float) -> str:
        return f"Command timed out after {cls._format_timeout_duration(timeout)} seconds and was terminated."

    @classmethod
    def _bounded_cleanup_request_options(cls) -> dict[str, int]:
        return {
            "timeout_in_seconds": cls._CLEANUP_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

    @classmethod
    def _session_create_request_options(cls) -> dict[str, int]:
        return {
            "timeout_in_seconds": cls._SESSION_CREATE_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

    @classmethod
    def _transport_timeout_error(cls, timeout: float) -> str:
        request_timeout = cls._command_request_options(timeout)["timeout_in_seconds"]
        return f"Error: Sandbox command response timed out after {request_timeout} seconds; command outcome is unknown and the command was not retried."

    @classmethod
    def _transport_failure_error(cls, error: httpx.TransportError | ApiError, timeout: float) -> str:
        if isinstance(error, ApiError):
            return cls._command_api_error(error)
        if isinstance(error, httpx.TimeoutException):
            return cls._transport_timeout_error(timeout)
        return "Error: Sandbox command transport failed; command outcome is unknown and the command was not retried."

    @staticmethod
    def _command_api_error(error: Exception) -> str:
        if isinstance(error, ApiError) and error.status_code in _GATEWAY_UNAVAILABLE:
            return f"Error: Sandbox gateway returned HTTP {error.status_code}; command outcome is unknown and was not retried."
        return f"Error: {error}"

    @staticmethod
    def _is_unexpected_shell_status(status: str | None) -> bool:
        return status not in (None, "completed", "hard_timeout", "no_change_timeout", "terminated")

    @classmethod
    def _is_session_invalidating_shell_status(cls, status: str | None) -> bool:
        return status in ("terminated", "no_change_timeout") or cls._is_unexpected_shell_status(status)

    @classmethod
    def _unexpected_status_notice(cls, status: str) -> str:
        return f"Error: Sandbox command returned an unexpected status '{status}'; command outcome is unknown and the command was not retried."

    @classmethod
    def _render_shell_output(
        cls,
        output: str,
        exit_code: int | None,
        *,
        status: str | None,
        timeout: float,
    ) -> str:
        if status == "hard_timeout":
            notice = cls._format_timeout_notice(timeout)
            output = f"{output}\n{notice}" if output else notice
            return f"{output}\nExit Code: 124"

        if status == "no_change_timeout":
            effective_no_change_timeout = cls._effective_no_change_timeout(timeout)
            notice = f"Command produced no output change for {effective_no_change_timeout} seconds; it may still be running. Command outcome is unknown and was not retried."
            return f"{output}\n{notice}" if output else notice

        if status == "terminated":
            notice = "Command was terminated because its shell session ended."
            return f"{output}\n{notice}" if output else notice

        if cls._is_unexpected_shell_status(status):
            notice = cls._unexpected_status_notice(status)
            return f"{output}\n{notice}" if output else notice

        if exit_code not in (0, None):
            output = f"{output}\nExit Code: {exit_code}" if output else f"Command exited with code {exit_code}"
        return output if output else "(no output)"

    @property
    @_sdk_operation
    def home_dir(self) -> str:
        """Get the home directory inside the sandbox."""
        if self._home_dir is None:
            context = self._client.sandbox.get_context()
            self._home_dir = context.home_dir
        return self._home_dir

    # Default no_change_timeout base idle guard for exec_command (seconds).
    # The per-command effective value is max(600, ceil(T + 5)); at the default
    # T=600, the value sent to the sandbox is therefore 605, not 600.
    _DEFAULT_NO_CHANGE_TIMEOUT = 600

    # Fallback command hard timeout for both the legacy shell path and
    # env-bearing commands routed through bash.exec when no provider default is set.
    # The bash.exec API exposes no idle/no-change timeout (unlike
    # shell.exec_command's ``no_change_timeout`` on the legacy path), so
    # env-bearing commands are bounded by total elapsed wall-clock time, not
    # time-since-last-output. Kept at the same numeric value as the legacy idle
    # budget so the two paths broadly agree on how long a single command may
    # run; a future SDK that exposes an idle timeout on bash.exec should switch
    # this call site to it.
    _DEFAULT_HARD_TIMEOUT = 600.0
    _REQUEST_TIMEOUT_GRACE_SECONDS = 5.0
    _CLEANUP_REQUEST_TIMEOUT_SECONDS = 5
    _SESSION_CREATE_REQUEST_TIMEOUT_SECONDS = 5

    # Directory-operation deadline for ``list_dir`` (#5644). ``list_dir`` is an
    # independent operation, not a shell command: it must not inherit
    # ``bash_command_timeout`` (600s default), or a wedged ``find`` holds
    # ``self._lock`` for the full SDK budget. 60s is far above a real
    # ``max_depth=2`` traversal and far below the SDK's 600s, and stays a
    # private constant rather than new operator config.
    _LIST_DIR_TIMEOUT_SECONDS = 60.0

    def _effective_command_timeout(self, timeout: float | None) -> float:
        return timeout if timeout is not None else (getattr(self, "_default_command_timeout", None) or self._DEFAULT_HARD_TIMEOUT)

    @classmethod
    def _effective_no_change_timeout(cls, timeout: float) -> int:
        return max(
            cls._DEFAULT_NO_CHANGE_TIMEOUT,
            math.ceil(timeout + cls._REQUEST_TIMEOUT_GRACE_SECONDS),
        )

    @classmethod
    def _command_request_options(cls, timeout: float) -> dict[str, int]:
        return {
            "timeout_in_seconds": max(
                1,
                math.ceil(timeout + cls._REQUEST_TIMEOUT_GRACE_SECONDS),
            ),
            "max_retries": 0,
        }

    @_sdk_operation
    def execute_command(
        self,
        command: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Execute a shell command in the sandbox.

        Uses a lock to serialize unscoped requests. The AIO sandbox container's
        implicit persistent shell corrupts when hit with concurrent
        ``exec_command`` calls (returning ``ErrorObservation`` instead of real
        output). If corruption is detected despite the lock (e.g. multiple
        processes sharing a sandbox), the replacement session is promoted for
        subsequent calls rather than returning to the corrupted implicit one.

        Args:
            command: The command to execute.
            env: Optional per-call environment variables (request-scoped secrets,
                issue #3861). When provided, the command runs via the ``bash.exec``
                API (which supports per-command env) on a fresh explicitly released
                session, so the secrets are scoped to this single command and never
                persist; secret values travel in the structured ``env`` field, never
                in the command string. When ``None``, the legacy persistent-shell
                path still uses the provider-wide command timeout via
                ``hard_timeout``, bounded request options, and returned-status
                interpretation.
            timeout: Optional per-call command timeout. The legacy shell path
                enforces it server-side and gives the request a small additional
                response-path grace period.

        Returns:
            The output of the command.
        """
        # Validate ``env`` keys before forwarding them to the ``bash.exec`` API.
        # The public ``Sandbox.execute_command`` contract accepts arbitrary dict
        # keys; enforcing the POSIX env-var name rule keeps the contract
        # consistent with the local and e2b sandboxes and catches unsafe keys
        # early. ``_validate_extra_env`` is a no-op when ``env`` is None or empty.
        _validate_extra_env(env)
        effective_timeout = self._effective_command_timeout(timeout)
        if env:
            return self._execute_with_env(command, env, effective_timeout)
        with command_lock(self._lock, current_command_scope(self)):
            try:
                client = self._client
                if getattr(self, "_closed", False) or client is None:
                    raise RuntimeError("sandbox client is closed")
                session_id = self._ensure_default_shell_session_id(client)
                try:
                    output, exit_code, status = self._exec_shell(
                        client,
                        command,
                        session_id=session_id,
                        timeout=effective_timeout,
                    )
                except (httpx.TransportError, ApiError, _UnknownCommandOutcome) as exc:
                    if not isinstance(exc, ApiError) or exc.status_code in _GATEWAY_UNAVAILABLE:
                        session_id = self._recovery_session_id
                        self._recovery_session_id = None
                        self._default_shell_corrupted = True
                        if session_id is not None:
                            self._cleanup_session_best_effort(
                                client,
                                session_id,
                                context="default shell after transport failure",
                                request_options=self._bounded_cleanup_request_options(),
                            )
                        if isinstance(exc, _UnknownCommandOutcome):
                            raise
                        raise _CommandFailure(self._transport_failure_error(exc, effective_timeout)) from exc
                    if not self._is_missing_shell_session_error(exc):
                        raise
                    logger.warning("Default sandbox shell session is missing; recreating it once")
                    self._default_shell_corrupted = True
                    self._recovery_session_id = None
                    try:
                        output, exit_code, status, self._recovery_session_id = self._rotate_and_retry_shell(
                            client,
                            command,
                            context="default shell after missing session",
                            timeout=effective_timeout,
                        )
                    except httpx.TransportError as exc:
                        raise _CommandFailure(self._transport_failure_error(exc, effective_timeout)) from exc

                if status in (None, "completed") and self._ambiguous_shell_output(output, exit_code):
                    self._default_shell_corrupted = True
                    if self._recovery_session_id is not None:
                        failed_id, self._recovery_session_id = (
                            self._recovery_session_id,
                            None,
                        )
                        self._cleanup_session_best_effort(
                            client,
                            failed_id,
                            context="ambiguous default shell",
                            request_options=self._bounded_cleanup_request_options(),
                        )
                    return self._unknown_output(output)

                if self._is_session_invalidating_shell_status(status):
                    session_id = self._recovery_session_id
                    self._recovery_session_id = None
                    self._default_shell_corrupted = True
                    if session_id is not None:
                        if status == "terminated":
                            cleanup_context = "default shell after terminal session loss"
                        elif status == "no_change_timeout":
                            cleanup_context = "default shell after ambiguous no-change timeout"
                        else:
                            cleanup_context = "default shell after unexpected status"
                        self._cleanup_session_best_effort(
                            client,
                            session_id,
                            context=cleanup_context,
                            request_options=self._bounded_cleanup_request_options(),
                        )

                return self._render_shell_output(
                    output,
                    exit_code,
                    status=status,
                    timeout=effective_timeout,
                )
            except _CommandFailure:
                raise
            except Exception as e:
                logger.error(f"Failed to execute command in sandbox: {e}")
                raise _CommandFailure(self._command_api_error(e)) from e

    def _execute_with_env(
        self,
        command: str,
        env: dict[str, str],
        timeout: float,
        *,
        scope_lock_held: bool = False,
    ) -> str:
        """Execute a command with per-call environment variables injected.

        The persistent-shell ``shell.exec_command`` API has no env parameter, so
        injected commands use the ``bash.exec`` API which accepts per-command env.
        If ``scope_lock_held`` is True, the caller must hold the registered
        per-scope execution lock through this call, including recovery retries;
        see ``_run_bash_exec`` for the drain contract.
        Each call creates an explicit transient session and closes it after the
        command, so injected request-scoped secrets are scoped to this command,
        never persist across calls, and do not consume the server's session
        capacity after completion. Secret values travel in the structured
        ``env`` field, never in the command string.

        Trade-off of the fresh-session choice: consecutive env-bearing bash calls
        within the same skill do not share session state (cwd, sourced venv,
        exported variables). This mirrors the LocalSandbox model (each call is a
        fresh subprocess) and is intentional — a shared session_id would let
        request-scoped secrets ride the session env into later commands, which the
        SDK does not contractually forbid. Skills that need setup must fold it into
        a single command (e.g. ``cd /mnt/user-data/workspace && source .venv/bin/activate && python run.py``).

        An ambiguous result from a submitted command is returned to its caller.

        Images older than all-in-one-sandbox 1.9.x have no ``/v1/bash/*`` routes;
        there is no fallback on the legacy shell path that would keep the secret
        values out of the command string, so the only safe behaviour is to fail
        fast with an actionable error (#3921).
        """
        if self._bash_exec_unsupported:
            return _BASH_EXEC_UNSUPPORTED_ERROR
        output, _ = self._run_bash_exec(command, env, timeout, scope_lock_held=scope_lock_held)
        return output

    @staticmethod
    def _ambiguous_shell_output(output: str, exit_code: int | None) -> bool:
        return exit_code is None and bool(output) and output.strip() == _ERROR_OBSERVATION_SIGNATURE

    @staticmethod
    def _unknown_output(output: str) -> str:
        return f"{output}\nError: Sandbox command outcome is unknown and was not retried."

    def _render_bash_output(self, stdout, stderr, exit_code, status, timeout) -> tuple[str, str | None]:
        output = stdout
        if stderr:
            output += f"\nStd Error:\n{stderr}" if output else stderr

        if status in (None, "completed") and self._ambiguous_shell_output(output, exit_code):
            return self._unknown_output(output), status

        if status == "timed_out":
            notice = self._format_timeout_notice(timeout)
            output = f"{output}\n{notice}" if output else notice
            return f"{output}\nExit Code: 124", status

        if status == "killed":
            notice = "Command was killed before completion."
            output = f"{output}\n{notice}" if output else notice
            return output, status

        if status == "running":
            notice = "Error: Sandbox command returned a non-terminal running status; command outcome is unknown and was not retried."
            output = f"{output}\n{notice}" if output else notice
            return output, status

        if status not in (None, "completed"):
            notice = self._unexpected_status_notice(status)
            output = f"{output}\n{notice}" if output else notice
            return output, status

        if exit_code not in (0, None):
            # Mirror LocalSandbox: keep the actual shell status in the
            # output text (acceptance-checklist evidence).
            output = f"{output}\nExit Code: {exit_code}" if output else f"Command exited with code {exit_code}"
        return output if output else "(no output)", status

    def _run_owned_bash(self, command, env, timeout, scope):
        scope.check()
        session_id = self._create_bash_session(self._client)
        completed = False
        started = time.monotonic()
        submitted = False
        stdout, stderr = [], []
        try:
            prepared = f"exec < /dev/null\nexport {COMMAND_OWNER_ENV}={scope.token}\n{command}"
            response = self._submit_command(
                self._client.bash.exec,
                command=prepared,
                session_id=session_id,
                env=env,
                async_mode=True,
                hard_timeout=timeout,
                request_options=self._bounded_cleanup_request_options(),
            )
            submitted = True
            initial = response.data if response else None
            command_id = getattr(initial, "command_id", None)
            if not command_id:
                raise _UnknownCommandOutcome("AIO did not return the bash command identity")
            offset = stderr_offset = 0
            while True:
                if scope.cancelled.is_set():
                    self._stop_owned_processes(scope)
                    raise CommandScopeCancelled("Sandbox execution was cancelled")
                if time.monotonic() - started >= timeout:
                    self._client.bash.kill(session_id=session_id, signal="SIGKILL", request_options=self._bounded_cleanup_request_options())
                    return self._render_bash_output("".join(stdout), "".join(stderr), 124, "timed_out", timeout)
                response = self._client.bash.output(session_id=session_id, command_id=command_id, offset=offset, stderr_offset=stderr_offset, wait=True, wait_timeout=1, request_options=self._bounded_cleanup_request_options())
                data = response.data if response else None
                command_info = getattr(data, "command", None)
                if command_info is None:
                    raise _UnknownCommandOutcome("AIO bash command result is unavailable")
                stdout.append(data.stdout or "")
                stderr.append(data.stderr or "")
                status = command_info.status
                if scope.cancelled.is_set():
                    continue
                if status != "running":
                    completed = status in ("completed", "timed_out", "killed")
                    return self._render_bash_output("".join(stdout), "".join(stderr), command_info.exit_code, status, timeout)
                if (data.stdout and data.offset is None) or (data.stderr and data.stderr_offset is None):
                    raise _UnknownCommandOutcome("AIO bash output position is unavailable")
                # Empty polls may omit offsets; retain the last known positions.
                offset = data.offset if data.offset is not None else offset
                stderr_offset = data.stderr_offset if data.stderr_offset is not None else stderr_offset
        except (httpx.TransportError, ApiError, ValidationError, _UnknownCommandOutcome) as error:
            if not submitted:
                raise
            self._command_cleanup_failed = True
            partial = "\n".join(text for text in ("".join(stdout), "".join(stderr)) if text)
            reason = str(error) if isinstance(error, _UnknownCommandOutcome) else "Sandbox command status unavailable after submission"
            notice = f"Error: {reason}; command outcome is unknown and was not retried."
            raise _UnknownCommandOutcome(f"{notice}\n{partial}" if partial else notice) from error
        finally:
            self._cleanup_bash_session_best_effort(self._client, session_id, may_be_running=not completed)

    def _run_bash_exec(
        self,
        command: str,
        env: dict[str, str],
        timeout: float,
        *,
        scope_lock_held: bool = False,
    ) -> tuple[str, str | None]:
        """Single bash.exec invocation in an explicitly released fresh session.

        ``scope_lock_held=True`` requires the caller to hold its registered
        ``_ScopedShellSession.lock`` and a Bash permit for this entire invocation. Release/close
        join that lock to drain work before detaching the client; the shared
        lock is skipped only under this precondition.
        """
        scope = current_command_scope(self)
        # Scoped callers already hold their registered execution lock, which
        # close() and release_command_scope() drain before detaching the client.
        # Unscoped calls retain the shared lock for that lifecycle guarantee.
        with (
            nullcontext() if scope_lock_held else command_lock(self._lock, scope),
            nullcontext() if scope_lock_held else command_lock(self._bash_slots, scope),
        ):
            for attempt in range(2):
                session_id: str | None = None
                completed = False
                try:
                    if scope is not None:
                        return self._run_owned_bash(command, env, timeout, scope)
                    session_id = self._create_bash_session(self._client)
                    result = self._submit_command(
                        self._client.bash.exec,
                        # /v1/bash keeps a subprocess stdin pipe open for writes.
                        # This fresh, released session is non-interactive, so close
                        # its default input before running the original script.
                        # Explicit pipes/heredocs/files still override fd0. A plain
                        # prefix keeps top-level parsing (aliases/extglob) and never
                        # appends a delimiter that a trailing backslash can consume.
                        # Do not apply exec to the persistent PTY transport above.
                        command=f"exec < /dev/null\n{command}",
                        session_id=session_id,
                        env=env,
                        hard_timeout=timeout,
                        request_options=self._command_request_options(timeout),
                    )
                    data = result.data if result else None
                    status = getattr(data, "status", None)
                    exit_code = getattr(data, "exit_code", None)
                    completed = getattr(result, "success", None) is not False and (status in ("completed", "timed_out", "killed") or (status is None and exit_code is not None))
                    return self._render_bash_output(getattr(data, "stdout", None) or "", getattr(data, "stderr", None) or "", getattr(data, "exit_code", None), getattr(data, "status", None), timeout)
                except _CommandFailure:
                    raise
                except httpx.TransportError as exc:
                    raise _CommandFailure(self._transport_failure_error(exc, timeout)) from exc
                except ApiError as e:
                    if self._is_missing_shell_session_error(e):
                        if attempt == 0:
                            logger.warning("Transient bash.exec session disappeared; retrying once")
                            continue
                        logger.error("Failed to execute command with injected env: bash.exec session disappeared after retry")
                        return "Error: bash.exec session disappeared after retry", None
                    if e.status_code == 404:
                        self._bash_exec_unsupported = True
                        logger.error("Sandbox %s does not support bash.exec (/v1/bash/exec returned 404); env-bearing commands are unavailable until the sandbox image is upgraded to all-in-one-sandbox >= 1.9.3", self.id)
                        return _BASH_EXEC_UNSUPPORTED_ERROR, None
                    logger.error(f"Failed to execute command with injected env in sandbox: {e}")
                    raise _CommandFailure(self._command_api_error(e)) from e
                except Exception as e:
                    logger.error(f"Failed to execute command with injected env in sandbox: {e}")
                    raise _CommandFailure(self._command_api_error(e)) from e
                finally:
                    if session_id is not None:
                        self._cleanup_bash_session_best_effort(self._client, session_id, may_be_running=not completed)
            return "Error: bash.exec session disappeared after retry", None

    @_sdk_operation
    def read_file(
        self,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read the content of a file in the sandbox.

        A full read returns line endings as stored. A ranged read ends lines
        only at ``"\\n"``, drops the ``"\\r"`` characters that end a line and
        joins the selected lines with ``"\\n"``, as ``LocalSandbox.read_file``
        does.

        Args:
            path: The absolute path of the file to read.
            start_line: Optional starting line number (1-indexed, inclusive).
            end_line: Optional ending line number (1-indexed, inclusive).

        Returns:
            The content of the file, or an ``Error: ...`` string.

        Raises:
            OSError: If the file is larger than the download limit.
        """
        unreadable = ReadFailureText(f"Error: file not found or unreadable: {path}")
        try:
            # /v1/file/read turns every line ending into "\n", so str_replace
            # wrote a CRLF file back as LF, and its line ranges also end at a
            # bare "\r", \f and Unicode separators. The download route returns
            # the stored bytes. No self._lock: it would make a read wait for a
            # running shell command, and a read cut off by close() still ends
            # in an error result below.
            with self._client.file.with_raw_response.download_file(path=path) as response:
                try:
                    content = read_download_stream(response.data, _MAX_DOWNLOAD_SIZE, path).decode("utf-8")
                except httpx.RemoteProtocolError as e:
                    # AIO sends headers before opening the file. A permission
                    # failure can truncate the body while the server stays up.
                    logger.warning("Sandbox read_file of %r ended early: %s", path, e)
                    return unreadable
        except ApiError as e:
            if e.status_code in (400, 404):
                # 404 is a missing file, an expected outcome because
                # ReadBeforeWrite probes every new-file write; 400 is a
                # directory. Log quietly and return a model-actionable result.
                logger.debug("Sandbox read_file of %r returned HTTP %s", path, e.status_code)
                return unreadable
            self._report_client_failure(e)
            logger.error("Failed to read file %r in sandbox: HTTP %s", path, e.status_code)
            return ReadFailureText(f"Error: failed to read {path} (HTTP {e.status_code})")
        except httpx.RemoteProtocolError as e:
            # The connection closed before a file response was received.
            self._report_client_failure(e)
            logger.warning("Sandbox read_file of %r received no response: %s", path, e)
            return unreadable
        except UnicodeDecodeError:
            logger.debug("Sandbox read_file of %r is not UTF-8 text", path)
            return unreadable
        except OSError as e:
            if e.errno == errno.EFBIG:
                # Raise instead of returning an error string: only a raised
                # error makes the read-before-write gate block writes to this
                # file. An "Error: ..." string is treated as uninspectable and
                # fails open, so a write could replace the file unread.
                raise OSError(errno.EFBIG, f"File is larger than {_MAX_DOWNLOAD_SIZE // (1024 * 1024)} MB; read part of it with bash (head, tail or sed -n)", path) from None
            logger.error(f"Failed to read file in sandbox: {e}")
            return ReadFailureText(f"Error: {e}")
        except Exception as e:
            self._report_client_failure(e)
            logger.error(f"Failed to read file in sandbox: {e}")
            return ReadFailureText(f"Error: {e}")
        if start_line is None and end_line is None:
            return content
        return slice_file_lines(content, start_line, end_line)

    @_sdk_operation
    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Download file bytes from the sandbox.

        Raises:
            PermissionError: If the path contains '..' traversal segments or is
                outside ``VIRTUAL_PATH_PREFIX``.
            OSError: If the file cannot be retrieved from the sandbox.
        """
        limit = download_limit(max_bytes, _MAX_DOWNLOAD_SIZE)
        # Reject path traversal before sending to the container API.
        # LocalSandbox gets this implicitly via _resolve_path;
        # here the path is forwarded verbatim so we must check explicitly.
        normalised = path.replace("\\", "/")
        for segment in normalised.split("/"):
            if segment == "..":
                logger.error(f"Refused download due to path traversal: {path}")
                raise PermissionError(f"Access denied: path traversal detected in '{path}'")

        stripped_path = normalised.lstrip("/")
        allowed_prefix = VIRTUAL_PATH_PREFIX.lstrip("/")
        if stripped_path != allowed_prefix and not stripped_path.startswith(f"{allowed_prefix}/"):
            logger.error("Refused download outside allowed directory: path=%s, allowed_prefix=%s", path, VIRTUAL_PATH_PREFIX)
            raise PermissionError(f"Access denied: path must be under '{VIRTUAL_PATH_PREFIX}': '{path}'")

        # Keep the lock through iteration and stream cleanup: the SDK iterator
        # opens its HTTP response lazily, and close() detaches this client under
        # the same lock before closing its pooled connections. Request-level
        # concurrency does not make a download safe against concurrent close.
        with self._lock:
            try:
                stream = self._client.file.download_file(path=path)
                return read_download_stream(stream, limit, path)
            except OSError:
                raise
            except Exception as e:
                logger.error(f"Failed to download file in sandbox: {e}")
                raise OSError(f"Failed to download file '{path}' from sandbox: {e}") from e

    @_sdk_operation
    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        """List the contents of a directory in the sandbox.

        Args:
            path: The absolute path of the directory to list.
            max_depth: The maximum depth to traverse. Default is 2.

        Returns:
            The contents of the directory.
        """
        resolved = path
        user_data = is_user_data_path(resolved)
        timeout = self._LIST_DIR_TIMEOUT_SECONDS
        with self._lock:
            client = self._client
            session_id: str | None = None
            try:
                session_id = self._ensure_default_shell_session_id(client)

                kwargs = {
                    "command": remote_list_dir_command(resolved, max_depth, user_data=user_data),
                    "no_change_timeout": self._effective_no_change_timeout(timeout),
                    "hard_timeout": timeout,
                    "request_options": self._command_request_options(timeout),
                }
                if session_id is not None:
                    kwargs["id"] = session_id

                result = client.shell.exec_command(**kwargs)
            except httpx.TransportError as exc:
                # The response never arrived, so we cannot tell whether ``find``
                # is still running on the targeted shell generation. Fence that
                # generation and replay nothing. Local recovery ownership is
                # dropped before the cleanup attempt, so a failed cleanup can
                # never leave the ambiguous session reusable.
                self._default_shell_corrupted = True
                if session_id is not None:
                    self._recovery_session_id = None
                    self._cleanup_session_best_effort(
                        client,
                        session_id,
                        context="list_dir after transport failure",
                        request_options=self._bounded_cleanup_request_options(),
                    )
                logger.error(f"Failed to list directory in sandbox: {exc}")
                reason = "request timed out" if isinstance(exc, httpx.TimeoutException) else "transport failed"
                raise OSError(f"Failed to list directory '{resolved}': {reason}; directory result is unknown") from exc
            except ApiError as exc:
                if self._is_missing_shell_session_error(exc):
                    # The server has lost this generation. Forget it without replaying
                    # the listing; the next call creates a fresh recovery session.
                    self._default_shell_corrupted = True
                    self._recovery_session_id = None
                logger.error(f"Failed to list directory in sandbox: {exc}")
                raise OSError(f"Failed to list directory '{resolved}' in sandbox: {exc}") from exc
            except Exception as e:
                logger.error(f"Failed to list directory in sandbox: {e}")
                raise OSError(f"Failed to list directory '{resolved}' in sandbox: {e}") from e

            data = result.data if result else None
            if data is None:
                raise OSError(f"Failed to list directory '{resolved}' in sandbox: empty response")

            # Only a completed listing is a listing. ``list_dir`` returns
            # ``list[str]`` or raises; it never surfaces a partial ``find`` as
            # the directory's contents.
            status = getattr(data, "status", None)
            if status == "hard_timeout":
                raise TimeoutError(f"Failed to list directory '{resolved}': find timed out after {timeout:g} seconds; directory result may be incomplete")
            if self._is_session_invalidating_shell_status(status):
                # Same contract as an ambiguous transport timeout: fence the
                # generation that actually executed this listing, dropping local
                # recovery ownership before the bounded cleanup attempt.
                self._default_shell_corrupted = True
                if session_id is not None:
                    self._recovery_session_id = None
                    self._cleanup_session_best_effort(
                        client,
                        session_id,
                        context=f"list_dir after ambiguous status {status}",
                        request_options=self._bounded_cleanup_request_options(),
                    )
                raise OSError(f"Failed to list directory '{resolved}' in sandbox: command status '{status}'; directory result is unknown")

            return parse_remote_list_dir_output(
                data.output or "",
                resolved,
                pipeline_exit_code=getattr(data, "exit_code", None),
                user_data=user_data,
            )

    @_sdk_operation
    def write_file(self, path: str, content: str, append: bool = False) -> None:
        """Write content to a file in the sandbox.

        Args:
            path: The absolute path of the file to write to.
            content: The text content to write to the file.
            append: Whether to append the content to the file.
        """
        with self._lock:
            try:
                if append:
                    self._client.file.write_file(file=path, content=content, append=True)
                else:
                    self._client.file.write_file(file=path, content=content)
            except Exception as e:
                logger.error(f"Failed to write file in sandbox: {e}")
                raise

    @_sdk_operation
    def glob(self, path: str, pattern: str, *, include_dirs: bool = False, max_results: int = 200) -> tuple[list[str], bool]:
        # The server returns canonical entry paths even when the caller spelled
        # the root with ``//`` or ``./``, so scope comparisons use the canonical
        # spelling; the request keeps the caller's path.
        root_path = normalize_sandbox_path(path) if path else "/"
        # AIO keeps DeerFlow's virtual paths, so the root itself carries the label.
        user_data = is_user_data_path(root_path)
        hard_limit = max(max_results * 4, max_results + 50)
        if include_dirs:
            # ``/v1/file/list`` has no pattern parameter and silently truncates
            # at 10,000 entries BEFORE DeerFlow's ignore rules run, so a search
            # whose match sits behind a large ignored tree (node_modules) came
            # back empty with truncated=false. The in-sandbox ``find`` applies
            # the basename coarse filter and the ignore prune during the walk,
            # so the cap only ever counts real candidates.
            return self._glob_via_find(path, root_path=root_path, pattern=pattern, user_data=user_data, include_dirs=True, max_results=max_results)

        try:
            # A pattern without "/" matches the basename at any depth
            # (``path_matches``), but the endpoint anchors its pattern at the
            # requested root, so ``*.txt`` would only return direct children.
            # Prefixing ``**/`` makes the server walk recursively; the client
            # still filters with the caller's original pattern. A bare ``**``
            # is the same recursive form spelled without a name matcher: the
            # endpoint returns nothing for it, so ask for ``**/*`` instead.
            if "/" in pattern:
                server_pattern = pattern
            elif pattern == "**":
                server_pattern = "**/*"
            else:
                server_pattern = f"**/{pattern}"
            result = self._client.file.glob_files(
                path=path,
                pattern=server_pattern,
                files_only=True,
                include_hidden=True,
                include_metadata=False,
                max_results=hard_limit,
            )
        except ApiError as error:
            if error.status_code != 404:
                raise
            # Images that predate /v1/file/glob still serve the typed listing
            # endpoint, but that listing has the same silent 10,000-entry cap
            # and no pattern parameter, so it cannot be trusted for a search.
            # Run the search inside the sandbox instead: ``find`` walks with
            # the basename coarse filter and the ignore prune, transfers only
            # candidate files, and reports truncation honestly via head+SIGPIPE.
            return self._glob_via_find(path, root_path=root_path, pattern=pattern, user_data=user_data, include_dirs=False, max_results=max_results)

        entries = result.data.files if result.data and result.data.files else []
        matches, truncated = self._glob_matches(
            entries,
            root_path=root_path,
            pattern=pattern,
            user_data=user_data,
            include_dirs=False,
            max_results=max_results,
        )
        # The server cap can truncate before the ignore filter runs, so its flag
        # is conservative evidence of an incomplete result on its own.
        return matches, truncated or bool(result.data and result.data.truncated)

    def _glob_via_find(
        self,
        path: str,
        *,
        root_path: str,
        pattern: str,
        user_data: bool,
        include_dirs: bool,
        max_results: int,
    ) -> tuple[list[str], bool]:
        """Search inside the sandbox with ``find`` and filter client-side.

        Used for the ``include_dirs`` listing and for images whose
        ``/v1/file/glob`` is absent (404). ``find`` applies the basename coarse
        filter and the ignore prune during the walk, so unrelated files and
        whole ignored trees never reach the client and never consume the cap.
        The client still re-applies :func:`path_matches` and the ignore rules,
        so the result matches the local walk exactly. Truncation is detected by
        asking ``head`` for one line past the candidate budget, never silently
        dropped.

        Newline-in-filename limitation: ``find -print`` is newline-delimited, so
        a file whose name contains ``\\n`` is split into fragments the client
        matcher rejects, and every fragment consumes a line of the candidate
        budget — a tree dense with such names can therefore push ordinary
        matches past the budget and report the search truncated. This is the
        same line-delimited channel that ``list_dir`` and the remote ``grep``
        use; the transport cannot carry NUL on this path (the HTTP shell strips
        it), so the limitation is shared and documented rather than patched with
        an encoding layer whose own quoting would be a new failure mode. Results
        are never silently wrong: an affected search reports ``truncated=True``.
        """
        timeout = self._LIST_DIR_TIMEOUT_SECONDS
        # The candidate budget absorbs the entries the client will reject after
        # the basename coarse filter (directories on the way to a match, names
        # the anchored pattern excludes), matching the server-side glob_files
        # hard_limit. ``head`` asks for one line past it so the parser can tell
        # an exact fit from a truncated search without relying on SIGPIPE.
        candidate_budget = max(max_results * 4, max_results + 50)
        head_lines = candidate_budget + 1
        with self._lock:
            client = self._client
            session_id: str | None = None
            try:
                session_id = self._ensure_default_shell_session_id(client)
                command = remote_list_dir_command(
                    path,
                    None,
                    limit=head_lines,
                    user_data=user_data,
                    name_glob=_pattern_name_glob(pattern),
                    files_only=not include_dirs,
                    glob=pattern,
                )
                kwargs = {
                    "command": command,
                    "no_change_timeout": self._effective_no_change_timeout(timeout),
                    "hard_timeout": timeout,
                    "request_options": self._command_request_options(timeout),
                }
                if session_id is not None:
                    kwargs["id"] = session_id
                result = client.shell.exec_command(**kwargs)
            except httpx.TransportError as exc:
                self._default_shell_corrupted = True
                if session_id is not None:
                    self._recovery_session_id = None
                    self._cleanup_session_best_effort(client, session_id, context="glob after transport failure", request_options=self._bounded_cleanup_request_options())
                logger.error(f"Failed to glob in sandbox: {exc}")
                reason = "request timed out" if isinstance(exc, httpx.TimeoutException) else "transport failed"
                raise OSError(f"Failed to glob '{path}': {reason}; result is unknown") from exc
            except ApiError as exc:
                if self._is_missing_shell_session_error(exc):
                    self._default_shell_corrupted = True
                    self._recovery_session_id = None
                logger.error(f"Failed to glob in sandbox: {exc}")
                raise OSError(f"Failed to glob '{path}' in sandbox: {exc}") from exc
            except Exception as e:
                logger.error(f"Failed to glob in sandbox: {e}")
                raise OSError(f"Failed to glob '{path}' in sandbox: {e}") from e

            data = result.data if result else None
            if data is None:
                raise OSError(f"Failed to glob '{path}' in sandbox: empty response")
            status = getattr(data, "status", None)
            if status == "hard_timeout":
                raise TimeoutError(f"Failed to glob '{path}': find timed out after {timeout:g} seconds; result may be incomplete")
            if self._is_session_invalidating_shell_status(status):
                self._default_shell_corrupted = True
                if session_id is not None:
                    self._recovery_session_id = None
                    self._cleanup_session_best_effort(client, session_id, context=f"glob after ambiguous status {status}", request_options=self._bounded_cleanup_request_options())
                raise OSError(f"Failed to glob '{path}' in sandbox: command status '{status}'; result is unknown")

            entries, find_truncated = parse_remote_find_output(
                data.output or "",
                path,
                limit=head_lines,
                pipeline_exit_code=getattr(data, "exit_code", None),
            )
        matches, match_truncated = self._glob_matches(
            entries,
            root_path=root_path,
            pattern=pattern,
            user_data=user_data,
            include_dirs=include_dirs,
            max_results=max_results,
        )
        return matches, find_truncated or match_truncated

    def _glob_matches(
        self,
        entries: list,
        *,
        root_path: str,
        pattern: str,
        user_data: bool,
        include_dirs: bool,
        max_results: int,
    ) -> tuple[list[str], bool]:
        matches: list[str] = []
        root_prefix = root_path if root_path == "/" else f"{root_path}/"
        for entry in entries:
            entry_path = entry if isinstance(entry, str) else entry.path
            if not include_dirs and getattr(entry, "is_directory", False):
                continue
            entry_key = normalize_sandbox_path(entry_path)
            if entry_key != root_path and not entry_key.startswith(root_prefix):
                continue
            if should_ignore_path_under_root(entry_key, root_path, glob=pattern, user_data=user_data):
                continue
            rel_path = entry_key[len(root_path) :].lstrip("/")
            if not rel_path:
                continue
            if path_matches(pattern, rel_path):
                matches.append(entry_path)
                # Look one match past the cap before deciding. Returning on
                # the max-th match cannot tell a listing that held exactly
                # ``max_results`` from one that held more, so an exhausted
                # listing was reported as truncated; it also returned a match
                # for ``max_results=0``. The grep path and the shared
                # ``parse_remote_search_output`` path decide the same way.
                if len(matches) > max_results:
                    return matches[:max_results], True
        return matches, False

    @_sdk_operation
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
        import re as _re

        regex_source = _re.escape(pattern) if literal else pattern
        # Validate the pattern locally so an invalid regex raises re.error
        # (caught by grep_tool's except re.error handler) rather than a
        # generic remote API error.
        _re.compile(regex_source, 0 if case_sensitive else _re.IGNORECASE)
        total_cap = max(max_results * 4, max_results + 50)
        grep_kwargs = {
            "path": path,
            "pattern": pattern,
            "case_insensitive": not case_sensitive,
            "fixed_strings": literal,
            "max_results": total_cap,
            "max_file_size": "1M",
            "recursive": True,
        }
        if glob is not None:
            # The server applies its own repository filter and never reports a
            # match it skipped, so the caller's explicit glob must reach it.
            # ``include`` matches basenames (the SDK documents the parameter
            # with ``*.py``-style examples), so pass the basename portion as a
            # coarse pre-filter; ``path_matches`` below enforces the directory
            # scope, the same split E2B uses.
            include_pattern = glob.rstrip("/").rsplit("/", 1)[-1] or glob
            grep_kwargs["include"] = [include_pattern]
        result = self._client.file.grep_files(**grep_kwargs)
        data = result.data
        provider_matches = data.matches if data and data.matches else []
        root = normalize_sandbox_path(path) if path else "/"
        root_prefix = root if root == "/" else f"{root}/"
        user_data = is_user_data_path(root)

        matches: list[GrepMatch] = []
        truncated = bool(data and data.truncated)
        for match in provider_matches:
            file_path = match.file
            file_key = normalize_sandbox_path(file_path)
            if should_ignore_path_under_root(file_key, root, glob=glob, user_data=user_data):
                continue
            if file_key == root:
                rel_path = file_key.rsplit("/", 1)[-1]
            elif file_key.startswith(root_prefix):
                rel_path = file_key[len(root_prefix) :]
            else:
                continue
            if glob is not None and not path_matches(glob, rel_path):
                continue
            matches.append(
                GrepMatch(
                    path=file_path,
                    line_number=match.line_number,
                    line=truncate_line(match.line_content),
                )
            )
            # Look one match past the cap before deciding, as ``glob`` above
            # does. Returning on the ``max_results``-th match cannot tell a
            # search that held exactly that many from one that held more, so an
            # exhausted search was reported as truncated.
            if len(matches) > max_results:
                return matches[:max_results], True

        return matches, truncated

    @_sdk_operation
    def update_file(self, path: str, content: bytes) -> None:
        """Update a file with binary content in the sandbox.

        Args:
            path: The absolute path of the file to update.
            content: The binary content to write to the file.
        """
        with self._lock:
            try:
                base64_content = base64.b64encode(content).decode("utf-8")
                self._client.file.write_file(file=path, content=base64_content, encoding="base64")
            except Exception as e:
                logger.error(f"Failed to update file in sandbox: {e}")
                raise
