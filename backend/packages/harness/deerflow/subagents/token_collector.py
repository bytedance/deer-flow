"""Callback handler that collects LLM token usage within a subagent.

Each subagent execution creates its own collector. After the subagent
finishes, the collected records are transferred to the parent RunJournal
via :meth:`RunJournal.record_external_llm_usage_records`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler


class SubagentTokenCollector(BaseCallbackHandler):
    """Lightweight callback handler that collects LLM token usage within a subagent."""

    def __init__(self, caller: str):
        super().__init__()
        self.caller = caller
        self._records: dict[str, dict[str, int | str | None]] = {}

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
                # Prompt-cache hits (needed for cache-aware cost accounting)
                details = usage_dict.get("input_token_details") or {}
                cache_read_tk = 0
                if isinstance(details, Mapping):
                    try:
                        cache_read_tk = max(int(details.get("cache_read") or 0), 0)
                    except (TypeError, ValueError):
                        cache_read_tk = 0
                # Capture the model that actually produced this response so the
                # parent journal can bucket tokens by real model rather than the
                # lead agent's resolved model
                response_metadata = getattr(message, "response_metadata", None) or {}
                model_name: str | None = None
                if isinstance(response_metadata, Mapping):
                    model_name = response_metadata.get("model_name") or response_metadata.get("model")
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
                if not usage_dict:
                    record["usage_missing"] = 1
                    self._records.setdefault(rid, record)
                    continue
                self._records[rid] = record
                if total_tk > 0:
                    return

    def snapshot_records(self, *, include_pending: bool = True) -> list[dict[str, int | str | None]]:
        """Keep pending calls out of progress snapshots until usage can no longer arrive."""
        return [record for record in self._records.values() if include_pending or record["total_tokens"]]
