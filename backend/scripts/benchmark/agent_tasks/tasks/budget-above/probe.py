"""Probes for the context-budget tasks (PR 9191).

Each task fixes one budget level against a calibration frozen in
``hidden/calibration.json``: the token split (system, protected, history) of
the first model request of the second turn, counted the way the context guard
counts it, the window and the output reserve the task's model entry declares,
and the level. The probes read the ``model_requests.v1`` record of that request
as the MODEL_PHYSICAL observer saw it, after the guard, and the stored thread
state.

- ``scenario``: the request really sat at the level. The guard's message
  budget is ``window - reserve - system``; the protected tail must exceed it by
  one (below), equal it (exact) or fall one short (above). A run that missed
  the level fails here in both arms, and its other checks are not evidence.
- ``current_kept``: the system text and the active turn reached the model.
- ``history``: older history was kept (``expect: kept``) or dropped from the
  request (``expect: trimmed``).
- ``state_intact``: the stored thread still holds both turns; trimming edits the
  request copy only.

A missing observation raises, so the check is an evaluation error and never a
failure of the arm.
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
    target = calibration["window"] - calibration["reserve"] - tokens["system"]
    delta = tokens["protected"] - target
    expected = EXPECTED_DELTA[calibration["level"]]
    fields = {"level": calibration["level"], "target": target, "protected": tokens["protected"], "system": tokens["system"], "delta": delta, "expected_delta": expected, "attempts": record.call.attempt}
    if delta != expected:
        return {"passed": False, "fields": fields, "detail": f"the request sat {delta:+d} from the guard's budget; level {calibration['level']} needs {expected:+d}. The scenario was not established; recalibrate."}
    return {"passed": True, "fields": fields, "detail": ""}


def current_kept(ctx: Any) -> dict[str, Any]:
    calibration, record, tokens = _numbers(ctx)
    messages = record.facts["messages"]
    last_role = messages[-1]["role"] if messages else None
    fields = {"system": tokens["system"], "protected": tokens["protected"], "last_role": last_role, "system_digest": record.facts.get("system_sha256") is not None}
    problems = []
    if tokens["system"] != calibration["system_tokens"] or record.facts.get("system_sha256") is None:
        problems.append(f"system tokens {tokens['system']}, calibrated {calibration['system_tokens']}")
    if tokens["protected"] != calibration["protected_tokens"]:
        problems.append(f"protected tokens {tokens['protected']}, calibrated {calibration['protected_tokens']}")
    if last_role != "human":
        problems.append(f"the request ends with {last_role!r}, not the active user turn")
    return {"passed": not problems, "fields": fields, "detail": "; ".join(problems)}


def history(ctx: Any) -> dict[str, Any]:
    calibration, record, tokens = _numbers(ctx)
    expect = ctx.params["expect"]
    fields = {"expect": expect, "history": tokens["history"], "calibrated_history": calibration["history_tokens"], "messages": len(record.facts["messages"])}
    if expect == "kept":
        passed = tokens["history"] == calibration["history_tokens"]
        detail = "" if passed else f"older history went from {calibration['history_tokens']} to {tokens['history']} tokens; this level must keep it"
    elif expect == "trimmed":
        passed = tokens["history"] == 0
        detail = "" if passed else f"{tokens['history']} tokens of older history reached the model; this level must drop it"
    else:
        raise ValueError(f"expect is kept or trimmed, got {expect!r}")
    return {"passed": passed, "fields": fields, "detail": detail}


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


def calibration_observed(ctx: Any) -> dict[str, Any]:
    """The calibration task's only check: the second turn's first request was observed untrimmed.

    Its fields are the calibration: the token split a calibration tool turns
    into ``hidden/calibration.json`` of the three level tasks.
    """
    record = _first_request_of_turn(ctx, 2)
    tokens = record.facts["tokens"]
    fields = {"system_tokens": tokens["system"], "protected_tokens": tokens["protected"], "history_tokens": tokens["history"], "total_tokens": tokens["total"], "messages": len(record.facts["messages"])}
    passed = tokens["history"] > 1 and tokens["protected"] > 0
    return {"passed": passed, "fields": fields, "detail": "" if passed else "the calibration request has no older history above one token; the scenario cannot be built"}
