"""Extract cost and trajectory metrics from a trial's evidence bundle.

Metrics are always reported and never decide a task pass. Readers are defensive:
a missing field becomes zero or ``None`` rather than an exception.

Token totals and call counts are reconciled run by run: each run record gives
the Gateway's usage for that run, and the run's ``llm.ai.response`` events give
a lower bound (floor). When a run has no record, its record carries no usage,
or its record reports less than the floor, ``usage_complete`` becomes ``False``
and the larger of the two is used for that run.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .bundle import TrialBundle, TrialMetrics, TrialRecord
from .triage import select_stop_reason

TOOL_META_KEY = "deerflow_tool_meta"


@dataclass
class _UsageCounts:
    llm_calls: int = 0
    lead_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    lead_agent_tokens: int = 0
    subagent_tokens: int = 0
    middleware_tokens: int = 0

    def add_inplace(self, other: _UsageCounts) -> None:
        self.llm_calls += other.llm_calls
        self.lead_calls += other.lead_calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens
        self.lead_agent_tokens += other.lead_agent_tokens
        self.subagent_tokens += other.subagent_tokens
        self.middleware_tokens += other.middleware_tokens


def _is_nonneg_int(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, float):
        return math.isfinite(value) and value.is_integer() and value >= 0
    return False


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and value > 2**63 - 1:
        # Counts must fit the Gateway's integer counters and report arithmetic.
        raise ValueError("usage count exceeds the range of a 64-bit counter")
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return max(int(value), 0)
    return 0


def _extract_cache_read(usage: Mapping[str, Any], metadata: Mapping[str, Any]) -> int | None:
    for source, key in ((usage.get("input_token_details"), "cache_read"), (usage, "cache_read_input_tokens"), (metadata, "cache_read_tokens")):
        if isinstance(source, Mapping) and key in source:
            value = source[key]
            return _nonneg_int(value) if _is_nonneg_int(value) else None
    return None


def _extract_tokens(metadata: Mapping[str, Any]) -> tuple[int, int, int, int | None]:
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


def _has_run_usage(run: Mapping[str, Any]) -> bool:
    """Whether ``run`` carries token usage totals (a bare ``llm_call_count`` is not enough)."""
    if "total_tokens" in run and _is_nonneg_int(run["total_tokens"]):
        return True
    return "total_input_tokens" in run and _is_nonneg_int(run["total_input_tokens"]) and "total_output_tokens" in run and _is_nonneg_int(run["total_output_tokens"])


def _has_missing_usage_calls(run: Mapping[str, Any]) -> bool:
    """Whether ``token_usage_by_model`` records calls with missing usage."""
    by_model = run.get("token_usage_by_model")
    if not isinstance(by_model, Mapping):
        return False
    return any(isinstance(bucket, Mapping) and _nonneg_int(bucket.get("missing_usage_calls")) > 0 for bucket in by_model.values())


def _run_counts(run: Mapping[str, Any]) -> _UsageCounts:
    llm_calls = _nonneg_int(run.get("llm_call_count"))
    in_tok = _nonneg_int(run.get("total_input_tokens"))
    out_tok = _nonneg_int(run.get("total_output_tokens"))
    tot_tok = _nonneg_int(run.get("total_tokens"))
    if tot_tok == 0 and (in_tok > 0 or out_tok > 0):
        tot_tok = in_tok + out_tok
    return _UsageCounts(
        llm_calls=llm_calls,
        lead_calls=0,
        input_tokens=in_tok,
        output_tokens=out_tok,
        total_tokens=tot_tok,
        lead_agent_tokens=_nonneg_int(run.get("lead_agent_tokens")),
        subagent_tokens=_nonneg_int(run.get("subagent_tokens")),
        middleware_tokens=_nonneg_int(run.get("middleware_tokens")),
    )


def _reconcile_run(run: Mapping[str, Any] | None, floor: _UsageCounts) -> tuple[_UsageCounts, bool]:
    """Combine one run record with the floor from that run's ``llm.ai.response`` events."""
    if run is None:
        return floor, False

    rec = _run_counts(run)
    has_usage = _has_run_usage(run)
    missing_bucket_usage = _has_missing_usage_calls(run)
    below_floor = (
        rec.input_tokens < floor.input_tokens
        or rec.output_tokens < floor.output_tokens
        or rec.total_tokens < floor.total_tokens
        or rec.lead_agent_tokens < floor.lead_agent_tokens
        or rec.subagent_tokens < floor.subagent_tokens
        or rec.middleware_tokens < floor.middleware_tokens
        or rec.llm_calls < floor.lead_calls
    )
    if not has_usage or missing_bucket_usage or below_floor:
        merged = _UsageCounts(
            llm_calls=max(rec.llm_calls, floor.llm_calls),
            lead_calls=floor.lead_calls,
            input_tokens=max(rec.input_tokens, floor.input_tokens),
            output_tokens=max(rec.output_tokens, floor.output_tokens),
            total_tokens=max(rec.total_tokens, floor.total_tokens),
            lead_agent_tokens=max(rec.lead_agent_tokens, floor.lead_agent_tokens),
            subagent_tokens=max(rec.subagent_tokens, floor.subagent_tokens),
            middleware_tokens=max(rec.middleware_tokens, floor.middleware_tokens),
        )
        return merged, False

    return rec, True


def extract_metrics_from_data(
    events: Sequence[Any],
    runs: Sequence[Any],
    record: TrialRecord | None = None,
) -> TrialMetrics:
    """Compute ``TrialMetrics`` from raw events, run records, and trial record."""
    lead_turns = 0
    tool_calls = 0
    tool_errors = 0
    tool_error_types: dict[str, int] = {}
    lead_input_tokens = 0
    cache_read_tokens: int | None = 0
    llm_latency_ms = 0

    floors_by_run: dict[str | None, _UsageCounts] = {}

    for event in events:
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("event_type")
        content = event.get("content")
        metadata = event.get("metadata")
        meta_map: Mapping[str, Any] = metadata if isinstance(metadata, Mapping) else {}

        if event_type == "llm.ai.response":
            raw_run_id = event.get("run_id")
            ev_run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
            floor = floors_by_run.setdefault(ev_run_id, _UsageCounts())
            floor.llm_calls += 1

            caller = meta_map.get("caller")
            caller_category = meta_map.get("caller_category")
            if isinstance(content, Mapping):
                calls = content.get("tool_calls")
                if isinstance(calls, list):
                    tool_calls += len(calls)

            in_tok, out_tok, tot_tok, cache_tok = _extract_tokens(meta_map)
            floor.input_tokens += in_tok
            floor.output_tokens += out_tok
            floor.total_tokens += tot_tok

            if caller == "lead_agent":
                lead_turns += 1
                lead_input_tokens += in_tok
                cache_read_tokens = cache_read_tokens + cache_tok if cache_read_tokens is not None and cache_tok is not None else None
                llm_latency_ms += _nonneg_int(meta_map.get("latency_ms"))
                floor.lead_calls += 1
                floor.lead_agent_tokens += tot_tok
            elif caller_category == "subagent" or (isinstance(caller, str) and caller.startswith("subagent")):
                floor.subagent_tokens += tot_tok
            elif caller_category == "middleware" or (isinstance(caller, str) and caller.startswith("middleware:")):
                floor.middleware_tokens += tot_tok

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

    totals = _UsageCounts()
    usage_complete = True

    runs_by_id: dict[str, Mapping[str, Any]] = {}
    unkeyed_runs: list[Mapping[str, Any]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        raw_rid = run.get("run_id")
        if isinstance(raw_rid, str) and raw_rid:
            runs_by_id.setdefault(raw_rid, run)
        else:
            unkeyed_runs.append(run)

    if not runs_by_id and not unkeyed_runs:
        # No run record at all: events are only a floor, and usage is incomplete.
        usage_complete = False
        for floor in floors_by_run.values():
            totals.add_inplace(floor)
    elif not runs_by_id and unkeyed_runs and (record is None or not record.run_ids):
        # Direct callers passing completion dicts without run_id (e.g. RunJournal.get_completion_data()).
        combined_floor = _UsageCounts()
        for floor in floors_by_run.values():
            combined_floor.add_inplace(floor)
        if len(unkeyed_runs) == 1:
            totals, usage_complete = _reconcile_run(unkeyed_runs[0], combined_floor)
        else:
            summed = _UsageCounts()
            for run in unkeyed_runs:
                if not _has_run_usage(run) or _has_missing_usage_calls(run):
                    usage_complete = False
                summed.add_inplace(_run_counts(run))
            below_floor = (
                summed.input_tokens < combined_floor.input_tokens
                or summed.output_tokens < combined_floor.output_tokens
                or summed.total_tokens < combined_floor.total_tokens
                or summed.lead_agent_tokens < combined_floor.lead_agent_tokens
                or summed.subagent_tokens < combined_floor.subagent_tokens
                or summed.middleware_tokens < combined_floor.middleware_tokens
                or summed.llm_calls < combined_floor.lead_calls
            )
            if not usage_complete or below_floor:
                usage_complete = False
                totals = _UsageCounts(
                    llm_calls=max(summed.llm_calls, combined_floor.llm_calls),
                    lead_calls=combined_floor.lead_calls,
                    input_tokens=max(summed.input_tokens, combined_floor.input_tokens),
                    output_tokens=max(summed.output_tokens, combined_floor.output_tokens),
                    total_tokens=max(summed.total_tokens, combined_floor.total_tokens),
                    lead_agent_tokens=max(summed.lead_agent_tokens, combined_floor.lead_agent_tokens),
                    subagent_tokens=max(summed.subagent_tokens, combined_floor.subagent_tokens),
                    middleware_tokens=max(summed.middleware_tokens, combined_floor.middleware_tokens),
                )
            else:
                totals = summed
    else:
        ordered_run_ids: list[str] = []
        seen_run_ids: set[str] = set()
        for rid in record.run_ids if record is not None else ():
            if isinstance(rid, str) and rid and rid not in seen_run_ids:
                seen_run_ids.add(rid)
                ordered_run_ids.append(rid)
        for rid in runs_by_id:
            if rid not in seen_run_ids:
                seen_run_ids.add(rid)
                ordered_run_ids.append(rid)
        for rid in floors_by_run:
            if rid is not None and rid not in seen_run_ids:
                seen_run_ids.add(rid)
                ordered_run_ids.append(rid)

        for rid in ordered_run_ids:
            run_usage, run_complete = _reconcile_run(runs_by_id.get(rid), floors_by_run.get(rid, _UsageCounts()))
            totals.add_inplace(run_usage)
            usage_complete = usage_complete and run_complete

        for run in unkeyed_runs:
            run_usage, run_complete = _reconcile_run(run, _UsageCounts())
            totals.add_inplace(run_usage)
            usage_complete = usage_complete and run_complete

        unattached = floors_by_run.get(None)
        if unattached is not None and (unattached.llm_calls > 0 or unattached.total_tokens > 0):
            usage_complete = False
            totals.add_inplace(unattached)

        if not ordered_run_ids and not unkeyed_runs:
            usage_complete = False

    wall_seconds = float(record.wall_seconds) if record is not None else 0.0
    stop_reason = select_stop_reason(runs)

    return TrialMetrics(
        llm_calls=totals.llm_calls,
        lead_turns=lead_turns,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        tool_error_types=dict(sorted(tool_error_types.items())),
        input_tokens=totals.input_tokens,
        output_tokens=totals.output_tokens,
        total_tokens=totals.total_tokens,
        cache_read_tokens=cache_read_tokens if lead_turns else None,
        lead_input_tokens=lead_input_tokens,
        llm_latency_ms=llm_latency_ms,
        wall_seconds=wall_seconds,
        stop_reason=stop_reason,
        lead_agent_tokens=totals.lead_agent_tokens,
        subagent_tokens=totals.subagent_tokens,
        middleware_tokens=totals.middleware_tokens,
        usage_complete=usage_complete,
    )


def valid_cache_read(metrics: TrialMetrics) -> bool:
    """Cache reads are a subset of the lead input tokens from those same responses."""
    return metrics.cache_read_tokens is not None and 0 <= metrics.cache_read_tokens <= metrics.lead_input_tokens


def extract_metrics(bundle: TrialBundle) -> TrialMetrics:
    """Compute ``TrialMetrics`` for one trial directory."""
    return extract_metrics_from_data(bundle.events, bundle.runs, bundle.record)
