"""Pure derivation: persisted event shapes in, verdict and anomalies out."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from deerflow_extension_api import CompletedRunEvent, CompletedRunSnapshot

from deerflow_extension_run_postmortem.postmortem import build_postmortem, render_markdown, to_dict


def event(seq: int, event_type: str, category: str, content) -> CompletedRunEvent:
    return CompletedRunEvent(event_id=f"e{seq}", seq=seq, event_type=event_type, category=category, content_json=json.dumps(content), content_bytes=0, content_sha256="")


def snapshot(**overrides) -> CompletedRunSnapshot:
    base = {
        "snapshot_ref": "snap",
        "evidence_revision": "rev",
        "thread_id": "t1",
        "run_id": "r1",
        "owner_id": "alice",
        "agent_id": "lead_agent",
        "origin": "interactive",
        "status": "success",
        "seal_state": "sealed",
        "event_count": 0,
        "coverage_limits": ("No complete background subagent coverage.",),
    }
    base.update(overrides)
    return CompletedRunSnapshot(**base)


def test_success_run_reports_no_anomalies():
    postmortem = build_postmortem(
        snapshot(event_count=3),
        [
            event(1, "run.start", "trace", {"status": "running"}),
            event(2, "llm.human.input", "message", {"content": "write the report"}),
            event(3, "run.end", "outputs", {"status": "success"}),
        ],
    )

    assert postmortem.verdict == "Run completed successfully."
    assert postmortem.anomalies == ()
    assert postmortem.message_counts["user"] == 1
    assert postmortem.owner_id == "alice"
    assert postmortem.timeline[1].summary == "user: write the report"
    assert to_dict(postmortem)["verdict"] == "Run completed successfully."


def test_error_run_surfaces_every_failure_signal():
    events = [
        event(1, "run.start", "trace", {}),
        event(2, "llm.ai.response", "message", {"content": "", "tool_calls": [{"name": "present_files"}]}),
        event(3, "llm.tool.result", "message", {"name": "present_files", "content": "Error: only outputs can be presented"}),
        event(4, "middleware:guardrail", "middleware", {"message": "loop warning"}),
        event(5, "run.delivery", "outputs", {"satisfied": False, "presented": 0, "produced_paths": ["/mnt/user-data/outputs/report.md"]}),
        event(6, "run.error", "error", {"message": "Artifact delivery incomplete: no produced output artifact was presented"}),
    ]
    postmortem = build_postmortem(
        snapshot(status="error", stop_reason="recursion_capped", seal_state="partial", seal_error="journal flush interrupted", event_count=8),
        events,
    )

    codes = {anomaly.code for anomaly in postmortem.anomalies}
    assert {
        "evidence_partial",
        "run_failed",
        "run_or_model_errors",
        "guardrail_triggered",
        "delivery_incomplete",
        "tool_failures",
        "stopped_early",
        "evidence_incomplete",
    } <= codes
    assert postmortem.timeline[1].summary == "assistant → present_files"
    assert postmortem.tool_failures == 1
    assert postmortem.delivery.satisfied is False
    assert postmortem.delivery.produced == 1
    assert postmortem.verdict == "Run ended with status error."


def test_subagent_and_workspace_summaries_are_readable():
    events = [
        event(1, "subagent.start", "subagent", {"name": "researcher"}),
        event(2, "workspace_changes", "outputs", {"files": [{"path": "a.md"}, {"path": "b.md"}]}),
        event(3, "context:memory", "context", "remembered preference"),
    ]
    postmortem = build_postmortem(snapshot(event_count=3), events)

    assert postmortem.timeline[0].summary == "subagent start: researcher"
    assert postmortem.timeline[1].summary == "workspace: 2 file(s) changed"
    assert postmortem.timeline[2].summary == "memory context: remembered preference"
    assert {anomaly.code for anomaly in postmortem.anomalies} == {"subagent_unfinished"}


def test_payloads_are_bounded_and_truncation_is_reported():
    long_text = "x" * 5000
    postmortem = build_postmortem(snapshot(event_count=1), [event(1, "llm.ai.response", "message", {"content": long_text})])

    assert len(postmortem.timeline[0].summary) <= 240
    assert postmortem.timeline[0].summary.endswith("…")


def test_markdown_escapes_table_cells_and_lists_the_caveats():
    events = [event(1, "llm.human.input", "message", {"content": "a | b"}), event(2, "run.delivery", "outputs", {"satisfied": False, "presented": 0, "produced_paths": ["x"]})]
    markdown = render_markdown(build_postmortem(snapshot(status="error", event_count=2), events))

    assert markdown.startswith("# Run postmortem — `r1`")
    assert "## Anomalies" in markdown
    assert "delivery_incomplete" in markdown
    assert "a \\| b" in markdown
    assert "No complete background subagent coverage." in markdown


def test_unparsable_event_content_falls_back_to_the_raw_string():
    raw = CompletedRunEvent(event_id="e1", seq=1, event_type="unknown.thing", category="trace", content_json="{not json", content_bytes=8, content_sha256="")
    postmortem = build_postmortem(snapshot(event_count=1), [raw])

    assert postmortem.timeline[0].summary == "{not json"


def test_bounded_read_is_reported_as_the_caller_bound_not_as_damage():
    events = [event(1, "run.start", "trace", {}), event(2, "run.end", "outputs", {"status": "success"})]
    postmortem = build_postmortem(snapshot(event_count=512), events, max_events=2)

    codes = {anomaly.code for anomaly in postmortem.anomalies}
    assert "evidence_bounded" in codes
    assert "evidence_incomplete" not in codes
    assert "evidence_truncated" not in codes
    assert any("bounded by max_events=2" in anomaly.detail for anomaly in postmortem.anomalies)
    assert any("max_events=2" in caveat for caveat in postmortem.caveats)


def test_truncated_payloads_are_reported_on_their_own():
    truncated = CompletedRunEvent(event_id="e1", seq=1, event_type="llm.ai.response", category="message", content_json='{"content": "x"}', content_bytes=1, content_sha256="", truncated=True)
    postmortem = build_postmortem(snapshot(event_count=1), [truncated])

    assert {anomaly.code for anomaly in postmortem.anomalies} == {"evidence_truncated"}


def test_prose_starting_with_error_is_not_a_tool_failure():
    prose = event(1, "llm.tool.result", "message", {"name": "read_file", "content": "Error handling in this tool is documented here."})
    marker = event(2, "llm.tool.result", "message", {"name": "read_file", "content": "Error: file not found"})

    prose_only = build_postmortem(snapshot(event_count=1), [prose])
    marker_only = build_postmortem(snapshot(event_count=1), [marker])

    assert prose_only.tool_failures == 0
    assert marker_only.tool_failures == 1


def test_tool_transitions_keep_error_success_and_unknown_outcomes():
    events = []
    for index, (name, status) in enumerate([("fetch", "error"), ("fetch", "success"), ("parse", None)]):
        seq = 2 * index + 1
        call_id = f"call-{index}"
        events.extend(
            [
                event(seq, "llm.ai.response", "message", {"tool_calls": [{"id": call_id, "name": name}]}),
                event(seq + 1, "llm.tool.result", "message", {"tool_call_id": call_id, "status": status}),
            ]
        )

    report = build_postmortem(snapshot(event_count=len(events)), events)
    assert to_dict(report)["tool_transitions"] == [
        {"from_tool": "fetch", "from_outcome": "error", "to_tool": "fetch", "to_outcome": "success", "count": 1},
        {"from_tool": "fetch", "from_outcome": "success", "to_tool": "parse", "to_outcome": "unknown", "count": 1},
    ]
    assert "fetch (error) → fetch (success)" in render_markdown(report)


@pytest.mark.parametrize(
    "boundary",
    [
        pytest.param(event(3, "llm.human.input", "message", {"content": "new task"}), id="new-user-turn"),
        pytest.param(event(3, "llm.tool.result", "message", {"tool_call_id": "unmatched"}), id="unmatched-result"),
        pytest.param(event(3, "llm.ai.response", "message", {"tool_calls": [{"id": "x", "name": "x"}, {"id": "y", "name": "y"}]}), id="parallel-calls"),
        pytest.param(event(3, "llm.ai.response", "message", {"tool_calls": [{"id": "lost", "name": "lookup"}]}), id="missing-result"),
        pytest.param(event(3, "llm.error", "error", {}), id="model-error"),
        pytest.param(event(3, "run.error", "error", {}), id="run-error"),
        pytest.param(replace(event(3, "workspace_changes", "outputs", {}), truncated=True), id="truncated-payload"),
    ],
)
def test_tool_transitions_break_at_ambiguous_evidence(boundary):
    events = [
        event(1, "llm.ai.response", "message", {"tool_calls": [{"id": "a", "name": "fetch"}]}),
        event(2, "llm.tool.result", "message", {"tool_call_id": "a", "status": "error"}),
        boundary,
        event(4, "llm.ai.response", "message", {"tool_calls": [{"id": "b", "name": "parse"}]}),
        event(5, "llm.tool.result", "message", {"tool_call_id": "b", "status": "success"}),
        event(6, "llm.ai.response", "message", {"tool_calls": [{"id": "c", "name": "validate"}]}),
        event(7, "llm.tool.result", "message", {"tool_call_id": "c", "status": "success"}),
    ]
    report = build_postmortem(snapshot(event_count=len(events)), events)
    assert to_dict(report)["tool_transitions"] == [
        {"from_tool": "parse", "from_outcome": "success", "to_tool": "validate", "to_outcome": "success", "count": 1},
    ]


@pytest.mark.parametrize(
    ("call_id", "result_id"),
    [
        pytest.param("fetch-id", "fetch-id", id="reused-call-id"),
        pytest.param("lookup-id", "wrong-id", id="pending-result-id-mismatch"),
    ],
)
def test_tool_transitions_resume_after_invalid_call_result_pair(call_id, result_id):
    events = [
        event(1, "llm.ai.response", "message", {"tool_calls": [{"id": "fetch-id", "name": "fetch"}]}),
        event(2, "llm.tool.result", "message", {"tool_call_id": "fetch-id", "status": "error"}),
        event(3, "llm.ai.response", "message", {"tool_calls": [{"id": call_id, "name": "lookup"}]}),
        event(4, "llm.tool.result", "message", {"tool_call_id": result_id, "status": "success"}),
        event(5, "llm.ai.response", "message", {"tool_calls": [{"id": "parse-id", "name": "parse"}]}),
        event(6, "llm.tool.result", "message", {"tool_call_id": "parse-id", "status": "success"}),
        event(7, "llm.ai.response", "message", {"tool_calls": [{"id": "validate-id", "name": "validate"}]}),
        event(8, "llm.tool.result", "message", {"tool_call_id": "validate-id", "status": "success"}),
    ]
    report = build_postmortem(snapshot(event_count=len(events)), events)
    assert to_dict(report)["tool_transitions"] == [
        {"from_tool": "parse", "from_outcome": "success", "to_tool": "validate", "to_outcome": "success", "count": 1},
    ]


def tool_turn(seq, name, call_id, *, caller="lead_agent", invalid=None, result_name=None, body="ok"):
    response = event(
        seq,
        "llm.ai.response",
        "message",
        {
            "tool_calls": [{"id": call_id, "name": name}],
            "invalid_tool_calls": invalid or [],
        },
    )
    result = event(
        seq + 1,
        "llm.tool.result",
        "message",
        {
            "tool_call_id": call_id,
            "name": result_name or name,
            "content": body,
            "status": "success",
        },
    )
    return [replace(response, metadata_json=json.dumps({"caller": caller})), result]


@pytest.mark.parametrize("reuse", [False, True])
def test_invalid_call_breaks_mixed_turn_and_reserves_id(reuse):
    events = [
        *tool_turn(1, "fetch", "a"),
        *tool_turn(3, "parse", "b", invalid=[{"id": "invalid", "name": "lookup", "args": "{"}]),
        *tool_turn(5, "validate", "invalid" if reuse else "c"),
        *tool_turn(7, "save", "d"),
    ]
    edges = build_postmortem(snapshot(event_count=len(events)), events).tool_transitions
    assert [(e.from_tool, e.to_tool) for e in edges] == ([] if reuse else [("validate", "save")])


def test_other_callers_leave_pending_lead_call_intact():
    fetch, result = tool_turn(1, "fetch", "a")
    middleware = event(4, "llm.ai.response", "message", {"tool_calls": []})
    events = [fetch, *tool_turn(2, "lookup", "child", caller="subagent:research"), replace(middleware, metadata_json='{"caller":"middleware:summarization"}'), replace(result, seq=5), *tool_turn(6, "save", "c")]
    edges = build_postmortem(snapshot(event_count=len(events)), events).tool_transitions
    assert [(e.from_tool, e.to_tool) for e in edges] == [("fetch", "save")]


def test_conflicting_result_name_breaks_sequence():
    events = [*tool_turn(1, "fetch", "a"), *tool_turn(3, "parse", "b", result_name="delete"), *tool_turn(5, "validate", "c"), *tool_turn(7, "save", "d")]
    edges = build_postmortem(snapshot(event_count=len(events)), events).tool_transitions
    assert [(e.from_tool, e.to_tool) for e in edges] == [("validate", "save")]


def test_json_preserves_full_tool_names_and_structured_success():
    prefix = "x" * 128
    events = [*tool_turn(1, "read", "a", body="Error: quoted log line"), *tool_turn(3, prefix + "A", "b"), *tool_turn(5, "read", "c"), *tool_turn(7, prefix + "B", "d")]
    report = to_dict(build_postmortem(snapshot(event_count=len(events)), events))
    assert report["tool_failures"] == 0
    assert [(e["to_tool"], e["from_outcome"], e["count"]) for e in report["tool_transitions"] if e["from_tool"] == "read"] == [(prefix + "A", "success", 1), (prefix + "B", "success", 1)]


@pytest.mark.parametrize(
    ("status", "body", "is_error", "expected"),
    [
        ("Success", "ok", False, "success"),
        ("SUCCESS", "Error: quoted log", False, "success"),
        ("SUCCESS", "ok", True, "error"),
    ],
)
def test_result_status_agrees_with_failure_count(status, body, is_error, expected):
    call, _ = tool_turn(1, "fetch", "a")
    result = event(2, "llm.tool.result", "message", {"tool_call_id": "a", "content": body, "status": status, "is_error": is_error})
    report = build_postmortem(snapshot(event_count=4), [call, result, *tool_turn(3, "save", "b")])
    assert report.tool_failures == int(expected == "error")
    assert [edge.from_outcome for edge in report.tool_transitions] == [expected]


@pytest.mark.parametrize("alias", ["fetch", "delete"])
def test_result_tool_alias_matches_or_breaks_sequence(alias):
    call, _ = tool_turn(1, "fetch", "a")
    result = event(2, "llm.tool.result", "message", {"tool_call_id": "a", "tool": alias, "status": "success"})
    events = [call, result, *tool_turn(3, "validate", "b"), *tool_turn(5, "save", "c")]
    edges = build_postmortem(snapshot(event_count=len(events)), events).tool_transitions
    expected = [("fetch", "validate")] if alias == "fetch" else []
    assert [(edge.from_tool, edge.to_tool) for edge in edges] == [*expected, ("validate", "save")]
