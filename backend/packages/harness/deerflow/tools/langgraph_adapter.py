"""Bind internal tools at the point LangGraph's ToolNode executes a call."""

from collections.abc import Callable
from functools import wraps
from inspect import Parameter, iscoroutinefunction, signature
from typing import Annotated, Any, get_type_hints
from weakref import WeakKeyDictionary

from langchain.tools import InjectedToolCallId, ToolRuntime
from langchain_core.tools import StructuredTool, create_schema_from_function
from langgraph.config import get_config
from langgraph.runtime import get_runtime
from langgraph.types import Command
from pydantic import BaseModel

from deerflow.tools.context import ToolExecutionContext, ToolStateUpdate, discard_event

# Maps adapter wrappers created by _adapt back to their underlying callable so
# approval policy can verify host implementations without trusting __wrapped__.
_ADAPTED_CALLABLES: WeakKeyDictionary[Callable, Callable] = WeakKeyDictionary()


def unwrap_adapted_callable(fn: Any) -> Any:
    """Return the underlying callable only for wrappers created by ``_adapt``."""
    if fn is None:
        return None
    try:
        return _ADAPTED_CALLABLES.get(fn, fn)
    except TypeError:
        return fn


def _execution_context(runtime: object | None, call_id: str | None = None) -> ToolExecutionContext:
    # Middleware can replace request.runtime or its state. Read the injected
    # object at execution time and retain the host's objects by reference.
    if isinstance(runtime, ToolExecutionContext) and call_id is None:
        return runtime
    return ToolExecutionContext(
        state=getattr(runtime, "state", {}),
        context=getattr(runtime, "context", None),
        config=getattr(runtime, "config", {}),
        store=getattr(runtime, "store", None),
        tool_call_id=call_id if call_id is not None else getattr(runtime, "tool_call_id", None),
        stream_writer=getattr(runtime, "stream_writer", discard_event),
        server_info=getattr(runtime, "server_info", None),
    )


def current_graph_context() -> ToolExecutionContext | None:
    """Preserve ACP workspace ownership for direct calls outside ToolNode."""
    try:
        graph = get_runtime()
    except (RuntimeError, KeyError):
        # A graphless host can install a partial config without "configurable".
        return None
    return _execution_context(graph) if graph is not None else None


def resolve_tool_thread_id(runtime: ToolExecutionContext) -> str | None:
    """File tools also accept the ambient thread for legacy direct calls."""
    thread_id = (runtime.context or {}).get("thread_id") or (getattr(runtime, "config", None) or {}).get("configurable", {}).get("thread_id")
    if thread_id:
        return thread_id
    try:
        return get_config().get("configurable", {}).get("thread_id")
    except RuntimeError:
        return None


def _result(value: Any) -> Any:
    return Command(update=value.update) if isinstance(value, ToolStateUpdate) else value


def _adapt(fn: Callable, *, context_name: str, runtime_name: str, business: set[str], standalone: bool) -> Callable:
    sig = signature(fn)
    hints = get_type_hints(fn, include_extras=True)
    params = []
    for p in sig.parameters.values():
        if p.name == context_name:
            p = p.replace(name=runtime_name, annotation=ToolRuntime)
        else:
            p = p.replace(annotation=hints.get(p.name, p.annotation))
        params.append(p)
    # Discovery tools can also be invoked with just a full ToolCall, outside
    # ToolNode. LangChain supplies the envelope ID for this path.
    if standalone:
        params.append(Parameter("tool_call_id", Parameter.KEYWORD_ONLY, annotation=Annotated[str, InjectedToolCallId]))
    exposed = sig.replace(parameters=params)

    def arguments(args, kwargs):
        # Direct Python callers can supply an ID separately. A declared
        # tool_call_id always belongs to the caller (#7677).
        call_id = kwargs.pop("tool_call_id", None) if "tool_call_id" not in business else None
        values = exposed.bind_partial(*args, **kwargs).arguments if args else kwargs
        if not business and not standalone:
            # The empty JSON schema bypasses Pydantic's extra-field filtering.
            # Only the runtime supplied by ToolNode belongs to this function.
            return {context_name: _execution_context(values[runtime_name])}
        if runtime_name in values or standalone:
            values[context_name] = _execution_context(values.pop(runtime_name, None), call_id)
        return values

    @wraps(fn)
    def invoke(*args, **kwargs):
        return _result(fn(**arguments(args, kwargs)))

    @wraps(fn)
    async def ainvoke(*args, **kwargs):
        return _result(await fn(**arguments(args, kwargs)))

    wrapper = ainvoke if iscoroutinefunction(fn) else invoke
    # StructuredTool reads inspect.signature, ToolNode reads get_type_hints.
    # ToolNode also treats any argument named "runtime" as injected by name.
    # Put the typed injection last so it wins even over a business "runtime".
    wrapper.__signature__ = exposed
    wrapper.__annotations__ = {p.name: p.annotation for p in params if p.name != runtime_name}
    if "runtime" in business:
        # An explicit Pydantic schema can supply "runtime" through **kwargs.
        # Reserve its position before ToolNode merges schema annotations.
        wrapper.__annotations__.setdefault("runtime", Any)
    wrapper.__annotations__[runtime_name] = ToolRuntime
    _ADAPTED_CALLABLES[wrapper] = fn
    return wrapper


def context_tool_from_function(
    *,
    func: Callable | None = None,
    coroutine: Callable | None = None,
    name: str | None = None,
    args_schema: type[BaseModel] | dict[str, Any] | None = None,
    parse_docstring: bool = False,
    standalone: bool = False,
    **options,
) -> StructuredTool:
    """Create a StructuredTool with only the business parameters in its schema."""
    source = func or coroutine
    if source is None:
        raise ValueError("A tool needs a function or coroutine")
    name = name or source.__name__
    hints = get_type_hints(source, include_extras=True)
    parameters = signature(source).parameters
    contexts = [key for key in parameters if hints.get(key) in (ToolExecutionContext, ToolExecutionContext | None)]
    if len(contexts) != 1:
        raise ValueError(f"{name} must declare one ToolExecutionContext parameter")
    context_name = contexts[0]
    if args_schema is None:
        args_schema = create_schema_from_function(name, source, filter_args=[context_name], parse_docstring=parse_docstring, error_on_invalid_docstring=True)
    fields = args_schema.model_fields if isinstance(args_schema, type) else (args_schema.get("properties") or {})
    business = set(fields) | (set(parameters) - {context_name})
    if standalone and "tool_call_id" in business:
        raise ValueError("Standalone call ID injection conflicts with the tool schema")
    runtime_name = "runtime" if context_name == "runtime" else "deerflow_tool_runtime"
    suffix = 0
    while runtime_name in business:
        suffix += 1
        runtime_name = f"deerflow_tool_runtime_{suffix}"

    def adapt(fn):
        return _adapt(fn, context_name=context_name, runtime_name=runtime_name, business=business, standalone=standalone) if fn else None

    # BaseTool discards *all* inputs for an empty Pydantic model, including
    # injected arguments. Its JSON-schema path retains the runtime.
    if not fields and isinstance(args_schema, type):
        args_schema = args_schema.model_json_schema()
    return StructuredTool.from_function(func=adapt(func), coroutine=adapt(coroutine), name=name, args_schema=args_schema, parse_docstring=parse_docstring, **options)


def context_tool(name: str | None = None, **options) -> Callable[[Callable], StructuredTool]:
    """Decorator for a synchronous or asynchronous internal tool."""

    def decorate(fn):
        if iscoroutinefunction(fn):
            return context_tool_from_function(coroutine=fn, name=name, **options)
        return context_tool_from_function(func=fn, name=name, **options)

    return decorate
