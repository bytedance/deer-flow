"""Read-only knowledge base card projection through mock WeKnora responses."""

import asyncio
import os
from types import SimpleNamespace

import httpx
import pytest

from deerflow_extension_knowledge_suite.management.catalog import WeKnoraCatalog

_R = "test-retrieve-value-77"
_M = "test-management-value-77"


def _row(identity="kb-1", tenant=123, **metadata):
    return {"id": identity, "tenant_id": tenant, "name": "Card title", **metadata}


def _libraries(monkeypatch, rows, *, display=True):
    monkeypatch.setenv("TEST_CARD_R", _R)
    monkeypatch.setenv("TEST_CARD_M", _M)
    paths = []

    def handler(request):
        assert request.headers["x-api-key"] == _R
        assert request.headers["x-tenant-id"] == "123"
        paths.append((request.method, request.url.path))
        return httpx.Response(200, json={"success": True, "data": rows})

    catalog = WeKnoraCatalog(transport=httpx.MockTransport(handler))
    connection = SimpleNamespace(base_url="http://weknora-fixture", tenant_id="123", read_api_key_env="TEST_CARD_R", api_key_env="TEST_CARD_M")
    options = {"include_card_metadata": True} if display else {}
    result = asyncio.run(catalog.libraries(connection, **options))
    assert paths == [("GET", "/api/v1/knowledge-bases")]
    return result["items"]


def test_card_uses_only_existing_same_tenant_weknora_metadata(monkeypatch):
    assert _libraries(
        monkeypatch,
        [
            _row(description="中文说明\r\nSecond line", knowledge_count=7, updated_at="2026-12-03T13:15:28.123400000+08:00", document_count=1000, opaque_secret="not forwarded"),
            _row("foreign", 9, description="Excluded", knowledge_count=3, updated_at="2026-12-03T05:15:28Z"),
            _row("old"),
        ],
    ) == [
        {"id": "kb-1", "title": "Card title", "description": "中文说明\nSecond line", "document_count": 7, "updated_at": "2026-12-03T05:15:28.1234Z"},
        {"id": "old", "title": "Card title"},
    ]


def test_empty_description_zero_count_and_nanoseconds_are_real_values(monkeypatch):
    [card] = _libraries(
        monkeypatch,
        [
            _row(description="", knowledge_count=0, updated_at="2026-12-03T05:15:28.000000001Z"),
        ],
    )
    assert card == {"id": "kb-1", "title": "Card title", "description": "", "document_count": 0, "updated_at": "2026-12-03T05:15:28.000000001Z"}


@pytest.mark.parametrize(
    ("description", "count", "timestamp"),
    [
        (_R, True, "2026-12-03T05:15:28"),
        ("before-" + _M + "-after", -1, "no date"),
        ("hidden\u0000control", "7", "0001-01-01T00:00:00Z"),
        ("bidi\u202econtrol", 2**53, "2026-12-03T05:15:28+01:60"),
        ("x" * 2001, 0.0, "2026-13-03T05:15:28Z"),
        ({"not": "text"}, None, "2026-12-03T05:15:28-00:00"),
    ],
)
def test_rejects_unsafe_or_unavailable_optional_metadata(monkeypatch, description, count, timestamp):
    assert _libraries(monkeypatch, [_row(description=description, knowledge_count=count, updated_at=timestamp)]) == [
        {"id": "kb-1", "title": "Card title"},
    ]


def test_default_catalog_never_reads_management_environment_or_card_fields(monkeypatch):
    getenv = os.getenv

    def read_without_management(name, *args):
        assert name != "TEST_CARD_M"
        return getenv(name, *args)

    monkeypatch.setattr("deerflow_extension_knowledge_suite.management.catalog.os.getenv", read_without_management)
    assert _libraries(monkeypatch, [_row(description="Card-only", knowledge_count=1)], display=False) == [
        {"id": "kb-1", "title": "Card title"},
    ]


@pytest.mark.parametrize("kind", ["faq", "wiki"])
def test_non_document_base_has_no_document_count(monkeypatch, kind):
    [card] = _libraries(monkeypatch, [_row(type=kind, description="Keep this", knowledge_count=0, chunk_count=29)])
    assert card == {"id": "kb-1", "title": "Card title", "description": "Keep this"}
