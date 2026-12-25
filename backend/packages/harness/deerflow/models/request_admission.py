"""Bounded FIFO admission shared by synchronous calls and independent loops.

No executor worker or timer task is retained while waiting. Short polling sleeps
allow cancellation and deadlines without storing references to caller loops.
Requests are evenly spaced; idle time never accumulates a burst allowance.
"""

import asyncio
import json
import math
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache, partial, wraps
from inspect import iscoroutinefunction, markcoroutinefunction
from time import monotonic
from typing import Any

from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatResult
from langchain_core.rate_limiters import BaseRateLimiter
from langchain_core.tools import BaseTool
from langchain_openai.chat_models.base import BaseChatOpenAI
from pydantic import BaseModel

from deerflow.config.model_config import RequestAdmissionConfig


class AdmissionError(RuntimeError):
    """Local admission failed before making an upstream request."""


@dataclass(eq=False)
class _Ticket:
    tokens: int


class RequestAdmission(BaseRateLimiter):
    def __init__(self, config: RequestAdmissionConfig):
        self.config = config
        self._interval = 60 / config.requests_per_minute
        self._next = 0.0
        self._lock = threading.Lock()
        self._waiters: deque[_Ticket] = deque()
        self._expirations: deque[tuple[float, int]] = deque()
        self._reserved = 0

    def _ready_at(self, now: float, tokens: int) -> float:
        """Under the lock, expire reservations and find the next time worth checking."""
        limit = self.config.tokens_per_minute
        if limit is not None:
            while self._expirations and self._expirations[0][0] <= now:
                self._reserved -= self._expirations.popleft()[1]
            if self._reserved + tokens > limit:
                # Do not extend the shared RPM schedule for a waiter that may cancel.
                return max(self._next, self._expirations[0][0])
        return self._next

    def _take(self, now: float, tokens: int) -> bool:
        """Check and spend both budgets together while holding the FIFO lock."""
        if now < self._ready_at(now, tokens):
            return False
        self._next = now + self._interval
        if self.config.tokens_per_minute is not None:
            self._expirations.append((now + 60, tokens))
            self._reserved += tokens
        return True

    def _try(self, ticket: _Ticket, deadline: float) -> bool:
        with self._lock:
            now = monotonic()
            return now < deadline and self._waiters[0] is ticket and self._take(now, ticket.tokens)

    def _try_or_enqueue(self, *, blocking: bool, tokens: int | None = None) -> tuple[bool, _Ticket | None]:
        """Atomically admit immediately or join the FIFO before newcomers can pass."""
        limit = self.config.tokens_per_minute
        if limit is None:
            tokens = 0
        elif type(tokens) is not int or tokens <= 0:
            raise AdmissionError("LLM admission requires a positive request token estimate.")
        elif tokens > limit:
            raise AdmissionError(f"LLM request estimate ({tokens}) exceeds tokens_per_minute ({limit}).")
        with self._lock:
            now = monotonic()
            if not self._waiters and self._take(now, tokens):
                return True, None
            if not blocking:
                return False, None
            if len(self._waiters) >= self.config.max_queue_size:
                raise AdmissionError("LLM admission queue is full; reduce workload or increase queue capacity.")
            ticket = _Ticket(tokens)
            self._waiters.append(ticket)
            return False, ticket

    def defer_for(self, seconds: float) -> None:
        """Extend the shared dispatch schedule without revoking in-flight work."""
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Admission cooldown must be finite and non-negative")
        with self._lock:
            # A later, shorter provider hint must not undo an existing pause.
            self._next = max(self._next, monotonic() + seconds)

    def _remove(self, ticket: _Ticket) -> None:
        with self._lock:
            self._waiters.remove(ticket)

    def _delay(self, deadline: float) -> float:
        now = monotonic()
        remaining = deadline - now
        if remaining <= 0:
            raise AdmissionError("LLM admission timed out before dispatch; increase max_wait_seconds or reduce workload.")
        with self._lock:
            until_next = self._ready_at(now, self._waiters[0].tokens if self._waiters else 0) - now
        # Cap each sleep at 50 ms and shorten it for an approaching dispatch or deadline.
        # Non-head waiters still yield when the schedule is already due.
        return min(0.05, until_next if until_next > 0 else self._interval, remaining)

    def acquire(self, *, blocking: bool = True, tokens: int | None = None) -> bool:
        acquired, ticket = self._try_or_enqueue(blocking=blocking, tokens=tokens)
        if acquired:
            return True
        if ticket is None:
            return False
        deadline = monotonic() + self.config.max_wait_seconds
        try:
            while True:
                delay = self._delay(deadline)
                if self._try(ticket, deadline):
                    return True
                time.sleep(delay)
        finally:
            self._remove(ticket)

    async def aacquire(self, *, blocking: bool = True, tokens: int | None = None) -> bool:
        acquired, ticket = self._try_or_enqueue(blocking=blocking, tokens=tokens)
        if acquired:
            return True
        if ticket is None:
            return False
        deadline = monotonic() + self.config.max_wait_seconds
        try:
            while True:
                delay = self._delay(deadline)
                if self._try(ticket, deadline):
                    return True
                await asyncio.sleep(delay)
        finally:
            self._remove(ticket)


@dataclass(frozen=True)
class _WeightedAdmission(BaseRateLimiter):
    """LangChain supplies only `blocking` at dispatch, after any cache lookup."""

    shared: RequestAdmission
    tokens: int

    def acquire(self, *, blocking: bool = True) -> bool:
        return self.shared.acquire(blocking=blocking, tokens=self.tokens)

    async def aacquire(self, *, blocking: bool = True) -> bool:
        return await self.shared.aacquire(blocking=blocking, tokens=self.tokens)


_SCHEMA_KEYS = ("tools", "functions")


def _schema_defaults(model: BaseChatModel) -> dict[str, Any]:
    """Only these adapters merge model_kwargs into the request before call kwargs."""
    defaults = getattr(model, "model_kwargs", None)
    if not defaults or not any(key in defaults for key in _SCHEMA_KEYS):
        return {}
    if isinstance(model, BaseChatOpenAI):
        return defaults
    from langchain_anthropic import ChatAnthropic

    return defaults if isinstance(model, ChatAnthropic) else {}


class _DeferredFunctions:
    """A Gemini binding can select a previously ignored iterator via tools=[]."""

    def __init__(self, functions: Iterator):
        self._functions: Iterator | list = functions
        self._lock = threading.Lock()

    def __iter__(self) -> Iterator:
        with self._lock:
            if isinstance(self._functions, Iterator):
                self._functions = list(self._functions)
            return iter(self._functions)


def _materialize_schemas(params: dict[str, Any]) -> None:
    for key in _SCHEMA_KEYS:
        if isinstance(params.get(key), Iterator):
            params[key] = list(params[key])


def _reusable_schemas(method: Callable) -> Callable:
    """Expand one-shot arguments before LangChain stores or fans out kwargs."""

    @wraps(method)
    def call(self: BaseChatModel, *args: Any, **kwargs: Any) -> Any:
        if isinstance(kwargs.get("functions"), Iterator) and self._llm_type == "chat-google-generative-ai" and kwargs.get("tools"):
            kwargs["functions"] = _DeferredFunctions(kwargs["functions"])
        _materialize_schemas(kwargs)
        return method(self, *args, **kwargs)

    return markcoroutinefunction(call) if iscoroutinefunction(method) else call


def _copy_payload(value: Any, leaf: Callable | None = None) -> Any:
    """Detach JSON containers without deep-copying arbitrary runtime objects."""
    if isinstance(value, dict):
        return {key: _copy_payload(item, leaf) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_payload(item, leaf) for item in value]
    if isinstance(value, tuple):
        return tuple(_copy_payload(item, leaf) for item in value)
    return leaf(value) if leaf else value


def _snapshot_message(message: BaseMessage) -> BaseMessage:
    fields = ("content", "additional_kwargs", "response_metadata", "tool_calls", "invalid_tool_calls")
    return message.model_copy(update={key: _copy_payload(getattr(message, key)) for key in fields if hasattr(message, key)})


def _represented_calls(message: AIMessage) -> Counter:
    """Index the tool arguments already counted as content, once per occurrence."""
    covered = Counter()
    if not isinstance(message.content, list):
        return covered
    for block in message.content:
        match block:
            case {"type": "tool_use", "input": args} | {"type": "tool_call" | "invalid_tool_call", "args": args}:
                call_id = block.get("id")
            case {"type": "function_call", "arguments": args}:
                call_id = block.get("call_id") if message.tool_calls or message.invalid_tool_calls else None
                if message.tool_calls and isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except (ValueError, RecursionError):
                        pass
            case _:
                continue
        covered[call_id, block.get("name"), json.dumps(args, sort_keys=True)] += 1
    return covered


def _message_for_estimate(message: BaseMessage) -> BaseMessage:
    """Count assistant calls missing from content without changing the provider input."""
    if not isinstance(message, AIMessage):
        return message
    if isinstance(message.content, str) and message.tool_calls and not message.invalid_tool_calls:
        return message  # LangChain already counts these calls.

    calls = [*message.tool_calls]
    # Parser errors are local. Only the original arguments go on the wire.
    calls.extend({key: call.get(key) for key in ("id", "name", "args")} for call in message.invalid_tool_calls)
    if not calls:
        function = message.additional_kwargs.get("function_call")
        if not isinstance(function, dict):
            return message
        calls.append({"name": function.get("name"), "args": function.get("arguments")})

    # LangChain skips structured calls for list content. A partial or stale
    # block must not hide a call with the same ID but different arguments.
    covered = _represented_calls(message)
    missing = []
    for call in calls:
        if not covered:
            missing.append(call)
            continue
        signature = (call.get("name"), json.dumps(call.get("args"), sort_keys=True))
        key = (call.get("id"), *signature)
        if not covered[key]:
            key = (None, *signature)  # Some blocks omit the call ID.
        if covered[key]:
            covered[key] -= 1
        else:
            missing.append(call)
    if not missing:
        return message
    # Use LangChain's string-content repr and preserve per-message rounding.
    blocks = message.content if isinstance(message.content, list) else [message.content]
    return message.model_copy(update={"content": [*blocks, repr(missing)]})


def _snapshot_tool(tool: Any) -> Any:
    if isinstance(tool, BaseTool):
        return tool.model_copy(update={"args_schema": _copy_payload(tool.args_schema, _snapshot_tool)})
    if isinstance(tool, BaseModel):
        # Keep native declaration types and share opaque resources such as callbacks.
        return tool.model_copy(update={key: _copy_payload(value, _snapshot_tool) for key, value in tool if value is not None})
    return tool


def _tool_schemas(tools: list[Any]) -> list[Any]:
    return [tool.model_dump(mode="json", exclude_none=True) if isinstance(tool, BaseModel) and not isinstance(tool, BaseTool) else tool for tool in tools]


def _snapshot_schemas(model: BaseChatModel, kwargs: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Keep call arguments separate from defaults that the adapter merges later."""
    if model._llm_type == "chat-google-generative-ai":
        # Gemini chooses the first nonempty argument before formatting. Never
        # let an empty conversion expose an uncounted fallback at dispatch.
        for key in _SCHEMA_KEYS:
            if kwargs.get(key) is None:
                continue
            kwargs[key] = _copy_payload(list(kwargs[key]))
            if not kwargs[key]:
                continue
            declarations = _copy_payload(model._format_tools(**{key: kwargs[key]}), _snapshot_tool)
            kwargs[key] = declarations
            if key == "tools":
                kwargs.pop("functions", None)
                # Preserve disable_streaming="tool_calling" without retaining
                # the caller's mutable empty declaration sequence.
                if not declarations:
                    kwargs[key] = [{"function_declarations": []}]
            return declarations, {}
        return [], {}

    defaults = _schema_defaults(model)
    provider_defaults = {}
    tools = []
    for key in _SCHEMA_KEYS:
        values = kwargs.get(key, defaults.get(key))
        if values is not None:
            snapshot = _copy_payload(list(values), _snapshot_tool)
            if key in kwargs:
                kwargs[key] = snapshot
            else:
                provider_defaults[key] = snapshot
            tools.extend(snapshot)
    return tools, provider_defaults


def _for_request(model: BaseChatModel, messages: list[BaseMessage], kwargs: dict[str, Any]) -> tuple[BaseChatModel, list[BaseMessage]]:
    limiter = model.rate_limiter
    if isinstance(limiter, _WeightedAdmission):
        return model, messages  # stream/astream fell back to invoke/ainvoke on the request copy.
    if not isinstance(limiter, RequestAdmission):
        raise AdmissionError("Missing shared token admission policy.")
    messages = [_snapshot_message(message) for message in messages]
    tools, provider_defaults = _snapshot_schemas(model, kwargs)
    schemas = tools
    try:
        schemas = _tool_schemas(tools)
        estimate = count_tokens_approximately((_message_for_estimate(message) for message in messages), tools=schemas)
    except (TypeError, ValueError, NotImplementedError):
        # Unknown message blocks or non-JSON provider schemas. Keep the same
        # four-character heuristic without logging or changing the request.
        estimate = math.ceil((len(repr(messages)) + len(repr(schemas))) / 4)
    tokens = max(1, estimate + limiter.config.output_reserve_tokens)
    request = model.model_copy(update={"rate_limiter": _WeightedAdmission(limiter, tokens)})
    if hasattr(type(model), "__del__"):
        request._admission_owner = model
    if provider_defaults:
        request.model_kwargs = {**model.model_kwargs, **provider_defaults}
        if isinstance(model, BaseChatOpenAI):
            # MindIE selects streaming from explicit tools alone. Let OpenAI
            # adapters merge defaults themselves on the request copy.
            return request, messages
    # Run stateful providers on the original instance, including Anthropic
    # with its lazy SDK clients. Supply its defaults after stream selection.
    for name in ("_generate", "_agenerate", "_stream", "_astream", "_iter_v2_events", "_aiter_v2_events"):
        if hasattr(model, name):
            method = getattr(model, name)
            setattr(request, name, partial(method, **provider_defaults) if provider_defaults else method)
    return request, messages


def _weighted_stream(method: Callable) -> Callable:
    @wraps(method)
    def stream(self: BaseChatModel, input: LanguageModelInput, *args: Any, **kwargs: Any) -> Any:
        request, messages = _for_request(self, self._convert_input(input).to_messages(), kwargs)
        return method(request, messages, *args, **kwargs)

    return stream


@cache
def with_token_admission(model_class: type[BaseChatModel]) -> type[BaseChatModel]:
    """Bind one weight per prompt at the six LangChain rate-limiter call sites.

    Keep provider inheritance and the original shared limiter for retry setup
    and 429 feedback. Only a shallow copy ever sees the per-request weight.
    """

    class TokenAwareModel(model_class):
        __module__ = model_class.__module__

        def model_post_init(self, context: Any) -> None:
            super().model_post_init(context)
            _materialize_schemas(_schema_defaults(self))

        if hasattr(model_class, "__del__"):

            def __del__(self) -> None:
                # Weighted copies borrow the owner's clients. Only the original
                # model may run provider cleanup (e.g. both Gemini transports).
                if "_admission_owner" not in self.__dict__:
                    super().__del__()

        bind = _reusable_schemas(model_class.bind)
        generate = _reusable_schemas(model_class.generate)
        agenerate = _reusable_schemas(model_class.agenerate)
        batch = _reusable_schemas(model_class.batch)
        abatch = _reusable_schemas(model_class.abatch)
        batch_as_completed = _reusable_schemas(model_class.batch_as_completed)
        abatch_as_completed = _reusable_schemas(model_class.abatch_as_completed)

        def _get_llm_string(self, stop: list[str] | None = None, **kwargs: Any) -> str:
            # The serialized model can be cached across default changes, and
            # Gemini's repr abbreviates lists after five declarations.
            defaults = _schema_defaults(self)
            for key in _SCHEMA_KEYS:
                if key in defaults:
                    kwargs.setdefault(key, defaults[key])
            if self._llm_type == "chat-google-generative-ai":
                key = "tools" if kwargs.get("tools") else "functions"
                if kwargs.get(key):
                    kwargs[key] = _tool_schemas(kwargs[key])
            return super()._get_llm_string(stop=stop, **kwargs)

        def _generate_with_cache(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
            request, messages = _for_request(self, messages, kwargs)
            return model_class._generate_with_cache(request, messages, *args, **kwargs)

        async def _agenerate_with_cache(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
            request, messages = _for_request(self, messages, kwargs)
            return await model_class._agenerate_with_cache(request, messages, *args, **kwargs)

        stream = _weighted_stream(model_class.stream)
        astream = _weighted_stream(model_class.astream)
        if hasattr(model_class, "_chat_model_stream_v3"):
            _chat_model_stream_v3 = _weighted_stream(model_class._chat_model_stream_v3)
            _achat_model_stream_v3 = _weighted_stream(model_class._achat_model_stream_v3)

    # LangChain uses the class name in cache keys and tracing.
    TokenAwareModel.__name__ = model_class.__name__
    return TokenAwareModel


_registry_lock = threading.Lock()
_registry: dict[tuple[str, str], RequestAdmission] = {}


def get_request_admission(model_name: str, config: RequestAdmissionConfig) -> RequestAdmission:
    # Explicit group names never collide with implicit model names. Operator
    # configuration determines the finite set; no user IDs or secrets are keys.
    key = ("group", config.group) if config.group else ("model", model_name)
    with _registry_lock:
        existing = _registry.get(key)
        if existing is not None:
            if existing.config != config:
                raise ValueError("Model request admission policy changed or conflicts within a shared group; align settings and restart the Gateway.")
            return existing
        limiter = RequestAdmission(config)
        _registry[key] = limiter
        return limiter
