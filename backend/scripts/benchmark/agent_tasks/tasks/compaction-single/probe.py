"""Probes for the compaction observation task with one compaction (PR 8114).

The task fixes three synthetic turns and a message threshold that the third
turn crosses, so the host compacts the first two turns once. The probes read
the ``context_compaction.v1`` record of that compaction, the stored thread
state and the run journal, and compare them with ``hidden/expected.json``,
which holds content hashes of the task's own turns and scripted answers.

- ``sources``: one compaction happened, in the third turn, of the lead agent;
  it removed the first two turns' four messages in order and kept the rest.
- ``summary_committed``: the summary the compaction produced is the scripted
  one and is the one the thread state holds.
- ``current_kept``: the current request is still in the thread and no
  compacted message is.
- ``summary_request``: the summary came from one summarizer call in the same
  run, and the scripted model's receipt of that call names the same output.
  The receipt's marker counts say which template the call carried. They are
  reported as fields and never judged: a check cannot know its arm.

Every hash is SHA-256 of the content as sorted, compact JSON, which is the
host's ``canonical_hash``. Evidence that is missing or incomplete raises, so
the check is an evaluation error and never a pass or a failure of the arm.

Whether the threshold fires does not depend on the arm: the arms differ in
the summary template only. A trial with another number of compactions than
one therefore missed the scenario. Every check raises for it, so the trial is
an evaluation error and stays out of both pass rates.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

EVIDENCE = "context_compaction.v1"
SUMMARIZER = "middleware:summarize"


def _hash(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _expected(ctx: Any) -> dict[str, Any]:
    return json.loads((ctx.hidden / "expected.json").read_text(encoding="utf-8"))


def _records(ctx: Any) -> tuple[Any, ...]:
    view = ctx.evidence.get(EVIDENCE)
    records = view.require()
    if not view.complete:
        raise RuntimeError(f"{EVIDENCE} is incomplete, so its record count proves nothing: {view.reason}")
    return records


def _compaction(ctx: Any) -> Any:
    """The task's one compaction. Raises when the trial did not have exactly one."""
    records = _records(ctx)
    if len(records) != 1:
        raise RuntimeError(f"the scenario was not reached: the trial had {len(records)} compactions and the task is built for exactly one")
    return records[0]


def _values(ctx: Any) -> dict[str, Any]:
    if not isinstance(ctx.state, dict) or not isinstance(ctx.state.get("values"), dict):
        raise RuntimeError("the conversation state was not read")
    return ctx.state["values"]


def sources(ctx: Any) -> dict[str, Any]:
    expected = _expected(ctx)
    record = _compaction(ctx)
    facts = record.facts
    fields = {
        "compactions": 1,
        "turn": record.event.turn,
        "caller": record.event.caller,
        "transform_kind": facts["transform_kind"],
        "transform_version": facts["transform_version"],
        "compacted": facts["compacted_message_count"],
        "kept": facts["kept_message_count"],
        "sources_in_order": list(facts["source_content_hashes"]) == expected["sources"],
    }
    wrong = []
    if record.event.turn != expected["turn"] or record.event.caller != "lead":
        wrong.append(f"it happened in turn {record.event.turn} of {record.event.caller}, not in turn {expected['turn']} of the lead agent")
    if facts["transform_kind"] != "summarization":
        wrong.append(f"its kind is {facts['transform_kind']}")
    if not fields["sources_in_order"]:
        wrong.append("its sources are not the first two turns' messages in order")
    if facts["kept_message_count"] != expected["kept"]:
        wrong.append(f"it kept {facts['kept_message_count']} messages, not {expected['kept']}")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}


def summary_committed(ctx: Any) -> dict[str, Any]:
    expected = _expected(ctx)
    record = _compaction(ctx)
    text = _values(ctx).get("summary_text")
    output = record.facts["output_content_hash"]
    fields = {"output_is_scripted_summary": output == expected["summary"], "state_holds_output": isinstance(text, str) and _hash(text) == output}
    wrong = []
    if not fields["output_is_scripted_summary"]:
        wrong.append("the compaction's output is not the scripted summary")
    if not fields["state_holds_output"]:
        wrong.append("the thread state does not hold the compaction's output as its summary")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}


def current_kept(ctx: Any) -> dict[str, Any]:
    expected = _expected(ctx)
    record = _compaction(ctx)
    messages = [message for message in _values(ctx).get("messages") or [] if isinstance(message, dict)]
    stored = [_hash(message.get("content")) for message in messages]
    current = sum(1 for message, digest in zip(messages, stored) if message.get("type") == "human" and digest == expected["current"])
    left = sum(1 for digest in stored if digest in record.facts["source_content_hashes"])
    fields = {"messages": len(messages), "current_request": current, "compacted_left": left}
    wrong = []
    if current != 1:
        wrong.append(f"the thread holds the current request {current} times")
    if left:
        wrong.append(f"{left} compacted messages are still in the thread")
    return {"passed": not wrong, "fields": fields, "detail": "; ".join(wrong)}


def summary_request(ctx: Any) -> dict[str, Any]:
    record = _compaction(ctx)
    calls = [event for event in ctx.events if event.get("event_type") == "llm.ai.response" and (event.get("metadata") or {}).get("caller") == SUMMARIZER and event.get("run_id") == record.event.run_id]
    elsewhere = sum(1 for event in ctx.events if (event.get("metadata") or {}).get("caller") == SUMMARIZER and event.get("run_id") != record.event.run_id)
    fields: dict[str, Any] = {"summary_calls": len(calls), "summary_calls_in_other_runs": elsewhere}
    if len(calls) != 1 or elsewhere:
        return {"passed": False, "fields": fields, "detail": f"the compaction's run made {len(calls)} summarizer calls and other runs made {elsewhere}; the task is built for one"}
    content = calls[0].get("content")
    receipt = ((content.get("response_metadata") or {}).get("scripted_summary") if isinstance(content, dict) else None) or {}
    if not isinstance(receipt, dict) or not isinstance(receipt.get("output_sha256"), str) or not isinstance(receipt.get("markers"), dict):
        raise RuntimeError("the summarizer call carries no scripted receipt; the trial did not run on the scripted model with a scripted summary")
    count = receipt["markers"].get("active_user_requirements")
    if type(count) is not int or count < 0:
        raise RuntimeError("the scripted receipt has no valid template marker count")
    fields |= {"receipt_names_output": receipt["output_sha256"] == record.facts["output_content_hash"], "template_markers": dict(receipt["markers"]), "summary_input_sha256": receipt.get("input_sha256")}
    if not fields["receipt_names_output"]:
        return {"passed": False, "fields": fields, "detail": "the summarizer call's receipt names another output than the compaction"}
    return {"passed": True, "fields": fields, "detail": ""}
