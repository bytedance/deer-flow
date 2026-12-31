"""Isolating extension middleware failures from the user's run.

Extension middlewares execute inside LangChain's call chain, so an unhandled
exception would abort the user's run. Every contributed middleware is wrapped
so an observation failure degrades to a diagnostic and the call passes through.
The downstream handler is tracked so isolation recovery never adds another
model request or tool side effect: pre-handler extension failures invoke it
once, post-handler failures return its captured result, and handler failures
remain owned by the graph's error policy.

The wrapper must mirror the inner middleware's full interface, not just the
four wrap-call hooks: LangChain discovers capabilities by inspecting the
wrapper — hook participation via class-level identity checks
(`m.__class__.before_model is not AgentMiddleware.before_model`), tools,
state_schema and transformers via instance attributes. Lifecycle mirroring is
exact in both directions. LangChain deliberately treats each sync/async wrap
pair as one capability and wires both execution paths when either side exists,
so the wrapper supplies a silent pass-through counterpart when the inner
implements only one side; otherwise the base class raises
``NotImplementedError`` before isolation can fail open.

All first-version contributions are observational, hence fail-open. A future
intercepting (decision-making) contribution would need to fail closed and must
opt out of this wrapper explicitly.

Opt-in pre-model early termination is supported in a narrow, host-managed form:
an extension middleware that declares ``@hook_config(can_jump_to=["end"])`` (or
``@before_model(can_jump_to=["end"])``) on ``before_model`` / ``abefore_model``
may request ``{"jump_to": "end"}`` before a model call. The host wrapper owns
the routing boundary:

- Only ``"end"`` on ``before_model`` / ``abefore_model`` is wired into the
  graph. ``before_agent``, ``after_model``, and ``after_agent`` jump metadata
  and arbitrary ``"model"`` / ``"tools"`` targets are never forwarded, so
  per-run initialization, post-model response guards, and exit-chain cleanup
  cannot be bypassed or looped.
- Unsupported runtime ``jump_to`` requests are stripped with a warning
  diagnostic rather than raising a graph routing ``KeyError`` or leaking into
  state.
- A pre-model ``{"jump_to": "end"}`` that supplies no assistant message gets an
  explicit fallback ``AIMessage("No response generated")`` so downstream result
  extractors never fall back to internal ``<system-reminder>`` messages, user
  input, or a prior turn's reply.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping
from types import TracebackType
from typing import Any
from uuid import uuid4

from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    BaseMessageChunk,
    convert_to_messages,
    message_chunk_to_message,
)
from langgraph.errors import GraphBubbleUp
from langgraph.graph.message import add_messages
from langgraph.types import Overwrite

from deerflow.extensions.loader import Diagnostic
from deerflow.utils.messages import message_content_to_text

logger = logging.getLogger(__name__)

_UNSAFE_GRAPH_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def graph_safe_middleware_name(value: str) -> str:
    """Normalize a middleware identity for LangGraph node names."""
    return _UNSAFE_GRAPH_NAME.sub("_", value)


_WRAP_HOOKS = ("wrap_model_call", "awrap_model_call", "wrap_tool_call", "awrap_tool_call")
_WRAP_HOOK_PAIRS = (
    ("wrap_model_call", "awrap_model_call"),
    ("wrap_tool_call", "awrap_tool_call"),
)
_LIFECYCLE_HOOK_PAIRS = (
    ("before_agent", "abefore_agent"),
    ("before_model", "abefore_model"),
    ("after_model", "aafter_model"),
    ("after_agent", "aafter_agent"),
)
_LIFECYCLE_HOOKS = tuple(hook for pair in _LIFECYCLE_HOOK_PAIRS for hook in pair)
_PRE_MODEL_JUMP_HOOK_PAIR = ("before_model", "abefore_model")
_ALLOWED_PRE_MODEL_JUMP_TARGET = "end"
_JUMP_DECLARATION_ATTR = "__can_jump_to__"
_EARLY_TERMINATION_FALLBACK_CONTENT = "No response generated"


def _implemented_hooks(inner: AgentMiddleware) -> frozenset[str]:
    """The hooks ``inner`` actually overrides, by LangChain's own class-level
    identity check — instance-level attributes are invisible to the factory,
    so they are invisible here too."""
    return frozenset(hook for hook in (*_WRAP_HOOKS, *_LIFECYCLE_HOOKS) if getattr(type(inner), hook, None) is not getattr(AgentMiddleware, hook, None))


def _make_sync_wrap_delegate(hook: str):
    def delegate(self: IsolatedMiddleware, request: Any, handler: Callable[[Any], Any]) -> Any:
        return self._invoke_sync(hook, getattr(self._inner, hook), request, handler)

    return delegate


def _make_async_wrap_delegate(hook: str):
    async def delegate(self: IsolatedMiddleware, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        return await self._invoke_async(hook, getattr(self._inner, hook), request, handler)

    return delegate


def _make_sync_wrap_passthrough():
    def delegate(self: IsolatedMiddleware, request: Any, handler: Callable[[Any], Any]) -> Any:
        return handler(request)

    return delegate


def _make_async_wrap_passthrough():
    async def delegate(self: IsolatedMiddleware, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        return await handler(request)

    return delegate


def _make_sync_lifecycle_delegate(hook: str):
    def delegate(self: IsolatedMiddleware, state: Any, runtime: Any) -> Any:
        return self._invoke_lifecycle_sync(hook, state, runtime)

    return delegate


def _make_async_lifecycle_delegate(hook: str):
    async def delegate(self: IsolatedMiddleware, state: Any, runtime: Any) -> Any:
        return await self._invoke_lifecycle_async(hook, state, runtime)

    return delegate


# Async variants are named explicitly: startswith("a") would also catch the
# sync after_model/after_agent.
_ASYNC_HOOKS = frozenset(hook for hook in (*_WRAP_HOOKS, *_LIFECYCLE_HOOKS) if hook[1:].startswith(("wrap", "before", "after")))


def _delegate_for(hook: str):
    if hook in _WRAP_HOOKS:
        return _make_async_wrap_delegate(hook) if hook in _ASYNC_HOOKS else _make_sync_wrap_delegate(hook)
    return _make_async_lifecycle_delegate(hook) if hook in _ASYNC_HOOKS else _make_sync_lifecycle_delegate(hook)


def _extract_can_jump_to(inner_type: type[AgentMiddleware], hook: str) -> tuple[Any, ...] | None:
    """Read and normalize ``__can_jump_to__`` off one lifecycle hook method."""
    method = getattr(inner_type, hook, None)
    raw = getattr(method, _JUMP_DECLARATION_ATTR, None)
    if raw is None:
        return None
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, (set, frozenset)):
        return tuple(sorted(raw, key=repr))
    if isinstance(raw, Iterable):
        return tuple(raw)
    return None


def _is_role_content_tuple(value: object) -> bool:
    return isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str)


def _coerce_message_items(value: object, *, is_overwrite: bool = False) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    # LangGraph's add_messages treats every non-list (including (role, content)
    # tuples) as a single message. For Overwrite, also unpack non-(role, content)
    # tuples such as Overwrite(tuple(state["messages"])).
    if is_overwrite and isinstance(value, tuple) and not _is_role_content_tuple(value):
        return list(value)
    return [value]


def _convert_message_items(items: list[Any]) -> list[Any]:
    """Convert supported LangChain message representations into BaseMessage objects."""
    converted: list[Any] = []
    for item in items:
        if isinstance(item, BaseMessageChunk):
            converted.append(message_chunk_to_message(item))
            continue
        if isinstance(item, BaseMessage):
            converted.append(item)
            continue
        try:
            for msg in convert_to_messages([item]):
                converted.append(message_chunk_to_message(msg) if isinstance(msg, BaseMessageChunk) else msg)
        except Exception:
            converted.append(item)
    return converted


def _is_final_assistant_message(message: object) -> bool:
    return isinstance(message, AIMessage) and not getattr(message, "tool_calls", None) and not getattr(message, "invalid_tool_calls", None) and bool(message_content_to_text(message.content).strip())


def _resolve_new_final_assistant_replies(
    incoming: list[Any],
    converted_update: list[Any],
    *,
    is_overwrite: bool,
) -> tuple[list[Any], list[AIMessage]]:
    """Normalize new explicit replies and determine whether a new final AIMessage survives.

    Returns ``(normalized_update, explicit_replies)`` where:
    - ``normalized_update`` mirrors ``converted_update`` with stable UUIDs
      assigned on shallow copies of newly added final ``AIMessage`` objects
      that lacked an ``id`` (never mutating caller-owned message objects), so
      checkpoint state (in both ``full`` and ``delta`` modes), streamed frames,
      and ``RunJournal`` rows share identical message identities.
    - ``explicit_replies`` is the ordered list of surviving newly added final
      ``AIMessage`` objects when the post-merge tail is a new final assistant
      reply, or ``[]`` when the host must append its explicit fallback
      ``AIMessage("No response generated")``.

    Replaying prior history (e.g. ``list(state["messages"])`` or
    ``Overwrite(list(state["messages"]))``), editing an earlier message in
    place, or deleting the latest user turn to expose an older reply never
    suppresses the fallback.
    """
    incoming_obj_to_sim_id: dict[int, str] = {}
    incoming_ai_contents: dict[str, Any] = {}
    incoming_copies: list[Any] = []
    for idx, msg in enumerate(incoming):
        if isinstance(msg, BaseMessageChunk):
            normalized: Any = message_chunk_to_message(msg)
        elif isinstance(msg, BaseMessage):
            normalized = msg
        else:
            converted_list = _convert_message_items([msg])
            normalized = converted_list[0] if converted_list else msg
        if isinstance(normalized, BaseMessage):
            sim_id = normalized.id if normalized.id is not None else f"__isolated_incoming_{idx}__"
            incoming_obj_to_sim_id[id(msg)] = sim_id
            copied = normalized.model_copy(update={"id": sim_id})
            incoming_copies.append(copied)
            if isinstance(normalized, AIMessage):
                incoming_ai_contents[sim_id] = normalized.content
        else:
            incoming_copies.append(msg)

    new_final_ids: set[str] = set()
    normalized_update: list[Any] = []
    update_copies: list[Any] = []
    for idx, msg in enumerate(converted_update):
        if isinstance(msg, BaseMessage):
            replayed_sim_id = incoming_obj_to_sim_id.get(id(msg))
            if replayed_sim_id is not None:
                normalized_update.append(msg)
                update_copies.append(msg.model_copy(update={"id": replayed_sim_id}))
                continue
            is_final_ai = _is_final_assistant_message(msg)
            existing_id = msg.id
            is_replayed_ai = existing_id is not None and existing_id in incoming_ai_contents and incoming_ai_contents[existing_id] == msg.content
            if is_final_ai and not is_replayed_ai:
                if existing_id is None:
                    assigned = msg.model_copy(update={"id": str(uuid4())})
                    normalized_update.append(assigned)
                    update_copies.append(assigned.model_copy())
                    new_final_ids.add(assigned.id)
                else:
                    normalized_update.append(msg)
                    update_copies.append(msg.model_copy())
                    new_final_ids.add(existing_id)
                continue
            normalized_update.append(msg)
            sim_id = existing_id if existing_id is not None else f"__isolated_new_{idx}__"
            update_copies.append(msg.model_copy(update={"id": sim_id}))
        else:
            normalized_update.append(msg)
            update_copies.append(msg)

    if is_overwrite:
        merged = update_copies
    else:
        # Let reducer validation failures (e.g. RemoveMessage targeting a missing
        # ID or unconvertible message items) propagate to the isolation boundary
        # so the invalid update is skipped before anything is journaled.
        merged = list(add_messages(incoming_copies, update_copies))

    if not new_final_ids:
        return normalized_update, []

    if not merged:
        return normalized_update, []
    last = merged[-1]
    is_replayed_last = isinstance(last, BaseMessage) and last.id in incoming_ai_contents and incoming_ai_contents[last.id] == last.content
    if not (_is_final_assistant_message(last) and last.id in new_final_ids and not is_replayed_last):
        return normalized_update, []

    explicit_by_id: dict[str, AIMessage] = {}
    for msg in merged:
        if _is_final_assistant_message(msg) and msg.id in new_final_ids and not (msg.id in incoming_ai_contents and incoming_ai_contents[msg.id] == msg.content):
            # Overwrite bypasses add_messages deduplication; keep the last
            # surviving entry per ID in order so journaling mirrors final state.
            explicit_by_id.pop(msg.id, None)
            explicit_by_id[msg.id] = msg
    return normalized_update, list(explicit_by_id.values())


def _hook_can_jump_to(inner: AgentMiddleware, hooks: frozenset[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Read opt-in pre-model early-termination metadata off ``inner``.

    Only ``"end"`` on ``before_model`` / ``abefore_model`` is forwarded.
    LangChain's ``_get_can_jump_to()`` checks the sync method first when both
    sync and async methods are decorated, so the pair is combined before
    filtering to ``"end"`` — ensuring an async-only ``"end"`` declaration is
    not masked by a sync method carrying different (or empty) metadata, while
    never exposing ``"model"``, ``"tools"``, or non-pre-model jump edges.
    """
    inner_type = type(inner)
    sync_hook, async_hook = _PRE_MODEL_JUMP_HOOK_PAIR
    sync_targets = _extract_can_jump_to(inner_type, sync_hook) if sync_hook in hooks else None
    async_targets = _extract_can_jump_to(inner_type, async_hook) if async_hook in hooks else None
    if sync_targets is None and async_targets is None:
        return ()
    if _ALLOWED_PRE_MODEL_JUMP_TARGET not in (*(sync_targets or ()), *(async_targets or ())):
        return ()

    allowed = (_ALLOWED_PRE_MODEL_JUMP_TARGET,)
    declarations: list[tuple[str, tuple[str, ...]]] = []
    if sync_targets is not None:
        declarations.append((sync_hook, allowed))
    if async_targets is not None:
        declarations.append((async_hook, allowed))
    return tuple(declarations)


_SubclassCacheKey = tuple[frozenset[str], tuple[tuple[str, tuple[Any, ...]], ...]]
_subclass_cache: dict[_SubclassCacheKey, type[IsolatedMiddleware]] = {}
_subclass_cache_lock = threading.Lock()


def _wrapper_subclass(
    hooks: frozenset[str],
    can_jump_to: tuple[tuple[str, tuple[Any, ...]], ...] = (),
) -> type[IsolatedMiddleware]:
    """A cached IsolatedMiddleware subclass defining ``hooks``, their
    ``__can_jump_to__`` declarations, and required wrap-hook pass-through
    counterparts.

    Per ``(hooks, can_jump_to)`` signature, not per middleware: every inner
    middleware with the same combination shares one subclass.
    """
    cache_key: _SubclassCacheKey = (hooks, can_jump_to)
    with _subclass_cache_lock:
        subclass = _subclass_cache.get(cache_key)
        if subclass is None:
            jump_map = dict(can_jump_to)
            namespace: dict[str, Any] = {}
            for hook in hooks:
                delegate = _delegate_for(hook)
                if hook in jump_map:
                    setattr(delegate, _JUMP_DECLARATION_ATTR, list(jump_map[hook]))
                namespace[hook] = delegate
            for sync_hook, async_hook in _WRAP_HOOK_PAIRS:
                if sync_hook in hooks and async_hook not in hooks:
                    namespace[async_hook] = _make_async_wrap_passthrough()
                elif async_hook in hooks and sync_hook not in hooks:
                    namespace[sync_hook] = _make_sync_wrap_passthrough()
            subclass = type(IsolatedMiddleware.__name__, (IsolatedMiddleware,), namespace)
            _subclass_cache[cache_key] = subclass
        return subclass


class IsolatedMiddleware(AgentMiddleware):
    """Wrap one extension middleware so its failures cannot break the run.

    Instantiation returns a cached subclass that defines exactly the hooks the
    inner middleware implements (including opt-in pre-model ``can_jump_to=["end"]``
    metadata),
    so LangChain's class-level capability checks see the same interface on the
    wrapper as on the inner middleware itself.
    """

    def __new__(cls, inner: AgentMiddleware, source: str, on_error: Callable[[Diagnostic], None], *, name: str | None = None):
        if cls is IsolatedMiddleware:
            hooks = _implemented_hooks(inner)
            cls = _wrapper_subclass(hooks, _hook_can_jump_to(inner, hooks))
        return super().__new__(cls)

    def __init__(
        self,
        inner: AgentMiddleware,
        source: str,
        on_error: Callable[[Diagnostic], None],
        *,
        name: str | None = None,
    ) -> None:
        super().__init__()
        self._inner = inner
        self._source = source
        self._on_error = on_error
        self._allows_pre_model_end = bool(_hook_can_jump_to(inner, _implemented_hooks(inner)))
        if name is None:
            inner_name = getattr(inner, "name", type(inner).__name__)
            name = f"extension:{source}:{inner_name}"
        self._name = graph_safe_middleware_name(name)
        # Mirror the declared-contribution attributes LangChain reads off the
        # middleware instance (factory.py: m.tools, m.state_schema,
        # m.transformers). state_schema is a class attribute on the base but
        # must be per-instance here: cached subclasses are shared across
        # middlewares whose schemas differ.
        self.tools = getattr(inner, "tools", [])
        self.transformers = getattr(inner, "transformers", ())
        self.state_schema = getattr(inner, "state_schema", AgentMiddleware.state_schema)

    def __copy__(self) -> IsolatedMiddleware:
        """State-preserving shallow copy; never rebuilds from ``inner``.

        ``normalize_middleware_state_schemas`` (delta mode) and the
        authorization declaration view both copy middleware instances. A
        rebuild-based copy would re-run ``__init__`` and re-mirror
        ``inner.tools``, silently restoring declarations Layer 1 narrowed away
        on this build; the default copy protocol would call the argument-
        requiring ``__new__`` above and fail. Bypassing both keeps the
        narrowed ``tools``, transformers, and adapted ``state_schema`` through
        the whole copy chain.
        """
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__)
        return clone

    @property
    def name(self) -> str:
        """Stable graph and trace identity for this isolated contribution."""
        return self._name

    @property
    def inner(self) -> AgentMiddleware:
        """The wrapped middleware. Used by ordering checks and tests."""
        return self._inner

    @property
    def source(self) -> str:
        """Extension this middleware came from. Read by the provenance map."""
        return self._source

    def _report(self, hook: str, exc: Exception) -> None:
        message = f"{type(self._inner).__name__}.{hook} failed and was skipped: {exc}"
        logger.exception("Extension %s: %s", self._source, message)
        try:
            self._on_error(Diagnostic.error(self._source, message))
        except Exception:  # pragma: no cover - reporting must never raise
            logger.exception("Extension %s: diagnostic reporting failed", self._source)

    def _invoke_sync(
        self,
        hook: str,
        inner_hook: Callable[[Any, Callable[[Any], Any]], Any],
        request: Any,
        handler: Callable[[Any], Any],
    ) -> Any:
        handler_called = False
        handler_succeeded = False
        handler_result: Any = None
        handler_error: BaseException | None = None
        handler_error_traceback: TracebackType | None = None
        duplicate_call_error: RuntimeError | None = None

        def tracked_handler(inner_request: Any) -> Any:
            nonlocal handler_called, duplicate_call_error
            nonlocal handler_error, handler_error_traceback
            nonlocal handler_result, handler_succeeded
            if handler_called:
                duplicate_call_error = RuntimeError(f"{type(self._inner).__name__}.{hook} called the downstream handler more than once")
                raise duplicate_call_error
            handler_called = True
            handler_error = None
            handler_error_traceback = None
            handler_succeeded = False
            try:
                # The first contract slice is observational: a contributed
                # wrapper may inspect the request but cannot substitute a new
                # one after the host's policy/authorization layers have run.
                handler_result = handler(request)
            except BaseException as exc:
                handler_error = exc
                handler_error_traceback = exc.__traceback__
                raise
            else:
                handler_succeeded = True
                return handler_result

        try:
            inner_hook(request, tracked_handler)
            if handler_error is not None:
                raise handler_error.with_traceback(handler_error_traceback)
            if duplicate_call_error is not None:
                raise duplicate_call_error
            if not handler_called:
                raise RuntimeError(f"{type(self._inner).__name__}.{hook} did not call the downstream handler")
            return handler_result
        except GraphBubbleUp as exc:
            if handler_error is not None:
                if handler_error is exc:
                    raise
                raise handler_error.with_traceback(handler_error_traceback) from None
            if handler_succeeded:
                self._report(hook, duplicate_call_error or exc)
                return handler_result
            raise
        except Exception as exc:
            if handler_error is not None:
                if handler_error is exc:
                    raise
                raise handler_error.with_traceback(handler_error_traceback) from None
            self._report(hook, exc)
            if handler_succeeded:
                return handler_result
            return handler(request)

    async def _invoke_async(
        self,
        hook: str,
        inner_hook: Callable[
            [Any, Callable[[Any], Awaitable[Any]]],
            Awaitable[Any],
        ],
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        handler_called = False
        handler_succeeded = False
        handler_result: Any = None
        handler_error: BaseException | None = None
        handler_error_traceback: TracebackType | None = None
        duplicate_call_error: RuntimeError | None = None

        async def tracked_handler(inner_request: Any) -> Any:
            nonlocal handler_called, duplicate_call_error
            nonlocal handler_error, handler_error_traceback
            nonlocal handler_result, handler_succeeded
            if handler_called:
                duplicate_call_error = RuntimeError(f"{type(self._inner).__name__}.{hook} called the downstream handler more than once")
                raise duplicate_call_error
            handler_called = True
            handler_error = None
            handler_error_traceback = None
            handler_succeeded = False
            try:
                handler_result = await handler(request)
            except BaseException as exc:
                handler_error = exc
                handler_error_traceback = exc.__traceback__
                raise
            else:
                handler_succeeded = True
                return handler_result

        try:
            await inner_hook(request, tracked_handler)
            if handler_error is not None:
                raise handler_error.with_traceback(handler_error_traceback)
            if duplicate_call_error is not None:
                raise duplicate_call_error
            if not handler_called:
                raise RuntimeError(f"{type(self._inner).__name__}.{hook} did not call the downstream handler")
            return handler_result
        except GraphBubbleUp as exc:
            if handler_error is not None:
                if handler_error is exc:
                    raise
                raise handler_error.with_traceback(handler_error_traceback) from None
            if handler_succeeded:
                self._report(hook, duplicate_call_error or exc)
                return handler_result
            raise
        except Exception as exc:
            if handler_error is not None:
                if handler_error is exc:
                    raise
                raise handler_error.with_traceback(handler_error_traceback) from None
            self._report(hook, exc)
            if handler_succeeded:
                return handler_result
            return await handler(request)

    def _report_warning(self, message: str) -> None:
        logger.warning("Extension %s: %s", self._source, message)
        try:
            self._on_error(Diagnostic.warning(self._source, message))
        except Exception:  # pragma: no cover - reporting must never raise
            logger.exception("Extension %s: diagnostic reporting failed", self._source)

    def _record_pre_model_early_end(
        self,
        runtime: Any,
        incoming: list[Any],
        explicit_replies: list[AIMessage],
    ) -> None:
        """Persist the user prompt and any explicit reply to the Lead RunJournal."""
        context = getattr(runtime, "context", None)
        journal = context.get("__run_journal") if isinstance(context, Mapping) else None
        recorder = getattr(journal, "record_pre_model_early_end", None)
        if not callable(recorder):
            return
        try:
            recorder(incoming, explicit_replies, extension_source=self._source)
        except Exception:
            logger.warning("Extension %s: failed to journal pre-model early termination", self._source, exc_info=True)

    def _normalize_lifecycle_result(self, hook: str, result: Any, state: Any, runtime: Any = None) -> Any:
        """Host-managed routing gate for extension lifecycle return values.

        Lifecycle hooks must return a state-update mapping or ``None``; other
        values (such as ``Command``) are ignored with a warning diagnostic so
        extensions cannot bypass this gate or crash graph routing.

        Only opt-in ``before_model`` / ``abefore_model`` requests with
        ``jump_to="end"`` are honored. Any other ``jump_to`` target or hook is
        stripped with a warning diagnostic so extensions cannot bypass
        initialization, response guards, or exit-chain cleanup, or trigger a
        graph routing ``KeyError``. When an honored early termination does not
        produce a new final assistant reply after merging with incoming state,
        an explicit fallback ``AIMessage`` is appended so downstream result
        extractors never fall back to system reminders, user prompts, or
        replayed history.
        """
        if result is None:
            return None
        if not isinstance(result, Mapping):
            self._report_warning(f"{type(self._inner).__name__}.{hook} returned unsupported lifecycle result type {type(result).__name__}; expected dict or None; ignoring update")
            return None
        if not isinstance(result, dict):
            result = dict(result)
        if "jump_to" not in result or result.get("jump_to") is None:
            return result

        requested_target = result.get("jump_to")
        if hook not in _PRE_MODEL_JUMP_HOOK_PAIR or not self._allows_pre_model_end or requested_target != _ALLOWED_PRE_MODEL_JUMP_TARGET:
            self._report_warning(f"{type(self._inner).__name__}.{hook} requested unsupported jump_to={requested_target!r}; only before_model/abefore_model hooks opting into can_jump_to=['end'] may terminate early")
            stripped = {key: value for key, value in result.items() if key != "jump_to"}
            return stripped or None

        incoming = _coerce_message_items(state.get("messages")) if isinstance(state, Mapping) else []
        result_messages = result.get("messages")
        is_overwrite = isinstance(result_messages, Overwrite)
        raw_items = _coerce_message_items(result_messages.value if is_overwrite else result_messages, is_overwrite=is_overwrite)
        converted_items = _convert_message_items(raw_items)
        normalized_items, explicit_replies = _resolve_new_final_assistant_replies(
            incoming,
            converted_items,
            is_overwrite=is_overwrite,
        )
        self._record_pre_model_early_end(runtime, incoming, explicit_replies)

        updated = dict(result)
        if explicit_replies:
            updated["messages"] = Overwrite(normalized_items) if is_overwrite else normalized_items
            return updated

        fallback = AIMessage(
            id=str(uuid4()),
            content=_EARLY_TERMINATION_FALLBACK_CONTENT,
            additional_kwargs=provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "extension_early_end"),
        )
        final_items = [*normalized_items, fallback]
        updated["messages"] = Overwrite(final_items) if is_overwrite else final_items
        return updated

    def _invoke_lifecycle_sync(self, hook: str, state: Any, runtime: Any) -> Any:
        """Lifecycle hooks have no handler to fall through to: the fail-open
        degradation for a failed observation is applying no state update."""
        try:
            result = getattr(self._inner, hook)(state, runtime)
            return self._normalize_lifecycle_result(hook, result, state, runtime)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._report(hook, exc)
            return None

    async def _invoke_lifecycle_async(self, hook: str, state: Any, runtime: Any) -> Any:
        try:
            result = await getattr(self._inner, hook)(state, runtime)
            return self._normalize_lifecycle_result(hook, result, state, runtime)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._report(hook, exc)
            return None
