"""Test-only observer for lead compactions in an isolated benchmark worker."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from deerflow_extension_api import CompactionEvent, ExtensionData, TaskInfo

from scripts.benchmark.agent_tasks.core.evidence import CompactionFacts, EventIdentity, ProviderDescriptor
from scripts.benchmark.agent_tasks.core.evidence.compaction import EVIDENCE
from scripts.benchmark.agent_tasks.runtime import collector

OBSERVER_NAME = "fixture:context-compaction"


def descriptor() -> ProviderDescriptor:
    return ProviderDescriptor(
        name=OBSERVER_NAME,
        version="1",
        kind="observer",
        provides=(EVIDENCE,),
        scope=("lead",),
        digest=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        registration="context_compaction_observer",
        approved=True,
    )


class CompactionObserver:
    def __init__(self, provider: ProviderDescriptor):
        self.identity = provider.identity()
        # A delayed callback belongs to the worker that installed this instance.
        self.collector = collector.active()

    async def on_context_compacted(self, app_store: ExtensionData, task_store: ExtensionData, event: CompactionEvent) -> None:
        active = self.collector
        if active is None:
            return
        try:
            info = task_store.get(TaskInfo)
            if info is None or info.kind != "lead" or task_store.scope_id != info.task_id or info.task_id != info.run_id or (event.task_id, event.run_id, event.thread_id) != (info.task_id, info.run_id, info.thread_id):
                active.note_gap(EVIDENCE, "the compaction does not identify its lead task")
                return
            identity = EventIdentity(run_id=info.run_id, thread_id=info.thread_id, host_task_id=info.task_id, caller=info.kind)
            facts = CompactionFacts.model_validate(event, from_attributes=True)
            await asyncio.to_thread(active.record_event, EVIDENCE, OBSERVER_NAME, identity, facts.model_dump(mode="json"))
        except asyncio.CancelledError:
            active.note_gap(EVIDENCE, "the compaction callback was cancelled")
            raise
        except Exception as error:
            active.note_gap(EVIDENCE, f"compaction observer failed: {type(error).__name__}")


def install(registry: Any, config: Mapping[str, Any]) -> None:
    provider = descriptor()
    if config["identity"] != provider.identity():
        raise ValueError("the planned identity differs from the compaction observer")
    registry.context_compaction_observer(CompactionObserver(provider))
