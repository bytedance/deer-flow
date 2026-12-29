"""Tests for Session thread resolution (id-or-title) and lifecycle."""

from deerflow.tui.cli import LaunchPlan
from deerflow.tui.session import Session


class _Client:
    def __init__(self, threads):
        self._threads = threads

    def list_threads(self, limit=10, *, sort_by="created_at"):
        return {"thread_list": self._threads}


def _session(threads):
    return Session(client=_Client(threads))


THREADS = [
    {"thread_id": "thread-aaaa", "title": "Bug triage"},
    {"thread_id": "thread-bbbb", "title": "Write docs"},
]


def test_resolve_ref_matches_id():
    assert _session(THREADS).resolve_ref("thread-bbbb") == "thread-bbbb"


def test_resolve_ref_matches_title():
    assert _session(THREADS).resolve_ref("Bug triage") == "thread-aaaa"


def test_resolve_ref_unknown_falls_back_to_literal_id():
    assert _session(THREADS).resolve_ref("brand-new-id") == "brand-new-id"


def test_resolve_thread_resolves_title_from_plan():
    plan = LaunchPlan(mode="tui", thread_id="Write docs")
    assert _session(THREADS).resolve_thread(plan) == "thread-bbbb"


def test_resolve_thread_continue_returns_most_recent():
    plan = LaunchPlan(mode="tui", continue_recent=True)
    assert _session(THREADS).resolve_thread(plan) == "thread-aaaa"


def test_close_is_a_noop_without_a_loop():
    # Headless sessions have no persistence loop; close() must be safe.
    _session(THREADS).close()


def test_close_stops_the_background_loop():
    from deerflow.tui.persistence import ThreadMetaWriter, _LoopThread

    loop = _LoopThread()
    session = Session(client=_Client(THREADS), writer=ThreadMetaWriter(loop, None), _loop=loop)
    session.close()
    assert session._loop is None
    session.close()  # idempotent


class _CollisionClient(_Client):
    def has_thread(self, thread_id):
        return thread_id == "thread-target"


def test_resolve_ref_prefers_an_exact_id_over_a_newer_title_collision():
    session = Session(client=_CollisionClient([{"thread_id": "thread-newer", "title": "thread-target"}]))

    assert session.resolve_ref("thread-target") == "thread-target"


def test_resolve_ref_checks_the_checkpointer_outside_the_recent_title_window():
    from _thread_checkpoint_helpers import make_saver, put_thread
    from langgraph.checkpoint.base import empty_checkpoint

    from deerflow.client import DeerFlowClient

    def put_exact_title(saver, thread_id, ts, title):
        checkpoint = empty_checkpoint()
        checkpoint["ts"] = ts
        checkpoint["channel_values"] = {"title": title}
        checkpoint["channel_versions"] = {"title": 1}
        saver.put({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}, checkpoint, {"source": "loop", "step": 0, "parents": {}}, {"title": 1})

    with make_saver("sqlite") as saver:
        put_thread(saver, "thread-target", ["2023-01-01T10:00:00Z"], title="Target")
        for index in range(100):
            put_thread(saver, f"thread-filler-{index:03d}", [f"2023-02-01T10:{index % 60:02d}:00Z"], title=f"Filler {index}")
        put_exact_title(saver, "thread-collision", "2023-03-01T10:00:00Z", "thread-target")
        # Target is the oldest by creation but the most recently active thread.
        put_thread(saver, "thread-target", ["2023-04-01T10:00:00Z"], title="Target")
        client = DeerFlowClient.__new__(DeerFlowClient)
        client._checkpointer = saver

        assert Session(client=client).resolve_ref("thread-target") == "thread-target"


class _ActivityOrderedClient:
    def list_threads(self, limit=10, *, sort_by="created_at"):
        if sort_by == "updated_at":
            return {"thread_list": [{"thread_id": "thread-old-created", "title": "Old chat"}]}
        return {"thread_list": [{"thread_id": "thread-newer", "title": "Newer chat"}]}


def test_resolve_ref_searches_titles_in_recent_activity_order():
    session = Session(client=_ActivityOrderedClient())

    assert session.resolve_ref("Old chat") == "thread-old-created"


def test_resolve_ref_finds_a_title_on_an_old_thread_with_recent_activity():
    from _thread_checkpoint_helpers import make_saver, put_thread

    from deerflow.client import DeerFlowClient

    with make_saver("sqlite") as saver:
        put_thread(saver, "thread-old", ["2023-01-01T10:00:00Z"], title="Old chat")
        for index in range(100):
            put_thread(saver, f"thread-filler-{index:03d}", [f"2023-02-01T10:{index % 60:02d}:00Z"], title=f"Filler {index}")
        # Oldest by creation, but the most recently active thread.
        put_thread(saver, "thread-old", ["2023-03-01T10:00:00Z"], title="Old chat")
        client = DeerFlowClient.__new__(DeerFlowClient)
        client._checkpointer = saver

        assert Session(client=client).resolve_ref("Old chat #0") == "thread-old"


def test_recent_threads_uses_recent_activity_order():
    session = Session(client=_ActivityOrderedClient())

    assert session.recent_threads(limit=1) == [{"thread_id": "thread-old-created", "title": "Old chat"}]
