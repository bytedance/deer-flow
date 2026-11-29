"""Tests for Tier 1 web_fetch HTML escalation signals and configurable max_chars."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import deerflow.community.jina_ai.jina_client as jina_client_module
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message
from deerflow.community.fetch_signals import analyze_html_for_escalation, format_escalation_note
from deerflow.community.jina_ai.tools import DEFAULT_MAX_CHARS, _coerce_max_chars, web_fetch_tool


def _install_jina_transport(monkeypatch, handler, **tool_extra):
    """Route JinaClient HTTP calls through an offline httpx.MockTransport."""
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        jina_client_module,
        "httpx",
        SimpleNamespace(
            AsyncClient=partial(real_client, transport=transport),
            ConnectError=httpx.ConnectError,
            ConnectTimeout=httpx.ConnectTimeout,
            TimeoutException=httpx.TimeoutException,
            HTTPError=httpx.HTTPError,
            RemoteProtocolError=httpx.RemoteProtocolError,
        ),
    )
    tool_cfg = SimpleNamespace(model_extra=tool_extra) if tool_extra else None
    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = tool_cfg
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr("deerflow.utils.readability._readability_js_available", lambda: False)


class TestFetchSignalsDetector:
    def test_static_article_with_noise_iframes_json_ld_and_js_prose_does_not_escalate(self):
        long_prose = ("This detailed guide explains how browsers work and why users sometimes enable JavaScript when comparing Tableau and ECharts visualizations in static technical reports. ") * 15
        html = f"""
        <html>
          <head>
            <script type="application/ld+json">{{"headline": "Tableau vs ECharts Guide"}}</script>
            <script src="https://example.com/assets/photographers.js"></script>
          </head>
          <body>
            <noscript><iframe src="https://www.googletagmanager.com/ns.html?id=GTM-1" height="0" width="0"></iframe></noscript>
            <iframe src="//www.googletagmanager.com/ns.html?id=GTM-2" style="display: none"></iframe>
            <iframe src="https://googleads.g.doubleclick.net/pagead/ads" width="1" height="1"></iframe>
            <iframe src="https://consent.cookiebot.com/uc.js" aria-hidden="true" width="300" height="200"></iframe>
            <iframe src="about:blank"></iframe>
            <article><h1>Browser Architecture</h1><p>{long_prose}</p></article>
          </body>
        </html>
        """
        signals = analyze_html_for_escalation(html, long_prose, max_chars=4096)
        assert not signals.should_escalate
        assert signals.reasons == ()
        assert signals.substantive_iframe_count == 0
        assert signals.noise_iframe_count == 4
        assert signals.canvas_count == 0
        assert signals.chart_markers == ()
        assert format_escalation_note(signals) == ""

    def test_noise_iframe_suffix_requires_domain_boundary(self):
        html = """
        <html><body>
          <iframe src="https://evilgoogletagmanager.com/embed" width="600" height="400"></iframe>
          <p>Page text.</p>
        </body></html>
        """
        signals = analyze_html_for_escalation(html, "Page text.", max_chars=4096)
        assert signals.should_escalate
        assert "embedded_iframes" in signals.reasons
        assert signals.substantive_iframe_count == 1
        assert signals.noise_iframe_count == 0

    def test_percentage_iframe_dimensions_are_not_treated_as_tracking_pixels(self):
        html = """
        <html><body>
          <iframe src="https://app.example.org/dashboard" width="100%" height="2%"></iframe>
        </body></html>
        """
        signals = analyze_html_for_escalation(html, "Dashboard", max_chars=4096)
        assert signals.substantive_iframe_count == 1
        assert "embedded_iframes" in signals.reasons

    def test_detects_canvas_and_interactive_chart_widgets(self):
        html = """
        <html>
          <head><script src="https://cdn.example.org/echarts.min.js"></script></head>
          <body>
            <figure data-grapher-src="https://ourworldindata.org/grapher/notable-ai-models"></figure>
            <canvas id="plot"></canvas>
            <p>AI training compute chart.</p>
          </body>
        </html>
        """
        signals = analyze_html_for_escalation(html, "AI training compute chart.", max_chars=4096)
        assert signals.should_escalate
        assert signals.reasons == ("interactive_chart_or_canvas",)
        assert signals.canvas_count == 1
        assert "data-grapher-src" in signals.chart_markers
        assert "echarts" in signals.chart_markers

    def test_detects_short_js_shell_and_spa_empty_root(self):
        js_shell = "<html><body><noscript>You need to enable JavaScript to run this app.</noscript><div id='root'></div></body></html>"
        sig1 = analyze_html_for_escalation(js_shell, "", max_chars=4096)
        assert sig1.should_escalate
        assert sig1.reasons == ("js_required_shell",)

        big_bundle = "window.__APP__ = 1;" * 1000
        spa = f"<html><body><div id='__next'></div><script>{big_bundle}</script></body></html>"
        sig2 = analyze_html_for_escalation(spa, "Loading...", max_chars=4096)
        assert sig2.should_escalate
        assert sig2.reasons == ("spa_empty_root",)

        # Modern Vite/React SPA shells load external module scripts with zero inline script_bytes.
        ext_spa = '<html><body><div id="root"></div><script type="module" src="/assets/index.js"></script></body></html>'
        sig3 = analyze_html_for_escalation(ext_spa, "", max_chars=4096)
        assert sig3.should_escalate
        assert sig3.reasons == ("spa_empty_root",)

        # A short stub with only an analytics script, or a full SSR page inside an SPA root, must not false-positive.
        tracker_only = '<html><body><div id="root"><h1>Not found</h1></div><script src="https://www.googletagmanager.com/gtag/js"></script></body></html>'
        assert not analyze_html_for_escalation(tracker_only, "Not found", max_chars=4096).should_escalate

        ssr_prose = "Server rendered documentation content with detailed analysis. " * 25
        ssr_page = f'<html><body><div id="__next"><article><p>{ssr_prose}</p></article></div><script type="module" src="/assets/app.js"></script></body></html>'
        assert not analyze_html_for_escalation(ssr_page, ssr_prose, max_chars=4096).should_escalate

    def test_tolerates_malformed_iframe_and_script_urls_without_aborting(self):
        html = """
        <html><body>
          <iframe src="http://[bad" width="640" height="480"></iframe>
          <script src="http://[bad"></script>
          <article><h1>Readable Article</h1><p>This article content must still be returned safely.</p></article>
        </body></html>
        """
        signals = analyze_html_for_escalation(html, "Readable Article. This article content must still be returned safely.", max_chars=4096)
        assert signals.should_escalate
        assert signals.reasons == ("embedded_iframes",)
        assert signals.substantive_iframe_count == 1
        assert signals.noise_iframe_count == 0

    def test_escalation_note_never_echoes_untrusted_urls_or_page_text(self):
        html = '<html><body><iframe src="https://untrusted.example/secret-prompt-injection" width="800" height="600"></iframe></body></html>'
        signals = analyze_html_for_escalation(html, "Short", max_chars=4096)
        note = format_escalation_note(signals)
        assert "embedded_iframes" in note
        assert "untrusted.example" not in note
        assert "secret-prompt-injection" not in note


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_MAX_CHARS),
        (8000, 8000),
        ("12000", 12000),
        (" 16384 ", 16384),
        ("８０００", 8000),
        (0, DEFAULT_MAX_CHARS),
        (-50, DEFAULT_MAX_CHARS),
        (True, DEFAULT_MAX_CHARS),
        (False, DEFAULT_MAX_CHARS),
        ("lots", DEFAULT_MAX_CHARS),
        ("²", DEFAULT_MAX_CHARS),
        ("9" * 5000, DEFAULT_MAX_CHARS),
        (12.5, DEFAULT_MAX_CHARS),
    ],
)
def test_coerce_max_chars(raw, expected):
    assert _coerce_max_chars(raw) == expected


@pytest.mark.anyio
async def test_jina_web_fetch_configurable_max_chars_and_truncation_note(monkeypatch):
    long_body = "Alpha sentence for verification. " * 200  # ~6600 chars
    html = f"<html><head><title>Long Report</title></head><body><article><h1>Long Report</h1><p>{long_body}</p></article></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html, request=request)

    # Default cap (4096) truncates and appends note + artifact metadata.
    _install_jina_transport(monkeypatch, handler)
    msg_default = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "tc-1", "args": {"url": "https://example.com/report"}})
    assert "[web_fetch: truncated to the first 4096 of " in msg_default.content
    assert "dynamic page signals detected" not in msg_default.content
    assert msg_default.artifact is not None
    sig = msg_default.artifact["deerflow_fetch_signals"]
    assert sig["truncated"] is True
    assert sig["should_escalate"] is False
    assert sig["retained_chars"] == 4096
    assert sig["total_chars"] > 4096
    meta = normalize_tool_message(msg_default).additional_kwargs[TOOL_META_KEY]
    assert meta["status"] == "success"
    assert meta["error_type"] is None

    # Raised max_chars returns the complete article with no truncation note and artifact=None.
    _install_jina_transport(monkeypatch, handler, max_chars=20000)
    msg_full = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "tc-2", "args": {"url": "https://example.com/report"}})
    assert "[web_fetch: truncated" not in msg_full.content
    assert msg_full.artifact is None
    assert len(msg_full.content) > 6000


@pytest.mark.anyio
async def test_jina_web_fetch_emits_escalation_signals_for_dynamic_and_iframe_pages(monkeypatch):
    html = """
    <html>
      <body>
        <h1>Interactive Benchmark Dashboard</h1>
        <figure data-grapher-src="https://ourworldindata.org/grapher/notable-ai-models"></figure>
        <iframe src="https://bi.example.org/embed/chart-1" width="800" height="500"></iframe>
        <p>Explore the live chart above.</p>
      </body>
    </html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html, request=request)

    _install_jina_transport(monkeypatch, handler)
    msg = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "tc-3", "args": {"url": "https://example.com/dashboard"}})

    assert "[web_fetch: dynamic page signals detected (interactive_chart_or_canvas, embedded_iframes);" in msg.content
    assert "bi.example.org" not in msg.content
    assert msg.artifact is not None
    sig = msg.artifact["deerflow_fetch_signals"]
    assert sig["should_escalate"] is True
    assert sig["reasons"] == ["interactive_chart_or_canvas", "embedded_iframes"]
    assert sig["substantive_iframe_count"] == 1
    assert "data-grapher-src" in sig["chart_markers"]

    # Escalation hints must remain status="success" in ToolErrorHandlingMiddleware semantics.
    meta = normalize_tool_message(msg).additional_kwargs[TOOL_META_KEY]
    assert meta["status"] == "success"
    assert meta["error_type"] is None


@pytest.mark.anyio
async def test_jina_web_fetch_survives_malformed_iframe_url_and_detects_external_spa_shell(monkeypatch):
    malformed_html = """
    <html><body>
      <iframe src="http://[bad" width="600" height="400"></iframe>
      <article><h1>Preserved Article</h1><p>Malformed iframe src must not discard this extracted article.</p></article>
    </body></html>
    """
    _install_jina_transport(monkeypatch, lambda request: httpx.Response(200, text=malformed_html, request=request))
    msg_malformed = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "tc-4", "args": {"url": "https://example.com/malformed"}})
    assert "Malformed iframe src must not discard this extracted article." in msg_malformed.content
    assert "embedded_iframes" in msg_malformed.content
    assert msg_malformed.artifact["deerflow_fetch_signals"]["substantive_iframe_count"] == 1

    spa_html = '<html><body><div id="root"></div><script type="module" src="/assets/index.js"></script></body></html>'
    _install_jina_transport(monkeypatch, lambda request: httpx.Response(200, text=spa_html, request=request))
    msg_spa = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "tc-5", "args": {"url": "https://example.com/spa"}})
    assert "spa_empty_root" in msg_spa.content
    assert msg_spa.artifact["deerflow_fetch_signals"]["reasons"] == ["spa_empty_root"]
