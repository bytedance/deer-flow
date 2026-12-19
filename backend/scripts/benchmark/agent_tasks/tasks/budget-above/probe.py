"""Verify one calibrated context-budget level on the first request of turn two.

The guard charges system text, tool schemas and the output reserve before
allocating space to history. A missed level invalidates the comparison.
Content identities check the actual request independently of token counts.
The state check reads the thread after the request-only transformation.
"""

from __future__ import annotations

import json
from typing import Any

EXPECTED_DELTA = {"below": 1, "exact": 0, "above": -1}


def _calibration(ctx: Any) -> dict[str, Any]:
    return json.loads((ctx.hidden / "calibration.json").read_text(encoding="utf-8"))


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


def _numbers(ctx: Any) -> tuple[dict[str, Any], Any, dict[str, int]]:
    calibration = _calibration(ctx)
    record = _first_request_of_turn(ctx, int(calibration.get("turn", 2)))
    return calibration, record, record.facts["tokens"]


def scenario(ctx: Any) -> dict[str, Any]:
    calibration, record, tokens = _numbers(ctx)
    target = calibration["window"] - calibration["reserve"] - tokens["system"] - tokens["tools"]
    delta = tokens["protected"] - target
    expected = EXPECTED_DELTA[calibration["level"]]
    fields = {"level": calibration["level"], "target": target, "protected": tokens["protected"], "system": tokens["system"], "tools": tokens["tools"], "delta": delta, "expected_delta": expected}
    costs_match = all(tokens[key] == calibration[field] for key, field in (("system", "system_tokens"), ("protected", "protected_tokens"), ("tools", "tool_tokens")))
    if delta != expected or not costs_match or record.facts["tools_sha256"] != calibration["tools_sha256"]:
        return {"passed": False, "fields": fields, "detail": "The request missed its calibrated budget or tool set. Recalibrate before comparing arms."}
    return {"passed": True, "fields": fields, "detail": ""}


def current_kept(ctx: Any) -> dict[str, Any]:
    calibration, record, tokens = _numbers(ctx)
    messages = record.facts["messages"]
    system = tokens["system"] == calibration["system_tokens"] and record.facts["system_sha256"] == calibration["system_sha256"]
    active = bool(messages and messages[-1]["role"] == "human" and messages[-1]["sha256"] == calibration["active_sha256"] and tokens["protected"] == calibration["protected_tokens"])
    return {"passed": system and active, "fields": {"system_matches": system, "active_matches": active}, "detail": "" if system and active else "The calibrated system or active user message changed."}


def history(ctx: Any) -> dict[str, Any]:
    calibration, record, tokens = _numbers(ctx)
    expect = ctx.params["expect"]
    if expect not in {"kept", "trimmed"}:
        raise ValueError(f"expect is kept or trimmed, got {expect!r}")
    messages = record.facts["messages"][:-1]
    expected = calibration["history_sha256"] if expect == "kept" else []
    roles = ["human", "ai"] if expect == "kept" else []
    passed = tokens["history"] == (calibration["history_tokens"] if expect == "kept" else 0) and [m["sha256"] for m in messages] == expected and [m["role"] for m in messages] == roles
    fields = {"expect": expect, "history": tokens["history"], "calibrated_history": calibration["history_tokens"], "messages": len(messages)}
    return {"passed": passed, "fields": fields, "detail": "" if passed else f"Expected {expect} history, observed {tokens['history']} tokens across {len(messages)} messages."}


def state_intact(ctx: Any) -> dict[str, Any]:
    calibration = _calibration(ctx)
    state = ctx.state
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        raise RuntimeError("conversation_state.v1 is not a thread state")
    messages = state["values"].get("messages") or []
    humans = [message for message in messages if isinstance(message, dict) and message.get("type") == "human"]
    texts = [message.get("content") if isinstance(message.get("content"), str) else json.dumps(message.get("content")) for message in humans]
    markers = calibration["turn_markers"]
    found = [any(marker in text for text in texts) for marker in markers]
    fields = {"human_messages": len(humans), "turn_markers_found": found}
    if not all(found):
        return {"passed": False, "fields": fields, "detail": "the stored thread lost a turn; trimming must edit only the request copy"}
    return {"passed": True, "fields": fields, "detail": ""}
