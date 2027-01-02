"""Memory manager contract + pluggable backend factory.

This module is the shared, backend-agnostic core of the memory package. It
defines the :class:`MemoryManager` interface (9 methods) that every backend
implements, plus a singleton :func:`get_memory_manager` factory that resolves
the active backend from ``MemoryConfig.manager_class``.

Swap backend = drop a ``backends/<name>/`` folder exposing ``MANAGER_CLASS``
and set ``manager_class: <name>``. Nothing else in deer-flow changes.

Scope note: this phase is *pluggable only*, not black-box. Agent-side
conventions (``enabled`` gating at call sites, ``<memory>`` wrapping in
``_get_memory_context``) stay where they are; they are backend-agnostic and
do not impede pluggability.
"""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import logging
import os
import sys
import threading
import time
from abc import abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from deerflow.config.memory_config import get_memory_config

logger = logging.getLogger(__name__)

# Backend packages live in <this dir>/backends/<name>/.
_BACKENDS_DIR = Path(__file__).parent / "backends"
# Sentinel attribute each backend's __init__ exposes (a MemoryManager subclass).
_MANAGER_CLASS_ATTR = "MANAGER_CLASS"

# Singleton instance + backend-registry cache (reset together by reset_memory_manager).
# _manager_lock guards get_memory_manager()'s double-checked init (multi-threaded).
_memory_manager: MemoryManager | None = None
_backends_cache: dict[str, type[MemoryManager]] | None = None
_manager_lock = threading.Lock()
# Signature of the host judging config the cached manager's judge was built
# from. ``memory.*`` is documented as hot-reloadable, but the manager singleton
# (and its injected judge) is constructed once; this lets get_memory_manager()
# rebuild only the judge when memory.prescreen / memory.signal_classification
# changes. None = no manager built yet (or reset).
_memory_judge_signature: str | None = None
# Model set the cached manager's host LLM is armed for. Managed models merge into
# the app config after the YAML load, so a model added from Settings never edits
# config.yaml; comparing the merged set lets get_memory_manager() re-arm the host
# LLM without a restart. Three states, because the gate is the backend's need and
# not "the config lists no models":
#   None -> the backend still needs a host model, so the next lookup re-checks;
#   ()   -> the backend owns a model (or the host model was never its job);
#   tuple-> armed for this model set, no further checks (a key rotation needs a
#           restart, which keeps the merged-config read off the per-turn path).
_memory_model_armed_signature: tuple[str, ...] | None = None
# Failed re-arm attempts: one monotonic deadline per model set that failed (or
# _UNREADABLE). A broken entry must not rebuild and log a traceback on every
# memory call, but a *different* model set -- typically the repaired one -- is a
# new failure surface and is retried on the next lookup. Keeping a deadline per
# set rather than one for the most recent failure is what makes the window
# survive an operator switching catalogs: A -> B -> A must not reopen A's window
# early just because B failed in between. Expired deadlines are pruned on write
# and the map is capped, because the keys come from operator-controlled config.
_memory_model_failures: dict[object, float] = {}
_UNREADABLE = object()
_MODEL_REBUILD_RETRY_SECONDS = 60.0
_MAX_MODEL_FAILURE_SETS = 32
# A lookup whose backend is retired by ``reset_memory_manager()`` re-reads the
# singleton and retries. Bounded so a reset storm cannot repeat the judge refresh
# and the client build once per reset on a thread that holds no lock; the lookup
# then serves the current instance unrefreshed.
_LOOKUP_REFRESH_ATTEMPTS = 3


def context_query_kwargs(get_context: Callable[..., str], query: str | None) -> dict[str, str | None]:
    """Pass the optional hint only when a backend accepts that keyword.

    Older plugins need no signature change. An uninspectable callable keeps
    the old call contract; backend TypeErrors must never trigger a retry.
    """
    if query is None:
        return {}
    try:
        parameters = inspect.signature(get_context).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD or (parameter.name == "query" and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)) for parameter in parameters):
        return {"query": query}
    return {}


def confirm_expectation_kwargs(
    confirm_fact: Callable[..., Any],
    *,
    expected_revision: int | None = None,
    expected_content: str | None = None,
) -> dict[str, Any]:
    """Return the displayed fact identity as keywords for ``confirm_fact``.

    Callers that omit both fields keep the previous ID-only contract. A supplied
    field the backend cannot accept, or whose signature cannot be inspected,
    raises ``NotImplementedError`` so the precondition is never dropped silently.
    """
    candidates: dict[str, Any] = {}
    if expected_revision is not None:
        candidates["expected_revision"] = expected_revision
    if expected_content is not None:
        candidates["expected_content"] = expected_content
    if not candidates:
        return {}
    try:
        parameters = inspect.signature(confirm_fact).parameters
    except (TypeError, ValueError) as exc:
        raise NotImplementedError("confirm_fact signature cannot be inspected for expected fields") from exc
    accepts_var_keyword = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    for name in candidates:
        parameter = parameters.get(name)
        if not accepts_var_keyword and (parameter is None or parameter.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)):
            raise NotImplementedError(f"confirm_fact does not support {name}")
    return candidates


class MemoryCallbacks:
    """Observability hooks for memory backends. Default implementations are
    no-ops; override the ones you need. The pre-LLM-call hook
    ``on_memory_llm_call`` mutates ``invoke_config`` before the LLM call so a
    tracer (e.g. langfuse) emits a span at the LLM boundary. (More hooks --
    post-extract / search / inject / error -- can be added when callers need
    them.)"""

    def on_memory_llm_call(
        self,
        invoke_config: dict[str, Any],
        *,
        thread_id: str | None,
        user_id: str | None,
        trace_id: str | None,
        model_name: str | None,
    ) -> None:
        """Pre-LLM-call: mutate ``invoke_config`` (e.g. merge trace metadata)
        before the backend invokes the model. Default: no-op."""

    def on_memory_llm_result(
        self,
        invoke_config: dict[str, Any],
        *,
        prompt: Any,
        response: Any,
        error: BaseException | None,
        duration_ms: float,
        model_name: str | None,
    ) -> None:
        """Post-LLM-call hook for host-owned observation. Default: no-op.

        This callback keeps the vendorable DeerMem backend independent from
        DeerFlow's extension API. It is invoked for both provider success and
        failure, and backend callers isolate exceptions raised by an
        implementation.
        """


class MemoryManagerError(RuntimeError):
    """Backend-neutral base error exposed at the MemoryManager boundary."""


class MemoryDuplicateFactIdError(ValueError):
    """A memory import contains more than one record for the same fact ID."""


class MemoryReadError(MemoryManagerError):
    """A required memory read failed, so callers must not continue without it."""


class MemoryConflictError(MemoryManagerError):
    """The requested write lost an optimistic-concurrency race."""


class MemoryCorruptionError(MemoryManagerError):
    """Persisted memory cannot be read safely."""


class MemoryManager(BaseModel):
    """Backend-neutral memory manager contract.

    A pydantic ``BaseModel`` (not a bare ``ABC``) so the contract gains field
    validation + serialization for free and shares the pydantic v2 type system
    with backend configs (e.g. ``DeerMemConfig``). Subclasses still MUST
    implement the ``@abstractmethod``s -- pydantic's ``ModelMetaclass`` derives
    from ``ABCMeta``, so unimplemented abstractmethods raise ``TypeError`` at
    instantiation (memory is persistent state; a backend missing ``add`` /
    ``get_context`` is a severe bug, caught at construction). Backend-private
    dependencies (storage / llm / queue / ...) are NOT fields -- they are
    ``PrivateAttr`` set in ``model_post_init`` (or ``from_config``), kept out of
    validation / serialization.

    Memories are bucketed per ``(agent_name, user_id)``; ``thread_id`` aligns
    with the deer-flow conversation thread. The contract is deliberately
    neutral so a third-party memory system can be adapted without deer-flow
    code changes:

    - :meth:`get_context` returns plain injection text; the *format* is the
      implementation's own choice and is NOT part of the contract (DeerMem
      does load + ``format_memory_for_injection``; another backend may do
      its own search + formatting).
    - :meth:`add` / :meth:`add_nowait` take raw conversation messages; any
      filtering / correction-/reinforcement-detection is the implementation's
      private concern (not on the contract).
    - No facts-model assumption: a backend need not store "facts" at all.

    Methods are tiered: tier-1 (``add`` / ``get_context``) are ``@abstractmethod``;
    tier-2 management ops and tier-3 optional hooks carry defaults (``raise
    NotImplementedError`` or a no-op) so a backend implements only what it
    supports. ``delete_memory`` / ``export_memory`` are dead contract (zero
    callers; ``/memory/export`` routes via ``get_memory``) kept available via the
    default raise.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Backend-private config (factory passes it through). Backends that need to
    # parse it (DeerMem -> DeerMemConfig) do so in model_post_init / from_config.
    # None is coerced to {} so zero-config ``Backend(backend_config=None)`` stays
    # valid (BaseModel would otherwise reject None for a dict field).
    backend_config: dict[str, Any] = Field(default_factory=dict)
    # Operation mode mirrors host ``MemoryConfig.mode`` ("middleware" | "tool");
    # the factory passes ``cfg.mode``. The invariant validator requires
    # tool-mode backends to support search.
    mode: Literal["middleware", "tool"] = "middleware"
    # Observability callbacks (optional; a ``MemoryCallbacks`` instance). The
    # factory injects ``LangfuseMemoryCallbacks`` so memory-LLM calls surface in
    # langfuse; None = no callbacks (direct construction / standalone). Backends
    # pass this to their LLM path and call ``on_memory_llm_call`` before invoke.
    callbacks: MemoryCallbacks | None = None

    @field_validator("backend_config", mode="before")
    @classmethod
    def _coerce_backend_config(cls, value: Any) -> dict[str, Any]:
        """Accept None (zero-config) as an empty dict; leave dicts untouched."""
        return value or {}

    # Search capability flag (ClassVar, not a field): set True iff the backend
    # overrides search(). The invariant validator checks the flag MATCHES whether
    # search() is actually overridden (type(self).search is not MemoryManager.search),
    # so the two can't drift -- required for mode="tool" (the agent calls
    # memory_search in tool mode, so a non-search backend is a misconfiguration
    # that fails fast at instantiation rather than silently returning empty
    # results). Default False: a new backend must explicitly opt in to tool mode.
    supports_search: ClassVar[bool] = False
    # Opt-in capability for Gateway management calls that name an agent scope.
    # The HTTP layer rejects a scoped read/write unless the backend declares
    # this flag, because accepting ``agent_name`` in a Python signature does
    # not prove that an adapter actually binds storage and mutations to it.
    # Backends that leave it False retain the unscoped management API and get
    # an explicit 501 for scoped management instead of silently operating on
    # the user's default/global bucket.
    supports_agent_scoped_management: ClassVar[bool] = False
    # Backends that rely on conversation-level extraction instead of fact CRUD
    # can retain MemoryMiddleware writes while tool mode supplies query-aware
    # search. Most backends keep tool mode fully model-directed.
    requires_passive_writes_in_tool_mode: ClassVar[bool] = False

    @classmethod
    def read_failures_are_fatal_for_config(
        cls,
        backend_config: dict[str, Any] | None,
    ) -> bool:
        """Honor legacy fail_closed using only in-memory config; do not perform I/O."""

        failure_policy = backend_config.get("failure_policy") if isinstance(backend_config, dict) else None
        return isinstance(failure_policy, dict) and failure_policy.get("read") == "fail_closed"

    @property
    def read_failures_are_fatal(self) -> bool:
        """Whether caller-owned timeouts must abort instead of degrading.

        Backends that require memory context override the class-level config
        resolver so this remains available before or after manager creation.
        The default honors legacy ``fail_closed``; other settings are permissive
        unless the backend overrides the config resolver.
        """

        return type(self).read_failures_are_fatal_for_config(self.backend_config)

    @model_validator(mode="after")
    def _check_invariants(self) -> MemoryManager:
        """Cross-field invariants every backend must satisfy at instantiation.

        Fires on the factory path AND when a backend is constructed directly
        (bypassing the factory), since it lives on the base model. DeerMem-private
        invariants (e.g. storage_path is a directory) stay on ``DeerMemConfig``.

        ``supports_search`` (ClassVar flag) must match whether ``search()`` is
        actually overridden, so the declarative flag can't drift from the
        implementation -- a backend that overrides ``search()`` but forgets
        ``supports_search = True`` (or sets the flag without overriding) is a bug
        caught at instantiation, not a misleading tool-mode rejection or a runtime
        ``NotImplementedError`` on the first ``memory_search`` call.
        """
        search_overridden = type(self).search is not MemoryManager.search
        if type(self).supports_search != search_overridden:
            raise ValueError(
                f"{type(self).__name__}.supports_search={type(self).supports_search} "
                f"is inconsistent with search(): search() is "
                f"{'overridden' if search_overridden else 'inherited (not implemented)'}. "
                f"Set supports_search={search_overridden} on the backend to match."
            )
        if self.mode == "tool" and not search_overridden:
            raise ValueError(
                f"memory mode='tool' requires a backend that implements search(), but {type(self).__name__} does not override search(). Use mode='middleware' or a backend that overrides search() (and sets supports_search=True)."
            )
        return self

    # ── Tier 1: @abstractmethod ─────────────────────────────────────────
    # Every backend MUST implement these (write + read-inject are the backend's
    # fundamental duties). Missing one is a severe bug (memory is persistent
    # state) -- @abstractmethod catches it at instantiation. noop implements
    # them as no-op / "".
    @abstractmethod
    def add(
        self,
        thread_id: str,
        messages: list[Any],
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Queue a conversation for memory update (debounced, asynchronous).

        Args:
            thread_id: Conversation thread id.
            messages: Raw conversation messages; the implementation filters
                to user inputs + final assistant responses itself.
            agent_name: Per-agent bucket; ``None`` = global memory.
            user_id: Per-user bucket.
            trace_id: Request trace id captured for memory-LLM tracing.
        """

    @abstractmethod
    def get_context(
        self,
        user_id: str | None,
        *,
        agent_name: str | None = None,
        thread_id: str | None = None,
        query: str | None = None,
    ) -> str:
        """Return injection-ready memory text for the given bucket.

        ``query`` is an optional current-turn query hint. Backends that
        support query-aware ranking (DeerMem with
        ``retrieval_relevance_enabled``) may rank injected facts against it;
        other backends ignore it. ``None`` must preserve legacy behavior.

        Implementations load their memory and format it however they choose;
        the returned string is injected verbatim by call sites. Format
        parameters are the backend's own private config (received via
        ``backend_config`` at construction), NOT a host config on this method.

        The returned text lands in element-text position of the lead-agent
        ``<memory>`` block, so implementations must HTML-escape ``<``, ``>`` and
        ``&`` in any stored/remote value they render (e.g.
        ``html.escape(value, quote=False)``); otherwise a value like
        ``</memory>`` closes the block. DeerMem does this in
        ``deermem/core/prompt.py`` (see #4097); the bundled remote backends do it
        in their own formatters.

        Backends configured to tolerate read failures return an empty string.
        Backends configured to require memory context raise
        :class:`MemoryReadError`, which callers must propagate, and expose
        ``read_failures_are_fatal`` so caller-owned timeouts preserve the same
        policy before a backend call returns.
        """

    # ── Tier 2: management ops with defaults ────────────────────────────
    # A backend that does not support an operation inherits the default (raise
    # ``NotImplementedError``) instead of having to write the raise. ``add_nowait``
    # defaults to delegating to ``add`` (a backend without a debounce queue has no
    # "immediate" vs "queued" distinction); ``shutdown_flush`` defaults to True (a
    # backend without a buffer has nothing to drain) so the host can call it
    # unconditionally. ``delete_memory`` / ``export_memory`` are dead contract
    # (zero callers; /memory/export routes via get_memory) -- the default raise
    # keeps them available without forcing backends to implement.
    def add_nowait(
        self,
        thread_id: str,
        messages: list[Any],
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """Queue a conversation for *immediate* memory update (emergency flush).

        Used right before summarization removes messages from state, so the
        content is captured instead of lost. Default: delegate to :meth:`add`
        (backends without a debounce queue override to enqueue with nowait
        priority).
        """
        self.add(thread_id, messages, agent_name=agent_name, user_id=user_id)

    def search(
        self,
        query: str,
        top_k: int = 5,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search the bucket's memory for facts matching ``query``; return up to
        ``top_k`` ranked by relevance. ``category`` (optional) filters BEFORE the
        ``top_k`` slice so a category-scoped search is not starved by other
        categories' higher-ranked facts. Default: unsupported (raise); backends
        with retrieval override AND set ``supports_search = True`` (required for
        ``mode='tool'``)."""
        raise NotImplementedError(f"search not supported by {type(self).__name__}")

    def get_memory(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Return the full memory document for the bucket. Default: unsupported."""
        raise NotImplementedError(f"get_memory not supported by {type(self).__name__}")

    def delete_memory(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> None:
        """Delete the entire memory document for the bucket. Default: unsupported
        (dead contract -- zero callers)."""
        raise NotImplementedError(f"delete_memory not supported by {type(self).__name__}")

    def clear_memory(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Clear the bucket's memory; return the cleared (now-empty) document.

        ``agent_name=None`` means all memory owned by the user. An explicit
        agent name clears only that agent's memory and must preserve shared
        user-level summaries. Default: unsupported (raise
        ``NotImplementedError``); backends that support clearing override.
        """
        raise NotImplementedError(f"clear_memory not supported by {type(self).__name__}")

    def cancel_by_agent(
        self,
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
    ) -> int:
        """Cancel buffered memory-extraction work for a scope.

        Backends without a debounce queue have nothing to cancel and inherit
        the default ``0``. DeerMem drops matching pending contexts so a deleted
        or cleared agent cannot be resurrected by a late timer fire.

        Scope (must stay symmetric with ``clear_memory`` / storage buckets):

        - ``user_id`` selects the user bucket. ``user_id=None`` means the
          **legacy no-user root only**, never "every user in the process".
        - ``agent_name=None`` cancels every agent bucket inside that user
          scope (including the default/global bucket).
        - An explicit ``agent_name`` cancels only that agent's pending
          contexts inside the same user scope.

        There is no "cancel the whole process-local queue" form of this
        method; callers that need a broader sweep must iterate known user
        scopes explicitly.

        Returns:
            Number of pending contexts cancelled. Default: ``0``.
        """
        return 0

    def import_memory(
        self,
        memory_data: dict[str, Any],
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Import a memory document into the bucket; return the merged result.

        An explicit ``agent_name`` replaces only that agent's facts. Shared
        user/history summaries must remain unchanged even when the incoming
        document contains summary fields. Default: unsupported.
        """
        raise NotImplementedError(f"import_memory not supported by {type(self).__name__}")

    def export_memory(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Export the memory document for the bucket. Default: unsupported (dead
        contract -- zero callers; /memory/export routes via get_memory)."""
        raise NotImplementedError(f"export_memory not supported by {type(self).__name__}")

    def shutdown_flush(self, timeout: float) -> bool:
        """Best-effort bounded drain of pending updates on graceful shutdown.

        Runs on the Gateway shutdown path (after IM channels and the scheduler
        stop, so no new IM/scheduler updates arrive during the drain) to flush
        updates still sitting in the backend's debounce buffer. Without it, any
        update enqueued since the last timer fire is lost on restart / rolling
        deploy / SIGTERM, because the buffer is pure in-memory and the debounce
        worker is a daemon thread killed on process exit.

        Implementations must honour a *hard* ``timeout``: the drain makes a
        synchronous LLM call that cannot be interrupted, so the caller (the
        Gateway lifespan) needs a real upper bound that lines up with the K8s
        ``terminationGracePeriodSeconds`` (the drain must finish inside the pod
        grace window, or K8s SIGKILLs it mid-drain and the loss the drain is
        fixing is silently re-introduced).

        Returns ``True`` if the drain genuinely finished within ``timeout``
        (buffer empty, no worker still running, no exception); ``False`` on
        timeout or failure (the caller logs a warning and proceeds to exit --
        any unfinished tail is dropped, strictly better than no flush). Default:
        ``True`` (a backend with no buffer has nothing to drain), so the host may
        call this unconditionally when memory is enabled; backends with a debounce
        queue override to flush within ``timeout``.
        """
        return True

    # ── Tier 3: optional hooks ──────────────────────────────────────────
    # A-class: agent-side has real callers (startup warm-up, manual reload, fact
    # CRUD). Previously reached via ``hasattr`` probing; now contracted with
    # defaults so callers invoke directly and catch ``NotImplementedError``.
    # ``warm`` defaults to None (nothing to warm); the rest default to raise.
    def warm(self) -> bool | None:
        """Pre-warm backend resources at startup (e.g. the tiktoken encoding
        cache). Probed off the event loop by the Gateway lifespan.

        Return contract (tri-state so the host logs accurately):
          * ``True``  -- warmed successfully (or already cached / unnecessary).
          * ``False`` -- warming was attempted and failed (host falls back).
          * ``None``  -- this backend has nothing to warm (the default). The
            host logs a "skipping" message instead of the misleading "warmed
            successfully", so a non-DeerMem backend doesn't claim a tiktoken
            cache it never touched.

        Backends with heavy one-time init override and return ``True``/``False``.
        """
        return None

    def reload_memory(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Drop the cached memory document and reload from storage. Default:
        unsupported (callers fall back to :meth:`get_memory`). Backends with a
        cache override."""
        raise NotImplementedError(f"reload_memory not supported by {type(self).__name__}")

    def create_fact(
        self,
        content: str,
        category: str = "context",
        confidence: float = 0.5,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """Manually add one fact. Returns ``(memory_data, fact_id)`` -- ``fact_id``
        is None when a storage cap evicted the just-added fact. Default: unsupported."""
        raise NotImplementedError(f"create_fact not supported by {type(self).__name__}")

    def delete_fact(
        self,
        fact_id: str,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete one fact by id. Default: unsupported."""
        raise NotImplementedError(f"delete_fact not supported by {type(self).__name__}")

    def update_fact(
        self,
        fact_id: str,
        content: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Update one fact by id (preserving omitted fields). Default: unsupported."""
        raise NotImplementedError(f"update_fact not supported by {type(self).__name__}")

    def confirm_fact(
        self,
        fact_id: str,
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
        expected_revision: int | None = None,
        expected_content: str | None = None,
    ) -> dict[str, Any]:
        """Record an explicit human confirmation of one fact.

        Implementations stamp ``lastConfirmedAt`` to now and increment
        ``confirmationCount`` (at least 1) while preserving content, category,
        and confidence. When ``expected_revision`` or ``expected_content`` is
        supplied, a mismatch with the stored fact is a conflict and the fact is
        left unchanged. Omitting both keeps the previous ID-only contract.
        Default: unsupported.
        """
        raise NotImplementedError(f"confirm_fact not supported by {type(self).__name__}")

    # B-class: no agent-side caller yet -- signatures only, for future scenarios.
    # Default no-op so callers can invoke unconditionally without gating. (The
    # self-serving hooks on_delegation / on_session_end / on_memory_write are
    # deliberately NOT contracted: no caller, no event source, or subsumed by
    # the callbacks field.)
    def on_pre_compress(self, messages: list[Any]) -> str:
        """Memory -> compressor feedback (future memory-driven summary
        enrichment). Returns text to inject into the compression prompt
        (default: none)."""
        return ""

    def on_turn_start(self, turn_number: int, message: Any, **kwargs: Any) -> None:
        """Turn-start nudge (future background review). Default: no-op."""
        return None

    def refresh_judge(self, judge: Any) -> None:
        """Replace the injected memory judge after a judging-config hot-reload.

        Called by :func:`get_memory_manager` when ``memory.prescreen`` or
        ``memory.signal_classification`` changes in ``config.yaml``, so toggling
        a mode takes effect without restarting the process. Default: no-op (a
        backend without a judge ignores it).
        """
        return None

    @staticmethod
    def accepts_host_model(backend_config: dict[str, Any]) -> bool:
        """Whether the current operator settings still permit a host fallback."""
        return True

    def needs_host_model(self) -> bool:
        """Whether the host fallback model would still be used by this backend.

        The re-arm gate: ``get_memory_manager()`` asks this (not "does the merged
        config list models?") because a deployment can start with a model entry
        that does not build -- a missing provider package, a typo in ``use`` --
        and must still recover once that entry is repaired.

        Must stay cheap: a field check, no I/O. It runs on the memory path while
        a stateful backend still lacks a model, and again under ``_manager_lock``
        before publishing a re-armed client, so it must not take that lock.
        Default ``False``: a backend that owns its model never reads the merged
        config for this.
        """
        return False

    def refresh_llm(self, llm: Any) -> None:
        """Replace the injected host model after a model-config reload.

        Called by :func:`get_memory_manager` while :meth:`needs_host_model` is
        true: the backend was built without a usable extraction model (no model
        configured yet, or an entry that failed to build) and one is available
        now, so extraction starts working without restarting the process. ``llm``
        is never ``None``: the caller only arms after a successful build.
        Default: no-op (a backend that owns its own model ignores it).
        """
        return None

    # ── Async (speculative) ──────────────────────────────────────────────
    # Interface placeholders so a future async LLM client can override without
    # changing the contract. Defaults delegate to the sync methods (no
    # concurrency benefit -- the real LLM call stays sync); callers today use
    # the sync path.
    async def aadd(
        self,
        thread_id: str,
        messages: list[Any],
        *,
        agent_name: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        return self.add(thread_id, messages, agent_name=agent_name, user_id=user_id, trace_id=trace_id)

    async def aget_context(
        self,
        user_id: str | None,
        *,
        agent_name: str | None = None,
        thread_id: str | None = None,
        query: str | None = None,
    ) -> str:
        return self.get_context(user_id, agent_name=agent_name, thread_id=thread_id, **context_query_kwargs(self.get_context, query))

    async def asearch(
        self,
        query: str,
        top_k: int = 5,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.search(query, top_k, user_id=user_id, agent_name=agent_name, category=category)

    # ── Construction ─────────────────────────────────────────────────────
    @classmethod
    @abstractmethod
    def from_config(
        cls,
        backend_config: dict[str, Any],
        *,
        mode: Literal["middleware", "tool"] = "middleware",
        **host_hooks: Any,
    ) -> MemoryManager:
        """Build a fully-wired instance from backend config + host-provided hooks.

        The factory calls this instead of constructing the class directly, so
        each backend owns its own assembly (parse config, wire dependencies,
        consume the host hooks it needs). Adding a backend = implement
        ``from_config``; the factory stays unchanged. ``host_hooks`` carries
        host-provided callables/values (tracing, hidden-message filter,
        trace-context manager, a host-llm factory); a backend that needs none
        of them (e.g. noop) ignores them and returns
        ``cls(backend_config=backend_config, mode=mode)``.
        """

    def close(self) -> None:
        """Release backend resources during graceful process shutdown.

        Backends that own external resources may override this hook. The
        default is intentionally a no-op for lightweight or third-party
        implementations.
        """
        return None


# ── Backend discovery (drop-in) ───────────────────────────────────────────
def _scan_backends() -> dict[str, type[MemoryManager]]:
    """Discover pluggable backends under ``backends/<name>/``.

    Each subpackage that exposes a ``MANAGER_CLASS`` attribute (a
    :class:`MemoryManager` subclass) is registered under its folder name.
    Results are cached for the process. Folder name == backend name ==
    ``manager_class`` config value (drop-in contract). A backend that fails
    to import is logged and skipped so a broken optional backend never breaks
    the factory.
    """
    global _backends_cache
    if _backends_cache is not None:
        return _backends_cache

    registry: dict[str, type[MemoryManager]] = {}
    if not _BACKENDS_DIR.is_dir():
        _backends_cache = registry
        return registry

    for entry in sorted(_BACKENDS_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        if not (entry / "__init__.py").is_file():
            continue
        dotted = f"deerflow.agents.memory.backends.{entry.name}"
        try:
            module: ModuleType = importlib.import_module(dotted)
        except Exception:  # noqa: BLE001 - a broken backend must not break the factory
            logger.exception("Failed to import memory backend %r; skipping", entry.name)
            continue
        cls = getattr(module, _MANAGER_CLASS_ATTR, None)
        if cls is None:
            continue
        if not (isinstance(cls, type) and issubclass(cls, MemoryManager)):
            logger.warning(
                "Memory backend %r exposes MANAGER_CLASS=%r which is not a MemoryManager subclass; skipping",
                entry.name,
                cls,
            )
            continue
        registry[entry.name] = cls

    _backends_cache = registry
    return registry


def _resolve_manager_class(manager_class: str, *, allow_discovery: bool = True) -> type[MemoryManager]:
    """Resolve a ``manager_class`` config value to a concrete class.

    Resolution order:
      1. Registered short name (from :func:`_scan_backends`).
      2. Dotted import path (``pkg.mod:Cls`` or ``pkg.mod.Cls``).

    A value that resolves to neither is a config error: raise rather than
    silently fall back to a different storage backend. Memory is persistent
    state, so silently substituting DeerMem when an explicit ``manager_class``
    fails to resolve (typo / import error / missing attr) would route writes to
    the wrong store -- a silent data-integrity footgun. Fail loud (the manager
    is resolved eagerly at startup so it can be warmed) so the operator fixes
    ``memory.manager_class`` instead of discovering the mismatch later.
    """
    # Timeout preparation may only inspect already-loaded backends. Do not
    # turn a cold registry or dotted import into event-loop file/import I/O.
    registry = _scan_backends() if allow_discovery else (_backends_cache or {})
    if manager_class in registry:
        return registry[manager_class]

    # Treat as a dotted path: support both "pkg.mod:Cls" and "pkg.mod.Cls".
    dotted_error: str | None = None
    if ":" in manager_class:
        module_path, _, attr = manager_class.partition(":")
    else:
        module_path, _, attr = manager_class.rpartition(".")
    if module_path and attr:
        try:
            module = importlib.import_module(module_path) if allow_discovery else sys.modules.get(module_path)
        except ImportError as e:
            dotted_error = f"cannot import module {module_path!r}: {e}"
        else:
            if allow_discovery:
                cls = getattr(module, attr, None)
            else:
                cls = vars(module).get(attr) if module is not None else None
            if cls is None:
                dotted_error = f"attribute {attr!r} not found in {module_path!r}"
            elif not (isinstance(cls, type) and issubclass(cls, MemoryManager)):
                dotted_error = f"{manager_class!r} resolved to non-MemoryManager {cls!r}"
            else:
                return cls

    raise ValueError(
        f"memory.manager_class={manager_class!r} is not a registered backend name "
        f"(known: {sorted(registry)}) nor a resolvable 'pkg.mod:Cls' path" + (f": {dotted_error}" if dotted_error else "") + ". Fix memory.manager_class in config; refusing to silently fall back to a "
        "different storage backend (memory is persistent state -- a wrong store is a "
        "silent data-integrity footgun)."
    )


def backend_requires_passive_writes_in_tool_mode(manager_class: str) -> bool:
    """Return whether a backend needs middleware writes in tool mode.

    Resolve the class without constructing it so agent assembly does not run
    backend startup checks or perform network I/O.
    """
    return _resolve_manager_class(manager_class).requires_passive_writes_in_tool_mode


# ── Host-default hook providers (passed to from_config by the factory) ────
#
# These callables are the host's defaults for the slots a backend may consume
# (tracing, hidden-message filtering, trace-context binding, a host default
# LLM). The portable backend package never names a deer-flow concept; the host
# supplies them HERE (host code outside ``backends/deermem/``). The factory
# passes them to ``cls.from_config(..., **host_hooks)``; each backend's
# ``from_config`` consumes the ones it needs (DeerMem does; noop ignores them).
# An explicit value in ``backend_config`` (set programmatically) takes
# precedence and is left untouched (from_config's merge skips present keys).
#
# Imports are lazy (matching the ``runtime_home`` precedent) so this module
# stays cheap to import and so another agent vendoring the contract only has
# to edit these helpers, not the top-level imports.
class LangfuseMemoryCallbacks(MemoryCallbacks):
    """Host default callbacks: emit langfuse spans at the memory-LLM boundary.

    Implements ``on_memory_llm_call`` (pre-LLM-call) by merging langfuse trace
    metadata into ``invoke_config`` -- identical to the former
    ``_host_default_tracing_callback`` (same signature, same timing, same
    mutation), repackaged as a callbacks method so the langfuse binding lives in
    host code and the portable backend package never names langfuse. No-op when
    langfuse is not an enabled tracing provider.
    """

    def __init__(self, *, extensions=None) -> None:
        self._explicit_extensions = extensions

    @property
    def _extensions(self):
        if self._explicit_extensions is not None:
            return self._explicit_extensions
        from deerflow.extensions import get_loaded_extensions

        return get_loaded_extensions()

    def on_memory_llm_call(
        self,
        invoke_config: dict[str, Any],
        *,
        thread_id: str | None,
        user_id: str | None,
        trace_id: str | None,
        model_name: str | None,
    ) -> None:
        from deerflow.tracing import inject_langfuse_metadata

        inject_langfuse_metadata(
            invoke_config,
            thread_id=thread_id,
            user_id=user_id,
            assistant_id="memory_agent",
            model_name=model_name,
            environment=os.environ.get("DEER_FLOW_ENV") or os.environ.get("ENVIRONMENT"),
            deerflow_trace_id=trace_id,
        )

    def on_memory_llm_result(
        self,
        invoke_config: dict[str, Any],
        *,
        prompt: Any,
        response: Any,
        error: BaseException | None,
        duration_ms: float,
        model_name: str | None,
    ) -> None:
        """Forward a DeerMem provider result using the explicit snapshot or currently loaded extensions."""
        extensions = self._extensions
        if not extensions.has_system_model_observers:
            return
        try:
            from deerflow_extension_api import (
                SystemModelRequest,
                SystemModelResult,
                SystemOperationKind,
            )

            from deerflow.extensions.notify import (
                dispatch_system_model_observation,
                notify_system_model_call,
                task_store_for_system_call,
            )

            dispatch_system_model_observation(
                notify_system_model_call(
                    extensions,
                    task_store_for_system_call(invoke_config),
                    SystemOperationKind.MEMORY,
                    SystemModelRequest(
                        messages=prompt,
                        model_name=model_name,
                        invoke_config=invoke_config,
                    ),
                    SystemModelResult(
                        response=response,
                        error=error,
                        duration_ms=duration_ms,
                    ),
                ),
                SystemOperationKind.MEMORY.value,
            )
        except Exception:
            # Only the bridge's own failures are non-fatal. A teardown signal
            # must propagate, matching the boundary the DeerMem-side call
            # site documents and tests.
            logger.warning(
                "Extension observation of the memory model call failed (non-fatal)",
                exc_info=True,
            )


def _host_default_should_keep_hidden_message(additional_kwargs: Any) -> bool:
    """deer-flow default for DeerMem's ``should_keep_hidden_message`` slot.

    Keep a ``hide_from_ui`` message only when it carries a human-input
    clarification response, so the user's clarification is captured into
    memory; drop all other hidden messages (framework-internal reminders,
    view-image payloads, etc.). Restores the pre-abstraction behaviour where
    ``message_processing`` imported ``read_human_input_response`` directly.
    """
    from deerflow.agents.human_input import read_human_input_response

    return read_human_input_response(additional_kwargs) is not None


def _build_host_llm(app_config: Any) -> Any:
    """Build from the same process snapshot used to compute the signature."""
    from deerflow.models import create_chat_model

    return create_chat_model(name=None, app_config=app_config)


def _host_default_llm(app_config: Any) -> Any:
    """A broken provider must leave the backend available for a later retry."""
    try:
        return _build_host_llm(app_config)
    except Exception:
        logger.warning("Could not build host default model for memory extraction", exc_info=True)
        return None


class _HostModelFactory:
    """Lazy startup hook. Publish a failure only if the manager is installed."""

    def __init__(self, backend: type[MemoryManager]) -> None:
        self.backend = backend
        self.failure: object | None = None

    def __call__(self) -> Any:
        read = _eligible_host_models(self.backend)
        if read is None:
            self.failure = _UNREADABLE
            return None
        config, signature = read
        if not signature:
            return None
        llm = _host_default_llm(config)
        if llm is None:
            self.failure = signature
            return None
        # Startup holds the manager lock, but Settings can still change.
        current = _eligible_host_models(self.backend)
        if current is None:
            self.failure = _UNREADABLE
            return None
        return llm if current[1] == signature else None


def _host_default_extraction_callback(payload: Any) -> None:
    """deer-flow default for DeerMem's ``extraction_callback`` slot.

    Logs post-extraction metrics (token usage, facts passing/rejected by the
    confidence filter, gate rejection rate) for ops observability, and flags a
    high rejection rate
    (>60%) so a prompt/threshold regression is visible without inspecting every
    trace. A Langfuse-aware callback can replace this to emit a dedicated
    extraction span; the metrics keys are stable for that handoff. Exceptions
    are never raised (the DeerMem side already wraps the call).
    """
    if not isinstance(payload, dict):
        return
    extracted = payload.get("facts_extracted")
    passed_confidence = payload.get("facts_passed_confidence")
    rejected = payload.get("rejected_low_confidence", 0)
    rejected_by_scope = payload.get("rejected_by_scope_gate", 0)
    scope_breakdown = payload.get("scope_gate_rejections")
    thread_id = payload.get("thread_id")
    model_name = payload.get("model_name")
    if isinstance(extracted, int) and isinstance(passed_confidence, int) and extracted > 0:
        rejection_rate = (extracted - passed_confidence) / extracted
        logger.info(
            "Memory extraction metrics: thread=%s model=%s extracted=%d passed_confidence=%d rejected=%d rejection_rate=%.2f",
            thread_id,
            model_name,
            extracted,
            passed_confidence,
            rejected,
            rejection_rate,
        )
        if rejection_rate > 0.6:
            logger.warning(
                "Memory extraction rejection rate %.0f%% exceeds 60%% - review extraction prompt / confidence threshold (thread=%s)",
                rejection_rate * 100,
                thread_id,
            )
    else:
        logger.info(
            "Memory extraction metrics: thread=%s model=%s success=%s token_usage=%s",
            thread_id,
            model_name,
            payload.get("success"),
            payload.get("token_usage"),
        )
    if isinstance(scope_breakdown, dict):
        logger.info(
            "Memory scope-gate metrics: thread=%s model=%s rejected=%s breakdown=%s",
            thread_id,
            model_name,
            rejected_by_scope,
            scope_breakdown,
        )
        fact_breakdown = scope_breakdown.get("facts")
        fact_scope_rejected = sum(value for value in fact_breakdown.values() if isinstance(value, int)) if isinstance(fact_breakdown, dict) else 0
        if isinstance(extracted, int) and extracted > 0 and fact_scope_rejected / extracted > 0.6:
            logger.warning(
                "Memory fact scope-gate rejection rate %.0f%% exceeds 60%% - review extraction model classification / prompt (thread=%s)",
                fact_scope_rejected / extracted * 100,
                thread_id,
            )
    prescreen = payload.get("prescreen")
    if isinstance(prescreen, dict):
        # The pre-screen record is the only trace a *skip* leaves (no LLM call
        # runs), so it carries the digest and the fallback reason rather than a
        # probability for every batch.
        logger.info(
            "Memory pre-screen: thread=%s mode=%s verdict=%s p=%s cached=%s digest=%s fallback=%s",
            thread_id,
            prescreen.get("mode"),
            prescreen.get("verdict"),
            prescreen.get("probability"),
            prescreen.get("cached"),
            prescreen.get("digest"),
            prescreen.get("fallback_reason"),
        )
    signal_classification = payload.get("signal_classification")
    if isinstance(signal_classification, dict):
        logger.info(
            "Memory signal classification: thread=%s mode=%s labels=%s cached=%s digest=%s fallback=%s",
            thread_id,
            signal_classification.get("mode"),
            signal_classification.get("labels"),
            signal_classification.get("cached"),
            signal_classification.get("digest"),
            signal_classification.get("fallback_reason"),
        )
    if payload.get("skip_vetoed_by_model_signal"):
        logger.info("Memory pre-screen skip vetoed by a model signal (thread=%s)", thread_id)


def _collect_host_hooks(backend: type[MemoryManager] = MemoryManager) -> dict[str, Any]:
    """Provide host hook callables for backends to consume in ``from_config``.

    The factory is a hook *provider*; each backend's ``from_config`` is the
    *consumer* that decides which hooks to use (so adding a backend does not
    change this factory). ``host_llm`` is provided as a factory callable
    (``host_llm_factory``) rather than a built instance so a backend only
    builds the host default model when it actually needs one (i.e. has no model
    of its own) -- building an unused default on every startup would waste
    time. The others are direct values (cheap function refs).

    ``judge`` is built here from the host memory config (pre-screening and signal
    classification) and is ``None`` when both sides are off, which leaves the
    extraction path byte-identical to a deployment without the feature. A
    configured-but-unusable judge fails *here* (agent build time) rather than
    silently degrading on the first batch: it can decide whether a call happens,
    so a half-configured one must not run.
    """
    from deerflow.projects.memory import prepare_project_extraction
    from deerflow.projects.rule_proposals import merge_project_captures
    from deerflow.trace_context import ensure_trace_context

    return {
        "project_memory": prepare_project_extraction,
        "merge_queue_messages": merge_project_captures,
        "callbacks": LangfuseMemoryCallbacks(),
        "should_keep_hidden_message": _host_default_should_keep_hidden_message,
        "trace_context_manager": ensure_trace_context,
        "host_llm_factory": _HostModelFactory(backend),
        "extraction_callback": _host_default_extraction_callback,
        "judge": _host_default_judge(),
    }


def _host_default_judge() -> Any:
    """Build the memory judge from the host memory config (``None`` when every side is off)."""
    from deerflow.agents.memory.signals.coordinator import build_memory_judge

    return build_memory_judge()


def _judging_config_signature(cfg: Any) -> str:
    """Stable signature of the host judging config, for change detection.

    Covers both slots in full (mode, ``use``, and provider ``config``), the
    shared top-level ``typesafe:`` block, and each enabled side's *resolved*
    connection identity. A side that does not override a connection field
    (endpoint, model, credential, deadlines) inherits it from that block, so
    editing the block must invalidate the cached judge; the resolved identity
    also catches a credential rotated through its environment variable, which
    the block's own fields do not show.
    """
    from deerflow.typesafe.connection import typesafe_defaults

    return json.dumps(
        {
            "prescreen": cfg.prescreen.model_dump(mode="json"),
            "signal_classification": cfg.signal_classification.model_dump(mode="json"),
            "typesafe": typesafe_defaults(),
            "effective_connections": _effective_connection_signature(cfg),
        },
        sort_keys=True,
    )


def _effective_connection_signature(cfg: Any) -> dict[str, Any]:
    """Each judging side's resolved connection identity, keyed by slot.

    Uses the same ``resolve_connection_for_mode`` the providers use, so the
    signature reflects the *effective* settings (slot override > shared block >
    built-in defaults > environment credential) rather than config text alone.
    It records the credential's fingerprint, never the key. A side that is off
    resolves to ``None``; a side whose config cannot resolve is marked
    ``unresolved`` instead of raising, so this signature can never break
    ``get_memory_manager()`` — the rebuild that follows surfaces the same error.
    """
    from deerflow.agents.memory.prescreen.contract import CONFIGURATION_SOURCE as PRESCREEN_SOURCE
    from deerflow.agents.memory.signals.contract import CONFIGURATION_SOURCE as SIGNAL_SOURCE
    from deerflow.typesafe.connection import resolve_connection_for_mode, typesafe_defaults

    defaults = typesafe_defaults()
    signature: dict[str, Any] = {}
    for name, slot, source in (
        ("prescreen", cfg.prescreen, PRESCREEN_SOURCE),
        ("signal_classification", cfg.signal_classification, SIGNAL_SOURCE),
    ):
        try:
            connection = resolve_connection_for_mode(mode=slot.mode, settings=slot.config, defaults=defaults, configuration_source=source)
        except Exception:
            signature[name] = {"unresolved": True}
            continue
        signature[name] = None if connection is None else {**connection.public_parameters(), "credential": connection.credential_fingerprint()}
    return signature


def _opaque_option_identity(value: Any) -> str:
    """Identify injected clients within this process without rendering their contents."""
    cls = type(value)
    return f"{cls.__module__}.{cls.__qualname__}:{id(value)}"


def _model_set_signature(app_config: Any) -> tuple[str, ...]:
    """Digest of each merged model entry in ``app_config``.

    Hashes the whole ``ModelConfig`` the factory consumes (display metadata
    excluded), so every input that can change the built client invalidates the
    signature: endpoint keys (``api_base``, ``base_url``, ``openai_api_base``),
    provider extras, sampling settings and the credential. Only the digest is
    kept -- the raw key never enters the signature or a log line. Takes the
    snapshot instead of reading it, so the caller can build from the same one.
    """
    signature = []
    for model in app_config.models:
        settings = model.model_dump(mode="json", exclude={"display_name", "description", "aliases"}, fallback=_opaque_option_identity)
        signature.append(hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest())
    return tuple(signature)


def _read_model_set() -> tuple[Any, tuple[str, ...]] | None:
    """Read the merged app config once and digest the model entries in it.

    Returns ``(app_config, signature)``; the caller builds the client from that
    same ``app_config``, so the digest and the client cannot describe different
    catalogs. Reading can fail -- a managed catalog that cannot be decrypted
    raises -- and this runs on the memory call path, so a failure degrades to
    ``None`` instead of propagating: the same invariant
    ``_effective_connection_signature`` holds.
    """
    try:
        from deerflow.config import get_app_config

        # A request may retain an earlier catalog after a model was disabled.
        # Its snapshot must never select a client for the process singleton.
        app_config = get_app_config(use_runtime_override=False)
        return app_config, _model_set_signature(app_config)
    except Exception:  # noqa: BLE001 - the refresh is best-effort, memory is not
        logger.warning("Could not read the merged model set; skipping the host memory model refresh", exc_info=True)
        return None


def _eligible_host_models(backend: type[MemoryManager]) -> tuple[Any, tuple[str, ...]] | None:
    """A dedicated memory endpoint can change without changing the catalog.

    Check the live policy on both reads. An opt-out acts like an empty catalog
    so it neither triggers a build nor starts a failure window.
    """
    read = _read_model_set()
    if read is None:
        return None
    config, signature = read
    if signature and not backend.accepts_host_model(get_memory_config().backend_config):
        return config, ()
    return read


def _model_failure_deadline(key: object) -> float:
    """Deadline recorded for a model set whose re-arm failed, or ``0.0``.

    Read without the lock: :func:`_record_model_failure` publishes a new mapping
    instead of mutating the old one, so a lookup reads one consistent snapshot.
    """
    return _memory_model_failures.get(key, 0.0)


def _record_model_failure(key: object, manager: MemoryManager) -> None:
    """Record a failed re-arm for ``key``, but only for the live manager.

    A catalog read or build can outlive ``reset_memory_manager()``: it then
    finishes after the replacement instance exists. Publishing the deadline
    anyway would make that replacement -- which may be looking at an already
    readable catalog -- skip its own re-arm for a full window. Validate under
    the same lock the successful install uses; a retired manager's failure is
    its own and dies with it.

    Deadlines are per model set, so the window a set already earned is kept when
    another set fails: an A -> B -> A catalog switch retries A only after its own
    deadline, not immediately. The mapping is rebuilt rather than mutated
    in place, and bounded, so the memory call path cannot grow it without limit.
    """
    with _manager_lock:
        if manager is not _memory_manager:
            return
        _record_model_failure_locked(key)


def _record_model_failure_locked(key: object) -> None:
    """Caller holds _manager_lock for installation or has verified the live manager."""
    global _memory_model_failures
    now = time.monotonic()
    failures = {failed: deadline for failed, deadline in _memory_model_failures.items() if deadline > now}
    failures[key] = now + _MODEL_REBUILD_RETRY_SECONDS
    while len(failures) > _MAX_MODEL_FAILURE_SETS:
        # Drop the set that unblocks first; the entry just recorded has the
        # newest deadline, so it survives unless a caller floods the map.
        del failures[min(failures, key=failures.__getitem__)]
    _memory_model_failures = failures


def _refresh_llm_for_reloaded_models(manager: MemoryManager) -> None:
    """Re-arm the host LLM while the backend has no usable extraction model.

    The gate is the backend's own state (``needs_host_model``), not "does the
    merged config list models?". Both halves of the same bug live here: a fresh
    install starts with no model at all, and a copied config starts with an entry
    that does not build (a missing provider package, a typo in ``use``). In both
    cases the backend holds no client and every extraction fails with "no LLM is
    configured" until the process restarts. A backend that already has a model is
    left alone: re-checking a key rotation on every memory call would put a
    merged-config read on the hot path of every turn.

    A failed rebuild is not recorded as armed -- that would gate off the only
    self-heal path -- but it is rate-limited *per model set*, so a broken entry
    cannot rebuild and log a traceback on every memory call while a repaired one
    is retried on the next lookup. The window belongs to the set that failed, not
    to the last failure, so a catalog switch that fails elsewhere does not hand
    the earlier set a fresh attempt. The install itself mirrors the judge refresh:
    publish under the lock, after revalidating, so a config edit during the build
    cannot install a superseded client.
    """
    global _memory_model_armed_signature, _memory_model_failures
    if not manager.needs_host_model():
        # Nothing to arm: the backend owns a model (an explicit
        # `memory.backend_config.model`, or one it armed on an earlier lookup).
        # Record the closed gate so later lookups stay free. Under the lock, and
        # only while this manager is still the singleton, so a build that lost a
        # reset race cannot close the gate for its replacement.
        with _manager_lock:
            if manager is not _memory_manager:
                return
            _memory_model_armed_signature = ()
        return
    if _model_failure_deadline(_UNREADABLE) > time.monotonic():
        # A broken catalog is a failure like any other: retry once per window
        # rather than on every memory call (each read is a failed decrypt plus a
        # traceback). Checked before the read, because the read is what fails.
        return
    read = _eligible_host_models(type(manager))
    if read is None:
        _record_model_failure(_UNREADABLE, manager)
        return
    app_config, signature = read
    if not signature:
        # No model configured yet. Not throttled: a model added from Settings
        # must be picked up on the very next lookup, which is the whole point.
        return
    if _model_failure_deadline(signature) > time.monotonic():
        return
    llm = _host_default_llm(app_config)
    if llm is None:
        _record_model_failure(signature, manager)
        return
    with _manager_lock:
        if manager is not _memory_manager:
            # The backend was retired (reset / runtime switch) while this client
            # was being built; installing it would close the re-arm gate for the
            # manager that replaced it.
            return
        if not manager.needs_host_model():
            # Another lookup armed this backend while we were building. An
            # A -> B -> A catalog rollback is enough: B's client is current, and
            # signature A no longer compares as a duplicate. Re-checking the
            # cheap capability hook here keeps the first installed model until
            # reset instead of reopening the one-time re-arm for a stale build.
            return
        if _memory_model_armed_signature == signature:
            # Another thread armed this same model set while we were building.
            return
        current = _eligible_host_models(type(manager))
        if current is None:
            _record_model_failure_locked(_UNREADABLE)
            return
        if current[1] != signature:
            # The config moved on while this client was being built; drop it and
            # let the next lookup build for whatever is current.
            return
        manager.refresh_llm(llm)
        _memory_model_armed_signature = signature
        # Installing a client closes the re-arm gate for the process lifetime,
        # so the recorded failures cannot be consulted again before a reset.
        _memory_model_failures = {}
    logger.info("Memory host model armed after a model-config change (%d model(s) available)", len(signature))


def _refresh_judge_for_reloaded_config(manager: MemoryManager) -> None:
    """Rebuild and re-inject the judge when the host judging config changed.

    The manager singleton (and its judge) is built once, yet ``memory.*`` is
    documented as hot-reloadable and a mode toggle must take effect:
    ``enforce`` -> ``off`` must stop skipping extraction and sending the
    conversation to the provider, and ``off`` -> ``shadow`` must start
    recording. Rebuild here so storage / queue / LLM dependencies stay intact
    and only the judging hook is swapped.
    """
    global _memory_judge_signature
    signature = _judging_config_signature(get_memory_config())
    if signature == _memory_judge_signature:
        return
    try:
        judge = _host_default_judge()
    except Exception:
        # A transiently broken judging config must not fail every memory call.
        # Keep the last-good judge, record the signature so the rebuild is not
        # retried until the config is edited again, and surface it loudly.
        logger.error("Failed to rebuild the memory judge from the reloaded config; keeping the previous judge", exc_info=True)
        with _manager_lock:
            _memory_judge_signature = signature
        return
    # Publish under the manager lock, revalidating the config generation first:
    # another thread may have rolled the config back (e.g. enforce -> off) while
    # this judge was being built, and installing it then would resurrect the
    # superseded mode for already-queued batches. If the generation moved, drop
    # this build and let the next lookup rebuild for the current config.
    with _manager_lock:
        if _judging_config_signature(get_memory_config()) != signature:
            return
        manager.refresh_judge(judge)
        _memory_judge_signature = signature
    logger.info("Memory judge refreshed after a memory judging-config change")


def resolve_deermem_storage_path(backend_config: Mapping[str, Any]) -> str:
    """Return the absolute DeerMem data root the host injects for ``backend_config``.

    Zero-config UX: an empty ``storage_path`` is deer-flow's state dir (absolute,
    CWD-independent), so memory lands at ``{runtime_home}/users/{user_id}/memory.json``
    (deer-flow's base_dir, same as pre-abstraction). A relative value is resolved
    against ``runtime_home()`` to preserve those semantics; left as-is it would be
    CWD-relative and fragile. Resolved in host code so the portable ``paths.py``
    stays free of any runtime_home dependency. The Gateway startup gate reuses it
    to locate the derived retrieval index without constructing a backend.
    """
    from deerflow.config.runtime_paths import runtime_home

    storage_path = str(backend_config.get("storage_path") or "")
    if not storage_path:
        return str(runtime_home())
    if not Path(storage_path).is_absolute():
        return str((Path(runtime_home()) / storage_path).resolve())
    return storage_path


# ── Singleton factory ─────────────────────────────────────────────────────
def get_memory_manager() -> MemoryManager:
    """Return the singleton :class:`MemoryManager` for the active config.

    Reads ``MemoryConfig.manager_class`` and resolves it via
    :func:`_resolve_manager_class`. The instance is cached; call
    :func:`reset_memory_manager` to force re-resolution (tests / runtime
    backend switching).

    A lookup keeps its own reference across the judge and model refreshes, so a
    reset landing mid-refresh cannot hand it the cleared singleton. When
    ``reset_memory_manager()`` retires that reference the lookup retries on the
    singleton, bounded by ``_LOOKUP_REFRESH_ATTEMPTS``: on exhaustion it serves
    the current instance unrefreshed (one warning) and the next lookup finishes
    the work, rather than spinning through the rebuild a reset keeps discarding.
    """
    global _memory_manager, _memory_judge_signature, _memory_model_armed_signature
    for _ in range(_LOOKUP_REFRESH_ATTEMPTS):
        manager = _memory_manager
        if manager is None:
            break
        # The manager is built once; refresh only the judge so a hot-reloaded
        # memory.prescreen / memory.signal_classification takes effect (a mode
        # switch must not keep a stale judge deciding or a stale skip persisting).
        _refresh_judge_for_reloaded_config(manager)
        # ``reset_memory_manager()`` clears the singleton *and* re-opens the
        # re-arm gate, so a reset landing in the refresh above retires the
        # backend this lookup is holding. Re-read the singleton and retry: the
        # retired backend must not be handed back, and its open gate is not ours
        # to close. (Re-reading the global here used to pass ``None`` to the
        # re-arm, which then raised on ``needs_host_model()``.)
        if _memory_manager is not manager:
            continue
        # The extraction model is re-armed while the backend still has none: a
        # deployment that started empty, or with an entry that did not build. An
        # armed manager keeps its client, so the merged-config read stays off the
        # per-turn path for everything else.
        if _memory_model_armed_signature is None:
            _refresh_llm_for_reloaded_models(manager)
            if _memory_manager is not manager:
                continue
        return manager

    # The loop leaves two ways: it found no singleton (``manager`` is ``None``,
    # so the build below is the ordinary path) or it ran out of attempts while
    # ``manager`` was still live (every refresh lost to another reset). Test the
    # local copy, not the global: a replacement another thread built since then
    # is not this lookup's storm.
    if manager is not None:
        # Every attempt lost to another reset. Serve the current instance
        # unrefreshed rather than retrying forever: the next lookup finishes the
        # judge refresh and the re-arm this one lost, and spinning here would
        # only repeat the rebuild the reset keeps throwing away. It may be
        # replaced again before the lock below, which then builds the normal way.
        logger.warning("Memory manager kept being reset while a lookup refreshed it; serving the instance that is current")

    # deer-flow is multi-threaded: memory injection runs via asyncio.to_thread,
    # the update queue fires on a Timer thread, and gateway/agent threads all
    # reach here. Double-checked locking ensures only one instance is built even
    # on first-call contention -- essential since backends now own stateful
    # dependencies (DeerMem owns its storage/queue/updater; others may open
    # connections) constructed here in __init__.
    with _manager_lock:
        if _memory_manager is not None:
            # Another thread built the singleton while we waited for the lock; it
            # installed the matching judge signature, and the lock-free fast path
            # above is what handles later config edits. (Refreshing here would
            # re-enter _manager_lock.)
            return _memory_manager

        cfg = get_memory_config()
        manager_class = cfg.manager_class
        cls = _resolve_manager_class(manager_class)
        backend_config = dict(cfg.backend_config or {})
        backend_config["storage_path"] = resolve_deermem_storage_path(backend_config)
        # storage_path-is-a-file guard lives on DeerMemConfig.model_validator
        # now (DeerMem-private semantics; fires even when the factory bypassed).
        # Host hook providers: the factory supplies these as kwargs; each
        # backend's from_config decides which to consume (the factory stays
        # backend-agnostic -- it no longer knows which hooks a backend needs).
        # An explicit value in backend_config still wins (from_config's merge
        # skips keys already present).
        host_hooks = _collect_host_hooks(cls)
        # ``mode`` mirrors host MemoryConfig.mode so the invariant validator
        # (mode=="tool" requires search) can fire on the factory path too.
        manager = cls.from_config(backend_config, mode=cfg.mode, **host_hooks)
        _memory_judge_signature = _judging_config_signature(cfg)
        # Ask the backend, not the config: a model entry that failed to build
        # leaves the backend without a client even though the config lists one,
        # and that deployment must stay eligible for the re-arm. Recording the
        # merged set here would close the gate on the very state being repaired.
        # `()` closes it for a backend that owns its model (an explicit
        # `memory.backend_config.model` included) without reading the config.
        _memory_model_armed_signature = None if manager.needs_host_model() else ()
        failure = host_hooks["host_llm_factory"].failure
        if failure is not None and _memory_model_armed_signature is None:
            _record_model_failure_locked(failure)
        # Lock-free lookups must see the startup failure deadline on first use.
        _memory_manager = manager
        logger.info("Memory manager resolved: %s (manager_class=%r)", cls.__name__, manager_class)
        return _memory_manager


def memory_read_failures_are_fatal(
    manager_class: str,
    backend_config: dict[str, Any] | None,
    *,
    resolved_only: bool = False,
) -> bool | None:
    """Resolve strict-read capability without constructing a new manager.

    With ``resolved_only``, never scan/import backends; return ``None`` when
    the class is not already loaded. The caller can finish discovery inside
    its bounded worker. Invalid config and full-resolution failures fail closed.
    """

    try:
        cls = _resolve_manager_class(manager_class, allow_discovery=not resolved_only)
    except Exception:
        if resolved_only:
            return None
        logger.exception("Could not resolve memory read failure policy; treating the read timeout as fatal")
        return True
    try:
        return cls.read_failures_are_fatal_for_config(backend_config)
    except Exception:
        logger.exception("Could not resolve memory read failure policy; treating the read timeout as fatal")
        return True


def reset_memory_manager() -> None:
    """Clear the cached singleton manager and the backend registry.

    The next :func:`get_memory_manager` call re-reads the config and re-scans
    backends. Use this in tests or when switching backends at runtime.
    """
    global _memory_manager, _backends_cache, _memory_judge_signature, _memory_model_armed_signature, _memory_model_failures
    with _manager_lock:
        _memory_manager = None
        _backends_cache = None
        _memory_judge_signature = None
        _memory_model_armed_signature = None
        _memory_model_failures = {}
