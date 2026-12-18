"""Probes for the compaction observation task without a compaction (PR 8114).

The same three synthetic turns as ``compaction-single`` under a message
threshold that is never reached. The task exists to tell a confirmed zero
from an observer that received nothing.

- ``no_compaction``: the confirmed zero agrees with the thread state, which
  holds no summary.
- ``history_intact``: the thread still holds all three requests in order.
- ``no_summary_call``: the run journal holds no summarizer call and no
  summarization result.

Evidence that is missing or incomplete raises, so the check is an evaluation
error. An empty record list is read as zero only when the evidence is
complete, which the collector grants only after the run journal and the
thread state confirmed the count.

Whether the threshold fires does not depend on the arm. A trial in which a
compaction did happen missed the scenario: every check raises for it, so the
trial is an evaluation error and stays out of both pass rates.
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


def _confirmed_zero(ctx: Any) -> None:
    """Raise unless the evidence is complete and holds no compaction."""
    view = ctx.evidence.get(EVIDENCE)
    records = view.require()
    if not view.complete:
        raise RuntimeError(f"{EVIDENCE} is incomplete, so its record count proves nothing: {view.reason}")
    if records:
        raise RuntimeError(f"the scenario was not reached: the trial had {len(records)} compactions and the task is built for none")


def no_compaction(ctx: Any) -> dict[str, Any]:
    _confirmed_zero(ctx)
    summarized = isinstance(_values(ctx).get("summary_text"), str)
    fields = {"compactions": 0, "state_holds_summary": summarized}
    return {"passed": not summarized, "fields": fields, "detail": "the thread state holds a summary" if summarized else ""}


def history_intact(ctx: Any) -> dict[str, Any]:
    _confirmed_zero(ctx)
    expected = json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))["turns"]
    humans = [_hash(message.get("content")) for message in _values(ctx).get("messages") or [] if isinstance(message, dict) and message.get("type") == "human"]
    requests = [digest for digest in humans if digest in expected]
    fields = {"human_messages": len(humans), "requests_in_order": requests == expected}
    return {"passed": requests == expected, "fields": fields, "detail": "" if requests == expected else f"the thread holds {len(requests)} of the task's {len(expected)} requests in order"}


def no_summary_call(ctx: Any) -> dict[str, Any]:
    _confirmed_zero(ctx)
    calls = sum(1 for event in ctx.events if (event.get("metadata") or {}).get("caller") == SUMMARIZER)
    results = sum(1 for event in ctx.events if event.get("event_type") == SUMMARIZER and isinstance(event.get("content"), dict) and event["content"].get("action") == "summary_result")
    fields = {"summary_calls": calls, "summary_results": results}
    wrong = []
    if calls:
        wrong.append(f"the summarizer was called {calls} times")
    if results:
        wrong.append(f"the run journal reports {results} summarization results")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}
