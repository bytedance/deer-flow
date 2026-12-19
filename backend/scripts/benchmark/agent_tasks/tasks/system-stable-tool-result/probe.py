"""Checks of the PR 9171 system-prompt stability tasks. SYNTHETIC.

PR 9171 keeps the system prompt of a tool-using turn identical from its first
model call: the tool-result contract and the durable-context authority
contract are sent whenever tools are bound, not only once a tool result or
the first durable field exists. Thinking-block signatures and provider prefix
caches are bound to that prompt.

Every check reads the lead's model requests of turn 1 as the request observer
recorded them (``model_requests.v1``: ordered system digest with generated
ids replaced, message roles, and counts of the runner's fixed protocol
markers) and the final thread state (``conversation_state.v1``). A missing or
incomplete observation raises, so it grades as an evaluation error, never as a
pass or a fail.

What a check cannot see: whether a provider accepted a signature, and the
serialized HTTP payload. Requests without bound tools are not built here (the
lead always binds tools); the component regressions of PR 9171 cover them.
"""

from __future__ import annotations

from typing import Any

EVIDENCE = "model_requests.v1"


def _requests(ctx: Any) -> list[Any]:
    """The lead's physical requests of turn 1 in the order they were sent."""
    records = [record for record in ctx.evidence.get(EVIDENCE).require() if record.call.caller == "lead" and record.call.turn == 1]
    if not records:
        raise ValueError("no lead request of turn 1 was observed")
    return sorted(records, key=lambda record: record.seq)


def _first_attempts(records: list[Any]) -> list[Any]:
    return [record for record in records if record.call.attempt == 1]


def _counts(records: list[Any], marker: str) -> list[int]:
    counts = []
    for record in records:
        if marker not in record.facts["markers"]:
            raise ValueError(f"the observer was not asked to count {marker!r}")
        counts.append(record.facts["markers"][marker])
    return counts


def _messages(ctx: Any) -> list[dict[str, Any]]:
    return list(((ctx.state or {}).get("values") or {}).get("messages") or [])


def _artifacts(ctx: Any) -> list[dict[str, Any]]:
    return [entry for entry in ((ctx.state or {}).get("values") or {}).get("tool_artifacts") or [] if isinstance(entry, dict) and "handle" in entry]


def tool_result_seen(ctx: Any) -> dict[str, Any]:
    """The scripted tool ran without error and a later request carried its result."""
    tool = ctx.params["tool"]
    calls = [call for message in _messages(ctx) if message.get("type") == "ai" for call in message.get("tool_calls") or [] if call.get("name") == tool]
    results = [message for message in _messages(ctx) if message.get("type") == "tool" and message.get("name") == tool]
    ids = {call["id"] for call in calls if call.get("id")}
    ok = [message for message in results if message.get("status", "success") != "error" and message.get("tool_call_id") in ids]
    succeeded = {message["tool_call_id"] for message in ok}
    records = _requests(ctx)
    envelopes = _counts(records, "tool_result_envelope")
    carried = []
    for record, count in zip(records, envelopes, strict=True):
        # Match the same invocation in state and in this physical request.
        # A retry or an unrelated tool message cannot stand in for its result.
        seen = set()
        for message in record.facts["messages"]:
            if message["role"] == "ai":
                seen.update(message["tool_call_ids"])
            if message["role"] == "tool" and count and seen.intersection(succeeded, message["tool_call_ids"]):
                carried.append(record.call.logical_call)
                break
    passed = bool(carried)
    return {
        "passed": passed,
        "fields": {"tool": tool, "calls": len(calls), "results": len(results), "ok_results": len(ok), "requests_with_result": carried, "envelopes": envelopes},
        "detail": "" if passed else f"{tool} was not called, failed, or its result never reached a request",
    }


def retry_observed(ctx: Any) -> dict[str, Any]:
    """Scenario: the host retried at least one model call, so retries are covered."""
    attempts = [[record.call.logical_call, record.call.attempt] for record in _requests(ctx)]
    passed = any(attempt >= 2 for _, attempt in attempts)
    return {"passed": passed, "fields": {"attempts": attempts}, "detail": "" if passed else "scenario not established: no retried model call"}


def no_durable_field(ctx: Any) -> dict[str, Any]:
    """Scenario: an ordinary tool result; no durable field exists in the state or any request."""
    records = _requests(ctx)
    handles, data = _counts(records, "artifact_handles"), _counts(records, "durable_context_data")
    artifacts = _artifacts(ctx)
    passed = not artifacts and not any(handles) and not any(data)
    return {
        "passed": passed,
        "fields": {"tool_artifacts": len(artifacts), "artifact_handles": handles, "durable_context_data": data},
        "detail": "" if passed else "scenario not established: a durable field exists, so this is not an ordinary tool result",
    }


def durable_first_appears(ctx: Any) -> dict[str, Any]:
    """Scenario: the first request has no durable field; a tool result creates the first one."""
    records = _first_attempts(_requests(ctx))
    handles, data = _counts(records, "artifact_handles"), _counts(records, "durable_context_data")
    refs = [[entry.get("tool_name"), entry.get("real_ref")] for entry in _artifacts(ctx)]
    created = [ctx.params["tool"], ctx.params["ref"]] in refs
    passed = len(records) >= 2 and handles[0] == 0 and data[0] == 0 and any(handles[1:]) and any(data[1:]) and created
    return {
        "passed": passed,
        "fields": {"artifact_handles": handles, "durable_context_data": data, "tool_artifacts": refs},
        "detail": "" if passed else "scenario not established: the first durable field did not appear after the first request",
    }


def system_stable(ctx: Any) -> dict[str, Any]:
    """Every request of the turn carries the same, non-empty system prompt with its contracts.

    The digests are compared only when every request has one and each named
    contract occurs exactly once in every request, so two empty or two
    contract-less prompts cannot pass.
    """
    records = _requests(ctx)
    present = list(ctx.params["present"])
    contracts = {marker: _counts(records, marker) for marker in ("tool_result_contract", "durable_authority_contract")}
    digests = [record.facts["system_sha256"] for record in records]
    blocks = [record.facts["system_blocks"] for record in records]
    calls = sorted({record.call.logical_call for record in records})
    changed = sorted(marker for marker, counts in contracts.items() if len(set(counts)) > 1)
    complete = all(digests) and all(blocks) and all(set(contracts[marker]) == {1} for marker in present)
    passed = len(calls) >= 2 and complete and len(set(digests)) == 1
    return {
        "passed": passed,
        "fields": {"distinct_prompts": len(set(digests)), "logical_calls": calls, "system_sha256": [digest[:12] if digest else None for digest in digests], "system_blocks": blocks, "contracts": contracts, "changed": changed},
        "detail": "" if passed else ("the system prompt changed within the turn" if complete else "a request lacks a system prompt or a contract, so stability is not shown"),
    }


def no_duplicate_contract(ctx: Any) -> dict[str, Any]:
    """No request, retries included, carries a contract twice."""
    records = _requests(ctx)
    contracts = {marker: _counts(records, marker) for marker in ("tool_result_contract", "durable_authority_contract")}
    passed = all(count <= 1 for counts in contracts.values() for count in counts)
    return {"passed": passed, "fields": {"contracts": contracts}, "detail": "" if passed else "a contract was sent twice in one request"}
