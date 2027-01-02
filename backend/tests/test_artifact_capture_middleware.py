import json
from types import SimpleNamespace

import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.config import var_child_runnable_config

from deerflow.agents.middlewares.artifact_capture_middleware import ArtifactCaptureMiddleware
from deerflow.agents.thread_state import merge_artifacts, merge_tool_artifacts
from deerflow.config.tool_artifact_config import ToolArtifactConfig
from deerflow.tools.artifact_registry import generate_handle
from deerflow.tools.builtins.list_tool_artifacts_tool import make_list_tool_artifacts_tool


def merge_and_apply(existing: list | None, update: list | None) -> list:
    """Apply an emitted update the way the LangGraph reducer would."""
    return merge_tool_artifacts(existing or [], update or [])


def apply_update(state, update):
    if update:
        state["tool_artifacts"] = merge_tool_artifacts(state.get("tool_artifacts"), update.get("tool_artifacts"))
        state["tool_artifact_processed"] = merge_artifacts(state.get("tool_artifact_processed"), update.get("tool_artifact_processed"))


def _runtime(thread_id: str = "thread_1"):
    return SimpleNamespace(context={"thread_id": thread_id})


def _tool_message(content: str, tool_call_id: str = "call_1", *, artifact: dict | None = None) -> ToolMessage:
    return ToolMessage(content=content, tool_call_id=tool_call_id, artifact=artifact)


class TestCapture:
    def test_list_results_are_processed_without_recapture_or_eviction(self):
        middleware = ArtifactCaptureMiddleware()
        state = {"messages": []}
        refs = [f"/mnt/user-data/outputs/report-{i}.pdf" for i in range(100)]
        state["messages"].append(_tool_message("\n".join(refs), "seed"))
        apply_update(state, middleware.before_model(state, _runtime()))
        original = list(state["tool_artifacts"])
        assert len(original) == 100
        tool = make_list_tool_artifacts_tool()
        cursor = None
        for i in range(5):
            call = {"name": tool.name, "type": "tool_call", "id": f"list-{i}", "args": {"cursor": cursor}}
            runtime = ToolRuntime(state=state, context={}, config={}, stream_writer=lambda _: None, tool_call_id=call["id"], store=None)
            message = tool.invoke({**call, "args": {**call["args"], "runtime": runtime}})
            cursor = json.loads(message.content)["next_cursor"]
            # Exercise the guard with capture-eligible content after a result transform.
            transformed = message.model_copy(update={"content": "/mnt/user-data/outputs/spurious.pdf"})
            state["messages"].extend((AIMessage(content="", tool_calls=[call]), transformed))
            update = middleware.before_model(state, _runtime())
            assert "tool_artifacts" not in update
            assert sum(key.startswith("result:") for key in update["tool_artifact_processed"]) == 1
            apply_update(state, update)
            assert state["tool_artifacts"] == original
            assert middleware.before_model(state, _runtime()) is None

        assert cursor is None
        newest = original[-1]["handle"]
        # The external tool uses the same name and returns an ordinary artifact.
        external = ToolMessage(name=tool.name, tool_call_id="external", content="/mnt/user-data/outputs/external.pdf")
        query = message.model_copy(update={"tool_call_id": "concurrent-list"})
        state["messages"].extend(
            (
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "read_file", "id": "read", "args": {"path": newest}},
                        {"name": tool.name, "id": "external", "args": {}},
                        {"name": tool.name, "id": "concurrent-list", "args": {}},
                    ],
                ),
                external,
                query,
            )
        )
        apply_update(state, middleware.before_model(state, _runtime()))
        assert len(state["tool_artifacts"]) == 100
        assert state["tool_artifacts"][-1]["real_ref"] == "/mnt/user-data/outputs/external.pdf"
        assert state["tool_artifacts"][-2]["consumed_by"] == ["read"]

    def test_captures_structured_artifact(self):
        middleware = ArtifactCaptureMiddleware()
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md", "mime_type": "text/markdown"}},
        )
        out = middleware.before_model({"messages": [msg]}, _runtime())

        assert out is not None
        (entry,) = out["tool_artifacts"]
        assert entry["artifact_type"] == "file"
        assert entry["real_ref"] == "/mnt/user-data/outputs/report.md"
        assert entry["handle"].startswith("art_")

    def test_handle_deterministic_per_tool_call(self):
        """Handles depend only on (thread_id, tool_call_id, ordinal), not extraction timing."""
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        first = ArtifactCaptureMiddleware().before_model({"messages": [msg]}, _runtime("thread_1"))
        second = ArtifactCaptureMiddleware().before_model({"messages": [msg]}, _runtime("thread_1"))
        assert first["tool_artifacts"][0]["handle"] == second["tool_artifacts"][0]["handle"]

    def test_structured_fallback_stored_as_real_ref(self):
        middleware = ArtifactCaptureMiddleware()
        structured = {"custom_payload": {"deep": {"value": "x" * 600}}}
        msg = _tool_message("done", tool_call_id="call_fb", artifact={"structured_content": structured})
        out = middleware.before_model({"messages": [msg]}, _runtime())

        assert out is not None
        (entry,) = out["tool_artifacts"]
        assert entry["artifact_type"] == "data"
        import json as _json

        assert entry["real_ref"] == _json.dumps(structured, ensure_ascii=False)

    def test_does_not_capture_twice(self):
        middleware = ArtifactCaptureMiddleware()
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        state = {"messages": [msg], "tool_artifacts": []}
        first = middleware.before_model(state, _runtime())
        apply_update(state, first)
        second = middleware.before_model(state, _runtime())

        assert second is None

    def test_disabled_config_skips_capture(self):
        middleware = ArtifactCaptureMiddleware(config=ToolArtifactConfig(enabled=False))
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        assert middleware.before_model({"messages": [msg]}, _runtime()) is None

    def test_tracks_consumption_of_handle_in_tool_args(self):
        middleware = ArtifactCaptureMiddleware()
        handle = generate_handle("thread_1", "call_1", 0)
        entry = {
            "handle": handle,
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "mime_type": None,
            "consumed_by": [],
        }
        state = {
            "tool_artifacts": [entry],
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "read_file", "args": {"path": f"{handle}"}, "id": "call_2", "type": "tool_call"}],
                )
            ],
        }

        out = middleware.before_model(state, _runtime())

        assert out is not None
        assert out["tool_artifacts"][0]["consumed_by"] == ["call_2"]

    def test_no_update_when_no_handle_referenced(self):
        middleware = ArtifactCaptureMiddleware()
        entry = {
            "handle": generate_handle("thread_1", "call_1", 0),
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "mime_type": None,
            "consumed_by": [],
        }
        state = {
            "tool_artifacts": [entry],
            "messages": [HumanMessage(content="hello")],
        }

        assert middleware.before_model(state, _runtime()) is None

    def test_capture_slides_window_at_configured_cap(self):
        """At the configured cap, fresh captures evict the oldest entries instead of being dropped."""
        middleware = ArtifactCaptureMiddleware(config=ToolArtifactConfig(max_entries=20))
        existing = [
            {
                "handle": generate_handle("thread_1", f"call_old_{i}", 0),
                "artifact_type": "file",
                "real_ref": f"/mnt/user-data/outputs/old_{i}.md",
                "display_name": f"old_{i}.md",
                "tool_name": "write_file",
                "consumed_by": [],
            }
            for i in range(20)
        ]
        messages = [
            ToolMessage(
                content="wrote file",
                tool_call_id=f"call_new_{i}",
                artifact={"structured_content": {"file": f"/mnt/user-data/outputs/new_{i}.md"}},
            )
            for i in range(2)
        ]

        out = middleware.before_model({"messages": messages, "tool_artifacts": existing}, _runtime())

        assert out is not None
        update = out["tool_artifacts"]
        assert update[-1].get("op") == "trim_to" and update[-1]["keep"] == 20, "trim directive must ride along"
        fresh_handles = {entry["handle"] for entry in update[:2]}
        assert fresh_handles == {generate_handle("thread_1", f"call_new_{i}", 0) for i in range(2)}

        from deerflow.agents.thread_state import merge_tool_artifacts

        merged = merge_tool_artifacts(existing, update)
        assert len(merged) == 20
        merged_handles = {entry["handle"] for entry in merged}
        assert all(handle in merged_handles for handle in fresh_handles), "fresh artifacts must be registered"
        assert generate_handle("thread_1", "call_old_0", 0) not in merged_handles, "oldest must be evicted"
        assert generate_handle("thread_1", "call_old_19", 0) in merged_handles, "recent entries must survive"

    def test_disabled_flag_disables_whole_middleware_including_consumption(self):
        middleware = ArtifactCaptureMiddleware(config=ToolArtifactConfig(enabled=False))
        entry = {
            "handle": generate_handle("thread_1", "call_1", 0),
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "consumed_by": [],
        }
        state = {
            "tool_artifacts": [entry],
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "read_file", "args": {"path": entry["handle"]}, "id": "call_2", "type": "tool_call"}],
                )
            ],
        }

        assert middleware.before_model(state, _runtime()) is None

    def test_consumption_scan_memoized_across_rounds(self, monkeypatch):
        """Historical AIMessage args must not be regex-rescanned once settled."""
        middleware = ArtifactCaptureMiddleware()
        entry = {
            "handle": generate_handle("thread_1", "call_1", 0),
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "consumed_by": [],
        }
        ai_message = AIMessage(
            content="",
            tool_calls=[{"name": "read_file", "args": {"path": entry["handle"]}, "id": "call_2", "type": "tool_call"}],
        )

        scan_calls: list[str] = []
        original = ArtifactCaptureMiddleware._find_handles

        def counting_find_handles(self, value):
            scan_calls.append("scan")
            return original(self, value)

        monkeypatch.setattr(ArtifactCaptureMiddleware, "_find_handles", counting_find_handles)

        first = middleware.before_model({"messages": [ai_message], "tool_artifacts": [entry]}, _runtime())
        assert first is not None and first["tool_artifacts"][0]["consumed_by"] == ["call_2"]
        scans_after_first = len(scan_calls)

        settled_state = {"messages": [ai_message]}
        apply_update(settled_state, first)
        second = middleware.before_model(settled_state, _runtime())

        assert second is None or "tool_artifacts" not in (second or {})
        assert len(scan_calls) == scans_after_first, "settled tool calls must be skipped without rescanning"

    def test_capture_skips_already_seen_and_empty_results(self, monkeypatch):
        """Steady-state cost must drop to the new message tail, not full history."""
        from deerflow.agents.middlewares import artifact_capture_middleware

        calls: list[str] = []
        real_extract = artifact_capture_middleware.extract_artifacts_from_result

        def spy(result, **kwargs):
            calls.append(result.tool_call_id)
            return real_extract(result, **kwargs)

        monkeypatch.setattr(artifact_capture_middleware, "extract_artifacts_from_result", spy)

        middleware = ArtifactCaptureMiddleware()
        captured_msg = _tool_message(
            "wrote file",
            tool_call_id="call_cap",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        empty_msg = _tool_message("no refs here at all", tool_call_id="call_empty")

        first = middleware.before_model({"messages": [captured_msg, empty_msg]}, _runtime())
        assert first is not None
        assert len(calls) == 2

        calls.clear()
        state = {"messages": [captured_msg, empty_msg]}
        apply_update(state, first)
        second = middleware.before_model(state, _runtime())

        assert second is None or "tool_artifacts" not in (second or {})
        assert calls == [], "already-captured and known-empty results must be skipped without extraction"

    def test_evicted_results_are_not_resurrected(self, monkeypatch):
        """A sliding-window eviction must be final: no per-round re-registration churn."""
        from deerflow.agents.middlewares import artifact_capture_middleware

        calls: list[str] = []
        real_extract = artifact_capture_middleware.extract_artifacts_from_result

        def spy(result, **kwargs):
            calls.append(result.tool_call_id)
            return real_extract(result, **kwargs)

        monkeypatch.setattr(artifact_capture_middleware, "extract_artifacts_from_result", spy)

        middleware = ArtifactCaptureMiddleware(config=ToolArtifactConfig(max_entries=10))
        old_msgs = [_tool_message("wrote file", tool_call_id=f"call_old_{i}", artifact={"structured_content": {"file": f"/x/old_{i}.md"}}) for i in range(10)]
        state = {"messages": list(old_msgs)}
        rt = _runtime("t")

        # Saturate the registry.
        out = middleware.before_model(state, rt)
        apply_update(state, out)

        # A fresh capture arrives; the oldest entry is evicted but its message remains in context.
        fresh_msg = _tool_message("wrote file", tool_call_id="call_fresh", artifact={"structured_content": {"file": "/x/fresh.md"}})
        state["messages"] = [*old_msgs, fresh_msg]
        calls.clear()
        out = middleware.before_model(state, rt)
        apply_update(state, out)

        # Steady state: rounds over the same context must be quiescent.
        for _ in range(3):
            calls.clear()
            steady = middleware.before_model(state, rt)
            assert steady is None or "tool_artifacts" not in (steady or {}), "evicted entries must not resurrect"
            assert calls == [], f"no re-extraction expected in steady state, got {calls}"

        handles_now = {entry["handle"] for entry in state["tool_artifacts"]}
        assert len(handles_now) == 10
        assert generate_handle("t", "call_fresh", 0) in handles_now

    def test_consumption_resolves_handle_captured_in_same_round(self):
        """An AIMessage may reference a handle whose entry is captured in this very before_model."""
        middleware = ArtifactCaptureMiddleware()
        handle = generate_handle("t", "call_make", 0)
        msgs = [
            ToolMessage(content="made", tool_call_id="call_make", artifact={"structured_content": {"file": "/x/report.md"}}),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": handle}, "id": "call_read", "type": "tool_call"}]),
        ]
        state = {"messages": msgs}

        out = middleware.before_model(state, _runtime("t"))

        assert out is not None
        by_handle = {entry["handle"]: entry for entry in out["tool_artifacts"] if "handle" in entry}
        assert handle in by_handle, "capture must fire"
        assert by_handle[handle]["consumed_by"] == ["call_read"], "same-round consumption must resolve"

    def test_quiet_memo_retries_when_handle_unresolved(self):
        """A scan that misses the registry must not permanently settle the tool call."""
        middleware = ArtifactCaptureMiddleware()
        handle = generate_handle("t", "call_late", 0)
        ai_message = AIMessage(
            content="",
            tool_calls=[{"name": "read_file", "args": {"path": handle}, "id": "call_read", "type": "tool_call"}],
        )

        def make_entry(h: str, name: str) -> dict:
            return {"handle": h, "artifact_type": "file", "real_ref": f"/x/{name}", "display_name": name, "tool_name": "write_file", "consumed_by": []}

        unrelated = make_entry(generate_handle("t", "call_other", 0), "other.md")
        late = make_entry(handle, "late.md")

        # Round 1: scan runs (registry non-empty), handle unresolved -> no update,
        # and crucially the call must NOT be settled as quiet.
        first = middleware.before_model({"messages": [ai_message], "tool_artifacts": [unrelated]}, _runtime("t"))
        assert first is None or "tool_artifacts" not in (first or {})

        # Round 2: the entry exists now -> consumption must be recorded.
        second = middleware.before_model({"messages": [ai_message], "tool_artifacts": [unrelated, late]}, _runtime("t"))
        assert second is not None
        assert second["tool_artifacts"][0]["consumed_by"] == ["call_read"], "unresolved scan must retry, not settle"

        # Round 3: settled -> quiescent.
        third_state = {"messages": [ai_message], "tool_artifacts": [unrelated, late]}
        apply_update(third_state, second)
        third = middleware.before_model(third_state, _runtime("t"))
        assert third is None or "tool_artifacts" not in (third or {})

    def test_ignores_stored_rows_without_a_usable_handle(self):
        """A checkpoint row the reducer tolerates must not abort every later model call."""
        middleware = ArtifactCaptureMiddleware()
        handle = generate_handle("thread_1", "call_1", 0)
        entry = {
            "handle": handle,
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "mime_type": None,
            "consumed_by": [],
        }
        state = {
            "tool_artifacts": [
                {"display_name": "legacy.md"},
                {"handle": None},
                {"handle": 7},
                {"handle": ""},
                {"handle": [handle]},
                {"handle": {"legacy": handle}},
                entry,
            ],
            "messages": [
                AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": handle}, "id": "call_2", "type": "tool_call"}]),
            ],
        }

        out = middleware.before_model(state, _runtime())

        assert out is not None
        assert out["tool_artifacts"] == [{**entry, "consumed_by": ["call_2"]}]

    def test_treats_a_non_list_consumed_by_as_empty(self):
        """Only a list can be extended; a caller-written string must not become a char list."""
        middleware = ArtifactCaptureMiddleware()
        handle = generate_handle("thread_1", "call_1", 0)
        entry = {
            "handle": handle,
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/report.md",
            "display_name": "report.md",
            "tool_name": "write_file",
            "mime_type": None,
            "consumed_by": "stale-value",
        }
        state = {
            "tool_artifacts": [entry],
            "messages": [
                AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": handle}, "id": "call_2", "type": "tool_call"}]),
            ],
        }

        out = middleware.before_model(state, _runtime())

        assert out is not None
        assert out["tool_artifacts"][0]["consumed_by"] == ["call_2"]

    def test_capture_and_consumption_updates_concatenate(self):
        """Both a fresh capture and a consumption update in one before_model call must survive.

        Regression: dict-merging the two updates clobbered the shared
        ``tool_artifacts`` key, permanently losing the new capture whenever the
        next model response was terminal.
        """
        middleware = ArtifactCaptureMiddleware()
        existing_handle = generate_handle("thread_1", "call_old", 0)
        existing = {
            "handle": existing_handle,
            "artifact_type": "file",
            "real_ref": "/mnt/user-data/outputs/old.md",
            "display_name": "old.md",
            "tool_name": "write_file",
            "mime_type": None,
            "consumed_by": [],
        }
        state = {
            "tool_artifacts": [existing],
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "read_file", "args": {"path": existing_handle}, "id": "call_new", "type": "tool_call"}],
                ),
                ToolMessage(
                    content="wrote file",
                    tool_call_id="call_fresh",
                    artifact={"structured_content": {"file": "/mnt/user-data/outputs/fresh.md"}},
                ),
            ],
        }

        out = middleware.before_model(state, _runtime())

        assert out is not None
        handles = {entry["handle"] for entry in out["tool_artifacts"]}
        assert generate_handle("thread_1", "call_fresh", 0) in handles, "fresh capture was dropped"
        consumed = next(entry for entry in out["tool_artifacts"] if entry["handle"] == existing_handle)
        assert consumed["consumed_by"] == ["call_new"], "consumption update was dropped"


class TestConfigurableThreadIdFallback:
    """The SDK path supplies the thread id through ``config.configurable``.

    ``ThreadDataMiddleware`` already accepts either carrier; the artifact
    middleware only read runtime context, so a successful tool whose result
    carried a valid path produced no ``tool_artifacts`` entry and the model
    never saw the reference.
    """

    @staticmethod
    def _in_run(config: dict, runtime, middleware: ArtifactCaptureMiddleware, msg: ToolMessage) -> dict | None:
        token = var_child_runnable_config.set(config)
        try:
            return middleware.before_model({"messages": [msg]}, runtime)
        finally:
            var_child_runnable_config.reset(token)

    def test_captures_when_thread_id_comes_from_config(self):
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/tmp/deerflow-order/notebooks.csv"}},
        )
        out = self._in_run(
            {"configurable": {"thread_id": "notebook-order"}},
            SimpleNamespace(context=None),
            ArtifactCaptureMiddleware(),
            msg,
        )

        assert out is not None, "capture was skipped without a runtime-context thread id"
        (entry,) = out["tool_artifacts"]
        assert entry["real_ref"] == "/tmp/deerflow-order/notebooks.csv"
        assert entry["handle"] == generate_handle("notebook-order", "call_1", 0)

    def test_runtime_context_still_wins_over_config(self):
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        out = self._in_run(
            {"configurable": {"thread_id": "from-config"}},
            _runtime("from-context"),
            ArtifactCaptureMiddleware(),
            msg,
        )

        assert out is not None
        assert out["tool_artifacts"][0]["handle"] == generate_handle("from-context", "call_1", 0)

    def test_no_thread_id_anywhere_still_skips_capture(self):
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        out = self._in_run(
            {"configurable": {}},
            SimpleNamespace(context=None),
            ArtifactCaptureMiddleware(),
            msg,
        )

        assert out is None or "tool_artifacts" not in (out or {})

    def test_absent_runnable_context_does_not_raise(self):
        """``get_config()`` raises outside a runnable context; the hook must still work.

        The runtime supplies no thread id, so ``_thread_id`` falls through to
        ``get_config()`` with no ``var_child_runnable_config`` bound — the path a
        standalone caller hits. The earlier version passed ``_runtime("thread_1")``,
        which resolves from runtime context and never reaches ``get_config()``, so
        the ``except RuntimeError`` branch was untested.
        """
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        # no var_child_runnable_config bound: get_config() raises RuntimeError
        out = ArtifactCaptureMiddleware().before_model({"messages": [msg]}, SimpleNamespace(context=None))

        assert out is None or "tool_artifacts" not in (out or {})

    def test_runtime_context_id_still_captures_without_runnable_config(self):
        """The runtime-context path must keep working when no Runnable config is bound."""
        msg = _tool_message(
            "wrote file",
            artifact={"structured_content": {"file": "/mnt/user-data/outputs/report.md"}},
        )
        out = ArtifactCaptureMiddleware().before_model({"messages": [msg]}, _runtime("thread_1"))

        assert out is not None
        assert out["tool_artifacts"][0]["handle"] == generate_handle("thread_1", "call_1", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("unhashable_status", [[], {"state": "error"}])
async def test_capture_hooks_tolerate_unhashable_persisted_meta_status(unhashable_status):
    from deerflow.agents.middlewares.tool_result_meta import normalize_tool_message

    msg = ToolMessage(
        content="Saved /mnt/user-data/outputs/recovered.md",
        tool_call_id="call_unhashable",
        name="write_file",
        additional_kwargs={"deerflow_tool_meta": {"status": unhashable_status}},
    )
    persisted = ToolMessage.model_validate_json(normalize_tool_message(msg).model_dump_json())
    middleware = ArtifactCaptureMiddleware()

    sync_out = middleware.before_model({"messages": [persisted]}, _runtime("thread_1"))
    async_out = await middleware.abefore_model({"messages": [persisted]}, _runtime("thread_1"))

    assert sync_out is not None and sync_out["tool_artifact_processed"]
    assert async_out is not None and async_out["tool_artifact_processed"] == sync_out["tool_artifact_processed"]
    assert [(e["handle"], e["real_ref"]) for e in sync_out["tool_artifacts"]] == [(generate_handle("thread_1", "call_unhashable", 0, occurrence_id=persisted.id), "/mnt/user-data/outputs/recovered.md")]
    assert [(e["handle"], e["real_ref"]) for e in async_out["tool_artifacts"]] == [(e["handle"], e["real_ref"]) for e in sync_out["tool_artifacts"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipt_call_id", "receipt_tool_name", "expect_captured"),
    [
        ("call_other", "make_file", True),
        ("call_make_1", "other_tool", True),
        ("call_make_1", "make_file", False),
    ],
    ids=["call-id-mismatch-retained", "tool-name-mismatch-retained", "matching-error-receipt-skipped"],
)
async def test_capture_hooks_verify_error_receipt_ownership(receipt_call_id, receipt_tool_name, expect_captured):
    msg = ToolMessage(
        content="Saved /mnt/user-data/outputs/report.pdf",
        tool_call_id="call_make_1",
        name="make_file",
        additional_kwargs={
            "deerflow_tool_receipt": {
                "tool_call_id": receipt_call_id,
                "tool_name": receipt_tool_name,
                "status": "error",
                "args_sha256": "0" * 16,
                "output_sha256": "1" * 16,
                "output_bytes": 39,
                "created_at": "2026-12-30T00:00:00+00:00",
            }
        },
    )
    persisted = ToolMessage.model_validate_json(msg.model_dump_json())
    middleware = ArtifactCaptureMiddleware()

    sync_out = middleware.before_model({"messages": [persisted]}, _runtime("thread_1"))
    async_out = await middleware.abefore_model({"messages": [persisted]}, _runtime("thread_1"))

    assert sync_out is not None and sync_out["tool_artifact_processed"]
    assert async_out is not None and async_out["tool_artifact_processed"] == sync_out["tool_artifact_processed"]
    if expect_captured:
        expected = [(generate_handle("thread_1", "call_make_1", 0, occurrence_id=persisted.id), "/mnt/user-data/outputs/report.pdf")]
        assert [(e["handle"], e["real_ref"]) for e in sync_out["tool_artifacts"]] == expected
        assert [(e["handle"], e["real_ref"]) for e in async_out["tool_artifacts"]] == expected
    else:
        assert "tool_artifacts" not in sync_out
        assert "tool_artifacts" not in async_out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(
            ToolMessage(
                content="Task failed. Diagnostic log: /mnt/user-data/outputs/diag.pdf",
                tool_call_id="call_task_legacy",
                name="task",
                additional_kwargs={
                    "deerflow_tool_meta": {"status": "success", "source": "content_analysis"},
                    "subagent_status": "failed",
                },
            ),
            id="legacy-content-analysis-subagent-failed",
        ),
        pytest.param(
            ToolMessage(
                content="HTTP 404 for https://files.example/missing.pdf",
                tool_call_id="call_http_legacy",
                name="web_fetch",
                artifact={"deerflow_http_response": {"status_code": 404}},
                additional_kwargs={
                    "deerflow_tool_meta": {"status": "success", "source": "content_analysis"},
                },
            ),
            id="legacy-content-analysis-http-404",
        ),
    ],
)
async def test_capture_hooks_let_structured_failures_override_legacy_content_analysis(msg):
    persisted = ToolMessage.model_validate_json(msg.model_dump_json())
    middleware = ArtifactCaptureMiddleware()

    sync_out = middleware.before_model({"messages": [persisted]}, _runtime("thread_1"))
    async_out = await middleware.abefore_model({"messages": [persisted]}, _runtime("thread_1"))

    assert sync_out is not None and sync_out["tool_artifact_processed"]
    assert async_out is not None and async_out["tool_artifact_processed"] == sync_out["tool_artifact_processed"]
    assert "tool_artifacts" not in sync_out
    assert "tool_artifacts" not in async_out
