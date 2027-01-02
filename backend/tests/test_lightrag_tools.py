import functools
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

import deerflow.community.lightrag.formatting as lightrag_formatting
import deerflow.community.lightrag.tools as lightrag_tools
from deerflow.community.lightrag.client import LightRAGAPIError, LightRAGClient, LightRAGConnectionError
from deerflow.community.lightrag.formatting import format_retrieval_result, normalize_retrieval_result
from deerflow.config.tool_config import ToolConfig
from deerflow.knowledge import format_result
from deerflow.knowledge.sources import truncate
from deerflow.tools.tools import get_available_tools

CHUNK_ID = "71a4613a-e91b-4d3b-bdff-6f45d9ac1f80"


def _data(
    *,
    chunks: list[dict[str, Any]] | None = None,
    references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "chunks": chunks if chunks is not None else [],
        "references": references if references is not None else [],
        "entities": [],
        "relationships": [],
    }


class FakeLightRAGClient:
    def __init__(self, *, data: dict | None = None, error: Exception | None = None) -> None:
        self.data = data if data is not None else _data()
        self.error = error
        self.query_calls: list[tuple[str, dict]] = []

    async def query_data(self, query: str, **kwargs: object) -> dict:
        if self.error is not None:
            raise self.error
        self.query_calls.append((query, kwargs))
        return self.data


def _config(
    *,
    configured: bool = True,
    api_key: str | None = "lightrag-secret",
    base_url: str = "http://lightrag.test",
    mode: str = "mix",
    extra: dict[str, object] | None = None,
) -> SimpleNamespace:
    settings: dict[str, object] = {
        "base_url": base_url,
        "api_key": api_key,
        "mode": mode,
        "timeout": 30,
        "top_k": 60,
        "max_chars_per_chunk": 800,
        "max_total_chars": 8000,
    }
    settings.update(extra or {})
    search_config = ToolConfig(
        name="knowledge_search",
        group="knowledge",
        use="deerflow.community.lightrag.tools:knowledge_search_tool",
        **settings,
    )
    return SimpleNamespace(
        get_tool_config=lambda name: search_config if configured and name == "knowledge_search" else None,
    )


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeLightRAGClient, *, config: SimpleNamespace | None = None) -> None:
    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: config or _config())
    monkeypatch.setattr(lightrag_tools, "_build_client", lambda settings: fake)


@pytest.mark.anyio
async def test_knowledge_search_formats_citation_numbered_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient(
        data=_data(
            chunks=[
                {
                    "content": "Annual leave is based on years of service.",
                    "file_path": "documents/handbook.md",
                    "chunk_id": CHUNK_ID,
                    "reference_id": "3",
                },
                {
                    "content": "Sick leave requires a medical certificate.",
                    "file_path": "documents/handbook.md",
                    "chunk_id": "71a4613a-e91b-4d3b-bdff-6f45d9ac1f81",
                    "reference_id": "3",
                },
            ],
            references=[{"reference_id": "3", "file_path": "documents/handbook.md"}],
        )
    )
    _install(monkeypatch, fake)

    result = await lightrag_tools.knowledge_search("annual leave")

    assert fake.query_calls == [("annual leave", {"mode": "mix", "top_k": 60, "chunk_top_k": None})]
    assert "[1] documents/handbook.md\nAnnual leave is based on years of service." in result
    assert "[2] documents/handbook.md\nSick leave requires a medical certificate." in result
    assert "Matched documents: documents/handbook.md (2 chunks)" in result
    assert CHUNK_ID not in result


@pytest.mark.anyio
async def test_knowledge_search_resolves_missing_chunk_file_path_from_references(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient(
        data=_data(
            chunks=[{"content": "Graph-reconstructed context.", "chunk_id": CHUNK_ID, "reference_id": "7"}],
            references=[{"reference_id": "7", "file_path": "documents/graph-notes.md"}],
        )
    )
    _install(monkeypatch, fake)

    result = await lightrag_tools.knowledge_search("graph")

    assert "[1] documents/graph-notes.md\nGraph-reconstructed context." in result
    assert "Unknown document" not in result


@pytest.mark.anyio
async def test_knowledge_search_sends_configured_retrieval_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient(data=_data(chunks=[{"content": "Guide.", "file_path": "docs/guide.md"}]))
    _install(monkeypatch, fake, config=_config(mode="local", extra={"top_k": 12, "chunk_top_k": 6}))

    result = await lightrag_tools.knowledge_search("guide")

    assert fake.query_calls == [("guide", {"mode": "local", "top_k": 12, "chunk_top_k": 6})]
    assert "Guide." in result


@pytest.mark.anyio
async def test_knowledge_search_works_without_api_key_for_unauthenticated_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeLightRAGClient(data=_data(chunks=[{"content": "Open knowledge.", "file_path": "docs/open.md"}]))
    _install(monkeypatch, fake, config=_config(api_key=None))

    result = await lightrag_tools.knowledge_search("open")

    assert "Open knowledge." in result
    assert fake.query_calls


@pytest.mark.anyio
async def test_blank_api_key_is_treated_as_unauthenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient(data=_data(chunks=[{"content": "Open knowledge.", "file_path": "docs/open.md"}]))
    _install(monkeypatch, fake, config=_config(api_key="   "))

    result = await lightrag_tools.knowledge_search("open")

    assert "Open knowledge." in result
    assert fake.query_calls


@pytest.mark.anyio
async def test_missing_knowledge_search_config_returns_english_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient()
    _install(monkeypatch, fake, config=_config(configured=False))

    result = await lightrag_tools.knowledge_search("leave")

    assert result == "Error: knowledge_search is not configured; add its LightRAG settings to the tools list in config.yaml."
    assert fake.query_calls == []


@pytest.mark.anyio
async def test_invalid_settings_return_english_guidance_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeLightRAGClient()
    _install(monkeypatch, fake, config=_config(mode="vector"))

    with caplog.at_level(logging.WARNING, logger="deerflow.community.lightrag.tools"):
        result = await lightrag_tools.knowledge_search("leave")

    assert result == "Error: Invalid LightRAG settings for knowledge_search; check config.yaml."
    assert "vector" not in caplog.text
    assert fake.query_calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://lightrag-secret@lightrag.test",
        "http://lightrag%2Dsecret@lightrag.test",
        "http://user:lightrag-secret@lightrag.test",
    ],
)
async def test_base_url_with_plain_or_encoded_userinfo_is_rejected_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    base_url: str,
) -> None:
    fake = FakeLightRAGClient()
    _install(monkeypatch, fake, config=_config(base_url=base_url))

    with caplog.at_level(logging.WARNING, logger="deerflow.community.lightrag.tools"):
        result = await lightrag_tools.knowledge_search("leave")

    assert result == "Error: Invalid LightRAG settings for knowledge_search; check config.yaml."
    assert "lightrag-secret" not in result
    assert "lightrag-secret" not in caplog.text
    assert "lightrag%2Dsecret" not in caplog.text
    assert fake.query_calls == []


@pytest.mark.anyio
async def test_empty_query_has_english_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient()
    _install(monkeypatch, fake)

    result = await lightrag_tools.knowledge_search("   ")

    assert result == "Error: query must not be empty."
    assert fake.query_calls == []


@pytest.mark.anyio
async def test_empty_retrieval_has_explicit_english_message(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient()
    _install(monkeypatch, fake)

    result = await lightrag_tools.knowledge_search("nothing")

    assert result == "No relevant content found."


@pytest.mark.anyio
async def test_api_error_is_returned_as_readable_text_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeLightRAGClient(error=LightRAGAPIError("RAG query is too short"))
    _install(monkeypatch, fake)

    with caplog.at_level(logging.WARNING, logger="deerflow.community.lightrag.tools"):
        result = await lightrag_tools.knowledge_search("ab")

    assert result == "Error: RAG query is too short"
    assert "too short" in caplog.text


@pytest.mark.anyio
async def test_connection_error_is_english_and_does_not_leak_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeLightRAGClient(error=LightRAGConnectionError("ConnectError: refused lightrag-secret"))
    _install(monkeypatch, fake)

    with caplog.at_level(logging.WARNING, logger="deerflow.community.lightrag.tools"):
        result = await lightrag_tools.knowledge_search("leave")

    assert result == "Error: Unable to connect to LightRAG (http://lightrag.test): ConnectError: refused [REDACTED]"
    assert "lightrag-secret" not in result
    assert "lightrag-secret" not in caplog.text


@pytest.mark.anyio
async def test_success_path_still_redacts_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLightRAGClient(data=_data(chunks=[{"content": "Accidental echo: lightrag-secret", "file_path": "docs/secret.md"}]))
    _install(monkeypatch, fake)

    result = await lightrag_tools.knowledge_search("secret")

    assert "lightrag-secret" not in result
    assert "[REDACTED]" in result


def test_formatting_uses_only_documented_chunk_fields() -> None:
    result = format_retrieval_result(
        {
            "chunks": [
                {
                    "content": "abcdefghij",
                    "file_path": "docs/policy.md",
                    "chunk_id": CHUNK_ID,
                    "reference_id": "1",
                    "unexpected_future_field": "ignored",
                }
            ],
            "references": [{"reference_id": "1", "file_path": "docs/policy.md"}],
        },
        max_chars_per_chunk=5,
        max_total_chars=1000,
    )

    assert "[1] docs/policy.md" in result
    assert "abcd…" in result
    assert "abcdefghij" not in result
    assert CHUNK_ID not in result


def test_formatting_without_chunk_file_path_or_reference_labels_unknown_document() -> None:
    result = format_retrieval_result({"chunks": [{"content": "Orphan chunk.", "chunk_id": CHUNK_ID}]})

    assert "[1] Unknown document\nOrphan chunk." in result
    assert CHUNK_ID not in result


def test_formatting_applies_total_response_truncation_in_english() -> None:
    result = format_retrieval_result(
        {"chunks": [{"content": "content " * 20, "file_path": f"documents/document-{index}.md"} for index in range(4)]},
        max_chars_per_chunk=100,
        max_total_chars=120,
    )

    assert len(result) <= 120
    assert result.endswith("… (response truncated)")


def test_retrieval_settings_load_provider_fields_and_hide_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: _config(mode="mix", extra={"top_k": 12, "chunk_top_k": 6}))

    config, error = lightrag_tools._settings_or_error()

    assert error is None
    assert config is not None
    assert str(config.base_url).rstrip("/") == "http://lightrag.test"
    assert config.mode == "mix"
    assert config.top_k == 12
    assert config.chunk_top_k == 6
    assert config.max_chars_per_chunk == 800
    assert config.max_total_chars == 8000
    assert "lightrag-secret" not in repr(config)


def test_retrieval_settings_allow_omitting_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: _config(api_key=None))

    config, error = lightrag_tools._settings_or_error()

    assert error is None
    assert config is not None
    assert config.api_key is None


def test_agent_exposes_only_query_on_single_search_tool() -> None:
    assert not hasattr(lightrag_tools, "list_knowledge_bases_tool")
    assert not hasattr(lightrag_tools, "list_knowledge_bases")
    assert lightrag_tools.knowledge_search_tool.name == "knowledge_search"
    assert lightrag_tools.knowledge_search_tool.coroutine is not None
    assert set(lightrag_tools.knowledge_search_tool.tool_call_schema.model_fields) == {"query"}


def test_tool_assembly_hides_credentials_without_network_io(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lightrag_tools, "_build_client", lambda settings: pytest.fail("tool assembly must not perform network IO"))
    tool_config = ToolConfig(
        name="knowledge_search",
        group="knowledge",
        use="deerflow.community.lightrag.tools:knowledge_search_tool",
        base_url="http://lightrag.test",
        api_key="lightrag-secret",
        mode="hybrid",
    )
    config = SimpleNamespace(
        tools=[tool_config],
        knowledge_base=SimpleNamespace(enabled=True),
        sandbox=SimpleNamespace(use="example.remote:Sandbox"),
        skill_evolution=SimpleNamespace(enabled=False),
        models=[],
        acp_agents={},
        get_model_config=lambda name: None,
    )

    tools = get_available_tools(include_mcp=False, app_config=config)
    assembled = next(tool for tool in tools if tool.name == "knowledge_search")

    assert "LightRAG" in assembled.description
    assert "lightrag-secret" not in assembled.description
    assert {tool.name for tool in tools}.isdisjoint({"list_knowledge_bases"})


def test_retrieval_settings_default_mode_matches_lightrag_request_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: _config(mode="mix"))

    config, error = lightrag_tools._settings_or_error()

    assert error is None
    assert config is not None
    assert config.mode == "mix"


def test_shared_knowledge_search_name_keeps_first_configured_entry() -> None:
    """RAGFlow and LightRAG share the ``knowledge_search`` tool name.

    This pins the config-layer behavior for that shared name so an operator
    accidentally configuring both entries gets a documented outcome (the
    first entry wins) instead of silent provider swapping.
    """
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    ragflow_entry = ToolConfig(
        name="knowledge_search",
        group="knowledge",
        use="deerflow.community.ragflow.tools:knowledge_search_tool",
    )
    lightrag_entry = ToolConfig(
        name="knowledge_search",
        group="knowledge",
        use="deerflow.community.lightrag.tools:knowledge_search_tool",
    )

    config = AppConfig(tools=[ragflow_entry, lightrag_entry], sandbox=SandboxConfig(use="example.remote:Sandbox"))

    assert config.get_tool_config("knowledge_search") is ragflow_entry


def test_lightrag_package_has_explicit_init_file() -> None:
    package_dir = Path(lightrag_tools.__file__).resolve().parent

    assert (package_dir / "__init__.py").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["selected", "disabled"])
async def test_runtime_scope_never_falls_back_to_unconstrained_lightrag(monkeypatch, mode):
    search = AsyncMock()
    monkeypatch.setattr(lightrag_tools, "_search", search)
    scope = {"version": 1, "mode": mode}
    if mode == "selected":
        scope["dataset_ids"] = ["private"]
    runtime = SimpleNamespace(context={"__knowledge_scope_execution": scope})
    content, artifact = await lightrag_tools._knowledge_search_entrypoint("q", runtime=runtime)
    assert content.startswith("Error:")
    assert artifact is None
    search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, {"version": 1, "mode": "all"}])
async def test_runtime_unfiltered_scope_preserves_lightrag_search(monkeypatch, scope):
    search = AsyncMock(return_value=("evidence", {"knowledge_sources": []}))
    monkeypatch.setattr(lightrag_tools, "_search", search)
    runtime = SimpleNamespace(context={"__knowledge_scope_execution": scope})
    content, artifact = await lightrag_tools._knowledge_search_entrypoint("q", runtime=runtime)
    assert content == "evidence"
    assert artifact is not None
    search.assert_awaited_once_with("q", with_sources=True)


LIGHTRAG_BOOLEAN_FIELDS = (
    ("timeout", "a number"),
    ("top_k", "an integer"),
    ("chunk_top_k", "an integer or null"),
    ("max_chars_per_chunk", "an integer"),
    ("max_total_chars", "an integer"),
)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(("field", "kind"), LIGHTRAG_BOOLEAN_FIELDS)
def test_lightrag_settings_reject_booleans(field: str, kind: str, value: bool) -> None:
    with pytest.raises(ValidationError, match=f"{field} must be {kind}, not a boolean"):
        lightrag_tools._LightRAGRetrievalSettings.model_validate({field: value})


def test_lightrag_settings_keep_numeric_values() -> None:
    settings = lightrag_tools._LightRAGRetrievalSettings.model_validate({"timeout": 45, "top_k": 10, "chunk_top_k": 5, "max_chars_per_chunk": 400, "max_total_chars": 2000})
    assert (settings.timeout, settings.top_k, settings.chunk_top_k) == (45.0, 10, 5)
    assert (settings.max_chars_per_chunk, settings.max_total_chars) == (400, 2000)


def test_lightrag_boolean_setting_reports_invalid_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """A boolean in config.yaml must not silently become one second of timeout."""
    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: _config(extra={"timeout": True}))

    settings, error = lightrag_tools._settings_or_error()

    assert settings is None
    assert error == "Error: Invalid LightRAG settings for knowledge_search; check config.yaml."


_KESTREL_QUERY = "What is the calibration constant of the Kestrel Array?"
_KESTREL_FILLER = "Operators reviewed telemetry and staffing for the quarter. " * 60
# LightRAG's default chunk is ~1200 tokens; the answer sits far past the 800-char head.
_KESTREL_CHUNK = {"content": f"{_KESTREL_FILLER}The calibration constant of the Kestrel Array is K7-4471-QX. {_KESTREL_FILLER}", "file_path": "kestrel.md", "chunk_id": CHUNK_ID}


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[dict[str, Any]],
    *,
    config: SimpleNamespace | None = None,
    envelope: dict[str, Any] | None = None,
) -> list[httpx.Request]:
    """Serve one /query/data payload under the real tool settings, builder and client."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=envelope or {"status": "success", "message": None, "data": _data(chunks=chunks)})

    monkeypatch.setattr(lightrag_tools, "get_app_config", lambda: config or _config())
    monkeypatch.setattr(lightrag_tools, "LightRAGClient", functools.partial(LightRAGClient, transport=httpx.MockTransport(handler)))
    return requests


def _assert_one_query_data_request(requests: list[httpx.Request], query: str) -> None:
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url == httpx.URL("http://lightrag.test/query/data")
    assert requests[0].headers["X-API-Key"] == "lightrag-secret"
    assert json.loads(requests[0].content) == {"query": query, "mode": "mix", "top_k": 60}


@pytest.mark.anyio
async def test_long_chunk_is_excerpted_around_the_query_not_cut_at_its_head(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _install_transport(monkeypatch, [_KESTREL_CHUNK])

    text, artifact = await lightrag_tools._search(_KESTREL_QUERY, with_sources=True)

    _assert_one_query_data_request(requests, _KESTREL_QUERY)
    assert "K7-4471-QX" in text
    [source] = artifact["knowledge_sources"]
    assert source["title"] == "kestrel.md"
    assert len(source["excerpt"]) <= 800
    assert source["excerpt"].startswith("…")
    assert source["excerpt"].strip("…") in _KESTREL_CHUNK["content"]


@pytest.mark.anyio
async def test_legacy_text_path_excerpts_long_chunks_around_the_query(monkeypatch: pytest.MonkeyPatch) -> None:
    requests = _install_transport(monkeypatch, [_KESTREL_CHUNK])

    text = await lightrag_tools.knowledge_search(_KESTREL_QUERY)

    _assert_one_query_data_request(requests, _KESTREL_QUERY)
    assert "K7-4471-QX" in text


@pytest.mark.anyio
@pytest.mark.parametrize("with_sources", [False, True], ids=["text", "sources"])
async def test_no_results_envelope_is_an_empty_retrieval_not_an_error(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, with_sources: bool) -> None:
    # LightRAG (v1.4.9.4+) answers an empty retrieval with this envelope.
    envelope = {"status": "failure", "message": "Query returned no results", "data": {}, "metadata": {"failure_reason": "no_results", "mode": "mix"}}
    requests = _install_transport(monkeypatch, [], envelope=envelope)

    with caplog.at_level(logging.WARNING, logger=lightrag_tools.__name__):
        # The tool entrypoint for graph calls, the text-only API otherwise.
        result = await (lightrag_tools._knowledge_search_entrypoint(_KESTREL_QUERY) if with_sources else lightrag_tools.knowledge_search(_KESTREL_QUERY))

    _assert_one_query_data_request(requests, _KESTREL_QUERY)
    if with_sources:
        result, artifact = result
        assert artifact["knowledge_sources"] == []
    assert result == "No relevant content found."
    assert caplog.records == []


@pytest.mark.anyio
@pytest.mark.parametrize("with_sources", [False, True], ids=["text", "sources"])
@pytest.mark.parametrize(
    "data",
    [pytest.param(..., id="missing"), pytest.param(None, id="null"), pytest.param([], id="list"), pytest.param(_data(chunks=[_KESTREL_CHUNK]), id="chunks")],
)
async def test_no_results_envelope_with_other_data_is_an_error(monkeypatch: pytest.MonkeyPatch, with_sources: bool, data: object) -> None:
    # Only data: {} matches LightRAG's empty retrieval; anything else must not read as zero hits.
    envelope: dict[str, Any] = {"status": "failure", "message": "Query returned no results", "metadata": {"failure_reason": "no_results", "mode": "mix"}}
    if data is not ...:
        envelope["data"] = data
    requests = _install_transport(monkeypatch, [], envelope=envelope)

    result = await (lightrag_tools._knowledge_search_entrypoint(_KESTREL_QUERY) if with_sources else lightrag_tools.knowledge_search(_KESTREL_QUERY))

    _assert_one_query_data_request(requests, _KESTREL_QUERY)
    if with_sources:
        result, artifact = result
        assert artifact["knowledge_sources"] == []
    assert result == "Error: LightRAG request failed: LightRAG returned an invalid retrieval result."


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_chars", "query"),
    [(1, _KESTREL_QUERY), (2, _KESTREL_QUERY), (3, _KESTREL_QUERY), (1, "Which seal fits pump 7?"), (2, "Which seal fits pump 7?")],
)
async def test_a_budget_without_room_for_a_query_term_keeps_the_head_path(monkeypatch: pytest.MonkeyPatch, max_chars: int, query: str) -> None:
    # No term fits, so the whole chunk reaches format_result, which cuts its head
    # and never cites a bare ellipsis, exactly as without the query excerpt.
    chunks = [{**_KESTREL_CHUNK, "content": _KESTREL_CHUNK["content"].replace("K7-4471-QX", "pump 7")}]
    requests = _install_transport(monkeypatch, chunks, config=_config(extra={"max_chars_per_chunk": max_chars}))

    text, artifact = await lightrag_tools._search(query, with_sources=True)

    _assert_one_query_data_request(requests, query)
    assert (text, artifact) == format_result(normalize_retrieval_result(_data(chunks=chunks)), max_chars_per_chunk=max_chars, max_total_chars=8000)
    if max_chars == 1:
        assert artifact["knowledge_sources"] == []
        assert text == "[1] Unattributed content\n…"


@pytest.mark.anyio
async def test_the_smallest_query_excerpt_still_cites_retrieved_text(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [{**_KESTREL_CHUNK, "content": _KESTREL_CHUNK["content"].replace("K7-4471-QX", "pump 7")}]
    _install_transport(monkeypatch, chunks, config=_config(extra={"max_chars_per_chunk": 3}))

    text, artifact = await lightrag_tools._search("Which seal fits pump 7?", with_sources=True)

    assert [source["excerpt"] for source in artifact["knowledge_sources"]] == ["…7…"]
    assert text.endswith("\n…7…")


@pytest.mark.anyio
@pytest.mark.parametrize("with_sources", [False, True], ids=["text", "sources"])
# Every 3-character run of these keys holds a non-hex character, so a citation
# hash cannot match one by chance.
@pytest.mark.parametrize("api_key", ["sk-LR-QZ9xW-Tv8M", "QZx9"], ids=["long-key", "short-key"])
async def test_no_excerpt_or_budget_cut_leaves_part_of_the_api_key(monkeypatch: pytest.MonkeyPatch, with_sources: bool, api_key: str) -> None:
    # The key sits in the title and twice beside the answer, so some budgets
    # open the excerpt inside it and others end the whole response inside it.
    content = f"{_KESTREL_FILLER}Rotate {api_key} first. The calibration constant of the Kestrel Array is K7-4471-QX. Spare {api_key}. {_KESTREL_FILLER}"
    chunks = [{**_KESTREL_CHUNK, "content": content, "file_path": f"vault/{api_key}.md"}]
    fragments = {api_key[index : index + 3] for index in range(len(api_key) - 2)}
    budgets = [{"max_chars_per_chunk": chars} for chars in range(1, 160)] + [{"max_chars_per_chunk": 100_000, "max_total_chars": chars} for chars in range(1, 100)]
    redacted = 0
    for budget in budgets:
        _install_transport(monkeypatch, chunks, config=_config(api_key=api_key, extra=budget))

        result = await lightrag_tools._search(_KESTREL_QUERY, with_sources=with_sources)

        output = json.dumps(result, ensure_ascii=False)
        assert not [fragment for fragment in fragments if fragment in output], budget
        redacted += "[REDACTED]" in output
    # The key did reach the output, as the marker, under many budgets.
    assert redacted > len(budgets) // 2


@pytest.mark.parametrize(
    ("query", "content", "expected"),
    [
        ("年假政策是什么", "无关内容。" * 400 + "年假政策：每年十五天。" + "无关内容。" * 400, "每年十五天"),
        # The term sits at the very end and a sentence boundary lies before the
        # window: opening there must not push the term out of the window.
        ("Where is the KF-240 seal kit?", "x" * 1950 + ". " + "y" * 840 + " KF-240", "KF-240"),
        # Distinct terms outrank one repeated term.
        ("pump seal torque", "pump " * 400 + "The seal torque is 355 N·m. " + "pump " * 400, "355 N·m"),
        # Matching does not lowercase the text first, so offsets survive "İ",
        # which becomes two characters when lowercased.
        ("istanbul office budget", "İ" * 1500 + " The Istanbul office budget is 9,400. " + "y" * 1500, "9,400"),
    ],
    ids=["cjk", "term-at-the-end", "distinct-terms", "length-changing-case"],
)
def test_query_excerpt_keeps_the_matching_slice(query: str, content: str, expected: str) -> None:
    excerpt = lightrag_formatting.query_excerpt(content, query, 800)

    assert expected in excerpt
    assert len(excerpt) <= 800


@pytest.mark.parametrize(
    ("content", "query", "max_chars", "expected"),
    [
        # "240" is nested in "PUMP-240-AX-17", whose end lies past the window:
        # the long match must not stretch the run that covers the short one.
        ("x" * 100 + "gas oil  PUMP-240-AX-17" + "x" * 100, "gas oil 240 PUMP-240-AX-17", 20, "gas oil  PUMP-240"),
        # Only the second, overlapping "aaa" in "aaaa" fits beside "pump".
        ("aaaapump" + "x" * 20, "pump aaa", 9, "aaapump"),
    ],
    ids=["nested-terms", "overlapping-occurrences"],
)
def test_query_excerpt_covers_every_term_one_window_can_hold(content: str, query: str, max_chars: int, expected: str) -> None:
    assert expected in lightrag_formatting.query_excerpt(content, query, max_chars)


def test_query_excerpt_without_a_matching_term_is_the_old_head() -> None:
    content = "Head sentence stays. " + "x" * 3000

    assert lightrag_formatting.query_excerpt(content, "unrelated words entirely", 800) == truncate(content, 800)


_EXCERPT_WORDS = ["pump", "Seal", "torque", "KF-240", "4.38.18", "年假", "政策", "İ", "x", ". ", "\n", " ", "。"]


@settings(max_examples=300, deadline=None)
@given(
    content=st.lists(st.sampled_from(_EXCERPT_WORDS) | st.text(max_size=8), max_size=600).map("".join),
    query=st.lists(st.sampled_from(_EXCERPT_WORDS) | st.text(max_size=6), max_size=6).map(" ".join),
    max_chars=st.integers(min_value=0, max_value=900),
)
def test_query_excerpt_is_a_bounded_verbatim_slice_holding_a_query_term(content: str, query: str, max_chars: int) -> None:
    excerpt = lightrag_formatting.query_excerpt(content, query, max_chars)

    if len(content) <= max_chars:
        assert excerpt == content
        return
    assert len(excerpt) <= max_chars
    terms = [term for term in lightrag_formatting._query_terms(query) if len(term) <= max_chars - 2]
    if not any(re.search(re.escape(term), content, re.IGNORECASE) for term in terms):
        assert excerpt == truncate(content, max_chars)
        return
    middle = excerpt.removeprefix("…").removesuffix("…")
    assert middle in content
    assert any(re.search(re.escape(term), middle, re.IGNORECASE) for term in terms)


def _most_terms_in_one_window(content: str, terms: list[str], size: int) -> int:
    """Reference model: try every window of ``size`` characters."""
    return max(sum(1 for term in terms if re.search(re.escape(term), content[start : start + size], re.IGNORECASE)) for start in range(len(content) - size + 1))


# "240" and "pump" sit inside "PUMP-240-AX-17"; "aaa" occurs twice, overlapping, in "aaaa".
_NESTED_TERMS = ["PUMP-240-AX-17", "240", "pump", "gas", "oil", "aaa"]


@settings(max_examples=600, deadline=None)
@given(
    content=st.lists(st.sampled_from([*_NESTED_TERMS, " ", "a"]), min_size=1, max_size=10).map("".join),
    query=st.permutations(_NESTED_TERMS).map(" ".join),
)
def test_query_excerpt_covers_as_many_terms_as_the_best_window(content: str, query: str) -> None:
    # Every budget, so the window edge falls inside each long match at least once.
    for max_chars in range(3, len(content)):
        size = max_chars - 2
        terms = [term for term in lightrag_formatting._query_terms(query) if len(term) <= size]
        if not any(re.search(re.escape(term), content, re.IGNORECASE) for term in terms):
            continue

        middle = lightrag_formatting.query_excerpt(content, query, max_chars).removeprefix("…").removesuffix("…")

        assert len(middle) <= size and middle in content
        assert sum(1 for term in terms if re.search(re.escape(term), middle, re.IGNORECASE)) >= _most_terms_in_one_window(content, terms, size)
