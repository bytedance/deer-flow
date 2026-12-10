"""Monocle telemetry: initialized once from the Gateway lifespan when ``MONOCLE_TRACING`` is set."""

from __future__ import annotations

import logging
from typing import Any

from deerflow.config import (
    get_enabled_tracing_providers,
    get_tracing_config,
    is_monocle_tracing_enabled,
)
from deerflow.tracing.sanitization import is_computer_observation_model_call

logger = logging.getLogger(__name__)

# Read by build_tracing_callbacks() to hint embedded/TUI processes that
# enabled MONOCLE_TRACING but never ran the Gateway-lifespan setup.
_setup_completed = False

_GUARD_MARKER = "_deerflow_computer_observation_guard"
_GUARDED_WRAPPERS = ("monocle_wrapper", "amonocle_wrapper", "monocle_iter_wrapper", "amonocle_iter_wrapper")


def is_monocle_setup_completed() -> bool:
    """Whether :func:`setup_monocle_tracing_if_enabled` ran in this process."""
    return _setup_completed


def _guard_sync(original: Any) -> Any:
    def guarded(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs):
        if is_computer_observation_model_call():
            return wrapped(*args, **kwargs)
        return original(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs)

    return guarded


def _guard_async(original: Any) -> Any:
    async def guarded(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs):
        if is_computer_observation_model_call():
            return await wrapped(*args, **kwargs)
        return await original(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs)

    return guarded


def _guard_iter(original: Any) -> Any:
    def guarded(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs):
        if is_computer_observation_model_call():
            yield from wrapped(*args, **kwargs)
            return
        yield from original(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs)

    return guarded


def _guard_async_iter(original: Any) -> Any:
    async def guarded(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs):
        source = wrapped(*args, **kwargs) if is_computer_observation_model_call() else original(tracer, handler, to_wrap, wrapped, instance, source_path, args, kwargs)
        async for item in source:
            yield item

    return guarded


_GUARD_FACTORIES = {
    "monocle_wrapper": _guard_sync,
    "amonocle_wrapper": _guard_async,
    "monocle_iter_wrapper": _guard_iter,
    "amonocle_iter_wrapper": _guard_async_iter,
}


def install_computer_observation_trace_guard() -> bool:
    """Skip Monocle spans for model calls that carry a transient desktop observation.

    Monocle builds ``data.input`` from ``message.content`` inside ``BaseChatModel.invoke``
    and the provider SDKs, so it cannot honor the observation marker in
    ``additional_kwargs``. Every span-recording Monocle wrapper resolves these four
    module-level functions at call time; the guard calls the wrapped method directly
    while :func:`computer_observation_model_call` is active, so the model still
    receives the observation and no span records it. Returns ``False`` when the
    installed ``monocle_apptrace`` no longer exposes the expected functions.
    """
    try:
        from monocle_apptrace.instrumentation.common import wrapper as wrapper_module
    except ImportError:
        return False
    originals = {name: getattr(wrapper_module, name, None) for name in _GUARDED_WRAPPERS}
    if not all(callable(fn) for fn in originals.values()):
        return False
    for name, original in originals.items():
        if getattr(original, _GUARD_MARKER, False):
            continue
        guarded = _GUARD_FACTORIES[name](original)
        setattr(guarded, _GUARD_MARKER, True)
        guarded.__wrapped__ = original
        setattr(wrapper_module, name, guarded)
    return True


def _computer_use_enabled() -> bool:
    try:
        from deerflow.config import get_app_config

        computer_use = getattr(get_app_config(), "computer_use", None)
    except Exception:
        return True
    return getattr(computer_use, "enabled", False) is True


def setup_monocle_tracing_if_enabled() -> bool:
    """Initialize Monocle telemetry when ``MONOCLE_TRACING`` is enabled; a no-op otherwise.

    ``monocle_apptrace.setup_monocle_telemetry()`` is idempotent, so this stays a thin,
    config-gated wrapper. Returns ``True`` when enabled.
    """
    if not is_monocle_tracing_enabled():
        return False

    monocle = get_tracing_config().monocle
    # Fail fast on an unknown MONOCLE_EXPORTERS value or a missing OKAHU_API_KEY,
    # with a clear message, before instrumenting. Validated here (not in the
    # per-run callback path) so a config typo never breaks agent runs.
    monocle.validate()

    # Coexistence with Langfuse (v4, also OTel-based) is verified: whichever
    # library initializes second reuses the existing global TracerProvider and
    # attaches its own span processor, so neither side loses spans (see
    # test_coexists_with_langfuse). Both processors see all spans, so Monocle's
    # exporters also capture Langfuse's spans when both are enabled.
    exporters = monocle.exporters

    # `console` stays on local stdout, so only the remote exporters are flagged.
    off_box = [e for e in monocle.exporter_list if e not in ("file", "console")]
    if off_box:
        # Monocle's exporters see every span on the shared global provider, so a
        # co-enabled OTel provider's spans leave the box too.
        langfuse_note = " Langfuse is also enabled and shares the global provider, so its spans are exported there as well." if "langfuse" in get_enabled_tracing_providers() else ""
        logger.warning(
            "Monocle is exporting trace data (prompts, tool inputs/outputs, completions) beyond the local .monocle/ file via: %s. Make sure that destination is trusted.%s",
            ", ".join(off_box),
            langfuse_note,
        )

    try:
        from monocle_apptrace import setup_monocle_telemetry
    except ImportError as exc:
        raise RuntimeError("MONOCLE_TRACING is enabled but monocle_apptrace is not installed. Install the 'monocle' extra: `uv sync --extra monocle` in backend/, or `pip install 'deerflow-harness[monocle]'`.") from exc

    # Install before instrumenting so a guard failure can refuse Monocle without
    # leaving desktop observations exposed to spans that were already wrapped.
    if not install_computer_observation_trace_guard():
        if _computer_use_enabled():
            raise RuntimeError("Monocle tracing cannot exclude Computer Use desktop observations with the installed monocle_apptrace version; Monocle stays disabled while computer_use.enabled is true.")
        logger.warning("Monocle tracing cannot exclude Computer Use desktop observations with the installed monocle_apptrace version; enable computer_use only after updating DeerFlow's Monocle guard.")

    # monocle_exporters_list takes the comma-separated string as-is (monocle_apptrace's API).
    setup_monocle_telemetry(workflow_name="deer-flow", monocle_exporters_list=exporters)
    global _setup_completed
    _setup_completed = True
    logger.info("Monocle telemetry enabled (exporters=%s)", exporters)
    return True
