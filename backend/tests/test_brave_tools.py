"""Unit tests for the Brave Search community web search tool."""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.brave.tools as brave_mod

    brave_mod._api_key_warned = set()
    yield
    brave_mod._api_key_warned = set()


@pytest.fixture
def mock_config_with_key():
    with patch("deerflow.community.brave.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "test-brave-key", "max_results": 5}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


@pytest.fixture
def mock_config_no_key():
    with patch("deerflow.community.brave.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


def _make_brave_response(results: list) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"web": {"results": results}}
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _make_brave_images_response(results: list | object) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"results": results}
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _count_aware_get(results: list):
    """Mimic Brave returning at most `count` results for the request."""

    def _get(url, **kwargs):
        count = kwargs["params"]["count"]
        return _make_brave_response(results[:count])

    return _get


def _image_count_aware_get(results: list):
    """Mimic Brave Image Search returning at most `count` results for the request."""

    def _get(url, **kwargs):
        count = kwargs["params"]["count"]
        return _make_brave_images_response(results[:count])

    return _get


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "from-config"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.brave.tools import _get_api_key

            assert _get_api_key() == "from-config"

    def test_reads_config_for_requested_tool_name(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "image-key"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.brave.tools import _get_api_key

            assert _get_api_key("image_search") == "image-key"
            mock.return_value.get_tool_config.assert_called_with("image_search")

    def test_falls_back_to_env_when_config_key_empty(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "   "}
            mock.return_value.get_tool_config.return_value = tool_config
            with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-key"}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key() == "env-key"

    def test_falls_back_to_env_when_no_config(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-only"}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key() == "env-only"

    def test_ignores_legacy_brave_api_key(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"BRAVE_API_KEY": "legacy"}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key() is None

    def test_returns_none_when_no_key_anywhere(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key() is None

    def test_model_extra_none_does_not_crash(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = None
            mock.return_value.get_tool_config.return_value = tool_config
            with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-key"}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key() == "env-key"

    def test_uses_supplied_extras_snapshot_without_rereading_config(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-key"}, clear=True):
                from deerflow.community.brave.tools import _get_api_key

                assert _get_api_key("web_search", extras={"api_key": "snap-key"}) == "snap-key"
                assert _get_api_key("web_search", extras={}) == "env-key"
            mock.assert_not_called()


class TestWebSearchTool:
    def test_basic_search_returns_normalized_results(self, mock_config_with_key):
        results = [
            {"title": "Result 1", "url": "https://example.com/1", "description": "Desc 1"},
            {"title": "Result 2", "url": "https://example.com/2", "description": "Desc 2"},
        ]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "python tutorial"})
            parsed = json.loads(result)

        assert parsed["query"] == "python tutorial"
        assert parsed["total_results"] == 2
        assert parsed["results"][0]["title"] == "Result 1"
        assert parsed["results"][0]["url"] == "https://example.com/1"
        assert parsed["results"][0]["content"] == "Desc 1"

    def test_respects_max_results_from_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "max_results": 3,
        }
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "description": f"D{i}"} for i in range(10)]

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.side_effect = _count_aware_get(results)

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["total_results"] == 3
        assert len(parsed["results"]) == 3

    def test_max_results_parameter_accepted(self, mock_config_no_key):
        """Tool accepts max_results as a call parameter when config does not override it."""
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "description": f"D{i}"} for i in range(10)]

        with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-key"}, clear=True):
            with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                mock_client_cls.return_value.__enter__.return_value.get.side_effect = _count_aware_get(results)

                from deerflow.community.brave.tools import web_search_tool

                result = web_search_tool.invoke({"query": "test", "max_results": 2})
                parsed = json.loads(result)

        assert parsed["total_results"] == 2

    def test_config_max_results_overrides_parameter(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "test-key", "max_results": 3}
            mock.return_value.get_tool_config.return_value = tool_config

            results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "description": f"D{i}"} for i in range(10)]

            with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                mock_client_cls.return_value.__enter__.return_value.get.side_effect = _count_aware_get(results)

                from deerflow.community.brave.tools import web_search_tool

                result = web_search_tool.invoke({"query": "test", "max_results": 8})
                parsed = json.loads(result)

        assert parsed["total_results"] == 3

    def test_max_results_string_from_env_is_coerced_and_clamped(self):
        """Env-sourced max_results is a string and must be coerced and clamped to 20."""
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "test-key", "max_results": "50"}
            mock.return_value.get_tool_config.return_value = tool_config

            results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "description": f"D{i}"} for i in range(30)]

            with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                mock_get = mock_client_cls.return_value.__enter__.return_value.get
                mock_get.side_effect = _count_aware_get(results)

                from deerflow.community.brave.tools import web_search_tool

                result = web_search_tool.invoke({"query": "test"})
                parsed = json.loads(result)
                params = mock_get.call_args.kwargs["params"]

        assert params["count"] == 20
        assert parsed["total_results"] == 20

    def test_invalid_max_results_falls_back_to_default(self, caplog):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "test-key", "max_results": "abc"}
            mock.return_value.get_tool_config.return_value = tool_config

            results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "description": f"D{i}"} for i in range(10)]

            with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                mock_get = mock_client_cls.return_value.__enter__.return_value.get
                mock_get.side_effect = _count_aware_get(results)

                from deerflow.community.brave.tools import web_search_tool

                with caplog.at_level("WARNING", logger="deerflow.community.brave.tools"):
                    result = web_search_tool.invoke({"query": "test"})
                parsed = json.loads(result)
                params = mock_get.call_args.kwargs["params"]

        assert params["count"] == 5
        assert parsed["total_results"] == 5
        assert any("Invalid Brave Search max_results" in record.message for record in caplog.records)

    def test_empty_results_returns_error_json(self, mock_config_with_key):
        mock_resp = _make_brave_response([])

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "no results"})
            parsed = json.loads(result)

        assert parsed["error"] == "No results found"
        assert parsed["query"] == "no results"

    def test_missing_web_key_returns_error_json(self, mock_config_with_key):
        """A response without a `web` block should be treated as no results."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {}
        mock_resp.raise_for_status = MagicMock()

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["error"] == "No results found"

    def test_missing_api_key_returns_error_json(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert "error" in parsed
        assert "BRAVE_SEARCH_API_KEY" in parsed["error"]

    def test_missing_api_key_logs_warning_once(self, mock_config_no_key, caplog):
        import logging

        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.brave.tools import web_search_tool

            with caplog.at_level(logging.WARNING, logger="deerflow.community.brave.tools"):
                web_search_tool.invoke({"query": "q1"})
                web_search_tool.invoke({"query": "q2"})

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1

    def test_http_error_returns_structured_error(self, mock_config_with_key):
        mock_error_response = MagicMock()
        mock_error_response.status_code = 403
        mock_error_response.text = "Forbidden"

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.side_effect = httpx.HTTPStatusError("403", request=MagicMock(), response=mock_error_response)

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert "error" in parsed
        assert "403" in parsed["error"]

    def test_network_exception_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.side_effect = Exception("timeout")

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert "error" in parsed

    def test_sends_correct_headers_and_params(self, mock_config_with_key):
        results = [{"title": "T", "url": "https://x.com", "description": "D"}]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_get = mock_client_cls.return_value.__enter__.return_value.get
            mock_get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            web_search_tool.invoke({"query": "hello world"})

            call_kwargs = mock_get.call_args
            headers = call_kwargs.kwargs["headers"]
            params = call_kwargs.kwargs["params"]

        assert headers["X-Subscription-Token"] == "test-brave-key"
        assert params["q"] == "hello world"
        assert params["count"] == 5

    @pytest.mark.parametrize(
        ("time_range", "expected_freshness"),
        [
            ("day", "pd"),
            ("week", "pw"),
            ("month", "pm"),
            ("year", "py"),
        ],
    )
    def test_maps_time_range_to_freshness(self, mock_config_with_key, time_range: str, expected_freshness: str):
        results = [{"title": "T", "url": "https://x.com", "description": "D"}]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_get = mock_client_cls.return_value.__enter__.return_value.get
            mock_get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            web_search_tool.invoke({"query": "latest releases", "time_range": time_range})

            params = mock_get.call_args.kwargs["params"]

        assert params["freshness"] == expected_freshness

    def test_omits_freshness_without_time_range(self, mock_config_with_key):
        results = [{"title": "T", "url": "https://x.com", "description": "D"}]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_get = mock_client_cls.return_value.__enter__.return_value.get
            mock_get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            web_search_tool.invoke({"query": "stable documentation"})

            params = mock_get.call_args.kwargs["params"]

        assert "freshness" not in params

    def test_long_query_is_truncated_to_brave_limit(self, mock_config_with_key):
        results = [{"title": "T", "url": "https://x.com", "description": "D"}]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_get = mock_client_cls.return_value.__enter__.return_value.get
            mock_get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "a" * 500})
            parsed = json.loads(result)
            params = mock_get.call_args.kwargs["params"]

        assert len(params["q"]) == 400
        assert parsed["query"] == "a" * 400

    def test_uses_env_key_when_config_absent(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"BRAVE_SEARCH_API_KEY": "env-only-key"}, clear=True):
                results = [{"title": "T", "url": "https://x.com", "description": "D"}]
                mock_resp = _make_brave_response(results)

                with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                    mock_get = mock_client_cls.return_value.__enter__.return_value.get
                    mock_get.return_value = mock_resp

                    from deerflow.community.brave.tools import web_search_tool

                    web_search_tool.invoke({"query": "env key test"})
                    headers = mock_get.call_args.kwargs["headers"]

                assert headers["X-Subscription-Token"] == "env-only-key"

    def test_partial_fields_in_result(self, mock_config_with_key):
        """Missing title/url/description should default to empty string."""
        results = [{}]
        mock_resp = _make_brave_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp

            from deerflow.community.brave.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["results"][0] == {"title": "", "url": "", "content": ""}


class TestSafePublicUrl:
    def test_https_public_hostname_passes(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("https://example.com/i.jpg") == "https://example.com/i.jpg"

    def test_non_http_scheme_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("file:///etc/passwd") == ""

    def test_localhost_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://localhost/i.jpg") == ""

    def test_private_ip_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://10.0.0.1/i.jpg") == ""

    def test_obfuscated_loopback_ip_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://2130706433/i.jpg") == ""

    def test_malformed_ipv6_url_does_not_raise(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[::1/i.jpg") == ""

    def test_nat64_embedded_loopback_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[64:ff9b::127.0.0.1]/i.jpg") == ""

    def test_ipv4_compatible_embedded_private_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[::10.0.0.1]/i.jpg") == ""

    def test_ipv4_mapped_loopback_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[::ffff:127.0.0.1]/i.jpg") == ""

    def test_sixtofour_loopback_is_filtered(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[2002:7f00:1::]/i.jpg") == ""

    def test_global_ipv6_passes(self):
        from deerflow.community.brave.tools import _safe_public_url

        assert _safe_public_url("http://[2001:4860:4860::8888]/i.jpg") == "http://[2001:4860:4860::8888]/i.jpg"


class TestImageSearchTool:
    def test_basic_image_search_returns_normalized_results(self, mock_config_with_key):
        results = [
            {
                "title": "Mountain",
                "url": "https://example.com/mountain-page",
                "source": "example.com",
                "thumbnail": {"src": "https://imgs.search.brave.com/thumb.jpg", "width": 500, "height": 320},
                "properties": {"url": "https://cdn.example.com/mountain.jpg", "width": 1920, "height": 1080},
            },
            {
                "title": "Forest",
                "url": "https://example.org/forest-page",
                "thumbnail": {"src": "https://imgs.search.brave.com/forest.jpg"},
                "properties": {"url": "https://cdn.example.org/forest.jpg"},
            },
        ]
        mock_resp = _make_brave_images_response(results)

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "mountain landscape"})
            parsed = json.loads(result)

        assert parsed["query"] == "mountain landscape"
        assert parsed["total_results"] == 2
        assert parsed["results"][0] == {
            "title": "Mountain",
            "image_url": "https://cdn.example.com/mountain.jpg",
            "thumbnail_url": "https://imgs.search.brave.com/thumb.jpg",
            "source_url": "https://example.com/mountain-page",
            "source": "example.com",
            "width": 1920,
            "height": 1080,
        }
        assert "usage_hint" in parsed

    def test_image_search_sends_brave_image_params_from_config(self):
        with patch("deerflow.community.brave.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {
                "api_key": "test-key",
                "max_results": "250",
                "country": "JP",
                "search_lang": "ja",
                "safesearch": "off",
                "spellcheck": False,
            }
            mock.return_value.get_tool_config.return_value = tool_config

            results = [
                {
                    "title": f"R{i}",
                    "url": f"https://example.com/{i}",
                    "thumbnail": {"src": f"https://imgs.search.brave.com/{i}.jpg"},
                    "properties": {"url": f"https://cdn.example.com/{i}.jpg"},
                }
                for i in range(250)
            ]

            with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
                mock_get = mock_client_cls.return_value.__enter__.return_value.get
                mock_get.side_effect = _image_count_aware_get(results)

                from deerflow.community.brave.tools import image_search_tool

                result = image_search_tool.invoke({"query": "sakura", "max_results": 5})
                parsed = json.loads(result)
                call = mock_get.call_args
                params = call.kwargs["params"]

        assert call.args[0] == "https://api.search.brave.com/res/v1/images/search"
        assert params["q"] == "sakura"
        assert params["count"] == 200
        assert params["country"] == "JP"
        assert params["search_lang"] == "ja"
        assert params["safesearch"] == "off"
        assert params["spellcheck"] is False
        assert mock_get.call_count == 1
        assert parsed["total_results"] == 200

    def test_image_search_filters_unsafe_image_urls_but_keeps_safe_thumbnail(self, mock_config_with_key):
        results = [
            {
                "title": "Unsafe original",
                "url": "http://localhost/page",
                "thumbnail": {"src": "https://imgs.search.brave.com/thumb.jpg"},
                "properties": {"url": "http://127.0.0.1/image.jpg"},
            },
            {
                "title": "Fully unsafe",
                "url": "http://10.0.0.1/page",
                "thumbnail": {"src": "http://0177.0.0.1/thumb.jpg"},
                "properties": {"url": "http://2130706433/image.jpg"},
            },
        ]

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = _make_brave_images_response(results)

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "unsafe"})
            parsed = json.loads(result)

        assert parsed["total_results"] == 1
        assert parsed["results"][0]["title"] == "Unsafe original"
        assert parsed["results"][0]["image_url"] == ""
        assert parsed["results"][0]["thumbnail_url"] == "https://imgs.search.brave.com/thumb.jpg"
        assert parsed["results"][0]["source_url"] == ""

    def test_image_search_falls_back_when_only_one_image_url_is_present(self, mock_config_with_key):
        results = [
            {
                "title": "Only thumbnail",
                "thumbnail": {"src": "https://imgs.search.brave.com/only-thumb.jpg"},
                "properties": {},
            },
            {
                "title": "Only original",
                "thumbnail": {},
                "properties": {"url": "https://cdn.example.com/original.jpg"},
            },
        ]

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = _make_brave_images_response(results)

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "fallback"})
            parsed = json.loads(result)

        assert parsed["total_results"] == 2
        assert parsed["results"][0]["image_url"] == "https://imgs.search.brave.com/only-thumb.jpg"
        assert parsed["results"][0]["thumbnail_url"] == "https://imgs.search.brave.com/only-thumb.jpg"
        assert parsed["results"][1]["image_url"] == "https://cdn.example.com/original.jpg"
        assert parsed["results"][1]["thumbnail_url"] == "https://cdn.example.com/original.jpg"

    def test_image_search_reports_thumbnail_dimensions_when_original_dropped(self, mock_config_with_key):
        """When only the thumbnail URL survives, width/height must describe it, not the dropped original."""
        results = [
            {
                "title": "Unsafe original with dims",
                "url": "https://example.com/page",
                "thumbnail": {"src": "https://imgs.search.brave.com/thumb.jpg", "width": 300, "height": 200},
                "properties": {"url": "http://127.0.0.1/image.jpg", "width": 1920, "height": 1080},
            },
        ]

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = _make_brave_images_response(results)

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "dims"})
            parsed = json.loads(result)

        assert parsed["total_results"] == 1
        entry = parsed["results"][0]
        assert entry["image_url"] == ""
        assert entry["thumbnail_url"] == "https://imgs.search.brave.com/thumb.jpg"
        assert entry["width"] == 300
        assert entry["height"] == 200

    def test_image_search_missing_api_key_returns_error_json(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["error"] == "BRAVE_SEARCH_API_KEY is not configured"
        assert parsed["query"] == "test"

    def test_image_search_missing_api_key_logs_warning_once_per_tool(self, mock_config_no_key, caplog):
        import logging

        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.brave.tools import image_search_tool, web_search_tool

            with caplog.at_level(logging.WARNING, logger="deerflow.community.brave.tools"):
                web_search_tool.invoke({"query": "q1"})
                image_search_tool.invoke({"query": "q2"})
                image_search_tool.invoke({"query": "q3"})

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert any("web_search" in r.message for r in warnings)
        assert any("image_search" in r.message for r in warnings)

    def test_image_search_http_error_returns_structured_error(self, mock_config_with_key):
        mock_error_response = MagicMock()
        mock_error_response.status_code = 403
        mock_error_response.text = "Forbidden"

        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.side_effect = httpx.HTTPStatusError("403", request=MagicMock(), response=mock_error_response)

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["error"] == "Brave Image Search API error: HTTP 403"
        assert parsed["query"] == "test"

    def test_image_search_unexpected_results_format_returns_error(self, mock_config_with_key):
        with patch("deerflow.community.brave.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.get.return_value = _make_brave_images_response({"not": "a list"})

            from deerflow.community.brave.tools import image_search_tool

            result = image_search_tool.invoke({"query": "test"})
            parsed = json.loads(result)

        assert parsed["error"] == "Brave Image Search returned an unexpected response format"
        assert parsed["query"] == "test"


def test_package_exports_image_search_tool():
    from deerflow.community.brave import image_search_tool
    from deerflow.community.brave.tools import image_search_tool as direct_image_search_tool

    assert image_search_tool is direct_image_search_tool


def test_coerce_max_results_inf_falls_back_to_default():
    """A YAML `.inf` max_results must fall back to the default, not crash."""
    import deerflow.community.brave.tools as brave_mod

    assert brave_mod._coerce_max_results(float("inf")) == brave_mod._DEFAULT_MAX_RESULTS


class TestBraveDomainFilters:
    """Offline HTTPX transport tests for Brave web_search deployment domain filters."""

    @staticmethod
    def _invoke_web_search(
        monkeypatch: pytest.MonkeyPatch,
        extra: dict | None,
        payload: dict | list | None = None,
        *,
        query: str = "news",
        status_code: int = 200,
        call_args: dict | None = None,
    ) -> tuple[dict, list[httpx.Request]]:
        from types import SimpleNamespace

        import deerflow.community.brave.tools as brave_mod

        tool_config = SimpleNamespace(model_extra=extra) if extra is not None else None
        app_config = SimpleNamespace(get_tool_config=MagicMock(return_value=tool_config))
        monkeypatch.setattr(brave_mod, "get_app_config", lambda: app_config)
        monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "synthetic-brave-key")

        real_client = httpx.Client
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            body = payload if payload is not None else {"web": {"results": []}}
            return httpx.Response(
                status_code,
                content=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(
            brave_mod,
            "httpx",
            SimpleNamespace(
                Client=lambda **kwargs: real_client(transport=transport, **kwargs),
                HTTPStatusError=httpx.HTTPStatusError,
            ),
        )

        result = json.loads(brave_mod.web_search_tool.invoke({"query": query, **(call_args or {})}))
        app_config.get_tool_config.assert_called_once_with("web_search")
        return result, requests

    @pytest.mark.parametrize("extra", [None, {}, {"include_domains": [], "exclude_domains": []}])
    def test_empty_domain_filters_preserve_request_and_envelope(self, monkeypatch, extra):
        payload = {
            "web": {
                "results": [
                    {"title": "First", "url": "https://example.com/a", "description": "one"},
                    {"title": "Second", "url": "https://other.com/b", "description": "two"},
                ]
            }
        }
        result, requests = self._invoke_web_search(monkeypatch, extra, payload)

        assert result == {
            "query": "news",
            "total_results": 2,
            "results": [
                {"title": "First", "url": "https://example.com/a", "content": "one"},
                {"title": "Second", "url": "https://other.com/b", "content": "two"},
            ],
        }
        assert len(requests) == 1
        assert requests[0].url.path == "/res/v1/web/search"
        assert requests[0].url.params["q"] == "news"
        assert requests[0].url.params["count"] == "5"

    @pytest.mark.parametrize("extra", [None, {}, {"include_domains": [], "exclude_domains": []}])
    def test_empty_upstream_without_filters_keeps_no_results_error(self, monkeypatch, extra):
        result, requests = self._invoke_web_search(monkeypatch, extra, {"web": {"results": []}})
        assert result == {"error": "No results found", "query": "news"}
        assert len(requests) == 1

    @pytest.mark.parametrize(
        ("extra", "rows"),
        [
            ({"include_domains": ["example.com"]}, []),
            ({"exclude_domains": ["ads.example.com"]}, []),
            ({"include_domains": ["example.com"]}, [{"title": "Outside", "url": "https://outside.com/a", "description": "no match"}]),
        ],
        ids=["include-upstream-empty", "exclude-upstream-empty", "all-filtered-out"],
    )
    def test_empty_upstream_or_fully_filtered_results_return_success(self, monkeypatch, extra, rows):
        result, requests = self._invoke_web_search(
            monkeypatch,
            extra,
            {"web": {"results": rows}},
        )
        assert result == {"query": "news", "total_results": 0, "results": []}
        assert len(requests) == 1

    def test_domain_filters_are_stable_and_exclude_takes_precedence(self, monkeypatch):
        rows = [
            {"title": "Python", "url": "https://docs.python.org/3/", "description": "docs"},
            {"title": "MDN", "url": "https://developer.mozilla.org/en-US/", "description": "mdn"},
            {"title": "Allowed", "url": "https://sub.example.com/a", "description": "allowed"},
            {"title": "Excluded", "url": "https://bad.example.com/a", "description": "excluded"},
            {"title": "Suffix", "url": "https://notexample.com/a", "description": "suffix"},
            {"title": "IDNA", "url": "https://xn--bcher-kva.de/a", "description": "idna"},
            {"title": "IDNA2008", "url": "https://xn--strae-oqa.example/a", "description": "idna2008"},
        ]
        extra = {
            "include_domains": ["docs.python.org", "developer.mozilla.org", "example.com", "bücher.de", "straße.example"],
            "exclude_domains": ["bad.example.com"],
        }
        result, requests = self._invoke_web_search(monkeypatch, extra, {"web": {"results": rows}})

        assert [row["title"] for row in result["results"]] == ["Python", "MDN", "Allowed", "IDNA", "IDNA2008"]
        assert result["results"][0] == {"title": "Python", "url": "https://docs.python.org/3/", "content": "docs"}
        assert result["total_results"] == 5
        assert len(requests) == 1
        assert requests[0].url.params["q"] == "news"

    @pytest.mark.parametrize(
        ("domain", "result_url"),
        [
            ("ΤΕΛΟΣ-2026.example", "https://xn---2026-09d6b6azbg.example/a"),
            ("xn---2026-09d6b6azbg.example", "https://ΤΕΛΟΣ-2026.example/a"),
            ("bücher.de。", "https://xn--bcher-kva.de/a"),
            ("ab--docs.example.com", "https://ab--docs.example.com/a"),
        ],
    )
    def test_domain_filters_preserve_uts46_casing_and_ascii_compatibility(self, monkeypatch, domain, result_url):
        rows = [{"title": "Match", "url": result_url, "description": ""}]
        result, requests = self._invoke_web_search(
            monkeypatch,
            {"include_domains": [domain]},
            {"web": {"results": rows}},
        )
        assert result == {"query": "news", "total_results": 1, "results": [{"title": "Match", "url": result_url, "content": ""}]}
        assert len(requests) == 1

    def test_filtering_does_not_add_a_local_max_results_slice(self, monkeypatch):
        rows = [{"title": f"Result {i}", "url": f"https://sub{i}.example.com", "description": ""} for i in range(3)]
        result, requests = self._invoke_web_search(
            monkeypatch,
            {"include_domains": ["example.com"], "max_results": 1},
            {"web": {"results": rows}},
        )
        assert result["total_results"] == 3
        assert [row["title"] for row in result["results"]] == ["Result 0", "Result 1", "Result 2"]
        assert len(requests) == 1
        assert requests[0].url.params["count"] == "1"

    def test_malformed_url_behavior_changes_only_when_filtering(self, monkeypatch):
        payload = {"web": {"results": [{"title": "Malformed", "url": "not a URL", "description": "x"}]}}
        unfiltered, _ = self._invoke_web_search(monkeypatch, {}, payload)
        filtered, _ = self._invoke_web_search(monkeypatch, {"exclude_domains": ["blocked.com"]}, payload)

        assert unfiltered["total_results"] == 1
        assert unfiltered["results"][0]["url"] == ""
        assert filtered == {"query": "news", "total_results": 0, "results": []}

    def test_all_malformed_entries_still_return_format_error_when_filtering(self, monkeypatch):
        result, requests = self._invoke_web_search(
            monkeypatch,
            {"include_domains": ["example.com"]},
            {"web": {"results": [None, "bad-entry", 123]}},
        )
        assert result == {"error": "Brave Search returned an unexpected response format", "query": "news"}
        assert len(requests) == 1

    @pytest.mark.parametrize(
        ("extra", "secret"),
        [
            ({"include_domains": 54321}, "54321"),
            ({"include_domains": None}, "None"),
            ({"include_domains": [f"d{i}.example.com" for i in range(11)]}, "d0.example.com"),
            ({"exclude_domains": ["https://private.example/secret"]}, "private.example"),
        ],
    )
    def test_invalid_domain_filters_fail_before_http_without_disclosure(self, monkeypatch, caplog, extra, secret):
        import logging

        caplog.set_level(logging.ERROR, logger="deerflow.community.brave.tools")
        query = "private-search-text"
        result, requests = self._invoke_web_search(monkeypatch, extra, query=query)

        field = next(iter(extra))
        assert field in result["error"]
        assert result["query"] == query
        assert query not in result["error"]
        assert secret not in result["error"]
        assert requests == []
        assert len(caplog.records) == 1
        assert caplog.records[0].name == "deerflow.community.brave.tools"
        assert caplog.records[0].levelname == "ERROR"
        message = caplog.records[0].getMessage()
        assert field in message
        assert query not in message
        assert secret not in message

    def test_invalid_domain_filters_fail_before_api_key_check(self, monkeypatch, caplog):
        import logging
        from types import SimpleNamespace

        import deerflow.community.brave.tools as brave_mod

        tool_config = SimpleNamespace(model_extra={"include_domains": "not-a-list"})
        monkeypatch.setattr(brave_mod, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: tool_config))
        monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
        caplog.set_level(logging.WARNING, logger="deerflow.community.brave.tools")

        result = json.loads(brave_mod.web_search_tool.invoke({"query": "news"}))

        assert "include_domains" in result["error"]
        assert "BRAVE_SEARCH_API_KEY" not in result["error"]
        assert "web_search" not in brave_mod._api_key_warned
        assert all(record.levelno != logging.WARNING for record in caplog.records)

    def test_http_failure_with_filters_stays_an_error(self, monkeypatch):
        result, requests = self._invoke_web_search(
            monkeypatch,
            {"include_domains": ["example.com"]},
            {"message": "rate limited"},
            status_code=429,
        )
        assert len(requests) == 1
        assert result == {"error": "Brave Search API error: HTTP 429", "query": "news"}

    def test_network_error_with_filters_stays_an_error(self, monkeypatch):
        from types import SimpleNamespace

        import deerflow.community.brave.tools as brave_mod

        tool_config = SimpleNamespace(model_extra={"api_key": "synthetic-brave-key", "include_domains": ["example.com"]})
        app_config = SimpleNamespace(get_tool_config=MagicMock(return_value=tool_config))
        monkeypatch.setattr(brave_mod, "get_app_config", lambda: app_config)

        real_client = httpx.Client

        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        transport = httpx.MockTransport(fail)
        monkeypatch.setattr(
            brave_mod,
            "httpx",
            SimpleNamespace(
                Client=lambda **kwargs: real_client(transport=transport, **kwargs),
                HTTPStatusError=httpx.HTTPStatusError,
            ),
        )

        result = json.loads(brave_mod.web_search_tool.invoke({"query": "news"}))
        assert result["query"] == "news"
        assert "connection refused" in result["error"]
        assert "results" not in result
        app_config.get_tool_config.assert_called_once_with("web_search")

    def test_query_site_operator_cannot_bypass_local_filter_and_keeps_time_range(self, monkeypatch):
        rows = [
            {"title": "Evil", "url": "https://evil.com/page", "description": "bypass"},
            {"title": "Good", "url": "https://docs.python.org/3/", "description": "docs"},
        ]
        result, requests = self._invoke_web_search(
            monkeypatch,
            {"include_domains": ["docs.python.org"]},
            {"web": {"results": rows}},
            query="  site:evil.com python  ",
            call_args={"time_range": "week"},
        )
        assert result == {
            "query": "site:evil.com python",
            "total_results": 1,
            "results": [{"title": "Good", "url": "https://docs.python.org/3/", "content": "docs"}],
        }
        assert len(requests) == 1
        assert requests[0].url.params["q"] == "site:evil.com python"
        assert requests[0].url.params["freshness"] == "pw"

    def test_domain_filters_do_not_change_model_schema(self, monkeypatch):
        import deerflow.community.brave.tools as brave_mod

        result, _ = self._invoke_web_search(monkeypatch, {"include_domains": ["example.com"]}, {"web": {"results": []}})
        assert result["total_results"] == 0
        assert set(brave_mod.web_search_tool.args_schema.model_json_schema()["properties"]) == {"query", "max_results", "time_range"}

    def test_web_domain_filters_do_not_affect_image_search(self, monkeypatch):
        from types import SimpleNamespace

        import deerflow.community.brave.tools as brave_mod

        configs = {
            "web_search": SimpleNamespace(model_extra={"api_key": "web-key", "include_domains": "invalid-for-web"}),
            "image_search": SimpleNamespace(model_extra={"api_key": "img-key", "max_results": 3}),
        }
        monkeypatch.setattr(brave_mod, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: configs.get(name)))

        real_client = httpx.Client
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "results": [
                            {
                                "title": "Cat",
                                "url": "https://other-host.example/cat",
                                "source": "other-host.example",
                                "properties": {"url": "https://cdn.other-host.example/cat.jpg", "width": 800, "height": 600},
                                "thumbnail": {"src": "https://imgs.search.brave.com/thumb.jpg", "width": 200, "height": 150},
                            }
                        ]
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(
            brave_mod,
            "httpx",
            SimpleNamespace(
                Client=lambda **kwargs: real_client(transport=transport, **kwargs),
                HTTPStatusError=httpx.HTTPStatusError,
            ),
        )

        parsed = json.loads(brave_mod.image_search_tool.invoke({"query": "cat"}))
        assert len(requests) == 1
        assert requests[0].url.path == "/res/v1/images/search"
        assert requests[0].url.params["q"] == "cat"
        assert requests[0].headers["X-Subscription-Token"] == "img-key"
        assert parsed["total_results"] == 1
        assert parsed["results"][0]["source_url"] == "https://other-host.example/cat"
