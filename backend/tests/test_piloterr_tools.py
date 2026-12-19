"""Unit tests for the Piloterr community web fetch tool."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

_PAGE = "<!doctype html><html><head><title>Example Domain</title></head><body><article><h1>Example Domain</h1><p>This domain is for use in documentation examples without needing permission.</p></article></body></html>"
_URL = "https://example.com/page"


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    import deerflow.community.piloterr.tools as piloterr_mod

    piloterr_mod._api_key_warned = set()
    yield
    piloterr_mod._api_key_warned = set()


def _patch_config(extra: dict | None):
    patcher = patch("deerflow.community.piloterr.tools.get_app_config")
    mock = patcher.start()
    if extra is None:
        mock.return_value.get_tool_config.return_value = None
    else:
        tool_config = MagicMock()
        tool_config.model_extra = extra
        mock.return_value.get_tool_config.return_value = tool_config
    return patcher


@pytest.fixture
def config_with_key():
    patcher = _patch_config({"api_key": "test-piloterr-key"})
    yield
    patcher.stop()


@pytest.fixture
def piloterr_api(monkeypatch):
    """Answer Piloterr requests from an offline HTTPX transport.

    Only the provider's own ``httpx`` reference is replaced, so the shared
    ``httpx.Client`` stays untouched and the real tool runs end to end.
    ``reply`` sets the next answer: a JSON body by default, ``text=`` for a raw
    body, ``error=`` for a transport failure.
    """
    import deerflow.community.piloterr.tools as piloterr_mod

    api = SimpleNamespace(requests=[], clients=[], answer=httpx.Response(200, json=_PAGE))

    def reply(status: int = 200, *, json: object = _PAGE, text: str | None = None, error: Exception | None = None) -> None:
        if error is not None:
            api.answer = error
        elif text is not None:
            api.answer = httpx.Response(status, text=text)
        else:
            api.answer = httpx.Response(status, json=json)

    def handler(request: httpx.Request) -> httpx.Response:
        api.requests.append(request)
        if isinstance(api.answer, Exception):
            raise api.answer
        return api.answer

    def client(**kwargs):
        api.clients.append(kwargs)
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    api.reply = reply
    private_httpx = SimpleNamespace(**vars(httpx))
    private_httpx.Client = client
    monkeypatch.setattr(piloterr_mod, "httpx", private_httpx)
    return api


def _fetch(url: str = _URL) -> str:
    from deerflow.community.piloterr.tools import web_fetch_tool

    return web_fetch_tool.invoke({"url": url})


def _endpoint(request: httpx.Request) -> str:
    return str(request.url.copy_with(query=None))


class TestGetApiKey:
    def test_config_key_wins_and_is_stripped(self):
        from deerflow.community.piloterr.tools import _get_api_key

        with patch.dict("os.environ", {"PILOTERR_API_KEY": "env-key"}):
            assert _get_api_key({"api_key": "from-file\n"}) == "from-file"

    def test_blank_config_key_falls_back_to_env(self):
        from deerflow.community.piloterr.tools import _get_api_key

        with patch.dict("os.environ", {"PILOTERR_API_KEY": " env-key "}):
            assert _get_api_key({"api_key": "   "}) == "env-key"

    def test_env_template_placeholder_is_not_a_key(self):
        """``make config`` copies ``.env.example`` verbatim, so its sample value means no key."""
        from deerflow.community.piloterr.tools import _get_api_key

        with patch.dict("os.environ", {"PILOTERR_API_KEY": "your-piloterr-api-key"}):
            assert _get_api_key({"api_key": "your-piloterr-api-key"}) is None

    def test_none_when_missing(self):
        from deerflow.community.piloterr.tools import _get_api_key

        with patch.dict("os.environ", {}, clear=True):
            assert _get_api_key({}) is None


class TestCoercion:
    def test_engines(self, caplog):
        from deerflow.community.piloterr.tools import _coerce_engine

        assert _coerce_engine(None) == "crawler"
        assert _coerce_engine(" Rendering ") == "rendering"
        assert _coerce_engine("webunlocker") == "webunlocker"
        with caplog.at_level(logging.WARNING):
            assert _coerce_engine("browser") == "crawler"
        assert "Invalid Piloterr engine" in caplog.text

    @pytest.mark.parametrize(("raw", "expected"), [(None, 60), (True, 60), ("x", 60), (2.5, 60), (0, 1), (999, 300), ("90", 90)])
    def test_timeout(self, raw, expected):
        from deerflow.community.piloterr.tools import _coerce_int

        assert _coerce_int(raw, default=60, minimum=1, maximum=300) == expected


class TestWebFetchTool:
    def test_fetches_through_the_crawler_and_returns_markdown(self, config_with_key, piloterr_api):
        result = _fetch()

        (request,) = piloterr_api.requests
        assert request.method == "GET"
        assert _endpoint(request) == "https://api.piloterr.com/v2/website/crawler"
        assert dict(request.url.params) == {"query": _URL}
        assert request.headers["x-api-key"] == "test-piloterr-key"
        assert piloterr_api.clients[0]["timeout"] == 60
        assert result.startswith("# Example Domain")
        assert "documentation examples" in result

    def test_output_is_capped_and_says_so(self, config_with_key, piloterr_api):
        piloterr_api.reply(json="<html><head><title>Long</title></head><body><article>" + "<p>word " * 5000 + "</article></body></html>")
        result = _fetch()

        body, note = result.split("\n\n[web_fetch: truncated to the first 4096 of ")
        assert len(body) == 4096
        assert note.endswith(" characters]")

    def test_max_chars_from_config(self, piloterr_api):
        piloterr_api.reply(json="<html><head><title>Long</title></head><body><article>" + "<p>word " * 500 + "</article></body></html>")
        patcher = _patch_config({"api_key": "k", "max_chars": "100"})
        try:
            result = _fetch()
        finally:
            patcher.stop()

        body, _ = result.split("\n\n[web_fetch: truncated to the first 100 of ")
        assert len(body) == 100

    def test_rendering_engine_and_wait(self, piloterr_api):
        patcher = _patch_config({"api_key": "k", "engine": "rendering", "wait_in_seconds": 99, "timeout": 120})
        try:
            _fetch()
        finally:
            patcher.stop()

        (request,) = piloterr_api.requests
        assert _endpoint(request) == "https://api.piloterr.com/v2/website/rendering"
        assert dict(request.url.params) == {"query": _URL, "wait_in_seconds": "30"}
        assert piloterr_api.clients[0]["timeout"] == 120

    def test_wait_is_ignored_outside_rendering(self, piloterr_api):
        patcher = _patch_config({"api_key": "k", "engine": "webunlocker", "wait_in_seconds": 5})
        try:
            _fetch()
        finally:
            patcher.stop()

        (request,) = piloterr_api.requests
        assert _endpoint(request) == "https://api.piloterr.com/v2/website/webunlocker"
        assert dict(request.url.params) == {"query": _URL}

    def test_raw_html_body_is_accepted(self, config_with_key, piloterr_api):
        piloterr_api.reply(text=_PAGE)
        assert _fetch().startswith("# Example Domain")

    @pytest.mark.parametrize("body", ['{"html": "<p>x</p>"}', '["a"]', "3", "null"])
    def test_non_string_payload_is_a_format_error(self, config_with_key, piloterr_api, body):
        piloterr_api.reply(text=body)
        assert _fetch() == "Error: Piloterr returned an unexpected response format"

    def test_empty_page_is_no_content(self, config_with_key, piloterr_api):
        piloterr_api.reply(json="   ")
        assert _fetch() == "Error: No content found"

    def test_page_with_no_readable_text_explains_itself(self, config_with_key, piloterr_api):
        piloterr_api.reply(json="<html><head><script>var a = 1;</script><style>p{}</style></head><body></body></html>")
        result = _fetch()

        assert result.strip()
        assert "No content could be extracted from this page" in result

    @pytest.mark.parametrize(
        ("url", "error"),
        [
            ("http://169.254.169.254/latest", "Error: Hosted readers require a public URL"),
            ("http://localhost:8080/admin", "Error: Hosted readers require a public URL"),
            ("https://user:pass@example.com/", "Error: Hosted readers require a URL without embedded credentials"),
            ("example.com", "Error: Expected an absolute HTTP(S) URL"),
        ],
    )
    def test_rejected_url_never_reaches_the_api(self, config_with_key, piloterr_api, url, error):
        assert _fetch(url) == error
        assert piloterr_api.requests == []

    def test_public_host_is_not_resolved_locally(self, config_with_key, piloterr_api):
        """Piloterr resolves the host on its side, so the Gateway's DNS is never asked."""
        with patch("socket.getaddrinfo", side_effect=AssertionError("resolved locally")):
            _fetch("https://docs.example.org/page")
        assert len(piloterr_api.requests) == 1

    def test_missing_key(self, piloterr_api, caplog):
        patcher = _patch_config({})
        try:
            with patch.dict("os.environ", {}, clear=True), caplog.at_level(logging.WARNING):
                assert _fetch() == "Error: PILOTERR_API_KEY is not configured"
        finally:
            patcher.stop()
        assert piloterr_api.requests == []
        assert "PILOTERR_API_KEY" in caplog.text

    def test_missing_key_warns_once_per_process(self, piloterr_api, caplog):
        patcher = _patch_config({})
        try:
            with patch.dict("os.environ", {}, clear=True), caplog.at_level(logging.WARNING):
                assert _fetch() == "Error: PILOTERR_API_KEY is not configured"
                assert _fetch() == "Error: PILOTERR_API_KEY is not configured"
        finally:
            patcher.stop()
        assert caplog.text.count("PILOTERR_API_KEY") == 1

    def test_env_key_when_config_absent(self, piloterr_api):
        patcher = _patch_config(None)
        try:
            with patch.dict("os.environ", {"PILOTERR_API_KEY": "env-key"}):
                _fetch()
        finally:
            patcher.stop()

        assert piloterr_api.requests[0].headers["x-api-key"] == "env-key"

    def test_http_error_carries_the_api_message_without_the_key(self, config_with_key, piloterr_api):
        piloterr_api.reply(401, json={"error": "Invalid key test-piloterr-key"})
        assert _fetch() == "Error: Piloterr API error: HTTP 401: Invalid key [REDACTED]"

    def test_http_error_with_nested_message(self, config_with_key, piloterr_api):
        piloterr_api.reply(422, json={"error": {"code": "bad", "message": "Invalid URL"}})
        assert _fetch() == "Error: Piloterr API error: HTTP 422: Invalid URL"

    def test_credits_exhausted_names_the_fix(self, config_with_key, piloterr_api):
        piloterr_api.reply(402, text="")
        assert _fetch() == "Error: Piloterr API error: HTTP 402: Piloterr credits exhausted, check the plan or top up at https://www.piloterr.com"

    def test_rate_limit_keeps_the_api_message_and_adds_the_hint(self, config_with_key, piloterr_api):
        piloterr_api.reply(429, json={"error": "Too many requests"})
        assert _fetch() == "Error: Piloterr API error: HTTP 429: Too many requests; Piloterr rate limit reached, retry later or lower the request rate"

    def test_http_error_without_body(self, config_with_key, piloterr_api):
        piloterr_api.reply(502, text="<html>Bad gateway</html>")
        assert _fetch() == "Error: Piloterr API error: HTTP 502"

    def test_network_error_is_redacted(self, config_with_key, piloterr_api):
        piloterr_api.reply(error=httpx.ConnectError("boom test-piloterr-key"))
        assert _fetch() == "Error: boom [REDACTED]"

    def test_api_message_cut_inside_the_key_leaks_no_fragment(self, config_with_key, piloterr_api):
        # Without redacting first, the 300-character cut would keep "test-pilot".
        piloterr_api.reply(401, json={"error": "x" * 290 + "test-piloterr-key"})
        result = _fetch()
        assert "test-pilot" not in result
        assert result == "Error: Piloterr API error: HTTP 401: " + "x" * 290 + "[REDACTED]"

    def test_network_error_cut_inside_the_key_leaks_no_fragment(self, config_with_key, piloterr_api, caplog):
        piloterr_api.reply(error=httpx.ConnectError("y" * 495 + "test-piloterr-key"))
        with caplog.at_level(logging.ERROR):
            result = _fetch()
        assert result == "Error: " + "y" * 495 + "[REDA"
        assert "test-p" not in result
        assert "test-p" not in caplog.text
