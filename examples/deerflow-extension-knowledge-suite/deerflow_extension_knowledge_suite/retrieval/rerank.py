"""Explicit tenant-bound WeKnora v0.8.3 rerank settings and bounded diagnostics."""

import re
from typing import Any, Self

from deerflow.knowledge import RetrievalResult
from pydantic import BaseModel, ConfigDict, Field, model_validator

_MODEL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,256}$"


class RerankSettings(BaseModel):
    """Deployment config only. Never built from a user's execution scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    connection_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tenant_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    model_id: str | None = Field(default=None, pattern=_MODEL_ID_PATTERN)
    top_k: int = Field(default=10, strict=True, ge=1, le=100)
    threshold: float = Field(default=0.2, strict=True, ge=-10, le=10, allow_inf_nan=False)

    @model_validator(mode="after")
    def pinned_options(self) -> Self:
        if self.model_id is None and self.model_fields_set.intersection({"top_k", "threshold"}):
            raise ValueError("top_k and threshold require a pinned model_id")
        return self

    def request(self, match_count: int) -> dict[str, Any]:
        if self.model_id is None:
            # v0.8.3 uses the tenant model and rerank threshold. Omitted top_k
            # uses the still-explicit, bounded match_count, not tenant Top K.
            return {"enabled": True}
        return {"enabled": True, "model_id": self.model_id, "top_k": min(self.top_k, match_count), "threshold": self.threshold}


_APPLIED = {"ok", "threshold_degraded", "fallback_top1", "all_below_threshold"}
_UNAPPLIED = {"model_error", "model_unavailable", "no_model", "disabled", "no_candidates"}


def diagnostic(payload: dict[str, Any], dataset_id: str, model_id: str | None) -> dict[str, Any]:
    # Never forward provider detail/error bodies or treat missing diagnostics as success.
    meta = payload.get("meta")
    rerank = meta.get("rerank") if isinstance(meta, dict) else None
    result: dict[str, Any] = {"dataset_id": dataset_id, "outcome": "unverified", "applied": False}
    if not isinstance(rerank, dict) or type(rerank.get("applied")) is not bool:
        return result
    outcome = rerank.get("outcome")
    if not isinstance(outcome, str):
        return result
    applied = rerank["applied"]
    if applied and outcome in _APPLIED:
        reported_id = rerank.get("model_id")
        if model_id is not None and reported_id == model_id:
            result.update(outcome=outcome, applied=True)
        elif model_id is None:
            # An enabled, unpinned request can select a tenant default or the
            # native automatic tenant model. Never return its ID or raw data.
            source = rerank.get("model_source")
            if source in ("tenant", "auto") and isinstance(reported_id, str) and re.fullmatch(_MODEL_ID_PATTERN, reported_id):
                result.update(outcome=outcome, applied=True, model_source=source)
    elif not applied and outcome in _UNAPPLIED:
        result["outcome"] = outcome
    return result


class RerankedRetrievalResult(RetrievalResult):
    """Additional service-level evidence; the DeerFlow tool still consumes hits."""

    meta: dict[str, Any]
