"""Shared approval batching and resume normalization, including legacy pauses."""

from collections.abc import Mapping
from dataclasses import dataclass

from deerflow.approvals.policy import digest


@dataclass(frozen=True)
class LegacyRejection:
    """Bind a reject-only recovery to the entire pause when no ID map exists."""

    fingerprint: str


ApprovalIdentity = dict[str, str] | LegacyRejection


def legacy_rejection(payload: Mapping) -> LegacyRejection | None:
    if payload.get("kind") != "hitl_approval" or type(payload.get("version")) is not int or payload["version"] != 1:
        return None
    ids, actions = payload.get("pending_tool_call_ids"), payload.get("actions")
    if not isinstance(ids, list) or not ids or not isinstance(actions, list) or len(ids) != len(actions):
        return None
    if any(key is not None and not isinstance(key, str) for key in ids):
        return None
    # Match human-input.ts: Python whitespace plus the ECMAScript BOM.
    # Classify only; the exact IDs still participate in matching and the digest.
    if all(key is not None and key.replace("\ufeff", "").strip() for key in ids) and len(set(ids)) == len(ids):
        return None
    if not isinstance(payload.get("request_id"), str) or not payload["request_id"]:
        return None
    for key, action in zip(ids, actions, strict=True):
        if not isinstance(action, Mapping) or "tool_call_id" not in action or action["tool_call_id"] != key:
            return None
        if not all(isinstance(action.get(field), str) and action[field] for field in ("request_id", "tool_name")):
            return None
    try:
        return LegacyRejection(digest(payload))
    except (TypeError, ValueError, RecursionError):
        return None


def approval_responses(resume):
    if not isinstance(resume, Mapping):
        return None
    responses = resume.get("responses")
    if isinstance(responses, list):
        return responses
    groups = list(resume.values())
    if groups and all(isinstance(value, Mapping) and isinstance(value.get("responses"), list) for value in groups):
        return [response for value in groups for response in value["responses"]]
    return None


def combine_approval_payloads(payloads):
    if not payloads:
        return None
    first = payloads[0]
    if len(payloads) == 1:
        return first
    allowed = first.get("allowed_decisions", ["approve", "reject"])
    return {
        **first,
        "actions": [action for payload in payloads for action in payload.get("actions", [])],
        "pending_tool_call_ids": [call_id for payload in payloads for call_id in payload.get("pending_tool_call_ids", [])],
        "allowed_decisions": [decision for decision in allowed if all(decision in payload.get("allowed_decisions", []) for payload in payloads)],
    }
