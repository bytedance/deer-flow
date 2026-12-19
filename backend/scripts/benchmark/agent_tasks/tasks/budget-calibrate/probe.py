"""Calibrate the scripted two-turn context guard on an untrimmed request."""

from __future__ import annotations

from typing import Any


def _first_request_of_turn(ctx: Any, turn: int) -> Any:
    """The record of the first lead request of ``turn``. Every attempt of it must agree."""
    records = [record for record in ctx.evidence.get("model_requests.v1").require() if record.call.caller == "lead"]
    if any(record.call.turn is None for record in records):
        raise RuntimeError("a model_requests.v1 record has no turn; the collector was not told the runs")
    in_turn = [record for record in records if record.call.turn == turn]
    if not in_turn:
        raise RuntimeError(f"no lead model request was observed in turn {turn}")
    first = min(record.call.logical_call for record in in_turn)
    attempts = sorted((record for record in in_turn if record.call.logical_call == first), key=lambda record: record.call.attempt)
    if [record.call.attempt for record in attempts] != list(range(1, len(attempts) + 1)):
        raise RuntimeError(f"the attempts of turn {turn}'s first request are not numbered 1..n")
    if any(record.facts != attempts[0].facts for record in attempts[1:]):
        raise RuntimeError(f"the attempts of turn {turn}'s first request differ; a retry should resend the same request")
    if attempts[0].facts.get("tokens") is None:
        raise RuntimeError("the observer recorded no token split")
    return attempts[0]


def calibration_observed(ctx: Any) -> dict[str, Any]:
    record = _first_request_of_turn(ctx, 2)
    tokens = record.facts["tokens"]
    messages = record.facts["messages"]
    fields = {
        "system_tokens": tokens["system"],
        "tool_tokens": tokens["tools"],
        "protected_tokens": tokens["protected"],
        "history_tokens": tokens["history"],
        "guard_total": tokens["guard_total"],
        "system_sha256": record.facts["system_sha256"],
        "active_sha256": messages[-1]["sha256"] if messages else None,
        "tools_sha256": record.facts["tools_sha256"],
        "history_sha256": [m["sha256"] for m in messages[:-1]],
    }
    passed = bool(fields["system_sha256"] and fields["active_sha256"] and [m["role"] for m in messages] == ["human", "ai", "human"] and tokens["history"] > 1 and tokens["protected"] > 0)
    return {"passed": passed, "fields": fields, "detail": "" if passed else "Expected both turns and an untrimmed history before calibration."}
