"""Classify why a trial ended before scoring its checks.

Triage categories (see ``GradeRecord`` in ``bundle.py``):
- ``blocked``: harness failure or provider/infrastructure failure ended the run;
  excluded from pass rates (``passed = None``).
- ``eval_error``: a check itself failed to execute or returned an invalid shape;
  excluded from pass rates (``passed = None``).
- ``budget``: wall timeout, run limit stop reason, or token budget exceeded;
  graded normally and counted in pass rates.
- ``behavior``: everything else; graded normally and counted in pass rates.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .bundle import CheckResult, Triage, TrialMetrics, TrialRecord

# RunRow.stop_reason values produced by DeerFlow limit/cap guards.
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
    }
)

_PROVIDER_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 408, 429, 500, 502, 503, 504, 529})

_PROVIDER_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "rate_limited",
        re.compile(
            r"\b(?:ratelimit(?:error)?|rate[_\s-]?limit(?:ed|_exceeded|_error)?|too\s+many\s+requests|burst[_\s-]?rate|429)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "quota_exceeded",
        re.compile(
            r"\b(?:insufficient[_\s-]?quota|quota[_\s-]?exceeded|billing[_\s-]?hard[_\s-]?limit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "auth_error",
        re.compile(
            r"\b(?:authentication(?:error|_error)?|autherror|invalid[_\s-]?api[_\s-]?key|unauthorized|permission[_\s-]?denied|401|403)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "connection_error",
        re.compile(
            r"\b(?:apiconnectionerror|apitimeouterror|connectionerror|connecterror|connecttimeout|readtimeout|networkerror|remoteprotocolerror|connection\s+(?:refused|reset|aborted|closed)|name\s+or\s+service\s+not\s+known|dns\s+resolution)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "server_error",
        re.compile(
            r"\b(?:internalservererror|serviceunavailable(?:error)?|badgateway|gatewaytimeout|overloaded(?:_error)?|server[_\s-]?error|500|502|503|504|529)\b",
            re.IGNORECASE,
        ),
    ),
)

_NON_BLOCKING_ERROR_PATTERN = re.compile(
    r"\b(?:context[_\s-]?overflow|context[_\s-]?length[_\s-]?exceeded|maximum\s+context\s+length|graphrecursionerror)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TriageDecision:
    triage: Triage
    reason: str
    flags: list[str]


def _match_provider_error(text: str) -> str | None:
    if not text or _NON_BLOCKING_ERROR_PATTERN.search(text):
        return None
    for flag, pattern in _PROVIDER_ERROR_PATTERNS:
        if pattern.search(text):
            return flag
    return None


def _run_ended_in_error(runs: Sequence[Any], events: Sequence[Any]) -> bool:
    if runs and isinstance(runs[-1], Mapping):
        if runs[-1].get("status") == "error":
            return True
    for event in reversed(events):
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("event_type")
        if event_type == "run.terminal":
            content = event.get("content")
            if isinstance(content, Mapping) and content.get("status") == "error":
                return True
            break
        if event_type == "run.error":
            return True
    return any(isinstance(e, Mapping) and e.get("event_type") == "run.error" for e in events)


def _detect_terminal_provider_error(runs: Sequence[Any], events: Sequence[Any]) -> tuple[str, str] | None:
    """Return ``(flag, reason)`` if a provider/infra failure ended the run."""
    last_ai_index = -1
    last_ai_event: Mapping[str, Any] | None = None
    for idx, event in enumerate(events):
        if isinstance(event, Mapping) and event.get("event_type") == "llm.ai.response":
            last_ai_index = idx
            last_ai_event = event

    # 1. Final AI response is a DeerFlow LLM error fallback for a provider issue.
    if last_ai_event is not None:
        content = last_ai_event.get("content")
        additional = content.get("additional_kwargs") if isinstance(content, Mapping) else None
        if isinstance(additional, Mapping) and additional.get("deerflow_error_fallback") is True:
            err_reason = str(additional.get("error_reason") or "").strip()
            status_code = additional.get("error_status_code")
            detail = str(additional.get("error_detail") or additional.get("error_type") or "").strip()
            if err_reason in PROVIDER_FALLBACK_REASONS:
                flag = _match_provider_error(detail) or _fallback_reason_to_flag(err_reason)
                return flag, f"provider error ({err_reason}): {detail or 'fallback response'}"
            if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code in _PROVIDER_HTTP_STATUSES:
                flag = _status_to_flag(status_code)
                return flag, f"provider HTTP {status_code}: {detail or 'fallback response'}"

    ended_in_error = _run_ended_in_error(runs, events)
    if not ended_in_error:
        return None

    # 2. Check llm.error events that occurred after the last successful AI response
    #    (so an earlier transient error that was retried and recovered does not block).
    for event in reversed(events[last_ai_index + 1 :]):
        if not isinstance(event, Mapping) or event.get("event_type") != "llm.error":
            continue
        meta = event.get("metadata")
        err_type = str(meta.get("error_type") or "") if isinstance(meta, Mapping) else ""
        text = f"{err_type} {event.get('content') or ''}".strip()
        flag = _match_provider_error(text)
        if flag is not None:
            return flag, f"provider llm.error: {text[:200]}"

    # 3. Check run.error events and last run's error field.
    for event in reversed(events):
        if isinstance(event, Mapping) and event.get("event_type") == "run.error":
            meta = event.get("metadata")
            err_type = str(meta.get("error_type") or "") if isinstance(meta, Mapping) else ""
            text = f"{err_type} {event.get('content') or ''}".strip()
            flag = _match_provider_error(text)
            if flag is not None:
                return flag, f"provider run.error: {text[:200]}"

    if runs and isinstance(runs[-1], Mapping):
        run_err = runs[-1].get("error")
        if isinstance(run_err, str) and run_err.strip():
            flag = _match_provider_error(run_err)
            if flag is not None:
                return flag, f"provider run error: {run_err.strip()[:200]}"

    return None


def _fallback_reason_to_flag(reason: str) -> str:
    if reason == "auth":
        return "auth_error"
    if reason == "quota":
        return "quota_exceeded"
    if reason == "burst_rate":
        return "rate_limited"
    return "provider_error"


def _status_to_flag(status: int) -> str:
    if status == 429:
        return "rate_limited"
    if status in {401, 403}:
        return "auth_error"
    if status >= 500:
        return "server_error"
    return "provider_error"


def _add_flag(flags: list[str], flag: str) -> None:
    if flag and flag not in flags:
        flags.append(flag)


def check_blocked(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    metrics: TrialMetrics,
) -> TriageDecision | None:
    """Return a ``blocked`` decision before running checks, or ``None`` if gradable."""
    flags: list[str] = []

    if record.status == "harness_error":
        _add_flag(flags, "harness_error")
        if record.error is not None:
            _add_flag(flags, f"phase:{record.error.phase}")
            reason = f"harness_error ({record.error.phase}): {record.error.type}: {record.error.message}"
        else:
            reason = "harness_error"
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    if metrics.stop_reason in INFRA_STOP_REASONS:
        _add_flag(flags, metrics.stop_reason)
        return TriageDecision(triage="blocked", reason=f"infrastructure stop_reason: {metrics.stop_reason}", flags=flags)

    provider = _detect_terminal_provider_error(runs, events)
    if provider is not None:
        flag, reason = provider
        _add_flag(flags, "provider_error")
        _add_flag(flags, flag)
        return TriageDecision(triage="blocked", reason=reason, flags=flags)

    return None


def triage_trial(
    record: TrialRecord,
    runs: Sequence[Any],
    events: Sequence[Any],
    metrics: TrialMetrics,
    checks: Sequence[CheckResult],
) -> TriageDecision:
    """Classify a trial given its evidence, metrics, and check results."""
    blocked = check_blocked(record, runs, events, metrics)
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

    if metrics.tool_errors > 0:
        _add_flag(flags, "tool_errors")
    if metrics.stop_reason:
        _add_flag(flags, metrics.stop_reason)

    last_run_status = runs[-1].get("status") if runs and isinstance(runs[-1], Mapping) else None
    timed_out = record.status == "timeout" or last_run_status == "timeout"
    if timed_out:
        _add_flag(flags, "timeout")

    token_exceeded = record.budget.max_tokens is not None and metrics.total_tokens > record.budget.max_tokens
    if token_exceeded:
        _add_flag(flags, "token_budget_exceeded")

    if errored_checks:
        summary = "; ".join(f"{c.id}: {c.error}" for c in errored_checks)
        return TriageDecision(triage="eval_error", reason=f"check error: {summary}", flags=flags)

    if timed_out:
        return TriageDecision(triage="budget", reason="trial wall-time budget expired", flags=flags)
    if metrics.stop_reason in LIMIT_STOP_REASONS:
        return TriageDecision(triage="budget", reason=f"run stopped on limit: {metrics.stop_reason}", flags=flags)
    if token_exceeded:
        return TriageDecision(
            triage="budget",
            reason=f"token budget exceeded: {metrics.total_tokens} > {record.budget.max_tokens}",
            flags=flags,
        )

    return TriageDecision(triage="behavior", reason="", flags=flags)
