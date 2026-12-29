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

from deerflow_extension_api import ContentKind, provenance_kwargs
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import Overwrite

from deerflow.extensions.loader import Diagnostic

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
        return tuple(sorted(raw))
    if isinstance(raw, Iterable):
        return tuple(raw)
    return None


def _is_assistant_message(message: object) -> bool:
    if isinstance(message, AIMessage):
        return True
    if isinstance(message, Mapping):
        role = message.get("role") or message.get("type")
        return role in ("assistant", "ai")
    if isinstance(message, tuple) and len(message) == 2 and isinstance(message[0], str):
        return message[0] in ("assistant", "ai")
    return False


def _has_assistant_message(messages: object) -> bool:
    if _is_assistant_message(messages):
        return True
    if isinstance(messages, (list, tuple)):
        return any(_is_assistant_message(msg) for msg in messages)
    return False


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

    def _normalize_lifecycle_result(self, hook: str, result: Any) -> Any:
        """Host-managed routing gate for extension lifecycle return values.

        Only opt-in ``before_model`` / ``abefore_model`` requests with
        ``jump_to="end"`` are honored. Any other ``jump_to`` target or hook is
        stripped with a warning diagnostic so extensions cannot bypass
        initialization, response guards, or exit-chain cleanup, or trigger a
        graph routing ``KeyError``. When an honored early termination supplies
        no assistant message, an explicit fallback ``AIMessage`` is appended so
        downstream result extractors never fall back to system reminders, user
        prompts, or an earlier turn's reply.
        """
        if not isinstance(result, Mapping):
            return result
        if "jump_to" not in result or result.get("jump_to") is None:
            return result

        requested_target = result.get("jump_to")
        if hook not in _PRE_MODEL_JUMP_HOOK_PAIR or not self._allows_pre_model_end or requested_target != _ALLOWED_PRE_MODEL_JUMP_TARGET:
            self._report_warning(f"{type(self._inner).__name__}.{hook} requested unsupported jump_to={requested_target!r}; only before_model/abefore_model hooks opting into can_jump_to=['end'] may terminate early")
            stripped = {key: value for key, value in result.items() if key != "jump_to"}
            return stripped or None

        result_messages = result.get("messages")
        if isinstance(result_messages, Overwrite):
            if _has_assistant_message(result_messages.value):
                return result
            fallback = AIMessage(
                content=_EARLY_TERMINATION_FALLBACK_CONTENT,
                additional_kwargs=provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "extension_early_end"),
            )
            updated = dict(result)
            inner_value = result_messages.value
            if inner_value is None:
                updated["messages"] = Overwrite([fallback])
            elif isinstance(inner_value, (list, tuple)):
                updated["messages"] = Overwrite([*inner_value, fallback])
            else:
                updated["messages"] = Overwrite([inner_value, fallback])
            return updated

        if _has_assistant_message(result_messages):
            return result

        fallback = AIMessage(
            content=_EARLY_TERMINATION_FALLBACK_CONTENT,
            additional_kwargs=provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "extension_early_end"),
        )
        updated = dict(result)
        if result_messages is None:
            updated["messages"] = [fallback]
        elif isinstance(result_messages, (list, tuple)):
            updated["messages"] = [*result_messages, fallback]
        else:
            updated["messages"] = [result_messages, fallback]
        return updated

    def _invoke_lifecycle_sync(self, hook: str, state: Any, runtime: Any) -> Any:
        """Lifecycle hooks have no handler to fall through to: the fail-open
        degradation for a failed observation is applying no state update."""
        try:
            result = getattr(self._inner, hook)(state, runtime)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._report(hook, exc)
            return None
        return self._normalize_lifecycle_result(hook, result)

    async def _invoke_lifecycle_async(self, hook: str, state: Any, runtime: Any) -> Any:
        try:
            result = await getattr(self._inner, hook)(state, runtime)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._report(hook, exc)
            return None
        return self._normalize_lifecycle_result(hook, result)
