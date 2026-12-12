"""Extract cost and trajectory metrics from a trial's evidence bundle.

Metrics are always reported and never decide a task pass. Readers are defensive:
a missing or malformed field becomes zero or ``None`` rather than an exception.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .bundle import TrialBundle, TrialMetrics, TrialRecord

TOOL_META_KEY = "deerflow_tool_meta"


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and value.is_integer():
        return max(int(value), 0)
    return 0


def _extract_cache_read(usage: Mapping[str, Any], metadata: Mapping[str, Any]) -> int:
    details = usage.get("input_token_details")
    if isinstance(details, Mapping) and "cache_read" in details:
        return _nonneg_int(details.get("cache_read"))
    if "cache_read_input_tokens" in usage:
        return _nonneg_int(usage.get("cache_read_input_tokens"))
    if "cache_read_tokens" in metadata:
        return _nonneg_int(metadata.get("cache_read_tokens"))
    return 0


def _extract_tokens(metadata: Mapping[str, Any]) -> tuple[int, int, int, int]:
    raw_usage = metadata.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}

    in_raw = usage.get("input_tokens") if "input_tokens" in usage else metadata.get("input_tokens")
    out_raw = usage.get("output_tokens") if "output_tokens" in usage else metadata.get("output_tokens")
    tot_raw = usage.get("total_tokens") if "total_tokens" in usage else metadata.get("total_tokens")

    input_tokens = _nonneg_int(in_raw)
    output_tokens = _nonneg_int(out_raw)
    total_tokens = _nonneg_int(tot_raw)
    if total_tokens == 0 and (input_tokens > 0 or output_tokens > 0):
        total_tokens = input_tokens + output_tokens
    cache_read = _extract_cache_read(usage, metadata)
    return input_tokens, output_tokens, total_tokens, cache_read


def _extract_stop_reason(runs: Sequence[Any]) -> str | None:
    if not runs:
        return None
    last = runs[-1]
    if not isinstance(last, Mapping):
        return None
    stop_reason = last.get("stop_reason")
    if isinstance(stop_reason, str) and stop_reason.strip():
        return stop_reason.strip()
    return None


def extract_metrics_from_data(
    events: Sequence[Any],
    runs: Sequence[Any],
    record: TrialRecord | None = None,
) -> TrialMetrics:
    """Compute ``TrialMetrics`` from raw events, run records, and trial record."""
    llm_calls = 0
    lead_turns = 0
    tool_calls = 0
    tool_errors = 0
    tool_error_types: dict[str, int] = {}
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    cache_read_tokens = 0
    llm_latency_ms = 0

    for event in events:
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("event_type")
        content = event.get("content")
        metadata = event.get("metadata")
        meta_map: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}

        if event_type == "llm.ai.response":
            llm_calls += 1
            if meta_map.get("caller") == "lead_agent":
                lead_turns += 1
            if isinstance(content, Mapping):
                calls = content.get("tool_calls")
                if isinstance(calls, list):
                    tool_calls += len(calls)

            in_tok, out_tok, tot_tok, cache_tok = _extract_tokens(meta_map)
            input_tokens += in_tok
            output_tokens += out_tok
            total_tokens += tot_tok
            cache_read_tokens += cache_tok
            llm_latency_ms += _nonneg_int(meta_map.get("latency_ms"))

        elif event_type == "llm.tool.result":
            if not isinstance(content, Mapping):
                continue
            additional = content.get("additional_kwargs")
            tool_meta = additional.get(TOOL_META_KEY) if isinstance(additional, Mapping) else None
            if isinstance(tool_meta, Mapping):
                if tool_meta.get("status") == "error":
                    tool_errors += 1
                    raw_type = tool_meta.get("error_type")
                    err_type = raw_type.strip() if isinstance(raw_type, str) and raw_type.strip() else "unknown"
                    tool_error_types[err_type] = tool_error_types.get(err_type, 0) + 1
            elif content.get("status") == "error":
                tool_errors += 1
                tool_error_types["unknown"] = tool_error_types.get("unknown", 0) + 1

    wall_seconds = float(record.wall_seconds) if record is not None else 0.0
    stop_reason = _extract_stop_reason(runs)

    return TrialMetrics(
        llm_calls=llm_calls,
        lead_turns=lead_turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        tool_error_types=dict(sorted(tool_error_types.items())),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cache_read_tokens=cache_read_tokens,
        llm_latency_ms=llm_latency_ms,
        wall_seconds=wall_seconds,
        stop_reason=stop_reason,
    )


def extract_metrics(bundle: TrialBundle) -> TrialMetrics:
    """Compute ``TrialMetrics`` for one trial directory."""
    return extract_metrics_from_data(bundle.events, bundle.runs, bundle.record)
