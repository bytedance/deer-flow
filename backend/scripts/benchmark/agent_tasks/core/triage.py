"""Classify why a trial ended before scoring its checks.

Triage categories (see ``GradeRecord`` in ``bundle.py``):
- ``blocked``: harness failure, incomplete/mismatched evidence, or
  provider/infrastructure failure ended the run; excluded from pass rates
  (``passed = None``).
- ``eval_error``: a check itself failed to execute, evidence did not match its
  directory/plan, or the scripted model hit a ``ScriptFault``; excluded from
  pass rates (``passed = None``).
- ``budget``: wall timeout, run limit stop reason, or token budget exceeded;
  graded normally and counted in pass rates.
- ``behavior``: everything else; graded normally and counted in pass rates.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .bundle import CheckResult, Triage, TrialBundle, TrialMetrics, TrialRecord

# RunRow.stop_reason values produced by DeerFlow resource/loop limit guards.
# ``safety_capped`` (set by SafetyFinishReasonMiddleware when the provider stops
# a response for safety) is intentionally excluded: it is not a resource limit,
# so such trials stay in ``behavior`` (carrying the ``safety_capped`` flag) and
# still count in the pass rate.
LIMIT_STOP_REASONS: frozenset[str] = frozenset(
    {
        "token_capped",
        "turn_capped",
        "loop_capped",
        "recursion_capped",
        "subagent_limit_capped",
        "model_length_capped",
    }
)

# RunRow.stop_reason values caused by worker/process infrastructure interruption.
INFRA_STOP_REASONS: frozenset[str] = frozenset(
    {
        "worker_shutdown",
        "orphan_recovery",
        "scheduled_task_orphan_recovered",
        "model_stream_interrupted",
    }
)

# LLMErrorHandlingMiddleware fallback error_reason values that indicate provider
# or infrastructure trouble (deliberately excluding ``context_overflow`` and ``generic``).
PROVIDER_FALLBACK_REASONS: frozenset[str] = frozenset(
    {
        "auth",
        "quota",
        "burst_rate",
        "transient",
        "busy",
        "admission",
        "empty_response",
        "circuit_open",
    }
)

_PROVIDER_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 408, 429, 500, 502, 503, 504, 529})

# Fallback exception class list used ONLY when ``state.json`` is missing/unusable
# or has no ``deerflow_error_fallback`` marker, and for retry-pending timeouts.
# The middleware's structured marker in ``state.json`` is the primary authority.
_PROVIDER_EXCEPTION_CLASSES: tuple[tuple[str, frozenset[str]], ...] = (
    ("rate_limited", frozenset({"RateLimitError", "TooManyRequestsError", "ResourceExhausted", "ThrottlingException"})),
    ("quota_exceeded", frozenset({"InsufficientQuotaError", "QuotaExceededError"})),
    ("auth_error", frozenset({"AuthenticationError", "PermissionDeniedError", "UnauthorizedError", "InvalidApiKeyError"})),
    (
        "connection_error",
        frozenset(
            {
                "APIConnectionError",
                "APITimeoutError",
                "ConnectError",
                "ConnectTimeout",
                "ReadTimeout",
                "WriteTimeout",
                "PoolTimeout",
                "ReadError",
                "WriteError",
                "CloseError",
                "LocalProtocolError",
                "NetworkError",
                "RemoteProtocolError",
                "ConnectionError",
                "ConnectionRefusedError",
                "ConnectionResetError",
                "ConnectionAbortedError",
                "BrokenPipeError",
                "SSLError",
                "TimeoutException",
                "TimeoutError",
                "StreamChunkTimeoutError",
                "DeadlineExceeded",
            }
        ),
    ),
    (
        "server_error",
        frozenset(
            {
                "InternalServerError",
                "ServiceUnavailableError",
                "ServiceUnavailable",
                "BadGatewayError",
                "GatewayTimeoutError",
                "OverloadedError",
            }
        ),
    ),
    (
        "provider_error",
        frozenset(
            {
                "EmptyModelResponseError",
                "AdmissionError",
                "CircuitBreakerOpen",
            }
        ),
    ),
)

# Generic HTTP wrapper classes whose error text carries the HTTP status code.
_HTTP_WRAPPER_EXCEPTION_CLASSES: frozenset[str] = frozenset(
    {
        "apistatuserror",
        "httpstatuserror",
        "apierror",
        "scriptedprovidererror",
    }
)

# Without state, an error counts as the agent's ONLY by an explicit exception
# class in ``metadata.error_type`` (or a run stop_reason), never from words in
# the error message.
_AGENT_OWNED_EXCEPTION_CLASSES: frozenset[str] = frozenset(
    {
        "graphrecursionerror",
        "contextoverflowerror",
        "contextlengthexceedederror",
    }
)

_SCRIPT_FAULT_CLASS = "scriptfault"

_EXCEPTION_CLASS_TO_FLAG: dict[str, str] = {name.casefold(): flag for flag, names in _PROVIDER_EXCEPTION_CLASSES for name in names}

_LEADING_EXCEPTION_RE = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)*([A-Za-z_][A-Za-z0-9_]*)(?:\s*[:(\[]|\s*$)")

# Tier 3: HTTP status codes only when paired with explicit HTTP/status/error-code
# or httpx Client/Server error context.
_HTTP_STATUS_CONTEXT_RE = re.compile(
    r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?:\s+(?:status|error)(?:\s+code)?)?|status[_\s-]?code|error[_\s-]?code)\s*[:=#]?\s*(401|403|408|429|500|502|503|504|529)\b"
    r"|\b(?:client|server)\s+error\s+['\"]?(401|403|408|429|500|502|503|504|529)\b",
    re.IGNORECASE,
)

_THREAD_DATA_KEYS: tuple[str, ...] = ("workspace_path", "uploads_path", "outputs_path")


@dataclass(frozen=True)
class TriageDecision:
    triage: Triage
    reason: str
    flags: list[str]


def select_stop_reason(runs: Sequence[Any]) -> str | None:
    """Pick the governing ``stop_reason`` across every run record of a trial.

    Precedence:
    1. Any infrastructure stop reason (blocks the trial).
    2. Otherwise any limit stop reason (makes the trial ``budget``).
    3. Otherwise the last non-empty stop reason (e.g. ``safety_capped``).
    """
    reasons: list[str] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        raw = run.get("stop_reason")
        if isinstance(raw, str) and raw.strip():
            reasons.append(raw.strip())
    for reason in reasons:
        if reason in INFRA_STOP_REASONS:
            return reason
    for reason in reasons:
        if reason in LIMIT_STOP_REASONS:
            return reason
    return reasons[-1] if reasons else None


def _status_to_flag(status: int) -> str:
    if status == 429:
        return "rate_limited"
    if status in {401, 403}:
        return "auth_error"
    if status == 408:
        return "connection_error"
    if status >= 500:
        return "server_error"
    return "provider_error"


def _leading_exception_class(text: str) -> str | None:
    match = _LEADING_EXCEPTION_RE.match(text)
    if match is None:
        return None
    return match.group(1).casefold()


def _match_exception_name(text: str) -> str | None:
    name = _leading_exception_class(text)
    if name is None:
        return None
    return _EXCEPTION_CLASS_TO_FLAG.get(name)


def _match_provider_error(text: str, *, error_type: str = "") -> str | None:
    """Classify provider/transport error evidence conservatively.

    Order of trust:
    1. When ``error_type`` is present, match it against the provider/transport
       class list; for generic HTTP wrapper classes (``APIStatusError``,
       ``HTTPStatusError``, ``APIError``, ``ScriptedProviderError``), also check
       explicit HTTP status context in ``text``. Other explicit exception classes
       (such as ``ScriptError``) return ``None`` even if ``text`` mentions a
       provider class or status code.
    2. When ``error_type`` is absent, match a leading provider/transport
       exception class name in ``text``.
    3. When ``error_type`` is absent, match a provider HTTP status code only
       when paired with explicit HTTP/status/error-code context.

    Bare numbers (e.g. ``expected 500 rows``) and loose prose never match or
    suppress provider evidence.
    """
    if error_type:
        flag = _match_exception_name(error_type)
        if flag is not None:
            return flag
        err_cls = _leading_exception_class(error_type)
        if err_cls in _HTTP_WRAPPER_EXCEPTION_CLASSES and text:
            status_match = _HTTP_STATUS_CONTEXT_RE.search(text)
            if status_match is not None:
                return _status_to_flag(int(status_match.group(1) or status_match.group(2)))
        return None

    if text:
        flag = _match_exception_name(text)
        if flag is not None:
            return flag

        status_match = _HTTP_STATUS_CONTEXT_RE.search(text)
        if status_match is not None:
            return _status_to_flag(int(status_match.group(1) or status_match.group(2)))

    return None


def _extract_thread_ids_from_thread_data(state: Mapping[str, Any]) -> set[str]:
    """Extract thread IDs from ``values.thread_data`` paths written by ``ThreadDataMiddleware``."""
    values = state.get("values")
    if not isinstance(values, Mapping):
        return set()
    thread_data = values.get("thread_data")
    if not isinstance(thread_data, Mapping):
        return set()
    found: set[str] = set()
    for key in _THREAD_DATA_KEYS:
        raw = thread_data.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        parts = [part for part in re.split(r"[/\\]+", raw) if part]
        for idx in range(len(parts) - 2):
            if parts[idx] == "threads" and parts[idx + 2] == "user-data" and parts[idx + 1]:
                found.add(parts[idx + 1])
    return found


def _extract_state_run_ids(state: Mapping[str, Any]) -> list[str]:
    values = state.get("values")
    if not isinstance(values, Mapping):
        return []
    messages = values.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return []
    run_ids: list[str] = []
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        additional = msg.get("additional_kwargs")
        if not isinstance(additional, Mapping):
            continue
        rid = additional.get("run_id")
        if isinstance(rid, str) and rid.strip():
            run_ids.append(rid.strip())
    return run_ids


def _state_binding(
    state: Mapping[str, Any] | None,
    record: TrialRecord,
    runs: Sequence[Any],
) -> tuple[Mapping[str, Any] | None, str]:
    """Verify that ``state.json`` belongs to ``record.thread_id`` (and the final run).

    Returns ``(usable_state_or_None, status)`` where status is one of
    ``"missing"``, ``"matched"``, ``"unverified"``, ``"mismatch"``.
    """
    if state is None:
        return None, "missing"
    if not isinstance(state, Mapping):
        return None, "unverified"
    expected_thread_id = record.thread_id
    if not isinstance(expected_thread_id, str) or not expected_thread_id.strip():
        return None, "unverified"

    thread_matched = False

    if "thread_id" in state and state["thread_id"] is not None:
        if not isinstance(state["thread_id"], str) or state["thread_id"] != expected_thread_id:
            return None, "mismatch"
        thread_matched = True

    data_tids = _extract_thread_ids_from_thread_data(state)
    if data_tids:
        if any(tid != expected_thread_id for tid in data_tids):
            return None, "mismatch"
        thread_matched = True

    state_run_ids = _extract_state_run_ids(state)
    if state_run_ids and record.run_ids:
        expected_set = set(record.run_ids)
        if any(rid not in expected_set for rid in state_run_ids):
            return None, "mismatch"
        if record.run_ids[-1] not in state_run_ids:
            return None, "mismatch"

    state_meta = state.get("metadata")
    state_trace = state_meta.get("deerflow_trace_id") if isinstance(state_meta, Mapping) else None
    if isinstance(state_trace, str) and state_trace:
        last_run = _last_run_record(record, runs)
        run_meta = last_run.get("metadata") if isinstance(last_run, Mapping) else None
        run_trace = run_meta.get("deerflow_trace_id") if isinstance(run_meta, Mapping) else None
        if isinstance(run_trace, str) and run_trace and state_trace != run_trace:
            return None, "mismatch"

    if not thread_matched:
        return None, "unverified"
    values = state.get("values")
    messages = values.get("messages") if isinstance(values, Mapping) else None
    if not isinstance(messages, list) or not messages or not all(isinstance(msg, Mapping) and isinstance(msg.get("type"), str) for msg in messages):
        return None, "messages_missing"
    return state, "matched"


def _last_run_record(record: TrialRecord, runs: Sequence[Any]) -> Mapping[str, Any] | None:
    if record.run_ids:
        last_id = record.run_ids[-1]
        for run in reversed(runs):
            if isinstance(run, Mapping) and run.get("run_id") == last_id:
                return run
    for run in reversed(runs):
        if isinstance(run, Mapping):
            return run
    return None


def _events_for_last_run(record: TrialRecord, runs: Sequence[Any], events: Sequence[Any]) -> Sequence[Any]:
    last_run_id: str | None = record.run_ids[-1] if record.run_ids else None
    if last_run_id is None:
        last_run = _last_run_record(record, runs)
        if isinstance(last_run, Mapping) and isinstance(last_run.get("run_id"), str):
            last_run_id = last_run["run_id"]
    if last_run_id is None:
        return events
    scoped = [event for event in events if isinstance(event, Mapping) and event.get("run_id") == last_run_id]
    return scoped if scoped else events


def _run_ended_in_error(record: TrialRecord, runs: Sequence[Any], events: Sequence[Any]) -> bool:
    scoped_events = _events_for_last_run(record, runs, events)
    terminal_status: str | None = None
    for event in reversed(scoped_events):
        if isinstance(event, Mapping) and event.get("event_type") == "run.terminal":
            content = event.get("content")
            if isinstance(content, Mapping) and isinstance(content.get("status"), str):
                terminal_status = content["status"]
            break
    last_run = _last_run_record(record, runs)
    run_status = last_run.get("status") if isinstance(last_run, Mapping) else None
    # Check ``error`` before ``success`` so one source saying ``success`` cannot
    # mask a conflicting ``error`` from the other.
    if terminal_status == "error" or run_status == "error":
        return True
    if terminal_status == "success" or run_status == "success":
        return False
    if terminal_status is not None:
        return False
    return any(isinstance(e, Mapping) and e.get("event_type") == "run.error" for e in scoped_events)


def _last_state_ai_message(state: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not isinstance(state, Mapping):
        return None
    values = state.get("values")
    if not isinstance(values, Mapping):
        return None
    messages = values.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return None
    for msg in reversed(messages):
        if isinstance(msg, Mapping) and msg.get("type") == "ai":
            return msg
    return None


def _state_fallback_kwargs(state: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    last_state_ai = _last_state_ai_message(state)
    if last_state_ai is None:
        return None
    additional = last_state_ai.get("additional_kwargs")
    if isinstance(additional, Mapping) and additional.get("deerflow_error_fallback") is True:
        return additional
    return None


def model_error_details(bundle: TrialBundle) -> tuple[int | None, str | None]:
    """Report the structured status and type from the same evidence triage used."""
    record, runs = bundle.record, bundle.runs
    state, _ = _state_binding(bundle.state, record, runs)
    fallback = _state_fallback_kwargs(state)
    if fallback is not None:
        status = fallback.get("error_status_code")
        kind = fallback.get("error_type")
        return status if type(status) is int else None, kind if isinstance(kind, str) else None
    for event in reversed(_events_for_last_run(record, runs, bundle.events)):
        if isinstance(event, Mapping) and event.get("event_type") == "llm.error":
            meta = event.get("metadata")
            kind = meta.get("error_type") if isinstance(meta, Mapping) else None
            return None, kind if isinstance(kind, str) else None
    return None, None


def _tail_events_after_last_lead_response(events: Sequence[Any]) -> Sequence[Any]:
    last_lead_ai_index = -1
    for idx, event in enumerate(events):
        if not isinstance(event, Mapping) or event.get("event_type") != "llm.ai.response":
            continue
        meta = event.get("metadata")
        caller = meta.get("caller") if isinstance(meta, Mapping) else None
        if caller in (None, "lead_agent"):
            last_lead_ai_index = idx
    return events[last_lead_ai_index + 1 :]


def _detect_script_fault(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    *,
    state: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a reason when ``ScriptFault`` ended the run (with or without state)."""
    if not _run_ended_in_error(record, runs, events):
        return None

    fallback = _state_fallback_kwargs(state)
    if fallback is not None:
        err_type = str(fallback.get("error_type") or "").strip()
        if _leading_exception_class(err_type) == _SCRIPT_FAULT_CLASS:
            detail = str(fallback.get("error_detail") or err_type).strip()
            return f"script fault: {detail[:200]}"

    tail_events = _tail_events_after_last_lead_response(_events_for_last_run(record, runs, events))
    for event in reversed(tail_events):
        if not isinstance(event, Mapping) or event.get("event_type") not in ("llm.error", "run.error"):
            continue
        meta = event.get("metadata")
        err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
        if _leading_exception_class(err_type) == _SCRIPT_FAULT_CLASS:
            content_text = str(event.get("content") or "").strip()
            summary = f"{err_type}: {content_text}" if content_text else err_type
            return f"script fault: {summary[:200]}"

    return None


def _has_agent_owned_error(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    metrics: TrialMetrics,
) -> bool:
    """Without state, attribute an error to the agent ONLY by stop_reason or ``metadata.error_type``."""
    stop_reason = select_stop_reason(runs) or metrics.stop_reason
    if stop_reason is not None and stop_reason not in INFRA_STOP_REASONS:
        return True
    tail_events = _tail_events_after_last_lead_response(_events_for_last_run(record, runs, events))
    for event in reversed(tail_events):
        if not isinstance(event, Mapping) or event.get("event_type") not in ("llm.error", "run.error"):
            continue
        meta = event.get("metadata")
        err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
        if err_type and _leading_exception_class(err_type) in _AGENT_OWNED_EXCEPTION_CLASSES:
            return True
    return False


def _detect_terminal_provider_error(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    *,
    state: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Return ``(flag, reason)`` if a provider/infra failure ended the run."""
    if not _run_ended_in_error(record, runs, events):
        return None

    # 1. Primary authority: LLMErrorHandlingMiddleware's structured fallback
    #    marker on the last AI message in a thread-verified ``state.json``.
    fallback = _state_fallback_kwargs(state)
    if fallback is not None:
        err_reason = str(fallback.get("error_reason") or "").strip()
        status_code = fallback.get("error_status_code")
        err_type = str(fallback.get("error_type") or "").strip()
        detail = str(fallback.get("error_detail") or err_type or "").strip()
        if isinstance(status_code, int) and status_code in (402, 404):
            return "provider_error", f"provider account or model unavailable (HTTP {status_code})"
        if err_reason in PROVIDER_FALLBACK_REASONS:
            if err_reason in {"auth", "quota", "burst_rate"}:
                flag = _fallback_reason_to_flag(err_reason)
            elif isinstance(status_code, int) and not isinstance(status_code, bool) and status_code in _PROVIDER_HTTP_STATUSES:
                flag = _status_to_flag(status_code)
            else:
                flag = _match_provider_error(detail, error_type=err_type) or _fallback_reason_to_flag(err_reason)
            return flag, f"provider error ({err_reason}): {detail or 'fallback response'}"
        # The middleware classified this error as non-provider (e.g. ``generic``
        # or ``context_overflow``); trust it instead of falling through.
        return None

    # 2. Fallback when ``state.json`` is missing/unusable or carries no fallback
    #    marker: inspect ``llm.error`` and ``run.error`` events after the last
    #    successful lead-agent ``llm.ai.response`` so earlier recovered errors
    #    do not block.
    tail_events = _tail_events_after_last_lead_response(_events_for_last_run(record, runs, events))
    for event in reversed(tail_events):
        if not isinstance(event, Mapping) or event.get("event_type") != "llm.error":
            continue
        meta = event.get("metadata")
        err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
        content_text = str(event.get("content") or "").strip()
        flag = _match_provider_error(content_text, error_type=err_type)
        if flag is not None:
            summary = f"{err_type}: {content_text}" if err_type and not content_text.startswith(err_type) else (content_text or err_type)
            return flag, f"provider llm.error: {summary[:200]}"

    for event in reversed(tail_events):
        if isinstance(event, Mapping) and event.get("event_type") == "run.error":
            meta = event.get("metadata")
            err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
            content_text = str(event.get("content") or "").strip()
            flag = _match_provider_error(content_text, error_type=err_type)
            if flag is not None:
                summary = f"{err_type}: {content_text}" if err_type and not content_text.startswith(err_type) else (content_text or err_type)
                return flag, f"provider run.error: {summary[:200]}"

    return None


# The middleware logs the retry decision before sleeping. The journal records
# the failed call (or an empty AI response), but not the retry event itself.
_RETRY_WARNING = re.compile(r"llm_error_handling_middleware - WARNING - Transient LLM error on attempt \d+/\d+; retrying in \d+ms: (.*)")


def _known_provider_error_at_timeout(record: TrialRecord, runs: Sequence[Any], events: Sequence[Any]) -> tuple[str, str] | None:
    """The last model or tool evidence of the interrupted run is an ``llm.error`` of a known provider or transport class."""
    for event in reversed(_tail_events_after_last_lead_response(_events_for_last_run(record, runs, events))):
        if not isinstance(event, Mapping):
            continue
        kind = event.get("event_type")
        if kind == "llm.tool.result":
            return None
        if kind == "llm.error":
            meta = event.get("metadata")
            err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
            message = str(event.get("content") or "").strip()
            flag = _match_provider_error(message, error_type=err_type)
            if flag is None:
                return None
            summary = f"{err_type}: {message}" if err_type and not message.startswith(err_type) else (message or err_type)
            return flag, f"provider retry pending at wall timeout: {summary[:200]}"
    return None


def _detect_retry_pending_timeout(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    gateway_log: str,
) -> tuple[str, str] | None:
    """Only the last model/tool action of the interrupted run can still be pending.

    The Gateway's retry warning in the trial's log says that a retry was
    pending, whatever caused it. The wording of a log line is no contract, so
    without the warning a failure of a known provider or transport class still
    counts: after such an error the Gateway is either waiting to retry or
    writing its fallback, and neither is the agent's time.
    """
    if record.status != "timeout" or not record.expects_run_evidence:
        return None
    # The worker publishes run.end even for a cancelled retry. Only an
    # interrupted run can still be waiting, regardless of journal order.
    last_run = _last_run_record(record, runs)
    if last_run is None or last_run.get("status") not in ("interrupted", "timeout"):
        return None
    warning = next((match for line in reversed(gateway_log.splitlines()) if (match := _RETRY_WARNING.search(line))), None)
    if warning is None:
        return _known_provider_error_at_timeout(record, runs, events)
    detail = warning[1].strip()
    for event in reversed(_events_for_last_run(record, runs, events)):
        if not isinstance(event, Mapping):
            continue
        kind = event.get("event_type")
        if kind == "llm.tool.result":
            return None
        meta = event.get("metadata")
        if isinstance(meta, Mapping) and meta.get("caller") not in (None, "lead_agent"):
            continue
        content = event.get("content")
        if kind == "llm.ai.response":
            if not isinstance(content, Mapping) or content.get("content") or content.get("tool_calls") or content.get("invalid_tool_calls"):
                return None
            if "no content" not in detail:
                return None
            return "empty_response", "provider retry pending at wall timeout after an empty response"
        if kind == "llm.error":
            # A warning from a recovered call must not classify a later, unrelated error.
            message = str(content or "").strip()
            if message and detail and message not in detail and detail not in message:
                return None
            err_type = str(meta.get("error_type") or "") if isinstance(meta, Mapping) else ""
            flag = _match_provider_error(message, error_type=err_type) or "provider_error"
            return flag, f"provider retry pending at wall timeout: {detail[:200]}"
    return None


def _is_unclassified_model_error(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    *,
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the run ended in an unclassified (``generic``) model error."""
    if not _run_ended_in_error(record, runs, events):
        return False
    fallback = _state_fallback_kwargs(state)
    if fallback is not None:
        return str(fallback.get("error_reason") or "").strip() == "generic"
    tail_events = _tail_events_after_last_lead_response(_events_for_last_run(record, runs, events))
    for event in reversed(tail_events):
        if not isinstance(event, Mapping) or event.get("event_type") != "llm.error":
            continue
        meta = event.get("metadata")
        err_type = str(meta.get("error_type") or "").strip() if isinstance(meta, Mapping) else ""
        content_text = str(event.get("content") or "").strip()
        err_cls = _leading_exception_class(err_type) if err_type else None
        if err_cls == _SCRIPT_FAULT_CLASS or err_cls in _AGENT_OWNED_EXCEPTION_CLASSES:
            return False
        if _match_provider_error(content_text, error_type=err_type) is not None:
            return False
        return True
    return False


def _fallback_reason_to_flag(reason: str) -> str:
    if reason == "auth":
        return "auth_error"
    if reason == "quota":
        return "quota_exceeded"
    if reason == "burst_rate":
        return "rate_limited"
    return "provider_error"


def _add_flag(flags: list[str], flag: str) -> None:
    if flag and flag not in flags:
        flags.append(flag)


def _check_required_evidence(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
) -> TriageDecision | None:
    """Verify ``runs.json``, ``run.terminal``, and ``run.delivery`` per ``record.run_ids`` and ``record.thread_id``."""
    if not record.expects_run_evidence:
        return None

    missing_flags: list[str] = []
    problems: list[str] = []

    expected_thread_id = record.thread_id if isinstance(record.thread_id, str) and record.thread_id.strip() else None
    if expected_thread_id is None:
        _add_flag(missing_flags, "missing_thread_id")
        problems.append("trial.json has no thread_id")

    expected_run_ids = [rid for rid in record.run_ids if isinstance(rid, str) and rid.strip()]
    if not expected_run_ids:
        _add_flag(missing_flags, "missing_runs")
        problems.append("trial.json has no run_ids")

    if missing_flags:
        return TriageDecision(
            triage="blocked",
            reason=f"{record.status} trial incomplete evidence: {'; '.join(problems)}",
            flags=["incomplete_evidence", *missing_flags],
        )

    assert expected_thread_id is not None
    # Checks and cost totals consume the whole bundle. A second run in the
    # same thread must never contribute its deliveries or usage to this trial.
    allowed = set(expected_run_ids)
    if len(allowed) != len(record.run_ids) or any(not isinstance(item, Mapping) or not isinstance(item.get("run_id"), str) or item["run_id"] not in allowed for rows in (runs, events) for item in rows):
        _add_flag(missing_flags, "run_id_mismatch")
        problems.append("trial run IDs are repeated, missing or do not own every run and event")

    runs_by_id: dict[str, list[Mapping[str, Any]]] = {}
    wrong_thread_runs: list[str] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        rid = run.get("run_id")
        tid = run.get("thread_id")
        if tid != expected_thread_id:
            wrong_thread_runs.append(str(rid or "<unknown>"))
        if isinstance(rid, str) and rid:
            runs_by_id.setdefault(rid, []).append(run)

    missing_run_records: list[str] = []
    duplicate_run_records: list[str] = []
    for rid in expected_run_ids:
        matched = runs_by_id.get(rid, [])
        if not matched:
            missing_run_records.append(rid)
        elif len(matched) > 1:
            duplicate_run_records.append(rid)

    if missing_run_records:
        _add_flag(missing_flags, "missing_run_record")
        problems.append(f"missing runs.json record for run(s): {', '.join(missing_run_records)}")
    if duplicate_run_records:
        _add_flag(missing_flags, "duplicate_run_record")
        problems.append(f"duplicate runs.json records for run(s): {', '.join(duplicate_run_records)}")
    if wrong_thread_runs:
        _add_flag(missing_flags, "thread_id_mismatch")
        problems.append(f"runs.json thread_id mismatch on run(s): {', '.join(wrong_thread_runs)}")

    terminal_runs: dict[str, str] = {}
    delivery_runs: set[str] = set()
    seen_receipts: set[tuple[str, str]] = set()
    wrong_thread_events = 0
    for event in events:
        if not isinstance(event, Mapping):
            continue
        ev_tid = event.get("thread_id")
        ev_rid = event.get("run_id")
        if ev_tid != expected_thread_id:
            wrong_thread_events += 1
            continue
        if not isinstance(ev_rid, str) or not ev_rid:
            continue
        ev_type = event.get("event_type")
        if ev_type not in ("run.terminal", "run.delivery"):
            continue
        # The Gateway emits exactly one of each per run. Count even malformed
        # copies before inspecting content so a second receipt can't grant credit.
        key = ev_rid, ev_type
        if key in seen_receipts:
            _add_flag(missing_flags, "duplicate_terminal_event" if ev_type == "run.terminal" else "duplicate_delivery_receipt")
            problems.append(f"duplicate {ev_type} for run: {ev_rid}")
            continue
        seen_receipts.add(key)
        content = event.get("content")
        if not isinstance(content, Mapping):
            continue
        if ev_type == "run.terminal":
            status = content.get("status")
            if status in ("success", "error", "interrupted", "timeout", "waiting_for_input"):
                terminal_runs[ev_rid] = status
        else:
            paths = content.get("paths")
            if isinstance(paths, list) and all(isinstance(path, str) and path.strip() for path in paths):
                delivery_runs.add(ev_rid)

    if wrong_thread_events:
        _add_flag(missing_flags, "thread_id_mismatch")
        problems.append(f"{wrong_thread_events} event(s) carry a thread_id other than {expected_thread_id}")

    missing_terminal = [rid for rid in expected_run_ids if rid not in terminal_runs]
    if missing_terminal:
        _add_flag(missing_flags, "missing_terminal_event")
        problems.append(f"missing run.terminal event for run(s): {', '.join(missing_terminal)}")

    conflicts = [rid for rid, status in terminal_runs.items() if rid in runs_by_id and runs_by_id[rid][0].get("status") != status]
    if conflicts:
        _add_flag(missing_flags, "run_status_mismatch")
        problems.append(f"runs.json and run.terminal disagree for run(s): {', '.join(conflicts)}")

    missing_delivery = [rid for rid in expected_run_ids if rid not in delivery_runs]
    if missing_delivery:
        _add_flag(missing_flags, "missing_delivery_receipt")
        problems.append(f"missing run.delivery event for run(s): {', '.join(missing_delivery)}")

    if missing_flags:
        return TriageDecision(
            triage="blocked",
            reason=f"{record.status} trial incomplete evidence: {'; '.join(problems)}",
            flags=["incomplete_evidence", *missing_flags],
        )

    return None


def check_blocked(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    metrics: TrialMetrics,
    *,
    state: Mapping[str, Any] | None = None,
    gateway_log: str = "",
) -> TriageDecision | None:
    """Return a ``blocked`` or ``eval_error`` decision before running checks, or ``None`` if gradable."""
    flags: list[str] = []

    if record.status == "harness_error":
        _add_flag(flags, "harness_error")
        if record.error is not None:
            _add_flag(flags, f"phase:{record.error.phase}")
            reason = f"harness_error ({record.error.phase}): {record.error.type}: {record.error.message}"
        else:
            reason = "harness_error"
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    # A timeout counts as ``budget`` only when the wall budget stopped a run
    # that actually started (and was not force-killed by the parent process);
    # every other timeout is a harness failure and stays out of the pass rate.
    if record.status == "timeout":
        if not record.expects_run_evidence or not (record.run_ids or runs):
            _add_flag(flags, "harness_timeout")
            if record.error is not None:
                _add_flag(flags, f"phase:{record.error.phase}")
                reason = f"harness timeout ({record.error.phase}): {record.error.type}: {record.error.message}"
            else:
                reason = "harness timeout without run evidence"
            return TriageDecision(triage="blocked", reason=reason, flags=flags)

    # Check required run records, delivery receipts, terminal events, and thread
    # identity before trusting any event or run field.
    missing_evidence = _check_required_evidence(record, runs, events)
    # A pause on any turn needs a response the unattended driver never supplies.
    if any(isinstance(run, Mapping) and run.get("status") == "waiting_for_input" for run in runs) or any(
        isinstance(event, Mapping) and event.get("event_type") == "run.terminal" and isinstance(event.get("content"), Mapping) and event["content"].get("status") == "waiting_for_input" for event in events
    ):
        reason = "Run stopped for input that an unattended trial cannot provide"
        if missing_evidence:
            return TriageDecision(triage="blocked", reason=f"{reason}. {missing_evidence.reason}", flags=["waiting_for_input", *missing_evidence.flags])
        return TriageDecision(triage="blocked", reason=reason, flags=["waiting_for_input"])
    if missing_evidence is not None:
        return missing_evidence

    stop_reason = select_stop_reason(runs) or metrics.stop_reason
    if stop_reason in INFRA_STOP_REASONS:
        _add_flag(flags, stop_reason)
        return TriageDecision(triage="blocked", reason=f"infrastructure stop_reason: {stop_reason}", flags=flags)

    effective_state, state_status = _state_binding(state, record, runs)

    # A ScriptFault is a defect in the test script or model invocation, never
    # an agent failure, whether or not state.json was collected.
    script_fault = _detect_script_fault(record, runs, events, state=effective_state)
    if script_fault is not None:
        return TriageDecision(triage="eval_error", reason=script_fault, flags=["script_fault"])

    provider = _detect_terminal_provider_error(record, runs, events, state=effective_state)
    if provider is not None:
        flag, reason = provider
        _add_flag(flags, "provider_error")
        _add_flag(flags, flag)
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    retry_pending = _detect_retry_pending_timeout(record, runs, events, gateway_log)
    if retry_pending is not None:
        flag, reason = retry_pending
        _add_flag(flags, "provider_error")
        _add_flag(flags, flag)
        _add_flag(flags, "retry_pending")
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    # A real failed run writes state.json unless state collection failed. When
    # state is absent or cannot be tied to this trial's thread and events do not
    # positively show a provider error or an agent-owned error class/stop_reason,
    # the failure cannot be attributed.
    if effective_state is None and _run_ended_in_error(record, runs, events) and not _has_agent_owned_error(record, runs, events, metrics):
        _add_flag(flags, "incomplete_evidence")
        if state_status == "mismatch":
            _add_flag(flags, "state_thread_mismatch")
            reason = "run ended in error and state.json does not match this trial's thread or final run; failure cannot be attributed"
        elif state_status == "messages_missing":
            _add_flag(flags, "state_messages_missing")
            reason = "run ended in error and state.json has no usable message list to check for a fallback"
        elif state_status == "unverified":
            _add_flag(flags, "state_unverified")
            reason = "run ended in error and state.json could not be tied to this trial's thread; failure cannot be attributed"
        else:
            _add_flag(flags, "state_missing")
            reason = "run ended in error and final thread state was not collected; failure cannot be attributed"
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    return None


def triage_trial(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    metrics: TrialMetrics,
    checks: Sequence[CheckResult],
    *,
    state: Mapping[str, Any] | None = None,
    gateway_log: str = "",
) -> TriageDecision:
    """Classify a trial given its evidence, metrics, and check results."""
    blocked = check_blocked(record, runs, events, metrics, state=state, gateway_log=gateway_log)
    if blocked is not None:
        return blocked

    flags: list[str] = []

    # Check-derived flags (informative even on budget or eval_error trials).
    errored_checks = [check for check in checks if check.error is not None]
    for check in checks:
        if check.error is not None:
            _add_flag(flags, "check_error")
        elif not check.passed:
            if check.kind == "delivered":
                _add_flag(flags, "no_delivery")
            elif check.kind == "file_exists":
                _add_flag(flags, "missing_file")
            elif check.kind == "json_file":
                _add_flag(flags, "invalid_json")
            elif check.kind == "python":
                _add_flag(flags, "wrong_value")
            elif check.kind == "event":
                _add_flag(flags, "missing_event")

    stop_reason = select_stop_reason(runs) or metrics.stop_reason

    if metrics.tool_errors > 0:
        _add_flag(flags, "tool_errors")
    if stop_reason:
        _add_flag(flags, stop_reason)
    if not metrics.usage_complete:
        _add_flag(flags, "usage_incomplete")

    effective_state, _ = _state_binding(state, record, runs)
    if _is_unclassified_model_error(record, runs, events, state=effective_state):
        _add_flag(flags, "model_error_unclassified")

    any_run_timeout = any(isinstance(run, Mapping) and run.get("status") == "timeout" for run in runs)
    timed_out = record.status == "timeout" or any_run_timeout
    if timed_out:
        _add_flag(flags, "timeout")

    # Known usage (exact or floor) above max_tokens is ``budget``; incomplete
    # usage at or below max_tokens stays out of ``budget`` and carries
    # ``usage_incomplete``.
    token_exceeded = record.budget.max_tokens is not None and metrics.total_tokens > record.budget.max_tokens
    if token_exceeded:
        _add_flag(flags, "token_budget_exceeded")

    if errored_checks:
        summary = "; ".join(f"{c.id}: {c.error}" for c in errored_checks)
        return TriageDecision(triage="eval_error", reason=f"check error: {summary}", flags=flags)

    if timed_out:
        return TriageDecision(triage="budget", reason="trial wall-time budget expired", flags=flags)
    if stop_reason in LIMIT_STOP_REASONS:
        return TriageDecision(triage="budget", reason=f"run stopped on limit: {stop_reason}", flags=flags)
    if token_exceeded:
        return TriageDecision(
            triage="budget",
            reason=f"token budget exceeded: {metrics.total_tokens} > {record.budget.max_tokens}",
            flags=flags,
        )

    return TriageDecision(triage="behavior", reason="", flags=flags)
