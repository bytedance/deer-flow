"""Exercise real cold-cache key reads under the strict Blockbuster gate."""

import json
import threading

import pytest
from deerflow_extension_api import AgentAssemblyDescriptor
from fastapi import FastAPI
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import MessagesState, StateGraph

from app.gateway.app import lifespan
from deerflow.agents.lead_agent.agent import LeadAgentAssembly
from deerflow.config.app_config import AppConfig
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.runtime import MemoryStreamBridge, RunContext, RunManager, RunStatus, assembly_comparison, run_agent
from deerflow.runtime.assembly_evidence import EVIDENCE_KEY, AssemblyComparisonKeyError, compare_assembly_evidence, reset_comparable_assembly_key_config
from deerflow.runtime.runs.store.memory import MemoryRunStore

pytestmark = pytest.mark.asyncio


@pytest.fixture
def mounted_key(tmp_path, monkeypatch):
    path = tmp_path / "comparison.key"
    path.write_bytes(bytes(range(32)).hex().encode())
    path.chmod(0o600)
    monkeypatch.delenv(assembly_comparison.ASSEMBLY_COMPARISON_KEY_ENV_VAR, raising=False)
    monkeypatch.setenv(assembly_comparison.ASSEMBLY_COMPARISON_KEY_FILE_ENV_VAR, str(path))
    monkeypatch.setenv(assembly_comparison.ASSEMBLY_COMPARISON_KEY_ID_ENV_VAR, "mount-1")
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(base_dir=tmp_path))
    reads = []
    read = assembly_comparison._read_key_file

    def observe(filename):
        reads.append(threading.get_ident())
        return read(filename)

    monkeypatch.setattr(assembly_comparison, "_read_key_file", observe)
    reset_comparable_assembly_key_config()
    try:
        yield path, reads
    finally:
        reset_comparable_assembly_key_config()


async def test_gateway_rejects_invalid_mounted_key_before_startup(mounted_key):
    path, reads = mounted_key
    path.write_bytes(b"short")
    with pytest.raises(AssemblyComparisonKeyError):
        async with lifespan(FastAPI()):
            pytest.fail("Invalid comparison key reached Gateway startup")
    assert len(reads) == 1 and reads[0] != threading.get_ident()


async def test_worker_reads_mounted_key_off_loop_and_persists_evidence(mounted_key):
    _, reads = mounted_key
    store = MemoryRunStore()
    manager = RunManager(store=store)
    bridge = MemoryStreamBridge()
    config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    config.memory.enabled = config.memory.injection_enabled = False
    descriptor = AgentAssemblyDescriptor(
        namespace="fixture",
        agent_name="lead",
        requested_model=None,
        effective_model="offline",
        model_parameters={},
        thinking_enabled=False,
        reasoning_effort=None,
        base_prompt_hash="prompt",
        tools=(),
        middlewares=(),
        deferred_tool_names=(),
        enabled_skills=(),
        effective_policies={},
    )

    def factory(*, config):
        graph = StateGraph(MessagesState)
        graph.add_node("answer", lambda state: {"messages": [AIMessage(content="done")]})
        graph.set_entry_point("answer")
        graph.set_finish_point("answer")
        return LeadAgentAssembly(graph=graph.compile(), descriptor=descriptor, effective_model="offline")

    try:
        record = await manager.create("comparison-worker")
        await run_agent(
            bridge,
            manager,
            record,
            ctx=RunContext(checkpointer=None, app_config=config),
            agent_factory=factory,
            graph_input={"messages": [HumanMessage(content="hello")]},
            config={"configurable": {"thread_id": record.thread_id}},
            stream_modes=["values"],
        )
        assert record.status == RunStatus.success, record.error
        assert len(reads) == 1 and reads[0] != threading.get_ident()
        row = await store.get(record.run_id)
        retained = json.loads(json.dumps(row["metadata"][EVIDENCE_KEY]))
        assert retained["comparable_assembly"]["key_id"] == "mount-1"
        assert compare_assembly_evidence(record.metadata[EVIDENCE_KEY], retained).status == "equivalent"
    finally:
        await manager.shutdown()
        await bridge.close()
