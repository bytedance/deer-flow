"""Probes for the compaction observation task without a compaction (PR 8114).

The same three synthetic turns as ``compaction-single`` under a message
threshold that is never reached. The task exists to tell a confirmed zero
from an observer that received nothing.

- ``no_compaction``: the observer recorded no compaction, its evidence is
  complete, and the thread state holds no summary.
- ``history_intact``: the thread still holds all three requests in order.
- ``no_summary_call``: the run journal holds no summarizer call and no
  summarization result.

Evidence that is missing or incomplete raises, so the check is an evaluation
error. An empty record list is read as zero only when the evidence is
complete, which the collector grants only after the run journal and the
thread state confirmed the count.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

EVIDENCE = "context_compaction.v1"
SUMMARIZER = "middleware:summarize"


def _hash(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _values(ctx: Any) -> dict[str, Any]:
    if not isinstance(ctx.state, dict) or not isinstance(ctx.state.get("values"), dict):
        raise RuntimeError("the conversation state was not read")
    return ctx.state["values"]


def no_compaction(ctx: Any) -> dict[str, Any]:
    view = ctx.evidence.get(EVIDENCE)
    records = view.require()
    if not view.complete:
        raise RuntimeError(f"{EVIDENCE} is incomplete, so its record count proves nothing: {view.reason}")
    summarized = isinstance(_values(ctx).get("summary_text"), str)
    fields = {"compactions": len(records), "state_holds_summary": summarized}
    wrong = []
    if records:
        wrong.append(f"the observer recorded {len(records)} compactions")
    if summarized:
        wrong.append("the thread state holds a summary")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}


def history_intact(ctx: Any) -> dict[str, Any]:
    expected = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))["turns"]
    humans = [_hash(message.get("content")) for message in _values(ctx).get("messages") or [] if isinstance(message, dict) and message.get("type") == "human"]
    requests = [digest for digest in humans if digest in expected]
    fields = {"human_messages": len(humans), "requests_in_order": requests == expected}
    return {"passed": requests == expected, "fields": fields, "detail": "" if requests == expected else f"the thread holds {len(requests)} of the task's {len(expected)} requests in order"}


def no_summary_call(ctx: Any) -> dict[str, Any]:
    calls = sum(1 for event in ctx.events if (event.get("metadata") or {}).get("caller") == SUMMARIZER)
    results = sum(1 for event in ctx.events if event.get("event_type") == SUMMARIZER and isinstance(event.get("content"), dict) and event["content"].get("action") == "summary_result")
    fields = {"summary_calls": calls, "summary_results": results}
    wrong = []
    if calls:
        wrong.append(f"the summarizer was called {calls} times")
    if results:
        wrong.append(f"the run journal reports {results} summarization results")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}
