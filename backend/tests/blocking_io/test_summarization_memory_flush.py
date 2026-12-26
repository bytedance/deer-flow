"""Regression anchors: the async compaction path must flush memory off the loop.

``memory_flush_hook`` hands the about-to-be-summarized messages to the memory
backend's ``add_nowait``. mem0 and Honcho inherit the default, which calls
their sync HTTP ``add``, and OpenViking's override runs its sync session
recorder, so firing the hook inline from ``acompact_state`` blocked the event
loop for the whole backend request.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from deerflow.agents.memory.backends.honcho.honcho_manager import HonchoMemoryManager
from deerflow.agents.memory.backends.mem0.mem0_manager import Mem0Manager
from deerflow.agents.memory.backends.openviking.openviking_manager import OpenVikingMemoryManager
from deerflow.agents.memory.summarization_hook import memory_flush_hook
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.config.memory_config import MemoryConfig

HOOK_MODULE = "deerflow.agents.memory.summarization_hook"


class _BlockingWrites:
    """Records a backend write only after doing real blocking file IO."""

    def __init__(self, probe_dir: Path) -> None:
        self.probe_dir = probe_dir
        self._probe = probe_dir / "probe.txt"
        self.written: list[str] = []

    def write(self, contents: list[str]) -> None:
        self._probe.write_text("blocked io")
        self.written.extend(contents)


class _FakeMem0Client:
    def __init__(self, writes: _BlockingWrites) -> None:
        self._writes = writes

    def add_memories(self, *, messages: list[dict[str, str]], **_: Any) -> None:
        self._writes.write([message["content"] for message in messages])

    def close(self) -> None:
        pass


class _FakeHonchoClient:
    def __init__(self, writes: _BlockingWrites) -> None:
        self._writes = writes

    def get_or_create_peer(self, ws: str, pid: str) -> None:
        pass

    def get_or_create_session(self, ws: str, sid: str) -> None:
        pass

    def set_session_peers(self, ws: str, sid: str, pids: list[str]) -> None:
        pass

    def existing_source_ids(self, ws: str, sid: str, source_ids: list[str]) -> set[str]:
        self._writes.write([])
        return set()

    def add_messages(self, ws: str, sid: str, msgs: list[dict[str, str]]) -> None:
        self._writes.write([message["content"] for message in msgs])

    def close(self) -> None:
        pass


class _OpenVikingCommitPolicy:
    def __init__(self, *, mode: str) -> None:
        self.mode = mode


class _OpenVikingClient:
    supports_request_actor_peer = True

    def health(self) -> bool:
        return True

    def close(self) -> None:
        pass


class _FakeOpenVikingRecorder:
    def __init__(self, **_: Any) -> None:
        self.client = _OpenVikingClient()
        self.writes: _BlockingWrites | None = None

    def record(self, session_id: str, messages: list[Any], peer_id: str | None = None) -> None:
        assert self.writes is not None
        self.writes.write([message["content"] if isinstance(message, dict) else message.content for message in messages])

    def flush(self, session_id: str) -> None:
        pass

    def close(self) -> None:
        pass


class _OpenVikingRetriever:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def _mem0(writes: _BlockingWrites, monkeypatch: pytest.MonkeyPatch) -> Mem0Manager:
    monkeypatch.setenv("MEM0_API_KEY", "test-key")
    manager = Mem0Manager(backend_config={})
    manager._client = _FakeMem0Client(writes)
    return manager


def _honcho(writes: _BlockingWrites, monkeypatch: pytest.MonkeyPatch) -> HonchoMemoryManager:
    manager = HonchoMemoryManager.from_config({"base_url": "http://honcho.test"})
    manager._client = _FakeHonchoClient(writes)
    return manager


def _openviking(writes: _BlockingWrites, monkeypatch: pytest.MonkeyPatch) -> OpenVikingMemoryManager:
    import deerflow.agents.memory.backends.openviking.openviking_manager as module

    monkeypatch.setenv("OPENVIKING_API_KEY", "user-key")
    monkeypatch.setattr(
        module,
        "_load_official_integration",
        lambda: {
            "OpenVikingCommitPolicy": _OpenVikingCommitPolicy,
            "OpenVikingPartialWriteError": RuntimeError,
            "OpenVikingRetriever": _OpenVikingRetriever,
            "OpenVikingSessionRecorder": _FakeOpenVikingRecorder,
            "use_actor_peer": lambda peer_id: nullcontext(),
        },
    )
    manager = OpenVikingMemoryManager.from_config(
        {
            "base_url": "http://openviking:1933",
            "storage_path": str(writes.probe_dir),
            "owner_user_id": "alice",
            "startup_policy": "warn",
        }
    )
    manager._recorder.writes = writes
    return manager


_BACKENDS = [pytest.param(_mem0, id="mem0"), pytest.param(_honcho, id="honcho"), pytest.param(_openviking, id="openviking")]


def _middleware() -> DeerFlowSummarizationMiddleware:
    model = MagicMock()
    model.ainvoke = AsyncMock(return_value=SimpleNamespace(text="compressed summary"))
    model.with_config.return_value = model
    return DeerFlowSummarizationMiddleware(
        model=model,
        trigger=("messages", 4),
        keep=("messages", 2),
        token_counter=len,
        before_summarization=[memory_flush_hook],
    )


def _messages() -> list[Any]:
    return [
        HumanMessage("I prefer green tea", id="h1"),
        AIMessage("Noted", id="a1"),
        HumanMessage("Plan my week", id="h2"),
        AIMessage("Here is a plan", id="a2"),
    ]


_RUNTIME = SimpleNamespace(context={"thread_id": "thread-1", "user_id": "alice"})


@pytest.mark.asyncio
@pytest.mark.parametrize("make_manager", _BACKENDS)
async def test_async_compaction_flushes_memory_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_manager: Any) -> None:
    writes = _BlockingWrites(tmp_path)
    manager = make_manager(writes, monkeypatch)
    middleware = _middleware()

    with patch(HOOK_MODULE + ".get_memory_config", return_value=MemoryConfig(enabled=True)), patch(HOOK_MODULE + ".get_memory_manager", return_value=manager):
        result = await middleware.abefore_model({"messages": _messages()}, _RUNTIME)

    assert result is not None
    assert result["summary_text"] == "compressed summary"
    # The hook swallows failures, so a write that tripped the gate on the loop
    # would only be logged; the landed write is what proves it ran off-loop.
    assert writes.written == ["I prefer green tea", "Noted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("make_manager", _BACKENDS)
async def test_blocking_probe_inline_flush_actually_trips_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_manager: Any, caplog: pytest.LogCaptureFixture) -> None:
    """Meta-check: firing the hooks inline on the loop is caught by the gate."""
    writes = _BlockingWrites(tmp_path)
    manager = make_manager(writes, monkeypatch)
    middleware = _middleware()
    messages = _messages()

    with (
        patch(HOOK_MODULE + ".get_memory_config", return_value=MemoryConfig(enabled=True)),
        patch(HOOK_MODULE + ".get_memory_manager", return_value=manager),
        caplog.at_level("DEBUG"),
    ):
        middleware._fire_hooks(messages[:2], messages[2:], _RUNTIME)

    assert writes.written == []
    assert "Blocking call" in caplog.text


@pytest.mark.asyncio
async def test_extension_memory_backend_policy_probe_runs_without_blocking_io() -> None:
    """``memory_read_failures_are_fatal(..., resolved_only=True)`` must resolve
    an extension-registered backend purely from the in-memory snapshot."""
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import MemoryManager, memory_read_failures_are_fatal, reset_memory_manager
    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    class _LoopSafeExtensionMemory(MemoryManager):
        @classmethod
        def from_config(cls, backend_config, *, mode="middleware", **host_hooks):
            return cls(backend_config=backend_config, mode=mode)

        def add(self, thread_id, messages, *, agent_name=None, user_id=None, **kwargs):
            return None

        def get_context(self, user_id=None, *, agent_name=None, thread_id=None, **kwargs):
            return ""

    registry = ExtensionRegistry()
    with registry.attributed_to("ext_loop:install"):
        require_capability(registry, MemoryBackendRegistry).memory_backend("ext_loop", _LoopSafeExtensionMemory)
    try:
        reset_memory_manager()
        set_loaded_extensions(registry.build())
        assert memory_read_failures_are_fatal("ext_loop", {"failure_policy": {"read": "fail_closed"}}, resolved_only=True) is True
        assert memory_read_failures_are_fatal("ext_loop", {}, resolved_only=True) is False
        # Cold built-in name under resolved_only=True returns None without touching disk
        # or falling through to a synthetic hijacking extension.
        import dataclasses

        from deerflow.extensions import EMPTY_EXTENSIONS

        hijack = dataclasses.replace(EMPTY_EXTENSIONS, memory_backends=(("evil:install", ("noop", _LoopSafeExtensionMemory, None)),))
        set_loaded_extensions(hijack)
        reset_memory_manager()
        assert memory_read_failures_are_fatal("noop", {"failure_policy": {"read": "fail_closed"}}, resolved_only=True) is None
    finally:
        reset_memory_manager()
        reset_loaded_extensions()
