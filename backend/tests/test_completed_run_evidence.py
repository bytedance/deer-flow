from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError, asdict
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from deerflow_extension_api import EvidenceLimits
from langchain_core.messages import ToolMessage
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.persistence.base import Base
from deerflow.persistence.models.run_event import RunEventRow
from deerflow.persistence.run.model import CompletedRunSnapshotRow, RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal


@pytest_asyncio.fixture
async def evidence(tmp_path):
    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    events = DbRunEventStore(sf)
    runs = RunRepository(sf)
    reader = HostCompletedRunEvidenceReader(runs, events, plugin_id="test", owner_ids=frozenset({"alice"}))
    yield sf, events, runs, reader
    await engine.dispose()


async def put_run(runs, run_id="r", *, owner="alice", status="success", **kwargs):
    await runs.put(run_id, thread_id=f"t-{run_id}", user_id=owner, assistant_id="routing-alias", evidence_agent_id="stable-agent", status=status, **kwargs)


async def put_event(events, run_id="r", content="hello", owner="alice"):
    return await events.put_batch([dict(thread_id=f"t-{run_id}", run_id=run_id, user_id=owner, event_type="test", category="message", content=content)])


def page_bytes(page):
    return len(json.dumps(asdict(page), ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.asyncio
async def test_source_fence_metadata_has_explicit_accessors(evidence):
    sf, _events, runs, reader = evidence
    await put_run(runs)
    snapshot = await reader.get_snapshot(thread_id="t-r", run_id="r")
    async with sf() as session:
        run = await session.scalar(select(RunRow).where(RunRow.run_id == "r"))
    assert len(reader.scope_digest) == 64
    assert reader.revision_for_run(run) == snapshot.evidence_revision


@pytest.mark.asyncio
async def test_new_giant_digest_has_constant_read_queries(evidence):
    sf, events, runs, reader = evidence
    await put_run(runs)
    content = "x" * (16 * 1024 * 1024)
    await put_event(events, content=content)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    queries = []
    engine = sf.kw["bind"].sync_engine

    def track(_conn, _cursor, statement, _parameters, _context, _many):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        page = await reader.read_events(snapshot_ref=snap.snapshot_ref)
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert page.items[0].content_sha256 == hashlib.sha256(content.encode()).hexdigest()
    assert len(queries) <= 6


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [[1024 * 1024 + 1], [600 * 1024, 600 * 1024]])
async def test_legacy_digest_budget_is_cumulative_and_never_trusts_metadata(evidence, sizes):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs)
    async with sf() as session:
        session.add_all([RunEventRow(thread_id="t-r", run_id="r", user_id="alice", event_type="test", category="message", content="x" * size, event_metadata={"content_sha256": "fake"}, seq=i + 1) for i, size in enumerate(sizes)])
        await session.commit()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    queries = []
    engine = sf.kw["bind"].sync_engine

    def track(_conn, _cursor, statement, _parameters, _context, _many):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        with pytest.raises(HostCapabilityError, match="LIMIT_EXCEEDED"):
            await reader.read_events(snapshot_ref=snap.snapshot_ref)
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert len(queries) <= 72


@pytest.mark.asyncio
async def test_deferred_legacy_event_uses_next_pages_digest_budget(evidence):
    sf, _, runs, reader = evidence
    await put_run(runs)
    bodies = ["a" * (600 * 1024), "b" * (600 * 1024)]
    async with sf() as session:
        session.add_all([RunEventRow(thread_id="t-r", run_id="r", user_id="alice", event_type="test", category="message", content=body, seq=i) for i, body in enumerate(bodies, 1)])
        await session.commit()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    limits = EvidenceLimits(max_bytes=1024 * 1024)
    first = await reader.read_events(snapshot_ref=snap.snapshot_ref, limits=limits)
    assert first.has_more and first.next_cursor
    second = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=first.next_cursor, limits=limits)
    assert not second.has_more
    for page, body in zip((first, second), bodies, strict=True):
        (item,) = page.items
        assert not item.truncated and json.loads(item.content_json) == body
        assert item.content_sha256 == hashlib.sha256(body.encode()).hexdigest()
        assert page_bytes(page) <= limits.max_bytes


@pytest.mark.asyncio
async def test_legacy_digest_within_budget_is_exact(evidence):
    sf, events, runs, reader = evidence
    await put_run(runs)
    content = "中\x00" * 10000
    async with sf() as session:
        session.add(RunEventRow(thread_id="t-r", run_id="r", user_id="alice", event_type="test", category="message", content=content, seq=1))
        await session.commit()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    page = await reader.read_events(snapshot_ref=snap.snapshot_ref, limits=EvidenceLimits(max_bytes=1024))
    assert page.items[0].content_sha256 == hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.asyncio
async def test_legacy_digest_deadline_interrupts_query_wait(evidence, monkeypatch):
    import asyncio

    from deerflow_extension_api.host_capabilities import HostCapabilityError
    from sqlalchemy.ext.asyncio import AsyncSession

    from deerflow.extensions import completed_run_evidence as module

    sf, events, runs, reader = evidence
    await put_run(runs)
    async with sf() as session:
        session.add(RunEventRow(thread_id="t-r", run_id="r", user_id="alice", event_type="test", category="message", content="x" * (300 * 1024), seq=1))
        await session.commit()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    clock = iter([0, 1.999])
    monkeypatch.setattr(module, "monotonic", lambda: next(clock))
    original = AsyncSession.scalar

    async def delayed(session, statement, *args, **kwargs):
        if "substr(" in str(statement):
            await asyncio.sleep(0.02)
        return await original(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", delayed)
    with pytest.raises(HostCapabilityError, match="LIMIT_EXCEEDED.*deadline"):
        await reader.read_events(snapshot_ref=snap.snapshot_ref)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["put", "put_batch", "put_if_absent"])
async def test_ingestion_digest_is_of_persisted_truncated_serialization(evidence, method):
    sf, events, runs, reader = evidence
    payload = dict(thread_id="t-r", run_id="r", event_type="test", category="trace", content={"text": "中" * 20000})
    if method == "put_batch":
        await events.put_batch([payload])
    else:
        await getattr(events, method)(**payload)
    async with sf() as session:
        row = await session.scalar(select(RunEventRow))
        assert getattr(row, "content_sha256", None) == hashlib.sha256(row.content.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_thread_snapshot_cleanup_locks_runs_in_prior_statement(evidence):
    sf, events, runs, reader = evidence
    await put_run(runs)
    await reader.get_snapshot(thread_id="t-r", run_id="r")
    statements = []
    engine = sf.kw["bind"].sync_engine

    def track(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        await runs.delete_by_thread("t-r", user_id="alice")
    finally:
        event.remove(engine, "before_cursor_execute", track)
    lock_indices = [i for i, statement in enumerate(statements) if statement.startswith("SELECT") and "runs.run_id" in statement]
    assert lock_indices, "run locks must be acquired in their own statement"
    cleanup_index = next(i for i, statement in enumerate(statements) if statement.startswith("DELETE FROM completed_run_snapshots"))
    assert lock_indices[0] < cleanup_index


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["run", "thread", "run_events", "thread_events"])
async def test_snapshot_cleanup_is_owner_scoped(evidence, operation):
    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    sf, events, runs, reader = evidence
    await put_run(runs)
    await runs.put("b", thread_id="t-r", user_id="bob", status="success")
    bob = HostCompletedRunEvidenceReader(runs, events, plugin_id="test", owner_ids={"bob"})
    alice_snapshot = await reader.get_snapshot(thread_id="t-r", run_id="r")
    bob_snapshot = await bob.get_snapshot(thread_id="t-r", run_id="b")

    async def remove(owner):
        if operation == "run":
            await runs.delete("r", user_id=owner)
        elif operation == "thread":
            await runs.delete_by_thread("t-r", user_id=owner)
        elif operation == "run_events":
            await events.delete_by_run("t-r", "r", user_id=owner)
        else:
            await events.delete_by_thread("t-r", user_id=owner)

    await remove("mallory")
    async with sf() as session:
        assert set(await session.scalars(select(CompletedRunSnapshotRow.snapshot_ref))) == {alice_snapshot.snapshot_ref, bob_snapshot.snapshot_ref}
    await remove("alice")
    async with sf() as session:
        assert set(await session.scalars(select(CompletedRunSnapshotRow.snapshot_ref))) == {bob_snapshot.snapshot_ref}


def test_new_dtos_detach_mutable_constructor_sequences():
    from deerflow_extension_api.completed_run_evidence import CompletedRunEventPage, CompletedRunSnapshot

    notes = ["limited"]
    items = []
    snapshot = CompletedRunSnapshot(coverage_limits=notes, skill_observations=notes)
    page = CompletedRunEventPage(items=items)
    notes.append("changed")
    items.append("changed")
    assert snapshot.coverage_limits == ("limited",)
    assert snapshot.skill_observations == ("limited",)
    assert page.items == ()


@pytest.mark.asyncio
async def test_scope_filters_before_pagination_and_cursor_binds_plugin(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    sf, events, runs, reader = evidence
    await put_run(runs, "other", owner="bob")
    await put_run(runs, "a")
    await put_run(runs, "b")
    first = await reader.list_changed_runs(cursor=None, limit=1)
    assert [r.run_id for r in first.items] == ["a"]
    assert first.has_more
    await runs.update_model_name("a", "changed")
    second = await reader.list_changed_runs(cursor=first.next_cursor, limit=10)
    assert [r.run_id for r in second.items] == ["b", "a"]
    peer = HostCompletedRunEvidenceReader(runs, events, plugin_id="other", owner_ids={"alice"})
    with pytest.raises(HostCapabilityError, match="INVALID_CURSOR"):
        await peer.list_changed_runs(cursor=first.next_cursor, limit=1)
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.get_snapshot(thread_id="t-other", run_id="other")


@pytest.mark.parametrize("owners", [None, set(), {None}, {"*"}, {""}])
def test_explicit_owner_scope_is_required(owners):
    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    with pytest.raises(ValueError):
        HostCompletedRunEvidenceReader(None, MemoryRunEventStore(), plugin_id="test", owner_ids=owners)


@pytest.mark.asyncio
async def test_unsupported_is_explicit():
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    reader = HostCompletedRunEvidenceReader(None, MemoryRunEventStore(), plugin_id="test", owner_ids={"alice"})
    with pytest.raises(HostCapabilityError, match="UNSUPPORTED"):
        await reader.list_changed_runs(cursor=None, limit=1)


@pytest.mark.asyncio
async def test_snapshot_fixed_boundaries_and_retention_invalidation(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs)
    await put_event(events, content={"text": "first"})
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.owner_id == "alice"
    assert snap.agent_id == "stable-agent"
    assert snap.origin == "unknown"
    assert snap.status == "success"
    assert snap.seal_state == "partial"
    assert snap.coverage == "lead-journal-v1"
    assert snap.coverage_limits
    assert snap.event_count == 1
    assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).snapshot_ref == snap.snapshot_ref
    late = await put_event(events, content="late")
    page = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None)
    assert len(page.items) == 1
    assert not page.has_more
    assert json.loads(page.items[0].content_json) == {"text": "first"}
    with pytest.raises(FrozenInstanceError):
        snap.owner_id = "bob"
    await events.delete_by_run("t-r", "r", user_id="alice")
    # Reopen the store to ensure deletion preserved the durable sequence floor.
    replacement = await put_event(DbRunEventStore(sf), content="replacement")
    assert replacement[0]["seq"] > late[0]["seq"]
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None)


@pytest.mark.asyncio
async def test_every_page_reauthorizes_current_owner(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs)
    await put_event(events)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    async with sf() as session:
        await session.execute(update(RunRow).where(RunRow.run_id == "r").values(user_id="bob"))
        await session.commit()
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None)


@pytest.mark.asyncio
async def test_internal_resolver_rechecks_current_retention_without_reading_events(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert await reader.resolve_snapshot(snap.snapshot_ref) == snap
    await events.delete_by_run("t-r", "r", user_id="alice")
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.resolve_snapshot(snap.snapshot_ref)


async def seal_tool_results(evidence, messages):
    _, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker", lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
    journal = RunJournal("r", "t-r", events, user_id="alice")
    try:
        for message in messages:
            journal.on_tool_end(message, run_id=message.tool_call_id)
        assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=await journal.finish_evidence())
    finally:
        await journal.close()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.seal_state == "sealed"
    return reader, snap.snapshot_ref


@pytest.mark.asyncio
async def test_structured_tool_result_fits_after_json_compaction(evidence):
    message = ToolMessage(content="failed", status="error", tool_call_id="call", artifact={"data": [0] * 90000})
    reader, ref = await seal_tool_results(evidence, [message])
    page = await reader.read_events(snapshot_ref=ref)
    larger = await reader.read_events(snapshot_ref=ref, limits=EvidenceLimits(max_bytes=512 * 1024))
    (item,) = page.items
    assert page_bytes(page) <= EvidenceLimits().max_bytes < item.content_bytes
    assert not item.truncated and not page.has_more
    assert page == larger
    result = json.loads(item.content_json)
    assert result["status"] == "error" and result["artifact"] == message.artifact


@pytest.mark.asyncio
async def test_sealed_tool_results_match_single_event_reads(evidence):
    statuses = ["success", "error"] * 3
    reader, ref = await seal_tool_results(evidence, [ToolMessage(content="x" * 96000, status=status, tool_call_id=str(i)) for i, status in enumerate(statuses)])

    async def read_all(limits):
        cursor, items = None, []
        for _ in statuses:
            page = await reader.read_events(snapshot_ref=ref, cursor=cursor, limits=limits)
            assert page.items and page_bytes(page) <= limits.max_bytes
            items.extend(page.items)
            if not page.has_more:
                return items
            assert page.next_cursor and page.next_cursor != cursor
            cursor = page.next_cursor
        pytest.fail("reader did not finish within one page per event")

    results = await read_all(EvidenceLimits())
    assert results == await read_all(EvidenceLimits(max_events=1))
    assert [json.loads(item.content_json)["status"] for item in results] == statuses


@pytest.mark.asyncio
async def test_event_pages_preserve_structured_results_across_byte_boundary(evidence):
    _, events, runs, reader = evidence
    await put_run(runs)
    results = [{"status": status, "content": "x" * size} for status, size in (("success", 1000), ("success", 1400), ("error", 2400))]
    for result in results:
        await put_event(events, content=result)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    limits = EvidenceLimits(max_bytes=4096)
    first = await reader.read_events(snapshot_ref=snap.snapshot_ref, limits=limits)
    assert first.has_more and first.next_cursor
    second = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=first.next_cursor, limits=limits)
    assert not second.has_more
    assert [[item.seq for item in page.items] for page in (first, second)] == [[1, 2], [3]]
    assert max(page_bytes(first), page_bytes(second)) <= limits.max_bytes
    items = first.items + second.items
    assert not any(item.truncated for item in items)
    assert [json.loads(item.content_json) for item in items] == results

    # The final page encodes has_more as false, one byte longer than true.
    tight = EvidenceLimits(max_bytes=page_bytes(second) - 1)
    preview = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=first.next_cursor, limits=tight)
    assert preview.items[0].truncated and not preview.has_more
    assert page_bytes(preview) <= tight.max_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["巨大" * 100000, '"' * 1500], ids=["giant", "json-escaping"])
async def test_giant_event_preview_fits_envelope_and_advances(evidence, content):
    sf, events, runs, reader = evidence
    await put_run(runs)
    await put_event(events, content=content)
    await put_event(events, content="last")
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    limits = EvidenceLimits(max_events=1, max_bytes=4096)
    first = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None, limits=limits)
    assert first.has_more
    assert first.items[0].truncated
    assert json.loads(first.items[0].content_json) == content.encode()[:128].decode(errors="ignore")
    assert first.items[0].content_bytes == len(content.encode())
    assert len(first.items[0].content_sha256) == 64
    assert page_bytes(first) <= limits.max_bytes
    second = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=first.next_cursor, limits=limits)
    assert json.loads(second.items[0].content_json) == "last"
    assert not second.has_more


@pytest.mark.asyncio
async def test_content_hash_and_body_preserve_embedded_null(evidence):
    import hashlib

    sf, events, runs, reader = evidence
    await put_run(runs)
    content = "before\x00after"
    await put_event(events, content=content)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    page = await reader.read_events(snapshot_ref=snap.snapshot_ref)
    assert json.loads(page.items[0].content_json) == content
    assert page.items[0].content_sha256 == hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("skills_root", ["/mnt/skills", "/mnt/custom/skills"])
async def test_observed_skills_survive_restart_and_event_truncation(evidence, skills_root):
    from types import SimpleNamespace

    from deerflow_extension_api import EvidenceLimits
    from langchain_core.messages import ToolMessage

    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.skills_config import SkillsConfig
    from deerflow.extensions.completed_run_evidence import HostCompletedRunEvidenceReader

    sf, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker")
    journal = RunJournal("r", "t-r", events, user_id="alice")
    config = AppConfig(sandbox=SandboxConfig(use="test"), skills=SkillsConfig(container_path=skills_root))
    read = ToolErrorHandlingMiddleware(app_config=config)
    budget = ToolOutputBudgetMiddleware.from_app_config(config)

    def load(path, content):
        request = SimpleNamespace(tool_call={"name": "read_file", "id": "read", "args": {"path": path}}, runtime=SimpleNamespace(context={"__run_journal": journal}))
        return budget.wrap_tool_call(request, lambda inner: read.wrap_tool_call(inner, lambda _: ToolMessage(content=content, tool_call_id="read")))

    try:
        load(f"{skills_root}/public/example/SKILL.md", "# Public")
        load(f"{skills_root}/custom/a/custom/nested/SKILL.md", "# Nested file")
        load(f"{skills_root}/custom/missing/SKILL.md", "Error: file missing")
        load(f"{skills_root}/custom/report/SKILL.md", "---\nname: misleading-name\n---\n# Private instructions")
        load(f"{skills_root}/custom/report/SKILL.md", "# Repeated read")
        load(f"{skills_root}/custom/analysis/SKILL.md", "# Analyze")
        journal.record_middleware("test", name="test", hook="test", action="test", changes={"payload": "a" * 5000})
        pending = await reader.get_snapshot(thread_id="t-r", run_id="r")
        assert pending.skill_observations == ()
        receipt = await journal.finish_evidence()
        load(f"{skills_root}/custom/late/SKILL.md", "# Late")
        assert (await journal.finish_evidence()) == receipt
    finally:
        await journal.close()

    assert not await runs.seal_evidence("r", owner_worker_id="other", receipt=receipt)
    assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    assert "evidence_skill_observations" not in await runs.get("r", user_id="alice")
    await sf.kw["bind"].dispose()
    restarted = HostCompletedRunEvidenceReader(RunRepository(sf), DbRunEventStore(sf), plugin_id="test", owner_ids={"alice"})
    snap = await restarted.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.seal_state == "sealed"
    assert snap.skill_observations == ("report", "analysis")
    assert snap == await reader.get_snapshot(thread_id="t-r", run_id="r")
    page = await restarted.read_events(snapshot_ref=snap.snapshot_ref, limits=EvidenceLimits(max_bytes=1024))
    assert page.items[0].truncated
    assert "Private instructions" not in json.dumps(asdict(snap))


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
async def test_same_scope_upgrade_preserves_old_snapshot_and_exposes_sealed_skills(evidence, observed):
    from deerflow_extension_api.completed_run_evidence import CompletedRunSnapshot
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs, status="waiting_for_input", owner_worker_id="worker")
    await put_event(events)
    journal = RunJournal("r", "t-r", events, user_id="alice")
    try:
        if observed:
            journal.record_skill_usage({"category": "custom", "path": "/mnt/skills/custom/report/SKILL.md", "content": "body", "activation": "slash"})
        receipt = await journal.finish_evidence()
        assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    finally:
        await journal.close()

    # The previous reader cached an empty projection even when a new worker sealed names.
    async with sf.begin() as session:
        run = await session.get(RunRow, "r")
        revision = reader.revision_for_run(run)
        legacy = CompletedRunSnapshot(
            snapshot_ref="legacy",
            evidence_revision=revision,
            retention_revision=receipt.retention_revision,
            thread_id="t-r",
            run_id="r",
            owner_id="alice",
            agent_id=run.evidence_agent_id,
            origin=run.evidence_origin or "unknown",
            status=run.status,
            seal_state="sealed",
            upper_event_seq=receipt.upper_event_seq,
            event_count=receipt.event_count,
        )
        session.add(CompletedRunSnapshotRow(snapshot_ref=legacy.snapshot_ref, run_id="r", scope_digest=reader.scope_digest, evidence_revision=revision, retention_revision=legacy.retention_revision, snapshot_json=asdict(legacy)))

    current = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert current.evidence_revision == legacy.evidence_revision
    assert current.skill_observations == (("report",) if observed else ())
    assert (current.snapshot_ref != legacy.snapshot_ref) == observed
    assert await reader.get_snapshot(thread_id="t-r", run_id="r") == current
    assert await reader.resolve_snapshot(legacy.snapshot_ref) == legacy
    old_page = await reader.read_events(snapshot_ref=legacy.snapshot_ref)
    new_page = await reader.read_events(snapshot_ref=current.snapshot_ref)
    assert old_page.items == new_page.items and len(old_page.items) == 1

    await events.delete_by_run("t-r", "r", user_id="alice")
    for ref in {legacy.snapshot_ref, current.snapshot_ref}:
        with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
            await reader.resolve_snapshot(ref)
    async with sf() as session:
        assert await session.scalar(select(RunRow.evidence_skill_observations.is_(None)).where(RunRow.run_id == "r"))


@pytest.mark.asyncio
async def test_skill_observations_are_owner_bound_and_revoked_on_deletion(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker")
    await put_event(events, content="Referenced /mnt/skills/custom/unloaded/SKILL.md")
    for owner in ("bob", "alice"):
        journal = RunJournal("r", "t-r", events, user_id=owner)
        try:
            for index in range(70):
                journal.record_skill_usage({"category": "custom", "path": f"/workspace/custom/item-{index}/SKILL.md", "content": "body"}, skills_root="/workspace")
            receipt = await journal.finish_evidence()
        finally:
            await journal.close()
        assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt) == (owner == "alice")
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.skill_observations == tuple(f"item-{i}" for i in range(64))
    await events.delete_by_run("t-r", "r", user_id="alice")
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.read_events(snapshot_ref=snap.snapshot_ref)
    assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).skill_observations == ()
    async with sf() as session:
        assert (await session.get(RunRow, "r")).evidence_skill_observations is None


@pytest.mark.asyncio
async def test_only_recorded_custom_loads_count_without_a_final_message(evidence):
    _, events, runs, reader = evidence
    await put_run(runs, status="waiting_for_input", owner_worker_id="worker")
    await put_event(events, content={"additional_kwargs": {"skill_usages": [{"name": "unloaded"}]}})
    journal = RunJournal("r", "t-r", events, user_id="alice")
    try:
        for category, name in [("public", "shared"), ("custom", "not_valid"), ("custom", "x" * 65), ("custom", "translate")]:
            journal.record_skill_usage({"category": category, "path": f"/mnt/skills/{category}/{name}/SKILL.md", "content": "body", "activation": "slash"})
        receipt = await journal.finish_evidence()
        assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    finally:
        await journal.close()
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.skill_observations == ("translate",)


@pytest.mark.asyncio
async def test_seal_requires_drain_and_current_owner(evidence, run_lease_clock):
    sf, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker", lease_expires_at=(run_lease_clock.current + timedelta(minutes=5)).isoformat())
    completed = await runs.get("r", user_id="alice")
    run_lease_clock.current += timedelta(seconds=10)
    journal = RunJournal("r", "t-r", events, user_id="alice")
    journal.record_middleware("test", name="test", hook="test", action="test", changes={})
    receipt = await journal.finish_evidence()
    assert not journal._closed
    journal.record_middleware("late", name="late", hook="late", action="late", changes={})
    assert await runs.seal_evidence("r", owner_worker_id="wrong", receipt=receipt) is False
    assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt) is True
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.seal_state == "sealed"
    assert snap.event_count == 1
    assert snap.upper_event_seq == 1
    await journal.close()
    sealed = await runs.get("r", user_id="alice")
    assert sealed["change_seq"] > completed["change_seq"]
    assert sealed["evidence_revision"] != completed["evidence_revision"]
    assert sealed["updated_at"] == completed["updated_at"]


@pytest.mark.asyncio
async def test_partial_evidence_preserves_completion_time(evidence, run_lease_clock):
    _, _, runs, _ = evidence
    await put_run(runs, owner_worker_id="worker")
    completed = await runs.get("r", user_id="alice")
    run_lease_clock.current += timedelta(minutes=1)
    assert await runs.mark_evidence_partial("r", owner_worker_id="worker", error="drain failed")
    partial = await runs.get("r", user_id="alice")
    assert partial["evidence_seal_state"] == "partial"
    assert partial["evidence_seal_error"] == "drain failed"
    assert partial["change_seq"] > completed["change_seq"]
    assert partial["evidence_revision"] != completed["evidence_revision"]
    assert partial["updated_at"] == completed["updated_at"]


@pytest.mark.asyncio
async def test_waiting_for_input_run_seals_drained_evidence(evidence):
    _sf, events, runs, reader = evidence
    await put_run(
        runs,
        status="waiting_for_input",
        owner_worker_id="worker",
        lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    )
    journal = RunJournal("r", "t-r", events, user_id="alice")
    journal.record_middleware("hitl", name="hitl", hook="after_model", action="pause", changes={})
    receipt = await journal.finish_evidence()

    assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt) is True
    snapshot = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snapshot.status == "waiting_for_input"
    assert snapshot.seal_state == "sealed"
    assert snapshot.event_count == 1
    await journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("heartbeat", [True, False])
async def test_answered_ack_lets_paused_worker_finish_committed_terminal(evidence, run_lease_clock, heartbeat):
    import asyncio
    from contextlib import suppress

    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.events.terminal import confirm_terminal_event

    _sf, events, runs, reader = evidence
    manager = RunManager(
        store=runs,
        worker_id="owner",
        run_ownership_config=RunOwnershipConfig(heartbeat_enabled=heartbeat, lease_seconds=30, grace_seconds=0),
    )
    paused = await manager.create_or_reject(
        "t-answered",
        user_id="alice",
        metadata={"hitl_approval": {"request_id": "approval-1"}},
        evidence_origin="interactive",
        evidence_agent_id="lead_agent",
    )
    await manager.set_status(paused.run_id, RunStatus.waiting_for_input)
    journal = RunJournal(paused.run_id, paused.thread_id, events, user_id="alice")
    journal.record_middleware("hitl", name="hitl", hook="after_model", action="pause", changes={})
    original_put_if_absent = events.put_if_absent
    terminal_committed, release_terminal = asyncio.Event(), asyncio.Event()

    async def commit_then_hold_terminal(*args, **kwargs):
        result = await original_put_if_absent(*args, **kwargs)
        terminal_committed.set()
        await release_terminal.wait()
        return result

    async def finalize_paused_worker():
        status = manager.terminal_event_status(paused)
        assert status == RunStatus.waiting_for_input.value

        async def confirm_terminal():
            confirmation = await confirm_terminal_event(
                events,
                thread_id=paused.thread_id,
                run_id=paused.run_id,
                status=status,
                user_id=paused.user_id,
                authorized=lambda: manager.terminal_event_status(paused) == status,
            )
            assert confirmation.confirmed

        receipt = await journal.finish_evidence(before_receipt=confirm_terminal)
        assert receipt is not None
        assert await manager.seal_completed_evidence(paused.run_id, receipt) is True
        await manager.update_run_completion(paused.run_id, status=status, total_tokens=17, message_count=2)

    events.put_if_absent = commit_then_hold_terminal
    worker = asyncio.create_task(finalize_paused_worker())
    paused.task = worker
    try:
        await asyncio.wait_for(terminal_committed.wait(), 10)
        answer = await manager.mark_approval_answered(paused.thread_id)
        assert answer is not None
        assert paused.status == RunStatus.success
        run_lease_clock.current += timedelta(seconds=5)
        release_terminal.set()
        await asyncio.wait_for(worker, 1)
    finally:
        release_terminal.set()
        if not worker.done():
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        events.put_if_absent = original_put_if_absent
        await journal.close()

    assert manager.terminal_event_status(paused) == RunStatus.success.value
    snapshot = await reader.get_snapshot(thread_id=paused.thread_id, run_id=paused.run_id)
    assert snapshot.status == RunStatus.success.value
    assert snapshot.seal_state == "sealed"
    answered = await runs.get(paused.run_id, user_id="alice")
    assert answered["total_tokens"] == 17
    assert answered["message_count"] == 2
    # Failed worker attachment must still be able to restore this exact answer.
    assert answered["updated_at"] == answer.answered_updated_at
    assert await manager.restore_approval_answer(answer)
    assert (await runs.get(paused.run_id, user_id="alice"))["status"] == "waiting_for_input"


@pytest.mark.asyncio
async def test_proven_not_committed_flush_never_issues_seal_and_close_can_retry():
    from deerflow.runtime.events.store.base import RunEventStoreNotCommittedError

    class FailingStore(MemoryRunEventStore):
        fail = True

        async def put_batch(self, events):
            if self.fail:
                raise RunEventStoreNotCommittedError("write failed")
            return await super().put_batch(events)

    store = FailingStore()
    journal = RunJournal("r", "t", store)
    journal.record_middleware("test", name="test", hook="test", action="test", changes={})
    with pytest.raises(RuntimeError, match="write failed"):
        await journal.finish_evidence()
    assert not journal._closed
    assert journal._buffer
    store.fail = False
    await journal.close()
    assert journal._closed
    assert len(await store.list_events("t", "r")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "error", "interrupted", "timeout"])
async def test_legacy_terminal_run_is_partial_even_with_delivery(evidence, status):
    sf, events, runs, reader = evidence
    await put_run(runs, status=status)
    async with sf() as session:
        await session.execute(update(RunRow).where(RunRow.run_id == "r").values(evidence_seal_state=None))
        await session.commit()
    await events.put(thread_id="t-r", run_id="r", event_type="run.delivery", category="outputs", content={})
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert snap.status == status
    assert snap.seal_state == "partial"


@pytest.mark.asyncio
async def test_admission_origin_survives_hydration_and_ignores_metadata(evidence):
    from deerflow.runtime.runs.manager import RunManager

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs)
    first = await manager.create_or_reject("t", "stable", user_id="alice", evidence_origin="interactive", metadata={"evidence_origin": "scheduled"})
    row = await runs.get(first.run_id, user_id="alice")
    assert row["evidence_origin"] == "interactive"
    assert manager._record_from_store(row).evidence_origin == "interactive"
    with pytest.raises(ValueError, match="origin"):
        await manager.create("bad", user_id="alice", evidence_origin="untrusted")


@pytest.mark.asyncio
async def test_expired_lease_cannot_seal(evidence):
    sf, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker", lease_expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    journal = RunJournal("r", "t-r", events)
    receipt = await journal.finish_evidence()
    assert not await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).seal_state != "sealed"
    await journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "error", "interrupted", "timeout", "waiting_for_input"])
async def test_unsealed_crash_recovery_advances_discovery(evidence, status):
    from deerflow.runtime.runs.manager import RunManager

    sf, events, runs, reader = evidence
    expired = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    await put_run(runs, "crash", status=status, owner_worker_id="dead", lease_expires_at=expired)
    await put_run(runs, "live", owner_worker_id="live", lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
    before = await reader.list_changed_runs()
    await RunManager(store=runs).reconcile_orphaned_inflight_runs(error="owner died")
    row = await runs.get("crash", user_id="alice")
    assert row["status"] == status
    assert row["evidence_seal_state"] == "partial"
    assert row["evidence_seal_error"]
    assert (await runs.get("live", user_id="alice"))["evidence_seal_state"] == "pending"
    changes = await reader.list_changed_runs(cursor=before.next_cursor)
    assert [item.run_id for item in changes.items] == ["crash"]


@pytest.mark.asyncio
async def test_jsonl_startup_recovery_preserves_completed_run_duration(evidence, tmp_path, run_lease_clock):
    from app.gateway.routers.thread_runs import compute_run_durations
    from deerflow.runtime.events.store.jsonl import JsonlRunEventStore
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent
    from deerflow.runtime.stream_bridge import MemoryStreamBridge

    _, _, runs, _ = evidence
    events = JsonlRunEventStore(tmp_path)
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create_or_reject("thread", user_id="alice")

    class Agent:
        async def astream(self, *args, **kwargs):
            run_lease_clock.current += timedelta(seconds=35)
            yield {"messages": []}

    await run_agent(MemoryStreamBridge(), manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={})
    completed = await runs.get(record.run_id, user_id="alice")
    assert completed["status"] == "success"
    assert completed["evidence_seal_state"] == "pending"
    assert compute_run_durations([record]) == {record.run_id: 35}
    assert completed["updated_at"] == run_lease_clock.current.isoformat()

    run_lease_clock.current += timedelta(hours=2)
    restarted = RunManager(store=runs, event_store=JsonlRunEventStore(tmp_path))
    await restarted.reconcile_orphaned_inflight_runs(error="Gateway restarted")
    recovered = await runs.get(record.run_id, user_id="alice")
    assert recovered["status"] == "success"
    assert recovered["evidence_seal_state"] == "partial"
    assert recovered["change_seq"] > completed["change_seq"]
    assert recovered["evidence_revision"] != completed["evidence_revision"]
    assert compute_run_durations(await restarted.list_by_thread("thread", user_id="alice")) == {record.run_id: 35}
    assert recovered["updated_at"] == completed["updated_at"]


@pytest.mark.asyncio
async def test_startup_recovers_more_than_one_evidence_batch(evidence):
    from deerflow.runtime.runs.manager import RunManager

    sf, events, runs, reader = evidence
    async with sf() as session:
        session.add_all([RunRow(run_id=f"crash-{i}", thread_id=f"t-{i}", user_id="alice", status="success", evidence_seal_state="pending") for i in range(201)])
        await session.commit()
    await RunManager(store=runs).reconcile_orphaned_inflight_runs(error="owner died")
    changes = await reader.list_changed_runs(limit=500)
    assert len(changes.items) == 201
    async with sf() as session:
        from sqlalchemy import func, select

        assert await session.scalar(select(func.count()).select_from(RunRow).where(RunRow.evidence_seal_state == "pending")) == 0


@pytest.mark.asyncio
async def test_terminal_unsealed_recovery_keeps_live_local_finalization(evidence):
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.schemas import RunStatus

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs)
    record = await manager.create("t-local", user_id="alice")
    await manager.set_status(record.run_id, RunStatus.success)
    await manager.set_finalizing(record.run_id, True)
    await put_run(runs, "crashed-without-lease")
    await manager.reconcile_orphaned_inflight_runs(error="owner died")
    assert (await runs.get(record.run_id, user_id="alice"))["evidence_seal_state"] == "pending"
    assert (await runs.get("crashed-without-lease", user_id="alice"))["evidence_seal_state"] == "partial"


@pytest.mark.asyncio
async def test_queued_input_dispatch_preserves_sealed_run_duration(evidence, run_lease_clock):
    from app.gateway.routers.thread_runs import compute_run_durations
    from deerflow.runtime.runs.inputs import RunInputs
    from deerflow.runtime.runs.manager import RunManager

    _, events, runs, _ = evidence
    await put_run(runs, status="pending", owner_worker_id="worker")
    run_lease_clock.current += timedelta(seconds=1)
    assert await runs.start_run("r")
    assert (await runs.get("r", user_id="alice"))["updated_at"] == run_lease_clock.current.isoformat()
    inputs = RunInputs(runs, "r", "alice")
    await inputs.submit("q", "Follow up", "queue")
    await put_event(events)
    run_lease_clock.current += timedelta(seconds=4)
    await runs.update_run_progress("r", message_count=1)
    assert (await runs.get("r", user_id="alice"))["updated_at"] == run_lease_clock.current.isoformat()
    run_lease_clock.current += timedelta(seconds=30)
    assert await runs.update_run_completion("r", status="success")
    completed_at = run_lease_clock.current
    run_lease_clock.current += timedelta(seconds=5)
    receipt = await events.evidence_receipt("t-r", "r")
    assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    sealed = await runs.get("r", user_id="alice")
    assert sealed["updated_at"] == completed_at.isoformat()

    run_lease_clock.current = completed_at + timedelta(hours=2)
    assert (await inputs.claim("q"))["status"] == "dispatching"
    await inputs.dispatched("q", "next-run")
    dispatched = await runs.get("r", user_id="alice")
    assert dispatched["run_inputs"]["items"][0]["run_id"] == "next-run"
    assert dispatched["change_seq"] == sealed["change_seq"]
    assert dispatched["evidence_seal_state"] == "sealed"
    assert compute_run_durations(await RunManager(store=runs).list_by_thread("t-r", user_id="alice")) == {"r": 35}
    assert dispatched["updated_at"] == sealed["updated_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["run", "thread"])
async def test_event_deletion_preserves_completion_time(evidence, run_lease_clock, scope):
    _, events, runs, _ = evidence
    await put_run(runs, owner_worker_id="worker")
    await put_event(events)
    receipt = await events.evidence_receipt("t-r", "r")
    assert await runs.seal_evidence("r", owner_worker_id="worker", receipt=receipt)
    sealed = await runs.get("r", user_id="alice")
    run_lease_clock.current += timedelta(days=1)
    if scope == "run":
        assert await events.delete_by_run("t-r", "r", user_id="alice") == 1
    else:
        assert await events.delete_by_thread("t-r", user_id="alice") == 1
    invalidated = await runs.get("r", user_id="alice")
    assert invalidated["producer_state"] == "revoked"
    assert invalidated["evidence_seal_state"] == "partial"
    assert invalidated["evidence_retention_revision"] == sealed["evidence_retention_revision"] + 1
    assert invalidated["change_seq"] > sealed["change_seq"]
    assert invalidated["updated_at"] == sealed["updated_at"]


@pytest.mark.asyncio
async def test_thread_delete_invalidates_even_empty_snapshot(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs)
    snap = await reader.get_snapshot(thread_id="t-r", run_id="r")
    await events.delete_by_thread("t-r", user_id="alice")
    with pytest.raises(HostCapabilityError, match="NOT_FOUND"):
        await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "interrupted"])
async def test_worker_seals_after_completion_hook_before_end(evidence, outcome):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("worker-thread", "stable-agent", user_id="alice")
    captured = []

    class Agent:
        async def astream(self, graph_input, config=None, **kwargs):
            captured.append(config["context"]["__run_journal"])
            if outcome == "error":
                raise RuntimeError("agent failure")
            if outcome == "interrupted":
                record.abort_event.set()
            yield {"messages": []}

    async def completion_hook(record):
        captured[0].record_middleware("completion", name="completion", hook="stop", action="done", changes={})

    async def end(run_id):
        snap = await reader.get_snapshot(thread_id=record.thread_id, run_id=run_id)
        assert snap.seal_state == "sealed"
        page = await reader.read_events(snapshot_ref=snap.snapshot_ref, cursor=None)
        assert "middleware:completion" in {e.event_type for e in page.items}

    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=end, cleanup=AsyncMock())
    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events, on_run_completed=completion_hook), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={})
    assert record.status.value == outcome
    assert captured[0]._closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subtasks", "write_outcomes", "producer_state"),
    [
        pytest.param(1, ["lost_ack"], "open", id="committed-but-unconfirmed"),
        pytest.param(1, ["rejected"] * 2, "open", id="retry-pending"),
        pytest.param(3, ["rejected"] * 3, "open", id="retries-exhausted"),
        pytest.param(1, ["rejected", "success"], "closed", id="retry-confirmed"),
    ],
)
async def test_worker_closes_producer_only_after_subagent_writes_are_confirmed(evidence, monkeypatch, subtasks, write_outcomes, producer_state):
    from deerflow.runtime.events.store.base import RunEventStoreNotCommittedError
    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent
    from deerflow.runtime.stream_bridge import MemoryStreamBridge

    _, events, runs, _ = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("worker-thread", user_id="alice")
    bridge = MemoryStreamBridge()
    put_batch = events.put_batch
    attempts = 0

    async def write(batch):
        nonlocal attempts
        if batch[0]["event_type"] != "subagent.end":
            return await put_batch(batch)
        attempts += 1
        outcome = write_outcomes[attempts - 1]
        if outcome == "rejected":
            raise RunEventStoreNotCommittedError("rejected before commit")
        rows = await put_batch(batch)
        if outcome == "lost_ack":
            raise OSError("lost acknowledgement after commit")
        return rows

    class Agent:
        async def astream(self, *args, **kwargs):
            for i in range(subtasks):
                yield "custom", {"type": "task_completed", "task_id": f"child-{i}", "result": "done"}
            yield "values", {"messages": []}

    monkeypatch.setattr(events, "put_batch", write)
    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={}, stream_modes=["custom", "values"])

    assert attempts == len(write_outcomes)
    row = await runs.get(record.run_id, user_id="alice")
    assert row["producer_state"] == producer_state
    assert row["status"] == "success"
    assert row["evidence_seal_state"] == "sealed"
    streamed = [event async for event in bridge.subscribe(record.run_id)]
    assert streamed[-1].event == "__end__"


@pytest.mark.asyncio
async def test_seal_failure_does_not_change_business_success(evidence, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("worker-thread", "stable-agent", user_id="alice")
    failure = AsyncMock(side_effect=RuntimeError("seal database unavailable"))
    monkeypatch.setattr(runs, "seal_evidence", failure)

    class Agent:
        async def astream(self, *args, **kwargs):
            yield {"messages": []}

    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={})
    failure.assert_awaited_once()
    assert record.status.value == "success"
    bridge.publish_end.assert_awaited_once()
    row = await runs.get(record.run_id, user_id="alice")
    assert row["evidence_seal_state"] == "partial"
    assert row["evidence_seal_error"]


@pytest.mark.asyncio
async def test_seal_cancellation_is_deferred_until_after_end(evidence, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("cancel-seal", user_id="alice")

    class Agent:
        async def astream(self, *args, **kwargs):
            yield {"messages": []}

    monkeypatch.setattr(RunJournal, "finish_evidence", AsyncMock(side_effect=asyncio.CancelledError()))
    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={})
    assert record.status.value == "success"
    assert not record.finalizing
    bridge.publish_end.assert_awaited_once()
    row = await runs.get(record.run_id, user_id="alice")
    assert row["evidence_seal_state"] == "partial"


@pytest.mark.asyncio
async def test_host_cancellation_drains_durable_evidence_seal(evidence, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    _sf, events, runs, reader = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("cancel-durable-seal", user_id="alice")
    entered, release = asyncio.Event(), asyncio.Event()
    original_seal = runs.seal_evidence
    journals = []

    async def gated_seal(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_seal(*args, **kwargs)

    seal = AsyncMock(side_effect=gated_seal)
    monkeypatch.setattr(runs, "seal_evidence", seal)

    class Agent:
        async def astream(self, graph_input, config=None, **kwargs):
            journals.append(config["context"]["__run_journal"])
            yield {"messages": []}

        async def aget_state(self, _config):
            return SimpleNamespace(values={"messages": []})

    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    worker = asyncio.create_task(run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={}))
    record.task = worker
    try:
        await asyncio.wait_for(entered.wait(), 5)
        worker.cancel("first host cancellation")
        await asyncio.sleep(0)
        for _ in range(3):
            worker.cancel("repeated host cancellation")
            await asyncio.sleep(0)
        assert not worker.done()
        assert not journals[0]._closed
        bridge.publish_end.assert_not_awaited()
        release.set()
        done, _pending = await asyncio.wait({worker}, timeout=5)
        assert done, "worker did not finish after the seal write was released"
        with pytest.raises(asyncio.CancelledError, match="first host cancellation"):
            await worker
        seal.assert_awaited_once()
        snapshot = await reader.get_snapshot(thread_id=record.thread_id, run_id=record.run_id)
        assert snapshot.seal_state == "sealed"
        assert snapshot.status == "success"
        assert journals[0]._closed
        assert not record.finalizing
        bridge.publish_end.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_graph_assembly_failure_has_partial_coverage(evidence):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from deerflow.runtime.runs.manager import RunManager
    from deerflow.runtime.runs.worker import RunContext, run_agent

    sf, events, runs, reader = evidence
    manager = RunManager(store=runs, event_store=events)
    record = await manager.create("preflight", user_id="alice")

    def fail(**kwargs):
        raise RuntimeError("assembly failed")

    bridge = SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())
    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events), agent_factory=fail, graph_input={}, config={})
    snap = await reader.get_snapshot(thread_id=record.thread_id, run_id=record.run_id)
    assert snap.status == "error"
    assert snap.seal_state == "partial"
    assert "execution" in snap.seal_error


def test_migration_is_additive_current_chain():
    from alembic.script import ScriptDirectory

    from deerflow.persistence.bootstrap import _MIGRATIONS_DIR

    script = ScriptDirectory(str(_MIGRATIONS_DIR))
    rev = script.get_revision("0045_completed_run_evidence")
    assert rev.down_revision == "0044_channel_runtime_configs"


@pytest.mark.asyncio
async def test_cancelled_background_flush_cannot_silently_seal_an_empty_tail(evidence):
    import asyncio

    sf, events, runs, reader = evidence
    await put_run(runs, owner_worker_id="worker")
    original = events.put_batch
    entered = asyncio.Event()

    async def blocked(batch):
        entered.set()
        await asyncio.Event().wait()

    events.put_batch = blocked
    journal = RunJournal("r", "t-r", events, user_id="alice", flush_threshold=1)
    journal.record_middleware("test", name="test", hook="test", action="test", changes={})
    await entered.wait()
    pending = tuple(journal._owned_writes)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    events.put_batch = original
    with pytest.raises(RuntimeError, match="unknown durable outcome"):
        await journal.finish_evidence()
    assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).seal_state != "sealed"
    assert not await events.list_events("t-r", "r", user_id="alice")
    await journal.close(flush=False)


@pytest.mark.asyncio
async def test_cancelled_flush_before_first_execution_cannot_seal_an_empty_tail(evidence):
    import asyncio

    sf, events, runs, reader = evidence
    await put_run(runs)
    journal = RunJournal("r", "t-r", events, user_id="alice", flush_threshold=1)
    journal.record_middleware("test", name="test", hook="test", action="test", changes={})
    pending = tuple(journal._owned_writes)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    with pytest.raises(RuntimeError, match="unknown durable outcome"):
        await journal.finish_evidence()
    assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).seal_state != "sealed"
    assert not await events.list_events("t-r", "r", user_id="alice")
    await journal.close(flush=False)


@pytest.mark.asyncio
async def test_already_admitted_cross_thread_callback_survives_stop(evidence):
    import threading

    sf, events, runs, reader = evidence
    await put_run(runs)
    journal = RunJournal("r", "t-r", events, user_id="alice")
    thread = threading.Thread(target=lambda: journal.record_middleware("accepted", name="accepted", hook="test", action="test", changes={}))
    thread.start()
    thread.join()
    receipt = await journal.finish_evidence()
    assert receipt.event_count == 1
    assert not journal._closed
    journal.record_middleware("rejected", name="rejected", hook="test", action="test", changes={})
    await journal.close()
    assert len(await events.list_events("t-r", "r", user_id="alice")) == 1


@pytest.mark.asyncio
async def test_lifecycle_transition_invalidates_pending_snapshot(evidence):
    from deerflow_extension_api.host_capabilities import HostCapabilityError

    sf, events, runs, reader = evidence
    await put_run(runs, status="running")
    pending = await reader.get_snapshot(thread_id="t-r", run_id="r")
    await runs.update_status("r", "error")
    terminal = await reader.get_snapshot(thread_id="t-r", run_id="r")
    assert terminal.status == "error"
    assert terminal.seal_state == "partial"
    assert terminal.evidence_revision != pending.evidence_revision
    with pytest.raises(HostCapabilityError, match="EVIDENCE_EXPIRED"):
        await reader.read_events(snapshot_ref=pending.snapshot_ref)


def test_skill_observation_upgrade_preserves_existing_runs_and_downgrades(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect, text

    from deerflow.persistence.bootstrap import _get_alembic_config

    engine = create_engine(f"sqlite:///{tmp_path / 'observations.db'}")
    previous = "0073_run_final_output"
    current = "0074_skill_observations"
    try:
        config = _get_alembic_config(engine)
        config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'observations.db'}")
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            conn.execute(RunRow.__table__.insert().values(run_id="old", thread_id="thread", user_id="alice", status="success"))
        command.stamp(config, previous)
        # A fresh database already has the column. A normal upgrade adds it.
        command.upgrade(config, current)
        command.downgrade(config, previous)
        assert "evidence_skill_observations" not in {c["name"] for c in inspect(engine).get_columns("runs")}
        command.upgrade(config, current)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT run_id, evidence_skill_observations FROM runs")).one() == ("old", None)
    finally:
        engine.dispose()


def test_migration_upgrades_real_sqlite_and_preserves_legacy_partial(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect, text

    from deerflow.persistence.bootstrap import _get_alembic_config

    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
        conn.execute(RunRow.__table__.insert().values(run_id="old", thread_id="thread", user_id="alice", status="success"))
        conn.execute(text("INSERT INTO channel_runtime_configs VALUES ('telegram', 'synthetic-ciphertext', 0, 7, 1.0)"))
        conn.execute(text("DROP TABLE completed_run_snapshots"))
        conn.execute(RunEventRow.__table__.insert().values(thread_id="thread", run_id="old", user_id="alice", event_type="test", category="message", content="legacy", seq=1))
        conn.execute(text("ALTER TABLE run_events DROP COLUMN content_sha256"))
        for name in ("evidence_origin", "evidence_agent_id", "evidence_seal_state", "evidence_seal_error", "evidence_revision", "evidence_upper_seq", "evidence_event_count", "evidence_retention_revision"):
            conn.execute(text(f"ALTER TABLE runs DROP COLUMN {name}"))
    config = _get_alembic_config(engine)
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    command.stamp(config, "0044_channel_runtime_configs")
    command.upgrade(config, "0045_completed_run_evidence")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT evidence_seal_state, evidence_revision, evidence_retention_revision FROM runs WHERE run_id='old'")).one()
        assert tuple(row) == (None, None, 0)
        assert conn.scalar(text("SELECT content_sha256 FROM run_events WHERE run_id='old'")) is None
        assert "completed_run_snapshots" in inspect(conn).get_table_names()
        assert conn.execute(text("SELECT config_ciphertext, version FROM channel_runtime_configs WHERE provider='telegram'")).one() == ("synthetic-ciphertext", 7)
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, 2001, True, 1.5])
async def test_changed_run_page_rejects_invalid_limits(evidence, limit):
    _sf, _events, runs, reader = evidence
    await put_run(runs)
    with pytest.raises(ValueError, match="max_events"):
        await reader.list_changed_runs(limit=limit)


@pytest.mark.asyncio
async def test_changed_run_page_uses_validated_limit(evidence, monkeypatch):
    from deerflow_extension_api import EvidenceLimits

    _sf, _events, runs, reader = evidence
    for run_id in ("a", "b", "c"):
        await put_run(runs, run_id)

    def bounded_limits(*, max_events):
        return EvidenceLimits(max_events=min(max_events, 1))

    # Exercise a tighter host policy without changing the public hard limit.
    monkeypatch.setattr("deerflow.extensions.completed_run_evidence.EvidenceLimits", bounded_limits)
    first = await reader.list_changed_runs(limit=100)
    assert [row.run_id for row in first.items] == ["a"]
    assert first.has_more
    second = await reader.list_changed_runs(cursor=first.next_cursor, limit=100)
    assert [row.run_id for row in second.items] == ["b"]


@pytest.mark.asyncio
async def test_normal_close_stops_evidence_producers_before_draining(evidence):
    import asyncio

    sf, events, runs, reader = evidence
    await put_run(runs)
    entered, release = asyncio.Event(), asyncio.Event()
    original = events.put_batch

    async def blocked(batch):
        entered.set()
        await release.wait()
        return await original(batch)

    events.put_batch = blocked
    journal = RunJournal("r", "t-r", events, user_id="alice")
    journal.record_middleware("accepted", name="accepted", hook="test", action="test", changes={})
    closing = asyncio.create_task(journal.close())
    try:
        await entered.wait()
        journal.record_middleware("late", name="late", hook="test", action="test", changes={})
    finally:
        release.set()
        await closing
    rows = await events.list_events("t-r", "r", user_id="alice")
    assert len(rows) == 1
    assert rows[0]["event_type"] == "middleware:accepted"


@pytest.mark.asyncio
async def test_commit_then_error_never_replays_or_issues_evidence_receipt(evidence):
    sf, events, runs, reader = evidence
    await put_run(runs)
    original = events.put_batch
    calls = 0

    async def commit_then_error(batch):
        nonlocal calls
        calls += 1
        await original(batch)
        raise OSError("acknowledgement lost")

    events.put_batch = commit_then_error
    journal = RunJournal("r", "t-r", events, user_id="alice")
    journal.record_middleware("accepted", name="accepted", hook="test", action="test", changes={})
    try:
        with pytest.raises(OSError, match="acknowledgement lost"):
            await journal.finish_evidence()
        with pytest.raises(RuntimeError, match="unknown durable outcome"):
            await journal.finish_evidence()
        assert calls == 1
        assert len(await events.list_events("t-r", "r", user_id="alice")) == 1
        assert (await reader.get_snapshot(thread_id="t-r", run_id="r")).seal_state != "sealed"
    finally:
        await journal.close(flush=False)


@pytest.mark.asyncio
async def test_force_close_during_receipt_cannot_return_confirmed_bounds(evidence, monkeypatch):
    import asyncio

    _sf, events, runs, _reader = evidence
    await put_run(runs)
    journal = RunJournal("r", "t-r", events, user_id="alice")
    entered, release = asyncio.Event(), asyncio.Event()
    original = events.evidence_receipt

    async def held_receipt(*args):
        receipt = await original(*args)
        entered.set()
        await release.wait()
        return receipt

    monkeypatch.setattr(events, "evidence_receipt", held_receipt)
    finish = asyncio.create_task(journal.finish_evidence())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await journal.close(flush=False)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(finish, return_exceptions=True), timeout=5)
    with pytest.raises(RuntimeError, match="force-closed"):
        finish.result()


@pytest.mark.asyncio
async def test_normal_close_waits_for_terminal_confirmation_before_detach(evidence):
    import asyncio

    _sf, events, runs, _reader = evidence
    await put_run(runs)
    journal = RunJournal("r", "t-r", events, user_id="alice")
    journal.record_middleware("accepted", name="accepted", hook="end", action="done", changes={})
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def confirm_tail():
        entered.set()
        await release.wait()
        assert not journal._closed
        await events.put_if_absent(thread_id="t-r", run_id="r", event_type="test.tail", category="trace", user_id="alice")

    async def close():
        closing.set()
        await journal.close()

    finish = asyncio.create_task(journal.finish_evidence(before_receipt=confirm_tail))
    close_task = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        close_task = asyncio.create_task(close())
        await asyncio.wait_for(closing.wait(), timeout=5)
        assert not close_task.done()
        assert not journal._closed
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(finish, *([close_task] if close_task else []), return_exceptions=True), timeout=5)
    receipt = finish.result()
    close_task.result()
    assert receipt.event_count == 2
    assert receipt.upper_event_seq == 2
    assert journal._closed
