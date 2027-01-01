"""Tests for RunEventStore contract across all backends.

Uses a helper to create the store for each backend type.
Memory tests run directly; DB and JSONL tests create stores inside each test.
"""

from unittest.mock import AsyncMock, patch

import pytest

from deerflow.runtime.events.store.memory import MemoryRunEventStore


@pytest.fixture
def store():
    return MemoryRunEventStore()


async def _assert_find_latest_ai_message_run_ids_contract(store, *, allow_empty_run_id: bool) -> None:
    assert await store.find_latest_ai_message_run_ids("t1", set()) == {}

    await store.put(
        thread_id="t1",
        run_id="trace-run",
        event_type="llm.ai.response",
        category="trace",
        content={"type": "ai", "id": "target"},
    )
    await store.put(
        thread_id="t1",
        run_id="string-content-run",
        event_type="llm.ai.response",
        category="message",
        content="target",
    )
    await store.put(
        thread_id="t1",
        run_id="human-run",
        event_type="human_message",
        category="message",
        content={"type": "human", "id": "target"},
    )
    await store.put(
        thread_id="t1",
        run_id="old-run",
        event_type="llm.ai.response",
        category="message",
        content={"type": "ai", "id": "target"},
    )
    await store.put(
        thread_id="t1",
        run_id="other-run",
        event_type="llm.ai.response",
        category="message",
        content={"type": "ai", "id": "other"},
    )
    await store.put(
        thread_id="t1",
        run_id="decoy-run",
        event_type="llm.ai.response",
        category="message",
        content={"type": "ai", "id": "decoy", "note": "target"},
    )
    await store.put(
        thread_id="t1",
        run_id="new-run",
        event_type="llm.ai.response",
        category="message",
        content={"type": "ai", "id": "target"},
    )
    if allow_empty_run_id:
        await store.put(
            thread_id="t1",
            run_id="",
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": "target"},
        )

    assert await store.find_latest_ai_message_run_ids("t1", {"target", "other", "missing"}, user_id=None) == {
        "target": "new-run",
        "other": "other-run",
    }


# -- Basic write and query --


class TestPutAndSeq:
    @pytest.mark.anyio
    async def test_put_returns_dict_with_seq(self, store):
        record = await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="hello")
        assert "seq" in record
        assert record["seq"] == 1
        assert record["thread_id"] == "t1"
        assert record["run_id"] == "r1"
        assert record["event_type"] == "human_message"
        assert record["category"] == "message"
        assert record["content"] == "hello"
        assert "created_at" in record

    @pytest.mark.anyio
    async def test_seq_strictly_increasing_same_thread(self, store):
        r1 = await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        r2 = await store.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
        r3 = await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        assert r1["seq"] == 1
        assert r2["seq"] == 2
        assert r3["seq"] == 3

    @pytest.mark.anyio
    async def test_seq_independent_across_threads(self, store):
        r1 = await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        r2 = await store.put(thread_id="t2", run_id="r2", event_type="human_message", category="message")
        assert r1["seq"] == 1
        assert r2["seq"] == 1

    @pytest.mark.anyio
    async def test_put_respects_provided_created_at(self, store):
        ts = "2024-06-01T12:00:00+00:00"
        record = await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", created_at=ts)
        assert record["created_at"] == ts

    @pytest.mark.anyio
    async def test_put_metadata_preserved(self, store):
        meta = {"model": "gpt-4", "tokens": 100}
        record = await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace", metadata=meta)
        assert record["metadata"] == meta

    @pytest.mark.anyio
    async def test_put_if_absent_preserves_first_run_scoped_event(self, store):
        first, created = await store.put_if_absent(
            thread_id="t1",
            run_id="r1",
            event_type="run.delivery",
            category="outputs",
            content={"presented": 1},
        )
        duplicate, duplicate_created = await store.put_if_absent(
            thread_id="t1",
            run_id="r1",
            event_type="run.delivery",
            category="outputs",
            content={"presented": 0},
        )

        assert created is True
        assert duplicate_created is False
        assert duplicate == first
        assert [event["content"] for event in await store.list_events("t1", "r1") if event["event_type"] == "run.delivery"] == [{"presented": 1}]


# -- list_messages --


class TestListMessages:
    @pytest.mark.anyio
    async def test_only_returns_message_category(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        await store.put(thread_id="t1", run_id="r1", event_type="run_start", category="lifecycle")
        messages = await store.list_messages("t1")
        assert len(messages) == 1
        assert messages[0]["category"] == "message"

    @pytest.mark.anyio
    async def test_ascending_seq_order(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="first")
        await store.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message", content="second")
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="third")
        messages = await store.list_messages("t1")
        seqs = [m["seq"] for m in messages]
        assert seqs == sorted(seqs)

    @pytest.mark.anyio
    async def test_before_seq_pagination(self, store):
        for i in range(10):
            await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content=str(i))
        messages = await store.list_messages("t1", before_seq=6, limit=3)
        assert len(messages) == 3
        assert [m["seq"] for m in messages] == [3, 4, 5]

    @pytest.mark.anyio
    async def test_after_seq_pagination(self, store):
        for i in range(10):
            await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content=str(i))
        messages = await store.list_messages("t1", after_seq=7, limit=3)
        assert len(messages) == 3
        assert [m["seq"] for m in messages] == [8, 9, 10]

    @pytest.mark.anyio
    async def test_limit_restricts_count(self, store):
        for _ in range(20):
            await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        messages = await store.list_messages("t1", limit=5)
        assert len(messages) == 5

    @pytest.mark.anyio
    async def test_cross_run_unified_ordering(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="ai_message", category="message")
        messages = await store.list_messages("t1")
        assert [m["seq"] for m in messages] == [1, 2, 3, 4]
        assert messages[0]["run_id"] == "r1"
        assert messages[2]["run_id"] == "r2"

    @pytest.mark.anyio
    async def test_default_returns_latest(self, store):
        for _ in range(10):
            await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        messages = await store.list_messages("t1", limit=3)
        assert [m["seq"] for m in messages] == [8, 9, 10]

    @pytest.mark.anyio
    async def test_pagination_with_interleaved_trace_events(self, store):
        # Messages and non-message events interleave, so message seqs are
        # non-contiguous (1, 3, 5, 7, 9). Seq-window pagination must still be
        # correct over the messages-only projection, including when the cursor
        # lands in a gap or exactly on a message seq (exclusive bound).
        for i in range(10):
            category = "message" if i % 2 == 0 else "trace"
            await store.put(thread_id="t1", run_id="r1", event_type="e", category=category, content=str(i))

        assert [m["seq"] for m in await store.list_messages("t1")] == [1, 3, 5, 7, 9]
        # before_seq in a gap: seq < 6 -> [1, 3, 5], last 2
        assert [m["seq"] for m in await store.list_messages("t1", before_seq=6, limit=2)] == [3, 5]
        # before_seq on a message seq is exclusive: seq < 5 -> [1, 3]
        assert [m["seq"] for m in await store.list_messages("t1", before_seq=5, limit=5)] == [1, 3]
        # after_seq in a gap: seq > 4 -> [5, 7, 9], first 2
        assert [m["seq"] for m in await store.list_messages("t1", after_seq=4, limit=2)] == [5, 7]
        # after_seq on a message seq is exclusive: seq > 5 -> [7, 9]
        assert [m["seq"] for m in await store.list_messages("t1", after_seq=5, limit=5)] == [7, 9]


class TestFindLatestAiMessageRunIds:
    @pytest.mark.anyio
    async def test_memory_contract(self, store):
        await _assert_find_latest_ai_message_run_ids_contract(store, allow_empty_run_id=True)

    @pytest.mark.anyio
    async def test_memory_stops_after_all_targets_are_found(self, store):
        from deerflow.runtime.events.store import base as event_store_base

        await store.put(
            thread_id="t1",
            run_id="old-run",
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": "old"},
        )
        await store.put(
            thread_id="t1",
            run_id="new-run",
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": "target"},
        )

        store.list_messages = AsyncMock(wraps=store.list_messages)
        with patch.object(event_store_base, "match_ai_message_run_id", wraps=event_store_base.match_ai_message_run_id) as match_event:
            assert await store.find_latest_ai_message_run_ids("t1", {"target"}, user_id=None) == {"target": "new-run"}
        assert match_event.call_count == 1
        store.list_messages.assert_awaited_once_with("t1", limit=1000, before_seq=None, user_id=None)

    @pytest.mark.anyio
    async def test_memory_pages_in_bounded_windows_and_keeps_initial_high_watermark(self, store):
        await store.put(
            thread_id="t1",
            run_id="old-run",
            event_type="llm.ai.response",
            category="message",
            content={"type": "ai", "id": "target"},
        )
        await store.put_batch(
            [
                {
                    "thread_id": "t1",
                    "run_id": "noise-run",
                    "event_type": "llm.ai.response",
                    "category": "message",
                    "content": {"type": "ai", "id": f"noise-{index}"},
                }
                for index in range(1000)
            ]
        )

        original_list_messages = store.list_messages
        calls: list[dict] = []

        async def list_messages(*args, **kwargs):
            page = await original_list_messages(*args, **kwargs)
            calls.append(kwargs)
            if len(calls) == 1:
                # This duplicate is newer than the first page's snapshot.  A
                # backward cursor must not let it replace the older answer
                # while resolving the rest of that same lookup.
                await store.put(
                    thread_id="t1",
                    run_id="concurrent-new-run",
                    event_type="llm.ai.response",
                    category="message",
                    content={"type": "ai", "id": "target"},
                )
            return page

        store.list_messages = AsyncMock(side_effect=list_messages)

        assert await store.find_latest_ai_message_run_ids("t1", {"target"}, user_id=None) == {"target": "old-run"}
        assert len(calls) == 2
        assert all(call["limit"] == 1000 for call in calls)
        assert calls[0].get("before_seq") is None
        assert calls[1]["before_seq"] == 2

    @pytest.mark.anyio
    @pytest.mark.parametrize("malformed_page", ["missing-seq", "non-progressing-seq"])
    async def test_default_lookup_raises_instead_of_looping_on_unsafe_cursor(self, store, malformed_page):
        from deerflow.runtime.events.store.base import RunEventStore

        calls = 0

        async def list_messages(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if malformed_page == "missing-seq":
                return [
                    {
                        "category": "message",
                        "content": {"type": "ai", "id": f"noise-{index}"},
                        "run_id": "noise-run",
                    }
                    for index in range(1000)
                ]
            return [
                {
                    "category": "message",
                    "content": {"type": "ai", "id": f"noise-{index}"},
                    "run_id": "noise-run",
                    "seq": index + 1,
                }
                for index in range(1000)
            ]

        store.list_messages = AsyncMock(side_effect=list_messages)

        with pytest.raises(RuntimeError, match="safe backward cursor"):
            await RunEventStore.find_latest_ai_message_run_ids(store, "t1", {"missing"}, user_id=None)
        assert calls == (1 if malformed_page == "missing-seq" else 2)


# -- list_events --


class TestListEvents:
    @pytest.mark.anyio
    async def test_returns_all_categories_for_run(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        await store.put(thread_id="t1", run_id="r1", event_type="run_start", category="lifecycle")
        events = await store.list_events("t1", "r1")
        assert len(events) == 3

    @pytest.mark.anyio
    async def test_event_types_filter(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="llm_start", category="trace")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        await store.put(thread_id="t1", run_id="r1", event_type="tool_start", category="trace")
        events = await store.list_events("t1", "r1", event_types=["llm_end"])
        assert len(events) == 1
        assert events[0]["event_type"] == "llm_end"

    @pytest.mark.anyio
    async def test_only_returns_specified_run(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        await store.put(thread_id="t1", run_id="r2", event_type="llm_end", category="trace")
        events = await store.list_events("t1", "r1")
        assert len(events) == 1
        assert events[0]["run_id"] == "r1"


# -- list_messages_by_run --


class TestListMessagesByRun:
    @pytest.mark.anyio
    async def test_only_messages_for_specified_run(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        await store.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        messages = await store.list_messages_by_run("t1", "r1")
        assert len(messages) == 1
        assert messages[0]["run_id"] == "r1"
        assert messages[0]["category"] == "message"

    @pytest.mark.anyio
    @pytest.mark.parametrize("backend", ["memory", "jsonl", "db"])
    async def test_explicit_user_id_follows_list_messages_semantics(self, tmp_path, backend):
        """Run-scoped Gateway reads pass an explicit data identity on every backend.

        Only the SQL store isolates by user; the others accept and ignore it,
        as they do for ``list_messages`` and ``list_events``.
        """
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        if backend == "db":
            await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
            s = DbRunEventStore(get_session_factory())
        elif backend == "jsonl":
            s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        else:
            s = MemoryRunEventStore()
        try:
            token = set_current_user(type("Owner", (), {"id": "feishu:owner"})())
            try:
                await s.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
            finally:
                reset_current_user(token)

            assert len(await s.list_messages_by_run("t1", "r1", user_id="feishu:owner")) == 1
            assert len(await s.list_messages_by_run("t1", "r1", user_id=None)) == 1
            other = await s.list_messages_by_run("t1", "r1", user_id="someone-else")
            assert len(other) == (0 if backend == "db" else 1)
        finally:
            if backend == "db":
                await close_engine()


# -- count_messages --


class TestCountMessages:
    @pytest.mark.anyio
    async def test_counts_only_message_category(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        assert await store.count_messages("t1") == 2


# -- put_batch --


class TestPutBatch:
    @pytest.mark.anyio
    async def test_batch_assigns_seq(self, store):
        events = [
            {"thread_id": "t1", "run_id": "r1", "event_type": "human_message", "category": "message", "content": "a"},
            {"thread_id": "t1", "run_id": "r1", "event_type": "ai_message", "category": "message", "content": "b"},
            {"thread_id": "t1", "run_id": "r1", "event_type": "llm_end", "category": "trace"},
        ]
        results = await store.put_batch(events)
        assert len(results) == 3
        assert all("seq" in r for r in results)

    @pytest.mark.anyio
    async def test_batch_seq_strictly_increasing(self, store):
        events = [
            {"thread_id": "t1", "run_id": "r1", "event_type": "human_message", "category": "message"},
            {"thread_id": "t1", "run_id": "r1", "event_type": "ai_message", "category": "message"},
        ]
        results = await store.put_batch(events)
        assert results[0]["seq"] == 1
        assert results[1]["seq"] == 2


# -- delete --


class TestDelete:
    @pytest.mark.anyio
    async def test_delete_by_thread(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="llm_end", category="trace")
        count = await store.delete_by_thread("t1")
        assert count == 3
        assert await store.list_messages("t1") == []
        assert await store.count_messages("t1") == 0

    @pytest.mark.anyio
    async def test_delete_by_run(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="llm_end", category="trace")
        count = await store.delete_by_run("t1", "r2")
        assert count == 2
        messages = await store.list_messages("t1")
        assert len(messages) == 1
        assert messages[0]["run_id"] == "r1"

    @pytest.mark.anyio
    @pytest.mark.parametrize("backend", ["memory", "jsonl", "db"])
    async def test_delete_by_run_preserves_seq_watermark(self, tmp_path, backend):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        if backend == "db":
            await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
            event_store = DbRunEventStore(get_session_factory())
        elif backend == "jsonl":
            event_store = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        else:
            event_store = MemoryRunEventStore()

        try:
            r1 = await event_store.put(
                thread_id="t1",
                run_id="r1",
                event_type="human_message",
                category="message",
                content="one",
            )
            r2 = await event_store.put(
                thread_id="t1",
                run_id="r2",
                event_type="human_message",
                category="message",
                content="two",
            )
            assert [r1["seq"], r2["seq"]] == [1, 2]

            assert await event_store.delete_by_run("t1", "r2", user_id=None) == 1

            r3 = await event_store.put(
                thread_id="t1",
                run_id="r3",
                event_type="human_message",
                category="message",
                content="three",
            )
            assert r3["seq"] > r2["seq"]
            messages = await event_store.list_messages("t1", limit=50, after_seq=r2["seq"], user_id=None)
            assert [message["seq"] for message in messages] == [r3["seq"]]
        finally:
            if backend == "db":
                await close_engine()

    @pytest.mark.anyio
    async def test_delete_by_thread_accepts_owner_scope(self, store):
        """Every backend accepts the owner scope the Gateway passes (#2803 wiring).

        User-scoped backends apply the filter; the in-memory store is not
        user-scoped and accepts it for interface parity.
        """
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")

        count = await store.delete_by_thread("t1", user_id="alice")

        assert count == 1
        assert await store.count_messages("t1") == 0

    @pytest.mark.anyio
    async def test_delete_by_run_accepts_owner_scope(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")

        count = await store.delete_by_run("t1", "r1", user_id="alice")

        assert count == 1
        messages = await store.list_messages("t1")
        assert [message["run_id"] for message in messages] == ["r2"]

    @pytest.mark.anyio
    async def test_delete_nonexistent_thread_returns_zero(self, store):
        assert await store.delete_by_thread("nope") == 0

    @pytest.mark.anyio
    async def test_delete_nonexistent_run_returns_zero(self, store):
        await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        assert await store.delete_by_run("t1", "nope") == 0

    @pytest.mark.anyio
    @pytest.mark.parametrize("run_id,removed", [("missing", 0), ("r1", 2)])
    async def test_missing_or_only_run_deletion_does_not_scan_history(self, store, run_id, removed):
        class NoScan(list):
            def __iter__(self):
                raise AssertionError("deletion scanned the thread event history")

        message = await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await store.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace")
        store._events["t1"] = NoScan(store._events["t1"])

        assert await store.delete_by_run("t1", run_id) == removed
        assert await store.list_messages("t1") == ([] if removed else [message])
        assert [row["seq"] for row in await store.list_events("t1", "r1")] == ([] if removed else [1, 2])

        later = await store.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        assert later["seq"] == 3

    @pytest.mark.anyio
    async def test_delete_nonexistent_thread_for_run_returns_zero(self, store):
        assert await store.delete_by_run("nope", "r1") == 0


# -- Edge cases --


class TestEdgeCases:
    @pytest.mark.anyio
    async def test_empty_thread_list_messages(self, store):
        assert await store.list_messages("empty") == []

    @pytest.mark.anyio
    async def test_empty_run_list_events(self, store):
        assert await store.list_events("empty", "r1") == []

    @pytest.mark.anyio
    async def test_empty_thread_count_messages(self, store):
        assert await store.count_messages("empty") == 0


# -- DB-specific tests --


class TestDbRunEventStore:
    """Tests for DbRunEventStore with temp SQLite."""

    @pytest.mark.anyio
    async def test_postgres_max_seq_uses_advisory_lock_without_for_update(self):
        from sqlalchemy.dialects import postgresql

        from deerflow.runtime.events.store.db import DbRunEventStore

        class FakeSession:
            def __init__(self):
                self.dialect = postgresql.dialect()
                self.execute_calls = []
                self.scalar_stmts = []

            def get_bind(self):
                return self

            async def execute(self, stmt, params=None):
                self.execute_calls.append((stmt, params))

            async def scalar(self, stmt):
                self.scalar_stmts.append(stmt)
                return 41

        session = FakeSession()

        max_seq = await DbRunEventStore._max_seq_for_thread(session, "thread-1")

        assert max_seq == 41
        assert session.execute_calls
        assert session.execute_calls[0][1] == {"thread_id": "thread-1"}
        assert "pg_advisory_xact_lock" in str(session.execute_calls[0][0])
        compiled = [str(stmt.compile(dialect=postgresql.dialect())) for stmt in session.scalar_stmts]
        assert compiled
        assert all("FOR UPDATE" not in stmt for stmt in compiled)

    @pytest.mark.anyio
    async def test_delete_by_thread_takes_postgres_advisory_lock(self):
        """Deletion must enter the same cross-process fence as writers (#5530)."""
        from sqlalchemy.dialects import postgresql

        from deerflow.runtime.events.store.db import DbRunEventStore

        class FakeSession:
            def __init__(self):
                self.dialect = postgresql.dialect()
                self.bind = self
                self.execute_calls = []

            def get_bind(self):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def begin(self):
                return self

            async def execute(self, stmt, params=None):
                self.execute_calls.append((stmt, params))

            async def scalar(self, _stmt):
                return 3

            async def commit(self) -> None:
                return None

        session = FakeSession()

        count = await DbRunEventStore(lambda: session).delete_by_thread("thread-1", user_id=None)

        assert count == 3
        assert session.execute_calls
        # The shared changed-run clock precedes every run-row mutation.
        assert "run_change_clock" in str(session.execute_calls[0][0])
        assert "pg_advisory_xact_lock" in str(session.execute_calls[1][0])
        assert session.execute_calls[1][1] == {"thread_id": "thread-1"}
        assert "UPDATE runs" in str(session.execute_calls[2][0])
        assert "DELETE FROM completed_run_snapshots" in str(session.execute_calls[3][0])
        assert "DELETE FROM run_events" in str(session.execute_calls[4][0])

    @pytest.mark.anyio
    async def test_delete_by_run_takes_postgres_advisory_lock(self):
        """delete_by_run shares the cross-process fence as well (#5530)."""
        from sqlalchemy.dialects import postgresql

        from deerflow.runtime.events.store.db import DbRunEventStore

        class FakeSession:
            def __init__(self):
                self.dialect = postgresql.dialect()
                self.bind = self
                self.execute_calls = []

            def get_bind(self):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def begin(self):
                return self

            async def execute(self, stmt, params=None):
                self.execute_calls.append((stmt, params))

            async def scalar(self, _stmt):
                return 2

            async def get(self, _model, _thread_id):
                return None

            def add(self, _obj) -> None:
                return None

            async def commit(self) -> None:
                return None

        session = FakeSession()

        count = await DbRunEventStore(lambda: session).delete_by_run("thread-1", "run-1", user_id=None)

        assert count == 2
        assert session.execute_calls
        assert "run_change_clock" in str(session.execute_calls[0][0])
        assert "pg_advisory_xact_lock" in str(session.execute_calls[1][0])
        assert session.execute_calls[1][1] == {"thread_id": "thread-1"}
        assert "UPDATE runs" in str(session.execute_calls[2][0])
        assert "DELETE FROM completed_run_snapshots" in str(session.execute_calls[3][0])
        assert "DELETE FROM run_events" in str(session.execute_calls[4][0])
        assert sum("pg_advisory_xact_lock" in str(call[0]) for call in session.execute_calls) == 1

    @pytest.mark.anyio
    async def test_basic_crud(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        r = await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="hi")
        assert r["seq"] == 1
        r2 = await s.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message", content="hello")
        assert r2["seq"] == 2

        messages = await s.list_messages("t1")
        assert len(messages) == 2

        count = await s.count_messages("t1")
        assert count == 2

        await close_engine()

    @pytest.mark.anyio
    async def test_find_latest_ai_message_run_ids_contract_and_owner_filter(self, tmp_path):
        from types import SimpleNamespace

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            store = DbRunEventStore(get_session_factory())
            await _assert_find_latest_ai_message_run_ids_contract(store, allow_empty_run_id=True)
            owner_a_token = set_current_user(SimpleNamespace(id="owner-a"))
            try:
                await store.put(
                    thread_id="owned-thread",
                    run_id="owner-a-run",
                    event_type="llm.ai.response",
                    category="message",
                    content={"type": "ai", "id": "shared-id"},
                )
            finally:
                reset_current_user(owner_a_token)

            owner_b_token = set_current_user(SimpleNamespace(id="owner-b"))
            try:
                await store.put(
                    thread_id="owned-thread",
                    run_id="owner-b-run",
                    event_type="llm.ai.response",
                    category="message",
                    content={"type": "ai", "id": "shared-id"},
                )
            finally:
                reset_current_user(owner_b_token)

            assert await store.find_latest_ai_message_run_ids("owned-thread", {"shared-id"}, user_id="owner-a") == {"shared-id": "owner-a-run"}
            assert await store.find_latest_ai_message_run_ids("owned-thread", {"shared-id"}, user_id="owner-b") == {"shared-id": "owner-b-run"}
        finally:
            await close_engine()

    @pytest.mark.anyio
    async def test_find_latest_ai_message_run_ids_handles_large_target_sets_and_special_ids(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            store = DbRunEventStore(get_session_factory())
            target_ids = {f"id-{index:03d}" for index in range(201)}
            special_id = 'message-%_/"-雪'
            target_ids.add(special_id)
            await store.put_batch(
                [
                    {
                        "thread_id": "t1",
                        "run_id": "first-chunk-run",
                        "event_type": "llm.ai.response",
                        "category": "message",
                        "content": {"type": "ai", "id": "id-000"},
                    },
                    {
                        "thread_id": "t1",
                        "run_id": "last-chunk-run",
                        "event_type": "llm.ai.response",
                        "category": "message",
                        "content": {"type": "ai", "id": "id-200"},
                    },
                    {
                        "thread_id": "t1",
                        "run_id": "special-run",
                        "event_type": "llm.ai.response",
                        "category": "message",
                        "content": {"type": "ai", "id": special_id},
                    },
                ]
            )

            assert await store.find_latest_ai_message_run_ids("t1", target_ids, user_id=None) == {
                "id-000": "first-chunk-run",
                "id-200": "last-chunk-run",
                special_id: "special-run",
            }
        finally:
            await close_engine()

    @pytest.mark.anyio
    async def test_find_latest_ai_message_run_ids_pages_db_with_owner_scoped_high_watermark(self, tmp_path):
        from types import SimpleNamespace

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        owner_token = set_current_user(SimpleNamespace(id="owner-a"))
        try:
            store = DbRunEventStore(get_session_factory())
            await store.put(
                thread_id="t1",
                run_id="old-run",
                event_type="llm.ai.response",
                category="message",
                content={"type": "ai", "id": "target"},
            )
            await store.put_batch(
                [
                    {
                        "thread_id": "t1",
                        "run_id": "noise-run",
                        "event_type": "llm.ai.response",
                        "category": "message",
                        "content": {"type": "ai", "id": f"noise-{index}"},
                    }
                    for index in range(1000)
                ]
            )

            original_list_messages = store.list_messages
            calls: list[dict] = []

            async def list_messages(*args, **kwargs):
                page = await original_list_messages(*args, **kwargs)
                calls.append(kwargs)
                if len(calls) == 1:
                    await store.put(
                        thread_id="t1",
                        run_id="concurrent-new-run",
                        event_type="llm.ai.response",
                        category="message",
                        content={"type": "ai", "id": "target"},
                    )
                return page

            store.list_messages = AsyncMock(side_effect=list_messages)

            assert await store.find_latest_ai_message_run_ids("t1", {"target"}, user_id="owner-a") == {"target": "old-run"}
            assert len(calls) == 2
            assert all(call["limit"] == 1000 and call["user_id"] == "owner-a" for call in calls)
            assert calls[0].get("before_seq") is None
            assert calls[1]["before_seq"] == 2
        finally:
            reset_current_user(owner_token)
            await close_engine()

    @pytest.mark.anyio
    async def test_put_if_absent_is_idempotent(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        first, created = await s.put_if_absent(thread_id="t1", run_id="r1", event_type="run.delivery", category="outputs", content={"presented": 2})
        duplicate, duplicate_created = await s.put_if_absent(thread_id="t1", run_id="r1", event_type="run.delivery", category="outputs", content={"presented": 0})

        assert created is True
        assert duplicate_created is False
        assert duplicate["seq"] == first["seq"]
        assert duplicate["content"] == {"presented": 2}
        await close_engine()

    @pytest.mark.anyio
    async def test_trace_content_truncation(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory(), max_trace_content=100)

        long = "x" * 200
        r = await s.put(thread_id="t1", run_id="r1", event_type="llm_end", category="trace", content=long)
        assert len(r["content"]) == 100
        assert r["metadata"].get("content_truncated") is True

        # message content NOT truncated
        m = await s.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message", content=long)
        assert len(m["content"]) == 200

        await close_engine()

    @pytest.mark.anyio
    async def test_structured_content_round_trips(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        content = [{"type": "text", "text": "hello"}, {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}]
        record = await s.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message", content=content)

        assert record["content"] == content
        assert record["metadata"]["content_is_json"] is True
        assert "content_is_dict" not in record["metadata"]

        messages = await s.list_messages("t1")
        assert messages[0]["content"] == content
        assert messages[0]["metadata"]["content_is_json"] is True

        await close_engine()

    @pytest.mark.anyio
    async def test_pagination(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        for i in range(10):
            await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content=str(i))

        # before_seq
        msgs = await s.list_messages("t1", before_seq=6, limit=3)
        assert [m["seq"] for m in msgs] == [3, 4, 5]

        # after_seq
        msgs = await s.list_messages("t1", after_seq=7, limit=3)
        assert [m["seq"] for m in msgs] == [8, 9, 10]

        # default (latest)
        msgs = await s.list_messages("t1", limit=3)
        assert [m["seq"] for m in msgs] == [8, 9, 10]

        await close_engine()

    @pytest.mark.anyio
    async def test_delete(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await s.put(thread_id="t1", run_id="r2", event_type="ai_message", category="message")
        c = await s.delete_by_run("t1", "r2")
        assert c == 1
        assert await s.count_messages("t1") == 1

        c = await s.delete_by_thread("t1")
        assert c == 1
        assert await s.count_messages("t1") == 0

        await close_engine()

    @pytest.mark.anyio
    @pytest.mark.parametrize("user_id", ["owner-a", None], ids=["owner-scoped", "unscoped"])
    @pytest.mark.parametrize("delete_run_first", [False, True], ids=["with-events", "already-empty"])
    async def test_delete_by_thread_clears_watermark_when_empty(self, tmp_path, user_id, delete_run_first):
        from types import SimpleNamespace

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.persistence.models.run_event import RunEventThreadSeqRow
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
        owner_token = set_current_user(SimpleNamespace(id="owner-a"))
        try:
            session_factory = get_session_factory()
            s = DbRunEventStore(session_factory)
            for _ in range(2):
                await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
            await s.put(thread_id="t2", run_id="r2", event_type="human_message", category="message")
            if delete_run_first:
                assert await s.delete_by_run("t1", "r1", user_id=user_id) == 2
            async with session_factory() as session:
                assert (await session.get(RunEventThreadSeqRow, "t1")).seq == 2

            assert await s.delete_by_thread("t1", user_id=user_id) == (0 if delete_run_first else 2)

            assert await s.list_messages("t1", user_id=None) == []
            async with session_factory() as session:
                assert await session.get(RunEventThreadSeqRow, "t1") is None
                assert (await session.get(RunEventThreadSeqRow, "t2")).seq == 1
            recreated = await s.put(thread_id="t1", run_id="r3", event_type="human_message", category="message")
            assert recreated["seq"] == 1
        finally:
            reset_current_user(owner_token)
            await close_engine()

    @pytest.mark.anyio
    @pytest.mark.parametrize("remaining_category", ["message", "trace"])
    async def test_owner_scoped_thread_delete_preserves_watermark_for_remaining_events(self, tmp_path, remaining_category):
        from types import SimpleNamespace

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.persistence.models.run_event import RunEventThreadSeqRow
        from deerflow.runtime.events.store.db import DbRunEventStore
        from deerflow.runtime.user_context import reset_current_user, set_current_user

        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
        owner_b_token = set_current_user(SimpleNamespace(id="owner-b"))
        try:
            session_factory = get_session_factory()
            s = DbRunEventStore(session_factory)
            await s.put(thread_id="t1", run_id="r1", event_type="human_message", category=remaining_category)
            owner_a_token = set_current_user(SimpleNamespace(id="owner-a"))
            try:
                for _ in range(2):
                    last_deleted = await s.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
            finally:
                reset_current_user(owner_a_token)

            assert await s.delete_by_thread("t1", user_id="owner-a") == 2
            assert await s.delete_by_thread("t1", user_id="missing-owner") == 0
            remaining = await s.list_events("t1", "r1", user_id=None)
            assert [(event["user_id"], event["seq"]) for event in remaining] == [("owner-b", 1)]
            async with session_factory() as session:
                assert (await session.get(RunEventThreadSeqRow, "t1")).seq == last_deleted["seq"]

            appended = await s.put(thread_id="t1", run_id="r3", event_type="human_message", category="message")
            assert appended["seq"] == last_deleted["seq"] + 1
            page = await s.list_messages("t1", after_seq=last_deleted["seq"], user_id="owner-b")
            assert [event["seq"] for event in page] == [appended["seq"]]
        finally:
            reset_current_user(owner_b_token)
            await close_engine()

    @pytest.mark.anyio
    @pytest.mark.parametrize("write_path", ["put", "put_batch", "put_if_absent"])
    async def test_delete_by_run_preserves_watermark_for_every_write_path(self, tmp_path, write_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        r2 = await s.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        await s.delete_by_run("t1", "r2", user_id=None)

        if write_path == "put":
            r3 = await s.put(thread_id="t1", run_id="r3", event_type="human_message", category="message", content="three")
        elif write_path == "put_batch":
            r3 = (
                await s.put_batch(
                    [
                        {
                            "thread_id": "t1",
                            "run_id": "r3",
                            "event_type": "human_message",
                            "category": "message",
                            "content": "three",
                        }
                    ]
                )
            )[0]
        else:
            r3, created = await s.put_if_absent(
                thread_id="t1",
                run_id="r3",
                event_type="run.delivery",
                category="message",
                content="three",
            )
            assert created is True

        assert r3["seq"] > r2["seq"]
        messages = await s.list_messages("t1", limit=50, after_seq=r2["seq"], user_id=None)
        assert [message["seq"] for message in messages] == [r3["seq"]]

        await close_engine()

    @pytest.mark.anyio
    async def test_put_batch_seq_continuity(self, tmp_path):
        """Batch write produces continuous seq values with no gaps."""
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        events = [{"thread_id": "t1", "run_id": "r1", "event_type": "trace", "category": "trace"} for _ in range(50)]
        results = await s.put_batch(events)
        seqs = [r["seq"] for r in results]
        assert seqs == list(range(1, 51))
        await close_engine()

    @pytest.mark.anyio
    async def test_put_batch_accepts_structured_content(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        content = [{"messages": [{"type": "ai", "content": ""}]}]
        results = await s.put_batch(
            [
                {
                    "thread_id": "t1",
                    "run_id": "r1",
                    "event_type": "run.end",
                    "category": "outputs",
                    "content": content,
                }
            ]
        )

        assert results[0]["content"] == content
        assert results[0]["metadata"]["content_is_json"] is True

        events = await s.list_events("t1", "r1")
        assert events[0]["content"] == content
        assert events[0]["metadata"]["content_is_json"] is True

        await close_engine()

    @pytest.mark.anyio
    async def test_dict_content_keeps_legacy_metadata_flag(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        content = {"status": "success"}
        record = await s.put(thread_id="t1", run_id="r1", event_type="run.end", category="outputs", content=content)

        assert record["content"] == content
        assert record["metadata"]["content_is_json"] is True
        assert record["metadata"]["content_is_dict"] is True

        await close_engine()


class TestDbRunEventStoreWriteLock:
    """Per-thread seq-assignment lock (fixes SQLite UNIQUE(thread_id, seq) races).

    Two in-process coroutines writing to the same thread can interleave between
    the ``max(seq)`` read and the INSERT, both computing the same next seq and
    colliding. A per-thread ``asyncio.Lock`` serializes seq assignment.
    """

    def test_get_write_lock_same_thread_returns_same_lock(self):
        import asyncio
        from unittest.mock import MagicMock

        from deerflow.runtime.events.store.db import DbRunEventStore

        # The lock accessor does not touch the session factory, so a stub is fine.
        store = DbRunEventStore(MagicMock())

        lock = store._get_write_lock("thread-1")
        assert isinstance(lock, asyncio.Lock)
        assert store._get_write_lock("thread-1") is lock

    def test_get_write_lock_distinct_threads_get_distinct_locks(self):
        from unittest.mock import MagicMock

        from deerflow.runtime.events.store.db import DbRunEventStore

        store = DbRunEventStore(MagicMock())

        assert store._get_write_lock("thread-1") is not store._get_write_lock("thread-2")

    @pytest.mark.anyio
    async def test_concurrent_put_batch_same_thread_has_no_seq_collision(self, tmp_path):
        import asyncio

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        def _batch(run_id: str):
            return [{"thread_id": "t1", "run_id": run_id, "event_type": "trace", "category": "trace"} for _ in range(20)]

        # Fire two concurrent batches at the same thread; without the per-thread
        # lock this races on seq and raises IntegrityError / duplicates seq.
        results = await asyncio.gather(s.put_batch(_batch("r1")), s.put_batch(_batch("r2")))

        all_seqs = [r["seq"] for batch in results for r in batch]
        assert len(all_seqs) == 40
        # Seq values are unique and contiguous 1..40 across both writers.
        assert sorted(all_seqs) == list(range(1, 41))

        await close_engine()

    @pytest.mark.anyio
    async def test_idle_thread_keeps_no_write_lock(self, tmp_path, request):
        import gc

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        # Each collection below then scans only this test's objects, not the
        # heap of every module the suite has imported so far.
        gc.freeze()
        request.addfinalizer(gc.unfreeze)

        # Once every writer drains, a thread keeps no lock, so the registry
        # does not grow with every thread the singleton store ever wrote.
        await s.put_batch([{"thread_id": "t1", "run_id": "r1", "event_type": "trace", "category": "trace"}])
        await s.put_batch([{"thread_id": "t2", "run_id": "r1", "event_type": "trace", "category": "trace"}])
        gc.collect()
        assert "t1" not in s._write_locks
        assert "t2" not in s._write_locks

        # While a caller still references a generation, every caller resolves it.
        held = s._get_write_lock("t1")
        await s.put_batch([{"thread_id": "t1", "run_id": "r1", "event_type": "trace", "category": "trace"}])
        assert s._get_write_lock("t1") is held

        # Deleting the thread leaves no entry once its users drain, and a later
        # write starts a fresh lock with seq restarting from 1.
        del held
        await s.delete_by_thread("t1", user_id=None)
        gc.collect()
        assert "t1" not in s._write_locks
        result = await s.put_batch([{"thread_id": "t1", "run_id": "r2", "event_type": "trace", "category": "trace"}])
        assert result[0]["seq"] == 1
        gc.collect()
        assert "t1" not in s._write_locks

        await close_engine()

    @pytest.mark.anyio
    async def test_delete_by_thread_keeps_lock_held_by_inflight_writer(self, tmp_path):
        import asyncio

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        s = DbRunEventStore(get_session_factory())

        # Simulate a writer mid-flight by holding the lock. Deletion now shares
        # the fence, so it must queue behind the in-flight writer instead of
        # running concurrently with it. The strict ordering guarantee is pinned
        # without wall-clock timing by the Event-driven tests in
        # tests/test_db_event_store_lock_lifecycle.py; this test covers the real
        # SQLite deletion path and the registry state it leaves behind.
        lock = s._get_write_lock("t1")
        await lock.acquire()

        delete_task = asyncio.create_task(s.delete_by_thread("t1"))
        await asyncio.sleep(0)
        assert not delete_task.done()

        lock.release()

        await delete_task

        # The eviction must not drop a lock another coroutine still holds: the
        # generation this test references stays resolvable for later writers.
        assert "t1" in s._write_locks
        assert s._write_locks["t1"] is lock

        await close_engine()


# -- Factory tests --


class TestMakeRunEventStore:
    """Tests for the make_run_event_store factory function."""

    @pytest.mark.anyio
    async def test_no_config_without_database_uses_memory(self, monkeypatch):
        from deerflow.runtime.events.store import make_run_event_store

        monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: None)
        store = make_run_event_store(None)
        assert type(store).__name__ == "MemoryRunEventStore"

    @pytest.mark.anyio
    async def test_memory_backend_explicit(self):
        from unittest.mock import MagicMock

        from deerflow.runtime.events.store import make_run_event_store

        config = MagicMock()
        config.backend = "memory"
        store = make_run_event_store(config)
        assert type(store).__name__ == "MemoryRunEventStore"

    @pytest.mark.anyio
    async def test_default_chat_history_survives_sqlite_restart(self, tmp_path):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.persistence.engine import close_engine, init_engine
        from deerflow.runtime.events.store import make_run_event_store

        url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            store = make_run_event_store(RunEventsConfig())
            await store.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="hello")
        finally:
            await close_engine()

        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            messages = await make_run_event_store().list_messages("t1")
            assert [message["content"] for message in messages] == ["hello"]
        finally:
            await close_engine()

    @pytest.mark.anyio
    async def test_db_backend_no_engine_falls_back(self):
        """db backend without engine falls back to memory."""
        from unittest.mock import MagicMock

        from deerflow.persistence.engine import close_engine, init_engine
        from deerflow.runtime.events.store import make_run_event_store

        await init_engine("memory")  # no engine created

        config = MagicMock()
        config.backend = "db"
        store = make_run_event_store(config)
        assert type(store).__name__ == "MemoryRunEventStore"
        await close_engine()

    @pytest.mark.anyio
    async def test_jsonl_backend(self):
        from unittest.mock import MagicMock

        from deerflow.runtime.events.store import make_run_event_store

        config = MagicMock()
        config.backend = "jsonl"
        store = make_run_event_store(config)
        assert type(store).__name__ == "JsonlRunEventStore"

    @pytest.mark.anyio
    async def test_unknown_backend_raises(self):
        from unittest.mock import MagicMock

        from deerflow.extensions import EMPTY_EXTENSIONS
        from deerflow.runtime.events.store import make_run_event_store

        config = MagicMock()
        config.backend = "redis"
        with pytest.raises(ValueError, match="Unknown"):
            make_run_event_store(config, extensions=EMPTY_EXTENSIONS)


def _snapshot_with_store(name, factory, source="ext:install"):
    from deerflow.extensions.registry import ExtensionRegistry

    registry = ExtensionRegistry()
    with registry.attributed_to(source):
        assert registry.run_event_store(name, factory) is True
    return registry.build()


class TestRunEventsConfigBackend:
    """``run_events.backend`` is a syntax-checked name; resolution happens at startup."""

    @pytest.mark.parametrize("name", ["memory", "db", "jsonl", "custom", "my_store-2", "a" * 64])
    def test_backend_accepts_extension_name_syntax(self, name):
        from deerflow.config.run_events_config import RunEventsConfig

        assert RunEventsConfig(backend=name).backend == name

    @pytest.mark.parametrize("name", ["", "Custom", "2store", "-store", "my store", "a.b", "a" * 65, "custom\n"])
    def test_backend_rejects_bad_syntax(self, name):
        from pydantic import ValidationError

        from deerflow.config.run_events_config import RunEventsConfig

        with pytest.raises(ValidationError):
            RunEventsConfig(backend=name)


class TestMakeRunEventStoreExtensions:
    """Extension-provided backends resolve against an explicit snapshot."""

    def test_factory_resolves_extension_store(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        seen = []
        built = MemoryRunEventStore()

        def factory(cfg):
            seen.append(cfg)
            return built

        config = RunEventsConfig(backend="custom")
        store = make_run_event_store(config, extensions=_snapshot_with_store("custom", factory))
        assert store is built
        assert [cfg.model_dump() for cfg in seen] == [config.model_dump()]

    def test_factory_cannot_change_gateway_config(self):
        """The Gateway keeps the config it passed in, so the factory must get a copy it cannot write to."""
        from pydantic import ValidationError

        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        seen = []

        def factory(cfg):
            seen.append(cfg)
            with pytest.raises(ValidationError):
                cfg.track_token_usage = False
            return MemoryRunEventStore()

        config = RunEventsConfig(backend="custom", max_trace_content=4096)
        make_run_event_store(config, extensions=_snapshot_with_store("custom", factory))

        assert seen[0] is not config
        assert isinstance(seen[0], RunEventsConfig)
        assert seen[0].model_dump() == config.model_dump()
        assert config.track_token_usage is True

    def test_factory_unknown_name_lists_registered(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        snapshot = _snapshot_with_store("other", lambda cfg: MemoryRunEventStore(), source="other_ext:install")
        with pytest.raises(ValueError) as exc_info:
            make_run_event_store(RunEventsConfig(backend="custom"), extensions=snapshot)
        message = str(exc_info.value)
        assert "'custom'" in message
        for name in ("memory", "db", "jsonl", "other"):
            assert name in message
        assert "other_ext:install" in message

    def test_factory_extension_name_without_snapshot_raises(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        with pytest.raises(ValueError, match=r"run_events\.backend 'custom' is provided by an extension; pass the loaded extensions"):
            make_run_event_store(RunEventsConfig(backend="custom"))

    def test_factory_rejects_non_store_result(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        snapshot = _snapshot_with_store("custom", lambda cfg: object())
        with pytest.raises(TypeError, match="custom"):
            make_run_event_store(RunEventsConfig(backend="custom"), extensions=snapshot)

    def test_factory_failure_names_the_extension(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.runtime.events.store import make_run_event_store

        def factory(cfg):
            raise ConnectionError("node unreachable")

        snapshot = _snapshot_with_store("custom", factory, source="custom_ext:install")
        with pytest.raises(RuntimeError, match=r"run_events\.backend 'custom' factory from extension custom_ext:install failed: node unreachable") as exc_info:
            make_run_event_store(RunEventsConfig(backend="custom"), extensions=snapshot)
        assert isinstance(exc_info.value.__cause__, ConnectionError)

    def test_two_snapshots_resolve_independently(self):
        from deerflow.config.run_events_config import RunEventsConfig
        from deerflow.extensions import EMPTY_EXTENSIONS
        from deerflow.runtime.events.store import make_run_event_store

        store_a, store_b = MemoryRunEventStore(), MemoryRunEventStore()
        snapshot_a = _snapshot_with_store("custom", lambda cfg: store_a, source="a:install")
        snapshot_b = _snapshot_with_store("custom", lambda cfg: store_b, source="b:install")
        config = RunEventsConfig(backend="custom")

        assert make_run_event_store(config, extensions=snapshot_a) is store_a
        assert make_run_event_store(config, extensions=snapshot_b) is store_b
        with pytest.raises(ValueError, match="Unknown"):
            make_run_event_store(config, extensions=EMPTY_EXTENSIONS)
        # Built-ins never consult the snapshot.
        assert type(make_run_event_store(RunEventsConfig(backend="memory"), extensions=snapshot_a)) is MemoryRunEventStore


# -- JSONL-specific tests --


class TestJsonlRunEventStore:
    @pytest.mark.anyio
    @pytest.mark.parametrize("thread_id", ["", "thread.with.dot", "../escape", "x" * 65])
    async def test_rejects_noncanonical_thread_ids(self, tmp_path, thread_id):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        store = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        with pytest.raises(ValueError, match="Invalid thread_id"):
            await store.put(
                thread_id=thread_id,
                run_id="r1",
                event_type="human_message",
                category="message",
            )

    @pytest.mark.anyio
    async def test_basic_crud(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        r = await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message", content="hi")
        assert r["seq"] == 1
        messages = await s.list_messages("t1")
        assert len(messages) == 1

    @pytest.mark.anyio
    async def test_find_latest_ai_message_run_ids_contract(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        store = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await _assert_find_latest_ai_message_run_ids_contract(store, allow_empty_run_id=False)

    @pytest.mark.anyio
    async def test_find_latest_ai_message_run_ids_reads_thread_once_and_ignores_empty_run(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        store = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        events = [
            {
                "thread_id": "t1",
                "run_id": "valid-run",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"type": "ai", "id": "target"},
                "seq": 1,
            },
            {
                "thread_id": "t1",
                "run_id": "",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"type": "ai", "id": "target"},
                "seq": 2,
            },
        ]
        with patch.object(store, "_read_thread_events", return_value=events) as read_thread_events:
            assert await store.find_latest_ai_message_run_ids("t1", {"target"}, user_id=None) == {"target": "valid-run"}
        read_thread_events.assert_called_once_with("t1")

        with patch.object(store, "_read_thread_events", side_effect=AssertionError("empty input must not read")) as read_thread_events:
            assert await store.find_latest_ai_message_run_ids("t1", set()) == {}
        read_thread_events.assert_not_called()

    @pytest.mark.anyio
    async def test_put_if_absent_is_idempotent(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        first, created = await s.put_if_absent(thread_id="t1", run_id="r1", event_type="run.delivery", category="outputs", content={"presented": 2})
        duplicate, duplicate_created = await s.put_if_absent(thread_id="t1", run_id="r1", event_type="run.delivery", category="outputs", content={"presented": 0})

        assert created is True
        assert duplicate_created is False
        assert duplicate == first
        assert len(await s.list_events("t1", "r1", event_types=["run.delivery"])) == 1

    @pytest.mark.anyio
    async def test_file_at_correct_path(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        assert (tmp_path / "jsonl" / "threads" / "t1" / "runs" / "r1.jsonl").exists()

    @pytest.mark.anyio
    async def test_cross_run_messages(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await s.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        messages = await s.list_messages("t1")
        assert len(messages) == 2
        assert [m["seq"] for m in messages] == [1, 2]

    @pytest.mark.anyio
    async def test_delete_by_run(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await s.put(thread_id="t1", run_id="r1", event_type="human_message", category="message")
        await s.put(thread_id="t1", run_id="r2", event_type="human_message", category="message")
        c = await s.delete_by_run("t1", "r2")
        assert c == 1
        assert not (tmp_path / "jsonl" / "threads" / "t1" / "runs" / "r2.jsonl").exists()
        assert await s.count_messages("t1") == 1

    @pytest.mark.anyio
    @pytest.mark.parametrize("run_id", ["", "run.1", "a b", "../decoy"])
    async def test_unsafe_run_id_reads_as_an_absent_run(self, tmp_path, run_id):
        """A run ID no file can hold answers like the memory and DB stores' unknown run.

        Run-scoped routes pass the URL's ``run_id`` straight through, so raising
        here surfaced as a 500 instead of the empty result the other backends give.
        """
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await s.put(thread_id="t1", run_id="r1", event_type="ai_message", category="message")
        # ``../decoy`` would resolve here if the ID reached the filesystem.
        decoy = tmp_path / "jsonl" / "threads" / "t1" / "decoy.jsonl"
        decoy.write_text('{"seq": 9, "category": "message", "event_type": "ai_message"}\n', encoding="utf-8")

        assert await s.list_events("t1", run_id) == []
        assert await s.list_messages_by_run("t1", run_id) == []
        assert await s.get_last_visible_ai_seq_by_run("t1", [run_id, "r1"]) == {"r1": 1}
        assert await s.delete_by_run("t1", run_id) == 0
        assert decoy.exists()
        assert await s.count_messages("t1") == 1

    @pytest.mark.anyio
    async def test_unsafe_run_id_is_still_rejected_on_write(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        event = {"thread_id": "t1", "run_id": "run.1", "event_type": "ai_message", "category": "message"}

        with pytest.raises(ValueError, match="Invalid run_id"):
            await s.put(**event)
        with pytest.raises(ValueError, match="Invalid run_id"):
            await s.put_if_absent(**event)
        with pytest.raises(ValueError, match="Invalid run_id"):
            await s.put_batch([event])
        assert await s.count_messages("t1") == 0


class TestGetMessageSeqs:
    """Look up the thread-global seq of already-persisted messages by identity.

    A checkpoint carries no seq of its own and loses messages to summarization,
    so a client merging it with the seq-ordered thread feed cannot place a
    surviving old message (#4666). The seq already exists here, keyed by the
    message's identity; this exposes it without paging the whole feed.
    """

    @pytest.mark.anyio
    async def test_returns_seq_for_a_persisted_message(self, store):
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello"},
        )

        assert await store.get_message_seqs("t1", ["message:u1"]) == {"message:u1": 1}

    @pytest.mark.anyio
    async def test_a_tool_message_is_identified_by_its_message_id(self, store):
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.tool.result",
            category="message",
            content={"type": "tool", "id": "lc-abc", "tool_call_id": "call_1", "content": "OK"},
        )

        assert await store.get_message_seqs("t1", ["message:lc-abc"]) == {"message:lc-abc": 1}

    @pytest.mark.anyio
    async def test_the_injected_user_suffix_collapses_to_one_identity(self, store):
        """DynamicContextMiddleware re-keys the submitted turn ``X`` to ``X__user``.

        The feed stores the ``__user`` copy while a caller may ask under either
        spelling; both must resolve to the same row, or the very message this
        feature exists to place would be the one it cannot find.
        """
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1__user", "content": "hello"},
        )

        assert await store.get_message_seqs("t1", ["message:u1"]) == {"message:u1": 1}

    @pytest.mark.anyio
    async def test_unknown_identities_are_absent_rather_than_an_error(self, store):
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello"},
        )

        result = await store.get_message_seqs("t1", ["message:u1", "message:never-persisted"])

        assert result == {"message:u1": 1}

    @pytest.mark.anyio
    async def test_non_message_events_are_not_looked_up(self, store):
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="run.start",
            category="trace",
            content={"type": "human", "id": "u1"},
        )

        assert await store.get_message_seqs("t1", ["message:u1"]) == {}

    @pytest.mark.anyio
    async def test_lookup_is_scoped_to_the_thread(self, store):
        await store.put(
            thread_id="t2",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello"},
        )

        assert await store.get_message_seqs("t1", ["message:u1"]) == {}

    @pytest.mark.anyio
    async def test_an_empty_request_does_not_scan(self, store):
        assert await store.get_message_seqs("t1", []) == {}

    @pytest.mark.anyio
    async def test_a_replaced_message_keeps_its_first_seq(self, store):
        """A message re-persisted later must not jump to the tail of the feed."""
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello"},
        )
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello (edited)"},
        )

        assert await store.get_message_seqs("t1", ["message:u1"]) == {"message:u1": 1}

    @pytest.mark.anyio
    async def test_the_scan_stops_once_every_wanted_identity_is_resolved(self, store):
        """Rows past the last wanted seq can only lose the earliest-seq-wins
        tiebreak, so scanning them is busy-work — on `/state`/`/history` reads
        of long threads this lookup is the only one and the wanted set is
        typically tiny."""
        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hello"},
        )

        class _Tripwire(dict):
            def get(self, *_args, **_kwargs):
                raise AssertionError("scan continued past the row that resolved the last wanted identity")

        store._messages["t1"].append(_Tripwire())

        assert await store.get_message_seqs("t1", ["message:u1"]) == {"message:u1": 1}

    @pytest.mark.anyio
    async def test_jsonl_store_resolves_identities(self, tmp_path):
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        s = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        await s.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1__user", "content": "hello"},
        )
        await s.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.tool.result",
            category="message",
            content={"type": "tool", "id": "result-1", "tool_call_id": "call_1", "content": "OK"},
        )

        assert await s.get_message_seqs("t1", ["message:u1", "message:result-1"]) == {
            "message:u1": 1,
            "message:result-1": 2,
        }

    @pytest.mark.anyio
    async def test_db_store_resolves_identities(self, tmp_path):
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'seqs.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            s = DbRunEventStore(get_session_factory())
            await s.put(
                thread_id="t1",
                run_id="r1",
                event_type="llm.human.input",
                category="message",
                content={"type": "human", "id": "u1__user", "content": "hello"},
            )
            # A pre-serialized message can repeat a key. Python reads the last
            # id, so the first row for result-1 must win on both query paths.
            await s.put(
                thread_id="t1",
                run_id="r1",
                event_type="llm.tool.result",
                category="message",
                content='{"type":"tool","id":"old","id":"result-1","tool_call_id":"call_1"}',
                metadata={"content_is_json": True},
            )
            await s.put(
                thread_id="t1",
                run_id="r1",
                event_type="llm.tool.result",
                category="message",
                content={"type": "tool", "id": "result-1", "tool_call_id": "call_1", "content": "OK"},
            )
            await s.put(
                thread_id="t1",
                run_id="r1",
                event_type="run.start",
                category="trace",
                content={"type": "human", "id": "ignored"},
            )

            wanted = ["message:u1", "message:result-1", "message:ignored"] + [f"message:missing-{i}" for i in range(29)]
            for count in (31, 32):
                assert await s.get_message_seqs("t1", wanted[:count]) == {"message:u1": 1, "message:result-1": 2}
        finally:
            await close_engine()

    @pytest.mark.anyio
    @pytest.mark.parametrize("count", [2, 32])
    async def test_db_store_only_decodes_rows_that_can_match(self, tmp_path, monkeypatch, count):
        """Rows that cannot hold a wanted identity must not be fetched and
        JSON-decoded in Python.

        The ``content`` column carries full tool outputs, so on the long
        threads this lookup exists for (a `/state` or `/history` read of a
        compacted thread), decoding every message row is heavy I/O plus N
        JSON parses — and a wanted identity absent from the feed (a message
        still streaming) would defeat any early-exit and force exactly that
        full scan. The candidate rows are prefiltered in SQL instead."""
        import json as real_json
        from types import SimpleNamespace

        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store import db as db_module
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'seqs.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            s = DbRunEventStore(get_session_factory())
            await s.put(
                thread_id="t1",
                run_id="r1",
                event_type="llm.human.input",
                category="message",
                content={"type": "human", "id": "u1__user", "content": "hello"},
            )
            for i in range(3):
                await s.put(
                    thread_id="t1",
                    run_id="r1",
                    event_type="llm.ai.output",
                    category="message",
                    content={"type": "ai", "id": f"unrelated-{i}", "content": "big tool output " * 100},
                )

            decoded: list[str] = []

            def counting_loads(raw, *args, **kwargs):
                decoded.append(raw)
                return real_json.loads(raw, *args, **kwargs)

            monkeypatch.setattr(db_module, "json", SimpleNamespace(loads=counting_loads, dumps=real_json.dumps, JSONDecodeError=real_json.JSONDecodeError))

            # Missing ids prevent an early exit from masking a full scan.
            wanted = ["message:u1"] + [f"message:in-flight-{i}" for i in range(count - 1)]
            assert await s.get_message_seqs("t1", wanted) == {"message:u1": 1}
            assert len(decoded) == 1
        finally:
            await close_engine()

    @pytest.mark.anyio
    async def test_db_store_resolves_an_id_the_sql_prefilter_cannot_express(self, tmp_path):
        """Resolve both JSON-escaped ids and sets too large for a LIKE per id."""
        from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
        from deerflow.runtime.events.store.db import DbRunEventStore

        url = f"sqlite+aiosqlite:///{tmp_path / 'seqs.db'}"
        await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
        try:
            s = DbRunEventStore(get_session_factory())
            for content in (
                {"type": "human", "id": 'odd%wild"card', "content": "hello"},
                "plain text",
                '{"nested":' + "[" * 10_000 + "]" * 10_000 + "}",  # Too deep for the JSON decoder.
                {"type": "human", "id": "m0__user", "content": "first"},
                {"type": "human", "id": "m1023", "content": "last"},
                {"type": "human", "id": "m0", "content": "edited"},
                {"type": "human", "id": "m42", "content": "legacy", "additional_kwargs": {"score": float("nan")}},
            ):
                await s.put(thread_id="t1", run_id="r1", event_type="llm.human.input", category="message", content=content)
            assert await s.get_message_seqs("t1", ['message:odd%wild"card']) == {'message:odd%wild"card': 1}

            # One LIKE per checkpoint id would exceed SQLite's expression depth.
            wanted = [f"message:m{i}" for i in range(1024)]
            assert await s.get_message_seqs("t1", wanted) == {"message:m0": 4, "message:m1023": 5, "message:m42": 7}
        finally:
            await close_engine()


class TestAttachMessageSeq:
    """The one stamping expression shared by the worker's `_MessageSeqStamper`
    and the request-scoped `stamp_messages_with_seq` — a single helper so the
    two counterparts cannot silently diverge."""

    def test_attaches_the_seq_under_the_server_owned_key(self):
        from deerflow.runtime.events.message_identity import attach_message_seq

        stamped = attach_message_seq({"type": "human", "id": "u1"}, 7)

        assert stamped["additional_kwargs"] == {"deerflow_seq": 7}

    def test_existing_additional_kwargs_are_preserved(self):
        from deerflow.runtime.events.message_identity import attach_message_seq

        stamped = attach_message_seq({"type": "ai", "id": "a1", "additional_kwargs": {"run_id": "r1"}}, 3)

        assert stamped["additional_kwargs"] == {"run_id": "r1", "deerflow_seq": 3}

    def test_the_input_message_is_not_mutated(self):
        from deerflow.runtime.events.message_identity import attach_message_seq

        message = {"type": "human", "id": "u1", "additional_kwargs": {"run_id": "r1"}}

        attach_message_seq(message, 5)

        assert message["additional_kwargs"] == {"run_id": "r1"}


class TestStampMessagesWithSeq:
    """Attach the feed seq to an arbitrary list of checkpoint messages.

    The streaming path stamps `values` frames as they are published, but a
    client that merely opens a conversation never sees a frame: it reads the
    checkpoint over REST. Without a seq there, a summarization-rescued early
    turn has no absolute position and lands wherever the nearest anchor puts
    it (#4666), which is behind the newest question rather than at the head.
    """

    @pytest.mark.anyio
    async def test_stamps_a_persisted_message(self, store):
        from deerflow.runtime.events.message_seq import stamp_messages_with_seq

        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1__user", "content": "MARK-FIRST"},
        )

        stamped = await stamp_messages_with_seq(store, "t1", [{"type": "human", "id": "u1__user", "content": "MARK-FIRST"}])

        assert stamped[0]["additional_kwargs"]["deerflow_seq"] == 1

    @pytest.mark.anyio
    async def test_a_message_absent_from_the_feed_is_left_alone(self, store):
        from deerflow.runtime.events.message_seq import stamp_messages_with_seq

        messages = [{"type": "ai", "id": "not-persisted", "content": "…"}]

        stamped = await stamp_messages_with_seq(store, "t1", messages)

        assert "deerflow_seq" not in (stamped[0].get("additional_kwargs") or {})

    @pytest.mark.anyio
    async def test_the_input_list_is_not_mutated(self, store):
        from deerflow.runtime.events.message_seq import stamp_messages_with_seq

        await store.put(
            thread_id="t1",
            run_id="r1",
            event_type="llm.human.input",
            category="message",
            content={"type": "human", "id": "u1", "content": "hi"},
        )
        original = [{"type": "human", "id": "u1", "content": "hi"}]

        await stamp_messages_with_seq(store, "t1", original)

        assert original[0].get("additional_kwargs") is None

    @pytest.mark.anyio
    async def test_a_missing_store_returns_the_messages_unchanged(self):
        from deerflow.runtime.events.message_seq import stamp_messages_with_seq

        messages = [{"type": "human", "id": "u1", "content": "hi"}]

        assert await stamp_messages_with_seq(None, "t1", messages) == messages

    @pytest.mark.anyio
    async def test_a_failing_store_degrades_instead_of_raising(self, store):
        """Placement is an enhancement; a broken lookup must not fail the read."""
        from deerflow.runtime.events.message_seq import stamp_messages_with_seq

        class _Broken:
            async def get_message_seqs(self, *_args, **_kwargs):
                raise RuntimeError("feed unavailable")

        messages = [{"type": "human", "id": "u1", "content": "hi"}]

        assert await stamp_messages_with_seq(_Broken(), "t1", messages) == messages


# -- sequence allocation range --


async def _make_store_at_seq_watermark(backend: str, tmp_path, watermark: int):
    """Build a store whose next allocation starts at ``watermark + 1``."""
    if backend == "memory":
        event_store = MemoryRunEventStore()
        event_store._seq_counters["t1"] = watermark
        return event_store
    if backend == "jsonl":
        from deerflow.runtime.events.store.jsonl import JsonlRunEventStore

        event_store = JsonlRunEventStore(base_dir=tmp_path / "jsonl")
        path = tmp_path / "jsonl" / "threads" / "t1" / "runs" / ".seq-watermark"
        path.parent.mkdir(parents=True)
        path.write_text(str(watermark), encoding="utf-8")
        return event_store
    from deerflow.persistence.engine import get_session_factory, init_engine
    from deerflow.persistence.models.run_event import RunEventThreadSeqRow
    from deerflow.runtime.events.store.db import DbRunEventStore

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", sqlite_dir=str(tmp_path))
    session_factory = get_session_factory()
    async with session_factory() as session:
        session.add(RunEventThreadSeqRow(thread_id="t1", seq=watermark))
        await session.commit()
    return DbRunEventStore(session_factory)


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "jsonl", "db"])
@pytest.mark.parametrize("overflow_path", ["put", "put_batch", "put_if_absent"])
async def test_stores_reject_seq_allocation_past_max_event_seq(tmp_path, backend, overflow_path):
    from deerflow.constants import MAX_EVENT_SEQ
    from deerflow.runtime.events.store.base import RunEventSequenceExhaustedError

    event_store = await _make_store_at_seq_watermark(backend, tmp_path, MAX_EVENT_SEQ - 1)
    try:
        at_limit = await event_store.put(
            thread_id="t1",
            run_id="r1",
            event_type="human_message",
            category="message",
            content="at-limit",
        )
        assert at_limit["seq"] == MAX_EVENT_SEQ

        overflow = {
            "thread_id": "t1",
            "run_id": "r1",
            "event_type": "ai_message",
            "category": "message",
            "content": "overflow",
        }
        with pytest.raises(RunEventSequenceExhaustedError):
            if overflow_path == "put":
                await event_store.put(**overflow)
            elif overflow_path == "put_batch":
                await event_store.put_batch([overflow, {**overflow, "content": "overflow-2"}])
            else:
                await event_store.put_if_absent(**overflow)

        messages = await event_store.list_messages("t1", user_id=None)
        assert [message["seq"] for message in messages] == [MAX_EVENT_SEQ]
    finally:
        if backend == "db":
            from deerflow.persistence.engine import close_engine

            await close_engine()


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["memory", "jsonl", "db"])
async def test_stores_reject_batch_that_would_overrun_the_last_seq_slot(tmp_path, backend):
    from deerflow.constants import MAX_EVENT_SEQ
    from deerflow.runtime.events.store.base import RunEventSequenceExhaustedError

    event_store = await _make_store_at_seq_watermark(backend, tmp_path, MAX_EVENT_SEQ - 1)
    try:
        events = [
            {
                "thread_id": "t1",
                "run_id": "r1",
                "event_type": "ai_message",
                "category": "message",
                "content": f"batch-{index}",
            }
            for index in range(2)
        ]
        with pytest.raises(RunEventSequenceExhaustedError):
            await event_store.put_batch(events)

        assert await event_store.list_messages("t1", user_id=None) == []

        at_limit = await event_store.put(
            thread_id="t1",
            run_id="r1",
            event_type="human_message",
            category="message",
            content="at-limit",
        )
        assert at_limit["seq"] == MAX_EVENT_SEQ
    finally:
        if backend == "db":
            from deerflow.persistence.engine import close_engine

            await close_engine()
