import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from deerflow.community.blood_browser.tools import web_fetch_tool


def _make_config(extra: dict | None = None):
    tool_cfg = SimpleNamespace(model_extra=extra or {})
    return SimpleNamespace(get_tool_config=lambda name: tool_cfg if name == "web_fetch" else None)


@pytest.mark.asyncio
async def test_web_fetch_rejects_private_or_invalid_urls():
    out = await web_fetch_tool.ainvoke({"url": "http://127.0.0.1:8080/secret"})
    assert "Error" in out or "private" in out.lower() or "invalid" in out.lower() or "blocked" in out.lower()


@pytest.mark.asyncio
async def test_web_fetch_server_url_uses_offline_httpx_transport(monkeypatch):
    monkeypatch.delenv("BLOOD_BROWSER_URL", raising=False)
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, text="# Example Page\n\nRendered via Blood Browser.")

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _PatchedHttpx:
        AsyncClient = staticmethod(lambda **kwargs: real_async_client(transport=transport, **kwargs))
        HTTPStatusError = httpx.HTTPStatusError

    with (
        patch("deerflow.community.blood_browser.tools.get_app_config", return_value=_make_config({"server_url": "http://127.0.0.1:9222/"})),
        patch("deerflow.community.blood_browser.tools.httpx", _PatchedHttpx),
    ):
        result = await web_fetch_tool.ainvoke({"url": "https://example.com/article"})

    assert captured["url"] == "http://127.0.0.1:9222/v1/markdown"
    assert captured["body"] == {"url": "https://example.com/article"}
    assert "# Example Page" in result


@pytest.mark.asyncio
async def test_web_fetch_server_url_handles_http_error(monkeypatch):
    monkeypatch.delenv("BLOOD_BROWSER_URL", raising=False)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _PatchedHttpx:
        AsyncClient = staticmethod(lambda **kwargs: real_async_client(transport=transport, **kwargs))
        HTTPStatusError = httpx.HTTPStatusError

    with (
        patch("deerflow.community.blood_browser.tools.get_app_config", return_value=_make_config({"server_url": "http://127.0.0.1:9222"})),
        patch("deerflow.community.blood_browser.tools.httpx", _PatchedHttpx),
    ):
        result = await web_fetch_tool.ainvoke({"url": "https://example.com/fail"})

    assert result == "Error: Blood Browser returned HTTP 502."


@pytest.mark.asyncio
async def test_web_fetch_cli_mode_and_missing_executable(monkeypatch):
    monkeypatch.delenv("BLOOD_BROWSER_URL", raising=False)
    monkeypatch.delenv("BLOOD_BROWSER_PATH", raising=False)
    monkeypatch.setattr("deerflow.community.blood_browser.tools.shutil.which", lambda _name: None)

    with patch("deerflow.community.blood_browser.tools.get_app_config", return_value=_make_config({})):
        missing_out = await web_fetch_tool.ainvoke({"url": "https://example.com"})
    assert "Blood Browser executable not found" in missing_out

    fake_proc = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(b"# CLI Markdown", b"")),
        kill=lambda: None,
        wait=AsyncMock(return_value=0),
    )
    with (
        patch("deerflow.community.blood_browser.tools.get_app_config", return_value=_make_config({"blood_path": "/usr/bin/blood-browser"})),
        patch("deerflow.community.blood_browser.tools.asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)) as mock_exec,
    ):
        cli_out = await web_fetch_tool.ainvoke({"url": "https://example.com"})

    assert cli_out == "# CLI Markdown"
    mock_exec.assert_called_once()
    assert mock_exec.call_args.args[:3] == ("/usr/bin/blood-browser", "markdown", "https://example.com")
