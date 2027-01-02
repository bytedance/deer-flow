"""Capability discovery must offload manifest and integration storage reads."""

from types import SimpleNamespace

import pytest

from app.gateway.capabilities import AdapterContext, MCPAdapter
from app.gateway.routers import capabilities
from deerflow.config.extensions_config import ExtensionsConfig


@pytest.mark.asyncio
async def test_catalog_reads_files_off_loop():
    result = await capabilities.catalog()
    assert any(entry.id == "github" for entry in result)


@pytest.mark.asyncio
async def test_installation_discovery_reads_files_off_loop(tmp_path, monkeypatch):
    path = tmp_path / "extensions_config.json"
    import asyncio

    await asyncio.to_thread(path.write_text, '{"mcpServers":{"sample":{"enabled":false}},"skills":{}}')
    monkeypatch.setattr(ExtensionsConfig, "resolve_config_path", lambda *args: path)
    context = AdapterContext(SimpleNamespace(), SimpleNamespace(), "default")
    result = await MCPAdapter().list_installations(context)
    assert result[0].name == "sample"


@pytest.mark.asyncio
async def test_thread_scope_validation_reads_mcp_configuration_off_loop(tmp_path, monkeypatch):
    import asyncio

    from app.gateway.routers.threads import _validate_capability_scope
    from deerflow.capabilities.runtime import installation_id
    from deerflow.capabilities.thread_scope import ThreadCapabilityScope

    path = tmp_path / "extensions_config.json"
    await asyncio.to_thread(path.write_text, '{"mcpServers":{"sample":{"enabled":true}},"skills":{}}', encoding="utf-8")
    monkeypatch.setattr(ExtensionsConfig, "resolve_config_path", lambda *args: path)
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    request = SimpleNamespace(state=SimpleNamespace())
    await _validate_capability_scope(ThreadCapabilityScope(mcp_servers=[installation_id("sample", {})]), request)
