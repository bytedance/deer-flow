"""Callback handler that collects LLM token usage within a subagent.

Each subagent execution creates its own collector. After the subagent
finishes, the collected records are transferred to the parent RunJournal
via :meth:`RunJournal.record_external_llm_usage_records`.

The batch refunds an outage only if no tool ran. Both successful and failed
invocations may have side effects. Recording callbacks keeps that decision
independent of middleware-generated messages and history compaction.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tools import BaseTool

from deerflow.agents.middlewares.model_response import is_empty_stop_response


class SubagentTokenCollector(BaseCallbackHandler):
    """Lightweight callback handler that collects LLM token usage within a subagent."""

    def __init__(self, caller: str):
        super().__init__()
        self.caller = caller
        self._records: dict[str, dict[str, int | str | None]] = {}
        self._tool_executed = False

    def on_llm_end(
        self,
        response: Any,
        *,
        run_id: Any,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        rid = str(run_id)
        if rid in self._records and self._records[rid]["total_tokens"]:
            return

        for generation in response.generations:
            for gen in generation:
                message = getattr(gen, "message", None)
                if message is None:
                    continue
                usage = getattr(message, "usage_metadata", None)
                usage_dict = dict(usage) if usage else {}
                input_tk = usage_dict.get("input_tokens", 0) or 0
                output_tk = usage_dict.get("output_tokens", 0) or 0
                total_tk = usage_dict.get("total_tokens", 0) or 0
                if total_tk <= 0:
                    total_tk = input_tk + output_tk
                if total_tk < 0:
                    continue
                # Batch usage aggregates these records without going through the journal.
                details = usage_dict.get("input_token_details") or {}
                cache_read_tk = 0
                if isinstance(details, Mapping):
                    try:
                        cache_read_tk = max(0, min(int(details.get("cache_read") or 0), input_tk))
                    except (TypeError, ValueError):
                        cache_read_tk = 0
                # Capture the model that actually produced this response so the
                # parent journal can bucket tokens by real model rather than the
                # lead agent's resolved model
                response_metadata = getattr(message, "response_metadata", None) or {}
                model_name: str | None = None
                if isinstance(response_metadata, Mapping):
                    for key in ("model_name", "model"):
                        value = response_metadata.get(key)
                        if isinstance(value, str) and value:
                            model_name = value
                            break
                record: dict[str, int | str | None] = {
                    "source_run_id": rid,
                    "count_call": 1,
                    "caller": self.caller,
                    "model_name": model_name,
                    "input_tokens": input_tk,
                    "output_tokens": output_tk,
                    "total_tokens": total_tk,
                }
                # Sparse, matching the journal's per-model buckets: the key is
                # only present when the provider actually reported cache hits.
                if cache_read_tk > 0:
                    record["cache_read_tokens"] = cache_read_tk
                # A later generation or callback may supply usage for this call.
                # Prefer reported zero over missing metadata, and positive usage over both.
                pending = self._records.get(rid)
                if not usage_dict:
                    record["usage_missing"] = 1
                    # Preserve the parent's first record. Batch pricing also needs to
                    # distinguish a completed answer from a retry or synthetic error.
                    if pending is not None and not pending.get("usage_missing"):
                        if model_name and not pending["model_name"]:
                            self._records[rid] = {**pending, "model_name": model_name}
                        continue
                    extra = getattr(message, "additional_kwargs", None)
                    retry = is_empty_stop_response(message) or (isinstance(extra, Mapping) and extra.get("deerflow_error_fallback"))
                    if pending is None:
                        if retry:
                            record["batch_retry"] = 1
                    else:
                        record = pending.copy()
                        if not retry:
                            record.pop("batch_retry", None)
                        if model_name and not pending["model_name"]:
                            record.setdefault("batch_model", model_name)
                    self._records[rid] = record
                    continue
                # As in RunJournal, keep the first known model unless the
                # positive usage report names the model that served the call.
                if pending is not None and (not model_name or total_tk == 0):
                    record["model_name"] = pending["model_name"] or pending.get("batch_model") or model_name
                self._records[rid] = record
                if total_tk > 0:
                    return

    def on_tool_end(
        self,
        output: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._tool_executed = True

    def on_tool_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        # BaseTool reports argument rejection and execution failure through
        # the same callback. Only skip failures in its argument preparation.
        # The tool itself can raise even a ValidationError after a write.
        tb = error.__traceback__
        if tb and tb.tb_next and tb.tb_next.tb_frame.f_code is BaseTool._to_args_and_kwargs.__code__:
            return
        self._tool_executed = True

    def snapshot_records(self, *, include_pending: bool = True) -> list[dict[str, int | str | None]]:
        """Keep pending calls out of progress snapshots until usage can no longer arrive."""
        return [record for record in self._records.values() if include_pending or record["total_tokens"]]

    def tool_executed(self) -> bool:
        """Whether a tool ran, including one that raised after dispatch."""
        return self._tool_executed
