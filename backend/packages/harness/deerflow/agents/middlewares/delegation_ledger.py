"""Deterministic capture and rendering for task delegations."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from html import escape
from typing import Any

from langchain_core.messages import AnyMessage

from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from deerflow.agents.middlewares.pii_redaction_middleware import active_pii_detectors, redact_text, redact_text_excerpts
from deerflow.agents.middlewares.receipt_verification import render_citation_verdict, validate_receipt_verdict
from deerflow.agents.middlewares.tool_call_args import pair_tool_call_results
from deerflow.agents.thread_state import DelegationEntry
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.subagents.acceptance_checks import AcceptanceVerdict, render_acceptance_segment, validate_acceptance_verdict
from deerflow.subagents.status_contract import (
    read_subagent_result_metadata,
)

_RESULT_BRIEF_CAP = 2000
_DESCRIPTION_CAP = 200
_LEDGER_RENDER_CHAR_BUDGET = 6000
_LEDGER_ENTRY_RESULT_RENDER_CAP = 120
_COMPACTED_EXCERPT_CAP = 400
_OMITTED_LEGACY_DESCRIPTION = "[description omitted]"
_STATUS_ONLY_RESULT_BRIEFS = {
    "failed": "Task failed.",
    "cancelled": "Task cancelled by user.",
    "timed_out": "Task timed out.",
    "polling_timed_out": "Task polling timed out.",
}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _bound_text(text: str, cap: int = _RESULT_BRIEF_CAP) -> str:
    """Deterministic head/tail truncation. This is not an LLM summary."""
    if len(text) <= cap:
        return text
    if cap <= 0:
        return ""
    head = cap * 2 // 3
    omitted_marker = "\n...\n"
    if cap <= len(omitted_marker):
        return text[:cap]
    tail = cap - head - len(omitted_marker)
    if tail <= 0:
        return text[:cap]
    return f"{text[:head]}{omitted_marker}{text[-tail:]}"


def _escape_context_text(value: object) -> str:
    return escape(" ".join(str(value).split()), quote=False)


def _status_guidance(status: str, stop_reason: str | None = None, acceptance_verdict: AcceptanceVerdict | None = None) -> str:
    if stop_reason:
        # A guardrail cap ended this run early (#3875 Phase 2): the status is
        # still completed/failed, and ``stop_reason`` carries *why* it stopped
        # (token_capped / turn_capped / loop_capped). The old contract surfaced
        # this as a separate ``max_turns_reached`` status; the additive
        # ``stop_reason`` field replaced it so v1 consumers keep working.
        if status == "completed":
            return "hit a guardrail cap with a partial result; reuse the partial result, retry with a tighter scope, or raise the per-agent budget (max_turns / token_budget)"
        return "hit a guardrail cap with no usable result; retry with a tighter scope or raise the per-agent budget (max_turns / token_budget)"
    if status == "in_progress":
        return "already delegated; do NOT delegate again; wait for or build on the result"
    if status == "completed":
        leaves = acceptance_verdict["leaves"] if acceptance_verdict is not None else []
        if not leaves:
            return "execution finished; inspect self-report before reuse; avoid duplicate work"
        actions = ["execution finished; retain useful work"]
        if any(leaf["checked"] and not leaf["holds"] for leaf in leaves):
            actions.append("repair/recheck unmet criteria")
        if any(not leaf["checked"] for leaf in leaves):
            actions.append("verify load-bearing UNVERIFIED criteria or preserve uncertainty")
        if len(actions) == 1:
            actions.append("reuse checked outputs; validate load-bearing claims")
        return "; ".join(actions)
    if status == "failed":
        return "failed attempt; may retry with a changed plan"
    if status == "cancelled":
        return "cancelled attempt; may retry with a changed plan"
    if status == "timed_out":
        return "timed-out attempt; may retry with a changed plan"
    if status == "polling_timed_out":
        return "polling timed-out attempt; may retry with a changed plan"
    return "prior attempt; inspect status before retrying"


def _tool_call_name(tool_call: dict[str, Any]) -> str:
    name = tool_call.get("name")
    if isinstance(name, str):
        return name
    function = tool_call.get("function")
    if isinstance(function, dict) and isinstance(function.get("name"), str):
        return function["name"]
    return ""


def extract_delegations(messages: list[AnyMessage]) -> list[DelegationEntry]:
    """Enumerate `task` delegations from AI tool calls and paired results.

    Tool-call ids are unique per response, not per conversation, so each call
    is its own delegation, identified with the AIMessage that issued it, and
    takes only the result of its own response (``pair_tool_call_results``).
    """
    entries: list[DelegationEntry] = []
    now = _utc_now_iso()
    for occurrence in pair_tool_call_results(messages):
        if _tool_call_name(occurrence.tool_call) != "task":
            continue
        tool_call_id = occurrence.call_id
        args = occurrence.args
        description = str(args.get("description") or args.get("prompt") or "")
        entry: DelegationEntry = {
            "id": tool_call_id,
            "description": description,
            "subagent_type": str(args.get("subagent_type") or ""),
            "status": "in_progress",
            "created_at": now,
        }
        if len(description) >= _DESCRIPTION_CAP:
            entry["description_complete"] = True
        if isinstance(occurrence.message.id, str) and occurrence.message.id:
            entry["dispatch_message_id"] = occurrence.message.id
        entries.append(entry)
        message = occurrence.result
        if message is None:
            continue
        structured = read_subagent_result_metadata(message.additional_kwargs)
        if structured is None:
            continue
        entry["status"] = structured["status"]
        if structured.get("approval_denied"):
            entry["approval_denied"] = True
        stop_reason = structured.get("stop_reason")
        if stop_reason:
            entry["stop_reason"] = stop_reason
        receipt_verdict = structured.get("receipt_verdict")
        if receipt_verdict:
            entry["receipt_verdict"] = receipt_verdict
        acceptance_verdict = structured.get("acceptance_verdict")
        if acceptance_verdict:
            entry["acceptance_verdict"] = acceptance_verdict
        result_text = structured.get("result_brief") or structured.get("error") or _STATUS_ONLY_RESULT_BRIEFS.get(structured["status"])
        if result_text:
            result_sha256 = structured.get("result_sha256") or hashlib.sha256(result_text.encode("utf-8")).hexdigest()
            entry.update(
                {
                    "result_brief": _bound_text(result_text),
                    "result_sha256": result_sha256,
                    "result_ref": str(message.id or tool_call_id),
                }
            )
    return entries


def _fits_budget(lines: list[str], candidate: str, max_chars: int) -> bool:
    return len("\n".join([*lines, candidate])) <= max_chars


def _render_acceptance_gaps(verdict: AcceptanceVerdict, *, pii_redaction_config: PiiRedactionConfig | None = None) -> str:
    """Keep one actionable example of each unresolved kind after compaction.

    Criteria and details are untrusted durable data. Bound and escape each
    field separately, and keep both kinds even when failures fill the list.
    The complete verdict stays in the ledger state.
    """
    gaps = [leaf for leaf in verdict["leaves"] if not leaf["checked"] or not leaf["holds"]]
    rendered = []
    for checked, marker in ((True, "does not hold"), (False, "UNVERIFIED")):
        leaf = next((leaf for leaf in gaps if leaf["checked"] == checked), None)
        if leaf is not None:
            criterion_text = redact_text(leaf["criterion"], pii_redaction_config) or ""
            detail_text = redact_text(leaf["detail"], pii_redaction_config) or ""
            criterion = _escape_context_text(_bound_text(criterion_text, 160))
            detail = _escape_context_text(_bound_text(detail_text, 120))
            rendered.append(f"[{marker}] {criterion} — {detail}")
    omitted = len(gaps) - len(rendered)
    if omitted:
        rendered.append(f"{omitted} more unresolved criteria (not shown)")
    return "; ".join(rendered)


def is_potentially_clipped_description(entry: DelegationEntry) -> bool:
    """True when an entry may hold a legacy 200-char truncated description."""
    description = entry.get("description")
    return isinstance(description, str) and len(description) == _DESCRIPTION_CAP and entry.get("description_complete") is not True


def recover_delegation_descriptions(entries: list[DelegationEntry], messages: list[AnyMessage]) -> tuple[list[DelegationEntry], list[DelegationEntry]]:
    """Recover full descriptions for legacy 200-char entries from surviving messages.

    Returns ``(resolved_entries, recovered_updates)``. Unchanged when no entry
    is potentially clipped, avoiding a full message scan on normal runs.
    """
    if not entries or not any(isinstance(entry, dict) and is_potentially_clipped_description(entry) for entry in entries):
        return list(entries), []

    message_run_ids: dict[int, str | None] = {}
    current_run_id: str | None = None
    for message in messages:
        if is_genuine_user_message(message):
            marker = message.additional_kwargs.get("run_id")
            current_run_id = str(marker) if marker else None
        message_run_ids[id(message)] = current_run_id

    candidates_by_id: dict[str, list[tuple[str, str, str | None, str | None, str | None]]] = {}
    for occurrence in pair_tool_call_results(messages):
        if _tool_call_name(occurrence.tool_call) != "task":
            continue
        args = occurrence.args
        full_description = str(args.get("description") or args.get("prompt") or "")
        subagent_type = str(args.get("subagent_type") or "")
        dispatch_id = occurrence.message.id if isinstance(occurrence.message.id, str) and occurrence.message.id else None
        result_ref = str(occurrence.result.id or occurrence.call_id) if occurrence.result is not None else None
        run_id = message_run_ids.get(id(occurrence.message))
        candidates_by_id.setdefault(occurrence.call_id, []).append((full_description, subagent_type, dispatch_id, result_ref, run_id))

    resolved: list[DelegationEntry] = []
    recovered: list[DelegationEntry] = []
    for entry in entries:
        if not (isinstance(entry, dict) and is_potentially_clipped_description(entry)):
            resolved.append(entry)
            continue
        entry_id = entry.get("id")
        entry_description = entry["description"]
        entry_subagent_type = entry.get("subagent_type", "")
        entry_dispatch_id = entry.get("dispatch_message_id")
        entry_run_id = entry.get("run_id")
        entry_result_ref = entry.get("result_ref")
        matches = [
            cand
            for cand in candidates_by_id.get(entry_id, ())
            if cand[0][:_DESCRIPTION_CAP] == entry_description and cand[1] == entry_subagent_type and (not entry_dispatch_id or cand[2] == entry_dispatch_id) and (not entry_run_id or cand[4] is None or cand[4] == entry_run_id)
        ]
        if entry_result_ref and entry_result_ref != entry_id:
            exact_ref_matches = [cand for cand in matches if cand[3] == entry_result_ref]
            if exact_ref_matches:
                matches = exact_ref_matches
            else:
                matches = [cand for cand in matches if cand[3] is None or cand[3] == entry_result_ref]
        unique_descriptions = {cand[0] for cand in matches}
        if len(unique_descriptions) == 1:
            updated: DelegationEntry = {**entry, "description": next(iter(unique_descriptions)), "description_complete": True}
            resolved.append(updated)
            recovered.append(updated)
        else:
            resolved.append(entry)
    return resolved, recovered


def _render_description(description: str, pii_redaction_config: PiiRedactionConfig | None = None) -> str:
    """Redact the full description before bounding it to ``_DESCRIPTION_CAP``."""
    if not description:
        return ""
    if active_pii_detectors(pii_redaction_config):
        bounded = redact_text_excerpts(description, [(0, min(len(description), _DESCRIPTION_CAP))], pii_redaction_config)[0]
    else:
        bounded = description[:_DESCRIPTION_CAP]
    return _escape_context_text(bounded)


def _render_entry_description(entry: DelegationEntry, pii_redaction_config: PiiRedactionConfig | None = None) -> str:
    """Render an entry description, omitting unverified legacy 200-char slices under PII redaction."""
    if active_pii_detectors(pii_redaction_config) and is_potentially_clipped_description(entry):
        return _OMITTED_LEGACY_DESCRIPTION
    return _render_description(entry["description"], pii_redaction_config)


def _render_entry_line(entry: DelegationEntry, *, pii_redaction_config: PiiRedactionConfig | None = None) -> str:
    status = _escape_context_text(entry["status"])
    description = _render_entry_description(entry, pii_redaction_config)
    subagent_type = _escape_context_text(entry["subagent_type"])
    acceptance_verdict = validate_acceptance_verdict(entry.get("acceptance_verdict"))
    if entry["status"] == "cancelled" and entry.get("approval_denied") is True:
        guidance = "approval denied"
    else:
        guidance = _status_guidance(entry["status"], entry.get("stop_reason"), acceptance_verdict)
    line = f"- [{status}] {description} (via {subagent_type}; {guidance})"
    result_brief = entry.get("result_brief")
    if result_brief:
        # Redact before head/tail cropping so cuts never split a sensitive value.
        redacted_brief = redact_text(result_brief, pii_redaction_config) or ""
        line += f" -> {_escape_context_text(_bound_text(redacted_brief, _LEDGER_ENTRY_RESULT_RENDER_CAP))}"
    receipt_verdict = validate_receipt_verdict(entry.get("receipt_verdict"))
    if receipt_verdict is not None:
        segment = render_citation_verdict(receipt_verdict)
        if segment:
            line += f" · {segment}"
    if acceptance_verdict is not None:
        segment = render_acceptance_segment(acceptance_verdict)
        if segment:
            line += f" · {segment}"
        gaps = _render_acceptance_gaps(acceptance_verdict, pii_redaction_config=pii_redaction_config)
        if gaps:
            line += f" · {gaps}"
    return line


def render_delegation_ledger(entries: list[DelegationEntry], *, pii_redaction_config: PiiRedactionConfig | None = None, max_chars: int = _LEDGER_RENDER_CHAR_BUDGET) -> str:
    """Render the compact delegation ledger without supplemental excerpts."""
    return _compact_ledger(entries, max_chars, pii_redaction_config=pii_redaction_config)[0]


def _compact_ledger(entries: list[DelegationEntry], max_chars: int, *, pii_redaction_config: PiiRedactionConfig | None = None) -> tuple[str, int]:
    """Return the original ledger and the number of visible entries, newest first."""
    if not entries:
        return "", 0

    lines = [
        "## Work already delegated",
        "Newest entries first. In-progress work is already delegated. Completed means execution ended, not task acceptance. Retain useful work and address remaining gaps within the current budget.",
    ]
    omitted = 0
    for index, entry in enumerate(reversed(entries)):
        line = _render_entry_line(entry, pii_redaction_config=pii_redaction_config)
        if _fits_budget(lines, line, max_chars):
            lines.append(line)
            continue
        omitted = len(entries) - index
        break

    if omitted:
        omitted_line = f"- ... {omitted} older delegation entries omitted from this model view because of context budget"
        while len(lines) > 1 and not _fits_budget(lines, omitted_line, max_chars):
            lines.pop()
            omitted += 1
            omitted_line = f"- ... {omitted} older delegation entries omitted from this model view because of context budget"
        if _fits_budget(lines, omitted_line, max_chars):
            lines.append(omitted_line)

    rendered = "\n".join(lines)
    if len(rendered) <= max_chars:
        return rendered, max(0, len(entries) - omitted)
    return rendered[: max(0, max_chars - 4)] + "\n...", 0


def render_delegation_sections(entries: list[DelegationEntry], *, active_result_refs: set[str] | None, pii_redaction_config: PiiRedactionConfig | None = None, max_chars: int = _LEDGER_RENDER_CHAR_BUDGET) -> dict[str, str]:
    """Spend only the space left after all visible statuses, verdicts and gaps.

    Keep excerpts in a separate section so compaction alone does not cause the
    append-only context to repeat the entire unchanged ledger.
    """
    ledger, visible = _compact_ledger(entries, max_chars, pii_redaction_config=pii_redaction_config)
    sections = {"delegations": ledger} if ledger else {}
    if not visible or active_result_refs is None:
        return sections

    candidates: list[tuple[int, DelegationEntry, str]] = []
    for number, entry in enumerate(reversed(entries[-visible:]), 1):
        if entry["status"] != "completed" or not isinstance(entry.get("result_ref"), str) or not entry["result_ref"] or entry["result_ref"] in active_result_refs:
            continue
        # Redact before comparing length or cropping so candidacy matches the
        # ledger line and neither cut can split a sensitive value.
        brief = redact_text(entry.get("result_brief"), pii_redaction_config) or ""
        if len(brief) > _LEDGER_ENTRY_RESULT_RENDER_CAP:
            candidates.append((number, entry, brief))
    header = "## Additional task excerpts (numbered from newest in Work already delegated)"
    remaining = max_chars - len(ledger) - len("\n\n") - len(header)
    lines = [header]
    for index, (number, entry, brief) in enumerate(candidates):
        prefix = f"- #{number} {_render_entry_description(entry, pii_redaction_config)} -> "
        share = remaining // (len(candidates) - index)
        budget = share - len(prefix) - 1  # newline
        if budget <= _LEDGER_ENTRY_RESULT_RENDER_CAP:
            continue
        cap = min(_COMPACTED_EXCERPT_CAP, budget)
        while cap > _LEDGER_ENTRY_RESULT_RENDER_CAP:
            excerpt = _escape_context_text(brief[:cap]) + ("..." if len(brief) > cap else "")
            if len(excerpt) <= budget:
                lines.append(prefix + excerpt)
                remaining -= len(lines[-1]) + 1
                break
            # Account for escaping and the truncation marker before spending this share.
            cap -= len(excerpt) - budget
    if len(lines) > 1:
        sections["delegation_excerpts"] = "\n".join(lines)
    return sections
