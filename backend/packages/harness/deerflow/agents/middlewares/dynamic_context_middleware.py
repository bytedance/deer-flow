"""Middleware to inject dynamic context (memory, current date) as a system-reminder.

The system prompt is kept fully static for maximum prefix-cache reuse across users
and sessions.  The current date is always injected.  Per-user memory is also injected
when ``memory.injection_enabled`` is True in the app config.  Both are delivered once
per conversation as a dedicated <system-reminder> SystemMessage inserted before the
first user message (frozen-snapshot pattern).

When a conversation spans midnight the middleware detects the date change and injects
a lightweight date-update reminder as a separate SystemMessage before the current turn.
This correction is persisted so subsequent turns on the new day see a consistent history
and do not re-inject.

Reminder format:

    <system-reminder>
    <memory>...</memory>

    <current_date>2026-05-08, Friday</current_date>
    </system-reminder>

Date-update format:

    <system-reminder>
    <current_date>2026-05-09, Saturday</current_date>
    </system-reminder>

By default the injected date follows the server's local timezone. Set the
``DEER_FLOW_DATE_TIMEZONE`` environment variable to an IANA timezone name (for
example ``Asia/Shanghai``) when the host clock runs UTC but the conversation
date should follow another zone. Invalid values log a warning and fall back to
the server-local timezone.

The knob is deliberately an environment variable rather than a config field:
it is read directly by both date-context middlewares at injection time, so an
operator can point a container at another zone without mounting a config.yaml,
and the lead and built-in-subagent paths can never drift apart on which zone
they render.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import posixpath
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Annotated, NotRequired, override
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from deerflow_extension_api import ContentKind, provenance_kwargs, read_provenance
from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ExtendedModelResponse, ModelCallResult, ModelRequest, ModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage
from langgraph.runtime import Runtime
from langgraph.types import Command

from deerflow.agents.language import UI_LANGUAGES, ui_locale
from deerflow.agents.middlewares.message_utils import insert_after_leading_system_messages, is_genuine_user_message
from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
from deerflow.agents.middlewares.tool_call_args import without_response_chain_id
from deerflow.coordination_references import MAX_WORKER_REFERENCES, WorkerReferenceCache, assemble_worker_references_request
from deerflow.projects.context import build_project_context_message, is_project_context_message, pinned_project_snapshot, project_context_insertion_index, render_documents_block, render_project_block
from deerflow.runtime.client_context import client_context_limits, render_client_context_for_prompt
from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.utils.messages import INJECTED_USER_MESSAGE_ID_SUFFIX, ORIGINAL_USER_CONTENT_KEY, strip_injected_user_message_id_suffix

if TYPE_CHECKING:
    from deerflow.config.app_config import AppConfig
    from deerflow.config.pii_redaction_config import PiiRedactionConfig

logger = logging.getLogger(__name__)

# Upper bound (seconds) for a single _inject() offload.  If the warm-up at
# gateway startup failed silently, the first request may still hit a cold
# tiktoken BPE download that blocks until the OS TCP timeout (~26 min).
# This cap ensures the request degrades gracefully instead of hanging.
_INJECT_TIMEOUT_SECONDS = 5.0

#: Hard bound on the current-turn query forwarded to the memory backend for
#: query-aware fact ranking. Keeps ranking cost deterministic regardless of
#: message length.
_INJECTION_QUERY_MAX_CHARS = 1000

_DATE_RE = re.compile(r"<current_date>([^<]+)</current_date>")
_DYNAMIC_CONTEXT_REMINDER_KEY = "dynamic_context_reminder"
MEMORY_INJECTION_STATS_KEY = "deerflow_memory_injection_stats"
# Authoritative injected date, carried in additional_kwargs of the date
# SystemMessage. Detection reads this instead of regex-parsing message content,
# so it is never exposed to user-influenceable memory content.
_REMINDER_DATE_KEY = "reminder_date"
_SUMMARY_MESSAGE_NAME = "summary"

# Request-only context this middleware assembles on every model call. Unlike
# the persisted date/memory reminder, these messages never enter state, so a
# Responses continuation would silently drop them whenever they sit before the
# last ``resp_`` assistant message.
_REQUEST_ONLY_CONTEXT_PRODUCERS = frozenset(
    {
        "dynamic_context_client",
        "dynamic_context_language",
        "dynamic_context_project",
        "dynamic_context_worker_references",
    }
)
DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY = "dynamic_context_response_fingerprints"
_MAX_RESPONSE_FINGERPRINTS = 64


class DynamicContextMiddlewareState(AgentState):
    """Compatible with the ``ThreadState`` schema."""

    dynamic_context_response_fingerprints: NotRequired[Annotated[dict[str, str], PrivateStateAttr]]


def _response_chain_id(message: object) -> str | None:
    """Return the Responses chain id carried by *message*, if any."""
    metadata = getattr(message, "response_metadata", None)
    response_id = metadata.get("id") if isinstance(metadata, Mapping) else None
    return response_id if isinstance(response_id, str) and response_id.startswith("resp_") else None


def _response_chain_index(messages: list) -> int | None:
    """Index of the last AIMessage whose ``resp_`` id a Responses continuation resumes from."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, AIMessage) and _response_chain_id(message) is not None:
            return index
    return None


def _is_request_only_context_message(message: object) -> bool:
    provenance = read_provenance(message)
    return provenance is not None and provenance.content_kind == ContentKind.MIDDLEWARE_INJECTION and provenance.producer_kind in _REQUEST_ONLY_CONTEXT_PRODUCERS


def _request_only_context_fingerprint(messages: list) -> str:
    """Digest of the request-only context blocks this call sends to the model."""
    entries = []
    for message in messages:
        if not _is_request_only_context_message(message):
            continue
        provenance = read_provenance(message)
        producer = provenance.producer_kind if provenance is not None else ""
        entries.append([producer, getattr(message, "content", None)])
    encoded = json.dumps(entries, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _read_response_fingerprints(state: object) -> dict[str, str]:
    """Read the response-id-to-context-fingerprint map from checkpoint state.

    Checkpoints may come from older releases or direct integrations; malformed
    entries are ignored rather than allowed to abort a model call.
    """
    if not isinstance(state, Mapping):
        return {}
    raw = state.get(DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY)
    if not isinstance(raw, Mapping):
        return {}
    fingerprints = {response_id: fingerprint for response_id, fingerprint in raw.items() if isinstance(response_id, str) and response_id.startswith("resp_") and isinstance(fingerprint, str)}
    if len(fingerprints) > _MAX_RESPONSE_FINGERPRINTS:
        fingerprints = dict(list(fingerprints.items())[-_MAX_RESPONSE_FINGERPRINTS:])
    return fingerprints


def _prefix_before_chain_changed(previous_messages: list, messages: list, chain_index: int) -> bool:
    """Whether worker assembly changed the history before the continuation boundary.

    Worker assembly copies rather than mutates messages, so compare values
    instead of identity: an unchanged copy must not break continuation, while a
    rewrite, insertion, or deletion before the chain must replay the request.
    Shared message objects short-circuit the comparison.
    """
    previous_chain_index = _response_chain_index(previous_messages)
    previous_prefix = previous_messages[:previous_chain_index] if previous_chain_index is not None else previous_messages
    current_prefix = messages[:chain_index]
    if len(previous_prefix) != len(current_prefix):
        return True
    for current, previous in zip(current_prefix, previous_prefix, strict=True):
        if current is previous:
            continue
        if current != previous:
            return True
    return False


def _replay_request_if_context_precedes_chain(request: ModelRequest, *, previous_messages: list | None = None) -> ModelRequest:
    """Make request-only context visible to a Responses continuation.

    The OpenAI adapter sends only the messages after the last ``resp_``
    AIMessage and rebuilds the rest from the provider's stored copy. Context
    before the boundary is always replayed because inner request transforms
    may have dropped it from that stored copy. A context block that sat after
    the boundary (anchored to the current turn) is replayed when its
    fingerprint differs from the recorded copy, or when no fingerprint was
    recorded for the response being continued (legacy checkpoints and callers
    without persisted state cannot prove the stored context). Cleared context
    therefore cannot be inherited, and replaced context cannot be duplicated.
    Only the request copy is touched; stored responses and checkpoint metadata
    keep their ids.
    """
    messages = list(request.messages)
    chain_index = _response_chain_index(messages)
    if chain_index is None:
        return request
    chain_id = _response_chain_id(messages[chain_index])
    fingerprint = _request_only_context_fingerprint(messages)
    fingerprints = _read_response_fingerprints(getattr(request, "state", None))
    changed_before_chain = previous_messages is not None and _prefix_before_chain_changed(previous_messages, messages, chain_index)
    # Context before the boundary is always replayed: inner request transforms
    # may have dropped it from the provider's stored copy, so position alone is
    # not proof that the continuation carries it. The fingerprint catches a
    # context block that sat after the boundary (anchored to the current turn)
    # and was then cleared or replaced.
    replay = changed_before_chain or any(_is_request_only_context_message(message) for message in messages[:chain_index])
    if not replay and chain_id is not None:
        recorded = fingerprints.get(chain_id)
        replay = recorded is None or recorded != fingerprint
    if not replay:
        return request
    return request.override(messages=[without_response_chain_id(message) for message in messages])


def _response_ids_from_result(response: object) -> list[str]:
    model_response = response.model_response if isinstance(response, ExtendedModelResponse) else response
    candidates = model_response.result if isinstance(model_response, ModelResponse) else [model_response]
    response_ids = []
    for message in candidates:
        response_id = _response_chain_id(message)
        if response_id is not None and response_id not in response_ids:
            response_ids.append(response_id)
    return response_ids


def _with_recorded_context_fingerprint(response: object, *, fingerprint: str, state: object) -> object:
    """Associate the request-only context fingerprint with each ``resp_`` response id."""
    response_ids = _response_ids_from_result(response)
    if not response_ids:
        return response
    existing = _read_response_fingerprints(state)
    new_ids = [response_id for response_id in response_ids if response_id not in existing]
    if not new_ids:
        return response
    update = dict(existing)
    for response_id in new_ids:
        update[response_id] = fingerprint
    if len(update) > _MAX_RESPONSE_FINGERPRINTS:
        update = dict(list(update.items())[-_MAX_RESPONSE_FINGERPRINTS:])
    if isinstance(response, ExtendedModelResponse):
        model_response = response.model_response
        if isinstance(model_response, AIMessage):
            model_response = ModelResponse(result=[model_response])
        inner = response.command
        if inner is None:
            command = Command(update={DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: update})
        elif inner.update is None:
            command = replace(inner, update={DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: update})
        elif isinstance(inner.update, Mapping):
            command = replace(inner, update={**inner.update, DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: update})
        elif isinstance(inner.update, (list, tuple)):
            command = replace(inner, update=[*inner.update, (DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY, update)])
        else:
            logger.debug(
                "Preserving ExtendedModelResponse command without recording dynamic context fingerprint: unsupported update type %s",
                type(inner.update).__name__,
            )
            return response
        return replace(response, model_response=model_response, command=command)
    model_response = ModelResponse(result=[response]) if isinstance(response, AIMessage) else response
    if not isinstance(model_response, ModelResponse):
        return response
    return ExtendedModelResponse(model_response=model_response, command=Command(update={DYNAMIC_CONTEXT_RESPONSE_FINGERPRINTS_KEY: update}))


# ``INJECTED_USER_MESSAGE_ID_SUFFIX`` / ``strip_injected_user_message_id_suffix``
# are defined in ``deerflow.utils.messages`` and re-exported here, where the
# ID-swap they describe actually happens. Existing importers keep working.
__all__ = [
    "INJECTED_USER_MESSAGE_ID_SUFFIX",
    "DynamicContextMiddleware",
    "SubagentDateContextMiddleware",
    "is_dynamic_context_reminder",
    "strip_injected_user_message_id_suffix",
]


_DATE_TIMEZONE_ENV = "DEER_FLOW_DATE_TIMEZONE"


def _date_timezone() -> tzinfo | None:
    """Resolve the configured IANA timezone for injected dates, or None for server-local."""
    raw = os.environ.get(_DATE_TIMEZONE_ENV, "").strip()
    if not raw:
        return None
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # Only configuration-shaped failures degrade to server-local. A
        # BlockingError-style guard (blocking-I/O regression suite) or any
        # unrelated exception must propagate instead of being misread as an
        # invalid timezone name.
        logger.warning("Invalid %s=%r; falling back to the server-local timezone", _DATE_TIMEZONE_ENV, raw)
        return None


def _server_local_timezone_name() -> str | None:
    """IANA key of the server's local zone, or ``None`` when not resolvable.

    ``datetime.now().astimezone().tzinfo`` is always a plain fixed-offset
    ``datetime.timezone`` (an abbreviation such as ``CST`` is ambiguous and
    DST-churns), never a ``zoneinfo.ZoneInfo`` carrying an IANA key. The key is
    instead read from the platform: the ``TZ`` environment variable when it
    names a real zone, or the ``/etc/localtime`` symlink target on
    Linux/macOS. Only the symlink's *direct* target is read (``os.readlink``),
    not a fully resolved path: on macOS ``/etc/localtime`` points into
    ``/var/db/timezone/zoneinfo/`` whose own directory symlink resolves to a
    versioned path (``.../tz/<version>/zoneinfo/...``) that would defeat any
    fixed prefix list. The zone key is whatever follows the last ``/zoneinfo/``
    segment. Hosts with no symlink (Windows, stripped containers) return
    ``None``.
    """
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        try:
            return ZoneInfo(tz_env).key
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return None
    if not target.startswith("/"):
        target = posixpath.normpath(posixpath.join("/etc", target))
    zoneinfo_marker = "/zoneinfo/"
    marker_index = target.rfind(zoneinfo_marker)
    if marker_index == -1:
        return None
    key = target[marker_index + len(zoneinfo_marker) :]
    if not key or key.startswith("/") or ".." in key:
        return None
    return key


def _server_local_utc_offset_minutes() -> int:
    """Current UTC offset of the server's local zone, in minutes."""
    offset = datetime.now().astimezone().utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else 0


def _effective_date_timezone_name() -> str:
    """Stable label of the timezone the injected date actually follows.

    A configured, valid ``DEER_FLOW_DATE_TIMEZONE`` is reported by its IANA
    key; without one, the server-local zone is reported by its resolved IANA
    key when the platform exposes it. When no IANA key is recoverable the
    declaration falls back to a ``server-local(±HH:MM)`` sentinel carrying the
    current UTC offset - never a bare abbreviation, which would be ambiguous
    (``CST`` is shared by China, US Central, and Cuba) and would churn across
    DST. Declaring the effective zone (never a bare ``probed``) lets the
    assembly descriptor tell deployments that anchor the injected date
    differently apart.
    """
    tz = _date_timezone()
    if tz is not None:
        key = getattr(tz, "key", None)
        if isinstance(key, str) and key:
            return key
        return "UTC"
    local_key = _server_local_timezone_name()
    if local_key is not None:
        return local_key
    offset_minutes = _server_local_utc_offset_minutes()
    sign = "+" if offset_minutes >= 0 else "-"
    offset_minutes = abs(offset_minutes)
    return f"server-local({sign}{offset_minutes // 60:02d}:{offset_minutes % 60:02d})"


def _format_current_date() -> str:
    tz = _date_timezone()
    now = datetime.now(tz) if tz is not None else datetime.now()
    return now.strftime("%Y-%m-%d, %A")


def _format_current_date_reminder(current_date: str) -> str:
    return "\n".join(
        [
            "<system-reminder>",
            f"<current_date>{current_date}</current_date>",
            "</system-reminder>",
        ]
    )


def _extract_date(content: str) -> str | None:
    """Return the first <current_date> value found in *content*, or None."""
    m = _DATE_RE.search(content)
    return m.group(1) if m else None


def is_dynamic_context_reminder(message: object) -> bool:
    """Return whether *message* is a hidden dynamic-context reminder."""
    # DEPRECATED: HumanMessage reminders only exist in pre-PR checkpoints.
    # Once all active checkpoints are migrated, the HumanMessage branch can be
    # removed and this function can check SystemMessage exclusively.
    return isinstance(message, (HumanMessage, SystemMessage)) and bool(message.additional_kwargs.get(_DYNAMIC_CONTEXT_REMINDER_KEY))


def _last_injected_date(messages: list) -> str | None:
    """Scan messages in reverse and return the most recently injected date.

    Detection uses the ``dynamic_context_reminder`` additional_kwargs flag rather
    than content substring matching, so user messages containing ``<system-reminder>``
    are not mistakenly treated as injected reminders.

    The authoritative date is the ``reminder_date`` value in additional_kwargs of
    the date SystemMessage. Reminders without it (the separate ``<memory>``
    HumanMessage, or any future dateless reminder) carry no date and are skipped,
    so they cannot shadow the real date reminder.
    """
    for msg in reversed(messages):
        if not is_dynamic_context_reminder(msg):
            continue
        structured = msg.additional_kwargs.get(_REMINDER_DATE_KEY)
        if isinstance(structured, str) and structured:
            return structured
        # Backward-compat for checkpoints written before reminder_date existed:
        # the date lived in content. Scope the regex to SystemMessage so it never
        # runs on the user-influenceable memory HumanMessage (preserves the OWASP
        # role separation from #3630 and closes the memory date-spoofing hole).
        if isinstance(msg, SystemMessage):
            content_str = msg.content if isinstance(msg.content, str) else str(msg.content)
            date = _extract_date(content_str)
            if date is not None:
                return date
    return None


def _is_user_injection_target(message: object) -> bool:
    """Return whether *message* can receive a dynamic-context reminder."""
    if not isinstance(message, HumanMessage):
        return False
    if is_dynamic_context_reminder(message):
        return False
    if message.name == _SUMMARY_MESSAGE_NAME:
        return False
    if not is_genuine_user_message(message):
        return False
    # Prevent recursive ID-swap: a message whose ID ends with "__user" was
    # produced by a prior _make_reminder_and_user_messages call and must not
    # be processed again — doing so causes unbounded suffix growth
    # (id__user__user__user...) and ghost-message re-execution.
    # Using endswith (not substring "in") avoids false positives on IDs that
    # happen to contain "__user" in the middle.
    if message.id and str(message.id).endswith(INJECTED_USER_MESSAGE_ID_SUFFIX):
        return False
    return True


def _pre_existing_message_ids(runtime: Runtime | None) -> frozenset[str] | None:
    """Return server-pinned pre-run message IDs, or None when no boundary is pinned.

    None (embedded callers, unit tests) keeps the historical scan across the
    whole history. A present set restricts targets to messages introduced by
    the current run; an empty set means a first run.
    """
    context = getattr(runtime, "context", None)
    if not isinstance(context, dict) or CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY not in context:
        return None
    raw = context.get(CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY)
    if not isinstance(raw, (frozenset, set, list, tuple)):
        return None
    return frozenset(str(message_id) for message_id in raw if message_id)


def _find_user_injection_target(messages: list, pre_existing_ids: frozenset[str] | None) -> int | None:
    """Return the latest current-run message eligible for reminder injection."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if pre_existing_ids is not None and str(getattr(message, "id", "") or "") in pre_existing_ids:
            continue
        if _is_user_injection_target(message):
            return index
    return None


class SubagentDateContextMiddleware(AgentMiddleware):
    """Inject hidden current-date context once per built-in subagent execution.

    Built-in subagents need the same temporal anchor as the lead agent, but not
    its user-memory lookup, frozen-conversation ID swap, or midnight refresh
    lifecycle. Each subagent graph is one-shot and starts from fresh state, so a
    single ``before_agent`` update makes the date available before its first
    model call without coupling the two runtime paths.
    """

    def release_policy_parameters(self) -> dict[str, object]:
        """The injected date's effective timezone is this middleware's behaviour identity."""
        return {"current_date_timezone": _effective_date_timezone_name()}

    @staticmethod
    def _inject() -> dict:
        current_date = _format_current_date()
        reminder = _format_current_date_reminder(current_date)
        return {
            "messages": [
                SystemMessage(
                    content=reminder,
                    additional_kwargs={
                        "hide_from_ui": True,
                        _DYNAMIC_CONTEXT_REMINDER_KEY: True,
                        _REMINDER_DATE_KEY: current_date,
                    },
                )
            ]
        }

    @override
    def before_agent(self, state, runtime: Runtime) -> dict:
        return self._inject()

    @override
    async def abefore_agent(self, state, runtime: Runtime) -> dict | None:
        # _inject() can resolve DEER_FLOW_DATE_TIMEZONE through ZoneInfo,
        # which reads the OS zone database (or the tzdata wheel) on a cold
        # cache. SubagentDateContextMiddleware runs on the async subagent path,
        # where no assembly observer necessarily warmed that resolution first,
        # so the injection is offloaded like DynamicContextMiddleware does (see
        # #3402) to keep filesystem work off the event loop.
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._inject),
                timeout=_INJECT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "SubagentDateContextMiddleware: date injection timed out (%.1fs); skipping for this run",
                _INJECT_TIMEOUT_SECONDS,
            )
            return None


def _derive_injection_query(message: object) -> str | None:
    """Extract a bounded text query from the user message being injected on.

    Prefer the original user text preserved by UploadsMiddleware so file
    descriptions cannot consume the query budget. Otherwise handle plain
    text and multimodal lists. An empty original request remains query-less.
    """
    content = getattr(message, "content", None)
    additional_kwargs = getattr(message, "additional_kwargs", None)
    if isinstance(additional_kwargs, Mapping):
        original_content = additional_kwargs.get(ORIGINAL_USER_CONTENT_KEY)
        if isinstance(original_content, str):
            content = original_content
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                part = item["text"].strip()
                if part:
                    parts.append(part)
        text = " ".join(parts)
    else:
        return None
    text = text.strip()
    if not text:
        return None
    return text[:_INJECTION_QUERY_MAX_CHARS]


class DynamicContextMiddleware(AgentMiddleware):
    """Inject memory and current date as a SystemMessage <system-reminder>.

    First turn
    ----------
    Prepends a full system-reminder (memory + date) to the first HumanMessage and
    persists it (same message ID).  The first message is then frozen for the whole
    session — its content never changes again, so the prefix cache can hit on every
    subsequent turn.

    Fallback (missed earlier injection)
    -----------------------------------
    If an earlier turn ended without any reminder (e.g. the async ``abefore_agent``
    degraded path skipped injection on a timeout), the first-injection branch runs
    on a history that already holds several turns.  The reminder then attaches to
    the **last** user message instead: the ID-swap's ``{id}__user`` copy is
    appended by ``add_messages``, so attaching to an earlier message would move
    that stale prompt ahead of the current question and the model would answer
    the old prompt as the current turn.

    Midnight crossing
    -----------------
    If the conversation spans midnight, the current date differs from the date that
    was injected earlier.  In that case a lightweight date-update reminder is prepended
    to the **current** (last) HumanMessage and persisted.  Subsequent turns on the new
    day see the corrected date in history and skip re-injection.
    """

    state_schema = DynamicContextMiddlewareState

    def __init__(
        self,
        agent_name: str | None = None,
        *,
        app_config: AppConfig | None = None,
        memory_enabled: bool = True,
    ):
        super().__init__()
        self._agent_name = agent_name
        self._app_config = app_config
        self._memory_enabled = memory_enabled
        self._worker_reference_cache = WorkerReferenceCache()
        # Message ID of the ``__memory`` block this instance injected during
        # the current run's ``before_agent`` (assembly is per run). The
        # request-time journal selection trusts a non-checkpointed ``__memory``
        # message only when it carries this ID — a flagged memory message that
        # is neither checkpoint-proven nor self-produced cannot forge the
        # run's recorded memory identity.
        self._injected_memory_message_id: str | None = None
        self._injected_snapshot_message_ids: set[str] = set()

    def release_policy_parameters(self) -> dict[str, object]:
        """Declare memory/date behavior and request-only context delivery.

        ``memory_enabled`` gates the memory half of the injected context;
        ``shelf_index_max_entries`` / ``shelf_index_max_bytes`` change the
        model-visible ``<documents>`` block this middleware renders.
        The client context and worker reference entries describe request-only data.
        ``response_continuation_replay`` names the full-history replay strategy used
        when request-only context precedes the boundary or changes, worker assembly
        rewrites history before it, or no fingerprint was recorded for the
        continuation.
        All are model-visible policy, so the effective (post-config-resolution)
        values are part of the assembly identity — runs under different
        policies must not share a fingerprint.
        """
        max_entries, max_bytes = self._shelf_index_limits()
        pii_redaction_config = self._pii_redaction_config()
        return {
            "current_date_timezone": _effective_date_timezone_name(),
            "memory_enabled": self._memory_enabled,
            "shelf_index_max_entries": max_entries,
            "shelf_index_max_bytes": max_bytes,
            "client_context_delivery": "framed_request_message_after_system_prompt",
            "client_context_limits": client_context_limits(),
            "client_context_pii_redaction": bool(pii_redaction_config and pii_redaction_config.enabled),
            "worker_reference_delivery": "untrusted_human_message_before_current_turn",
            "worker_reference_limit": MAX_WORKER_REFERENCES,
            "response_continuation_replay": "full_history_on_pre_boundary_context_rewrite_or_after_boundary_context_change_or_missing_fingerprint",
        }

    def _pii_redaction_config(self) -> PiiRedactionConfig | None:
        return self._app_config.pii_redaction if self._app_config is not None else None

    def _build_full_reminder(self, runtime: Runtime | None = None, *, query: str | None = None) -> tuple[str, str | None, dict[str, object] | None]:
        """Return date, memory text and its frozen selection observation.

        Framework-owned data (date) is separated from user-owned data (memory)
        so the downstream SystemMessage carries only framework authority and
        memory stays at role:user — preventing untrusted content from gaining
        system privilege (OWASP LLM01).

        ``query`` is the optional current-turn text forwarded to the memory
        backend for query-aware fact ranking (issue #4495); ``None`` keeps the
        legacy confidence-only ordering.
        """
        from deerflow.agents.lead_agent.prompt import _get_memory_context

        injection_enabled = self._memory_enabled and (self._app_config.memory.enabled and self._app_config.memory.injection_enabled if self._app_config else True)
        injection_stats: dict[str, object] = {}
        if not injection_enabled:
            injection_stats.update(schema_version=1, status="disabled", eligible_fact_count=None, selected_fact_count=0)
        memory_context = (
            _get_memory_context(
                self._agent_name,
                app_config=self._app_config,
                user_id=resolve_runtime_user_id(runtime),
                query=query,
                injection_stats=injection_stats,
            )
            if injection_enabled
            else ""
        )
        current_date = _format_current_date()
        date_reminder = _format_current_date_reminder(current_date)

        memory_block = memory_context.strip() if memory_context else None

        return date_reminder, memory_block, injection_stats or None

    def _build_date_update_reminder(self) -> str:
        return _format_current_date_reminder(_format_current_date())

    def _disabled_memory_removals(self, messages: list) -> list[RemoveMessage]:
        """Remove only frozen memory messages owned by this middleware."""
        if self._memory_enabled:
            return []

        removals: list[RemoveMessage] = []
        for message in messages:
            message_id = str(message.id or "")
            if isinstance(message, HumanMessage) and message_id.endswith("__memory") and is_dynamic_context_reminder(message):
                removals.append(RemoveMessage(id=message_id))
        return removals

    def _read_failures_are_fatal(self, *, allow_io: bool = True) -> bool | None:
        from deerflow.agents.memory import memory_read_failures_are_fatal
        from deerflow.config.memory_config import get_memory_config

        if not self._memory_enabled:
            return False
        if self._app_config is None and not allow_io:
            return None  # get_memory_config() may reload config.yaml from disk.
        try:
            memory_config = self._app_config.memory if self._app_config else get_memory_config()
            if not memory_config.enabled or not memory_config.injection_enabled:
                return False
            return memory_read_failures_are_fatal(
                memory_config.manager_class,
                memory_config.backend_config,
                resolved_only=not allow_io,
            )
        except Exception:
            logger.exception("DynamicContextMiddleware: could not resolve memory read failure policy; treating the injection timeout as fatal")
            return True

    @staticmethod
    def _make_reminder_and_user_messages(
        original: HumanMessage,
        reminder_content: str,
        memory_content: str | None = None,
        *,
        reminder_date: str | None = None,
        memory_injection_stats: dict[str, object] | None = None,
    ) -> list[SystemMessage | HumanMessage]:
        """Return messages using the ID-swap technique.

        SystemMessage carries framework-owned data (date, metadata) — takes
        the original ID so add_messages replaces it in-place.  *reminder_date*
        is recorded in its additional_kwargs as the authoritative injected date
        (``_last_injected_date`` reads it instead of parsing content).  Optional
        HumanMessage carries user-owned memory content with ``{id}__memory``.
        The actual user message gets ``{id}__user``.

        SystemMessage is used — system context must not masquerade as user
        input (#3630).  Memory is deliberately kept as HumanMessage so
        user-influenceable content does not gain system authority (OWASP LLM01)
        — and it deliberately never carries ``reminder_date``.
        """
        stable_id = original.id or str(uuid.uuid4())
        messages: list[SystemMessage | HumanMessage] = []

        reminder_kwargs = {
            "hide_from_ui": True,
            _DYNAMIC_CONTEXT_REMINDER_KEY: True,
            **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dynamic_context"),
        }
        if reminder_date is not None:
            reminder_kwargs[_REMINDER_DATE_KEY] = reminder_date
        if memory_injection_stats is not None and not memory_content:
            reminder_kwargs[MEMORY_INJECTION_STATS_KEY] = dict(memory_injection_stats)
        messages.append(
            SystemMessage(
                content=reminder_content,
                id=stable_id,
                additional_kwargs=reminder_kwargs,
            )
        )

        if memory_content:
            messages.append(
                HumanMessage(
                    content=memory_content,
                    id=f"{stable_id}__memory",
                    additional_kwargs={
                        "hide_from_ui": True,
                        _DYNAMIC_CONTEXT_REMINDER_KEY: True,
                        **provenance_kwargs(ContentKind.MEMORY, "dynamic_context_memory"),
                        **({MEMORY_INJECTION_STATS_KEY: dict(memory_injection_stats)} if memory_injection_stats is not None else {}),
                    },
                )
            )

        # model_copy preserves response_metadata and any other message fields
        # that a hand-built HumanMessage call would silently drop, while the
        # explicit id keeps the {id}__user swap described in the docstring.
        messages.append(
            original.model_copy(
                update={"id": f"{stable_id}{INJECTED_USER_MESSAGE_ID_SUFFIX}"},
            )
        )
        return messages

    def _inject(self, state, runtime: Runtime | None = None) -> dict | None:
        messages = list(state.get("messages", []))
        if not messages:
            return None
        memory_removals = self._disabled_memory_removals(messages)

        current_date = _format_current_date()
        last_date = _last_injected_date(messages)
        logger.debug(
            "DynamicContextMiddleware._inject: msg_count=%d last_date=%r current_date=%r",
            len(messages),
            last_date,
            current_date,
        )

        pre_existing_ids = _pre_existing_message_ids(runtime)

        if last_date is None:
            # ── First turn: inject full reminder as a SystemMessage ─────
            #
            # Scan from the end so the reminder attaches to the LAST current-run
            # user injection target.  Normally that is also the only message.
            # But when an earlier turn ended without any reminder — e.g. the
            # async ``abefore_agent`` degraded path skipped injection on a
            # timeout — history already holds multiple turns and the ID-swap's
            # ``{id}__user`` copy is APPENDED by ``add_messages``; choosing an
            # earlier message here would move the old first user prompt to the
            # tail, ahead of the latest question, and the model would answer
            # the stale first message as if it were the current turn. The
            # pre-existing ID boundary also keeps a hidden-only turn (such as a
            # worker completion) from replaying an already-answered user turn.
            target_idx = _find_user_injection_target(messages, pre_existing_ids)
            if target_idx is None:
                return {"messages": memory_removals} if memory_removals else None
            date_reminder, memory_block, injection_stats = self._build_full_reminder(runtime, query=_derive_injection_query(messages[target_idx]))
            logger.info(
                "DynamicContextMiddleware: injecting full reminder (has_memory=%s) into last HumanMessage id=%r",
                memory_block is not None,
                messages[target_idx].id,
            )
            result_msgs = self._make_reminder_and_user_messages(messages[target_idx], date_reminder, memory_block, reminder_date=current_date, memory_injection_stats=injection_stats)
            return {"messages": [*memory_removals, *result_msgs]}

        if last_date == current_date:
            # ── Same day: nothing to do ──────────────────────────────────────────
            return {"messages": memory_removals} if memory_removals else None

        # ── Midnight crossed: inject date-update reminder as a SystemMessage ──
        last_human_idx = _find_user_injection_target(messages, pre_existing_ids)
        if last_human_idx is None:
            return {"messages": memory_removals} if memory_removals else None

        result_msgs = self._make_reminder_and_user_messages(messages[last_human_idx], self._build_date_update_reminder(), reminder_date=current_date)
        logger.info("DynamicContextMiddleware: midnight crossing detected — injected date update before current turn")
        return {"messages": [*memory_removals, *result_msgs]}

    @override
    def before_agent(self, state, runtime: Runtime) -> dict | None:
        result = self._inject(state, runtime)
        self._track_injected_memory_message(result)
        return result

    @override
    async def abefore_agent(self, state, runtime: Runtime) -> dict | None:
        # The opt-out cleanup is an in-memory ownership check and must not be
        # coupled to the time-boxed date/memory injection worker. Even if that
        # worker times out, stale recalled memory must be gone before the next
        # model call.
        memory_removals = self._disabled_memory_removals(list(state.get("messages", [])))
        # The warm path uses only this call's config and already-loaded class.
        # Cold discovery/config reload shares the injection's bounded worker,
        # never a second executor job after the timeout. Keep this value local:
        # a late worker must not overwrite another run's timeout policy.
        read_failures_are_fatal = self._read_failures_are_fatal(allow_io=False)

        def inject_with_policy():
            nonlocal read_failures_are_fatal
            if read_failures_are_fatal is None:
                read_failures_are_fatal = self._read_failures_are_fatal()
            return self._inject(state, runtime)

        # _inject() performs synchronous file I/O (memory JSON loading) and
        # potentially blocking network calls (tiktoken encoding download on
        # first use).  Offload to a thread so the event loop is never blocked
        # — a blocking call here starves all concurrent HTTP handlers (auth,
        # SSE heartbeats, etc.).  See issue #3402.
        #
        # Bounded timeout: if startup warm-up failed silently (e.g. network
        # blip during deploy), the first request's cold tiktoken download can
        # block for tens of minutes (OS TCP timeout).  Time-box injection so
        # the request degrades gracefully (no new dynamic-context update)
        # rather than hanging. Frozen context already in state remains active.
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(inject_with_policy),
                timeout=_INJECT_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            from deerflow.agents.memory import MemoryReadError

            # A worker that never started (or is still resolving policy) leaves
            # the policy unknown. Fail closed without waiting for that worker.
            if read_failures_are_fatal is not False:
                raise MemoryReadError("Required memory context retrieval timed out") from exc
            logger.warning(
                "DynamicContextMiddleware: injection timed out (%.1fs); skipping new memory/date injection for this turn",
                _INJECT_TIMEOUT_SECONDS,
            )
            return {"messages": memory_removals} if memory_removals else None
        self._track_injected_memory_message(result)
        return result

    def _track_injected_memory_message(self, update: dict | None) -> None:
        """Remember memory and observation carriers produced by this run.

        The journal event is emitted at model-request assembly time, where the
        injection's update dict is no longer available; the ID is the proof
        that a non-checkpointed ``__memory`` message in the request came from
        this middleware rather than from untrusted input.
        """
        if not isinstance(update, dict):
            return
        update_messages = update.get("messages")
        if not isinstance(update_messages, list):
            return
        for message in update_messages:
            if not isinstance(message, (HumanMessage, SystemMessage)) or not is_dynamic_context_reminder(message):
                continue
            message_id = str(message.id or "")
            if MEMORY_INJECTION_STATS_KEY in message.additional_kwargs:
                self._injected_snapshot_message_ids.add(message_id)
            if isinstance(message, HumanMessage) and message_id.endswith("__memory"):
                self._injected_memory_message_id = message_id

    def _is_trusted_context_message(self, message: HumanMessage | SystemMessage, runtime: Runtime | None) -> bool:
        message_id = str(message.id or "")
        if message_id == self._injected_memory_message_id or message_id in self._injected_snapshot_message_ids:
            return True
        context = getattr(runtime, "context", None)
        pre_existing_ids = context.get(CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY) if isinstance(context, dict) else None
        return isinstance(pre_existing_ids, (frozenset, set, list, tuple)) and message_id in pre_existing_ids

    def _effective_memory_message_for_request(self, messages: list, runtime: Runtime | None) -> HumanMessage | None:
        """Find server-created memory that is effective for this run.

        A first-run block must carry the ID this middleware injected during
        ``before_agent``. A reused block must have existed in the checkpoint
        before the run; the Gateway strips the reminder marker from untrusted
        input so a caller cannot replace a known checkpoint ID with forged
        provenance. With memory disabled (``memory_enabled=False``) no block
        is ever effective: the opt-out removes this middleware's frozen
        memory messages, and the run must not record a memory identity for
        one (upstream's ``_record_effective_memory`` gate, preserved here).
        """
        if not self._memory_enabled:
            return None
        for message in messages:
            if not isinstance(message, HumanMessage):
                continue
            message_id = str(message.id or "")
            if not message_id.endswith("__memory") or not is_dynamic_context_reminder(message) or not isinstance(message.content, str):
                continue
            if self._is_trusted_context_message(message, runtime):
                return message
        return None

    def _memory_injection_for_request(self, messages: list, runtime: Runtime | None, memory_message: HumanMessage | None) -> dict[str, object] | None:
        if not self._memory_enabled:
            return {"status": "disabled", "eligible": None, "selected": 0, "injected": 0, "withheld": None}
        has_memory_content = memory_message is not None and bool(memory_message.content.strip())
        carrier = memory_message
        if carrier is None:
            for message in messages:
                if not isinstance(message, (SystemMessage, HumanMessage)) or not is_dynamic_context_reminder(message) or not self._is_trusted_context_message(message, runtime):
                    continue
                # Date SystemMessages inherit the user's ID; only HumanMessages use this suffix to identify memory.
                if isinstance(message, HumanMessage) and (message.id or "").endswith("__memory"):
                    continue
                if MEMORY_INJECTION_STATS_KEY in message.additional_kwargs:
                    carrier = message
                    break
                # A legacy date-only checkpoint has unknown counts. Prefer a stats-bearing snapshot over a date refresh.
                if carrier is None and _last_injected_date([message]) is not None:
                    carrier = message
        if carrier is None:
            return None
        stats = carrier.additional_kwargs.get(MEMORY_INJECTION_STATS_KEY)
        if isinstance(stats, dict) and type(stats.get("schema_version")) is int and stats["schema_version"] == 1:
            eligible = stats.get("eligible_fact_count")
            selected = stats.get("selected_fact_count")
            if stats.get("status") == "known" and type(eligible) is int and type(selected) is int and 0 <= selected <= eligible and (has_memory_content or selected == 0):
                fresh = str(carrier.id or "") in self._injected_snapshot_message_ids
                status = ("fresh" if memory_message is not None else "empty") if fresh else "reused"
                return {"status": status, "eligible": eligible, "selected": selected, "injected": selected, "withheld": eligible - selected}
            if stats.get("status") == "disabled" and eligible is None and type(selected) is int and selected == 0 and memory_message is None:
                return {"status": "disabled", "eligible": None, "selected": 0, "injected": 0, "withheld": None}
        return {"status": "unknown", "eligible": None, "selected": None, "injected": None if has_memory_content else 0, "withheld": None}

    def _shelf_index_limits(self) -> tuple[int, int]:
        """Shelf index caps without I/O: the assembly config, else defaults."""
        if self._app_config is not None:
            projects = self._app_config.projects
            return projects.shelf_index_max_entries, projects.shelf_index_max_bytes
        from deerflow.config.projects_config import ProjectsConfig

        defaults = ProjectsConfig()
        return defaults.shelf_index_max_entries, defaults.shelf_index_max_bytes

    def _assemble_project_request(self, request: ModelRequest) -> tuple[ModelRequest, str | None, str | None]:
        """Insert at most one transient ``<project>`` message into the request.

        Pure rendering over the admission-pinned snapshot (no I/O): this
        injector's own recognized transient messages are removed from the
        request copy first, so re-assembling an already decorated request
        stays idempotent and instructions never accumulate across calls. The
        message carries the ``<project>`` block plus, for a nonempty shelf,
        the bounded ``<documents>`` index appended after ``</project>`` — both
        rendered fresh from the pinned snapshot on every model call (§7.2).
        The message is placed immediately before the genuine current-run user
        message and is never returned as a state update, so checkpoints and
        ``state["messages"]`` never contain it. Returns the rendered block
        texts (``None`` when absent) for the audit fingerprints.
        """
        runtime = getattr(request, "runtime", None)
        original = list(getattr(request, "messages", None) or [])
        messages = [message for message in original if not is_project_context_message(message)]
        snapshot = pinned_project_snapshot(runtime)
        include_memory = self._memory_enabled and (self._app_config is None or (self._app_config.memory.enabled and self._app_config.memory.injection_enabled))
        project_block = render_project_block(snapshot, include_memory=include_memory)
        if project_block is None:
            if len(messages) == len(original):
                return request, None, None
            return request.override(messages=messages), None, None
        max_entries, max_bytes = self._shelf_index_limits()
        documents_block = render_documents_block(snapshot, max_entries=max_entries, max_bytes=max_bytes)
        block = project_block if documents_block is None else f"{project_block}\n{documents_block}"
        index = project_context_insertion_index(messages, runtime)
        run_id = None
        context = getattr(runtime, "context", None)
        if isinstance(context, dict) and isinstance(context.get("run_id"), str):
            run_id = context["run_id"]
        message = build_project_context_message(block, run_id)
        return request.override(messages=[*messages[:index], message, *messages[index:]]), project_block, documents_block

    def _assemble_client_request(self, request: ModelRequest) -> ModelRequest:
        """Insert the run's ``context.client`` as one transient data message.

        The values come from the request body, so they never enter system
        text: the block is rendered (and sanitized again — direct graph
        callers bypass the Gateway) from ``runtime.context["client"]`` into a
        hidden HumanMessage right after the leading SystemMessages, where an
        unchanged client keeps the cached prefix stable across runs. Like the
        project message it is request-only: never a state update and never
        flagged ``dynamic_context_reminder``, so a later run without
        ``client`` simply has no block. It is added inside the outer
        ``PiiRedactionMiddleware``, so the configured policy is applied here.
        """
        context = getattr(getattr(request, "runtime", None), "context", None)
        block = render_client_context_for_prompt(context.get("client")) if isinstance(context, dict) else None
        if block is None:
            return request
        block = redact_text(block, self._pii_redaction_config())
        message = HumanMessage(
            content=block,
            additional_kwargs={
                "hide_from_ui": True,
                **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dynamic_context_client"),
            },
        )
        return request.override(messages=insert_after_leading_system_messages(list(request.messages), [message]))

    def _assemble_language_request(self, request: ModelRequest) -> ModelRequest:
        locale = ui_locale(getattr(getattr(request, "runtime", None), "context", None))
        if locale is None:
            return request
        message = HumanMessage(
            content=f"<response_language_preference>\nPreferred language: {UI_LANGUAGES[locale]} ({locale})\n</response_language_preference>",
            additional_kwargs={"hide_from_ui": True, **provenance_kwargs(ContentKind.MIDDLEWARE_INJECTION, "dynamic_context_language")},
        )
        return request.override(messages=insert_after_leading_system_messages(list(request.messages), [message]))

    def _record_context_event(self, messages: list, runtime: Runtime | None, project_block: str | None, documents_block: str | None) -> None:
        """Emit the run's single ``context:memory`` audit event, when due.

        Fires once per run (the journal dedupes) at the first successful
        model-request assembly, whenever a memory block, the project block or
        the shelf index was actually supplied. ``content_sha256`` covers only
        the selected persisted ``__memory`` message (``None`` when none exists
        — e.g. a project-only run); ``project_context_revision`` /
        ``project_shelf_revision`` are the sha256 fingerprints of the rendered
        ``<project>`` / ``<documents>`` text (``None`` when no such block was
        delivered). All are audit fingerprints: never compared, never stored
        in additional_kwargs, and unable to reconstruct the underlying text.
        The frozen selection counts are included when available; an explicit
        empty, disabled, or legacy date-only observation also emits an event without a hash.
        Runs supplying neither context nor an observation keep no-event behavior.
        """
        context = getattr(runtime, "context", None)
        journal = context.get("__run_journal") if isinstance(context, dict) else None
        if journal is None:
            return

        message = self._effective_memory_message_for_request(messages, runtime)
        memory_injection = self._memory_injection_for_request(messages, runtime, message)
        content_sha256 = hashlib.sha256(message.content.encode("utf-8")).hexdigest() if message is not None else None
        project_context_revision = hashlib.sha256(project_block.encode("utf-8")).hexdigest() if project_block is not None else None
        project_shelf_revision = hashlib.sha256(documents_block.encode("utf-8")).hexdigest() if documents_block is not None else None
        if content_sha256 is None and project_context_revision is None and project_shelf_revision is None and memory_injection is None:
            return

        try:
            journal.record_memory_context(
                content_sha256=content_sha256,
                project_context_revision=project_context_revision,
                project_shelf_revision=project_shelf_revision,
                **({"memory_injection": memory_injection} if memory_injection is not None else {}),
            )
        except Exception:
            logger.debug("Failed to record effective memory context", exc_info=True)

    @override
    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelCallResult:
        request, project_block, documents_block = self._assemble_project_request(request)
        request = self._assemble_client_request(request)
        request = self._assemble_language_request(request)
        request = _replay_request_if_context_precedes_chain(request)
        fingerprint = _request_only_context_fingerprint(request.messages)
        # Worker references require the async Gateway runtime to read task snapshots.
        response = handler(request)
        response = _with_recorded_context_fingerprint(response, fingerprint=fingerprint, state=getattr(request, "state", None))
        # Record only after the call succeeded: a failed assembly must not
        # claim the context was delivered.
        self._record_context_event(request.messages, getattr(request, "runtime", None), project_block, documents_block)
        return response

    @override
    async def awrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]) -> ModelCallResult:
        request, project_block, documents_block = self._assemble_project_request(request)
        request = self._assemble_client_request(request)
        request = self._assemble_language_request(request)
        before_worker_messages = list(request.messages)
        before_worker_request = request
        request = await assemble_worker_references_request(request, pii_redaction_config=self._pii_redaction_config(), cache=self._worker_reference_cache)
        request = _replay_request_if_context_precedes_chain(request, previous_messages=None if request is before_worker_request else before_worker_messages)
        fingerprint = _request_only_context_fingerprint(request.messages)
        response = await handler(request)
        response = _with_recorded_context_fingerprint(response, fingerprint=fingerprint, state=getattr(request, "state", None))
        self._record_context_event(request.messages, getattr(request, "runtime", None), project_block, documents_block)
        return response
