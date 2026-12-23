"""Regression anchors: generic knowledge tools must load config off the loop.

``execute_knowledge_search()`` falls back to ``get_app_config()`` when the
runtime context carries no ``AppConfig`` snapshot. That loader stats and
hashes ``config.yaml`` and ``extensions_config.json`` on every call, so a sync
read inside the async tool stalls every run sharing the Gateway event loop.

Each case drives a real generic knowledge tool entry point against temporary
config files and a fake provider. Without a snapshot the loader must run once
on a worker thread; with an explicit ``AppConfig`` it must not run at all.
Provider invocation is asserted too, because the tool catches ``BlockingError``
and returns an error string instead of raising.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from blockbuster import BlockingError

from deerflow.config.app_config import reset_app_config
from deerflow.config.extensions_config import reset_extensions_config
from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions
from deerflow.knowledge import KnowledgeCapabilities, RetrievalResult, tools
from deerflow.knowledge.providers import GENERIC_KNOWLEDGE_TOOLS

pytestmark = pytest.mark.asyncio

_CONFIG_YAML = """\
config_version: 70
sandbox:
  use: deerflow.sandbox.local:LocalSandboxProvider
tools:
  - name: knowledge_search
    group: knowledge
    use: deerflow.knowledge.tools:knowledge_search_tool
    provider: test
  - name: knowledge_entries_search
    group: knowledge
    use: deerflow.knowledge.tools:knowledge_entries_search_tool
    provider: test
  - name: entity_relations_search
    group: knowledge
    use: deerflow.knowledge.tools:entity_relations_search_tool
    provider: test
"""

_EXPECTED_METHOD = {
    "knowledge_search": "search_scoped",
    "knowledge_entries_search": "entries_search",
    "entity_relations_search": "relations_search",
}
assert _EXPECTED_METHOD.keys() == GENERIC_KNOWLEDGE_TOOLS.keys()


@pytest_asyncio.fixture(autouse=True)
async def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config_path = tmp_path / "config.yaml"
    extensions_path = tmp_path / "extensions_config.json"
    await asyncio.to_thread(config_path.write_text, _CONFIG_YAML, encoding="utf-8")
    await asyncio.to_thread(extensions_path.write_text, json.dumps({"mcpServers": {}, "skills": {}}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions_path))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    reset_app_config()
    reset_extensions_config()
    reset_loaded_extensions()
    yield
    reset_app_config()
    reset_extensions_config()
    reset_loaded_extensions()


def _install_provider() -> SimpleNamespace:
    provider = SimpleNamespace(
        capabilities=KnowledgeCapabilities(operations=frozenset({"search", "entries_search", "relations_search"})),
        search=AsyncMock(return_value=RetrievalResult()),
        search_scoped=AsyncMock(return_value=RetrievalResult()),
        entries_search=AsyncMock(return_value=RetrievalResult()),
        relations_search=AsyncMock(return_value=RetrievalResult()),
    )
    registry = ExtensionRegistry()
    with registry.attributed_to("test:install"):
        assert registry.knowledge_provider("test", provider)
    set_loaded_extensions(registry.build())
    return provider


class _ConfigLoads:
    """Wrap the real loader and record the threads that resolved config."""

    def __init__(self, loader) -> None:
        self.loader = loader
        self.threads: list[int] = []

    def __call__(self):
        self.threads.append(threading.get_ident())
        return self.loader()


async def _invoke_tool(tool_name: str, context: dict):
    tool = getattr(tools, f"{tool_name}_tool")
    return await tool.coroutine("q", runtime=SimpleNamespace(context=context))


@pytest.mark.parametrize("tool_name", list(GENERIC_KNOWLEDGE_TOOLS))
async def test_generic_knowledge_tool_loads_fallback_config_off_the_loop(tool_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _install_provider()
    loads = _ConfigLoads(tools.get_app_config)
    monkeypatch.setattr(tools, "get_app_config", loads)

    content, _ = await _invoke_tool(tool_name, {"user_id": "alice"})

    assert not content.startswith("Error:")
    assert len(loads.threads) == 1
    assert loads.threads[0] != threading.get_ident()
    getattr(provider, _EXPECTED_METHOD[tool_name]).assert_awaited_once()


@pytest.mark.parametrize("tool_name", list(GENERIC_KNOWLEDGE_TOOLS))
async def test_generic_knowledge_tool_uses_explicit_app_config_without_loading(tool_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _install_provider()
    app_config = await asyncio.to_thread(tools.get_app_config)
    loads = _ConfigLoads(tools.get_app_config)
    monkeypatch.setattr(tools, "get_app_config", loads)

    content, _ = await _invoke_tool(tool_name, {"app_config": app_config, "user_id": "alice"})

    assert not content.startswith("Error:")
    assert loads.threads == []
    getattr(provider, _EXPECTED_METHOD[tool_name]).assert_awaited_once()


async def test_inline_config_read_actually_trips_the_gate() -> None:
    """Meta-check: the strict gate catches a config load on the event loop."""
    with pytest.raises(BlockingError):
        tools.get_app_config()
