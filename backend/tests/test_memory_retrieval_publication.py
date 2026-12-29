"""Completed fact edits must survive overlapping retrieval publications."""

import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
from deerflow.agents.memory.backends.deermem.deermem.core import storage as storage_module


def _make_pod(tmp_path: Path, index: str | None = None) -> DeerMem:
    config: dict[str, str] = {"storage_path": str(tmp_path / "home"), "token_counting": "char"}
    if index is not None:
        config["retrieval_index_path"] = str(tmp_path / index)
    return DeerMem(backend_config=config)


class _Workers:
    def __init__(self, *release_events: threading.Event) -> None:
        self._release_events = release_events
        self._threads: list[threading.Thread] = []
        self.errors: list[BaseException] = []

    def __enter__(self) -> "_Workers":
        return self

    def start(self, name: str, function: Callable[[], object]) -> threading.Thread:
        def body() -> None:
            try:
                function()
            except BaseException as exc:
                self.errors.append(exc)

        worker = threading.Thread(target=body, name=name, daemon=True)
        self._threads.append(worker)
        worker.start()
        return worker

    def join(self, worker: threading.Thread) -> None:
        worker.join(10)
        assert not worker.is_alive(), f"worker {worker.name!r} did not finish"

    def __exit__(self, *_exc: object) -> None:
        for event in self._release_events:
            event.set()
        for worker in self._threads:
            worker.join(10)
            assert not worker.is_alive(), f"worker {worker.name!r} did not finish during cleanup"


@pytest.mark.parametrize("publication", ["refresh", "install", "delta", "warmup"])
@pytest.mark.parametrize("mutation", ["delete", "update"])
def test_search_after_completed_write_ignores_stale_publication(tmp_path: Path, publication: str, mutation: str) -> None:
    scope = {"user_id": "alice", "agent_name": "agent-a"}
    at_old, allow_old = threading.Event(), threading.Event()
    at_freshness, allow_freshness = threading.Event(), threading.Event()
    installed, allow_publication, queried = threading.Event(), threading.Event(), threading.Event()
    full_rebuild = threading.Event()
    observed: list[dict] = []

    with closing(_make_pod(tmp_path, "index-a")) as pod_a, closing(_make_pod(tmp_path, "index-b")) as pod_b, _Workers(allow_old, allow_freshness, allow_publication) as workers:
        _, keep_id = pod_a.create_fact("alpha deployment remains", **scope)
        _, deleted_id = pod_a.create_fact("beta retired deployment", **scope)
        assert deleted_id and keep_id
        if publication == "warmup":
            # Lazy scoped search can serve before the background full warmup.
            assert [fact["id"] for fact in pod_a.search("beta", **scope)] == [deleted_id]
        else:
            assert pod_a.warm_retrieval()
        assert pod_b.warm_retrieval()
        real_load = pod_a._storage.load
        real_parse = storage_module._parse_listed_fact
        real_dispatch = pod_a._storage._dispatch_retrieval_notifications
        real_signature = pod_a._storage._scope_signature
        real_rebuild = pod_a._storage._retrieval.rebuild
        real_search = pod_a._storage._retrieval.search

        def held_load(*args, **kwargs):
            document = real_load(*args, **kwargs)
            if publication in {"refresh", "install"} and threading.current_thread().name == "old-publication":
                at_old.set()
                assert allow_old.wait(10), "stalled before old index install"
            return document

        def held_parse(*args, **kwargs):
            fact = real_parse(*args, **kwargs)
            if publication == "warmup" and threading.current_thread().name == "old-publication" and fact is not None and fact["id"] == deleted_id:
                at_old.set()
                assert allow_old.wait(10), "stalled after the full warmup read"
            return fact

        def warmup():
            assert pod_a.warm_retrieval()

        def held_dispatch(*args, **kwargs):
            if publication == "delta" and args[0] and threading.current_thread().name == "old-publication":
                at_old.set()
                assert allow_old.wait(10), "stalled before old delta dispatch"
            return real_dispatch(*args, **kwargs)

        def held_signature(*args, **kwargs):
            signature = real_signature(*args, **kwargs)
            if threading.current_thread().name == "target-search":
                at_freshness.set()
                assert allow_freshness.wait(10), "stalled after live signature read"
            return signature

        def held_rebuild(*args, **kwargs):
            if publication == "warmup" and threading.current_thread().name == "old-publication":
                assert kwargs["scopes"] is None
                assert any(fact["id"] == deleted_id for fact, _scope, _path in args[0])
                full_rebuild.set()
            real_rebuild(*args, **kwargs)
            if publication == "install" and threading.current_thread().name == "old-publication":
                installed.set()
                assert allow_publication.wait(10), "stalled after row installation"

        def observed_search(*args, **kwargs):
            results = real_search(*args, **kwargs)
            if threading.current_thread().name == "target-search":
                queried.set()
            return results

        with (
            patch.object(pod_a._storage, "load", side_effect=held_load),
            patch.object(storage_module, "_parse_listed_fact", side_effect=held_parse),
            patch.object(pod_a._storage, "_dispatch_retrieval_notifications", side_effect=held_dispatch),
            patch.object(pod_a._storage, "_scope_signature", side_effect=held_signature),
            patch.object(pod_a._storage._retrieval, "rebuild", side_effect=held_rebuild),
            patch.object(pod_a._storage._retrieval, "search", side_effect=observed_search),
        ):
            if publication == "warmup":
                stale = workers.start("old-publication", warmup)
            elif publication != "delta":
                pod_b.update_fact(keep_id, content="alpha current deployment", **scope)
                stale = workers.start("old-publication", lambda: pod_a.reload_memory(**scope))
            else:
                stale = workers.start("old-publication", lambda: pod_a.update_fact(deleted_id, content="beta delayed older update", **scope))
            assert at_old.wait(10)
            # The public peer write completes, then A demonstrably sees it.
            if mutation == "delete":
                pod_b.delete_fact(deleted_id, **scope)
            else:
                pod_b.update_fact(deleted_id, content="gamma replacement deployment", **scope)
            assert pod_a.search("beta", **scope) == []
            target = workers.start("target-search", lambda: observed.extend(pod_a.search("alpha OR beta", **scope)))
            assert at_freshness.wait(10)
            allow_old.set()
            if publication == "install":
                assert installed.wait(10)
                allow_freshness.set()
                assert queried.wait(10)
                allow_publication.set()
            else:
                workers.join(stale)
                allow_freshness.set()
            workers.join(stale)
            workers.join(target)
        assert not workers.errors
        assert at_old.is_set() and at_freshness.is_set(), "both scheduling gates must fire"
        if publication == "warmup":
            assert full_rebuild.is_set(), "the raced warmup must install a full index snapshot"
        canonical = pod_a._storage.get_fact(deleted_id, **scope)
        if mutation == "delete":
            assert canonical is None
        else:
            assert canonical["content"] == "gamma replacement deployment"
        subsequent = pod_a.search("beta", **scope)
        assert subsequent == []
        assert [fact["id"] for fact in pod_a.search("alpha", **scope)] == [keep_id]
        if mutation == "update":
            assert [fact["id"] for fact in pod_a.search("gamma", **scope)] == [deleted_id]
        assert [fact["id"] for fact in observed] == [keep_id]


@pytest.mark.parametrize("mutation", ["delete", "update"])
def test_search_during_an_unpublished_delta_uses_canonical_facts(tmp_path: Path, mutation: str) -> None:
    scope = {"user_id": "alice", "agent_name": "agent-a"}
    before, allow_mutation = threading.Event(), threading.Event()
    after, allow_publication = threading.Event(), threading.Event()
    with closing(_make_pod(tmp_path, "index-a")) as pod_a, closing(_make_pod(tmp_path, "index-b")) as pod_b, _Workers(allow_mutation, allow_publication) as workers:
        _, fact_id = pod_a.create_fact("beta old deployment", **scope)
        assert fact_id and pod_a.warm_retrieval() and pod_b.warm_retrieval()
        real_upsert = pod_a._storage._retrieval.upsert

        def held_upsert(*args, **kwargs):
            before.set()
            assert allow_mutation.wait(10), "stalled before adapter mutation"
            real_upsert(*args, **kwargs)
            after.set()
            assert allow_publication.wait(10), "stalled before signature publication"

        with patch.object(pod_a._storage._retrieval, "upsert", side_effect=held_upsert):
            worker = workers.start("pending-delta", lambda: pod_a.update_fact(fact_id, content="beta pending old deployment", **scope))
            assert before.wait(10)
            if mutation == "delete":
                pod_b.delete_fact(fact_id, **scope)
            else:
                pod_b.update_fact(fact_id, content="gamma replacement deployment", **scope)
            assert pod_a.search("beta", **scope) == []
            allow_mutation.set()
            assert after.wait(10)
            # The stale row is now installed, but its dispatcher cannot finish.
            # This search must skip doomed FTS queries and finish with canonical data.
            with patch.object(pod_a._storage._retrieval, "search", wraps=pod_a._storage._retrieval.search) as search_spy:
                observed = pod_a.search("beta", **scope)
                if mutation == "update":
                    assert [fact["id"] for fact in pod_a.search("gamma", **scope)] == [fact_id]
                assert search_spy.call_count == 0
            allow_publication.set()
            workers.join(worker)
        assert not workers.errors
        assert before.is_set() and after.is_set()
        assert observed == [], "an in-flight old delta was mistaken for the fresh index"


@pytest.mark.parametrize("user_id,agent_name", [("alice", "agent-b"), ("bob", "agent-a")])
def test_pending_notification_does_not_degrade_another_scope(tmp_path: Path, user_id: str, agent_name: str) -> None:
    scope = {"user_id": user_id, "agent_name": agent_name}
    entered, release = threading.Event(), threading.Event()
    with closing(_make_pod(tmp_path)) as memory, _Workers(release) as workers:
        _, pending_id = memory.create_fact("beta source deployment", user_id="alice", agent_name="agent-a")
        _, wanted_id = memory.create_fact("alpha target deployment", **scope)
        assert pending_id and wanted_id and memory.warm_retrieval()
        real_upsert = memory._storage._retrieval.upsert

        def held_upsert(*args, **kwargs):
            real_upsert(*args, **kwargs)
            entered.set()
            assert release.wait(10), "stalled before notification publication"

        with patch.object(memory._storage._retrieval, "upsert", side_effect=held_upsert):
            worker = workers.start("pending-other-scope", lambda: memory.update_fact(pending_id, content="beta changed deployment", user_id="alice", agent_name="agent-a"))
            assert entered.wait(10)
            # An advanced FTS query has no literal substring match, so this
            # also detects an unnecessary fallback caused by the other scope.
            assert [fact["id"] for fact in memory.search("alpha OR omega", **scope)] == [wanted_id]
            release.set()
            workers.join(worker)
        assert not workers.errors
