import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from deerflow_extension_trajectory import checkpoints
from deerflow_extension_trajectory.checkpoints import read_page
from deerflow_extension_trajectory.gateway import CURSOR_SECRET_ENV, CursorSigner
from deerflow_extension_trajectory.timing import TimingRepository
from fastapi import HTTPException


def test_cursor_binds_user_thread_purpose_and_rejects_tampering():
    signer = CursorSigner()
    cursor = signer.encode("u", "t", "history", checkpoint_id="c")
    assert signer.decode(cursor, "u", "t", "history") == {"checkpoint_id": "c"}
    for token, user, thread, purpose in [
        (cursor, "other", "t", "history"),
        (cursor, "u", "other", "history"),
        (cursor, "u", "t", "comparison"),
        (cursor + "x", "u", "t", "history"),
        ("broken", "u", "t", "history"),
    ]:
        with pytest.raises(HTTPException) as exc:
            signer.decode(token, user, thread, purpose)
        assert exc.value.status_code == 409


def test_cursor_works_across_processes_with_a_deployment_secret(monkeypatch):
    import secrets

    monkeypatch.setenv(CURSOR_SECRET_ENV, secrets.token_hex(32))
    token = CursorSigner().encode("u", "t", "history", checkpoint_id="c")
    check_token = """
import sys
from deerflow_extension_trajectory.gateway import CursorSigner
token = sys.stdin.read()
print(CursorSigner().decode(token, "u", "t", "history")["checkpoint_id"])
"""
    result = subprocess.run(
        [sys.executable, "-c", check_token],
        input=token,
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stdout.strip() == "c"
    monkeypatch.setenv(CURSOR_SECRET_ENV, secrets.token_hex(32))
    with pytest.raises(HTTPException) as exc:
        CursorSigner().decode(token, "u", "t", "history")
    assert exc.value.status_code == 409
    monkeypatch.setenv(CURSOR_SECRET_ENV, "too-short")
    with pytest.raises(ValueError, match=CURSOR_SECRET_ENV):
        CursorSigner()


def test_parent_chain_paging_excludes_other_branches_and_repeats(tmp_path):
    def config(cid):
        return {"configurable": {"thread_id": "t", "checkpoint_id": cid}}

    def state(cid, parent, messages):
        return SimpleNamespace(
            config=config(cid),
            parent_config=config(parent) if parent else None,
            values={"messages": messages},
            next=(),
            created_at="now",
        )

    user = {"type": "human", "id": "u", "content": "hello"}
    newer = {"type": "human", "id": "next-question", "content": "next question"}
    states = {
        "a": state("a", None, [user]),
        "b": state("b", "a", [user]),
        "c": state("c", "b", [user, newer]),
        "other": state("other", "a", []),
    }
    reads = []

    class Accessor:
        async def aget_tuple(self, cfg):
            return states.get(cfg["configurable"]["checkpoint_id"])

        async def aget(self, cfg):
            cid = cfg["configurable"]["checkpoint_id"]
            reads.append(cid)
            return states.get(cid)

    with patch.object(checkpoints, "project", wraps=checkpoints.project) as project:
        first = asyncio.run(read_page(Accessor(), config("c"), limit=2))
    assert project.call_count == 3  # The two transitions share snapshot b.
    assert [row["id"] for row in first["rows"]] == ["next-question"]
    repository = TimingRepository(tmp_path / "timing.sqlite")
    repository.append(
        {
            "span_id": "failed-tool",
            "user_id": "owner",
            "thread_id": "t",
            "parent_checkpoint_id": "b",
            "anchor_id": "u",
            "duration_ms": 10,
            "operation": "tool",
            "name": "read_file",
            "outcome": "failed",
            "ended_at": "2026-01-01T00:00:01Z",
        }
    )
    rows, warnings = asyncio.run(
        repository.enrich(
            first["rows"], "owner", "t", checkpoint_ids=first["checkpoint_ids"]
        )
    )
    assert not warnings
    assert [row["id"] for row in rows] == ["timing:failed-tool", "next-question"]
    assert first["checkpoint_ids"] == ["b", "c"]
    assert rows[0]["checkpoint_id"] == "b" and rows[0]["anchor_message_id"] == "u"
    assert first["next_checkpoint"] == "a"
    second = asyncio.run(read_page(Accessor(), config("a")))
    assert [row["kind"] for row in second["rows"]] == ["user"]
    assert second["next_checkpoint"] is None
    second_rows, _ = asyncio.run(
        repository.enrich(
            second["rows"], "owner", "t", checkpoint_ids=second["checkpoint_ids"]
        )
    )
    assert [row["id"] for row in second_rows] == ["u"]
    unpaged = asyncio.run(read_page(Accessor(), config("c")))
    rows, _ = asyncio.run(
        repository.enrich(
            unpaged["rows"], "owner", "t", checkpoint_ids=unpaged["checkpoint_ids"]
        )
    )
    assert [row["id"] for row in rows] == ["u", "timing:failed-tool", "next-question"]
    assert "other" not in reads
    del states["b"]
    missing = asyncio.run(read_page(Accessor(), config("c")))
    assert missing["warnings"]


@pytest.mark.parametrize("same_summary", [False, True])
def test_raw_full_state_fallback_keeps_compaction_node_evidence(same_summary):
    node = "DeerFlowSummarizationMiddleware.before_model"

    def state(cid, parent, messages, summary="", pending=False, ran=False):
        return SimpleNamespace(
            config={"configurable": {"thread_id": "t", "checkpoint_id": cid}},
            parent_config={"configurable": {"thread_id": "t", "checkpoint_id": parent}}
            if parent
            else None,
            values={"messages": messages, "summary_text": summary},
            next=(),
            created_at="now",
            checkpoint={
                "channel_values": {f"branch:to:{node}": None} if pending else {},
                "versions_seen": {node: {f"branch:to:{node}": "2"}} if ran else {},
            },
        )

    user = {"type": "human", "id": "u", "content": "hello"}
    states = {
        "a": state("a", None, [user], "summary" if same_summary else "", pending=True),
        "b": state("b", "a", [], "summary", ran=same_summary),
    }

    class Saver:
        async def aget_tuple(self, config):
            return states[config["configurable"]["checkpoint_id"]]

    class RawAccessor:
        checkpointer = Saver()

        async def aget(self, config):
            return await self.checkpointer.aget_tuple(config)

    page = asyncio.run(read_page(RawAccessor(), states["b"].config))
    assert [row["kind"] for row in page["rows"][-2:]] == ["user", "compaction"]

    if same_summary:
        full_page = asyncio.run(
            read_page(RawAccessor(), states["b"].config, text_limit=None)
        )
        compact = full_page["rows"][-1]
        assert compact["comparison"]["before_summary"] == "summary"
        assert compact["comparison"]["after_summary"] == "summary"
        assert compact["comparison"]["removed_messages"][0]["id"] == "u"
        # The pending node alone does not prove execution.
        states["b"].checkpoint["versions_seen"] = {}
        page = asyncio.run(read_page(RawAccessor(), states["b"].config))
        assert [row["kind"] for row in page["rows"][-2:]] == ["user", "state_change"]
