"""Sanitization helpers to keep transient desktop observations out of model traces."""

from __future__ import annotations

import inspect
import threading
import weakref
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from weakref import WeakKeyDictionary

from langchain_core.messages import BaseMessage

_SANITIZED_CALLBACK_CLASSES: WeakKeyDictionary[type[Any], weakref.ref[type[Any]]] = WeakKeyDictionary()
_SANITIZED_CALLBACK_LOCK = threading.Lock()
_MARKER_KEY: str | None = None
_COMPUTER_OBSERVATION_MODEL_CALL: ContextVar[bool] = ContextVar("deerflow_computer_observation_model_call", default=False)


@contextmanager
def computer_observation_model_call() -> Iterator[None]:
    """Mark the enclosed model call as carrying a transient computer observation.

    Tracers that cannot filter messages by ``additional_kwargs`` (Monocle records
    ``message.content`` from inside ``BaseChatModel.invoke`` and the provider SDK)
    skip spans while this marker is set.
    """
    token = _COMPUTER_OBSERVATION_MODEL_CALL.set(True)
    try:
        yield
    finally:
        _COMPUTER_OBSERVATION_MODEL_CALL.reset(token)


def is_computer_observation_model_call() -> bool:
    """Return True inside :func:`computer_observation_model_call`."""
    return _COMPUTER_OBSERVATION_MODEL_CALL.get()


def _get_computer_observation_marker_key() -> str:
    global _MARKER_KEY
    if _MARKER_KEY is None:
        from deerflow.computer.middleware import COMPUTER_OBSERVATION_MARKER_KEY

        _MARKER_KEY = COMPUTER_OBSERVATION_MARKER_KEY
    return _MARKER_KEY


def is_computer_observation_message(message: object) -> bool:
    """Return True if *message* is tagged as a transient computer observation."""
    marker_key = _get_computer_observation_marker_key()
    if isinstance(message, BaseMessage):
        additional_kwargs = message.additional_kwargs
        return isinstance(additional_kwargs, Mapping) and additional_kwargs.get(marker_key) is True
    if isinstance(message, Mapping):
        additional_kwargs = message.get("additional_kwargs")
        if isinstance(additional_kwargs, Mapping) and additional_kwargs.get(marker_key) is True:
            return True
        kwargs = message.get("kwargs")
        if isinstance(kwargs, Mapping):
            nested_additional_kwargs = kwargs.get("additional_kwargs")
            if isinstance(nested_additional_kwargs, Mapping) and nested_additional_kwargs.get(marker_key) is True:
                return True
    return False


def strip_computer_observation_batches(messages: list[list[Any]]) -> list[list[Any]]:
    """Return fresh message batches with computer observation messages removed."""
    return [[msg for msg in batch if not is_computer_observation_message(msg)] for batch in messages]


def make_sanitizing_callback_class(base_cls: type[Any]) -> type[Any]:
    """Return a subclass of *base_cls* that strips computer observations on chat model start."""
    if getattr(base_cls, "_deerflow_sanitizes_computer_observations", False):
        return base_cls

    with _SANITIZED_CALLBACK_LOCK:
        cached_ref = _SANITIZED_CALLBACK_CLASSES.get(base_cls)
        if cached_ref is not None:
            cached_cls = cached_ref()
            if cached_cls is not None:
                return cached_cls

        if inspect.iscoroutinefunction(getattr(base_cls, "on_chat_model_start", None)):

            class _SanitizingAsyncCallback(base_cls):  # type: ignore[misc, valid-type]
                _deerflow_sanitizes_computer_observations = True

                async def on_chat_model_start(
                    self,
                    serialized: Any,
                    messages: list[list[Any]],
                    *args: Any,
                    **kwargs: Any,
                ) -> Any:
                    return await super().on_chat_model_start(
                        serialized,
                        strip_computer_observation_batches(messages),
                        *args,
                        **kwargs,
                    )

            sanitized_cls: type[Any] = _SanitizingAsyncCallback
        else:

            class _SanitizingCallback(base_cls):  # type: ignore[misc, valid-type]
                _deerflow_sanitizes_computer_observations = True

                def on_chat_model_start(
                    self,
                    serialized: Any,
                    messages: list[list[Any]],
                    *args: Any,
                    **kwargs: Any,
                ) -> Any:
                    return super().on_chat_model_start(
                        serialized,
                        strip_computer_observation_batches(messages),
                        *args,
                        **kwargs,
                    )

            sanitized_cls = _SanitizingCallback

        sanitized_cls.__name__ = f"Sanitizing{base_cls.__name__}"
        sanitized_cls.__qualname__ = f"Sanitizing{base_cls.__qualname__}"
        _SANITIZED_CALLBACK_CLASSES[base_cls] = weakref.ref(sanitized_cls)
        return sanitized_cls
