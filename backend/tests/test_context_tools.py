"""Unit tests for the Context.dev community web search + fetch tools."""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the per-tool warning set before and after each test."""
    import deerflow.community.context.tools as ctx_mod

    ctx_mod._api_key_warned = set()
    yield
    ctx_mod._api_key_warned = set()


def _mock_app_config(extra: dict | None):
    app = MagicMock()
    if extra is None:
        app.get_tool_config.return_value = None
    else:
        cfg = MagicMock()
        cfg.model_extra = extra
        app.get_tool_config.return_value = cfg
    return app


def _make_offline_httpx(handler):
    """Build an httpx proxy using httpx.MockTransport without mutating global httpx."""
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _Proxy:
        HTTPStatusError = httpx.HTTPStatusError

        @staticmethod
        def AsyncClient(**kwargs):
            kwargs.pop("transport", None)
            return real_async_client(transport=transport, **kwargs)

    return _Proxy


@pytest.mark.asyncio
async def test_web_search_normalizes_results_and_screens_urls():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Context.dev Docs",
                        "url": "https://docs.context.dev/search/web",
                        "description": "Search the web with Context.dev.",
                    },
                    {
                        "title": "Localhost blocked",
                        "url": "http://127.0.0.1/secret",
                        "description": "Should be filtered out by url_safety",
                    },
                ],
                "next_cursor": None,
            },
        )

    with (
        patch("deerflow.community.context.tools.get_app_config", return_value=_mock_app_config({"api_key": "ctxt-test-key", "max_results": 3})),
        patch("deerflow.community.context.tools.httpx", _make_offline_httpx(handler)),
    ):
        from deerflow.community.context.tools import web_search_tool

        raw = await web_search_tool.ainvoke({"query": "context.dev search"})

    results = json.loads(raw)
    assert results == [
        {
            "title": "Context.dev Docs",
            "url": "https://docs.context.dev/search/web",
            "snippet": "Search the web with Context.dev.",
        }
    ]
    assert captured["auth"] == "Bearer ctxt-test-key"
    assert captured["body"] == {"query": "context.dev search", "index": {"id": "web"}, "limit": 3}


@pytest.mark.asyncio
async def test_web_search_missing_api_key_returns_error(monkeypatch):
    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    monkeypatch.delenv("CONTEXT_API_KEY", raising=False)
    with patch("deerflow.community.context.tools.get_app_config", return_value=_mock_app_config(None)):
        from deerflow.community.context.tools import web_search_tool

        raw = await web_search_tool.ainvoke({"query": "test"})

    assert "CONTEXT_DEV_API_KEY" in json.loads(raw)["error"]


@pytest.mark.asyncio
async def test_web_search_rejects_malformed_container():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": ["bad-entry"]})

    with (
        patch("deerflow.community.context.tools.get_app_config", return_value=_mock_app_config({"api_key": "ctxt-key"})),
        patch("deerflow.community.context.tools.httpx", _make_offline_httpx(handler)),
    ):
        from deerflow.community.context.tools import web_search_tool

        raw = await web_search_tool.ainvoke({"query": "bad"})

    assert "unexpected response format" in json.loads(raw)["error"]


@pytest.mark.asyncio
async def test_web_fetch_returns_markdown_and_rejects_private_urls():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        assert body["url"] == "https://example.com/article"
        assert body["formats"] == {"markdown": True}
        return httpx.Response(
            200,
            json={
                "url": "https://example.com/article",
                "metadata": {"title": "Example Article"},
                "markdown": {"requested": True, "success": True, "data": "Hello from Context.dev"},
            },
        )

    with (
        patch("deerflow.community.context.tools.get_app_config", return_value=_mock_app_config({"api_key": "ctxt-key"})),
        patch("deerflow.community.context.tools.httpx", _make_offline_httpx(handler)),
    ):
        from deerflow.community.context.tools import web_fetch_tool

        out = await web_fetch_tool.ainvoke({"url": "https://example.com/article"})
        blocked = await web_fetch_tool.ainvoke({"url": "http://localhost:8080/admin"})

    assert out == "# Example Article\n\nHello from Context.dev"
    assert blocked == "Error: Hosted readers require a public URL"


@pytest.mark.asyncio
async def test_web_search_max_results_fallback_and_cap():
    seen_limits = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_limits.append(json.loads(request.content.decode())["limit"])
        return httpx.Response(200, json={"results": [{"title": "T", "url": "https://example.com", "description": "D"}]})

    with (
        patch("deerflow.community.context.tools.get_app_config", return_value=_mock_app_config({"api_key": "ctxt-key"})),
        patch("deerflow.community.context.tools.httpx", _make_offline_httpx(handler)),
    ):
        from deerflow.community.context.tools import web_search_tool

        await web_search_tool.ainvoke({"query": "zero", "max_results": 0})
        await web_search_tool.ainvoke({"query": "cap", "max_results": 101})

    assert seen_limits == [5, 100]


def test_doctor_checks_context_web_tools(monkeypatch, tmp_path):
    import importlib.util
    import pathlib

    doctor_path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "doctor.py"
    if not doctor_path.exists():
        doctor_path = pathlib.Path(__file__).resolve().parent.parent.parent / "scripts" / "doctor.py"
    spec = importlib.util.spec_from_file_location("_doctor_under_test", doctor_path)
    doctor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor)

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "tools:\n  - name: web_search\n    group: web\n    use: deerflow.community.context.tools:web_search_tool\n  - name: web_fetch\n    group: web\n    use: deerflow.community.context.tools:web_fetch_tool\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    monkeypatch.delenv("CONTEXT_API_KEY", raising=False)
    assert doctor.check_web_tool(cfg, tool_name="web_search", label="web_search").status == "warn"
    assert doctor.check_web_tool(cfg, tool_name="web_fetch", label="web_fetch").status == "warn"

    monkeypatch.setenv("CONTEXT_API_KEY", "ctxt-alt")
    assert doctor.check_web_tool(cfg, tool_name="web_search", label="web_search").status == "ok"
    assert doctor.check_web_tool(cfg, tool_name="web_fetch", label="web_fetch").status == "ok"

    monkeypatch.delenv("CONTEXT_API_KEY", raising=False)
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "ctxt-main")
    assert doctor.check_web_tool(cfg, tool_name="web_search", label="web_search").status == "ok"
    assert doctor.check_web_tool(cfg, tool_name="web_fetch", label="web_fetch").status == "ok"

    # Unrelated custom modules whose names contain "context" must not match Context.dev
    custom_cfg = tmp_path / "custom_config.yaml"
    custom_cfg.write_text(
        "tools:\n  - name: web_search\n    group: web\n    use: missing_contextual_search:web_search_tool\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    monkeypatch.setenv("CONTEXT_API_KEY", "ctxt-alt")
    custom_res = doctor.check_web_tool(custom_cfg, tool_name="web_search", label="web_search")
    assert custom_res.status == "fail"
