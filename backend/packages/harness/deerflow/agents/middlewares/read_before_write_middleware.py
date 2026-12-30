"""Deterministic read-before-write gate for file-modifying tools (issue #3857).

The lead agent's duplicate-output failure mode (the same report section
appended five times) came from "append-only, never read back" writes. This
middleware enforces a version gate: modifying an existing file requires a
``read_file`` of the file's *current* version earlier in the conversation.

Design invariants:
- Tools stay stateless. The read mark (``sha256`` of the full file content)
  is stamped on the ``read_file`` ToolMessage's ``additional_kwargs``, so the
  gate's state lives in ``state["messages"]``.
- Summarization deleting the read result deletes the mark with it — the gate
  can never pass while the read content is gone from context.
- Writes never refresh marks: any successful write changes the file hash and
  therefore invalidates every earlier read, forcing a re-read between
  consecutive modifications.
- Gate check and tool execution are serialized per (scope, path): LangGraph
  runs the tool calls of one AIMessage concurrently, so without a critical
  section two same-turn writes could both pass on one stale mark before
  either mutation lands. The same lock covers ``read_file`` + mark stamping,
  so a mark always hashes the version the model was actually shown.
- Fail-open: if the gate itself cannot inspect the file (sandbox hiccup, or
  sandboxes like AIO that report read failures as ``"Error: ..."`` strings
  instead of raising), it lets the tool run and produce its own error. Three
  cases are deliberately blocked instead: a file over the read limit
  (``EFBIG``), a file that exists but is not valid UTF-8
  (``UnicodeDecodeError``), and a file the provider cannot read
  (``EACCES``/``EPERM``/``EIO``) have no markable text form, so the gate
  points the model at bash rather than allowing an unread replacement.
- Blocked payloads are dead weight: the call never ran, and the gate demands
  a re-read plus a fresh call, so the model re-emits the content anyway. The
  blocked ToolMessage carries ``WRITE_BLOCK_KEY`` and ``wrap_model_call``
  replaces the paired call's payload arguments (``content``, ``old_str``,
  ``new_str``, including those in ``edits``) with a short deterministic placeholder in the *model-bound
  request only*. ``state["messages"]``, tool receipts, and the run journal
  keep the original arguments, and nothing is externalized to disk: handing
  the model a file reference to content it must re-derive after reading the
  target would only invite bypassing the gate through ``bash``.
"""

import asyncio
import errno
import hashlib
import logging
import posixpath
import threading
import weakref
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, InvalidStateError
from contextlib import contextmanager
from functools import partial
from typing import Any, override

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.middlewares.tool_call_args import pair_tool_call_results, rewrite_messages_tool_call_args
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_result, stamp_exception_meta
from deerflow.config.read_before_write_config import ReadBeforeWriteConfig
from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE
from deerflow.sandbox.exceptions import SandboxAuthorizationError
from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY, READ_FILE_NO_CONTENT_RESULTS, count_file_lines
from deerflow.sandbox.read_snapshot import ReadSnapshotCapture, capture_read_snapshot
from deerflow.sandbox.tools import (
    _STR_REPLACE_VERSION_CHECK,
    elision_placeholder_error,
    read_current_file_content,
    read_result_reports_failure,
    sandbox_authorization_scope,
    sandbox_authorization_scope_async,
    str_replace_tool,
)

logger = logging.getLogger(__name__)

READ_MARK_KEY = "deerflow_read_mark"
#: Stamped on the error ToolMessage of a gate-blocked call: ``{"path", "tool"}``.
WRITE_BLOCK_KEY = "deerflow_write_block"

_READ_TOOLS = frozenset({"read_file"})
_GATED_WRITE_TOOLS = frozenset({"write_file", "str_replace"})
# Payload arguments per gated tool — the bulk of a write call. Everything else
# (path, description, flags) stays visible after a block.
_PAYLOAD_FIELDS: dict[str, tuple[str, ...]] = {
    "write_file": ("content",),
    "str_replace": ("old_str", "new_str"),
}
# Deterministic for a given payload so repeated model calls keep the same
# request prefix (prompt caching) instead of drifting.
_ELIDED_PAYLOAD_TEMPLATE = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE


_BLOCK_MESSAGE = "Error: {tool_name} blocked — {path} already exists ({line_desc}) and you have not read its current version. Any write invalidates earlier reads, so re-read before every modification. {read_hint}"
_TOO_LARGE_MESSAGE = "Error: {tool_name} blocked — {path} already exists and is too large to read, so its current version cannot be checked ({detail}). Inspect or change it with bash instead."
_UNREADABLE_MESSAGE = "Error: {tool_name} blocked — {path} already exists and is not valid UTF-8 text, so its current version cannot be read or checked. Inspect or change it with bash instead."
_UNREADABLE_IO_MESSAGE = "Error: {tool_name} blocked — {path} already exists but cannot be read ({detail}), so its current version cannot be checked. Inspect or change it with bash instead."


# Per-(scope, path) locks serializing gate check + tool execution. Same
# WeakValueDictionary pattern as sandbox/file_operation_lock.py, but a
# separate namespace: the tool-internal file lock only guards the mutation,
# while this one also spans the authorization that precedes it.
class _GateLock:
    """Cross-thread gate whose async waiters never occupy executor workers."""

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.Lock())
        self._locked = False
        self._waiters: set[Future[None]] = set()

    def acquire(self) -> bool:
        with self._condition:
            self._condition.wait_for(lambda: not self._locked)
            self._locked = True
        return True

    async def acquire_async(self) -> None:
        while True:
            with self._condition:
                if not self._locked:
                    self._locked = True
                    return
                waiter: Future[None] = Future()
                self._waiters.add(waiter)
            try:
                # Each caller owns its signal, so cancellation cannot cancel
                # another loop's waiter or leave an eventual lock acquisition.
                await asyncio.wrap_future(waiter)
            finally:
                with self._condition:
                    self._waiters.discard(waiter)

    def release(self) -> None:
        with self._condition:
            if not self._locked:
                raise RuntimeError("release unlocked gate")
            self._locked = False
            waiters = tuple(self._waiters)
            self._waiters.clear()
            self._condition.notify_all()
        # Future callbacks can schedule work on other event loops. Notify after
        # releasing the state lock, and tolerate a concurrent waiter cancellation.
        # Wake everyone: a caller cancelled before re-acquiring must not leave
        # the remaining waiters asleep on an unlocked gate.
        for waiter in waiters:
            try:
                waiter.set_result(None)
            except InvalidStateError:
                if not waiter.cancelled():
                    raise

    def locked(self) -> bool:
        with self._condition:
            return self._locked

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


_GATE_LOCKS: weakref.WeakValueDictionary[tuple[str, str], _GateLock] = weakref.WeakValueDictionary()
_GATE_LOCKS_GUARD = threading.Lock()


def _get_gate_lock(scope: str, norm_path: str) -> _GateLock:
    key = (scope, norm_path)
    with _GATE_LOCKS_GUARD:
        lock = _GATE_LOCKS.get(key)
        if lock is None:
            lock = _GateLock()
            _GATE_LOCKS[key] = lock
        return lock


def _normalize_mark_path(path: str) -> str:
    return posixpath.normpath(path)


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def _await_off_thread(task: asyncio.Task[Any]) -> Any:
    """Drain an already-dispatched worker operation before propagating cancellation."""
    first_cancel: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                if first_cancel is not None:
                    raise first_cancel
                raise
            if first_cancel is None:
                first_cancel = exc
            if not task.done():
                continue
        except BaseException:
            if first_cancel is None:
                raise
        else:
            if first_cancel is None:
                return result

        if first_cancel is not None:
            if task.done() and not task.cancelled():
                task.exception()
            raise first_cancel


async def _acquire_gate_lock(lock: _GateLock) -> None:
    """Wait without reserving the executor needed by the current gate holder."""
    await lock.acquire_async()


class ReadBeforeWriteMiddleware(AgentMiddleware):
    """Version gate: block writes to existing files not read at their current version."""

    def __init__(
        self,
        content_reader: Callable[[Any, str], str] | None = None,
        *,
        config: ReadBeforeWriteConfig | None = None,
    ) -> None:
        super().__init__()
        self._has_content_reader_override = content_reader is not None
        self._content_reader = content_reader or read_current_file_content
        self._config = config if config is not None else ReadBeforeWriteConfig()

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "config": self._config.model_dump(mode="python"),
            # Behavior changed with the fail-closed unreadable-file policy.
            "unreadable_file_policy": "block",
            "single_str_replace_version_check": "preflight" if self._has_content_reader_override else "locked_snapshot",
        }

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        name = request.tool_call.get("name")
        if name in _GATED_WRITE_TOOLS:
            path = self._requested_path(request)
            if path is None:
                return handler(request)
            try:
                with sandbox_authorization_scope(request.runtime):
                    with self._lock_for(request, path):
                        if (blocked := self._check_str_replace_placeholder(request, path)) is not None:
                            return normalize_tool_result(blocked)
                        if self._uses_locked_snapshot(request):
                            with self._locked_version_check(request, path):
                                return handler(request)
                        blocked = self._check_write_gate(request)
                        if blocked is not None:
                            # Stamp deerflow_tool_meta so ToolProgressMiddleware can classify
                            # the blocked write even though it bypasses ToolErrorHandlingMiddleware.
                            return normalize_tool_result(blocked)
                        return handler(request)
            except SandboxAuthorizationError as exc:
                return self._authorization_error_result(request, exc)
        if name in _READ_TOOLS:
            path = self._requested_path(request)
            if path is None:
                return handler(request)
            try:
                with sandbox_authorization_scope(request.runtime):
                    with self._lock_for(request, path):
                        with capture_read_snapshot(path) as capture:
                            result = handler(request)
                            self._attach_read_mark(request, result, capture=capture)
                            return result
            except SandboxAuthorizationError as exc:
                return self._authorization_error_result(request, exc)
        return handler(request)

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        name = request.tool_call.get("name")
        if name in _GATED_WRITE_TOOLS:
            path = self._requested_path(request)
            if path is None:
                return await handler(request)
            try:
                async with sandbox_authorization_scope_async(request.runtime):
                    lock = self._lock_for(request, path)
                    await _acquire_gate_lock(lock)
                    try:
                        if (blocked := self._check_str_replace_placeholder(request, path)) is not None:
                            return normalize_tool_result(blocked)
                        if self._uses_locked_snapshot(request):
                            with self._locked_version_check(request, path):
                                return await handler(request)
                        check_task = asyncio.create_task(asyncio.to_thread(self._check_write_gate, request))
                        blocked = await _await_off_thread(check_task)
                        if blocked is not None:
                            return normalize_tool_result(blocked)
                        return await handler(request)
                    finally:
                        lock.release()
            except SandboxAuthorizationError as exc:
                return self._authorization_error_result(request, exc)
        if name in _READ_TOOLS:
            path = self._requested_path(request)
            if path is None:
                return await handler(request)
            try:
                async with sandbox_authorization_scope_async(request.runtime):
                    lock = self._lock_for(request, path)
                    await _acquire_gate_lock(lock)
                    try:
                        with capture_read_snapshot(path) as capture:
                            result = await handler(request)
                            mark_task = asyncio.create_task(asyncio.to_thread(self._attach_read_mark, request, result, capture=capture))
                            await _await_off_thread(mark_task)
                            return result
                    finally:
                        lock.release()
            except SandboxAuthorizationError as exc:
                return self._authorization_error_result(request, exc)
        return await handler(request)

    @staticmethod
    def _authorization_error_result(request: ToolCallRequest, exc: SandboxAuthorizationError) -> ToolMessage:
        """Return the normal tool-level denial instead of failing open or the run."""
        tool_name = str(request.tool_call.get("name") or "unknown_tool")
        tool_call_id = str(request.tool_call.get("id") or "missing-tool-call-id")
        detail = str(exc).strip() or exc.__class__.__name__
        message = ToolMessage(
            content=f"Error: {detail}",
            tool_call_id=tool_call_id,
            name=tool_name,
            status="error",
        )
        return stamp_exception_meta(message, exc)

    # -- locking ---------------------------------------------------------

    def _lock_for(self, request: ToolCallRequest, path: str) -> _GateLock:
        return _get_gate_lock(self._lock_scope(request), _normalize_mark_path(path))

    @staticmethod
    def _lock_scope(request: ToolCallRequest) -> str:
        """Scope locks per thread (or sandbox) so unrelated agents never contend."""
        context = getattr(request.runtime, "context", None)
        if isinstance(context, dict):
            thread_id = context.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                return thread_id
        state = request.state
        if isinstance(state, dict):
            from deerflow.sandbox.overwrite import unwrap_sandbox

            sandbox_state, _ = unwrap_sandbox(state.get("sandbox"))
            if isinstance(sandbox_state, dict):
                sandbox_id = sandbox_state.get("sandbox_id")
                if isinstance(sandbox_id, str) and sandbox_id:
                    return sandbox_id
        return "global"

    # -- gate ----------------------------------------------------------

    def _uses_locked_snapshot(self, request: ToolCallRequest) -> bool:
        # An injected reader retains its preflight role for single edits.
        return request.tool is str_replace_tool and (not self._has_content_reader_override or "edits" in request.tool_call["args"])

    @contextmanager
    def _locked_version_check(self, request: ToolCallRequest, path: str) -> Iterator[None]:
        check = partial(self._check_locked_snapshot, request, path)
        token = _STR_REPLACE_VERSION_CHECK.set((request.tool_call.get("id"), path, check))
        try:
            yield
        finally:
            _STR_REPLACE_VERSION_CHECK.reset(token)

    @staticmethod
    def _str_replace_placeholder_error(args: dict[str, Any]) -> str | None:
        if "edits" in args:
            edits = args.get("edits")
            if not isinstance(edits, list):
                return None
            for index, edit in enumerate(edits, 1):
                if not isinstance(edit, dict):
                    continue
                new_str = edit.get("new_str")
                if isinstance(new_str, str) and (error := elision_placeholder_error(new_str, argument=f"str_replace edit {index} new_str")) is not None:
                    return error
            return None
        new_str = args.get("new_str")
        if isinstance(new_str, str):
            return elision_placeholder_error(new_str, argument="str_replace new_str")
        return None

    def _check_str_replace_placeholder(self, request: ToolCallRequest, path: str) -> ToolMessage | None:
        tool_call = request.tool_call
        if tool_call.get("name") != "str_replace":
            return None
        args = tool_call.get("args")
        if not isinstance(args, dict):
            return None
        if (error := self._str_replace_placeholder_error(args)) is None:
            return None
        # Stamp WRITE_BLOCK_KEY via _blocked_result so oversized arguments (e.g. old_str or
        # edits[*].old_str) on this refused call are still elided from later model requests.
        return self._blocked_result(tool_call, path, error)

    def _check_write_gate(self, request: ToolCallRequest) -> ToolMessage | None:
        tool_call = request.tool_call
        path = self._requested_path(request)
        if path is None:
            return None
        try:
            current = self._content_reader(request.runtime, path)
        except FileNotFoundError:
            # write_file creates the file; str_replace surfaces its own error.
            return None
        except SandboxAuthorizationError:
            raise
        except Exception as exc:
            if (blocked := self._unreadable_file_block(tool_call, path, exc)) is not None:
                return blocked
            logger.warning("read-before-write gate could not inspect %r; allowing the write (fail-open)", path, exc_info=True)
            return None
        if read_result_reports_failure(request.runtime, current):
            # The read reported a failure instead of content. "Missing" and
            # "unreadable" are indistinguishable here, so fail open — creation
            # proceeds and genuine failures surface from the tool itself.
            logger.debug("read-before-write gate got a failed read for %r; allowing the write (fail-open)", path)
            return None
        return self._check_current_version(request, path, current)

    def _check_locked_snapshot(self, request: ToolCallRequest, path: str, snapshot: str | OSError | UnicodeDecodeError) -> ToolMessage | None:
        if isinstance(snapshot, str):
            return self._check_current_version(request, path, snapshot)
        return self._unreadable_file_block(request.tool_call, path, snapshot)

    def _unreadable_file_block(self, tool_call: dict[str, Any], path: str, exc: Exception) -> ToolMessage | None:
        # A file that cannot be read as text cannot get a read mark. Keep the
        # same classification for the preflight and the locked snapshot.
        tool_name = str(tool_call.get("name", "write"))
        if isinstance(exc, UnicodeDecodeError):
            return self._blocked_result(tool_call, path, _UNREADABLE_MESSAGE.format(tool_name=tool_name, path=path))
        if isinstance(exc, OSError):
            detail = exc.strerror or str(exc)
            if exc.errno == errno.EFBIG:
                return self._blocked_result(tool_call, path, _TOO_LARGE_MESSAGE.format(tool_name=tool_name, path=path, detail=detail))
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EIO):
                return self._blocked_result(tool_call, path, _UNREADABLE_IO_MESSAGE.format(tool_name=tool_name, path=path, detail=detail))
        return None

    def _check_current_version(self, request: ToolCallRequest, path: str, current: str) -> ToolMessage | None:
        tool_call = request.tool_call
        tool_name = str(tool_call.get("name", "write"))
        norm_path = _normalize_mark_path(path)
        if self._latest_mark_hash(request.state, norm_path) == _content_hash(current):
            return None
        # count_file_lines matches LocalSandbox.read_file line numbering and the
        # truncation-marker formula in _truncate_read_file_output, so the number
        # reported here agrees with start_line/end_line the model can pass back.
        line_count = count_file_lines(current)
        line_desc = f"{line_count} line" if line_count == 1 else f"{line_count} lines"
        if line_count == 0:
            # Empty file: there is nothing to range-read; keep the hint simple.
            read_hint = "Call read_file on it first, check what is already there, then retry."
        else:
            start = max(1, line_count - 29)
            read_hint = f"Call read_file on it first (e.g. start_line={start}, end_line={line_count}), check what is already there, then retry."
            read_hint += " If a write remains blocked after a ranged read, call read_file without start_line or end_line, then retry."
        return self._blocked_result(tool_call, path, _BLOCK_MESSAGE.format(tool_name=tool_name, path=path, line_desc=line_desc, read_hint=read_hint))

    @staticmethod
    def _blocked_result(tool_call: dict[str, Any], path: str, content: str) -> ToolMessage:
        tool_name = str(tool_call.get("name", "write"))
        return ToolMessage(
            content=content,
            tool_call_id=str(tool_call.get("id", "")),
            name=tool_name,
            status="error",
            additional_kwargs={
                WRITE_BLOCK_KEY: {"path": _normalize_mark_path(path), "tool": tool_name},
                # Pre-stamp gate metadata so normalize_tool_result's text heuristics
                # cannot misclassify a numeric line count (e.g. 401, 403, 500) as an
                # HTTP error code.  normalize_tool_message returns early when an
                # existing TOOL_META_KEY entry is found (idempotency guard).
                TOOL_META_KEY: {
                    "status": "error",
                    "error_type": None,
                    "recoverable_by_model": True,
                    "recommended_next_action": "try_alternative",
                    "source": "tool_return",
                },
            },
        )

    @staticmethod
    def _requested_path(request: ToolCallRequest) -> str | None:
        args = request.tool_call.get("args") or {}
        if not isinstance(args, dict):
            return None
        path = args.get("path")
        return path if isinstance(path, str) and path else None

    @staticmethod
    def _latest_mark_hash(state: Any, norm_path: str) -> str | None:
        messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
        if not messages:
            return None
        for message in reversed(messages):
            if not isinstance(message, ToolMessage):
                continue
            mark = (message.additional_kwargs or {}).get(READ_MARK_KEY)
            if isinstance(mark, dict) and mark.get("path") == norm_path:
                mark_hash = mark.get("hash")
                return mark_hash if isinstance(mark_hash, str) else None
        return None

    # -- model-bound payload elision --------------------------------------

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        return handler(self._elide_blocked_payloads(request))

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        # Pure in-memory rewrite: no sandbox or file I/O, so it stays on the loop.
        return await handler(self._elide_blocked_payloads(request))

    def _elide_blocked_payloads(self, request: ModelRequest) -> ModelRequest:
        if not self._config.elide_blocked_payloads:
            return request
        messages = getattr(request, "messages", None)
        if not isinstance(messages, list):
            return request
        patched = elide_blocked_write_payloads(messages, min_chars=self._config.elide_min_chars)
        if patched is None:
            return request
        return request.override(messages=patched)

    # -- mark stamping ---------------------------------------------------

    def _attach_read_mark(self, request: ToolCallRequest, result: ToolMessage | Command, *, capture: ReadSnapshotCapture | None = None) -> None:
        path = self._requested_path(request)
        if path is None:
            return
        tool_call_id = str(request.tool_call.get("id") or "")
        message = self._extract_tool_message(result, tool_call_id=tool_call_id)
        if message is None:
            logger.debug("read-before-write mark skipped for %r: no result matching request tool_call_id %r", path, tool_call_id)
            return
        if message.status == "error":
            return
        # In-band contract errors (invalid range, start_line exceeds file length, etc.)
        # are returned with status="success" by LangChain even though the model received
        # no real file content. Stamping a hash in that case would open the write gate
        # for files the model has never actually read — the root cause of issue #6019.
        # READ_FILE_EMPTY is a successful read of an empty file or a valid range
        # containing only blank lines. Like any successful ranged read, it stamps
        # the current full-file hash and can satisfy the gate.
        if not isinstance(message.content, str):
            return
        tool_content = message.content
        if tool_content.strip() in READ_FILE_NO_CONTENT_RESULTS - {READ_FILE_EMPTY}:
            logger.debug(
                "read-before-write mark skipped for %r: in-band no-content result from read_file",
                path,
            )
            return
        if capture is not None and capture.snapshot is not None:
            snapshot = capture.snapshot
            if snapshot.displayed_content == tool_content:
                message.additional_kwargs[READ_MARK_KEY] = {"path": _normalize_mark_path(path), "hash": snapshot.content_hash}
            return
        args = request.tool_call.get("args") or {}
        if args.get("start_line") is not None or args.get("end_line") is not None:
            # Without a captured snapshot, a range cannot prove the full version.
            return
        try:
            content = self._content_reader(request.runtime, path)
        except SandboxAuthorizationError:
            raise
        except Exception:
            logger.debug("read-before-write mark skipped for %r: file not hashable", path, exc_info=True)
            return
        if read_result_reports_failure(request.runtime, content):
            logger.debug("read-before-write mark skipped for %r: failed read channel", path)
            return
        # A custom tool without source evidence can prove a complete read by
        # returning the exact complete content. A range/truncated view cannot
        # prove whether an unseen part changed before this inspection.
        complete_matches = tool_content == content or (content == "" and tool_content == READ_FILE_EMPTY)
        if not complete_matches:
            logger.debug("read-before-write mark skipped for %r: result does not match the inspected version", path)
            return
        message.additional_kwargs[READ_MARK_KEY] = {
            "path": _normalize_mark_path(path),
            "hash": _content_hash(content),
        }

    @staticmethod
    def _extract_tool_message(result: ToolMessage | Command, *, tool_call_id: str) -> ToolMessage | None:
        if isinstance(result, ToolMessage):
            return result if result.tool_call_id == tool_call_id else None
        if isinstance(result, Command) and isinstance(result.update, dict):
            messages = result.update.get("messages")
            if isinstance(messages, ToolMessage):
                messages = [messages]
            if isinstance(messages, (list, tuple)):
                # Command updates may include other calls' results. They are not
                # evidence that this read succeeded and must never receive its mark.
                return next((message for message in reversed(messages) if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id), None)
        return None


# -- blocked payload elision (policy) -----------------------------------------


def elide_blocked_write_payloads(messages: list[Any], *, min_chars: int) -> list[Any] | None:
    """Return ``messages`` with gate-blocked write payloads replaced by placeholders, or ``None`` if unchanged.

    Only the policy lives here: a call qualifies when a ``WRITE_BLOCK_KEY``
    ToolMessage answered it, and its payload fields become
    ``_ELIDED_PAYLOAD_TEMPLATE``. The surface-by-surface rewrite (structured
    ``tool_calls``, raw provider payload, ``tool_use`` blocks, chunk args) is
    ``tool_call_args.rewrite_messages_tool_call_args``, which never mutates the
    input and passes untouched messages through by identity, so the stored
    history keeps the original arguments and the output is identical across
    model calls.
    """
    blocked = _blocked_call_occurrences(messages)
    if not blocked:
        return None

    def replacement_for(message: AIMessage, tool_call: dict[str, Any]) -> dict[str, Any] | None:
        if (id(message), tool_call.get("id")) not in blocked:
            return None
        args = tool_call.get("args")
        return _elide_args(args, str(tool_call.get("name")), min_chars) if isinstance(args, dict) else None

    return rewrite_messages_tool_call_args(messages, replacement_for)


def _blocked_call_occurrences(messages: list[Any]) -> set[tuple[int, str]]:
    """Return ``(id(ai_message), call_id)`` for every call occurrence answered by a gate-blocked result.

    Pairing is per occurrence (``tool_call_args.pair_tool_call_results``):
    tool-call ids may repeat across assistant turns, so a history-wide id set
    would also hit an earlier (or later) *successful* call with the same id
    and mislabel it as blocked.
    """
    return {(id(occurrence.message), occurrence.call_id) for occurrence in pair_tool_call_results(messages) if occurrence.result is not None and isinstance((occurrence.result.additional_kwargs or {}).get(WRITE_BLOCK_KEY), dict)}


def _elide_args(args: dict[str, Any], tool_name: str, min_chars: int) -> dict[str, Any] | None:
    fields = _PAYLOAD_FIELDS.get(tool_name)
    if not fields:
        return None

    def elide_fields(values: dict[str, Any]) -> dict[str, Any]:
        replacements = {field: _ELIDED_PAYLOAD_TEMPLATE.format(chars=len(value), tool_name=tool_name) for field in fields if isinstance(value := values.get(field), str) and value and len(value) >= min_chars}
        return {**values, **replacements} if replacements else values

    elided = elide_fields(args)
    edits = args.get("edits")
    if tool_name == "str_replace" and isinstance(edits, list):
        elided_edits = [elide_fields(edit) if isinstance(edit, dict) else edit for edit in edits]
        if any(before is not after for before, after in zip(edits, elided_edits)):
            return {**elided, "edits": elided_edits}
    return elided if elided is not args else None
