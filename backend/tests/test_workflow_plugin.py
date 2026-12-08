"""Script workflows through the public extension loader and an isolated JS worker."""

import asyncio
import copy
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio
from deerflow_extension_api import AgentRun, AgentRunError, ExtensionPrincipal
from deerflow_extension_api.plugins import ActionContext
from support.workflow_runs import Runs, context
from test_extension_agent_runs import host as _host_fixture
from test_extension_agent_runs import runtime as _runtime_fixture

from deerflow.extensions.loader import ExtensionSpec, load_extensions

pytestmark = [
    pytest.mark.bundled_extension,
    pytest.mark.skipif(os.name != "posix", reason="Workflow worker execution requires POSIX"),
]

ROOT = Path(__file__).resolve().parents[2]


@pytest_asyncio.fixture
async def plugin(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples/deerflow-extension-workflows"))
    loaded, diagnostics = await asyncio.to_thread(
        load_extensions,
        [
            ExtensionSpec(
                use="deerflow_extension_workflows:install",
                config={
                    "enabled": True,
                    "storage_path": str(tmp_path / "workflows.sqlite"),
                    "agents": ["lead_agent", "reviewer"],
                    "max_calls": 8,
                    "concurrency": 2,
                    "timeout_seconds": 5,
                },
            )
        ],
    )
    assert not diagnostics
    ((_, declaration),) = loaded.plugins
    actions = {a.name: a.handler for a in declaration.backend}
    service = actions["launch"].__self__
    await service.start(None)
    runs = Runs()
    yield loaded, actions, service, runs
    await service.stop()
    await runs.close()


async def launch(plugin, script, **extra):
    _, actions, _, runs = plugin
    return await actions["launch"]({"request_id": "test", "script": script, "args": {}, **extra}, context(runs))


async def done(plugin, run_id):
    _, actions, service, runs = plugin
    await asyncio.wait_for(service.wait_idle(run_id), 10)
    return await actions["get"]({"run_id": run_id}, context(runs))


async def lost_child_receipt(plugin, monkeypatch, *, task="write-once", unattended=False):
    """The child completes an effect, but the real supervisor loses its receipt."""
    runs = plugin[3]
    start = runs.start

    async def lose_receipt(**kwargs):
        run = await start(**kwargs)
        await runs.wait(thread_id=run.thread_id, run_id=run.run_id)
        raise AgentRunError(503, "Connection lost after admission")

    monkeypatch.setattr(runs, "start", lose_receipt)
    launched = await plugin[1]["launch"](
        {"request_id": "test", "script": "const a=await agent({stepId:'write',agentRef:'lead_agent',task:args.task}); return a.output;", "args": {"task": task}, "unattended_recovery": unattended},
        replace(context(runs), interaction="session"),
    )
    final = await done(plugin, launched["run_id"])
    assert final["status"] == "needs_reconciliation", final
    monkeypatch.setattr(runs, "start", start)
    record = await asyncio.to_thread(plugin[2].store.get, "alice", launched["run_id"])
    return {
        "run_id": launched["run_id"],
        "step_id": "write",
        "attempt": 1,
        "revision": record["revision"],
        "decision_id": "operator-decision-1",
        "outcome": "completed",
        "evidence_ref": "incident://test/child-observed",
        "child_run_id": runs.starts[0][2],
    }


@pytest.mark.asyncio
async def test_reconcile_completed_child_is_durable_and_never_repeats_effect(plugin, monkeypatch):
    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    session = replace(context(runs), interaction="session")
    receipt = await actions["reconcile"](payload, session)
    assert receipt["status"] == "recoverable"
    assert receipt == await actions["reconcile"](payload, session)
    record = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert record["resolutions"][0]["actor"] == "alice"
    assert record["resolutions"][0]["decided_at"] > 0
    assert record["resolutions"][0]["evidence_ref"] == payload["evidence_ref"]
    assert record["steps"][0]["output"] == {"echo": "write-once"}
    await actions["recover"]({"run_id": payload["run_id"]}, session)
    final = await done(plugin, payload["run_id"])
    assert final["status"] == "completed", final
    assert final["result"] == {"echo": "write-once"}
    assert len(runs.starts) == 1


@pytest.mark.asyncio
async def test_reconcile_requires_session_owner_and_exact_revision(plugin, monkeypatch):
    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    original = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    for invalid_context in (context(runs), replace(context(runs, "bob"), interaction="session"), replace(context(runs), interaction="session", principal=ExtensionPrincipal("alice", is_internal=True))):
        with pytest.raises((ValueError, AgentRunError)):
            await actions["reconcile"](payload, invalid_context)
    session = replace(context(runs), interaction="session")
    runs.runs["unrelated"] = AgentRun("another-thread", "unrelated", "success")
    for mutation in ({"revision": payload["revision"] - 1}, {"attempt": 2}, {"child_run_id": "unrelated"}):
        with pytest.raises((ValueError, AgentRunError)):
            await actions["reconcile"]({**payload, **mutation}, session)
    assert original == await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    runs.denied = True
    with pytest.raises(AgentRunError):
        await actions["reconcile"](payload, session)
    assert original == await asyncio.to_thread(service.store.get, "alice", payload["run_id"])


@pytest.mark.asyncio
async def test_reconcile_unknown_blocks_and_safe_retry_uses_new_attempt(plugin, monkeypatch):
    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    session = replace(context(runs), interaction="session")
    unknown = {**payload, "outcome": "unknown"}
    receipt = await actions["reconcile"](unknown, session)
    assert receipt["status"] == "needs_reconciliation"
    with pytest.raises(ValueError):
        await actions["recover"]({"run_id": payload["run_id"]}, session)
    with pytest.raises(ValueError):
        await actions["delete"]({"run_id": payload["run_id"]}, session)
    with pytest.raises(ValueError):
        await actions["reconcile"](payload, session)  # same decision ID, changed outcome
    old = copy.deepcopy(runs.starts[0])
    retried = await actions["reconcile"]({**payload, "revision": receipt["revision"], "decision_id": "operator-decision-2", "outcome": "compensated"}, session)
    assert retried["status"] == "recoverable"
    await actions["recover"]({"run_id": payload["run_id"]}, session)
    assert (await done(plugin, payload["run_id"]))["status"] == "completed"
    assert len(runs.starts) == 2
    assert runs.starts[1][0] != old[0] and runs.starts[1][2] != old[2]
    assert runs.starts[1][1]["messages"][0]["id"] != old[1]["messages"][0]["id"]
    record = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert record["steps"][0]["attempt"] == 2
    assert len(record["attempt_history"]) == 1


def test_exhausted_workflow_stays_blocked_until_other_attempts_are_resolved(plugin):
    from deerflow_extension_workflows.reconciliation import apply_decision

    failed = {"step_id": "first", "attempt": 1, "status": "needs_reconciliation"}
    sibling = {"step_id": "second", "attempt": 1, "status": "running", "run_id": "child"}
    request = {"id": 1, "type": "agent", "payload": {"stepId": "first"}}
    record = {
        "id": "workflow",
        "status": "needs_reconciliation",
        "revision": 1,
        "steps": [failed, sibling],
        "journal": [{"frame": {"messages": [request], "outcome": None}, "responses": None}],
    }
    decision = {"step_id": "first", "attempt": 1, "revision": 1, "decision_id": "first", "outcome": "no_effect", "evidence_ref": "incident://first"}
    first = apply_decision(record, decision, {"run_id": "first-child", "child_status": "error"}, actor="alice", now=0, max_calls=2)
    assert first["status"] == "needs_reconciliation"
    assert sibling["status"] == "running"
    assert failed["attempt"] == 1

    record["revision"] = first["revision"]
    second = {**decision, "revision": first["revision"], "step_id": "second", "decision_id": "second", "outcome": "completed"}
    receipt = apply_decision(record, second, {"status": "completed", "run_id": "child", "output": "verified"}, actor="alice", now=1, max_calls=2)
    assert receipt["status"] == "failed"
    assert sibling["output"] == "verified"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["active", "advanced", "missing", "interrupt", "proof", "run_marker_only", "conflicting_stamp", "different_key"])
async def test_reconcile_never_commits_unverified_result(plugin, monkeypatch, invalid):
    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    original = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    row = original["steps"][0]
    if invalid == "active":
        runs.runs[payload["child_run_id"]] = AgentRun(row["thread_id"], payload["child_run_id"], "running")
    elif invalid == "advanced":
        runs.threads[row["thread_id"]]["values"]["messages"].append({"role": "user", "content": "later turn"})
    elif invalid == "missing":
        runs.threads[row["thread_id"]]["values"]["messages"] = []
    elif invalid == "interrupt":
        runs.threads[row["thread_id"]]["interrupts"] = [{"value": "pending input"}]
    elif invalid == "run_marker_only":
        message = runs.threads[row["thread_id"]]["values"]["messages"][0]
        message.update(id="unrelated-input", additional_kwargs={"run_id": payload["child_run_id"]})
    elif invalid == "conflicting_stamp":
        runs.threads[row["thread_id"]]["values"]["messages"][0]["additional_kwargs"] = {"run_id": "other-admission"}
    elif invalid == "different_key":
        runs.identities[(row["thread_id"], payload["child_run_id"])] = "different-admission"
    else:

        async def wrong_proof(**kwargs):
            return {"source": "host_assembly", "thread_id": row["thread_id"], "run_id": "wrong-run", "version": "wrong"}

        monkeypatch.setattr(runs, "configuration_evidence", wrong_proof)
    with pytest.raises((ValueError, AgentRunError)):
        await actions["reconcile"](payload, replace(context(runs), interaction="session"))
    assert original == await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert len(runs.starts) == 1


@pytest.mark.asyncio
async def test_reconcile_pre_admission_failure_allows_one_explicit_retry(plugin, monkeypatch):
    _, actions, service, runs = plugin
    create = runs.create_thread
    attempted = []

    async def unavailable(**kwargs):
        attempted.append(kwargs["thread_id"])
        raise AgentRunError(503, "Thread creation unavailable before admission")

    monkeypatch.setattr(runs, "create_thread", unavailable)
    run_id = (await launch(plugin, "return (await agent({stepId:'write',agentRef:'lead_agent',task:1})).output;"))["run_id"]
    assert (await done(plugin, run_id))["status"] == "needs_reconciliation"
    assert len(attempted) == 1 and not runs.starts
    monkeypatch.setattr(runs, "create_thread", create)
    record = await asyncio.to_thread(service.store.get, "alice", run_id)
    payload = {"run_id": run_id, "step_id": "write", "attempt": 1, "revision": record["revision"], "decision_id": "no-admission", "outcome": "no_effect", "evidence_ref": "incident://no-dispatch"}
    session = replace(context(runs), interaction="session")
    assert (await actions["reconcile"](payload, session))["status"] == "recoverable"
    assert not runs.starts
    await actions["recover"]({"run_id": run_id}, session)
    assert (await done(plugin, run_id))["status"] == "completed"
    assert len(runs.starts) == 1 and runs.starts[0][0] != attempted[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["no_effect", "compensated"])
async def test_reconcile_safe_retry_of_terminal_interrupted_graph(plugin, monkeypatch, outcome):
    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    row = (await asyncio.to_thread(service.store.get, "alice", payload["run_id"]))["steps"][0]
    runs.runs[payload["child_run_id"]] = AgentRun(row["thread_id"], payload["child_run_id"], "interrupted")
    runs.threads[row["thread_id"]]["next"] = ["suspended"]
    runs.threads[row["thread_id"]]["interrupts"] = [{"value": "old suspended graph"}]
    session = replace(context(runs), interaction="session")
    assert (await actions["reconcile"]({**payload, "outcome": outcome}, session))["status"] == "recoverable"
    await actions["recover"]({"run_id": payload["run_id"]}, session)
    assert (await done(plugin, payload["run_id"]))["status"] == "completed"
    assert len(runs.starts) == 2 and runs.starts[0][0] != runs.starts[1][0]


@pytest.mark.asyncio
async def test_reconciliation_requires_manual_recovery_despite_prior_unattended_grant(plugin, monkeypatch):
    from types import SimpleNamespace

    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch, unattended=True)
    session = replace(context(runs), interaction="session")
    await actions["reconcile"]({**payload, "outcome": "compensated"}, session)
    restorer = Restorer(runs)
    await service.stop()
    await service.start(SimpleNamespace(agent_runs_restore=restorer))
    await asyncio.wait_for(service.recovery_scan, 5)
    assert not restorer.calls and len(runs.starts) == 1
    record = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert record["reconciliation_pending_recovery"] is True
    assert record["grant"]["revoked"] is False
    assert record["status"] == "recoverable"
    await actions["recover"]({"run_id": payload["run_id"]}, session)
    assert (await done(plugin, payload["run_id"]))["status"] == "completed"
    assert len(runs.starts) == 2


@pytest.mark.asyncio
async def test_reconcile_exhausted_budget_still_requires_identified_child(plugin, monkeypatch):
    _, actions, service, runs = plugin
    service.config["max_calls"] = 1
    payload = await lost_child_receipt(plugin, monkeypatch)
    session = replace(context(runs), interaction="session")
    original = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    unidentified = {k: v for k, v in payload.items() if k != "child_run_id"}
    with pytest.raises(ValueError, match="Identify and observe"):
        await actions["reconcile"]({**unidentified, "outcome": "no_effect"}, session)
    assert original == await asyncio.to_thread(service.store.get, "alice", payload["run_id"])

    decision = {**payload, "outcome": "compensated"}
    receipt = await actions["reconcile"](decision, session)
    assert receipt["status"] == "failed"
    assert receipt == await actions["reconcile"](decision, session)
    resolved = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert resolved["steps"][0]["attempt"] == 1
    assert len(runs.starts) == 1


@pytest.mark.asyncio
async def test_reconciled_parallel_child_reuses_sibling_and_still_requires_output_approval(plugin, monkeypatch):
    _, actions, service, runs = plugin
    start = runs.start

    async def lose_second(**kwargs):
        child = await start(**kwargs)
        if json.loads(kwargs["input"]["messages"][0]["content"]) == "uncertain":
            await runs.wait(thread_id=child.thread_id, run_id=child.run_id)
            async with asyncio.timeout(5):
                while not any(s["step_id"] == "a" and s["status"] == "completed" for s in next(iter(service.entries.values()))["record"]["steps"]):
                    await asyncio.sleep(0)
            raise AgentRunError(503, "Lost second child receipt")
        return child

    monkeypatch.setattr(runs, "start", lose_second)
    script = (
        "const r=await parallel([()=>agent({stepId:'a',agentRef:'lead_agent',task:'retained'}),()=>agent({stepId:'b',agentRef:'reviewer',task:'uncertain'})]); "
        "await humanCheckpoint({stepId:'review',sourceStepId:'a',artifactVersion:r[0].artifactVersion}); return r.map(x=>x.output);"
    )
    run_id = (await launch(plugin, script))["run_id"]
    assert (await done(plugin, run_id))["status"] == "needs_reconciliation"
    monkeypatch.setattr(runs, "start", start)
    record = await asyncio.to_thread(service.store.get, "alice", run_id)
    sibling = next(s for s in record["steps"] if s["step_id"] == "a")
    child_id = next(call[2] for call in runs.starts if json.loads(call[1]["messages"][0]["content"]) == "uncertain")
    payload = {"run_id": run_id, "step_id": "b", "attempt": 1, "revision": record["revision"], "decision_id": "parallel-completed", "outcome": "completed", "evidence_ref": "incident://parallel/verified", "child_run_id": child_id}
    session = replace(context(runs), interaction="session")
    receipt = await actions["reconcile"](payload, session)
    await actions["recover"]({"run_id": run_id}, session)
    paused = await waiting(plugin, run_id, "waiting_approval")
    assert len(runs.starts) == 2
    assert paused["checkpoints"][0]["status"] == "pending"
    assert paused["checkpoints"][0]["artifact_version"] == sibling["artifact_version"]
    assert await actions["reconcile"](payload, session) == receipt
    await actions["decide"]({"run_id": run_id, "step_id": "review", "attempt": 1, "artifact_version": sibling["artifact_version"], "decision": "approve"}, session)
    assert (await done(plugin, run_id))["status"] == "completed"
    assert len(runs.starts) == 2


@pytest.mark.asyncio
async def test_disconnected_reconciliation_commits_once_and_survives_restart(plugin, monkeypatch):
    import threading

    _, actions, service, runs = plugin
    payload = await lost_child_receipt(plugin, monkeypatch)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = service.store.reconcile

    def delayed_commit(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(service.store, "reconcile", delayed_commit)
    session = replace(context(runs), interaction="session")
    caller = asyncio.create_task(actions["reconcile"](payload, session))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert service.write_lock.locked()
    finally:
        release.set()
        await asyncio.gather(caller, *list(service.admissions), return_exceptions=True)
    await service.stop()
    await service.start(None)
    receipt = await actions["reconcile"](payload, session)
    assert receipt["status"] == "recoverable"
    record = await asyncio.to_thread(service.store.get, "alice", payload["run_id"])
    assert len(record["resolutions"]) == 1
    await actions["recover"]({"run_id": payload["run_id"]}, session)
    assert (await done(plugin, payload["run_id"]))["status"] == "completed"
    assert len(runs.starts) == 1


@pytest.mark.asyncio
async def test_reconcile_real_gateway_capability_rechecks_revocation_before_commit(plugin, gateway_runtime, host, tmp_path):
    """Real host admission, HTTP reconciliation, and live account guards."""
    from deerflow_extension_api.agent_runs import AGENT_RUNS_RESOLVER_KEY
    from deerflow_extension_api.auth import EXTENSION_PRINCIPAL_RESOLVER_KEY
    from httpx import ASGITransport, AsyncClient

    from app.gateway.routers.plugins import router

    loaded, actions, service, _ = plugin
    bound, state, request, _, _ = gateway_runtime
    bound = bound.for_plugin("community.workflows")
    _, _, load_user = host
    owner = str(request.state.user.id)
    # Host assembly imports on mounted development volumes are outside the
    # extension's fast fake-child fixture; this test uses a realistic allowance.
    service.config.update(timeout_seconds=60, admission_timeout_seconds=30)
    writes = tmp_path / "gateway-external-write.txt"

    async def external_write(prompt, runtime):
        await asyncio.to_thread(writes.write_text, "committed", encoding="utf-8")

    state.present_worker_report = external_write

    class LostReceipt:
        child = None
        revoke_on_evidence = False

        def __getattr__(self, name):
            return getattr(bound, name)

        async def start(self, **kwargs):
            self.child = await bound.start(**kwargs)
            assert (await bound.wait(thread_id=self.child.thread_id, run_id=self.child.run_id, timeout=25)).status == "success"
            raise AgentRunError(503, "Lost receipt after real Gateway admission")

        async def configuration_evidence(self, **kwargs):
            result = await bound.configuration_evidence(**kwargs)
            if self.revoke_on_evidence:
                load_user.return_value = request.state.user.model_copy(update={"disabled": True})
            return result

    capability = LostReceipt()
    session = ActionContext(ExtensionPrincipal(owner), {"enabled": True}, agent_runs=capability, interaction="session")
    run_id = (await actions["launch"]({"request_id": "real-reconcile", "script": "return (await agent({stepId:'write',agentRef:'lead_agent',task:'synthetic-external-write'})).output;", "args": {}}, session))["run_id"]
    await asyncio.wait_for(service.wait_idle(run_id), 40)
    record = await asyncio.to_thread(service.store.get, owner, run_id)
    assert record["status"] == "needs_reconciliation", record
    assert await asyncio.to_thread(writes.read_text, encoding="utf-8") == "committed"
    payload = {
        "run_id": run_id,
        "step_id": "write",
        "attempt": 1,
        "revision": record["revision"],
        "decision_id": "real-host-evidence",
        "outcome": "completed",
        "evidence_ref": "incident://gateway/observed",
        "child_run_id": capability.child.run_id,
    }
    capability.revoke_on_evidence = True
    try:
        with pytest.raises(AgentRunError, match="revoked"):
            await actions["reconcile"](payload, session)
        assert record == await asyncio.to_thread(service.store.get, owner, run_id)
    finally:
        load_user.return_value = request.state.user
        capability.revoke_on_evidence = False
    app = request.app
    app.include_router(router)
    state.extensions = loaded
    setattr(state, AGENT_RUNS_RESOLVER_KEY, state.agent_runs_host.bind)
    setattr(state, EXTENSION_PRINCIPAL_RESOLVER_KEY, lambda _: session.principal)

    async def authenticated(scope, receive, send):
        await app({**scope, "state": dict(request.scope["state"])}, receive, send)

    async with AsyncClient(transport=ASGITransport(app=authenticated), base_url="http://gateway") as client:
        response = await client.post("/api/plugins/community.workflows/actions/reconcile", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "recoverable"
    await actions["recover"]({"run_id": run_id}, session)
    await asyncio.wait_for(service.wait_idle(run_id), 15)
    assert (await actions["get"]({"run_id": run_id}, session))["status"] == "completed"


@pytest.mark.asyncio
async def test_sequential_parallel_branch_loop_structured_results(plugin):
    result = await launch(
        plugin,
        """
      const a = await agent({stepId:'a',agentRef:'reviewer',task:args.product});
      const b = await parallel([0,1,2,3].map(i => () => agent({stepId:'p'+i,agentRef:'lead_agent',task:{i,a:a.output}})));
      const c=[]; if(b.length===4) for(let i=0;i<2;i++) c.push(await agent({stepId:'loop'+i,agentRef:'lead_agent',task:b[i].output}));
      log('Checks finished'); return {a:a.output,b:b.map(x=>x.output),c};
    """,
        args={"product": "synthetic"},
    )
    final = await done(plugin, result["run_id"])
    assert final["status"] == "completed", final
    assert final["result"]["a"] == {"echo": "synthetic"}
    assert [x["echo"]["i"] for x in final["result"]["b"]] == [0, 1, 2, 3]
    assert plugin[3].peak == 2
    assert len(final["steps"]) == 7
    assert all(s["attempt"] == 1 and s["thread_id"] and s["run_id"] for s in final["steps"])
    assert final["script_hash"] and final["args_hash"]
    assert final["logs"] == ["Checks finished"]


@pytest.mark.asyncio
@pytest.mark.parametrize("material", ["x" * 9000, "材料" * 750, "x" * 11998], ids=["ascii-report", "chinese-report", "maximum-output"])
async def test_step_output_can_be_handed_to_next_agent_without_truncation(plugin, material):
    runs = plugin[3]
    original_answer = runs.answer

    async def answer(run, input):
        await original_answer(run, input)
        task = json.loads(input["messages"][0]["content"])
        content = material if task == "prepare" else {"received": True}
        runs.threads[run.thread_id]["values"]["messages"][-1]["content"] = json.dumps(content)

    runs.answer = answer
    launched = await launch(
        plugin,
        """
        const first = await agent({stepId:'prepare',agentRef:'lead_agent',task:'prepare'});
        const second = await agent({stepId:'produce',agentRef:'lead_agent',task:{material:first.output,instruction:'Use the supplied material'}});
        return second.output;
        """,
    )
    final = await done(plugin, launched["run_id"])
    assert final["status"] == "completed", final
    assert final["result"] == {"received": True}
    assert len(runs.starts) == 2
    assert json.loads(runs.starts[1][1]["messages"][0]["content"]) == {"material": material, "instruction": "Use the supplied material"}


@pytest.mark.asyncio
async def test_oversized_agent_task_is_rejected_before_child_admission(plugin):
    launched = await launch(plugin, "return await agent({stepId:'large',agentRef:'lead_agent',task:'x'.repeat(16001)});")
    final = await done(plugin, launched["run_id"])
    assert final["status"] == "failed"
    assert not plugin[3].starts
    assert not plugin[2].processes


@pytest.mark.asyncio
async def test_background_return_idempotency_and_owner_scope(plugin):
    script = "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});"
    first = await launch(plugin, script)
    await asyncio.wait_for(plugin[3].entered.wait(), 5)
    retry = await launch(plugin, script)
    assert retry["run_id"] == first["run_id"] and len(plugin[3].starts) == 1
    with pytest.raises(ValueError):
        await launch(plugin, "return 2;")
    for action in ("get", "cancel", "delete"):
        with pytest.raises(ValueError):
            await plugin[1][action]({"run_id": first["run_id"]}, context(plugin[3], "bob"))
    assert (await plugin[1]["list"]({}, context(plugin[3], "bob")))["runs"] == []
    await plugin[1]["cancel"]({"run_id": first["run_id"]}, context(plugin[3]))
    assert (await done(plugin, first["run_id"]))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_during_admission_tracks_then_cancels_child(plugin):
    plugin[3].hold_admission = True
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(plugin[3].admission.wait(), 5)
    await plugin[1]["cancel"]({"run_id": result["run_id"]}, context(plugin[3]))
    # Response is deliberately delayed until after cancellation was requested.
    plugin[3].return_admission.set()
    final = await done(plugin, result["run_id"])
    assert final["status"] == "cancelled"
    assert final["steps"][0]["run_id"]
    assert all(r.status == "interrupted" for r in plugin[3].runs.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "return process.env;",
        "return agent.constructor('return process')();",
        "return require('fs');",
        "return fetch('https://example.com');",
        "while(true) {}",
        "const x=[]; while(true) x.push('x'.repeat(100000));",
        "return await new Promise(()=>{});",
        "return await agent({stepId:'x',agentRef:'forbidden',task:1});",
        "for(let i=0;i<9;i++) await agent({stepId:'x'+i,agentRef:'lead_agent',task:i});",
        "await agent({stepId:'x',agentRef:'lead_agent',task:1}); return await agent({stepId:'x',agentRef:'lead_agent',task:2});",
    ],
)
async def test_limits_and_ambient_capabilities_fail_closed(plugin, script):
    result = await launch(plugin, script)
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed", final
    assert len(plugin[3].starts) <= 8
    assert not plugin[2].processes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task,status",
    [
        ("interrupt", "waiting_input"),
        ("clarification", "waiting_input"),
        ("fail", "failed"),
    ],
)
async def test_interrupt_and_failure_do_not_dispatch_downstream(plugin, task, status):
    result = await launch(
        plugin,
        "await agent({stepId:'a',agentRef:'lead_agent',task:args.task}); return await agent({stepId:'b',agentRef:'lead_agent',task:2});",
        args={"task": task},
    )
    final = await done(plugin, result["run_id"])
    assert final["status"] == status
    assert len(plugin[3].starts) == 1


@pytest.mark.asyncio
async def test_result_attribution_refuses_external_turn(plugin):
    original = plugin[3].get_state

    async def advanced(**kwargs):
        state = await original(**kwargs)
        state["values"]["messages"].extend([{"type": "human", "content": "later"}, {"type": "ai", "content": "wrong"}])
        return state

    plugin[3].get_state = advanced
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:1});")
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed" and final["steps"][0]["status"] == "result_conflict"


@pytest.mark.asyncio
async def test_restart_retains_records_without_replaying(plugin):
    result = await launch(plugin, "return 42;")
    final = await done(plugin, result["run_id"])
    await plugin[2].stop()
    await plugin[2].start(None)
    again = await plugin[1]["get"]({"run_id": result["run_id"]}, context(plugin[3]))
    assert again["result"] == final["result"] == 42
    assert not plugin[3].starts


@pytest.mark.asyncio
async def test_uncertain_admission_is_retained_without_automatic_retry(plugin):
    original = plugin[3].start

    async def uncertain(**kwargs):
        await original(**kwargs)
        raise TimeoutError("Response lost after admission")

    plugin[3].start = uncertain
    script = "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});"
    result = await launch(plugin, script)
    final = await done(plugin, result["run_id"])
    assert final["status"] == "needs_reconciliation"
    assert final["steps"][0]["thread_id"] and final["steps"][0]["run_id"] is None
    assert len(plugin[3].starts) == 1
    assert final["steps"][0]["error"] == "Admission timed out; inspect the stable child thread, do not replay"
    retry = await launch(plugin, script)
    assert retry["run_id"] == result["run_id"] and len(plugin[3].starts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "for(let i=0;i<21;i++)log('progress');return 1;",
        "return 'x'.repeat(50000);",
        "agent({stepId:'a',agentRef:'lead_agent',task:'blocked'}); return 'early';",
    ],
)
async def test_log_output_and_detached_call_limits(plugin, script):
    result = await launch(plugin, script)
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed"
    assert not plugin[2].processes
    assert all(r.status != "running" for r in plugin[3].runs.values())


@pytest.mark.asyncio
async def test_service_shutdown_drains_children_and_worker(plugin):
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(plugin[3].entered.wait(), 5)
    await plugin[2].stop()
    assert not plugin[2].processes and not plugin[2].entries
    assert all(r.status == "interrupted" for r in plugin[3].runs.values())
    await plugin[2].start(None)
    final = await plugin[1]["get"]({"run_id": result["run_id"]}, context(plugin[3]))
    assert final["status"] == "needs_reconciliation"


@pytest.mark.asyncio
async def test_process_lock_prevents_multiple_services_recovering_live_work(plugin):
    from deerflow_extension_workflows.service import Workflows

    other = Workflows(plugin[2].config)
    with pytest.raises(BlockingIOError):
        await other.start(None)
    assert other.available is False


@pytest.mark.asyncio
async def test_disabled_plugin_has_no_service_or_visible_tools(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples/deerflow-extension-workflows"))
    from deerflow.extensions.plugin_tools import build_plugin_tools

    loaded, diagnostics = load_extensions([ExtensionSpec(use="deerflow_extension_workflows:install", config={"enabled": False})])
    assert not diagnostics and not loaded.services and not build_plugin_tools(loaded)


@pytest.mark.asyncio
async def test_operator_configuration_rejects_unsupported_budget_and_limits(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "examples/deerflow-extension-workflows"))
    for extra in (
        {"max_cost_usd": 1},
        {"concurrency": 100},
        {"max_calls": True},
        {"agents": ["lead_agent", "lead_agent"]},
    ):
        loaded, diagnostics = load_extensions(
            [
                ExtensionSpec(
                    use="deerflow_extension_workflows:install",
                    config={
                        "enabled": True,
                        "storage_path": str(tmp_path / "runs.sqlite"),
                        "agents": ["lead_agent"],
                        **extra,
                    },
                )
            ]
        )
        assert diagnostics and not loaded.plugins and not loaded.services


@pytest.mark.asyncio
async def test_real_gateway_lifecycle_bridge(plugin, gateway_runtime):
    runs, *_ = gateway_runtime
    result = await plugin[1]["launch"](
        {
            "request_id": "real",
            "script": "const a=await agent({stepId:'a',agentRef:'lead_agent',task:'first'});return await agent({stepId:'b',agentRef:'lead_agent',task:a.output});",
            "args": {},
        },
        context(runs),
    )
    await plugin[2].wait_idle(result["run_id"])
    final = await plugin[1]["get"]({"run_id": result["run_id"]}, context(runs))
    assert final["status"] == "completed", final
    assert len(final["steps"]) == 2
    for step in final["steps"]:
        assert (await runs.get(thread_id=step["thread_id"], run_id=step["run_id"])).status == "success"


host = _host_fixture
gateway_runtime = _runtime_fixture


@pytest.mark.asyncio
async def test_global_concurrency_and_owner_admission_caps(plugin):
    service, runs = plugin[2], plugin[3]
    service.global_slots = asyncio.Semaphore(1)
    script = "return await agent({stepId:'x',agentRef:'lead_agent',task:'blocked'});"
    first = await plugin[1]["launch"]({"request_id": "first", "script": script}, context(runs))
    await asyncio.wait_for(runs.entered.wait(), 5)
    second = await plugin[1]["launch"]({"request_id": "second", "script": script}, context(runs, "bob"))
    # Wait until the second workflow has persisted a queued step, before asserting
    # the shared slot prevented admission (no timing-only concurrency assertion).
    async with asyncio.timeout(5):
        while not (await plugin[1]["get"]({"run_id": second["run_id"]}, context(runs, "bob")))["steps"]:
            await asyncio.sleep(0.002)
    assert len(runs.starts) == 1
    await plugin[1]["cancel"]({"run_id": second["run_id"]}, context(runs, "bob"))
    await plugin[1]["cancel"]({"run_id": first["run_id"]}, context(runs))
    await service.wait_idle(first["run_id"])
    await service.wait_idle(second["run_id"])
    assert len(runs.starts) == 1 and runs.peak == 1


@pytest.mark.asyncio
async def test_startup_marks_unfinished_records_interrupted_without_replay(plugin):
    result = await launch(plugin, "return 1;")
    await done(plugin, result["run_id"])
    record = await asyncio.to_thread(plugin[2].store.get, "alice", result["run_id"])
    record["status"] = "running"
    record.pop("recovery_version", None)
    await asyncio.to_thread(plugin[2].store.put, "alice", record)
    await plugin[2].stop()
    await plugin[2].start(None)
    final = await plugin[1]["get"]({"run_id": result["run_id"]}, context(plugin[3]))
    assert final["status"] == "interrupted"
    assert not plugin[3].starts


@pytest.mark.asyncio
async def test_model_tool_dispatch_uses_stamped_principal_and_handle(plugin):
    from types import SimpleNamespace

    from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY

    from deerflow.extensions.plugin_tools import build_plugin_tools

    # Exercise the production model-tool wrapper, not only the action handler.
    class ScopedRuns(Runs):
        def for_plugin(self, namespace):
            assert namespace == "community.workflows"
            return self

    runs = ScopedRuns()
    tools = build_plugin_tools(plugin[0])
    tool = next(t for t in tools if "launch_workflow" in t.name)
    runtime = SimpleNamespace(
        context={
            "thread_id": "parent",
            AGENT_RUNS_CONTEXT_KEY: runs,
            "user_id": "alice",
        },
        config={"configurable": {"user_id": "alice"}},
    )
    try:
        reply = json.loads(await tool.coroutine(runtime=runtime, request_id="tool-run", script="return 7;", args={}))
        await plugin[2].wait_idle(reply["run_id"])
        final = await plugin[1]["get"]({"run_id": reply["run_id"]}, context(runs))
        assert final["result"] == 7
    finally:
        await runs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_child", [False, True])
async def test_workflow_deadline_is_failed_and_cleans_up(plugin, with_child):
    service, runs = plugin[2], plugin[3]
    service.config["timeout_seconds"] = 1
    script = "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});" if with_child else "return await new Promise(()=>{});"
    result = await launch(plugin, script)
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed", final
    assert final["error"] == "Execution deadline exceeded"
    assert not service.processes
    if with_child:
        assert len(runs.starts) == 1
        assert final["steps"][0]["child_status"] == "interrupted"
        assert all(run.status == "interrupted" for run in runs.runs.values())


def count_sends(service, monkeypatch):
    sent = []
    original = service.send

    async def send(process, message):
        sent.append(message)
        await original(process, message)

    monkeypatch.setattr(service, "send", send)
    return sent


@pytest.mark.asyncio
async def test_pending_agent_wait_does_not_consume_worker_turns(plugin, monkeypatch):
    service, runs = plugin[2], plugin[3]
    monkeypatch.setattr(sys.modules[type(service).__module__], "TURN_LIMIT", 20)
    sent = count_sends(service, monkeypatch)
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(runs.entered.wait(), 5)
    await asyncio.sleep(3)
    runs.release.set()
    final = await done(plugin, result["run_id"])
    assert final["status"] == "completed", final
    # Idle waiting must not round-trip to the worker every poll interval.
    assert len(sent) <= 5, len(sent)


@pytest.mark.asyncio
async def test_worker_exit_while_agent_pending_fails_promptly(plugin):
    _, actions, service, runs = plugin
    service.config["timeout_seconds"] = 60
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(runs.entered.wait(), 5)
    assert runs.active == 1
    process = service.processes[result["run_id"]]
    process.kill()
    await asyncio.wait_for(process.wait(), 3)

    # A dead idle worker must fail before the workflow's 60-second deadline,
    # without waiting for the blocked Agent to complete by itself.
    await asyncio.wait_for(service.wait_idle(result["run_id"]), 3)
    final = await actions["get"]({"run_id": result["run_id"]}, context(runs))
    assert final["status"] == "failed", final
    assert final["error"] == "Worker exited while waiting for Agent calls"
    assert final["steps"][0]["child_status"] == "interrupted"
    assert all(run.status == "interrupted" for run in runs.runs.values())
    assert not service.processes


@pytest.mark.asyncio
async def test_work_frames_still_count_against_worker_turn_budget(plugin, monkeypatch):
    """Work-carrying frames retain the turn cap (regression from PR #7025)."""
    service = plugin[2]
    monkeypatch.setattr(sys.modules[type(service).__module__], "TURN_LIMIT", 2)
    result = await launch(
        plugin,
        """
      await agent({stepId:'a',agentRef:'lead_agent',task:'one'});
      await agent({stepId:'b',agentRef:'lead_agent',task:'two'});
      return 1;
    """,
    )
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed", final
    assert final["error"] == "Worker turn limit"
    assert not service.processes


@pytest.mark.asyncio
async def test_cancel_while_agent_pending_stops_promptly(plugin):
    _, actions, service, runs = plugin
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(runs.entered.wait(), 5)
    await asyncio.sleep(0.3)
    started = time.monotonic()
    await actions["cancel"]({"run_id": result["run_id"]}, context(runs))
    # Cancel latency is ~4 ms locally; the budget also covers the store writes
    # and process reaping, which can spike on a loaded CI runner.
    await asyncio.wait_for(service.wait_idle(result["run_id"]), 3)
    assert time.monotonic() - started < 3
    final = await actions["get"]({"run_id": result["run_id"]}, context(runs))
    assert final["status"] == "cancelled", final
    assert not service.processes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "for(;;) await null;",
        "const p=agent({stepId:'a',agentRef:'lead_agent',task:'blocked'}); for(;;) await null;",
    ],
)
async def test_spinning_script_still_hits_turn_limit(plugin, monkeypatch, script):
    service = plugin[2]
    # Exercise the frame cap without racing 50 durable frame commits against
    # the fixture's short wall deadline on loaded CI runners.
    monkeypatch.setattr(sys.modules[type(service).__module__], "TURN_LIMIT", 3)
    monkeypatch.setitem(service.config, "timeout_seconds", 30)
    result = await launch(plugin, script)
    final = await done(plugin, result["run_id"])
    assert final["status"] == "failed", final
    assert final["error"] == "Worker turn limit"
    assert not service.processes


@pytest.mark.asyncio
async def test_external_supervisor_cancellation_is_interrupted(plugin):
    service, runs = plugin[2], plugin[3]
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});")
    await asyncio.wait_for(runs.entered.wait(), 5)
    service.workers[result["run_id"]].cancel()
    final = await done(plugin, result["run_id"])
    assert final["status"] == "interrupted", final
    assert final["error"] == "Host interrupted; child cleanup required"
    assert final["steps"][0]["child_status"] == "interrupted"
    assert not service.processes


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "get_state"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_post_admission_timeout_reports_observation_and_cleans_up(plugin, operation, cleanup_fails):
    service, runs = plugin[2], plugin[3]

    async def timeout_once(**kwargs):
        setattr(runs, operation, original)
        if cleanup_fails:
            runs.denied = True
        raise TimeoutError("Slow child observation")

    original = getattr(runs, operation)
    setattr(runs, operation, timeout_once)
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:args.task});", args={"task": "blocked" if operation == "get" else 1})
    final = await done(plugin, result["run_id"])
    step = final["steps"][0]
    assert step["run_id"]
    assert step["error"] == "Child observation timed out; interrupting tracked run"
    assert not service.processes
    if cleanup_fails:
        assert final["status"] == step["status"] == "needs_reconciliation"
    else:
        assert final["status"] == step["status"] == "failed"
        assert final["error"] == step["error"]
        assert step["child_status"] in ("success", "interrupted")
        assert all(run.status != "running" for run in runs.runs.values())


@pytest.mark.asyncio
async def test_idempotent_retry_survives_allowlist_reordering_and_restart(plugin):
    service, runs = plugin[2], plugin[3]
    script = "return 42;"
    first = await launch(plugin, script)
    await done(plugin, first["run_id"])
    await service.stop()
    service.config["agents"] = list(reversed(service.config["agents"]))
    await service.start(None)
    retry = await launch(plugin, script)
    assert retry["run_id"] == first["run_id"]
    assert retry["status"] == "completed"
    assert not runs.starts
    service.config["agents"].append("new_agent")
    with pytest.raises(ValueError, match="request_id already used"):
        await launch(plugin, script)


@pytest.mark.asyncio
@pytest.mark.parametrize("injection,later_turn", [(False, False), (True, False), (True, True)])
async def test_result_anchor_uses_visible_input_after_real_context_rewrite(plugin, injection, later_turn):
    from langchain_core.messages import AIMessage, HumanMessage

    from app.gateway.services import normalize_input
    from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
    from deerflow.runtime.serialization import serialize_channel_values_for_api

    original = plugin[3].get_state

    async def injected(**kwargs):
        state = await original(**kwargs)
        raw = state["values"]["messages"][0]
        user = normalize_input({"messages": [raw]})["messages"][0]
        assert isinstance(user, HumanMessage)
        messages = DynamicContextMiddleware._make_reminder_and_user_messages(user, "Synthetic context", "Synthetic memory") if injection else [user]
        messages.append(AIMessage(content='{"answer":42}'))
        if later_turn:
            messages.extend([HumanMessage(content="Later user input"), AIMessage(content="Wrong answer")])
        state["values"] = serialize_channel_values_for_api({"messages": messages})
        return state

    plugin[3].get_state = injected
    result = await launch(plugin, "return await agent({stepId:'a',agentRef:'lead_agent',task:'first'});")
    final = await done(plugin, result["run_id"])
    if later_turn:
        assert final["status"] == "failed" and final["steps"][0]["status"] == "result_conflict"
    else:
        assert final["status"] == "completed", final
        assert final["result"]["output"] == {"answer": 42}


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_cancelled_launch_caller_keeps_committed_sqlite_launch_owned(plugin, monkeypatch, shutdown):
    import threading

    service, runs = plugin[2], plugin[3]
    committed, release = threading.Event(), threading.Event()
    original = service.store.create

    def committed_before_response(owner, record):
        result = original(owner, record)
        committed.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(service.store, "create", committed_before_response)
    script = "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});"
    caller = asyncio.create_task(launch(plugin, script))
    stopping = None
    try:
        assert await asyncio.to_thread(committed.wait, 5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        if shutdown:
            stopping = asyncio.create_task(service.stop())
            await asyncio.sleep(0)
        release.set()
        if shutdown:
            await asyncio.wait_for(stopping, 10)
            await service.start(None)
        retry = await launch(plugin, script)
        if not shutdown:
            await asyncio.wait_for(runs.entered.wait(), 5)
            await plugin[1]["cancel"]({"run_id": retry["run_id"]}, context(runs))
        final = await done(plugin, retry["run_id"])
        assert final["status"] in ({"recoverable", "needs_reconciliation"} if shutdown else {"cancelled"}), final
        assert len(runs.starts) <= 1
        assert not service.entries and not service.workers and not service.processes
        await plugin[1]["delete"]({"run_id": retry["run_id"]}, context(runs))
    finally:
        release.set()
        if stopping:
            await stopping


async def waiting(plugin, run_id, status="waiting_approval"):
    async with asyncio.timeout(5):
        while True:
            result = await plugin[1]["get"]({"run_id": run_id}, context(plugin[3]))
            if result["status"] == status:
                return result
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_phase2_definition_versions_are_immutable_and_owner_scoped(plugin):
    _, actions, _, runs = plugin
    first = await actions["save_definition"]({"name": "inspection", "script": "return args;"}, context(runs))
    assert await actions["save_definition"]({"name": "inspection", "script": "return args;"}, context(runs)) == first
    second = await actions["save_definition"]({"name": "inspection", "script": "return args.product;"}, context(runs))
    assert first["version"] != second["version"]
    launched = await actions["launch"]({"request_id": "versioned", "definition": first, "args": {"product": "A"}}, context(runs))
    assert (await done(plugin, launched["run_id"]))["result"] == {"product": "A"}
    with pytest.raises(ValueError):
        await actions["launch"]({"request_id": "stolen", "definition": first}, context(runs, "bob"))


@pytest.mark.asyncio
async def test_phase2_checkpoint_requires_exact_authenticated_decision_and_dispatches_once(plugin):
    from dataclasses import replace

    from deerflow_extension_api.plugins import ToolContext

    _, actions, _, runs = plugin
    launched = await launch(
        plugin,
        """
const evidence = await agent({stepId:'evidence',agentRef:'lead_agent',task:'evidence'});
await humanCheckpoint({stepId:'confirm',sourceStepId:'evidence',artifactVersion:evidence.artifactVersion});
return await agent({stepId:'report',agentRef:'lead_agent',task:evidence.output});
""",
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    checkpoint = paused["checkpoints"][0]
    assert len(runs.starts) == 1
    decision = {"run_id": run_id, "step_id": "confirm", "attempt": 1, "artifact_version": checkpoint["artifact_version"], "decision": "approve"}
    human = replace(context(runs), interaction="session")
    for invalid in (context(runs), replace(human, principal=ExtensionPrincipal("bob")), ToolContext(human.principal, human.settings, "chat", agent_runs=runs, interaction="session")):
        with pytest.raises(ValueError):
            await actions["decide"](decision, invalid)
    with pytest.raises(ValueError):
        await actions["decide"]({**decision, "artifact_version": "stale"}, human)
    await asyncio.gather(*(actions["decide"](decision, human) for _ in range(3)))
    result = await done(plugin, run_id)
    assert result["status"] == "completed"
    assert len(runs.starts) == 2
    assert result["checkpoints"][0]["decided_by"] == "alice"
    with pytest.raises(ValueError):
        await actions["decide"]({**decision, "decision": "reject"}, human)


@pytest.mark.asyncio
async def test_phase2_pause_resume_preserves_results_and_invalidates_configuration(plugin):
    _, actions, _, runs = plugin
    launched = await launch(
        plugin,
        """
const a = await agent({stepId:'a',agentRef:'lead_agent',task:'original'});
await pause({stepId:'break'});
return a.output;
""",
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id, "paused")
    runs.threads[runs.starts[0][0]]["values"]["messages"].append({"type": "ai", "content": "changed later"})
    with pytest.raises(ValueError):
        await actions["resume"]({"run_id": run_id, "step_id": "break", "attempt": 1, "fingerprint": "changed"}, context(runs))
    await actions["resume"]({"run_id": run_id, "step_id": "break", "attempt": 1, "fingerprint": paused["fingerprint"]}, context(runs))
    assert (await done(plugin, run_id))["result"] == {"echo": "original"}
    assert len(runs.starts) == 1
    launched = await launch(plugin, "await pause({stepId:'break'}); return 1;", request_id="changed-config")
    paused = await waiting(plugin, launched["run_id"], "paused")
    runs.revision = "modified"
    with pytest.raises(ValueError, match="configuration"):
        await actions["resume"]({"run_id": launched["run_id"], "step_id": "break", "attempt": 1, "fingerprint": paused["fingerprint"]}, context(runs))
    await actions["cancel"]({"run_id": launched["run_id"]}, context(runs))
    assert (await done(plugin, launched["run_id"]))["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reject", "cancel", "expiry"])
async def test_phase2_checkpoint_stop_never_dispatches_downstream(plugin, kind):
    from dataclasses import replace

    _, actions, service, runs = plugin
    if kind == "expiry":
        service.config["pause_timeout_seconds"] = 1
    launched = await launch(
        plugin,
        "const a=await agent({stepId:'a',agentRef:'lead_agent',task:'data'});await humanCheckpoint({stepId:'confirm',sourceStepId:'a',artifactVersion:a.artifactVersion});return await agent({stepId:'b',agentRef:'lead_agent',task:'never'});",
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    if kind == "reject":
        await actions["decide"]({"run_id": run_id, "step_id": "confirm", "attempt": 1, "artifact_version": paused["checkpoints"][0]["artifact_version"], "decision": "reject"}, replace(context(runs), interaction="session"))
    elif kind == "cancel":
        await actions["cancel"]({"run_id": run_id}, context(runs))
    result = await done(plugin, run_id)
    assert result["status"] == ("cancelled" if kind == "cancel" else "failed")
    assert len(runs.starts) == 1
    assert not service.processes


@pytest.mark.asyncio
async def test_phase2_pause_does_not_consume_execution_budget_and_duplicate_resume_is_fenced(plugin):
    _, actions, service, runs = plugin
    service.config["timeout_seconds"] = 1
    launched = await launch(plugin, "await pause({stepId:'first'});await pause({stepId:'second'});return 42;")
    run_id = launched["run_id"]
    first = await waiting(plugin, run_id, "paused")
    await asyncio.sleep(1.1)
    payload = {"run_id": run_id, "step_id": "first", "attempt": 1, "fingerprint": first["fingerprint"]}
    await actions["resume"](payload, context(runs))
    async with asyncio.timeout(5):
        while True:
            second = await actions["get"]({"run_id": run_id}, context(runs))
            if len(second["checkpoints"]) == 2:
                break
            await asyncio.sleep(0.01)
    await actions["resume"](payload, context(runs))
    assert (await actions["get"]({"run_id": run_id}, context(runs)))["checkpoints"][1]["status"] == "pending"
    await actions["resume"]({**payload, "step_id": "second"}, context(runs))
    assert (await done(plugin, run_id))["result"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script",
    [
        "await humanCheckpoint({stepId:'c',sourceStepId:'fake',artifactVersion:'approved'});",
        "pause({stepId:'p'}); await agent({stepId:'a',agentRef:'lead_agent',task:'forbidden'});",
        "await pause({stepId:'p'});",
    ],
)
async def test_phase2_fail_closed_checkpoint_and_restart(plugin, script):
    _, actions, service, runs = plugin
    launched = await launch(plugin, script)
    run_id = launched["run_id"]
    if script == "await pause({stepId:'p'});":
        paused = await waiting(plugin, run_id, "paused")
        with pytest.raises(ValueError):
            await actions["delete"]({"run_id": run_id}, context(runs))
        await service.stop()
        # Simulate a crash-retained record and a new Gateway instance.
        record = await asyncio.to_thread(service.store.get, "alice", run_id)
        record["status"] = "paused"
        await asyncio.to_thread(service.store.put, "alice", record)
        from deerflow_extension_workflows.service import Workflows

        replacement = Workflows(service.config)
        await replacement.start(None)
        try:
            assert (await replacement.get({"run_id": run_id}, context(runs)))["status"] == "recoverable"
            with pytest.raises(ValueError):
                await replacement.resume({"run_id": run_id, "step_id": "p", "attempt": 1, "fingerprint": paused["fingerprint"]}, context(runs))
        finally:
            await replacement.stop()
    else:
        assert (await done(plugin, run_id))["status"] == "failed"
    assert not runs.starts


@pytest.mark.asyncio
async def test_phase2_real_gateway_output_checkpoint(plugin, gateway_runtime):
    from dataclasses import replace

    runs, *_ = gateway_runtime
    _, actions, service, _ = plugin
    launched = await actions["launch"](
        {"request_id": "real-approval", "script": "const a=await agent({stepId:'a',agentRef:'lead_agent',task:'first'});await humanCheckpoint({stepId:'confirm',sourceStepId:'a',artifactVersion:a.artifactVersion});return a.output;"},
        context(runs),
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    retained = await actions["get_step"]({"run_id": run_id, "step_id": "a"}, context(runs))
    assert retained["artifact_version"] == paused["checkpoints"][0]["artifact_version"]
    await actions["decide"]({"run_id": run_id, "step_id": "confirm", "attempt": 1, "artifact_version": retained["artifact_version"], "decision": "approve"}, replace(context(runs), interaction="session"))
    await service.wait_idle(run_id)
    assert (await actions["get"]({"run_id": run_id}, context(runs)))["result"] == retained["output"]


@pytest.mark.asyncio
async def test_phase2_disconnected_decision_still_publishes_exactly_once(plugin, monkeypatch):
    from dataclasses import replace

    _, actions, service, runs = plugin
    launched = await launch(plugin, "const a=await agent({stepId:'a',agentRef:'lead_agent',task:'x'});await humanCheckpoint({stepId:'confirm',sourceStepId:'a',artifactVersion:a.artifactVersion});return 42;")
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    decision = {"run_id": run_id, "step_id": "confirm", "attempt": 1, "artifact_version": paused["checkpoints"][0]["artifact_version"], "decision": "approve"}
    persisted, release = asyncio.Event(), asyncio.Event()
    original = service.save

    async def hold(owner, record):
        await original(owner, record)
        if record["status"] == "waiting_approval" and record["checkpoints"][0]["status"] == "approved":
            persisted.set()
            await release.wait()

    monkeypatch.setattr(service, "save", hold)
    caller = asyncio.create_task(actions["decide"](decision, replace(context(runs), interaction="session")))
    await asyncio.wait_for(persisted.wait(), 5)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    assert (await done(plugin, run_id))["result"] == 42
    assert len(runs.starts) == 1


@pytest.mark.asyncio
async def test_phase2_inspection_example_reviews_each_stage_and_final_output(plugin, monkeypatch):
    from dataclasses import replace

    _, actions, _, runs = plugin
    original = runs.answer

    async def answer(run, input):
        await original(run, input)
        task = json.loads(input["messages"][0]["content"])
        if isinstance(task, dict) and task.get("instruction", "").startswith("Return JSON with verdict"):
            runs.threads[run.thread_id]["values"]["messages"][-1]["content"] = json.dumps({"verdict": "ready"})

    monkeypatch.setattr(runs, "answer", answer)
    script = (ROOT / "examples/deerflow-extension-workflows/examples/inspection.workflow.js").read_text(encoding="utf-8")
    launched = await launch(
        plugin, script, args={"complianceAgent": "lead_agent", "ingredientAgent": "lead_agent", "reportAgent": "lead_agent", "reviewerAgent": "lead_agent", "product": "synthetic", "referenceDate": "2026-10-15", "formula": []}
    )
    run_id = launched["run_id"]
    for step_id, calls in [("confirm-evidence", 1), ("confirm-findings", 2), ("confirm-final-report", 4)]:
        async with asyncio.timeout(5):
            while True:
                result = await actions["get"]({"run_id": run_id}, context(runs))
                checkpoint = next((c for c in result["checkpoints"] if c["step_id"] == step_id), None)
                if checkpoint and result["status"] == "waiting_approval":
                    break
                await asyncio.sleep(0.01)
        assert len(runs.starts) == calls
        await actions["decide"]({"run_id": run_id, "step_id": step_id, "attempt": 1, "artifact_version": checkpoint["artifact_version"], "decision": "approve"}, replace(context(runs), interaction="session"))
    result = await done(plugin, run_id)
    assert result["status"] == "completed", result
    assert result["result"]["status"] == "human_confirmed_report"
    assert result["result"]["artifactVersion"] == result["checkpoints"][-1]["artifact_version"]


@pytest.mark.asyncio
async def test_immutable_file_review_and_downstream_consume_same_version(plugin):
    import base64
    from dataclasses import replace

    _, actions, _, runs = plugin
    launched = await launch(
        plugin,
        """
await agent({stepId:'report',agentRef:'lead_agent',task:'create file'});
const file=await captureArtifact({stepId:'file',sourceStepId:'report',path:'/mnt/user-data/outputs/report.pdf'});
await humanCheckpoint({stepId:'confirm-file',sourceStepId:'file',artifactVersion:file.artifactVersion});
return await readArtifact({artifactVersion:file.artifactVersion});
""",
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    file = paused["artifacts"][0]
    assert file["sha256"] and file["source_run_id"]
    with pytest.raises(ValueError, match="approved"):
        await actions["read_artifact"]({"run_id": run_id, "version": file["version"]}, context(runs))
    preview = await actions["get_artifact"]({"run_id": run_id, "version": file["version"]}, context(runs))
    runs.file_content = b"overwritten source after preview"
    decision = {"run_id": run_id, "step_id": "confirm-file", "attempt": 1, "artifact_version": file["version"], "decision": "approve"}
    with pytest.raises(ValueError):
        await actions["decide"]({**decision, "artifact_version": "different-version"}, replace(context(runs), interaction="session"))
    await actions["decide"](decision, replace(context(runs), interaction="session"))
    result = await done(plugin, run_id)
    assert result["status"] == "completed", result
    assert result["result"] == preview
    assert base64.b64decode(result["result"]["content_base64"]) == b"original file"
    source = await actions["get_step"]({"run_id": run_id, "step_id": "report"}, context(runs))
    assert source["configuration_evidence"]["run_id"] == source["run_id"]


@pytest.mark.asyncio
async def test_file_reference_requires_approval_before_child_admission(plugin):
    launched = await launch(
        plugin,
        "await agent({stepId:'a',agentRef:'lead_agent',task:'file'});"
        "const f=await captureArtifact({stepId:'f',sourceStepId:'a',path:'/mnt/user-data/outputs/report.pdf'});"
        "return await agent({stepId:'b',agentRef:'lead_agent',task:'read',artifacts:[f.artifactVersion]});",
    )
    result = await done(plugin, launched["run_id"])
    assert result["status"] == "failed"
    assert len(plugin[3].starts) == 1


@pytest.mark.asyncio
async def test_approved_file_reference_is_bound_to_child_input(plugin):
    from dataclasses import replace

    _, actions, _, runs = plugin
    launched = await launch(
        plugin,
        "await agent({stepId:'a',agentRef:'lead_agent',task:'file'});"
        "const f=await captureArtifact({stepId:'f',sourceStepId:'a',path:'/mnt/user-data/outputs/report.pdf'});"
        "await humanCheckpoint({stepId:'ok',sourceStepId:'f',artifactVersion:f.artifactVersion});return await agent({stepId:'b',agentRef:'lead_agent',task:'read',artifacts:[f.artifactVersion]});",
    )
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    version = paused["artifacts"][0]["version"]
    await actions["decide"]({"run_id": run_id, "step_id": "ok", "attempt": 1, "artifact_version": version, "decision": "approve"}, replace(context(runs), interaction="session"))
    result = await done(plugin, run_id)
    assert result["status"] == "completed", result
    step = await actions["get_step"]({"run_id": run_id, "step_id": "b"}, context(runs))
    task = json.loads(runs.starts[-1][1]["messages"][0]["content"])
    assert step["input_artifacts"] == task["approved_artifacts"]
    assert task["approved_artifacts"][0]["version"] == version
    assert task["approved_artifacts"][0]["sha256"] == paused["artifacts"][0]["sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_parallel_approved_file_consumers_reserve_atomically(plugin, monkeypatch, duplicate):
    import threading
    from dataclasses import replace

    _, actions, service, runs = plugin
    service.config["max_calls"] = 8 if duplicate else 2
    script = """
await agent({stepId:'source',agentRef:'lead_agent',task:'file'});
const f=await captureArtifact({stepId:'file',sourceStepId:'source',path:'/mnt/user-data/outputs/report.pdf'});
await humanCheckpoint({stepId:'confirm',sourceStepId:'file',artifactVersion:f.artifactVersion});
return await Promise.all([
agent({stepId:'consumer',agentRef:'lead_agent',task:'read',artifacts:[f.artifactVersion]}),
agent({stepId:args.second,agentRef:'lead_agent',task:'read',artifacts:[f.artifactVersion]})]);
"""
    launched = await launch(plugin, script, args={"second": "consumer" if duplicate else "other"})
    run_id = launched["run_id"]
    paused = await waiting(plugin, run_id)
    original = service.store.artifact
    barrier = threading.Barrier(2, timeout=5)
    reads = []
    lock = threading.Lock()

    def synchronized(*args):
        value = original(*args)
        with lock:
            reads.append(args)
            decision_read = len(reads) == 1
        if not decision_read:
            barrier.wait()
        return value

    monkeypatch.setattr(service.store, "artifact", synchronized)
    await actions["decide"]({"run_id": run_id, "step_id": "confirm", "attempt": 1, "artifact_version": paused["artifacts"][0]["version"], "decision": "approve"}, replace(context(runs), interaction="session"))
    result = await done(plugin, run_id)
    assert len(reads) == 3 and not barrier.broken
    assert result["status"] == "failed", result
    assert len(result["steps"]) <= 2
    assert len(runs.starts) <= 2
    assert len({s["step_id"] for s in result["steps"]}) == len(result["steps"])


class ValidatingRuns:
    """Wraps every delegated operation in the host's per-operation validator gate."""

    def __init__(self, runs, validator):
        self._runs = runs
        self._validator = validator

    def __getattr__(self, name):
        attribute = getattr(self._runs, name)
        if not callable(attribute):
            return attribute

        async def operation(*args, **kwargs):
            await self._validator()
            return await attribute(*args, **kwargs)

        return operation


class Restorer:
    """Host-side delegated restore stub; the real host revalidates the grant on
    every operation of the returned handle, including before publication."""

    def __init__(self, runs):
        self.runs = runs
        self.calls = []

    async def __call__(self, *, user_id, grant, validator=None, plugin_namespace=None):
        self.calls.append((user_id, grant, plugin_namespace))
        return self.runs if validator is None else ValidatingRuns(self.runs, validator)


async def crash_like_record(service, run_id, owner="alice"):
    """What a SIGKILL leaves: recoverable, children back at their queued window."""
    record = await asyncio.to_thread(service.store.get, owner, run_id)
    record["status"] = "recoverable"
    record["error"] = None
    for row in record["steps"]:
        if row["status"] in ("queued", "creating_thread", "admitting", "running", "cancelled"):
            row["status"] = "queued"
            row["run_id"] = None
            row.pop("error", None)
    # A graceful stop records an error response for the in-flight frame; a real
    # crash loses it, leaving the frame unanswered for replay to re-dispatch.
    for item in record["journal"]:
        item["responses"] = None
    await asyncio.to_thread(service.store.put, owner, record)
    return record


@pytest.mark.asyncio
async def test_unattended_recovery_requires_session_opt_in_and_capture(plugin):
    from dataclasses import replace

    _, actions, service, runs = plugin
    with pytest.raises(ValueError, match="Unattended recovery requires a session-authenticated launch"):
        await actions["launch"]({"request_id": "a", "script": "return 1;", "args": {}, "unattended_recovery": True}, context(runs))
    with pytest.raises(ValueError, match="unattended_recovery must be boolean"):
        await actions["launch"]({"request_id": "b", "script": "return 1;", "args": {}, "unattended_recovery": "yes"}, replace(context(runs), interaction="session"))
    session = replace(context(runs), interaction="session")
    plain = await actions["launch"]({"request_id": "c", "script": "return 1;"}, session)
    assert (await asyncio.to_thread(service.store.get, "alice", plain["run_id"]))["grant"] is None
    granted = await actions["launch"]({"request_id": "d", "script": "return 1;", "unattended_recovery": True}, session)
    record = await asyncio.to_thread(service.store.get, "alice", granted["run_id"])
    assert record["grant"] == {
        "authority": {"token_version": 0, "source": "session", "permissions": ["runs:create", "threads:write"]},
        "expires_at": pytest.approx(time.time() + service.config["pause_timeout_seconds"], abs=5),
        "revoked": False,
        "version": 1,
    }
    # The grant is authority metadata and never projected to API responses.
    assert "grant" not in await actions["get"]({"run_id": granted["run_id"]}, context(runs))


@pytest.mark.asyncio
async def test_unattended_recovery_resumes_crashed_workflow_to_child_results(plugin):
    from dataclasses import replace
    from types import SimpleNamespace

    from deerflow_extension_workflows.constants import NAMESPACE
    from deerflow_extension_workflows.service import Workflows

    _, actions, service, runs = plugin
    script = "const a = await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});const b = await agent({stepId:'b',agentRef:'lead_agent',task:'second'});return b.output;"
    launched = await actions["launch"]({"request_id": "crash", "script": script, "unattended_recovery": True}, replace(context(runs), interaction="session"))
    run_id = launched["run_id"]
    # Freeze the crash window: the step row is saved queued, admission never starts.
    gate = asyncio.Event()
    original_create = runs.create_thread

    async def gated_create(**kwargs):
        await gate.wait()
        return await original_create(**kwargs)

    runs.create_thread = gated_create
    for _ in range(500):
        record = await asyncio.to_thread(service.store.get, "alice", run_id)
        if record["steps"]:
            break
        await asyncio.sleep(0.01)
    gate.set()
    await service.stop()
    runs.create_thread = original_create
    record = await crash_like_record(service, run_id)
    # Nothing was truly admitted before the crash; drop the interrupted stand-ins.
    stale_thread = record["steps"][0]["thread_id"]
    runs.runs = {key: value for key, value in runs.runs.items() if value.thread_id != stale_thread}

    restorer = Restorer(runs)
    replacement = Workflows(service.config)
    await replacement.start(SimpleNamespace(agent_runs_restore=restorer))
    try:
        for _ in range(500):
            if run_id in replacement.entries:
                break
            await asyncio.sleep(0.01)
        assert run_id in replacement.entries, "unattended recovery never resumed the workflow"
        runs.release.set()
        await asyncio.wait_for(replacement.wait_idle(run_id), 10)
        final = await replacement.get({"run_id": run_id}, context(runs))
        assert final["status"] == "completed", (final.get("error"), [(s["step_id"], s["status"], s.get("error")) for s in final["steps"]])
        # The unadmitted child was re-dispatched with its original identity and key.
        assert final["steps"][0]["attempt"] == 1
        assert final["steps"][0]["idempotency_key"] == record["steps"][0]["idempotency_key"]
        assert final["steps"][0]["thread_id"] == record["steps"][0]["thread_id"]
        assert final["result"] == {"echo": "second"}
        assert restorer.calls == [("alice", {"token_version": 0, "source": "session", "permissions": ["runs:create", "threads:write"]}, NAMESPACE)]
    finally:
        gate.set()
        runs.release.set()
        await replacement.stop()


@pytest.mark.asyncio
async def test_cancelling_a_recovered_workflow_keeps_child_cleanup_authorized(plugin):
    from dataclasses import replace
    from types import SimpleNamespace

    from deerflow_extension_workflows.service import Workflows

    _, actions, service, runs = plugin
    launched = await actions["launch"](
        {"request_id": "recancel", "script": "return await agent({stepId:'a',agentRef:'lead_agent',task:'blocked'});", "unattended_recovery": True},
        replace(context(runs), interaction="session"),
    )
    run_id = launched["run_id"]
    # Freeze the crash window: the step row is saved queued, admission never starts.
    gate = asyncio.Event()
    original_create = runs.create_thread

    async def gated_create(**kwargs):
        await gate.wait()
        return await original_create(**kwargs)

    runs.create_thread = gated_create
    for _ in range(500):
        record = await asyncio.to_thread(service.store.get, "alice", run_id)
        if record["steps"]:
            break
        await asyncio.sleep(0.01)
    gate.set()
    await service.stop()
    runs.create_thread = original_create
    record = await crash_like_record(service, run_id)
    stale_thread = record["steps"][0]["thread_id"]
    runs.runs = {key: value for key, value in runs.runs.items() if value.thread_id != stale_thread}

    replacement = Workflows(service.config)
    await replacement.start(SimpleNamespace(agent_runs_restore=Restorer(runs)))
    try:
        for _ in range(500):
            if runs.entered.is_set() and replacement.entries.get(run_id) is not None:
                break
            await asyncio.sleep(0.01)
        assert runs.entered.is_set(), "recovered workflow never re-admitted its child"
        # The delegated handle is the only authorized path to the running child;
        # revoking before cleanup would strand it in needs_reconciliation.
        # Cancel on the replacement service: the fixture's actions are bound to
        # the original, which stop() already made unavailable.
        assert (await replacement.cancel({"run_id": run_id}, context(runs)))["status"] == "cancelling"
        await asyncio.wait_for(replacement.wait_idle(run_id), 10)
        final = await replacement.get({"run_id": run_id}, context(runs))
        assert final["status"] == "cancelled", (final.get("error"), [(s["step_id"], s["status"], s.get("error")) for s in final["steps"]])
        assert final["steps"][0]["status"] == "cancelled", final["steps"][0]
        persisted = await asyncio.to_thread(replacement.store.get, "alice", run_id)
        assert persisted["grant"]["revoked"] is True
    finally:
        gate.set()
        runs.release.set()
        await replacement.stop()


@pytest.mark.asyncio
async def test_revoked_or_expired_grants_stay_on_the_manual_path(plugin):
    from dataclasses import replace
    from types import SimpleNamespace

    from deerflow_extension_workflows.service import Workflows

    _, actions, service, runs = plugin
    service.config["pause_timeout_seconds"] = 1
    launched = await actions["launch"]({"request_id": "paused", "script": "await pause({stepId:'p'});", "unattended_recovery": True}, replace(context(runs), interaction="session"))
    run_id = launched["run_id"]
    await waiting(plugin, run_id, "paused")
    await service.stop()
    await crash_like_record(service, run_id)

    # Revoked: the owner's cancellation withdrew the standing authority.
    record = await asyncio.to_thread(service.store.get, "alice", run_id)
    record["grant"]["revoked"] = True
    await asyncio.to_thread(service.store.put, "alice", record)
    restorer = Restorer(runs)
    replacement = Workflows(service.config)
    await replacement.start(SimpleNamespace(agent_runs_restore=restorer))
    try:
        await asyncio.sleep(0.05)
        assert not restorer.calls and run_id not in replacement.entries
        assert (await replacement.get({"run_id": run_id}, context(runs)))["status"] == "recoverable"
        # Manual session recovery is unaffected by the unusable grant.
        recovered = await replacement.recover({"run_id": run_id}, replace(context(runs), interaction="session"))
        assert recovered["status"] == "queued"
    finally:
        await replacement.stop()


@pytest.mark.asyncio
async def test_expired_grant_never_restores_authority(plugin):
    from dataclasses import replace
    from types import SimpleNamespace

    from deerflow_extension_workflows.service import Workflows

    _, actions, service, runs = plugin
    service.config["pause_timeout_seconds"] = 1
    launched = await actions["launch"]({"request_id": "stale", "script": "await pause({stepId:'p'});", "unattended_recovery": True}, replace(context(runs), interaction="session"))
    run_id = launched["run_id"]
    await waiting(plugin, run_id, "paused")
    await service.stop()
    await crash_like_record(service, run_id)
    await asyncio.sleep(1.1)  # the bounded mint-time TTL lapses

    restorer = Restorer(runs)
    replacement = Workflows(service.config)
    await replacement.start(SimpleNamespace(agent_runs_restore=restorer))
    try:
        await asyncio.sleep(0.05)
        assert not restorer.calls and run_id not in replacement.entries
        assert (await replacement.get({"run_id": run_id}, context(runs)))["status"] == "recoverable"
    finally:
        await replacement.stop()
